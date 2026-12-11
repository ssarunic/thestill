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
Podcast API endpoints for Thestill web UI.

Provides access to podcasts, episodes, and follow/unfollow functionality.
"""

from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from structlog import get_logger

from ...models.entities import display_name
from ...models.user import User
from ...repositories.sqlite_podcast_repository import SYNTHETIC_AUDIO_IMPORTS_ID
from ...services.analytics_sink import DriftAlignmentResult, DriftOutcome, DriftSwState, Follow, Unfollow, follow_source
from ...services.audio_address import resolver as audio_address_resolver
from ...services.follower_service import AlreadyFollowingError, NotFollowingError, PodcastNotFoundError
from ...services.playback import build_playback_manifest
from ...services.podcast_add import add_podcast_and_auto_follow
from ...services.podcast_service import PodcastWithIndex
from ...services.public_summary_quotes import episode_summary_quotes
from ...services.quote_share_service import card_text
from ...utils.duration import format_duration
from ...utils.episode_origin import derive_episode_origin
from ...utils.language_config import normalize_language_code
from ..analytics_request import capture_event
from ..dependencies import AppState, get_app_state, get_current_user, is_effective_admin, require_auth
from ..permissions import DRIFT_ALIGN, require_permission
from ..responses import api_response, conflict, etag_json_response, not_found, paginated_response

logger = get_logger(__name__)

router = APIRouter()


def _visible_failure_reason(reason: Optional[str], user: User, state: AppState) -> Optional[str]:
    """Raw failure reasons are operator information.

    They carry provider error strings, URLs and storage details; ordinary
    users see that an episode failed (``is_failed`` / ``failure_type``)
    but not why. Admins (and the single-user operator) get the text.
    """
    return reason if is_effective_admin(user, state.config) else None


class ResolvePodcastRequest(BaseModel):
    """Request body for the resolve-podcast endpoint."""

    url: str


@router.post("/resolve")
def resolve_podcast(
    request: ResolvePodcastRequest,
    state: AppState = Depends(get_app_state),
) -> dict:
    """
    Resolve a podcast URL to a local slug, creating the row if needed.

    This is the "lazy import" path used by the Top Podcasts list when a user
    clicks a chart entry that hasn't been imported yet. The synchronous part
    only fetches RSS metadata and persists the ``podcasts`` row (~1–2s); the
    episode discovery is a ``REFRESH_FEED`` task enqueued through the
    refresh-on-open service (spec #74) so the caller can navigate to the
    detail page immediately and watch episodes fill in. A queue row — not a
    daemon thread — means the first discovery is observable
    (``refresh_pending``), retried on failure, and re-triggerable by a later
    open if it never completed.

    Unlike ``POST /api/commands/add``, this endpoint:
      - does NOT auto-follow the podcast for the caller in multi-user
        mode (in single-user mode the default user is auto-followed —
        spec #63, or the universal follower gate would never refresh it)
      - does NOT use the single-instance task manager, so multiple resolves
        can run in parallel (FastAPI runs sync defs in a threadpool)
      - returns the slug synchronously, never a job ID

    The operation is idempotent: calling it with a URL that already maps to
    an existing podcast simply returns the existing slug (``is_new=False``)
    without re-fetching the feed.
    """
    url = request.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")

    # ``podcast_service.add_podcast`` is idempotent and resolves Apple/YouTube
    # URLs to a canonical RSS URL before checking existence, so we can't tell
    # "new vs existing" from the URL alone. ``is_new`` (informational) keys
    # off ``last_processed``, which stays ``None`` until a refresh has
    # persisted a dated episode; the refresh decision itself is the
    # service's (queue state + cooldowns), never this watermark.
    try:
        podcast = add_podcast_and_auto_follow(
            state.podcast_service,
            state.follower_service,
            state.auth_service,
            state.config,
            url,
            new_feed_precheck=state.abuse.new_feed_precheck if state.abuse else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if podcast is None:
        raise HTTPException(
            status_code=400,
            detail="Failed to resolve podcast — the URL may be invalid or unreachable.",
        )

    is_new = podcast.last_processed is None

    # Spec #73 follow-up: the detail page renders "Apple Podcasts" / "YouTube"
    # links from the local row, so copy them across from the chart entry
    # (matched on ``rss_url``). Runs for existing rows too — that is the
    # backfill for podcasts imported before the columns existed — and is a
    # no-op for URLs that aren't on any chart.
    chart_urls = state.repository.sync_podcast_chart_urls(str(podcast.id))

    refresh_pending = False
    if state.refresh_on_open is not None:
        refresh_pending = state.refresh_on_open.maybe_trigger(str(podcast.id)).pending
    else:  # hand-built fixtures only; production wiring always passes the service
        logger.warning("resolve_podcast_refresh_service_missing", podcast_id=podcast.id)

    logger.info(
        "podcast_resolved",
        podcast_id=podcast.id,
        podcast_slug=podcast.slug,
        is_new=is_new,
        refresh_pending=refresh_pending,
        has_apple_url=bool(chart_urls.get("apple_url")),
        has_youtube_url=bool(chart_urls.get("youtube_url")),
    )

    return api_response(
        {
            "podcast_slug": podcast.slug,
            "podcast_id": podcast.id,
            "is_new": is_new,
            "refresh_pending": refresh_pending,
        }
    )


@router.get("")
def get_podcasts(
    limit: int = 12,
    offset: int = 0,
    q: Optional[str] = None,
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> dict:
    """
    Get podcasts the current user follows with pagination.

    Returns only podcasts that the authenticated user is following.
    Requires authentication.

    Args:
        limit: Maximum number of podcasts to return (default 12)
        offset: Number of podcasts to skip for pagination (default 0)
        q: Optional case-insensitive filter on podcast title or author

    Returns:
        List of followed podcasts with their metadata, episode counts, and pagination info.
    """
    # Get IDs of podcasts the user follows
    followed_podcast_ids = state.follower_repository.get_followed_podcast_ids(user.id)

    # Spec #69 Phase 4 — filter/search/paginate in SQL instead of hydrating
    # the whole corpus (every episode of every podcast) per page view. The
    # filter runs before pagination so `total` reflects the filtered set
    # and infinite scroll pages stay consistent with the query.
    rows, total = state.repository.list_podcast_rows(podcast_ids=followed_podcast_ids, q=q, limit=limit, offset=offset)

    # Add is_following flag (always true for this endpoint). ``index`` was
    # only ever consumed as a stable list key — page position serves that.
    podcast_dicts = []
    for i, row in enumerate(rows):
        podcast_dict = PodcastWithIndex(index=offset + i + 1, **row).model_dump()
        podcast_dict["is_following"] = True
        podcast_dicts.append(podcast_dict)

    return paginated_response(
        items=podcast_dicts,
        total=total,
        offset=offset,
        limit=limit,
        items_key="podcasts",
    )


@router.get("/{podcast_slug}")
def get_podcast(
    podcast_slug: str,
    state: AppState = Depends(get_app_state),
    user: Optional[User] = Depends(get_current_user),
) -> dict:
    """
    Get a specific podcast by slug.

    Args:
        podcast_slug: URL-safe podcast identifier

    Returns:
        Podcast details with episode count.
    """
    # Spec #69 Phase 4 — metadata + counts in one light query; previously
    # this hydrated the podcast's whole back catalog AND rescanned the full
    # corpus just to recover episode counts. ``index`` (a legacy list
    # position nothing renders on this page) is pinned to 0.
    row = state.repository.get_podcast_row_by_slug(podcast_slug)

    if not row:
        not_found("Podcast", podcast_slug)

    is_following = bool(user) and state.follower_repository.exists(user.id, row["id"])

    # Spec #74 — an open is a demand signal the follower gate can't see.
    # Enqueue at most one REFRESH_FEED for this feed (coalesced with the
    # lazy-import discovery and scheduler tasks; throttled by the feed's
    # cooldowns). ``refresh_pending`` tells the UI to poll until it lands.
    refresh_pending = False
    if state.refresh_on_open is not None:
        refresh_pending = state.refresh_on_open.maybe_trigger(row["id"]).pending

    # PodcastWithIndex normalizes the row (ISO-string datetimes from the
    # SQLite backend become datetime objects) so the response shape is
    # backend-independent.
    info = PodcastWithIndex(index=0, **row)

    return api_response(
        {
            "podcast": {
                "id": info.id,
                "index": info.index,
                "title": info.title,
                "description": info.description,
                "rss_url": info.rss_url,
                "slug": info.slug,
                "image_url": info.image_url,
                "primary_category": info.primary_category,
                "primary_subcategory": info.primary_subcategory,
                "secondary_category": info.secondary_category,
                "secondary_subcategory": info.secondary_subcategory,
                # ``last_processed`` is the discovery watermark (newest episode
                # pub_date); ``last_processed_at`` is the wall-clock processing
                # time the UI's "last processed" indicator should use.
                "last_processed": info.last_processed.isoformat() if info.last_processed else None,
                "last_processed_at": info.last_processed_at.isoformat() if info.last_processed_at else None,
                "episodes_count": info.episodes_count,
                "episodes_processed": info.episodes_processed,
                "is_following": is_following,
                # Spec #74 — True while an open-triggered (or any) REFRESH_FEED
                # for this podcast is queued or running.
                "refresh_pending": refresh_pending,
                # THES-146: New metadata fields
                "author": info.author,
                "explicit": info.explicit,
                "show_type": info.show_type,
                "website_url": info.website_url,
                "is_complete": info.is_complete,
                "copyright": info.copyright,
                # Chart-sourced store links (spec #73 follow-up); null when
                # the podcast is not on any Top Podcasts chart.
                "apple_url": info.apple_url,
                "youtube_url": info.youtube_url,
                # Spec #87 — publisher-provided Spotify show link.
                "spotify_url": info.spotify_url,
            },
        }
    )


@router.get("/{podcast_slug}/episodes")
def get_podcast_episodes(
    podcast_slug: str,
    # Server-side cap as on /api/episodes (spec #69 Phase 6.4); the UI pages by 20.
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    since_hours: Optional[int] = Query(None, ge=0),
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> dict:
    """
    Get episodes for a specific podcast with pagination.

    Args:
        podcast_slug: URL-safe podcast identifier
        limit: Maximum number of episodes to return (default 20)
        offset: Number of episodes to skip for pagination (default 0)
        since_hours: Only include episodes published in last N hours

    Returns:
        List of episodes with their metadata, processing status, and pagination info.
    """
    # Light metadata lookup + one SQL page. This previously hydrated the
    # podcast's whole back catalog three times and, via get_podcasts(), every
    # episode of every podcast just to compute ``podcast_index`` (~1 + P
    # queries per page view). ``podcast_index`` is a legacy CLI list position
    # nothing renders here, pinned to 0 as on ``GET /{podcast_slug}``.
    row = state.repository.get_podcast_row_by_slug(podcast_slug)
    if not row:
        not_found("Podcast", podcast_slug)

    episodes, total = state.podcast_service.get_episode_page(
        row["id"], row["slug"], limit=limit, offset=offset, since_hours=since_hours
    )

    items = []
    for e in episodes:
        item = e.model_dump()
        item["failure_reason"] = _visible_failure_reason(item.get("failure_reason"), user, state)
        items.append(item)

    return paginated_response(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
        items_key="episodes",
    )


@router.get("/{podcast_slug}/episodes/{episode_slug}")
def get_episode_by_slugs(
    podcast_slug: str,
    episode_slug: str,
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> dict:
    """
    Get a specific episode by podcast slug and episode slug.

    Args:
        podcast_slug: URL-safe podcast identifier
        episode_slug: URL-safe episode identifier

    Returns:
        Episode details with metadata.
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)

    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")

    podcast, episode = result
    alternate_enclosures = state.repository.get_alternate_enclosures(episode.id)
    origin, import_kind = derive_episode_origin(episode.canonical_id)
    # Spec #87 — found platform links only (not-found markers never leave the repo).
    platform_links = [
        {"platform": link.platform, "url": link.url} for link in state.repository.get_platform_links(episode.id)
    ]
    listening = state.listening_service.get_summary(user.id, episode.id) if state.listening_service else None

    return api_response(
        {
            "episode": {
                "id": episode.id,
                "podcast_id": podcast.id,
                "podcast_slug": podcast.slug,
                "podcast_title": podcast.title,
                # Spec #76 §3.6 — the Information list reads show facts from
                # this one response; ``podcast`` is already loaded by the
                # slug lookup, so these cost no extra query.
                "podcast_author": podcast.author,
                "podcast_language": podcast.language,
                # Spec #117 — the header's Follow: shown when the show is a
                # real one (bare audio imports sit under a synthetic parent
                # nobody can follow) and the caller doesn't follow it yet.
                "podcast_is_following": bool(state.follower_repository.exists(user.id, podcast.id)),
                "podcast_followable": podcast.id != SYNTHETIC_AUDIO_IMPORTS_ID,
                "origin": origin,
                "import_kind": import_kind,
                "platform_links": platform_links,
                "title": episode.title,
                "description": episode.description,
                "description_html": episode.description_html,
                "slug": episode.slug,
                "pub_date": episode.pub_date.isoformat() if episode.pub_date else None,
                "audio_url": str(episode.audio_url),
                # Spec #61 §4 — playback-asset manifest. Audio-only episodes
                # emit kind 'audio' with the existing URL (no client break);
                # RSS video-enclosure episodes emit a video asset + poster;
                # video/youtube alternate enclosures add the opt-in youtube
                # asset (spec #62).
                "playback": build_playback_manifest(episode, alternate_enclosures),
                "duration": episode.duration,
                "duration_formatted": format_duration(episode.duration) if episode.duration else None,
                "external_id": episode.external_id,
                "state": episode.state.value,
                "has_transcript": bool(episode.clean_transcript_path),
                "has_summary": bool(episode.summary_path),
                "image_url": episode.image_url,
                "podcast_image_url": podcast.image_url,
                # THES-146: New metadata fields
                "explicit": episode.explicit,
                "episode_type": episode.episode_type,
                "episode_number": episode.episode_number,
                "season_number": episode.season_number,
                "website_url": episode.website_url,
                # Failure info
                "is_failed": episode.is_failed,
                "failed_at_stage": episode.failed_at_stage,
                "failure_reason": _visible_failure_reason(episode.failure_reason, user, state),
                "failure_type": episode.failure_type.value if episode.failure_type else None,
                "failed_at": episode.failed_at.isoformat() if episode.failed_at else None,
            },
            # Spec #90 — the caller's listening progress, or null.
            "listening": listening.model_dump(mode="json") if listening else None,
        }
    )


@router.get("/{podcast_slug}/episodes/{episode_slug}/transcript")
def get_episode_transcript_by_slugs(
    podcast_slug: str,
    episode_slug: str,
    request: Request,
    state: AppState = Depends(get_app_state),
) -> Response:
    """
    Get the transcript for an episode by slugs.

    Returns cleaned transcript if available, otherwise falls back to raw transcript.

    Args:
        podcast_slug: URL-safe podcast identifier
        episode_slug: URL-safe episode identifier

    Returns:
        Markdown transcript content with type indicator ("cleaned" or "raw").
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)

    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")

    podcast, episode = result

    # ``episode`` is already resolved above via repository.get_episode_by_slug.
    # Use the ``_for_episode`` service methods so the three transcript
    # fetches don't each re-walk the podcast/episode lookup.
    transcript_result = state.podcast_service.get_transcript_for_episode(episode)

    response_payload: dict = {
        "episode_id": episode.id,
        "episode_title": episode.title,
        "content": transcript_result.content,
        "available": transcript_result.transcript_type is not None,
        "transcript_type": transcript_result.transcript_type,
    }

    segmented = state.podcast_service.get_segmented_transcript_for_episode(episode)
    if segmented is not None:
        response_payload["segments"] = segmented.annotated.model_dump()
        # Spec #116 — only name a sync track the reader may use: the one
        # this cleaned transcript was stamped with, while it is still the
        # episode's current track. Otherwise null, so the client does not
        # fetch one.
        sync_tracks = getattr(state, "sync_track_service", None)
        response_payload["segments"]["sync_track_generation"] = (
            sync_tracks.usable_generation(episode.id, segmented.annotated.sync_track_generation)
            if sync_tracks is not None
            else None
        )
        # Spec #69 Phase 6.3 — don't double-ship the transcript: when the
        # segmented structure is present the reader renders from it and
        # never reads ``content`` (the markdown is the segments' text again,
        # so shipping both ~doubles the payload). ``content`` stays a string
        # for the wire contract; the fallback viewer only mounts when
        # ``segments`` is absent.
        response_payload["content"] = ""

    # Write-once resource: content-hash ETag + revalidation (Phase 6.2).
    return etag_json_response(request, response_payload)


#: More than any one episode has public quotes (spec #94 caps its own list the same way).
@router.get("/{podcast_slug}/episodes/{episode_slug}/quote-shares")
def get_episode_quote_shares(
    podcast_slug: str,
    episode_slug: str,
    state: AppState = Depends(get_app_state),
) -> dict:
    """The episode's quotes a reader can share from the transcript (spec #114).

    Only quotes that are already public (spec #120: the public episode
    page's quotes, the summary's Best Quotes checked against the transcript
    and its speakers, and that read on their own), each with its short link
    id, the transcript turn it comes from and its bullet in the summary, so
    the reader can put a share icon on both. Sharing one makes nothing public that was not
    already. Empty where there are no public pages to share to.
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)
    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")
    podcast, episode = result
    service = getattr(state, "quote_share_service", None)
    if service is None or not (state.config.multi_user and state.config.public_pages_enabled):
        return api_response({"shares": []})
    from ..public_access import get_public_visibility

    if not get_public_visibility(state).episode_is_public(podcast.id, episode):
        return api_response({"shares": []})
    # Spec #120: the public quotes are the summary's checked Best Quotes.
    found = episode_summary_quotes(state.podcast_service, state.entity_repository, service, podcast, episode)
    shares = [
        {
            "id": item.share_id,
            "segment_id": item.quote.segment_id,
            # The card's words, as the card, the landing and a share sheet show them.
            "text": card_text(item.quote.text) or item.quote.text,
            "start_seconds": item.quote.start_ms // 1000,
            "speaker": display_name(item.quote.speaker.name),
            # The quote's bullet in the summary, for the share button there:
            # its citation id when it has one, and the words as written.
            "cite_id": item.quote.cite_id,
            "quote": item.quote.text,
        }
        for item in found
        if item.share_id
    ]
    return api_response({"shares": shares})


