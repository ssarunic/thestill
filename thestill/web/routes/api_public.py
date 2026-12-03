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

"""Signed-out read API for the public pages (spec #94), mounted at ``/api/public``.

Everything here is readable without a session, so the module is built to a
few hard rules:

- **Explicit shapes.** Every response is assembled field by field from an
  allowlist; nothing is splatted from a model or a row, so pipeline state,
  failure details, storage paths, feed URLs and per-user flags cannot leak.
- **No spend.** The module never imports the LLM provider factory, never
  enqueues work (no refresh-on-open). It writes twice, both counters or
  idempotent: the page-view counter, and a ``quote_shares`` row per public
  quote when a quote payload is built (spec #114). A summary language that
  is not already stored is a 404, not a translation.
- **One visibility rule.** :mod:`thestill.web.public_access` decides what is
  public; hidden podcasts and entities are 404s here and are filtered out of
  every list.
- **Bounded.** Page sizes are capped and the router carries the per-IP
  public rate limit plus the public cache policy.
- **Summaries are partial.** Only the lead sections (the gist and key
  takeaways) leave this module; the full summary is behind sign-in.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple
from urllib.parse import urlsplit

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from structlog import get_logger

from ...core.editions import SERIES_RE as _SERIES_RE
from ...core.editions import parse_edition_date
from ...models.entities import display_name
from ...repositories.public_quotes import QuoteFilter, days_ago
from ...services.analytics_sink import PublicPageView, PublicQuoteShared
from ...services.podcast_service import PodcastWithIndex
from ...services.public_summary_quotes import episode_summary_quotes
from ...services.quote_share_service import ShareGone, stands_alone
from ...utils.duration import format_duration
from ...utils.geoip import lookup_country_from_ip
from ...utils.language_config import normalize_language_code
from ...utils.page_kind import public_page_kind
from ...utils.user_agent import classify_user_agent
from ..analytics_request import capture_event
from ..dependencies import AppState, get_app_state
from ..middleware import resolve_client_ip
from ..public_access import (
    CacheMiss,
    EntityIndexFacts,
    PublicVisibility,
    TtlCache,
    apply_public_cache_headers,
    entity_is_indexable,
    entity_noindex_ids,
    get_public_visibility,
    has_valid_session,
    in_cache_only,
    instance_of_list,
    public_rate_limit,
)
from ..responses import api_response, etag_json_response
from .api_entities import _entity_id_from_path, entity_page_path, get_episode_entities, url_candidate_ids, url_owner
from .api_top_podcasts import _MAX_LIMIT as _TOP_MAX_LIMIT
from .api_top_podcasts import _resolve_region

logger = get_logger(__name__)

router = APIRouter(dependencies=[Depends(public_rate_limit)])

# Slugs come from python-slugify (lowercase [a-z0-9-], at most ~105 chars with
# a -N suffix). Anything else is a 404 before any query runs.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,110}$")
_ENTITY_TYPES = ("person", "company", "product", "topic")

_EPISODE_PAGE_MAX = 50
_RECENT_MAX = 12
_DEFAULT_TOP_REGION = "us"
_RECENT_TTL_SECONDS = 300.0


def _not_found(what: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{what} not found")


_SUMMARY_HEADING_RE = re.compile(r"^##\s+(?:\d+\.\s+)?(.*)$")
_LEAD_SECTION_RE = re.compile(r"\b(gist|key takeaways?|takeaways)\b", re.IGNORECASE)
_TITLE_DECORATION_RE = re.compile(r'^[^\w"]+|^_+')


def _summary_lead(markdown: str) -> tuple[str, List[str]]:
    """Split a summary into the public lead and the titles of what is held back.

    The lead is the gist and key-takeaways sections (the first section when
    neither is present), with section numbers dropped so the gap does not
    show; the rest stays behind sign-in and only its titles are returned.
    The public pages render this split as is.
    """
    preamble: List[str] = []
    sections: List[tuple[str, List[str]]] = []
    for line in markdown.split("\n"):
        heading = _SUMMARY_HEADING_RE.match(line)
        if heading:
            title = heading.group(1).strip()
            sections.append((title, [f"## {title}"]))
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)
    lead_idx = [i for i, (title, _) in enumerate(sections) if _LEAD_SECTION_RE.search(title)]
    if not lead_idx and sections:
        lead_idx = [0]
    lead = "\n".join(preamble + ["\n".join(lines) for i, (_, lines) in enumerate(sections) if i in lead_idx])
    held_back = [_TITLE_DECORATION_RE.sub("", title) for i, (title, _) in enumerate(sections) if i not in lead_idx]
    return lead.strip(), held_back


def _check_slug(value: str, what: str) -> str:
    if not _SLUG_RE.match(value or ""):
        raise _not_found(what)
    return value


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _duration(value: Any) -> Optional[str]:
    try:
        return format_duration(value) if value else None
    except (TypeError, ValueError):
        return None


def _json_list(value: Any) -> List[str]:
    """``guest_entity_ids`` arrive as a list (Postgres jsonb) or JSON text (SQLite)."""
    if not value:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(v) for v in value if v]


# ---------------------------------------------------------------------------
# Entity references
# ---------------------------------------------------------------------------


def entity_slug(entity_id: str) -> str:
    """URL slug of an entity: its id without the ``type:`` prefix.

    The prefix can differ from the current type after a re-type, so hrefs
    are always built from ``entity.type`` + this slug, never from the id.
    """
    return entity_id.split(":", 1)[1] if ":" in entity_id else entity_id


def _entity_refs(state: AppState, visibility: PublicVisibility, ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """``{id: ref}`` for the public entities among ``ids`` (hidden ones dropped)."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    hidden = visibility.hidden_entity_ids()
    images = state.entity_repository.get_entity_image_urls(wanted)
    refs: Dict[str, Dict[str, Any]] = {}
    for entity in state.entity_repository.get_entities_by_ids(wanted):
        if entity.id in hidden:
            continue
        refs[entity.id] = {
            "name": display_name(entity.canonical_name),
            "type": str(entity.type.value if hasattr(entity.type, "value") else entity.type),
            "slug": entity_slug(entity.id),
            "image_url": images.get(entity.id),
        }
    return refs


def _ordered(refs: Dict[str, Dict[str, Any]], ids: Iterable[str]) -> List[Dict[str, Any]]:
    return [refs[i] for i in dict.fromkeys(ids) if i in refs]


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


def _episode_list_item(row: Dict[str, Any], guests: List[Dict[str, Any]], *, with_podcast: bool) -> Dict[str, Any]:
    item = {
        "slug": row["slug"],
        "title": row["title"],
        "pub_date": _iso(row.get("pub_date")),
        "duration_formatted": _duration(row.get("duration")),
        "image_url": row.get("image_url") or row.get("podcast_image_url"),
        "summary_preview": row.get("summary_preview") or None,
        "guests": guests,
    }
    if with_podcast:
        item["podcast"] = {
            "slug": row["podcast_slug"],
            "title": row["podcast_title"],
            "image_url": row.get("podcast_image_url"),
        }
    return item


def _episode_items(
    state: AppState, visibility: PublicVisibility, rows: List[Dict[str, Any]], *, with_podcast: bool
) -> List[Dict[str, Any]]:
    guest_ids = {row["id"]: _json_list(row.get("guest_entity_ids")) for row in rows}
    refs = _entity_refs(state, visibility, (g for ids in guest_ids.values() for g in ids))
    return [_episode_list_item(row, _ordered(refs, guest_ids[row["id"]]), with_podcast=with_podcast) for row in rows]


# Spec #105 §4: one cache per payload serves the API route, the page
# shell's head tags and its server-written body. Keyed on the visibility
# fingerprint like every public cache, so a takedown reaches all three on
# the same refresh.
_PAYLOAD_TTL_SECONDS = 120.0
_PAYLOAD_CACHE_MAX = 1024
_podcast_row_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)
_episode_lookup_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)
_podcast_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)
_podcast_episodes_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)
_episode_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)
_summary_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)


def _public_podcast_row(state: AppState, visibility: PublicVisibility, podcast_slug: str) -> Dict[str, Any]:
    _check_slug(podcast_slug, "Podcast")
    row = _podcast_row_cache.get_or_compute(
        (podcast_slug, visibility.fingerprint()), lambda: state.repository.get_podcast_row_by_slug(podcast_slug)
    )
    if not row or not visibility.podcast_is_public(row["id"]):
        raise _not_found("Podcast")
    return row


