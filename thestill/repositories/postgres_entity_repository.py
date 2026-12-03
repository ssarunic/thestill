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

"""PostgreSQL implementation of the entity repository (spec #44 Phase 2).

Faithful method-by-method port of ``SqliteEntityRepository`` behind the
shared ``EntityRepository`` ABC, applying the spec #44 dialect checklist:

- ``?`` placeholders → ``%s``; ``IN (?,?,...)`` expansion → ``= ANY(%s)``.
- ``entities.id`` stays ``text`` (slug ids like ``"person:elon-musk"``);
  ``episode_id`` / ``podcast_id`` are native ``uuid`` — pass str params,
  wrap reads with ``as_str``.
- Text-ISO timestamps → ``timestamptz``: pass tz-aware ``datetime``
  objects, read tz-aware datetimes back — no ``isoformat()`` /
  ``fromisoformat()`` anywhere.
- JSON-in-TEXT → ``jsonb``: writes wrapped in ``psycopg.types.json.Jsonb``,
  reads come back as ``list`` / ``dict`` directly (no ``json.loads``).
  ``json_each`` scans → ``jsonb_array_elements_text`` / ``@>`` containment.
- ``cursor.lastrowid`` → ``INSERT ... RETURNING id``.
- ``INSERT OR IGNORE`` → ``ON CONFLICT ... DO NOTHING``.
- SQLite's ASCII-case-insensitive ``LIKE`` on user-facing searches → ``ILIKE``.

The one deliberate contract quirk kept for fidelity:
``fetch_resolution_review_rows`` returns ``wikidata_instance_of`` as a JSON
*string* (its consumer, ``core.entity_review``, calls ``json.loads`` on it).
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from psycopg.types.json import Jsonb
from structlog import get_logger

from ..models.enrichment import EnrichmentStatus, EntityAffiliation, EntityEnrichment, EntityFact
from ..models.entities import EntityMention, EntityRecord, EntityType, MentionRole, ResolutionMethod, ResolutionStatus
from ..utils.postgres_ext import as_str, connect
from .entity_repository import (
    ANCHOR_SCAN_OVERLAPS_SQL,
    RECENT_MENTIONS_BY_EPISODE_SQL,
    ROLE_BY_SCORE,
    AliasEvidence,
    AnchorScanOverlap,
    EntityEpisode,
    EntityHit,
    EntityRepository,
    MentionContext,
)
from .public_quotes import PublicQuoteQueries

logger = get_logger(__name__)

# Keeper-tiebreak ranking for ``find_duplicate_qid_pairs`` — same rule as
# the SQLite implementation, derived from ``EntityType`` declaration order.
_TYPE_PRIORITY = {t.value: i for i, t in enumerate(EntityType)}

_MENTION_CONTEXT_SELECT = """
    SELECT m.*, e.title AS episode_title, e.pub_date AS episode_pub_date,
           e.slug AS episode_slug, e.audio_url AS episode_audio_url,
           e.image_url AS episode_image_url, e.duration AS episode_duration,
           p.id AS podcast_id, p.title AS podcast_title, p.slug AS podcast_slug,
           ent.type AS entity_type, ent.canonical_name AS entity_canonical_name
    FROM entity_mentions m
    JOIN episodes e ON m.episode_id = e.id
    JOIN podcasts p ON e.podcast_id = p.id
    LEFT JOIN entities ent ON m.entity_id = ent.id
    WHERE m.resolution_status = 'resolved'
"""


# Entity rows nothing refers to (see ``EntityRepository.find_orphan_entity_ids``).
# Shared by the listing and the guarded delete, so both apply one definition.
_ORPHAN_ENTITIES_SQL = """
            WITH anchored AS (
                SELECT jsonb_array_elements_text(host_entity_ids) AS id FROM podcasts
                UNION SELECT jsonb_array_elements_text(recurring_entity_ids) FROM podcasts
                UNION SELECT jsonb_array_elements_text(guest_entity_ids) FROM episodes
                    WHERE guest_entity_ids <> '[]'::jsonb
                UNION SELECT jsonb_array_elements_text(candidate_entity_ids) FROM entity_mentions
                    WHERE candidate_entity_ids IS NOT NULL AND jsonb_typeof(candidate_entity_ids) = 'array'
            )
            SELECT e.id FROM entities e
            WHERE e.wikidata_qid IS NULL
              AND e.aliases = '[]'::jsonb
              AND NOT e.public_hidden
              AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = e.id)
              AND NOT EXISTS (SELECT 1 FROM mention_overrides o WHERE o.entity_id = e.id)
              AND NOT EXISTS (SELECT 1 FROM entity_enrichment x WHERE x.entity_id = e.id)
              AND e.id NOT IN (SELECT id FROM anchored WHERE id IS NOT NULL)
