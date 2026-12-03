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
"""Repository for reader reports (spec #86 ``reports``; spec #121 A3 writes
the first kind, ``public_quote``).

One class holds the SQL for both backends (FM-6); the SQLite and Postgres
subclasses supply the connection, the placeholder and how a timestamp is
bound. Written only through ``ReportService``.
"""

import json
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

OPEN = "open"
#: How an operator closes a report (spec #86's other statuses come later).
RESOLUTIONS = ("fixed", "rejected", "duplicate")

_COLUMNS = (
    "id, user_id, episode_id, target_kind, category, anchor_json, context_json, comment, fingerprint, "
    "status, fix_json, duplicate_of, created_at, resolved_at, resolved_by"
)


class ReportRepository(ABC):
    """``reports``."""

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

    @staticmethod
    def _row(row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        for key in ("user_id", "episode_id"):
            if out.get(key) is not None:
                out[key] = str(out[key])
        for key in ("anchor_json", "context_json", "fix_json"):
            raw = out.pop(key, None)
            out[key.removesuffix("_json")] = json.loads(raw) if isinstance(raw, str) else raw
        return out

    # -- writes -----------------------------------------------------------

    def insert(self, report: Dict[str, Any]) -> bool:
        """Store a new open report. False when the reader already has an
        open one with this fingerprint (``idx_reports_open_once``): two
        overlapping sends store one row, whichever commits first."""
        p = self.placeholder
        inserted = self._execute(
            f"INSERT INTO reports (id, user_id, episode_id, target_kind, category, anchor_json, context_json, "
            f"comment, fingerprint, status, created_at) VALUES ({', '.join([p] * 11)}) ON CONFLICT DO NOTHING",
            (
                report["id"],
                report.get("user_id"),
                report.get("episode_id"),
                report["target_kind"],
                report["category"],
                json.dumps(report["anchor"], ensure_ascii=False, sort_keys=True),
                json.dumps(report["context"], ensure_ascii=False, sort_keys=True),
                report.get("comment"),
                report.get("fingerprint"),
                OPEN,
                self._timestamp(report.get("created_at") or datetime.now(timezone.utc)),
            ),
        )
        return bool(inserted)

    def resolve(self, report_id: str, status: str, *, note: Optional[str], resolved_by: str) -> bool:
        """Close an open report. False when there is none, or it is closed."""
        if status not in RESOLUTIONS:
            raise ValueError(f"status is one of {', '.join(RESOLUTIONS)}")
        p = self.placeholder
        changed = self._execute(
            f"UPDATE reports SET status = {p}, fix_json = {p}, resolved_at = {p}, resolved_by = {p} "
            f"WHERE id = {p} AND status = {p}",
            (
                status,
                json.dumps({"note": note}, ensure_ascii=False) if note else None,
                self._timestamp(datetime.now(timezone.utc)),
                resolved_by,
                report_id,
                OPEN,
            ),
        )
        return changed > 0

    # -- reads ------------------------------------------------------------

    def get(self, report_id: str) -> Optional[Dict[str, Any]]:
        rows = self._fetch(f"SELECT {_COLUMNS} FROM reports WHERE id = {self.placeholder}", (report_id,))
        return self._row(rows[0]) if rows else None

    def find_open(self, user_id: str, fingerprint: str) -> Optional[Dict[str, Any]]:
        """The user's open report of the same quote and category, if any."""
        p = self.placeholder
        rows = self._fetch(
            f"SELECT {_COLUMNS} FROM reports WHERE user_id = {p} AND fingerprint = {p} AND status = {p} LIMIT 1",
            (user_id, fingerprint, OPEN),
        )
        return self._row(rows[0]) if rows else None

    def count_by_user_since(self, user_id: str, since: datetime) -> int:
        p = self.placeholder
        rows = self._fetch(
            f"SELECT COUNT(*) AS n FROM reports WHERE user_id = {p} AND created_at >= {p}",
            (user_id, self._timestamp(since)),
        )
        return int(rows[0]["n"]) if rows else 0

    def list(self, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Reports newest first, with how many open reports share each one's
        fingerprint (the same quote and category, from any reader)."""
        p = self.placeholder
        where, params = ("WHERE r.status = " + p, [status]) if status else ("", [])
        rows = self._fetch(
            f"SELECT {', '.join('r.' + c.strip() for c in _COLUMNS.split(','))}, "
            f"(SELECT COUNT(*) FROM reports o WHERE o.fingerprint = r.fingerprint AND o.status = '{OPEN}') "
            f"AS same_open FROM reports r {where} ORDER BY r.created_at DESC LIMIT {p}",
            (*params, int(limit)),
        )
        return [self._row(row) for row in rows]