def public_podcast_row(state: AppState, podcast_slug: str) -> Dict[str, Any]:
    """The podcast row behind a public show page, else a 404 (one cached
    query: the page shell's head tags use it without building a payload)."""
    return _public_podcast_row(state, get_public_visibility(state), podcast_slug)


def public_episode_models(state: AppState, podcast_slug: str, episode_slug: str):
    """``(podcast, episode)`` for a public episode page, else a 404."""
    visibility = get_public_visibility(state)
    _check_slug(podcast_slug, "Episode")
    _check_slug(episode_slug, "Episode")
    result = _episode_lookup_cache.get_or_compute(
        (podcast_slug, episode_slug, visibility.fingerprint()),
        lambda: state.repository.get_episode_by_slug(podcast_slug, episode_slug),
    )
    if not result:
        raise _not_found("Episode")
    podcast, episode = result
    if not visibility.episode_is_public(podcast.id, episode):
        raise _not_found("Episode")
    return podcast, episode


# ---------------------------------------------------------------------------
# Podcasts and episodes
# ---------------------------------------------------------------------------


def _build_podcast_payload(state: AppState, visibility: PublicVisibility, row: Dict[str, Any]) -> Dict[str, Any]:
    info = PodcastWithIndex(index=0, **row)
    anchors = state.entity_repository.get_podcast_anchors(info.id)
    refs = _entity_refs(state, visibility, [*anchors.get("hosts", []), *anchors.get("recurring", [])])
    _, summarised = state.repository.list_public_episode_rows(podcast_id=info.id, limit=1)
    return {
        "podcast": {
            "slug": info.slug,
            "title": info.title,
            "description": info.description,
            "author": info.author,
            "image_url": info.image_url,
            "explicit": info.explicit,
            "copyright": info.copyright,
            "website_url": info.website_url,
            "primary_category": info.primary_category,
            "episodes_count": info.episodes_count,
            "summarised_count": summarised,
            "latest_pub_date": _iso(info.last_processed),
            "apple_url": info.apple_url,
            "spotify_url": info.spotify_url,
            "youtube_url": info.youtube_url,
            "hosts": _ordered(refs, anchors.get("hosts", [])),
            "recurring": _ordered(refs, anchors.get("recurring", [])),
        }
    }


def public_podcast_payload(state: AppState, podcast_slug: str) -> Dict[str, Any]:
    """A public show: metadata, platform links, hosts, summarised-episode count."""
    visibility = get_public_visibility(state)
    row = _public_podcast_row(state, visibility, podcast_slug)
    return _podcast_cache.get_or_compute(
        (str(row["id"]), visibility.fingerprint()), lambda: _build_podcast_payload(state, visibility, row)
    )


def public_podcast_episodes_payload(
    state: AppState, podcast_slug: str, limit: int = 10, offset: int = 0
) -> Dict[str, Any]:
    """A show's summarised episodes, newest first (only these have public pages)."""
    visibility = get_public_visibility(state)
    row = _public_podcast_row(state, visibility, podcast_slug)

    def build() -> Dict[str, Any]:
        rows, total = state.repository.list_public_episode_rows(podcast_id=row["id"], limit=limit, offset=offset)
        items = _episode_items(state, visibility, rows, with_podcast=False)
        next_offset = offset + len(items) if offset + len(items) < total else None
        return {"episodes": items, "total": total, "offset": offset, "limit": limit, "next_offset": next_offset}

    return _podcast_episodes_cache.get_or_compute((str(row["id"]), limit, offset, visibility.fingerprint()), build)


def _episode_people_ids(state: AppState, podcast, episode) -> Tuple[List[str], List[str]]:
    """``(host_ids, guest_ids)`` for an episode: the show's hosts and
    recurring voices, and the episode's own people who are neither."""
    anchors = state.entity_repository.get_podcast_anchors(podcast.id)
    host_ids = list(anchors.get("hosts", [])) + list(anchors.get("recurring", []))
    hosts = set(host_ids)
    guest_ids = [i for i in state.entity_repository.get_episode_anchors(episode.id) if i not in hosts]
    return host_ids, guest_ids


def episode_guest_names(state: AppState, podcast, episode) -> List[str]:
    """The names of an episode's public guests who are people, in order:
    what its page lists as guests, without building the page payload (the
    search title needs them even when the page is shed)."""
    _, guest_ids = _episode_people_ids(state, podcast, episode)
    if not guest_ids:
        return []
    hidden = get_public_visibility(state).hidden_entity_ids()
    by_id = {e.id: e for e in state.entity_repository.get_entities_by_ids(list(dict.fromkeys(guest_ids)))}
    return [
        display_name(by_id[i].canonical_name)
        for i in dict.fromkeys(guest_ids)
        if i in by_id and i not in hidden and _entity_type_str(by_id[i].type) == "person"
    ]


_show_titles_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)
_SHOW_TITLES_PAGE = 500


def show_episode_titles(state: AppState, podcast) -> Dict[str, str]:
    """``{episode_id: search title}`` for every public episode of a show,
    no two alike (``assign_unique_titles``): a recurring guest or a series
    would otherwise give several episodes one title. Three reads per show
    (episodes, hosts, guest names), cached; no page payload is built."""
    visibility = get_public_visibility(state)
    return _show_titles_cache.get_or_compute(
        (str(podcast.id), visibility.fingerprint()), lambda: _build_show_titles(state, visibility, podcast)
    )


def _date_label(moment: Optional[datetime]) -> str:
    """ "12 Nov 2026": the last resort that tells two episodes apart."""
    return f"{moment.day} {moment:%b %Y}" if moment else ""


def _build_show_titles(state: AppState, visibility: PublicVisibility, podcast) -> Dict[str, str]:
    from ..search_titles import assign_unique_titles, episode_title_candidates

    rows: List[Dict[str, Any]] = []
    while True:
        page, total = state.repository.list_public_episode_rows(
            podcast_id=str(podcast.id), limit=_SHOW_TITLES_PAGE, offset=len(rows)
        )
        rows.extend(page)
        if not page or len(rows) >= total:
            break
    anchors = state.entity_repository.get_podcast_anchors(podcast.id)
    hosts = set(anchors.get("hosts", [])) | set(anchors.get("recurring", []))
    guest_ids = {str(r["id"]): [i for i in _json_list(r.get("guest_entity_ids")) if i not in hosts] for r in rows}
    wanted = list(dict.fromkeys(i for ids in guest_ids.values() for i in ids))
    hidden = visibility.hidden_entity_ids()
    people = {
        e.id: display_name(e.canonical_name)
        for start in range(0, len(wanted), _SHOW_TITLES_PAGE)
        for e in state.entity_repository.get_entities_by_ids(wanted[start : start + _SHOW_TITLES_PAGE])
        if e.id not in hidden and _entity_type_str(e.type) == "person"
    }

    def when(row: Dict[str, Any]):
        moment = _parse_date(row.get("pub_date"))
        return (moment is None, moment or datetime.min.replace(tzinfo=timezone.utc), str(row["id"]))

    ordered = sorted(rows, key=when)
    return assign_unique_titles(
        [
            (
                str(row["id"]),
                episode_title_candidates(
                    row.get("title") or "",
                    podcast.title,
                    [people[i] for i in guest_ids[str(row["id"])] if i in people],
                    description=row.get("description") or "",
                    language=getattr(podcast, "language", None),
                ),
                _date_label(_parse_date(row.get("pub_date"))),
            )
            for row in ordered
        ]
    )


def _build_episode_payload(state: AppState, visibility: PublicVisibility, podcast, episode) -> Dict[str, Any]:
    host_ids, guest_ids = _episode_people_ids(state, podcast, episode)
    refs = _entity_refs(state, visibility, [*host_ids, *guest_ids])
    platform_links = [
        {"platform": link.platform, "url": link.url} for link in state.repository.get_platform_links(episode.id)
    ]
    return {
        "episode": {
            "slug": episode.slug,
            "title": episode.title,
            "description": episode.description,
            "pub_date": _iso(episode.pub_date),
            "duration_formatted": _duration(episode.duration),
            "image_url": episode.image_url or podcast.image_url,
            "explicit": episode.explicit,
            "episode_number": episode.episode_number,
            "season_number": episode.season_number,
            "website_url": episode.website_url,
            "audio_url": str(episode.audio_url) if episode.audio_url else None,
            "platform_links": platform_links,
            "has_transcript": bool(episode.clean_transcript_path),
            "hosts": _ordered(refs, host_ids),
            "guests": _ordered(refs, guest_ids),
            "podcast": {
                "slug": podcast.slug,
                "title": podcast.title,
                "author": podcast.author,
                "image_url": podcast.image_url,
                "apple_url": getattr(podcast, "apple_url", None),
                "spotify_url": getattr(podcast, "spotify_url", None),
                "youtube_url": getattr(podcast, "youtube_url", None),
            },
        }
    }


