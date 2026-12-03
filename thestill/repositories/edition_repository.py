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

"""Repository for the weekly *Who said what* editions (spec #121 A4).

One class holds the SQL for both backends (FM-6: one definition); the
SQLite and Postgres subclasses supply the connection, the placeholder and
how a timestamp and a date are bound. Written only through
``EditionService``, which checks every quote first.
"""

import json
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from ..core.editions import parse_edition_date

PUBLISHED = "published"
WITHDRAWN = "withdrawn"

_COLUMNS = (
    "id, series, edition_date, topic_entity_id, title, standfirst, body_md, blocks_json, "
    "status, published_by, published_at, withdrawn_reason, created_at, updated_at"
)
_LIST_COLUMNS = "id, series, edition_date, topic_entity_id, title, standfirst, status, published_at, updated_at"


class EditionRepository(ABC):
    """``editions``."""

    #: The parameter placeholder: ``?`` or ``%s``.
    placeholder: str

    @abstractmethod
    def _fetch(self, sql: str, params: Sequence[Any]) -> List[Dict[str, Any]]:
        """Run a read and return its rows as dicts."""

    @abstractmethod
    def _execute(self, sql: str, params: Sequence[Any]) -> int:
        """Run one write and return the number of rows it changed."""

    @abstractmethod
    def _timestamp(self, moment: datetime) -> Any:
        """``moment`` as this backend stores a timestamp."""

    @abstractmethod
    def _date(self, day: date) -> Any:
        """``day`` as this backend stores a date."""

    # -- helpers ----------------------------------------------------------

    def _p(self, count: int) -> str:
        return ", ".join([self.placeholder] * count)

    @staticmethod
    def _row(row: Dict[str, Any]) -> Dict[str, Any]:
        """A row with ``edition_date`` as ``YYYY-MM-DD`` and blocks parsed."""
        out = dict(row)
        day = out.get("edition_date")
        if isinstance(day, (date, datetime)):
            out["edition_date"] = (day.date() if isinstance(day, datetime) else day).isoformat()
        elif day is not None:
            out["edition_date"] = str(day)[:10]
        if "blocks_json" in out:
            raw = out.pop("blocks_json")
            out["blocks"] = json.loads(raw) if isinstance(raw, str) else (raw or [])
        return out

    # -- writes -----------------------------------------------------------

    def upsert(self, edition: Dict[str, Any]) -> None:
        """Publish ``edition``, replacing the series' edition of that date."""
        now = self._timestamp(datetime.now(timezone.utc))
        p = self.placeholder
        self._execute(
            f"INSERT INTO editions (id, series, edition_date, topic_entity_id, title, standfirst, body_md, "
            f"blocks_json, status, published_by, published_at, withdrawn_reason, created_at, updated_at) "
            f"VALUES ({self._p(9)}, {p}, {p}, NULL, {p}, {p}) "
            f"ON CONFLICT (series, edition_date) DO UPDATE SET "
            f"topic_entity_id = excluded.topic_entity_id, title = excluded.title, "
            f"standfirst = excluded.standfirst, body_md = excluded.body_md, blocks_json = excluded.blocks_json, "
            f"status = excluded.status, published_by = excluded.published_by, "
            f"published_at = excluded.published_at, withdrawn_reason = NULL, updated_at = excluded.updated_at",
            (
                edition["id"],
                edition["series"],
                self._date(date.fromisoformat(edition["edition_date"])),
                edition.get("topic_entity_id"),
                edition["title"],
                edition["standfirst"],
                edition["body_md"],
                json.dumps(edition["blocks"], ensure_ascii=False),
                PUBLISHED,
                edition.get("published_by"),
                now,
                now,
                now,
            ),
        )

    def withdraw(self, series: str, edition_date: str, reason: str) -> bool:
        day = parse_edition_date(edition_date)
        if day is None:
            return False
        p = self.placeholder
        changed = self._execute(
            f"UPDATE editions SET status = {p}, withdrawn_reason = {p}, updated_at = {p} "
            f"WHERE series = {p} AND edition_date = {p} AND status = {p}",
            (
                WITHDRAWN,
                reason,
                self._timestamp(datetime.now(timezone.utc)),
                series,
                self._date(day),
                PUBLISHED,
            ),
        )
        return changed > 0

    # -- reads ------------------------------------------------------------

    def get(self, series: str, edition_date: str) -> Optional[Dict[str, Any]]:
        """The edition of that series and date, whatever its status; None
        for a date that is not a real one."""
        day = parse_edition_date(edition_date)
        if day is None:
            return None
        p = self.placeholder
        rows = self._fetch(
            f"SELECT {_COLUMNS} FROM editions WHERE series = {p} AND edition_date = {p}",
            (series, self._date(day)),
        )
        return self._row(rows[0]) if rows else None

    def list_published(self, series: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Published editions, newest first, without their blocks."""
        p = self.placeholder
        where, params = f"status = {p}", [PUBLISHED]
        if series is not None:
            where += f" AND series = {p}"
            params.append(series)
        rows = self._fetch(
            f"SELECT {_LIST_COLUMNS} FROM editions WHERE {where} ORDER BY edition_date DESC, series LIMIT {p}",
            (*params, int(limit)),
        )
        return [self._row(row) for row in rows]

    def list_all(self) -> List[Dict[str, Any]]:
        """Every edition, any status, newest first (the CLI's list)."""
        rows = self._fetch(
            f"SELECT {_LIST_COLUMNS}, withdrawn_reason FROM editions ORDER BY edition_date DESC, series", ()
        )
        return [self._row(row) for row in rows]

    def latest_for_topic(self, topic_entity_id: str) -> Optional[Dict[str, Any]]:
        p = self.placeholder
        rows = self._fetch(
            f"SELECT {_LIST_COLUMNS} FROM editions WHERE topic_entity_id = {p} AND status = {p} "
            f"ORDER BY edition_date DESC, series LIMIT 1",
            (topic_entity_id, PUBLISHED),
        )
        return self._row(rows[0]) if rows else None
