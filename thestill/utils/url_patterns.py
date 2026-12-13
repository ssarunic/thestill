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

"""Centralised URL patterns (spec #25 item 4.3).

Every URL classification or extraction regex used by the core pipeline
lives here, pre-compiled. Centralising them serves three goals:

1. **One place to audit** — every pattern can be eyeballed alongside its
   neighbours, making it easy to spot ReDoS-prone constructs (unbounded
   alternation, nested quantifiers, backreferences).
2. **Pre-compile cost paid once** — call sites that previously rebuilt
   the regex on every invocation now hit a hot-path compiled object.
3. **Regression surface for tests** — the test suite can iterate over a
   well-known list of patterns and assert each one terminates in
   bounded time against pathological input.

Rules for new patterns:

- Avoid alternation over groups that overlap (``(a|aa)+``).
- Bound quantifiers when the input length is known.
- No backreferences (``\\1``) — they push regex into NP territory.
- Use raw strings.
- Add a unit test in ``tests/unit/security/test_url_patterns.py``.
"""

from __future__ import annotations

import re
from typing import Final, Optional
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------------------
# YouTube
# ---------------------------------------------------------------------------

# Each substring is anchored on a literal token (``youtube.com/`` or
# ``youtu.be/``) followed by a small fixed-shape suffix; no nested
# quantifiers, no alternation over overlapping groups.
YOUTUBE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"youtube\.com/watch"),
    re.compile(r"youtube\.com/shorts/"),
    re.compile(r"youtube\.com/playlist"),
    re.compile(r"youtube\.com/@[\w-]+"),
    re.compile(r"youtube\.com/channel/"),
    re.compile(r"youtube\.com/c/"),
    re.compile(r"youtu\.be/"),
)


def is_youtube_url(url: str) -> bool:
    """Return True iff ``url`` looks like a YouTube video, channel, or playlist."""
    return any(p.search(url) for p in YOUTUBE_PATTERNS)


def is_remote_fetchable_audio_url(url: Optional[str]) -> bool:
    """True iff a remote transcriber can download audio from ``url`` itself.

    ``episodes.audio_url`` is not always an audio file. For YouTube episodes
    it is the *watch page* - HTML - and the audio only exists after yt-dlp
    has extracted it locally. Handing that URL to a transcriber that fetches
    by URL (Dalston) fails with "Unsupported content type: text/html", so
    every decision to skip the local download must go through this check
    rather than ``bool(audio_url)``.
    """
    return bool(url) and not is_youtube_url(str(url))


# YouTube video ids are exactly 11 URL-safe base64 characters. Anchored
# fullmatch over a fixed-length class — the validation gate for anything
# that ends up interpolated into an iframe/embed URL (spec #62): feed data
# is untrusted input, so an id that fails this shape is dropped, never
# emitted.
YOUTUBE_VIDEO_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{11}$")

_YOUTUBE_VIDEO_HOSTS: Final[frozenset[str]] = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"}
)