def public_episode_payload(state: AppState, podcast_slug: str, episode_slug: str) -> Dict[str, Any]:
    """A public episode: header, publisher description, platform links, who's in it."""
    visibility = get_public_visibility(state)
    podcast, episode = public_episode_models(state, podcast_slug, episode_slug)
    return _episode_cache.get_or_compute(
        (str(episode.id), visibility.fingerprint()),
        lambda: _build_episode_payload(state, visibility, podcast, episode),
    )


def _build_summary_payload(state: AppState, podcast, episode, lang: Optional[str]) -> Dict[str, Any]:
    podcast_language = normalize_language_code(podcast.language)
    canonical = normalize_language_code(
        state.podcast_service.get_recorded_summary_language(episode), default=podcast_language
    )
    available = state.podcast_service.get_available_summary_languages(episode, canonical_language=canonical)
    requested = normalize_language_code(lang, default=canonical) if lang else canonical
    if requested != canonical and requested not in available:
        raise _not_found("Summary language")
    summary = state.podcast_service.get_summary_for_episode(episode, language=requested, canonical_language=canonical)
    if not summary or summary.startswith("N/A"):
        raise _not_found("Summary")
    lead, more_sections = _summary_lead(summary)
    return {
        "content": lead,
        "more_sections": more_sections,
        "language": requested,
        "canonical_language": canonical,
        "available_languages": available or [canonical],
    }


def public_episode_summary_payload(
    state: AppState, podcast_slug: str, episode_slug: str, lang: Optional[str] = None
) -> Dict[str, Any]:
    """The lead of the stored summary, in a stored language only (spec #94 cost guard)."""
    visibility = get_public_visibility(state)
    podcast, episode = public_episode_models(state, podcast_slug, episode_slug)
    return _summary_cache.get_or_compute(
        (str(episode.id), (lang or "").lower(), episode.summary_path, visibility.fingerprint()),
        lambda: _build_summary_payload(state, podcast, episode, lang),
    )


@router.get("/podcasts/{podcast_slug}")
def get_public_podcast(
    podcast_slug: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_app_state),
) -> dict:
    """A public show: metadata, platform links, hosts, summarised-episode count."""
    payload = public_podcast_payload(state, podcast_slug)
    apply_public_cache_headers(request, response)
    return api_response(payload)


@router.get("/podcasts/{podcast_slug}/episodes")
def list_public_podcast_episodes(
    podcast_slug: str,
    request: Request,
    response: Response,
    limit: int = Query(10, ge=1, le=_EPISODE_PAGE_MAX),
    offset: int = Query(0, ge=0, le=10_000),
    state: AppState = Depends(get_app_state),
) -> dict:
    """A show's summarised episodes, newest first (only these have public pages)."""
    payload = public_podcast_episodes_payload(state, podcast_slug, limit=limit, offset=offset)
    apply_public_cache_headers(request, response)
    return api_response(payload)


@router.get("/podcasts/{podcast_slug}/episodes/{episode_slug}")
def get_public_episode(
    podcast_slug: str,
    episode_slug: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_app_state),
) -> dict:
    """A public episode: header, publisher description, platform links, who's in it.

    ``has_transcript`` only says a transcript exists (behind sign-in); the
    transcript itself is never served here.
    """
    payload = public_episode_payload(state, podcast_slug, episode_slug)
    apply_public_cache_headers(request, response)
    return api_response(payload)


@router.get("/podcasts/{podcast_slug}/episodes/{episode_slug}/summary")
def get_public_episode_summary(
    podcast_slug: str,
    episode_slug: str,
    request: Request,
    lang: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2,3}$"),
    state: AppState = Depends(get_app_state),
) -> Response:
    """The lead of the stored summary, in a stored language only (spec #94 cost guard).

    Never detects a language and never translates: an unrecorded canonical
    language falls back to the podcast's, and a ``lang`` that is not already
    stored is a 404. Citations are omitted (there is no public transcript to
    jump into). Only the gist and key takeaways are served; ``more_sections``
    names the sections a signed-in reader also gets.
    """
    result = etag_json_response(request, public_episode_summary_payload(state, podcast_slug, episode_slug, lang))
    apply_public_cache_headers(request, result)
    return result


# ---------------------------------------------------------------------------
# Landing feed and chart
# ---------------------------------------------------------------------------

_recent_cache = TtlCache(_RECENT_TTL_SECONDS, max_size=_RECENT_MAX * 2)


def public_recent_summaries_payload(state: AppState, limit: int = 6) -> Dict[str, Any]:
    """Newest public summaries across the corpus (the landing page feed)."""
    visibility = get_public_visibility(state)

    def build() -> List[Dict[str, Any]]:
        rows, _ = state.repository.list_public_episode_rows(limit=limit, order_by="published_at")
        return _episode_items(state, visibility, rows, with_podcast=True)

    return {"episodes": _recent_cache.get_or_compute((limit, visibility.fingerprint()), build)}


@router.get("/recent-summaries")
def list_recent_summaries(
    request: Request,
    response: Response,
    limit: int = Query(6, ge=1, le=_RECENT_MAX),
    state: AppState = Depends(get_app_state),
) -> dict:
    """Newest public summaries across the corpus (the landing page feed)."""
    payload = public_recent_summaries_payload(state, limit)
    apply_public_cache_headers(request, response)
    return api_response(payload)


# A visitor's country by IP, kept a day per address so a returning visitor
# (or a crawler) costs one ipinfo call, not one per page view.
_visitor_country_cache = TtlCache(24 * 3600.0, max_size=10_000)


async def visitor_country(request: Request) -> Optional[str]:
    """The signed-out visitor's country (ISO code, lower case) from their IP,
    or None when the chart region was chosen explicitly or the lookup fails."""
    if request.query_params.get("region"):
        return None
    ip = resolve_client_ip(request)
    hit, country = _visitor_country_cache.lookup(ip)
    if not hit:
        country = await lookup_country_from_ip(ip)
        _visitor_country_cache.put(ip, country)
    return country


_TOP_TTL_SECONDS = 300.0
_top_cache = TtlCache(_TOP_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)


def public_top_chart_payload(
    state: AppState,
    region: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 100,
    country: Optional[str] = None,
) -> Dict[str, Any]:
    """The chart for one region: ``region``, else ``country`` (the visitor's,
    by IP) when it has a chart, else the US. Rows link to a show page only
    when the show is public."""
    visibility = get_public_visibility(state)
    available = state.repository.get_top_podcast_regions()
    preferred = country if country in available else _DEFAULT_TOP_REGION
    resolved = _resolve_region(region, preferred, available)
    category_clean = category.strip() if category and category.strip() else None

    def build() -> Dict[str, Any]:
        rows = state.repository.get_top_podcasts(resolved, limit=limit, q=None, category=category_clean, user_id=None)
        hidden_slugs = visibility.hidden_podcast_slugs()
        return {
            "region": resolved,
            "available_regions": available,
            "available_categories": state.repository.get_top_podcast_categories(resolved),
            "top_podcasts": [
                {
                    "rank": row.get("rank"),
                    "name": row.get("name"),
                    "artist": row.get("artist"),
                    "image_url": row.get("image_url"),
                    "category": row.get("category"),
                    "apple_url": row.get("apple_url"),
                    "podcast_slug": row.get("podcast_slug") if row.get("podcast_slug") not in hidden_slugs else None,
                }
                for row in rows
            ],
        }

    return _top_cache.get_or_compute((resolved, category_clean, limit, visibility.fingerprint()), build)


def shell_visitor_country(request: Request) -> Optional[str]:
    """:func:`visitor_country` for the page shell, which runs in a worker
    thread: the cached answer, else one lookup (an uncached build, so a
    miss inside ``cache_only`` raises :class:`CacheMiss`)."""
    if request.query_params.get("region"):
        return None
    ip = resolve_client_ip(request)
    hit, country = _visitor_country_cache.lookup(ip)
    if hit:
        return country
    if in_cache_only():
        raise CacheMiss()
    try:
        country = anyio.from_thread.run(lookup_country_from_ip, ip)
    except RuntimeError:  # not on an AnyIO worker thread
        return None
    _visitor_country_cache.put(ip, country)
    return country


