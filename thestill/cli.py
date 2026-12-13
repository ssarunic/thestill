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

import functools
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import click

# Import thestill modules using relative imports
# This module can be executed in two ways:
# 1. Package mode (recommended): `thestill` command (defined in pyproject.toml entry point)
# 2. Module mode (development): `python -m thestill.cli` (uses __main__ guard at bottom)
from .core.audio_downloader import AudioDownloader
from .core.audio_preprocessor import AudioPreprocessor
from .core.external_transcript_downloader import ExternalTranscriptDownloader
from .core.feed_manager import PodcastFeedManager
from .core.google_transcriber import GoogleCloudTranscriber
from .core.llm_provider import create_llm_provider_from_config
from .core.post_processor import EpisodeMetadata, TranscriptSummarizer
from .evals.compare import compare_runs
from .evals.rubrics import ENTITY_LINKING, RUBRICS, get_rubric
from .evals.runner import EvalError, EvalRunner, list_manifests, load_manifest, resolve_judge, summarize_run
from .logging import configure_structlog
from .models.analytics import COHORT_ROWS, SMALL_GROUP, ContentReport, TrafficReport
from .models.podcast import EpisodeState
from .models.transcription import TranscribeOptions
from .repositories.briefing_repository import BriefingRepository
from .repositories.factory import make_queue_manager
from .repositories.pending_operations_repository import PendingOperationsRepository
from .repositories.sqlite_inbox_repository import SqliteInboxRepository
from .repositories.sqlite_pending_operations_repository import SqlitePendingOperationsRepository
from .repositories.sqlite_podcast_follower_repository import SqlitePodcastFollowerRepository
from .repositories.sqlite_podcast_repository import SqlitePodcastRepository
from .repositories.sqlite_user_repository import SqliteUserRepository
from .services import PodcastService, RefreshService, StatsService
from .services.abuse.settings_registry import QUOTA_NAMES
from .services.analytics_service import ALLOWED_RANGES, DEFAULT_RANGE, AnalyticsService
from .services.auth_service import AuthService
from .services.inbox_service import InboxService
from .utils.cli_formatter import CLIFormatter
from .utils.cli_logging import log_command
from .utils.config import load_config
from .utils.console import ConsoleOutput
from .utils.datetime_utils import ensure_utc, now_utc
from .utils.duration import (
    format_duration,
    format_speed_stats,
    get_audio_duration,
    parse_target_duration,
    parse_time_window,
)
from .utils.logger import setup_logger
from .utils.path_manager import PathManager


class CLIContext:
    """Container for CLI dependency injection with type safety."""

    def __init__(
        self,
        config,
        path_manager: PathManager,
        repository,
        podcast_service,
        stats_service,
        feed_manager,
        audio_downloader,
        audio_preprocessor,
        external_transcript_downloader,
        console: ConsoleOutput,
        auth_service: AuthService,
        briefing_repository: BriefingRepository,
        follower_repository: SqlitePodcastFollowerRepository,
        inbox_repository: SqliteInboxRepository,
        inbox_service: InboxService,
        pending_ops_repository: Optional[PendingOperationsRepository] = None,
        entity_repository=None,
        search_backend=None,
        embedding_model=None,
        follower_service=None,
        legacy_claim_service=None,
        link_decision_repository=None,
        analytics_service=None,
        abuse=None,
        transcript_edit_repository=None,
        user_message_repository=None,
    ):
        self.config = config
        self.path_manager = path_manager
        # Spec #110 — the transcript editor's op log (``thestill transcript``
        # and every CLI path that reads a cleaned sidecar).
        self.transcript_edit_repository = transcript_edit_repository
        # Spec #118 — the lifecycle message ledger (``thestill lifecycle``).
        self.user_message_repository = user_message_repository
        self.repository = repository
        self.podcast_service = podcast_service
        self.stats_service = stats_service
        self.feed_manager = feed_manager
        self.audio_downloader = audio_downloader
        self.audio_preprocessor = audio_preprocessor
        self.external_transcript_downloader = external_transcript_downloader
        self.console = console
        self.auth_service = auth_service
        self.entity_repository = entity_repository
        # Spec #81 — the live linker's decision cache.
        self.link_decision_repository = link_decision_repository
        self.follower_repository = follower_repository
        self.inbox_repository = inbox_repository
        self.inbox_service = inbox_service
        # Spec #63 — follow business logic for the auto-follow-on-add path.
        self.follower_service = follower_service
        # Spec #64 — legacy local-account claim/discard (claim-local-user).
        self.legacy_claim_service = legacy_claim_service
        # Spec #28 §1.5 — lazy ReFinED resolver, constructed on first
        # use by ``thestill resolve-entities`` and
        # ``rebuild-cooccurrences``; CLI invocations that don't touch
        # the entity branch pay nothing.
        self.entity_resolver = None
        # Spec #28 §2.10 — sqlite-vec corpus search. EmbeddingModel
        # wraps sentence-transformers; the underlying weights only
        # load on first ``encode_one`` call.
        self.search_backend = search_backend
        self.embedding_model = embedding_model
        self.briefing_repository = briefing_repository
        # Spec #40 — pending transcription operations now live in SQLite.
        # Optional for tests; production CLI always passes one.
        self.pending_ops_repository = pending_ops_repository
        # Spec #95 — Layer A product analytics (``thestill analytics``).
        self.analytics_service = analytics_service
        # Spec #104 — settings, follow gate and account admin
        # (``thestill user`` / ``admin`` / ``settings``).
        self.abuse = abuse


def require_config(f):
    """
    Decorator to ensure CLIContext is loaded before command runs.

    Displays a user-friendly error message if configuration failed to load.
    Should be applied after @click.pass_context.

    Example:
        @main.command()
        @click.pass_context
        @require_config
        def my_command(ctx):
            # ctx.obj is guaranteed to be CLIContext here
            pass
    """

    @functools.wraps(f)
    def wrapper(ctx, *args, **kwargs):
        if ctx.obj is None:
            click.echo("❌ Configuration not loaded. Please check your setup.", err=True)
            ctx.exit(1)
        return f(ctx, *args, **kwargs)

    return wrapper


@click.group()
@click.option("--config", "-c", help="Path to config file")
@click.option("--quiet", "-q", is_flag=True, help="Suppress non-error output")
@click.pass_context
def main(ctx, config, quiet):
    """Thestill - Automated podcast transcription and summarization"""
    # Load .env first so LOG_* variables are available to configure_structlog.
    # Must go through the shared resolver (not a bare ``load_dotenv()``) so
    # ``--config`` and the ``THESTILL_ENV_FILE`` escape hatch are honored —
    # a CWD walk here would leak the developer's real DATABASE_URL into
    # isolated runs (notably the CliRunner test harness).
    from .utils.config import load_env_file

    load_env_file(config)

    # Configure structlog for backend logging (logs go to stderr)
    configure_structlog()

    # Keep legacy logger setup for any remaining code that uses it
    setup_logger("thestill", log_level="INFO", console_output=True)

    # Create console output instance (respects --quiet flag)
    console = ConsoleOutput(quiet=quiet)

    try:
        config_obj = load_config(config)
        if not quiet:
            click.echo("✓ Configuration loaded successfully")

        # Initialize all shared services once (dependency injection)
        storage_path = config_obj.storage_path  # Path object
        path_manager = PathManager(str(storage_path))
        # Spec #35 — re-use the FileStorage backend constructed inside Config
        # so CLI / web / MCP all share one instance and respect STORAGE_BACKEND.
        file_storage = config_obj.file_storage
        # Spec #44 — all persistence resolves through the backend factory:
        # SQLite by default, Postgres when DATABASE_URL is set.
        from .repositories.factory import make_repositories, make_search_backend

        repos = make_repositories(config_obj)
        # Spec #104 — the same switches and follow gate as the web app.
        from .services.abuse.wiring import build_abuse_services

        abuse = build_abuse_services(config_obj, repos)
        repository = repos.podcast
        podcast_service = PodcastService(
            storage_path,
            repository,
            path_manager,
            file_storage=file_storage,
            access=abuse.guard,
            transcript_edits=repos.transcript_edit,
        )
        stats_service = StatsService(storage_path, repository, path_manager)
        feed_manager = PodcastFeedManager(
            repository,
            path_manager,
            max_workers=config_obj.refresh_max_workers,
            max_per_host=config_obj.refresh_max_per_host,
        )
        audio_downloader = AudioDownloader(
            str(path_manager.original_audio_dir()),
            max_bytes=config_obj.max_audio_bytes,
        )
        audio_preprocessor = AudioPreprocessor(console=console)
        external_transcript_downloader = ExternalTranscriptDownloader(repository, path_manager, file_storage)

        # Initialize auth service for default user support
        user_repository = repos.user
        auth_service = AuthService(config_obj, user_repository, signup_policy=abuse.signup)

        # Spec #64 — legacy local-account claim (claim-local-user command).
        from .services.legacy_claim_service import LegacyClaimService

        legacy_claim_service = LegacyClaimService(repos.legacy_claim, user_repository)

        # Per-user briefing persistence (narration join key).
        briefing_repository = repos.briefing
        # Spec #40 — pending transcription operations (backend-resolved).
        pending_ops_repository = repos.pending_ops

        # Per-user inbox plumbing: the backfill / follow-seed CLI paths
        # need both the repository and the service.
        follower_repository = repos.follower
        inbox_repository = repos.inbox
        # A shared queue manager lets follow-seed deliveries auto-submit the
        # backlog for the URL-optimized full pipeline (parity with the web app).
        inbox_service = InboxService.from_config(
            config_obj,
            inbox_repository,
            follower_repository,
            queue_manager=repos.queue_manager,
            podcast_repository=repository,
            access=abuse.guard,
        )
        # Spec #63 — the auto-follow-on-add path needs full follow
        # semantics (validation + inbox seed), mirroring the web wiring.
        from .services.follower_service import FollowerService

        follower_service = FollowerService(
            follower_repository, repository, inbox_service=inbox_service, follow_policy=abuse.follow_policy
        )

        # Spec #28 — entity-layer repository + search backend (backend-resolved).
        from .core.embedding_model import EmbeddingModel

        entity_repository = repos.entity
        embedding_model = EmbeddingModel(config_obj.embedding_model)
        search_backend = make_search_backend(config_obj, embedding_model)

        # Store all services in typed context object
        ctx.obj = CLIContext(
            config=config_obj,
            path_manager=path_manager,
            repository=repository,
            podcast_service=podcast_service,
            stats_service=stats_service,
            feed_manager=feed_manager,
            audio_downloader=audio_downloader,
            audio_preprocessor=audio_preprocessor,
            external_transcript_downloader=external_transcript_downloader,
            console=console,
            auth_service=auth_service,
            briefing_repository=briefing_repository,
            follower_repository=follower_repository,
            inbox_repository=inbox_repository,
            inbox_service=inbox_service,
            pending_ops_repository=pending_ops_repository,
            entity_repository=entity_repository,
            search_backend=search_backend,
            embedding_model=embedding_model,
            follower_service=follower_service,
            legacy_claim_service=legacy_claim_service,
            link_decision_repository=repos.link_decision,
            analytics_service=AnalyticsService(
                repos.analytics, enabled=config_obj.multi_user, entity_path=_lazy_entity_path(entity_repository)
            ),
            abuse=abuse,
            transcript_edit_repository=repos.transcript_edit,
            user_message_repository=repos.user_message,
        )

    except Exception as e:
        click.echo(f"❌ Configuration error: {e}", err=True)
        ctx.exit(1)


@main.command()
@click.argument("rss_url")
@click.pass_context
@require_config
@log_command
def add(ctx, rss_url):
    """Add a podcast RSS feed"""
    from .services.abuse.errors import AbusePreventionError
    from .services.podcast_add import add_podcast_and_auto_follow

    try:
        podcast = add_podcast_and_auto_follow(
            ctx.obj.podcast_service,
            ctx.obj.follower_service,
            ctx.obj.auth_service,
            ctx.obj.config,
            rss_url,
            new_feed_precheck=ctx.obj.abuse.new_feed_precheck if ctx.obj.abuse else None,
        )
    except AbusePreventionError as exc:  # spec #104: new feeds paused
        click.echo(f"❌ {exc} (thestill settings get new_feeds_enabled)", err=True)
        ctx.exit(1)
    if podcast:
        click.echo(f"✓ Podcast added: {podcast.title}")
    else:
        click.echo("❌ Failed to add podcast or podcast already exists", err=True)


@main.command()
@click.argument("podcast_id")
@click.pass_context
@require_config
@log_command
def remove(ctx, podcast_id):
    """Remove a podcast by RSS URL or index number"""
    if ctx.obj.podcast_service.remove_podcast(podcast_id):
        click.echo("✓ Podcast removed")
    else:
        click.echo("❌ Podcast not found", err=True)


@main.command("list")
@click.pass_context
@require_config
@log_command
def list_podcasts(ctx):
    """List all tracked podcasts"""

    podcasts = ctx.obj.podcast_service.get_podcasts()
    output = CLIFormatter.format_podcast_list(podcasts)
    click.echo(output)


def _make_platform_link_service(repository):
    """Spec #87 — the shared Apple episode-link resolver, or None when disabled."""
    from .services.platform_link_service import PlatformLinkService
    from .utils.config import (
        get_platform_links_recheck_hours,
        get_platform_links_young_age_hours,
        get_platform_links_young_recheck_hours,
        get_platform_links_youtube_discovery_days,
        is_platform_links_enabled,
    )

    if not is_platform_links_enabled():
        return None
    return PlatformLinkService(
        repository,
        recheck_hours=get_platform_links_recheck_hours(),
        young_recheck_hours=get_platform_links_young_recheck_hours(),
        young_age_hours=get_platform_links_young_age_hours(),
        youtube_discovery_days=get_platform_links_youtube_discovery_days(),
    )


@main.command("set-show-link")
@click.option("--podcast-id", required=True, help="Podcast (index, slug, RSS URL or UUID)")
@click.option("--platform", type=click.Choice(["apple", "youtube", "spotify"]), required=True)
@click.option("--url", help="The show's page / channel URL; omit with --clear")
@click.option("--clear", is_flag=True, help="Remove the curated link (the resolvers may fill it again)")
@click.pass_context
@require_config
@log_command
def set_show_link(ctx, podcast_id, platform, url, clear):
    """Curate a show's Apple / YouTube / Spotify link (spec #87 Phase 3c).

    A curated link is never overwritten by a chart sync or a resolver;
    the per-episode linker uses it on the next refresh (Spotify's
    latest-episode probe needs the show id it carries).
    """
    if bool(url) == clear:
        click.echo("❌ Give exactly one of --url or --clear.", err=True)
        ctx.exit(2)
    podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
    if not podcast:
        click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
        ctx.exit(1)
    if url and (
        platform == "spotify" and "spotify.com/show/" not in url or platform == "youtube" and "youtube.com/" not in url
    ):
        click.echo(f"❌ That does not look like a {platform} show link: {url}", err=True)
        ctx.exit(2)
    _curate(
        ctx,
        lambda svc, actor: svc.set_show_link(str(podcast.id), platform, None if clear else url, actor=actor),
        service=_podcast_curation(ctx),
    )
    if clear:
        click.echo(f"✓ Cleared the curated {platform} link for {podcast.title}.")
    else:
        click.echo(f"✓ {podcast.title}: {platform} → {url} (curated; survives chart syncs and resolvers).")


@main.command("set-summary-profile")
@click.option("--podcast-id", required=True, help="Podcast (index, slug, RSS URL or UUID)")
@click.option("--profile", required=True, help="A profile key (see `thestill summary-profiles`) or 'auto'")
@click.pass_context
@require_config
@log_command
def set_summary_profile(ctx, podcast_id, profile):
    """Pin a podcast's summary genre profile, or 'auto' to clear (spec #98).

    'auto' resolves the profile from the show's Apple categories. A
    pinned profile that is not in SUMMARY_PROFILES_ENABLED still falls
    back to general. Applies to summaries generated from now on.
    """
    from .core.summary_profiles import PROFILES, resolve_summary_profile

    if profile != "auto" and profile not in PROFILES:
        click.echo(f"❌ Unknown profile {profile!r}. Choose one of: {', '.join(sorted(PROFILES))}, auto.", err=True)
        ctx.exit(2)
    podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
    if not podcast:
        click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
        ctx.exit(1)
    override = None if profile == "auto" else profile
    podcast = _curate(
        ctx,
        lambda svc, actor: svc.set_summary_profile(str(podcast.id), override, actor=actor),
        service=_podcast_curation(ctx),
    )
    click.echo(f"✓ {podcast.title}: summary profile {resolve_summary_profile(podcast).describe()}.")


@main.command("summary-profiles")
@click.pass_context
@require_config
@log_command
def summary_profiles(ctx):
    """Show each podcast's effective summary profile and why (spec #98)."""
    from .core.summary_profiles import available_profile_keys, resolve_summary_profile
    from .utils.config import get_summary_profiles_enabled

    enabled = get_summary_profiles_enabled()
    podcasts = sorted(ctx.obj.repository.get_all(), key=lambda p: p.title.lower())
    if not podcasts:
        click.echo("No podcasts.")
        return
    click.echo(f"Available profiles: {', '.join(sorted(available_profile_keys(enabled)))}")
    for podcast in podcasts:
        click.echo(f"   {podcast.title}: {resolve_summary_profile(podcast, enabled).describe()}")


@main.command("set-podcast-visibility")
@click.option("--podcast-id", required=True, help="Podcast (index, slug, RSS URL or UUID)")
@click.option("--public/--private", "public", required=True, help="Show or hide the podcast on signed-out pages")
@click.pass_context
@require_config
@log_command
def set_podcast_visibility(ctx, podcast_id, public):
    """Publisher takedown switch for public pages (spec #94).

    --private hides the show, its episodes and their quotes from every
    signed-out surface (public API, page shell, sitemap) within a few
    minutes (caches expire), and withdraws its quote short links: every
    /q link of the show answers 410 and its cards are deleted (spec #114).
    Signed-in users are unaffected.
    """
    podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
    if not podcast:
        click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
        ctx.exit(1)
    # Spec #105 Phase 4: tell IndexNow which URLs appeared or went away.
    # The public episode list is read on whichever side of the change has it.
    from .services.indexnow import IndexNow

    indexnow = IndexNow(ctx.obj.config)
    before = _public_page_paths(ctx.obj.repository, podcast) if indexnow.enabled and not public else []
    _curate(
        ctx,
        lambda svc, actor: svc.set_public_pages(str(podcast.id), public, actor=actor),
        service=_podcast_curation(ctx),
    )
    click.echo(f"✓ {podcast.title}: public pages {'on' if public else 'off'}.")
    if not public:
        withdrawn = _quote_share_service(ctx).revoke_for_podcast(str(podcast.id), reason="show made private")
        if withdrawn:
            click.echo(f"  Quote links withdrawn: {len(withdrawn)}.")
    if indexnow.enabled:
        paths = _public_page_paths(ctx.obj.repository, podcast) if public else before
        status = indexnow.submit(paths or [f"/podcasts/{podcast.slug}"])
        click.echo(f"  IndexNow: {len(paths) or 1} URLs, {'HTTP ' + str(status) if status else 'not sent'}.")


def _public_page_paths(repository, podcast) -> list:
    """The show's public page and its public episode pages."""
    rows, _ = repository.list_public_episode_rows(podcast_id=str(podcast.id), limit=9_999)
    return [f"/podcasts/{podcast.slug}"] + [f"/podcasts/{podcast.slug}/episodes/{r['slug']}" for r in rows]


@main.command("backfill-summary-previews")
@click.option("--dry-run", "-d", is_flag=True, help="Count what would be filled; write nothing")
@click.pass_context
@require_config
@log_command
def backfill_summary_previews(ctx, dry_run):
    """Store the summary preview for every summarised episode missing one.

    Public pages (spec #94) list an episode only when its stored preview is
    present: a real summary has one, an ``N/A`` summary stores "". Episodes
    summarised before spec #69 Phase 6.5 only filled the column lazily, so
    run this once after deploying public pages. Safe to re-run.
    """
    from .services.podcast_service import resolve_summary_preview

    obj = ctx.obj
    filled = without = 0
    for podcast in obj.repository.get_all():
        for episode in podcast.episodes:
            if not episode.summary_path or episode.summary_preview is not None:
                continue
            if dry_run:
                filled += 1
                continue
            preview = resolve_summary_preview(
                episode,
                repository=obj.repository,
                path_manager=obj.path_manager,
                file_storage=obj.config.file_storage,
            )
            if preview:
                filled += 1
            else:
                without += 1
    if dry_run:
        click.echo(f"✓ {filled} summarised episode(s) have no stored preview yet.")
    else:
        click.echo(f"✓ Filled {filled} preview(s); {without} summary(ies) had no gist (N/A) or no file.")


@main.command("set-entity-visibility")
@click.option("--entity", "entity_id", required=True, help='Entity id, e.g. "person:scott-galloway"')
@click.option("--public/--hidden", "public", required=True, help="Show or hide the entity on signed-out pages")
@click.pass_context
@require_config
@log_command
def set_entity_visibility(ctx, entity_id, public):
    """Takedown switch for a person or entity page (spec #94).

    --hidden removes the page and every quote the entity speaks from
    signed-out surfaces. Use it for a person who asks to be removed, or
    at once when a quote is attributed to the wrong person.
    """
    entity = _curate(ctx, lambda svc, actor: svc.set_visibility(entity_id, public=public, actor=actor))
    click.echo(f"✓ {entity.canonical_name} ({entity.id}): public page {'on' if public else 'hidden'}.")
    if not public:
        # Spec #114: quote links that name them answer 410 from now on; take
        # their stored cards away too.
        withdrawn = _quote_share_service(ctx).forget_speaker_cards(entity.id)
        if withdrawn:
            click.echo(f"  Quote links that named them: {withdrawn} (now 410, cards deleted).")


@main.command("link-platforms")
@click.option("--podcast-id", help="Only this podcast (index or RSS URL)")
@click.option("--dry-run", "-d", is_flag=True, help="Fetch and match, but write nothing")
@click.option(
    "--force",
    "-f",
    is_flag=True,
    help="Ignore the not-found recheck interval and the weekly YouTube channel search throttle",
)
@click.option(
    "--forget-discovered",
    is_flag=True,
    help="Roll back YouTube channel discovery: drop discovered channels and the episode links they made",
)
@click.pass_context
@require_config
@log_command
def link_platforms(ctx, podcast_id, dry_run, force, forget_discovered):
    """Resolve per-episode Apple / Spotify / YouTube links (spec #87).

    Per show: one iTunes lookup for Apple, the feed's own links for Spotify
    and YouTube, then one flat channel listing for what YouTube is missing.
    Only shows with unlinked episodes among their newest 200 cost a request.
    Runs automatically after every refresh; this command is the backfill
    and the debugging surface.

    --forget-discovered undoes spec #87 Phase 3d for every show whose
    YouTube channel was found by search (or only --podcast-id): it deletes
    the episode links that channel's listing made and the not-found
    markers, keeps publisher-provided links, and clears the channel. Set
    PLATFORM_LINKS_YOUTUBE_DISCOVERY_DAYS=0 first, or the next pass
    searches again.
    """
    if forget_discovered:
        target_id = None
        if podcast_id:
            podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
            if not podcast:
                click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
                ctx.exit(1)
            target_id = podcast.id
        shows, links = ctx.obj.repository.forget_discovered_youtube_channels(target_id, dry_run=dry_run)
        verb = "Would forget" if dry_run else "Forgot"
        click.echo(f"✓ {verb} {shows} discovered YouTube channel(s) and {links} episode link row(s).")
        return

    service = _make_platform_link_service(ctx.obj.repository)
    if service is None:
        click.echo("❌ PLATFORM_LINKS_ENABLED is false — nothing to do.", err=True)
        ctx.exit(1)

    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        targets = [podcast]
    else:
        targets = ctx.obj.repository.get_all()

    if dry_run:
        click.echo("🔍 Dry run — fetching and matching, writing nothing.")
    click.echo(f"🔗 Resolving platform links for {len(targets)} podcast(s)...")

    totals = {"candidates": 0, "linked": 0, "not_found": 0}
    per_platform: dict = {}
    for podcast in targets:
        report = service.link_podcast(podcast, dry_run=dry_run, force=force)
        totals["candidates"] += report.candidates
        totals["linked"] += report.linked
        totals["not_found"] += report.not_found
        lines = []
        for outcome in report.outcomes:
            if outcome.skipped == "no_candidates":
                continue
            bucket = per_platform.setdefault(outcome.platform, {"linked": 0, "not_found": 0})
            bucket["linked"] += outcome.linked
            bucket["not_found"] += outcome.not_found
            methods = ", ".join(f"{k}={v}" for k, v in sorted(outcome.matched_by.items())) or "-"
            note = f" ({outcome.skipped})" if outcome.skipped else ""
            lines.append(f"{outcome.platform} {outcome.linked}/{outcome.candidates} [{methods}]{note}")
        if lines:
            click.echo(f"   {podcast.title}: " + "; ".join(lines))
    summary = ", ".join(f"{p}={b['linked']}" for p, b in sorted(per_platform.items())) or "-"
    click.echo(
        f"✓ Done: {totals['linked']} linked ({summary}), {totals['not_found']} not found, "
        f"{totals['candidates']} candidate(s) checked."
    )


@main.command()
@click.option("--podcast-id", help="Refresh specific podcast (index or RSS URL)")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to discover per podcast")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be discovered without updating feeds.json")
@click.option(
    "--queue",
    "-q",
    is_flag=True,
    help="Spec #48: enqueue REFRESH_FEED tasks for the worker instead of refreshing inline "
    "(also implied by REFRESH_VIA_QUEUE=true). With no --podcast-id, enqueues all due feeds.",
)
@click.pass_context
@require_config
@log_command
def refresh(ctx, podcast_id, max_episodes, dry_run, queue):
    """Refresh podcast feeds and discover new episodes (step 1)"""
    # Use shared services from context
    config = ctx.obj.config

    # Spec #48 — queued path: enqueue REFRESH_FEED task(s) and return. The
    # running server's worker (reserved REFRESH_FEED lane) processes them and
    # fans out per new episode. Triggered by the explicit --queue flag only —
    # NOT by REFRESH_VIA_QUEUE, so the default `thestill refresh` keeps its
    # inline behaviour (and FM-4 non-zero exit on feed errors) regardless of env.
    from .utils.config import get_default_refresh_interval_seconds

    if queue and not dry_run:
        from .core.queue_manager import QueueManager, TaskStage

        qm = make_queue_manager(config)
        if podcast_id:
            podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
            if not podcast:
                click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
                ctx.exit(1)
            task = qm.add_feed_task(str(podcast.id), TaskStage.REFRESH_FEED)
            if task:
                click.echo(f"📨 Enqueued REFRESH_FEED for: {podcast.title}")
            else:
                click.echo(f"↪️  Already queued (coalesced): {podcast.title}")
        else:
            repo = ctx.obj.repository
            repo.seed_unscheduled_feeds(get_default_refresh_interval_seconds())
            due = repo.get_due_podcasts()
            enqueued = 0
            for pid in due:
                if qm.add_feed_task(str(pid), TaskStage.REFRESH_FEED) is not None:
                    enqueued += 1
            click.echo(f"📨 Enqueued {enqueued} due feed(s) ({len(due)} due). Worker will refresh them.")
        click.echo("💡 Ensure the server/worker is running so tasks get processed.")
        return

    # Wire the queue so the inline refresh auto-enqueues newly discovered
    # episodes for the full pipeline (parity with the web app and the queued
    # ``--queue`` / handle_refresh_feed path). Tasks are processed by a running
    # server/worker; without one they queue harmlessly until a worker runs.

    refresh_service = RefreshService(
        ctx.obj.feed_manager,
        ctx.obj.podcast_service,
        queue_manager=make_queue_manager(config),
        config=config,
        platform_link_service=_make_platform_link_service(ctx.obj.repository),
    )

    # Use CLI option if provided, otherwise fall back to config
    max_episodes_limit = max_episodes if max_episodes else config.max_episodes_per_podcast

    # Check for new episodes
    click.echo("🔍 Checking for new episodes...")
    if max_episodes_limit:
        click.echo(f"   (Limiting to {max_episodes_limit} episodes per podcast)")

    try:
        result = refresh_service.refresh(
            podcast_id=podcast_id,
            max_episodes=max_episodes,
            max_episodes_per_podcast=max_episodes_limit,
            dry_run=dry_run,
        )
    except ValueError as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)

    if result.total_episodes == 0:
        if result.podcast_filter_applied:
            click.echo(f"✓ No new episodes found for podcast: {result.podcast_filter_applied}")
        else:
            click.echo("✓ No new episodes found")
    else:
        click.echo(f"📡 Found {result.total_episodes} new episode(s)")

        # Display episode names grouped by podcast
        for podcast, episodes in result.episodes_by_podcast:
            click.echo(f"\n📻 {podcast.title}")
            for episode in episodes:
                click.echo(f"  • {episode.title}")

        if dry_run:
            click.echo("\n(Run without --dry-run to update feeds.json)")
        else:
            click.echo(f"\n✅ Refresh complete! Discovered {result.total_episodes} new episode(s)")
            click.echo("💡 Next step: Run 'thestill download' to download audio files")

    # FM-4: a feed that errored is a silent-fleet signal. "0 new episodes"
    # used to be indistinguishable from "every feed crashed". Make it loud
    # and exit non-zero so cron/CI treats feeds going quiet as a failure.
    if result.podcasts_with_errors:
        click.echo(
            f"\n⚠️  {result.podcasts_with_errors} feed(s) errored during refresh — see logs "
            "(event=feed_refresh_summary, had_error=true). Their cache headers were not "
            "advanced, so the next refresh retries them.",
            err=True,
        )
        ctx.exit(1)


@main.command(name="repair-images")
@click.option("--podcast-id", help="Repair a specific podcast (index or RSS URL)")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would change without writing")
@click.pass_context
@require_config
@log_command
def repair_images(ctx, podcast_id, dry_run):
    """Re-sync stale episode artwork URLs from the live feed.

    ``refresh`` never revisits an existing episode, so artwork served behind
    rotating signed URLs (e.g. Transistor imgproxy) goes stale and 404s. This
    compares each tracked episode's stored image URL against the current feed
    and updates the ones that drifted.
    """
    click.echo("🖼️  Repairing episode artwork URLs..." + (" (dry run)" if dry_run else ""))

    outcome = ctx.obj.feed_manager.repair_episode_images(
        podcast_id=podcast_id,
        dry_run=dry_run,
    )

    if outcome.episodes_updated == 0:
        click.echo(f"✓ No stale artwork found ({outcome.podcasts_checked} podcast(s) checked)")
    else:
        verb = "Would update" if dry_run else "Updated"
        click.echo(
            f"✅ {verb} {outcome.episodes_updated} episode image(s) across {len(outcome.updated_by_podcast)} podcast(s):"
        )
        for slug, count in outcome.updated_by_podcast.items():
            click.echo(f"  • {slug}: {count}")
        if dry_run:
            click.echo("\n(Run without --dry-run to apply)")

    if outcome.podcasts_with_errors:
        click.echo(
            f"\n⚠️  {outcome.podcasts_with_errors} feed(s) errored during repair — see logs "
            "(event=image_repair_failed).",
            err=True,
        )
        ctx.exit(1)


@main.command()
@click.option("--podcast-id", help="Download from specific podcast (index or RSS URL)")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to download per podcast")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be downloaded without downloading")
@click.pass_context
@require_config
@log_command
def download(ctx, podcast_id, max_episodes, dry_run):
    """Download audio files for episodes that need downloading (step 2)"""
    # Use shared services from context
    config = ctx.obj.config
    feed_manager = ctx.obj.feed_manager
    downloader = ctx.obj.audio_downloader
    podcast_service = ctx.obj.podcast_service
    path_manager = ctx.obj.path_manager

    # Get episodes that need downloading
    click.echo("🔍 Looking for episodes to download...")
    episodes_to_download = feed_manager.get_episodes_to_download(str(config.storage_path))

    if not episodes_to_download:
        click.echo("✓ No episodes found that need downloading")
        click.echo("💡 Run 'thestill refresh' first to discover new episodes")
        return

    # Filter by podcast_id if specified
    if podcast_id:
        podcast = podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)

        episodes_to_download = [(p, eps) for p, eps in episodes_to_download if str(p.rss_url) == str(podcast.rss_url)]

        if not episodes_to_download:
            click.echo(f"✓ No episodes need downloading for podcast: {podcast.title}")
            return

    # Apply max_episodes limit
    if max_episodes:
        total = 0
        filtered = []
        for podcast, episodes in episodes_to_download:
            remaining = max_episodes - total
            if remaining <= 0:
                break
            filtered.append((podcast, episodes[:remaining]))
            total += len(episodes[:remaining])
        episodes_to_download = filtered

    # Count total episodes
    total_episodes = sum(len(eps) for _, eps in episodes_to_download)
    click.echo(f"📥 Found {total_episodes} episode(s) to download")

    if dry_run:
        for podcast, episodes in episodes_to_download:
            click.echo(f"\n📻 {podcast.title}")
            for episode in episodes:
                click.echo(f"  • {episode.title}")
        click.echo("\n(Run without --dry-run to actually download)")
        return

    # Download episodes
    downloaded_count = 0
    start_time = time.time()

    # Flatten episodes for progress bar
    all_episodes = []
    for podcast, episodes in episodes_to_download:
        for episode in episodes:
            all_episodes.append((podcast, episode))

    # Progress bar wrapper
    with click.progressbar(
        all_episodes,
        label="Downloading",
        show_pos=True,  # Show "X/Y" counter
        show_eta=True,  # Show estimated time
        file=sys.stderr,  # Use stderr (consistent with logging)
        item_show_func=lambda x: None,  # Disable default item display
    ) as bar:
        current_podcast = None
        for podcast, episode in bar:
            # Show podcast header when switching podcasts
            if current_podcast != podcast.title:
                click.echo(f"\n📻 {podcast.title}")
                click.echo("─" * 50)
                current_podcast = podcast.title

            click.echo(f"\n🎧 {episode.title}")

            try:
                audio_path = downloader.download_episode(episode, podcast)

                if audio_path:
                    # Get accurate duration from the downloaded file
                    full_audio_path = path_manager.original_audio_file(audio_path)
                    duration_seconds = get_audio_duration(full_audio_path)

                    # Store the relative path (includes podcast subdirectory)
                    feed_manager.mark_episode_downloaded(
                        str(podcast.rss_url), episode.external_id, audio_path, duration=duration_seconds
                    )
                    downloaded_count += 1
                    click.echo("✅ Downloaded successfully")

                    # Also download external transcripts if available (for evaluation/debugging)
                    external_downloader = ctx.obj.external_transcript_downloader
                    transcript_results = external_downloader.download_all_for_episode(
                        episode_id=episode.id,
                        podcast_slug=podcast.slug,
                        episode_slug=episode.slug,
                    )
                    if transcript_results:
                        formats = list(transcript_results.keys())
                        click.echo(f"📝 Downloaded external transcripts: {', '.join(formats)}")
                else:
                    click.echo("❌ Download failed")

            except Exception as e:
                click.echo(f"❌ Error downloading: {e}")
                continue

    total_time = time.time() - start_time
    click.echo("\n🎉 Download complete!")
    click.echo(f"✓ {downloaded_count} episode(s) downloaded in {total_time:.1f} seconds")
    if downloaded_count > 0:
        click.echo("💡 Next step: Run 'thestill downsample' to prepare audio for transcription")


