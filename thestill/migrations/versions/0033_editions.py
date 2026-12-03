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

"""Editions: the weekly *Who said what* pages of spec #121.

One row per series and date. ``body_md`` is the file as the editor wrote
it; ``blocks_json`` is what was checked and is rendered: Markdown blocks and
quotes, each quote with the episode, speaker entity and start time the
transcript check found. ``status`` is ``published`` or ``withdrawn``.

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
CREATE TABLE IF NOT EXISTS editions (
    id text PRIMARY KEY,
    series text NOT NULL,
    edition_date date NOT NULL,
    topic_entity_id text NULL,
    title text NOT NULL,
    standfirst text NOT NULL,
    body_md text NOT NULL,
    blocks_json text NOT NULL,
    status text NOT NULL DEFAULT 'published',
    published_by text NULL,
    published_at timestamptz NULL,
    withdrawn_reason text NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (series, edition_date)
);
CREATE INDEX IF NOT EXISTS idx_editions_topic ON editions(topic_entity_id);
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS editions")
