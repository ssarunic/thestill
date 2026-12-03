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

"""Repository backend selector (spec #44).

Single wiring point that returns SQLite- or Postgres-backed persistence based
on config, replacing the hardcoded ``Sqlite*Repository(db_path=…)`` call sites
across cli / web / mcp. When ``config.database_url`` is set, Postgres
implementations are returned (after a one-time idempotent schema bootstrap);
otherwise the SQLite path is used, so local and self-hosted keep working with
zero config change.

Everything is lazy-imported per backend: a SQLite-only install never imports
psycopg, and vice versa.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from .analytics_repository import AnalyticsRepository, UnavailableAnalyticsRepository
from .audit_log_repository import AuditLogRepository
from .briefing_delivery_repository import BriefingDeliveryRepository
from .briefing_repository import BriefingRepository
from .briefing_schedule_repository import BriefingScheduleRepository
from .connector_day_repository import ConnectorDayRepository
from .edition_repository import EditionRepository
from .episode_view_repository import EpisodeViewRepository
from .inbox_repository import InboxRepository
from .link_decision_repository import LinkDecisionRepository
from .listening_progress_repository import ListeningProgressRepository
from .mcp_token_repository import McpTokenRepository
from .oauth_repository import OAuthRepository
from .podcast_follower_repository import PodcastFollowerRepository
from .public_page_view_repository import PublicPageViewRepository
from .quote_share_repository import QuoteShareRepository
from .report_repository import ReportRepository
from .settings_repository import SettingsRepository
from .suspended_follow_repository import SuspendedFollowRepository
from .sync_track_repository import SyncTrackRepository
from .transcript_edit_repository import TranscriptEditRepository
from .usage_event_repository import UsageEventRepository
from .user_directory_repository import UserDirectoryRepository
from .user_message_repository import UserMessageRepository
from .user_repository import UserRepository

if TYPE_CHECKING:
    from ..utils.config import Config


def uses_postgres(config: "Config") -> bool:
    """True when a Postgres DSN is configured (``DATABASE_URL`` set)."""
    return bool(getattr(config, "database_url", "") or "")


def ping(config: "Config") -> None:
    """Cheap DB round-trip for readiness probes (spec #66). Raises on failure.

    Backend-resolved like every other helper here; deliberately opens a
    fresh short-lived connection rather than borrowing a repository, so a
    wedged pool or a dead server both surface.
    """
    if uses_postgres(config):
        import psycopg

        with psycopg.connect(config.database_url, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return

    import sqlite3
    from pathlib import Path

    # mode=rw refuses to create a missing file — a deleted database must
    # never probe as ready (default connect() would silently create an
    # empty one and pass). Requiring the podcasts table also fails an
    # empty shell file that no repository has ever bootstrapped.
    # as_uri() percent-encodes URI delimiters (?, #, %) in the path, so a
    # filename containing them can't smuggle in query parameters and
    # silently drop mode=rw.
    db_uri = Path(config.database_path).resolve().as_uri() + "?mode=rw"
    conn = sqlite3.connect(db_uri, uri=True, timeout=3)
    try:
        row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='podcasts'").fetchone()
        if row is None:
            raise RuntimeError("sqlite database exists but is missing the podcasts table")
    finally:
        conn.close()


_schema_lock = threading.Lock()
_schema_ready: set[str] = set()


def _ensure_pg_schema(dsn: str, config: Optional["Config"] = None) -> None:
    """One-time idempotent typed-schema bootstrap per DSN per process.

    The pgvector column width is resolved from the configured embedding
    model via ``search.base.embedding_dim_for`` so a non-384-dim model gets
    a matching schema instead of insert-time dimension errors.
    """
    with _schema_lock:
        if dsn in _schema_ready:
            return
        from ..search.base import DEFAULT_EMBEDDING_MODEL, embedding_dim_for
        from .postgres_schema import ensure_schema

        model = getattr(config, "embedding_model", None) or DEFAULT_EMBEDDING_MODEL
        ensure_schema(dsn, embedding_dim=embedding_dim_for(model))
        _schema_ready.add(dsn)


@dataclass
class RepositoryBundle:
    """Everything the entry points need, backend-resolved once.

    ``podcast`` satisfies both PodcastRepository and EpisodeRepository (both
    concrete classes implement the two ABCs). ``entity`` / ``pending_ops`` /
    ``queue_manager`` are typed loosely because their interfaces live in
    their own modules (EntityRepository / PendingOperationsRepository) and the
    queue is duck-typed by the worker.
    """

    backend: str  # "sqlite" | "postgres"
    podcast: Any
    user: UserRepository
    follower: PodcastFollowerRepository
    inbox: InboxRepository
    briefing: BriefingRepository
    briefing_schedule: BriefingScheduleRepository
    briefing_delivery: BriefingDeliveryRepository
    # Spec #118 — lifecycle message ledger.
    user_message: UserMessageRepository
    mcp_token: McpTokenRepository
    oauth: OAuthRepository
    listening_progress: ListeningProgressRepository
    link_decision: LinkDecisionRepository
    legacy_claim: Any
    pending_ops: Any
    entity: Any
    queue_manager: Any
    # Spec #95 Layer A; Postgres only, the unavailable stub on SQLite.
    analytics: AnalyticsRepository
    # Spec #103: first episode opens, and signed-out public page views.
    episode_view: EpisodeViewRepository
    public_page_view: PublicPageViewRepository
    quote_share: QuoteShareRepository
    # Spec #121: the weekly Who said what editions.
    edition: EditionRepository
    # Spec #121 A3 / #86: reader reports ("Report a mistake").
    report: ReportRepository
    # Spec #111: reader-local days with a successful connector call.
    connector_day: ConnectorDayRepository
    # Spec #116: which sync track file describes each episode's transcript.
    sync_track: SyncTrackRepository
    # Spec #104: runtime switches, the admin audit log, a banned user's
    # follows moved aside, and the operator's cross-user listing.
    settings: SettingsRepository
    audit_log: AuditLogRepository
    suspended_follow: SuspendedFollowRepository
    user_directory: UserDirectoryRepository
    # Spec #104 Phase 2: the per-user usage ledger behind quotas.
    usage: UsageEventRepository
    # Spec #110: the transcript editor's append-only op log.
    transcript_edit: TranscriptEditRepository


def make_repositories(config: "Config") -> RepositoryBundle:
    """Return the full backend-resolved persistence bundle."""
    if uses_postgres(config):
        dsn = config.database_url
        _ensure_pg_schema(dsn, config)

        from ..core.postgres_queue_manager import PostgresQueueManager
        from ..models.user import DEFAULT_USER_EMAIL
        from .postgres_analytics_repository import PostgresAnalyticsRepository
        from .postgres_audit_log_repository import PostgresAuditLogRepository
        from .postgres_briefing_delivery_repository import PostgresBriefingDeliveryRepository
        from .postgres_briefing_repository import PostgresBriefingRepository
        from .postgres_briefing_schedule_repository import PostgresBriefingScheduleRepository
        from .postgres_connector_day_repository import PostgresConnectorDayRepository
        from .postgres_edition_repository import PostgresEditionRepository
        from .postgres_entity_repository import PostgresEntityRepository
        from .postgres_episode_view_repository import PostgresEpisodeViewRepository
        from .postgres_inbox_repository import PostgresInboxRepository
        from .postgres_legacy_claim_repository import PostgresLegacyClaimRepository
        from .postgres_link_decision_repository import PostgresLinkDecisionRepository
        from .postgres_listening_progress_repository import PostgresListeningProgressRepository
        from .postgres_mcp_token_repository import PostgresMcpTokenRepository
        from .postgres_oauth_repository import PostgresOAuthRepository
        from .postgres_pending_operations_repository import PostgresPendingOperationsRepository
        from .postgres_podcast_follower_repository import PostgresPodcastFollowerRepository
        from .postgres_podcast_repository import PostgresPodcastRepository
        from .postgres_public_page_view_repository import PostgresPublicPageViewRepository
        from .postgres_quote_share_repository import PostgresQuoteShareRepository
        from .postgres_report_repository import PostgresReportRepository
        from .postgres_settings_repository import PostgresSettingsRepository
        from .postgres_suspended_follow_repository import PostgresSuspendedFollowRepository
        from .postgres_sync_track_repository import PostgresSyncTrackRepository
        from .postgres_transcript_edit_repository import PostgresTranscriptEditRepository
        from .postgres_usage_event_repository import PostgresUsageEventRepository
        from .postgres_user_directory_repository import PostgresUserDirectoryRepository
        from .postgres_user_message_repository import PostgresUserMessageRepository
        from .postgres_user_repository import PostgresUserRepository

        return RepositoryBundle(
            backend="postgres",
            podcast=PostgresPodcastRepository(dsn),
            user=PostgresUserRepository(dsn),
            follower=PostgresPodcastFollowerRepository(dsn),
            inbox=PostgresInboxRepository(dsn),
            briefing=PostgresBriefingRepository(dsn),
            briefing_schedule=PostgresBriefingScheduleRepository(dsn),
            briefing_delivery=PostgresBriefingDeliveryRepository(dsn),
            user_message=PostgresUserMessageRepository(dsn),
            mcp_token=PostgresMcpTokenRepository(dsn),
            oauth=PostgresOAuthRepository(dsn),
            listening_progress=PostgresListeningProgressRepository(dsn),
            link_decision=PostgresLinkDecisionRepository(dsn),
            legacy_claim=PostgresLegacyClaimRepository(dsn),
            pending_ops=PostgresPendingOperationsRepository(dsn),
            entity=PostgresEntityRepository(dsn),
            queue_manager=PostgresQueueManager(dsn),
            analytics=PostgresAnalyticsRepository(dsn, exclude_emails=(DEFAULT_USER_EMAIL,)),
            episode_view=PostgresEpisodeViewRepository(dsn),
            public_page_view=PostgresPublicPageViewRepository(dsn),
            quote_share=PostgresQuoteShareRepository(dsn),
            edition=PostgresEditionRepository(dsn),
            report=PostgresReportRepository(dsn),
            connector_day=PostgresConnectorDayRepository(dsn),
            sync_track=PostgresSyncTrackRepository(dsn),
            settings=PostgresSettingsRepository(dsn),
            audit_log=PostgresAuditLogRepository(dsn),
            suspended_follow=PostgresSuspendedFollowRepository(dsn),
            user_directory=PostgresUserDirectoryRepository(dsn),
            usage=PostgresUsageEventRepository(dsn),
            transcript_edit=PostgresTranscriptEditRepository(dsn),
        )

    db_path = str(config.database_path)
    from ..core.queue_manager import QueueManager
    from .sqlite_audit_log_repository import SqliteAuditLogRepository
    from .sqlite_briefing_delivery_repository import SqliteBriefingDeliveryRepository
    from .sqlite_briefing_repository import SqliteBriefingRepository
    from .sqlite_briefing_schedule_repository import SqliteBriefingScheduleRepository
    from .sqlite_connector_day_repository import SqliteConnectorDayRepository
    from .sqlite_edition_repository import SqliteEditionRepository
    from .sqlite_entity_repository import SqliteEntityRepository
    from .sqlite_episode_view_repository import SqliteEpisodeViewRepository
    from .sqlite_inbox_repository import SqliteInboxRepository
    from .sqlite_legacy_claim_repository import SqliteLegacyClaimRepository
    from .sqlite_link_decision_repository import SqliteLinkDecisionRepository
    from .sqlite_listening_progress_repository import SqliteListeningProgressRepository
    from .sqlite_mcp_token_repository import SqliteMcpTokenRepository
    from .sqlite_oauth_repository import SqliteOAuthRepository
    from .sqlite_pending_operations_repository import SqlitePendingOperationsRepository
    from .sqlite_podcast_follower_repository import SqlitePodcastFollowerRepository
    from .sqlite_podcast_repository import SqlitePodcastRepository
    from .sqlite_public_page_view_repository import SqlitePublicPageViewRepository
    from .sqlite_quote_share_repository import SqliteQuoteShareRepository
    from .sqlite_report_repository import SqliteReportRepository
    from .sqlite_settings_repository import SqliteSettingsRepository
    from .sqlite_suspended_follow_repository import SqliteSuspendedFollowRepository
    from .sqlite_sync_track_repository import SqliteSyncTrackRepository
    from .sqlite_transcript_edit_repository import SqliteTranscriptEditRepository
    from .sqlite_usage_event_repository import SqliteUsageEventRepository
    from .sqlite_user_directory_repository import SqliteUserDirectoryRepository
    from .sqlite_user_message_repository import SqliteUserMessageRepository
    from .sqlite_user_repository import SqliteUserRepository

    return RepositoryBundle(
        backend="sqlite",
        podcast=SqlitePodcastRepository(db_path=db_path),
        user=SqliteUserRepository(db_path=db_path),
        follower=SqlitePodcastFollowerRepository(db_path=db_path),
        inbox=SqliteInboxRepository(db_path=db_path),
        briefing=SqliteBriefingRepository(db_path=db_path),
        briefing_schedule=SqliteBriefingScheduleRepository(db_path=db_path),
        briefing_delivery=SqliteBriefingDeliveryRepository(db_path=db_path),
        user_message=SqliteUserMessageRepository(db_path=db_path),
        mcp_token=SqliteMcpTokenRepository(db_path=db_path),
        oauth=SqliteOAuthRepository(db_path=db_path),
        listening_progress=SqliteListeningProgressRepository(db_path=db_path),
        link_decision=SqliteLinkDecisionRepository(db_path=db_path),
        legacy_claim=SqliteLegacyClaimRepository(db_path=db_path),
        pending_ops=SqlitePendingOperationsRepository(db_path=db_path),
        entity=SqliteEntityRepository(db_path=db_path),
        queue_manager=QueueManager(db_path),
        analytics=UnavailableAnalyticsRepository(),
        episode_view=SqliteEpisodeViewRepository(db_path=db_path),
        public_page_view=SqlitePublicPageViewRepository(db_path=db_path),
        quote_share=SqliteQuoteShareRepository(db_path=db_path),
        edition=SqliteEditionRepository(db_path=db_path),
        report=SqliteReportRepository(db_path=db_path),
        connector_day=SqliteConnectorDayRepository(db_path=db_path),
        sync_track=SqliteSyncTrackRepository(db_path=db_path),
        settings=SqliteSettingsRepository(db_path=db_path),
        audit_log=SqliteAuditLogRepository(db_path=db_path),
        suspended_follow=SqliteSuspendedFollowRepository(db_path=db_path),
        user_directory=SqliteUserDirectoryRepository(db_path=db_path),
        usage=SqliteUsageEventRepository(db_path=db_path),
        transcript_edit=SqliteTranscriptEditRepository(db_path=db_path),
    )


def make_user_repository(config: "Config") -> UserRepository:
    """Return just the configured user repository (kept for callers that
    only need auth; prefers the bundle for full wiring)."""
    if uses_postgres(config):
        _ensure_pg_schema(config.database_url, config)
        from .postgres_user_repository import PostgresUserRepository

        return PostgresUserRepository(config.database_url)

    from .sqlite_user_repository import SqliteUserRepository

    return SqliteUserRepository(db_path=config.database_path)


def make_search_backend(config: "Config", embedding_model: Any) -> Any:
    """Return the configured SearchBackend (pgvector or sqlite-vec)."""
    options = _rerank_options(config)
    if uses_postgres(config):
        _ensure_pg_schema(config.database_url, config)
        from ..search.pgvector_client import PgVectorBackend

        return PgVectorBackend(dsn=config.database_url, embedding_model=embedding_model, **options)

    from ..search.sqlite_vec_client import SqliteVecBackend

    return SqliteVecBackend(db_path=str(config.database_path), embedding_model=embedding_model, **options)


def _rerank_options(config: "Config") -> dict:
    """Spec #89 reranker + entity-leg options; empty model name = reranker off."""
    model_name = (getattr(config, "search_reranker_model", "") or "").strip()
    reranker = None
    if model_name:
        from ..search.reranker import Reranker

        reranker = Reranker(model_name)
    return {
        "reranker": reranker,
        "rerank_pool": int(getattr(config, "search_rerank_pool", 20)),
        "rerank_min_score": float(getattr(config, "search_rerank_min_score", 0.01)),
        "rerank_semantic_min_score": float(getattr(config, "search_rerank_semantic_min_score", 0.05)),
        "entity_leg": bool(getattr(config, "search_entity_leg", False)),
    }


def make_chunk_writer(config: "Config", embedding_model: Any) -> Any:
    """Return the configured chunk writer (pgvector or sqlite-vec)."""
    if uses_postgres(config):
        _ensure_pg_schema(config.database_url, config)
        from ..core.postgres_chunk_writer import PostgresChunkWriter

        return PostgresChunkWriter(dsn=config.database_url, embedding_model=embedding_model)

    from ..core.chunk_writer import ChunkWriter

    return ChunkWriter(db_path=str(config.database_path), embedding_model=embedding_model)


def make_queue_manager(config: "Config") -> Any:
    """Return the configured queue manager (SKIP LOCKED on Postgres)."""
    if uses_postgres(config):
        _ensure_pg_schema(config.database_url, config)
        from ..core.postgres_queue_manager import PostgresQueueManager

        return PostgresQueueManager(config.database_url)

    from ..core.queue_manager import QueueManager

    return QueueManager(str(config.database_path))
