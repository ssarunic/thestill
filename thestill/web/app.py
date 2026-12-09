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
FastAPI application factory for Thestill web server.

This module creates and configures the FastAPI application with:
- Dependency injection for services (same as CLI)
- Route registration for webhooks and API endpoints
- Middleware configuration
- Error handling

Usage:
    from thestill.web.app import create_app
    app = create_app()
"""

import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from ..core.facts_manager import FactsManager
from ..core.feed_manager import PodcastFeedManager
from ..core.progress_store import ProgressStore
from ..core.queue_manager import QueueManager
from ..core.task_handlers import create_task_handlers
from ..core.task_worker import TaskWorker, request_process_exit
from ..repositories.briefing_repository import BriefingRepository
from ..repositories.inbox_repository import InboxRepository
from ..repositories.podcast_repository import PodcastRepository
from ..services import FollowerService, PodcastService, RefreshService, StatsService
from ..services.abuse.access_guard import AccessGuard
from ..services.abuse.quota_service import QuotaService
from ..services.abuse.wiring import build_abuse_services
from ..services.analytics_service import AnalyticsService
from ..services.analytics_sink import make_analytics_sink
from ..services.auth_service import AuthService
from ..services.briefing_renderer import BriefingRenderer
from ..services.briefing_script_generator import BriefingScriptGenerator
from ..services.briefing_service import BriefingService
from ..services.edition_service import EditionService
from ..services.import_service import ImportService
from ..services.inbox_service import InboxService
from ..services.indexnow import IndexNow
from ..services.listening_progress_service import ListeningProgressService
from ..services.mcp_token_service import McpTokenService
from ..services.narration import NarrationGenerator, NarrationRunner
from ..services.narration_prompts import load_anchor_prompt
from ..services.platform_link_service import PlatformLinkService
from ..services.quote_share_service import QuoteShareService
from ..services.refresh_on_open import RefreshOnOpenService
from ..services.report_service import ReportService
from ..services.sync_track_service import SyncTrackService
from ..services.transcript_edit_service import TranscriptEditService
from ..utils.config import (
    Config,
    get_platform_links_recheck_hours,
    get_platform_links_young_age_hours,
    get_platform_links_young_recheck_hours,
    get_platform_links_youtube_discovery_days,
    get_refresh_min_interval_seconds,
    is_platform_links_enabled,
    is_refresh_on_open_enabled,
    load_config,
)
from ..utils.log_safety import redact_capability_path
from ..utils.path_manager import PathManager
from .dependencies import (
    AppState,
    enforce_read_only,
    require_admin,
    require_auth,
    user_rate_limit,
    user_search_rate_limit,
)
from .error_handlers import register_abuse_handlers
from .mcp_oauth import OAUTH_PATHS, build_mcp_oauth
from .middleware import BodySizeLimitMiddleware, LoggingMiddleware, SecurityHeadersMiddleware
from .public_access import PublicVisibility, has_valid_session
from .public_docs import static_dir as public_static_dir
from .public_prerender import Outcome, get_prerenderer, inject_body
from .public_shell import (
    ROBOTS_PRIVATE,
    ROBOTS_PUBLIC,
    HeadTags,
    LookupShed,
    LookupThrottled,
    ShellTemplate,
    get_shell_renderer,
    get_sitemap_builder,
    has_legacy_deep_link,
    inject,
    log_shell_served,
    move_deep_links_to_fragment,
    render_head,
    shell_kind,
)
from .routes import (
    api_admin,
    api_briefings,
    api_commands,
    api_dashboard,
    api_entities,
    api_episodes,
    api_imports,
    api_inbox,
    api_me_listening,
    api_me_mcp_token,
    api_narrations,
    api_oauth,
    api_podcasts,
    api_public,
    api_reports,
    api_search,
    api_status,
    api_top_podcasts,
    api_transcript_edits,
    api_transcript_words,
    auth,
    health,
    quote_links,
    unsubscribe,
    webhooks,
)
from .services import HealthService
from .task_manager import get_task_manager

logger = structlog.get_logger(__name__)


#: Spec #116 — the reader's service worker, at the root so its scope is the site.
SERVICE_WORKER_FILE = "sw.js"


class CachedStaticFiles(StaticFiles):
    """
    StaticFiles with aggressive caching for hashed assets.

    Vite builds include content hashes in filenames (e.g., index-abc123.js),
    so we can safely cache them for a long time (1 year with immutable).
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        # Add aggressive caching for JS/CSS files (they have content hashes)
        if path.endswith((".js", ".css")):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        # Add moderate caching for other assets (images, fonts)
        elif path.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".woff", ".woff2", ".ttf")):
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


def _build_narration_runner(
    config: Config,
    path_manager: PathManager,
    podcast_repository: PodcastRepository,
    briefing_repository: BriefingRepository,
    inbox_repository: InboxRepository,
    access: AccessGuard,
    quota: QuotaService,
    transcript_edits=None,
) -> Optional[NarrationRunner]:
    """Construct the ``NarrationRunner`` (spec #33).

    Always built, so the spec #104 ``narration_enabled`` runtime switch
    (``NARRATION_ENABLED`` is its default) can turn narration on without a
    restart; ``run()`` checks the switch before any LLM call. Returns
    ``None`` only when the LLM provider cannot be initialised — the API
    surface returns 503 in that mode.
    """
    from ..core.llm_provider import create_llm_provider_from_config

    # Spec #77 §7 — a misnamed voice file is a deployment error: fail the
    # boot loudly rather than narrate in the wrong voice or silently
    # disable narration.
    anchor_prompt = load_anchor_prompt(config.narration_anchor_prompt)
    try:
        llm_provider = create_llm_provider_from_config(config)
    except Exception as exc:  # noqa: BLE001 — surface the gate, don't crash the server
        logger.warning("narration.runner_disabled", reason=str(exc))
        return None
    generator = NarrationGenerator(
        path_manager=path_manager,
        file_storage=config.file_storage,
        llm_provider=llm_provider,
        anchor_prompt=anchor_prompt,
        material_max_words=config.narration_material_max_words,
        stated_target_ratio=config.narration_stated_target_ratio,
        transcript_edits=transcript_edits,
    )
    return NarrationRunner(
        generator=generator,
        briefing_repository=briefing_repository,
        inbox_repository=inbox_repository,
        podcast_repository=podcast_repository,
        access=access,
        quota=quota,
    )