@main.command()
@click.option("--podcast-id", help="Podcast ID (RSS URL or index) to downsample")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to downsample")
@click.option("--dry-run", "-d", is_flag=True, help="Preview what would be downsampled")
@click.pass_context
@require_config
@log_command
def downsample(ctx, podcast_id, max_episodes, dry_run):
    """Downsample downloaded audio to 16kHz, 16-bit, mono WAV format"""
    # Use shared services from context
    config = ctx.obj.config
    podcast_service = ctx.obj.podcast_service
    feed_manager = ctx.obj.feed_manager
    preprocessor = ctx.obj.audio_preprocessor

    click.echo("🔍 Looking for episodes to downsample...")

    # Get episodes that need downsampling
    episodes_to_downsample = feed_manager.get_episodes_to_downsample(str(config.storage_path))

    if not episodes_to_downsample:
        click.echo("✓ No episodes found that need downsampling")
        return

    # Filter by podcast_id if specified
    if podcast_id:
        podcast = podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)

        episodes_to_downsample = [
            (p, eps) for p, eps in episodes_to_downsample if str(p.rss_url) == str(podcast.rss_url)
        ]

        if not episodes_to_downsample:
            click.echo(f"✓ No episodes need downsampling for podcast: {podcast.title}")
            return

    # Apply max_episodes limit
    if max_episodes:
        total = 0
        filtered = []
        for podcast, episodes in episodes_to_downsample:
            remaining = max_episodes - total
            if remaining <= 0:
                break
            filtered.append((podcast, episodes[:remaining]))
            total += len(episodes[:remaining])
        episodes_to_downsample = filtered

    # Count total episodes
    total_count = sum(len(eps) for _, eps in episodes_to_downsample)
    click.echo(f"🔧 Found {total_count} episode(s) to downsample")

    if dry_run:
        for podcast, episodes in episodes_to_downsample:
            click.echo(f"\n📻 {podcast.title}")
            for episode in episodes:
                click.echo(f"  • {episode.title}")
        click.echo("\n(Run without --dry-run to actually downsample)")
        return

    # Downsample episodes
    downsampled_count = 0
    start_time = time.time()

    # Flatten episodes for progress bar
    all_episodes = []
    for podcast, episodes in episodes_to_downsample:
        for episode in episodes:
            all_episodes.append((podcast, episode))

    # Progress bar wrapper
    with click.progressbar(
        all_episodes,
        label="Downsampling",
        show_pos=True,  # Show "X/Y" counter
        show_eta=True,  # Show estimated time
        file=sys.stderr,  # Use stderr (consistent with logging)
        item_show_func=lambda x: None,  # Disable default item display
    ) as bar:
        current_podcast = None
        for podcast, episode in bar:
            # Show podcast header when switching podcasts
            if current_podcast != podcast.title:
                click.echo(f"\n📻 {podcast.title}")
                click.echo("─" * 50)
                current_podcast = podcast.title

            click.echo(f"\n🎧 {episode.title}")

            try:
                # Build paths
                original_audio_file = config.path_manager.original_audio_file(episode.audio_path)

                # Verify file exists before downsampling
                try:
                    config.path_manager.require_file_exists(original_audio_file, "Original audio file not found")
                except FileNotFoundError:
                    click.echo(f"❌ Original audio file not found: {episode.audio_path}")
                    continue

                # Determine output directory - use podcast subdirectory if audio_path has one
                audio_path_obj = Path(episode.audio_path)
                if len(audio_path_obj.parts) > 1:
                    # audio_path is like "podcast-slug/episode_hash.mp3", use podcast-slug subdirectory
                    podcast_subdir = audio_path_obj.parent
                    output_dir = config.path_manager.downsampled_audio_dir() / podcast_subdir
                else:
                    # Flat structure (legacy) - use podcast slug for new subdirectory
                    output_dir = config.path_manager.downsampled_audio_dir() / podcast.slug

                output_dir.mkdir(parents=True, exist_ok=True)

                # Downsample
                click.echo("🔧 Downsampling to 16kHz, 16-bit, mono WAV...")
                downsampled_path = preprocessor.downsample_audio(str(original_audio_file), str(output_dir))

                if downsampled_path:
                    # Store relative path: podcast-slug/filename.wav
                    downsampled_path_obj = Path(downsampled_path)
                    relative_path = f"{output_dir.name}/{downsampled_path_obj.name}"

                    # Get accurate duration from the downsampled file
                    duration_seconds = get_audio_duration(downsampled_path)

                    feed_manager.mark_episode_downsampled(
                        str(podcast.rss_url), episode.external_id, relative_path, duration=duration_seconds
                    )
                    downsampled_count += 1
                    click.echo("✅ Downsampled successfully")

                    # Auto-cleanup: delete original audio file after successful downsampling
                    if config.delete_audio_after_processing:
                        downloader = ctx.obj.audio_downloader
                        if downloader.delete_audio_file(episode):
                            # Clear the path in database since file no longer exists
                            feed_manager.clear_episode_audio_path(str(podcast.rss_url), episode.external_id)
                            click.echo("🗑️  Cleaned up original audio file")
                else:
                    click.echo("❌ Downsampling failed")

            except Exception as e:
                click.echo(f"❌ Error downsampling: {e}")
                import traceback

                traceback.print_exc()
                continue

    total_time = time.time() - start_time
    click.echo("\n🎉 Downsampling complete!")
    click.echo(f"✓ {downsampled_count} episode(s) downsampled in {total_time:.1f} seconds")


@main.command("clean-transcript")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be processed")
@click.option("--max-episodes", "-m", default=5, help="Maximum episodes to process")
@click.option("--force", "-f", is_flag=True, help="Re-process even if clean transcript exists")
@click.option("--stream", "-s", is_flag=True, help="Stream LLM output in real-time")
@click.pass_context
@require_config
@log_command
def clean_transcript(ctx, dry_run, max_episodes, force, stream):
    """Clean transcripts using facts-based two-pass approach"""
    import json

    from .core.transcript_cleaning_processor import TranscriptCleaningProcessor

    config = ctx.obj.config
    path_manager = ctx.obj.path_manager
    feed_manager = ctx.obj.feed_manager

    # Create LLM provider
    try:
        llm_provider = create_llm_provider_from_config(config)
        click.echo(f"✓ Using {config.llm_provider.upper()} provider with model: {llm_provider.get_model_name()}")
    except Exception as e:
        click.echo(f"❌ Failed to initialize LLM provider: {e}", err=True)
        ctx.exit(1)

    cleaning_processor = TranscriptCleaningProcessor(llm_provider)

    # Find transcripts to clean
    click.echo("🔍 Looking for transcripts to clean...")

    podcasts = feed_manager.list_podcasts()
    transcripts_to_clean = []

    for podcast in podcasts:
        for episode in podcast.episodes:
            if episode.raw_transcript_path:
                transcript_path = path_manager.raw_transcript_file(episode.raw_transcript_path)
                if not transcript_path.exists():
                    continue

                # Check if already cleaned (unless force)
                if not force and episode.clean_transcript_path:
                    clean_path = path_manager.clean_transcript_file(episode.clean_transcript_path)
                    if clean_path.exists():
                        continue

                transcripts_to_clean.append((podcast, episode, transcript_path))

    if not transcripts_to_clean:
        click.echo("✓ No transcripts found to clean")
        return

    total_transcripts = min(len(transcripts_to_clean), max_episodes)
    click.echo(f"📄 Found {len(transcripts_to_clean)} transcripts. Processing {total_transcripts} episodes")

    if dry_run:
        for podcast, episode, _ in transcripts_to_clean[:max_episodes]:
            click.echo(f"  • {podcast.title}: {episode.title}")
        click.echo("\n(Run without --dry-run to process)")
        return

    total_processed = 0
    start_time = time.time()

    # Create streaming callback if enabled (defined once, outside loop)
    def _stream_chunk(chunk: str) -> None:
        """Print LLM output chunks in real-time."""
        sys.stdout.write(chunk)
        sys.stdout.flush()

    stream_callback = _stream_chunk if stream else None

    for podcast, episode, transcript_path in transcripts_to_clean[:max_episodes]:
        click.echo(f"\n📻 {podcast.title}")
        click.echo(f"🎧 {episode.title}")
        click.echo("─" * 50)

        try:
            # Load transcript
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
                # Last part is hash, everything between first and last is episode slug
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

            # Clean transcript
            result = cleaning_processor.clean_transcript(
                transcript_data=transcript_data,
                podcast_title=podcast.title,
                podcast_description=podcast.description,
                episode_title=episode.title,
                episode_description=episode.description,
                podcast_slug=podcast.slug,
                episode_slug=episode.slug,
                output_path=str(cleaned_path),
                path_manager=path_manager,
                on_stream_chunk=stream_callback,
                language=podcast.language,
            )

            # Add newline after streaming completes
            if stream:
                click.echo("")  # End the streamed output with newline

            if result:
                # Derive the DB-relative JSON sidecar path from the MD
                # filename — the processor writes it alongside the MD
                # when the segmented pipeline is the primary producer.
                # Only set it on the DB row when that pipeline actually
                # ran; otherwise we'd point at a non-existent file.
                clean_transcript_json_db_path: Optional[str] = None
                if result.get("cleaned_json_path"):
                    json_filename = f"{Path(cleaned_filename).stem}.json"
                    clean_transcript_json_db_path = f"{podcast.slug}/{json_filename}"

                # Update feed manager
                # Note: raw_transcript_path is preserved (episode.raw_transcript_path)
                feed_manager.mark_episode_processed(
                    str(podcast.rss_url),
                    episode.external_id,
                    raw_transcript_path=episode.raw_transcript_path,
                    clean_transcript_path=clean_transcript_db_path,
                    clean_transcript_json_path=clean_transcript_json_db_path,
                )

                total_processed += 1
                click.echo("✅ Transcript cleaned successfully!")
                click.echo(f"👥 Speakers: {len(result['episode_facts'].speaker_mapping)}")

        except Exception as e:
            click.echo(f"❌ Error: {e}")
            import traceback

            traceback.print_exc()
            continue

    total_time = time.time() - start_time
    click.echo("\n🎉 Processing complete!")
    click.echo(f"✓ {total_processed} transcripts cleaned in {total_time:.1f} seconds")


# ============================================================================
# Facts management commands (for transcript cleaning)
# ============================================================================


@main.group()
@click.pass_context
def facts(ctx):
    """Manage podcast and episode facts for transcript cleaning"""
    pass


@facts.command("list")
@click.pass_context
@require_config
def facts_list(ctx):
    """List all facts files"""
    path_manager = ctx.obj.path_manager

    # List podcast facts
    podcast_facts_dir = path_manager.podcast_facts_dir()
    episode_facts_dir = path_manager.episode_facts_dir()

    click.echo(CLIFormatter.format_header("Facts Files"))

    # Podcast facts
    click.echo("\n📻 Podcast Facts:")
    if podcast_facts_dir.exists():
        podcast_files = list(podcast_facts_dir.glob("*.facts.md"))
        if podcast_files:
            for f in sorted(podcast_files):
                click.echo(f"  • {f.name}")
        else:
            click.echo("  (no podcast facts files)")
    else:
        click.echo("  (directory not created)")

    # Episode facts (now in subdirectories by podcast)
    click.echo("\n🎧 Episode Facts:")
    if episode_facts_dir.exists():
        # List podcast subdirectories
        podcast_subdirs = [d for d in episode_facts_dir.iterdir() if d.is_dir()]
        if podcast_subdirs:
            total_files = 0
            for podcast_dir in sorted(podcast_subdirs):
                episode_files = list(podcast_dir.glob("*.facts.md"))
                if episode_files:
                    total_files += len(episode_files)
                    click.echo(f"  📻 {podcast_dir.name}/ ({len(episode_files)} episodes)")
                    # Show first 3 per podcast
                    for f in sorted(episode_files)[:3]:
                        click.echo(f"     • {f.name}")
                    if len(episode_files) > 3:
                        click.echo(f"     ... and {len(episode_files) - 3} more")
            if total_files == 0:
                click.echo("  (no episode facts files)")
        else:
            click.echo("  (no episode facts files)")
    else:
        click.echo("  (directory not created)")


@facts.command("show")
@click.option("--podcast-id", "-p", help="Podcast ID (index or URL)")
@click.option("--episode-id", "-e", help="Episode ID (index, 'latest', or slug)")
@click.pass_context
@require_config
def facts_show(ctx, podcast_id, episode_id):
    """Show facts for a podcast or episode"""
    from .core.facts_manager import FactsManager
    from .utils.slug import generate_slug

    path_manager = ctx.obj.path_manager
    repository = ctx.obj.repository
    podcast_service = ctx.obj.podcast_service
    facts_manager = FactsManager(path_manager)

    if episode_id and podcast_id:
        # Show episode facts - need both podcast and episode to build path
        podcast = podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}")
            ctx.exit(1)

        episode = podcast_service.get_episode(podcast_id, episode_id)
        if not episode:
            click.echo(f"❌ Episode not found: {episode_id}")
            ctx.exit(1)

        episode_facts = facts_manager.load_episode_facts(podcast.slug, episode.slug)
        if episode_facts:
            click.echo(CLIFormatter.format_header(f"Episode Facts: {episode_facts.episode_title}"))
            click.echo(facts_manager.get_episode_facts_markdown(podcast.slug, episode.slug))
        else:
            click.echo(f"❌ No facts file found for episode: {episode.title}")
            click.echo(f"   Expected file: {facts_manager.get_episode_facts_path(podcast.slug, episode.slug)}")
            ctx.exit(1)

    elif podcast_id:
        # Get podcast
        podcast = None
        if podcast_id.isdigit():
            podcast = repository.get_by_index(int(podcast_id))
        elif podcast_id.startswith("http"):
            podcast = repository.get_by_url(podcast_id)

        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}")
            ctx.exit(1)

        podcast_slug = generate_slug(podcast.title)
        podcast_facts = facts_manager.load_podcast_facts(podcast_slug)

        if podcast_facts:
            click.echo(CLIFormatter.format_header(f"Podcast Facts: {podcast_facts.podcast_title}"))
            click.echo(facts_manager.get_podcast_facts_markdown(podcast_slug))
        else:
            click.echo(f"❌ No facts file found for podcast: {podcast.title}")
            click.echo(f"   Expected file: {facts_manager.get_podcast_facts_path(podcast_slug)}")
            ctx.exit(1)
    else:
        click.echo("❌ Please specify --podcast-id or --episode-id")
        ctx.exit(1)


@facts.command("edit")
@click.option("--podcast-id", "-p", help="Podcast ID (index or URL)")
@click.option("--episode-id", "-e", help="Episode ID (index, 'latest', or slug)")
@click.pass_context
@require_config
def facts_edit(ctx, podcast_id, episode_id):
    """Open facts file in $EDITOR"""
    import os
    import subprocess

    from .core.facts_manager import FactsManager
    from .utils.slug import generate_slug

    path_manager = ctx.obj.path_manager
    repository = ctx.obj.repository
    podcast_service = ctx.obj.podcast_service
    facts_manager = FactsManager(path_manager)

    editor = os.environ.get("EDITOR", "nano")
    file_path = None

    if episode_id and podcast_id:
        # Episode facts - need both podcast and episode
        podcast = podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}")
            ctx.exit(1)

        episode = podcast_service.get_episode(podcast_id, episode_id)
        if not episode:
            click.echo(f"❌ Episode not found: {episode_id}")
            ctx.exit(1)

        file_path = facts_manager.get_episode_facts_path(podcast.slug, episode.slug)
    elif podcast_id:
        podcast = None
        if podcast_id.isdigit():
            podcast = repository.get_by_index(int(podcast_id))
        elif podcast_id.startswith("http"):
            podcast = repository.get_by_url(podcast_id)

        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}")
            ctx.exit(1)

        podcast_slug = generate_slug(podcast.title)
        file_path = facts_manager.get_podcast_facts_path(podcast_slug)
    else:
        click.echo("❌ Please specify --podcast-id or --episode-id")
        ctx.exit(1)

    if not file_path.exists():
        click.echo(f"❌ Facts file not found: {file_path}")
        click.echo("   Run clean-transcript first to generate facts.")
        ctx.exit(1)

    click.echo(f"Opening {file_path} with {editor}...")
    subprocess.run([editor, str(file_path)])


@facts.command("extract")
@click.option("--podcast-id", "-p", required=True, help="Podcast ID (index or URL)")
@click.option("--episode-id", "-e", help="Episode UUID (or 'latest')")
@click.option("--force", "-f", is_flag=True, help="Overwrite existing facts")
@click.pass_context
@require_config
def facts_extract(ctx, podcast_id, episode_id, force):
    """Extract facts from a transcript"""
    import json

    from .core.facts_extractor import FactsExtractor
    from .core.facts_manager import FactsManager
    from .utils.slug import generate_slug

    config = ctx.obj.config
    path_manager = ctx.obj.path_manager
    repository = ctx.obj.repository
    facts_manager = FactsManager(path_manager)

    # Get podcast
    podcast = None
    if podcast_id.isdigit():
        podcast = repository.get_by_index(int(podcast_id))
    elif podcast_id.startswith("http"):
        podcast = repository.get_by_url(podcast_id)

    if not podcast:
        click.echo(f"❌ Podcast not found: {podcast_id}")
        ctx.exit(1)

    # Get episode
    episode = None
    if episode_id == "latest":
        # Find most recent episode with transcript
        for ep in sorted(podcast.episodes, key=lambda e: e.pub_date or e.created_at, reverse=True):
            if ep.raw_transcript_path:
                episode = ep
                break
    elif episode_id:
        # get_episode returns (podcast, episode); the podcast is the one
        # resolved above, so only the episode is kept.
        found = repository.get_episode(episode_id)
        episode = found[1] if found else None
    else:
        # Find first episode with transcript
        for ep in podcast.episodes:
            if ep.raw_transcript_path:
                episode = ep
                break

    if not episode:
        click.echo(f"❌ No episode with transcript found")
        ctx.exit(1)

    # Check existing facts
    podcast_slug = podcast.slug or generate_slug(podcast.title)
    episode_slug = episode.slug or generate_slug(episode.title)
    if not force:
        if facts_manager.load_episode_facts(podcast_slug, episode_slug):
            click.echo(f"❌ Episode facts already exist. Use --force to overwrite.")
            ctx.exit(1)

    # Load transcript
    transcript_path = path_manager.raw_transcript_file(episode.raw_transcript_path)
    if not transcript_path.exists():
        click.echo(f"❌ Transcript file not found: {transcript_path}")
        ctx.exit(1)

    with open(transcript_path, "r", encoding="utf-8") as f:
        transcript_data = json.load(f)

    # Create LLM provider
    try:
        llm_provider = create_llm_provider_from_config(config)
        click.echo(f"✓ Using {config.llm_provider.upper()} provider")
    except Exception as e:
        click.echo(f"❌ Failed to initialize LLM provider: {e}", err=True)
        ctx.exit(1)

    # Extract facts
    click.echo(f"📻 {podcast.title}")
    click.echo(f"🎧 {episode.title}")
    click.echo("─" * 50)

    facts_extractor = FactsExtractor(llm_provider)

    # Load existing podcast facts (for context)
    podcast_facts = facts_manager.load_podcast_facts(podcast_slug)

    click.echo("Extracting episode facts...")
    episode_facts = facts_extractor.extract_episode_facts(
        transcript_data=transcript_data,
        podcast_title=podcast.title,
        podcast_description=podcast.description,
        episode_title=episode.title,
        episode_description=episode.description,
        podcast_facts=podcast_facts,
        language=podcast.language,
    )

    # Save episode facts
    facts_manager.save_episode_facts(podcast_slug, episode_slug, episode_facts)
    click.echo(f"✓ Saved episode facts: {facts_manager.get_episode_facts_path(podcast_slug, episode_slug)}")

    # Extract podcast facts if not present
    if not podcast_facts:
        click.echo("Extracting podcast facts (first episode)...")
        podcast_facts = facts_extractor.extract_initial_podcast_facts(
            transcript_data=transcript_data,
            podcast_title=podcast.title,
            podcast_description=podcast.description,
            episode_facts=episode_facts,
            language=podcast.language,
        )
        facts_manager.save_podcast_facts(podcast_slug, podcast_facts)
        click.echo(f"✓ Saved podcast facts: {facts_manager.get_podcast_facts_path(podcast_slug)}")

    click.echo("\n✅ Facts extraction complete!")
    click.echo(f"   Speakers identified: {len(episode_facts.speaker_mapping)}")
    click.echo(f"   Guests: {len(episode_facts.guests)}")
    click.echo(f"   Topics: {len(episode_facts.topics_keywords)}")


@main.command()
@click.pass_context
@require_config
@log_command
def status(ctx):
    """Show system status and statistics"""
    # Use shared services from context
    config = ctx.obj.config
    stats_service = ctx.obj.stats_service

    click.echo(CLIFormatter.format_header("Thestill Status"))

    # Get statistics from service
    stats = stats_service.get_stats()

    # Storage info
    click.echo(f"Storage path: {stats.storage_path}")
    click.echo(f"Audio files: {stats.audio_files_count} files")
    click.echo(f"Transcripts available: {stats.transcripts_available} files")

    # Configuration
    click.echo("\nConfiguration:")

    # Transcription settings
    click.echo(f"  Transcription provider: {config.transcription_provider}")
    if config.transcription_provider == "whisper":
        click.echo(f"  Whisper model: {config.whisper_model}")
        click.echo(f"  Whisper device: {config.whisper_device}")
    elif config.transcription_provider == "google":
        click.echo(f"  Google Cloud project: {config.google_cloud_project_id or 'Not set'}")
        click.echo(f"  Google Cloud bucket: {config.google_storage_bucket or 'Auto'}")
    elif config.transcription_provider == "elevenlabs":
        click.echo(f"  ElevenLabs model: {config.elevenlabs_model}")
        click.echo(f"  ElevenLabs API key: {'✓ Set' if config.elevenlabs_api_key else '✗ Not set'}")

    # Spec #104 — where operator alerts go.
    alert_channels = []
    if config.admin_alert_email:
        alert_channels.append(
            f"email to {len(config.admin_alert_email)}"
            if config.email_provider != "none"
            else "email (EMAIL_PROVIDER=none!)"
        )
    if config.alert_webhook_url:
        alert_channels.append("webhook")
    click.echo(f"  Operator alerts: {' + '.join(alert_channels) + ' + log' if alert_channels else 'log only'}")

    # Diarization settings
    click.echo(f"  Speaker diarization: {'✓ Enabled' if config.enable_diarization else '✗ Disabled'}")
    if config.enable_diarization:
        if config.min_speakers or config.max_speakers:
            speakers_range = f"{config.min_speakers or 'auto'}-{config.max_speakers or 'auto'}"
            click.echo(f"  Speaker range: {speakers_range}")
        if config.transcription_provider == "whisper":
            click.echo(f"  Diarization model: {config.diarization_model}")

    # LLM settings
    click.echo(f"  LLM provider: {config.llm_provider}")
    # Create provider instances directly to avoid health checks in create_llm_provider
    if config.llm_provider == "openai":
        from thestill.core.llm_provider import OpenAIProvider

        try:
            llm_provider = OpenAIProvider(api_key=config.openai_api_key, model=config.openai_model)
            click.echo(f"  LLM model: {llm_provider.get_model_display_name()}")
        except Exception:
            click.echo(f"  LLM model: OpenAI {config.openai_model}")
    elif config.llm_provider == "ollama":
        from thestill.core.llm_provider import OllamaProvider

        try:
            llm_provider = OllamaProvider(base_url=config.ollama_base_url, model=config.ollama_model)
            click.echo(f"  LLM model: {llm_provider.get_model_display_name()}")
        except Exception:
            click.echo(f"  LLM model: Ollama {config.ollama_model}")
        click.echo(f"  Ollama URL: {config.ollama_base_url}")
    elif config.llm_provider == "gemini":
        from thestill.core.llm_provider import GeminiProvider

        try:
            llm_provider = GeminiProvider(api_key=config.gemini_api_key, model=config.gemini_model)
            click.echo(f"  LLM model: {llm_provider.get_model_display_name()}")
        except Exception:
            click.echo(f"  LLM model: Google {config.gemini_model}")
    elif config.llm_provider == "anthropic":
        from thestill.core.llm_provider import AnthropicProvider

        try:
            llm_provider = AnthropicProvider(api_key=config.anthropic_api_key, model=config.anthropic_model)
            click.echo(f"  LLM model: {llm_provider.get_model_display_name()}")
        except Exception:
            click.echo(f"  LLM model: Anthropic {config.anthropic_model}")

    # Transcript cleaning settings
    if config.enable_transcript_cleaning:
        click.echo(f"  Transcript cleaning: ✓ Enabled ({config.cleaning_provider}/{config.cleaning_model})")

    # Processing settings
    click.echo(f"  Max workers: {config.max_workers}")
    if config.max_episodes_per_podcast:
        click.echo(f"  Max episodes per podcast: {config.max_episodes_per_podcast}")

    # Podcast stats with pipeline breakdown
    click.echo("\nPodcast Statistics:")
    click.echo(f"  Tracked podcasts: {stats.podcasts_tracked}")
    click.echo(f"  Total episodes: {stats.episodes_total}")
    click.echo("")
    click.echo("  Pipeline Progress:")
    click.echo(f"    ○ Discovered (not downloaded):  {stats.episodes_discovered}")
    click.echo(f"    ↓ Downloaded:                   {stats.episodes_downloaded}")
    click.echo(f"    ♪ Downsampled:                  {stats.episodes_downsampled}")
    click.echo(f"    ✎ Transcribed:                  {stats.episodes_transcribed}")
    click.echo(f"    ✓ Cleaned:                      {stats.episodes_cleaned}")
    click.echo(f"    ★ Summarized (fully processed): {stats.episodes_summarized}")
    click.echo("")
    click.echo(
        f"  Summary: {stats.episodes_summarized}/{stats.episodes_total} fully processed ({stats.episodes_unprocessed} in progress)"
    )
    click.echo("")
    click.echo("Corpus chunk index (sqlite-vec):")
    click.echo(f"  Chunks indexed:  {stats.chunks_count:,}")
    click.echo(f"  Embedding model: {stats.embedding_model or '(none — run `thestill chunks backfill`)'}")
    click.echo("")
    click.echo("Entity extraction:")
    click.echo(f"  Skipped (legacy, no JSON sidecar): {stats.episodes_skipped_legacy:,}")
    click.echo(f"  Available on this host:            {'yes' if stats.entity_extraction_available else 'NO'}")
    backlog = stats.episodes_entities_skipped_unavailable
    click.echo(f"  Skipped (extractor unavailable):   {backlog:,}")
    if backlog:
        click.echo("    ^ owed work: these episodes have no entity mentions. Backfill on a host with")
        click.echo("      the `entities` extra: thestill rebuild-entities (see specs/66).")
    deferred = stats.episodes_entities_linking_deferred
    click.echo(f"  Linking deferred (outage):         {deferred:,}")
    if deferred:
        click.echo("    ^ owed work: Wikidata or the LLM was unreachable, so these episodes' mentions are")
        click.echo("      still pending. Searchable meanwhile. Finish them with: thestill resolve-entities")
    click.echo("")
    # Spec #60 — feed refresh health: make a mass park/quarantine visible
    # instead of silent (the 2026-07-15 incident's second half).
    click.echo("Feed refresh health:")
    click.echo(f"  Active (scheduled):      {stats.refresh_active}")
    click.echo(f"  Due now:                 {stats.refresh_due_now}")
    click.echo(f"  Backing off (failing):   {stats.refresh_backing_off}")
    click.echo(f"  Parked/quarantined:      {stats.refresh_parked_total}")
    for reason, count in sorted(stats.refresh_parked_by_reason.items()):
        click.echo(f"    - {reason}: {count}")

    # Show pending Google Cloud transcription operations (if using Google provider)
    if config.transcription_provider.lower() == "google":
        try:
            transcriber = GoogleCloudTranscriber(
                credentials_path=config.google_app_credentials or None,
                project_id=config.google_cloud_project_id or None,
                storage_bucket=config.google_storage_bucket or None,
                enable_diarization=config.enable_diarization,
                min_speakers=config.min_speakers,
                max_speakers=config.max_speakers,
                path_manager=config.path_manager,
                pending_ops_repository=ctx.obj.pending_ops_repository,
            )
            pending_ops = transcriber.list_pending_operations()
            if pending_ops:
                click.echo("\n⏳ Pending Transcription Operations:")
                for op in pending_ops:
                    age_hours = (now_utc() - ensure_utc(op.created_at)).total_seconds() / 3600
                    click.echo(f"   • {op.podcast_slug}/{op.episode_slug}")
                    click.echo(f"     Started: {age_hours:.1f} hours ago")
                    click.echo(f"     Operation: {op.operation_id[:16]}...")
                click.echo(f"\n   Run 'thestill transcribe' to check and download completed operations")
        except Exception:
            pass  # Silently skip if Google Cloud is not configured


@main.command()
@click.option("--limit", "-l", type=int, default=20, help="Number of items to show (default: 20)")
@click.pass_context
@require_config
@log_command
def activity(ctx, limit):
    """Show recent processing activity log"""
    # Get activity from service
    items = ctx.obj.stats_service.get_recent_activity(limit=limit)

    # Format and display
    output = CLIFormatter.format_activity_log(items)
    click.echo(output)


@main.command()
@click.option("--dry-run", is_flag=True, help="Preview what would be deleted without actually deleting")
@click.pass_context
@require_config
@log_command
def cleanup(ctx, dry_run):
    """Clean up old audio files and sync database.

    Removes audio files older than CLEANUP_DAYS from both original_audio/
    and downsampled_audio/ directories. Also clears the corresponding
    database paths so episodes can be re-downloaded if needed.

    Episodes that are already transcribed will NOT be re-transcribed
    (transcript paths are preserved).
    """
    config = ctx.obj.config
    path_manager = ctx.obj.path_manager
    repository = ctx.obj.repository

    if dry_run:
        click.echo(f"🧹 [DRY RUN] Previewing cleanup of files older than {config.cleanup_days} days...")
    else:
        click.echo(f"🧹 Cleaning up files older than {config.cleanup_days} days...")

    cutoff_time = time.time() - (config.cleanup_days * 24 * 60 * 60)

    # Collect files to delete from both directories
    # Store relative paths (e.g., "podcast-slug/episode.mp3") to match database paths
    deleted_original = []  # List of relative paths deleted from original_audio
    deleted_downsampled = []  # List of relative paths deleted from downsampled_audio

    # Process original_audio directory
    original_dir = path_manager.original_audio_dir()
    if original_dir.exists():
        for file_path in original_dir.glob("**/*"):
            if file_path.is_file() and file_path.stat().st_mtime < cutoff_time:
                # Get relative path from original_audio dir (e.g., "podcast-slug/episode.mp3")
                relative_path = str(file_path.relative_to(original_dir))
                if dry_run:
                    click.echo(f"  Would delete: original_audio/{relative_path}")
                else:
                    try:
                        file_path.unlink()
                        click.echo(f"  Deleted: original_audio/{relative_path}")
                    except Exception as e:
                        click.echo(f"  ⚠️ Error deleting {relative_path}: {e}", err=True)
                        continue
                deleted_original.append(relative_path)

    # Process downsampled_audio directory
    downsampled_dir = path_manager.downsampled_audio_dir()
    if downsampled_dir.exists():
        for file_path in downsampled_dir.glob("**/*"):
            if file_path.is_file() and file_path.stat().st_mtime < cutoff_time:
                # Get relative path from downsampled_audio dir
                relative_path = str(file_path.relative_to(downsampled_dir))
                if dry_run:
                    click.echo(f"  Would delete: downsampled_audio/{relative_path}")
                else:
                    try:
                        file_path.unlink()
                        click.echo(f"  Deleted: downsampled_audio/{relative_path}")
                    except Exception as e:
                        click.echo(f"  ⚠️ Error deleting {relative_path}: {e}", err=True)
                        continue
                deleted_downsampled.append(relative_path)

    total_files = len(deleted_original) + len(deleted_downsampled)

    if total_files == 0:
        click.echo("✓ No files to delete")
        return

    # Sync database - clear paths for deleted files
    # This preserves transcript paths so already-transcribed episodes won't be re-processed
    db_updates = 0
    podcasts = repository.get_all()

    for podcast in podcasts:
        for episode in podcast.episodes:
            updates = {}

            # Check if original audio was deleted
            if episode.audio_path and episode.audio_path in deleted_original:
                updates["audio_path"] = None

            # Check if downsampled audio was deleted
            if episode.downsampled_audio_path and episode.downsampled_audio_path in deleted_downsampled:
                updates["downsampled_audio_path"] = None

            # Apply updates if any
            if updates:
                if dry_run:
                    click.echo(f"  Would clear DB paths for: {episode.title[:50]}...")
                else:
                    repository.update_episode(str(podcast.rss_url), episode.external_id, updates)
                    click.echo(f"  Cleared DB paths for: {episode.title[:50]}...")
                db_updates += 1

    if dry_run:
        click.echo(f"\n✓ Would delete {total_files} file(s) and update {db_updates} episode(s) (dry-run mode)")
    else:
        click.echo(f"\n✓ Cleanup complete - deleted {total_files} file(s), updated {db_updates} episode(s)")


def _raw_transcript_written_since(repository, path_manager, episode_id: str, since: float) -> bool:
    """True when the episode's raw transcript file exists and was written at
    or after ``since`` (epoch seconds). The webhook writes it to the same
    deterministic path on a re-transcription, so a changed path is no signal."""
    found = repository.get_episode(episode_id)
    raw_path = found[1].raw_transcript_path if found else None
    if not raw_path:
        return False
    path = path_manager.raw_transcript_file(raw_path)
    return path.exists() and path.stat().st_mtime >= since


def _wait_for_webhook_transcripts(
    *,
    pending_ops_repository,
    submitted: dict,
    transcript_written,
    echo=click.echo,
    sleep=time.sleep,
    poll_seconds: float = 2.0,
) -> tuple:
    """Wait until every submitted ElevenLabs job has called back.

    Waits on stored state rather than an in-process tracker, so it finishes
    whichever process receives the callback: this CLI's own webhook server or
    an already running ``thestill server``. An episode is settled when the
    webhook has removed its ElevenLabs pending operation, or when a raw
    transcript was written after submission (a callback that beat the
    pending-operation write).

    Args:
        submitted: episode_id -> submission time (epoch seconds).
        transcript_written: ``(episode_id, since) -> bool``, see
            ``_raw_transcript_written_since``.

    Returns:
        (delivered, failed) episode-id lists; failed means the callback came
        but no transcript was written.
    """

    def settled(episode_id):
        if transcript_written(episode_id, submitted[episode_id]):
            return True
        return not any(op.provider == "elevenlabs" for op in pending_ops_repository.list_by_episode(episode_id))

    waiting = list(submitted)
    delivered, failed = [], []
    last_reported = None
    while waiting:
        for episode_id in list(waiting):
            if settled(episode_id):
                waiting.remove(episode_id)
                (delivered if transcript_written(episode_id, submitted[episode_id]) else failed).append(episode_id)
        if waiting:
            if len(waiting) != last_reported:
                echo(f"   {len(waiting)} webhook callback(s) still pending...")
                last_reported = len(waiting)
            sleep(poll_seconds)
    return delivered, failed


