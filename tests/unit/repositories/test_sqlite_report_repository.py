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

"""Spec #121 A3 — the reports repository. The Postgres contract suite runs
these same cases (``tests/integration/test_report_repository_contract.py``)."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from thestill.repositories.sqlite_podcast_repository import SqlitePodcastRepository
from thestill.repositories.sqlite_report_repository import SqliteReportRepository

USER = "33333333-3333-3333-3333-333333333333"
OTHER = "44444444-4444-4444-4444-444444444444"
PODCAST = "11111111-1111-1111-1111-111111111111"
EPISODE = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def repo(tmp_path) -> SqliteReportRepository:
    db = str(tmp_path / "podcasts.db")
    SqlitePodcastRepository(db_path=db)  # creates the schema
    from thestill.utils.sqlite_ext import connect

    with connect(db) as conn:
        for user, email in ((USER, "a@example.com"), (OTHER, "b@example.com")):
            conn.execute("INSERT INTO users (id, email) VALUES (?, ?)", (user, email))
        conn.execute(
            "INSERT INTO podcasts (id, rss_url, title, slug) VALUES (?, 'https://example.com/rss', 'Show', 'show')",
            (PODCAST,),
        )
        conn.execute(
            "INSERT INTO episodes (id, podcast_id, external_id, title, slug, audio_url)"
            " VALUES (?, ?, 'ext-1', 'Episode', 'episode', 'https://example.com/a.mp3')",
            (EPISODE, PODCAST),
        )
    return SqliteReportRepository(db_path=db)


def report(*, user: str = USER, fingerprint: str = "fp-1", category: str = "wrong_speaker", at: datetime | None = None):
    return {
        "id": str(uuid.uuid4()),
        "user_id": user,
        "episode_id": EPISODE,
        "target_kind": "public_quote",
        "category": category,
        "anchor": {"episode_id": EPISODE, "start_ms": 120000, "text_sha256": "abc", "surface": "episode"},
        "context": {"text": "Words.", "speaker_name": "Jane Doe", "episode_path": "/podcasts/show/episodes/episode"},
        "comment": "It was the host.",
        "fingerprint": fingerprint,
        "created_at": at,
    }


def test_insert_get_round_trip(repo):
    row = report()
    repo.insert(row)
    got = repo.get(row["id"])
    assert (got["user_id"], got["episode_id"], got["status"]) == (USER, EPISODE, "open")
    assert got["anchor"]["start_ms"] == 120000
    assert got["context"]["speaker_name"] == "Jane Doe"
    assert got["comment"] == "It was the host."
    assert got["fix"] is None
    assert repo.get(str(uuid.uuid4())) is None


def test_find_open_is_per_user_and_fingerprint(repo):
    row = report()
    repo.insert(row)
    assert repo.find_open(USER, "fp-1")["id"] == row["id"]
    assert repo.find_open(OTHER, "fp-1") is None
    assert repo.find_open(USER, "fp-2") is None
    repo.resolve(row["id"], "fixed", note="renamed", resolved_by="cli")
    assert repo.find_open(USER, "fp-1") is None


def test_one_open_report_per_reader_and_fingerprint(repo):
    """Two overlapping sends store one row (Codex on #578); once resolved,
    the same reader may report the same thing again."""
    first, second = report(), report()
    assert repo.insert(first) is True
    assert repo.insert(second) is False
    assert repo.get(second["id"]) is None
    assert repo.insert(report(user=OTHER)) is True
    repo.resolve(first["id"], "fixed", note=None, resolved_by="cli")
    assert repo.insert(second) is True


def test_count_by_user_since(repo):
    now = datetime.now(timezone.utc)
    repo.insert(report(at=now - timedelta(hours=30)))
    repo.insert(report(at=now - timedelta(hours=2), fingerprint="fp-2"))
    repo.insert(report(user=OTHER, at=now))
    assert repo.count_by_user_since(USER, now - timedelta(hours=24)) == 1
    assert repo.count_by_user_since(OTHER, now - timedelta(hours=24)) == 1


def test_resolve_once_and_list_with_same_open_counts(repo):
    first, second, third = report(), report(user=OTHER), report(fingerprint="fp-2", category="other")
    for row in (first, second, third):
        repo.insert(row)
    listed = {r["id"]: r for r in repo.list("open")}
    assert listed[first["id"]]["same_open"] == 2 and listed[third["id"]]["same_open"] == 1
    assert repo.resolve(first["id"], "fixed", note="Speaker renamed", resolved_by="cli") is True
    assert repo.resolve(first["id"], "rejected", note=None, resolved_by="cli") is False
    closed = repo.get(first["id"])
    assert (closed["status"], closed["fix"], closed["resolved_by"]) == ("fixed", {"note": "Speaker renamed"}, "cli")
    assert {r["id"] for r in repo.list("open")} == {second["id"], third["id"]}
    assert len(repo.list()) == 3
    with pytest.raises(ValueError):
        repo.resolve(second["id"], "accepted", note=None, resolved_by="cli")