def extract_youtube_video_id(url: str) -> str | None:
    """Extract a validated 11-char YouTube video id from a video URL.

    Accepts ``youtu.be/<id>``, ``youtube.com/watch?v=<id>``,
    ``youtube.com/embed/<id>``, ``/shorts/<id>`` and ``/live/<id>`` forms
    (with ``www.``/``m.``/nocookie host variants). Returns ``None`` — never
    raises — for anything unparseable or failing the 11-char validation.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return None

    host = (parsed.hostname or "").lower()
    candidate: str | None = None
    if host == "youtu.be":
        candidate = parsed.path.lstrip("/").split("/", 1)[0] or None
    elif host in _YOUTUBE_VIDEO_HOSTS:
        path = parsed.path
        if path == "/watch":
            candidate = parse_qs(parsed.query).get("v", [None])[0]
        elif path.startswith(("/embed/", "/shorts/", "/live/")):
            segments = path.split("/")
            candidate = segments[2] if len(segments) > 2 and segments[2] else None

    if candidate and YOUTUBE_VIDEO_ID_RE.fullmatch(candidate):
        return candidate
    return None


# Spec #87 — find YouTube video / channel links inside free text (episode
# descriptions, show notes). Each alternative is anchored on a literal host
# token; the optional ``watch?<params>&`` run is bounded and excludes the
# characters that end an attribute or a sentence, so it cannot back-track
# across the whole text. The video id is the same fixed 11-char class as
# ``YOUTUBE_VIDEO_ID_RE``; the trailing lookahead stops a 12-char run from
# matching its 11-char prefix.
YOUTUBE_VIDEO_LINK_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^\s\"'<>&]{0,200}&)?v=|live/|embed/|shorts/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
# Channel handles are ``@name`` (YouTube caps them at 30 chars; 50 is slack);
# ``channel/UC…`` ids are 24 chars. ``/c/name`` and ``/user/name`` legacy
# forms are accepted too. Bounded classes, no alternation over overlapping
# groups.
YOUTUBE_CHANNEL_RE: Final[re.Pattern[str]] = re.compile(
    r"youtube\.com/(@[A-Za-z0-9_.\-]{1,50}|channel/[A-Za-z0-9_\-]{10,40}|c/[A-Za-z0-9_.\-]{1,60}|user/[A-Za-z0-9_.\-]{1,60})"
    r"(?![A-Za-z0-9_.\-])",
    re.IGNORECASE,
)


def find_youtube_video_ids(text: str) -> list[str]:
    """Distinct, validated video ids linked anywhere in ``text``, first-seen order."""
    seen: list[str] = []
    for match in YOUTUBE_VIDEO_LINK_RE.finditer(text or ""):
        video_id = match.group(1)
        if YOUTUBE_VIDEO_ID_RE.fullmatch(video_id) and video_id not in seen:
            seen.append(video_id)
    return seen


def find_youtube_channel_urls(text: str) -> list[str]:
    """Distinct canonical channel URLs (``https://www.youtube.com/<handle|channel/id|c/…>``) in ``text``."""
    seen: list[str] = []
    for match in YOUTUBE_CHANNEL_RE.finditer(text or ""):
        url = "https://www.youtube.com/" + match.group(1)
        if url not in seen:
            seen.append(url)
    return seen


def find_spotify_entities(text: str) -> list[tuple[str, str]]:
    """Distinct ``(kind, id)`` pairs (``episode`` / ``show``) linked anywhere in ``text``, first-seen order."""
    seen: list[tuple[str, str]] = []
    for match in SPOTIFY_ENTITY_RE.finditer(text or ""):
        pair = (match.group(1).lower(), match.group(2))
        if pair not in seen:
            seen.append(pair)
    return seen


# ---------------------------------------------------------------------------
# RSS / Podcast feed shape hints
# ---------------------------------------------------------------------------
#
# These are weak hints used to short-circuit feed-vs-website detection
# before any network request — they MUST NOT be the only validation step
# (see ``utils.url_guard`` for the actual safety check). All anchored at
# the end of the URL or on a fixed-character separator; no alternation
# over the whole pattern.

RSS_HINT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\.xml$", re.IGNORECASE),
    re.compile(r"\.rss$", re.IGNORECASE),
    re.compile(r"/feed/?$", re.IGNORECASE),
    re.compile(r"/rss/?$", re.IGNORECASE),
    re.compile(r"/podcast/?$", re.IGNORECASE),
)


def looks_like_rss(url: str) -> bool:
    """Return True iff ``url`` looks like an RSS feed by URL shape alone."""
    return any(p.search(url) for p in RSS_HINT_PATTERNS)


# ---------------------------------------------------------------------------
# Apple Podcasts numeric IDs
# ---------------------------------------------------------------------------

# Apple URLs embed the show ID as ``/id<digits>`` in the path. The bound
# of 12 digits is generous (Apple IDs are currently 10) and prevents a
# pathological digit-only input from forcing the regex engine to chew
# through a multi-megabyte numeric string.
APPLE_PODCAST_ID_RE: Final[re.Pattern[str]] = re.compile(r"id(\d{1,12})")

# Apple episode share links carry the iTunes track id as a ``?i=<digits>``
# query param. Same length bound as the show id.
APPLE_EPISODE_ID_RE: Final[re.Pattern[str]] = re.compile(r"[?&]i=(\d{1,15})")