@main.command()
@click.argument("audio_path", type=click.Path(exists=True), required=False)
@click.option("--downsample", is_flag=True, help="Enable audio downsampling (16kHz, mono, 16-bit)")
@click.option("--podcast-id", help="Transcribe episodes from specific podcast (index or RSS URL)")
@click.option("--episode-id", help="Transcribe specific episode (requires --podcast-id)")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to transcribe")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be transcribed without transcribing")
@click.option(
    "--cancel-pending",
    is_flag=True,
    help="Download completed operations and CANCEL still-running ones (don't wait)",
)
@click.option(
    "--language",
    "-l",
    default="en",
    help="Language code for standalone transcription (ISO 639-1, e.g., 'en', 'hr'). Ignored for batch mode.",
)
@click.pass_context
@require_config
@log_command
def transcribe(ctx, audio_path, downsample, podcast_id, episode_id, max_episodes, dry_run, cancel_pending, language):
    """Transcribe audio files to JSON transcripts.

    Without arguments: Transcribes all downloaded episodes that need transcription.
    With audio_path: Transcribes a specific audio file (standalone mode).
    """
    config = ctx.obj.config
    preprocessor = ctx.obj.audio_preprocessor

    # Initialize the appropriate transcriber based on config settings.
    # Construction is delegated to core.transcriber_factory so CLI, web, and
    # MCP stay in lockstep; the CLI layers provider-specific UX (echoes,
    # webhook-server startup, pending-ops inspection) on top.
    from .core.transcriber_factory import create_transcriber
    from .utils.exceptions import ThestillError

    provider = config.transcription_provider.lower()
    provider_intros = {
        "google": "🎤 Using Google Cloud Speech-to-Text",
        "elevenlabs": "🎤 Using ElevenLabs Speech-to-Text",
        "dalston": "🎤 Using Dalston Speech-to-Text",
        "parakeet": "🎤 Using NVIDIA Parakeet Speech-to-Text",
    }
    if provider in provider_intros:
        click.echo(provider_intros[provider])
    elif config.enable_diarization:
        click.echo("🎤 Using WhisperX with speaker diarization enabled")
    else:
        click.echo(f"🎤 Using Whisper model: {config.whisper_model}")

    # Credential / config validation with a friendly exit for the CLI.
    try:
        from .core.transcriber_factory import validate_transcription_provider

        validate_transcription_provider(config)
    except ThestillError as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)

    # ElevenLabs: start the webhook server before constructing the transcriber
    # so the transcriber can be told whether to wait for callbacks vs poll.
    elevenlabs_use_async = False
    elevenlabs_wait_for_webhook = False
    if provider == "elevenlabs":
        from .web import BackgroundWebhookServer, ExistingServerInfo, webhook_server_context

        webhook_server = webhook_server_context(
            config=config,
            port=config.webhook_server_port,
        )
        ctx.obj.webhook_server_context = webhook_server
        server = webhook_server.__enter__()
        ctx.obj.started_webhook_server = isinstance(server, BackgroundWebhookServer)

        webhook_available = isinstance(server, (BackgroundWebhookServer, ExistingServerInfo))

        if isinstance(server, BackgroundWebhookServer):
            click.echo(f"🌐 Webhook server started on port {config.webhook_server_port}")
            click.echo(f"   Webhook URL: {server.webhook_url}")
        elif isinstance(server, ExistingServerInfo):
            click.echo(f"✅ thestill server already running on port {config.webhook_server_port}")
            click.echo(f"   Webhook URL: {server.webhook_url}")
        else:
            click.echo(
                f"⚠️  Port {config.webhook_server_port} in use by another service - "
                "will use polling mode instead of webhooks",
                err=True,
            )

        elevenlabs_use_async = True
        elevenlabs_wait_for_webhook = webhook_available
        ctx.obj.using_webhook_mode = webhook_available

    try:
        transcriber = create_transcriber(
            config,
            path_manager=config.path_manager,
            pending_ops_repository=ctx.obj.pending_ops_repository,
            console=ctx.obj.console,
            elevenlabs_use_async=elevenlabs_use_async,
            elevenlabs_async_threshold_mb=config.elevenlabs_async_threshold_mb,
            elevenlabs_tag_audio_events=True,
            elevenlabs_wait_for_webhook=elevenlabs_wait_for_webhook,
        )
    except ImportError as e:
        click.echo(f"❌ {e}", err=True)
        install_hints = {
            "google": "   Install with: pip install google-cloud-speech google-cloud-storage",
            "dalston": ("   Install with: pip install " "git+https://github.com/ssarunic/dalston.git#subdirectory=sdk"),
        }
        if provider in install_hints:
            click.echo(install_hints[provider], err=True)
        ctx.exit(1)

    # Provider-specific post-construction UX.
    if provider == "dalston":
        click.echo(f"   Server: {config.dalston_base_url}")
        if config.dalston_model:
            click.echo(f"   Model: {config.dalston_model}")
    elif provider == "google":
        # For chunked transcriptions, individual chunks are persisted as
        # operations and picked up by _transcribe_chunked on the next run.
        # Here we only surface their presence and handle --cancel-pending.
        pending_ops = transcriber.list_pending_operations()
        if pending_ops:
            episodes_with_pending = set((op.podcast_slug, op.episode_slug) for op in pending_ops)
            click.echo(
                f"\n⏳ Found {len(pending_ops)} pending chunk operation(s) for {len(episodes_with_pending)} episode(s)"
            )
            for podcast_slug, episode_slug in sorted(episodes_with_pending):
                chunk_count = sum(
                    1 for op in pending_ops if op.podcast_slug == podcast_slug and op.episode_slug == episode_slug
                )
                click.echo(f"   • {podcast_slug}/{episode_slug} ({chunk_count} chunk(s))")

            if cancel_pending:
                click.echo("\n⏹ Cancelling pending operations...")
                results = transcriber.reset_pending_operations()

                completed_count = sum(1 for op, data in results if data is not None)
                cancelled_count = sum(1 for op, data in results if data is None and op.state.value == "pending")
                failed_count = sum(1 for op, data in results if op.state.value == "failed")

                if completed_count > 0:
                    click.echo(f"   Downloaded {completed_count} completed chunk(s)")
                if cancelled_count > 0:
                    click.echo(f"   Cancelled {cancelled_count} in-progress chunk(s)")
                if failed_count > 0:
                    click.echo(f"   {failed_count} chunk(s) had failed")
                click.echo("   Note: Cancelled episodes will restart from scratch on next run")
                click.echo("")
            else:
                click.echo("   These will be resumed when the episode is transcribed again.")
                click.echo("   (Use --cancel-pending to discard and start fresh)")
                click.echo("")

    # Mode 1: Standalone file transcription
    if audio_path:
        if episode_id:
            click.echo("⚠️  --episode-id is ignored when audio_path is provided", err=True)

        # Determine output path
        audio_path_obj = Path(audio_path)
        output = str(config.path_manager.raw_transcript_file(f"{audio_path_obj.stem}_transcript.json"))

        try:
            # Preprocess audio if needed
            transcription_audio_path = audio_path
            preprocessed_audio_path = None

            if downsample:
                click.echo("🔧 Downsampling audio for optimal transcription...")
                preprocessed_audio_path = preprocessor.preprocess_audio(audio_path)
                if preprocessed_audio_path and preprocessed_audio_path != audio_path:
                    transcription_audio_path = preprocessed_audio_path

            # Transcribe
            click.echo(f"📝 Transcribing audio file: {Path(audio_path).name}")

            # Prepare cleaning config if enabled (legacy cleaning during transcription)
            cleaning_config = None
            if config.enable_transcript_cleaning:
                cleaning_config = {
                    "provider": config.cleaning_provider,
                    "model": config.cleaning_model,
                    "thinking_level": config.gemini_thinking_level,  # Use global Gemini thinking level
                    "chunk_size": config.cleaning_chunk_size,
                    "overlap_pct": config.cleaning_overlap_pct,
                    "extract_entities": config.cleaning_extract_entities,
                    "base_url": config.ollama_base_url,
                    "api_key": config.openai_api_key,
                    "gemini_api_key": config.gemini_api_key,
                    "anthropic_api_key": config.anthropic_api_key,
                }

            # Spec #35 — shared converter; the inline locale_map drifted from
            # task_handlers' 25-language mapping.
            from .core.task_handlers import convert_language_for_transcriber

            transcribe_language = convert_language_for_transcriber(language, config.transcription_provider)

            transcript_data = transcriber.transcribe_audio(
                transcription_audio_path,
                options=TranscribeOptions(language=transcribe_language),
            )

            # Cleanup temporary files
            if preprocessed_audio_path and preprocessed_audio_path != audio_path:
                preprocessor.cleanup_preprocessed_file(preprocessed_audio_path)

            if transcript_data:
                # Spec #35 — persist via FileStorage so STORAGE_BACKEND=s3 routes
                # the transcript to S3. ``output`` may live outside the storage
                # root for standalone CLI runs (--output flag); fall back to a
                # direct write in that case to keep the legacy command shape.
                from .core.task_handlers import _transcript_to_json

                output_path_obj = Path(output)
                try:
                    rel_key = ctx.obj.path_manager.to_relative(output_path_obj)
                    ctx.obj.config.file_storage.write_text(rel_key, _transcript_to_json(transcript_data))
                except ValueError:
                    output_path_obj.parent.mkdir(parents=True, exist_ok=True)
                    output_path_obj.write_text(_transcript_to_json(transcript_data), encoding="utf-8")
                click.echo("✅ Transcription complete!")
                click.echo(f"📄 Transcript saved to: {output}")
            elif getattr(ctx.obj, "using_webhook_mode", False):
                # In webhook mode, None means "submitted, waiting for callback"
                click.echo("📤 Transcription submitted - waiting for webhook callback")
                click.echo(f"   Transcript will be saved to: {output}")
            else:
                click.echo("❌ Transcription failed", err=True)
                ctx.exit(1)

        except Exception as e:
            click.echo(f"❌ Error during transcription: {e}", err=True)
            # Cleanup on error
            if (
                "preprocessed_audio_path" in locals()
                and preprocessed_audio_path
                and preprocessed_audio_path != audio_path
            ):
                preprocessor.cleanup_preprocessed_file(preprocessed_audio_path)
            ctx.exit(1)
        return

    # Helper to cleanup webhook server on any exit path
    def cleanup_webhook_server():
        if hasattr(ctx.obj, "webhook_server_context") and ctx.obj.webhook_server_context:
            ctx.obj.webhook_server_context.__exit__(None, None, None)
            # Only show "stopped" message if we actually started a server (not if we detected an existing one)
            if getattr(ctx.obj, "started_webhook_server", False):
                click.echo("🌐 Webhook server stopped")

    # Mode 2: Batch transcription of downloaded episodes
    # Use shared services from context
    podcast_service = ctx.obj.podcast_service
    feed_manager = ctx.obj.feed_manager

    # Validate episode_id requires podcast_id
    if episode_id and not podcast_id:
        click.echo("❌ --episode-id requires --podcast-id", err=True)
        cleanup_webhook_server()
        ctx.exit(1)

    click.echo("🔍 Looking for episodes to transcribe...")

    # Get episodes that need transcription (sorted by pub_date, newest first)
    episodes_to_transcribe = feed_manager.get_downloaded_episodes(str(config.storage_path))

    if not episodes_to_transcribe:
        click.echo("✓ No episodes found that need transcription")
        cleanup_webhook_server()
        return

    # Filter by podcast_id if specified
    if podcast_id:
        podcast = podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            cleanup_webhook_server()
            ctx.exit(1)

        episodes_to_transcribe = [(p, ep) for p, ep in episodes_to_transcribe if str(p.rss_url) == str(podcast.rss_url)]

        if not episodes_to_transcribe:
            click.echo(f"✓ No episodes need transcription for podcast: {podcast.title}")
            cleanup_webhook_server()
            return

        # Filter by episode_id if specified
        if episode_id:
            target_episode = podcast_service.get_episode(podcast_id, episode_id)
            if not target_episode:
                click.echo(f"❌ Episode not found: {episode_id}", err=True)
                cleanup_webhook_server()
                ctx.exit(1)

            # Filter to only the specific episode
            episodes_to_transcribe = [
                (p, ep) for p, ep in episodes_to_transcribe if ep.external_id == target_episode.external_id
            ]

            if not episodes_to_transcribe:
                click.echo(f"✓ Episode already transcribed: {target_episode.title}")
                cleanup_webhook_server()
                return

    # Apply max_episodes limit (simple slice on sorted list)
    if max_episodes:
        episodes_to_transcribe = episodes_to_transcribe[:max_episodes]

    # Count total episodes
    total_count = len(episodes_to_transcribe)
    click.echo(f"📝 Found {total_count} episode(s) to transcribe")

    if dry_run:
        current_podcast = None
        for podcast, episode in episodes_to_transcribe:
            # Show podcast header when switching podcasts
            if current_podcast != podcast.title:
                click.echo(f"\n📻 {podcast.title}")
                current_podcast = podcast.title
            duration_str = f" [{format_duration(episode.duration)}]" if episode.duration else ""
            click.echo(
                f"  • {episode.title}{duration_str} ({episode.pub_date.strftime('%Y-%m-%d') if episode.pub_date else 'no date'})"
            )
        click.echo("\n(Run without --dry-run to actually transcribe)")
        cleanup_webhook_server()
        return

    # Transcribe episodes
    transcribed_count = 0
    total_audio_seconds = 0  # Track total audio duration for speed calculation
    # episode_id -> submission time, epoch seconds (webhook mode)
    submitted_for_webhook: dict = {}
    start_time = time.time()

    # Progress bar wrapper (episodes already flat and sorted)
    with click.progressbar(
        episodes_to_transcribe,
        label="Transcribing",
        show_pos=True,  # Show "X/Y" counter
        show_eta=True,  # Show estimated time
        file=sys.stderr,  # Use stderr (consistent with logging)
        item_show_func=lambda x: None,  # Disable default item display
    ) as bar:
        current_podcast = None
        for podcast, episode in bar:
            # Show podcast header when switching podcasts
            if current_podcast != podcast.title:
                click.echo(f"\n📻 {podcast.title}")
                click.echo("─" * 50)
                current_podcast = podcast.title

            duration_str = f" [{format_duration(episode.duration)}]" if episode.duration else ""
            click.echo(f"\n🎧 {episode.title}{duration_str}")

            try:
                # Only use downsampled audio - fail if not available
                if not episode.downsampled_audio_path:
                    click.echo("❌ No downsampled audio available for this episode")
                    click.echo("   Run 'thestill download' again to generate downsampled audio")
                    continue

                audio_file = config.path_manager.downsampled_audio_file(episode.downsampled_audio_path)

                # Verify downsampled audio exists before transcription
                try:
                    config.path_manager.require_file_exists(audio_file, "Downsampled audio file not found")
                except FileNotFoundError:
                    click.echo(f"❌ Downsampled audio file not found: {episode.downsampled_audio_path}")
                    continue

                # Use downsampled audio directly (no further preprocessing needed)
                transcription_audio_path = str(audio_file)

                # Determine output path using podcast subdirectory structure
                # Downsampled audio path is in format: pod-slug/episode-slug_hash.wav
                # Extract podcast slug from the path
                path_parts = Path(episode.downsampled_audio_path).parts
                if len(path_parts) >= 2:
                    # Has subdirectory structure: pod-slug/filename.wav
                    podcast_subdir = path_parts[0]
                else:
                    # Fallback for legacy flat structure
                    podcast_subdir = podcast.slug

                # Create podcast subdirectory for raw transcripts
                transcript_dir = config.path_manager.raw_transcripts_dir() / podcast_subdir
                transcript_dir.mkdir(parents=True, exist_ok=True)

                # Filename format: episode-slug_hash_transcript.json
                transcript_filename = f"{audio_file.stem}_transcript.json"
                output = str(transcript_dir / transcript_filename)

                # Database stores relative path: pod-slug/episode-slug_hash_transcript.json
                output_db_path = f"{podcast_subdir}/{transcript_filename}"

                # Transcribe
                click.echo("📝 Transcribing...")

                # Prepare cleaning config if enabled (legacy cleaning during transcription)
                cleaning_config = None
                if config.enable_transcript_cleaning:
                    cleaning_config = {
                        "provider": config.cleaning_provider,
                        "model": config.cleaning_model,
                        "thinking_level": config.gemini_thinking_level,  # Use global Gemini thinking level
                        "chunk_size": config.cleaning_chunk_size,
                        "overlap_pct": config.cleaning_overlap_pct,
                        "extract_entities": config.cleaning_extract_entities,
                        "base_url": config.ollama_base_url,
                        "api_key": config.openai_api_key,
                        "gemini_api_key": config.gemini_api_key,
                        "anthropic_api_key": config.anthropic_api_key,
                    }

                from .core.task_handlers import _transcript_to_json, convert_language_for_transcriber

                episode_language = convert_language_for_transcriber(podcast.language, config.transcription_provider)

                # Taken before submitting: an ElevenLabs callback can write the
                # transcript while transcribe_audio is still returning. One second
                # of slack absorbs filesystem mtime granularity.
                submitted_at = time.time() - 1.0
                # Pass episode context for Google Cloud operation persistence
                # This allows resuming transcriptions if the app is restarted
                transcript_data = transcriber.transcribe_audio(
                    transcription_audio_path,
                    options=TranscribeOptions(
                        language=episode_language,
                        episode_id=episode.id,
                        podcast_slug=podcast.slug,
                        episode_slug=episode.slug,
                    ),
                )

                if transcript_data:
                    # Spec #35 — persist via FileStorage.
                    ctx.obj.config.file_storage.write_text(
                        ctx.obj.path_manager.to_relative(Path(output)),
                        _transcript_to_json(transcript_data),
                    )
                    feed_manager.mark_episode_processed(
                        str(podcast.rss_url),
                        episode.external_id,
                        raw_transcript_path=output_db_path,
                        clean_transcript_path="",  # Clear - needs re-cleaning
                        summary_path="",  # Clear - needs re-summarizing
                    )
                    transcribed_count += 1

                    # Track audio duration for speed calculation
                    if episode.duration:
                        total_audio_seconds += episode.duration

                    click.echo("✅ Transcription complete!")

                    # Auto-cleanup: delete downsampled audio file after successful transcription
                    if config.delete_audio_after_processing and episode.downsampled_audio_path:
                        if preprocessor.delete_downsampled_audio(
                            episode.downsampled_audio_path,
                            str(config.path_manager.downsampled_audio_dir()),
                        ):
                            # Clear the path in database since file no longer exists
                            feed_manager.clear_episode_downsampled_audio_path(str(podcast.rss_url), episode.external_id)
                            click.echo("🗑️  Cleaned up downsampled audio file")
                elif getattr(ctx.obj, "using_webhook_mode", False):
                    # In webhook mode, None means "submitted, waiting for callback"
                    # The webhook handler will save the transcript and update the database
                    click.echo("📤 Transcription submitted - waiting for webhook callback")
                    submitted_for_webhook[episode.id] = submitted_at
                    transcribed_count += 1  # Count as submitted (will complete async)
                else:
                    click.echo("❌ Transcription failed")

            except Exception as e:
                click.echo(f"❌ Error during transcription: {e}")
                import traceback

                traceback.print_exc()
                continue

    total_time = time.time() - start_time

    # Show completion message based on mode
    if getattr(ctx.obj, "using_webhook_mode", False):
        click.echo("\n📤 Transcription submissions complete!")
        click.echo(f"✓ {transcribed_count} episode(s) submitted in {format_duration(total_time)} ({total_time:.0f}s)")
        click.echo("")

        # Wait for every callback, whichever process receives it.
        if submitted_for_webhook:
            click.echo(f"   Waiting for {len(submitted_for_webhook)} webhook callback(s)...")
            click.echo("   (Press Ctrl+C to exit early)")
            click.echo("")
            try:
                delivered, failed = _wait_for_webhook_transcripts(
                    pending_ops_repository=ctx.obj.pending_ops_repository,
                    submitted=submitted_for_webhook,
                    transcript_written=functools.partial(
                        _raw_transcript_written_since, ctx.obj.repository, ctx.obj.path_manager
                    ),
                )
                click.echo("🎉 All webhook callbacks received!")
                click.echo(f"✓ {len(delivered)} transcript(s) delivered via webhook")
                if failed:
                    click.echo(f"⚠️  {len(failed)} callback(s) arrived without a transcript", err=True)
            except KeyboardInterrupt:
                click.echo("\n")
                if getattr(ctx.obj, "started_webhook_server", False):
                    click.echo("⚠️  Exiting with callbacks still pending")
                    click.echo("   Run 'thestill server' to continue receiving callbacks")
                else:
                    click.echo("⚠️  Exiting; the running thestill server will receive the pending callbacks")
        else:
            click.echo("   No pending callbacks to wait for.")
    else:
        click.echo("\n🎉 Transcription complete!")
        click.echo(f"✓ {transcribed_count} episode(s) transcribed in {format_duration(total_time)} ({total_time:.0f}s)")

        # Show speed statistics if we have audio duration data
        if total_audio_seconds > 0:
            click.echo(
                f"  Audio duration: {format_duration(total_audio_seconds)} | Speed: {format_speed_stats(total_time, total_audio_seconds)}"
            )

    # Cleanup background webhook server if started
    cleanup_webhook_server()


@main.command()
@click.argument("transcript_path", type=click.Path(exists=True), required=False)
@click.option("--output", "-o", help="Output path (defaults to data/summaries/<filename>_summary.md)")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be summarized")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to summarize (default: all)")
@click.option("--force", "-f", is_flag=True, help="Re-summarize even if summary exists")
@click.pass_context
@require_config
@log_command
def summarize(ctx, transcript_path, output, dry_run, max_episodes, force):
    """Summarize cleaned transcripts with comprehensive analysis.

    If TRANSCRIPT_PATH is provided, summarizes that specific file.
    Otherwise, finds the next cleaned transcript(s) without a summary.

    Produces executive summary, notable quotes, content angles, social snippets,
    resource check, and critical analysis.
    """
    config = ctx.obj.config
    path_manager = ctx.obj.path_manager
    feed_manager = ctx.obj.feed_manager

    # Create LLM provider
    try:
        llm_provider = create_llm_provider_from_config(config)
    except Exception as e:
        click.echo(f"Failed to initialize LLM provider: {e}", err=True)
        ctx.exit(1)

    summarizer = TranscriptSummarizer(llm_provider, console=ctx.obj.console)
    from .core.summary_artifacts import write_summary_manifest
    from .core.summary_citations import resolve_and_persist_summary_citations
    from .core.summary_profiles import GENERAL, resolve_summary_profile

    # If transcript_path provided, summarize that specific file
    if transcript_path:
        transcript_path_obj = Path(transcript_path).resolve()
        with open(transcript_path_obj, "r", encoding="utf-8") as f:
            transcript_text = f.read()

        # Try to look up episode metadata from the database
        metadata = None
        podcast_slug = None
        matched_episode = None
        profile = GENERAL  # spec #98 — files outside the managed tree have no podcast
        clean_transcripts_dir = path_manager.clean_transcripts_dir().resolve()
        try:
            relative_path = transcript_path_obj.relative_to(clean_transcripts_dir)
            # If file is in a podcast subfolder, we can look up metadata
            if len(relative_path.parts) > 1:
                podcast_slug = relative_path.parts[0]
                # Extract episode slug from filename (format: episode-slug_hash_cleaned.md)
                filename_stem = transcript_path_obj.stem
                if filename_stem.endswith("_cleaned"):
                    filename_stem = filename_stem[: -len("_cleaned")]
                # filename_stem is now: episode-slug_hash
                # Extract episode slug (everything before the last underscore)
                parts = filename_stem.rsplit("_", 1)
                episode_slug = parts[0] if len(parts) > 0 else filename_stem

                # Look up podcast and episode from database
                podcasts = feed_manager.list_podcasts()
                for podcast in podcasts:
                    if podcast.slug == podcast_slug:
                        for episode in podcast.episodes:
                            if episode.slug == episode_slug:
                                matched_episode = episode
                                metadata = EpisodeMetadata(
                                    title=episode.title,
                                    pub_date=episode.pub_date,
                                    duration_seconds=episode.duration,
                                    podcast_title=podcast.title,
                                    language=podcast.language,
                                    episode_id=episode.id,
                                )
                                profile = resolve_summary_profile(podcast).profile
                                break
                        break
        except ValueError:
            # Path is not under clean_transcripts_dir
            pass

        if output:
            output_path = Path(output)
        else:
            # Build output path with podcast subdirectory if available
            if podcast_slug:
                summary_filename = f"{transcript_path_obj.stem}_summary.md"
                output_path = path_manager.summaries_dir() / podcast_slug / summary_filename
            else:
                output_path = path_manager.summary_file(f"{transcript_path_obj.stem}_summary.md")

        click.echo(f"Summarizing transcript with {llm_provider.get_model_name()}...")
        try:
            summary_text = summarizer.summarize(transcript_text, metadata=metadata, profile=profile)
            if matched_episode is not None:
                persisted_summary = resolve_and_persist_summary_citations(
                    summary_markdown=summary_text,
                    episode=matched_episode,
                    summary_path=output_path,
                    path_manager=path_manager,
                    file_storage=ctx.obj.config.file_storage,
                    edits=ctx.obj.transcript_edit_repository,
                )
            else:
                # Spec #35 — persist via FileStorage so STORAGE_BACKEND=s3
                # routes the artefact to the right destination. Explicit
                # transcript files outside the managed clean-transcripts tree
                # have no episode row, so spec #54 citation resolution cannot
                # load an annotated sidecar for them.
                ctx.obj.config.file_storage.write_text(path_manager.to_relative(output_path), summary_text)
                persisted_summary = None
            write_summary_manifest(
                ctx.obj.config.file_storage,
                summary_key=path_manager.to_relative(output_path),
                summary_content=persisted_summary.markdown if persisted_summary else summary_text,
                canonical_language=metadata.language if metadata else "en",
                profile=profile,
            )
            click.echo("Summarization complete!")
            click.echo(f"Output saved to: {output_path}")
        except Exception as e:
            click.echo(f"Error during summarization: {e}", err=True)
            ctx.exit(1)
        return

    # Find cleaned transcripts to summarize
    click.echo("🔍 Looking for cleaned transcripts to summarize...")

    podcasts = feed_manager.list_podcasts()
    transcripts_to_summarize = []

    for podcast in podcasts:
        for episode in podcast.episodes:
            if episode.clean_transcript_path:
                clean_path = path_manager.clean_transcript_file(episode.clean_transcript_path)
                if not clean_path.exists():
                    continue

                # Check if already summarized (unless force)
                if not force and episode.summary_path:
                    summary_path = path_manager.summary_file(episode.summary_path)
                    if summary_path.exists():
                        continue

                transcripts_to_summarize.append((podcast, episode, clean_path))

    if not transcripts_to_summarize:
        click.echo("✓ No cleaned transcripts found to summarize")
        return

    # Apply max_episodes limit if specified, otherwise process all
    if max_episodes:
        transcripts_to_process = transcripts_to_summarize[:max_episodes]
    else:
        transcripts_to_process = transcripts_to_summarize

    total_transcripts = len(transcripts_to_process)
    click.echo(f"📄 Found {len(transcripts_to_summarize)} transcripts. Processing {total_transcripts} episodes")

    if dry_run:
        for podcast, episode, _ in transcripts_to_process:
            click.echo(f"  • {podcast.title}: {episode.title}")
        click.echo("\n(Run without --dry-run to process)")
        return

    total_processed = 0
    start_time = time.time()

    for podcast, episode, clean_path in transcripts_to_process:
        click.echo(f"\n📻 {podcast.title}")
        click.echo(f"🎧 {episode.title}")
        click.echo("─" * 50)

        try:
            with open(clean_path, "r", encoding="utf-8") as f:
                transcript_text = f.read()

            # Generate output path with podcast subdirectory
            # Use episode slug and hash from clean transcript name
            base_name = clean_path.stem
            if base_name.endswith("_cleaned"):
                base_name = base_name[: -len("_cleaned")]

            # Extract episode_slug_hash from base_name (format: podcast-slug_episode-slug_hash)
            # We want just episode-slug_hash for the filename
            parts = base_name.split("_")
            if len(parts) >= 3:
                # Last part is hash, everything between first and last is episode slug
                episode_slug_hash = "_".join(parts[1:])  # episode-slug_hash
            else:
                episode_slug_hash = base_name

            # Create podcast subdirectory
            podcast_subdir = path_manager.summaries_dir() / podcast.slug
            podcast_subdir.mkdir(parents=True, exist_ok=True)

            summary_filename = f"{episode_slug_hash}_summary.md"
            output_path = podcast_subdir / summary_filename

            # Database stores relative path: {podcast_slug}/{filename}
            summary_db_path = f"{podcast.slug}/{summary_filename}"

            # Create metadata for accurate summary
            metadata = EpisodeMetadata(
                title=episode.title,
                pub_date=episode.pub_date,
                duration_seconds=episode.duration,
                podcast_title=podcast.title,
                language=podcast.language,
                episode_id=episode.id,
            )
            profile = resolve_summary_profile(podcast).profile

            click.echo(f"Summarizing with {llm_provider.get_model_name()}...")
            summary_text = summarizer.summarize(transcript_text, metadata=metadata, profile=profile)
            persisted_summary = resolve_and_persist_summary_citations(
                summary_markdown=summary_text,
                episode=episode,
                summary_path=output_path,
                path_manager=path_manager,
                file_storage=ctx.obj.config.file_storage,
                edits=ctx.obj.transcript_edit_repository,
            )
            write_summary_manifest(
                ctx.obj.config.file_storage,
                summary_key=path_manager.to_relative(output_path),
                summary_content=persisted_summary.markdown,
                canonical_language=podcast.language,
                profile=profile,
            )

            # Update feed manager
            feed_manager.mark_episode_processed(
                str(podcast.rss_url),
                episode.external_id,
                summary_path=summary_db_path,
            )

            click.echo(f"✓ Saved: {output_path}")
            total_processed += 1

        except Exception as e:
            click.echo(f"❌ Error summarizing: {e}", err=True)
            import traceback

            traceback.print_exc()

    total_time = time.time() - start_time
    click.echo("\n🎉 Summarization complete!")
    click.echo(f"✓ {total_processed} episode(s) summarized in {total_time:.1f} seconds")


@main.command("resolve-summary-citations")
@click.option("--podcast", "podcast_slug", help="Limit to one podcast slug.")
@click.option("--episode", "episode_slug", help="Limit to one episode slug.")
@click.option("--limit", type=int, default=None, help="Maximum number of candidate episodes to process.")
@click.option("--only-missing", is_flag=True, help="Skip episodes that already have a citations sidecar.")
@click.option("--write", "write_changes", is_flag=True, help="Persist rewritten summaries and citation sidecars.")
@click.option("--force", is_flag=True, help="Re-resolve even when an existing sidecar matches the summary hash.")
@click.pass_context
@require_config
@log_command
def resolve_summary_citations(ctx, podcast_slug, episode_slug, limit, only_missing, write_changes, force):
    """Backfill summary citation sidecars without calling an LLM."""
    path_manager = ctx.obj.path_manager
    feed_manager = ctx.obj.feed_manager
    file_storage = ctx.obj.config.file_storage

    from .core.summary_citations import backfill_summary_citations_for_episode, summary_citations_key

    candidates = []
    for podcast in feed_manager.list_podcasts():
        if podcast_slug and podcast.slug != podcast_slug:
            continue
        for episode in podcast.episodes:
            if episode_slug and episode.slug != episode_slug:
                continue
            if not episode.summary_path or not episode.clean_transcript_json_path:
                continue
            if only_missing:
                summary_key = path_manager.to_relative(path_manager.summary_file(episode.summary_path))
                if file_storage.exists(summary_citations_key(summary_key)):
                    continue
            candidates.append((podcast, episode))
            if limit is not None and len(candidates) >= limit:
                break
        if limit is not None and len(candidates) >= limit:
            break

    if not candidates:
        click.echo("No summary citation candidates found.")
        return

    mode = "write" if write_changes else "dry-run"
    click.echo(f"Resolving summary citations for {len(candidates)} episode(s) ({mode})...")

    processed = 0
    written = 0
    changed = 0
    skipped = 0
    resolved_total = 0
    unresolved_total = 0

    for podcast, episode in candidates:
        result = backfill_summary_citations_for_episode(
            episode=episode,
            path_manager=path_manager,
            file_storage=file_storage,
            write=write_changes,
            force=force,
            edits=ctx.obj.transcript_edit_repository,
        )
        processed += 1
        if result.skipped:
            skipped += 1
        if result.changed:
            changed += 1
        if result.written:
            written += 1
        resolved_total += result.resolved_count
        unresolved_total += result.unresolved_count

        status = "skipped" if result.skipped else "changed" if result.changed else "current"
        if result.written:
            status = "written"
        click.echo(
            f"  {podcast.slug}/{episode.slug}: {status} "
            f"({result.resolved_count} resolved, {result.unresolved_count} unresolved; {result.reason})"
        )

    click.echo(
        "✓ summary citation backfill: "
        f"{processed} processed, {changed} changed, {written} written, {skipped} skipped, "
        f"{resolved_total} resolved citation(s), {unresolved_total} unresolved"
    )


def _resolve_target_seconds_or_warn(config, target_duration: Optional[str], *, prefix: str) -> Optional[int]:
    """Parse ``target_duration`` against the config default. ``None`` on parse error."""
    if target_duration is None:
        return config.narration_default_duration_seconds
    try:
        return parse_target_duration(target_duration)
    except ValueError as exc:
        click.echo(f"{prefix} {exc}", err=True)
        return None


def _build_narration_runner(ctx, *, llm_provider):
    """Construct a ``NarrationRunner`` from the CLI context."""
    from .services.narration import NarrationGenerator, NarrationRunner
    from .services.narration_prompts import load_anchor_prompt

    config = ctx.obj.config
    generator = NarrationGenerator(
        path_manager=ctx.obj.path_manager,
        file_storage=config.file_storage,
        llm_provider=llm_provider,
        anchor_prompt=load_anchor_prompt(config.narration_anchor_prompt),
        material_max_words=config.narration_material_max_words,
        stated_target_ratio=config.narration_stated_target_ratio,
        transcript_edits=ctx.obj.transcript_edit_repository,
    )
    # No spec #104 guard: the operator's own ``thestill narrate`` stays
    # outside the runtime narration switch, as it always ignored
    # NARRATION_ENABLED. The web route and the scheduler are gated.
    return NarrationRunner(
        generator=generator,
        briefing_repository=ctx.obj.briefing_repository,
        inbox_repository=ctx.obj.inbox_repository,
        podcast_repository=ctx.obj.repository,
    )


def _print_run_summary(run, *, include_target: bool) -> None:
    """Render the per-run stats block for ``thestill narrate``."""
    stats = run.content.stats
    click.echo(f"   Mode: {run.content.mode}")
    if include_target:
        click.echo(f"   Briefing: {run.briefing_id}")
        click.echo(f"   Target: {format_duration(stats.target_duration_seconds)}")
    click.echo(f"   Actual: {format_duration(int(stats.actual_duration_seconds))}")
    if include_target:
        click.echo(f"   Episodes: {stats.episodes_covered} covered, {stats.episodes_in_tail} in tail")
        click.echo(f"   Quotes: {stats.quote_count}")
    if stats.fallback_reason:
        click.echo(f"   Fallback reason: {stats.fallback_reason}")
    if run.json_path:
        click.echo(f"   JSON: {run.json_path}")
    if run.markdown_path:
        click.echo(f"   Markdown: {run.markdown_path}")


@main.command()
@click.option(
    "--briefing",
    "briefing_id",
    required=True,
    help="Briefing id to narrate (see the inbox briefing card or GET /api/briefings).",
)
@click.option(
    "--target-duration",
    default=None,
    help="Target spoken duration (preset short/medium/long, or 5m / 120s / 0:05:00).",
)
@click.option(
    "--slug",
    default="morning",
    help="Output filename slug (data/narrations/<briefing_id>-<slug>.{json,md}).",
)
@click.option(
    "--dry-run",
    "-d",
    is_flag=True,
    help="Run quote selection + theme clustering only; skip the script-generation LLM call.",
)
@click.pass_context
@require_config
@log_command
def narrate(ctx, briefing_id, target_duration, slug, dry_run):
    """Generate a narration for a briefing.

    Resolves the briefing's inbox-window episodes, runs theme clustering
    + anchor-prose script generation (spec #33), and writes:

      data/narrations/<briefing_id>-<slug>.json   (TTS-ready script)
      data/narrations/<briefing_id>-<slug>.md     (read-through markdown)

    On validation failure the narration falls back to the link-index
    script with a "narration unavailable" banner; the JSON script still
    serialises with ``mode: "fallback"`` for diagnostics.
    """
    from .services.narration import NarrationRunnerError

    config = ctx.obj.config
    target_seconds = _resolve_target_seconds_or_warn(config, target_duration, prefix="❌")
    if target_seconds is None:
        ctx.exit(2)

    llm_provider = None
    if not dry_run:
        try:
            llm_provider = create_llm_provider_from_config(config)
        except Exception as exc:  # noqa: BLE001 — surface to user, not a stack trace
            click.echo(f"❌ Could not initialise LLM provider: {exc}", err=True)
            ctx.exit(2)
        click.echo(f"✓ Using {config.llm_provider.upper()} provider with model: " f"{llm_provider.get_model_name()}")
    else:
        click.echo("🔍 Dry run — quote selection + theme clustering only.")

    try:
        runner = _build_narration_runner(ctx, llm_provider=llm_provider)
    except ValueError as exc:  # bad NARRATION_ANCHOR_PROMPT (spec #77 §7)
        click.echo(f"❌ {exc}", err=True)
        ctx.exit(2)
    click.echo(f"✓ Anchor voice: {config.narration_anchor_prompt}")
    try:
        run = runner.run(
            briefing_id=briefing_id,
            target_duration_seconds=target_seconds,
            slug=slug,
        )
    except NarrationRunnerError as exc:
        click.echo(f"❌ {exc}", err=True)
        ctx.exit(2)

    click.echo("")
    click.echo(f"🎙  Narration ready ({run.content.mode})")
    _print_run_summary(run, include_target=True)
    # Fallback exits non-zero so the caller knows the LLM stage didn't
    # produce its intended output, even though the link-index artefact
    # was still written.
    ctx.exit(0 if run.content.mode == "narrated" else 1)


