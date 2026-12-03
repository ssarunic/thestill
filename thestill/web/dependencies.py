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
FastAPI dependency injection for Thestill web server.

This module provides dependency functions and the AppState class for
injecting services into route handlers.

Usage:
    from fastapi import Depends
    from thestill.web.dependencies import get_app_state, AppState

    @router.get("/podcasts")
    async def list_podcasts(state: AppState = Depends(get_app_state)):
        return state.podcast_service.list_podcasts()
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from fastapi import Depends, HTTPException, Request

from ..services.abuse.errors import ReadOnlyError
from .middleware.rate_limit import USER_API_LIMIT, USER_SEARCH_LIMIT, enforce_user_rate_limit

if TYPE_CHECKING:
    from ..core.briefing_scheduler import BriefingScheduler
    from ..core.embedding_model import EmbeddingModel
    from ..core.entity_enricher import EntityEnricher
    from ..core.entity_extractor import EntityExtractor
    from ..core.entity_resolver import EntityResolver
    from ..core.feed_manager import PodcastFeedManager
    from ..core.progress_store import ProgressStore
    from ..core.queue_manager import QueueManager
    from ..core.refresh_scheduler import RefreshScheduler
    from ..core.task_worker import TaskWorker
    from ..models.user import User
    from ..repositories.briefing_delivery_repository import BriefingDeliveryRepository
    from ..repositories.briefing_repository import BriefingRepository
    from ..repositories.briefing_schedule_repository import BriefingScheduleRepository
    from ..repositories.episode_view_repository import EpisodeViewRepository
    from ..repositories.inbox_repository import InboxRepository
    from ..repositories.link_decision_repository import LinkDecisionRepository
    from ..repositories.pending_operations_repository import PendingOperationsRepository
    from ..repositories.podcast_follower_repository import PodcastFollowerRepository
    from ..repositories.public_page_view_repository import PublicPageViewRepository
    from ..repositories.sqlite_entity_repository import SqliteEntityRepository
    from ..repositories.sqlite_podcast_repository import SqlitePodcastRepository
    from ..repositories.transcript_edit_repository import TranscriptEditRepository
    from ..repositories.user_repository import UserRepository
    from ..search.base import SearchBackend
    from ..services import FollowerService, PodcastService, RefreshService, StatsService
    from ..services.abuse.wiring import AbuseServices
    from ..services.analytics_service import AnalyticsService
    from ..services.analytics_sink import AnalyticsSink
    from ..services.auth_service import AuthService
    from ..services.briefing_delivery_service import BriefingDeliveryService
    from ..services.briefing_service import BriefingService
    from ..services.edition_service import EditionService
    from ..services.import_service import ImportService
    from ..services.inbox_service import InboxService
    from ..services.legacy_claim_service import LegacyClaimService
    from ..services.lifecycle.service import LifecycleEmailService
    from ..services.listening_progress_service import ListeningProgressService
    from ..services.mcp_oauth_service import McpOAuthService
    from ..services.mcp_token_service import McpTokenService
    from ..services.narration import NarrationRunner
    from ..services.platform_link_service import PlatformLinkService
    from ..services.quote_share_service import QuoteShareService
    from ..services.refresh_on_open import RefreshOnOpenService
    from ..services.report_service import ReportService
    from ..services.sync_track_service import SyncTrackService
    from ..services.transcript_edit_service import TranscriptEditService
    from ..utils.config import Config
    from ..utils.path_manager import PathManager
    from .services import HealthService
    from .task_manager import TaskManager


