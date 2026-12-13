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
Import-arbitrary-episodes service (spec #31).

Lets a user paste an external URL and have the resulting episode land in
their inbox immediately. The pipeline (download → downsample → transcribe →
clean → summarize → entity branch) runs unchanged in the background; this
module only handles URL resolution, parent-podcast bootstrap, and inbox-row
creation.

Resolver lineup is pluggable. The current resolvers cover Apple Podcasts
episode links, YouTube videos, Spotify episode links (spec #79 — matched to
the show's public feed via the Apple directory) and direct audio URLs
(.mp3, .m4a, .opus, .ogg, .wav).
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, List, Literal, Optional, Protocol, Sequence, Tuple
from urllib.parse import urlparse, urlunparse

from structlog import get_logger
from urllib3.util.retry import Retry

from ..core.queue_manager import QueueManager, TaskStage
from ..core.spotify_resolver import SpotifyLinkResolver, SpotifyResolutionError, SpotifyShowLinkError
from ..models.inbox import InboxEntry
from ..repositories.inbox_repository import InboxRepository
from ..repositories.sqlite_podcast_repository import SqlitePodcastRepository
from ..utils.http_text import response_text
from ..utils.url_guard import guarded_session
from ..utils.url_patterns import (
    extract_apple_episode_id,
    extract_apple_podcast_id,
    is_apple_podcast_url,
    is_spotify_url,
    is_youtube_url,
    show_link_target,
)
from ..utils.youtube_errors import describe_youtube_failure
from .abuse.access_guard import NULL_GUARD, AccessGuard
from .abuse.quota_service import QuotaService, reserve_quota
from .inbox_service import enqueue_pipeline_for

logger = get_logger(__name__)

# Apple's ``itunes.apple.com/lookup`` endpoint returns HTTP 403 to non-browser
# User-Agents (our default ``thestill/1.0`` UA is blocked outright), so the
# resolver must present a browser-like UA to get a 200. 429/5xx are retried
# with backoff via the guarded session below.
_ITUNES_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)


# Audio file extensions recognised by ``BareAudioResolver``. Lower-case;
# matches are case-insensitive.
_BARE_AUDIO_EXTENSIONS = (".mp3", ".m4a", ".opus", ".ogg", ".wav")

# Tracking / analytics query params we drop during URL normalisation so the
# same logical episode shared with different campaign tags collapses to the
# same canonical id. Conservative list: only well-known tracking keys.
_TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmi",
    }
)


class ImportError(Exception):
    """Base exception for import failures.

    The message is user-facing: the web import route and the MCP
    ``import_episode`` tool relay it verbatim (spec #112). So it never embeds
    exception text — fixed wording, the caller's URL, ids and HTTP status
    codes only. Raise ``from exc`` and log the detail at the raise site.
    """


class UnsupportedUrlError(ImportError):
    """No registered resolver can handle this URL."""


class ResolverError(ImportError):
    """A resolver matched the URL but failed to build a CanonicalSource."""


_SHOW_LINK_LABELS = {"spotify": "Spotify show", "apple": "Apple Podcasts show", "youtube": "YouTube channel"}


class ShowLinkError(ResolverError):
    """The URL names a whole show (Spotify show, Apple show page, YouTube channel), not one episode.

    ``url`` is the show's canonical https link, not the pasted text. Callers
    can offer to follow it instead: "add podcast" accepts it.
    """

    def __init__(self, url: str, platform: str, message: Optional[str] = None) -> None:
        label = _SHOW_LINK_LABELS.get(platform, "show")
        super().__init__(
            message
            or f"This is a link to a {label}, not an episode. Paste one episode's link to import it, "
            "or follow the show instead."
        )
        self.url = url
        self.platform = platform


@dataclass(frozen=True)
class CanonicalParent:
    """
    A real parent podcast deduced from the URL.

    ``rss_url`` is the feed the existing refresh loop will use IF a user
    follows the auto-added podcast — it is captured at import time so
    follow-the-channel works without re-resolving the URL.
    """

    external_id: str
    rss_url: str
    title: str
    description: str = ""
    image_url: Optional[str] = None


@dataclass(frozen=True)
class CanonicalSource:
    """
    Normalised, resolver-issued description of an importable URL.

    ``parent`` is set by resolvers that can deduce the source podcast
    (YouTube channel, RSS feed). Bare-audio URLs leave it ``None`` and
    fall back to the synthetic audio-imports row.
    """

    kind: Literal["bare_audio", "youtube", "apple_episode", "rss_episode", "spotify_episode"]
    canonical_id: str  # e.g. "audio:<sha256>"
    audio_url: str  # what the download stage fetches
    title: str
    description: str = ""
    duration_seconds: Optional[int] = None
    pub_date: Optional[datetime] = None
    image_url: Optional[str] = None
    source_handle: str = ""  # display label (host for bare audio, channel for YouTube)
    external_id: str = ""  # episode-level external id (video_id for YouTube)
    parent: Optional[CanonicalParent] = None
    # The episode's RSS ``<guid>`` when the resolver knows it (iTunes
    # ``episodeGuid``). Matches the parent feed's ``external_id`` even after
    # the host moves the enclosure, which exact ``audio_url`` matching misses.
    feed_guid: Optional[str] = None


class Resolver(Protocol):
    """Pluggable URL → CanonicalSource adapter."""

    def matches(self, url: str) -> bool: ...

    def resolve(self, url: str) -> CanonicalSource: ...


