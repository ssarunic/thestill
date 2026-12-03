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

"""Spec #94 Phase A — the signed-out public API under ``/api/public``.

The app runs in multi-user mode (the only mode that mounts it) against a
tmp SQLite corpus: one public show with a summarised episode, an episode
with no summary, an ``N/A`` summary, and a hidden show.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from thestill.models.podcast import Episode, Podcast
from thestill.utils.config import Config
from thestill.web import dependencies
from thestill.web.app import create_app
from thestill.web.middleware import rate_limit
from thestill.web.public_access import clear_public_caches, get_public_visibility
from thestill.web.routes import api_public

REAL_SUMMARY = "## 1. 🎙️ The Gist\n\nTwo hosts argue about chips.\n\n## 2. Timeline\n\n- [01:00] Start\n"
FORBIDDEN_KEYS = {
    "rss_url",
    "state",
    "external_id",
    "refresh_pending",
    "is_following",
    "failure_reason",
    "failed_at_stage",
    "origin",
    "import_kind",
    "playback",
    "user_region",
}


@pytest.fixture
def app_config(tmp_path: Path) -> Config:
    return Config(
        storage_path=tmp_path,
        multi_user=True,
        public_base_url="https://thestill.test",
        google_client_id="test-client",
        google_client_secret="test-secret",
        jwt_secret_key="test" * 16,
        cookie_secure=False,
    )


@pytest.fixture(autouse=True)
def _fresh_buckets() -> Iterator[None]:
    rate_limit.reset_for_testing()
    clear_public_caches()
    yield
    rate_limit.reset_for_testing()


@pytest.fixture
def anon(app_config: Config, app_state) -> TestClient:
    app = create_app(app_config)
    app.state.app_state = app_state
    return TestClient(app)


def _write_summary(app_state, name: str, content: str) -> str:
    path = app_state.path_manager.summary_file(name)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(content, encoding="utf-8")
    return name


def _seed(app_state) -> None:
    now = datetime.now(timezone.utc)

    def episode(n: int, slug: str, summary: str | None, preview: str | None) -> Episode:
        return Episode(
            id=f"00000000-0000-0000-0000-00000000000{n}",
            external_id=f"guid-{n}",
            title=f"Episode {n}",
            description="Publisher notes.",
            slug=slug,
            pub_date=now - timedelta(days=n),
            audio_url=f"https://example.com/{n}.mp3",
            summary_path=_write_summary(app_state, f"{slug}_summary.md", summary) if summary else None,
            summary_preview=preview,
            raw_transcript_path=f"{slug}_transcript.json",
            clean_transcript_path=f"{slug}_clean.md",
        )

    public = Podcast(
        id="11111111-1111-1111-1111-111111111111",
        rss_url="https://example.com/public.xml",
        title="Public Show",
        description="A show about chips.",
        slug="public-show",
        created_at=now,
        episodes=[
            episode(1, "summarised", REAL_SUMMARY, "Two hosts argue about chips."),
            episode(2, "no-summary", None, None),
            episode(3, "not-applicable", "N/A — this episode is a trailer.", ""),
        ],
    )
    hidden = Podcast(
        id="22222222-2222-2222-2222-222222222222",
        rss_url="https://example.com/hidden.xml",
        title="Hidden Show",
        description="",
        slug="hidden-show",
        created_at=now,
        episodes=[episode(4, "hidden-episode", REAL_SUMMARY, "Two hosts argue about chips.")],
    )
    for podcast in (public, hidden):
        app_state.repository.save(podcast)
        for ep in podcast.episodes:
            if ep.summary_preview is not None:
                app_state.repository.set_episode_summary_preview(ep.id, ep.summary_preview)
                # Fully processed: entities extracted, so the page is indexable.
                app_state.repository.update_entity_extraction_status(episode_id=ep.id, status="complete")
    app_state.repository.set_podcast_public_pages(hidden.id, False)


def _walk_keys(value) -> set:
    keys: set = set()
    if isinstance(value, dict):
        for k, v in value.items():
            keys.add(k)
            keys |= _walk_keys(v)
    elif isinstance(value, list):
        for v in value:
            keys |= _walk_keys(v)
    return keys


def _assert_clean(body: dict) -> None:
    keys = _walk_keys(body)
    assert not keys & FORBIDDEN_KEYS, keys & FORBIDDEN_KEYS
    assert not [k for k in keys if k.endswith("_path")]


def test_public_podcast_is_readable_without_a_session(anon, app_state):
    _seed(app_state)
    response = anon.get("/api/public/podcasts/public-show")
    assert response.status_code == 200, response.text
    podcast = response.json()["podcast"]
    assert podcast["title"] == "Public Show"
    assert podcast["summarised_count"] == 1
    _assert_clean(response.json())
    assert response.headers["Cache-Control"].startswith("public")
    assert response.headers["Vary"] == "Cookie, Authorization"


def test_hidden_and_unknown_podcasts_are_404(anon, app_state):
    _seed(app_state)
    assert anon.get("/api/public/podcasts/hidden-show").status_code == 404
    assert anon.get("/api/public/podcasts/hidden-show/episodes/hidden-episode").status_code == 404
    assert anon.get("/api/public/podcasts/nope").status_code == 404
    assert anon.get("/api/public/podcasts/Not_A_Slug").status_code == 404


def test_episode_list_has_only_real_summaries(anon, app_state):
    _seed(app_state)
    body = anon.get("/api/public/podcasts/public-show/episodes").json()
    assert [e["slug"] for e in body["episodes"]] == ["summarised"]
    assert body["total"] == 1
    _assert_clean(body)


def test_episode_without_a_real_summary_is_404(anon, app_state):
    _seed(app_state)
    assert anon.get("/api/public/podcasts/public-show/episodes/no-summary").status_code == 404
    assert anon.get("/api/public/podcasts/public-show/episodes/not-applicable").status_code == 404
    assert anon.get("/api/public/podcasts/public-show/episodes/not-applicable/summary").status_code == 404


def test_public_episode_shape(anon, app_state):
    _seed(app_state)
    response = anon.get("/api/public/podcasts/public-show/episodes/summarised")
    assert response.status_code == 200, response.text
    episode = response.json()["episode"]
    assert episode["has_transcript"] is True
    assert episode["podcast"]["slug"] == "public-show"
    _assert_clean(response.json())


def test_summary_never_calls_an_llm_or_translates(anon, app_state, monkeypatch):
    _seed(app_state)

    def _boom(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("the public summary route must not build an LLM provider")

    monkeypatch.setattr("thestill.core.llm_provider.create_llm_provider_from_config", _boom)
    response = anon.get("/api/public/podcasts/public-show/episodes/summarised/summary")
    assert response.status_code == 200, response.text
    assert "Two hosts argue" in response.json()["content"]
    assert "citations" not in response.json()
    assert anon.get("/api/public/podcasts/public-show/episodes/summarised/summary?lang=fr").status_code == 404


def test_summary_serves_only_the_lead(anon, app_state):
    _seed(app_state)
    response = anon.get("/api/public/podcasts/public-show/episodes/summarised/summary")
    assert response.status_code == 200, response.text
    assert "[01:00] Start" not in response.text
    assert response.json()["more_sections"] == ["Timeline"]


def test_summary_lead_keeps_gist_and_takeaways_and_names_the_rest():
    summary = "\n".join(
        [
            "## 1. 🎙️ The Gist",
            "Two hosts argue about chips.",
            "## 2. ⏱️ Timeline",
            "- [01:00] Start",
            "## 3. 🧠 Key Takeaways",
            "- Chips are hard.",
            "## 5. 💬 Best Quotes",
            "> A secret quote",
            '## 9. 💩 The "BS" Test',
            "Mostly fine.",
        ]
    )
    lead, more = api_public._summary_lead(summary)
    assert lead == "## 🎙️ The Gist\nTwo hosts argue about chips.\n## 🧠 Key Takeaways\n- Chips are hard."
    assert more == ["Timeline", "Best Quotes", 'The "BS" Test']


def test_summary_lead_without_known_sections_keeps_the_first():
    lead, more = api_public._summary_lead("Intro line\n## Overview\nBody\n## Details\nHidden")
    assert lead == "Intro line\n## Overview\nBody"
    assert more == ["Details"]


def test_opening_a_show_never_enqueues_a_refresh(anon, app_state, monkeypatch):
    _seed(app_state)

    def _boom(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("public reads must not trigger refresh-on-open")

    monkeypatch.setattr(app_state.refresh_on_open, "maybe_trigger", _boom)
    assert anon.get("/api/public/podcasts/public-show").status_code == 200


def test_recent_summaries_feed(anon, app_state):
    _seed(app_state)
    body = anon.get("/api/public/recent-summaries?limit=6").json()
    assert [e["slug"] for e in body["episodes"]] == ["summarised"]
    assert body["episodes"][0]["podcast"]["slug"] == "public-show"
    assert anon.get("/api/public/recent-summaries?limit=50").status_code == 422


def test_credentialed_requests_are_private(anon, app_state):
    _seed(app_state)
    for headers in ({"Authorization": "Bearer not-a-real-token"}, {"Cookie": f"{dependencies.AUTH_COOKIE_NAME}=x"}):
        response = anon.get("/api/public/podcasts/public-show", headers=headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-cache"
        assert response.headers["Vary"] == "Cookie, Authorization"


def test_anonymous_callers_are_rate_limited(anon, app_state, monkeypatch):
    _seed(app_state)
    monkeypatch.setattr(rate_limit, "PUBLIC_LIMIT", rate_limit.RateLimit(max_events=3, window_seconds=60))
    codes = [anon.get("/api/public/podcasts/public-show").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_only_public_and_auth_routes_skip_authentication(app_config, app_state):
    """Default-deny holds: every /api route needs a session unless it is on
    the written allowlist (spec #94 FM: a new router silently public)."""
    app = create_app(app_config)
    guards = {dependencies.require_auth, dependencies.require_admin}

    def guarded(route: APIRoute) -> bool:
        stack = list(route.dependant.dependencies)
        while stack:
            dep = stack.pop()
            if dep.call in guards:
                return True
            stack.extend(dep.dependencies)
        return False

    open_routes = sorted(
        route.path
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/") and not guarded(route)
    )
    assert open_routes
    assert all(path.startswith(("/api/public/", "/api/auth/")) for path in open_routes), open_routes


def test_single_user_mode_mounts_no_public_api(tmp_path):
    config = Config(storage_path=tmp_path, multi_user=False, jwt_secret_key="test" * 16, cookie_secure=False)
    app = create_app(config)
    assert not [r for r in app.routes if getattr(r, "path", "").startswith("/api/public")]


# ---------------------------------------------------------------------------
# Phase D — people, entities and quotes
# ---------------------------------------------------------------------------

GALLOWAY_LINE = (
    "I think Nvidia has built the deepest moat in enterprise computing, and the market is only starting to price it."
)
ELSON_LINE = (
    "Scott keeps saying Nvidia is overvalued, but the data centre numbers keep proving him wrong every quarter."
)


def _seed_people(app_state) -> None:
    from thestill.models.entities import EntityMention, EntityRecord, EntityType, MentionRole

    _seed(app_state)
    repo = app_state.entity_repository
    for entity_id, kind, name in (
        ("person:scott-galloway", EntityType.PERSON, "Scott Galloway"),
        ("person:ed-elson", EntityType.PERSON, "Ed Elson"),
        ("person:hidden-person", EntityType.PERSON, "Hidden Person"),
        ("company:nvidia", EntityType.COMPANY, "Nvidia"),
    ):
        repo.upsert_entity(EntityRecord(id=entity_id, type=kind, canonical_name=name))
    episode_id = "00000000-0000-0000-0000-000000000001"

    def speaking(segment: int, who: str, name: str) -> EntityMention:
        return EntityMention(
            entity_id=who,
            episode_id=episode_id,
            segment_id=segment,
            start_ms=segment * 60_000,
            end_ms=segment * 60_000 + 20_000,
            speaker=name,
            role=MentionRole.SPEAKING,
            surface_form=name,
            quote_excerpt="First sentence only.",
            confidence=1.0,
            extractor="speaker:synth",
        )

    def named(segment: int, about: str, speaker: str, quote: str) -> EntityMention:
        return EntityMention(
            entity_id=about,
            episode_id=episode_id,
            segment_id=segment,
            start_ms=segment * 60_000 + 5_000,
            end_ms=segment * 60_000 + 8_000,
            speaker=speaker,
            role=MentionRole.MENTIONED,
            surface_form="Nvidia",
            quote_excerpt=quote,
            confidence=0.9,
            extractor="gliner:test",
        )

    repo.insert_mentions(
        [
            speaking(2, "person:scott-galloway", "Scott Galloway"),
            named(2, "company:nvidia", "Scott Galloway", GALLOWAY_LINE),
            speaking(3, "person:ed-elson", "Ed Elson"),
            named(3, "company:nvidia", "Ed Elson", ELSON_LINE),
            named(3, "person:scott-galloway", "Ed Elson", ELSON_LINE),
            # A sponsor read by the host is never a public quote.
            speaking(4, "person:scott-galloway", "Scott Galloway"),
            named(
                4,
                "company:nvidia",
                "Scott Galloway",
                "This episode is brought to you by Nvidia, use code PROFG for ten percent off today.",
            ),
            # An unnamed speaker's segment has no resolved speaking row.
            named(
                5,
                "company:nvidia",
                "SPEAKER_03",
                "Nvidia is a company that somebody we cannot name talked about at great length.",
            ),
            # A hidden person's quotes disappear everywhere.
            speaking(6, "person:hidden-person", "Hidden Person"),
            named(
                6,
                "company:nvidia",
                "Hidden Person",
                "Nvidia is something the hidden person has a long and detailed opinion about, apparently.",
            ),
        ]
    )
    with app_state.repository._get_connection() as conn:  # noqa: SLF001 - fixture write
        conn.execute("UPDATE entity_mentions SET resolution_status = 'resolved' WHERE entity_id IS NOT NULL")
    repo.set_entity_public_hidden("person:hidden-person", True)


def test_person_page_payload(anon, app_state):
    _seed_people(app_state)
    response = anon.get("/api/public/entities/person/scott-galloway")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["entity"]["name"] == "Scott Galloway"
    assert body["featured_quote"]["text"] == GALLOWAY_LINE
    assert body["quote_counts"] == {"said": 1, "about": 1}
    assert [t["name"] for t in body["topics"]] == ["Nvidia"]
    assert body["stats"]["shows"] == 1
    _assert_clean(body)


def test_person_quote_streams(anon, app_state):
    _seed_people(app_state)
    said = anon.get("/api/public/entities/person/scott-galloway/quotes?kind=said").json()
    assert [q["text"] for q in said["quotes"]] == [GALLOWAY_LINE]
    filtered = anon.get("/api/public/entities/person/scott-galloway/quotes?kind=said&about=company:nvidia").json()
    assert filtered["total"] == 1
    about = anon.get("/api/public/entities/person/scott-galloway/quotes?kind=about").json()
    assert [(q["speaker"]["name"], q["text"]) for q in about["quotes"]] == [("Ed Elson", ELSON_LINE)]


def test_entity_page_whos_talking_excludes_sponsor_unnamed_and_hidden(anon, app_state):
    _seed_people(app_state)
    body = anon.get("/api/public/entities/company/nvidia").json()
    names = sorted(s["name"] for s in body["speakers"])
    assert names == ["Ed Elson", "Scott Galloway"]
    stream = anon.get("/api/public/entities/company/nvidia/quotes").json()
    texts = [q["text"] for q in stream["quotes"]]
    assert sorted(texts) == sorted([GALLOWAY_LINE, ELSON_LINE])
    assert len(body["activity"]["weeks"]) == 26


def test_hidden_entities_are_404(anon, app_state):
    _seed_people(app_state)
    assert anon.get("/api/public/entities/person/hidden-person").status_code == 404
    assert anon.get("/api/public/entities/person/nobody").status_code == 404
    assert anon.get("/api/public/entities/planet/earth").status_code == 404


HIDDEN_LINE = "Nvidia is something the hidden person has a long and detailed opinion about, apparently."
UNNAMED_LINE = "Nvidia is a company that somebody we cannot name talked about at great length."


def _seed_summary_quotes(app_state, quotes: str, *, head: str = REAL_SUMMARY, galloway_turn: str | None = None) -> None:
    """Spec #120: give the summarised episode a transcript and a summary
    whose Best Quotes cite it, with the citations sidecar written as the
    summarizer writes it. Segment ``n`` starts at ``n`` minutes, as the
    speaking rows of ``_seed_people`` say."""
    from thestill.core.summary_citations import resolve_and_persist_summary_citations

    texts = {
        2: galloway_turn or f"Well, look. {GALLOWAY_LINE}",
        3: ELSON_LINE,
        4: "This episode is brought to you by Nvidia, use code PROFG for ten percent off today.",
        5: UNNAMED_LINE,
        6: HIDDEN_LINE,
    }
    speakers = {2: "Scott Galloway", 3: "Ed Elson", 4: "Scott Galloway", 5: "SPEAKER_03", 6: "Hidden Person"}
    annotated = {
        "episode_id": "00000000-0000-0000-0000-000000000001",
        "playback_time_offset_seconds": 0.0,
        "algorithm_version": "v1",
        "transcript_source_duration_s": None,
        "segments": [
            {
                "id": n,
                "start": n * 60.0,
                "end": n * 60.0 + 20.0,
                "speaker": speakers[n],
                "text": text,
                "kind": "content",
            }
            for n, text in texts.items()
        ],
    }
    name = "summarised_annotated.json"
    path = app_state.path_manager.clean_transcripts_dir() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(annotated), encoding="utf-8")
    app_state.repository.update_episode(
        "https://example.com/public.xml", "guid-1", {"clean_transcript_json_path": name}
    )
    _podcast, episode = app_state.repository.get_episode("00000000-0000-0000-0000-000000000001")
    resolve_and_persist_summary_citations(
        summary_markdown=head + "\n## 5. 💬 Best Quotes\n\n" + quotes,
        episode=episode,
        summary_path=Path(app_state.path_manager.summary_file(episode.summary_path)),
        path_manager=app_state.path_manager,
        file_storage=app_state.podcast_service.file_storage,
    )
    clear_public_caches()


