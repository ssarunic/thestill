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
MCP Resources - Read-only data access

Provides MCP resources for podcasts, episodes, and transcripts.
"""

import json
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import unquote

import anyio
from mcp.server import Server
from mcp.types import Resource, TextContent
from structlog import get_logger

from ..services import PodcastService
from ..utils.config import Config, load_config
from ..utils.path_manager import PathManager
from .errors import McpUserError, public_error_message
from .identity import McpIdentity, remote_call_limiter, require_authenticated
from .registration import register_resources
from .utils import parse_thestill_uri

logger = get_logger(__name__)


def setup_resources(server: Server, storage_path: str, config: Optional[Config] = None):
    """
    Set up all MCP resources for the server.

    Args:
        server: MCP server instance
        storage_path: Path to data storage
        config: the caller's Config (web server); None = load it (stdio).
    """
    config = config or load_config()
    expose_error_detail = config.environment == "development"

    # Initialize shared components
    path_manager = PathManager(storage_path)
    # Spec #44 — backend-resolved through the factory.
    from ..repositories.factory import make_repositories

    repos = make_repositories(config)
    repository = repos.podcast
    # Spec #110 — the transcript resource serves the edited transcript.
    podcast_service = PodcastService(
        storage_path, repository, path_manager, file_storage=config.file_storage, transcript_edits=repos.transcript_edit
    )

    async def list_resources(identity: McpIdentity) -> list[Resource]:
        """
        List available resources.

        Returns base resource templates that clients can use.
        """
        logger.debug("Listing available resources")
        return [
            Resource(
                uri="thestill://podcasts/{podcast_id}",
                name="Podcast metadata",
                description="Get podcast information by index (1, 2, 3...) or RSS URL",
                mime_type="application/json",
            ),
            Resource(
                uri="thestill://podcasts/{podcast_id}/episodes/{episode_id}",
                name="Episode metadata",
                description="Get episode information by podcast and episode ID",
                mime_type="application/json",
            ),
            Resource(
                uri="thestill://podcasts/{podcast_id}/episodes/{episode_id}/transcript",
                name="Episode transcript",
                description="Get cleaned transcript in Markdown format",
                mime_type="text/markdown",
            ),
            Resource(
                uri="thestill://podcasts/{podcast_id}/episodes/{episode_id}/audio",
                name="Episode audio reference",
                description="Get audio file URL and metadata",
                mime_type="application/json",
            ),
            Resource(
                uri="thestill://podcasts/{podcast_id}/episodes/{episode_id}/summary",
                name="Episode summary",
                description="Get comprehensive episode summary with executive summary, quotes, and analysis",
                mime_type="text/markdown",
            ),
        ]

    async def read_resource(uri: str, identity: McpIdentity) -> str:
        """
        Read a resource by URI.

        Args:
            uri: Resource URI (thestill://podcasts/...)

        Returns:
            Resource content as string
        """
        # Spec #78 Phase 2 — resources follow the same identifier rule as
        # tools: corpus-global ids over the remote connector, legacy
        # numeric index only on stdio. Reads themselves are corpus-wide
        # for any *authenticated* caller (web parity), so there is no
        # scope table, but an HTTP request that lost its identity fails
        # closed. Remote reads (file I/O) run off the event loop.
        try:
            if identity.is_remote:
                require_authenticated(identity)
                return await anyio.to_thread.run_sync(
                    _read_resource_sync, uri, identity, limiter=remote_call_limiter(server)
                )
            return _read_resource_sync(uri, identity)
        except Exception as exc:  # pylint: disable=broad-except
            # Authored failures ("Podcast not found: …") pass through
            # unchanged; anything else is logged and replaced (see
            # mcp/errors.py). Either way the adapter gets an McpUserError,
            # the one type it reports with its message.
            message = public_error_message(exc, operation="resources/read", expose_detail=expose_error_detail, uri=uri)
            raise McpUserError(message) from None

    def _read_resource_sync(uri: str, identity: McpIdentity) -> str:
        logger.info(f"Reading resource: {uri}")

        # Parse the thestill:// URI
        try:
            parsed = parse_thestill_uri(uri, allow_numeric_ids=not identity.is_remote)
            resource_type = parsed["resource"]
            podcast_id = parsed["podcast_id"]
            episode_id = parsed.get("episode_id")

            logger.debug(f"Parsed URI: resource={resource_type}, podcast={podcast_id}, episode={episode_id}")

        except McpUserError as e:
            logger.error(f"Invalid URI: {uri} - {e}")
            raise McpUserError(f"Invalid URI: {uri}. {str(e)}")

        # Handle podcast resource
        if resource_type == "podcast":
            podcast = podcast_service.get_podcast(podcast_id)
            if not podcast:
                logger.warning(f"Podcast not found: {podcast_id}")
                raise McpUserError(f"Podcast not found: {podcast_id}")

            # Get podcast index
            podcasts = podcast_service.get_podcasts()
            podcast_index = next((p.index for p in podcasts if str(p.rss_url) == str(podcast.rss_url)), 0)

            # Build response
            result = {
                "index": podcast_index,
                "title": podcast.title,
                "description": podcast.description,
                "rss_url": str(podcast.rss_url),
                "last_processed": podcast.last_processed.isoformat() if podcast.last_processed else None,
                "episodes_count": len(podcast.episodes),
                "episodes_processed": sum(1 for ep in podcast.episodes if ep.state.value == "cleaned"),
            }

            return json.dumps(result, indent=2)

        # Handle episode resource
        elif resource_type == "episode":
            episode = podcast_service.get_episode(podcast_id, episode_id)
            if not episode:
                logger.warning(f"Episode not found: {podcast_id}/{episode_id}")
                raise McpUserError(f"Episode not found: {podcast_id}/{episode_id}")

            # Get indices
            podcasts = podcast_service.get_podcasts()
            podcast = podcast_service.get_podcast(podcast_id)
            if not podcast:
                raise McpUserError(f"Podcast not found: {podcast_id}")

            podcast_index = next((p.index for p in podcasts if str(p.rss_url) == str(podcast.rss_url)), 0)

            # Get episode index (latest = 1, second latest = 2, etc.)
            # An RSS entry without a <pubDate> has pub_date=None; sort it
            # oldest rather than comparing None/str against a datetime.
            sorted_episodes = sorted(
                podcast.episodes,
                key=lambda ep: ep.pub_date or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )
            episode_index = next(
                (idx for idx, ep in enumerate(sorted_episodes, start=1) if ep.external_id == episode.external_id), 0
            )

            # Build response
            from pathlib import Path

            storage_path = Path(podcast_service.storage_path)
            result = {
                "podcast_index": podcast_index,
                "episode_index": episode_index,
                "title": episode.title,
                "description": episode.description,
                "pub_date": episode.pub_date.isoformat() if episode.pub_date else None,
                "duration": episode.duration,
                "external_id": episode.external_id,
                "state": episode.state.value,
                "audio_url": str(episode.audio_url),
                "transcript_available": bool(
                    episode.raw_transcript_path
                    and (storage_path / "raw_transcripts" / episode.raw_transcript_path).exists()
                ),
                "clean_transcript_available": bool(
                    episode.clean_transcript_path
                    and (storage_path / "clean_transcripts" / episode.clean_transcript_path).exists()
                ),
                "summary_available": bool(
                    episode.summary_path and (storage_path / "summaries" / episode.summary_path).exists()
                ),
            }

            return json.dumps(result, indent=2)

        # Handle transcript resource
        elif resource_type == "transcript":
            transcript = podcast_service.get_transcript(podcast_id, episode_id)
            if transcript is None:
                logger.warning(f"Episode not found for transcript: {podcast_id}/{episode_id}")
                raise McpUserError(f"Episode not found: {podcast_id}/{episode_id}")

            return transcript.content

        # Handle audio resource
        elif resource_type == "audio":
            episode = podcast_service.get_episode(podcast_id, episode_id)
            if not episode:
                logger.warning(f"Episode not found for audio: {podcast_id}/{episode_id}")
                raise McpUserError(f"Episode not found: {podcast_id}/{episode_id}")

            # Build audio reference response
            from pathlib import Path

            result = {
                "audio_url": str(episode.audio_url),
                "duration": episode.duration,
                "title": episode.title,
                "local_file": episode.audio_path is not None,  # Indicates if downloaded
                "format": "audio/mpeg",  # Default, could be enhanced with actual format detection
            }

            return json.dumps(result, indent=2)

        # Handle summary resource
        elif resource_type == "summary":
            summary = podcast_service.get_summary(podcast_id, episode_id)
            if summary is None:
                logger.warning(f"Episode not found for summary: {podcast_id}/{episode_id}")
                raise McpUserError(f"Episode not found: {podcast_id}/{episode_id}")

            return summary

        else:
            logger.error(f"Unknown resource type: {resource_type}")
            raise McpUserError(f"Unknown resource type: {resource_type}")

    register_resources(server, list_resources=list_resources, read_resource=read_resource)