@router.get("/{podcast_slug}/episodes/{episode_slug}/sync-track/{generation}")
def get_episode_sync_track(
    podcast_slug: str,
    episode_slug: str,
    generation: str,
    state: AppState = Depends(get_app_state),
) -> Response:
    """The episode's sync track (spec #116), as the binary file.

    ``generation`` comes from ``segments.sync_track_generation`` of the
    transcript payload. A generation that is not the episode's current one
    is a 404, so a track can never be paired with a transcript it does not
    describe; and because the generation is in the URL, the response is
    immutable and cached for a year.
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)
    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")
    _, episode = result

    sync_tracks = getattr(state, "sync_track_service", None)
    payload = sync_tracks.read_current(episode.id, generation) if sync_tracks is not None else None
    if payload is None:
        not_found("Sync track", f"{podcast_slug}/{episode_slug}/{generation}")
    return Response(
        content=payload,
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get("/{podcast_slug}/episodes/{episode_slug}/audio")
def get_episode_audio(
    podcast_slug: str,
    episode_slug: str,
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> Response:
    """Redirect to an ``https`` address of the episode's audio.

    The reader plays an ``http`` enclosure through this address, because a
    browser will not load ``http`` media into an ``https`` page and not
    every host survives the browser's own retry over ``https`` (see
    ``services/audio_address``). Used by Safari, where that retry fails. The audio itself is still fetched by the
    listener from the publisher's host: this only answers where it is.

    502 when no ``https`` address of the audio can be reached; the player
    then says that the audio could not be loaded.
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)
    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")
    _, episode = result

    # Per listener: one listener keeps one copy of the episode for a whole
    # play, and the publisher still sees one request per listener.
    target = audio_address_resolver.playable_url(str(episode.audio_url), listener=str(user.id))
    if target is None:
        raise HTTPException(status_code=502, detail="The audio for this episode could not be reached over https.")
    # Never cached: the address is usually signed and expires.
    return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})