@dataclass
class AppState:
    """
    Application state container for dependency injection.

    This class mirrors the CLIContext pattern from cli.py, providing
    typed access to all shared services and configuration.

    Attributes:
        config: Application configuration
        path_manager: Centralized path management
        repository: SQLite podcast repository
        feed_manager: Feed manager for RSS operations
        podcast_service: Podcast management service
        refresh_service: Refresh service for feed discovery
        stats_service: Statistics service
        task_manager: Task manager for long-running operations
        queue_manager: SQLite task queue manager
        task_worker: Background task worker
        progress_store: In-memory progress store for real-time updates
        user_repository: User persistence repository
        auth_service: Authentication service
        follower_repository: Podcast follower relationship repository
        follower_service: Follower management service
        briefing_repository: Per-user briefing persistence repository
    """

    config: "Config"
    path_manager: "PathManager"
    repository: "SqlitePodcastRepository"
    feed_manager: "PodcastFeedManager"
    podcast_service: "PodcastService"
    refresh_service: "RefreshService"
    stats_service: "StatsService"
    task_manager: "TaskManager"
    queue_manager: "QueueManager"
    task_worker: "TaskWorker"
    progress_store: "ProgressStore"
    user_repository: "UserRepository"
    auth_service: "AuthService"
    follower_repository: "PodcastFollowerRepository"
    follower_service: "FollowerService"
    inbox_repository: "InboxRepository"
    inbox_service: "InboxService"
    import_service: "ImportService"
    briefing_repository: "BriefingRepository"
    briefing_service: "BriefingService"
    # Spec #28 — entity layer. Repository is always available; the
    # ``EntityExtractor`` model is loaded lazily on the first
    # ``extract-entities`` task because the GLiNER weights are large
    # and most processes (web requests, CLI commands not touching the
    # entity branch) never need it.
    entity_repository: "SqliteEntityRepository"
    # Spec #40 — pending transcription operations now live in SQLite.
    # ``Optional`` only so legacy test fixtures that construct AppState by
    # hand don't have to update yet; production paths always pass a repo.
    pending_ops_repository: "Optional[PendingOperationsRepository]" = None
    # Spec #116 — sync tracks. ``None`` (hand-built test states) means the
    # pipeline writes no tracks.
    sync_track_service: "Optional[SyncTrackService]" = None
    # Spec #48 — background refresh scheduler (set at startup when enabled).
    refresh_scheduler: "Optional[RefreshScheduler]" = None
    # Spec #87 — per-episode platform links; None disables the refresh hook.
    platform_link_service: "Optional[PlatformLinkService]" = None
    # Spec #50 — briefing schedules. ``Optional`` only so legacy test
    # fixtures that construct AppState by hand don't have to update;
    # production wiring always passes the repository.
    briefing_schedule_repository: "Optional[BriefingScheduleRepository]" = None
    briefing_scheduler: "Optional[BriefingScheduler]" = None
    # Spec #51 — briefing email delivery. The repository is always wired in
    # production; the service is ``None`` when EMAIL_PROVIDER=none (the
    # capability flag the API/UI key off).
    briefing_delivery_repository: "Optional[BriefingDeliveryRepository]" = None
    briefing_delivery_service: "Optional[BriefingDeliveryService]" = None
    # Spec #118 — welcome and product-tips emails. ``None`` without an email
    # sender or in single-user mode (the ``product_tips_email_available``
    # capability flag keys off it).
    lifecycle_email_service: "Optional[LifecycleEmailService]" = None
    entity_extractor: "Optional[EntityExtractor]" = None
    # Spec #28 §1.5 — same lazy-init pattern as ``entity_extractor``.
    # ReFinED is several GB on disk + ~4-6GB RAM, so we don't pay the
    # cost on processes that never run resolve-entities tasks.
    entity_resolver: "Optional[EntityResolver]" = None
    # Spec #81 — the live linker's decision cache. The linker (whichever
    # ``ENTITY_LINKER`` picks) is built lazily into ``entity_resolver``.
    link_decision_repository: "Optional[LinkDecisionRepository]" = None
    # Spec #47 — lazy-init enricher for the ENRICH_ENTITIES stage. Cheap to
    # build (two HTTP clients), so unlike the resolver this is only cached
    # to avoid rebuilding clients/label-caches on every coalesced task.
    entity_enricher: "Optional[EntityEnricher]" = None
    # Spec #28 §2.10 — sqlite-vec corpus search. Both fields are
    # constructed eagerly at startup; the heavy sentence-transformers
    # weights only load when EmbeddingModel.encode_one() runs (first
    # semantic/hybrid query or first REINDEX task).
    search_backend: "Optional[SearchBackend]" = None
    embedding_model: "Optional[EmbeddingModel]" = None
    # Spec #33 Phase 3 — briefing narration runner. ``None`` when
    # ``narration_enabled`` is False; the API surface returns 503 in
    # that mode so callers can handle the rollout gate cleanly.
    narration_runner: "Optional[NarrationRunner]" = None
    # Spec #64 — legacy local-account claim on first real login.
    # ``Optional`` only so legacy test fixtures that construct AppState
    # by hand don't have to update; production wiring always passes it.
    legacy_claim_service: "Optional[LegacyClaimService]" = None
    # Spec #66 — readiness probes behind /health/ready. ``Optional`` only
    # for hand-built test fixtures; production wiring always passes it.
    health_service: "Optional[HealthService]" = None
    # Spec #74 — open-triggered feed refresh. ``Optional`` only for
    # hand-built test fixtures; production wiring always passes it.
    refresh_on_open: "Optional[RefreshOnOpenService]" = None
    # Spec #78 Phase 2 — per-user remote MCP tokens. ``Optional`` only for
    # hand-built test fixtures; production wiring always passes it.
    mcp_token_service: "Optional[McpTokenService]" = None
    # Spec #109 — the MCP OAuth authorization server. None while
    # MCP_OAUTH_ENABLED is off (the consent and grants routes then 404).
    mcp_oauth_service: "Optional[McpOAuthService]" = None
    # Spec #90 — per-user listening progress. ``Optional`` only for
    # hand-built test fixtures; production wiring always passes it.
    listening_service: "Optional[ListeningProgressService]" = None
    # Spec #95 — Layer A product analytics. ``Optional`` only for
    # hand-built test fixtures; production wiring always passes it.
    analytics_service: "Optional[AnalyticsService]" = None
    # Spec #103 — first episode opens. ``Optional`` only for hand-built
    # test fixtures; production wiring always passes it.
    episode_view_repository: "Optional[EpisodeViewRepository]" = None
    # Spec #103 Phase 2 — signed-out public page views per day.
    public_page_view_repository: "Optional[PublicPageViewRepository]" = None
    # Spec #114 — short links to public quotes. ``None`` only in hand-built
    # test fixtures; quotes then carry no share id.
    quote_share_service: "Optional[QuoteShareService]" = None
    # Spec #121 — the weekly Who said what editions. ``None`` only in
    # hand-built test fixtures; the pages then have no editions.
    edition_service: "Optional[EditionService]" = None
    # Spec #121 A3 — Report a mistake. ``None`` only in hand-built fixtures.
    report_service: "Optional[ReportService]" = None
    # Spec #95 Layer B — usage events (PostHog, or NullSink when off).
    # ``None`` only in hand-built test fixtures; emitters treat it as off.
    analytics_sink: "Optional[AnalyticsSink]" = None
    # Spec #104 — runtime switches, follow gate, audit log, account admin.
    # ``None`` only in hand-built test fixtures, where everything is allowed.
    abuse: "Optional[AbuseServices]" = None
    # Spec #110 — the transcript editor's op log and service. ``None`` only
    # in hand-built test fixtures; readers then see the unedited sidecar.
    transcript_edit_repository: "Optional[TranscriptEditRepository]" = None
    transcript_edit_service: "Optional[TranscriptEditService]" = None


