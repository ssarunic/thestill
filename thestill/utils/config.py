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

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Optional

import structlog
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic.config import ConfigDict

from .file_storage import FileStorage, make_storage
from .path_manager import PathManager
from .redirect_uris import is_loopback_uri

if TYPE_CHECKING:
    from ..core.queue_manager import TaskStage

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Spec #48 — background refresh scheduler knobs.
#
# Standalone env getters (not Config fields) so the podcast repository and the
# scheduler can read them without constructing the full Config. All ship the
# queued path DARK: the scheduler and the queued refresh path are both
# disabled by default and flip per deployment via env.
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid_int_env_using_default", env=name, value=raw, default=default)
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def is_platform_links_enabled() -> bool:
    """Spec #87 — resolve per-episode platform links after refresh + via the CLI."""
    return _env_bool("PLATFORM_LINKS_ENABLED", True)


def get_platform_links_recheck_hours() -> int:
    """Spec #87 — hours a not-found row suppresses another lookup for that episode."""
    return max(1, _env_int("PLATFORM_LINKS_RECHECK_HOURS", 24))


def get_platform_links_young_recheck_hours() -> int:
    """Spec #87 — the shorter suppression for an episode still inside its young window."""
    return max(1, _env_int("PLATFORM_LINKS_YOUNG_RECHECK_HOURS", 2))


def get_platform_links_young_age_hours() -> int:
    """Spec #87 — how long after ``pub_date`` an episode is rechecked at the young interval; 0 disables."""
    return max(0, _env_int("PLATFORM_LINKS_YOUNG_AGE_HOURS", 48))


def get_platform_links_youtube_discovery_days() -> int:
    """Spec #87 Phase 3d — days before a show without a verified YouTube channel is searched again; 0 disables."""
    return max(0, _env_int("PLATFORM_LINKS_YOUTUBE_DISCOVERY_DAYS", 7))


def get_summary_profiles_enabled() -> list[str]:
    """Spec #98 — genre summary profiles that may be chosen; ``general`` is always on."""
    return [key.strip().lower() for key in os.getenv("SUMMARY_PROFILES_ENABLED", "").split(",") if key.strip()]


def get_default_refresh_interval_seconds() -> int:
    """Seeded/initial per-feed refresh interval (default 1h)."""
    return _env_int("REFRESH_DEFAULT_INTERVAL_SECONDS", 3600)


def get_refresh_min_interval_seconds() -> int:
    """AIMD lower clamp — never poll a feed faster than this (default 15m)."""
    return _env_int("REFRESH_MIN_INTERVAL_SECONDS", 900)


def get_refresh_max_interval_seconds() -> int:
    """AIMD upper clamp — back off no slower than this (default 24h)."""
    return _env_int("REFRESH_MAX_INTERVAL_SECONDS", 86400)


def is_refresh_via_queue_enabled() -> bool:
    """When true, ``thestill refresh`` and the scheduler enqueue REFRESH_FEED
    tasks instead of running the inline batch (spec #48). Default: off."""
    return _env_bool("REFRESH_VIA_QUEUE", False)


def is_refresh_scheduler_enabled() -> bool:
    """When true, the web server runs the background scheduler tick that
    enqueues due feeds. Default: off (ships dark)."""
    return _env_bool("REFRESH_SCHEDULER_ENABLED", False)


def is_refresh_on_open_enabled() -> bool:
    """Spec #74 — when true, opening a podcast's detail page enqueues one
    throttled ``REFRESH_FEED`` for that feed (discovery only for feeds nobody
    follows; discovery + processing for followed ones). Default: on. Turn off
    for scratch/E2E servers alongside ``REFRESH_SCHEDULER_ENABLED``."""
    return _env_bool("REFRESH_ON_OPEN_ENABLED", True)


def get_refresh_scheduler_tick_seconds() -> int:
    """How often the scheduler scans for due feeds (default 60s). This is the
    scheduling granularity, NOT the per-feed poll interval."""
    return _env_int("REFRESH_SCHEDULER_TICK_SECONDS", 60)


def get_quarantine_probe_interval_seconds() -> int:
    """Spec #60 — how long a ``feed_gone``/``invalid_content`` quarantine sits
    before one automatic re-probe attempt (default weekly). ``auth_required``
    and ``blocked_unsafe`` quarantines are never auto-probed."""
    return _env_int("REFRESH_QUARANTINE_PROBE_INTERVAL_SECONDS", 7 * 86400)


# ---------------------------------------------------------------------------
# Spec #50 — scheduled briefings knobs. Same standalone-getter pattern as the
# #48 refresh scheduler. The scheduler itself always runs.
# ---------------------------------------------------------------------------
def get_briefing_scheduler_tick_seconds() -> int:
    """How often the scheduler scans for due briefing schedules (default
    60s). Scheduling granularity, NOT the per-user cadence."""
    return _env_int("BRIEFING_SCHEDULER_TICK_SECONDS", 60)


def get_briefing_scheduler_max_per_tick() -> int:
    """Due-fleet bound per tick (default 50). Generation runs on the tick
    thread, so this caps worst-case tick latency."""
    return _env_int("BRIEFING_SCHEDULER_MAX_PER_TICK", 50)


# ---------------------------------------------------------------------------
# Spec #66 — AWS deployment knobs. Same standalone-getter pattern; ships dark.
# ---------------------------------------------------------------------------
def is_migrate_on_startup_enabled() -> bool:
    """When true (and DATABASE_URL is set), the web server runs
    ``alembic upgrade head`` in-process before serving, so a freshly pulled
    container self-migrates instead of drifting behind the codebase (the
    spec #57 incident: a deployed schema four revisions behind). Default:
    off — operators run migrations out of band."""
    return _env_bool("MIGRATE_ON_STARTUP", False)


# ---------------------------------------------------------------------------
# Spec #49 — queue auto-healing. The worker auto-requeues infra-class
# ``failed`` tasks (DNS / model-runtime / provider outages) once their
# dependency recovers, bounded per-task by a heal-attempt cap. Ships ON for
# self-hosted; flip ``QUEUE_AUTO_HEAL=false`` to fall back to manual retries.
# ---------------------------------------------------------------------------
def is_queue_auto_heal_enabled() -> bool:
    """When true, the task worker runs the periodic terminal-heal loop that
    requeues infra-class ``failed`` tasks. Default: on."""
    return _env_bool("QUEUE_AUTO_HEAL", True)


def get_stale_timeout_seconds_per_stage() -> Dict["TaskStage", float]:
    """Per-stage window after which a ``processing`` row is presumed orphaned.

    At least the stage's handler watchdog plus a margin wherever a watchdog
    exists, and never below the global ``QUEUE_STALE_TIMEOUT_SECONDS``.
    Before 2026-09-16 the window was a flat 30 minutes while compute-related
    was allowed two hours, so a healthy handler had its row requeued under it.
    """
    global_window = float(max(60, _env_int("QUEUE_STALE_TIMEOUT_SECONDS", 1800)))
    margin = float(max(0, _env_int("QUEUE_STALE_TIMEOUT_MARGIN_SECONDS", 600)))
    return {
        stage: (max(global_window, watchdog + margin) if watchdog else global_window)
        for stage, watchdog in get_stage_watchdog_seconds().items()
    }


def get_related_incremental_pool_k() -> int:
    """Seed-pool size for the incremental related-episodes update (spec #56).

    Fixed and corpus-independent: the rail keeps 5 of this many candidates
    per leg. ``DEFAULT_CANDIDATE_CAP`` remains the full rebuild's knob.
    """
    return max(1, _env_int("RELATED_INCREMENTAL_POOL_K", 150))


def is_queue_exit_on_degraded_enabled() -> bool:
    """When true (default), a worker that leaks past ``QUEUE_ABANDONED_THREAD_BUDGET``
    asks its process to exit so the container supervisor restarts it. A failed
    readiness check alone never triggers a Docker restart (2026-09-16)."""
    return _env_bool("QUEUE_EXIT_ON_DEGRADED", True)