BEST_QUOTES = (
    f'* "{GALLOWAY_LINE}" - Scott Galloway [02:00]\n'
    f'* "{ELSON_LINE}" - Ed Elson [03:00]\n'
    # Unnamed, hidden, misattributed and made-up quotes never appear.
    f'* "{UNNAMED_LINE}" - Ed Elson [05:00]\n'
    f'* "{HIDDEN_LINE}" - Hidden Person [06:00]\n'
    f'* "{ELSON_LINE}" - Scott Galloway [03:00]\n'
    '* "Nvidia will be worth a hundred trillion dollars by Friday." - Scott Galloway [02:00]\n'
)


def test_episode_quotes_are_the_summarys_checked_best_quotes(anon, app_state):
    _seed_people(app_state)
    _seed_summary_quotes(app_state, BEST_QUOTES)
    body = anon.get("/api/public/podcasts/public-show/episodes/summarised/quotes?q=125").json()
    assert [(q["speaker"]["name"], q["text"], q["start_seconds"]) for q in body["quotes"]] == [
        ("Scott Galloway", GALLOWAY_LINE, 120),
        ("Ed Elson", ELSON_LINE, 180),
    ]
    assert all(q["about"] is None for q in body["quotes"])
    assert body["linked"]["text"] == GALLOWAY_LINE
    assert "Hidden Person" not in {m["name"] for m in body["mentioned"]}