def get_app_state(request: Request) -> AppState:
    """
    FastAPI dependency to get the application state.

    This function retrieves the AppState from the request's app instance,
    allowing route handlers to access services via dependency injection.

    Args:
        request: FastAPI request object

    Returns:
        AppState instance with all services

    Example:
        @router.get("/status")
        async def get_status(state: AppState = Depends(get_app_state)):
            return state.stats_service.get_stats()
    """
    return request.app.state.app_state


# Cookie name for authentication token
AUTH_COOKIE_NAME = "auth_token"


def _get_token_from_request(request: Request) -> Optional[str]:
    """Extract auth token from cookie or Authorization header."""
    # First try cookie
    token = request.cookies.get(AUTH_COOKIE_NAME)
    if token:
        return token

    # Fall back to Authorization header (for API clients)
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        return auth_header[7:]

    return None


def get_current_user(
    request: Request,
    state: AppState = Depends(get_app_state),
) -> Optional["User"]:
    """
    FastAPI dependency to get the current user (optional).

    In single-user mode, always returns the default user.
    In multi-user mode, returns the authenticated user or None.

    Args:
        request: FastAPI request object
        state: Application state

    Returns:
        User if authenticated, None otherwise

    Example:
        @router.get("/items")
        async def list_items(user: Optional[User] = Depends(get_current_user)):
            if user:
                return {"items": [...], "user": user.email}
            return {"items": [...]}
    """
    token = _get_token_from_request(request)
    return state.auth_service.get_current_user(token)