def log_unhandled_exception(request: Request, exc: Exception) -> None:
    """Server-side record of an unhandled exception.

    The path is redacted the same way the access loggers redact it: an
    exception raised while serving ``/mcp/{token}`` must not persist the
    capability token (spec #78).
    """
    logger.exception(
        "unhandled_exception",
        path=redact_capability_path(str(request.url.path)),
        error_type=type(exc).__name__,
    )


def create_app(config: Optional[Config] = None) -> FastAPI:
    """
    Create and configure the FastAPI application.

    This factory function initializes all services and registers routes.
    It follows the same dependency injection pattern as the CLI.

    Args:
        config: Optional Config object. If not provided, loads from environment.

    Returns:
        Configured FastAPI application instance.
    """
    # Load configuration if not provided
    if config is None:
        config = load_config()

    # Spec #66 — opt-in self-migration before anything touches the schema.
    # Runs ahead of make_repositories so ensure_schema's IF NOT EXISTS DDL
    # becomes a no-op against an already-at-head database. Synchronous and
    # fail-fast: a broken migration stops the server here, not mid-request.
    from ..repositories.factory import make_repositories, uses_postgres
    from ..utils.config import is_migrate_on_startup_enabled

    if uses_postgres(config) and is_migrate_on_startup_enabled():
        from ..repositories.postgres_schema import run_alembic_upgrade

        run_alembic_upgrade(config.database_url)

    # Initialize shared services (same pattern as CLI). Spec #44 — all
    # persistence resolves through the backend factory: SQLite by default,
    # Postgres when DATABASE_URL is set.
    repos = make_repositories(config)
    # Spec #51 — briefing email delivery and spec #104 operator alerts.
    # ``make_email_sender`` returns ``None`` for EMAIL_PROVIDER=none (the
    # default), which switches the briefing delivery stack off and leaves
    # alerts log-only. Misconfigured providers fail here, at boot, not
    # silently at 8am.
    from ..services.email_sender import make_email_sender

    email_sender = make_email_sender(config)
    # Spec #104 — kill switches, follow gate, quotas, audit log, alerts.
    abuse = build_abuse_services(config, repos, email_sender=email_sender)
    path_manager = PathManager(str(config.storage_path))
    repository = repos.podcast
    feed_manager = PodcastFeedManager(
        repository,
        path_manager,
        max_workers=config.refresh_max_workers,
        max_per_host=config.refresh_max_per_host,
    )
    podcast_service = PodcastService(
        config.storage_path,
        repository,
        path_manager,
        file_storage=config.file_storage,
        access=abuse.guard,
        quota=abuse.quota,
        transcript_edits=repos.transcript_edit,
    )
    stats_service = StatsService(config.storage_path, repository, path_manager)
    task_manager = get_task_manager()

    # Initialize task queue and worker
    queue_manager = repos.queue_manager

    # RefreshService takes the queue so an inline refresh (web "Refresh" button,
    # add-podcast) auto-enqueues newly discovered episodes for the full pipeline.
    # Spec #87 — per-episode platform links (Apple). One service instance is
    # shared by the inline refresh and the queued REFRESH_FEED handler.
    platform_link_service = (
        PlatformLinkService(
            repository,
            recheck_hours=get_platform_links_recheck_hours(),
            young_recheck_hours=get_platform_links_young_recheck_hours(),
            young_age_hours=get_platform_links_young_age_hours(),
            youtube_discovery_days=get_platform_links_youtube_discovery_days(),
        )
        if is_platform_links_enabled()
        else None
    )
    refresh_service = RefreshService(
        feed_manager,
        podcast_service,
        queue_manager=queue_manager,
        config=config,
        platform_link_service=platform_link_service,
    )

    # Initialize progress store for real-time progress updates
    progress_store = ProgressStore()

    # Initialize authentication services
    user_repository = repos.user
    auth_service = AuthService(config, user_repository, signup_policy=abuse.signup)
    # Spec #64 — first real login claims the legacy local account's data.
    from ..services.legacy_claim_service import LegacyClaimService

    legacy_claim_service = LegacyClaimService(repos.legacy_claim, user_repository)

    # Initialize follower + inbox services. The inbox service is injected
    # into FollowerService so ``follow`` can seed the new follower's inbox.
    follower_repository = repos.follower
    inbox_repository = repos.inbox
    inbox_service = InboxService.from_config(
        config,
        inbox_repository,
        follower_repository,
        queue_manager=queue_manager,
        podcast_repository=repository,
        access=abuse.guard,
        quota=abuse.quota,
    )
    follower_service = FollowerService(
        follower_repository, repository, inbox_service=inbox_service, follow_policy=abuse.follow_policy
    )

    import_service = ImportService(
        repository=repository,
        inbox_repository=inbox_repository,
        queue_manager=queue_manager,
        feed_manager=feed_manager,
        transcription_provider=config.transcription_provider,
        access=abuse.guard,
        quota=abuse.quota,
    )

    # Spec #40 — pending transcription operations (backend-resolved).
    pending_ops_repository = repos.pending_ops

    # Per-user briefings (spec #36). The renderer is wired in here so
    # production briefings get a script.md on disk; tests/CLIs that
    # only need the state machine can still pass renderer=None.
    briefing_repository = repos.briefing
    briefing_schedule_repository = repos.briefing_schedule
    briefing_renderer = BriefingRenderer(
        BriefingScriptGenerator(path_manager, config.file_storage),
        repository,
        path_manager,
    )
    briefing_service = BriefingService.from_config(
        config,
        briefing_repository,
        inbox_repository,
        renderer=briefing_renderer,
        access=abuse.guard,
    )

    # Spec #51 — briefing email delivery: off (no service, no delivery
    # pass, checkbox hidden via the capability flag) without a sender.
    from ..services.briefing_delivery_service import BriefingDeliveryService
    from ..services.briefing_email_renderer import BriefingEmailRenderer

    briefing_delivery_repository = repos.briefing_delivery
    briefing_delivery_service = None
    if email_sender is not None:
        briefing_delivery_service = BriefingDeliveryService(
            briefing_delivery_repository,
            briefing_repository,
            briefing_schedule_repository,
            user_repository,
            BriefingEmailRenderer(
                public_base_url=config.public_base_url,
                # Dedicated secret so an auth-key rotation can't dead-link
                # already-delivered unsubscribe URLs (CAN-SPAM).
                secret=config.unsubscribe_secret or config.jwt_secret_key,
            ),
            email_sender,
            # Scripts are written through FileStorage (spec #35): read
            # them back the same way so S3 deployments can send email.
            path_manager=path_manager,
            file_storage=config.file_storage,
            max_attempts=config.briefing_email_max_attempts,
            backoff_seconds=config.briefing_email_backoff_seconds,
            access=abuse.guard,
        )

    # Spec #118 — welcome and product-tips emails: None in single-user mode
    # or without a sender; paused by the lifecycle_email_enabled switch.
    from ..services.lifecycle import build_lifecycle_email_service

    lifecycle_email_service = build_lifecycle_email_service(config, repos, email_sender, abuse.settings)

    # Spec #28 — entity-layer repository + search backend, backend-resolved
    # (spec #44): sqlite-vec locally, pgvector when DATABASE_URL is set.
    from ..core.embedding_model import EmbeddingModel
    from ..repositories.factory import make_search_backend

    entity_repository = repos.entity
    # Spec #28 §2.10 — eager construction of both the wrapper and the
    # backend; sentence-transformers itself only loads inside
    # EmbeddingModel.encode_one() on the first semantic/hybrid call.
    embedding_model = EmbeddingModel(config.embedding_model)
    search_backend = make_search_backend(config, embedding_model)

    # Create placeholder app_state first (task_worker needs it for handlers)
    # Spec #74 — opening a podcast enqueues one throttled REFRESH_FEED so the
    # episode list stays current even for feeds the scheduler skips (no
    # followers). Shares the scheduler's per-feed floor so an open can never
    # poll a feed faster than the AIMD minimum.
    refresh_on_open = RefreshOnOpenService(
        repository,
        queue_manager,
        min_interval_seconds=get_refresh_min_interval_seconds(),
        enabled=is_refresh_on_open_enabled(),
    )

    quote_share_service = QuoteShareService(repos.quote_share, config, settings=abuse.settings, audit=abuse.audit)
    # Spec #121 — editions and reports check episodes against the same public rule
    # as the pages (its own instance: AppState does not exist yet).
    content_visibility = PublicVisibility(repository, entity_repository)

    app_state = AppState(
        config=config,
        path_manager=path_manager,
        repository=repository,
        feed_manager=feed_manager,
        podcast_service=podcast_service,
        refresh_service=refresh_service,
        stats_service=stats_service,
        task_manager=task_manager,
        queue_manager=queue_manager,
        task_worker=None,  # type: ignore[arg-type]  # set after creation
        progress_store=progress_store,
        user_repository=user_repository,
        auth_service=auth_service,
        follower_repository=follower_repository,
        follower_service=follower_service,
        inbox_repository=inbox_repository,
        inbox_service=inbox_service,
        import_service=import_service,
        briefing_repository=briefing_repository,
        briefing_service=briefing_service,
        briefing_schedule_repository=briefing_schedule_repository,
        briefing_delivery_repository=briefing_delivery_repository,
        briefing_delivery_service=briefing_delivery_service,
        lifecycle_email_service=lifecycle_email_service,
        pending_ops_repository=pending_ops_repository,
        sync_track_service=SyncTrackService(config, repos.sync_track),
        platform_link_service=platform_link_service,
        entity_repository=entity_repository,
        link_decision_repository=repos.link_decision,
        search_backend=search_backend,
        embedding_model=embedding_model,
        narration_runner=_build_narration_runner(
            config,
            path_manager,
            repository,
            briefing_repository,
            inbox_repository,
            abuse.guard,
            abuse.quota,
            transcript_edits=repos.transcript_edit,
        ),
        legacy_claim_service=legacy_claim_service,
        health_service=HealthService(config),
        refresh_on_open=refresh_on_open,
        mcp_token_service=McpTokenService(repos.mcp_token, ttl_days=config.mcp_token_ttl_days),
        listening_service=ListeningProgressService(
            repos.listening_progress, repository, mark_read=inbox_service.mark_read
        ),
        analytics_service=AnalyticsService(
            repos.analytics, enabled=config.multi_user, entity_path=api_entities.entity_path_resolver(entity_repository)
        ),
        analytics_sink=make_analytics_sink(config),
        episode_view_repository=repos.episode_view,
        public_page_view_repository=repos.public_page_view,
        quote_share_service=quote_share_service,
        edition_service=EditionService(
            repos.edition,
            podcast_service=podcast_service,
            repository=repository,
            entity_repository=entity_repository,
            episode_is_public=lambda podcast, episode: content_visibility.episode_is_public(str(podcast.id), episode),
            quote_share_service=quote_share_service,
            audit=abuse.audit,
            indexnow=IndexNow(config),
        ),
        report_service=ReportService(
            repos.report,
            repository=repository,
            episode_is_public=lambda podcast, episode: content_visibility.episode_is_public(str(podcast.id), episode),
            quote_share_service=quote_share_service,
            per_day=config.reports_per_day,
            audit=abuse.audit,
            alerts=abuse.alerts,
            public_base_url=config.public_base_url or "",
        ),
        abuse=abuse,
        # Spec #110 — the transcript editor: op log for every reader, the
        # service for the admin routes and the idle-refresh sweep.
        transcript_edit_repository=repos.transcript_edit,
        transcript_edit_service=TranscriptEditService(
            repository=repository,
            edits=repos.transcript_edit,
            entities=entity_repository,
            queue_manager=queue_manager,
            config=config,
            path_manager=path_manager,
            file_storage=config.file_storage,
            audit=abuse.audit,
            facts_manager=FactsManager(path_manager),
        ),
    )

    # Create task worker with handlers that have access to app_state.
    # Each TaskStage gets its own poll loop + semaphore so slow stages
    # (transcribe) don't starve fast ones (clean).
    task_handlers = create_task_handlers(app_state)
    from ..utils.config import (
        get_circuit_cooldown_seconds,
        get_circuit_failure_threshold,
        get_circuit_window_seconds,
        get_queue_heal_cooldown_minutes,
        get_queue_heal_interval_seconds,
        get_queue_max_heal_attempts,
        get_stage_watchdog_seconds,
        get_stale_timeout_seconds_per_stage,
        is_queue_auto_heal_enabled,
        is_queue_circuit_breaker_enabled,
        is_queue_exit_on_degraded_enabled,
    )

    task_worker = TaskWorker(
        queue_manager,
        task_handlers,
        progress_store=progress_store,
        repository=repository,
        parallel_jobs=config.parallel_jobs,
        parallel_jobs_per_stage=config.get_parallel_jobs_per_stage(),
        auto_heal_enabled=is_queue_auto_heal_enabled(),
        heal_interval_s=get_queue_heal_interval_seconds(),
        heal_cooldown_minutes=get_queue_heal_cooldown_minutes(),
        max_heal_attempts=get_queue_max_heal_attempts(),
        circuit_breaker_enabled=is_queue_circuit_breaker_enabled(),
        circuit_failure_threshold=get_circuit_failure_threshold(),
        circuit_window_seconds=get_circuit_window_seconds(),
        circuit_cooldown_seconds=get_circuit_cooldown_seconds(),
        watchdog_timeout_per_stage=get_stage_watchdog_seconds(),
        # A degraded worker fails readiness, but nothing restarts an unhealthy
        # container; exiting is what the restart policy reacts to.
        on_degraded=request_process_exit if is_queue_exit_on_degraded_enabled() else None,
        stale_timeout_per_stage=get_stale_timeout_seconds_per_stage(),
    )
    app_state.task_worker = task_worker

    # Spec #78 — remote MCP over Streamable HTTP behind per-user capability
    # URLs. Ships dark: build_mcp_http returns None unless
    # MCP_HTTP_ENABLED=true. The guard resolves tokens against the same
    # repository bundle the app uses.
    from .mcp_http import build_mcp_http

    mcp_runtime = build_mcp_http(
        config, repos, token_service=app_state.mcp_token_service, analytics_sink=app_state.analytics_sink
    )
    # Spec #109 — standard OAuth beside the personal URLs, off until
    # MCP_OAUTH_ENABLED is set. Its routes register ahead of the /mcp mount.
    mcp_oauth_routes = []
    if config.mcp_oauth_enabled and mcp_runtime is not None:
        app_state.mcp_oauth_service, mcp_oauth_routes = build_mcp_oauth(config, repos, mcp_runtime)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Application lifespan manager for startup/shutdown."""
        import asyncio

        logger.info("starting_web_server")
        logger.info(
            "server_configuration",
            storage_path=str(config.storage_path),
            database=str(config.database_path),
        )

        # Fail fast on misconfigured transcription provider. In slim Docker
        # deployments this catches the .env.example default
        # (TRANSCRIPTION_PROVIDER=whisper) before any episode is processed.
        from ..core.transcriber_factory import validate_transcription_provider

        validate_transcription_provider(config)

        # Recover any tasks that were interrupted by a previous server restart
        # Exclude transcribe tasks if using cloud providers (they may still be running)
        from ..core.queue_manager import TaskStage

        excluded_stages = []
        if config.transcription_provider.lower() in ("google", "elevenlabs"):
            excluded_stages.append(TaskStage.TRANSCRIBE)
            logger.info(
                "cloud_transcription_provider",
                provider=config.transcription_provider,
                note="transcribe_tasks_not_auto_recovered",
            )

        recovered = queue_manager.recover_interrupted_tasks(excluded_stages=excluded_stages)
        if recovered > 0:
            logger.info("recovered_interrupted_tasks", count=recovered)

        # Store state in app for access in routes
        app.state.app_state = app_state

        # In single-user mode, ensure the default user follows all existing podcasts
        # This handles the case where podcasts were added before follower support
        if not config.multi_user:
            default_user = auth_service.get_or_create_default_user()
            all_podcasts = repository.get_all()
            followed_ids = set(follower_repository.get_followed_podcast_ids(default_user.id))

            podcasts_to_follow = [p for p in all_podcasts if p.id not in followed_ids]
            if podcasts_to_follow:
                for podcast in podcasts_to_follow:
                    try:
                        # Restoring existing state, not a new feed: no gate.
                        follower_service.follow(default_user.id, podcast.id, gated=False)
                        logger.info(
                            "auto_followed_podcast",
                            podcast_title=podcast.title,
                            user_id=default_user.id,
                        )
                    except Exception as e:
                        logger.warning(
                            "auto_follow_failed",
                            podcast_title=podcast.title,
                            error=str(e),
                        )
                logger.info("single_user_auto_follow_complete", count=len(podcasts_to_follow))

        # Set event loop in progress store for cross-thread async operations
        progress_store.set_event_loop(asyncio.get_event_loop())

        # Start background task worker
        task_worker.start()
        logger.info("task_worker_started")

        # Spec #48 — start the background refresh scheduler when enabled. It
        # enqueues REFRESH_FEED tasks for due feeds on a tick; the worker's
        # reserved REFRESH_FEED lane processes them. Ships dark: both the
        # scheduler and the queued path are off unless explicitly enabled.
        from ..utils.config import (
            get_default_refresh_interval_seconds,
            get_quarantine_probe_interval_seconds,
            get_refresh_scheduler_tick_seconds,
            is_refresh_scheduler_enabled,
            is_refresh_via_queue_enabled,
        )

        refresh_scheduler = None
        if is_refresh_scheduler_enabled():
            from ..core.refresh_scheduler import RefreshScheduler

            refresh_scheduler = RefreshScheduler(
                repository=repository,
                queue_manager=queue_manager,
                tick_seconds=get_refresh_scheduler_tick_seconds(),
                default_interval_seconds=get_default_refresh_interval_seconds(),
                quarantine_probe_interval_seconds=get_quarantine_probe_interval_seconds(),
            )
            refresh_scheduler.start()
            app_state.refresh_scheduler = refresh_scheduler
            logger.info("refresh_scheduler_enabled", via_queue=is_refresh_via_queue_enabled())
        else:
            logger.info("refresh_scheduler_disabled")

        # Spec #50 — the briefing scheduler always runs. It generates each
        # user's briefing at their scheduled hour via the same BriefingService
        # the /api/briefings/latest path uses; the min-interval throttle keeps
        # the two triggers from double-running. Scheduled runs chain narration
        # (#33) when it's enabled, so the readout — not just the script — is
        # ready by the scheduled hour.
        from ..core.briefing_scheduler import BriefingScheduler
        from ..utils.config import get_briefing_scheduler_max_per_tick, get_briefing_scheduler_tick_seconds

        briefing_scheduler = BriefingScheduler(
            schedule_repository=briefing_schedule_repository,
            briefing_service=briefing_service,
            tick_seconds=get_briefing_scheduler_tick_seconds(),
            max_per_tick=get_briefing_scheduler_max_per_tick(),
            narration_runner=app_state.narration_runner,
            narration_target_seconds=config.narration_default_duration_seconds,
            delivery_service=briefing_delivery_service,
        )
        briefing_scheduler.start()
        app_state.briefing_scheduler = briefing_scheduler
        logger.info(
            "briefing_scheduler_started",
            narration_enabled=abuse.settings.get("narration_enabled"),
            email_delivery=briefing_delivery_service is not None,
        )

        # Spec #104 — quota-ledger housekeeping and operator alerts.
        # Idempotent jobs (alerts de-duplicate through an atomic claim), so
        # every worker may run them.
        from ..core.periodic_runner import PeriodicJob, PeriodicRunner
        from ..services.abuse.housekeeping import usage_housekeeping_jobs

        periodic_runner = PeriodicRunner(
            [
                *usage_housekeeping_jobs(repos.usage, reservation_ttl_seconds=config.quota_reservation_ttl_seconds),
                PeriodicJob("admin_alerts", 300, abuse.alerts.tick),
                PeriodicJob("admin_digest", 60, abuse.alerts.maybe_send_digest),
                *(app_state.mcp_oauth_service.housekeeping_jobs() if app_state.mcp_oauth_service else []),
                # Spec #110 §4 — an editing session idle for 15 minutes (or a
                # closed tab) still gets its entity refresh.
                PeriodicJob("transcript_edit_refresh", 300, app_state.transcript_edit_service.sweep_refreshes),
                # Every feed refresh leaves a completed REFRESH_FEED row; prune
                # them after a week so the tasks table stops growing without
                # bound (episode history, DLQ and failed rows are kept).
                PeriodicJob("feed_task_prune", 86_400, queue_manager.prune_completed_feed_tasks),
                # Spec #118 — plan and send welcome / product-tips emails.
                # Idempotent (send-once ledger + leased claims), so every
                # worker may run it.
                *(
                    [PeriodicJob("lifecycle_email", 900, app_state.lifecycle_email_service.tick)]
                    if app_state.lifecycle_email_service is not None
                    else []
                ),
            ]
        )
        periodic_runner.start()
        logger.info("admin_alert_channels", channels=abuse.alerts.channel_names)

        # Warm the embedding model in the background. The first
        # semantic/hybrid search request would otherwise pay a 5-30s
        # cold-load (model deserialization, plus the HuggingFace
        # download on a fresh cache). Running it on a daemon thread
        # keeps boot non-blocking; ``EmbeddingModel._get_model`` is
        # lock-guarded so a search arriving mid-warmup waits for the
        # in-progress load instead of starting a second one.
        import threading as _threading

        _threading.Thread(
            target=embedding_model.warmup,
            name="embedding-model-warmup",
            daemon=True,
        ).start()
        logger.info("embedding_model_warmup_scheduled", model=embedding_model.model_name)

        # Spec #89 — same for the cross-encoder when hybrid search reranks.
        reranker = getattr(search_backend, "reranker", None)
        if reranker is not None:
            _threading.Thread(target=reranker.warmup, name="reranker-warmup", daemon=True).start()
            logger.info("reranker_warmup_scheduled", model=reranker.model_name)

        # Spec #78 — the Streamable HTTP session manager's task group must
        # outlive every in-flight MCP request. Entering it via an exit
        # stack around the yield means it starts last and stops first on
        # shutdown, before the task worker teardown below.
        from contextlib import AsyncExitStack

        async with AsyncExitStack() as mcp_stack:
            if mcp_runtime is not None:
                await mcp_stack.enter_async_context(mcp_runtime.lifespan())
                logger.info("mcp_http_endpoint_active", mount="/mcp")

            yield

        # Cleanup on shutdown
        logger.info("shutting_down_web_server")

        # Stop the schedulers (if running) before the worker.
        periodic_runner.stop()
        if briefing_scheduler is not None:
            briefing_scheduler.stop()
        if refresh_scheduler is not None:
            refresh_scheduler.stop()
            logger.info("refresh_scheduler_stopped")

        # Stop task worker gracefully
        task_worker.stop()
        logger.info("task_worker_stopped")

        # Flush queued usage events (bounded by the SDK's own timeout).
        app_state.analytics_sink.shutdown()

    # /docs and /redoc are off by default in production.
    # Flip ENABLE_DOCS=true (or ENVIRONMENT=development) to re-enable them.
    _is_dev = config.environment == "development"
    docs_enabled = _is_dev or config.enable_docs
    app = FastAPI(
        title="Thestill",
        description="Automated podcast transcription and summarization pipeline",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    # Sanitise the default exception response so we don't leak exception
    # messages / tracebacks to clients in production. Logs keep full
    # detail server-side.
    @app.exception_handler(Exception)
    async def _generic_exception_handler(request: Request, exc: Exception):  # noqa: ANN001
        log_unhandled_exception(request, exc)
        if _is_dev:
            return JSONResponse(
                status_code=500,
                content={"detail": f"{type(exc).__name__}: {exc}"},
            )
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})

    # Spec #104 — paused features, quotas and disabled accounts map to
    # 503 / 429 / 403 wherever below a route they are raised.
    register_abuse_handlers(app)

    # Spec #69 Phase 6 — compress large JSON payloads (transcripts, word
    # timestamps, search results). A 2-hour episode's word payload is
    # ~1 MB raw and ~100–150 KB gzipped. Added first so it runs innermost:
    # every other middleware sees only headers, never the compressed body.
    from fastapi.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=1024)

    # Add logging middleware for request/response tracking
    app.add_middleware(LoggingMiddleware)

    # spec #25 item 3.1: defence-in-depth response headers (CSP, HSTS,
    # X-Frame-Options, X-Content-Type-Options, Referrer-Policy).
    app.add_middleware(SecurityHeadersMiddleware, is_production=not _is_dev)

    # spec #25 item 3.7: application-layer body-size cap. Webhooks get the
    # tighter webhook cap; everything else falls back to the default
    # (matches the webhook cap so nothing accidentally ships unlimited).
    app.add_middleware(
        BodySizeLimitMiddleware,
        default_limit=config.max_webhook_body_bytes,
        route_limits=[("/webhook/", config.max_webhook_body_bytes)],
        # Spec #116: a drift report is a handful of spans. The cap has to
        # sit here, before FastAPI reads and parses the body.
        suffix_limits=[("/drift-outcome", api_podcasts.DRIFT_OUTCOME_MAX_BYTES)],
    )

    # CORS: origins come from ALLOWED_ORIGINS env,
    # methods and headers are explicit. In development we fall back to the
    # Vite dev server ports so local work still functions.
    cors_origins = list(config.allowed_origins)
    if _is_dev and not cors_origins:
        cors_origins = [
            "http://localhost:5173",
            "http://localhost:3000",
            "http://127.0.0.1:5173",
            "http://127.0.0.1:3000",
        ]
    # Reject credentialed wildcard at startup (post-review hardening of
    # ). Browsers spec-forbid Access-Control-Allow-Credentials
    # with Access-Control-Allow-Origin: *, and Starlette would echo whatever
    # origin asked, so ALLOWED_ORIGINS="*" is a footgun — refuse it.
    if any(origin.strip() == "*" for origin in cors_origins):
        raise ValueError(
            "ALLOWED_ORIGINS='*' is not permitted: the web app issues "
            "credentialed cookies, and wildcard origins with credentials "
            "violate the CORS spec. Enumerate origins explicitly."
        )
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Accept",
                "Accept-Language",
                "Authorization",
                "Content-Language",
                "Content-Type",
                "X-Requested-With",
            ],
            max_age=600,
        )

    # Register routes
    # Health check at root level (infrastructure convention for load balancers)
    app.include_router(health.router, tags=["health"])
    # Spec #51 — signed one-click unsubscribe. No /api prefix: the URL
    # lives in email bodies and List-Unsubscribe headers.
    app.include_router(unsubscribe.router, tags=["unsubscribe"])
    # Public webhook ingress (HMAC-verified inside the handler); the
    # admin_router carries the stored-payload inspection endpoints.
    app.include_router(webhooks.router, prefix="/webhook", tags=["webhooks"])
    app.include_router(webhooks.admin_router, prefix="/webhook", tags=["webhooks", "admin"])

    # API routes for web UI (all under /api prefix).
    #
    # Default-deny: every /api router except auth is registered with a
    # router-level require_auth, so a new endpoint (or a whole new router
    # added to this block) requires a session unless someone consciously
    # opts it out. Admin-only surfaces layer require_admin on top via
    # dedicated admin routers (api_commands.admin_router) or per-endpoint
    # dependencies. In single-user mode both checks always pass.
    # Spec #104: read_only's blunt method filter rides on every session
    # router (admins and reads pass; the costly paths check in services).
    require_session = [Depends(require_auth), Depends(enforce_read_only), Depends(user_rate_limit)]
    # Operator dashboards: system-wide pipeline activity, storage paths and
    # provider configuration. The frontend already gates the /status page
    # behind AdminRoute — the API matches.
    require_operator = [Depends(require_admin)]
    app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
    app.include_router(api_status.router, prefix="/api/status", tags=["status", "admin"], dependencies=require_operator)
    # Spec #78 Phase 2 — per-user remote MCP tokens: user-authenticated,
    # deliberately NOT on the admin router.
    app.include_router(api_me_mcp_token.router, prefix="/api/me/mcp-token", tags=["mcp"], dependencies=require_session)
    # Spec #109 — the OAuth consent screen's calls and the connected-apps
    # list. Session-only like the token routes; they 404 while OAuth is off.
    app.include_router(
        api_oauth.pending_router, prefix="/api/oauth/pending", tags=["mcp"], dependencies=require_session
    )
    app.include_router(
        api_oauth.grants_router, prefix="/api/me/oauth-grants", tags=["mcp"], dependencies=require_session
    )
    # Spec #121 A3 — Report a mistake on a public quote.
    app.include_router(api_reports.router, prefix="/api/reports", tags=["reports"], dependencies=require_session)
    # Spec #90 — per-user listening progress.
    app.include_router(
        api_me_listening.router, prefix="/api/me/listening", tags=["listening"], dependencies=require_session
    )
    app.include_router(
        api_dashboard.router, prefix="/api/dashboard", tags=["dashboard", "admin"], dependencies=require_operator
    )
    # Spec #104 §4 — the admin console API (users, settings, alerts, audit).
    app.include_router(api_admin.router, prefix="/api/admin", tags=["admin"], dependencies=require_operator)
    app.include_router(api_podcasts.router, prefix="/api/podcasts", tags=["podcasts"], dependencies=require_session)
    # spec #38 karaoke wipe: separate file, but URL pattern slots in next to
    # api_podcasts so it mounts under the same /api/podcasts prefix.
    app.include_router(
        api_transcript_words.router, prefix="/api/podcasts", tags=["transcript-words"], dependencies=require_session
    )
    app.include_router(
        api_top_podcasts.router, prefix="/api/top-podcasts", tags=["top-podcasts"], dependencies=require_session
    )
    app.include_router(api_episodes.router, prefix="/api/episodes", tags=["episodes"], dependencies=require_session)
    # Spec #110 — the transcript editor's op log; every route also requires
    # the ``transcript.edit`` permission (admin-only today).
    app.include_router(
        api_transcript_edits.router, prefix="/api/episodes", tags=["transcript-edits"], dependencies=require_session
    )
    # Spec #28 §5.2 — episode-page entity UX (mention list per episode +
    # entity summary). Routes span /api/episodes/.../entities and
    # /api/entities/..., so the router declares full paths internally
    # and mounts under the bare /api prefix.
    app.include_router(api_entities.router, prefix="/api", tags=["entities"], dependencies=require_session)
    # Spec #28 §2.10 — corpus search (REST mirror of search_corpus MCP tool).
    app.include_router(
        api_search.router,
        prefix="/api/search",
        tags=["search"],
        dependencies=[*require_session, Depends(user_search_rate_limit)],
    )
    app.include_router(api_inbox.router, prefix="/api/inbox", tags=["inbox"], dependencies=require_session)
    app.include_router(api_briefings.router, prefix="/api/briefings", tags=["briefings"], dependencies=require_session)
    app.include_router(
        api_narrations.router, prefix="/api/narrations", tags=["narrations"], dependencies=require_session
    )
    app.include_router(api_imports.router, prefix="/api/imports", tags=["imports"], dependencies=require_session)
    app.include_router(api_commands.router, prefix="/api/commands", tags=["commands"], dependencies=require_session)
    app.include_router(
        api_commands.admin_router, prefix="/api/commands", tags=["commands", "admin"], dependencies=require_session
    )

    # Spec #94 — the ONE deliberate exception to default-deny: signed-out
    # reads for the public pages. Everything the module serves is assembled
    # from an allowlist, never spends (no LLM, no enqueue, no writes) and is
    # rate-limited per IP. Multi-user only: single-user installs have no
    # anonymous visitors.
    if config.multi_user and config.public_pages_enabled:
        app.include_router(api_public.router, prefix="/api/public", tags=["public"])
        # Spec #114: quote short links and their cards, also signed out.
        app.include_router(quote_links.router, tags=["public"])

    # Spec #78 — mount the MCP capability-URL endpoint before the SPA
    # catch-all so route matching can never hand /mcp/* to the frontend
    # shell. The runtime itself 404s everything but the exact secret path.
    if mcp_runtime is not None:
        # Spec #109: the OAuth endpoints, metadata and the exact-path /mcp
        # bearer guard (a Mount at /mcp never matches the bare path).
        app.router.routes.extend(mcp_oauth_routes)
        app.mount("/mcp", mcp_runtime)
        # uvicorn's access logger formats the raw path from the ASGI scope
        # and bypasses structlog, so LoggingMiddleware's redaction alone
        # still leaked the secret (observed 2026-09-08). Filter it here so
        # every launch path inherits the rule.
        from ..utils.log_safety import install_uvicorn_access_redaction

        install_uvicorn_access_redaction()
        logger.info("mcp_http_endpoint_mounted", mount="/mcp")

    # Serve static frontend files. THESTILL_STATIC_DIR points tests (and
    # unusual deployments) at another build directory.
    static_dir = public_static_dir()
    if static_dir.exists():
        # Mount static assets (JS, CSS) with aggressive caching
        assets_dir = static_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", CachedStaticFiles(directory=str(assets_dir)), name="assets")

        # Spec #94 — robots.txt, sitemap.xml and the per-page <head>. Public
        # pages exist only in multi-user mode with PUBLIC_PAGES_ENABLED; any
        # other install tells crawlers to stay out entirely.
        shell_template = ShellTemplate(static_dir / "index.html")
        static_root = static_dir.resolve()

        @app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
        def robots_txt(request: Request):
            state = request.app.state.app_state
            body = (
                ROBOTS_PUBLIC.format(base=state.config.public_base_url)
                if get_shell_renderer(state).enabled
                else ROBOTS_PRIVATE
            )
            return PlainTextResponse(body, headers={"Cache-Control": "public, max-age=3600"})

        @app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
        @app.api_route("/sitemap-{page}.xml", methods=["GET", "HEAD"], include_in_schema=False)
        def sitemap_xml(request: Request, page: Optional[int] = None):
            state = request.app.state.app_state
            if not get_shell_renderer(state).enabled:
                return PlainTextResponse("Not found", status_code=404)
            body = get_sitemap_builder(state).render(page)
            if body is None:
                return PlainTextResponse("Not found", status_code=404)
            return Response(body, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})

        # Spec #105 Phase 4 — the IndexNow key file proves we own the host.
        if config.indexnow_key:
            indexnow_key = config.indexnow_key

            @app.api_route(f"/{indexnow_key}.txt", methods=["GET", "HEAD"], include_in_schema=False)
            def indexnow_key_file():
                return PlainTextResponse(indexnow_key, headers={"Cache-Control": "public, max-age=86400"})

        # Catch-all route for SPA - must be after API routes. A plain ``def``
        # so the shell's repository lookups run in the threadpool, never on
        # the event loop.
        @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
        def serve_spa(request: Request, full_path: str):
            """Serve the SPA shell (``index.html``) for every non-API route.

            ``index.html`` references the hashed JS/CSS chunks by filename, so
            it is the one file that must never be cached; the hashed assets
            under /assets are cached aggressively by ``CachedStaticFiles``.
            Files at the root of the build (favicon, og image, legal Markdown)
            are served as files. In public mode the shell's ``<head>`` is
            rewritten per path (spec #94 §3) and unknown or hidden public
            paths answer 404 so crawlers drop them.
            """
            # Skip if it's an API or known route
            if full_path.startswith(("api/", "webhook/", "mcp/", "docs", "redoc", "openapi.json", "health")):
                return None
            # Spec #109: OAuth paths are never the SPA, even with the flag
            # off or the wrong method (exact names: /tokens is not /token).
            if full_path in ("mcp", *OAUTH_PATHS) or full_path.startswith(".well-known/oauth-"):
                return None
            index_file = static_dir / "index.html"
            if full_path and full_path != "index.html":
                candidate = (static_dir / full_path).resolve()
                if candidate.is_file() and static_root in candidate.parents:
                    # Spec #116: the service worker must be re-checked on
                    # every load, or a broken one stays in browsers for as
                    # long as it is cached. Everything else here is static.
                    cache = "no-cache" if full_path == SERVICE_WORKER_FILE else "public, max-age=86400"
                    return FileResponse(str(candidate), headers={"Cache-Control": cache})
                if full_path == SERVICE_WORKER_FILE:
                    # Never answer the worker's URL with the HTML shell.
                    return PlainTextResponse("Not found", status_code=404, headers={"Cache-Control": "no-cache"})
            no_cache = {"Cache-Control": "no-cache, must-revalidate"}
            state = request.app.state.app_state
            renderer = get_shell_renderer(state)
            if not renderer.enabled:
                return FileResponse(str(index_file), headers=no_cache)
            # Spec #105: the body differs for signed-in and anonymous requests.
            no_cache["Vary"] = "Cookie, Authorization"
            started = time.perf_counter()
            user_agent = request.headers.get("user-agent")
            try:
                tags = renderer.head_for(full_path, request)
            except LookupThrottled:
                log_shell_served(full_path, 429, user_agent, started)
                return PlainTextResponse(
                    "Too many requests from your network. Try again in a minute.",
                    status_code=429,
                    headers={"Retry-After": "60", **no_cache},
                )
            except LookupShed:
                # Spec #105 §4: over the build cap. 503 asks a crawler to
                # come back; a browser still gets the shell and the app.
                get_prerenderer(state).log_shed("entity")
                log_shell_served(full_path, 503, user_agent, started, prerendered="shed", cache="miss")
                html_text = inject(shell_template.text(), render_head(HeadTags(), state.config.public_base_url or None))
                return HTMLResponse(html_text, status_code=503, headers={**no_cache, "Retry-After": "120"})
            except Exception as exc:
                # A lookup failure must not take the app shell down, but a
                # crawler must not read it as a real page either: 503 asks
                # it to come back instead of dropping the URL.
                logger.error("public_shell.lookup_failed", path=full_path, error=str(exc), exc_info=True)
                tags = HeadTags()
                if renderer.is_lookup_path(full_path):
                    tags.status_code = 503
                    no_cache = {**no_cache, "Retry-After": "120"}
            if tags.redirect_path:
                # no-cache so a browser rechecks it: a re-type can be undone.
                # Legacy ?t= / ?about= move to the fragment in the same hop.
                log_shell_served(full_path, tags.status_code, user_agent, started)
                rest, fragment = move_deep_links_to_fragment(request.url.query)
                return RedirectResponse(
                    tags.redirect_path + rest + fragment, status_code=tags.status_code, headers=no_cache
                )
            if (
                tags.status_code == 200
                and shell_kind(full_path) in ("episode", "entity")
                and has_legacy_deep_link(request.url.query)
            ):
                # A legacy query deep link is a duplicate of the page in
                # search results: one permanent hop to the clean URL, the
                # value carried in the fragment (move_deep_links_to_fragment).
                log_shell_served(full_path, 301, user_agent, started)
                rest, fragment = move_deep_links_to_fragment(request.url.query)
                return RedirectResponse(
                    f"/{full_path}{rest}{fragment}",
                    status_code=301,
                    headers={"Cache-Control": "public, max-age=86400"},
                )
            html_text = inject(shell_template.text(), render_head(tags, state.config.public_base_url or None))
            # Spec #105: anonymous requests to a public page also get its
            # main content as HTML plus a data block. Signed-in requests
            # keep the head-only shell.
            outcome = Outcome(None, "false")
            if tags.status_code == 200 and not has_valid_session(request):
                outcome = get_prerenderer(state).render(full_path, request.url.query, request)
            html_text = inject_body(html_text, outcome.body)
            log_shell_served(
                full_path, tags.status_code, user_agent, started, prerendered=outcome.prerendered, cache=outcome.cache
            )
            return HTMLResponse(html_text, status_code=tags.status_code, headers=no_cache)

        logger.info("serving_static_frontend", directory=str(static_dir))
    else:
        logger.warning(
            "static_directory_not_found",
            directory=str(static_dir),
            note="frontend_not_available",
        )

    logger.info("fastapi_application_created")

    return app