def test_episode_without_checked_summary_quotes_shows_none(anon, app_state):
    _seed_people(app_state)
    body = anon.get("/api/public/podcasts/public-show/episodes/summarised/quotes").json()
    # No transcript and no quotes section: transcript excerpts are not a fallback.
    assert body["quotes"] == [] and body["total"] == 0 and body["speakers"] == []
    assert body["mentioned"]


def test_a_failed_quote_check_shows_no_quotes_and_keeps_the_rest(anon, app_state, monkeypatch):
    from thestill.services import public_summary_quotes

    _seed_people(app_state)
    _seed_summary_quotes(app_state, BEST_QUOTES)

    def broken(*_args, **_kwargs):
        raise OSError("sidecar unreadable")

    monkeypatch.setattr(public_summary_quotes, "verified_summary_quotes", broken)
    response = anon.get("/api/public/podcasts/public-show/episodes/summarised/quotes")
    assert response.status_code == 200
    assert response.json()["quotes"] == [] and response.json()["mentioned"]


def test_a_link_from_before_summary_quotes_still_finds_its_words(anon, app_state):
    _seed_people(app_state)
    _seed_summary_quotes(app_state, f'* "{GALLOWAY_LINE}" - Scott Galloway [02:00]\n')
    body = anon.get("/api/public/podcasts/public-show/episodes/summarised/quotes?q=185").json()
    assert [q["text"] for q in body["quotes"]] == [GALLOWAY_LINE]
    # The transcript excerpt at that time answers the old #t= link, unminted.
    assert body["linked"]["text"] == ELSON_LINE and body["linked"]["share_id"] is None


