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

"""Postgres contract suite for the spec #121 A3 reports repository: the
same cases as ``tests/unit/repositories/test_sqlite_report_repository.py``
(FM-6). Skips when ``TEST_DATABASE_URL`` is unset or unreachable."""

from __future__ import annotations

import pytest

from tests.integration.test_analytics_repository_contract import PG_DSN, pg_only
from tests.unit.repositories import test_sqlite_report_repository as cases

pytestmark = pg_only


@pytest.fixture
def repo():
    import psycopg

    from thestill.repositories.postgres_report_repository import PostgresReportRepository
    from thestill.repositories.postgres_schema import ensure_schema

    ensure_schema(PG_DSN)
    with psycopg.connect(PG_DSN) as conn:
        conn.execute("TRUNCATE users, podcasts, episodes, reports CASCADE")
        for user, email in ((cases.USER, "a@example.com"), (cases.OTHER, "b@example.com")):
            conn.execute("INSERT INTO users (id, email) VALUES (%s, %s)", (user, email))
        conn.execute(
            "INSERT INTO podcasts (id, rss_url, title, slug) VALUES (%s, 'https://example.com/rss', 'Show', 'show')",
            (cases.PODCAST,),
        )
        conn.execute(
            "INSERT INTO episodes (id, podcast_id, external_id, title, slug, audio_url)"
            " VALUES (%s, %s, 'ext-1', 'Episode', 'episode', 'https://example.com/a.mp3')",
            (cases.EPISODE, cases.PODCAST),
        )
    return PostgresReportRepository(PG_DSN)


test_insert_get_round_trip = cases.test_insert_get_round_trip
test_find_open_is_per_user_and_fingerprint = cases.test_find_open_is_per_user_and_fingerprint
test_count_by_user_since = cases.test_count_by_user_since
test_one_open_report_per_reader_and_fingerprint = cases.test_one_open_report_per_reader_and_fingerprint
test_resolve_once_and_list_with_same_open_counts = cases.test_resolve_once_and_list_with_same_open_counts


def test_deleting_the_user_keeps_the_report_without_them(repo):
    import psycopg

    row = cases.report()
    repo.insert(row)
    with psycopg.connect(PG_DSN) as conn:
        conn.execute("DELETE FROM users WHERE id = %s", (cases.USER,))
    assert repo.get(row["id"])["user_id"] is None