@router.get("/top-podcasts")
def list_public_top_podcasts(
    request: Request,
    response: Response,
    region: Optional[str] = Query(None, min_length=2, max_length=2),
    category: Optional[str] = Query(None, min_length=1, max_length=100),
    limit: int = Query(100, ge=1, le=_TOP_MAX_LIMIT),
    country: Optional[str] = Depends(visitor_country),
    state: AppState = Depends(get_app_state),
) -> dict:
    """The chart for one region: ``?region=``, else the visitor's country by
    IP, else the US. Rows link to a show page only when the show is public."""
    payload = public_top_chart_payload(state, region=region, category=category, limit=limit, country=country)
    apply_public_cache_headers(request, response)
    if not region:
        # Picked from the visitor's IP: a shared cache must not hand this
        # country's chart to someone in another.
        response.headers["Cache-Control"] = "private, max-age=300"
    return api_response(payload)


# ---------------------------------------------------------------------------
# People, entities and quotes
# ---------------------------------------------------------------------------

_QUOTE_PAGE = 12
_MENTIONED_PER_TYPE = 20
_RELATED_PER_TYPE = 6
_FEATURED_WINDOW_DAYS = 90
_SPEAKERS_WINDOW_DAYS = 365
_ACTIVITY_WEEKS = 26
# Entity pages are the costly builds and the ones crawlers fetch in bursts;
# ten minutes keeps a head-then-body fetch pair and a recrawl on one build.
_ENTITY_TTL_SECONDS = 600.0
_ABOUT_RE = re.compile(r"^(person|company|product|topic):[a-z0-9][a-z0-9-]{0,110}$")

_entity_cache = TtlCache(_ENTITY_TTL_SECONDS, max_size=512)


def _per_type(items: List[Dict[str, Any]], cap: int) -> List[Dict[str, Any]]:
    """The first ``cap`` items of each ``type``, order kept (pages group by type)."""
    seen: Dict[str, int] = {}
    kept = []
    for item in items:
        seen[item["type"]] = seen.get(item["type"], 0) + 1
        if seen[item["type"]] <= cap:
            kept.append(item)
    return kept


def _entity_type_str(value: Any) -> str:
    return str(value.value if hasattr(value, "value") else value)


def _quote_item(row: Dict[str, Any], share_id: Optional[str] = None) -> Dict[str, Any]:
    """One public quote, attributed and timed (no transcript beyond the excerpt)."""
    start_ms = int(row.get("start_ms") or 0)
    return {
        "text": (row.get("quote") or "").strip(),
        "start_seconds": start_ms // 1000,
        # Spec #114: the quote's short link id, when it may become a card.
        "share_id": share_id,
        "speaker": {"name": display_name(row["speaker_name"]), "slug": entity_slug(str(row["speaker_id"]))},
        "about": {
            "name": display_name(row["about_name"]),
            "type": _entity_type_str(row["about_type"]),
            "slug": entity_slug(str(row["about_id"])),
            "id": str(row["about_id"]),
        },
        "episode": {
            "slug": row["episode_slug"],
            "title": row["episode_title"],
            "pub_date": _iso(row.get("episode_pub_date")),
            "image_url": row.get("episode_image_url") or row.get("podcast_image_url"),
        },
        "podcast": {"slug": row["podcast_slug"], "title": row["podcast_title"]},
    }