def test_who_said_what_picks_a_thing_with_several_speakers(anon, app_state):
    _seed_people(app_state)
    with app_state.repository._get_connection() as conn:  # noqa: SLF001 - fixture write
        conn.execute(
            "UPDATE episodes SET pub_date = ? WHERE slug = 'summarised'", (datetime.now(timezone.utc).isoformat(),)
        )
    body = anon.get("/api/public/who-said-what").json()
    assert body["entity"]["name"] == "Nvidia"
    assert body["speakers"] == 2
    # One show here, so one quote: never two from the same show.
    assert len(body["quotes"]) == 1


def test_a_takedown_from_another_process_reaches_cached_payloads(anon, app_state):
    _seed(app_state)
    assert [e["slug"] for e in anon.get("/api/public/recent-summaries").json()["episodes"]] == ["summarised"]
    # The takedown CLI runs in its own process: this server learns of it only
    # when its hidden-set TTL lapses (simulated by expiring just that value),
    # and the still-fresh payload cache must not outlive it.
    app_state.repository.set_podcast_public_pages("11111111-1111-1111-1111-111111111111", False)
    get_public_visibility(app_state)._hidden_podcasts.clear()  # noqa: SLF001
    assert anon.get("/api/public/recent-summaries").json()["episodes"] == []