def require_auth(
    request: Request,
    state: AppState = Depends(get_app_state),
) -> "User":
    """
    FastAPI dependency that requires authentication.

    In single-user mode, always returns the default user.
    In multi-user mode, requires a valid JWT token.

    Args:
        request: FastAPI request object
        state: Application state

    Returns:
        Authenticated User

    Raises:
        HTTPException: 401 if not authenticated in multi-user mode

    Example:
        @router.post("/items")
        async def create_item(user: User = Depends(require_auth)):
            return {"created_by": user.email}
    """
    token = _get_token_from_request(request)
    user = state.auth_service.get_current_user(token)

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


def require_admin(
    request: Request,
    state: AppState = Depends(get_app_state),
) -> "User":
    """
    FastAPI dependency that requires an admin user.

    Gates the operator-only surfaces: manual pipeline triggers, the task
    queue + dead-letter queue, and stored webhook payload inspection.
    In single-user mode the local user is always the operator, so
    this always passes — regardless of the stored ``is_admin`` flag, which
    keeps pre-existing single-user databases working. In multi-user mode it
    requires an authenticated user whose ``is_admin`` flag is set (flipped
    manually in the database).

    Args:
        request: FastAPI request object
        state: Application state

    Returns:
        Authenticated admin User

    Raises:
        HTTPException: 401 if not authenticated, 403 if authenticated but
            not an admin (multi-user mode only).

    Example:
        @router.get("/queue/tasks")
        async def list_queue(_: User = Depends(require_admin)):
            ...
    """
    user = require_auth(request, state)

    if not is_effective_admin(user, state.config):
        raise HTTPException(
            status_code=403,
            detail="Admin access required",
        )

    return user


def is_effective_admin(user: "User", config: "Config") -> bool:
    """The one definition of "is this user an operator right now".

    Single-user mode: the local user is always the operator, regardless of
    the stored flag (keeps pre-existing single-user databases working).
    Multi-user mode: the fresh ``is_admin`` flag on the row. Shared by
    ``require_admin`` and the remote MCP guard (spec #78 Phase 2) so a
    demoted admin loses operator scope on their very next request.
    """
    if not config.multi_user:
        return True
    return bool(user.is_admin)


def user_rate_limit(state: AppState = Depends(get_app_state), user: "User" = Depends(require_auth)) -> None:
    """Spec #104 — per-user request budget on every session router. A
    no-op in single-user mode (the operator is the only user)."""
    if state.config.multi_user:
        enforce_user_rate_limit(user.id, USER_API_LIMIT)


def user_search_rate_limit(state: AppState = Depends(get_app_state), user: "User" = Depends(require_auth)) -> None:
    """Spec #104 — the tighter per-user budget for corpus search."""
    if state.config.multi_user:
        enforce_user_rate_limit(user.id, USER_SEARCH_LIMIT, "user_search")


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def enforce_read_only(
    request: Request,
    state: AppState = Depends(get_app_state),
    user: "User" = Depends(require_auth),
) -> None:
    """Spec #104 — panic mode's blunt second layer, on every session router.

    With ``read_only`` on, a non-admin ``POST`` / ``PATCH`` / ``PUT`` /
    ``DELETE`` gets 503. No costly path relies on this: each one checks its
    own switch in the service (a ``GET`` can start a translation). The
    ``require_auth`` dependency is the router's own, cached per request.
    """
    if request.method in _READ_METHODS or state.abuse is None:
        return
    if not state.abuse.settings.get("read_only") or is_effective_admin(user, state.config):
        return
    raise ReadOnlyError()