def _normalise_url(url: str) -> str:
    """
    Stable form of a URL for canonical-id derivation.

    Lower-cases the host, strips tracking query params, drops the fragment.
    Path case is preserved — many CDNs treat the path as case-sensitive.
    """
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.port:
        host = f"{host}:{parsed.port}"
    if parsed.username or parsed.password:
        userinfo = parsed.username or ""
        if parsed.password:
            userinfo = f"{userinfo}:{parsed.password}"
        netloc = f"{userinfo}@{host}" if userinfo else host
    else:
        netloc = host

    if parsed.query:
        kept = [
            (k, v)
            for k, v in (pair.partition("=")[::2] for pair in parsed.query.split("&") if pair)
            if k.lower() not in _TRACKING_PARAMS
        ]
        query = "&".join(f"{k}={v}" if v else k for k, v in kept)
    else:
        query = ""

    return urlunparse((parsed.scheme.lower(), netloc, parsed.path, parsed.params, query, ""))


class BareAudioResolver:
    """
    Resolver for direct audio URLs (no RSS feed, no platform metadata).

    ``resolve`` does NOT make a network call — everything we need is in the
    URL itself (extension, filename, host). The actual audio is fetched
    later by the existing download stage, which is also where transport
    errors surface.
    """

    def matches(self, url: str) -> bool:
        try:
            parsed = urlparse(url.strip())
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        path = (parsed.path or "").lower()
        return path.endswith(_BARE_AUDIO_EXTENSIONS)

    def resolve(self, url: str) -> CanonicalSource:
        normalised = _normalise_url(url)
        digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()
        canonical_id = f"audio:{digest}"
        parsed = urlparse(normalised)
        filename = (parsed.path.rsplit("/", 1)[-1] or "audio").rsplit(".", 1)[0]
        title = filename.replace("_", " ").replace("-", " ").strip() or "Imported audio"
        return CanonicalSource(
            kind="bare_audio",
            canonical_id=canonical_id,
            audio_url=normalised,
            title=title,
            source_handle=parsed.hostname or "",
            external_id=digest,
        )


YouTubeMetadataFetcher = Callable[[str], dict]
"""Function that returns the yt-dlp metadata dict for a YouTube URL.

Indirection lets tests inject canned metadata without invoking yt-dlp or
hitting the network.
"""


def _default_youtube_metadata_fetch(url: str) -> dict:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": False}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        friendly = describe_youtube_failure(exc)
        if friendly is None:
            raise
        logger.warning("youtube_metadata_fetch_failed", url=url, reason=friendly, error=str(exc))
        raise ResolverError(friendly) from exc
    if not isinstance(info, dict):
        raise ResolverError(f"yt-dlp returned no metadata for {url!r}")
    return info


def _yt_pub_date(raw: Any) -> Optional[datetime]:
    """yt-dlp emits ``upload_date`` as a YYYYMMDD string. Normalise to UTC."""
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw
    text = str(raw)
    if len(text) == 8 and text.isdigit():
        try:
            # tz-aware UTC so this never mixes with feedparser-sourced
            # tz-aware pub_dates at sort/compare time (spec #42, FM-6).
            return datetime.strptime(text, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _yt_thumbnail(info: dict) -> Optional[str]:
    """Pick the largest thumbnail; fall back to the top-level ``thumbnail`` field."""
    thumbs = info.get("thumbnails") or []
    if isinstance(thumbs, list) and thumbs:
        last = thumbs[-1]
        if isinstance(last, dict) and last.get("url"):
            return last["url"]
    fallback = info.get("thumbnail")
    return fallback if isinstance(fallback, str) else None


class YouTubeResolver:
    """
    Resolver for YouTube watch / shorts / youtu.be URLs.

    Uses yt-dlp's ``extract_info`` for metadata. The download stage already
    routes YouTube URLs to yt-dlp automatically (via ``MediaSourceFactory``),
    so the resolved ``audio_url`` here is just the public watch URL.

    Each video carries its channel as a ``CanonicalParent`` so the import
    flow can upsert the channel into ``podcasts`` (auto_added=1) and the
    UI can offer "Follow this channel" without re-resolving the URL.
    """

    def __init__(self, *, metadata_fetcher: Optional[YouTubeMetadataFetcher] = None) -> None:
        self._fetch = metadata_fetcher or _default_youtube_metadata_fetch

    def matches(self, url: str) -> bool:
        return is_youtube_url(url)

    def resolve(self, url: str) -> CanonicalSource:
        info = self._fetch(url)
        video_id = info.get("id")
        if not isinstance(video_id, str) or not video_id:
            raise ResolverError(f"yt-dlp metadata missing 'id' for {url!r}")
        title = info.get("title") or "Untitled YouTube video"
        webpage = info.get("webpage_url") or url
        channel_id = info.get("channel_id") or info.get("uploader_id")
        channel_name = info.get("channel") or info.get("uploader") or "YouTube"
        duration_raw = info.get("duration")
        duration = int(duration_raw) if isinstance(duration_raw, (int, float)) else None
        parent: Optional[CanonicalParent] = None
        if isinstance(channel_id, str) and channel_id.startswith("UC"):
            parent = CanonicalParent(
                external_id=channel_id,
                rss_url=f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
                title=channel_name,
                description=info.get("channel_description") or "",
                image_url=info.get("channel_thumbnail"),
            )
        return CanonicalSource(
            kind="youtube",
            canonical_id=f"youtube:{video_id}",
            audio_url=webpage,
            title=title,
            description=info.get("description") or "",
            duration_seconds=duration,
            pub_date=_yt_pub_date(info.get("upload_date") or info.get("timestamp")),
            image_url=_yt_thumbnail(info),
            source_handle=channel_name,
            external_id=video_id,
            parent=parent,
        )


AppleEpisodeLookup = Callable[[str, Optional[str], Optional[str]], dict]
"""Function that returns the iTunes Search lookup payload for an Apple
episode track id, optionally given the show's ``collectionId`` for a
fallback lookup and the pasted episode page URL for the page-scrape
fallback (spec #65). Indirection lets tests inject canned responses
without hitting Apple's servers.

The expected response shape is the iTunes Search ``results[0]`` object
for a ``podcastEpisode`` entity: ``trackId``, ``trackName``, ``feedUrl``,
``collectionId``, ``collectionName``, ``episodeUrl``, ``releaseDate``,
``description``, ``trackTimeMillis``, ``artworkUrl600`` (and many more
fields we ignore).
"""


def _guarded_get(url: str, *, label: str):
    """GET through the SSRF-guarded session with the browser UA + retries."""
    import requests

    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
    )
    try:
        with guarded_session(user_agent=_ITUNES_USER_AGENT, retries=retry) as session:
            resp = session.get(url, timeout=10)
    except requests.RequestException as exc:
        # Spec #112: ImportError text reaches web and MCP clients, so the
        # exception text stays in the log and on __cause__, never the message.
        logger.warning("import_fetch_failed", label=label, error=str(exc))
        raise ResolverError(f"{label} fetch failed") from exc
    if resp.status_code != 200:
        raise ResolverError(f"{label} returned HTTP {resp.status_code}")
    return resp


