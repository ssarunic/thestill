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

"""Postgres contract suite for the spec #121 editions repository: the same
cases as ``tests/unit/repositories/test_sqlite_edition_repository.py``, so
the two backends cannot drift (FM-6). Skips when ``TEST_DATABASE_URL`` is
unset or unreachable."""

from __future__ import annotations

import pytest

from tests.integration.test_analytics_repository_contract import PG_DSN, pg_only
from tests.unit.repositories import test_sqlite_edition_repository as cases

pytestmark = pg_only


@pytest.fixture
def repo():
    import psycopg

    from thestill.repositories.postgres_edition_repository import PostgresEditionRepository
    from thestill.repositories.postgres_schema import ensure_schema

    ensure_schema(PG_DSN)
    with psycopg.connect(PG_DSN) as conn:
        conn.execute("TRUNCATE editions")
    return PostgresEditionRepository(PG_DSN)


test_upsert_then_get_round_trips_blocks = cases.test_upsert_then_get_round_trips_blocks
test_publishing_the_same_date_again_replaces_it = cases.test_publishing_the_same_date_again_replaces_it
test_lists_published_newest_first_by_series = cases.test_lists_published_newest_first_by_series
test_withdraw_hides_from_lists_and_topic_link = cases.test_withdraw_hides_from_lists_and_topic_link