# ---------------------------------------------------------------------------
# Spec #53 — append-only eval runs (`thestill eval ...`) + deprecated wrappers
# ---------------------------------------------------------------------------


def _resolve_judge_or_exit(ctx, judge_provider, judge_model, judge_temperature):
    """Resolve the judge (CLI flag -> EVAL_JUDGE_* -> pipeline fallback)."""
    try:
        judge = resolve_judge(
            ctx.obj.config,
            cli_provider=judge_provider,
            cli_model=judge_model,
            cli_temperature=judge_temperature,
        )
    except Exception as e:
        click.echo(f"❌ Failed to initialize judge LLM provider: {e}", err=True)
        ctx.exit(1)
    if not judge.info.pinned:
        click.echo(
            "⚠️  Judge is not pinned (no --judge-* flag and no EVAL_JUDGE_* config); "
            "falling back to the pipeline LLM. Scores from unpinned runs are not "
            "comparable across pipeline model changes.",
            err=True,
        )
    return judge


def _resolve_podcast_rss_or_exit(ctx, podcast_id, episode_id):
    """Resolve --podcast-id/--episode-id to (rss_url, external_id) or exit."""
    podcast_rss_url = None
    episode_external_id = None
    if episode_id and not podcast_id:
        click.echo("❌ --episode-id requires --podcast-id", err=True)
        ctx.exit(1)
    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        podcast_rss_url = str(podcast.rss_url)
    if episode_id:
        target_episode = ctx.obj.podcast_service.get_episode(podcast_id, episode_id)
        if not target_episode:
            click.echo(f"❌ Episode not found: {episode_id}", err=True)
            ctx.exit(1)
        episode_external_id = target_episode.external_id
    return podcast_rss_url, episode_external_id


def _format_scores(scores, scores_std=None):
    if not scores:
        return "-"
    parts = []
    for name, value in scores.items():
        text = f"{name}={value:.1f}"
        if scores_std and scores_std.get(name):
            text += f"±{scores_std[name]:.1f}"
        parts.append(text)
    return " ".join(parts)


def _echo_manifest_header(manifest):
    pinned = "pinned" if manifest.judge.pinned else "UNPINNED (pipeline fallback)"
    click.echo(f"Run:     {manifest.run_id}")
    click.echo(f"Created: {manifest.created_at}  (commit {manifest.git_commit or '?'})")
    click.echo(
        f"Rubric:  {manifest.rubric.name} v{manifest.rubric.version}  prompt {manifest.rubric.prompt_sha256[:12]}"
    )
    click.echo(
        f"Judge:   {manifest.judge.provider}/{manifest.judge.model} "
        f"temp={manifest.judge.temperature} samples={manifest.judge.samples} [{pinned}]"
    )
    if manifest.note:
        click.echo(f"Note:    {manifest.note}")
    click.echo(f"Items:   {manifest.counts.get('ok', 0)} ok, {manifest.counts.get('failed', 0)} failed")


@main.group("eval")
def eval_group():
    """Append-only LLM-as-judge evaluation runs (spec #53)."""


def _echo_linking_gate(run_dir):
    """The cutover decision (spec #81) is made on the corpus-level counts,
    not on the per-episode 0-10 scores shown above."""
    from .evals.entity_linking import TOTALS_FILENAME

    totals = json.loads((run_dir / TOTALS_FILENAME).read_text(encoding="utf-8"))
    click.echo(f"\n🔗 Linking gate over {totals['counts']['names']} names:")
    for name, value in totals["metrics"].items():
        click.echo(f"  {name:<20} {'n/a' if value is None else f'{value:.1%}'}")
    for name, ok in totals["criteria"].items():
        click.echo(f"  {'✓' if ok else '✗'} {name}")
    click.echo(f"  → {'PASS' if totals['passed'] else 'FAIL'}")


def _eval_runner_for(ctx, rubric):
    """Most rubrics judge artifact files. ``entity-linking`` (spec #81) judges
    the live linker against what is stored, so it needs the entity repository
    and a linker that remembers nothing and leaves no trace."""
    if rubric.name != ENTITY_LINKING:
        from .core.resource_seeds import ResourceSource
        from .evals.resource_list_checks import ResourceListProbe

        # Spec #92: measured whatever ENTITY_RESOURCE_SEEDS_ENABLED says —
        # the baseline is wanted before the feature is turned on.
        config = ctx.obj.config
        supplementary = {}
        if rubric.name == "summary" and getattr(config, "file_storage", None) is not None:
            source = ResourceSource(
                path_manager=ctx.obj.path_manager,
                file_storage=config.file_storage,
                window_s=config.resource_grounding_window_s,
            )
            supplementary = {"summary": {"resource_list": ResourceListProbe(source, ctx.obj.entity_repository)}}
        return EvalRunner(config, ctx.obj.path_manager, ctx.obj.feed_manager, supplementary=supplementary)
    from .core.entity_linking.factory import build_linker
    from .core.resource_seeds import make_resource_source
    from .core.task_handlers import build_link_context
    from .evals.entity_linking import LinkingEvalRunner, no_memory

    config = ctx.obj.config.model_copy(update={"entity_linker": "live"})
    # Spec #92: with ENTITY_RESOURCE_SEEDS_ENABLED on, the eval's linker sees
    # the same Resource List hints as production; off, the same as before.
    resources = make_resource_source(ctx.obj.config, ctx.obj.path_manager)
    return LinkingEvalRunner(
        ctx.obj.config,
        ctx.obj.path_manager,
        ctx.obj.feed_manager,
        entity_repository=ctx.obj.entity_repository,
        linker=build_linker(config, no_memory()),
        context_builder=lambda repo, podcast, episode: build_link_context(repo, podcast, episode, resources=resources),
    )


@eval_group.command("run")
@click.option(
    "--rubric",
    "rubric_name",
    required=True,
    type=click.Choice(sorted(RUBRICS)),
    help="Which rubric to run",
)
@click.option("--podcast-id", help="Limit to one podcast (index, URL, or UUID)")
@click.option("--episode-id", help="Limit to one episode (requires --podcast-id)")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to judge")
@click.option(
    "--episodes-file",
    type=click.Path(exists=True),
    help="JSON file pinning an explicit episode set (e.g. the golden set)",
)
@click.option("--label", help="Human label; becomes part of the run id")
@click.option("--note", help="Free-text provenance note recorded in the manifest")
@click.option("--samples", type=int, default=1, show_default=True, help="Judgements per episode (variance visibility)")
@click.option("--judge-provider", help="Override judge provider for this run")
@click.option("--judge-model", help="Override judge model for this run")
@click.option("--judge-temperature", type=float, help="Override judge temperature for this run")
@click.option("--dry-run", "-d", is_flag=True, help="List the episodes that would be judged")
@click.pass_context
@require_config
@log_command
def eval_run(
    ctx,
    rubric_name,
    podcast_id,
    episode_id,
    max_episodes,
    episodes_file,
    label,
    note,
    samples,
    judge_provider,
    judge_model,
    judge_temperature,
    dry_run,
):
    """Judge episodes with a rubric and persist an immutable run.

    Every run records judge (provider/model/temperature), rubric version +
    prompt hash, and per-artifact content hashes, so runs stay comparable.
    Nothing is ever overwritten; re-running creates a new run directory.
    """
    rubric = get_rubric(rubric_name)
    runner = _eval_runner_for(ctx, rubric)
    podcast_rss_url, episode_external_id = _resolve_podcast_rss_or_exit(ctx, podcast_id, episode_id)

    try:
        items = runner.discover(
            rubric,
            podcast_rss_url=podcast_rss_url,
            episode_external_id=episode_external_id,
            max_episodes=max_episodes,
            episodes_file=Path(episodes_file) if episodes_file else None,
        )
    except EvalError as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)

    if not items:
        click.echo("✓ No episodes with the required artifacts found")
        return

    click.echo(f"📄 {len(items)} episode(s) selected for rubric '{rubric.name}'")
    if dry_run:
        for podcast, episode in items:
            click.echo(f"  • {podcast.title}: {episode.title}")
        click.echo("\n(Run without --dry-run to judge)")
        return

    judge = _resolve_judge_or_exit(ctx, judge_provider, judge_model, judge_temperature)
    click.echo(f"⚖️  Judge: {judge.info.provider}/{judge.info.model} (samples={samples})")

    def _echo_item(item):
        if item.status == "ok":
            checks = "" if item.checks_ok is None else ("  checks ✓" if item.checks_ok else "  checks ✗")
            click.echo(
                f"  ✓ {item.podcast_slug}/{item.episode_slug}  {_format_scores(item.scores, item.scores_std)}{checks}"
            )
        else:
            click.echo(f"  ❌ {item.podcast_slug}/{item.episode_slug}  {item.error}", err=True)

    try:
        manifest = runner.run(rubric, judge, items, label=label, note=note, samples=samples, on_item=_echo_item)
    except EvalError as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)

    click.echo(f"\n📊 Run {manifest.run_id}: {manifest.counts['ok']} ok, {manifest.counts['failed']} failed")
    click.echo(f"📁 {ctx.obj.path_manager.evaluation_run_dir(manifest.run_id)}")
    if rubric.name == ENTITY_LINKING:
        _echo_linking_gate(ctx.obj.path_manager.evaluation_run_dir(manifest.run_id))
    if manifest.counts["failed"]:
        ctx.exit(1)


@eval_group.command("list")
@click.pass_context
@require_config
@log_command
def eval_list(ctx):
    """List completed eval runs, newest first."""
    manifests = list_manifests(ctx.obj.path_manager)
    if not manifests:
        click.echo("No eval runs yet. Start one with: thestill eval run --rubric <name>")
        return
    for manifest in manifests:
        pinned = "" if manifest.judge.pinned else "  ⚠ unpinned"
        label = f"  [{manifest.label}]" if manifest.label else ""
        click.echo(
            f"{manifest.run_id}  {manifest.rubric.name} v{manifest.rubric.version}  "
            f"{manifest.judge.provider}/{manifest.judge.model}  "
            f"{manifest.counts.get('ok', 0)} ok/{manifest.counts.get('failed', 0)} failed{label}{pinned}"
        )


@eval_group.command("show")
@click.argument("run_id")
@click.pass_context
@require_config
@log_command
def eval_show(ctx, run_id):
    """Show one run: manifest header, per-item scores, aggregates."""
    try:
        manifest = load_manifest(ctx.obj.path_manager, run_id)
    except (EvalError, ValueError) as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)

    _echo_manifest_header(manifest)
    click.echo()
    for item in manifest.items:
        if item.status == "ok":
            flags = ""
            if item.checks_ok is not None:
                flags += "  checks ✓" if item.checks_ok else "  checks ✗"
            if item.transcript_truncated:
                flags += "  ⚠ truncated"
            click.echo(
                f"  ✓ {item.podcast_slug}/{item.episode_slug}  {_format_scores(item.scores, item.scores_std)}{flags}"
            )
        else:
            click.echo(f"  ❌ {item.podcast_slug}/{item.episode_slug}  {item.error}")

    summary = summarize_run(manifest)
    if summary.dimensions:
        click.echo("\nAggregates (ok items):")
        for name, stats in summary.dimensions.items():
            click.echo(
                f"  {name}: mean={stats.mean:.2f} median={stats.median:.1f} "
                f"min={stats.min:.1f} max={stats.max:.1f} n={stats.n}"
            )


_CLASSIFICATION_BANNERS = {
    "judge": "⚖️  JUDGE COMPARISON — same artifacts, different judge/prompt. Deltas measure the judges, not your pipeline.",
    "pipeline": "🔬 PIPELINE COMPARISON — same judge, different artifacts. Deltas measure your pipeline change.",
    "confounded": "⚠️  CONFOUNDED — judge/prompt AND artifacts both differ. Deltas attribute to nothing; re-run with one variable held fixed.",
    "reproducibility": "🔁 REPRODUCIBILITY CHECK — identical judge and artifacts. Deltas show judge variance only.",
}


@eval_group.command("compare")
@click.argument("run_a")
@click.argument("run_b")
@click.option("--json", "json_output", is_flag=True, help="Emit the comparison as JSON")
@click.pass_context
@require_config
@log_command
def eval_compare(ctx, run_a, run_b, json_output):
    """Compare two runs of the same rubric (B relative to A)."""
    try:
        manifest_a = load_manifest(ctx.obj.path_manager, run_a)
        manifest_b = load_manifest(ctx.obj.path_manager, run_b)
        comparison = compare_runs(manifest_a, manifest_b)
    except (EvalError, ValueError) as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)

    if json_output:
        click.echo(json.dumps(comparison.to_dict(), indent=2))
        return

    click.echo(_CLASSIFICATION_BANNERS[comparison.classification])
    click.echo(f"\nA: {comparison.run_a}\nB: {comparison.run_b}\n")

    if comparison.dimensions:
        click.echo(f"{'dimension':<22}{'mean A':>8}{'mean B':>8}{'delta':>8}  per-episode")
        for dim in comparison.dimensions:
            noise = ""
            if dim.within_noise is True:
                noise = "  (within judge noise)"
            elif dim.within_noise is False:
                noise = "  (exceeds judge noise)"
            click.echo(
                f"{dim.dimension:<22}{dim.mean_a:>8.2f}{dim.mean_b:>8.2f}{dim.delta:>+8.2f}"
                f"  ↑{dim.improved} ↓{dim.regressed} ={dim.unchanged}{noise}"
            )

    if comparison.episodes:
        click.echo("\nPer-episode deltas (B - A):")
        for episode in comparison.episodes:
            deltas = " ".join(f"{k}={v:+.1f}" for k, v in episode.deltas.items())
            mismatch = "" if episode.artifacts_match else "  (artifacts differ)"
            click.echo(f"  {episode.podcast_slug}/{episode.episode_slug}  {deltas}{mismatch}")

    if comparison.only_in_a or comparison.only_in_b or comparison.failed_excluded:
        click.echo("\nExcluded from deltas:")
        for key in comparison.only_in_a:
            click.echo(f"  only in A: {key}")
        for key in comparison.only_in_b:
            click.echo(f"  only in B: {key}")
        if comparison.failed_excluded:
            click.echo(f"  failed items: {comparison.failed_excluded}")


# ---------------------------------------------------------------------------
# Spec #89 — corpus search quality against the golden query set
# ---------------------------------------------------------------------------


def _search_eval_paths(ctx, judgments):
    from pathlib import Path

    base = Path(ctx.obj.path_manager.storage_path) / "evals"
    return base / "search", Path(judgments) if judgments else base / "search_judgments.jsonl"


@eval_group.command("search")
@click.option("--label", required=True, help="Name for this run, e.g. baseline or rerank-mmarco.")
@click.option("--k", default=10, show_default=True, type=int, help="Results kept per query.")
@click.option(
    "--golden", type=click.Path(exists=True, dir_okay=False), default=None, help="Golden set (default: bundled)."
)
@click.option("--only", default=None, help="Comma-separated query ids or kinds to run.")
@click.option("--no-judge", is_flag=True, help="Record hits only; grade later with another run or search-report.")
@click.option(
    "--judgments",
    type=click.Path(dir_okay=False),
    default=None,
    help="Judgment cache (default: data/evals/search_judgments.jsonl).",
)
@click.option("--judge-provider", default=None, help="Override the judge provider for this run.")
@click.option("--judge-model", default=None, help="Override the judge model for this run.")
@click.option("--judge-temperature", default=None, type=float, help="Override the judge temperature.")
@click.pass_context
@require_config
@log_command
def eval_search(ctx, label, k, golden, only, no_judge, judgments, judge_provider, judge_model, judge_temperature):
    """Run the golden queries through hybrid search and judge unseen results (spec #89)."""
    import json
    from pathlib import Path

    from .evals.search_quality import GOLDEN_PATH, Hit, JudgmentCache, load_golden, run_golden, score_runs
    from .search.base import SearchMode

    queries = load_golden(Path(golden) if golden else GOLDEN_PATH)
    if only:
        wanted = {w.strip() for w in only.split(",") if w.strip()}
        queries = [q for q in queries if q.id in wanted or q.kind in wanted]
    backend = ctx.obj.search_backend

    def search(text, limit):
        return [
            Hit(episode_id=h.episode_id, segment_id=h.segment_id, text=h.text, score=h.score, origin=h.origin)
            for h in backend.search(text, mode=SearchMode.HYBRID, limit=limit, filters=None)
        ]

    runs_dir, cache_path = _search_eval_paths(ctx, judgments)
    cache = JudgmentCache(cache_path)
    judge = None if no_judge else _resolve_judge_or_exit(ctx, judge_provider, judge_model, judge_temperature)
    run = run_golden(search, queries, label=label, k=k, judge=judge, cache=cache)

    runs_dir.mkdir(parents=True, exist_ok=True)
    out = runs_dir / f"{label}.json"
    out.write_text(json.dumps(run.to_json(), ensure_ascii=False, indent=1), encoding="utf-8")
    click.echo(f"✓ {len(queries)} queries → {out}")
    _print_search_scores([run], cache)


def _print_search_scores(runs, cache):
    from .evals.search_quality import latency_summary, score_runs

    scores = score_runs(runs, cache)
    kinds = ["all", "name", "concept", "croatian", "nonsense"]
    click.echo("")
    click.echo(f"{'run':28} {'kind':9} {'nDCG@k':>7} {'junk@k':>7} {'results':>8} {'unjudged':>9}")
    for run in runs:
        for kind in kinds:
            s = scores[run.label].get(kind)
            if s is None:
                continue
            ndcg = "-" if s.ndcg is None else f"{s.ndcg:.3f}"
            click.echo(f"{run.label[:28]:28} {kind:9} {ndcg:>7} {s.junk:>7.2f} {s.results:>8.1f} {s.unjudged:>9}")
        p50, p95 = latency_summary(run)
        click.echo(f"{run.label[:28]:28} latency   p50 {p50:.0f} ms   p95 {p95:.0f} ms")


@eval_group.command("search-report")
@click.argument("labels", nargs=-1, required=True)
@click.option(
    "--judgments",
    type=click.Path(dir_okay=False),
    default=None,
    help="Judgment cache (default: data/evals/search_judgments.jsonl).",
)
@click.option("--per-query", is_flag=True, help="Also print nDCG and junk per query for every run.")
@click.pass_context
@require_config
@log_command
def eval_search_report(ctx, labels, judgments, per_query):
    """Score saved search runs side by side against the pooled judgments (spec #89)."""
    import json

    from .evals.search_quality import JudgmentCache, Run, per_query_table

    runs_dir, cache_path = _search_eval_paths(ctx, judgments)
    cache = JudgmentCache(cache_path)
    runs = []
    for label in labels:
        path = runs_dir / f"{label}.json"
        if not path.exists():
            click.echo(f"❌ No run named {label} in {runs_dir}", err=True)
            ctx.exit(1)
        runs.append(Run.from_json(json.loads(path.read_text(encoding="utf-8"))))
    _print_search_scores(runs, cache)
    if per_query:
        click.echo("")
        click.echo(f"{'query':32} " + " ".join(f"{r.label[:16]:>16}" for r in runs))
        for row in per_query_table(runs, cache):
            cells = []
            for r in runs:
                ndcg, junk = row.get(r.label, (None, 0))
                cells.append(f"{'-' if ndcg is None else f'{ndcg:.2f}':>9} j{junk:<5}")
            click.echo(f"{row['query'][:32]:32} " + " ".join(f"{c:>16}" for c in cells))


def _deprecated_eval_wrapper(
    ctx, rubric_name, transcript_path, original, output, podcast_id, episode_id, max_episodes, dry_run, force
):
    """Shared body of the deprecated evaluate-* commands.

    Standalone mode (a file argument) keeps the old single-file behaviour;
    batch mode delegates to the run infrastructure.
    """
    equivalent = f"thestill eval run --rubric {rubric_name}"
    if podcast_id:
        equivalent += f" --podcast-id {podcast_id}"
    if episode_id:
        equivalent += f" --episode-id {episode_id}"
    if max_episodes:
        equivalent += f" --max-episodes {max_episodes}"
    click.echo(
        f"⚠️  Deprecated: use `{equivalent}` (spec #53). This wrapper will be removed in a future release.", err=True
    )
    if force:
        click.echo("⚠️  --force is obsolete: runs are append-only and never overwrite.", err=True)

    rubric = get_rubric(rubric_name)

    if transcript_path:
        judge = _resolve_judge_or_exit(ctx, None, None, None)
        runner = EvalRunner(ctx.obj.config, ctx.obj.path_manager, ctx.obj.feed_manager)
        artifacts = {rubric.inputs[0]: Path(transcript_path).read_text(encoding="utf-8")}
        if original:
            artifacts["raw_transcript"] = Path(original).read_text(encoding="utf-8")
        click.echo(f"📊 Evaluating with {judge.info.provider}/{judge.info.model}...")
        try:
            reports, truncated = runner.evaluate_texts(rubric, judge, artifacts)
        except EvalError as e:
            click.echo(f"❌ Error during evaluation: {e}", err=True)
            ctx.exit(1)
        if truncated:
            click.echo("⚠️  Input truncated to fit the judge context window.", err=True)
        report = reports[0]
        if not output:
            transcript_path_obj = Path(transcript_path)
            output = str(transcript_path_obj.parent / f"{transcript_path_obj.stem}_evaluation.json")
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        scores = report.get("scores", {})
        click.echo(f"Scores: {_format_scores(scores)}")
        verdict = report.get("summary", {}).get("verdict")
        if verdict:
            click.echo(f"Verdict: {verdict}")
        click.echo(f"📄 Detailed report saved to: {output}")
        return

    ctx.invoke(
        eval_run,
        rubric_name=rubric_name,
        podcast_id=podcast_id,
        episode_id=episode_id,
        max_episodes=max_episodes,
        episodes_file=None,
        label=None,
        note="via deprecated evaluate-* wrapper",
        samples=1,
        judge_provider=None,
        judge_model=None,
        judge_temperature=None,
        dry_run=dry_run,
    )


@main.command("evaluate-raw-transcript")
@click.argument("transcript_path", type=click.Path(exists=True), required=False)
@click.option("--output", "-o", help="Output path for evaluation report (standalone mode only)")
@click.option("--podcast-id", help="Evaluate transcripts from specific podcast (index, URL, or UUID)")
@click.option("--episode-id", help="Evaluate specific episode (requires --podcast-id)")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to evaluate")
@click.option("--dry-run", "-d", is_flag=True, help="Preview what would be evaluated")
@click.option("--force", "-f", is_flag=True, help="Obsolete: runs are append-only (ignored)")
@click.pass_context
@require_config
def evaluate_raw_transcript(ctx, transcript_path, output, podcast_id, episode_id, max_episodes, dry_run, force):
    """[Deprecated] Evaluate raw transcripts — use `thestill eval run --rubric raw-transcript`."""
    _deprecated_eval_wrapper(
        ctx, "raw-transcript", transcript_path, None, output, podcast_id, episode_id, max_episodes, dry_run, force
    )


@main.command("evaluate-clean-transcript")
@click.argument("transcript_path", type=click.Path(exists=True), required=False)
@click.option("--original", help="Path to original transcript for comparison (standalone mode only)")
@click.option("--output", "-o", help="Output path for evaluation report (standalone mode only)")
@click.option("--podcast-id", help="Evaluate transcripts from specific podcast (index, URL, or UUID)")
@click.option("--episode-id", help="Evaluate specific episode (requires --podcast-id)")
@click.option("--max-episodes", "-m", type=int, help="Maximum episodes to evaluate")
@click.option("--dry-run", "-d", is_flag=True, help="Preview what would be evaluated")
@click.option("--force", "-f", is_flag=True, help="Obsolete: runs are append-only (ignored)")
@click.pass_context
@require_config
def evaluate_clean_transcript(
    ctx, transcript_path, original, output, podcast_id, episode_id, max_episodes, dry_run, force
):
    """[Deprecated] Evaluate clean transcripts — use `thestill eval run --rubric clean-transcript`."""
    _deprecated_eval_wrapper(
        ctx, "clean-transcript", transcript_path, original, output, podcast_id, episode_id, max_episodes, dry_run, force
    )


# ---------------------------------------------------------------------------
# Spec #28 — entity-layer CLI commands
# ---------------------------------------------------------------------------


def _get_or_create_cli_resolver(ctx):
    """Lazy linker for CLI commands, picked by ``ENTITY_LINKER`` (spec #81).

    Same factory as ``task_handlers._get_or_create_entity_resolver``
    but scoped to ``CLIContext`` rather than ``AppState``. Single-
    threaded by construction (CLI commands run in the main thread),
    so no lock needed here.
    """
    if ctx.obj.entity_resolver is None:
        from .core.entity_linking.factory import build_linker

        ctx.obj.entity_resolver = build_linker(ctx.obj.config, ctx.obj.link_decision_repository)
    return ctx.obj.entity_resolver


@main.command("resolve-entities")
@click.option("--episode-id", help="Resolve a single episode by id")
@click.option("--podcast-id", help="Filter to one podcast (index, slug, or RSS URL)")
@click.option("--max-episodes", "-m", type=int, help="Cap the number of episodes")
@click.option("--dry-run", "-d", is_flag=True, help="Report what would resolve without writing")
@click.pass_context
@require_config
@log_command
def resolve_entities(ctx, episode_id, podcast_id, max_episodes, dry_run):
    """Resolve pending ``entity_mentions`` to Wikidata entities.

    Manual driver for the ``resolve-entities`` pipeline stage, and the same
    code: human overrides, the blacklist, coreference, the scoped alias-merge
    and the recorded method all apply. By default resolves every episode that
    has pending mentions; use ``--episode-id`` for a one-shot run,
    ``--podcast-id`` to scope by podcast, ``--max-episodes`` to cap the batch.

    An episode the linker cannot finish (Wikidata or the LLM unreachable)
    keeps its unanswered mentions pending; run the command again later.
    """
    from .core.resource_seeds import make_resource_source
    from .core.task_handlers import build_link_context, resolve_pending_mentions

    repo = ctx.obj.entity_repository
    podcast_repo = ctx.obj.repository
    resources = make_resource_source(ctx.obj.config, ctx.obj.path_manager)  # spec #92; None when off

    if episode_id:
        episode_ids = [episode_id]
    else:
        # Episodes with pending mentions, optionally scoped to a podcast.
        # Through the repository: this used to run SQLite SQL on the SQLite
        # repository's private connection and failed on Postgres.
        scoped_podcast_id = None
        if podcast_id:
            podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
            if not podcast:
                click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
                ctx.exit(1)
            scoped_podcast_id = podcast.id
        episode_ids = repo.list_episode_ids_with_pending_mentions(podcast_id=scoped_podcast_id, limit=max_episodes)

    click.echo(f"Found {len(episode_ids)} episode(s) with pending mentions")
    if dry_run:
        for eid in episode_ids:
            click.echo(f"  would resolve {eid}")
        return

    resolver = _get_or_create_cli_resolver(ctx)
    total_resolved = 0
    total_unresolvable = 0
    incomplete = 0
    for eid in episode_ids:
        pending = repo.list_pending_mentions(episode_id=eid)
        if not pending:
            continue
        found = podcast_repo.get_episode(eid)
        if not found:
            click.echo(f"⚠️  {eid}: episode not found, skipped", err=True)
            continue
        podcast, episode = found
        run = resolve_pending_mentions(
            repo,
            resolver,
            pending,
            episode_id=eid,
            context=build_link_context(repo, podcast, episode, linker=resolver, resources=resources),
        )
        total_resolved += sum(1 for r in run.results if r.status == "resolved")
        total_unresolvable += sum(1 for r in run.results if r.status == "unresolvable")
        # The worker leaves this to the trailing ``rebuild-cooccurrences``
        # stage; a manual run has no chain behind it.
        repo.rebuild_cooccurrences(episode_ids=[eid])
        if run.failure is not None:
            incomplete += 1
            click.echo(f"⚠️  {eid}: {len(run.results)} of {len(pending)} mentions processed - {run.failure}", err=True)
        else:
            # ``thestill status`` sends people here to finish deferred
            # episodes, so finishing one has to clear the marker.
            podcast_repo.settle_linking_deferred(eid)
            click.echo(f"✓ {eid}: {len(run.results)} mentions processed")

    click.echo(
        f"\n🎉 Resolved {total_resolved} mentions, "
        f"{total_unresolvable} unresolvable, across {len(episode_ids)} episode(s)"
    )
    if incomplete:
        click.echo(f"⚠️  {incomplete} episode(s) incomplete; their unanswered mentions stay pending.", err=True)
        ctx.exit(1)


@main.command("rebuild-cooccurrences")
@click.option("--podcast-id", help="Rebuild only pairs touching this podcast's episodes")
@click.option("--episode-id", help="Rebuild only pairs touching this single episode")
@click.option("--full", is_flag=True, help="Wipe and rebuild the entire entity_cooccurrences table")
@click.pass_context
@require_config
@log_command
def rebuild_cooccurrences(ctx, podcast_id, episode_id, full):
    """Materialise ``entity_cooccurrences`` from resolved mentions.

    Default scope is "every episode with at least one resolved
    mention" — equivalent to ``--full`` but slightly cheaper because
    the per-pair self-join runs once. ``--full`` blows away the table
    first (use after a Phase change that affects how entities are
    resolved). ``--episode-id``/``--podcast-id`` scope the rebuild
    to pairs touching specific episodes.
    """
    repo = ctx.obj.entity_repository
    if full:
        click.echo("Wiping and rebuilding entity_cooccurrences (full)…")
        rows = repo.rebuild_cooccurrences(episode_ids=None)
        click.echo(f"✓ {rows} co-occurrence pair(s) materialised")
        return

    episode_ids: list = []
    if episode_id:
        episode_ids = [episode_id]
    elif podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        with repo._get_connection() as conn:
            episode_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM episodes WHERE podcast_id = ?",
                    (podcast.id,),
                ).fetchall()
            ]
    else:
        with repo._get_connection() as conn:
            episode_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT episode_id FROM entity_mentions " "WHERE resolution_status = 'resolved'"
                ).fetchall()
            ]

    if not episode_ids:
        click.echo("No resolved mentions to scope the rebuild from.")
        return

    rows = repo.rebuild_cooccurrences(episode_ids=episode_ids)
    click.echo(f"✓ {rows} co-occurrence pair(s) materialised across {len(episode_ids)} episode(s)")


@main.command("backfill-entity-types")
@click.option("--episode-id", help="Scope backfill to entities mentioned in this episode")
@click.option("--podcast-id", help="Scope backfill to entities mentioned in this podcast")
@click.option(
    "--entity-id",
    "entity_ids",
    multiple=True,
    help="Only these entities (repeatable); also applies their held person → topic/product change",
)
@click.option(
    "--type",
    "entity_type",
    type=click.Choice(["person", "company", "product", "topic"]),
    help="Only entities currently stored in this bucket (e.g. person, to move kinds of person out of People)",
)
@click.option("--limit", type=int, help="Cap the number of entities to process")
@click.option(
    "--in-place",
    is_flag=True,
    help="Change the type on the existing row and keep its id (spec #92); recommended",
)
@click.option(
    "--only-works",
    is_flag=True,
    help="Change only films, series, books, podcasts, albums and games to product (spec #92 Phase 0)",
)
@click.option(
    "--cached-only",
    is_flag=True,
    help="Use only P31 already stored on each entity: no Wikidata calls, entities without it are skipped",
)
@click.option("--dry-run", "-d", is_flag=True, help="Show reclassifications without writing")
@click.pass_context
@require_config
@log_command
def backfill_entity_types(
    ctx, episode_id, podcast_id, entity_ids, entity_type, limit, in_place, only_works, cached_only, dry_run
):
    """Spec #28 §5.2 — fetch Wikidata P31 and re-bucket existing entities.

    Walks resolved entities with a ``wikidata_qid`` set, fetches
    ``instance of`` (P31) via the Wikidata API, and applies the same
    ``classify_entity_type`` rules the resolver runs on new resolutions.
    Persists the P31 list on each entity row so subsequent calls are
    cheap. Only type changes are printed; P31 cache writes are counted.

    With ``--in-place`` (spec #92) a changed bucket is stored on the
    existing row and the id is kept, so mentions, enrichment, overrides,
    cooccurrences, host/guest anchors and shared ``/entities/<id>`` links
    all stay valid.

    ``--only-works`` applies just the works rule (film, series, book,
    podcast, album, game → product). Without it every P31 rule applies,
    including ones that still demote real companies whose Wikidata classes
    include the generic "organization" — review a dry run before that.
    ``--cached-only`` makes no Wikidata calls at all.

    Without ``--in-place``, a NEW entity row is created at the corrected
    ``{type}:{slug}`` id and every mention pointing at the old row is
    repointed to the new one. The old row is left in place — run
    ``merge-aliases`` afterwards — and anchors, enrichment and overrides
    stay on it.

    Scope by ``--episode-id`` or ``--podcast-id`` to test on a single
    episode before running corpus-wide, or by ``--type`` to re-check one
    bucket only (``--type person`` walks just the People rows). ``--dry-run``
    reports the planned changes without writing.

    A person that Wikidata calls anything but a human is held, not
    retyped: usually the name was linked to the wrong item (Bellingham the
    footballer → the US city), sometimes it is a common noun ("wife"). Held rows only get their P31 cached. Check
    each link; unlink a wrong one with ``entity relink ID none``, and apply
    a right one by naming it with ``--entity-id``. A person whose Wikidata
    item is a kind of person (profession, title, kinship, age group) is not
    held: that is a common noun, and it moves to topic.
    """
    from collections import Counter

    from .core.entity_linking.shared import _build_entity_id
    from .core.entity_retype import plan_backfill, retype_in_place
    from .core.wikidata_client import WikidataClient
    from .models.entities import EntityRecord

    repo = ctx.obj.entity_repository

    scope_podcast_id = None
    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        scope_podcast_id = podcast.id

    if entity_ids:
        if episode_id or podcast_id:
            click.echo("❌ --entity-id cannot be combined with --episode-id or --podcast-id", err=True)
            ctx.exit(1)
        named = {i: repo.get_entity(i) for i in dict.fromkeys(entity_ids)}
        for missing in [i for i, e in named.items() if e is None or not e.wikidata_qid]:
            click.echo(f"⚠️  {missing}: not found or not linked to Wikidata, skipped", err=True)
        entities = [e for e in named.values() if e is not None and e.wikidata_qid]
    else:
        entities = repo.list_entities_with_qid(
            episode_id=episode_id, podcast_id=scope_podcast_id, entity_type=entity_type, limit=limit
        )
    if not entities:
        click.echo("No resolved entities with QIDs match the scope.")
        return

    click.echo(f"Checking {len(entities)} entit(y/ies)…")
    client = None if cached_only else WikidataClient()
    fetch_p31 = client.fetch_p31 if client else None
    superclasses = client.fetch_superclasses if client else None
    changes: Counter = Counter()
    held: Counter = Counter()
    cached = 0
    plans = plan_backfill(
        entities, fetch_p31, only_works=only_works, superclasses=superclasses, release=frozenset(entity_ids)
    )
    for plan in plans:
        entity, p31, new_type = plan.entity, plan.p31, plan.new_type
        if plan.held:
            click.echo(
                f"  ⏸ {entity.id} ({entity.type.value} → {new_type.value}) {entity.canonical_name} "
                f"[P31={p31}] held: check the link"
            )
            held[f"{entity.type.value} → {new_type.value}"] += 1
            cached += plan.caches_p31
            new_type = None  # cache the P31, keep the type
        elif new_type is not None:
            new_id = entity.id if in_place else _build_entity_id(new_type, entity.canonical_name, entity.wikidata_qid)
            click.echo(f"  {entity.id} ({entity.type.value} → {new_type.value}) {entity.canonical_name} [P31={p31}]")
            changes[f"{entity.type.value} → {new_type.value}"] += 1
        else:
            cached += 1
        if dry_run:
            continue
        if in_place:
            retype_in_place(repo, entity, new_type or entity.type, p31)
            continue
        # Persist the P31 cache on the existing row regardless of
        # whether the type changed.
        updated_entity = EntityRecord(
            id=entity.id,
            type=entity.type,
            canonical_name=entity.canonical_name,
            wikidata_qid=entity.wikidata_qid,
            aliases=entity.aliases,
            description=entity.description,
            wikidata_instance_of=p31,
            created_at=entity.created_at,
        )
        repo.upsert_entity(updated_entity)
        if new_type is not None:
            # Create the corrected entity, repoint mentions, leave the
            # original row to be swept by merge-aliases.
            new_entity = EntityRecord(
                id=new_id,
                type=new_type,
                canonical_name=entity.canonical_name,
                wikidata_qid=entity.wikidata_qid,
                aliases=entity.aliases,
                description=entity.description,
                wikidata_instance_of=p31,
            )
            repo.upsert_entity(new_entity)
            moved = repo.repoint_mentions(from_entity_id=entity.id, to_entity_id=new_id)
            click.echo(f"    repointed {moved} mention(s)")

    verb = "would be" if dry_run else "were"
    click.echo(
        f"\n🎉 backfill-entity-types: {sum(changes.values())} entit(y/ies) {verb} reclassified, {cached} P31 cache update(s)."
    )
    for transition, count in changes.most_common():
        click.echo(f"   {count:6}  {transition}")
    if held:
        click.echo(
            f"\n⏸ {sum(held.values())} person demotion(s) held, type unchanged. Check each link: "
            "`thestill entity relink ID none` for a wrong one, `--entity-id ID` to apply a right one."
        )
        for transition, count in held.most_common():
            click.echo(f"   {count:6}  {transition}")