def _itunes_lookup(params: str, *, label: str) -> list:
    resp = _guarded_get(
        f"https://itunes.apple.com/lookup?{params}",
        label=f"iTunes lookup for {label}",
    )
    try:
        payload = resp.json()
    except ValueError as exc:
        logger.warning("import_itunes_non_json", label=label, error=str(exc))
        raise ResolverError(f"iTunes lookup returned non-JSON for {label}") from exc
    return payload.get("results") or []


def _fetch_apple_episode_page(url: str) -> str:
    # Apple serves bare ``text/html`` (no charset), which ``.text`` reads as
    # ISO-8859-1 — every ``—`` became ``â\x80\x94`` in imported titles.
    return response_text(_guarded_get(url, label="Apple episode page"))


def _fetch_apple_feed(url: str) -> bytes:
    return _guarded_get(url, label="Show RSS feed").content


_SERIALIZED_SERVER_DATA_RE = re.compile(
    r'<script[^>]*\bid="serialized-server-data"[^>]*>(.*?)</script>',
    re.DOTALL,
)


def _apple_page_scrape_error(reason: str) -> ResolverError:
    return ResolverError(
        "This episode is older than the newest 200 the iTunes API can return, "
        f"and Apple's episode page could not be used instead: {reason}. "
        "Paste the show's RSS feed and import the episode from there."
    )