def test_sign_in_returns_to_next_once(anon, app_state, monkeypatch):
    auth = app_state.auth_service
    monkeypatch.setattr(auth, "get_google_auth_url", lambda redirect_uri: ("https://accounts.example/o", "st"))

    sources = []

    async def callback(code, redirect_uri, signup_source=None):
        sources.append(signup_source)
        return SimpleNamespace(email="reader@example.com"), "jwt-token", False

    async def no_region(user, ip):
        return None

    monkeypatch.setattr(auth, "handle_google_callback", callback)
    monkeypatch.setattr(auth, "maybe_infer_region", no_region)

    login = anon.get("/api/auth/google/login", params={"next": "/entities/person/x"}, follow_redirects=False)
    assert login.status_code == 302
    assert anon.cookies.get("oauth_next", "").strip('"') == "/entities/person/x"
    done = anon.get("/api/auth/google/callback", params={"code": "c", "state": "st"}, follow_redirects=False)
    assert done.status_code == 302
    assert done.headers["location"] == "/entities/person/x"
    assert anon.cookies.get("oauth_next") is None
    assert sources == ["entity"]  # spec #95: the page a new account came from

    # An abandoned flow's return path never steers a later plain sign-in.
    anon.cookies.set("oauth_next", "/inbox", domain="testserver.local")
    anon.get("/api/auth/google/login", follow_redirects=False)
    assert anon.cookies.get("oauth_next") is None
    assert (
        anon.get("/api/auth/google/callback", params={"code": "c", "state": "st"}, follow_redirects=False).headers[
            "location"
        ]
        == "/"
    )
    assert sources == ["entity", "direct"]


def test_sitemap_and_page_count_quotes_the_same_way(anon, app_state):
    # One rule decides whether a person or entity page is indexed (FM-6):
    # the sitemap's SQL facts must equal what the page counts.
    _seed_people(app_state)
    sql_facts = {
        str(row["entity_id"]): (int(row["said"]), int(row["about"]), int(row["episodes"]))
        for row in app_state.entity_repository.public_quote_queries().entity_index_facts()
    }
    for entity_type, slug in (("person", "scott-galloway"), ("person", "ed-elson"), ("company", "nvidia")):
        body = anon.get(f"/api/public/entities/{entity_type}/{slug}").json()
        counts, stats = body["quote_counts"], body["stats"]
        assert sql_facts[f"{entity_type}:{slug}"] == (counts["said"], counts["about"], stats["episodes"]), slug


