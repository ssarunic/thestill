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

"""Performance indices, round 2 (2026-12-03 review).

EXPLAIN-verified on Postgres 16 seeded to production size (140 podcasts,
14k episodes, 378k chunks, 378k mentions, 30k entities, 400k tasks):

- ``idx_entities_aliases_trgm``: the ⌘K typeahead filters
  ``canonical_name ILIKE … OR aliases::text ILIKE …``. The alias leg had no
  index, so the OR fell back to a seq scan of ``entities`` on every
  keystroke (20 ms → 0.05 ms, BitmapOr over both trigram indices).
- ``idx_mentions_resolved_entity``: the entity page's mention count and
  per-podcast breakdown filter ``entity_id = … AND resolution_status =
  'resolved'``; the partial index makes them index-only scans (count
  46 ms → 3 ms on a high-mention entity) and serves the rewritten recent-
  mentions query's candidate-episode probe.
- ``idx_tasks_completed_at``: the queue view (polled every 5–15 s on the
  Episodes and Podcast pages) reads the newest completed tasks; with no
  matching index it sorted every completed row (47 ms → 0.05 ms at 400k).

Drops (spec #70 M1) — exact duplicates or strict prefixes of a UNIQUE
constraint index, paying write cost on every insert for no plan benefit:
``idx_episodes_external_id`` and ``idx_episodes_podcast_id`` (both served by
``UNIQUE(podcast_id, external_id)``), ``idx_chunks_episode`` (prefix of
``UNIQUE(episode_id, segment_id, embedding_model)``, maintained on every
chunk insert), ``idx_users_email`` / ``idx_users_google_id`` (``UNIQUE``
columns) and ``idx_followers_user`` (prefix of ``UNIQUE(user_id,
podcast_id)``).

Same convergence contract as 0007: ``postgres_schema.SCHEMA_SQL`` carries
the creates and no longer the dropped indices, so ensure_schema-bootstrapped
databases converge; this migration carries Alembic-managed production.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

_DDL = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX IF NOT EXISTS idx_entities_aliases_trgm
    ON entities USING gin ((aliases::text) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mentions_resolved_entity
    ON entity_mentions(entity_id, episode_id) WHERE resolution_status = 'resolved';
CREATE INDEX IF NOT EXISTS idx_tasks_completed_at
    ON tasks(completed_at DESC) WHERE status = 'completed';

DROP INDEX IF EXISTS idx_episodes_external_id;
DROP INDEX IF EXISTS idx_episodes_podcast_id;
DROP INDEX IF EXISTS idx_chunks_episode;
DROP INDEX IF EXISTS idx_users_email;
DROP INDEX IF EXISTS idx_users_google_id;
DROP INDEX IF EXISTS idx_followers_user;
"""

_DOWN_DDL = """
CREATE INDEX IF NOT EXISTS idx_followers_user ON podcast_followers(user_id);
CREATE INDEX IF NOT EXISTS idx_users_google_id ON users(google_id) WHERE google_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
CREATE INDEX IF NOT EXISTS idx_chunks_episode ON chunks(episode_id);
CREATE INDEX IF NOT EXISTS idx_episodes_podcast_id ON episodes(podcast_id);
CREATE INDEX IF NOT EXISTS idx_episodes_external_id ON episodes(podcast_id, external_id);

DROP INDEX IF EXISTS idx_tasks_completed_at;
DROP INDEX IF EXISTS idx_mentions_resolved_entity;
DROP INDEX IF EXISTS idx_entities_aliases_trgm;
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    op.execute(_DOWN_DDL)