APPLE_PODCAST_HOST_RE: Final[re.Pattern[str]] = re.compile(r"podcasts\.apple\.com/", re.IGNORECASE)

# A show page link as show notes carry it: ``podcasts.apple.com/<cc>/podcast/
# <slug>/id<digits>`` (the country and slug are optional; an episode share
# link carries the same show id ahead of its ``?i=`` track id). Group 1 is
# the URL up to the id, group 2 the collection id.
APPLE_SHOW_LINK_RE: Final[re.Pattern[str]] = re.compile(
    r"(podcasts\.apple\.com/(?:[a-z]{2}/)?podcast/(?:[A-Za-z0-9%_.\-]{1,200}/)?id(\d{1,12}))(?!\d)",
    re.IGNORECASE,
)


def extract_apple_podcast_id(text: str) -> str | None:
    """Return the first ``id<digits>`` match in ``text``, or None."""
    match = APPLE_PODCAST_ID_RE.search(text)
    return match.group(1) if match else None


def extract_apple_episode_id(text: str) -> str | None:
    """Return the ``?i=<digits>`` Apple episode track id, or None."""
    match = APPLE_EPISODE_ID_RE.search(text)
    return match.group(1) if match else None


def is_apple_podcast_url(url: str) -> bool:
    """Return True iff ``url`` is a podcasts.apple.com link."""
    return bool(APPLE_PODCAST_HOST_RE.search(url))


def find_apple_show_links(text: str) -> list[tuple[str, str]]:
    """
    Distinct ``(collection id, url)`` pairs for the Apple show pages linked
    anywhere in ``text``, first-seen order. The URL is the link as written,
    cut after ``id<digits>`` (no ``?i=`` track id, no tracking query).
    """
    seen: dict[str, str] = {}
    for match in APPLE_SHOW_LINK_RE.finditer(text or ""):
        seen.setdefault(match.group(2), "https://" + match.group(1))
    return list(seen.items())


# ---------------------------------------------------------------------------
# Spotify
# ---------------------------------------------------------------------------