def test_top_chart_region_follows_the_visitor_then_the_us(anon, app_state, monkeypatch):
    import sqlite3

    from .conftest import seed_top_chart

    seed_top_chart(app_state, "gb", [{"rank": 1, "name": "The Rest Is History", "rss_url": "https://example.com/t"}])
    with sqlite3.connect(str(app_state.repository.db_path)) as conn:
        conn.execute(
            "INSERT INTO top_podcasts_meta (region, source_path, source_mtime, row_count, seeded_at) "
            "VALUES ('us', 'test', 0, 0, '2026-10-15T00:00:00+00:00')"
        )
    assert set(app_state.repository.get_top_podcast_regions()) == {"gb", "us"}
    calls: list = []

    async def from_ip(ip):
        calls.append(ip)
        return answers[ip]

    monkeypatch.setattr(api_public, "lookup_country_from_ip", from_ip)
    monkeypatch.setattr(api_public, "_visitor_country_cache", api_public.TtlCache(60.0))

    answers = {"81.2.69.142": "gb", "203.0.113.9": "zz", "198.51.100.7": None}
    # The client IP is whatever the proxy-aware resolver says; stand it in.
    headers = lambda ip: {"X-Test-Ip": ip}  # noqa: E731
    monkeypatch.setattr(api_public, "resolve_client_ip", lambda request: request.headers["X-Test-Ip"])

    uk = anon.get("/api/public/top-podcasts", headers=headers("81.2.69.142"))
    assert uk.json()["region"] == "gb"
    # Chosen from the IP, so no shared cache may store it.
    assert uk.headers["Cache-Control"] == "private, max-age=300"
    anon.get("/api/public/top-podcasts", headers=headers("81.2.69.142"))
    assert calls == ["81.2.69.142"]  # one lookup per address

    # A country with no chart, or no answer, falls back to the US.
    assert anon.get("/api/public/top-podcasts", headers=headers("203.0.113.9")).json()["region"] == "us"
    assert anon.get("/api/public/top-podcasts", headers=headers("198.51.100.7")).json()["region"] == "us"

    # An explicit choice wins and skips the lookup.
    chosen = anon.get("/api/public/top-podcasts?region=gb", headers=headers("198.51.100.7"))
    assert chosen.json()["region"] == "gb"
    assert chosen.headers["Cache-Control"].startswith("public")
    assert len(calls) == 3


def test_episode_quotes_page_filter_and_find_a_linked_quote_anywhere(anon, app_state, monkeypatch):
    _seed_people(app_state)
    _seed_summary_quotes(app_state, BEST_QUOTES)
    monkeypatch.setattr(api_public, "_EPISODE_QUOTE_PAGE", 1)
    url = "/api/public/podcasts/public-show/episodes/summarised/quotes"

    first = anon.get(url, params={"q": 185}).json()
    assert [q["speaker"]["slug"] for q in first["quotes"]] == ["scott-galloway"]
    assert first["next_page"] == 2 and first["total"] == 2
    # The linked quote is found even though it is not on this page.
    assert first["linked"]["speaker"]["slug"] == "ed-elson"
    assert {s["slug"]: s["quotes"] for s in first["speakers"]} == {"scott-galloway": 1, "ed-elson": 1}

    second = anon.get(url, params={"page": 2}).json()
    assert [q["speaker"]["slug"] for q in second["quotes"]] == ["ed-elson"] and second["next_page"] is None

    elson = anon.get(url, params={"speaker": "ed-elson"}).json()
    assert [q["speaker"]["slug"] for q in elson["quotes"]] == ["ed-elson"] and elson["total"] == 1
    # The chips still list everyone quoted in the episode.
    assert len(elson["speakers"]) == 2


def test_auth_status_says_whether_the_public_site_is_on(app_config, app_state):
    app = create_app(app_config)
    app.state.app_state = app_state
    assert TestClient(app).get("/api/auth/status").json()["public_pages"] is True
    app_config.public_pages_enabled = False
    app = create_app(app_config)
    app.state.app_state = app_state
    assert TestClient(app).get("/api/auth/status").json()["public_pages"] is False


def _anchor_people(app_state, *, host: str, guest: str) -> None:
    """Make ``host`` the show's host and ``guest`` a guest of every episode."""
    with app_state.repository._get_connection() as conn:  # noqa: SLF001 - fixture write
        conn.execute("UPDATE podcasts SET host_entity_ids = ?", (json.dumps([host]),))
        conn.execute("UPDATE episodes SET guest_entity_ids = ?", (json.dumps([guest]),))


def test_episode_mentioned_marks_who_takes_part_guests_first(anon, app_state):
    _seed_people(app_state)
    _anchor_people(app_state, host="person:scott-galloway", guest="person:ed-elson")
    body = anon.get("/api/public/podcasts/public-show/episodes/summarised/quotes").json()
    people = [(m["name"], m["role"]) for m in body["mentioned"] if m["type"] == "person"]
    assert people[:2] == [("Ed Elson", "guest"), ("Scott Galloway", "host")]
    assert all(role is None for _name, role in people[2:])
    assert all(m["role"] is None for m in body["mentioned"] if m["type"] != "person")


