# Copyright 2025-2026 Thestill
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
MCP Tools - Action handlers

Provides MCP tools for managing podcasts and retrieving information.
Includes pipeline operations: refresh, download, downsample, transcribe, clean.
"""

import json
import os
import uuid
from functools import partial
from pathlib import Path
from typing import Any, Optional

import anyio
import structlog
from mcp.server import Server
from mcp.types import TextContent, Tool

from ..core.audio_downloader import AudioDownloader
from ..core.audio_preprocessor import AudioPreprocessor
from ..core.feed_manager import PodcastFeedManager
from ..models.transcription import TranscribeOptions
from ..services import PodcastService, RefreshService, StatsService
from ..services.abuse.errors import ReadOnlyError
from ..services.abuse.wiring import build_abuse_services
from ..services.analytics_service import AnalyticsService
from ..services.auth_service import AuthService
from ..services.follower_service import NotFollowingError
from ..utils.config import Config, load_config
from ..utils.datetime_utils import now_utc
from ..utils.path_manager import PathManager
from ..utils.url_generator import episode_links
from ..web.middleware.rate_limit import RateLimitExceeded, enforce_mcp_mutation_quota
from .analytics_tools import (
    ANALYTICS_TOOL_NAMES,
    analytics_tool_definitions,
    dispatch_analytics_tool,
    new_analytics_cache,
)
from .annotations import annotate
from .entity_tools import ENTITY_TOOL_NAMES, dispatch_entity_tool, entity_tool_definitions
from .errors import public_error_message
from .identity import McpIdentity, ScopeError, remote_call_limiter, require_scope, visible_tools
from .inbox_tools import INBOX_TOOL_NAMES, INBOX_WRITE_TOOL_NAMES, dispatch_inbox_tool, inbox_tool_definitions
from .middleware.stdio_adapter import log_mcp_stdio
from .registration import ToolCalledFn, register_tools
from .search_tools import dispatch_search_tool, search_tool_definitions
from .utils import resolve_identifier

logger = structlog.get_logger(__name__)

# Tools that consume downstream cost (LLM / transcription / disk). Read-only
# inspection tools are exempt so ordinary clients can poll freely.
_MUTATING_TOOLS = frozenset(
    {
        "add_podcast",
        "remove_podcast",
        "refresh_feeds",
        "download_episodes",
        "downsample_audio",
        "transcribe_episodes",
        "clean_transcripts",
        "process_episode",
        "summarize_episodes",
        # Spec #112 — an import (or a send that starts an unprocessed
        # episode) runs the pipeline. list_inbox only reads.
        *INBOX_WRITE_TOOL_NAMES,
    }
)


def setup_tools(
    server: Server,
    storage_path: str,
    config: Optional[Config] = None,
    on_tool_called: Optional[ToolCalledFn] = None,
):
    """
    Set up all MCP tools for the server.

    Args:
        server: MCP server instance
        storage_path: Path to data storage
        config: the caller's Config. The web server passes its own so the
            HTTP mount never re-reads the environment (spec #78 Phase 2);
            the stdio entry point leaves it None and loads it here.
        on_tool_called: spec #95 — observes each call's outcome (the HTTP
            runtime counts remote calls; stdio passes nothing).
    """
    config = config or load_config()
    # Mirrors the web app's exception handler: exception text is relayed to
    # the client only in development (see mcp/errors.py).
    expose_error_detail = config.environment == "development"

    # Per-session MCP quota key.
    # stdio transport has one client per server process, so process identity
    # IS session identity. When the server moves to HTTP/SSE transport,
    # swap this for the real per-connection id exposed by the MCP runtime.
    _session_key = os.getenv("MCP_SESSION_KEY") or f"pid-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    logger.info("mcp_session_key_initialized", session_key=_session_key)

    # Initialize shared components (spec #44 — persistence backend-resolved
    # through the factory: SQLite by default, Postgres when DATABASE_URL set).
    from ..repositories.factory import make_repositories, make_search_backend

    repos = make_repositories(config)
    # Spec #104 — the same switches and follow gate as the web app and CLI.
    abuse = build_abuse_services(config, repos)
    path_manager = PathManager(storage_path)
    repository = repos.podcast
    # Spec #40 — pending transcription operations (backend-resolved).
    pending_ops_repository = repos.pending_ops
    # Spec #28 §1.8 — entity-layer repository, surfaced via the
    # entity tools registered below.
    entity_repository = repos.entity
    # Spec #28 §2.10 — corpus search. The EmbeddingModel wrapper is cheap;
    # sentence-transformers loads only on the first semantic/hybrid call.
    from ..core.embedding_model import EmbeddingModel

    embedding_model = EmbeddingModel(config.embedding_model)
    search_backend = make_search_backend(config, embedding_model)
    # Spec #110 — get_transcript serves the edited transcript, like the web API.
    podcast_service = PodcastService(
        storage_path,
        repository,
        path_manager,
        file_storage=config.file_storage,
        access=abuse.guard,
        quota=abuse.quota,
        transcript_edits=repos.transcript_edit,
    )
    stats_service = StatsService(storage_path, repository, path_manager)
    feed_manager = PodcastFeedManager(
        repository,
        path_manager,
        max_workers=config.refresh_max_workers,
        max_per_host=config.refresh_max_per_host,
    )
    # Wire the queue so an MCP-triggered refresh auto-enqueues newly discovered
    # episodes for the full pipeline (parity with the web app and CLI). Tasks
    # are processed by a running server/worker.

    refresh_service = RefreshService(
        feed_manager,
        podcast_service,
        queue_manager=repos.queue_manager,
        config=config,
    )
    audio_downloader = AudioDownloader(
        str(path_manager.original_audio_dir()),
        max_bytes=config.max_audio_bytes,
    )
    audio_preprocessor = AudioPreprocessor(logger=logger)
    user_repository = repos.user
    # AuthService validates OAuth/JWT settings on construction, which only
    # the stdio add path needs (auto-follow of the default user). Build it
    # lazily so an HTTP mount with a minimal Config never trips that check.
    _auth_cache: dict = {}

    def _auth_service() -> AuthService:
        if "svc" not in _auth_cache:
            _auth_cache["svc"] = AuthService(config, user_repository)
        return _auth_cache["svc"]

    # Spec #63 — an MCP add must auto-follow the default user in
    # single-user mode, or the universal follower gate would leave the
    # new podcast permanently unrefreshed (parity with CLI + web).
    from ..services.follower_service import FollowerService
    from ..services.inbox_service import InboxService

    # Spec #115 — the admin analytics tool reads the same report as /analytics.
    from ..web.routes.api_entities import entity_path_resolver

    analytics_service = AnalyticsService(
        repos.analytics, enabled=config.multi_user, entity_path=entity_path_resolver(entity_repository)
    )
    analytics_cache = new_analytics_cache()
    inbox_service = InboxService.from_config(
        config,
        repos.inbox,
        repos.follower,
        queue_manager=repos.queue_manager,
        podcast_repository=repository,
        access=abuse.guard,
        quota=abuse.quota,
    )
    follower_service = FollowerService(
        repos.follower, repository, inbox_service=inbox_service, follow_policy=abuse.follow_policy
    )
    # Spec #112 — the same wiring as the web app's ``POST /api/imports``.
    from ..services.import_service import ImportService

    import_service = ImportService(
        repository=repository,
        inbox_repository=repos.inbox,
        queue_manager=repos.queue_manager,
        feed_manager=feed_manager,
        transcription_provider=config.transcription_provider,
        access=abuse.guard,
        quota=abuse.quota,
    )

    @log_mcp_stdio
    async def list_tools(identity: McpIdentity) -> list[Tool]:
        """List available tools."""
        logger.debug("listing_available_tools")
        tools = [
            Tool(
                name="add_podcast",
                description="Add a new podcast to tracking. Supports RSS URLs, Apple Podcast URLs, and YouTube channels/playlists.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "RSS feed URL, Apple Podcast URL, or YouTube channel/playlist URL",
                        }
                    },
                    "required": ["url"],
                },
            ),
            Tool(
                name="remove_podcast",
                description="Remove a podcast from tracking by index number or RSS URL.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Podcast uuid, slug or RSS URL (the legacy numeric index is accepted on stdio only)",
                        }
                    },
                    "required": ["podcast_id"],
                },
            ),
            Tool(
                name="list_podcasts",
                description=(
                    "List podcasts with their statistics. Over the remote connector this is the caller's "
                    "followed podcasts; admins may pass all=true for every podcast on the instance."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "all": {
                            "type": "boolean",
                            "description": "Admins only: list every podcast, not just the caller's follows",
                        }
                    },
                },
            ),
            Tool(
                name="list_episodes",
                description="List episodes for a specific podcast with optional filtering. Each episode carries episode_url (its page; link this) and audio_url (the publisher's file).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Podcast uuid, slug or RSS URL (the legacy numeric index is accepted on stdio only)",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of episodes to return (default: 10)",
                            "default": 10,
                        },
                        "since_hours": {
                            "type": "integer",
                            "description": "Only include episodes published in the last N hours (optional)",
                        },
                    },
                    "required": ["podcast_id"],
                },
            ),
            Tool(
                name="get_status",
                description="Get system-wide statistics including podcast count, episode counts, and processing status.",
                input_schema={"type": "object", "properties": {}},
            ),
            Tool(
                name="get_transcript",
                description="Get the cleaned Markdown transcript for a specific episode. Returns the cleaned transcript from clean_transcripts/ directory. Episode must be in CLEANED or SUMMARIZED state. Ends with the episode page and audio links.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Podcast uuid, slug or RSS URL (the legacy numeric index is accepted on stdio only)",
                        },
                        "episode_id": {
                            "type": "string",
                            "description": "Episode index (1=latest, 2=second latest, etc.), 'latest', date (YYYY-MM-DD), or GUID",
                        },
                    },
                    "required": ["podcast_id", "episode_id"],
                },
            ),
            # Pipeline tools - Processing operations
            Tool(
                name="refresh_feeds",
                description="Refresh podcast feeds to discover new episodes. This is step 1 of the pipeline. Does not download audio - just discovers what's new.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Optional: Podcast index (1, 2, 3...) or RSS URL to refresh only that podcast",
                        },
                        "max_episodes": {
                            "type": "integer",
                            "description": "Maximum episodes to discover per podcast (default: no limit)",
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="download_episodes",
                description="Download audio files for discovered episodes. This is step 2 of the pipeline. Episodes must be discovered first via refresh_feeds.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Optional: Podcast index or RSS URL to download only from that podcast",
                        },
                        "max_episodes": {
                            "type": "integer",
                            "description": "Maximum episodes to download (default: 5)",
                            "default": 5,
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="downsample_audio",
                description="Downsample downloaded audio to 16kHz WAV format for transcription. This is step 3 of the pipeline.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Optional: Podcast index or RSS URL to downsample only from that podcast",
                        },
                        "max_episodes": {
                            "type": "integer",
                            "description": "Maximum episodes to downsample (default: 5)",
                            "default": 5,
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="transcribe_episodes",
                description="Transcribe downsampled audio to JSON transcripts. This is step 4 of the pipeline. Requires audio to be downsampled first.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Optional: Podcast index or RSS URL to transcribe only from that podcast",
                        },
                        "max_episodes": {
                            "type": "integer",
                            "description": "Maximum episodes to transcribe (default: 1 due to processing time)",
                            "default": 1,
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="clean_transcripts",
                description="Clean raw transcripts with LLM processing for better readability. This is step 5 (final) of the pipeline.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Optional: Podcast index or RSS URL to clean only from that podcast",
                        },
                        "max_episodes": {
                            "type": "integer",
                            "description": "Maximum episodes to clean (default: 1 due to LLM costs)",
                            "default": 1,
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="process_episode",
                description="Run the full processing pipeline (download → downsample → transcribe → clean) for a specific episode. Convenient for processing a single episode end-to-end.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Podcast uuid, slug or RSS URL (the legacy numeric index is accepted on stdio only)",
                        },
                        "episode_id": {
                            "type": "string",
                            "description": "Episode index (1=latest), 'latest', date (YYYY-MM-DD), or GUID",
                        },
                    },
                    "required": ["podcast_id", "episode_id"],
                },
            ),
            Tool(
                name="summarize_episodes",
                description="Summarize cleaned transcripts with comprehensive analysis. This is step 6 of the pipeline. Produces executive summary, notable quotes, content angles, social snippets, and critical analysis.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Optional: Podcast index or RSS URL to summarize only from that podcast",
                        },
                        "max_episodes": {
                            "type": "integer",
                            "description": "Maximum episodes to summarize (default: 1 due to LLM costs)",
                            "default": 1,
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="get_summary",
                description="Get the summary for a specific episode. Returns the comprehensive analysis including executive summary, quotes, and content angles. Ends with the episode page and audio links.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "podcast_id": {
                            "type": "string",
                            "description": "Podcast uuid, slug or RSS URL (the legacy numeric index is accepted on stdio only)",
                        },
                        "episode_id": {
                            "type": "string",
                            "description": "Episode index (1=latest, 2=second latest, etc.), 'latest', date (YYYY-MM-DD), or GUID",
                        },
                    },
                    "required": ["podcast_id", "episode_id"],
                },
            ),
            # Spec #28 §1.8 — entity-layer MCP alpha. Schemas live in
            # ``entity_tools.entity_tool_definitions()`` so the
            # tool/handler pair stays co-located.
            *entity_tool_definitions(),
            # Spec #28 §2.10 — sqlite-vec corpus search.
            *search_tool_definitions(),
            # Spec #112 — list the inbox, import an episode, send one there.
            *inbox_tool_definitions(),
            # Spec #115 — admins only; nothing for anyone else.
            *analytics_tool_definitions(identity),
        ]
        # Spec #78 Phase 2 — over the remote connector only the tools the
        # token's (effective) scopes grant are listed. Advisory: the
        # call-time check below is the control.
        # Spec #109 — every listed tool carries a title and explicit
        # read-only / destructive hints.
        return annotate(visible_tools(identity, tools))

    async def call_tool(name: str, arguments: Any, identity: McpIdentity) -> list[TextContent]:
        """
        Call a tool with given arguments.

        The dispatcher below is synchronous and some tools (transcribe,
        process_episode) run for hours. Over the remote connector the
        handler shares uvicorn's event loop with health checks, the API and
        token revocation, so remote calls run on a worker thread. stdio has
        nothing else to serve and keeps the direct call (spec #78 Phase 2).

        Args:
            name: Tool name
            arguments: Tool arguments
            identity: Who is calling (spec #78 Phase 2). STDIO (no request)
                keeps the legacy semantics on every branch below; a remote
                caller is scoped.

        Returns:
            List of text content results
        """
        if identity.is_remote:
            return await anyio.to_thread.run_sync(
                _call_tool_sync, name, arguments, identity, limiter=remote_call_limiter(server)
            )
        return _call_tool_sync(name, arguments, identity)

    def _call_tool_sync(name: str, arguments: Any, identity: McpIdentity) -> list[TextContent]:
        logger.info(f"Calling tool: {name} with args: {arguments}")

        try:
            require_scope(identity, name)
        except ScopeError as exc:
            return [TextContent(type="text", text=json.dumps({"success": False, "error": str(exc)}))]

        def _public_error(exc, episode=None, *, also_authored=()):
            """Client-safe text for ``exc``; the detail goes to the log."""
            context = {"episode_id": episode.id} if episode is not None else {}
            return public_error_message(
                exc,
                operation=name,
                expose_detail=expose_error_detail,
                also_authored=also_authored,
                remote=identity.is_remote,
                **context,
            )

        def _pid(raw):
            """Podcast identifier resolver: numeric index on stdio only."""
            return resolve_identifier(raw, allow_numeric_index=not identity.is_remote)

        def _my_podcasts():
            """The remote caller's followed podcasts, with the list's stats."""
            followed = follower_service.follower_repository.get_followed_podcast_ids(identity.user.id)
            # Filtered in SQL; remote rows never expose the order-dependent index.
            return podcast_service.get_podcasts(podcast_ids=list(followed))

        def _episode_links(podcast_slug, episode_slug, audio_url):
            """``episode_url`` (the page Claude should link) + ``audio_url``."""
            links = episode_links(
                base_url=config.public_base_url,
                podcast_slug=podcast_slug,
                episode_slug=episode_slug,
                audio_url=str(audio_url) if audio_url else None,
            )
            return {"episode_url": links["episode_url"], "audio_url": links["audio_url"]}

        def _links_footer(podcast_id, episode_id):
            """Trailing link lines for the plain-text summary/transcript tools."""
            podcast = podcast_service.get_podcast(podcast_id)
            episode = podcast_service.get_episode(podcast_id, episode_id)
            if podcast is None or episode is None:
                return ""
            links = _episode_links(podcast.slug, episode.slug, episode.audio_url)
            labels = {"episode_url": "Episode page", "audio_url": "Audio"}
            lines = [f"{labels[key]}: {url}" for key, url in links.items() if url]
            return "\n\n---\n" + "\n".join(lines) if lines else ""

        if name in _MUTATING_TOOLS:
            refusal = None
            if not identity.is_admin and abuse.settings.get("read_only"):
                # Spec #104 panic mode — the MCP twin of the web method filter.
                refusal = {"error": str(ReadOnlyError())}
            else:
                try:
                    quota_key = identity.user.id if identity.is_remote else _session_key
                    enforce_mcp_mutation_quota(name, session_key=quota_key)
                except RateLimitExceeded as exc:
                    refusal = {"error": str(exc), "retry_after_seconds": 60}
            if refusal is not None:
                return [TextContent(type="text", text=json.dumps({"success": False, **refusal}))]

        try:
            if name == "add_podcast":
                url = arguments.get("url")
                if not url:
                    return [
                        TextContent(
                            type="text", text=json.dumps({"success": False, "error": "Missing required parameter: url"})
                        )
                    ]

                if identity.is_remote:
                    # Spec #78 Phase 2 — add + auto-follow the *caller*.
                    # ``add_podcast_and_auto_follow`` only follows in
                    # single-user mode, so the remote branch follows directly.
                    podcast = podcast_service.add_podcast(
                        url,
                        precheck=partial(abuse.new_feed_precheck.check, will_follow=True, user_id=identity.user.id),
                    )
                    if podcast:
                        follower_service.follow_best_effort(identity.user.id, podcast.id)
                else:
                    from ..services.podcast_add import add_podcast_and_auto_follow

                    podcast = add_podcast_and_auto_follow(
                        podcast_service,
                        follower_service,
                        _auth_service(),
                        config,
                        url,
                        new_feed_precheck=abuse.new_feed_precheck,
                    )
                if podcast:
                    result = {
                        "success": True,
                        "message": f"Podcast added: {podcast.title}",
                        "podcast": {
                            "id": podcast.id,
                            "slug": podcast.slug,
                            "title": podcast.title,
                            "description": podcast.description,
                            "rss_url": str(podcast.rss_url),
                        },
                    }
                    if not identity.is_remote:
                        podcasts = podcast_service.get_podcasts()
                        result["podcast_index"] = next(
                            (p.index for p in podcasts if str(p.rss_url) == str(podcast.rss_url)), 0
                        )
                else:
                    result = {"success": False, "error": "Failed to add podcast or podcast already exists"}

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "remove_podcast":
                podcast_id = arguments.get("podcast_id")
                if not podcast_id:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps({"success": False, "error": "Missing required parameter: podcast_id"}),
                        )
                    ]

                podcast_id = _pid(podcast_id)

                if identity.is_remote:
                    # Spec #78 Phase 2 — over the remote connector "remove"
                    # means unfollow. Deleting a shared podcast from one
                    # user's phone is never acceptable; delete stays local.
                    podcast = podcast_service.get_podcast(podcast_id)
                    if not podcast:
                        result = {"success": False, "error": f"Podcast not found: {podcast_id}"}
                    else:
                        try:
                            follower_service.unfollow(identity.user.id, podcast.id)
                            result = {"success": True, "message": f"Unfollowed: {podcast.title}"}
                        except NotFollowingError:
                            result = {"success": False, "error": f"You do not follow this podcast: {podcast.title}"}
                else:
                    success = podcast_service.remove_podcast(podcast_id)
                    if success:
                        result = {"success": True, "message": "Podcast removed successfully"}
                    else:
                        result = {"success": False, "error": f"Podcast not found: {podcast_id}"}

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "list_podcasts":
                # Spec #78 Phase 2 — remote callers see their follows (like the
                # web Podcasts page); admins may ask for everything. Rows carry
                # the corpus-global id + slug; the order-dependent numeric
                # index is stdio-only.
                if identity.is_remote and not (identity.is_admin and arguments.get("all")):
                    podcasts = _my_podcasts()
                else:
                    podcasts = podcast_service.get_podcasts()

                def _row(p):
                    row = {
                        "id": p.id,
                        "slug": p.slug,
                        "title": p.title,
                        "rss_url": p.rss_url,
                        "episodes_count": p.episodes_count,
                        "episodes_processed": p.episodes_processed,
                        "last_processed": p.last_processed.isoformat() if p.last_processed else None,
                    }
                    if not identity.is_remote:
                        row = {"index": p.index, **row}
                    return row

                result = {"podcasts": [_row(p) for p in podcasts]}

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "list_episodes":
                podcast_id = arguments.get("podcast_id")
                if not podcast_id:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps({"success": False, "error": "Missing required parameter: podcast_id"}),
                        )
                    ]

                podcast_id = _pid(podcast_id)

                limit = arguments.get("limit", 10)
                since_hours = arguments.get("since_hours")

                episodes = podcast_service.get_episodes(podcast_id, limit=limit, since_hours=since_hours)
                if episodes is None:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps({"success": False, "error": f"Podcast not found: {podcast_id}"}),
                        )
                    ]

                # Get podcast info
                podcast = podcast_service.get_podcast(podcast_id)

                # Spec #78 Phase 2 — the order-dependent podcast index is
                # stdio-only; remote callers get the global id + slug back.
                if identity.is_remote:
                    podcast_ref = {
                        "podcast_id": podcast.id if podcast else None,
                        "podcast_slug": podcast.slug if podcast else None,
                    }
                else:
                    podcast_ref = {"podcast_index": episodes[0].podcast_index if episodes else 0}
                result = {
                    "podcast_title": podcast.title if podcast else "Unknown",
                    **podcast_ref,
                    "episodes": [
                        {
                            "index": ep.episode_index,
                            "title": ep.title,
                            "pub_date": ep.pub_date.isoformat() if ep.pub_date else None,
                            "duration": ep.duration,
                            "state": ep.state,
                            "transcript_available": ep.transcript_available,
                            "summary_available": ep.summary_available,
                            **_episode_links(ep.podcast_slug, ep.slug, ep.audio_url),
                        }
                        for ep in episodes
                    ],
                }

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "get_status" and identity.is_remote and not identity.is_admin:
                # Spec #78 Phase 2 — the web /api/status this mirrors is
                # admin-gated, so a plain user gets counts over their own
                # follows and nothing system-wide (no storage path).
                mine = _my_podcasts()
                result = {
                    "podcasts_followed": len(mine),
                    "episodes_total": sum(p.episodes_count for p in mine),
                    "episodes_processed": sum(p.episodes_processed for p in mine),
                    "last_updated": now_utc().isoformat(),
                }

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "get_status":
                stats = stats_service.get_stats()

                result = {
                    "podcasts_tracked": stats.podcasts_tracked,
                    "episodes_total": stats.episodes_total,
                    "episodes_processed": stats.episodes_processed,
                    "episodes_unprocessed": stats.episodes_unprocessed,
                    "transcripts_available": stats.transcripts_available,
                    "audio_files_count": stats.audio_files_count,
                    "storage_path": stats.storage_path,
                    # Spec #66 — an entity backlog means find_mentions &co.
                    # are blind to those episodes; say so rather than let
                    # empty results read as "nobody mentioned it".
                    "entity_extraction": {
                        "available_on_this_host": stats.entity_extraction_available,
                        "episodes_skipped_unavailable": stats.episodes_entities_skipped_unavailable,
                        "episodes_linking_deferred": stats.episodes_entities_linking_deferred,
                        "by_status": stats.entity_extraction_by_status,
                    },
                    "last_updated": stats.last_updated.isoformat(),
                }

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "get_transcript":
                podcast_id = arguments.get("podcast_id")
                episode_id = arguments.get("episode_id")

                if not podcast_id or not episode_id:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {"success": False, "error": "Missing required parameters: podcast_id and episode_id"}
                            ),
                        )
                    ]

                podcast_id = _pid(podcast_id)
                episode_id = resolve_identifier(episode_id, allow_numeric_index=True)

                transcript_result = podcast_service.get_transcript(podcast_id, episode_id)

                if transcript_result is None:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": False,
                                    "error": f"Episode not found: podcast={podcast_id}, episode={episode_id}",
                                }
                            ),
                        )
                    ]

                # If transcript_type is None, it means transcript is not available
                if transcript_result.transcript_type is None:
                    return [
                        TextContent(
                            type="text", text=json.dumps({"success": False, "error": transcript_result.content})
                        )
                    ]

                # Return the transcript content directly (not JSON-encoded)
                return [
                    TextContent(type="text", text=transcript_result.content + _links_footer(podcast_id, episode_id))
                ]

            # Pipeline tools implementation
            elif name == "refresh_feeds":
                podcast_id = arguments.get("podcast_id")
                max_episodes = arguments.get("max_episodes")

                podcast_id = _pid(podcast_id)

                try:
                    result_obj = refresh_service.refresh(
                        podcast_id=podcast_id,
                        max_episodes=max_episodes,
                        max_episodes_per_podcast=max_episodes,
                        dry_run=False,
                    )

                    # Build episode list for response
                    episodes_discovered = []
                    for podcast, episodes in result_obj.episodes_by_podcast:
                        for ep in episodes:
                            episodes_discovered.append(
                                {
                                    "podcast_title": podcast.title,
                                    "episode_title": ep.title,
                                    "pub_date": ep.pub_date.isoformat() if ep.pub_date else None,
                                }
                            )

                    result = {
                        "success": True,
                        "message": f"Discovered {result_obj.total_episodes} new episode(s)",
                        "total_episodes": result_obj.total_episodes,
                        "episodes": episodes_discovered[:20],  # Limit response size
                        "next_step": "Run download_episodes to download the audio files",
                    }
                except ValueError as e:
                    # RefreshService documents ValueError as "podcast not found".
                    result = {"success": False, "error": _public_error(e, also_authored=(ValueError,))}

                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "download_episodes":
                podcast_id = arguments.get("podcast_id")
                max_episodes = arguments.get("max_episodes", 5)

                podcast_id = _pid(podcast_id)

                # Get episodes that need downloading
                episodes_to_download = feed_manager.get_episodes_to_download(storage_path)

                if not episodes_to_download:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": True,
                                    "message": "No episodes found that need downloading",
                                    "hint": "Run refresh_feeds first to discover new episodes",
                                }
                            ),
                        )
                    ]

                # Filter by podcast_id if specified
                if podcast_id:
                    podcast = podcast_service.get_podcast(podcast_id)
                    if not podcast:
                        return [
                            TextContent(
                                type="text",
                                text=json.dumps({"success": False, "error": f"Podcast not found: {podcast_id}"}),
                            )
                        ]
                    episodes_to_download = [
                        (p, eps) for p, eps in episodes_to_download if str(p.rss_url) == str(podcast.rss_url)
                    ]

                # Apply max_episodes limit
                all_episodes = []
                for podcast, episodes in episodes_to_download:
                    for ep in episodes:
                        all_episodes.append((podcast, ep))
                        if len(all_episodes) >= max_episodes:
                            break
                    if len(all_episodes) >= max_episodes:
                        break

                # Download episodes
                downloaded = []
                failed = []
                for podcast, episode in all_episodes:
                    try:
                        audio_path = audio_downloader.download_episode(episode, podcast)
                        if audio_path:
                            # Store the relative path (includes podcast subdirectory)
                            feed_manager.mark_episode_downloaded(str(podcast.rss_url), episode.external_id, audio_path)
                            downloaded.append({"podcast": podcast.title, "episode": episode.title})
                        else:
                            failed.append(
                                {"podcast": podcast.title, "episode": episode.title, "error": "Download failed"}
                            )
                    except Exception as e:
                        failed.append(
                            {"podcast": podcast.title, "episode": episode.title, "error": _public_error(e, episode)}
                        )

                result = {
                    "success": True,
                    "message": f"Downloaded {len(downloaded)} episode(s)",
                    "downloaded": downloaded,
                    "failed": failed if failed else None,
                    "next_step": "Run downsample_audio to prepare for transcription",
                }
                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "downsample_audio":
                podcast_id = arguments.get("podcast_id")
                max_episodes = arguments.get("max_episodes", 5)

                podcast_id = _pid(podcast_id)

                # Get episodes that need downsampling
                episodes_to_downsample = feed_manager.get_episodes_to_downsample(storage_path)

                if not episodes_to_downsample:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": True,
                                    "message": "No episodes found that need downsampling",
                                    "hint": "Run download_episodes first",
                                }
                            ),
                        )
                    ]

                # Filter by podcast_id if specified
                if podcast_id:
                    podcast = podcast_service.get_podcast(podcast_id)
                    if not podcast:
                        return [
                            TextContent(
                                type="text",
                                text=json.dumps({"success": False, "error": f"Podcast not found: {podcast_id}"}),
                            )
                        ]
                    episodes_to_downsample = [
                        (p, eps) for p, eps in episodes_to_downsample if str(p.rss_url) == str(podcast.rss_url)
                    ]

                # Apply max_episodes limit
                all_episodes = []
                for podcast, episodes in episodes_to_downsample:
                    for ep in episodes:
                        all_episodes.append((podcast, ep))
                        if len(all_episodes) >= max_episodes:
                            break
                    if len(all_episodes) >= max_episodes:
                        break

                # Downsample episodes
                downsampled = []
                failed = []
                for podcast, episode in all_episodes:
                    try:
                        original_audio_file = path_manager.original_audio_file(episode.audio_path)
                        if not original_audio_file.exists():
                            failed.append(
                                {"podcast": podcast.title, "episode": episode.title, "error": "Audio file not found"}
                            )
                            continue

                        downsampled_path = audio_preprocessor.downsample_audio(
                            str(original_audio_file), str(path_manager.downsampled_audio_dir())
                        )

                        if downsampled_path:
                            downsampled_filename = Path(downsampled_path).name
                            feed_manager.mark_episode_downsampled(
                                str(podcast.rss_url), episode.external_id, downsampled_filename
                            )
                            downsampled.append({"podcast": podcast.title, "episode": episode.title})
                        else:
                            failed.append(
                                {"podcast": podcast.title, "episode": episode.title, "error": "Downsampling failed"}
                            )
                    except Exception as e:
                        failed.append(
                            {"podcast": podcast.title, "episode": episode.title, "error": _public_error(e, episode)}
                        )

                result = {
                    "success": True,
                    "message": f"Downsampled {len(downsampled)} episode(s)",
                    "downsampled": downsampled,
                    "failed": failed if failed else None,
                    "next_step": "Run transcribe_episodes to create transcripts",
                }
                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "transcribe_episodes":
                podcast_id = arguments.get("podcast_id")
                max_episodes = arguments.get("max_episodes", 1)

                podcast_id = _pid(podcast_id)

                # Get episodes that need transcription (downloaded/downsampled but not transcribed)
                episodes_to_transcribe = feed_manager.get_downloaded_episodes(storage_path)

                if not episodes_to_transcribe:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": True,
                                    "message": "No episodes found that need transcription",
                                    "hint": "Run downsample_audio first",
                                }
                            ),
                        )
                    ]

                # Filter by podcast_id if specified
                if podcast_id:
                    podcast = podcast_service.get_podcast(podcast_id)
                    if not podcast:
                        return [
                            TextContent(
                                type="text",
                                text=json.dumps({"success": False, "error": f"Podcast not found: {podcast_id}"}),
                            )
                        ]
                    episodes_to_transcribe = [
                        (p, ep) for p, ep in episodes_to_transcribe if str(p.rss_url) == str(podcast.rss_url)
                    ]

                # Apply max_episodes limit
                episodes_to_transcribe = episodes_to_transcribe[:max_episodes]

                # Initialize transcriber based on config
                transcriber = _get_transcriber(config, pending_ops_repository=pending_ops_repository)
                if transcriber is None:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {"success": False, "error": "Transcription not configured. Check your .env settings."}
                            ),
                        )
                    ]

                # Transcribe episodes
                transcribed = []
                failed = []
                for podcast, episode in episodes_to_transcribe:
                    try:
                        # Only use downsampled audio
                        if not episode.downsampled_audio_path:
                            failed.append(
                                {
                                    "podcast": podcast.title,
                                    "episode": episode.title,
                                    "error": "No downsampled audio available",
                                }
                            )
                            continue

                        audio_file = path_manager.downsampled_audio_file(episode.downsampled_audio_path)
                        if not audio_file.exists():
                            failed.append(
                                {"podcast": podcast.title, "episode": episode.title, "error": "Audio file not found"}
                            )
                            continue

                        # Determine output path using podcast subdirectory structure
                        # Downsampled audio path is in format: pod-slug/episode-slug_hash.wav
                        path_parts = Path(episode.downsampled_audio_path).parts
                        if len(path_parts) >= 2:
                            podcast_subdir = path_parts[0]
                        else:
                            podcast_subdir = podcast.slug

                        # Create podcast subdirectory for raw transcripts
                        transcript_dir = path_manager.raw_transcripts_dir() / podcast_subdir
                        transcript_dir.mkdir(parents=True, exist_ok=True)

                        transcript_filename = f"{audio_file.stem}_transcript.json"
                        output_path = str(transcript_dir / transcript_filename)
                        output_db_path = f"{podcast_subdir}/{transcript_filename}"

                        from ..core.task_handlers import _transcript_to_json, convert_language_for_transcriber

                        episode_language = convert_language_for_transcriber(
                            podcast.language, config.transcription_provider
                        )

                        transcript_data = transcriber.transcribe_audio(
                            str(audio_file),
                            options=TranscribeOptions(language=episode_language),
                        )

                        if transcript_data:
                            # Spec #35 — persist via FileStorage.
                            config.file_storage.write_text(
                                path_manager.to_relative(Path(output_path)),
                                _transcript_to_json(transcript_data),
                            )
                            feed_manager.mark_episode_processed(
                                str(podcast.rss_url), episode.external_id, raw_transcript_path=output_db_path
                            )
                            transcribed.append({"podcast": podcast.title, "episode": episode.title})
                        else:
                            failed.append(
                                {"podcast": podcast.title, "episode": episode.title, "error": "Transcription failed"}
                            )
                    except Exception as e:
                        failed.append(
                            {"podcast": podcast.title, "episode": episode.title, "error": _public_error(e, episode)}
                        )

                result = {
                    "success": True,
                    "message": f"Transcribed {len(transcribed)} episode(s)",
                    "transcribed": transcribed,
                    "failed": failed if failed else None,
                    "next_step": "Run clean_transcripts for better readability",
                }
                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "clean_transcripts":
                podcast_id = arguments.get("podcast_id")
                max_episodes = arguments.get("max_episodes", 1)

                podcast_id = _pid(podcast_id)

                # Find transcripts that need cleaning
                podcasts = feed_manager.list_podcasts()
                transcripts_to_clean = []

                for podcast in podcasts:
                    # Filter by podcast_id if specified
                    if podcast_id:
                        target_podcast = podcast_service.get_podcast(podcast_id)
                        if not target_podcast or str(podcast.rss_url) != str(target_podcast.rss_url):
                            continue

                    for episode in podcast.episodes:
                        if episode.raw_transcript_path:
                            transcript_path = path_manager.raw_transcript_file(episode.raw_transcript_path)
                            if not transcript_path.exists():
                                continue

                            # Check if clean transcript already exists
                            clean_exists = False
                            if episode.clean_transcript_path:
                                clean_path = path_manager.clean_transcript_file(episode.clean_transcript_path)
                                clean_exists = clean_path.exists()

                            if not clean_exists:
                                transcripts_to_clean.append((podcast, episode, transcript_path))

                if not transcripts_to_clean:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": True,
                                    "message": "No transcripts found that need cleaning",
                                    "hint": "Run transcribe_episodes first",
                                }
                            ),
                        )
                    ]

                # Apply max_episodes limit
                transcripts_to_clean = transcripts_to_clean[:max_episodes]

                # Initialize cleaning processor
                cleaning_processor = _get_cleaning_processor(config)
                if cleaning_processor is None:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {"success": False, "error": "LLM not configured. Check your .env settings."}
                            ),
                        )
                    ]

                # Clean transcripts
                cleaned = []
                failed = []
                for podcast, episode, transcript_path in transcripts_to_clean:
                    try:
                        with open(transcript_path, "r", encoding="utf-8") as f:
                            transcript_data = json.load(f)

                        # Generate output path using podcast subdirectory structure
                        base_name = transcript_path.stem
                        if base_name.endswith("_transcript"):
                            base_name = base_name[: -len("_transcript")]

                        # Extract episode_slug_hash from base_name (format: podcast-slug_episode-slug_hash)
                        # We want just episode-slug_hash for the filename
                        parts = base_name.split("_")
                        if len(parts) >= 3:
                            episode_slug_hash = "_".join(parts[1:])  # episode-slug_hash
                        else:
                            episode_slug_hash = base_name

                        # Create podcast subdirectory
                        podcast_subdir = path_manager.clean_transcripts_dir() / podcast.slug
                        podcast_subdir.mkdir(parents=True, exist_ok=True)

                        cleaned_filename = f"{episode_slug_hash}_cleaned.md"
                        cleaned_path = podcast_subdir / cleaned_filename

                        # Database stores relative path: {podcast_slug}/{filename}
                        clean_transcript_db_path = f"{podcast.slug}/{cleaned_filename}"

                        result_data = cleaning_processor.clean_transcript(
                            transcript_data=transcript_data,
                            podcast_title=podcast.title,
                            podcast_description=podcast.description,
                            episode_title=episode.title,
                            episode_description=episode.description,
                            podcast_slug=podcast.slug,
                            episode_slug=episode.slug,
                            output_path=str(cleaned_path),
                            path_manager=path_manager,
                            language=podcast.language,
                        )

                        if result_data:
                            # Segmented pipeline writes a JSON sidecar; persist
                            # its path so the UI can find structured segments.
                            clean_transcript_json_db_path = None
                            if result_data.get("cleaned_json_path"):
                                json_filename = f"{Path(cleaned_filename).stem}.json"
                                clean_transcript_json_db_path = f"{podcast.slug}/{json_filename}"
                            feed_manager.mark_episode_processed(
                                str(podcast.rss_url),
                                episode.external_id,
                                raw_transcript_path=transcript_path.name,
                                clean_transcript_path=clean_transcript_db_path,
                                clean_transcript_json_path=clean_transcript_json_db_path,
                            )
                            cleaned.append(
                                {
                                    "podcast": podcast.title,
                                    "episode": episode.title,
                                    "corrections": len(result_data.get("corrections", [])),
                                    "speakers": len(result_data.get("speaker_mapping", {})),
                                }
                            )
                        else:
                            failed.append(
                                {"podcast": podcast.title, "episode": episode.title, "error": "Cleaning failed"}
                            )
                    except Exception as e:
                        failed.append(
                            {"podcast": podcast.title, "episode": episode.title, "error": _public_error(e, episode)}
                        )

                result = {
                    "success": True,
                    "message": f"Cleaned {len(cleaned)} transcript(s)",
                    "cleaned": cleaned,
                    "failed": failed if failed else None,
                    "complete": "Transcripts are now ready! Use get_transcript to read them.",
                }
                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "process_episode":
                podcast_id = arguments.get("podcast_id")
                episode_id = arguments.get("episode_id")

                if not podcast_id or not episode_id:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {"success": False, "error": "Missing required parameters: podcast_id and episode_id"}
                            ),
                        )
                    ]

                podcast_id = _pid(podcast_id)
                episode_id = resolve_identifier(episode_id, allow_numeric_index=True)

                # Get the episode
                podcast = podcast_service.get_podcast(podcast_id)
                if not podcast:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps({"success": False, "error": f"Podcast not found: {podcast_id}"}),
                        )
                    ]

                episode = podcast_service.get_episode(podcast_id, episode_id)
                if not episode:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps({"success": False, "error": f"Episode not found: {episode_id}"}),
                        )
                    ]

                steps_completed = []
                current_step = None

                try:
                    # Step 1: Download if needed
                    if not episode.audio_path:
                        current_step = "download"
                        audio_path = audio_downloader.download_episode(episode, podcast)
                        if audio_path:
                            # Store the relative path (includes podcast subdirectory)
                            feed_manager.mark_episode_downloaded(str(podcast.rss_url), episode.external_id, audio_path)
                            episode.audio_path = audio_path
                            steps_completed.append("download")
                        else:
                            return [
                                TextContent(
                                    type="text",
                                    text=json.dumps(
                                        {
                                            "success": False,
                                            "error": "Download failed",
                                            "steps_completed": steps_completed,
                                        }
                                    ),
                                )
                            ]
                    else:
                        steps_completed.append("download (already done)")

                    # Step 2: Downsample if needed
                    if not episode.downsampled_audio_path:
                        current_step = "downsample"
                        original_audio_file = path_manager.original_audio_file(episode.audio_path)
                        downsampled_path = audio_preprocessor.downsample_audio(
                            str(original_audio_file), str(path_manager.downsampled_audio_dir())
                        )
                        if downsampled_path:
                            downsampled_filename = Path(downsampled_path).name
                            feed_manager.mark_episode_downsampled(
                                str(podcast.rss_url), episode.external_id, downsampled_filename
                            )
                            episode.downsampled_audio_path = downsampled_filename
                            steps_completed.append("downsample")
                        else:
                            return [
                                TextContent(
                                    type="text",
                                    text=json.dumps(
                                        {
                                            "success": False,
                                            "error": "Downsampling failed",
                                            "steps_completed": steps_completed,
                                        }
                                    ),
                                )
                            ]
                    else:
                        steps_completed.append("downsample (already done)")

                    # Step 3: Transcribe if needed
                    if not episode.raw_transcript_path:
                        current_step = "transcribe"
                        transcriber = _get_transcriber(config, pending_ops_repository=pending_ops_repository)
                        if transcriber is None:
                            return [
                                TextContent(
                                    type="text",
                                    text=json.dumps(
                                        {
                                            "success": False,
                                            "error": "Transcriber not configured",
                                            "steps_completed": steps_completed,
                                        }
                                    ),
                                )
                            ]

                        audio_file = path_manager.downsampled_audio_file(episode.downsampled_audio_path)

                        # Determine output path using podcast subdirectory structure
                        path_parts = Path(episode.downsampled_audio_path).parts
                        if len(path_parts) >= 2:
                            podcast_subdir = path_parts[0]
                        else:
                            podcast_subdir = podcast.slug

                        transcript_dir = path_manager.raw_transcripts_dir() / podcast_subdir
                        transcript_dir.mkdir(parents=True, exist_ok=True)

                        transcript_filename = f"{audio_file.stem}_transcript.json"
                        output_path = str(transcript_dir / transcript_filename)
                        output_db_path = f"{podcast_subdir}/{transcript_filename}"

                        from ..core.task_handlers import _transcript_to_json, convert_language_for_transcriber

                        episode_language = convert_language_for_transcriber(
                            podcast.language, config.transcription_provider
                        )

                        transcript_data = transcriber.transcribe_audio(
                            str(audio_file),
                            options=TranscribeOptions(language=episode_language),
                        )
                        if transcript_data:
                            # Spec #35 — persist via FileStorage.
                            config.file_storage.write_text(
                                path_manager.to_relative(Path(output_path)),
                                _transcript_to_json(transcript_data),
                            )
                            feed_manager.mark_episode_processed(
                                str(podcast.rss_url), episode.external_id, raw_transcript_path=output_db_path
                            )
                            episode.raw_transcript_path = output_db_path
                            steps_completed.append("transcribe")
                        else:
                            return [
                                TextContent(
                                    type="text",
                                    text=json.dumps(
                                        {
                                            "success": False,
                                            "error": "Transcription failed",
                                            "steps_completed": steps_completed,
                                        }
                                    ),
                                )
                            ]
                    else:
                        steps_completed.append("transcribe (already done)")

                    # Step 4: Clean if needed
                    if not episode.clean_transcript_path:
                        current_step = "clean"
                        cleaning_processor = _get_cleaning_processor(config)
                        if cleaning_processor is None:
                            return [
                                TextContent(
                                    type="text",
                                    text=json.dumps(
                                        {
                                            "success": False,
                                            "error": "LLM not configured",
                                            "steps_completed": steps_completed,
                                        }
                                    ),
                                )
                            ]

                        transcript_path = path_manager.raw_transcript_file(episode.raw_transcript_path)

                        with open(transcript_path, "r", encoding="utf-8") as f:
                            transcript_data = json.load(f)

                        base_name = transcript_path.stem
                        if base_name.endswith("_transcript"):
                            base_name = base_name[: -len("_transcript")]
                        cleaned_filename = f"{base_name}_cleaned.md"

                        # Create podcast subdirectory for clean transcripts
                        podcast_subdir = path_manager.clean_transcripts_dir() / podcast.slug
                        podcast_subdir.mkdir(parents=True, exist_ok=True)
                        cleaned_path = podcast_subdir / cleaned_filename

                        # Database stores relative path: {podcast_slug}/{filename}
                        clean_transcript_db_path = f"{podcast.slug}/{cleaned_filename}"

                        result_data = cleaning_processor.clean_transcript(
                            transcript_data=transcript_data,
                            podcast_title=podcast.title,
                            podcast_description=podcast.description,
                            episode_title=episode.title,
                            episode_description=episode.description,
                            podcast_slug=podcast.slug,
                            episode_slug=episode.slug,
                            output_path=str(cleaned_path),
                            path_manager=path_manager,
                            language=podcast.language,
                        )

                        if result_data:
                            # Persist the segmented-JSON sidecar path when the
                            # segmented pipeline wrote one.
                            clean_transcript_json_db_path = None
                            if result_data.get("cleaned_json_path"):
                                json_filename = f"{Path(cleaned_filename).stem}.json"
                                clean_transcript_json_db_path = f"{podcast.slug}/{json_filename}"
                            feed_manager.mark_episode_processed(
                                str(podcast.rss_url),
                                episode.external_id,
                                raw_transcript_path=episode.raw_transcript_path,
                                clean_transcript_path=clean_transcript_db_path,
                                clean_transcript_json_path=clean_transcript_json_db_path,
                            )
                            steps_completed.append("clean")
                        else:
                            return [
                                TextContent(
                                    type="text",
                                    text=json.dumps(
                                        {
                                            "success": False,
                                            "error": "Cleaning failed",
                                            "steps_completed": steps_completed,
                                        }
                                    ),
                                )
                            ]
                    else:
                        steps_completed.append("clean (already done)")

                    result = {
                        "success": True,
                        "message": f"Episode processed: {episode.title}",
                        "podcast": podcast.title,
                        "episode": episode.title,
                        "steps_completed": steps_completed,
                        "transcript_ready": True,
                    }
                    return [TextContent(type="text", text=json.dumps(result, indent=2))]

                except Exception as e:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": False,
                                    "error": f"Failed at step '{current_step}': {_public_error(e)}",
                                    "steps_completed": steps_completed,
                                }
                            ),
                        )
                    ]

            elif name == "summarize_episodes":
                podcast_id = arguments.get("podcast_id")
                max_episodes = arguments.get("max_episodes", 1)

                podcast_id = _pid(podcast_id)

                # Find cleaned transcripts that need summarizing
                podcasts = feed_manager.list_podcasts()
                transcripts_to_summarize = []

                for podcast in podcasts:
                    # Filter by podcast_id if specified
                    if podcast_id:
                        target_podcast = podcast_service.get_podcast(podcast_id)
                        if not target_podcast or str(podcast.rss_url) != str(target_podcast.rss_url):
                            continue

                    for episode in podcast.episodes:
                        if episode.clean_transcript_path:
                            clean_path = path_manager.clean_transcript_file(episode.clean_transcript_path)
                            if not clean_path.exists():
                                continue

                            # Check if summary already exists
                            summary_exists = False
                            if episode.summary_path:
                                summary_path = path_manager.summary_file(episode.summary_path)
                                summary_exists = summary_path.exists()

                            if not summary_exists:
                                transcripts_to_summarize.append((podcast, episode, clean_path))

                if not transcripts_to_summarize:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": True,
                                    "message": "No transcripts found that need summarizing",
                                    "hint": "Run clean_transcripts first",
                                }
                            ),
                        )
                    ]

                # Apply max_episodes limit
                transcripts_to_summarize = transcripts_to_summarize[:max_episodes]

                # Initialize summarizer
                summarizer = _get_summarizer(config)
                if summarizer is None:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {"success": False, "error": "LLM not configured. Check your .env settings."}
                            ),
                        )
                    ]

                # Summarize transcripts
                from ..core.post_processor import EpisodeMetadata

                summarized = []
                failed = []
                for podcast, episode, clean_path in transcripts_to_summarize:
                    try:
                        with open(clean_path, "r", encoding="utf-8") as f:
                            transcript_text = f.read()

                        # Generate output filename
                        base_name = clean_path.stem
                        if base_name.endswith("_cleaned"):
                            base_name = base_name[: -len("_cleaned")]
                        summary_filename = f"{base_name}_summary.md"
                        summary_path = path_manager.summaries_dir() / summary_filename

                        # Create metadata for accurate summary
                        metadata = EpisodeMetadata(
                            title=episode.title,
                            pub_date=episode.pub_date,
                            duration_seconds=episode.duration,
                            podcast_title=podcast.title,
                            language=podcast.language,
                            episode_id=episode.id,
                        )
                        from ..core.summary_artifacts import write_summary_manifest
                        from ..core.summary_profiles import resolve_summary_profile

                        profile = resolve_summary_profile(podcast).profile
                        summary_text = summarizer.summarize(transcript_text, metadata=metadata, profile=profile)
                        # Spec #35 — persist via the configured FileStorage backend
                        summary_key = path_manager.to_relative(summary_path)
                        config.file_storage.write_text(summary_key, summary_text)

                        write_summary_manifest(
                            config.file_storage,
                            summary_key=summary_key,
                            summary_content=summary_text,
                            canonical_language=podcast.language,
                            profile=profile,
                        )

                        # Update feed manager
                        feed_manager.mark_episode_processed(
                            str(podcast.rss_url),
                            episode.external_id,
                            summary_path=summary_filename,
                        )
                        summarized.append({"podcast": podcast.title, "episode": episode.title})
                    except Exception as e:
                        failed.append(
                            {"podcast": podcast.title, "episode": episode.title, "error": _public_error(e, episode)}
                        )

                result = {
                    "success": True,
                    "message": f"Summarized {len(summarized)} episode(s)",
                    "summarized": summarized,
                    "failed": failed if failed else None,
                    "complete": "Summaries are now ready! Use get_summary to read them.",
                }
                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            elif name == "get_summary":
                podcast_id = arguments.get("podcast_id")
                episode_id = arguments.get("episode_id")

                if not podcast_id or not episode_id:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {"success": False, "error": "Missing required parameters: podcast_id and episode_id"}
                            ),
                        )
                    ]

                podcast_id = _pid(podcast_id)
                episode_id = resolve_identifier(episode_id, allow_numeric_index=True)

                summary = podcast_service.get_summary(podcast_id, episode_id)

                if summary is None:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": False,
                                    "error": f"Episode not found: podcast={podcast_id}, episode={episode_id}",
                                }
                            ),
                        )
                    ]

                # If summary starts with "N/A", it means it's not available
                if summary.startswith("N/A"):
                    return [TextContent(type="text", text=json.dumps({"success": False, "error": summary}))]

                # Return the summary content directly (not JSON-encoded)
                return [TextContent(type="text", text=summary + _links_footer(podcast_id, episode_id))]

            # Spec #28 §1.8 — try the entity-tool dispatcher before
            # falling through to "unknown tool". Returns ``None`` when
            # ``name`` isn't an entity tool, in which case we fall
            # through to the unknown-tool error path.
            #
            # The entity tools filter on the podcast's uuid in SQL, but their
            # schemas accept any podcast identifier like every other tool.
            # Resolve it here, through the same resolver, so a slug works and
            # an unknown podcast is a clean "not found" rather than whatever
            # the database makes of a non-uuid.
            if arguments.get("podcast_id") and name in ENTITY_TOOL_NAMES:
                entity_podcast = podcast_service.get_podcast(_pid(arguments["podcast_id"]))
                if entity_podcast is None:
                    error = f"Podcast not found: {arguments['podcast_id']}"
                    return [TextContent(type="text", text=json.dumps({"success": False, "error": error}))]
                arguments = {**arguments, "podcast_id": entity_podcast.id}
            entity_response = dispatch_entity_tool(name, arguments, entity_repository, base_url=config.public_base_url)
            if entity_response is not None:
                return entity_response

            if name in ANALYTICS_TOOL_NAMES:
                return dispatch_analytics_tool(
                    name, arguments, identity, service=analytics_service, cache=analytics_cache
                )

            if name in INBOX_TOOL_NAMES:
                # Spec #112 — whose inbox: the connector's user; on stdio the
                # default user in single-user mode (the add_podcast parity).
                # Multi-user stdio has no caller to deliver to.
                if identity.is_remote:
                    inbox_user_id = identity.user.id
                elif not config.multi_user:
                    inbox_user_id = _auth_service().get_or_create_default_user().id
                else:
                    error = f"{name} needs a signed-in user; use the remote connector on a multi-user instance."
                    return [TextContent(type="text", text=json.dumps({"success": False, "error": error}))]
                return dispatch_inbox_tool(
                    name,
                    arguments,
                    user_id=inbox_user_id,
                    import_service=import_service,
                    inbox_service=inbox_service,
                    inbox_repository=repos.inbox,
                    podcast_repository=repository,
                    base_url=config.public_base_url,
                )

            if name in {"search_corpus"}:
                search_response = dispatch_search_tool(
                    name,
                    arguments,
                    search_backend=search_backend,
                    podcast_repository=repository,
                    base_url=config.public_base_url,
                )
                if search_response is not None:
                    return search_response

            logger.error(f"Unknown tool: {name}")
            return [TextContent(type="text", text=json.dumps({"success": False, "error": f"Unknown tool: {name}"}))]

        except Exception as e:
            # The catch-all for every tool. Nothing reaches the client from
            # here except authored messages and a logged reference id.
            return [TextContent(type="text", text=json.dumps({"success": False, "error": _public_error(e)}))]

    register_tools(server, list_tools=list_tools, call_tool=call_tool, on_tool_called=on_tool_called)


def _get_transcriber(config, pending_ops_repository=None):
    """
    Initialize and return a transcriber based on config settings.

    Thin wrapper around the shared transcriber factory. MCP keeps the
    `None`-on-failure contract so tool handlers can return JSON error
    responses instead of crashing stdout (which carries JSON-RPC).

    ``pending_ops_repository`` (spec #40) is optional only because
    backfilled call paths in this module construct the transcriber
    without it — once those are threaded, this can become required.
    """
    from ..core.transcriber_factory import create_transcriber

    try:
        return create_transcriber(config, pending_ops_repository=pending_ops_repository)
    except Exception as e:
        logger.error(f"Failed to initialize transcriber: {e}")
        return None


def _get_cleaning_processor(config):
    """
    Initialize and return a transcript cleaning processor based on config settings.

    Args:
        config: Configuration object

    Returns:
        TranscriptCleaningProcessor instance or None if not configured
    """
    try:
        from ..core.llm_provider import create_llm_provider
        from ..core.transcript_cleaning_processor import TranscriptCleaningProcessor

        llm_provider = create_llm_provider(
            provider_type=config.llm_provider,
            openai_api_key=config.openai_api_key,
            openai_model=config.openai_model,
            openai_reasoning_effort=config.openai_reasoning_effort,
            ollama_base_url=config.ollama_base_url,
            ollama_model=config.ollama_model,
            gemini_api_key=config.gemini_api_key,
            gemini_model=config.gemini_model,
            gemini_thinking_level=config.gemini_thinking_level,
            anthropic_api_key=config.anthropic_api_key,
            anthropic_model=config.anthropic_model,
            mistral_api_key=config.mistral_api_key,
            mistral_model=config.mistral_model,
        )
        return TranscriptCleaningProcessor(llm_provider)
    except Exception as e:
        logger.error(f"Failed to initialize cleaning processor: {e}")
        return None


def _get_summarizer(config):
    """
    Initialize and return a transcript summarizer based on config settings.

    Args:
        config: Configuration object

    Returns:
        TranscriptSummarizer instance or None if not configured
    """
    try:
        from ..core.llm_provider import create_llm_provider
        from ..core.post_processor import TranscriptSummarizer

        llm_provider = create_llm_provider(
            provider_type=config.llm_provider,
            openai_api_key=config.openai_api_key,
            openai_model=config.openai_model,
            openai_reasoning_effort=config.openai_reasoning_effort,
            ollama_base_url=config.ollama_base_url,
            ollama_model=config.ollama_model,
            gemini_api_key=config.gemini_api_key,
            gemini_model=config.gemini_model,
            gemini_thinking_level=config.gemini_thinking_level,
            anthropic_api_key=config.anthropic_api_key,
            anthropic_model=config.anthropic_model,
            mistral_api_key=config.mistral_api_key,
            mistral_model=config.mistral_model,
        )
        return TranscriptSummarizer(llm_provider)
    except Exception as e:
        logger.error(f"Failed to initialize summarizer: {e}")
        return None