def get_queue_heal_interval_seconds() -> int:
    """How often the auto-heal loop sweeps for healable tasks (default 300s)."""
    return _env_int("QUEUE_HEAL_INTERVAL_SECONDS", 300)


def get_queue_heal_cooldown_minutes() -> int:
    """Minimum age since a task's last failure/heal before it is re-requeued
    (default 10m) — avoids requeuing into a still-down dependency."""
    return _env_int("QUEUE_HEAL_COOLDOWN_MINUTES", 10)


def get_queue_max_heal_attempts() -> int:
    """Per-task cap on auto-heal rounds before the row stays terminal and loud
    (default 2). Bounds the loop against a permanently-broken dependency."""
    return _env_int("QUEUE_MAX_HEAL_ATTEMPTS", 2)


def is_queue_circuit_breaker_enabled() -> bool:
    """When true, the worker runs a per-stage circuit breaker that pauses a
    stage after repeated infra failures instead of draining every in-flight
    task's retry budget against a dead dependency (spec #49 L1). Default: on."""
    return _env_bool("QUEUE_CIRCUIT_BREAKER", True)


def get_circuit_failure_threshold() -> int:
    """Infra failures within the window that trip a stage breaker OPEN (default 3)."""
    return _env_int("QUEUE_CIRCUIT_FAILURE_THRESHOLD", 3)


def get_circuit_window_seconds() -> int:
    """Rolling window over which breaker failures are counted (default 120s)."""
    return _env_int("QUEUE_CIRCUIT_WINDOW_SECONDS", 120)


def get_circuit_cooldown_seconds() -> int:
    """How long a stage breaker stays OPEN before a half-open probe (default 60s)."""
    return _env_int("QUEUE_CIRCUIT_COOLDOWN_SECONDS", 60)


# ---------------------------------------------------------------------------
# Spec #49 follow-up — per-stage handler watchdog. A handler that blocks past
# its stage's timeout is presumed wedged: the classic trigger is a network
# socket frozen by a host sleep/suspend with no lower-level timeout, which the
# 2026-07-01 clean stall traced back to. On timeout the worker frees the
# stage's slot so the pipeline keeps flowing; the stale-task reset requeues the
# abandoned row. Defaults are generous (never trip legitimate work) and
# per-stage; ``None`` disables the watchdog for a stage. ``QUEUE_STAGE_WATCHDOG_
# SECONDS`` overrides the base for every stage (0 = disable everywhere).
# ---------------------------------------------------------------------------
def get_stage_watchdog_seconds() -> Dict["TaskStage", Optional[float]]:
    """Resolve the per-stage handler watchdog timeout (seconds).

    Built-in defaults are sized well above any legitimate handler runtime so
    the watchdog only ever fires on a genuine hang. ``QUEUE_STAGE_WATCHDOG_
    SECONDS`` sets a uniform base for every stage; ``0`` disables the watchdog
    entirely (returns ``None`` for every stage).
    """
    from ..core.queue_manager import TaskStage

    # Distinguish "unset" (use per-stage defaults) from an explicit override.
    # An explicit ``0`` (or any non-positive) means "disable the watchdog
    # everywhere" — the documented global kill switch.
    raw = os.getenv("QUEUE_STAGE_WATCHDOG_SECONDS")
    if raw is not None and raw.strip() != "":
        base = _env_int("QUEUE_STAGE_WATCHDOG_SECONDS", 0)
        if base > 0:
            return {stage: float(base) for stage in TaskStage}
        return {stage: None for stage in TaskStage}

    # Per-stage defaults (seconds). Network/LLM stages get a bounded watchdog;
    # transcribe is left unbounded because a long episode on local Whisper can
    # legitimately run for hours and we won't risk killing real work.
    #
    # Sizing rule: the watchdog exists to free a slot from a handler that will
    # NEVER finish (a socket frozen by host sleep — the 2026-07-01 clean stall).
    # It is not a performance budget. Set it well above the slowest legitimate
    # run on the slowest host you deploy to, because abandoning work that would
    # have completed is strictly worse than waiting: Python cannot kill the
    # thread, so the abandoned handler keeps its executor slot while a
    # replacement is claimed into the slot it vacated. That is a leak, and it
    # compounds — see the 2026-08-07 outage, where CPU-bound stages on a 2-vCPU
    # box routinely outran a 1800s budget and wedged every stage at ~21
    # abandonments/hour.
    #
    # The CPU-bound stages below are therefore generous. ``reindex`` generates
    # embeddings and ``compute-related``/``rebuild-cooccurrences`` do corpus-wide
    # aggregation; on a small instance these legitimately take far longer than
    # half an hour.
    defaults: Dict[str, Optional[float]] = {
        "download": 3600.0,
        "downsample": 3600.0,
        "transcribe": None,
        # LLM round-trips: bounded, but generously — a long episode through a
        # rate-limited provider can take a while.
        "clean": 5400.0,
        "summarize": 5400.0,
        # CPU-bound on the deployment host. See the sizing rule above.
        "extract-entities": 7200.0,
        "resolve-entities": 7200.0,
        "reindex": 7200.0,
        "rebuild-cooccurrences": 7200.0,
        "compute-related": 7200.0,
        "enrich-entities": 3600.0,
        "refresh-feed": 1800.0,
    }
    return {stage: defaults.get(stage.value, 1800.0) for stage in TaskStage}