def test_episode_mentioned_gives_no_role_to_a_show_host_who_is_only_talked_about(anon, app_state):
    _seed_people(app_state)
    _anchor_people(app_state, host="person:scott-galloway", guest="person:ed-elson")
    with app_state.repository._get_connection() as conn:  # noqa: SLF001 - fixture write
        conn.execute(
            "UPDATE entity_mentions SET role = 'mentioned' WHERE entity_id = 'person:scott-galloway' AND role = 'speaking'"
        )
    body = anon.get("/api/public/podcasts/public-show/episodes/summarised/quotes").json()
    roles = {m["name"]: m["role"] for m in body["mentioned"] if m["type"] == "person"}
    assert roles["Ed Elson"] == "guest"
    assert roles["Scott Galloway"] is None


# ---------------------------------------------------------------------------
# Spec #121 — the weekly Who said what editions
# ---------------------------------------------------------------------------

EPISODE_PATH = "/podcasts/public-show/episodes/summarised"


def _edition_source(*quotes: tuple[str, str, str], day: str = "2026-12-04", topic: str = "company:nvidia"):
    from thestill.core.editions import parse_edition

    body = "\n\n".join(
        f':::quote episode={episode} at={at} speaker="{speaker}"\n{text}\n:::'
        for episode, at, speaker, text in [(EPISODE_PATH, *q) if len(q) == 3 else q for q in quotes]
    )
    return parse_edition(
        f'---\nseries: ai\ndate: {day}\ntitle: "Who said what this week: AI"\n'
        f'standfirst: "Nvidia, again."\ntopic: {topic}\n---\n\n## The moat\n\nSee [the show](/podcasts/public-show).\n\n'
        f"{body}\n"
    )


def _seed_edition_corpus(app_state) -> None:
    _seed_people(app_state)
    _seed_summary_quotes(app_state, f'* "{GALLOWAY_LINE}" - Scott Galloway [02:00]\n')


def _publish(app_state, source):
    from thestill.services.abuse.actor import Actor

    result = app_state.edition_service.publish(source, actor=Actor.cli())
    clear_public_caches()
    api_public._edition_cache.clear()
    return result


def test_edition_check_passes_a_true_quote_and_names_each_failure(app_state):
    _seed_edition_corpus(app_state)
    source = _edition_source(
        ("2:10", "Scott Galloway", GALLOWAY_LINE),
        ("3:00", "Scott Galloway", ELSON_LINE),
        ("2:00", "Scott Galloway", "Nvidia will be worth nothing by next spring, mark my words on that."),
        ("/podcasts/public-show/episodes/no-summary", "1:00", "Scott Galloway", GALLOWAY_LINE),
        ("/podcasts/public-show/episodes/nope", "1:00", "Scott Galloway", GALLOWAY_LINE),
    )
    result = app_state.edition_service.check(source)
    assert [c.reason for c in result.quotes] == [
        None,
        "speaker_mismatch",
        "not_in_transcript",
        "episode_not_public",
        "episode_not_found",
    ]
    good = result.quotes[0]
    assert good.quote.speaker.entity_id == "person:scott-galloway"
    assert good.quote.start_ms // 1000 >= 120 and not good.far_from_hint
    assert not result.ok


@pytest.mark.parametrize(
    "words",
    [
        # One word added turns it around; the summary check's 85% would pass it.
        GALLOWAY_LINE.replace("I think Nvidia", "I think Nvidia has not"),
        # Words dropped from the middle.
        GALLOWAY_LINE.replace(" in enterprise computing", ""),
        # A bracket standing in for more than a few spoken words.
        "I think [Nvidia] the market is only starting to price it.",
    ],
)
def test_edition_quotes_must_be_word_for_word(app_state, words):
    _seed_edition_corpus(app_state)
    (check,) = app_state.edition_service.check(_edition_source(("2:00", "Scott Galloway", words))).quotes
    assert check.reason == "not_verbatim"


def test_a_bracket_may_stand_for_a_spoken_word(app_state):
    _seed_edition_corpus(app_state)
    words = GALLOWAY_LINE.replace("I think Nvidia has", "I think [the company] has")
    (check,) = app_state.edition_service.check(_edition_source(("2:00", "Scott Galloway", words))).quotes
    assert check.ok, check.reason


def test_publish_refuses_when_any_quote_fails(anon, app_state):
    _seed_edition_corpus(app_state)
    result = _publish(
        app_state,
        _edition_source(("2:00", "Scott Galloway", GALLOWAY_LINE), ("3:00", "Scott Galloway", ELSON_LINE)),
    )
    assert not result.ok
    assert app_state.edition_service.list_all() == []
    assert anon.get("/api/public/editions/ai/2026-12-04").status_code == 404