def _upsert_enrichment_with_retry(repo, enrichment, *, attempts: int = 4, base_delay: float = 0.5) -> None:
    """Persist enrichment, retrying briefly on a transient SQLite write lock.

    A bulk ``enrich-entities`` run competes with the live web server for
    SQLite's single writer; ``busy_timeout`` covers short waits, but a
    longer hold surfaces as ``database is locked``. Back off and retry a
    few times so one lock doesn't drop the entity. If it still can't write,
    the exception propagates to the per-entity guard (skip + retry next run).
    """
    for attempt in range(attempts):
        try:
            repo.upsert_enrichment(enrichment)
            return
        except Exception as exc:  # noqa: BLE001
            if "locked" not in str(exc).lower() or attempt == attempts - 1:
                raise
            time.sleep(base_delay * (2**attempt))


@main.command("enrich-entities")
@click.option("--entity-id", help="Enrich a single entity by id (e.g. person:elon-musk)")
@click.option("--episode-id", help="Scope to entities mentioned in this episode")
@click.option("--podcast-id", help="Scope to entities mentioned in this podcast (index, slug, or RSS URL)")
@click.option("--max-entities", "-m", "max_entities", type=int, help="Cap the number of entities to process")
@click.option("--force", is_flag=True, help="Re-fetch even fresh entities (ignore staleness gating)")
@click.option("--dry-run", "-d", is_flag=True, help="List what would be enriched without fetching or writing")
@click.pass_context
@require_config
@log_command
def enrich_entities(ctx, entity_id, episode_id, podcast_id, max_entities, force, dry_run):
    """Spec #45 Tier 0 — fetch Wikidata + Wikipedia facts for resolved entities.

    Walks resolved entities carrying a ``wikidata_qid`` and populates the
    entity page's hero photo/logo, headline, vital stats, Wikipedia lead,
    and founder/CEO cross-links. Additive and best-effort: a source that
    fails is recorded and retried on a later run, never cached as "no
    data". Scope with ``--episode-id`` / ``--podcast-id`` to test on a
    slice before running corpus-wide; ``--force`` re-fetches everything.
    """
    from .core.entity_enricher import ENRICHMENT_SCHEMA_VERSION, EntityEnricher
    from .core.wikidata_client import WikidataClient
    from .core.wikipedia_client import WikipediaClient
    from .models.enrichment import EnrichmentStatus

    config = ctx.obj.config
    repo = ctx.obj.entity_repository

    resolved_podcast_id = None
    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        resolved_podcast_id = podcast.id

    entity_ids = repo.entity_ids_needing_enrichment(
        entity_id=entity_id,
        episode_id=episode_id,
        podcast_id=resolved_podcast_id,
        limit=max_entities,
        max_age_days=config.enrichment_max_age_days,
        schema_version=ENRICHMENT_SCHEMA_VERSION,
        force=force,
    )
    if not entity_ids:
        click.echo("No resolved entities with QIDs need enrichment.")
        return

    if dry_run:
        click.echo(f"Would enrich {len(entity_ids)} entit(y/ies):")
        for eid in entity_ids:
            ent = repo.get_entity(eid)
            if ent:
                click.echo(f"  {ent.id}  (QID={ent.wikidata_qid})")
        return

    click.echo(f"Enriching {len(entity_ids)} entit(y/ies) from Wikidata + Wikipedia…")
    wikidata = WikidataClient(user_agent=config.enrichment_user_agent)
    wikipedia = WikipediaClient(user_agent=config.enrichment_user_agent)
    enricher = EntityEnricher(
        wikidata_client=wikidata,
        wikipedia_client=wikipedia,
        find_entity_by_qid=repo.find_entity_by_qid,
        language=config.enrichment_wikipedia_lang,
    )

    enriched = 0
    empty = 0
    failed = 0
    errored = 0
    for eid in entity_ids:
        entity = repo.get_entity(eid)
        if entity is None or not entity.wikidata_qid:
            continue
        try:
            enrichment = enricher.enrich(entity)
            _upsert_enrichment_with_retry(repo, enrichment)
        except Exception as exc:  # noqa: BLE001
            # Spec #42 FM-1: a single entity's error (a transient SQLite
            # write lock under a live server, an unexpected payload) must
            # NOT abort a multi-thousand-entity batch. Skip + count + carry
            # on; the entity stays un-enriched so the next run retries it.
            errored += 1
            click.echo(f"  ✗ {eid}  ({exc})", err=True)
            continue
        if EnrichmentStatus.FAILED in (enrichment.wikidata_status, enrichment.wikipedia_status):
            failed += 1
            marker = "⚠"
        elif enrichment.has_content():
            enriched += 1
            marker = "✓"
        else:
            empty += 1
            marker = "·"
        click.echo(f"  {marker} {entity.id}")
        if config.enrichment_request_delay_sec > 0:
            time.sleep(config.enrichment_request_delay_sec)

    click.echo(
        f"\n🎉 enrich-entities: {enriched} enriched, {empty} with no data, "
        f"{failed} source-failed, {errored} errored (all retry on the next run)."
    )
    # Spec #42 FM-4: source failures / per-entity errors must be visible —
    # exit non-zero so a scheduled run surfaces them.
    if failed > 0 or errored > 0:
        ctx.exit(1)


@main.command("merge-aliases")
@click.option(
    "--levenshtein-threshold",
    default=0.1,
    type=float,
    help="Max edit-distance / max(name_len) for a fuzzy match (default 0.1)",
)
@click.option("--dry-run", "-d", is_flag=True, help="Report merges without writing")
@click.pass_context
@require_config
@log_command
def merge_aliases(ctx, levenshtein_threshold, dry_run):
    """Collapse duplicate entities (spec #28 §1.6).

    Two-step nightly job:

    1. **QID dedupe.** Any pair of entities sharing a Wikidata QID
       collapses into the keeper picked by ``find_duplicate_qid_pairs``
       (mention count > type priority > id); the loser's mentions are
       repointed and the loser deleted.
    2. **Fuzzy merge.** Within each entity type, pairs whose
       canonical-name edit distance is < ``levenshtein-threshold``
       times the longer name's length collapse the same way. The
       default of 0.1 is the spec's recommended threshold.

    Idempotent: running again is a no-op once duplicates are gone.
    Run ``thestill repair-entity-types`` first if you suspect entities
    are stored under the wrong ``type`` (spec §1.6 follow-up).
    """
    from rapidfuzz.distance import Levenshtein

    repo = ctx.obj.entity_repository

    # Step 1: QID dedupe
    qid_pairs = repo.find_duplicate_qid_pairs()
    qid_merged = 0
    for qid, keeper, loser in qid_pairs:
        if dry_run:
            click.echo(f"  [dry-run] QID {qid}: would merge {loser} → {keeper}")
            qid_merged += 1
            continue
        repo.repoint_mentions(from_entity_id=loser, to_entity_id=keeper)
        repo.delete_entity(loser, redirect_to=keeper)
        qid_merged += 1
    label = "would merge" if dry_run else "merge(s)"
    click.echo(f"QID dedupe: {qid_merged} {label}")

    # Step 2: fuzzy merge within each type
    fuzzy_merged = 0
    for entity_type in ("person", "company", "product", "topic"):
        entities = repo.list_entities_by_type(entity_type)
        # Pairwise within the type. ``list_entities_by_type`` returns
        # them sorted by canonical_name, which clusters near-duplicates
        # together.
        for i, ent_a in enumerate(entities):
            for ent_b in entities[i + 1 :]:
                if ent_a.canonical_name == ent_b.canonical_name:
                    continue  # exact-name dupes shouldn't exist within a type, but skip safely
                # Don't merge if both have QIDs and they differ — those
                # are genuine distinct entities (e.g. "Tim Cook" vs
                # "Tim Cooke" the photographer).
                if ent_a.wikidata_qid and ent_b.wikidata_qid and ent_a.wikidata_qid != ent_b.wikidata_qid:
                    continue
                a_name = ent_a.canonical_name
                b_name = ent_b.canonical_name
                max_len = max(len(a_name), len(b_name))
                if max_len == 0:
                    continue
                distance = Levenshtein.distance(a_name, b_name)
                if distance / max_len > levenshtein_threshold:
                    continue
                # Keeper preference: the one with a QID, then the
                # alphabetically-first id.
                if ent_b.wikidata_qid and not ent_a.wikidata_qid:
                    keeper, loser = ent_b, ent_a
                elif ent_a.id < ent_b.id:
                    keeper, loser = ent_a, ent_b
                else:
                    keeper, loser = ent_b, ent_a
                if dry_run:
                    click.echo(
                        f"  [dry-run] fuzzy {entity_type}: "
                        f"would merge {loser.id!r} ({loser.canonical_name!r}) → "
                        f"{keeper.id!r} ({keeper.canonical_name!r}) (d={distance})"
                    )
                    fuzzy_merged += 1
                    continue
                repo.repoint_mentions(from_entity_id=loser.id, to_entity_id=keeper.id)
                repo.delete_entity(loser.id, redirect_to=keeper.id)
                fuzzy_merged += 1
    click.echo(f"Fuzzy merge: {fuzzy_merged} {label}")
    click.echo(f"\n🎉 Total: {qid_merged + fuzzy_merged} {label}")


@main.command("clean-aliases")
@click.option("--apply", "apply_changes", is_flag=True, help="Write the changes. Without it this is a dry run.")
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, writable=True),
    help="Write every verdict to this TSV (review it before --apply).",
)
@click.option(
    "--allowlist",
    "allowlist_path",
    type=click.Path(exists=True, dir_okay=False),
    help="TSV of 'entity_id<TAB>alias' pairs to keep regardless of the rule.",
)
@click.option(
    "--reresolve/--no-reresolve",
    default=True,
    help="Enqueue resolve-entities for episodes whose mentions were reset. "
    "Use --no-reresolve on a host without the `entities` extra.",
)
@click.pass_context
@require_config
@log_command
def clean_aliases(ctx, apply_changes, report_path, allowlist_path, reresolve):
    """Remove stored aliases that do not name their entity, and undo the
    mentions they produced.

    Before the resolver fix of 2026-05-08 a mention could be linked to the
    first entity in its excerpt and its text saved as that entity's alias
    ("tariffs" on Donald Trump). Aliases are match surfaces for the anchor
    pass, so each one kept producing wrong mentions.

    An alias is kept when it visibly names the entity (shared text, initials,
    spelling/accent variant), is allowlisted, or - for non-person entities -
    the fixed resolver has linked that exact surface to the entity since the
    fix. For each removed alias, that entity's ``anchor`` mentions under that
    surface are deleted and its ``direct``/``coref`` mentions reset to
    pending. An alias that merely repeats the entity's name is dropped from
    the list and its mentions left alone.

    Dry run by default; --apply also rebuilds the co-occurrence table. Safe
    to re-run: a second pass finds nothing left to remove.
    """
    import csv

    from .core.entity_alias_hygiene import RESOLVER_FIX_CUTOFF, apply_alias_cleanup, plan_alias_cleanup

    repo = ctx.obj.entity_repository
    allowlist = []
    if allowlist_path:
        with open(allowlist_path, newline="", encoding="utf-8") as fh:
            for row in csv.reader(fh, delimiter="\t"):
                if len(row) >= 2 and not row[0].startswith("#"):
                    allowlist.append((row[0].strip(), row[1].strip()))

    click.echo("Scanning aliases...")
    plan = plan_alias_cleanup(repo.list_alias_evidence(RESOLVER_FIX_CUTOFF), allowlist=allowlist)
    summary = plan.summary()
    for key, value in summary.items():
        click.echo(f"  {key:<28} {value:,}")

    if report_path:
        with open(report_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, delimiter="\t")
            writer.writerow(
                ["verdict", "reason", "entity_id", "canonical_name", "alias", "direct_since_fix"]
                + ["direct_before_fix", "anchor_mentions", "coref_mentions"]
            )
            for v in sorted(plan.verdicts, key=lambda v: (v.keep, v.entity_id, v.alias)):
                writer.writerow(
                    ["keep" if v.keep else "remove", v.reason, v.entity_id, v.canonical_name, v.alias]
                    + [v.direct_since_fix, v.direct_before_fix, v.anchor_mentions, v.coref_mentions]
                )
        click.echo(f"Report written to {report_path}")

    worst = sorted(plan.removals, key=lambda v: -(v.mentions_to_delete + v.mentions_to_reset))[:15]
    if worst:
        click.echo("")
        click.echo("Most damaging aliases to be removed:")
        for v in worst:
            click.echo(
                f"  {v.canonical_name!r} <- {v.alias!r}: "
                f"{v.mentions_to_delete} anchor deleted, {v.mentions_to_reset} reset"
            )

    if not apply_changes:
        click.echo("")
        click.echo("Dry run - nothing written. Re-run with --apply to make these changes.")
        return

    queue = make_queue_manager(ctx.obj.config) if reresolve else None
    result = apply_alias_cleanup(repo, plan, queue_manager=queue)
    click.echo("")
    click.echo(f"✓ Removed {result.aliases_removed:,} aliases from {result.entities_updated:,} entities")
    click.echo(f"  Anchor mentions deleted:    {result.anchor_mentions_deleted:,}")
    click.echo(f"  Mentions reset to pending:  {result.mentions_reset:,}")
    click.echo(f"  Episodes affected:          {len(result.episodes_affected):,}")
    if result.cooccurrence_pairs is not None:
        click.echo(f"  Co-occurrence pairs rebuilt: {result.cooccurrence_pairs:,}")
    if reresolve:
        click.echo(f"  resolve-entities enqueued:  {result.episodes_enqueued:,} (run the worker / `thestill server`)")
    else:
        click.echo("  Not enqueued (--no-reresolve): reset mentions stay pending until resolved elsewhere.")


@main.command("repair-anchor-mentions")
@click.option("--apply", "apply_changes", is_flag=True, help="Delete the rows. Without it this is a dry run.")
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, writable=True),
    help="Write every row to be deleted to this TSV (review it before --apply).",
)
@click.option("--examples", default=10, show_default=True, type=int, help="How many rows of each kind to print.")
@click.pass_context
@require_config
@log_command
def repair_anchor_mentions(ctx, apply_changes, report_path, examples):
    """Delete anchor-scan mentions that re-read part of a name GLiNER found.

    Until 2026-09-30 the host/guest name scan matched inside names GLiNER
    had already extracted: "Liam Fedus and Dogus Cubuk" gave three mentions
    of one person ("Dogus Cubuk", "Dogus", "Cubuk"), and "Gary Neville" also
    gave a "Gary" credited to the host Gary Lineker. The extractor no longer
    does this; this removes the rows it already wrote. A scan row is deleted
    only when, in its quote, its name occurs solely inside the longer one;
    rows that may name the entity on their own are kept.

    Dry run by default; --apply deletes and recounts co-occurrences for the
    affected episodes. Safe to re-run: a second pass finds nothing.
    """
    import csv

    from .core.anchor_scan_repair import apply_anchor_scan_repair, plan_anchor_scan_repair

    repo = ctx.obj.entity_repository
    click.echo("Scanning anchor-scan mentions...")
    plan = plan_anchor_scan_repair(repo.list_anchor_scan_overlaps())
    for key, value in plan.summary().items():
        click.echo(f"  {key:<34} {value:,}")

    if report_path:
        with open(report_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, delimiter="\t")
            writer.writerow(
                ["kind", "mention_id", "episode_id", "entity_id", "surface", "inside", "inside_entity", "quote"]
            )
            for d in plan.deletions:
                kind = "misattributed" if d.misattributed else "duplicate"
                writer.writerow(
                    [kind, d.mention_id, d.episode_id, d.entity_id, d.surface_form, d.inside, d.inside_entity_id]
                    + [d.quote_excerpt]
                )
        click.echo(f"Report written to {report_path}")

    for label, rows in (
        ("Credited to the wrong entity", [d for d in plan.deletions if d.misattributed]),
        ("Same entity counted again", [d for d in plan.deletions if not d.misattributed]),
    ):
        if rows and examples > 0:
            click.echo("")
            click.echo(f"{label}:")
            for d in rows[:examples]:
                click.echo(f"  {d.surface_form!r} -> {d.entity_id}, inside {d.inside!r} ({d.inside_entity_id})")

    if not plan.deletions:
        click.echo("✓ nothing to repair")
        return
    if not apply_changes:
        click.echo("")
        click.echo("Dry run - nothing written. Re-run with --apply to delete these rows.")
        return

    result = apply_anchor_scan_repair(repo, plan)
    click.echo("")
    click.echo(f"✓ Deleted {result.deleted:,} mentions in {len(result.episodes):,} episodes")
    if result.cooccurrence_pairs is not None:
        click.echo(f"  Co-occurrence pairs rebuilt: {result.cooccurrence_pairs:,}")
    click.echo("  Entity overlap feeds the Related episodes rail; refresh it with `thestill related build`.")


@main.command("repair-entity-types")
@click.option(
    "--min-mentions",
    default=3,
    type=int,
    help="Skip entities with fewer resolved mentions than this (default 3)",
)
@click.option(
    "--min-majority-ratio",
    default=0.8,
    type=float,
    help="Skip entities whose majority surface_label is below this ratio (default 0.8)",
)
@click.option("--dry-run", "-d", is_flag=True, help="Report repairs without writing")
@click.pass_context
@require_config
@log_command
def repair_entity_types(ctx, min_mentions, min_majority_ratio, dry_run):
    """Relabel entities whose stored type disagrees with the majority
    surface_label of their mentions (spec #28 §1.6 follow-up).

    Backfills the bug where the older QID-dedupe keeper rule sorted by
    alphabetical id, leaving entities like "Donald Trump" typed as
    ``company`` despite hundreds of person-labeled mentions. The new
    ``find_duplicate_qid_pairs`` ranking prevents recurrence; this
    command corrects the legacy rows.

    For each candidate the slug stays the same and only the type
    prefix changes. If the corrected ``id`` already exists, mentions
    are repointed onto it and the mistyped row is deleted; otherwise
    a fresh entity row is created (canonical_name, QID, aliases,
    description preserved).
    """
    from .models.entities import EntityRecord, EntityType

    repo = ctx.obj.entity_repository
    candidates = repo.find_mistyped_entities(
        min_mentions=min_mentions,
        min_majority_ratio=min_majority_ratio,
    )
    if not candidates:
        click.echo("No mistyped entities to repair.")
        return

    repaired = 0
    skipped = 0
    label = "would relabel" if dry_run else "relabeled"
    for entity_id, current_type, suggested_type, top_count, total in candidates:
        old = repo.get_entity(entity_id)
        if old is None:
            continue
        slug = entity_id.split(":", 1)[1]
        new_id = f"{suggested_type}:{slug}"

        existing_target = repo.get_entity(new_id)
        if (
            existing_target is not None
            and existing_target.wikidata_qid
            and old.wikidata_qid
            and existing_target.wikidata_qid != old.wikidata_qid
        ):
            click.echo(
                f"  [skip] {entity_id} → {new_id}: target exists with different QID "
                f"({existing_target.wikidata_qid} vs {old.wikidata_qid})"
            )
            skipped += 1
            continue

        if dry_run:
            click.echo(
                f"  [dry-run] {entity_id} → {new_id} " f"({top_count}/{total} mentions labeled {suggested_type})"
            )
            repaired += 1
            continue

        if existing_target is None:
            repo.upsert_entity(
                EntityRecord(
                    id=new_id,
                    type=EntityType(suggested_type),
                    canonical_name=old.canonical_name,
                    wikidata_qid=old.wikidata_qid,
                    aliases=[*old.aliases],
                    description=old.description,
                )
            )
        repo.repoint_mentions(from_entity_id=entity_id, to_entity_id=new_id)
        repo.delete_entity(entity_id, redirect_to=new_id)
        repaired += 1
        click.echo(f"  ✓ {entity_id} → {new_id} ({top_count}/{total})")

    click.echo(f"\nType repair: {repaired} {label}, {skipped} skipped")


# ---------------------------------------------------------------------------
# Spec #28 Phase 3.1 — entity-branch backfill
# ---------------------------------------------------------------------------


@main.command("relink-direct")
@click.option("--podcast-id", help="Restrict to one podcast (UUID or slug).")
@click.option("--since", help="Only episodes published in this window (e.g. 30d, 24h, 2w).")
@click.option("--max-episodes", "-m", type=int, help="Cap the episodes in this batch (newest first).")
@click.option(
    "--all",
    "all_links",
    is_flag=True,
    help="Re-decide every ReFinED link in scope, not only those whose name does not resemble the entity.",
)
@click.option(
    "--max-open-tasks",
    type=int,
    default=2000,
    show_default=True,
    help="Refuse to enqueue while the queue already has more open tasks than this.",
)
@click.option("--dry-run", "-d", is_flag=True, help="Report what would be re-decided without writing.")
@click.pass_context
@require_config
@log_command
def relink_direct(ctx, podcast_id, since, max_episodes, all_links, max_open_tasks, dry_run):
    """Re-decide links the retired ReFinED linker made (spec #81 Phase 4).

    Resets ReFinED mentions (``resolution_method='direct'``) to pending and
    enqueues ``resolve-entities`` per episode, so the live linker decides
    each again with context. Nothing is deleted: a right link returns to the
    same entity, a wrong one moves or becomes unlinked.

    By default only mentions whose spoken text does not resemble the
    entity's name are picked ("healthcare" on Love, "ChatGPT" on First
    officer). ``--all`` re-decides every ReFinED link in scope: the full
    sweep, best run in ``--max-episodes`` batches. Relinked mentions stop
    being ``direct``, so each batch moves on to the next.
    """
    from .core.entity_relink import apply_relink, plan_relink

    repo = ctx.obj.entity_repository
    scope_podcast_id = None
    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        scope_podcast_id = podcast.id
    date_range = _date_range_from_since(since)

    rows = repo.list_mentions_for_relink(
        method="direct", podcast_id=scope_podcast_id, since=date_range[0] if date_range else None
    )
    plan = plan_relink(rows, unrelated_only=not all_links, max_episodes=max_episodes)
    click.echo(
        f"ReFinED links in scope: {plan.scanned:,}  selected: {len(plan.mention_ids):,} "
        f"in {len(plan.episode_ids):,} episode(s)"
        + ("" if all_links else f"  (kept, name resembles entity: {plan.skipped_related:,})")
    )
    for name, count in plan.by_entity.most_common(15):
        click.echo(f"  {count:6,}  {name}")
    if dry_run or not plan.mention_ids:
        click.echo("Dry run - nothing written." if dry_run else "Nothing to do.")
        return

    queue = make_queue_manager(ctx.obj.config)
    stats = queue.get_queue_stats()
    open_tasks = sum(stats.get(s, 0) for s in ("pending", "processing", "retry_scheduled"))
    if open_tasks > max_open_tasks:
        click.echo(
            f"❌ {open_tasks:,} tasks are already open (limit {max_open_tasks:,}); "
            "let the worker drain, or raise --max-open-tasks.",
            err=True,
        )
        ctx.exit(1)

    reset = apply_relink(repo, queue, plan)
    click.echo(f"✓ Reset {reset:,} mention(s); enqueued resolve-entities for {len(plan.episode_ids):,} episode(s)")


@main.command("reprocess")
@click.option("--episode-id", help="Episode UUID.")
@click.option("--podcast-id", help="Podcast UUID or slug (with --episode).")
@click.option("--episode", "episode_slug", help="Episode slug (with --podcast-id).")
@click.option(
    "--from",
    "from_stage",
    required=True,
    type=click.Choice(["transcribe", "clean", "summarize", "entities"]),
    help="Re-run this stage and every stage after it.",
)
@click.option("--refresh-episode-facts", is_flag=True, help="Re-extract speaker names and guests (transcribe/clean).")
@click.option("--dry-run", "-d", is_flag=True, help="Check and show the starting stage without queueing.")
@click.pass_context
@require_config
@log_command
def reprocess(ctx, episode_id, podcast_id, episode_slug, from_stage, refresh_episode_facts, dry_run):
    """Re-run one episode from a stage, through summarize and the entity branch (spec #106).

    Queues the run for the web server's worker; nothing runs in this
    process. Readers keep the current transcript and summary until the
    run replaces them.
    """
    from .services.episode_reprocess import ReprocessRejected, queue_reprocess

    repository = ctx.obj.repository
    if episode_id:
        found = repository.get_episode(episode_id)
    elif podcast_id and episode_slug:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        found = repository.get_episode_by_slug(podcast.slug, episode_slug) if podcast else None
    else:
        raise click.UsageError("Pass --episode-id, or --podcast-id with --episode.")
    if not found:
        click.echo("❌ Episode not found", err=True)
        ctx.exit(1)
    _podcast, episode = found

    try:
        queued = queue_reprocess(
            repository=repository,
            queue_manager=make_queue_manager(ctx.obj.config),
            config=ctx.obj.config,
            episode_id=episode.id,
            from_stage=from_stage,
            refresh_episode_facts=refresh_episode_facts,
            requested_by="cli",
            dry_run=dry_run,
        )
    except ReprocessRejected as rejected:
        click.echo(f"❌ {rejected}", err=True)
        ctx.exit(1)

    if dry_run:
        click.echo(
            f"Would reprocess {queued.episode_title} from {from_stage}, starting at {queued.starting_stage.value}"
        )
        return
    click.echo(
        f"✓ Queued {queued.episode_title} from {from_stage}, starting at {queued.starting_stage.value} "
        f"(task {queued.task_id}). The web server's worker runs it."
    )


def _sync_track_service(ctx):
    """The sync track service for CLI commands (spec #116)."""
    from .repositories.factory import make_repositories
    from .services.sync_track_service import SyncTrackService

    return SyncTrackService(ctx.obj.config, make_repositories(ctx.obj.config).sync_track)


def _quote_share_service(ctx):
    """The quote share service for CLI commands (spec #114)."""
    from .repositories.factory import make_repositories
    from .services.quote_share_service import QuoteShareService

    abuse = ctx.obj.abuse
    return QuoteShareService(
        make_repositories(ctx.obj.config).quote_share,
        ctx.obj.config,
        settings=abuse.settings if abuse else None,
        audit=abuse.audit if abuse else None,
    )


@main.group("quote-share")
def quote_share_group():
    """Quote short links (spec #114): the /q links to public quotes."""


@quote_share_group.command("revoke")
@click.argument("share_id")
@click.option("--reason", required=True, help="Why the link is withdrawn (kept in the audit log).")
@click.pass_context
@require_config
@log_command
def quote_share_revoke(ctx, share_id, reason):
    """Withdraw one quote link: /q/SHARE_ID answers 410 and its card is deleted."""
    from .services.abuse.actor import Actor

    if _quote_share_service(ctx).revoke(share_id, actor=Actor.cli(), reason=reason):
        click.echo(f"✓ Quote link {share_id} withdrawn.")
    else:
        click.echo(f"❌ No live quote link {share_id} (unknown, or already withdrawn).", err=True)
        ctx.exit(1)


@quote_share_group.command("list")
@click.option("--podcast-id", required=True, help="Podcast (index, slug, RSS URL or UUID).")
@click.option("--episode", "episode_slug", required=True, help="Episode slug.")
@click.option("--json", "json_output", is_flag=True, help="Emit a JSON array.")
@click.pass_context
@require_config
@log_command
def quote_share_list(ctx, podcast_id, episode_slug, json_output):
    """List an episode's quote links, with how often each was opened."""
    podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
    found = ctx.obj.repository.get_episode_by_slug(podcast.slug, episode_slug) if podcast else None
    if not found:
        click.echo("❌ Episode not found", err=True)
        ctx.exit(1)
    _podcast, episode = found
    rows = _quote_share_service(ctx).list_for_episode(str(episode.id))
    if json_output:
        click.echo(
            json.dumps(
                [
                    {
                        "id": row["id"],
                        "start_seconds": int(row["start_ms"]) // 1000,
                        "text": row["text"],
                        "opens": int(row["opens"] or 0),
                        "revoked": row["revoked_at"] is not None,
                        "revoked_reason": row["revoked_reason"],
                    }
                    for row in rows
                ]
            )
        )
        return
    if not rows:
        click.echo("No quote links for this episode yet.")
        return
    for row in rows:
        seconds = int(row["start_ms"]) // 1000
        state = f"withdrawn ({row['revoked_reason'] or 'no reason'})" if row["revoked_at"] is not None else "live"
        text = row["text"] if len(row["text"]) <= 70 else row["text"][:69] + "…"
        click.echo(
            f"{row['id']}  {seconds // 60}:{seconds % 60:02d}  opens {int(row['opens'] or 0):>4}  {state}  {text}"
        )


def _edition_service(ctx):
    """The weekly editions service for CLI commands (spec #121)."""
    from .repositories.factory import make_repositories
    from .services.edition_service import EditionService
    from .services.indexnow import IndexNow
    from .web.public_access import PublicVisibility

    obj = ctx.obj
    visibility = PublicVisibility(obj.repository, obj.entity_repository)
    abuse = obj.abuse
    return EditionService(
        make_repositories(obj.config).edition,
        podcast_service=obj.podcast_service,
        repository=obj.repository,
        entity_repository=obj.entity_repository,
        episode_is_public=lambda podcast, episode: visibility.episode_is_public(str(podcast.id), episode),
        quote_share_service=_quote_share_service(ctx),
        audit=abuse.audit if abuse else None,
        indexnow=IndexNow(obj.config),
    )


def _read_edition(ctx, path):
    from .core.editions import EditionFormatError, parse_edition

    try:
        # "-" reads stdin, so prod can take a file from the laptop:
        # ... | sudo docker exec -i thestill thestill edition publish -
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        return parse_edition(text)
    except EditionFormatError as exc:
        click.echo(f"❌ {path}: {exc}", err=True)
        ctx.exit(1)


def _echo_edition_check(result) -> None:
    from .core.editions import describe
    from .services.edition_service import REASONS

    for check in result.quotes:
        where, head = describe(check.ref)
        if check.ok:
            seconds = check.quote.start_ms // 1000
            found = f"{seconds // 60}:{seconds % 60:02d}"
            note = f"  (found at {found}, not near at=)" if check.far_from_hint else f"  at {found}"
            click.echo(f"✓ {where}  {check.quote.speaker.name}{note}: {head}")
        else:
            reason = REASONS.get(check.reason or "", check.reason)
            click.echo(f"✗ {where}  {reason} [{check.reason}]: {head}")


@main.group("edition")
def edition_group():
    """The weekly Who said what editions (spec #121): written by hand,
    every quote checked against the transcript before it is published."""


@edition_group.command("check")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, allow_dash=True))
@click.pass_context
@require_config
@log_command
def edition_check(ctx, path):
    """Check every quote in the edition at PATH; publishes nothing."""
    source = _read_edition(ctx, path)
    result = _edition_service(ctx).check(source)
    _echo_edition_check(result)
    failed = sum(1 for check in result.quotes if not check.ok)
    if failed:
        click.echo(f"❌ {failed} of {len(result.quotes)} quotes fail; fix them before publishing.", err=True)
        ctx.exit(1)
    click.echo(f"✓ All {len(result.quotes)} quotes check out. Publish with: thestill edition publish {path}")


@edition_group.command("publish")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, allow_dash=True))
@click.option("--dry-run", is_flag=True, help="Check only (the same as `edition check`).")
@click.pass_context
@require_config
@log_command
def edition_publish(ctx, path, dry_run):
    """Publish the edition at PATH, live at once, if every quote checks out.
    Publishing the same series and date again replaces it."""
    from .services.abuse.actor import Actor

    source = _read_edition(ctx, path)
    service = _edition_service(ctx)
    result = service.check(source) if dry_run else service.publish(source, actor=Actor.cli())
    _echo_edition_check(result)
    if not result.ok:
        click.echo("❌ Not published: fix the quotes marked ✗.", err=True)
        ctx.exit(1)
    if dry_run:
        click.echo("(dry run) Every quote checks out; nothing published.")
        return
    base = (ctx.obj.config.public_base_url or "").rstrip("/")
    click.echo(f"✓ Published {base}{source.path}")


@edition_group.command("withdraw")
@click.argument("series")
@click.argument("edition_date")
@click.option("--reason", required=True, help="Why it is withdrawn (kept in the audit log).")
@click.pass_context
@require_config
@log_command
def edition_withdraw(ctx, series, edition_date, reason):
    """Take the SERIES edition of EDITION_DATE (YYYY-MM-DD) off the site."""
    from .core.editions import parse_edition_date
    from .services.abuse.actor import Actor

    if parse_edition_date(edition_date) is None:
        click.echo(f"❌ {edition_date!r} is not a date (YYYY-MM-DD).", err=True)
        ctx.exit(1)

    if _edition_service(ctx).withdraw(series, edition_date, actor=Actor.cli(), reason=reason):
        click.echo(f"✓ Withdrew /who-said-what/{series}/{edition_date}")
    else:
        click.echo(f"❌ No published {series} edition of {edition_date}.", err=True)
        ctx.exit(1)


@edition_group.command("list")
@click.option("--json", "json_output", is_flag=True, help="Emit a JSON array.")
@click.pass_context
@require_config
@log_command
def edition_list(ctx, json_output):
    """Every edition, newest first, published or withdrawn."""
    rows = _edition_service(ctx).list_all()
    if json_output:
        click.echo(
            json.dumps(
                [
                    {
                        "series": row["series"],
                        "date": row["edition_date"],
                        "title": row["title"],
                        "status": row["status"],
                        "withdrawn_reason": row.get("withdrawn_reason"),
                    }
                    for row in rows
                ]
            )
        )
        return
    if not rows:
        click.echo("No editions yet.")
        return
    for row in rows:
        state = row["status"] if row["status"] == "published" else f"withdrawn ({row.get('withdrawn_reason')})"
        click.echo(f"{row['edition_date']}  {row['series']:<10} {state:<12} {row['title']}")


def _report_service(ctx):
    """Reader reports for CLI commands (spec #121 A3)."""
    from .repositories.factory import make_repositories
    from .services.report_service import ReportService
    from .web.public_access import PublicVisibility

    obj = ctx.obj
    visibility = PublicVisibility(obj.repository, obj.entity_repository)
    return ReportService(
        make_repositories(obj.config).report,
        repository=obj.repository,
        episode_is_public=lambda podcast, episode: visibility.episode_is_public(str(podcast.id), episode),
        audit=obj.abuse.audit if obj.abuse else None,
    )


@main.group("reports")
def reports_group():
    """Report a mistake (spec #121): readers' flags on public quotes."""