#: A drift report is a handful of spans; anything larger is not one. Enforced
#: by ``BodySizeLimitMiddleware`` (see ``app.py``), before the body is read.
DRIFT_OUTCOME_MAX_BYTES = 4096


class DriftSpan(BaseModel):
    """Transcript time ``[src_start, src_end]`` plays ``offset`` seconds
    later in the listener's copy."""

    model_config = ConfigDict(extra="forbid")

    src_start: float = Field(ge=-86400, le=86400, allow_inf_nan=False)
    src_end: float = Field(ge=-86400, le=86400, allow_inf_nan=False)
    offset: float = Field(ge=-86400, le=86400, allow_inf_nan=False)


class DriftOutcomeRequest(BaseModel):
    """What the browser made of one attempt to align an episode (spec #116
    section 7.2). Nothing here identifies the listener."""

    model_config = ConfigDict(extra="forbid")

    generation: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    outcome: DriftOutcome
    spans: List[DriftSpan] = Field(default_factory=list, max_length=64)
    gaps_confirmed_s: Optional[float] = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    unresolved_s: Optional[float] = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    listener_ads_s: Optional[float] = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    coverage: Optional[float] = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    anchors_total: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    anchors_hit: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    anchors_inlier: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    anchors_outlier: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    verify_length_ok: Optional[bool] = None
    verify_ranges_checked: Optional[int] = Field(default=None, ge=0, le=100_000)
    verify_ranges_matched: Optional[int] = Field(default=None, ge=0, le=100_000)
    # How the service worker stood for this play; says why a check is missing.
    sw_state: Optional[DriftSwState] = None
    # 0 for a play's first report; higher when a later range of the same play
    # changed its verdict.
    revision: int = Field(default=0, ge=0, le=10)
    # Whether the browser put the map in force in its player for this play.
    applied: bool = False
    # A host name only, never a URL: no scheme, path, query or port.
    audio_host: Optional[str] = Field(default=None, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")
    audio_bytes: Optional[int] = Field(default=None, ge=0, le=1 << 40)
    fetched_bytes: Optional[int] = Field(default=None, ge=0, le=1 << 40)
    fetch_ms: Optional[int] = Field(default=None, ge=0, le=3_600_000)
    fit_ms: Optional[int] = Field(default=None, ge=0, le=3_600_000)
    # Which copy was aligned: the element's own (named by the service
    # worker) or a fresh one asked through the enclosure URL.
    copy_source: Optional[Literal["element", "enclosure"]] = None
    # Family and major version, for example "Safari 27".
    browser: Optional[str] = Field(default=None, max_length=40, pattern=r"^[A-Za-z][A-Za-z ]{0,30} \d{1,4}$")
    error: Optional[str] = Field(default=None, max_length=120, pattern=r"^[A-Za-z0-9_ .:-]+$")


@router.post("/{podcast_slug}/episodes/{episode_slug}/drift-outcome")
def report_drift_outcome(
    podcast_slug: str,
    episode_slug: str,
    body: DriftOutcomeRequest,
    request: Request,
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_permission(DRIFT_ALIGN)),
) -> dict:
    """Record what a browser made of aligning this episode (spec #116).

    Only a session that holds ``drift.align`` aligns, so only one reports.

    The report is logged as ``drift_map_reported`` and its summary goes to
    usage analytics as ``drift_alignment_result``. It changes nothing: the
    map itself lives in the browser. A report for a generation that is not
    the episode's current track is still logged, marked as stale, because a
    reader can hold an older transcript open across a re-transcription.
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)
    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")
    podcast, episode = result

    sync_tracks = getattr(state, "sync_track_service", None)
    current = sync_tracks.usable_generation(episode.id, body.generation) if sync_tracks is not None else None

    fields = body.model_dump(exclude={"generation", "spans"})
    spans = [span.model_dump() for span in body.spans]
    max_offset_s = max((abs(span.offset) for span in body.spans), default=0.0)
    # An applied map whose ranges did not all match the fetched copy means
    # the checks of section 4 step 6 let a wrong map through.
    unmatched = (
        body.verify_ranges_checked is not None
        and body.verify_ranges_matched is not None
        and body.verify_ranges_matched < body.verify_ranges_checked
    )
    # A map may only be in force when both checks passed. Reported otherwise,
    # the browser moved seeks on a map it could not tie to the audio playing.
    applied_unverified = body.applied and (
        body.outcome != "aligned" or body.verify_length_ok is not True or not body.verify_ranges_checked or unmatched
    )
    verification_bug = (body.outcome == "aligned" and unmatched) or applied_unverified
    log = logger.error if verification_bug else logger.info
    log(
        "drift_map_reported",
        episode_id=episode.id,
        podcast_id=podcast.id,
        generation=body.generation,
        generation_current=current is not None,
        spans=spans,
        span_count=len(spans),
        max_offset_s=round(max_offset_s, 3),
        **fields,
    )
    capture_event(
        state,
        request,
        DriftAlignmentResult(
            outcome=body.outcome,
            audio_host=body.audio_host,
            browser=body.browser,
            span_count=len(spans),
            max_offset_s=round(max_offset_s, 1),
            coverage=body.coverage,
            anchors_total=body.anchors_total,
            anchors_hit=body.anchors_hit,
            verify_length_ok=body.verify_length_ok,
            verify_ranges_checked=body.verify_ranges_checked,
            verify_ranges_matched=body.verify_ranges_matched,
            sw_state=body.sw_state,
            revision=body.revision,
            applied=body.applied,
            fetch_ms=body.fetch_ms,
            fit_ms=body.fit_ms,
            copy_source=body.copy_source,
        ),
        user=user,
    )
    return api_response({"accepted": True})


@router.get("/{podcast_slug}/episodes/{episode_slug}/summary")
def get_episode_summary_by_slugs(
    podcast_slug: str,
    episode_slug: str,
    request: Request,
    lang: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2,3}$"),
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> Response:
    """
    Get the summary for an episode by slugs.

    Args:
        podcast_slug: URL-safe podcast identifier
        episode_slug: URL-safe episode identifier

    Returns:
        Summary Markdown content.
    """
    result = state.repository.get_episode_by_slug(podcast_slug, episode_slug)

    if not result:
        not_found("Episode", f"{podcast_slug}/{episode_slug}")

    podcast, episode = result

    podcast_language = normalize_language_code(podcast.language)
    provider = None
    canonical_language = state.podcast_service.get_recorded_summary_language(episode)
    if canonical_language is None and episode.summary_path:
        try:
            from ...core.llm_provider import create_llm_provider_from_config

            provider = create_llm_provider_from_config(state.config)
            canonical_language = state.podcast_service.detect_and_record_summary_language(
                episode,
                podcast_language=podcast_language,
                provider=provider,
            )
        except Exception as exc:  # Legacy invariant is the safe no-provider fallback.
            logger.warning(
                "summary_language.detect_failed",
                episode_id=episode.id,
                error=str(exc),
            )
            canonical_language = "en"
    canonical_language = normalize_language_code(canonical_language, default=podcast_language)
    requested_language = normalize_language_code(lang, default=canonical_language) if lang else canonical_language
    summary = state.podcast_service.get_summary_for_episode(
        episode,
        language=requested_language,
        canonical_language=canonical_language,
    )

    # A missing non-canonical variant is generated synchronously on first
    # request, then served from FileStorage on subsequent requests.
    if summary is None and requested_language != canonical_language and episode.summary_path:
        if provider is None:
            from ...core.llm_provider import create_llm_provider_from_config

            provider = create_llm_provider_from_config(state.config)
        summary = state.podcast_service.get_or_create_summary_translation(
            episode,
            source_language=canonical_language,
            target_language=requested_language,
            provider=provider,
            user_id=user.id,
        )

    if summary is None:
        raise HTTPException(status_code=500, detail="Summary translation could not be generated")

    citations = None
    if not summary.startswith("N/A"):
        citations = state.podcast_service.get_summary_citations_for_episode(
            episode,
            summary,
            language=requested_language,
            canonical_language=canonical_language,
        )

    available_languages = state.podcast_service.get_available_summary_languages(
        episode,
        canonical_language=canonical_language,
    )

    # Write-once (per language) resource: content-hash ETag (Phase 6.2).
    return etag_json_response(
        request,
        {
            "episode_id": episode.id,
            "episode_title": episode.title,
            "content": summary,
            "available": not summary.startswith("N/A"),
            "citations": citations,
            "language": requested_language,
            "podcast_language": podcast_language,
            "canonical_language": canonical_language,
            "available_languages": available_languages,
        },
    )


# =============================================================================
# Follow/Unfollow Endpoints
# =============================================================================


@router.post("/{podcast_slug}/follow", status_code=201)
def follow_podcast(
    podcast_slug: str,
    request: Request,
    source: Optional[str] = Query(None, max_length=32),
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> dict:
    """
    Follow a podcast.

    Creates a follow relationship between the authenticated user and the podcast.
    Requires authentication.

    Args:
        podcast_slug: URL-safe podcast identifier
        source: where in the app the follow was made (spec #95 usage
            event only; unknown values count as ``other``)

    Returns:
        Success response with follow details.

    Raises:
        404: Podcast not found
        409: Already following this podcast
    """
    try:
        follower = state.follower_service.follow_by_slug(user.id, podcast_slug)
        capture_event(state, request, Follow(source=follow_source(source)), user=user)
        return api_response(
            {
                "message": "Successfully followed podcast",
                "podcast_slug": podcast_slug,
                "followed_at": follower.created_at.isoformat(),
            }
        )
    except PodcastNotFoundError:
        not_found("Podcast", podcast_slug)
    except AlreadyFollowingError:
        conflict(f"Already following podcast: {podcast_slug}")


@router.delete("/{podcast_slug}/follow", status_code=204)
def unfollow_podcast(
    podcast_slug: str,
    request: Request,
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
) -> Response:
    """
    Unfollow a podcast.

    Removes the follow relationship between the authenticated user and the podcast.
    The podcast remains in the system (can be re-followed via URL).
    Requires authentication.

    Args:
        podcast_slug: URL-safe podcast identifier

    Returns:
        204 No Content on success.

    Raises:
        404: Podcast not found or not following
    """
    try:
        state.follower_service.unfollow_by_slug(user.id, podcast_slug)
        capture_event(state, request, Unfollow(), user=user)
        return Response(status_code=204)
    except PodcastNotFoundError:
        not_found("Podcast", podcast_slug)
    except NotFollowingError:
        not_found("Follow relationship", podcast_slug)


@router.get("/{podcast_slug}/followers/count")
def get_podcast_follower_count(
    podcast_slug: str,
    state: AppState = Depends(get_app_state),
) -> dict:
    """
    Get the number of followers for a podcast.

    Args:
        podcast_slug: URL-safe podcast identifier

    Returns:
        Follower count for the podcast.

    Raises:
        404: Podcast not found
    """
    count = state.follower_service.get_follower_count_by_slug(podcast_slug)

    if count is None:
        not_found("Podcast", podcast_slug)

    return api_response(
        {
            "podcast_slug": podcast_slug,
            "follower_count": count,
        }
    )