def test_published_edition_payload_and_links(anon, app_state):
    _seed_edition_corpus(app_state)
    assert _publish(app_state, _edition_source(("2:00", "Scott Galloway", GALLOWAY_LINE))).ok

    response = anon.get("/api/public/editions/ai/2026-12-04")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["title"], body["date"], body["path"]) == (
        "Who said what this week: AI",
        "2026-12-04",
        "/who-said-what/ai/2026-12-04",
    )
    assert body["topic"] == {"name": "Nvidia", "type": "company", "slug": "nvidia"}
    kinds = [b["kind"] for b in body["blocks"]]
    assert kinds == ["markdown", "quote"]
    quote = body["blocks"][1]["quote"]
    assert quote["text"] == GALLOWAY_LINE
    assert quote["speaker"] == {"name": "Scott Galloway", "slug": "scott-galloway"}
    assert quote["episode"]["slug"] == "summarised" and quote["podcast"]["slug"] == "public-show"
    assert quote["start_seconds"] >= 120
    assert quote["share_id"]
    _assert_clean(body)

    listing = anon.get("/api/public/editions").json()
    assert [e["path"] for e in listing["editions"]] == ["/who-said-what/ai/2026-12-04"]
    assert anon.get("/api/public/editions?series=ai").json()["title"] == "Who said what: AI"
    assert anon.get("/api/public/editions?series=tech").status_code == 404
    assert anon.get("/api/public/editions/ai/2026-12-11").status_code == 404
    assert anon.get("/api/public/editions/AI!/2026-12-04").status_code == 404

    # The topic page and the landing link to it.
    assert anon.get("/api/public/entities/company/nvidia").json()["edition"]["path"] == body["path"]
    assert anon.get("/api/public/who-said-what").json()["edition"]["path"] == body["path"]


def test_withdrawn_edition_is_gone(anon, app_state):
    from thestill.services.abuse.actor import Actor

    _seed_edition_corpus(app_state)
    _publish(app_state, _edition_source(("2:00", "Scott Galloway", GALLOWAY_LINE)))
    assert app_state.edition_service.withdraw("ai", "2026-12-04", actor=Actor.cli(), reason="test")
    api_public._edition_cache.clear()
    assert anon.get("/api/public/editions/ai/2026-12-04").status_code == 410
    assert anon.get("/api/public/editions/ai/2026-02-30").status_code == 404
    assert anon.get("/api/public/editions/ai/2026-99-99").status_code == 404
    assert anon.get("/api/public/editions").json()["editions"] == []
    assert anon.get("/api/public/entities/company/nvidia").json()["edition"] is None


def test_edition_drops_a_quote_the_transcript_now_gives_to_someone_else(anon, app_state):
    """A spec #110 speaker fix reaches a published edition: the words are no
    longer Galloway's, so the quote no longer stands as checked."""
    _seed_edition_corpus(app_state)
    _publish(app_state, _edition_source(("2:00", "Scott Galloway", GALLOWAY_LINE)))
    with app_state.repository._get_connection() as conn:  # noqa: SLF001 - fixture write
        conn.execute(
            "UPDATE entity_mentions SET entity_id = 'person:ed-elson', speaker = 'Ed Elson' "
            "WHERE segment_id = 2 AND role = 'speaking'"
        )
    clear_public_caches()
    api_public._edition_cache.clear()
    body = anon.get("/api/public/editions/ai/2026-12-04").json()
    assert [b["kind"] for b in body["blocks"]] == ["markdown"]


def test_edition_drops_a_quote_whose_speaker_was_hidden_since(anon, app_state):
    _seed_edition_corpus(app_state)
    _publish(app_state, _edition_source(("2:00", "Scott Galloway", GALLOWAY_LINE)))
    app_state.entity_repository.set_entity_public_hidden("person:scott-galloway", True)
    clear_public_caches()
    api_public._edition_cache.clear()
    body = anon.get("/api/public/editions/ai/2026-12-04").json()
    assert [b["kind"] for b in body["blocks"]] == ["markdown"]


def test_cli_publishes_an_edition_read_from_stdin(app_state, monkeypatch):
    """Prod runs the CLI in a container; the edition file is on the editor's
    laptop, so ``-`` takes it from stdin."""
    from click.testing import CliRunner

    from thestill import cli as cli_module

    _seed_edition_corpus(app_state)
    monkeypatch.setattr(cli_module, "_edition_service", lambda ctx: app_state.edition_service)
    monkeypatch.setenv("STORAGE_PATH", str(app_state.config.storage_path))
    monkeypatch.setenv("DATABASE_URL", "")
    text = (
        '---\nseries: ai\ndate: 2026-12-04\ntitle: "Who said what this week: AI"\nstandfirst: "Nvidia, again."\n---\n\n'
        f':::quote episode={EPISODE_PATH} at=2:00 speaker="Scott Galloway"\n{GALLOWAY_LINE}\n:::\n'
    )
    result = CliRunner().invoke(cli_module.main, ["edition", "publish", "-"], input=text)
    assert result.exit_code == 0, result.output
    assert app_state.edition_service.get("ai", "2026-12-04")["status"] == "published"
