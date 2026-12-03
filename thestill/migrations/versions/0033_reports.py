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

"""Reports: "Report a mistake" on public quotes (spec #121 A3).

The ``reports`` table of spec #86 (§Reports), created with all its columns
so #86 extends it rather than migrating it. Spec #121 writes one
``target_kind``, ``public_quote``: a signed-in reader's flag on a quote,
with a category and an optional comment. ``anchor_json`` says which quote
(episode, start, text hash, where it was seen); ``context_json`` is what
the reader saw, built by the server. ``fingerprint`` groups reports of the
same quote and category across readers.

Same convergence contract as earlier migrations: the DDL also lives in
``postgres_schema.SCHEMA_SQL`` (idempotent).

Revision ID: 0033
Revises: 0032
"""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

_DDL = """
CREATE TABLE IF NOT EXISTS reports (
    id text PRIMARY KEY,
    user_id uuid NULL REFERENCES users(id) ON DELETE SET NULL,
    episode_id uuid NULL REFERENCES episodes(id) ON DELETE CASCADE,
    target_kind text NOT NULL,
    category text NOT NULL,
    anchor_json text NOT NULL,
    context_json text NOT NULL,
    proposed_json text NULL,
    comment text NULL,
    fingerprint text NULL,
    status text NOT NULL DEFAULT 'open',
    fix_json text NULL,
    case_id text NULL,
    duplicate_of text NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz NULL,
    resolved_by text NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status, created_at);
CREATE INDEX IF NOT EXISTS idx_reports_user ON reports(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_reports_fingerprint ON reports(fingerprint);
-- One open report per reader and fingerprint, so two overlapping sends store one.
CREATE UNIQUE INDEX IF NOT EXISTS idx_reports_open_once ON reports(user_id, fingerprint) WHERE status = 'open';
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS reports")