# Spotify web links: ``open.spotify.com/episode/<id>`` and ``/show/<id>``,
# optionally behind a locale segment (``/intl-de/episode/<id>``). IDs are
# base62 and exactly 22 characters, so the id class is fixed-length; the
# optional locale segment is bounded (``[a-z]{2,5}`` + optional ``-xx``).
# ``spotify:episode:<id>`` URIs are accepted too because that is what the
# desktop app's "Copy Spotify URI" produces.
SPOTIFY_HOST_RE: Final[re.Pattern[str]] = re.compile(r"(?:open|play)\.spotify\.com/", re.IGNORECASE)
SPOTIFY_ENTITY_RE: Final[re.Pattern[str]] = re.compile(
    r"spotify\.com/(?:intl-[a-z]{2,5}/|[a-z]{2,5}(?:-[a-z]{2,8})?/)?(episode|show)/([A-Za-z0-9]{22})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
SPOTIFY_URI_RE: Final[re.Pattern[str]] = re.compile(r"^spotify:(episode|show):([A-Za-z0-9]{22})$")
# ``spotify.link/<token>`` short links redirect to ``open.spotify.com``; the
# resolver follows the redirect (SSRF-guarded) and re-parses the target.
SPOTIFY_SHORT_LINK_RE: Final[re.Pattern[str]] = re.compile(r"spotify\.link/[A-Za-z0-9]{1,32}", re.IGNORECASE)


_SPOTIFY_WEB_HOSTS: Final[frozenset[str]] = frozenset({"open.spotify.com", "play.spotify.com"})
_SPOTIFY_SHORT_HOST: Final[str] = "spotify.link"


def _url_host(text: str) -> str:
    """Lower-cased hostname of ``text`` (scheme optional), or "" when unparseable."""
    candidate = text if "://" in text else f"https://{text}"
    try:
        return (urlparse(candidate).hostname or "").lower()
    except ValueError:
        return ""


def is_spotify_short_link(url: str) -> bool:
    """Return True iff ``url`` is a ``spotify.link`` short link."""
    text = url.strip()
    return _url_host(text) == _SPOTIFY_SHORT_HOST and bool(SPOTIFY_SHORT_LINK_RE.search(text))


def is_spotify_url(url: str) -> bool:
    """Return True iff ``url`` is a Spotify web link, short link, or URI.

    The decision is made on the parsed *host*, not a substring search, so
    ``https://evil.example/?next=open.spotify.com/`` and ``notspotify.link``
    are not Spotify links.
    """
    text = url.strip()
    if SPOTIFY_URI_RE.match(text):
        return True
    return _url_host(text) in _SPOTIFY_WEB_HOSTS or is_spotify_short_link(text)


def extract_spotify_entity(text: str) -> tuple[str, str] | None:
    """Return ``(kind, id)`` for a Spotify episode/show link or URI, else None.

    ``kind`` is ``"episode"`` or ``"show"``. Short links (``spotify.link``)
    carry no entity id and return None — resolve the redirect first.
    """
    stripped = text.strip()
    match = SPOTIFY_URI_RE.match(stripped)
    if not match and _url_host(stripped) in _SPOTIFY_WEB_HOSTS:
        match = SPOTIFY_ENTITY_RE.search(stripped)
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


# ---------------------------------------------------------------------------
# Show (not episode) links
# ---------------------------------------------------------------------------


def show_link_target(url: str) -> tuple[str, str] | None:
    """``(platform, follow_url)`` when ``url`` names a whole show, else None.

    A show link is one "add podcast" follows but "import episode" cannot use:
    a Spotify ``/show/<id>`` (or ``spotify:show:`` URI), an Apple show page
    with no ``?i=`` track id, or a YouTube channel (``/@handle``,
    ``/channel/…``, ``/c/…``). ``platform`` is ``"spotify"``, ``"apple"`` or
    ``"youtube"``. ``follow_url`` is the canonical https form of the link,
    which is what "add podcast" is given: it refuses a ``spotify:`` URI and a
    link without a scheme, so the pasted text is never passed on as it is.

    Only shapes "add podcast" can follow are reported. A legacy YouTube
    ``/user/<name>`` link and an Apple host other than ``podcasts.apple.com``
    return None, and the import refuses them as before. By shape alone, no
    network; ``spotify.link`` short links are left to the resolver, which
    expands them.
    """
    text = (url or "").strip()
    if not text:
        return None
    spotify = extract_spotify_entity(text)
    if spotify is not None:
        kind, entity_id = spotify
        return ("spotify", f"https://open.spotify.com/show/{entity_id}") if kind == "show" else None
    host = _url_host(text)
    if host == "podcasts.apple.com":
        match = APPLE_SHOW_LINK_RE.search(text)
        if match and not extract_apple_episode_id(text):
            path = match.group(1)[len("podcasts.apple.com") :]
            return "apple", f"https://podcasts.apple.com{path}"
        return None
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        match = YOUTUBE_CHANNEL_RE.search(text)
        if match and extract_youtube_video_id(text) is None:
            channel = match.group(1)
            if not channel.startswith("@"):
                prefix, _, name = channel.partition("/")
                if prefix.lower() == "user":
                    return None
                channel = f"{prefix.lower()}/{name}"
            return "youtube", f"https://www.youtube.com/{channel}"
    return None


# ---------------------------------------------------------------------------
# Audit helper
# ---------------------------------------------------------------------------

# Single source of truth for "every pattern this module owns" — the
# ReDoS regression tests iterate over this rather than maintaining their
# own list.
ALL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    *YOUTUBE_PATTERNS,
    YOUTUBE_VIDEO_ID_RE,
    *RSS_HINT_PATTERNS,
    APPLE_PODCAST_ID_RE,
    APPLE_EPISODE_ID_RE,
    APPLE_PODCAST_HOST_RE,
    APPLE_SHOW_LINK_RE,
    SPOTIFY_HOST_RE,
    SPOTIFY_ENTITY_RE,
    SPOTIFY_URI_RE,
    SPOTIFY_SHORT_LINK_RE,
    YOUTUBE_VIDEO_LINK_RE,
    YOUTUBE_CHANNEL_RE,
)