def _iter_dicts(node: Any):
    """Depth-first walk yielding every dict in a nested JSON structure."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def _apple_page_episode_lookup(
    page_url: str,
    track_id: str,
    *,
    show_record: Optional[dict] = None,
    fetch: Optional[Callable[[str], str]] = None,
) -> dict:
    """Tier 3 of the Apple episode lookup (spec #65): scrape the pasted
    ``podcasts.apple.com`` page and return an iTunes-lookup-shaped dict.

    The page embeds a ``serialized-server-data`` JSON payload whose episode
    nodes carry the title, release date, duration, and the real enclosure
    ``streamUrl``. The payload's structure is unversioned Apple internals, so
    every extraction is defensive: the episode node is found by walking the
    whole tree for a dict whose own ``id``/``adamId`` is the track id (fixed
    key paths would break on Apple's next layout shuffle), and any missing
    required field raises a ``ResolverError`` naming the RSS-feed escape
    hatch — never a ``KeyError``.

    ``show_record`` is the show-level entry from the Tier-2 lookup (present
    even when the episode itself is outside the 200-episode window); its
    ``feedUrl``/``collectionName``/artwork are merged in so the parent
    podcast bootstrap works exactly as in Tiers 1–2.
    """

    def _fail(reason_tag: str, message: str) -> ResolverError:
        logger.warning("apple_page_parse_failed", track_id=track_id, page_url=page_url, reason=reason_tag)
        return _apple_page_scrape_error(message)

    try:
        html = (fetch or _fetch_apple_episode_page)(page_url)
    except ResolverError as exc:
        raise _fail("fetch_failed", str(exc)) from exc

    match = _SERIALIZED_SERVER_DATA_RE.search(html)
    if not match:
        raise _fail("no_serialized_server_data", "the page carries no serialized-server-data payload")
    try:
        payload = json.loads(match.group(1))
    except ValueError as exc:
        raise _fail("payload_not_json", "the embedded page payload is not valid JSON") from exc

    node: Optional[dict] = None
    for candidate in _iter_dicts(payload):
        if str(candidate.get("id")) != str(track_id) and str(candidate.get("adamId")) != str(track_id):
            continue
        if not isinstance(candidate.get("title"), str):
            continue
        if not isinstance(candidate.get("mediaEnclosures"), list):
            continue
        node = candidate
        break
    if node is None:
        raise _fail(
            "episode_node_not_found",
            f"no episode entry for trackId {track_id} in the page payload",
        )

    stream_url: Optional[str] = None
    duration_ms: Optional[int] = None
    for enclosure in node["mediaEnclosures"]:
        if not isinstance(enclosure, dict):
            continue
        candidate_url = enclosure.get("streamUrl")
        if isinstance(candidate_url, str) and candidate_url.startswith(("http://", "https://")):
            stream_url = candidate_url
            duration = enclosure.get("duration")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
                duration_ms = int(duration * 1000)
            break
    if not stream_url:
        raise _fail(
            "no_stream_url",
            "the episode entry has no playable audio URL " "(subscriber-only episodes cannot be imported)",
        )

    info: dict = {
        "wrapperType": "podcastEpisode",
        "trackId": track_id,
        "trackName": node["title"],
        "episodeUrl": stream_url,
    }
    if duration_ms is not None:
        info["trackTimeMillis"] = duration_ms
    release_date = node.get("releaseDate")
    if isinstance(release_date, str):
        info["releaseDate"] = release_date
    summary = node.get("summary")
    if isinstance(summary, str):
        info["description"] = summary
    if show_record:
        for key in ("feedUrl", "collectionName", "collectionId", "artworkUrl600", "artworkUrl100"):
            value = show_record.get(key)
            if value is not None:
                info.setdefault(key, value)
    return info


def _apple_rss_cross_match(
    feed_url: str,
    scraped: dict,
    track_id: str,
    *,
    fetch: Optional[Callable[[str], bytes]] = None,
) -> Optional[dict]:
    """Best-effort: find the Tier-3-scraped episode in the show's RSS feed.

    Match order: enclosure URL (path component, query ignored) → exact
    title → pub-date (±24 h) + casefolded title. Returns an override dict
    (the feed's canonical enclosure as ``episodeUrl``) or ``None``. Never
    raises — the cross-match improves canonicality, it must not block an
    import the page scrape already resolved.
    """
    import feedparser

    try:
        raw = (fetch or _fetch_apple_feed)(feed_url)
        feed = feedparser.parse(raw)
        entries = list(getattr(feed, "entries", None) or [])

        def enclosure_urls(entry) -> list:
            urls = []
            for link in entry.get("links") or []:
                href = link.get("href")
                if link.get("rel") == "enclosure" and isinstance(href, str) and href:
                    urls.append(href)
            return urls

        scraped_path = urlparse(scraped.get("episodeUrl") or "").path
        scraped_title = scraped.get("trackName") or ""
        release_dt = _apple_pub_date(scraped.get("releaseDate"))

        matched_by: Optional[str] = None
        matched_url: Optional[str] = None
        for entry in entries:
            urls = enclosure_urls(entry)
            if scraped_path and any(urlparse(u).path == scraped_path for u in urls):
                matched_by, matched_url = "enclosure_url", urls[0]
                break
        if matched_url is None and scraped_title:
            for entry in entries:
                if entry.get("title") == scraped_title:
                    urls = enclosure_urls(entry)
                    if urls:
                        matched_by, matched_url = "title", urls[0]
                        break
        if matched_url is None and scraped_title and release_dt is not None:
            for entry in entries:
                published = entry.get("published_parsed")
                title = entry.get("title") or ""
                if not published or title.casefold() != scraped_title.casefold():
                    continue
                pub_dt = datetime(*published[:6], tzinfo=timezone.utc)
                if abs((pub_dt - release_dt).total_seconds()) <= 86400:
                    urls = enclosure_urls(entry)
                    if urls:
                        matched_by, matched_url = "pub_date_and_title", urls[0]
                        break

        if matched_url is None:
            logger.warning(
                "apple_rss_cross_match_miss",
                track_id=track_id,
                feed_url=feed_url,
                feed_entries=len(entries),
                reason="no_matching_item",
            )
            return None
        logger.info(
            "apple_rss_cross_match",
            track_id=track_id,
            feed_url=feed_url,
            matched_by=matched_by,
        )
        return {"episodeUrl": matched_url}
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning(
            "apple_rss_cross_match_miss",
            track_id=track_id,
            feed_url=feed_url,
            reason="fetch_or_parse_error",
            error=str(exc),
        )
        return None


def _default_apple_episode_lookup(
    track_id: str,
    collection_id: Optional[str] = None,
    episode_page_url: Optional[str] = None,
) -> dict:
    # Three tiers (spec #65), each tried only when the previous one misses.
    #
    # Tier 1 — direct trackId lookup. Fast path, but Apple's per-episode
    # index is not comprehensive: many episodes (especially older ones)
    # return ``resultCount: 0``.
    direct = _itunes_lookup(
        f"id={track_id}&entity=podcastEpisode",
        label=f"trackId {track_id}",
    )
    for entry in direct:
        if entry.get("wrapperType") == "podcastEpisode":
            logger.info("apple_lookup_resolved", apple_lookup_tier=1, track_id=track_id)
            return entry

    # Tier 2 — show-level window. Hard-capped at the newest 200 episodes;
    # ``offset`` is silently ignored by the endpoint, so deeper history is
    # unreachable through the iTunes API. A lookup error here must not be
    # terminal — Tier 3 can still resolve from the page alone.
    show_results: list = []
    show_lookup_error: Optional[str] = None
    if collection_id:
        try:
            show_results = _itunes_lookup(
                f"id={collection_id}&entity=podcastEpisode&limit=200",
                label=f"collectionId {collection_id}",
            )
        except ResolverError as exc:
            show_lookup_error = str(exc)
        for entry in show_results:
            if entry.get("wrapperType") == "podcastEpisode" and str(entry.get("trackId")) == str(track_id):
                logger.info("apple_lookup_resolved", apple_lookup_tier=2, track_id=track_id)
                return entry

    # Tier 3 — scrape the pasted episode page, then best-effort confirm the
    # enclosure against the show's full-history RSS feed.
    if not episode_page_url:
        raise ResolverError(
            f"iTunes lookup found no episode for trackId {track_id} "
            f"(searched {len(show_results)} entries under collectionId {collection_id})"
        )
    logger.info(
        "apple_lookup_fallback_to_page",
        track_id=track_id,
        collection_id=collection_id,
        show_window_entries=len(show_results),
        show_lookup_error=show_lookup_error,
    )
    show_record = next(
        (e for e in show_results if e.get("wrapperType") != "podcastEpisode" and e.get("feedUrl")),
        None,
    )
    info = _apple_page_episode_lookup(episode_page_url, track_id, show_record=show_record)
    feed_url = info.get("feedUrl")
    if isinstance(feed_url, str) and feed_url:
        override = _apple_rss_cross_match(feed_url, info, track_id)
        if override:
            info.update(override)
    logger.info("apple_lookup_resolved", apple_lookup_tier=3, track_id=track_id)
    return info


def _apple_pub_date(raw: Any) -> Optional[datetime]:
    """Parse Apple's ISO-8601 ``releaseDate`` (e.g. ``2024-01-15T10:00:00Z``)."""
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


class ApplePodcastsResolver:
    """
    Resolver for ``podcasts.apple.com`` share links.

    Uses Apple's public iTunes Search API ``lookup`` endpoint to translate
    the share link's ``?i=<track_id>`` into an episode payload that includes
    the audio URL and the show's RSS feed. Episodes deeper than the newest
    200 (the iTunes API's hard, un-paginatable window) fall back to scraping
    the pasted episode page itself — see ``_apple_page_episode_lookup``
    (spec #65). The download stage then fetches the audio directly via the
    regular HTTP path — Apple is only consulted at resolve time.

    Show-only Apple links (``/idNNN`` with no ``?i=``) are not single
    episodes and therefore not supported by this resolver — paste the RSS
    feed or a specific episode link instead.
    """

    def __init__(self, *, episode_lookup: Optional[AppleEpisodeLookup] = None) -> None:
        self._lookup = episode_lookup or _default_apple_episode_lookup

    def matches(self, url: str) -> bool:
        return is_apple_podcast_url(url)

    def resolve(self, url: str) -> CanonicalSource:
        episode_id = extract_apple_episode_id(url)
        if not episode_id:
            raise ResolverError(
                "Apple Podcasts link does not point to a single episode "
                "(missing ?i=<track_id>). Paste the episode link from the "
                "Share menu, not the show URL."
            )
        # Show id from the URL path (always present on a valid share link)
        # is preferred over the lookup payload's collectionId so a buggy
        # iTunes response can't reattach the import to the wrong show. It is
        # also passed to the lookup so it can fall back to a show-level query
        # when the direct trackId lookup misses (Apple's per-episode index is
        # not comprehensive — many older episodes return resultCount=0). The
        # pasted URL rides along for the Tier-3 page-scrape fallback when the
        # episode is outside the show-level 200-episode window (spec #65).
        collection_id = extract_apple_podcast_id(url)
        info = self._lookup(episode_id, collection_id, url)
        track_name = info.get("trackName") or "Untitled Apple episode"
        episode_audio = info.get("episodeUrl") or info.get("previewUrl")
        if not isinstance(episode_audio, str) or not episode_audio:
            raise ResolverError(f"iTunes lookup did not return an audio URL for trackId {episode_id}")
        feed_url = info.get("feedUrl")
        collection_name = info.get("collectionName") or "Apple Podcasts"
        duration_ms = info.get("trackTimeMillis")
        duration = int(duration_ms / 1000) if isinstance(duration_ms, (int, float)) else None
        parent: Optional[CanonicalParent] = None
        if isinstance(feed_url, str) and feed_url and isinstance(collection_id, (str, int)):
            parent = CanonicalParent(
                external_id=str(collection_id),
                rss_url=feed_url,
                title=collection_name,
                description=info.get("collectionDescription") or "",
                image_url=info.get("artworkUrl600") or info.get("artworkUrl100"),
            )
        return CanonicalSource(
            kind="apple_episode",
            canonical_id=f"apple:{episode_id}",
            audio_url=episode_audio,
            title=track_name,
            description=info.get("description") or "",
            duration_seconds=duration,
            pub_date=_apple_pub_date(info.get("releaseDate")),
            image_url=info.get("artworkUrl600") or info.get("artworkUrl100"),
            source_handle=collection_name,
            external_id=episode_id,
            parent=parent,
            feed_guid=_clean_guid(info.get("episodeGuid")),
        )


def _clean_guid(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return value.strip() or None


class SpotifyResolver:
    """
    Resolver for ``open.spotify.com/episode/...`` share links (spec #79).

    Spotify IDs are opaque, so the link is resolved by metadata matching:
    Spotify's own episode metadata → the show in the Apple Podcasts directory
    (which carries the RSS ``feedUrl``) → the episode inside that show,
    scored on title / release date / duration. See
    ``core.spotify_resolver`` for the pipeline and its thresholds.

    The canonical id stays ``spotify:<episode_id>`` (what the user pasted)
    while ``audio_url`` is the feed's enclosure — so the parent-feed ingest
    in ``ImportService`` attaches the import to the feed's own episode row
    exactly as for Apple links. Show links (``/show/...``) are rejected here
    with a pointer to "add podcast", which accepts them.
    """

    def __init__(self, *, link_resolver: Optional[SpotifyLinkResolver] = None) -> None:
        self._resolver = link_resolver or SpotifyLinkResolver()

    def matches(self, url: str) -> bool:
        return is_spotify_url(url)

    def resolve(self, url: str) -> CanonicalSource:
        try:
            resolved = self._resolver.resolve_episode(url)
        except SpotifyShowLinkError as exc:
            raise ShowLinkError(exc.url or url, "spotify", str(exc)) from exc
        except SpotifyResolutionError as exc:
            raise ResolverError(str(exc)) from exc
        episode = resolved.episode
        show = resolved.show
        spotify = resolved.spotify
        parent = CanonicalParent(
            external_id=show.collection_id or show.feed_url,
            rss_url=show.feed_url,
            title=show.name,
            image_url=show.image_url,
        )
        return CanonicalSource(
            kind="spotify_episode",
            canonical_id=f"spotify:{resolved.episode_id}",
            audio_url=episode.audio_url,
            title=episode.title or spotify.title,
            description=episode.description or spotify.description,
            duration_seconds=episode.duration_seconds or spotify.duration_seconds,
            pub_date=episode.pub_date or spotify.release_date,
            image_url=episode.image_url or show.image_url or spotify.image_url,
            source_handle=show.name,
            external_id=resolved.episode_id,
            parent=parent,
        )


@dataclass(frozen=True)
class ImportResult:
    """Outcome of ``ImportService.import_url``."""

    episode_id: str
    canonical_id: str
    title: str
    kind: str
    source_handle: str
    inbox_entry: InboxEntry
    episode_created: bool
    inbox_created: bool
    # The materialised parent podcast (auto_added or pre-existing). All
    # three are NULL when the import fell back to the synthetic
    # ``audio-imports`` parent. Carries enough for a "Follow this channel"
    # CTA without a second DB round-trip on the API layer.
    parent_podcast_id: Optional[str] = None
    parent_title: Optional[str] = None
    parent_slug: Optional[str] = None
    # Spec #88 — enough to link straight to the episode and describe it
    # without a second request. ``podcast_slug`` is the episode's actual
    # parent (including the synthetic ``audio-imports`` row), unlike
    # ``parent_slug`` which is only set for a followable show.
    episode_slug: str = ""
    podcast_slug: str = ""
    episode_state: str = "discovered"
    episode_failed: bool = False

    @property
    def outcome(self) -> str:
        """``new_episode`` | ``added_existing`` | ``already_in_inbox`` (spec #88)."""
        if self.episode_created:
            return "new_episode"
        return "added_existing" if self.inbox_created else "already_in_inbox"


class ImportService:
    """
    Orchestrates URL → episode → inbox-row materialisation.

    Idempotency:

    - Re-importing the same URL by the same user returns the existing
      episode + the existing inbox row (no second pipeline task).
    - Re-importing the same URL by a *different* user adds a new inbox
      row pointing at the shared episode (no second Whisper run).
    """

    def __init__(
        self,
        repository: SqlitePodcastRepository,
        inbox_repository: InboxRepository,
        queue_manager: QueueManager,
        resolvers: Optional[Sequence[Resolver]] = None,
        feed_manager: Optional[Any] = None,
        transcription_provider: Optional[str] = None,
        access: AccessGuard = NULL_GUARD,
        quota: Optional[QuotaService] = None,
    ) -> None:
        self._repository = repository
        # Spec #104: refuses every import while imports are paused, and
        # charges a new episode to the user's imports_per_day.
        self._access = access
        self._quota = quota
        self._inbox_repo = inbox_repository
        self._queue = queue_manager
        # Optional. When set, imports that auto-create a parent podcast also
        # trigger a one-shot RSS refresh on that parent so its description,
        # cover, and full episode list show up immediately — instead of the
        # show appearing as "No description, 1 episode" until someone follows
        # it. Best-effort: any failure falls through to the single-episode
        # path so the import still succeeds.
        self._feed_manager = feed_manager
        # Decides where a new import enters the pipeline (see import_url).
        self._transcription_provider = transcription_provider
        # Default order: Apple → YouTube → Spotify → BareAudio. None of the
        # matchers overlap (Apple needs podcasts.apple.com, YouTube needs
        # youtube.com / youtu.be, Spotify needs spotify.com / spotify.link,
        # BareAudio needs an audio extension), so the order is incidental —
        # kept for documentation.
        self._resolvers: List[Resolver] = (
            list(resolvers)
            if resolvers
            else [ApplePodcastsResolver(), YouTubeResolver(), SpotifyResolver(), BareAudioResolver()]
        )
        logger.info(
            "ImportService initialized",
            resolvers=[type(r).__name__ for r in self._resolvers],
            feed_ingest_on_import=self._feed_manager is not None,
        )

    def import_url(self, *, user_id: str, url: str) -> ImportResult:
        """Import ``url`` into ``user_id``'s inbox. See class docstring for idempotency.

        Raises ``FeaturePausedError`` while imports are paused (spec #104),
        before the URL is resolved or any row is written.
        """
        self._access.require_feature("imports")
        canonical = self._resolve(url)
        # Only an import that starts a pipeline spends, so only that one is
        # charged: creating the episode, or re-importing an untouched
        # DISCOVERED orphan (spec #88 guard below). Re-importing one that is
        # processed, in flight or failed is free, even at the limit.
        known_id = self._repository.find_episode_id_by_canonical_id(canonical.canonical_id)
        pending = self._pending_for_existing(known_id) if known_id else []
        charge = known_id is None or bool(pending)
        with reserve_quota(
            self._quota if charge else None, user_id, "imports_per_day", subject_id=canonical.canonical_id
        ) as reservation:
            episode_id, episode_created, attached, parent_summary = self._find_or_create_episode(canonical)
            if attached:
                # The import landed on a row the parent feed already had. It may
                # be processed or in flight (a followed show), so it gets the
                # same guard as a re-import, which also hands the pipeline the
                # row's current audio URL rather than Apple's possibly stale one.
                pending = self._pending_for_existing(episode_id)
            elif episode_created:
                reservation.commit(subject_id=episode_id)
            inbox_entry, inbox_created = self._inbox_repo.find_or_create(
                user_id=user_id,
                episode_id=episode_id,
                source="import",
            )
            # Spec #88: the episode existed, so nothing above started it. Run
            # the same guard publish fan-out uses — an untouched DISCOVERED
            # orphan (feed-discovered, never processed) gets the pipeline;
            # anything processed, in flight or failed is left alone.
            if (attached or not episode_created) and pending and self._enqueue_existing(pending):
                reservation.commit(subject_id=episode_id)
        if episode_created and not attached:
            # The shared entry-stage rule, not a hard-coded TRANSCRIBE. Imports
            # used to assume the transcriber could always fetch `audio_url`
            # itself; for a YouTube link that URL is the watch page, Dalston got
            # HTML and the episode was dead-lettered on arrival. The rule starts
            # at TRANSCRIBE only when the provider fetches by URL *and* the URL
            # is an audio file; otherwise at DOWNLOAD. `run_full_pipeline` keeps
            # clean → summarize → entities chaining either way.
            self._queue.enqueue_full_pipeline(
                episode_id=episode_id,
                audio_url=canonical.audio_url,
                transcription_provider=self._transcription_provider or "",
                initiated_by="import",
            )
            logger.info(
                "import_pipeline_enqueued",
                episode_id=episode_id,
                canonical_id=canonical.canonical_id,
                kind=canonical.kind,
            )
        logger.info(
            "import_completed",
            episode_id=episode_id,
            canonical_id=canonical.canonical_id,
            kind=canonical.kind,
            episode_created=episode_created,
            inbox_created=inbox_created,
            user_id=user_id,
            # Spec #104: the same ledger count the imports_per_day quota reads.
            imports_in_24h=self._quota.usage_last_day(user_id).get("import", 0) if self._quota else None,
        )
        parent_id, parent_title, parent_slug = parent_summary if parent_summary else (None, None, None)
        episode_slug, podcast_slug, episode_state, episode_failed = self._describe_episode(user_id, episode_id)
        return ImportResult(
            episode_id=episode_id,
            canonical_id=canonical.canonical_id,
            title=canonical.title,
            kind=canonical.kind,
            source_handle=canonical.source_handle,
            inbox_entry=inbox_entry,
            episode_created=episode_created,
            inbox_created=inbox_created,
            parent_podcast_id=parent_id,
            parent_title=parent_title,
            parent_slug=parent_slug,
            episode_slug=episode_slug,
            podcast_slug=podcast_slug,
            episode_state=episode_state,
            episode_failed=episode_failed,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _pending_for_existing(self, episode_id: str) -> List:
        """``[(episode_id, audio_url)]`` when the existing episode is an
        untouched orphan an import would start, else ``[]`` (also on a failed
        lookup, logged)."""
        try:
            return self._repository.get_unqueued_unprocessed_episodes([episode_id])
        except Exception:
            logger.exception("import_pipeline_lookup_failed", episode_id=episode_id)
            return []

    def _enqueue_existing(self, pending: List) -> int:
        return enqueue_pipeline_for(
            self._queue, pending, transcription_provider=self._transcription_provider or "", source="import"
        )

    def _describe_episode(self, user_id: str, episode_id: str) -> Tuple[str, str, str, bool]:
        """``(episode_slug, podcast_slug, state, is_failed)`` for the response.

        Read through the inbox JOIN (the row always exists at this point),
        which never builds a full ``Podcast`` and so also works for the
        synthetic ``audio-imports`` parent. Falls back to ids on a miss; the
        client can still build a link from them.
        """
        item = self._inbox_repo.get_item(user_id, episode_id)
        if item is None:
            logger.warning("import_episode_lookup_missed", episode_id=episode_id)
            return episode_id, "", "discovered", False
        episode = item.episode
        state = episode.state.value if hasattr(episode.state, "value") else str(episode.state)
        return episode.slug or episode.id, item.podcast.slug or item.podcast.id, state, episode.is_failed

    def _resolve(self, url: str) -> CanonicalSource:
        show = show_link_target(url)
        if show is not None:
            platform, follow_url = show
            raise ShowLinkError(follow_url, platform)
        for resolver in self._resolvers:
            if resolver.matches(url):
                try:
                    return resolver.resolve(url)
                except ImportError:
                    raise
                except Exception as exc:
                    # Anything a resolver didn't author is internal: log it
                    # in full and give the client fixed wording (spec #112).
                    logger.warning(
                        "import_resolver_failed",
                        resolver=type(resolver).__name__,
                        url=url,
                        error=str(exc),
                        exc_info=True,
                    )
                    raise ResolverError(
                        "Couldn't read that link. Check it's a public episode link and try again."
                    ) from exc
        raise UnsupportedUrlError(
            f"No resolver matched URL {url!r}. Supported: Apple Podcasts episode links, "
            "YouTube videos, Spotify episode links, and direct audio links "
            "(.mp3, .m4a, .opus, .ogg, .wav)."
        )

    def _find_or_create_episode(
        self, canonical: CanonicalSource
    ) -> Tuple[str, bool, bool, Optional[Tuple[str, str, str]]]:
        """Return ``(episode_id, created, attached, parent_summary)``.

        ``created`` is True the first time this canonical id is imported,
        whether a row was inserted or the import ``attached`` itself to an
        episode the parent feed already carried.

        ``parent_summary`` is ``(id, title, slug)`` of the real parent for
        both fresh and dedup imports, or ``None`` when the import lives
        under the synthetic ``audio-imports`` row (no follow target).
        """
        existing_id = self._repository.find_episode_id_by_canonical_id(canonical.canonical_id)
        if existing_id is not None:
            parent_summary = self._repository.get_real_parent_podcast_for_episode(existing_id)
            return existing_id, False, False, parent_summary

        if canonical.parent is not None:
            parent_summary = self._repository.upsert_auto_added_podcast(
                rss_url=canonical.parent.rss_url,
                title=canonical.parent.title,
                description=canonical.parent.description,
                image_url=canonical.parent.image_url,
            )
            parent_id = parent_summary[0]
            user_visible_parent: Optional[Tuple[str, str, str]] = parent_summary
            # Pull the parent's full RSS so the show isn't stuck on iTunes'
            # thin metadata ("No description, 1 episode"). Best-effort: a
            # failed fetch must not block the import.
            matched_id = self._ingest_parent_feed(parent_id, canonical)
            if matched_id is None:
                matched_id = self._attach_by_feed_guid(parent_id, canonical)
            if matched_id is not None:
                return matched_id, True, True, user_visible_parent
        else:
            parent_id = self._repository.ensure_synthetic_audio_imports_parent()
            user_visible_parent = None
        # Under a real parent, store the feed GUID as ``external_id`` when known
        # and free: it is the key feed refresh upserts on, so a later refresh
        # that does carry this episode updates this row instead of adding a twin.
        guid = canonical.feed_guid if canonical.parent is not None else None
        if guid and self._repository.find_episode_id_by_external_id(parent_id, guid):
            guid = None  # the attach above lost a race; don't collide on (podcast_id, external_id)
        external_id = guid or canonical.external_id
        episode_id = self._repository.insert_imported_episode(
            podcast_id=parent_id,
            canonical_id=canonical.canonical_id,
            external_id=external_id or canonical.canonical_id,
            title=canonical.title,
            audio_url=canonical.audio_url,
            description=canonical.description,
            pub_date=canonical.pub_date,
            duration=canonical.duration_seconds,
            image_url=canonical.image_url,
        )
        return episode_id, True, False, user_visible_parent

    def _ingest_parent_feed(self, parent_id: str, canonical: CanonicalSource) -> Optional[str]:
        """Refresh the parent's RSS and return the matched episode id, if any.

        On success, the parent podcast row gains its full RSS metadata
        (description, cover, categories, etc.) and every episode in the
        feed is inserted as a discovered row. The imported episode is
        identified among the parent's episodes by ``audio_url`` (Apple's
        iTunes ``episodeUrl`` usually equals the RSS enclosure URL; YouTube's
        webpage URL likewise matches the channel feed link; the GUID
        fallback is ``_attach_by_feed_guid``), and its ``canonical_id`` is
        stamped onto that row so future imports of the same URL dedup
        correctly.

        Returns the matched episode id, or ``None`` when:

        - ``feed_manager`` was not injected (CLI / unit-test paths);
        - the RSS fetch failed (logged warning, falls back to the
          single-episode insert below so the import still succeeds);
        - the parent carries no episode with that audio URL (the host moved
          the file since Apple indexed it, or Apple lookup / yt-dlp surfaced
          an episode the canonical RSS does not carry).
        """
        if self._feed_manager is None:
            return None
        try:
            self._feed_manager.get_new_episodes(podcast_id=parent_id)
        except Exception as exc:  # noqa: BLE001 — refresh is best-effort
            logger.warning(
                "import_parent_feed_refresh_failed",
                parent_id=parent_id,
                rss_url=canonical.parent.rss_url if canonical.parent else None,
                error=str(exc),
                exc_info=True,
            )
            return None
        matched = self._repository.find_episode_id_by_audio_url(parent_id, canonical.audio_url)
        if matched is None:
            logger.info(
                "import_episode_not_in_feed",
                parent_id=parent_id,
                audio_url=canonical.audio_url,
                canonical_id=canonical.canonical_id,
            )
            return None
        return self._attach_canonical_id(matched, parent_id, canonical, matched_by="audio_url")

    def _attach_by_feed_guid(self, parent_id: str, canonical: CanonicalSource) -> Optional[str]:
        """Attach the import to the parent's episode with the same feed GUID, if any.

        Hosts move files: audiomeans re-pathed every enclosure
        (``/file/PcNCvtcnHj/<guid>.mp3`` → ``/file/ipcQBypiKu/<guid>.mp3``)
        while Apple kept the old ``episodeUrl``. The URL match missed, the
        import inserted a twin of the feed episode and processed that, and
        the shared slug served the unprocessed feed row (2026-11-04). The RSS
        ``<guid>`` (iTunes ``episodeGuid``) survives the move, and a GUID is
        the episode's identity within its show, so this runs whether or not
        the feed refresh succeeded.
        """
        if not canonical.feed_guid:
            return None
        matched = self._repository.find_episode_id_by_external_id(parent_id, canonical.feed_guid)
        if matched is None:
            return None
        return self._attach_canonical_id(matched, parent_id, canonical, matched_by="feed_guid")

    def _attach_canonical_id(
        self, episode_id: str, parent_id: str, canonical: CanonicalSource, *, matched_by: str
    ) -> Optional[str]:
        """Stamp ``canonical.canonical_id`` onto an existing parent episode; its id, or None on a race."""
        try:
            self._repository.set_episode_canonical_id(episode_id, canonical.canonical_id)
        except Exception as exc:  # noqa: BLE001 — race with concurrent import
            logger.warning(
                "import_canonical_id_attach_failed",
                episode_id=episode_id,
                canonical_id=canonical.canonical_id,
                error=str(exc),
            )
            return None
        logger.info(
            "import_attached_to_feed_episode",
            episode_id=episode_id,
            parent_id=parent_id,
            canonical_id=canonical.canonical_id,
            matched_by=matched_by,
        )
        return episode_id