class Config(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    # API Configuration
    openai_api_key: str = ""
    gemini_api_key: str = ""
    anthropic_api_key: str = ""

    # Google Cloud Configuration (for Google Speech-to-Text)
    google_app_credentials: str = ""
    google_cloud_project_id: str = ""
    google_storage_bucket: str = ""

    # ElevenLabs Configuration (for ElevenLabs Speech-to-Text)
    elevenlabs_api_key: str = ""
    elevenlabs_base_url: str = ""  # Override API base URL (for ElevenLabs-compatible servers like Dalston)
    elevenlabs_model: str = "scribe_v1"  # scribe_v1 or scribe_v1_experimental
    elevenlabs_webhook_secret: str = ""  # HMAC secret for webhook signature verification
    elevenlabs_webhook_require_metadata: bool = True  # Require episode_id in webhook callbacks
    elevenlabs_async_threshold_mb: int = 0  # Use async mode for files > N MB (0 = always async)
    webhook_server_port: int = 8000  # Port for background webhook server during transcription

    # Spotify Web API (optional, spec #79). When both are set, Spotify links are
    # resolved through the Web API instead of scraping the public page.
    spotify_client_id: str = ""
    spotify_client_secret: str = ""

    # Dalston Configuration (self-hosted transcription server)
    dalston_base_url: str = ""  # Dalston server URL (e.g., http://localhost:8000)
    dalston_api_key: str = ""  # Optional API key for Dalston authentication
    dalston_model: str = ""  # Transcription model/engine (e.g., whisper-large-v3)

    # Storage Paths
    storage_path: Path = Path("./data")
    database_path: str = ""  # SQLite database path (default: storage_path/podcasts.db)
    # Spec #44 — Postgres backend selector. When ``DATABASE_URL`` is set, the
    # repository factory (``repositories.factory``) returns Postgres-backed
    # implementations; otherwise it falls back to the SQLite path above. Ships
    # empty so local/self-hosted stays on SQLite with zero config change.
    database_url: str = ""  # psycopg DSN, e.g. postgresql://user:pass@host:5432/db

    # Spec #35 — pluggable file storage. ``local`` keeps the historical
    # on-disk behaviour; ``s3`` routes audio/transcript/summary artefacts
    # to AWS S3 in production. The factory fails fast at construction if
    # the selected backend's required fields are missing.
    storage_backend: str = "local"  # local | s3
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_prefix: str = ""  # optional, lets one bucket host multiple deployments
    s3_endpoint_url: str = ""  # leave empty for real AWS; set for LocalStack / MinIO in tests
    s3_kms_key_id: str = ""  # empty = SSE-S3 (AES256); set to switch to SSE-KMS with this CMK

    # Path Manager (initialized after model creation)
    # All path operations should use path_manager methods instead of direct path attributes
    path_manager: Optional[PathManager] = Field(default=None, exclude=True)

    # File Storage backend (initialized after PathManager). Inject this into
    # services instead of using ``Path.read_*`` / ``Path.write_*`` directly.
    file_storage: Optional[FileStorage] = Field(default=None, exclude=True)

    # Processing Configuration
    max_workers: int = 3
    parallel_jobs: int = 1  # Default per-stage capacity; stages below override it individually.
    # Per-stage worker capacity. Each TaskStage is polled by its own loop with
    # its own semaphore, so tuning these lets independent hosts run in
    # parallel (e.g. transcribe on Dalston while clean hits Gemini).
    # A value of 0 or missing falls back to ``parallel_jobs``.
    download_parallel_jobs: Optional[int] = None
    downsample_parallel_jobs: Optional[int] = None
    transcribe_parallel_jobs: Optional[int] = None
    clean_parallel_jobs: Optional[int] = None
    summarize_parallel_jobs: Optional[int] = None
    # Spec #28 entity-branch stages (run async off ``clean``).
    extract_entities_parallel_jobs: Optional[int] = None
    resolve_entities_parallel_jobs: Optional[int] = None
    reindex_parallel_jobs: Optional[int] = None
    # Spec #48 — REFRESH_FEED gets a small RESERVED lane so a feed storm can
    # never starve the heavy stages (transcribe/clean). Defaults to 2 rather
    # than falling back to ``parallel_jobs``.
    refresh_feed_parallel_jobs: Optional[int] = 2
    # Spec #28 §2.10 — sentence-transformers model used to embed
    # transcript segments into the ``chunks`` table for hybrid corpus
    # search. Must be a key in ``thestill.search.base.EMBEDDING_MODEL_DIMS``;
    # the ``chunks_vec`` virtual table is sized at migration time from
    # that dim, so swapping to a model of a different dimension
    # requires a fresh ``chunks`` table.
    embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

    # Spec #89 — cross-encoder reranking for hybrid corpus search. Empty model
    # = off (the gated RRF path). Pool is per leg; min score is on the
    # sigmoid-activated cross-encoder output.
    search_reranker_model: str = ""
    search_rerank_pool: int = 20
    search_rerank_min_score: float = 0.01  # rows the lexical or entity leg found
    search_rerank_semantic_min_score: float = 0.05  # rows only the semantic leg found
    search_entity_leg: bool = False

    chunk_duration_minutes: int = 30
    max_episodes_per_podcast: Optional[int] = None  # Limit episodes per podcast during discovery

    # Refresh Configuration (spec #19)
    # 1 = serial (historical behavior); raise to enable ThreadPoolExecutor over feeds.
    refresh_max_workers: int = 1
    # Per-host concurrency cap so bursts don't hammer Megaphone/Libsyn/Transistor.
    refresh_max_per_host: int = 2

    # Transcription Configuration
    transcription_provider: str = "whisper"  # whisper, parakeet, google, or elevenlabs
    whisper_model: str = "base"
    whisper_device: str = "auto"

    # Speaker Diarization Configuration
    enable_diarization: bool = False
    diarization_model: str = "pyannote/speaker-diarization-3.1"
    huggingface_token: str = ""
    min_speakers: Optional[int] = None
    max_speakers: Optional[int] = None

    # LLM Configuration
    llm_provider: str = "openai"  # openai, ollama, gemini, or anthropic

    # OpenAI Configuration
    openai_model: str = "gpt-5.2"
    openai_reasoning_effort: Optional[str] = None  # Reasoning effort for GPT-5.x models (none/low/medium/high/xhigh)

    # Ollama Configuration
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "gemma3:4b"

    # Gemini Configuration
    gemini_model: str = "gemini-3.1-pro-preview"  # gemini-3-pro-preview is no longer served
    gemini_thinking_level: Optional[str] = (
        None  # Thinking level for Gemini 3 models (low/high for Pro, minimal/low/medium/high for Flash)
    )

    # Anthropic Configuration
    anthropic_model: str = "claude-sonnet-4-5-20250929"

    # Mistral Configuration
    mistral_api_key: str = ""
    mistral_model: str = "mistral-large-latest"

    # Transcript Cleaning Configuration (legacy - used during transcription step only)
    enable_transcript_cleaning: bool = False  # Enable LLM-based transcript cleaning
    cleaning_provider: str = "gemini"  # Provider for cleaning (openai, ollama, gemini, or anthropic)
    cleaning_model: str = "gemini-3-flash-preview"  # Model for cleaning (Gemini 3 Flash is fast and cost-effective)
    cleaning_chunk_size: int = 20000  # Max tokens per chunk
    cleaning_overlap_pct: float = 0.15  # Overlap percentage (0.10 = 10%)
    cleaning_extract_entities: bool = True  # Extract entities for consistency

    # Eval judge configuration (spec #53). The judge is pinned
    # independently of the pipeline LLM so quality scores stay comparable
    # across pipeline model changes; prefer a dated snapshot from a
    # different model family than the one producing the judged artifacts
    # (self-preference bias). Empty = fall back to the pipeline provider
    # (allowed, but runs are marked ``pinned: false``).
    eval_judge_provider: str = ""  # openai, ollama, gemini, anthropic, or mistral
    eval_judge_model: str = ""  # dated snapshot id, not a floating alias
    eval_judge_temperature: float = 0.0

    # Cleanup Configuration
    cleanup_days: int = 30
    delete_audio_after_processing: bool = False  # Delete audio files after each pipeline stage completes
    # Spec #116 — write a sync track for each transcribed episode. Off stops
    # new tracks; existing ones stay.
    sync_tracks_enabled: bool = True
    # Spec #116 Phase 2 — the reader aligns the transcript with the
    # listener's copy of the audio. On by default; the setting exists to
    # turn it off. It grants the ``drift.align`` permission (admins only
    # for now), so off means nobody holds it.
    drift_alignment_enabled: bool = True

    # Debug/Testing Configuration
    debug_clip_duration: Optional[int] = None  # Clip audio to N seconds for testing

    # Narration Configuration (spec #33). Default duration is the
    # ``medium`` preset; flip ``narration_enabled`` on once fallback rates
    # are measured in production (spec #33 §"Migration Strategy").
    narration_enabled: bool = False
    narration_default_duration_seconds: int = 300
    # Spec #77 — anchor voice and writer tuning. ``narration_anchor_prompt``
    # is the basename of a file under ``services/narration_prompts``
    # (``conversational_v2`` | ``conversational_anchor`` | ``newsroom_anchor``); the stated-target
    # ratio is the share of the word budget the writer is told (validation
    # keeps the full budget); the material cap bounds per-episode summary
    # text fed to the writer.
    narration_anchor_prompt: str = "conversational_v2"
    narration_stated_target_ratio: float = 0.8
    narration_material_max_words: int = 400

    # When a user follows a podcast, deliver up to N most-recent published
    # episodes as the on-follow seed so the inbox is non-empty immediately.
    inbox_seed_on_follow: int = 2

    # Throttle window for per-user briefings (spec #36): within this many
    # seconds of the previous briefing, ``BriefingService.generate_for_user``
    # returns the existing briefing rather than creating a new one. Default
    # 6 hours — short enough to allow a same-day refresh, long enough to
    # avoid double-coverage from accidental double-runs.
    briefing_min_interval_seconds: int = 6 * 60 * 60

    # Spec #55 — defer a briefing while followed, pre-cutoff episodes still
    # have active pipeline work. Zero preserves the pre-gate behavior.
    briefing_readiness_grace_minutes: int = 60

    # Briefing email delivery (spec #51). ``none`` short-circuits the
    # delivery pass entirely: no delivery rows, no sends, checkbox hidden
    # in the UI — #50 deployments without email config pay zero overhead.
    email_provider: str = "none"  # smtp | ses | none
    email_from: str = ""  # e.g. "Thestill <briefings@example.com>"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    ses_region: str = ""  # SES uses the ambient AWS credential chain (#43)
    briefing_email_max_attempts: int = 3
    briefing_email_backoff_seconds: int = 300  # doubled per attempt
    # Signs unsubscribe links. Falls back to jwt_secret_key when unset,
    # but a dedicated secret keeps the no-expiry unsubscribe guarantee
    # alive across an auth-secret rotation (rotating JWT_SECRET_KEY is the
    # standard response to a session-token leak; it must not dead-link
    # every already-delivered email).
    unsubscribe_secret: str = ""
    # Lifecycle email (welcome + product tips, spec #118). The env default
    # for the ``lifecycle_email_enabled`` runtime switch; ships off so the
    # operator previews the copy (``thestill lifecycle preview``) first.
    lifecycle_email_enabled: bool = False

    # Authentication Configuration
    multi_user: bool = False  # False = single-user (local), True = multi-user (hosted)
    google_client_id: str = ""  # Google OAuth client ID (required for multi-user)
    google_client_secret: str = ""  # Google OAuth client secret (required for multi-user)
    jwt_secret_key: str = ""  # Secret key for signing JWTs
    jwt_algorithm: str = "HS256"  # JWT signing algorithm
    jwt_expire_days: int = 30  # JWT token expiration in days
    # Spec #104 — env defaults for the runtime signup gate. A row in
    # ``app_settings`` overrides them (``thestill settings set``).
    signup_mode: str = "open"  # open | allowlist | closed
    signup_allowlist: list[str] = Field(default_factory=list)  # "a@x.com" or "@x.com"
    # Shown on /login when an account is disabled or signups are paused.
    admin_contact_email: str = ""
    # Spec #104 Phase 2 — per-user daily limits (rolling 24h; 0 = unlimited;
    # admins exempt). ``quota_overrides`` in app_settings raises or lowers
    # them per user. With quota_enforce off, refusals are only logged.
    quota_feeds_introduced_per_day: int = 10
    quota_follows_total: int = 200
    quota_follows_per_day: int = 50
    quota_imports_per_day: int = 5
    quota_translations_per_day: int = 20
    quota_narrations_per_day: int = 3
    # Spec #121 A3: "Report a mistake" submissions per reader per 24 hours.
    reports_per_day: int = 20
    quota_enforce: bool = True
    # A reservation older than this is released by housekeeping (a process
    # died between reserve and settle); longer than any paid call.
    quota_reservation_ttl_seconds: int = 900
    # Spec #104 Phase 3 — operator alerts. Email goes through EMAIL_PROVIDER
    # (log only when that is "none"); the webhook accepts ntfy / Slack /
    # Discord incoming-webhook URLs. Thresholds are the env defaults of the
    # ``alerts`` runtime setting.
    admin_alert_email: list[str] = Field(default_factory=list)
    alert_webhook_url: str = ""
    admin_digest_hour: int = 8  # server-local hour of the daily digest
    admin_digest_always: bool = False  # send even on a quiet day
    alert_quota_pressure: int = 5  # quota refusals by one user in an hour
    alert_rate_limit_pressure: int = 50  # rate-limit hits by one user in an hour (per worker)
    alert_signup_spike: int = 10  # new accounts in an hour
    alert_feed_spike: int = 30  # feeds brought in, all users, in an hour
    alert_queue_backlog: int = 500  # pending pipeline tasks
    alert_spend_breaker_minutes: int = 0  # audio minutes queued in 24h; 0 = off
    alert_spend_breaker_action: str = "none"  # none | pause_new_feeds

    # Deployment / Web Surface Configuration
    # "production" locks down cookies, docs endpoints, CORS and verbose errors.
    # "development" keeps the ergonomic defaults for local dev.
    environment: str = "production"  # production | development
    # Auth cookie transport. Defaults to True; only flip via COOKIE_SECURE=false
    # explicitly for local http dev.
    cookie_secure: bool = True
    # CORS origins. Comma-separated in env (ALLOWED_ORIGINS=https://a,https://b).
    # Empty list = no cross-origin access allowed.
    allowed_origins: list[str] = Field(default_factory=list)
    # IPs of reverse proxies we trust to set X-Forwarded-* headers. Anything
    # else is ignored, so an attacker-controlled Host header cannot influence
    # OAuth redirect construction. Comma-separated in env.
    trusted_proxies: list[str] = Field(default_factory=list)
    # Canonical public URL — used to build OAuth redirects when the request
    # does NOT come from a trusted proxy. Must include scheme.
    public_base_url: str = ""
    # Spec #94 — signed-out public pages (API under /api/public, page-shell
    # head tags, robots.txt, sitemap.xml). Multi-user mode only.
    public_pages_enabled: bool = True
    # Spec #105 — server-written page content inside ``#root`` for signed-out
    # requests. The env default of the ``public_prerender_enabled`` runtime
    # switch; the cap bounds uncached builds across the process (over it,
    # a request gets today's head-only shell).
    public_prerender_enabled: bool = True
    prerender_max_concurrent: int = 4
    prerender_slot_wait_seconds: float = 5.0
    # Spec #105 Phase 4 — IndexNow key (8-128 letters, digits or dashes),
    # served at /<key>.txt; empty turns the pings off.
    indexnow_key: str = ""
    # OpenAPI docs / redoc. On in dev; on in prod only if explicitly enabled.
    enable_docs: bool = False
    # Spec #95 Layer B — product usage events to PostHog Cloud (EU). Off
    # unless a project key is set, and always off in single-user mode. The
    # browser sends through the same-origin ``/ingest`` proxy (Caddy); the
    # server SDK sends to ``posthog_host`` directly.
    posthog_project_key: str = ""
    posthog_host: str = "https://eu.i.posthog.com"
    analytics_events_enabled: bool = True
    # Hard cap on any user-triggered audio download. Attackers controlling an
    # RSS feed can otherwise point us at a 100 GB file. Default 2 GiB.
    max_audio_bytes: int = 2 * 1024 * 1024 * 1024
    # Request body cap for the webhook endpoint (bytes). Default 1 MiB.
    max_webhook_body_bytes: int = 1 * 1024 * 1024

    # Remote MCP over Streamable HTTP (spec #78). On by default since Phase
    # 2: the mount is inert until a user mints a per-user token from their
    # Settings page (stored hashed, scoped, rate-limited, expiring), and a
    # token can never exceed that user's own web session. Opt out with
    # MCP_HTTP_ENABLED=false.
    mcp_http_enabled: bool = True
    # Token lifetime in days; 0 = never expires. Rotating resets it.
    mcp_token_ttl_days: int = 90
    # Per-token HTTP request limit on the /mcp endpoint (429 above it).
    mcp_token_requests_per_minute: int = 120
    # Spec #109 — standard OAuth on the remote MCP server: thestill as its
    # own authorization server and a bearer-token guard on the exact /mcp
    # path, beside the personal URLs. Off until tested end to end.
    mcp_oauth_enabled: bool = False

    # Entity linking (spec #81). ``live`` looks names up in live Wikidata and
    # lets an LLM choose among the candidates; ``refined`` is the 2022 ReFinED
    # model, kept for installs that still have the ``entities`` extra.
    # Provider/model empty = the cleaning provider and model.
    entity_linker: str = "live"  # live | refined
    entity_linking_provider: str = ""
    entity_linking_model: str = ""
    entity_linking_min_confidence: str = "medium"  # lowest chooser confidence that links: low | medium | high
    entity_linking_none_ttl_days: int = 30  # re-check a name that did not link after this long
    wikidata_max_rps: float = 5.0  # process-wide ceiling on Wikidata search requests
    # Spec #92: the summary's Resource List seeds entity extraction and gives
    # the linker each item's kind and gloss. Off = no summary read at all.
    entity_resource_seeds_enabled: bool = False
    resource_grounding_window_s: float = 90.0  # how close to its citation a one-word item must be said

    # Entity enrichment (spec #45 Tier 0) — Wikidata + Wikipedia fetching.
    enrichment_request_delay_sec: float = 0.5  # politeness delay between Wikimedia requests
    enrichment_wikipedia_lang: str = "en"  # language edition for sitelinks + summaries
    enrichment_max_age_days: int = 30  # re-check enrichment older than this
    enrichment_user_agent: str = "thestill-podcast-pipeline/0.1 (https://github.com/sasasarunic/thestill)"
    # Spec #47 — cap entities enriched per ENRICH_ENTITIES task so one
    # coalesced batch can't burst thousands of Wikimedia requests inline.
    # Overflow is picked up by the scheduled ``enrich-entities`` sweep.
    enrichment_max_per_task: int = 200

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Initialize PathManager for centralized path management
        self.path_manager = PathManager(str(self.storage_path))

        # Set default database path if not provided
        if not self.database_path:
            self.database_path = str(self.storage_path / "podcasts.db")

        self._ensure_directories()

        # Spec #35 — construct the FileStorage backend once here so CLI /
        # web / MCP bootstraps all share the same instance (the pattern the
        # PathManager already follows). The factory fails fast on missing
        # required config (e.g. STORAGE_BACKEND=s3 without S3_BUCKET).
        self.file_storage = make_storage(self)

    def _ensure_directories(self):
        """Create necessary directories if they don't exist"""
        # Use PathManager to ensure all directories exist
        self.path_manager.ensure_directories_exist()

    def get_parallel_jobs_per_stage(self) -> Dict["TaskStage", int]:
        """
        Resolve per-stage worker capacity.

        Stages without an explicit override fall back to ``parallel_jobs``.
        """
        # Imported lazily to avoid utils -> core coupling at module load.
        from ..core.queue_manager import TaskStage

        overrides = {
            TaskStage.DOWNLOAD: self.download_parallel_jobs,
            TaskStage.DOWNSAMPLE: self.downsample_parallel_jobs,
            TaskStage.TRANSCRIBE: self.transcribe_parallel_jobs,
            TaskStage.CLEAN: self.clean_parallel_jobs,
            TaskStage.SUMMARIZE: self.summarize_parallel_jobs,
            TaskStage.EXTRACT_ENTITIES: self.extract_entities_parallel_jobs,
            TaskStage.RESOLVE_ENTITIES: self.resolve_entities_parallel_jobs,
            TaskStage.REINDEX: self.reindex_parallel_jobs,
            TaskStage.REFRESH_FEED: self.refresh_feed_parallel_jobs,
        }
        return {stage: (value if value and value > 0 else self.parallel_jobs) for stage, value in overrides.items()}


def _find_dotenv_from_package() -> Optional[str]:
    """
    Walk upward from this module's location looking for a ``.env``.

    In editable installs (``pip install -e .``) this finds the
    repo-root ``.env`` even when the process was launched from an
    unrelated CWD (e.g. an MCP client spawning ``thestill-mcp`` with
    CWD=``$HOME``).

    Using ``__file__`` directly rather than ``dotenv.find_dotenv`` —
    find_dotenv walks the call stack, which misbehaves under ``python
    -c`` and frozen interpreters where the top frame's filename is
    synthetic. Walking ``__file__`` gives deterministic behaviour.
    """
    current = Path(__file__).resolve().parent
    for candidate_dir in (current, *current.parents):
        candidate = candidate_dir / ".env"
        if candidate.is_file():
            return str(candidate)
    return None


def _find_dotenv_from_cwd() -> Optional[str]:
    """Walk upward from the current working directory looking for ``.env``."""
    try:
        current = Path.cwd().resolve()
    except (FileNotFoundError, OSError):
        return None
    for candidate_dir in (current, *current.parents):
        candidate = candidate_dir / ".env"
        if candidate.is_file():
            return str(candidate)
    return None


def _resolve_env_file(explicit: Optional[str]) -> Optional[str]:
    """
    Resolve which ``.env`` to load, in this priority order:

    1. Explicit ``env_file`` argument (CLI ``--config`` flag).
    2. ``THESTILL_ENV_FILE`` environment variable. Escape hatch for
       launchers whose CWD is unpredictable — notably MCP clients like
       Claude Desktop, which typically spawn servers with CWD=``$HOME``
       rather than the project root.
    3. Walk upward from this module's location (catches editable
       installs where the .env sits at the repo root).
    4. Walk upward from the CWD (matches the historical default for
       interactive CLI use from the repo root).

    Returns the resolved path (for logging), or ``None`` when no
    ``.env`` was found and only actual environment variables apply.
    """
    if explicit:
        return explicit

    from_env_var = os.getenv("THESTILL_ENV_FILE")
    if from_env_var:
        return from_env_var

    return _find_dotenv_from_package() or _find_dotenv_from_cwd()


def load_env_file(env_file: Optional[str] = None) -> Optional[str]:
    """Resolve (see ``_resolve_env_file``) and load the ``.env`` file into
    the process environment. Returns the resolved path, or ``None`` when no
    file was found.

    This is the only sanctioned way to load a ``.env`` — a bare
    ``load_dotenv()`` walks from CWD and bypasses the ``THESTILL_ENV_FILE``
    escape hatch, which lets a developer's real ``DATABASE_URL`` leak into
    isolated contexts (the CLI test harness runs against the production
    Postgres — FM-4 silent degradation, in reverse).
    """
    resolved_env_file = _resolve_env_file(env_file)
    if resolved_env_file:
        load_dotenv(resolved_env_file)
        logger.info("config_env_file_loaded", path=resolved_env_file)
    else:
        logger.info("config_env_file_not_found", note="using process environment only")
    return resolved_env_file


def load_config(env_file: Optional[str] = None) -> Config:
    """Load configuration from environment variables and .env file"""
    load_env_file(env_file)

    # Get LLM provider
    llm_provider = os.getenv("LLM_PROVIDER", "openai").lower()

    # Validate required API keys based on provider
    openai_api_key = os.getenv("OPENAI_API_KEY", "")
    gemini_api_key = os.getenv("GEMINI_API_KEY", "")
    anthropic_api_key = os.getenv("ANTHROPIC_API_KEY", "")
    mistral_api_key = os.getenv("MISTRAL_API_KEY", "")

    if llm_provider == "openai" and not openai_api_key:
        raise ValueError(
            "OPENAI_API_KEY environment variable is required when using OpenAI provider. "
            "Please set it in your .env file or environment, or switch to another provider."
        )
    if llm_provider == "gemini" and not gemini_api_key:
        raise ValueError(
            "GEMINI_API_KEY environment variable is required when using Gemini provider. "
            "Please set it in your .env file or environment, or switch to another provider."
        )
    if llm_provider == "anthropic" and not anthropic_api_key:
        raise ValueError(
            "ANTHROPIC_API_KEY environment variable is required when using Anthropic provider. "
            "Please set it in your .env file or environment, or switch to another provider."
        )
    if llm_provider == "mistral" and not mistral_api_key:
        raise ValueError(
            "MISTRAL_API_KEY environment variable is required when using Mistral provider. "
            "Please set it in your .env file or environment, or switch to another provider."
        )

    # Optional configurations with defaults
    # All paths derived from storage_path for cross-platform compatibility
    storage_path = Path(os.getenv("STORAGE_PATH", "./data"))
    database_path = os.getenv("DATABASE_PATH", "")  # Empty string = use default

    # Spec #35 — file storage backend selection. Defaulting to ``local``
    # preserves the historical behaviour; switching to ``s3`` is what an
    # AWS-hosted deployment does. ``S3_BUCKET`` becomes required in that
    # case — the factory raises with a clear message at construction time.
    storage_backend = os.getenv("STORAGE_BACKEND", "local").lower()

    config_data = {
        "openai_api_key": openai_api_key,
        "gemini_api_key": gemini_api_key,
        "anthropic_api_key": anthropic_api_key,
        "google_app_credentials": os.getenv("GOOGLE_APP_CREDENTIALS", ""),
        "google_cloud_project_id": os.getenv("GOOGLE_CLOUD_PROJECT_ID", ""),
        "google_storage_bucket": os.getenv("GOOGLE_STORAGE_BUCKET", ""),
        "elevenlabs_api_key": os.getenv("ELEVENLABS_API_KEY", ""),
        "spotify_client_id": os.getenv("SPOTIFY_CLIENT_ID", ""),
        "spotify_client_secret": os.getenv("SPOTIFY_CLIENT_SECRET", ""),
        "elevenlabs_base_url": os.getenv("ELEVENLABS_BASE_URL", ""),
        "elevenlabs_model": os.getenv("ELEVENLABS_MODEL", "scribe_v1"),
        "elevenlabs_webhook_secret": os.getenv("ELEVENLABS_WEBHOOK_SECRET", ""),
        "elevenlabs_webhook_require_metadata": os.getenv("ELEVENLABS_WEBHOOK_REQUIRE_METADATA", "true").lower()
        == "true",
        "webhook_server_port": int(os.getenv("WEBHOOK_SERVER_PORT", "8000")),
        "elevenlabs_async_threshold_mb": int(os.getenv("ELEVENLABS_ASYNC_THRESHOLD_MB", "0")),
        # Dalston
        "dalston_base_url": os.getenv("DALSTON_BASE_URL", ""),
        "dalston_api_key": os.getenv("DALSTON_API_KEY", ""),
        "dalston_model": os.getenv("DALSTON_MODEL", ""),
        "storage_path": storage_path,
        "database_path": database_path,
        "database_url": os.getenv("DATABASE_URL", ""),  # Spec #44 — empty = SQLite
        # Note: Path operations should use config.path_manager methods
        # Removed: audio_path, downsampled_audio_path, raw_transcripts_path,
        # clean_transcripts_path, summaries_path, evaluations_path
        # Spec #35 — file storage backend configuration
        "storage_backend": storage_backend,
        "s3_bucket": os.getenv("S3_BUCKET", ""),
        "s3_region": os.getenv("S3_REGION", "us-east-1"),
        "s3_prefix": os.getenv("S3_PREFIX", ""),
        "s3_endpoint_url": os.getenv("S3_ENDPOINT_URL", ""),
        "s3_kms_key_id": os.getenv("S3_KMS_KEY_ID", ""),
        "max_workers": int(os.getenv("MAX_WORKERS", "3")),
        "parallel_jobs": int(os.getenv("PARALLEL_JOBS", "1")),
        **{
            # Spec #28: TaskStage values use hyphens (e.g. "extract-entities"),
            # but Python field names and env var keys use underscores. The
            # ``replace`` keeps both halves consistent without a separate
            # mapping table.
            f"{stage.replace('-', '_')}_parallel_jobs": (
                int(os.getenv(f"{stage.replace('-', '_').upper()}_PARALLEL_JOBS")) or None
            )
            for stage in (
                "download",
                "downsample",
                "transcribe",
                "clean",
                "summarize",
                "extract-entities",
                "resolve-entities",
                "reindex",
                "refresh-feed",
            )
            if os.getenv(f"{stage.replace('-', '_').upper()}_PARALLEL_JOBS")
        },
        "embedding_model": os.getenv(
            "EMBEDDING_MODEL",
            "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        ),
        "search_reranker_model": os.getenv("SEARCH_RERANKER_MODEL", ""),
        "search_rerank_pool": int(os.getenv("SEARCH_RERANK_POOL", "20")),
        "search_rerank_min_score": float(os.getenv("SEARCH_RERANK_MIN_SCORE", "0.01")),
        "search_rerank_semantic_min_score": float(os.getenv("SEARCH_RERANK_SEMANTIC_MIN_SCORE", "0.05")),
        "search_entity_leg": os.getenv("SEARCH_ENTITY_LEG", "false").lower() in ("1", "true", "yes"),
        "chunk_duration_minutes": int(os.getenv("CHUNK_DURATION_MINUTES", "30")),
        "max_episodes_per_podcast": (
            int(os.getenv("MAX_EPISODES_PER_PODCAST")) if os.getenv("MAX_EPISODES_PER_PODCAST") else None
        ),
        "refresh_max_workers": int(os.getenv("REFRESH_MAX_WORKERS", "1")),
        "refresh_max_per_host": int(os.getenv("REFRESH_MAX_PER_HOST", "2")),
        "transcription_provider": os.getenv("TRANSCRIPTION_PROVIDER", "whisper"),
        "whisper_model": os.getenv("WHISPER_MODEL", "base"),
        "whisper_device": os.getenv("WHISPER_DEVICE", "auto"),
        "enable_diarization": os.getenv("ENABLE_DIARIZATION", "false").lower() == "true",
        "diarization_model": os.getenv("DIARIZATION_MODEL", "pyannote/speaker-diarization-3.1"),
        "huggingface_token": os.getenv("HUGGINGFACE_TOKEN", ""),
        "min_speakers": int(os.getenv("MIN_SPEAKERS")) if os.getenv("MIN_SPEAKERS") else None,
        "max_speakers": int(os.getenv("MAX_SPEAKERS")) if os.getenv("MAX_SPEAKERS") else None,
        "llm_provider": llm_provider,
        "openai_model": os.getenv("OPENAI_MODEL", "gpt-5.2"),
        "openai_reasoning_effort": os.getenv("OPENAI_REASONING_EFFORT")
        or None,  # none/low/medium/high/xhigh for GPT-5.x
        "ollama_base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
        "ollama_model": os.getenv("OLLAMA_MODEL", "gemma3:4b"),
        "gemini_model": os.getenv("GEMINI_MODEL", "gemini-3.1-pro-preview"),
        "gemini_thinking_level": os.getenv("GEMINI_THINKING_LEVEL")
        or None,  # low/high for Pro, minimal/low/medium/high for Flash
        "anthropic_model": os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-5-20250929"),
        "mistral_api_key": mistral_api_key,
        "mistral_model": os.getenv("MISTRAL_MODEL", "mistral-large-latest"),
        "enable_transcript_cleaning": os.getenv("ENABLE_TRANSCRIPT_CLEANING", "false").lower() == "true",
        "cleaning_provider": os.getenv("CLEANING_PROVIDER", "gemini"),
        "cleaning_model": os.getenv("CLEANING_MODEL", "gemini-3-flash-preview"),
        "cleaning_chunk_size": int(os.getenv("CLEANING_CHUNK_SIZE", "20000")),
        "cleaning_overlap_pct": float(os.getenv("CLEANING_OVERLAP_PCT", "0.15")),
        "cleaning_extract_entities": os.getenv("CLEANING_EXTRACT_ENTITIES", "true").lower() == "true",
        "eval_judge_provider": os.getenv("EVAL_JUDGE_PROVIDER", "").lower(),
        "eval_judge_model": os.getenv("EVAL_JUDGE_MODEL", ""),
        "eval_judge_temperature": float(os.getenv("EVAL_JUDGE_TEMPERATURE", "0.0")),
        "cleanup_days": int(os.getenv("CLEANUP_DAYS", "30")),
        "delete_audio_after_processing": os.getenv("DELETE_AUDIO_AFTER_PROCESSING", "false").lower() == "true",
        "sync_tracks_enabled": os.getenv("SYNC_TRACKS_ENABLED", "true").lower() == "true",
        "drift_alignment_enabled": os.getenv("DRIFT_ALIGNMENT_ENABLED", "true").lower() == "true",
        "debug_clip_duration": int(os.getenv("DEBUG_CLIP_DURATION")) if os.getenv("DEBUG_CLIP_DURATION") else None,
        "narration_enabled": os.getenv("NARRATION_ENABLED", "false").lower() == "true",
        "narration_default_duration_seconds": int(os.getenv("NARRATION_DEFAULT_DURATION_SECONDS", "300")),
        "narration_anchor_prompt": os.getenv("NARRATION_ANCHOR_PROMPT", "conversational_v2").strip(),
        "narration_stated_target_ratio": float(os.getenv("NARRATION_STATED_TARGET_RATIO", "0.8")),
        "narration_material_max_words": int(os.getenv("NARRATION_MATERIAL_MAX_WORDS", "400")),
        "inbox_seed_on_follow": int(os.getenv("INBOX_SEED_ON_FOLLOW", "2")),
        "briefing_min_interval_seconds": int(os.getenv("BRIEFING_MIN_INTERVAL_SECONDS", str(6 * 60 * 60))),
        "briefing_readiness_grace_minutes": int(os.getenv("BRIEFING_READINESS_GRACE_MINUTES", "60")),
        # Briefing email delivery (spec #51)
        "email_provider": os.getenv("EMAIL_PROVIDER", "none").lower(),
        "email_from": os.getenv("EMAIL_FROM", ""),
        "smtp_host": os.getenv("SMTP_HOST", ""),
        "smtp_port": int(os.getenv("SMTP_PORT", "587")),
        "smtp_username": os.getenv("SMTP_USERNAME", ""),
        "smtp_password": os.getenv("SMTP_PASSWORD", ""),
        "smtp_starttls": os.getenv("SMTP_STARTTLS", "true").lower() == "true",
        "ses_region": os.getenv("SES_REGION", ""),
        "briefing_email_max_attempts": int(os.getenv("BRIEFING_EMAIL_MAX_ATTEMPTS", "3")),
        "briefing_email_backoff_seconds": int(os.getenv("BRIEFING_EMAIL_BACKOFF_SECONDS", "300")),
        "unsubscribe_secret": os.getenv("UNSUBSCRIBE_SECRET", ""),
        "lifecycle_email_enabled": os.getenv("LIFECYCLE_EMAIL_ENABLED", "false").lower() == "true",
        # Authentication
        "multi_user": os.getenv("MULTI_USER", "false").lower() == "true",
        "google_client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
        "google_client_secret": os.getenv("GOOGLE_CLIENT_SECRET", ""),
        "jwt_secret_key": os.getenv("JWT_SECRET_KEY", ""),
        "jwt_algorithm": os.getenv("JWT_ALGORITHM", "HS256"),
        "jwt_expire_days": int(os.getenv("JWT_EXPIRE_DAYS", "30")),
        # Abuse prevention (spec #104)
        "signup_mode": os.getenv("SIGNUP_MODE", "open").strip().lower(),
        "signup_allowlist": [e.strip() for e in os.getenv("SIGNUP_ALLOWLIST", "").split(",") if e.strip()],
        "admin_contact_email": os.getenv("ADMIN_CONTACT_EMAIL", "").strip(),
        "quota_feeds_introduced_per_day": _env_int("QUOTA_FEEDS_INTRODUCED_PER_DAY", 10),
        "quota_follows_total": _env_int("QUOTA_FOLLOWS_TOTAL", 200),
        "quota_follows_per_day": _env_int("QUOTA_FOLLOWS_PER_DAY", 50),
        "quota_imports_per_day": _env_int("QUOTA_IMPORTS_PER_DAY", 5),
        "quota_translations_per_day": _env_int("QUOTA_TRANSLATIONS_PER_DAY", 20),
        "quota_narrations_per_day": _env_int("QUOTA_NARRATIONS_PER_DAY", 3),
        "reports_per_day": _env_int("REPORTS_PER_DAY", 20),
        "quota_enforce": _env_bool("QUOTA_ENFORCE", True),
        "quota_reservation_ttl_seconds": _env_int("QUOTA_RESERVATION_TTL_SECONDS", 900),
        "admin_alert_email": [e.strip() for e in os.getenv("ADMIN_ALERT_EMAIL", "").split(",") if e.strip()],
        "alert_webhook_url": os.getenv("ALERT_WEBHOOK_URL", "").strip(),
        "admin_digest_hour": _env_int("ADMIN_DIGEST_HOUR", 8),
        "admin_digest_always": _env_bool("ADMIN_DIGEST_ALWAYS", False),
        "alert_quota_pressure": _env_int("ALERT_QUOTA_PRESSURE", 5),
        "alert_rate_limit_pressure": _env_int("ALERT_RATE_LIMIT_PRESSURE", 50),
        "alert_signup_spike": _env_int("ALERT_SIGNUP_SPIKE", 10),
        "alert_feed_spike": _env_int("ALERT_FEED_SPIKE", 30),
        "alert_queue_backlog": _env_int("ALERT_QUEUE_BACKLOG", 500),
        "alert_spend_breaker_minutes": _env_int("ALERT_SPEND_BREAKER_MINUTES", 0),
        "alert_spend_breaker_action": os.getenv("ALERT_SPEND_BREAKER_ACTION", "none").strip().lower(),
        # Deployment / Web Surface
        "environment": os.getenv("ENVIRONMENT", "production").lower(),
        "cookie_secure": os.getenv("COOKIE_SECURE", "true").lower() == "true",
        "allowed_origins": [origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "").split(",") if origin.strip()],
        "trusted_proxies": [proxy.strip() for proxy in os.getenv("TRUSTED_PROXIES", "").split(",") if proxy.strip()],
        "public_base_url": os.getenv("PUBLIC_BASE_URL", "").rstrip("/"),
        "public_pages_enabled": _env_bool("PUBLIC_PAGES_ENABLED", True),
        "public_prerender_enabled": _env_bool("PUBLIC_PRERENDER_ENABLED", True),
        "prerender_max_concurrent": max(1, _env_int("PRERENDER_MAX_CONCURRENT", 4)),
        "prerender_slot_wait_seconds": max(0.0, float(os.getenv("PRERENDER_SLOT_WAIT_SECONDS", "5") or 0)),
        "indexnow_key": os.getenv("INDEXNOW_KEY", "").strip(),
        "enable_docs": os.getenv("ENABLE_DOCS", "false").lower() == "true",
        # Product usage events (spec #95 Layer B)
        "posthog_project_key": os.getenv("POSTHOG_PROJECT_KEY", "").strip(),
        "posthog_host": os.getenv("POSTHOG_HOST", "https://eu.i.posthog.com").rstrip("/"),
        "analytics_events_enabled": _env_bool("ANALYTICS_ENABLED", True),
        "max_audio_bytes": int(os.getenv("MAX_AUDIO_BYTES", str(2 * 1024 * 1024 * 1024))),
        "max_webhook_body_bytes": int(os.getenv("MAX_WEBHOOK_BODY_BYTES", str(1 * 1024 * 1024))),
        # Remote MCP (spec #78)
        "mcp_http_enabled": os.getenv("MCP_HTTP_ENABLED", "true").lower() == "true",
        "mcp_token_ttl_days": int(os.getenv("MCP_TOKEN_TTL_DAYS", "90")),
        "mcp_token_requests_per_minute": int(os.getenv("MCP_TOKEN_REQUESTS_PER_MINUTE", "120")),
        "mcp_oauth_enabled": _env_bool("MCP_OAUTH_ENABLED", False),
        # Entity enrichment (spec #45 Tier 0)
        "entity_linker": os.getenv("ENTITY_LINKER", "live").lower(),
        "entity_linking_provider": os.getenv("ENTITY_LINKING_PROVIDER", "").lower(),
        "entity_linking_model": os.getenv("ENTITY_LINKING_MODEL", ""),
        "entity_linking_min_confidence": os.getenv("ENTITY_LINKING_MIN_CONFIDENCE", "medium").lower(),
        "entity_linking_none_ttl_days": int(os.getenv("ENTITY_LINKING_NONE_TTL_DAYS", "30")),
        "wikidata_max_rps": float(os.getenv("WIKIDATA_MAX_RPS", "5")),
        "entity_resource_seeds_enabled": os.getenv("ENTITY_RESOURCE_SEEDS_ENABLED", "false").lower()
        in ("1", "true", "yes"),
        "resource_grounding_window_s": float(os.getenv("RESOURCE_GROUNDING_WINDOW_S", "90")),
        "enrichment_request_delay_sec": float(os.getenv("ENRICHMENT_REQUEST_DELAY_SEC", "0.5")),
        "enrichment_wikipedia_lang": os.getenv("ENRICHMENT_WIKIPEDIA_LANG", "en"),
        "enrichment_max_age_days": int(os.getenv("ENRICHMENT_MAX_AGE_DAYS", "30")),
        "enrichment_user_agent": os.getenv(
            "ENRICHMENT_USER_AGENT",
            "thestill-podcast-pipeline/0.1 (https://github.com/sasasarunic/thestill)",
        ),
        "enrichment_max_per_task": int(os.getenv("ENRICHMENT_MAX_PER_TASK", "200")),
    }

    # Production must not emit
    # non-secure auth cookies. The footgun is COOKIE_SECURE=false slipping
    # through from a shared .env — refuse it loudly. Development can still
    # opt out.
    if config_data["environment"] == "production" and not config_data["cookie_secure"]:
        raise ValueError(
            "COOKIE_SECURE=false is not permitted when ENVIRONMENT=production. "
            "Set COOKIE_SECURE=true (the default) or switch ENVIRONMENT=development."
        )

    # Spec #77 — writer tuning bounds. Below 0.5 the writer is told to
    # undershoot the -50% validation floor; above 1.0 it is told to
    # overshoot the ceiling it is validated against. A non-positive
    # material cap would feed the writer nothing.
    if not 0.5 <= config_data["narration_stated_target_ratio"] <= 1.0:
        raise ValueError(
            "NARRATION_STATED_TARGET_RATIO must be within 0.5..1.0; got "
            f"{config_data['narration_stated_target_ratio']}"
        )
    if config_data["narration_material_max_words"] <= 0:
        raise ValueError(f"NARRATION_MATERIAL_MAX_WORDS must be > 0; got {config_data['narration_material_max_words']}")
    if not config_data["narration_anchor_prompt"]:
        raise ValueError("NARRATION_ANCHOR_PROMPT must name a voice file, e.g. conversational_anchor")
    # Spec #81 — a typo here would otherwise pick a linker, or a threshold,
    # nobody asked for.
    if config_data["entity_linker"] not in ("refined", "live"):
        raise ValueError(f"ENTITY_LINKER must be 'refined' or 'live'; got {config_data['entity_linker']!r}")
    if config_data["entity_linking_min_confidence"] not in ("low", "medium", "high"):
        raise ValueError(
            "ENTITY_LINKING_MIN_CONFIDENCE must be low, medium or high; "
            f"got {config_data['entity_linking_min_confidence']!r}"
        )
    if config_data["entity_linking_none_ttl_days"] < 1:
        raise ValueError(
            f"ENTITY_LINKING_NONE_TTL_DAYS must be >= 1; got {config_data['entity_linking_none_ttl_days']}"
        )
    if config_data["wikidata_max_rps"] <= 0:
        raise ValueError(f"WIKIDATA_MAX_RPS must be > 0; got {config_data['wikidata_max_rps']}")
    # Spec #104 — these are the env defaults of runtime switches every
    # costly path reads; a typo must stop the boot, not each request.
    from ..services.abuse.settings_registry import SIGNUP_MODES, SPEND_BREAKER_ACTIONS, normalize_allowlist_entry

    if config_data["indexnow_key"] and not re.fullmatch(r"[A-Za-z0-9-]{8,128}", config_data["indexnow_key"]):
        raise ValueError("INDEXNOW_KEY must be 8-128 letters, digits or dashes")
    if config_data["signup_mode"] not in SIGNUP_MODES:
        raise ValueError(f"SIGNUP_MODE must be one of {', '.join(SIGNUP_MODES)}; got {config_data['signup_mode']!r}")
    try:
        config_data["signup_allowlist"] = [normalize_allowlist_entry(e) for e in config_data["signup_allowlist"]]
    except ValueError as exc:
        raise ValueError(f"SIGNUP_ALLOWLIST: {exc}") from exc
    if config_data["alert_spend_breaker_action"] not in SPEND_BREAKER_ACTIONS:
        raise ValueError(
            f"ALERT_SPEND_BREAKER_ACTION must be one of {', '.join(SPEND_BREAKER_ACTIONS)}; "
            f"got {config_data['alert_spend_breaker_action']!r}"
        )
    if not 0 <= config_data["admin_digest_hour"] <= 23:
        raise ValueError(f"ADMIN_DIGEST_HOUR must be 0-23; got {config_data['admin_digest_hour']}")
    # Spec #78 Phase 2 — token policy knobs. Docs reserve "never expires"
    # for exactly 0; a negative TTL would silently mean the same thing,
    # and a non-positive request limit would refuse every request.
    if config_data["mcp_token_ttl_days"] < 0:
        raise ValueError(
            f"MCP_TOKEN_TTL_DAYS must be >= 0 (0 = tokens never expire); got {config_data['mcp_token_ttl_days']}"
        )
    if config_data["mcp_token_requests_per_minute"] <= 0:
        raise ValueError(
            "MCP_TOKEN_REQUESTS_PER_MINUTE must be > 0; got " f"{config_data['mcp_token_requests_per_minute']}"
        )
    # Spec #109 — the issuer and the protected resource are built from
    # PUBLIC_BASE_URL, and the MCP SDK refuses a non-https issuer other than
    # loopback, so fail at boot rather than on the first /authorize.
    if config_data["mcp_oauth_enabled"]:
        if not config_data["mcp_http_enabled"]:
            raise ValueError("MCP_OAUTH_ENABLED=true requires MCP_HTTP_ENABLED=true")
        base = config_data["public_base_url"]
        if not (base.startswith("https://") or is_loopback_uri(base)):
            raise ValueError(
                "MCP_OAUTH_ENABLED=true requires an https PUBLIC_BASE_URL (or a loopback one for development)"
            )

    # Multi-user mode runs OAuth, which must build a non-spoofable
    # callback URL. Require PUBLIC_BASE_URL unconditionally — TRUSTED_PROXIES
    # alone is not sufficient, because a misconfigured proxy that omits
    # X-Forwarded-Host would silently let the attacker-controllable Host
    # header re-enter the callback. PUBLIC_BASE_URL is the operator-declared
    # ground truth; forwarded headers may override it per-request, but the
    # baseline must always exist.
    if config_data.get("multi_user") and not config_data["public_base_url"]:
        raise ValueError(
            "MULTI_USER=true requires PUBLIC_BASE_URL. Without it the OAuth "
            "redirect URI could be derived from the attacker-controllable "
            "Host header when trusted proxies omit X-Forwarded-Host."
        )

    # Spec #66 — psycopg lives in the [postgres] extra and every import of it
    # is lazy, so a Postgres DSN without the extra installed would otherwise
    # surface as a raw ModuleNotFoundError deep inside the repository factory.
    # Fail here, at config load, with the remedy.
    if config_data["database_url"]:
        try:
            import psycopg  # noqa: F401  pylint: disable=unused-import
        except ImportError as exc:
            raise ValueError(
                "DATABASE_URL is set but the Postgres driver is not installed. "
                "Install the extra: pip install 'thestill[postgres]' "
                "(the Docker 'prod' image target already includes it)."
            ) from exc

    return Config(**config_data)