"""


# jsonb lists of entity ids that merges and splits keep consistent:
# (count key, table, column).
_ENTITY_ID_LISTS = (
    ("hosts", "podcasts", "host_entity_ids"),
    ("recurring", "podcasts", "recurring_entity_ids"),
    ("guests", "episodes", "guest_entity_ids"),
    ("candidates", "entity_mentions", "candidate_entity_ids"),
)


def _jsonb_list_replace(column: str) -> str:
    """``column`` with ``%(src)s`` replaced by ``%(dst)s``, first-seen order
    kept and duplicates dropped (the keeper may already be listed)."""
    return f"""(
        SELECT COALESCE(jsonb_agg(item ORDER BY first_pos), '[]'::jsonb)
        FROM (
            SELECT CASE WHEN value = %(src)s THEN %(dst)s ELSE value END AS item, min(pos) AS first_pos
            FROM jsonb_array_elements_text({column}) WITH ORDINALITY AS t(value, pos)
            GROUP BY 1
        ) items
    )"""


# Rows locked per prune transaction: short enough not to stall resolvers.
_ORPHAN_DELETE_BATCH = 1000


class PostgresEntityRepository(EntityRepository):
    """PostgreSQL-backed entity repository. Thread-safe via
    connection-per-operation; the schema is owned by
    ``postgres_schema.ensure_schema`` — this class writes no DDL.
    """

    def __init__(self, dsn: str, *, ensure_schema: bool = False):
        """
        Args:
            dsn: psycopg connection string.
            ensure_schema: bootstrap the full typed schema before use.
                The factory does this once per process; tests may opt in
                per-fixture.
        """
        self.dsn = dsn
        if ensure_schema:
            from .postgres_schema import ensure_schema as _ensure

            _ensure(dsn)
        logger.debug("PostgresEntityRepository initialized")

    # ------------------------------------------------------------------
    # Entities
    # ------------------------------------------------------------------

    def upsert_entity(self, entity: EntityRecord) -> str:
        """Create or update an ``entities`` row, returning its id.

        Single atomic ``INSERT ... ON CONFLICT (id) DO UPDATE`` — same
        race-closing contract as the SQLite version. Aliases are merged
        with the stored jsonb array (distinct union, sorted) so repeated
        calls with partial alias sets accumulate rather than overwrite.
        """
        now_dt = datetime.now(timezone.utc)
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                """
                INSERT INTO entities (
                    id, type, canonical_name, wikidata_qid,
                    aliases, description, wikidata_instance_of,
                    created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    type           = EXCLUDED.type,
                    canonical_name = EXCLUDED.canonical_name,
                    wikidata_qid   = COALESCE(EXCLUDED.wikidata_qid, entities.wikidata_qid),
                    aliases        = (
                        SELECT COALESCE(jsonb_agg(value ORDER BY value), '[]'::jsonb)
                        FROM (
                            SELECT jsonb_array_elements_text(entities.aliases) AS value
                            UNION
                            SELECT jsonb_array_elements_text(EXCLUDED.aliases) AS value
                        ) merged
                    ),
                    description    = COALESCE(EXCLUDED.description, entities.description),
                    wikidata_instance_of = CASE
                        WHEN jsonb_array_length(EXCLUDED.wikidata_instance_of) > 0
                        THEN EXCLUDED.wikidata_instance_of
                        ELSE entities.wikidata_instance_of
                    END,
                    updated_at     = EXCLUDED.updated_at
                """,
                (
                    entity.id,
                    entity.type.value,
                    entity.canonical_name,
                    entity.wikidata_qid,
                    Jsonb(entity.aliases),
                    entity.description,
                    Jsonb(entity.wikidata_instance_of),
                    entity.created_at,
                    now_dt,
                ),
            )
            if cursor.rowcount == 1:
                logger.info(
                    "entity_upserted",
                    entity_id=entity.id,
                    qid=entity.wikidata_qid,
                )
        return entity.id

    def get_entity(self, entity_id: str) -> Optional[EntityRecord]:
        """Look up by canonical ``"{type}:{slug}"`` id."""
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE id = %s",
                (entity_id,),
            ).fetchone()
        return _row_to_entity(row) if row else None

    def move_mentions(self, mention_ids: Sequence[int], *, from_entity_ids: Sequence[str], to_entity_id: str) -> int:
        if not mention_ids or not from_entity_ids:
            return 0
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                "UPDATE entity_mentions SET entity_id = %s WHERE id = ANY(%s) AND entity_id = ANY(%s)",
                (to_entity_id, list(mention_ids), list(from_entity_ids)),
            )
            return cursor.rowcount

    def repoint_entity_references(self, *, from_entity_id: str, to_entity_id: str) -> Dict[str, int]:
        params = {"src": from_entity_id, "dst": to_entity_id}
        counts: Dict[str, int] = {}
        with connect(self.dsn) as conn:
            counts["mentions"] = conn.execute(
                "UPDATE entity_mentions SET entity_id = %(dst)s WHERE entity_id = %(src)s", params
            ).rowcount
            counts["overrides"] = conn.execute(
                "UPDATE mention_overrides SET entity_id = %(dst)s WHERE entity_id = %(src)s", params
            ).rowcount
            for kind, table, column in _ENTITY_ID_LISTS:
                counts[kind] = conn.execute(
                    f"UPDATE {table} SET {column} = {_jsonb_list_replace(column)}"
                    f" WHERE jsonb_typeof({column}) = 'array' AND {column} @> jsonb_build_array(%(src)s::text)",
                    params,
                ).rowcount
        return counts

    def is_entity_referenced(self, entity_id: str) -> bool:
        lists = " OR ".join(
            f"EXISTS (SELECT 1 FROM {table} WHERE jsonb_typeof({column}) = 'array'"
            f" AND {column} @> jsonb_build_array(%(id)s::text))"
            for _kind, table, column in _ENTITY_ID_LISTS
        )
        sql = f"""
            SELECT EXISTS (SELECT 1 FROM entity_mentions WHERE entity_id = %(id)s)
                OR EXISTS (SELECT 1 FROM mention_overrides WHERE entity_id = %(id)s)
                OR {lists} AS referenced
        """
        with connect(self.dsn) as conn:
            return bool(conn.execute(sql, {"id": entity_id}).fetchone()["referenced"])

    def set_entity_wikidata(
        self, entity_id: str, *, qid: Optional[str], description: Optional[str], instance_of: Sequence[str]
    ) -> bool:
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                "UPDATE entities SET wikidata_qid = %s, description = %s, wikidata_instance_of = %s,"
                " updated_at = %s WHERE id = %s",
                (qid, description, Jsonb(list(instance_of)), datetime.now(timezone.utc), entity_id),
            )
            return cursor.rowcount > 0

    def entity_ids_with_mentions(self, entity_ids: Sequence[str]) -> Set[str]:
        if not entity_ids:
            return set()
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT DISTINCT entity_id FROM entity_mentions WHERE entity_id = ANY(%s)",
                (list(entity_ids),),
            ).fetchall()
        return {row["entity_id"] for row in rows}

    def find_orphan_entity_ids(self) -> List[str]:
        with connect(self.dsn) as conn:
            rows = conn.execute(f"{_ORPHAN_ENTITIES_SQL} ORDER BY e.id").fetchall()
        return [row["id"] for row in rows]

    def delete_orphan_entities(self, entity_ids: Sequence[str]) -> int:
        """Two statements in one transaction, in batches.

        ``FOR UPDATE`` conflicts with the ``KEY SHARE`` lock a mention,
        override or enrichment write takes on the entity row for its
        foreign-key check: it waits for an in-flight writer to commit and
        holds new ones off until this commits (they then fail the FK check
        and retry, which recreates the row). The ``DELETE`` runs on a fresh
        READ COMMITTED snapshot, so it sees what those writers committed.
        One ``DELETE`` alone is not enough: its snapshot predates a writer
        it waits on, and the cascade would remove that writer's mention.
        The jsonb anchor and candidate lists take no row lock; a concurrent
        write there can leave a dangling id, never a lost mention.
        """
        ids = sorted(set(entity_ids))
        deleted = 0
        for start in range(0, len(ids), _ORPHAN_DELETE_BATCH):
            chunk = ids[start : start + _ORPHAN_DELETE_BATCH]
            with connect(self.dsn) as conn:
                conn.execute("SELECT id FROM entities WHERE id = ANY(%s) ORDER BY id FOR UPDATE", (chunk,))
                cursor = conn.execute(
                    f"DELETE FROM entities WHERE id = ANY(%s) AND id IN ({_ORPHAN_ENTITIES_SQL})",
                    (chunk,),
                )
                deleted += cursor.rowcount
        return deleted

    def get_entities_by_ids(self, entity_ids: List[str]) -> List[EntityRecord]:
        if not entity_ids:
            return []
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT * FROM entities WHERE id = ANY(%s)",
                (list(entity_ids),),
            ).fetchall()
        return [_row_to_entity(row) for row in rows]

    def find_entity_by_qid(self, wikidata_qid: str) -> Optional[EntityRecord]:
        """Look up by Wikidata QID (used during resolution merging)."""
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE wikidata_qid = %s LIMIT 1",
                (wikidata_qid,),
            ).fetchone()
        return _row_to_entity(row) if row else None

    def list_entities_by_type(self, entity_type: str) -> List[EntityRecord]:
        """Return every entity of the given type (used by alias-merge)."""
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT * FROM entities WHERE type = %s ORDER BY canonical_name",
                (entity_type,),
            ).fetchall()
        return [_row_to_entity(r) for r in rows]

    def list_entities_with_qid(
        self,
        *,
        episode_id: Optional[str] = None,
        podcast_id: Optional[str] = None,
        entity_type: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[EntityRecord]:
        sql = "SELECT * FROM entities ent WHERE ent.wikidata_qid IS NOT NULL"
        params: list = []
        if entity_type is not None:
            sql += " AND ent.type = %s"
            params.append(entity_type)
        sql += " AND EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = ent.id"
        if episode_id is not None:
            sql += " AND m.episode_id = %s"
            params.append(episode_id)
        if podcast_id is not None:
            sql += " AND m.episode_id IN (SELECT id FROM episodes WHERE podcast_id = %s)"
            params.append(podcast_id)
        sql += ") ORDER BY ent.id"
        if limit is not None:
            sql += " LIMIT %s"
            params.append(int(limit))
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_entity(r) for r in rows]

    def delete_entity(self, entity_id: str, *, redirect_to: Optional[str] = None) -> bool:
        """Hard-delete an entity; ``ON DELETE CASCADE`` removes mentions
        + cooccurrence rows pointing at it. ``redirect_to`` records where it
        went, in the same transaction.
        """
        with connect(self.dsn) as conn:
            cursor = conn.execute("DELETE FROM entities WHERE id = %s", (entity_id,))
            deleted = cursor.rowcount > 0
            if deleted and redirect_to:
                self._record_redirect(conn, entity_id, redirect_to)
            return deleted

    def record_entity_redirect(self, from_entity_id: str, to_entity_id: str) -> None:
        with connect(self.dsn) as conn:
            self._record_redirect(conn, from_entity_id, to_entity_id)

    @staticmethod
    def _record_redirect(conn, from_entity_id: str, to_entity_id: str) -> None:
        # A target that was itself folded away (and not recreated) leads on
        # to where it went; chains are one hop, so one lookup is enough.
        row = conn.execute(
            "SELECT r.to_entity_id FROM entity_redirects r WHERE r.from_entity_id = %s "
            "AND NOT EXISTS (SELECT 1 FROM entities e WHERE e.id = r.from_entity_id)",
            (to_entity_id,),
        ).fetchone()
        if row:
            to_entity_id = str(row["to_entity_id"])
        params = {"src": from_entity_id, "dst": to_entity_id}
        conn.execute("UPDATE entity_redirects SET to_entity_id = %(dst)s WHERE to_entity_id = %(src)s", params)
        conn.execute(
            "INSERT INTO entity_redirects (from_entity_id, to_entity_id) VALUES (%(src)s, %(dst)s) "
            "ON CONFLICT (from_entity_id) DO UPDATE SET to_entity_id = EXCLUDED.to_entity_id, created_at = now()",
            params,
        )
        conn.execute("DELETE FROM entity_redirects WHERE from_entity_id = to_entity_id")

    def get_entity_redirect(self, from_entity_id: str) -> Optional[str]:
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT to_entity_id FROM entity_redirects WHERE from_entity_id = %s", (from_entity_id,)
            ).fetchone()
        return str(row["to_entity_id"]) if row else None

    def list_episode_ids_with_pending_mentions(
        self, *, podcast_id: Optional[str] = None, limit: Optional[int] = None
    ) -> List[str]:
        sql = "SELECT DISTINCT episode_id FROM entity_mentions WHERE resolution_status = 'pending'"
        params: list = []
        if podcast_id is not None:
            sql += " AND episode_id IN (SELECT id FROM episodes WHERE podcast_id = %s)"
            params.append(podcast_id)
        sql += " ORDER BY episode_id"
        if limit:
            sql += " LIMIT %s"
            params.append(int(limit))
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [as_str(r["episode_id"]) for r in rows]

    def replace_aliases(self, entity_id: str, aliases: List[str]) -> bool:
        """Overwrite the alias list (distinct, sorted) — see the ABC."""
        cleaned = sorted({a.strip() for a in aliases if a and a.strip()})
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                "UPDATE entities SET aliases = %s, updated_at = %s WHERE id = %s",
                (Jsonb(cleaned), datetime.now(timezone.utc), entity_id),
            )
            return cursor.rowcount == 1

    def list_alias_evidence(self, since: datetime) -> List[AliasEvidence]:
        sql = """
            WITH al AS (
                SELECT e.id, e.type, e.canonical_name, a.alias AS alias
                FROM entities e, jsonb_array_elements_text(e.aliases) AS a(alias)
            )
            SELECT al.id, al.type, al.canonical_name, al.alias,
                COUNT(m.id) FILTER (WHERE m.resolution_method = 'direct' AND m.resolved_at >= %s) AS direct_since,
                COUNT(m.id) FILTER (
                    WHERE m.resolution_method = 'direct' AND (m.resolved_at < %s OR m.resolved_at IS NULL)
                ) AS direct_before,
                COUNT(m.id) FILTER (WHERE m.resolution_method = 'anchor') AS anchor_n,
                COUNT(m.id) FILTER (WHERE m.resolution_method = 'coref') AS coref_n
            FROM al
            LEFT JOIN entity_mentions m
                ON m.entity_id = al.id
               AND m.resolution_status = 'resolved'
               AND lower(m.surface_form) = lower(al.alias)
            GROUP BY al.id, al.type, al.canonical_name, al.alias
            ORDER BY al.id, al.alias
        """
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, (since, since)).fetchall()
        return [
            AliasEvidence(
                entity_id=r["id"],
                entity_type=r["type"],
                canonical_name=r["canonical_name"],
                alias=r["alias"],
                direct_since_fix=int(r["direct_since"]),
                direct_before_fix=int(r["direct_before"]),
                anchor_mentions=int(r["anchor_n"]),
                coref_mentions=int(r["coref_n"]),
            )
            for r in rows
        ]

    def find_mention_ids_by_entity_surface(
        self, entity_id: str, surface_form: str, *, methods: Tuple[str, ...]
    ) -> List[Tuple[int, str]]:
        if not methods:
            return []
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT id, episode_id FROM entity_mentions
                WHERE entity_id = %s AND resolution_status = 'resolved'
                  AND lower(surface_form) = lower(%s) AND resolution_method = ANY(%s)
                ORDER BY id
                """,
                (entity_id, surface_form, list(methods)),
            ).fetchall()
        return [(int(r["id"]), as_str(r["episode_id"])) for r in rows]

    def delete_mentions_by_entity_surface(self, entity_id: str, surface_form: str, *, methods: Tuple[str, ...]) -> int:
        if not methods:
            return 0
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                """
                DELETE FROM entity_mentions
                WHERE entity_id = %s AND resolution_status = 'resolved'
                  AND lower(surface_form) = lower(%s) AND resolution_method = ANY(%s)
                """,
                (entity_id, surface_form, list(methods)),
            )
            return cursor.rowcount

    def repoint_mentions(self, *, from_entity_id: str, to_entity_id: str) -> int:
        """Bulk-UPDATE every mention pointing at ``from_entity_id`` to
        point at ``to_entity_id``. Returns rowcount.
        """
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                "UPDATE entity_mentions SET entity_id = %s WHERE entity_id = %s",
                (to_entity_id, from_entity_id),
            )
            return cursor.rowcount

    # ------------------------------------------------------------------
    # Mentions
    # ------------------------------------------------------------------

    def insert_mentions(self, mentions: Iterable[EntityMention]) -> int:
        """Bulk-insert ``entity_mentions`` rows; return rowcount.

        The identity ``id`` column is assigned by Postgres — input
        ``EntityMention.id`` (if any) is ignored. Empty input is a
        no-op that returns 0.
        """
        rows = [
            (
                m.entity_id,
                m.resolution_status.value,
                m.episode_id,
                m.segment_id,
                m.start_ms,
                m.end_ms,
                m.speaker,
                m.role.value if m.role else None,
                m.surface_form,
                m.surface_label,
                m.quote_excerpt,
                m.sentiment,
                m.confidence,
                m.extractor,
                m.resolution_method.value if m.resolution_method else None,
                Jsonb(m.candidate_entity_ids) if m.candidate_entity_ids else None,
                m.created_at,
                m.resolved_at,
            )
            for m in mentions
        ]
        if not rows:
            return 0
        with connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO entity_mentions (
                        entity_id, resolution_status, episode_id, segment_id,
                        start_ms, end_ms, speaker, role, surface_form,
                        surface_label, quote_excerpt, sentiment, confidence,
                        extractor, resolution_method, candidate_entity_ids,
                        created_at, resolved_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    rows,
                )
        logger.info("entity_mentions_inserted", count=len(rows))
        return len(rows)

    def list_anchor_scan_overlaps(self) -> List[AnchorScanOverlap]:
        """Resolved ``anchor:scan`` mentions beside a longer mention in their segment."""
        with connect(self.dsn) as conn:
            rows = conn.execute(ANCHOR_SCAN_OVERLAPS_SQL).fetchall()
        return [AnchorScanOverlap(**{**r, "episode_id": as_str(r["episode_id"])}) for r in rows]

    def delete_mentions_by_ids(self, mention_ids: Sequence[int]) -> int:
        """Delete these mention rows; rowcount."""
        ids = list(mention_ids)
        if not ids:
            return 0
        with connect(self.dsn) as conn:
            deleted = conn.execute("DELETE FROM entity_mentions WHERE id = ANY(%s)", (ids,)).rowcount
        if deleted:
            logger.info("entity_mentions_deleted_by_id", count=deleted)
        return deleted

    def delete_mentions_for_episode(self, episode_id: str) -> int:
        """Wipe all ``entity_mentions`` for one episode; return rowcount."""
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                "DELETE FROM entity_mentions WHERE episode_id = %s",
                (episode_id,),
            )
            count = cursor.rowcount
        if count:
            logger.info(
                "entity_mentions_deleted_for_episode",
                episode_id=episode_id,
                count=count,
            )
        return count

    def count_mentions_for_episode(self, episode_id: str) -> int:
        """Diagnostic — used by tests and ``thestill status``."""
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE episode_id = %s",
                (episode_id,),
            ).fetchone()
        return row["n"] if row else 0

    def list_pending_mentions(
        self,
        *,
        episode_id: Optional[str] = None,
        limit: int = 1000,
    ) -> List[EntityMention]:
        """Return mentions with ``resolution_status='pending'``."""
        sql = "SELECT * FROM entity_mentions WHERE resolution_status = 'pending'"
        params: list = []
        if episode_id is not None:
            sql += " AND episode_id = %s"
            params.append(episode_id)
        sql += " ORDER BY id LIMIT %s"
        params.append(limit)
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_mention(r) for r in rows]

    def list_extracted_names(self, episode_id: str) -> List[Tuple[str, Optional[str]]]:
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT surface_form, surface_label FROM entity_mentions "
                "WHERE episode_id = %s AND extractor LIKE 'gliner%%' "
                "GROUP BY surface_form, surface_label ORDER BY MIN(id)",
                (episode_id,),
            ).fetchall()
        return [(r["surface_form"], r["surface_label"]) for r in rows]

    def list_mentions_for_relink(
        self,
        *,
        method: str = "direct",
        podcast_id: Optional[str] = None,
        since: Optional[datetime] = None,
    ) -> List[Tuple[int, str, str, str, str]]:
        sql = (
            "SELECT m.id, m.episode_id, m.surface_form, m.entity_id, e.canonical_name "
            "FROM entity_mentions m JOIN entities e ON e.id = m.entity_id "
            "JOIN episodes ep ON ep.id = m.episode_id "
            "WHERE m.resolution_method = %s AND m.resolution_status = 'resolved'"
        )
        params: list = [method]
        if podcast_id is not None:
            sql += " AND ep.podcast_id = %s"
            params.append(podcast_id)
        if since is not None:
            sql += " AND ep.pub_date >= %s"
            params.append(since)
        sql += " ORDER BY ep.pub_date DESC NULLS LAST, m.episode_id, m.id"
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [(r["id"], str(r["episode_id"]), r["surface_form"], r["entity_id"], r["canonical_name"]) for r in rows]

    def list_linker_decided_mentions(self, episode_id: str) -> List[EntityMention]:
        sql = (
            "SELECT * FROM entity_mentions WHERE episode_id = %s "
            "AND resolution_method IN ('direct', 'llm_linked', 'unresolvable') ORDER BY id"
        )
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, (episode_id,)).fetchall()
        return [_row_to_mention(r) for r in rows]

    def resolve_mention(
        self,
        *,
        mention_id: int,
        entity_id: Optional[str],
        status: str,
        resolved_at: Optional[datetime] = None,
        method: Optional[str] = None,
        candidate_entity_ids: Optional[List[str]] = None,
    ) -> bool:
        """Flip a pending mention to a terminal status (see ABC)."""
        if status not in ("resolved", "unresolvable", "ambiguous", "dropped"):
            raise ValueError(f"invalid resolution status={status!r}")
        ts = resolved_at or datetime.now(timezone.utc)
        candidates = Jsonb(candidate_entity_ids) if candidate_entity_ids else None
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                """
                UPDATE entity_mentions
                SET entity_id = %s,
                    resolution_status = %s,
                    resolved_at = %s,
                    resolution_method = COALESCE(%s, resolution_method),
                    candidate_entity_ids = %s
                WHERE id = %s
                """,
                (entity_id, status, ts, method, candidates, mention_id),
            )
            return cursor.rowcount > 0

    def find_mention_ids_by_surface(
        self,
        surface_form: str,
        *,
        episode_id: Optional[str] = None,
        statuses: Tuple[str, ...] = ("resolved", "unresolvable", "ambiguous"),
    ) -> List[Tuple[int, str]]:
        """Return ``(mention_id, episode_id)`` for mentions of
        ``surface_form`` (case-insensitive) in the given statuses.
        """
        if not statuses:
            return []
        sql = (
            "SELECT id, episode_id FROM entity_mentions "
            "WHERE LOWER(surface_form) = LOWER(%s) AND resolution_status = ANY(%s)"
        )
        params: list = [surface_form, list(statuses)]
        if episode_id is not None:
            sql += " AND episode_id = %s"
            params.append(episode_id)
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [(int(r["id"]), as_str(r["episode_id"])) for r in rows]

    def reset_mentions_to_pending(self, mention_ids: List[int]) -> int:
        """Flip the given mentions back to ``pending`` for re-resolution."""
        if not mention_ids:
            return 0
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                """
                UPDATE entity_mentions
                SET resolution_status = 'pending',
                    entity_id = NULL,
                    resolved_at = NULL,
                    resolution_method = NULL,
                    candidate_entity_ids = NULL
                WHERE id = ANY(%s)
                """,
                (list(mention_ids),),
            )
            count = cursor.rowcount
        if count:
            logger.info("entity_mentions_reset_to_pending", count=count)
        return count

    def find_mentions(
        self,
        *,
        entity_id: Optional[str] = None,
        entity_type: Optional[str] = None,
        episode_id: Optional[str] = None,
        podcast_id: Optional[str] = None,
        date_range: Optional[Tuple[datetime, datetime]] = None,
        role: Optional[str] = None,
        limit: int = 50,
    ) -> List["MentionContext"]:
        """Spec #28 §1.8 — backing query for ``find_mentions`` MCP tool."""
        sql = _MENTION_CONTEXT_SELECT
        params: list = []
        if entity_id is not None:
            sql += " AND m.entity_id = %s"
            params.append(entity_id)
        if entity_type is not None:
            sql += " AND ent.type = %s"
            params.append(entity_type)
        if episode_id is not None:
            sql += " AND m.episode_id = %s"
            params.append(episode_id)
        if podcast_id is not None:
            sql += " AND p.id = %s"
            params.append(podcast_id)
        if date_range is not None:
            sql += " AND e.pub_date BETWEEN %s AND %s"
            params.append(date_range[0])
            params.append(date_range[1])
        if role is not None:
            sql += " AND m.role = %s"
            params.append(role)
        sql += " ORDER BY e.pub_date DESC NULLS LAST, m.start_ms ASC LIMIT %s"
        params.append(limit)
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_mention_context(r) for r in rows]

    def list_episodes_with_all_entities(
        self,
        entity_ids: List[str],
        *,
        podcast_id: Optional[str] = None,
        date_range: Optional[Tuple[datetime, datetime]] = None,
        limit: int = 50,
    ) -> List[EntityEpisode]:
        """Spec #28 §1.8 — backing query for ``list_episodes_by_entity``."""
        if not entity_ids:
            return []
        distinct_ids = list(dict.fromkeys(entity_ids))
        sql = """
            SELECT e.id, e.title, e.pub_date, p.id AS podcast_id, p.title AS podcast_title,
                   p.slug AS podcast_slug
            FROM episodes e
            JOIN podcasts p ON e.podcast_id = p.id
            WHERE e.id IN (
                SELECT episode_id FROM entity_mentions
                WHERE resolution_status = 'resolved' AND entity_id = ANY(%s)
                GROUP BY episode_id
                HAVING COUNT(DISTINCT entity_id) = %s
            )
        """
        params: list = [distinct_ids, len(distinct_ids)]
        if podcast_id is not None:
            sql += " AND p.id = %s"
            params.append(podcast_id)
        if date_range is not None:
            sql += " AND e.pub_date BETWEEN %s AND %s"
            params.append(date_range[0])
            params.append(date_range[1])
        sql += " ORDER BY e.pub_date DESC NULLS LAST LIMIT %s"
        params.append(limit)
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            EntityEpisode(
                episode_id=as_str(r["id"]),
                episode_title=r["title"],
                episode_pub_date=r["pub_date"],
                podcast_id=as_str(r["podcast_id"]),
                podcast_title=r["podcast_title"],
                podcast_slug=r["podcast_slug"],
            )
            for r in rows
        ]

    def list_mentions_by_speaker(
        self,
        *,
        speaker: str,
        topic_entity_id: Optional[str] = None,
        podcast_id: Optional[str] = None,
        date_range: Optional[Tuple[datetime, datetime]] = None,
        limit: int = 50,
    ) -> List["MentionContext"]:
        """Spec #28 §1.8 — backing query for ``list_quotes_by`` MCP tool.

        ``ILIKE`` replaces SQLite's ``LOWER() LIKE LOWER()`` (user-facing
        search, per the port conventions).
        """
        sql = _MENTION_CONTEXT_SELECT + " AND m.speaker IS NOT NULL AND m.speaker ILIKE %s"
        params: list = [f"%{speaker}%"]
        if topic_entity_id is not None:
            sql += """
                AND EXISTS (
                    SELECT 1 FROM entity_mentions m2
                    WHERE m2.episode_id = m.episode_id
                      AND m2.segment_id = m.segment_id
                      AND m2.entity_id = %s
                      AND m2.resolution_status = 'resolved'
                )
            """
            params.append(topic_entity_id)
        if podcast_id is not None:
            sql += " AND p.id = %s"
            params.append(podcast_id)
        if date_range is not None:
            sql += " AND e.pub_date BETWEEN %s AND %s"
            params.append(date_range[0])
            params.append(date_range[1])
        sql += " ORDER BY e.pub_date DESC NULLS LAST, m.start_ms ASC LIMIT %s"
        params.append(limit)
        with connect(self.dsn) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_mention_context(r) for r in rows]

    def get_mention_for_clip(
        self,
        *,
        episode_id: str,
        start_ms: int,
        end_ms: Optional[int] = None,
    ) -> Optional["MentionContext"]:
        """Return the resolved mention closest to ``start_ms`` for the
        episode — straddling match first, nearest-by-distance fallback.
        """
        sql_base = _MENTION_CONTEXT_SELECT + " AND m.episode_id = %s"
        with connect(self.dsn) as conn:
            row = conn.execute(
                sql_base + " AND m.start_ms <= %s AND m.end_ms >= %s ORDER BY m.start_ms LIMIT 1",
                (episode_id, start_ms, start_ms),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    sql_base + " ORDER BY ABS(m.start_ms - %s) LIMIT 1",
                    (episode_id, start_ms),
                ).fetchone()
        if row is None:
            return None
        return _row_to_mention_context(row)

    # ------------------------------------------------------------------
    # Entity-page assembly (spec §1.8 — get_entity)
    # ------------------------------------------------------------------

    def get_entity_summary(
        self,
        entity_id: str,
        *,
        cooccurring_limit: int = 20,
        recent_mentions_limit: int = 10,
        recent_mentions_per_episode: Optional[int] = None,
        most_discussed_limit: int = 10,
    ) -> Optional[dict]:
        """Return entity + mention_count + cooccurring + recent_mentions
        (+ roles, most_discussed_on, enrichment — spec #45).
        """
        # Spec #69 Phase 5 — one connection for the whole aggregate block
        # (entity row folded in, co-occurring entities JOINed instead of
        # fetched one connection per row).
        with connect(self.dsn) as conn:
            entity_row = conn.execute(
                "SELECT * FROM entities WHERE id = %s",
                (entity_id,),
            ).fetchone()
            if entity_row is None:
                return None
            entity = _row_to_entity(entity_row)
            mention_count = conn.execute(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE entity_id = %s AND resolution_status = 'resolved'",
                (entity_id,),
            ).fetchone()["n"]
            cooccur_rows = conn.execute(
                """
                SELECT other.*, c.episode_count, c.last_seen_at
                FROM entity_cooccurrences c
                JOIN entities other
                  ON other.id = CASE WHEN c.entity_a_id = %s THEN c.entity_b_id
                                     ELSE c.entity_a_id END
                WHERE c.entity_a_id = %s OR c.entity_b_id = %s
                ORDER BY c.episode_count DESC
                LIMIT %s
                """,
                (entity_id, entity_id, entity_id, cooccurring_limit),
            ).fetchall()
            # ``GROUP BY p.id`` is legal here: p.id is the primary key, so
            # p.slug / p.title are functionally dependent (PG ≥ 9.1).
            most_discussed_rows = conn.execute(
                """
                SELECT p.id      AS podcast_id,
                       p.slug    AS podcast_slug,
                       p.title   AS podcast_title,
                       COUNT(*)  AS mention_count
                FROM entity_mentions m
                JOIN episodes e ON e.id = m.episode_id
                JOIN podcasts p ON p.id = e.podcast_id
                WHERE m.entity_id = %s AND m.resolution_status = 'resolved'
                GROUP BY p.id
                ORDER BY mention_count DESC, p.title
                LIMIT %s
                """,
                (entity_id, most_discussed_limit),
            ).fetchall()
            enrichment_row = conn.execute(
                "SELECT * FROM entity_enrichment WHERE entity_id = %s",
                (entity_id,),
            ).fetchone()
        cooccurring = [
            {
                "entity": _row_to_entity(row),
                "episode_count": row["episode_count"],
                "last_seen_at": row["last_seen_at"],
            }
            for row in cooccur_rows
        ]
        recent_mention_counts: Optional[Dict[str, int]] = None
        if recent_mentions_per_episode is None:
            recent_mentions = self.find_mentions(entity_id=entity_id, limit=recent_mentions_limit)
        else:
            recent_mentions, recent_mention_counts = self._recent_mentions_by_episode(
                entity_id, recent_mentions_limit, recent_mentions_per_episode
            )
        roles = self.get_entity_roles(entity_id)
        return {
            "entity": entity,
            "mention_count": mention_count,
            "cooccurring": cooccurring,
            "recent_mentions": recent_mentions,
            "recent_mention_counts": recent_mention_counts,
            "hosts_podcasts": roles["hosts_podcasts"],
            "recurring_podcasts": roles["recurring_podcasts"],
            "guest_episodes": roles["guest_episodes"],
            "most_discussed_on": [{**r, "podcast_id": as_str(r["podcast_id"])} for r in most_discussed_rows],
            "enrichment": _row_to_enrichment(enrichment_row) if enrichment_row else None,
        }

    def _recent_mentions_by_episode(
        self, entity_id: str, episodes_limit: int, per_episode: int
    ) -> Tuple[List[MentionContext], Dict[str, int]]:
        """Newest ``episodes_limit`` episodes' top moments + moments per episode."""
        with connect(self.dsn) as conn:
            rows = conn.execute(
                RECENT_MENTIONS_BY_EPISODE_SQL.format(p="%s"),
                (entity_id, episodes_limit, entity_id, per_episode),
            ).fetchall()
        counts = {as_str(r["episode_id"]): r["episode_moments"] for r in rows}
        return [_row_to_mention_context(r) for r in rows], counts

    def get_entity_roles(
        self,
        entity_id: str,
        *,
        guest_episodes_limit: int = 50,
    ) -> dict:
        """Return podcasts where this entity is a host/recurring and
        episodes where it appears as a guest (spec #28 §1.13.1).

        The SQLite ``EXISTS (... json_each ...)`` scans become jsonb
        containment (``@>``) against the anchor id arrays.
        """
        with connect(self.dsn) as conn:
            host_rows = conn.execute(
                """
                SELECT p.id           AS podcast_id,
                       p.slug         AS podcast_slug,
                       p.title        AS podcast_title,
                       (SELECT COUNT(*) FROM episodes WHERE podcast_id = p.id) AS episode_count
                FROM podcasts p
                WHERE p.host_entity_ids @> to_jsonb(%s::text)
                ORDER BY p.title
                """,
                (entity_id,),
            ).fetchall()
            recurring_rows = conn.execute(
                """
                SELECT p.id           AS podcast_id,
                       p.slug         AS podcast_slug,
                       p.title        AS podcast_title,
                       (SELECT COUNT(*) FROM episodes WHERE podcast_id = p.id) AS episode_count
                FROM podcasts p
                WHERE p.recurring_entity_ids @> to_jsonb(%s::text)
                ORDER BY p.title
                """,
                (entity_id,),
            ).fetchall()
            guest_rows = conn.execute(
                """
                SELECT e.id           AS episode_id,
                       e.slug         AS episode_slug,
                       e.title        AS episode_title,
                       e.pub_date     AS published_at,
                       p.id           AS podcast_id,
                       p.slug         AS podcast_slug,
                       p.title        AS podcast_title
                FROM episodes e
                JOIN podcasts p ON p.id = e.podcast_id
                WHERE e.guest_entity_ids @> to_jsonb(%s::text)
                ORDER BY e.pub_date DESC NULLS LAST, e.title
                LIMIT %s
                """,
                (entity_id, guest_episodes_limit),
            ).fetchall()
        return {
            "hosts_podcasts": [{**r, "podcast_id": as_str(r["podcast_id"])} for r in host_rows],
            "recurring_podcasts": [{**r, "podcast_id": as_str(r["podcast_id"])} for r in recurring_rows],
            "guest_episodes": [
                {**r, "episode_id": as_str(r["episode_id"]), "podcast_id": as_str(r["podcast_id"])} for r in guest_rows
            ],
        }

    # ------------------------------------------------------------------
    # Enrichment (spec #45 Tier 0)
    # ------------------------------------------------------------------

    def upsert_enrichment(self, enrichment: EntityEnrichment) -> None:
        """Persist (insert or update) a Tier-0 enrichment row.

        ``created_at`` is preserved on update; content from a source
        that FAILED this run is preserved rather than wiped (spec #42
        FM-1) — same CASE ladder as the SQLite implementation.
        """
        facts = Jsonb([f.model_dump() for f in enrichment.facts])
        affiliations = Jsonb([a.model_dump() for a in enrichment.affiliations])
        now_dt = datetime.now(timezone.utc)
        with connect(self.dsn) as conn:
            conn.execute(
                """
                INSERT INTO entity_enrichment (
                    entity_id, image_url, image_attribution, image_license,
                    headline, wikipedia_extract, wikipedia_url,
                    facts_json, affiliations_json,
                    wikidata_status, wikidata_fetched_at,
                    wikipedia_status, wikipedia_fetched_at,
                    retry_after, schema_version, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (entity_id) DO UPDATE SET
                    image_url            = CASE WHEN EXCLUDED.image_url IS NULL
                                                  AND (EXCLUDED.wikidata_status = 'failed'
                                                       OR EXCLUDED.wikipedia_status = 'failed')
                                                THEN entity_enrichment.image_url
                                                ELSE EXCLUDED.image_url END,
                    image_attribution    = CASE WHEN EXCLUDED.image_url IS NULL
                                                  AND (EXCLUDED.wikidata_status = 'failed'
                                                       OR EXCLUDED.wikipedia_status = 'failed')
                                                THEN entity_enrichment.image_attribution
                                                ELSE EXCLUDED.image_attribution END,
                    image_license        = CASE WHEN EXCLUDED.image_url IS NULL
                                                  AND (EXCLUDED.wikidata_status = 'failed'
                                                       OR EXCLUDED.wikipedia_status = 'failed')
                                                THEN entity_enrichment.image_license
                                                ELSE EXCLUDED.image_license END,
                    headline             = CASE WHEN EXCLUDED.wikidata_status = 'failed'
                                                THEN entity_enrichment.headline
                                                ELSE EXCLUDED.headline END,
                    facts_json           = CASE WHEN EXCLUDED.wikidata_status = 'failed'
                                                THEN entity_enrichment.facts_json
                                                ELSE EXCLUDED.facts_json END,
                    affiliations_json    = CASE WHEN EXCLUDED.wikidata_status = 'failed'
                                                THEN entity_enrichment.affiliations_json
                                                ELSE EXCLUDED.affiliations_json END,
                    wikipedia_extract    = CASE WHEN EXCLUDED.wikipedia_status = 'failed'
                                                THEN entity_enrichment.wikipedia_extract
                                                ELSE EXCLUDED.wikipedia_extract END,
                    wikipedia_url        = CASE WHEN EXCLUDED.wikipedia_status = 'failed'
                                                THEN entity_enrichment.wikipedia_url
                                                ELSE EXCLUDED.wikipedia_url END,
                    wikidata_status      = EXCLUDED.wikidata_status,
                    wikidata_fetched_at  = EXCLUDED.wikidata_fetched_at,
                    wikipedia_status     = EXCLUDED.wikipedia_status,
                    wikipedia_fetched_at = EXCLUDED.wikipedia_fetched_at,
                    retry_after          = EXCLUDED.retry_after,
                    schema_version       = EXCLUDED.schema_version,
                    updated_at           = EXCLUDED.updated_at
                """,
                (
                    enrichment.entity_id,
                    enrichment.image_url,
                    enrichment.image_attribution,
                    enrichment.image_license,
                    enrichment.headline,
                    enrichment.wikipedia_extract,
                    enrichment.wikipedia_url,
                    facts,
                    affiliations,
                    enrichment.wikidata_status.value,
                    enrichment.wikidata_fetched_at,
                    enrichment.wikipedia_status.value,
                    enrichment.wikipedia_fetched_at,
                    enrichment.retry_after,
                    enrichment.schema_version,
                    enrichment.created_at,
                    now_dt,
                ),
            )

    def get_enrichment(self, entity_id: str) -> Optional[EntityEnrichment]:
        """Return the stored enrichment for an entity, or ``None``."""
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT * FROM entity_enrichment WHERE entity_id = %s",
                (entity_id,),
            ).fetchone()
        return _row_to_enrichment(row) if row else None

    def get_entity_image_urls(self, entity_ids: Sequence[str]) -> Dict[str, str]:
        ids = [i for i in dict.fromkeys(entity_ids) if i]
        if not ids:
            return {}
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT entity_id, image_url FROM entity_enrichment "
                "WHERE entity_id = ANY(%s) AND COALESCE(image_url, '') <> ''",
                (ids,),
            ).fetchall()
        return {r["entity_id"]: r["image_url"] for r in rows}

    def delete_enrichment(self, entity_id: str) -> bool:
        """Drop an entity's ``entity_enrichment`` row so it re-enriches."""
        with connect(self.dsn) as conn:
            cursor = conn.execute(
                "DELETE FROM entity_enrichment WHERE entity_id = %s",
                (entity_id,),
            )
            return cursor.rowcount > 0

    def entity_ids_needing_enrichment(
        self,
        *,
        entity_id: Optional[str] = None,
        episode_id: Optional[str] = None,
        podcast_id: Optional[str] = None,
        limit: Optional[int] = None,
        max_age_days: Optional[int] = None,
        schema_version: int = 1,
        force: bool = False,
    ) -> List[str]:
        """Resolved entities with a QID that should be (re)enriched."""
        now_dt = datetime.now(timezone.utc)
        where = ["ent.wikidata_qid IS NOT NULL"]
        scope_params: list = []
        if entity_id:
            where.append("ent.id = %s")
            scope_params.append(entity_id)
        if episode_id:
            where.append(
                "ent.id IN (SELECT entity_id FROM entity_mentions WHERE episode_id = %s AND entity_id IS NOT NULL)"
            )
            scope_params.append(episode_id)
        if podcast_id:
            where.append(
                "ent.id IN (SELECT entity_id FROM entity_mentions "
                "WHERE entity_id IS NOT NULL AND episode_id IN "
                "(SELECT id FROM episodes WHERE podcast_id = %s))"
            )
            scope_params.append(podcast_id)

        stale_params: list = []
        if force:
            stale_sql = "1=1"
        else:
            clauses = [
                "en.entity_id IS NULL",
                "en.schema_version < %s",
                "(en.wikidata_status = 'failed' AND (en.retry_after IS NULL OR en.retry_after <= %s))",
                "(en.wikipedia_status = 'failed' AND (en.retry_after IS NULL OR en.retry_after <= %s))",
            ]
            stale_params = [schema_version, now_dt, now_dt]
            if max_age_days is not None:
                cutoff = now_dt - timedelta(days=max_age_days)
                clauses.append("en.updated_at < %s")
                stale_params.append(cutoff)
            stale_sql = " OR ".join(clauses)

        sql = (
            "SELECT ent.id FROM entities ent "
            "LEFT JOIN entity_enrichment en ON en.entity_id = ent.id "
            f"WHERE {' AND '.join(where)} AND ({stale_sql}) "
            "ORDER BY ent.id"
        )
        params = scope_params + stale_params
        if limit:
            sql += " LIMIT %s"
            params.append(int(limit))
        with connect(self.dsn) as conn:
            return [row["id"] for row in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------
    # Lookup / typeahead
    # ------------------------------------------------------------------

    def find_entity_by_name(self, name: str, *, entity_type: Optional[str] = None) -> Optional[EntityRecord]:
        """Resolve a free-form name (canonical name OR alias OR id) to an
        entity. Case-insensitive on canonical_name; exact match on id;
        alias match is a case-insensitive jsonb element scan (translates
        the intent of the SQLite JSON-text ``LIKE``).
        """
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE id = %s",
                (name,),
            ).fetchone()
            if row is None:
                sql = "SELECT * FROM entities WHERE LOWER(canonical_name) = LOWER(%s)"
                params: list = [name]
                if entity_type is not None:
                    sql += " AND type = %s"
                    params.append(entity_type)
                sql += " LIMIT 1"
                row = conn.execute(sql, params).fetchone()
            if row is None:
                sql = (
                    "SELECT * FROM entities WHERE EXISTS ("
                    "  SELECT 1 FROM jsonb_array_elements_text(entities.aliases) AS a(alias)"
                    "  WHERE LOWER(a.alias) = LOWER(%s)"
                    ")"
                )
                params = [name]
                if entity_type is not None:
                    sql += " AND type = %s"
                    params.append(entity_type)
                sql += " LIMIT 1"
                row = conn.execute(sql, params).fetchone()
        return _row_to_entity(row) if row else None

    def find_entities_by_name(self, name: str, *, entity_type: Optional[str] = None) -> List[EntityRecord]:
        type_clause = " AND type = %s" if entity_type is not None else ""
        type_params: list = [entity_type] if entity_type is not None else []
        with connect(self.dsn) as conn:
            rows = conn.execute(
                f"""
                SELECT *, 0 AS match_rank FROM entities WHERE id = %s{type_clause}
                UNION
                SELECT *, 1 AS match_rank FROM entities
                WHERE LOWER(canonical_name) = LOWER(%s){type_clause}
                UNION
                SELECT *, 2 AS match_rank FROM entities
                WHERE EXISTS (
                    SELECT 1 FROM jsonb_array_elements_text(entities.aliases) AS a(alias)
                    WHERE LOWER(a.alias) = LOWER(%s)
                ){type_clause}
                ORDER BY match_rank, id
                """,
                [name, *type_params, name, *type_params, name, *type_params],
            ).fetchall()
        seen: set = set()
        out: List[EntityRecord] = []
        for row in rows:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            out.append(_row_to_entity(row))
        return out

    def find_name_collisions(self) -> List[dict]:
        with connect(self.dsn) as conn:
            rows = conn.execute(_NAME_COLLISIONS_SQL_PG).fetchall()
        return [dict(r) for r in rows]

    # Score at most this many ILIKE matches per typeahead keystroke; see
    # the comment inside ``search_entities_by_prefix``.
    _MATCH_CAP = 200

    def search_entities_by_prefix(
        self,
        prefix: str,
        *,
        types: Optional[Tuple[str, ...]] = None,
        limit_per_type: int = 5,
    ) -> List["EntityHit"]:
        """Spec #28 §4.1 — typeahead lookup for the ⌘K command bar.

        Same ranking as the SQLite version (role boost, then mention
        count, then name length/name). ``json_each`` role scans become
        ``jsonb_array_elements_text`` laterals; the substring match uses
        ``ILIKE`` (canonical name) and ``ILIKE`` on the jsonb text form
        of the aliases array.
        """
        prefix = (prefix or "").strip()
        if not prefix:
            return []
        like_pattern = f"%{prefix}%"
        type_clause = ""
        type_params: list = []
        if types:
            type_clause = "AND e.type = ANY(%s)"
            type_params = [list(types)]
        # Spec #69 Phase 5 — filter entities FIRST (trgm-indexed ILIKE from
        # migration 0007), then score only the matches via LATERAL
        # aggregates: the mention count runs off idx_mentions_entity per
        # match and the role rows off the guest-ids GIN / the ~small
        # podcasts table. The old shape computed corpus-wide role and
        # mention aggregates (every jsonb array of every episode + a GROUP
        # BY over all resolved mentions) on every keystroke — at target
        # scale that is millions of mention rows per keypress. Ranking
        # semantics match the SQLite twin (role, episodes in that role,
        # mention count, name length, name), with one bound: a degenerate
        # prefix matching more than _MATCH_CAP entities scores only the
        # cap's worth, pre-ranked by the ordering's own name-length
        # tiebreak so the truncation is deterministic. Real prefixes (the
        # UI gates at 2+ chars) match a handful of entities.
        sql = f"""
            WITH matched AS (
                SELECT e.id, e.type, e.canonical_name, e.aliases
                FROM entities e
                WHERE (e.canonical_name ILIKE %s
                       OR e.aliases::text ILIKE %s)
                  {type_clause}
                ORDER BY LENGTH(e.canonical_name) ASC, e.canonical_name ASC
                LIMIT {self._MATCH_CAP}
            ),
            scored AS (
                SELECT
                    matched.id, matched.type, matched.canonical_name, matched.aliases,
                    COALESCE(ment.mention_count, 0)   AS mention_count,
                    COALESCE(r.role_score, 0)         AS role_score,
                    COALESCE(r.role_episode_count, 0) AS role_episode_count,
                    ROW_NUMBER() OVER (
                        PARTITION BY matched.type
                        ORDER BY COALESCE(r.role_score, 0)             DESC,
                                 COALESCE(r.role_episode_count, 0)     DESC,
                                 COALESCE(ment.mention_count, 0)       DESC,
                                 LENGTH(matched.canonical_name)        ASC,
                                 matched.canonical_name                ASC
                    ) AS rn
                FROM matched
                LEFT JOIN LATERAL (
                    SELECT COUNT(*) AS mention_count
                    FROM entity_mentions em
                    WHERE em.entity_id = matched.id
                      AND em.resolution_status = 'resolved'
                ) ment ON true
                LEFT JOIN LATERAL (
                    SELECT
                        CASE WHEN host_episodes > 0 THEN 3
                             WHEN guest_episodes > 0 THEN 2
                             WHEN recurring_episodes > 0 THEN 1
                             ELSE 0 END AS role_score,
                        CASE WHEN host_episodes > 0 THEN host_episodes
                             WHEN guest_episodes > 0 THEN guest_episodes
                             ELSE recurring_episodes END AS role_episode_count
                    FROM (
                        SELECT
                            (SELECT COUNT(*)
                               FROM episodes he
                               JOIN podcasts hp ON hp.id = he.podcast_id
                              WHERE hp.host_entity_ids @> to_jsonb(matched.id)) AS host_episodes,
                            (SELECT COUNT(*)
                               FROM episodes ge
                              WHERE ge.guest_entity_ids @> to_jsonb(matched.id)) AS guest_episodes,
                            (SELECT COUNT(*)
                               FROM episodes re
                               JOIN podcasts rp ON rp.id = re.podcast_id
                              WHERE rp.recurring_entity_ids @> to_jsonb(matched.id)) AS recurring_episodes
                    ) per_role
                ) r ON true
            )
            SELECT id, type, canonical_name, aliases, mention_count,
                   role_score, role_episode_count
            FROM scored
            WHERE rn <= %s
            ORDER BY role_score DESC,
                     role_episode_count DESC,
                     mention_count DESC,
                     LENGTH(canonical_name) ASC,
                     canonical_name ASC
        """
        params = [like_pattern, like_pattern, *type_params, limit_per_type]
        with connect(self.dsn) as conn:
            # The LATERAL plan's cost estimate trips the JIT threshold, and
            # JIT compilation (~400ms measured) dwarfs the actual execution
            # (~60ms) — this is an interactive typeahead, so compile-heavy
            # optimization is never worth it here.
            conn.execute("SET LOCAL jit = off")
            rows = conn.execute(sql, params).fetchall()
        hits: List[EntityHit] = []
        prefix_lower = prefix.lower()
        for row in rows:
            aliases = row["aliases"] or []
            matched_alias: Optional[str] = None
            if prefix_lower not in row["canonical_name"].lower():
                for alias in aliases:
                    if prefix_lower in alias.lower():
                        matched_alias = alias
                        break
            role = ROLE_BY_SCORE.get(row["role_score"])
            hits.append(
                EntityHit(
                    id=row["id"],
                    type=row["type"],
                    canonical_name=row["canonical_name"],
                    matched_alias=matched_alias,
                    mention_count=row["mention_count"],
                    role=role,
                    role_episode_count=row["role_episode_count"],
                )
            )
        return hits

    # ------------------------------------------------------------------
    # Co-occurrences
    # ------------------------------------------------------------------

    def rebuild_cooccurrences(self, *, episode_ids: Optional[List[str]] = None) -> int:
        """Rebuild ``entity_cooccurrences`` for the given episodes.

        Same two-phase shape as the SQLite version: phase 1 computes the
        corpus-wide aggregate as a plain read; phase 2 is a short write
        transaction (DELETE + bulk INSERT) so readers never see a
        half-rebuilt scope. ``episode_ids=None`` is a full rebuild.
        Canonical pair ordering (``a < b``) matches the table CHECK.
        """
        # ---- Phase 1: read-only aggregate ----
        affected_ids: Optional[List[str]]
        with connect(self.dsn) as conn:
            if episode_ids is None:
                affected_ids = None
                affected_predicate = ""
                select_params: list = []
            else:
                if not episode_ids:
                    return 0
                affected_rows = conn.execute(
                    """
                    SELECT DISTINCT entity_id FROM entity_mentions
                    WHERE entity_id IS NOT NULL
                      AND resolution_status = 'resolved'
                      AND episode_id = ANY(%s)
                    """,
                    (list(episode_ids),),
                ).fetchall()
                affected_ids = [r["entity_id"] for r in affected_rows]
                if not affected_ids:
                    return 0
                affected_predicate = " AND (a.entity_id = ANY(%s) OR b.entity_id = ANY(%s))"
                select_params = [affected_ids, affected_ids]

            pair_rows = conn.execute(
                f"""
                SELECT
                    a.entity_id AS entity_a_id,
                    b.entity_id AS entity_b_id,
                    COUNT(DISTINCT a.episode_id) AS episode_count,
                    MAX(COALESCE(a.resolved_at, a.created_at)) AS last_seen_at
                FROM entity_mentions a
                JOIN entity_mentions b
                    ON a.episode_id = b.episode_id
                   AND a.entity_id < b.entity_id
                WHERE a.resolution_status = 'resolved'
                  AND b.resolution_status = 'resolved'
                  {affected_predicate}
                GROUP BY a.entity_id, b.entity_id
                """,
                select_params,
            ).fetchall()

        insert_values = [(r["entity_a_id"], r["entity_b_id"], r["episode_count"], r["last_seen_at"]) for r in pair_rows]

        # ---- Phase 2: short write transaction (DELETE + bulk INSERT) ----
        with connect(self.dsn) as conn:
            if affected_ids is None:
                conn.execute("DELETE FROM entity_cooccurrences")
            else:
                conn.execute(
                    "DELETE FROM entity_cooccurrences WHERE entity_a_id = ANY(%s) OR entity_b_id = ANY(%s)",
                    (affected_ids, affected_ids),
                )
            if insert_values:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO entity_cooccurrences (
                            entity_a_id, entity_b_id, episode_count, last_seen_at
                        ) VALUES (%s, %s, %s, %s)
                        """,
                        insert_values,
                    )
        inserted = len(insert_values)
        logger.info(
            "cooccurrences_rebuilt",
            scope_episode_count=len(episode_ids) if episode_ids else None,
            rows=inserted,
        )
        return inserted

    # ------------------------------------------------------------------
    # Spec #28 §1.13.1 — host / guest / recurring anchor metadata
    # ------------------------------------------------------------------

    def set_podcast_hosts(self, podcast_id: str, entity_ids: List[str]) -> None:
        """Replace ``podcasts.host_entity_ids`` with the given list."""
        with connect(self.dsn) as conn:
            conn.execute(
                "UPDATE podcasts SET host_entity_ids = %s WHERE id = %s",
                (Jsonb(list(entity_ids)), podcast_id),
            )

    def set_podcast_recurring(self, podcast_id: str, entity_ids: List[str]) -> None:
        """Replace ``podcasts.recurring_entity_ids`` with the given list."""
        with connect(self.dsn) as conn:
            conn.execute(
                "UPDATE podcasts SET recurring_entity_ids = %s WHERE id = %s",
                (Jsonb(list(entity_ids)), podcast_id),
            )

    def set_episode_guests(self, episode_id: str, entity_ids: List[str]) -> None:
        """Replace ``episodes.guest_entity_ids`` with the given list."""
        with connect(self.dsn) as conn:
            conn.execute(
                "UPDATE episodes SET guest_entity_ids = %s WHERE id = %s",
                (Jsonb(list(entity_ids)), episode_id),
            )

    def get_episode_guests(self, episode_id: str) -> List[str]:
        with connect(self.dsn) as conn:
            row = conn.execute("SELECT guest_entity_ids FROM episodes WHERE id = %s", (episode_id,)).fetchone()
        return list(row["guest_entity_ids"] or []) if row is not None else []

    def get_podcast_anchors(self, podcast_id: str) -> dict:
        """Return ``{'hosts': [...], 'recurring': [...]}`` for one podcast."""
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT host_entity_ids, recurring_entity_ids FROM podcasts WHERE id = %s",
                (podcast_id,),
            ).fetchone()
        if row is None:
            return {"hosts": [], "recurring": []}
        return {
            "hosts": row["host_entity_ids"] or [],
            "recurring": row["recurring_entity_ids"] or [],
        }

    def get_episode_anchors(self, episode_id: str) -> List[str]:
        """Return the union of host + recurring + guest entity ids for an
        episode (order-preserving, de-duplicated).
        """
        with connect(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT p.host_entity_ids, p.recurring_entity_ids,
                       e.guest_entity_ids
                FROM episodes e
                JOIN podcasts p ON e.podcast_id = p.id
                WHERE e.id = %s
                """,
                (episode_id,),
            ).fetchone()
        if row is None:
            return []
        ids: List[str] = []
        for column in ("host_entity_ids", "recurring_entity_ids", "guest_entity_ids"):
            ids.extend(row[column] or [])
        seen: set = set()
        unique: List[str] = []
        for entity_id in ids:
            if entity_id and entity_id not in seen:
                seen.add(entity_id)
                unique.append(entity_id)
        return unique

    def detect_top_speakers(self, podcast_id: str, *, limit: int = 5) -> List[Tuple[str, int]]:
        """Spec §1.13.1 — propose hosts by speaker frequency."""
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT m.speaker, COUNT(*) AS n
                FROM entity_mentions m
                JOIN episodes e ON m.episode_id = e.id
                WHERE e.podcast_id = %s
                  AND m.speaker IS NOT NULL
                  AND TRIM(m.speaker) != ''
                  AND LOWER(m.speaker) != 'unknown'
                GROUP BY m.speaker
                ORDER BY n DESC
                LIMIT %s
                """,
                (podcast_id, limit),
            ).fetchall()
        return [(r["speaker"], r["n"]) for r in rows]

    # ------------------------------------------------------------------
    # Spec #28 §1.13.5 — within-episode coreference helpers
    # ------------------------------------------------------------------

    def list_unresolved_person_mentions(self, episode_id: str) -> List[EntityMention]:
        """Mentions for one episode with surface_label='person' (or NULL)
        and ``resolution_status='unresolvable'``. Drives the coref pass.
        """
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT * FROM entity_mentions
                WHERE episode_id = %s
                  AND resolution_status = 'unresolvable'
                  AND (surface_label = 'person' OR surface_label IS NULL)
                """,
                (episode_id,),
            ).fetchall()
        return [_row_to_mention(r) for r in rows]

    def list_resolved_persons_for_episode(self, episode_id: str) -> List[EntityRecord]:
        """Distinct ``person``-typed entities resolved in this episode."""
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT e.*
                FROM entity_mentions m
                JOIN entities e ON m.entity_id = e.id
                WHERE m.episode_id = %s
                  AND m.resolution_status = 'resolved'
                  AND e.type = 'person'
                """,
                (episode_id,),
            ).fetchall()
        return [_row_to_entity(r) for r in rows]

    # ------------------------------------------------------------------
    # Spec #28 §1.13.7 — mention overrides + resolution blacklist
    # ------------------------------------------------------------------

    def add_override(
        self,
        *,
        surface_form: str,
        episode_id: Optional[str],
        kind: str,
        entity_id: Optional[str] = None,
        reason: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> int:
        """Insert a row into ``mention_overrides``. Returns the row id
        (``RETURNING id`` replaces ``cursor.lastrowid``).
        """
        if kind not in ("drop", "force_entity", "force_unresolvable"):
            raise ValueError(f"invalid override kind={kind!r}")
        if kind == "force_entity" and not entity_id:
            raise ValueError("force_entity requires entity_id")
        with connect(self.dsn) as conn:
            row = conn.execute(
                """
                INSERT INTO mention_overrides
                    (surface_form, episode_id, override_kind, entity_id, reason, created_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (surface_form, episode_id, kind, entity_id, reason, created_by),
            ).fetchone()
            return int(row["id"])

    def lookup_override(self, surface_form: str, episode_id: Optional[str]) -> Optional[dict]:
        """Find an override matching ``(surface_form, episode_id)`` or
        ``(surface_form, NULL)`` (global). Episode-scoped wins over
        global (boolean sort: false < true, matching SQLite's 0 < 1).
        """
        with connect(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT id, surface_form, episode_id, override_kind, entity_id,
                       reason, created_by, created_at
                FROM mention_overrides
                WHERE LOWER(surface_form) = LOWER(%s)
                  AND (episode_id = %s OR episode_id IS NULL)
                ORDER BY (episode_id IS NULL) ASC, id DESC
                LIMIT 1
                """,
                (surface_form, episode_id),
            ).fetchone()
        return _override_row_to_dict(row) if row else None

    def list_overrides(self, *, limit: int = 200) -> List[dict]:
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT * FROM mention_overrides ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [_override_row_to_dict(r) for r in rows]

    def get_mention(self, mention_id: int) -> Optional[EntityMention]:
        with connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT * FROM entity_mentions WHERE id = %s",
                (mention_id,),
            ).fetchone()
        return _row_to_mention(row) if row else None

    def add_blacklist_entry(
        self,
        *,
        surface_form: str,
        wrong_qid: str,
        reason: Optional[str] = None,
    ) -> int:
        """Negative cache: refuse to ground ``surface_form → wrong_qid``.

        ``INSERT OR IGNORE`` → ``ON CONFLICT DO NOTHING``; returns the
        new row id, or 0 when the pair already existed (matching the
        SQLite ``lastrowid or 0`` contract for ignored inserts).
        """
        with connect(self.dsn) as conn:
            row = conn.execute(
                """
                INSERT INTO resolution_blacklist
                    (surface_form, wrong_qid, reason)
                VALUES (%s, %s, %s)
                ON CONFLICT (surface_form, wrong_qid) DO NOTHING
                RETURNING id
                """,
                (surface_form, wrong_qid, reason),
            ).fetchone()
            return int(row["id"]) if row else 0

    def is_blacklisted(self, surface_form: str, wrong_qid: str) -> bool:
        with connect(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM resolution_blacklist
                WHERE LOWER(surface_form) = LOWER(%s) AND wrong_qid = %s
                LIMIT 1
                """,
                (surface_form, wrong_qid),
            ).fetchone()
        return row is not None

    def list_blacklist(self, *, limit: int = 200) -> List[dict]:
        with connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT * FROM resolution_blacklist ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Detection queue — review of likely-wrong resolutions
    # ------------------------------------------------------------------

    def fetch_resolution_review_rows(self) -> List[dict]:
        """Per ``(resolved entity, surface_form)`` aggregate feeding the
        review scan. ``GROUP BY e.id`` is legal (primary key ⇒ functional
        dependency). ``wikidata_instance_of`` is re-serialised to a JSON
        string because the consumer (``core.entity_review``) calls
        ``json.loads`` on it — that's the cross-backend contract.
        """
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT e.id                   AS entity_id,
                       e.type                 AS type,
                       e.canonical_name       AS canonical_name,
                       e.wikidata_qid         AS wikidata_qid,
                       e.wikidata_instance_of AS wikidata_instance_of,
                       m.surface_form         AS surface_form,
                       COUNT(*)               AS mention_count
                FROM entities e
                JOIN entity_mentions m ON m.entity_id = e.id
                WHERE e.wikidata_qid IS NOT NULL
                  AND m.resolution_status = 'resolved'
                GROUP BY e.id, m.surface_form
                """
            ).fetchall()
        return [{**r, "wikidata_instance_of": json.dumps(r["wikidata_instance_of"] or [])} for r in rows]

    # ------------------------------------------------------------------
    # Alias merging (spec §1.6)
    # ------------------------------------------------------------------

    def find_duplicate_qid_pairs(self) -> List[Tuple[str, str, str]]:
        """Find pairs of entities sharing a Wikidata QID.

        Keeper rank: ``mention_count DESC, type_priority ASC, id ASC`` —
        same rule (and same Python-side ranking) as the SQLite version.
        """
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT
                    e.wikidata_qid,
                    e.id,
                    e.type,
                    COALESCE(
                        (SELECT COUNT(*) FROM entity_mentions m WHERE m.entity_id = e.id),
                        0
                    ) AS mention_count
                FROM entities e
                WHERE e.wikidata_qid IS NOT NULL
                  AND e.wikidata_qid IN (
                      SELECT wikidata_qid FROM entities
                      WHERE wikidata_qid IS NOT NULL
                      GROUP BY wikidata_qid
                      HAVING COUNT(*) > 1
                  )
                """
            ).fetchall()

        by_qid: Dict[str, List[dict]] = {}
        for row in rows:
            by_qid.setdefault(row["wikidata_qid"], []).append(row)

        pairs: List[Tuple[str, str, str]] = []
        for qid, entries in by_qid.items():
            entries.sort(
                key=lambda r: (
                    -r["mention_count"],
                    _TYPE_PRIORITY.get(r["type"], len(_TYPE_PRIORITY)),
                    r["id"],
                )
            )
            keeper = entries[0]["id"]
            for entry in entries[1:]:
                pairs.append((qid, keeper, entry["id"]))
        return pairs

    def public_quote_queries(self) -> PublicQuoteQueries:
        def fetch(sql: str, params) -> List[dict]:
            with connect(self.dsn) as conn:
                return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]

        return PublicQuoteQueries(fetch, "%s")

    def set_entity_public_hidden(self, entity_id: str, hidden: bool) -> bool:
        with connect(self.dsn) as conn:
            cursor = conn.execute("UPDATE entities SET public_hidden = %s WHERE id = %s", (hidden, entity_id))
            return cursor.rowcount > 0

    def list_hidden_entity_ids(self) -> Set[str]:
        with connect(self.dsn) as conn:
            rows = conn.execute("SELECT id FROM entities WHERE public_hidden = true").fetchall()
        return {row["id"] for row in rows}

    def find_mistyped_entities(
        self,
        *,
        min_mentions: int = 3,
        min_majority_ratio: float = 0.6,
    ) -> List[Tuple[str, str, str, int, int]]:
        """Spec #28 §1.6 follow-up — entities whose stored type disagrees
        with the majority surface_label of their mentions. Same
        thresholds and Python-side majority logic as the SQLite version.
        """
        valid_types = {t.value for t in EntityType}
        with connect(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT
                    e.id AS entity_id,
                    e.type AS current_type,
                    m.surface_label AS surface_label,
                    COUNT(*) AS label_count
                FROM entities e
                JOIN entity_mentions m ON m.entity_id = e.id
                WHERE m.surface_label IS NOT NULL
                GROUP BY e.id, m.surface_label
                """
            ).fetchall()

        per_entity: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            per_entity.setdefault(row["entity_id"], {"current": row["current_type"], "labels": {}})
            per_entity[row["entity_id"]]["labels"][row["surface_label"]] = row["label_count"]

        out: List[Tuple[str, str, str, int, int]] = []
        for entity_id, info in per_entity.items():
            total = sum(info["labels"].values())
            if total < min_mentions:
                continue
            top_label, top_count = max(info["labels"].items(), key=lambda kv: (kv[1], kv[0]))
            if top_label not in valid_types:
                continue
            if top_label == info["current"]:
                continue
            if top_count / total < min_majority_ratio:
                continue
            out.append((entity_id, info["current"], top_label, top_count, total))
        out.sort(key=lambda r: (-r[3], r[0]))
        return out


# ---------------------------------------------------------------------------
# Row converters — dict rows (psycopg dict_row): jsonb columns are already
# list/dict, timestamptz columns are tz-aware datetimes, uuid columns need
# ``as_str``. Entity ids are slugs and come back as plain str.
# ---------------------------------------------------------------------------


# Same-type, QID-bearing entities that share a name under different QIDs
# (``find_name_collisions``); one direction per pair, more mentions first.
_NAME_COLLISIONS_SQL_PG = """
WITH names AS (
    SELECT id, LOWER(canonical_name) AS name, 1 AS is_canonical
    FROM entities WHERE wikidata_qid IS NOT NULL
    UNION ALL
    SELECT e.id, LOWER(a.alias) AS name, 0 AS is_canonical
    FROM entities e, jsonb_array_elements_text(e.aliases) AS a(alias)
    WHERE e.wikidata_qid IS NOT NULL
),
counts AS (
    SELECT entity_id, COUNT(*) AS n FROM entity_mentions GROUP BY entity_id
)
SELECT * FROM (
SELECT DISTINCT
       n1.name                AS name,
       e1.id                  AS entity_id,
       e1.type                AS type,
       e1.canonical_name      AS canonical_name,
       e1.wikidata_qid        AS wikidata_qid,
       COALESCE(c1.n, 0)      AS mention_count,
       e2.id                  AS other_entity_id,
       e2.canonical_name      AS other_canonical_name,
       e2.wikidata_qid        AS other_qid,
       COALESCE(c2.n, 0)      AS other_mention_count
FROM names n1
JOIN names n2
  ON n2.name = n1.name AND n2.id <> n1.id
 AND (n1.is_canonical = 1 OR n2.is_canonical = 1)
JOIN entities e1 ON e1.id = n1.id
JOIN entities e2 ON e2.id = n2.id
LEFT JOIN counts c1 ON c1.entity_id = e1.id
LEFT JOIN counts c2 ON c2.entity_id = e2.id
WHERE e1.type = e2.type
  AND e1.wikidata_qid <> e2.wikidata_qid
  AND (COALESCE(c1.n, 0) > COALESCE(c2.n, 0)
       OR (COALESCE(c1.n, 0) = COALESCE(c2.n, 0) AND e1.id < e2.id))
) AS pairs
ORDER BY mention_count + other_mention_count DESC, name, entity_id
"""


def _row_to_entity(row: dict) -> EntityRecord:
    return EntityRecord(
        id=row["id"],
        type=EntityType(row["type"]),
        canonical_name=row["canonical_name"],
        wikidata_qid=row["wikidata_qid"],
        aliases=row["aliases"] or [],
        description=row["description"],
        wikidata_instance_of=row["wikidata_instance_of"] or [],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_mention(row: dict) -> EntityMention:
    method_str = row.get("resolution_method")
    return EntityMention(
        id=row["id"],
        entity_id=row["entity_id"],
        resolution_status=ResolutionStatus(row["resolution_status"]),
        episode_id=as_str(row["episode_id"]),
        segment_id=row["segment_id"],
        start_ms=row["start_ms"],
        end_ms=row["end_ms"],
        speaker=row["speaker"],
        role=MentionRole(row["role"]) if row["role"] else None,
        surface_form=row["surface_form"],
        surface_label=row.get("surface_label"),
        quote_excerpt=row["quote_excerpt"],
        sentiment=row["sentiment"],
        confidence=row["confidence"],
        extractor=row["extractor"],
        resolution_method=ResolutionMethod(method_str) if method_str else None,
        candidate_entity_ids=row.get("candidate_entity_ids") or [],
        created_at=row["created_at"],
        resolved_at=row["resolved_at"],
    )


def _row_to_mention_context(row: dict) -> MentionContext:
    return MentionContext(
        mention=_row_to_mention(row),
        episode_id=as_str(row["episode_id"]),
        episode_title=row["episode_title"],
        episode_pub_date=row["episode_pub_date"],
        podcast_id=as_str(row["podcast_id"]),
        podcast_title=row["podcast_title"],
        podcast_slug=row["podcast_slug"],
        entity_type=row["entity_type"],
        entity_canonical_name=row["entity_canonical_name"],
        episode_slug=row.get("episode_slug"),
        episode_audio_url=row.get("episode_audio_url"),
        episode_image_url=row.get("episode_image_url"),
        episode_duration=row.get("episode_duration"),
    )


def _row_to_enrichment(row: dict) -> EntityEnrichment:
    facts = [EntityFact(**f) for f in (row.get("facts_json") or [])]
    affiliations = [EntityAffiliation(**a) for a in (row.get("affiliations_json") or [])]
    now = datetime.now(timezone.utc)
    return EntityEnrichment(
        entity_id=row["entity_id"],
        image_url=row.get("image_url"),
        image_attribution=row.get("image_attribution"),
        image_license=row.get("image_license"),
        headline=row.get("headline"),
        wikipedia_extract=row.get("wikipedia_extract"),
        wikipedia_url=row.get("wikipedia_url"),
        facts=facts,
        affiliations=affiliations,
        wikidata_status=EnrichmentStatus(row.get("wikidata_status") or "pending"),
        wikidata_fetched_at=row.get("wikidata_fetched_at"),
        wikipedia_status=EnrichmentStatus(row.get("wikipedia_status") or "pending"),
        wikipedia_fetched_at=row.get("wikipedia_fetched_at"),
        retry_after=row.get("retry_after"),
        schema_version=row.get("schema_version") or 1,
        created_at=row.get("created_at") or now,
        updated_at=row.get("updated_at") or now,
    )


def _override_row_to_dict(row: dict) -> dict:
    """mention_overrides row → dict with the uuid episode_id stringified."""
    out = dict(row)
    out["episode_id"] = as_str(out.get("episode_id"))
    return out
