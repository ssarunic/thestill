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

"""SQLite implementation of ``ReportRepository`` (spec #121 A3)."""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Sequence

from ..utils.sqlite_ext import connect
from .report_repository import ReportRepository


class SqliteReportRepository(ReportRepository):
    placeholder = "?"

    def __init__(self, db_path: str):
        self.db_path = Path(db_path)

    def _fetch(self, sql: str, params: Sequence[Any]) -> List[Dict[str, Any]]:
        with connect(self.db_path) as conn:
            return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]

    def _execute(self, sql: str, params: Sequence[Any]) -> int:
        with connect(self.db_path) as conn:
            return conn.execute(sql, tuple(params)).rowcount

    def _timestamp(self, moment: datetime) -> Any:
        return moment.isoformat()