@reports_group.command("list")
@click.option("--status", type=click.Choice(["open", "fixed", "rejected", "duplicate"]), default=None)
@click.option("--limit", default=100, show_default=True)
@click.option("--json", "json_output", is_flag=True, help="Emit a JSON array.")
@click.pass_context
@require_config
@log_command
def reports_list(ctx, status, limit, json_output):
    """Reports, newest first. "same" counts open reports of that quote and reason."""
    rows = _report_service(ctx).list(status, limit)
    base = (ctx.obj.config.public_base_url or "").rstrip("/")
    if json_output:
        click.echo(
            json.dumps(
                [
                    {
                        "id": r["id"],
                        "status": r["status"],
                        "category": r["category"],
                        "created_at": str(r["created_at"]),
                        "same_open": int(r["same_open"] or 0),
                        "quote": r["context"].get("text"),
                        "speaker": r["context"].get("speaker_name"),
                        "where": f"{base}{r['context'].get('episode_path', '')}#t={r['anchor']['start_ms'] // 1000}",
                        "surface": r["anchor"].get("surface"),
                        "share_id": r["anchor"].get("share_id"),
                        "comment": r["comment"],
                        "resolution": (r.get("fix") or {}).get("note"),
                    }
                    for r in rows
                ]
            )
        )
        return
    if not rows:
        click.echo("No reports.")
        return
    for r in rows:
        seconds = r["anchor"]["start_ms"] // 1000
        text = r["context"].get("text") or ""
        text = text if len(text) <= 80 else text[:79] + "…"
        same = int(r["same_open"] or 0)
        click.echo(
            f"{r['id']}  {str(r['created_at'])[:16]}  {r['status']:<9} {r['category']:<15}"
            f"{f' ×{same}' if same > 1 else ''}"
        )
        click.echo(f"    “{text}” — {r['context'].get('speaker_name') or 'unnamed'}")
        click.echo(
            f"    {base}{r['context'].get('episode_path', '')}#t={seconds}  (seen on {r['anchor'].get('surface')})"
        )
        if r["comment"]:
            click.echo(f"    note: {r['comment']}")


@reports_group.command("resolve")
@click.argument("report_id")
@click.option("--status", required=True, type=click.Choice(["fixed", "rejected", "duplicate"]))
@click.option("--note", default=None, help="What was done, or why not (kept with the report, audited).")
@click.pass_context
@require_config
@log_command
def reports_resolve(ctx, report_id, status, note):
    """Close an open report: fixed (with transcript/entity/quote-share tools), rejected or duplicate."""
    from .services.abuse.actor import Actor

    if _report_service(ctx).resolve(report_id, status, actor=Actor.cli(), note=note):
        click.echo(f"✓ Report {report_id} {status}.")
    else:
        click.echo(f"❌ No open report {report_id}.", err=True)
        ctx.exit(1)


@main.group("sync-track")
def sync_track_group():
    """Sync tracks (spec #116): landmarks of the audio an episode was transcribed from."""


@sync_track_group.command("show")
@click.option("--episode-id", help="Episode UUID.")
@click.option("--podcast-id", help="Podcast UUID or slug (with --episode).")
@click.option("--episode", "episode_slug", help="Episode slug (with --podcast-id).")
@click.option("--json", "json_output", is_flag=True, help="Emit a single JSON object.")
@click.pass_context
@require_config
@log_command
def sync_track_show(ctx, episode_id, podcast_id, episode_slug, json_output):
    """Show one episode's sync track and whether the reader may use it."""
    repository = ctx.obj.repository
    if episode_id:
        found = repository.get_episode(episode_id)
    elif podcast_id and episode_slug:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        found = repository.get_episode_by_slug(podcast.slug, episode_slug) if podcast else None
    else:
        raise click.UsageError("Pass --episode-id, or --podcast-id with --episode.")
    if not found:
        click.echo("❌ Episode not found", err=True)
        ctx.exit(1)
    _podcast, episode = found

    config = ctx.obj.config
    service = _sync_track_service(ctx)
    record = service.current(episode.id)

    stamp = None
    if episode.clean_transcript_json_path:
        sidecar_key = config.path_manager.to_relative(
            config.path_manager.clean_transcript_file(episode.clean_transcript_json_path)
        )
        try:
            stamp = json.loads(config.file_storage.read_text(sidecar_key)).get("sync_track_generation")
        except FileNotFoundError:
            stamp = None

    info = {
        "episode_id": episode.id,
        "title": episode.title,
        "has_track": record is not None,
        "cleaned_transcript_stamp": stamp,
        "usable_by_reader": bool(record and stamp and record.generation == stamp),
    }
    if record is not None:
        track = service.load(record)
        minutes = max(track.duration_s / 60.0, 1e-9)
        info.update(
            {
                "generation": record.generation,
                "source": record.source,
                "path": record.path,
                "created_at": record.created_at.isoformat() if record.created_at else None,
                "audio_duration_s": round(track.duration_s, 3),
                "audio_bytes": track.audio_bytes,
                "frames": track.frame_count,
                "anchors": len(track.anchors),
                "anchors_per_minute": round(len(track.anchors) / minutes, 1),
                "base_spans": len(track.base_spans),
            }
        )

    if json_output:
        click.echo(json.dumps(info, ensure_ascii=False))
        return
    click.echo(f"{episode.title}")
    if record is None:
        click.echo("  no sync track")
    else:
        click.echo(f"  generation   {info['generation']} ({info['source']}, {info['created_at']})")
        click.echo(f"  audio        {info['audio_duration_s']} s, {info['audio_bytes']} bytes, {info['frames']} frames")
        click.echo(f"  anchors      {info['anchors']} ({info['anchors_per_minute']} per minute)")
        click.echo(f"  file         {info['path']}")
    click.echo(f"  cleaned transcript stamp  {stamp or 'none'}")
    click.echo(f"  usable by the reader      {'yes' if info['usable_by_reader'] else 'no'}")


@sync_track_group.command("backfill")
@click.option("--podcast-id", help="Only this podcast (UUID or slug).")
@click.option("--max-episodes", "-m", type=int, help="Stop after this many episodes were attempted.")
@click.option(
    "--stop-after-gone",
    type=int,
    default=20,
    show_default=True,
    help="Stop after this many episodes in a row whose audio Dalston no longer has (0 = never stop).",
)
@click.option(
    "--since-days",
    type=int,
    default=45,
    show_default=True,
    help="Only episodes transcribed within this many days (0 = no limit).",
)
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be built without fetching audio or writing.")
@click.pass_context
@require_config
@log_command
def sync_track_backfill(ctx, podcast_id, max_episodes, stop_after_gone, since_days, dry_run):
    """Build sync tracks for episodes transcribed before spec #116.

    Works for episodes transcribed through Dalston while Dalston still
    stores the job's audio: the track is cut from that audio, so nothing is
    re-transcribed. Most recently transcribed first (Dalston's retention
    runs from the job, not from the publication date); older jobs' audio is
    gone, so the run stops after a row of those. Episodes with a task in
    flight are skipped.
    """
    from collections import Counter

    from .services import sync_track_backfill as backfill

    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        podcasts = [podcast]
    else:
        podcasts = ctx.obj.repository.get_all()

    service = _sync_track_service(ctx)
    if not service.enabled and not dry_run:
        click.echo("❌ SYNC_TRACKS_ENABLED is false — nothing to do.", err=True)
        ctx.exit(1)

    # Order by when the raw transcript was written, i.e. by job age.
    config = ctx.obj.config
    cutoff = time.time() - since_days * 86400 if since_days else None
    candidates = []
    for podcast in podcasts:
        for episode in podcast.episodes:
            if not episode.raw_transcript_path:
                continue
            raw_key = config.path_manager.to_relative(
                config.path_manager.raw_transcript_file(episode.raw_transcript_path)
            )
            try:
                transcribed_at = config.file_storage.get_modified_time(raw_key)
            except FileNotFoundError:
                continue
            if cutoff is None or transcribed_at >= cutoff:
                candidates.append((transcribed_at, podcast, episode))
    candidates.sort(key=lambda item: item[0], reverse=True)
    queue_manager = make_queue_manager(config)

    counts: Counter = Counter()
    stamped = 0
    attempted = 0
    gone_in_a_row = 0
    for _transcribed_at, podcast, episode in candidates:
        result = backfill.backfill_episode(
            config, service, podcast, episode, dry_run=dry_run, queue_manager=queue_manager
        )
        counts[result.outcome] += 1
        stamped += int(result.stamped)
        if result.outcome in (backfill.HAS_TRACK, backfill.NO_TRANSCRIPT, backfill.NOT_DALSTON, backfill.BUSY):
            continue
        attempted += 1
        click.echo(f"  {result.outcome:<18} {podcast.slug}/{episode.slug}")
        gone_in_a_row = gone_in_a_row + 1 if result.outcome == backfill.AUDIO_GONE else 0
        if stop_after_gone and gone_in_a_row >= stop_after_gone:
            click.echo(f"Stopping: Dalston no longer has the audio of {gone_in_a_row} episodes in a row.")
            break
        if max_episodes and attempted >= max_episodes:
            break

    summary = ", ".join(f"{name} {count}" for name, count in sorted(counts.items())) or "nothing to do"
    stamp_verb = "would be stamped" if dry_run else "stamped"
    click.echo(f"✓ {summary}; cleaned transcripts {stamp_verb}: {stamped}")


@main.command("rebuild-entities")
@click.option("--podcast-id", help="Restrict to one podcast (UUID or slug).")
@click.option("--since", help="Only episodes published in this window (e.g. 30d, 24h, 2w).")
@click.option("--max-episodes", "-m", type=int, help="Cap the number of episodes processed.")
@click.option("--dry-run", "-d", is_flag=True, help="Report what would be rebuilt without writing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt for unscoped runs.")
@click.pass_context
@require_config
@log_command
def rebuild_entities(ctx, podcast_id, since, max_episodes, dry_run, yes):
    """Re-run entity extraction + resolution over a slice of the corpus.

    Use after upgrading GLiNER, extending entity types, or fixing
    extraction bugs. Wipes ``entity_mentions`` for matching episodes,
    resets ``entity_extraction_status`` to ``pending``, and enqueues an
    ``extract-entities`` task per episode — the worker re-runs the
    entity branch (extract → resolve → reindex) with normal retry/DLQ
    semantics. The user-facing pipeline state is untouched.

    Episodes without a JSON sidecar (legacy Markdown-only cleaning) are
    re-marked ``skipped_legacy`` by the handler; they're included in
    scope so the count in ``thestill status`` stays accurate.
    """
    from .core.queue_manager import QueueManager, TaskStage

    config = ctx.obj.config
    podcast_repo = ctx.obj.repository
    entity_repo = ctx.obj.entity_repository

    date_range = _date_range_from_since(since)

    if podcast_id:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        if not podcast:
            click.echo(f"❌ Podcast not found: {podcast_id}", err=True)
            ctx.exit(1)
        podcasts = [podcast]
    else:
        podcasts = podcast_repo.get_all()

    eligible: list = []
    for p in podcasts:
        for ep in p.episodes or []:
            if date_range is not None:
                pd = ep.pub_date
                if pd is None:
                    continue
                # ``_date_range_from_since`` is tz-aware UTC; coerce pub_date
                # (older rows persisted naive) so the compare can't raise.
                pd = ensure_utc(pd)
                if not (date_range[0] <= pd <= date_range[1]):
                    continue
            eligible.append((p, ep))

    if max_episodes:
        eligible = eligible[:max_episodes]

    click.echo(f"Eligible episodes: {len(eligible)}")
    if dry_run:
        for p, e in eligible[:20]:
            click.echo(f"  - {p.title} :: {e.title}")
        if len(eligible) > 20:
            click.echo(f"  … (+{len(eligible) - 20} more)")
        return

    if not eligible:
        click.echo("Nothing to do.")
        return

    if not podcast_id and not yes:
        # Unscoped runs touch the whole corpus — confirm interactively.
        if not click.confirm(
            f"This will wipe entity_mentions for {len(eligible)} episode(s) "
            f"and re-enqueue the entity branch. Proceed?",
            default=False,
        ):
            click.echo("Aborted.")
            return

    queue = make_queue_manager(config)
    enqueued = 0
    skipped_existing = 0
    for _p, ep in eligible:
        # Don't enqueue a duplicate if extract-entities is already pending
        # or processing — let the worker drain naturally first.
        if queue.has_pending_task(ep.id, TaskStage.EXTRACT_ENTITIES):
            skipped_existing += 1
            continue
        entity_repo.delete_mentions_for_episode(ep.id)
        podcast_repo.update_entity_extraction_status(episode_id=ep.id, status="pending")
        queue.add_task(ep.id, TaskStage.EXTRACT_ENTITIES)
        enqueued += 1

    click.echo(f"✓ rebuild-entities: {enqueued} enqueued, " f"{skipped_existing} skipped (already queued)")


# ---------------------------------------------------------------------------
# Spec #28 §1.9 — entity-layer query CLI peers (mirror of MCP §1.8 tools)
# ---------------------------------------------------------------------------


def _date_range_from_since(since: Optional[str]):
    """Convert ``--since 30d`` etc. to a closed (start, end) interval.

    Returns ``None`` when ``since`` is None, leaving downstream queries
    unscoped. Reuses ``parse_time_window`` so the syntax matches the
    existing CLI commands (``thestill refresh`` etc.).
    """
    if since is None:
        return None
    days = parse_time_window(since)
    end = now_utc()
    start = end - timedelta(days=days)
    return (start, end)


def _print_citation_rows(rows, *, json_output: bool, header: Optional[str] = None) -> None:
    """Pretty-print ``CitationRow``s as a TTY table or as JSON.

    Defaults to TTY because the user is normally running interactively;
    ``--json`` switches to a single-line-per-row machine format that
    pipes cleanly into ``jq``.
    """
    if json_output:
        for row in rows:
            click.echo(json.dumps(row.model_dump(mode="json"), default=str))
        return
    if header:
        click.echo(header)
    if not rows:
        click.echo("  (no results)")
        return
    for row in rows:
        ts = row.published_at.date().isoformat() if row.published_at else "????-??-??"
        speaker = row.speaker or "?"
        quote = row.quote.replace("\n", " ").strip()[:120]
        click.echo(
            f"  {ts}  {row.podcast_title[:25]:<25}  "
            f"{row.episode_title[:35]:<35}  "
            f"@{row.start_ms // 1000}s  "
            f"{speaker[:20]:<20}  «{quote}»"
        )


@main.command("find-mentions")
@click.argument("entity")
@click.option(
    "--type",
    "entity_type",
    type=click.Choice(["person", "company", "product", "topic"]),
    help="Disambiguation hint when multiple entities share a name.",
)
@click.option("--podcast-id", help="Restrict to one podcast (UUID or slug).")
@click.option("--since", help="Time window like 30d, 6m, 24h.")
@click.option("--role", type=click.Choice(["host", "guest", "mentioned", "self"]), help="Filter by role.")
@click.option("--limit", "-l", default=50, type=int, help="Max rows.")
@click.option("--json", "json_output", is_flag=True, help="Emit one JSON row per line.")
@click.pass_context
@require_config
@log_command
def find_mentions(ctx, entity, entity_type, podcast_id, since, role, limit, json_output):
    """Find every resolved mention of an ENTITY across the corpus.

    ENTITY is matched against canonical id, canonical_name, then alias.
    Output is citation-shaped: timestamp, podcast, episode, speaker,
    quote excerpt. Same data as the MCP ``find_mentions`` tool.
    """
    from .search.citation import build_citation_rows

    repo = ctx.obj.entity_repository
    matched = repo.find_entity_by_name(entity, entity_type=entity_type)
    if matched is None:
        click.echo(f"❌ No entity matched {entity!r}", err=True)
        ctx.exit(1)

    contexts = repo.find_mentions(
        entity_id=matched.id,
        podcast_id=podcast_id,
        date_range=_date_range_from_since(since),
        role=role,
        limit=limit,
    )
    rows = build_citation_rows(contexts, base_url=ctx.obj.config.public_base_url)
    _print_citation_rows(
        rows,
        json_output=json_output,
        header=(
            f"Resolved entity: {matched.id} ({matched.canonical_name}) "
            f"qid={matched.wikidata_qid or '—'}\n"
            f"{len(rows)} mention(s):"
        ),
    )


@main.command("quotes-by")
@click.argument("speaker")
@click.option("--topic", help="Optional topic name or entity id (intersect).")
@click.option("--podcast-id", help="Restrict to one podcast.")
@click.option("--since", help="Time window like 30d.")
@click.option("--limit", "-l", default=50, type=int, help="Max rows.")
@click.option("--json", "json_output", is_flag=True, help="Emit one JSON row per line.")
@click.pass_context
@require_config
@log_command
def quotes_by(ctx, speaker, topic, podcast_id, since, limit, json_output):
    """List resolved mentions where SPEAKER said something.

    SPEAKER is matched as a case-insensitive substring against the
    diarised label. Optional ``--topic`` intersects on episodes that
    also mention the topic. Same data as the MCP ``list_quotes_by``
    tool.
    """
    from .search.citation import build_citation_rows

    repo = ctx.obj.entity_repository
    topic_id = None
    if topic:
        topic_entity = repo.find_entity_by_name(topic)
        if topic_entity is None:
            click.echo(f"❌ No topic matched {topic!r}", err=True)
            ctx.exit(1)
        topic_id = topic_entity.id

    contexts = repo.list_mentions_by_speaker(
        speaker=speaker,
        topic_entity_id=topic_id,
        podcast_id=podcast_id,
        date_range=_date_range_from_since(since),
        limit=limit,
    )
    rows = build_citation_rows(contexts, base_url=ctx.obj.config.public_base_url)
    header = f"{len(rows)} mention(s) by speaker matching {speaker!r}"
    if topic_id:
        header += f" intersected with {topic_id!r}"
    _print_citation_rows(rows, json_output=json_output, header=header + ":")


@main.command("search")
@click.argument("query")
@click.option(
    "--mode",
    type=click.Choice(["lexical", "semantic", "hybrid"]),
    default="hybrid",
    show_default=True,
    help="Backend strategy. Hybrid is the LLM-friendly default.",
)
@click.option("--limit", "-l", default=10, type=int, help="Max rows.")
@click.option("--podcast-id", help="Restrict to one podcast (UUID or slug).")
@click.option("--since", help="Time window like 30d, 6m, 24h. Sets date_from.")
@click.option(
    "--has-entity",
    "has_entity",
    multiple=True,
    help="Entity id (e.g. person:elon-musk) that must appear in the episode. Repeatable.",
)
@click.option("--json", "json_output", is_flag=True, help="Emit one JSON row per line.")
@click.pass_context
@require_config
@log_command
def search(ctx, query, mode, limit, podcast_id, since, has_entity, json_output):
    """Lexical, semantic, or hybrid search over the corpus.

    Mirrors the MCP ``search_corpus`` tool and ``GET /api/search/corpus``.
    QUERY supports the same operator syntax as the MCP tool — quoted
    phrases, ``-term`` exclusion, ``speaker:foo`` for diarised filters.
    """
    from .models.entities import CitationRow
    from .search.base import SearchFilters, SearchMode
    from .search.citation import search_citations

    backend = ctx.obj.search_backend
    if backend is None:
        click.echo("❌ Search backend not initialised (install thestill[entities]?)", err=True)
        ctx.exit(1)

    # Slug → UUID convenience: ``thestill search --podcast-id my-show``
    # is friendlier than copy-pasting the UUID. Accept either by trying
    # slug-lookup first and falling back to the raw value.
    resolved_podcast_id = podcast_id
    if podcast_id:
        podcast = ctx.obj.repository.get_by_slug(podcast_id)
        if podcast is not None:
            resolved_podcast_id = podcast.id

    date_from = None
    if since:
        days = parse_time_window(since)
        date_from = (now_utc() - timedelta(days=days)).isoformat()

    filters = SearchFilters(
        podcast_id=resolved_podcast_id,
        date_from=date_from,
        date_to=None,
        has_entity=tuple(has_entity or ()),
    )
    hits = backend.search(query, mode=SearchMode(mode), limit=limit, filters=filters)
    citations = search_citations(hits, repository=ctx.obj.repository, base_url=ctx.obj.config.public_base_url)
    rows = [CitationRow(**c) for c in citations]
    header = f"{len(rows)} hit(s) for {query!r} (mode={mode}):"
    _print_citation_rows(rows, json_output=json_output, header=header)


@main.group("transcript")
def transcript_group():
    """The transcript editor's op log, from the shell (spec #110)."""


def _transcript_service(ctx):
    """The editor service; the CLI is the operator (``Actor.cli``)."""
    from .core.facts_manager import FactsManager
    from .services.transcript_edit_service import TranscriptEditService

    return TranscriptEditService(
        repository=ctx.obj.repository,
        edits=ctx.obj.transcript_edit_repository,
        entities=ctx.obj.entity_repository,
        queue_manager=make_queue_manager(ctx.obj.config),
        config=ctx.obj.config,
        path_manager=ctx.obj.path_manager,
        file_storage=ctx.obj.config.file_storage,
        audit=ctx.obj.abuse.audit if ctx.obj.abuse else None,
        facts_manager=FactsManager(ctx.obj.path_manager),
    )


def _transcript_episode(ctx, episode_id, podcast_id, episode_slug):
    """Resolve ``--episode-id`` or ``--podcast-id`` + ``--episode`` like ``reprocess``."""
    repository = ctx.obj.repository
    if episode_id:
        found = repository.get_episode(episode_id)
    elif podcast_id and episode_slug:
        podcast = ctx.obj.podcast_service.get_podcast(podcast_id)
        found = repository.get_episode_by_slug(podcast.slug, episode_slug) if podcast else None
    else:
        raise click.UsageError("Pass --episode-id, or --podcast-id with --episode.")
    if not found:
        click.echo("❌ Episode not found", err=True)
        ctx.exit(1)
    return found


def _transcript_episode_options(f):
    f = click.option("--episode", "episode_slug", help="Episode slug (with --podcast-id).")(f)
    f = click.option("--podcast-id", help="Podcast UUID or slug (with --episode).")(f)
    f = click.option("--episode-id", help="Episode UUID.")(f)
    return f


def _run_transcript_action(ctx, action):
    """Run ``action(service)``; a refusal exits 1 with its message."""
    from .services.transcript_edit_service import TranscriptEditError

    try:
        return action(_transcript_service(ctx))
    except TranscriptEditError as exc:
        click.echo(f"❌ {exc}", err=True)
        ctx.exit(1)


@transcript_group.command("edits")
@_transcript_episode_options
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
@click.pass_context
@require_config
@log_command
def transcript_edits(ctx, episode_id, podcast_id, episode_slug, json_output):
    """List an episode's edits with each one's status, plus its speaker labels."""
    _podcast, episode = _transcript_episode(ctx, episode_id, podcast_id, episode_slug)
    state = _run_transcript_action(ctx, lambda service: service.get_state(episode.id))
    effective = state.effective
    applied = {e.id for e in effective.applied}
    conflicts = {c.edit_id: c for c in effective.conflicts}
    rows = []
    for edit in effective.edits:
        if edit.op == "revert":
            status = "revert"
        elif edit.id in effective.reverted_ids:
            status = "reverted"
        elif edit.id in applied:
            status = "applied"
        else:
            status = f"conflict:{conflicts[edit.id].reason}" if edit.id in conflicts else "conflict"
        rows.append(
            {
                "seq": edit.seq,
                "id": edit.id,
                "op": edit.op,
                "status": status,
                "anchor": edit.anchor,
                "args": edit.args,
                "actor": edit.actor_kind,
                "created_at": edit.created_at.isoformat(),
            }
        )
    speakers = [
        {"label": s.label, "name": s.name, "entity_id": s.entity_id, "segments": len(s.segment_ids)}
        for s in effective.speakers
    ]
    if json_output:
        click.echo(
            json.dumps(
                {
                    "episode_id": episode.id,
                    "last_seq": effective.last_seq,
                    "busy": state.busy,
                    "summary_stale_edits": state.summary_stale_edits,
                    "edits": rows,
                    "speakers": speakers,
                },
                indent=2,
            )
        )
        return
    click.echo(f"{episode.title} — {len(rows)} edit(s), last seq {effective.last_seq}")
    for row in rows:
        click.echo(f"  #{row['seq']:<4} {row['op']:<22} {row['status']:<18} {row['id']}")
    click.echo("Speakers:")
    for s in speakers:
        name = s["name"] or "(unnamed)"
        entity = f" → {s['entity_id']}" if s["entity_id"] else ""
        click.echo(f"  {s['label']:<12} {name}{entity} ({s['segments']} segments)")
    if state.summary_stale_edits:
        click.echo(f"Summary predates {state.summary_stale_edits} edit(s); reprocess --from summarize to refresh it.")


@transcript_group.command("conflicts")
@click.option("--podcast-id", help="Restrict to one podcast (UUID or slug).")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
@click.pass_context
@require_config
@log_command
def transcript_conflicts(ctx, podcast_id, json_output):
    """Edits that no longer apply after a re-clean or re-transcribe."""
    rows = _run_transcript_action(ctx, lambda service: service.conflicts(podcast_id=podcast_id))
    if json_output:
        click.echo(json.dumps([row.__dict__ for row in rows], indent=2))
        return
    if not rows:
        click.echo("No conflicts.")
        return
    for row in rows:
        click.echo(f"{row.podcast_title} :: {row.episode_title} ({row.episode_id})")
        for conflict in row.conflicts:
            click.echo(f"  #{conflict['seq']:<4} {conflict['op']:<22} {conflict['reason']}")


@transcript_group.command("revert")
@click.option("--edit", "edit_id", help="Revert this one edit (a new revert row).")
@click.option("--by", "by_email", help="Revert every live edit by this user's email…")
@click.option("--since", help="…written at or after this ISO-8601 instant (with --by).")
@click.option("--reason", default=None, help="Why (recorded in the audit log for --by).")
@click.pass_context
@require_config
@log_command
def transcript_revert(ctx, edit_id, by_email, since, reason):
    """Undo one edit, or every edit one user made since an instant."""
    from datetime import datetime

    from .services.abuse.actor import Actor

    if edit_id and not by_email:
        edit = ctx.obj.transcript_edit_repository.get(edit_id)
        if edit is None:
            click.echo(f"❌ No edit {edit_id}", err=True)
            ctx.exit(1)
        result = _run_transcript_action(
            ctx,
            lambda service: service.revert(
                edit.episode_id,
                edit_id,
                actor=Actor.cli(),
                session_id=f"cli-{edit_id[:8]}",
                base_seq=ctx.obj.transcript_edit_repository.last_seq(edit.episode_id),
            ),
        )
        click.echo(f"✓ Reverted {edit.op} #{edit.seq} (new seq {result.last_seq})")
        return
    if by_email and since:
        user = ctx.obj.auth_service.user_repository.get_by_email(by_email)
        if user is None:
            click.echo(f"❌ No user {by_email}", err=True)
            ctx.exit(1)
        try:
            since_at = datetime.fromisoformat(since)
        except ValueError as exc:
            raise click.UsageError(f"--since must be ISO-8601: {exc}") from exc
        if since_at.tzinfo is None:
            raise click.UsageError("--since needs a timezone offset, e.g. 2026-11-02T08:00:00+00:00")
        reverted = _run_transcript_action(
            ctx, lambda service: service.revert_by_actor(user.id, since=since_at, actor=Actor.cli(), reason=reason)
        )
        click.echo(f"✓ Reverted {reverted} edit(s) by {by_email} since {since}")
        return
    raise click.UsageError("Pass --edit <id>, or --by <email> with --since <ISO-8601>.")


@transcript_group.command("speaker-stats")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
@click.pass_context
@require_config
@log_command
def transcript_speaker_stats(ctx, json_output):
    """The unnamed-speaker share across episodes with a segmented transcript."""
    stats = _run_transcript_action(ctx, lambda service: service.speaker_stats())
    if json_output:
        click.echo(json.dumps(stats.__dict__, indent=2))
        return
    share = (stats.episodes_with_unnamed / stats.episodes * 100) if stats.episodes else 0.0
    click.echo(f"Episodes with a segmented transcript: {stats.episodes}")
    click.echo(f"  with an unnamed content speaker:    {stats.episodes_with_unnamed} ({share:.1f}%)")
    click.echo(f"  unnamed content segments:           {stats.unnamed_segments}")
    click.echo(f"  edited episodes:                    {stats.edited_episodes}")


@transcript_group.command("rename-speaker")
@_transcript_episode_options
@click.option("--label", required=True, help="Diarization label, e.g. SPEAKER_02.")
@click.option("--name", required=True, help="The speaker's name.")
@click.option("--entity-id", default=None, help="Person entity to link, e.g. person:jane-doe.")
@click.option("--no-refresh", is_flag=True, help="Don't queue the entity refresh afterwards.")
@click.pass_context
@require_config
@log_command
def transcript_rename_speaker(ctx, episode_id, podcast_id, episode_slug, label, name, entity_id, no_refresh):
    """Name a diarization label across the whole episode, without an LLM call."""
    from .services.abuse.actor import Actor

    _podcast, episode = _transcript_episode(ctx, episode_id, podcast_id, episode_slug)
    session_id = f"cli-{episode.id[:8]}"

    def rename(service):
        base_seq = ctx.obj.transcript_edit_repository.last_seq(episode.id)
        result = service.apply(
            episode.id,
            actor=Actor.cli(),
            session_id=session_id,
            base_seq=base_seq,
            ops=[
                {
                    "op": "speaker.rename_label",
                    "anchor": {"label": label},
                    "args": {"name": name, "entity_id": entity_id},
                }
            ],
        )
        finish = None if no_refresh else service.finish(episode.id, actor=Actor.cli(), session_id=session_id)
        return result, finish

    result, finish = _run_transcript_action(ctx, rename)
    click.echo(f"✓ {label} → {name} on {episode.title} (seq {result.last_seq})")
    if finish is not None:
        click.echo(f"  entity refresh {finish.refresh}" + (f" (task {finish.task_id})" if finish.task_id else ""))


@transcript_group.command("refresh")
@_transcript_episode_options
@click.pass_context
@require_config
@log_command
def transcript_refresh(ctx, episode_id, podcast_id, episode_slug):
    """Queue the entity refresh (spec #106 --from entities) for an edited episode now."""
    from .services.abuse.actor import Actor

    _podcast, episode = _transcript_episode(ctx, episode_id, podcast_id, episode_slug)
    finish = _run_transcript_action(
        ctx, lambda service: service.finish(episode.id, actor=Actor.cli(), session_id=f"cli-{episode.id[:8]}")
    )
    click.echo(f"✓ refresh {finish.refresh}" + (f" (task {finish.task_id})" if finish.task_id else ""))


@main.group("entity")
def entity_group():
    """Inspect or manually adjust the entities table."""


@entity_group.command("get")
@click.argument("id_or_name")
@click.option(
    "--type",
    "entity_type",
    type=click.Choice(["person", "company", "product", "topic"]),
)
@click.option("--json", "json_output", is_flag=True, help="Emit a single JSON object.")
@click.pass_context
@require_config
@log_command
def entity_get(ctx, id_or_name, entity_type, json_output):
    """Show an entity record + its mention count + cooccurring entities.

    ID_OR_NAME is resolved as canonical id, then canonical name, then
    alias. Mirrors the MCP ``get_entity`` tool.
    """
    repo = ctx.obj.entity_repository
    matched = repo.find_entity_by_name(id_or_name, entity_type=entity_type)
    if matched is None:
        click.echo(f"❌ No entity matched {id_or_name!r}", err=True)
        ctx.exit(1)

    summary = repo.get_entity_summary(matched.id)
    if summary is None:
        click.echo("❌ Entity disappeared mid-query", err=True)
        ctx.exit(1)

    if json_output:
        payload = {
            "entity": {
                "id": summary["entity"].id,
                "type": summary["entity"].type.value,
                "canonical_name": summary["entity"].canonical_name,
                "wikidata_qid": summary["entity"].wikidata_qid,
                "aliases": summary["entity"].aliases,
                "description": summary["entity"].description,
            },
            "mention_count": summary["mention_count"],
            "cooccurring": [
                {
                    "id": c["entity"].id,
                    "canonical_name": c["entity"].canonical_name,
                    "episode_count": c["episode_count"],
                }
                for c in summary["cooccurring"]
            ],
            "recent_mentions": [
                {
                    "episode_id": ctx_.episode_id,
                    "episode_title": ctx_.episode_title,
                    "start_ms": ctx_.mention.start_ms,
                    "speaker": ctx_.mention.speaker,
                }
                for ctx_ in summary["recent_mentions"][:5]
            ],
        }
        click.echo(json.dumps(payload, indent=2, default=str))
        return

    e = summary["entity"]
    click.echo(f"id:             {e.id}")
    click.echo(f"type:           {e.type.value}")
    click.echo(f"canonical_name: {e.canonical_name}")
    click.echo(f"wikidata_qid:   {e.wikidata_qid or '—'}")
    if e.aliases:
        click.echo(f"aliases:        {', '.join(e.aliases)}")
    if e.description:
        click.echo(f"description:    {e.description[:120]}")
    click.echo(f"mention_count:  {summary['mention_count']}")
    if summary["cooccurring"]:
        click.echo("\nTop co-occurring:")
        for c in summary["cooccurring"][:10]:
            click.echo(f"  {c['episode_count']:>3}× {c['entity'].id}")
    if summary["recent_mentions"]:
        click.echo(f"\nRecent mentions (top {min(5, len(summary['recent_mentions']))}):")
        for mc in summary["recent_mentions"][:5]:
            ts = mc.episode_pub_date.date().isoformat() if mc.episode_pub_date else "????"
            click.echo(
                f"  {ts}  {mc.podcast_title[:25]:<25}  "
                f"@{mc.mention.start_ms // 1000}s  "
                f"{mc.mention.surface_form}"
            )


def _entity_curation(ctx):
    """The admin curation service; the CLI is the operator (``Actor.cli``)."""
    from .services.entity_curation import EntityCurationService

    return EntityCurationService(
        ctx.obj.entity_repository, ctx.obj.abuse.audit, link_decisions=ctx.obj.link_decision_repository
    )


def _podcast_curation(ctx):
    """The audited show-settings service; the CLI is the operator."""
    from .services.podcast_curation import PodcastCurationService

    return PodcastCurationService(ctx.obj.repository, ctx.obj.abuse.audit)


def _curate(ctx, action, *, service=None):
    """Run ``action(service, actor)`` on an audited curation service (the
    entity one unless ``service`` is given); a refused action exits 1 with
    its message. Every curation write goes through here, so it is audited."""
    from .services.abuse.actor import Actor
    from .services.abuse.errors import AdminActionError

    try:
        return action(service or _entity_curation(ctx), Actor.cli())
    except AdminActionError as exc:
        click.echo(f"❌ {exc}", err=True)
        ctx.exit(1)


@entity_group.command("merge")
@click.argument("keeper")
@click.argument("loser")
@click.option("--dry-run", "-d", is_flag=True, help="Report without writing.")
@click.option("--reason", default=None, help="Recorded in the admin audit log.")
@click.option(
    "--no-alias",
    is_flag=True,
    help="Do not keep LOSER's name as an alias of KEEPER (for a name that is not a name of the thing).",
)
@click.pass_context
@require_config
@log_command
def entity_merge(ctx, keeper, loser, dry_run, reason, no_alias):
    """Move everything that refers to LOSER onto KEEPER and delete LOSER.

    For two rows that are one thing. Both are entity ids
    (``"{type}:{slug}"``) of the same type; mentions, overrides, host /
    recurring / guest lists and mention candidates all move. Use
    ``entity move-mentions`` or ``entity split`` when they are different
    things.

    LOSER's name stays as an alias of KEEPER when it resembles KEEPER's
    name, so a facts file or a transcript that still uses it finds KEEPER
    instead of creating LOSER again. A name that does not resemble it, and
    LOSER's own aliases, are listed and not carried over; add the right
    ones with ``thestill entity-alias-add``.
    """
    result = _curate(
        ctx,
        lambda svc, actor: svc.merge(
            keeper, loser, actor=actor, reason=reason, dry_run=dry_run, keep_name=not no_alias
        ),
    )
    dropped = ", ".join(repr(a) for a in result.dropped_aliases)
    if dry_run:
        click.echo(f"  [dry-run] would repoint every reference {result.loser_id!r} → {result.keeper_id!r}")
        if result.alias_added:
            click.echo(f"  [dry-run] would keep {result.alias_added!r} as an alias of {result.keeper_id!r}")
        if result.alias_skipped:
            click.echo(f"  [dry-run] would not keep {result.alias_skipped!r}: it does not resemble the keeper's name")
        if dropped:
            click.echo(f"  [dry-run] would drop {result.loser_id!r}'s aliases: {dropped}")
        click.echo(f"  [dry-run] would delete {result.loser_id!r}")
        click.echo("\n🎉 1 would merge (dry-run)")
        return
    moved = ", ".join(f"{kind} {count}" for kind, count in result.moved.items() if count) or "nothing"
    click.echo(f"✓ moved {moved}; {result.loser_id} deleted")
    if result.alias_added:
        click.echo(f"✓ {result.alias_added!r} is now an alias of {result.keeper_id}")
    if result.alias_skipped:
        click.echo(
            f"⚠ {result.alias_skipped!r} was not kept as an alias: it does not resemble the keeper's name, so "
            "clean-aliases would remove it and unlink its mentions. If it is a real name of "
            f"{result.keeper_id}, run: thestill entity-alias-add {result.keeper_id} {result.alias_skipped!r} "
            "and add it to the alias allowlist."
        )
    if dropped:
        click.echo(f"⚠ aliases not carried over: {dropped} (thestill entity-alias-add {result.keeper_id} <alias>)")
    click.echo("\n🎉 1 merged")


