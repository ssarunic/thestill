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

"""``QueueManager.prune_completed_feed_tasks`` — bounded task history.

Every feed refresh leaves a completed ``REFRESH_FEED`` row, so without a
prune the tasks table grows forever. The contract: only completed,
feed-scoped rows older than the cutoff go; episode history and failed / dead
rows (DLQ, auto-heal) stay, whatever their age.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from thestill.core.queue_manager import QueueManager
from thestill.models.podcast import Episode, Podcast
from thestill.repositories.sqlite_podcast_repository import SqlitePodcastRepository

PODCAST_ID = "00000000-0000-0000-0000-000000000001"
EPISODE_ID = "00000000-0000-0000-0000-0000000000e1"


@pytest.fixture
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "prune.db")
    SqlitePodcastRepository(db_path=path).save(
        Podcast(
            id=PODCAST_ID,
            rss_url="https://example.com/feed.xml",
            title="Prune Test",
            description="",
            episodes=[
                Episode(
                    id=EPISODE_ID,
                    external_id="ep-1",
                    title="Episode 1",
                    description="",
                    pub_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    audio_url="https://example.com/ep1.mp3",
                )
            ],
        )
    )
    QueueManager(db_path=path)  # creates the tasks table
    return path


def _insert(db: str, *, status: str, age_days: float, feed: bool) -> str:
    task_id = str(uuid.uuid4())
    done = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (id, episode_id, podcast_id, stage, status, created_at, updated_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                None if feed else EPISODE_ID,
                PODCAST_ID if feed else None,
                "refresh-feed" if feed else "summarize",
                status,
                done,
                done,
                done,
            ),
        )
    return task_id


def _ids(db: str) -> set:
    with sqlite3.connect(db) as conn:
        return {row[0] for row in conn.execute("SELECT id FROM tasks")}


def test_prunes_only_old_completed_feed_tasks(db: str) -> None:
    old_feed = _insert(db, status="completed", age_days=30, feed=True)
    recent_feed = _insert(db, status="completed", age_days=1, feed=True)
    old_feed_dead = _insert(db, status="dead", age_days=30, feed=True)
    old_episode = _insert(db, status="completed", age_days=30, feed=False)

    deleted = QueueManager(db_path=db).prune_completed_feed_tasks(days=7)

    assert deleted == 1
    assert _ids(db) == {recent_feed, old_feed_dead, old_episode}
    assert old_feed not in _ids(db)


def test_prunes_in_batches_until_done(db: str) -> None:
    for _ in range(7):
        _insert(db, status="completed", age_days=30, feed=True)

    assert QueueManager(db_path=db).prune_completed_feed_tasks(days=7, batch_size=3) == 7
    assert _ids(db) == set()
