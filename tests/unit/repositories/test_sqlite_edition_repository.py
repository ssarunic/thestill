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

"""Spec #121 — the editions repository. The Postgres contract suite runs
these same cases (``tests/integration/test_edition_repository_contract.py``)."""

import uuid

import pytest

from thestill.repositories.sqlite_edition_repository import SqliteEditionRepository
from thestill.repositories.sqlite_podcast_repository import SqlitePodcastRepository

BLOCKS = [{"kind": "markdown", "text": "Prose"}, {"kind": "quote", "text": "Words", "start_ms": 1000}]


@pytest.fixture
def repo(tmp_path) -> SqliteEditionRepository:
    db = tmp_path / "podcasts.db"
    SqlitePodcastRepository(db_path=str(db))  # creates the schema
    return SqliteEditionRepository(db_path=str(db))


def _edition(day: str, *, series: str = "ai", title: str = "Who said what", topic: str | None = None) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "series": series,
        "edition_date": day,
        "topic_entity_id": topic,
        "title": title,
        "standfirst": "The week.",
        "body_md": "Prose",
        "blocks": BLOCKS,
        "published_by": "cli",
    }


def test_upsert_then_get_round_trips_blocks(repo):
    repo.upsert(_edition("2026-12-04", topic="topic:ai"))
    row = repo.get("ai", "2026-12-04")
    assert row["edition_date"] == "2026-12-04"
    assert row["status"] == "published"
    assert row["topic_entity_id"] == "topic:ai"
    assert row["blocks"] == BLOCKS
    assert repo.get("ai", "2026-12-11") is None


def test_publishing_the_same_date_again_replaces_it(repo):
    repo.upsert(_edition("2026-12-04", title="First"))
    first_id = repo.get("ai", "2026-12-04")["id"]
    repo.withdraw("ai", "2026-12-04", "typo")
    repo.upsert(_edition("2026-12-04", title="Second"))
    row = repo.get("ai", "2026-12-04")
    assert (row["id"], row["title"], row["status"], row["withdrawn_reason"]) == (first_id, "Second", "published", None)
    assert len(repo.list_all()) == 1


def test_lists_published_newest_first_by_series(repo):
    repo.upsert(_edition("2026-12-04"))
    repo.upsert(_edition("2026-12-11"))
    repo.upsert(_edition("2026-12-11", series="tech"))
    assert [(r["series"], r["edition_date"]) for r in repo.list_published()] == [
        ("ai", "2026-12-11"),
        ("tech", "2026-12-11"),
        ("ai", "2026-12-04"),
    ]
    assert [r["edition_date"] for r in repo.list_published("ai", limit=1)] == ["2026-12-11"]
    assert "blocks" not in repo.list_published()[0]


def test_withdraw_hides_from_lists_and_topic_link(repo):
    repo.upsert(_edition("2026-12-04", topic="topic:ai"))
    repo.upsert(_edition("2026-12-11", topic="topic:ai"))
    assert repo.latest_for_topic("topic:ai")["edition_date"] == "2026-12-11"
    assert repo.withdraw("ai", "2026-12-11", "wrong speaker") is True
    assert repo.withdraw("ai", "2026-12-11", "again") is False
    assert repo.get("ai", "2026-12-11")["status"] == "withdrawn"
    assert [r["edition_date"] for r in repo.list_published()] == ["2026-12-04"]
    assert repo.latest_for_topic("topic:ai")["edition_date"] == "2026-12-04"
    assert repo.latest_for_topic("topic:other") is None
    assert [r["status"] for r in repo.list_all()] == ["withdrawn", "published"]