@entity_group.command("move-mentions")
@click.argument("from_entity_id")
@click.argument("to_entity_id")
@click.argument("mention_ids", nargs=-1, type=int, required=True)
@click.option("--delete-emptied", is_flag=True, help="Delete FROM once nothing refers to it.")
@click.option("--reason", default=None, help="Recorded in the admin audit log.")
@click.pass_context
@require_config
@log_command
def entity_move_mentions(ctx, from_entity_id, to_entity_id, mention_ids, delete_emptied, reason):
    """Point chosen MENTION_IDS of FROM_ENTITY_ID at TO_ENTITY_ID.

    For one name used for two things. Only mentions that currently point
    at FROM_ENTITY_ID move.
    """
    result = _curate(
        ctx,
        lambda svc, actor: svc.move_mentions(
            list(mention_ids),
            from_entity_id=from_entity_id,
            to_entity_id=to_entity_id,
            actor=actor,
            delete_emptied=delete_emptied,
            reason=reason,
        ),
    )
    click.echo(f"✓ {result.moved} of {len(mention_ids)} mention(s) moved to {result.to_entity_id}")
    for entity_id in result.deleted:
        click.echo(f"  {entity_id} deleted (nothing referred to it)")


@entity_group.command("split")
@click.argument("from_entity_id")
@click.option("--name", required=True, help="Canonical name of the new entity.")
@click.option("--type", "entity_type", required=True, type=click.Choice(["person", "company", "product", "topic"]))
@click.option("--qid", default=None, help="Wikidata id of the new entity (e.g. Q18637676).")
@click.option("--description", default=None)
@click.option("--id", "entity_id", default=None, help="Explicit id (default: derived from type and name).")
@click.option("--mention", "mention_ids", multiple=True, type=int, help="Move only these mentions (repeatable).")
@click.option("--keep-emptied", is_flag=True, help="Keep FROM even when nothing refers to it any more.")
@click.option("--reason", default=None, help="Recorded in the admin audit log.")
@click.pass_context
@require_config
@log_command
def entity_split(
    ctx, from_entity_id, name, entity_type, qid, description, entity_id, mention_ids, keep_emptied, reason
):
    """Create a new entity and move FROM_ENTITY_ID's mentions to it.

    Without ``--mention`` everything that refers to FROM moves (a
    wrongly typed or wrongly linked row); with it, only those mentions.
    FROM is deleted once nothing refers to it.
    """
    from .models.entities import EntityType

    result = _curate(
        ctx,
        lambda svc, actor: svc.split(
            name=name,
            entity_type=EntityType(entity_type),
            from_entity_id=from_entity_id,
            actor=actor,
            qid=qid,
            description=description,
            entity_id=entity_id,
            mention_ids=list(mention_ids) or None,
            delete_emptied=not keep_emptied,
            reason=reason,
        ),
    )
    click.echo(f"✓ {result.entity.id} created; {result.moved} mention(s) moved from {from_entity_id}")
    for deleted in result.deleted:
        click.echo(f"  {deleted} deleted (nothing referred to it)")


@entity_group.command("set-type")
@click.argument("entity_id")
@click.argument("entity_type", type=click.Choice(["person", "company", "product", "topic"]))
@click.option("--reason", default=None, help="Recorded in the admin audit log.")
@click.pass_context
@require_config
@log_command
def entity_set_type(ctx, entity_id, entity_type, reason):
    """Move ENTITY_ID to another type in place; the id and mentions stay.

    A row still linked to Wikidata can be moved back by the resolver or the
    next ``backfill-entity-types``. When the link is the mistake, follow
    with ``entity relink ENTITY_ID none``, which also refuses the old item.
    """
    from .models.entities import EntityType

    result = _curate(
        ctx, lambda svc, actor: svc.set_type(entity_id, EntityType(entity_type), actor=actor, reason=reason)
    )
    click.echo(f"✓ {result.entity_id}: {result.old_type} → {result.new_type}")


@entity_group.command("relink")
@click.argument("entity_id")
@click.argument("qid")
@click.option("--description", default=None, help="Description for the new link (else cleared).")
@click.option("--keep-old-qid", is_flag=True, help="Do not blacklist the entity's names for the old QID.")
@click.option("--reason", default=None, help="Recorded in the admin audit log.")
@click.pass_context
@require_config
@log_command
def entity_relink(ctx, entity_id, qid, description, keep_old_qid, reason):
    """Point ENTITY_ID at the right Wikidata item QID (``none`` unlinks).

    Drops the description, P31 classes, image and facts that came from the
    old item (run ``enrich-entities --entity-id ENTITY_ID --force`` after)
    and blacklists the entity's names for the old QID.
    """
    new_qid = None if qid.lower() == "none" else qid
    result = _curate(
        ctx,
        lambda svc, actor: svc.relink(
            entity_id, new_qid, actor=actor, description=description, blacklist_old=not keep_old_qid, reason=reason
        ),
    )
    click.echo(f"✓ {result.entity_id}: {result.old_qid or '—'} → {result.new_qid or '—'}")
    if result.blacklisted:
        click.echo(f"  blacklisted for {result.old_qid}: {', '.join(repr(s) for s in result.blacklisted)}")


@entity_group.command("prune-orphans")
@click.option("--apply", is_flag=True, help="Delete the orphans (default: report only).")
@click.option("--show", type=int, default=20, show_default=True, help="How many ids to list.")
@click.pass_context
@require_config
@log_command
def entity_prune_orphans(ctx, apply, show):
    """Delete entity rows nothing refers to.

    An orphan has no mention, no Wikidata QID, no aliases, no enrichment
    and no override, is not hidden, and is no host, recurring voice, guest
    or mention candidate. Older resolver runs stored one for every
    unresolvable name, and an empty row can take a re-typed entity's public
    URL. Reports by default; ``--apply`` deletes.
    """
    from collections import Counter

    result = _curate(ctx, lambda svc, actor: svc.prune_orphans(actor=actor, apply=apply))
    orphans = result.orphans
    by_type = Counter(entity_id.split(":", 1)[0] for entity_id in orphans)
    summary = ", ".join(f"{kind} {count}" for kind, count in sorted(by_type.items())) or "none"
    click.echo(f"{len(orphans)} orphan entit{'y' if len(orphans) == 1 else 'ies'} ({summary})")
    for entity_id in orphans[:show]:
        click.echo(f"  {entity_id}")
    if len(orphans) > show:
        click.echo(f"  … and {len(orphans) - show} more")
    if not result.applied:
        if orphans:
            click.echo("\nReport only. Re-run with --apply to delete them.")
        return
    kept = len(orphans) - result.deleted
    click.echo(
        f"\n✓ {result.deleted} deleted"
        + (f" ({kept} gained a reference since the listing and were kept)" if kept else "")
    )


@entity_group.command("backfill-redirects")
@click.option("--apply", is_flag=True, help="Record the redirects (default: report only).")
@click.option("--show", type=int, default=20, show_default=True, help="How many to list.")
@click.pass_context
@require_config
@log_command
def entity_backfill_redirects(ctx, apply, show):
    """301s for entities merged before merges recorded a redirect.

    A merge deletes the loser, so its public URL answered 404. Merges now
    record where the loser went; this recovers the ones made earlier from
    the ``entity.merge`` audit entries (oldest first, so chains end at the
    last keeper). A loser id that exists again is skipped. Reports by
    default; ``--apply`` writes.
    """
    result = _curate(ctx, lambda svc, actor: svc.backfill_merge_redirects(actor=actor, apply=apply))
    click.echo(f"{len(result.redirects)} merged entit{'y' if len(result.redirects) == 1 else 'ies'} to redirect")
    for loser, keeper in result.redirects[:show]:
        click.echo(f"  {loser} → {keeper}")
    if len(result.redirects) > show:
        click.echo(f"  … and {len(result.redirects) - show} more")
    if result.recreated:
        click.echo(f"{len(result.recreated)} skipped: the loser id exists again ({', '.join(result.recreated[:5])})")
    if not result.applied:
        if result.redirects:
            click.echo("\nReport only. Re-run with --apply to record them.")
        return
    click.echo(f"\n✓ {len(result.redirects)} recorded")


# ---------------------------------------------------------------------------
# Spec #28 §1.13 — host / guest / recurring anchor metadata + override layer
# ---------------------------------------------------------------------------


@main.group("podcast")
def podcast_group():
    """Per-podcast metadata for the entity layer (hosts, recurring voices)."""


@podcast_group.command("set-hosts")
@click.argument("podcast_id")
@click.argument("entity_ids", nargs=-1, required=True)
@click.pass_context
@require_config
@log_command
def podcast_set_hosts(ctx, podcast_id, entity_ids):
    """Pin the canonical host(s) of a podcast.

    The extractor's anchor pass uses this list to short-circuit
    resolution for host name mentions in the body text.
    """
    _curate(ctx, lambda svc, actor: svc.pin_hosts(podcast_id, entity_ids, actor=actor))
    click.echo(f"✓ {podcast_id}: hosts = {', '.join(entity_ids)}")


@podcast_group.command("set-recurring")
@click.argument("podcast_id")
@click.argument("entity_ids", nargs=-1, required=True)
@click.pass_context
@require_config
@log_command
def podcast_set_recurring(ctx, podcast_id, entity_ids):
    """Pin recurring voices (regular co-hosts who aren't the lead host)."""
    _curate(ctx, lambda svc, actor: svc.pin_recurring(podcast_id, entity_ids, actor=actor))
    click.echo(f"✓ {podcast_id}: recurring = {', '.join(entity_ids)}")


@podcast_group.command("detect-hosts")
@click.argument("podcast_id")
@click.option("--limit", default=5, show_default=True, help="Top-N speaker labels to propose.")
@click.pass_context
@require_config
@log_command
def podcast_detect_hosts(ctx, podcast_id, limit):
    """Propose hosts by speaker frequency across all episodes of a podcast.

    Read-only — prints a ranked table the operator inspects, then
    follows up with ``set-hosts``. The function only sees mentions
    that already have a ``speaker`` value, so it works best after at
    least one extraction pass has run on this podcast.
    """
    repo = ctx.obj.entity_repository
    rows = repo.detect_top_speakers(podcast_id, limit=limit)
    if not rows:
        click.echo(
            f"No speaker data for {podcast_id} yet — re-extract its entities with "
            f"`thestill rebuild-entities --podcast-id {podcast_id}` first."
        )
        return
    click.echo(f"Top {len(rows)} speakers for {podcast_id}:")
    click.echo(f"  {'rank':>4}  {'segments':>9}  speaker")
    for rank, (speaker, count) in enumerate(rows, 1):
        click.echo(f"  {rank:>4}  {count:>9}  {speaker}")
    click.echo("\nFollow up with: thestill podcast set-hosts <podcast_id> <entity_id> ...")


@main.group("episode")
def episode_group():
    """Per-episode metadata (guests) and episode repair."""


@episode_group.command("fold-import-twins")
@click.option("--podcast-id", default=None, help="Restrict to one podcast (uuid).")
@click.option("--apply", is_flag=True, help="Fold the twins (default: report only).")
@click.pass_context
@require_config
@log_command
def episode_fold_import_twins(ctx, podcast_id, apply):
    """Fold feed rows an import duplicated into the import's row.

    An import that missed the show's existing feed episode (the host had
    moved the file since Apple indexed it) inserted a second row with the
    same slug and processed that one, so the episode page served the
    unprocessed feed row. For each pair with matching publish dates whose
    feed row is untouched, the feed row's inbox, progress and view rows and
    its feed links move to the import's row, the feed row is deleted, and
    the import's row takes its feed GUID and current audio URL. Reports by
    default; ``--apply`` folds and audits each pair.
    """
    from .services.abuse.actor import Actor
    from .services.episode_curation import EpisodeCurationService

    service = EpisodeCurationService(ctx.obj.repository, ctx.obj.abuse.audit)
    result = service.fold_import_twins(actor=Actor.cli(), apply=apply, podcast_id=podcast_id)
    click.echo(f"{len(result.twins)} import twin{'' if len(result.twins) == 1 else 's'}")
    for twin in result.twins:
        click.echo(f"  {twin.podcast_slug}/{twin.episode_slug}  keep {twin.keeper_id}  fold {twin.twin_id}")
    if not result.applied:
        if result.twins:
            click.echo("\nReport only. Re-run with --apply to fold them.")
        return
    skipped = len(result.twins) - result.folded
    click.echo(
        f"\n✓ {result.folded} folded"
        + (f" ({skipped} twin(s) changed since the listing and were kept)" if skipped else "")
    )


@episode_group.command("set-guests")
@click.argument("episode_id")
@click.argument("entity_ids", nargs=-1, required=True)
@click.pass_context
@require_config
@log_command
def episode_set_guests(ctx, episode_id, entity_ids):
    """Pin the guest(s) of an episode.

    The extractor's anchor pass adds these to the host/recurring set
    for this one episode only — guests rotate, hosts don't.
    """
    _curate(ctx, lambda svc, actor: svc.pin_guests(episode_id, entity_ids, actor=actor))
    click.echo(f"✓ {episode_id}: guests = {', '.join(entity_ids)}")


@main.command("backfill-roles")
@click.option(
    "--podcast-slug",
    default=None,
    help="Restrict backfill to one podcast (and its episodes). Omit to process the whole corpus.",
)
@click.pass_context
@require_config
@log_command
def backfill_roles(ctx, podcast_slug):
    """Link host/guest/recurring entities from existing facts files.

    Reads the LLM-generated ``data/podcast_facts/*.facts.md`` and
    ``data/episode_facts/**/*.facts.md`` files, resolves each named
    person against the entity index (creating a ``person:`` entity if
    none exists), and writes the ids into
    ``podcasts.host_entity_ids`` / ``podcasts.recurring_entity_ids`` /
    ``episodes.guest_entity_ids``.

    No LLM calls — this is a pure parse-and-link pass over data the
    summarize step already produced. Idempotent.
    """
    from .services.role_linker import backfill_all_roles, link_episode_roles, link_podcast_roles, role_context

    state = ctx.obj
    if podcast_slug:
        podcast = state.repository.get_by_slug(podcast_slug)
        if podcast is None:
            click.echo(f"❌ No podcast with slug={podcast_slug}", err=True)
            ctx.exit(1)
        result = link_podcast_roles(
            podcast_id=podcast.id,
            podcast_slug=podcast.slug,
            entity_repo=state.entity_repository,
            path_manager=state.path_manager,
            context_text=role_context(podcast),
        )
        click.echo(f"✓ {podcast.slug}: hosts={len(result.hosts)} recurring={len(result.recurring)}")
        if result.ambiguous_names:
            click.echo(f"⚠ left unlinked, several entities share the name: {', '.join(result.ambiguous_names)}")
        eps_with_guests = 0
        eps_total = 0
        new_entities = len(set(result.created_entities))
        for episode in podcast.episodes:
            if not episode.slug:
                continue
            eps_total += 1
            ep_result = link_episode_roles(
                episode_id=episode.id,
                podcast_slug=podcast.slug,
                episode_slug=episode.slug,
                entity_repo=state.entity_repository,
                path_manager=state.path_manager,
                context_text=role_context(podcast, episode),
                clean_transcript_path=episode.clean_transcript_path,
                file_storage=state.config.file_storage,
                podcast_id=podcast.id,
            )
            if ep_result.guests:
                eps_with_guests += 1
            new_entities += len(set(ep_result.created_entities))
        click.echo(f"✓ episodes: {eps_with_guests}/{eps_total} now have guests")
        click.echo(f"✓ new entities created: {new_entities}")
        return

    summary = backfill_all_roles(
        podcast_repo=state.repository,
        entity_repo=state.entity_repository,
        path_manager=state.path_manager,
        file_storage=state.config.file_storage,
    )
    click.echo(f"✓ podcasts: {summary.podcasts_with_hosts}/{summary.podcasts_processed} now have hosts")
    click.echo(f"✓ episodes: {summary.episodes_with_guests}/{summary.episodes_processed} now have guests")
    if summary.ambiguous_names:
        names = sorted(set(summary.ambiguous_names))
        click.echo(f"⚠ {len(names)} names left unlinked because several entities share them: {', '.join(names[:20])}")
    click.echo(f"✓ new entities created: {summary.entities_created}")
    if summary.skipped_names:
        unique = sorted(set(summary.skipped_names))
        click.echo(f"  ({len(unique)} unique names skipped — first-name-only or generic role labels)")


@main.command("backfill-inbox")
@click.option("--dry-run", is_flag=True, help="Show what would be delivered without writing rows.")
@click.pass_context
@require_config
@log_command
def backfill_inbox(ctx, dry_run):
    """Seed existing followers' inboxes with recent published episodes.

    Run once per database after the inbox migration lands. Idempotent —
    re-running is safe; already-delivered rows are skipped via the
    ``(user_id, episode_id)`` unique constraint.
    """
    count = ctx.obj.inbox_service.backfill_existing_followers(dry_run=dry_run)
    if dry_run:
        click.echo(f"✓ Dry run: {count} inbox rows would be delivered.")
    else:
        click.echo(f"✓ Backfill complete: {count} inbox rows delivered.")


@main.command("claim-local-user")
@click.option("--to", "to_email", default=None, help="Email of the real user to transfer the local account into.")
@click.option("--discard", is_flag=True, help="Delete the local account's data WITHOUT transferring.")
@click.option("--dry-run", is_flag=True, help="Show what would change without writing.")
@click.pass_context
@require_config
@log_command
def claim_local_user(ctx, to_email, discard, dry_run):
    """Transfer (or discard) the single-user local account's per-user data.

    Spec #64 — after switching to MULTI_USER=true, the pre-auth local
    account (local@thestill.me) still owns the follows/inbox/briefings it
    accumulated in single-user mode. Run with --to <email> to move them
    onto a real account (which also inherits admin), or --discard to wipe
    them. Exactly one of --to / --discard is required. Idempotent — once
    the local account is gone, both modes report nothing to do.
    """
    from .services.legacy_claim_service import LegacyClaimError

    if bool(to_email) == bool(discard):
        click.echo("❌ Pass exactly one of --to <email> or --discard", err=True)
        ctx.exit(1)

    svc = ctx.obj.legacy_claim_service

    def _fmt(counts):
        parts = [f"{counts.get('followers', 0)} follows", f"{counts.get('inbox', 0)} inbox rows"]
        parts.append(f"{counts.get('briefings', 0)} briefings")
        if counts.get("schedule"):
            parts.append("1 briefing schedule")
        return ", ".join(parts)

    if discard:
        result = svc.discard_by_cli(dry_run=dry_run)
        if not result.found:
            click.echo("✓ No local account found — nothing to do.")
        elif dry_run:
            click.echo(f"Dry run: would discard the local account ({_fmt(result.counts)}).")
        else:
            click.echo(f"✓ Local account discarded ({_fmt(result.counts)}).")
        return

    try:
        result = svc.claim_by_cli(to_email=to_email, dry_run=dry_run)
    except LegacyClaimError as e:
        click.echo(f"❌ {e}", err=True)
        ctx.exit(1)
    if not result.found:
        click.echo("✓ No local account found — nothing to do.")
    elif dry_run:
        click.echo(f"Dry run: would transfer to {to_email} ({_fmt(result.counts)}), then delete the local account.")
    else:
        click.echo(f"✓ Claimed local account into {to_email}: {_fmt(result.counts)} moved.")


# ---------------------------------------------------------------------------
# Spec #104 — user administration, admin role, runtime settings. These run
# straight against the database, so they work while the web server is down
# or being abused. Every write lands in the admin audit log as actor "cli".
# ---------------------------------------------------------------------------


def _account_admin(ctx):
    """The account admin service, or exit 1 in single-user mode."""
    if not ctx.obj.config.multi_user:
        click.echo(
            "❌ User administration needs multi-user mode (MULTI_USER=true). "
            "In single-user mode the local user is the only account.",
            err=True,
        )
        ctx.exit(1)
    return ctx.obj.abuse.account_admin


def _act_on(ctx, email_or_id, action):
    """Resolve the target and return ``(user, action(admin, user, actor))``.
    A refused admin action prints its reason and exits 1."""
    from .services.abuse.actor import Actor
    from .services.abuse.errors import AdminActionError

    admin = _account_admin(ctx)
    try:
        user = admin.resolve_user(email_or_id)
        return user, action(admin, user, Actor.cli())
    except AdminActionError as exc:
        click.echo(f"❌ {exc}", err=True)
        ctx.exit(1)


def _user_row(user, **counts) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "status": user.status.value,
        "is_admin": user.is_admin,
        "created_at": user.created_at.isoformat(),
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        **counts,
    }


@main.group("user")
def user_group():
    """Inspect and act on accounts (multi-user mode)."""


@user_group.command("list")
@click.option(
    "--status", "status_filter", type=click.Choice(["active", "suspended", "banned"]), help="Only this status."
)
@click.option("--sort", type=click.Choice(["created", "last-login", "follows"]), default="created", show_default=True)
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--json", "json_output", is_flag=True, help="Print one JSON object per user.")
@click.pass_context
@require_config
@log_command
def user_list(ctx, status_filter, sort, limit, json_output):
    """List accounts with status and follow counts."""
    from .models.user import UserStatus

    admin = _account_admin(ctx)
    rows = admin.list_users(status=UserStatus(status_filter) if status_filter else None, sort=sort, limit=limit)
    if json_output:
        for summary in rows:
            click.echo(
                json.dumps(
                    _user_row(summary.user, follows=summary.follows, suspended_follows=summary.suspended_follows)
                )
            )
        return
    if not rows:
        click.echo("No users match.")
        return
    for summary in rows:
        user = summary.user
        flags = " [admin]" if user.is_admin else ""
        last = user.last_login_at.strftime("%Y-%m-%d") if user.last_login_at else "never"
        click.echo(
            f"{user.status.value:<9} {user.email:<40} follows={summary.follows:<4} "
            f"joined={user.created_at:%Y-%m-%d} last_login={last}{flags}"
        )


@user_group.command("show")
@click.argument("email_or_id")
@click.option("--json", "json_output", is_flag=True, help="Print as JSON.")
@click.pass_context
@require_config
@log_command
def user_show(ctx, email_or_id, json_output):
    """Status, follows and the feeds this user brought in."""
    user, footprint = _act_on(ctx, email_or_id, lambda admin, user, _actor: admin.footprint(user.id))
    info = _user_row(
        user,
        status_reason=user.status_reason,
        status_changed_at=user.status_changed_at.isoformat() if user.status_changed_at else None,
        signup_source=user.signup_source,
        follows=footprint.follows,
        suspended_follows=footprint.suspended_follows,
        feeds_brought_in=footprint.feeds_brought_in,
        usage_24h=footprint.usage_24h,
        connected_apps=footprint.connected_apps or None,
    )
    if json_output:
        click.echo(json.dumps(info, indent=2))
        return
    for key, value in info.items():
        if value is not None:
            click.echo(f"{key:>18}: {value}")


@user_group.command("suspend")
@click.argument("email_or_id")
@click.option("--reason", required=True, help="Why; kept in the audit log, shown only to admins.")
@click.pass_context
@require_config
@log_command
def user_suspend(ctx, email_or_id, reason):
    """Block sign-in and every request. Follows are kept."""
    user, _ = _act_on(ctx, email_or_id, lambda admin, user, actor: admin.suspend(user.id, reason=reason, actor=actor))
    click.echo(f"✓ Suspended {user.email}. Their sessions, MCP token and connected apps are revoked.")


@user_group.command("ban")
@click.argument("email_or_id")
@click.option("--reason", required=True, help="Why; kept in the audit log, shown only to admins.")
@click.option(
    "--remove-introduced-feeds",
    is_flag=True,
    help="Also drop the feeds they brought in that no other active user follows.",
)
@click.pass_context
@require_config
@log_command
def user_ban(ctx, email_or_id, reason, remove_introduced_feeds):
    """Block the account and stop the spending it caused."""
    user, result = _act_on(
        ctx,
        email_or_id,
        lambda admin, user, actor: admin.ban(
            user.id, reason=reason, actor=actor, remove_introduced_feeds=remove_introduced_feeds
        ),
    )
    click.echo(
        f"✓ Banned {user.email}: {result.follows_moved} follows moved aside, "
        f"{len(result.feeds_orphaned)} feeds left without followers, "
        f"{result.tasks_cancelled} queued tasks cancelled."
    )
    if remove_introduced_feeds:
        click.echo(f"  Removed {len(result.feeds_removed)} feeds they brought in.")


@user_group.command("reinstate")
@click.argument("email_or_id")
@click.option("--reason", default=None, help="Optional note for the audit log.")
@click.pass_context
@require_config
@log_command
def user_reinstate(ctx, email_or_id, reason):
    """Lift a suspension or ban; a ban's follows come back."""
    user, result = _act_on(
        ctx, email_or_id, lambda admin, user, actor: admin.reinstate(user.id, reason=reason, actor=actor)
    )
    message = f"✓ Reinstated {user.email}."
    if result.follows_restored:
        message += f" {result.follows_restored} follows restored ({len(result.feeds_reactivated)} feeds reactivated)."
    click.echo(message)


@user_group.command("logout-everywhere")
@click.argument("email_or_id")
@click.pass_context
@require_config
@log_command
def user_logout_everywhere(ctx, email_or_id):
    """Revoke every session, the MCP token and the connected apps of this user."""
    user, _ = _act_on(ctx, email_or_id, lambda admin, user, actor: admin.logout_everywhere(user.id, actor=actor))
    click.echo(f"✓ Signed {user.email} out everywhere.")


@user_group.command("remove-introduced-feeds")
@click.argument("email_or_id")
@click.pass_context
@require_config
@log_command
def user_remove_introduced_feeds(ctx, email_or_id):
    """Drop this user's follow of feeds they brought in that nobody else follows."""
    user, result = _act_on(
        ctx, email_or_id, lambda admin, user, actor: admin.remove_introduced_feeds(user.id, actor=actor)
    )
    click.echo(
        f"✓ Removed {len(result.feeds_removed)} feeds {user.email} brought in; "
        f"{result.tasks_cancelled} queued tasks cancelled. Podcast rows and processed episodes stay."
    )


@user_group.command("quota")
@click.argument("email_or_id")
@click.argument("quota", type=click.Choice(QUOTA_NAMES))
@click.argument("limit")
@click.pass_context
@require_config
@log_command
def user_quota(ctx, email_or_id, quota, limit):
    """Override one quota for a user: a number (0 = unlimited) or ``default``."""
    if limit == "default":
        value = None
    elif limit.isdigit():
        value = int(limit)
    else:
        click.echo("❌ LIMIT must be a whole number (0 = unlimited) or 'default'.", err=True)
        ctx.exit(2)
    user, overrides = _act_on(
        ctx,
        email_or_id,
        lambda admin, user, actor: admin.set_quota_override(user.id, quota, value, actor=actor),
    )
    shown = "the default" if value is None else ("unlimited" if value == 0 else value)
    click.echo(f"✓ {quota} for {user.email}: {shown}. Overrides now: {json.dumps(overrides)}")


@main.group("admin")
def admin_group():
    """Grant or revoke the admin role (multi-user mode)."""


@admin_group.command("grant")
@click.argument("email")
@click.pass_context
@require_config
@log_command
def admin_grant(ctx, email):
    """Make a user an admin."""
    user, _ = _act_on(ctx, email, lambda admin, user, actor: admin.grant_admin(user.id, actor=actor))
    click.echo(f"✓ {user.email} is an admin.")


@admin_group.command("revoke")
@click.argument("email")
@click.pass_context
@require_config
@log_command
def admin_revoke(ctx, email):
    """Remove a user's admin role (never the last active admin)."""
    user, _ = _act_on(ctx, email, lambda admin, user, actor: admin.revoke_admin(user.id, actor=actor))
    click.echo(f"✓ {user.email} is no longer an admin.")


@main.group("lifecycle")
def lifecycle_group():
    """Welcome and product-tips emails (spec #118)."""


class _NoEmailSender:
    """The CLI's planner never sends; only ``send-test`` builds a real sender."""

    def send(self, **_kwargs) -> None:
        raise RuntimeError("this command does not send email")


def _lifecycle_service(ctx, sender=None):
    from .services.lifecycle.renderer import LifecycleEmailRenderer
    from .services.lifecycle.service import LifecycleEmailService

    config = ctx.obj.config
    renderer = LifecycleEmailRenderer(
        public_base_url=config.public_base_url or "http://localhost:8000",
        secret=config.unsubscribe_secret or config.jwt_secret_key or "preview-only",
    )
    return LifecycleEmailService(ctx.obj.user_message_repository, renderer, sender or _NoEmailSender()), renderer


def _lifecycle_facts(ctx, service, user_email: Optional[str], follows: int, connected: bool):
    """Real facts for ``user_email`` (who must have tips on), else a sample reader."""
    from .models.user_message import LifecycleFacts

    now = datetime.now(timezone.utc)
    if user_email:
        user = ctx.obj.auth_service.user_repository.get_by_email(user_email)
        if user is None:
            raise click.ClickException(f"No user with email {user_email}")
        rows = ctx.obj.user_message_repository.candidates(
            created_from=datetime.min.replace(tzinfo=timezone.utc),
            created_to=now,
            channel="email",
            limit=1,
            user_id=user.id,
        )
        if not rows:
            raise click.ClickException(f"{user_email} is not eligible: tips are off or the account is not active")
        return rows[0]
    return LifecycleFacts(
        user_id="00000000-0000-0000-0000-000000000000",
        email="reader@example.com",
        name="Alex Reader",
        created_at=now,
        timezone_name="Europe/London",
        briefing_enabled=True,
        briefing_hour_local=8,
        follow_count=follows,
        connector_connected=connected,
    )


@lifecycle_group.command("status")
@click.pass_context
@require_config
@log_command
def lifecycle_status(ctx):
    """The switch, the sequence and what the ledger holds per message."""
    service, _ = _lifecycle_service(ctx)
    enabled = ctx.obj.abuse.settings.get("lifecycle_email_enabled") if ctx.obj.abuse else False
    click.echo(f"lifecycle_email_enabled: {enabled}")
    counts = ctx.obj.user_message_repository.status_counts()
    for message in service.sequence:
        per_status = {status: n for (key, status), n in counts.items() if key == message.key}
        summary = ", ".join(f"{status}={n}" for status, n in sorted(per_status.items())) or "none yet"
        click.echo(
            f"  {message.key:<20} day {message.send_after.total_seconds() / 86400:g}"
            f"–{message.expires_after.total_seconds() / 86400:g}  {summary}"
        )


@lifecycle_group.command("plan")
@click.option("--json", "json_output", is_flag=True, help="One JSON object per candidate.")
@click.pass_context
@require_config
@log_command
def lifecycle_plan(ctx, json_output):
    """Dry run: what the next tick would queue for each candidate, and why. Writes nothing."""
    service, _ = _lifecycle_service(ctx)
    now = datetime.now(timezone.utc)
    rows = list(service.candidates(now))
    if not rows and not json_output:
        click.echo("No candidates: no recent signups with Product tips by email on.")
    for facts in rows:
        message, reason = service.next_message(facts, now)
        entry = {
            "user_id": facts.user_id,
            "email": facts.email,
            "signed_up": facts.created_at.isoformat(),
            "would_queue": message.key if message else None,
            "reason": reason,
            "already": sorted(facts.message_keys),
        }
        if json_output:
            click.echo(json.dumps(entry))
        else:
            click.echo(f"{facts.email:<40} {entry['would_queue'] or '-':<20} {reason}")


@lifecycle_group.command("preview")
@click.argument("message_key")
@click.option("--user", "user_email", help="Render with this user's real facts (tips must be on).")
@click.option("--follows", type=int, default=0, show_default=True, help="Sample reader: shows followed.")
@click.option("--connected", is_flag=True, help="Sample reader: Claude connector already connected.")
@click.option("--out", "out_dir", type=click.Path(file_okay=False), help="Write <key>.html and <key>.txt here.")
@click.pass_context
@require_config
@log_command
def lifecycle_preview(ctx, message_key, user_email, follows, connected, out_dir):
    """Render one message (subject + text; HTML with --out). Sends nothing."""
    service, renderer = _lifecycle_service(ctx)
    try:
        message = service.message(message_key)
    except KeyError:
        raise click.ClickException(
            f"Unknown message {message_key!r}; known: {', '.join(m.key for m in service.sequence)}"
        )
    facts = _lifecycle_facts(ctx, service, user_email, follows, connected)
    if not message.applies(facts):
        click.echo(f"note: {message_key} does not apply to this reader; it would be skipped.", err=True)
    email = renderer.render(message, facts)
    click.echo(f"Subject: {email.subject}\n")
    click.echo(email.text)
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{message_key}.html").write_text(email.html, encoding="utf-8")
        (out / f"{message_key}.txt").write_text(email.text, encoding="utf-8")
        click.echo(f"Wrote {out / (message_key + '.html')}", err=True)


@lifecycle_group.command("send-test")
@click.argument("message_key")
@click.option("--to", "to_address", required=True, help="Where to send the test (yours). Not recorded in the ledger.")
@click.option("--user", "user_email", help="Render with this user's real facts (tips must be on).")
@click.option("--follows", type=int, default=0, show_default=True, help="Sample reader: shows followed.")
@click.option("--connected", is_flag=True, help="Sample reader: Claude connector already connected.")
@click.pass_context
@require_config
@log_command
def lifecycle_send_test(ctx, message_key, to_address, user_email, follows, connected):
    """Send one rendered message to --to through the configured provider."""
    from .services.email_sender import make_email_sender

    sender = make_email_sender(ctx.obj.config)
    if sender is None:
        raise click.ClickException("No email provider configured (EMAIL_PROVIDER=none)")
    service, renderer = _lifecycle_service(ctx, sender)
    try:
        message = service.message(message_key)
    except KeyError:
        raise click.ClickException(
            f"Unknown message {message_key!r}; known: {', '.join(m.key for m in service.sequence)}"
        )
    email = renderer.render(message, _lifecycle_facts(ctx, service, user_email, follows, connected))
    sender.send(
        to=to_address, subject=f"[test] {email.subject}", html=email.html, text=email.text, headers=email.headers
    )
    click.echo(f"✓ Sent {message_key} to {to_address}")


@main.group("alerts")
def alerts_group():
    """Operator alerts and the daily digest (spec #104)."""


def _alert_service(ctx):
    """The alert service with the email channel (the CLI builds an email
    sender only for these commands)."""
    from .services.abuse.alert_channels import build_alert_channels
    from .services.email_sender import make_email_sender

    config = ctx.obj.config
    return ctx.obj.abuse.alerts.with_channels(build_alert_channels(config, make_email_sender(config)))


def _report_delivery(ctx, results) -> None:
    for channel, ok in results.items():
        click.echo(f"{'✓' if ok else '❌'} {channel}")
    if ctx.obj.config.admin_alert_email and "email" not in results:
        click.echo("⚠️  ADMIN_ALERT_EMAIL is set but EMAIL_PROVIDER=none: no email was sent.", err=True)
    if not all(results.values()):
        ctx.exit(1)


@alerts_group.command("test")
@click.pass_context
@require_config
@log_command
def alerts_test(ctx):
    """Send a test alert to every configured channel."""
    _report_delivery(ctx, _alert_service(ctx).send_test())


@alerts_group.command("digest")
@click.option("--send", is_flag=True, help="Send it now instead of printing it.")
@click.pass_context
@require_config
@log_command
def alerts_digest(ctx, send):
    """Show (or send) the daily digest for the last 24 hours."""
    alerts = _alert_service(ctx)
    digest = alerts.build_digest(force=True)
    if not send:
        click.echo(digest.text)
        return
    click.echo(digest.title)
    _report_delivery(ctx, alerts.send(digest))


@main.group("settings")
def settings_group():
    """Runtime switches that override env defaults (spec #104)."""