def _quote_items(state: AppState, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Public quotes for ``rows``, each with its short link id (spec #114).

    Minting is the one write on these read paths besides the page-view
    counter: an idempotent upsert, once per cache build, bounded by the
    gated quote set. Without the service, or in read-only mode, quotes
    carry no id and keep their plain link to the moment.
    """
    service = getattr(state, "quote_share_service", None)
    ids = service.mint(rows) if service is not None and rows else {}
    return [_quote_item(row, ids.get(row.get("mention_id"))) for row in rows]


_entity_path_cache = TtlCache(_PAYLOAD_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)


def _public_entity_id(state: AppState, visibility: PublicVisibility, entity_type: str, slug: str) -> str:
    if entity_type not in _ENTITY_TYPES:
        raise _not_found("Entity")
    _check_slug(slug, "Entity")

    def resolve() -> Optional[str]:
        try:
            return _entity_id_from_path(state.entity_repository, entity_type, slug)
        except HTTPException:
            return None

    entity_id = _entity_path_cache.get_or_compute((entity_type, slug, visibility.fingerprint()), resolve)
    if entity_id is None or not visibility.entity_is_public(entity_id):
        raise _not_found("Entity")
    return entity_id


def _parse_date(value: Any):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _activity(presence: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Episodes per week (Monday-based) for the last 26 weeks, oldest first."""
    today = datetime.now(timezone.utc).date()
    first_monday = today - timedelta(days=today.weekday()) - timedelta(weeks=_ACTIVITY_WEEKS - 1)
    weeks = [0] * _ACTIVITY_WEEKS
    for row in presence:
        pub = _parse_date(row.get("pub_date"))
        if pub is None:
            continue
        index = (pub.date() - first_monday).days // 7
        if 0 <= index < _ACTIVITY_WEEKS:
            weeks[index] += 1
    return {"start": first_monday.isoformat(), "weeks": weeks}


def _stats(presence: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Hero counts: shows and episodes where the entity speaks or is named."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    dated = [(str(r["episode_id"]), _parse_date(r.get("pub_date"))) for r in presence]
    dates = [d for _, d in dated if d is not None]
    return {
        "shows": len({str(r["podcast_id"]) for r in presence}),
        "episodes": len({episode for episode, _ in dated}),
        "since": min(dates).date().isoformat() if dates else None,
        "last_30_days": len({episode for episode, d in dated if d is not None and d >= cutoff}),
    }


def _build_entity_payload(state: AppState, visibility: PublicVisibility, entity_id: str) -> Dict[str, Any]:
    repo = state.entity_repository
    summary = repo.get_entity_summary(entity_id, recent_mentions_limit=1, recent_mentions_per_episode=1)
    if summary is None:
        raise _not_found("Entity")
    record = summary["entity"]
    entity_type = _entity_type_str(record.type)
    queries = repo.public_quote_queries()
    hidden_podcasts = visibility.hidden_podcast_ids()
    hidden_entities = visibility.hidden_entity_ids()
    is_person = entity_type == "person"

    said_total = 0
    if is_person:
        _, said_total = queries.quotes(QuoteFilter(speaker_id=entity_id), limit=1)
    _, about_total = queries.quotes(QuoteFilter(about_id=entity_id, exclude_speaker_id=entity_id), limit=1)

    def featured(f_recent: QuoteFilter, f_any: QuoteFilter) -> Optional[Dict[str, Any]]:
        for f in (f_recent, f_any):
            rows, _ = queries.quotes(f, order="longest", limit=25)
            standalone = [r for r in rows if stands_alone(r.get("quote") or "")]
            if standalone or rows:
                return _quote_items(state, [(standalone or rows)[0]])[0]
        return None

    since = days_ago(_FEATURED_WINDOW_DAYS)
    if is_person and said_total:
        featured_quote = featured(QuoteFilter(speaker_id=entity_id, since=since), QuoteFilter(speaker_id=entity_id))
    elif about_total:
        featured_quote = featured(
            QuoteFilter(about_id=entity_id, exclude_speaker_id=entity_id, since=since),
            QuoteFilter(about_id=entity_id, exclude_speaker_id=entity_id),
        )
    else:
        featured_quote = None

    topics = []
    if is_person:
        for row in queries.topics(entity_id, limit=8):
            if str(row["about_id"]) in hidden_entities:
                continue
            topics.append(
                {
                    "id": str(row["about_id"]),
                    "name": display_name(row["about_name"]),
                    "type": _entity_type_str(row["about_type"]),
                    "slug": entity_slug(str(row["about_id"])),
                    "quotes": int(row["quotes"]),
                }
            )

    speakers = []
    if not is_person or about_total:
        speaker_rows = queries.speakers(entity_id, since=days_ago(_SPEAKERS_WINDOW_DAYS), limit=8)
        speaker_images = state.entity_repository.get_entity_image_urls([str(r["speaker_id"]) for r in speaker_rows])
        for row in speaker_rows:
            best, _ = queries.quotes(
                QuoteFilter(speaker_id=str(row["speaker_id"]), about_id=entity_id), order="longest", limit=10
            )
            best = sorted(best, key=lambda r: not stands_alone(r.get("quote") or ""))
            speakers.append(
                {
                    "name": display_name(row["speaker_name"]),
                    "slug": entity_slug(str(row["speaker_id"])),
                    "quotes": int(row["quotes"]),
                    "shows": int(row["shows"]),
                    "image_url": speaker_images.get(str(row["speaker_id"])),
                    "quote": _quote_item(best[0])["text"] if best else None,
                }
            )

    presence = queries.presence(entity_id)

    def podcast_refs(rows: Iterable[Dict[str, Any]], count_key: str) -> List[Dict[str, Any]]:
        return [
            {"slug": r.get("podcast_slug"), "title": r["podcast_title"], "count": r.get(count_key)}
            for r in rows
            if r.get("podcast_slug")
            and str(r["podcast_id"]) not in hidden_podcasts
            and visibility.podcast_is_public(r["podcast_id"])
        ]

    related = []
    for row in summary.get("cooccurring", []):
        other = row["entity"]
        if other.id in hidden_entities:
            continue
        related.append(
            {
                "name": display_name(other.canonical_name),
                "type": _entity_type_str(other.type),
                "slug": entity_slug(other.id),
                "episode_count": row["episode_count"],
            }
        )

    enrichment = summary.get("enrichment")
    enrichment_wire = None
    if enrichment is not None and enrichment.has_content():
        affiliations = []
        for aff in enrichment.affiliations or []:
            if aff.entity_id in hidden_entities:
                continue  # A hidden entity's name must not appear on other pages either.
            ref = None
            if aff.entity_id and aff.entity_type:
                ref = {"type": _entity_type_str(aff.entity_type), "slug": entity_slug(aff.entity_id)}
            affiliations.append({"relation": aff.relation, "label": aff.label, "ref": ref})
        enrichment_wire = {
            "headline": enrichment.headline,
            "image_url": enrichment.image_url,
            "image_attribution": enrichment.image_attribution,
            "wikipedia_extract": enrichment.wikipedia_extract,
            "wikipedia_url": enrichment.wikipedia_url,
            "facts": [{"label": f.label, "value": f.value, "url": f.url} for f in (enrichment.facts or [])][:6],
            "affiliations": affiliations[:8],
        }

    guest_rows = [r for r in summary.get("guest_episodes", []) if r.get("podcast_slug") and r.get("episode_slug")]
    guest_lookup = state.repository.get_episodes_by_ids([str(r["episode_id"]) for r in guest_rows])
    guest_episodes = [
        {
            "podcast_slug": r["podcast_slug"],
            "podcast_title": r["podcast_title"],
            "episode_slug": r["episode_slug"],
            "episode_title": r["episode_title"],
            "published_at": _iso(r.get("published_at")),
        }
        for r in guest_rows
        # The same predicate as an episode page: summarised, on a public show.
        if str(r["episode_id"]) in guest_lookup
        and visibility.episode_is_public(r["podcast_id"], guest_lookup[str(r["episode_id"])][1])
    ][:12]

    roles = {
        "hosts": podcast_refs(summary.get("hosts_podcasts", []), "episode_count"),
        "recurring": podcast_refs(summary.get("recurring_podcasts", []), "episode_count"),
        "guest_episodes": guest_episodes,
    }
    stats = _stats(presence)
    facts = EntityIndexFacts(
        entity_id=record.id,
        entity_type=entity_type,
        said=said_total,
        about=about_total,
        episodes=stats["episodes"],
        has_role=bool(roles["hosts"] or roles["recurring"] or roles["guest_episodes"]),
        wikidata_qid=record.wikidata_qid,
        instance_of=instance_of_list(record.wikidata_instance_of),
    )
    return {
        "entity": {
            "name": display_name(record.canonical_name),
            "type": entity_type,
            "slug": entity_slug(record.id),
            "description": record.description,
            "wikidata_qid": record.wikidata_qid,
        },
        "enrichment": enrichment_wire,
        "stats": stats,
        "activity": _activity(presence),
        "roles": roles,
        "most_discussed_on": podcast_refs(summary.get("most_discussed_on", []), "mention_count")[:8],
        "related": _per_type(related, _RELATED_PER_TYPE),
        "featured_quote": featured_quote,
        "topics": topics,
        "speakers": speakers,
        "quote_counts": {"said": said_total, "about": about_total},
        # Spec #105 decision 3: the same rule as the sitemap's entity list.
        "indexable": entity_is_indexable(facts, entity_noindex_ids(state)),
    }


def public_entity_payload(state: AppState, entity_type: str, slug: str) -> Dict[str, Any]:
    """The cached public entity payload (also used by the page shell's head tags)."""
    visibility = get_public_visibility(state)
    entity_id = _public_entity_id(state, visibility, entity_type, slug)
    payload = _entity_cache.get_or_compute(
        (entity_id, visibility.fingerprint()), lambda: _build_entity_payload(state, visibility, entity_id)
    )
    # Spec #121: the latest Who said what edition about this entity, read
    # outside the ten-minute payload cache so a new edition links at once.
    return {**payload, "edition": latest_edition(state, entity_id)}


def current_entity_path(state: AppState, entity_type: str, slug: str, payload: Dict[str, Any]) -> Optional[str]:
    """The URL a re-typed entity lives at now, when ``entity_type/slug``
    names it under a type it no longer has (``company/suno`` for the product
    Suno). ``None`` when the URL is already current, or when the current
    URL shows another entity (an empty leftover row holding that id), so
    the old URL stays the only one that shows this entity."""
    entity = payload["entity"]
    if entity["type"] == entity_type and entity["slug"] == slug:
        return None
    visibility = get_public_visibility(state)
    try:
        current = _public_entity_id(state, visibility, entity["type"], entity["slug"])
    except HTTPException:
        return None
    if current != _public_entity_id(state, visibility, entity_type, slug):
        return None
    return f"/entities/{entity['type']}/{entity['slug']}"


def stale_entity_path(state: AppState, entity_type: str, slug: str) -> Optional[str]:
    """Where an entity lives now when ``entity_type/slug`` names nobody:
    the type segment is one the entity had at some point but neither its
    id prefix nor its current type (``topic/artificial-intelligence`` for
    ``company:artificial-intelligence`` re-typed to a product, so a URL
    Google indexed answers 301 rather than 404). ``None`` when no stored
    id carries the slug, or when the current URL shows another entity."""
    if entity_type not in _ENTITY_TYPES:
        return None
    try:
        _check_slug(slug, "Entity")
    except HTTPException:
        return None
    visibility = get_public_visibility(state)
    stored = state.entity_repository.get_entities_by_ids(url_candidate_ids(slug))
    candidates = [entity.id for entity in stored if _entity_type_str(entity.type) != entity_type]
    if not candidates:
        return None
    with_mentions = state.entity_repository.entity_ids_with_mentions(candidates) if len(candidates) > 1 else set()
    owner = url_owner(candidates, with_mentions)
    current_type = next(_entity_type_str(entity.type) for entity in stored if entity.id == owner)
    try:
        if _public_entity_id(state, visibility, current_type, slug) != owner:
            return None
    except HTTPException:
        return None
    return f"/entities/{current_type}/{slug}"


def merged_entity_path(state: AppState, entity_type: str, slug: str) -> Optional[str]:
    """Where an entity folded into another lives now, when
    ``entity_type/slug`` names nobody: a merge, a QID dedupe or an
    id-changing re-type left an ``entity_redirects`` row
    (``person:dr-sahar-yousef`` → ``person:sahar-yousef`` after the
    titled-guest merge), so a URL Google indexed answers 301, not 404.

    The URL's own id first; then the same slug under another type prefix
    (an id minted as one type, re-typed, then merged), but only to a target
    of the URL's type. ``None`` when no redirect leads to a public page.
    """
    if entity_type not in _ENTITY_TYPES:
        return None
    try:
        _check_slug(slug, "Entity")
    except HTTPException:
        return None
    repo = state.entity_repository
    visibility = get_public_visibility(state)
    own = f"{entity_type}:{slug}"
    for candidate in [own, *(cid for cid in url_candidate_ids(slug) if cid != own)]:
        target = repo.get_entity_redirect(candidate)
        if not target or not visibility.entity_is_public(target):
            continue
        path = entity_page_path(repo, target)
        if path and (candidate == own or path.startswith(f"/entities/{entity_type}/")):
            return path
    return None


@router.get("/entities/{entity_type}/{slug}")
def get_public_entity(
    entity_type: str,
    slug: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_app_state),
) -> dict:
    """A person or entity page: who they are, where they're heard, the
    featured quote, topics (people) or who's talking (things)."""
    payload = public_entity_payload(state, entity_type, slug)
    apply_public_cache_headers(request, response)
    return api_response(payload)


@router.get("/entities/{entity_type}/{slug}/quotes")
def list_public_entity_quotes(
    entity_type: str,
    slug: str,
    request: Request,
    response: Response,
    kind: str = Query("about", pattern="^(said|about)$"),
    about: Optional[str] = Query(None, max_length=120),
    page: int = Query(1, ge=1, le=200),
    state: AppState = Depends(get_app_state),
) -> dict:
    """Quote stream: ``said`` = quotes the person said (optionally ``about``
    one entity id); ``about`` = quotes by other named speakers that name it."""
    payload = public_entity_quotes_payload(state, entity_type, slug, kind, about=about, page=page)
    apply_public_cache_headers(request, response)
    return api_response(payload)


_entity_quotes_cache = TtlCache(_ENTITY_TTL_SECONDS, max_size=_PAYLOAD_CACHE_MAX)


def public_entity_quotes_payload(
    state: AppState, entity_type: str, slug: str, kind: str, about: Optional[str] = None, page: int = 1
) -> Dict[str, Any]:
    """One page of a person's or entity's quote stream (``said`` or ``about``)."""
    visibility = get_public_visibility(state)
    entity_id = _public_entity_id(state, visibility, entity_type, slug)
    if about is not None and (not _ABOUT_RE.match(about) or not visibility.entity_is_public(about)):
        raise _not_found("Topic")
    if kind == "said":
        f = QuoteFilter(speaker_id=entity_id, about_id=about)
    else:
        f = QuoteFilter(about_id=entity_id, exclude_speaker_id=entity_id)

    def build() -> Dict[str, Any]:
        rows, total = state.entity_repository.public_quote_queries().quotes(
            f, order="recent", limit=_QUOTE_PAGE, offset=(page - 1) * _QUOTE_PAGE
        )
        return {
            "quotes": _quote_items(state, rows),
            "total": total,
            "page": page,
            "next_page": page + 1 if page * _QUOTE_PAGE < total else None,
        }

    return _entity_quotes_cache.get_or_compute((entity_id, kind, about, page, visibility.fingerprint()), build)


# Spec #105 decision 2: an episode's first quote page is the same size for
# everyone, so the server-written page, its data block and the page agree.
# Spec #120: the summary picks at most seven quotes, so one page holds them.
_EPISODE_QUOTE_PAGE = 8
_EPISODE_QUOTES_MAX = 1000
_episode_quote_cache = TtlCache(_ENTITY_TTL_SECONDS, max_size=256)
_episode_moment_cache = TtlCache(_ENTITY_TTL_SECONDS, max_size=256)


def _summary_quote_items(state: AppState, podcast, episode) -> List[Dict[str, Any]]:
    """The episode page's quotes (spec #120), each with its short link id."""
    found = episode_summary_quotes(
        state.podcast_service,
        state.entity_repository,
        getattr(state, "quote_share_service", None),
        podcast,
        episode,
    )
    image_url = episode.image_url or podcast.image_url
    return [
        {
            "text": item.quote.text,
            "start_seconds": item.quote.start_ms // 1000,
            "share_id": item.share_id,
            "speaker": {
                "name": display_name(item.quote.speaker.name),
                "slug": entity_slug(item.quote.speaker.entity_id),
            },
            # A summary quote is about the episode, not one named thing.
            "about": None,
            "episode": {
                "slug": episode.slug,
                "title": episode.title,
                "pub_date": _iso(episode.pub_date),
                "image_url": image_url,
            },
            "podcast": {"slug": podcast.slug, "title": podcast.title},
        }
        for item in found
    ]


def _episode_moments(state: AppState, episode) -> List[Dict[str, Any]]:
    """The episode's transcript excerpts (the quotes public pages showed
    before spec #120), only to answer a ``#t=`` link shared before then
    with the words at that time. Never listed, never minted."""
    rows, _ = state.entity_repository.public_quote_queries().quotes(
        QuoteFilter(episode_id=str(episode.id)), order="episode", limit=_EPISODE_QUOTES_MAX
    )
    return [_quote_item(row) for row in rows]


def _nearest(items: List[Dict[str, Any]], q: Optional[int]) -> Optional[Dict[str, Any]]:
    """The quote starting within 5 seconds of ``q``, closest first."""
    if q is None:
        return None
    near = [item for item in items if abs(item["start_seconds"] - q) <= 5]
    return min(near, key=lambda item: abs(item["start_seconds"] - q)) if near else None


def _episode_quote_set(state: AppState, visibility: PublicVisibility, podcast, episode) -> Dict[str, Any]:
    """The episode's public quotes (spec #120: the summary's Best Quotes,
    checked) and the entities it mentions, capped per type."""
    hidden = visibility.hidden_entity_ids()
    # Grouped by type on the page (people, companies, products, topics, as
    # in the signed-in reader), so the cap is per type, in the reader's
    # order: guests and hosts first, then by mentions. ``role`` marks the
    # people who take part in this episode (``takes_part``), so the page lists them apart from the people
    # who are only talked about.
    mentioned = []
    per_type: Dict[str, int] = {}
    for row in get_episode_entities(episode.id, min_confidence=0.0, state=state).entities:
        kind = _entity_type_str(row.entity.type)
        if row.entity.id in hidden or per_type.get(kind, 0) >= _MENTIONED_PER_TYPE:
            continue
        per_type[kind] = per_type.get(kind, 0) + 1
        mentioned.append(
            {
                "name": display_name(row.entity.canonical_name),
                "type": kind,
                "slug": entity_slug(row.entity.id),
                "count": row.mention_count,
                "role": row.speaker_kind if kind == "person" and row.takes_part else None,
            }
        )
    every = _summary_quote_items(state, podcast, episode)
    return {"every": every, "mentioned": mentioned}


def public_episode_quotes_payload(
    state: AppState,
    podcast_slug: str,
    episode_slug: str,
    q: Optional[int] = None,
    speaker: Optional[str] = None,
    page: int = 1,
) -> Dict[str, Any]:
    """One page of an episode's quotes, plus who speaks in it and the
    entities it mentions."""
    visibility = get_public_visibility(state)
    podcast, episode = public_episode_models(state, podcast_slug, episode_slug)
    quote_set = _episode_quote_cache.get_or_compute(
        (str(episode.id), episode.summary_path, visibility.fingerprint()),
        lambda: _episode_quote_set(state, visibility, podcast, episode),
    )
    every = quote_set["every"]
    shown = [item for item in every if not speaker or item["speaker"]["slug"] == speaker]
    start = (page - 1) * _EPISODE_QUOTE_PAGE
    linked = _nearest(every, q)
    if q is not None and linked is None:
        # A link from before spec #120 names a moment, not a summary quote.
        moments = _episode_moment_cache.get_or_compute(
            (str(episode.id), visibility.fingerprint()), lambda: _episode_moments(state, episode)
        )
        linked = _nearest(moments, q)
    speakers: Dict[str, Dict[str, Any]] = {}
    for item in every:
        entry = speakers.setdefault(item["speaker"]["slug"], {**item["speaker"], "quotes": 0})
        entry["quotes"] += 1
    return {
        "quotes": shown[start : start + _EPISODE_QUOTE_PAGE],
        "total": len(shown),
        "page": page,
        "next_page": page + 1 if start + _EPISODE_QUOTE_PAGE < len(shown) else None,
        "linked": linked,
        "speakers": sorted(speakers.values(), key=lambda s: -s["quotes"]),
        "mentioned": quote_set["mentioned"],
    }


@router.get("/podcasts/{podcast_slug}/episodes/{episode_slug}/quotes")
def list_public_episode_quotes(
    podcast_slug: str,
    episode_slug: str,
    request: Request,
    response: Response,
    q: Optional[int] = Query(None, ge=0, le=60 * 60 * 12, description="Start second of a linked quote"),
    speaker: Optional[str] = Query(None, max_length=120, description="Only quotes by this person (slug)"),
    page: int = Query(1, ge=1, le=200),
    state: AppState = Depends(get_app_state),
) -> dict:
    """Quotes from one episode in episode order, a page at a time, plus who
    speaks in it and the entities it mentions.

    With ``q``, the quote starting within 5 seconds of it is returned as
    ``linked`` wherever it falls in the episode.
    """
    payload = public_episode_quotes_payload(state, podcast_slug, episode_slug, q=q, speaker=speaker, page=page)
    apply_public_cache_headers(request, response)
    return api_response(payload)


@router.get("/quote-shares/{share_id}")
def get_public_quote_share(
    share_id: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_app_state),
) -> dict:
    """One shared quote by its short link id (spec #114): the words as they
    were shared, who said them and where. The episode page shows it as the
    linked quote. 404 for an unknown or non-public share, 410 for one that
    was withdrawn."""
    service = getattr(state, "quote_share_service", None)
    try:
        share = service.resolve(share_id) if service is not None else None
    except ShareGone:
        raise HTTPException(status_code=410, detail="Quote link withdrawn") from None
    if share is None:
        raise _not_found("Quote link")
    apply_public_cache_headers(request, response)
    return api_response(
        {
            "share": {
                "id": share.id,
                "text": share.text,
                "start_seconds": share.start_seconds,
                "speaker": (
                    {"name": share.speaker_name, "slug": entity_slug(share.speaker_id)}
                    if share.speaker_name and share.speaker_id
                    else None
                ),
                "episode": {"slug": share.episode_slug, "title": share.episode_title},
                "podcast": {"slug": share.podcast_slug, "title": share.podcast_title},
            }
        }
    )


_TRENDING_TTL_SECONDS = 1800.0
_trending_cache = TtlCache(_TRENDING_TTL_SECONDS, max_size=4)


@router.get("/who-said-what")
def get_who_said_what(
    request: Request,
    response: Response,
    state: AppState = Depends(get_app_state),
) -> dict:
    """The landing's "Who said what this week": the subject discussed by the
    most distinct named speakers across the most shows in the last 7 days
    (30 if the week is quiet), with up to three quotes from different
    speakers on different shows."""
    payload = public_who_said_what_payload(state)
    apply_public_cache_headers(request, response)
    return api_response(payload)


def public_who_said_what_payload(state: AppState) -> Dict[str, Any]:
    """The landing's "Who said what this week" (cached half an hour), and
    the latest weekly edition (spec #121), read on its own shorter cache."""
    visibility = get_public_visibility(state)
    trending = _trending_cache.get_or_compute(visibility.fingerprint(), lambda: _pick_trending(state))
    return {**trending, "edition": latest_edition(state)}


def _pick_trending(state: AppState) -> Dict[str, Any]:
    queries = state.entity_repository.public_quote_queries()
    payload = {"entity": None, "days": 7, "shows": 0, "speakers": 0, "quotes": []}
    for days in (7, 30):
        top = queries.trending(since=days_ago(days), limit=1)
        if not top:
            continue
        row = top[0]
        about_id = str(row["about_id"])
        rows, _ = queries.quotes(QuoteFilter(about_id=about_id, since=days_ago(days)), order="longest", limit=40)
        rows = sorted(rows, key=lambda r: not stands_alone(r.get("quote") or ""))
        picked_rows: List[Dict[str, Any]] = []
        seen_speakers: set = set()
        seen_shows: set = set()
        for quote_row in rows:
            speaker, show = str(quote_row["speaker_id"]), quote_row["podcast_slug"]
            if speaker in seen_speakers or show in seen_shows:
                continue
            picked_rows.append(quote_row)
            seen_speakers.add(speaker)
            seen_shows.add(show)
            if len(picked_rows) == 3:
                break
        picked = _quote_items(state, picked_rows)
        payload = {
            "entity": {
                "name": display_name(row["about_name"]),
                "type": _entity_type_str(row["about_type"]),
                "slug": entity_slug(about_id),
            },
            "days": days,
            "shows": int(row["shows"]),
            "speakers": int(row["speakers"]),
            "quotes": picked,
        }
        break
    return payload


# ---------------------------------------------------------------------------
# Spec #121 — the weekly Who said what editions
# ---------------------------------------------------------------------------

_EDITION_TTL_SECONDS = 60.0
_edition_cache = TtlCache(_EDITION_TTL_SECONDS, max_size=128)
_EDITIONS_LISTED = 52


def series_label(series: str) -> str:
    """How a series is named on the page: ``ai`` → AI, ``tech-policy`` → Tech policy."""
    return series.upper() if len(series) <= 3 else series.replace("-", " ").capitalize()


def _edition_ref(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "series": row["series"],
        "date": row["edition_date"],
        "title": row["title"],
        "standfirst": row["standfirst"],
        "path": f"/who-said-what/{row['series']}/{row['edition_date']}",
    }


def _current_speaker(state: AppState, block: Dict[str, Any], speakers_now: Dict[int, str]) -> Optional[str]:
    """The entity speaking the quote now: the transcript's speaker for its
    segment (a spec #110 rename reaches here), when that is the one the
    edition was checked against or the one it was merged into. None means
    the quote no longer stands as checked."""
    stored = str(block["speaker_entity_id"])
    now = speakers_now.get(int(block["segment_id"]))
    if now is None:
        return None
    if now == stored:
        return now
    merged_into = state.entity_repository.get_entity_redirect(stored)
    return now if merged_into == now else None


def _live_share_id(state: AppState, share_id: Optional[str]) -> Optional[str]:
    """``share_id`` while its /q link still answers; None once withdrawn."""
    service = getattr(state, "quote_share_service", None)
    if not share_id or service is None:
        return share_id if service is None else None
    try:
        return share_id if service.resolve(share_id) is not None else None
    except ShareGone:
        return None


def _edition_quotes(
    state: AppState, visibility: PublicVisibility, blocks: List[Dict[str, Any]]
) -> Dict[int, Optional[Dict[str, Any]]]:
    """Each quote block (by position) as a public quote card, or None when
    it no longer stands: its episode left the public pages, the transcript
    now gives the words to someone else, or its speaker was hidden."""
    quotes = [(i, b) for i, b in enumerate(blocks) if b.get("kind") == "quote"]
    by_episode: Dict[str, Any] = {}
    speakers: Dict[str, Dict[int, str]] = {}
    queries = state.entity_repository.public_quote_queries()
    for _i, block in quotes:
        episode_id = str(block["episode_id"])
        if episode_id not in by_episode:
            by_episode[episode_id] = state.repository.get_episode(episode_id)
            speakers[episode_id] = {
                int(row["segment_id"]): str(row["speaker_id"]) for row in queries.segment_speakers(episode_id)
            }
    current = {i: _current_speaker(state, b, speakers[str(b["episode_id"])]) for i, b in quotes}
    refs = _entity_refs(state, visibility, [c for c in current.values() if c])
    out: Dict[int, Optional[Dict[str, Any]]] = {}
    for i, block in quotes:
        found = by_episode[str(block["episode_id"])]
        speaker_id = current[i]
        if not found or speaker_id is None or speaker_id not in refs:
            out[i] = None
            continue
        podcast, episode = found
        if not visibility.episode_is_public(str(podcast.id), episode):
            out[i] = None
            continue
        out[i] = {
            "text": block["text"],
            "start_seconds": int(block["start_ms"]) // 1000,
            "share_id": _live_share_id(state, block.get("share_id")),
            "speaker": {"name": refs[speaker_id]["name"], "slug": refs[speaker_id]["slug"]},
            "about": None,
            "episode": {
                "slug": episode.slug,
                "title": episode.title,
                "pub_date": _iso(episode.pub_date),
                "image_url": episode.image_url or podcast.image_url,
            },
            "podcast": {"slug": podcast.slug, "title": podcast.title},
        }
    return out


def _build_edition_payload(state: AppState, visibility: PublicVisibility, series: str, day: str) -> Dict[str, Any]:
    service = getattr(state, "edition_service", None)
    row = service.get(series, day) if service is not None else None
    if row is None:
        raise _not_found("Edition")
    if row["status"] != "published":
        # Withdrawn (spec #121 A4): gone for good, so search engines drop it.
        raise HTTPException(status_code=410, detail="This edition was withdrawn.")
    blocks = row.get("blocks") or []
    cards = _edition_quotes(state, visibility, blocks)
    topic_id = row.get("topic_entity_id")
    topic_refs = _entity_refs(state, visibility, [topic_id] if topic_id else [])
    out: List[Dict[str, Any]] = []
    for index, block in enumerate(blocks):
        if block.get("kind") == "markdown":
            out.append({"kind": "markdown", "text": block["text"]})
        elif cards.get(index) is not None:
            out.append({"kind": "quote", "quote": cards[index]})
        else:
            logger.info("edition_quote_withheld", series=series, edition_date=day, episode_id=block.get("episode_id"))
    others = [_edition_ref(r) for r in service.list_published(series, limit=6) if r["edition_date"] != day][:5]
    return {
        **_edition_ref(row),
        "published_at": _iso(row.get("published_at")),
        "updated_at": _iso(row.get("updated_at")),
        "topic": {k: topic_refs[topic_id][k] for k in ("name", "type", "slug")} if topic_id in topic_refs else None,
        "blocks": out,
        "more": others,
    }


def public_edition_payload(state: AppState, series: str, day: str) -> Dict[str, Any]:
    """One published edition (cached a minute, so a publish shows at once).
    Raises 404 for none, 410 for a withdrawn one."""
    if not _SERIES_RE.match(series) or parse_edition_date(day) is None:
        raise _not_found("Edition")
    visibility = get_public_visibility(state)
    status, payload = _edition_cache.get_or_compute(
        ("edition", series, day, visibility.fingerprint()),
        lambda: _try_edition(state, visibility, series, day),
    )
    if payload is None:
        raise HTTPException(status_code=status, detail="Edition not found" if status == 404 else "Edition withdrawn")
    return payload


def _try_edition(
    state: AppState, visibility: PublicVisibility, series: str, day: str
) -> Tuple[int, Optional[Dict[str, Any]]]:
    try:
        return 200, _build_edition_payload(state, visibility, series, day)
    except HTTPException as exc:
        return exc.status_code, None


def public_editions_payload(state: AppState, series: Optional[str] = None) -> Dict[str, Any]:
    """Published editions, newest first: every series, or one."""
    if series is not None and not _SERIES_RE.match(series):
        raise _not_found("Edition")
    service = getattr(state, "edition_service", None)

    def build() -> Dict[str, Any]:
        rows = service.list_published(series, limit=_EDITIONS_LISTED) if service is not None else []
        title = f"Who said what: {series_label(series)}" if series else "Who said what"
        return {"series": series, "title": title, "editions": [_edition_ref(r) for r in rows]}

    payload = _edition_cache.get_or_compute(("editions", series), build)
    if series is not None and not payload["editions"]:
        raise _not_found("Edition")
    return payload


def latest_edition(state: AppState, topic_entity_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The newest published edition (of a topic's series, when given), as a
    link; None when there is none. Never raises: a link is optional."""
    service = getattr(state, "edition_service", None)
    if service is None:
        return None

    def build() -> Optional[Dict[str, Any]]:
        try:
            if topic_entity_id is not None:
                row = service.latest_for_topic(topic_entity_id)
            else:
                rows = service.list_published(limit=1)
                row = rows[0] if rows else None
        except Exception:  # noqa: BLE001 - the page renders without the link
            logger.warning("latest_edition_failed", topic=topic_entity_id, exc_info=True)
            return None
        return _edition_ref(row) if row else None

    return _edition_cache.get_or_compute(("latest", topic_entity_id), build)


@router.get("/editions")
def get_editions(
    request: Request,
    response: Response,
    series: Optional[str] = Query(None),
    state: AppState = Depends(get_app_state),
) -> dict:
    """Published Who said what editions, newest first (spec #121)."""
    payload = public_editions_payload(state, series)
    apply_public_cache_headers(request, response)
    return api_response(payload)


@router.get("/editions/{series}/{edition_date}")
def get_edition(
    series: str,
    edition_date: str,
    request: Request,
    response: Response,
    state: AppState = Depends(get_app_state),
) -> dict:
    """One edition: its prose and its checked quotes (spec #121)."""
    payload = public_edition_payload(state, series, edition_date)
    apply_public_cache_headers(request, response)
    return api_response(payload)


# ---------------------------------------------------------------------------
# Spec #94 §7 / #95 Layer B — public page views
# ---------------------------------------------------------------------------


class PageViewRequest(BaseModel):
    """What the public site reports on each route change."""

    path: str = Field(max_length=512)
    referrer: Optional[str] = Field(default=None, max_length=2048)


class QuoteSharedRequest(BaseModel):
    """What the public site reports when a quote's share button is used."""

    method: Literal["link", "share"]


def _external_referrer_host(referrer: Optional[str], request: Request, public_base_url: str) -> Optional[str]:
    """The referring site's host, or None for none, our own site or junk."""
    if not referrer:
        return None
    try:
        parts = urlsplit(referrer)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return None
    own = {(request.url.hostname or "").lower(), (urlsplit(public_base_url).hostname or "").lower()}
    return None if host in own else host[:200]


def _counted_object_id(state: AppState, path: str, kind: str) -> Optional[str]:
    """The id a public view is counted under (spec #103 Phase 2): ``''`` for
    the landing and top pages, the object's id for a show, episode or
    entity page, None for share and legal pages, an unknown slug or a page
    the public site would 404 (hidden show, episode without a summary)."""
    if kind in ("landing", "top"):
        return ""
    parts = path.split("?", 1)[0].split("#", 1)[0].strip("/").split("/")
    visibility = get_public_visibility(state)
    try:
        if kind == "podcast":
            return str(_public_podcast_row(state, visibility, parts[1])["id"])
        if kind == "episode":
            return str(public_episode_models(state, parts[1], parts[3])[1].id)
        if kind == "entity":
            entity_id = _entity_id_from_path(state.entity_repository, parts[1], parts[2])
            return entity_id if visibility.entity_is_public(entity_id) else None
        if kind == "edition":
            # Spec #121: an edition by series/date; the archive pages as ''.
            if len(parts) < 3:
                return ""
            return f"{parts[1]}/{public_edition_payload(state, parts[1], parts[2])['date']}"
    except HTTPException:
        return None
    return None


def _count_public_view(state: AppState, path: str, kind: str) -> None:
    """One more view on today's counter for this page; never fails the beacon."""
    repository = state.public_page_view_repository
    if repository is None:
        return
    try:
        object_id = _counted_object_id(state, path, kind)
        if object_id is not None:
            repository.increment(datetime.now(timezone.utc).date(), kind, object_id)
    except Exception:  # noqa: BLE001 - a counter never breaks the page it counts
        logger.warning("public_page_view_count_failed", kind=kind, exc_info=True)


@router.post("/quote-shared", status_code=204)
def public_quote_shared(
    payload: QuoteSharedRequest, request: Request, state: AppState = Depends(get_app_state)
) -> Response:
    """Count one use of the share button on a public quote (spec #114).

    The public site has no analytics client of its own (spec #95), so, like
    a page view, the action is reported here and the server forwards it for
    browsers, with the same daily visitor key and opt-outs. Only how it was
    shared (``link`` copied, or the phone's ``share`` sheet): never the
    quote or its link. Writes nothing. Always 204: fire-and-forget.
    """
    ua_class = classify_user_agent(request.headers.get("user-agent"))
    logger.info("public_quote_shared", method=payload.method, ua_class=ua_class)
    if ua_class == "browser":
        capture_event(state, request, PublicQuoteShared(method=payload.method))
    return Response(status_code=204)


@router.post("/pageview", status_code=204)
def public_page_view(payload: PageViewRequest, request: Request, state: AppState = Depends(get_app_state)) -> Response:
    """Count one signed-out view of a public page.

    The public site sends this on every route change, because after the
    first load it navigates without asking the server for HTML. The server
    decides the page kind from the path (never the client), logs every
    view, and sends browsers (not crawlers or link previews) to PostHog
    with a daily visitor key. Browser views of a show, episode, entity,
    top or landing page also go on a per-page daily counter (spec #103),
    with no visitor id. Signed-in readers and unknown paths are ignored.
    Always 204: the caller is fire-and-forget.
    """
    kind = public_page_kind(payload.path)
    if kind is None or has_valid_session(request):
        return Response(status_code=204)
    ua_class = classify_user_agent(request.headers.get("user-agent"))
    referrer_host = _external_referrer_host(payload.referrer, request, state.config.public_base_url)
    logger.info("public_page_view", kind=kind, ua_class=ua_class, referrer_host=referrer_host)
    if ua_class == "browser":
        capture_event(state, request, PublicPageView(kind=kind, referrer_host=referrer_host))
        _count_public_view(state, payload.path, kind)
    return Response(status_code=204)