def _setting_dict(setting) -> dict:
    return {
        "key": setting.key,
        "value": setting.value,
        "source": setting.source,
        "default": setting.default,
        "updated_at": setting.updated_at.isoformat() if setting.updated_at else None,
    }


@settings_group.command("get")
@click.argument("key", required=False)
@click.option("--json", "json_output", is_flag=True, help="Print as JSON.")
@click.pass_context
@require_config
@log_command
def settings_get(ctx, key, json_output):
    """Show one setting, or all of them, with where the value comes from."""
    settings = ctx.obj.abuse.settings
    try:
        rows = [settings.effective(key)] if key else settings.all_effective()
    except KeyError as exc:
        click.echo(f"❌ {exc.args[0]}", err=True)
        ctx.exit(1)
    if json_output:
        payload = _setting_dict(rows[0]) if key else [_setting_dict(r) for r in rows]
        click.echo(json.dumps(payload, indent=2))
        return
    for row in rows:
        marker = "" if row.is_default else "   ← not the default"
        click.echo(f"{row.key:<22} {json.dumps(row.value):<12} ({row.source}){marker}")


@settings_group.command("set")
@click.argument("key")
@click.argument("value")
@click.pass_context
@require_config
@log_command
def settings_set(ctx, key, value):
    """Set a runtime switch, e.g. ``settings set signup_mode closed``.

    Lists take comma-separated entries (or a JSON array). Takes effect in
    every server process within 15 seconds.
    """
    from .services.abuse.actor import Actor
    from .services.abuse.settings_registry import get_spec

    try:
        parsed = get_spec(key).parse(value)
        result = ctx.obj.abuse.settings.set(key, parsed, actor=Actor.cli())
    except KeyError as exc:
        click.echo(f"❌ {exc.args[0]}", err=True)
        ctx.exit(1)
    except ValueError as exc:
        click.echo(f"❌ Invalid value for {key}: {exc}", err=True)
        ctx.exit(1)
    click.echo(f"✓ {key} = {json.dumps(result.value)}")


@settings_group.command("reset")
@click.argument("key")
@click.pass_context
@require_config
@log_command
def settings_reset(ctx, key):
    """Drop the runtime value so the env default applies again."""
    from .services.abuse.actor import Actor

    try:
        result = ctx.obj.abuse.settings.reset(key, actor=Actor.cli())
    except KeyError as exc:
        click.echo(f"❌ {exc.args[0]}", err=True)
        ctx.exit(1)
    click.echo(f"✓ {key} = {json.dumps(result.value)} (env default)")


# ---------------------------------------------------------------------------
# Spec #28 §1.13.7 — mention overrides + resolution blacklist
# ---------------------------------------------------------------------------


@main.group("mention")
def mention_group():
    """Per-mention overrides — drop bad rows, fix wrong resolutions."""


@mention_group.command("drop")
@click.argument("mention_id", type=int)
@click.option("--reason", default=None, help="Free-text justification (logged + stored).")
@click.option(
    "--scope-episode", is_flag=True, help="Limit the override to this mention's episode (default: global by surface)."
)
@click.pass_context
@require_config
@log_command
def mention_drop(ctx, mention_id, reason, scope_episode):
    """Soft-delete a mention. Stores a ``mention_overrides`` row so the
    drop survives a future reindex.
    """
    mention = _curate(
        ctx,
        lambda svc, actor: svc.drop_mention(mention_id, actor=actor, reason=reason, scope_episode=scope_episode),
    )
    click.echo(f"✓ Dropped mention id={mention_id} (surface={mention.surface_form!r})")


@mention_group.command("repoint")
@click.argument("mention_id", type=int)
@click.argument("entity_id")
@click.option("--reason", default=None, help="Free-text justification.")
@click.option(
    "--scope-global", is_flag=True, help="Apply this override to every future mention with this surface form."
)
@click.pass_context
@require_config
@log_command
def mention_repoint(ctx, mention_id, entity_id, reason, scope_global):
    """Override a mention's resolution to point at a specific entity."""
    mention, target = _curate(
        ctx,
        lambda svc, actor: svc.repoint_mention(
            mention_id, entity_id, actor=actor, reason=reason, scope_global=scope_global
        ),
    )
    click.echo(
        f"✓ Repointed mention id={mention_id} ({mention.surface_form!r}) " f"→ {entity_id} ({target.canonical_name})"
    )


@main.command("resolution-blacklist")
@click.argument("subcommand", type=click.Choice(["add", "list"]))
@click.argument("surface_form", required=False)
@click.argument("wrong_qid", required=False)
@click.option("--reason", default=None)
@click.pass_context
@require_config
@log_command
def resolution_blacklist(ctx, subcommand, surface_form, wrong_qid, reason):
    """Negative cache: refuse a (surface_form → wrong_qid) match.

    Consulted by the resolver before accepting any QID. Use after
    spotting a false positive like "Vercel" → "Vercel-Villedieu-le-Camp".
    """
    repo = ctx.obj.entity_repository
    if subcommand == "list":
        rows = repo.list_blacklist()
        if not rows:
            click.echo("(no blacklist entries)")
            return
        for r in rows:
            click.echo(f"  {r['id']:>4}  {r['surface_form']!r:<30}  {r['wrong_qid']:<10}  {r['reason'] or ''}")
        return
    # add
    if not surface_form or not wrong_qid:
        click.echo("Usage: resolution-blacklist add <surface_form> <wrong_qid> [--reason ...]", err=True)
        ctx.exit(1)
    _curate(ctx, lambda svc, actor: svc.blacklist(surface_form, wrong_qid, actor=actor, reason=reason))
    click.echo(f"✓ Blacklisted: {surface_form!r} ↛ {wrong_qid}")


# Augment the existing ``entity`` group with an ``alias-add`` command.
# (Defined here rather than at the entity_group def site to keep the
# Phase 1.13 additions co-located with the other 1.13 plumbing.)


@main.command("entity-alias-add")
@click.argument("entity_id")
@click.argument("alias")
@click.pass_context
@require_config
@log_command
def entity_alias_add(ctx, entity_id, alias):
    """Teach the resolver: ``<alias>`` is a synonym for ``<entity_id>``.

    Aliases are merged into ``entities.aliases`` and consulted by
    ``find_entity_by_name`` (powering ``find-mentions``, ``quotes-by``,
    etc.) and by the anchor expander (so e.g. "Karpathy" maps to
    person:andrej-karpathy when he's on the show).
    """
    if not _curate(ctx, lambda svc, actor: svc.add_alias(entity_id, alias, actor=actor)):
        click.echo("(alias already present)")
        return
    click.echo(f"✓ {entity_id}: aliases += {alias!r}")


# ---------------------------------------------------------------------------
# Spec #28 §2.10 — chunks (sqlite-vec) backfill + entity-page rebuild
# ---------------------------------------------------------------------------


@main.group("chunks")
def chunks_group():
    """Manage the chunk index (pgvector or sqlite-vec) that backs corpus search."""


@main.command("reindex")
@click.option(
    "--status",
    type=click.Choice(["missing-chunks", "missing-mentions", "missing-any"]),
    default="missing-any",
    show_default=True,
    help="Which episodes to consider 'not indexed'.",
)
@click.option("--max-episodes", "-m", type=int, default=None, help="Cap the number of episodes enqueued.")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be enqueued; don't write.")
@click.pass_context
@require_config
@log_command
def reindex(ctx, status, max_episodes, dry_run):
    """Re-enqueue indexing for summarized episodes that aren't fully indexed.

    Scans for episodes where ``summary_path`` is set but the
    indexing artifacts (``chunks`` / ``entity_mentions``) are
    missing, and enqueues an ``extract-entities`` task for each —
    the worker chains through to ``resolve-entities`` and ``reindex``
    automatically (spec #28 §0.5).

    Episodes without a JSON transcript sidecar (legacy Markdown-only
    cleaning) are reported but skipped: the entity-branch handlers
    no-op as ``skipped_legacy`` for them, so re-enqueueing wouldn't
    help. Re-clean those through the spec #18 segment-preserving
    path first.
    """
    from .core.queue_manager import QueueManager, TaskStage
    from .utils.sqlite_ext import connect

    config = ctx.obj.config

    if status == "missing-chunks":
        missing_predicate = "(SELECT COUNT(*) FROM chunks WHERE episode_id = e.id) = 0"
    elif status == "missing-mentions":
        missing_predicate = "(SELECT COUNT(*) FROM entity_mentions WHERE episode_id = e.id) = 0"
    else:  # missing-any
        missing_predicate = (
            "((SELECT COUNT(*) FROM chunks WHERE episode_id = e.id) = 0"
            " OR (SELECT COUNT(*) FROM entity_mentions WHERE episode_id = e.id) = 0)"
        )

    sql = f"""
        SELECT e.id, e.title,
               CASE WHEN e.clean_transcript_json_path IS NULL THEN 0 ELSE 1 END AS has_sidecar
          FROM episodes e
         WHERE e.summary_path IS NOT NULL
           AND {missing_predicate}
         ORDER BY e.created_at DESC
    """
    with connect(config.database_path) as conn:
        rows = conn.execute(sql).fetchall()

    fixable = [r for r in rows if r["has_sidecar"]]
    legacy = [r for r in rows if not r["has_sidecar"]]

    if max_episodes:
        fixable = fixable[:max_episodes]

    click.echo(f"Eligible episodes ({status}): {len(rows)} total")
    click.echo(f"  Fixable (has JSON sidecar): {len(fixable)}")
    click.echo(f"  Legacy (no sidecar — needs re-cleaning): {len(legacy)}")

    if dry_run or not fixable:
        for r in fixable[:20]:
            click.echo(f"  - {r['title'][:80]}")
        if len(fixable) > 20:
            click.echo(f"  … (+{len(fixable) - 20} more)")
        if not fixable:
            click.echo("Nothing to enqueue.")
        return

    queue = make_queue_manager(config)
    enqueued = 0
    skipped_existing = 0
    for r in fixable:
        if queue.has_pending_task(r["id"], TaskStage.EXTRACT_ENTITIES):
            skipped_existing += 1
            continue
        queue.add_task(r["id"], TaskStage.EXTRACT_ENTITIES)
        enqueued += 1

    click.echo(f"✓ reindex: {enqueued} enqueued, {skipped_existing} skipped (already queued)")
    if legacy:
        click.echo(f"  ({len(legacy)} legacy episode(s) without JSON sidecar still need re-cleaning)")


@chunks_group.command("backfill")
@click.option("--podcast-id", default=None, help="Restrict to one podcast.")
@click.option("--max-episodes", "-m", default=None, type=int, help="Cap episodes processed.")
@click.option("--force", is_flag=True, help="Re-embed episodes already chunked at the current model.")
@click.option("--dry-run", "-d", is_flag=True, help="Show what would be processed; don't write.")
@click.pass_context
@require_config
@log_command
def chunks_backfill(ctx, podcast_id, max_episodes, force, dry_run):
    """Embed and index every episode that has a cleaned-transcript JSON sidecar."""
    from .core.transcript_edits import load_effective_transcript
    from .repositories.factory import make_chunk_writer

    podcast_repo = ctx.obj.repository
    path_manager = ctx.obj.path_manager
    config = ctx.obj.config

    if podcast_id:
        podcast = podcast_repo.get(podcast_id)
        if podcast is None:
            click.echo(f"❌ No podcast with id={podcast_id}", err=True)
            ctx.exit(1)
        candidate_eps = [(podcast, ep) for ep in (podcast.episodes or [])]
    else:
        candidate_eps = []
        for p in podcast_repo.get_all():
            for ep in p.episodes or []:
                candidate_eps.append((p, ep))

    eligible = [(p, e) for p, e in candidate_eps if e.clean_transcript_json_path]
    if max_episodes:
        eligible = eligible[:max_episodes]

    click.echo(f"Eligible episodes: {len(eligible)} (of {len(candidate_eps)} total)")
    if dry_run:
        for p, e in eligible[:20]:
            click.echo(f"  - {p.title} :: {e.title}")
        if len(eligible) > 20:
            click.echo(f"  … (+{len(eligible) - 20} more)")
        return

    # Backend-resolved (pgvector on DATABASE_URL, sqlite-vec otherwise). The
    # pipeline's index task goes through the same factory; constructing the
    # SQLite writer here directly used to send a Postgres deployment's
    # backfill into a stray podcasts.db.
    writer = make_chunk_writer(config, ctx.obj.embedding_model)

    inserted_total = 0
    skipped_total = 0
    for p, e in eligible:
        sidecar = path_manager.clean_transcript_file(e.clean_transcript_json_path)
        # Spec #110 — chunks are built from the edited transcript.
        effective = load_effective_transcript(e, edits=ctx.obj.transcript_edit_repository, path_manager=path_manager)
        if effective is None:
            click.echo(f"  ! sidecar missing for {e.id} ({sidecar})")
            continue
        inserted = writer.write_episode(e.id, effective.transcript, force=force)
        if inserted:
            inserted_total += inserted
            click.echo(f"  ✓ {p.title} :: {e.title} ({inserted} chunks)")
        else:
            skipped_total += 1

    click.echo(f"✓ chunks backfill complete: {inserted_total} inserted, {skipped_total} skipped")

    # Related-episodes relevance is corpus-global, so it only makes sense
    # to recompute after a full backfill (not a single-podcast/-m slice,
    # which would rank against a partial corpus). Refresh it here so the
    # rail stays current without a separate manual step.
    if inserted_total and not podcast_id and not max_episodes:
        from .repositories.factory import uses_postgres

        if uses_postgres(config):
            from .search.pg_related_builder import build_related_episodes

            db_target = config.database_url
        else:
            from .search.related_builder import build_related_episodes

            db_target = str(config.database_path)

        click.echo("Rebuilding related-episodes index…")
        result = build_related_episodes(
            db_target,
            embedding_model_name=ctx.obj.embedding_model.model_name,
        )
        click.echo(f"  ✓ related: {result['pairs']} pairs across {result['episodes']} episodes")


@chunks_group.command("verify")
@click.option("--sample", default=50, show_default=True, type=int, help="Rows to sample from the index.")
@click.pass_context
@require_config
@log_command
def chunks_verify(ctx, sample):
    """Check that stored chunk vectors still match the configured embedding model.

    Re-embeds a random sample and reports cosine distances. Exit code 2 when
    the index or the embedding runtime disagrees with itself.
    """
    from .search.index_verify import verify_index

    report = verify_index(ctx.obj.config, ctx.obj.embedding_model, sample=sample)
    click.echo(f"Model:   {report.model}")
    click.echo(f"Sampled: {report.sampled}")
    if report.sampled:
        click.echo(
            f"stored vs fresh (query path):  mean {report.stored_vs_query_mean:.4f}  max {report.stored_vs_query_max:.4f}"
        )
        click.echo(
            f"stored vs fresh (writer path): mean {report.stored_vs_batch_mean:.4f}  max {report.stored_vs_batch_max:.4f}"
        )
        click.echo(f"writer path vs query path:     max {report.batch_vs_query_max:.4f}")
        for text, distance in report.worst:
            click.echo(f"  worst {distance:.4f}  {text}")
    click.echo(f"Verdict: {report.verdict}")
    if report.sampled and not report.healthy:
        ctx.exit(2)


@main.command("repair-mojibake")
@click.option("--podcast-id", default=None, help="Restrict to one podcast (corpus-global entities are then skipped).")
@click.option("--apply", "apply_changes", is_flag=True, help="Write the repairs. Without it, only report.")
@click.option("--examples", default=8, show_default=True, type=int, help="How many changed values to print.")
@click.pass_context
@require_config
@log_command
def repair_mojibake_cmd(ctx, podcast_id, apply_changes, examples):
    """Undo double-encoded UTF-8 ("JungestÃ¥l" for "Jungestål") in stored text.

    Scans podcast and episode metadata, entities and mentions, facts files,
    cleaned transcripts and summaries. Episodes whose cleaned-transcript
    sidecar changed, or whose search chunks are damaged, are re-indexed
    through the configured chunk writer (re-embedding those episodes).
    Dry run by default; pass --apply to write.
    """
    from .core.mojibake_repair import MojibakeRepairer

    repairer = MojibakeRepairer(
        ctx.obj.config,
        ctx.obj.path_manager,
        ctx.obj.repository,
        ctx.obj.embedding_model,
        transcript_edits=ctx.obj.transcript_edit_repository,
    )
    try:
        report = repairer.run(apply=apply_changes, podcast_id=podcast_id)
    except ValueError as exc:
        click.echo(f"❌ {exc}", err=True)
        ctx.exit(1)

    mode = "applied" if apply_changes else "dry run — pass --apply to write"
    click.echo(f"Mojibake repair ({mode})")
    if not report.found_anything:
        click.echo("✓ no double-encoded text found")
    for location, n in report.counts().items():
        click.echo(f"  {location:<28} {n}")
    for change in report.changes[:examples]:
        click.echo(f"    {change.location} {change.key}: {change.before!r} → {change.after!r}")
    if len(report.changes) > examples:
        click.echo(f"    … (+{len(report.changes) - examples} more)")
    if report.chunk_episodes:
        if apply_changes:
            click.echo(
                f"  chunks: {len(report.chunk_episodes)} episode(s) re-indexed, {report.chunks_rewritten} rows written"
            )
        else:
            click.echo(f"  chunks: {len(report.chunk_episodes)} episode(s) to re-index")
    if report.chunks_without_sidecar:
        click.echo(
            f"  ! {len(report.chunks_without_sidecar)} episode(s) have damaged chunks but no cleaned-transcript "
            "sidecar to rebuild from; re-run clean-transcript for them:"
        )
        for episode_id in report.chunks_without_sidecar[:examples]:
            click.echo(f"      {episode_id}")
    if report.unreadable_files:
        click.echo(f"  ! {len(report.unreadable_files)} file(s) are not valid UTF-8 and were skipped:")
        for rel in report.unreadable_files[:examples]:
            click.echo(f"      {rel}")
    if report.found_anything and not apply_changes:
        click.echo("Re-run with --apply to write these repairs.")


@main.group("related")
def related_group():
    """Manage the precomputed "Related episodes" rail (spec #28 §5.2)."""


@related_group.command("build")
@click.option("--top-n", default=5, show_default=True, type=int, help="Max related episodes stored per source.")
@click.option(
    "--tfidf-floor",
    default=None,
    type=float,
    help="Min TF-IDF cosine for a candidate to be eligible (default from related_builder).",
)
@click.pass_context
@require_config
@log_command
def related_build(ctx, top_n, tfidf_floor):
    """Recompute the episode_related table for the whole corpus.

    Blends TF-IDF topical similarity, dense vector similarity, and
    entity overlap (see ``search.related_builder``). Corpus-global, so
    run it after ``chunks backfill`` / ``reindex`` whenever the index
    changes. Cheap — no embedding model load; reuses stored vectors.
    """
    from .repositories.factory import uses_postgres
    from .search.related_builder import DEFAULT_TFIDF_FLOOR

    config = ctx.obj.config
    if uses_postgres(config):
        from .search.pg_related_builder import build_related_episodes

        db_target = config.database_url
    else:
        from .search.related_builder import build_related_episodes

        db_target = str(config.database_path)

    floor = tfidf_floor if tfidf_floor is not None else DEFAULT_TFIDF_FLOOR
    result = build_related_episodes(
        db_target,
        embedding_model_name=ctx.obj.embedding_model.model_name,
        top_n=top_n,
        tfidf_floor=floor,
    )
    click.echo(
        f"✓ related build complete: {result['pairs']} pairs across "
        f"{result['episodes']} episodes (top_n={top_n}, tfidf_floor={floor})"
    )


@main.command("rebuild-entity-pages")
@click.option(
    "--type",
    "entity_type",
    type=click.Choice(["person", "company", "topic"]),
    default=None,
    help="Restrict to one entity type.",
)
@click.pass_context
@require_config
@log_command
def rebuild_entity_pages(ctx, entity_type):
    """Regenerate Obsidian entity Markdown pages from the entity DB."""
    from .core.entity_page_writer import EntityPageWriter
    from .models.entities import EntityType

    writer = EntityPageWriter(
        path_manager=ctx.obj.path_manager,
        entity_repository=ctx.obj.entity_repository,
        file_storage=ctx.obj.config.file_storage,
    )
    et = EntityType(entity_type) if entity_type else None
    result = writer.write_all(entity_type=et)
    click.echo(f"✓ {len(result.written)} entity pages written, " f"{len(result.skipped_unchanged)} unchanged")


# ---------------------------------------------------------------------------
# Spec #28 §1.12 — harness eval (offline analogue of the Claude Desktop gate)
# ---------------------------------------------------------------------------


@main.command("harness-eval")
@click.option(
    "--questions-file",
    default="tests/fixtures/eval/harness_reference_questions.json",
    help="Path to the harness JSON file.",
)
@click.option("--limit-per-question", default=20, type=int, help="Max rows per tool call.")
@click.option("--json", "json_output", is_flag=True, help="Emit a JSON report instead of TTY.")
@click.pass_context
@require_config
@log_command
def harness_eval(ctx, questions_file, limit_per_question, json_output):
    """Run the 10 harness reference questions against the entity tools.

    Spec #28 §1.12 acceptance gate. The full gate has Claude Desktop
    in the loop and verifies no-fabrication; this offline grader is
    the floor — verifies the tool surface + the resolved data
    actually supports each question.

    Per-question status:
    - PASS — every expected entity resolves, the requested fragments
      appear in at least one returned quote, and ``min_distinct_episodes``
      is met.
    - FAIL — entities resolved but quotes/episode threshold not met
      (data is too sparse or the resolver mis-resolved).
    - SKIP — one or more expected entities don't exist yet (corpus
      hasn't been processed for that question's data).
    """
    from .repositories.sqlite_entity_repository import SqliteEntityRepository

    payload_path = Path(questions_file)
    if not payload_path.is_absolute():
        payload_path = Path.cwd() / payload_path
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    questions = payload["questions"]
    repo: SqliteEntityRepository = ctx.obj.entity_repository

    results = [_grade_one(repo, q, limit_per_question) for q in questions]

    summary = {
        "pass": sum(1 for r in results if r["status"] == "pass"),
        "fail": sum(1 for r in results if r["status"] == "fail"),
        "skip": sum(1 for r in results if r["status"] == "skip"),
        "total": len(results),
    }

    if json_output:
        click.echo(json.dumps({"results": results, "summary": summary}, indent=2, default=str))
        return

    for r in results:
        symbol = {"pass": "✓", "fail": "✗", "skip": "·"}[r["status"]]
        click.echo(f"{symbol} {r['id']}  {r['question'][:90]}")
        for note in r["notes"]:
            click.echo(f"    {note}")

    click.echo()
    click.echo(f"🎉 {summary['pass']}/{summary['total']} pass, " f"{summary['fail']} fail, {summary['skip']} skip")

    # Exit non-zero only when something genuinely failed. Skips are
    # expected when the corpus hasn't been fully resolved yet — they
    # signal "data not ready", not "code broken".
    if summary["fail"] > 0:
        ctx.exit(2)


def _grade_one(repo, question: dict, limit: int) -> dict:
    """Walk a harness question through the entity tools and grade it."""
    notes = []
    expected_entities = question.get("expected_entities", [])
    expected_fragments = [f.lower() for f in question.get("expected_quote_fragments", [])]
    min_eps = int(question.get("min_distinct_episodes", 1))

    resolved_entities = []
    for name in expected_entities:
        ent = repo.find_entity_by_name(name)
        if ent is None:
            notes.append(f"unresolved entity: {name!r}")
            continue
        resolved_entities.append(ent)

    if not resolved_entities and expected_entities:
        return {
            "id": question["id"],
            "question": question["question"],
            "status": "skip",
            "notes": notes or ["no expected entities resolved"],
        }

    rows = []
    for ent in resolved_entities:
        rows.extend(repo.find_mentions(entity_id=ent.id, limit=limit))

    distinct_episodes = {r.episode_id for r in rows}
    fragment_hits = []
    if expected_fragments:
        for frag in expected_fragments:
            hit_episodes = {r.episode_id for r in rows if frag in (r.mention.quote_excerpt or "").lower()}
            fragment_hits.append((frag, len(hit_episodes)))
        missing = [f for f, n in fragment_hits if n == 0]
        if missing:
            notes.append(f"fragments not found in any returned quote: {missing}")

    notes.append(
        f"resolved {len(resolved_entities)}/{len(expected_entities)} entities, "
        f"{len(rows)} mentions across {len(distinct_episodes)} episode(s)"
    )

    if not rows:
        return {
            "id": question["id"],
            "question": question["question"],
            "status": "skip",
            "notes": notes + ["entity exists but no resolved mentions yet"],
        }

    status = "pass"
    if len(distinct_episodes) < min_eps:
        notes.append(f"min_distinct_episodes not met: got {len(distinct_episodes)}, need {min_eps}")
        status = "fail"
    if expected_fragments and any(n == 0 for _, n in fragment_hits):
        status = "fail"

    return {
        "id": question["id"],
        "question": question["question"],
        "status": status,
        "notes": notes,
    }


def _lazy_entity_path(entity_repository):
    """``api_entities.entity_page_path`` for the analytics report (spec
    #115), imported on first use so the CLI doesn't load the web routes
    at startup."""

    def resolve(entity_id: str):
        from .web.routes.api_entities import entity_page_path

        return entity_page_path(entity_repository, entity_id)

    return resolve


def _pct_cell(numerator: int, denominator: int, pct, width: int = 0) -> str:
    """``42.0% (21/50)`` right-aligned to ``width``, dimmed when the group is
    too small to read into. Pads before styling: ANSI codes would otherwise
    count towards the width and break the columns."""
    if denominator == 0:
        text = "—"
    else:
        shown = f"{pct * 100:.1f}%" if pct is not None else "—"
        text = f"{shown} ({numerator}/{denominator})"
    return _dim_if_small(text.rjust(width), denominator)


def _dim_if_small(text: str, n: int) -> str:
    """Dim ``text`` when ``n`` is under SMALL_GROUP (spec #95 D1)."""
    return click.style(text, dim=True) if n < SMALL_GROUP else text


def _fit(text: str, width: int) -> str:
    """``text`` cut to ``width`` with an ellipsis, padded to ``width``."""
    return (text if len(text) <= width else text[: width - 1] + "…").ljust(width)


def _render_content(content: ContentReport, top: int = 10) -> None:
    """Spec #103: top podcasts and episodes by readers, every category."""
    click.echo("\nContent: top podcasts by readers")
    if not content.podcasts:
        click.echo("  No reading or follows in this window.")
    else:
        click.echo(
            f"  {'Podcast':<36} {'Readers':>7} {'Change':>6} {'Followers':>9} {'New':>4} {'Listeners':>9}"
            f" {'Public views':>12}"
        )
    for p in content.podcasts[:top]:
        line = (
            f"  {_fit(p.title, 36)} {p.readers:>7} {p.change:>6}"
            f" {p.followers:>9} {p.new_follows:>4} {p.listeners:>9} {p.public_views:>12}"
        )
        click.echo(_dim_if_small(line, p.readers))

    click.echo("\nContent: top episodes by readers")
    if not content.episodes:
        click.echo("  No episodes read in this window.")
    for ep in content.episodes[:top]:
        label = f"{ep.podcast_title} — {ep.title}" + (" (imported)" if ep.imported else "")
        line = (
            f"  {_fit(label, 60)} {ep.readers:>3} readers, {ep.listeners} listeners, {ep.completions} completed,"
            f" {ep.public_views} public views"
        )
        click.echo(_dim_if_small(line, ep.readers))

    click.echo("\nContent: categories")
    for c in content.categories:
        line = (
            f"  {_fit(c.category, 28)} {c.readers:>3} readers ({c.change}), {c.followers} followers of {c.shows} shows,"
            f" {c.public_views} public views"
        )
        click.echo(_dim_if_small(line, c.readers))
    for note in content.notes:
        click.echo(click.style(f"Note: {note}", dim=True))


def _render_traffic(traffic: TrafficReport, top: int = 10) -> None:
    """Spec #115: signed-out public views, per kind, and the top pages."""
    click.echo(f"\nPublic traffic: {traffic.total} views (previous window {traffic.total_previous})")
    click.echo("  " + "  ".join(f"{kind} {n}" for kind, n in traffic.by_kind.items()))
    days = "  ".join(f"{d.day:%m-%d} {d.total}" for d in traffic.days[-14:])
    click.echo(click.style(f"  per day: {days}", dim=True))
    if not traffic.top_pages:
        click.echo("  No public views in this window.")
    for page in traffic.top_pages[:top]:
        label = page.title or f"(gone) {page.kind} {page.object_id}"
        if page.parent_title:
            label = f"{page.parent_title} — {label}"
        click.echo(f"  {page.views:>6} ({page.views_previous:>5} before)  {page.kind:<8} {_fit(label, 60)}")
    for note in traffic.notes:
        click.echo(click.style(f"Note: {note}", dim=True))


def _render_scorecard(scorecard) -> None:
    """The spec #111 Scorecard: each metric's newest graded week, then the
    last weeks oldest first, then the guardrails."""
    click.echo("Scorecard (spec #111)")
    for metric in scorecard.metrics:
        graded = [p for p in metric.points if p.eligible]
        latest = _pct_cell(graded[-1].reached, graded[-1].eligible, graded[-1].pct) if graded else "—"
        week = f"  week of {graded[-1].week_start:%Y-%m-%d}" if graded else ""
        click.echo(f"  {metric.label:<18} {metric.readers:<8} {latest}{week}")
        trend = "  ".join(f"{p.pct * 100:.0f}%" if p.pct is not None else "—" for p in metric.points)
        click.echo(click.style(f"    last {len(metric.points)} weeks: {trend}", dim=True))
    for guard in scorecard.guardrails:
        value = guard.value if guard.value is not None else "see PostHog"
        click.echo(f"  Guardrail: {guard.label}: {value} ({guard.detail})")
    since = f"{scorecard.connector_days_since:%Y-%m-%d}" if scorecard.connector_days_since else "none yet"
    click.echo(f"  Opted out of usage analytics: {scorecard.opted_out}. Connector days since: {since}.")
    for note in scorecard.notes:
        click.echo(click.style(f"  Note: {note}", dim=True))


def _render_analytics(report) -> None:
    """Plain-text Layer A report for the operator's terminal."""
    window = report.window
    click.echo(CLIFormatter.format_header(f"Product analytics — last {report.range}"))
    click.echo(f"Window: {window.start:%Y-%m-%d} → {window.end:%Y-%m-%d %H:%M} UTC\n")

    _render_scorecard(report.scorecard)
    click.echo("")

    click.echo(f"Signups: {report.signups.total}")
    for source, n in sorted(report.signups.by_source.items(), key=lambda kv: -kv[1]):
        click.echo(f"  {source:<16} {n}")

    click.echo("\nActivation (all sources)")
    for step in report.activation.overall.steps:
        median = f"median {step.median_hours:.1f} h" if step.median_hours is not None else ""
        click.echo(f"  {step.label:<38} {_pct_cell(step.reached, step.eligible, step.pct, 18)}  {median}")
    for group in report.activation.by_source:
        cells = "  ".join(_pct_cell(s.reached, s.eligible, s.pct) for s in group.steps)
        click.echo(f"  · {group.source} ({group.signups}): {cells}")

    weeks = report.cohorts.weeks
    click.echo(f"\nRetention by signup week, last {len(report.cohorts.rows)} weeks (active in week N after signup)")
    click.echo("  " + f"{'Week of':<11} {'Users':>5}  " + "  ".join(f"{'Wk ' + str(w):>18}" for w in weeks))
    for row in report.cohorts.rows:
        cells = "  ".join(_pct_cell(c.active, c.eligible, c.pct, 18) if c.eligible else " " * 18 for c in row.cells)
        click.echo(f"  {row.week_start:%Y-%m-%d}  {row.size:>5}  {cells}")

    e = report.engagement
    click.echo("\nEngagement")
    click.echo(f"  Active users: {e.active_users}")
    per_week = f"{e.reads_per_active_user_per_week:.2f}" if e.reads_per_active_user_per_week is not None else "—"
    click.echo(f"  Episodes read: {e.reads} ({per_week} per active user per week)")
    opened = f"{e.opened_ratio * 100:.0f}%" if e.opened_ratio is not None else "—"
    click.echo(f"  Briefings opened: {e.briefings_opened} of {e.briefings_generated} ({opened})")
    click.echo(f"  Follows: {e.follows}")

    _render_content(report.content)
    _render_traffic(report.traffic)

    click.echo("")
    for note in report.notes:
        click.echo(click.style(f"Note: {note}", dim=True))


@main.command()
@click.option(
    "--range",
    "range_",
    type=click.Choice(list(ALLOWED_RANGES)),
    default=DEFAULT_RANGE,
    show_default=True,
    help=f"Window for signups, activation and engagement (retention always covers {COHORT_ROWS} weeks).",
)
@click.option("--json", "json_output", is_flag=True, help="Print the report as JSON.")
@click.option("--scorecard", "scorecard_only", is_flag=True, help="Print only the spec #111 Scorecard.")
@click.pass_context
@require_config
@log_command
def analytics(ctx, range_, json_output, scorecard_only):
    """Product analytics from product tables: Scorecard, signups, activation, retention (specs #95, #111).

    Admin accounts and the single-user local account are excluded. Needs
    multi-user mode on Postgres; otherwise says so and exits 0.
    """
    service = ctx.obj.analytics_service
    if service is None or not service.available:
        if json_output:
            click.echo(json.dumps({"available": False}))
        else:
            click.echo("Analytics is off (needs MULTI_USER=true and Postgres).")
        return

    if scorecard_only:
        scorecard = service.scorecard()
        if json_output:
            click.echo(json.dumps({"available": True, "scorecard": scorecard.model_dump(mode="json")}, indent=2))
        else:
            _render_scorecard(scorecard)
        return

    report = service.report(range_)
    if json_output:
        click.echo(json.dumps({"available": True, **report.model_dump(mode="json")}, indent=2))
        return
    _render_analytics(report)


@main.command()
@click.option("--host", "-h", default="127.0.0.1", help="Host to bind to (default: 127.0.0.1)")
@click.option("--port", "-p", default=8000, type=int, help="Port to bind to (default: 8000)")
@click.option("--reload", is_flag=True, help="Enable auto-reload for development")
@click.option("--workers", "-w", default=1, type=int, help="Number of worker processes (default: 1)")
@click.pass_context
@require_config
@log_command
def server(ctx, host, port, reload, workers):
    """Start the web server for webhooks and API.

    The web server provides:
    - Webhook endpoints for receiving transcription callbacks (ElevenLabs)
    - Health check and status endpoints
    - REST API for podcast management (future)
    - Web UI for browsing content (future)

    Examples:
        thestill server                      # Start on localhost:8000
        thestill server --port 8080          # Custom port
        thestill server --host 0.0.0.0       # Bind to all interfaces
        thestill server --reload             # Auto-reload for development
    """
    try:
        import uvicorn

        from .web.app import create_app
    except ImportError as e:
        click.echo(f"❌ Web server dependencies not installed: {e}", err=True)
        click.echo("   Install with: pip install 'thestill[web]'", err=True)
        ctx.exit(1)

    config = ctx.obj.config

    click.echo("🌐 Starting thestill web server...")
    click.echo(f"   Host: {host}")
    click.echo(f"   Port: {port}")
    click.echo(f"   Storage: {config.storage_path}")
    click.echo(f"   Database: {config.database_path}")

    if reload:
        click.echo("   Mode: Development (auto-reload enabled)")
    else:
        click.echo(f"   Workers: {workers}")

    click.echo("")
    click.echo(f"📡 Webhook URL: http://{host}:{port}/webhook/elevenlabs/speech-to-text")
    click.echo(f"📊 Status URL: http://{host}:{port}/api/status")
    click.echo(f"📚 API Docs: http://{host}:{port}/docs")
    click.echo("")

    # Create app with existing config to share services
    app = create_app(config)

    # Run uvicorn. ``timeout_graceful_shutdown`` caps the connection-drain
    # wait on SIGTERM/SIGINT: the default (None) waits for in-flight requests
    # FOREVER, and the SSE progress streams (/api/commands/task/*/progress)
    # are effectively infinite requests — one open web-UI tab made SIGTERM
    # hang for a full 30s keepalive cycle (measured), reading as "server
    # ignores SIGTERM". 5s lets normal requests finish and force-closes
    # long-lived streams (SSE clients auto-reconnect).
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=reload,
        workers=workers if not reload else 1,  # Can't use workers with reload
        log_level="info",
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
