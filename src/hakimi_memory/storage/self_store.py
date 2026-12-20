"""Independent Self memory store (`self.sqlite3`, `zone="self"`).

Physical isolation & security invariants:
- Physically isolated SQLite DB (`self.sqlite3`); NEVER touches `owner.sqlite3` or `world.sqlite3`.
- Direct immutable raw `self_events` -> bi-temporal `self_facts` + entities/links/evidence
  (ZERO deprecated `episodes` tables).
- Hard write-time provenance clamp: any experience carrying `participants`, `chat_highlights`,
  or 3D coordinate hints is mechanically clamped to `visibility_tier="self_social"` with a
  non-empty `domain_scope`.
- Read/recall domain guard: when `include_all_domains=False`, SQL strictly returns ONLY
  `self_personal` rows plus `self_social` rows whose `domain_scope == caller_domain`
  (empty `caller_domain` sees ONLY `self_personal`).
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from ..auth import ApiError, sanitize_text
from ..config import Settings
from ..pipeline.embedder import build_titled_doc_text
from ..vault import (
    Vault,
    hash_vector_192,
    is_semantic_blob,
    seal_vector_blob,
    semantic_blob_to_numpy,
    try_open_vector_blob,
)
from .fact_index_core import FactIndexDoc, HybridFactIndex, contains_coordinate_hint
from .sqlite_util import check_not_symlink, db_fingerprint, ensure_private_db_file, open_sqlite

VALID_VISIBILITY_TIERS: frozenset[str] = frozenset({"self_personal", "self_social"})

SELF_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS self_events (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        lineage_id TEXT NOT NULL,
        source TEXT NOT NULL,
        event_type TEXT NOT NULL,
        domain_scope TEXT NOT NULL DEFAULT '',
        visibility_tier TEXT NOT NULL CHECK(visibility_tier IN ('self_personal', 'self_social')),
        tainted_by_owner INTEGER NOT NULL DEFAULT 0 CHECK(tainted_by_owner IN (0, 1)),
        payload_blob BLOB NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_self_events_created ON self_events(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_self_events_lineage ON self_events(lineage_id)",
    """
    CREATE TRIGGER IF NOT EXISTS trg_self_events_immutable_update
    BEFORE UPDATE ON self_events
    BEGIN
        SELECT RAISE(ABORT, 'immutable_self_event');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_self_events_immutable_delete
    BEFORE DELETE ON self_events
    BEGIN
        SELECT RAISE(ABORT, 'immutable_self_event');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS self_facts (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        lineage_id TEXT NOT NULL,
        source TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT 'experience',
        visibility_tier TEXT NOT NULL CHECK(visibility_tier IN ('self_personal', 'self_social')),
        domain_scope TEXT NOT NULL DEFAULT '',
        topic_digest TEXT NOT NULL,
        payload_blob BLOB NOT NULL,
        vector_blob BLOB NOT NULL,
        vector_kind TEXT NOT NULL DEFAULT 'legacy_hash',
        tainted_by_owner INTEGER NOT NULL DEFAULT 0,
        heat INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        valid_from REAL NOT NULL,
        valid_until REAL,
        superseded_by TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_self_facts_tier_domain "
    "ON self_facts(visibility_tier, domain_scope, superseded_by, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_self_facts_topic ON self_facts(topic_digest, superseded_by)",
    "CREATE INDEX IF NOT EXISTS idx_self_facts_vkind "
    "ON self_facts(vector_kind, superseded_by, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_self_facts_lineage ON self_facts(lineage_id)",
    """
    CREATE TABLE IF NOT EXISTS self_fact_entities (
        fact_id TEXT NOT NULL,
        entity_norm TEXT NOT NULL,
        entity_label BLOB NOT NULL,
        PRIMARY KEY(fact_id, entity_norm)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_self_fact_entities_norm "
    "ON self_fact_entities(entity_norm, fact_id)",
    """
    CREATE TABLE IF NOT EXISTS self_fact_links (
        src_id TEXT NOT NULL,
        dst_id TEXT NOT NULL,
        relation TEXT NOT NULL,
        weight REAL NOT NULL DEFAULT 1.0,
        created_at REAL NOT NULL,
        PRIMARY KEY(src_id, dst_id, relation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_self_fact_links_src ON self_fact_links(src_id)",
    "CREATE INDEX IF NOT EXISTS idx_self_fact_links_dst ON self_fact_links(dst_id)",
    """
    CREATE TABLE IF NOT EXISTS self_fact_evidence (
        fact_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        PRIMARY KEY(fact_id, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_self_fact_evidence_ev ON self_fact_evidence(event_id)",
)


def build_self_embed_text(
    model: str,
    *,
    topic: str,
    text: str,
    tags: Sequence[str] = (),
    entities: Sequence[str] = (),
    max_chars: int = 8000,
) -> str:
    """Build document embedding text for Self experiences via `build_titled_doc_text`."""
    rest = " ".join(p for p in (text, " ".join(tags), " ".join(entities)) if p).strip()
    return build_titled_doc_text(model, topic, rest, max_chars=max_chars)


def _clean_str_list(
    items: Sequence[str] | None,
    secrets: list[str],
    *,
    max_items: int,
    max_chars: int,
    dedupe_ci: bool = False,
) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in list(items)[:max_items]:
        val = sanitize_text(str(raw or ""), secrets, max_chars=max_chars)
        if not val:
            continue
        key = val.casefold() if dedupe_ci else val
        if key not in seen:
            seen.add(key)
            out.append(val)
    return out


class SelfStore:
    """Physically isolated Self memory store (`self.sqlite3`)."""

    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        *,
        db_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.vault = vault
        self.db_path = Path(db_path) if db_path is not None else settings.self_db_path
        self._clock = clock
        self._lock = threading.RLock()
        self._initialized = False
        self._index_cache: OrderedDict[tuple[tuple[int, ...] | None, str], HybridFactIndex] = (
            OrderedDict()
        )
        self._index_cache_max = 16

    def _now(self) -> float:
        return float(self._clock())

    def _secrets(self) -> list[str]:
        return self.s.configured_secrets()

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        return open_sqlite(
            self.db_path,
            readonly=readonly,
            durable=self.s.sqlite_durable,
            root=self.s.memory_data_dir,
        )

    def _has_db(self) -> bool:
        check_not_symlink(self.db_path, root=self.s.memory_data_dir)
        return self.db_path.exists()

    def invalidate_cache(self) -> None:
        with self._lock:
            self._index_cache.clear()

    def initialize(self) -> None:
        if self._initialized and self.db_path.exists():
            return
        with self._lock:
            if self._initialized and self.db_path.exists():
                return
            ensure_private_db_file(self.db_path, root=self.s.memory_data_dir)
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for stmt in SELF_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._initialized = True

    def _fact_aad(self, visibility_tier: str, domain_scope: str, fact_id: str) -> str:
        return f"self:fact:{visibility_tier}:{domain_scope}:{fact_id}"

    def _event_aad(self, event_id: str) -> str:
        return f"self:event:{event_id}"

    def _vec_aad(self, fact_id: str) -> str:
        return f"self:vec:{fact_id}"

    def _ent_aad(self, fact_id: str, entity_norm: str) -> str:
        return f"self:ent:{fact_id}:{entity_norm}"

    def _index_entities(
        self, conn: sqlite3.Connection, fact_id: str, entities: Sequence[str]
    ) -> None:
        for ent in entities:
            norm = self.vault.digest("self-entity", ent.casefold().strip())
            label_blob = self.vault.seal(self._ent_aad(fact_id, norm), ent)
            conn.execute(
                "INSERT OR REPLACE INTO self_fact_entities(fact_id, entity_norm, entity_label) "
                "VALUES (?,?,?)",
                (fact_id, norm, label_blob),
            )

    def record_experience(
        self,
        *,
        source: str,
        topic: str,
        text: str,
        event_type: str = "experience",
        domain_scope: str = "",
        visibility_tier: str = "self_personal",
        raw_summary: str = "",
        category: str = "experience",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        participants: Sequence[str] = (),
        chat_highlights: Sequence[str] = (),
        tainted_by_owner: bool = False,
        lineage_id: str | None = None,
        dedupe_key: str | None = None,
        supersedes_topic: str | None = None,
        links: Sequence[dict[str, Any]] = (),
        valid_from: float | None = None,
        valid_until: float | None = None,
        embedding: bytes | None = None,
        created_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record an immutable `self_event` and bi-temporal `self_fact` with provenance clamp."""
        self.initialize()
        ts = float(self._now() if now is None else now)
        if not math.isfinite(ts):
            raise ApiError(422, "validation_error", "Timestamp must be finite.")
        eff_created_at = float(ts if created_at is None else created_at)
        if not math.isfinite(eff_created_at):
            raise ApiError(422, "validation_error", "created_at must be finite.")
        v_from = float(eff_created_at if valid_from is None else valid_from)
        v_until = float(valid_until) if valid_until is not None else None
        if not math.isfinite(v_from) or (v_until is not None and not math.isfinite(v_until)):
            raise ApiError(422, "validation_error", "valid_from/valid_until must be finite.")

        secrets = self._secrets()
        clean_source = sanitize_text(source, secrets, max_chars=64)
        clean_event_type = sanitize_text(event_type or "experience", secrets, max_chars=64)
        clean_category = sanitize_text(category or "experience", secrets, max_chars=32).lower()
        clean_topic = sanitize_text(topic, secrets, max_chars=120)
        clean_text_body = sanitize_text(text, secrets, max_chars=2000)
        clean_raw_summary = sanitize_text(raw_summary, secrets, max_chars=1000)
        clean_domain_scope = sanitize_text(domain_scope, secrets, max_chars=128)
        if not clean_source or not clean_topic or not clean_text_body:
            raise ApiError(
                422, "validation_error", "Self experience source, topic, and text are required."
            )

        req_tier = str(visibility_tier or "self_personal").strip()
        if req_tier not in VALID_VISIBILITY_TIERS:
            raise ApiError(422, "validation_error", "Invalid visibility_tier.")

        clean_tags = _clean_str_list(tags, secrets, max_items=16, max_chars=32, dedupe_ci=True)
        clean_entities = _clean_str_list(
            entities, secrets, max_items=24, max_chars=48, dedupe_ci=True
        )
        clean_participants = _clean_str_list(
            participants, secrets, max_items=32, max_chars=64, dedupe_ci=True
        )
        clean_chats = _clean_str_list(
            chat_highlights, secrets, max_items=32, max_chars=240, dedupe_ci=False
        )

        # HARD SECURITY RULE: Write-Time Provenance Clamp
        has_social_provenance = (
            bool(clean_participants)
            or bool(clean_chats)
            or contains_coordinate_hint(f"{clean_topic} {clean_text_body} {clean_raw_summary}")
        )
        if has_social_provenance:
            effective_tier = "self_social"
            if not clean_domain_scope:
                clean_domain_scope = f"{clean_source}:default"
        else:
            effective_tier = req_tier
            if effective_tier == "self_social" and not clean_domain_scope:
                clean_domain_scope = f"{clean_source}:default"

        dk_raw = sanitize_text(dedupe_key or "", secrets, max_chars=256)
        dk_digest = self.vault.digest("self-dedupe", dk_raw) if dk_raw else None
        topic_digest = self.vault.digest("self-topic", clean_topic.casefold())
        sup_topic_clean = sanitize_text(supersedes_topic or "", secrets, max_chars=120)
        sup_topic_digest = (
            self.vault.digest("self-topic", sup_topic_clean.casefold()) if sup_topic_clean else None
        )

        req_lineage = sanitize_text(lineage_id or "", secrets, max_chars=128)
        eff_tainted = 1 if tainted_by_owner else 0

        # Ensure participants are also indexed as entities for 1-hop recall inside the same domain
        indexed_entities = list(clean_entities)
        seen_ent_cf = {e.casefold() for e in indexed_entities}
        for pname in clean_participants:
            if pname.casefold() not in seen_ent_cf and len(indexed_entities) < 24:
                seen_ent_cf.add(pname.casefold())
                indexed_entities.append(pname)

        search_vec_text = " ".join(
            p
            for p in (
                clean_topic,
                clean_text_body,
                " ".join(clean_tags),
                " ".join(indexed_entities),
            )
            if p
        )
        if is_semantic_blob(embedding) and embedding is not None:
            raw_vec = bytes(embedding)
            vkind = "semantic"
        else:
            raw_vec = hash_vector_192(search_vec_text)
            vkind = "legacy_hash"

        clean_links: list[tuple[str, str, float]] = []
        for lk in list(links)[:16]:
            if not isinstance(lk, dict):
                continue
            dst = sanitize_text(str(lk.get("dst_id") or ""), secrets, max_chars=64)
            if not dst:
                continue
            rel = sanitize_text(str(lk.get("relation") or "related"), secrets, max_chars=32)
            try:
                w = float(lk.get("weight", 1.0))
            except (TypeError, ValueError):
                w = 1.0
            if not math.isfinite(w):
                w = 1.0
            clean_links.append((dst, rel or "related", max(0.05, min(5.0, w))))

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing_ev = (
                    conn.execute(
                        "SELECT id, lineage_id FROM self_events WHERE dedupe_key=?",
                        (dk_digest,),
                    ).fetchone()
                    if dk_digest
                    else None
                )
                existing_fact = (
                    conn.execute(
                        "SELECT id, lineage_id, visibility_tier, domain_scope, "
                        "tainted_by_owner, heat, created_at FROM self_facts WHERE dedupe_key=?",
                        (dk_digest,),
                    ).fetchone()
                    if dk_digest
                    else None
                )

                if existing_ev is not None:
                    event_id = str(existing_ev["id"])
                    existing_lineage = str(existing_ev["lineage_id"])
                else:
                    event_id = f"se_{uuid.uuid4().hex[:20]}"
                    existing_lineage = ""

                eff_lineage = (
                    req_lineage
                    or existing_lineage
                    or (str(existing_fact["lineage_id"]) if existing_fact is not None else "")
                    or f"lin_{self.vault.digest('lineage', clean_source, dk_raw or event_id)[:24]}"
                )

                if existing_ev is None:
                    ev_payload = {
                        "source": clean_source,
                        "event_type": clean_event_type,
                        "domain_scope": clean_domain_scope,
                        "visibility_tier": effective_tier,
                        "topic": clean_topic,
                        "text": clean_text_body,
                        "raw_summary": clean_raw_summary,
                        "category": clean_category,
                        "tags": clean_tags,
                        "entities": indexed_entities,
                        "participants": clean_participants,
                        "chat_highlights": clean_chats,
                        "tainted_by_owner": bool(eff_tainted),
                    }
                    ev_blob = self.vault.seal(self._event_aad(event_id), ev_payload)
                    conn.execute(
                        "INSERT INTO self_events("
                        "id, dedupe_key, lineage_id, source, event_type, domain_scope, "
                        "visibility_tier, tainted_by_owner, payload_blob, created_at"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            event_id,
                            dk_digest,
                            eff_lineage,
                            clean_source,
                            clean_event_type,
                            clean_domain_scope,
                            effective_tier,
                            eff_tainted,
                            ev_blob,
                            eff_created_at,
                        ),
                    )

                # Monotonic security clamp on dedupe upsert: never downgrade tier or untaint
                if existing_fact is not None:
                    fact_id = str(existing_fact["id"])
                    if str(existing_fact["visibility_tier"]) == "self_social":
                        effective_tier = "self_social"
                        if not clean_domain_scope:
                            clean_domain_scope = (
                                str(existing_fact["domain_scope"] or "")
                                or f"{clean_source}:default"
                            )
                    eff_tainted = int(bool(eff_tainted or int(existing_fact["tainted_by_owner"])))
                    eff_heat = min(100, int(existing_fact["heat"]) + 1)
                    created = False
                else:
                    fact_id = f"sf_{uuid.uuid4().hex[:20]}"
                    eff_heat = 1
                    created = True

                fact_payload = {
                    "source": clean_source,
                    "category": clean_category,
                    "visibility_tier": effective_tier,
                    "domain_scope": clean_domain_scope,
                    "topic": clean_topic,
                    "text": clean_text_body,
                    "raw_summary": clean_raw_summary,
                    "tags": clean_tags,
                    "entities": indexed_entities,
                    "participants": clean_participants,
                    "chat_highlights": clean_chats,
                    "tainted_by_owner": bool(eff_tainted),
                }
                fact_blob = self.vault.seal(
                    self._fact_aad(effective_tier, clean_domain_scope, fact_id), fact_payload
                )
                vec_blob = seal_vector_blob(self.vault, self._vec_aad(fact_id), raw_vec)

                if existing_fact is not None:
                    conn.execute(
                        "UPDATE self_facts SET lineage_id=?, source=?, category=?, "
                        "visibility_tier=?, domain_scope=?, topic_digest=?, payload_blob=?, "
                        "vector_blob=?, vector_kind=?, tainted_by_owner=?, heat=?, "
                        "updated_at=?, valid_from=?, valid_until=?, superseded_by=NULL "
                        "WHERE id=?",
                        (
                            eff_lineage,
                            clean_source,
                            clean_category,
                            effective_tier,
                            clean_domain_scope,
                            topic_digest,
                            fact_blob,
                            vec_blob,
                            vkind,
                            eff_tainted,
                            eff_heat,
                            ts,
                            v_from,
                            v_until,
                            fact_id,
                        ),
                    )
                    conn.execute("DELETE FROM self_fact_entities WHERE fact_id=?", (fact_id,))
                else:
                    conn.execute(
                        "INSERT INTO self_facts("
                        "id, dedupe_key, lineage_id, source, category, visibility_tier, "
                        "domain_scope, topic_digest, payload_blob, vector_blob, vector_kind, "
                        "tainted_by_owner, heat, created_at, updated_at, valid_from, "
                        "valid_until, superseded_by"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                        (
                            fact_id,
                            dk_digest,
                            eff_lineage,
                            clean_source,
                            clean_category,
                            effective_tier,
                            clean_domain_scope,
                            topic_digest,
                            fact_blob,
                            vec_blob,
                            vkind,
                            eff_tainted,
                            eff_heat,
                            eff_created_at,
                            ts,
                            v_from,
                            v_until,
                        ),
                    )

                superseded_ids: list[str] = []
                if sup_topic_digest is not None:
                    if effective_tier == "self_social":
                        old_rows = conn.execute(
                            "SELECT id FROM self_facts "
                            "WHERE topic_digest=? AND id!=? AND superseded_by IS NULL "
                            "AND (visibility_tier='self_personal' OR domain_scope=?)",
                            (sup_topic_digest, fact_id, clean_domain_scope),
                        ).fetchall()
                    else:
                        old_rows = conn.execute(
                            "SELECT id FROM self_facts "
                            "WHERE topic_digest=? AND id!=? AND superseded_by IS NULL "
                            "AND visibility_tier='self_personal'",
                            (sup_topic_digest, fact_id),
                        ).fetchall()
                    for old_r in old_rows:
                        oid = str(old_r["id"])
                        superseded_ids.append(oid)
                        conn.execute(
                            "UPDATE self_facts SET superseded_by=?, "
                            "valid_until=CASE WHEN valid_until IS NULL OR valid_until>? "
                            "THEN ? ELSE valid_until END, "
                            "updated_at=? WHERE id=?",
                            (fact_id, ts, ts, ts, oid),
                        )

                self._index_entities(conn, fact_id, indexed_entities)
                for dst, rel, w in clean_links:
                    if dst != fact_id:
                        conn.execute(
                            "INSERT OR REPLACE INTO self_fact_links("
                            "src_id, dst_id, relation, weight, created_at"
                            ") VALUES (?,?,?,?,?)",
                            (fact_id, dst, rel, w, ts),
                        )
                for oid in superseded_ids:
                    conn.execute(
                        "INSERT OR REPLACE INTO self_fact_links("
                        "src_id, dst_id, relation, weight, created_at"
                        ") VALUES (?,?,?,?,?)",
                        (fact_id, oid, "supersedes", 1.0, ts),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO self_fact_evidence(fact_id, event_id) VALUES (?,?)",
                    (fact_id, event_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._index_cache.clear()

        return {
            "event_id": event_id,
            "fact_id": fact_id,
            "lineage_id": eff_lineage,
            "effective_tier": effective_tier,
            "domain_scope": clean_domain_scope,
            "tainted_by_owner": bool(eff_tainted),
            "created": created,
            "heat": eff_heat,
            "vector_kind": vkind,
            "superseded_ids": superseded_ids,
        }

    @staticmethod
    def _domain_where_clause(
        *, caller_domain: str, include_all_domains: bool
    ) -> tuple[str, list[Any]]:
        if include_all_domains:
            return ("1=1", [])
        clean_dom = str(caller_domain or "").strip()
        if clean_dom:
            return (
                "(visibility_tier = 'self_personal' "
                "OR (visibility_tier = 'self_social' AND domain_scope = ?))",
                [clean_dom],
            )
        return ("visibility_tier = 'self_personal'", [])

    @staticmethod
    def _preload_evidence(conn: sqlite3.Connection) -> dict[str, list[str]]:
        ev_map: dict[str, list[str]] = {}
        for r in conn.execute("SELECT fact_id, event_id FROM self_fact_evidence").fetchall():
            ev_map.setdefault(str(r["fact_id"]), []).append(str(r["event_id"]))
        return ev_map

    def _decode_fact_row(
        self,
        row: sqlite3.Row,
        *,
        ts: float,
        preloaded_evidence: dict[str, list[str]],
    ) -> tuple[dict[str, Any], bytes | None]:
        fid = str(row["id"])
        tier = str(row["visibility_tier"])
        dscope = str(row["domain_scope"])
        data = self.vault.open(self._fact_aad(tier, dscope, fid), row["payload_blob"])
        if not isinstance(data, dict):
            data = {}
        raw_vec = try_open_vector_blob(self.vault, self._vec_aad(fid), row["vector_blob"])
        v_from = float(row["valid_from"])
        v_until = float(row["valid_until"]) if row["valid_until"] is not None else None
        sup = str(row["superseded_by"]) if row["superseded_by"] is not None else None
        is_active = sup is None and v_from <= ts and (v_until is None or v_until > ts)
        item = {
            "id": fid,
            "lineage_id": str(row["lineage_id"]),
            "source": str(row["source"]),
            "category": str(row["category"]),
            "visibility_tier": tier,
            "domain_scope": dscope,
            "topic": str(data.get("topic") or ""),
            "text": str(data.get("text") or ""),
            "raw_summary": str(data.get("raw_summary") or ""),
            "tags": list(data.get("tags") or []),
            "entities": list(data.get("entities") or []),
            "participants": list(data.get("participants") or []),
            "chat_highlights": list(data.get("chat_highlights") or []),
            "tainted_by_owner": bool(int(row["tainted_by_owner"])),
            "vector_kind": "semantic" if is_semantic_blob(raw_vec) else "legacy_hash",
            "heat": int(row["heat"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "valid_from": v_from,
            "valid_until": v_until,
            "superseded_by": sup,
            "is_active": is_active,
            "evidence_event_ids": list(preloaded_evidence.get(fid, ())),
        }
        return item, raw_vec

    def _get_or_build_index(
        self,
        *,
        caller_domain: str,
        include_all_domains: bool,
        ts: float,
    ) -> HybridFactIndex:
        self.initialize()
        scope_key = "*" if include_all_domains else f"dom:{str(caller_domain or '').strip()}"
        fp = db_fingerprint(self.db_path)
        cache_key = (fp, scope_key)
        with self._lock:
            cached = self._index_cache.get(cache_key)
            if cached is not None:
                self._index_cache.move_to_end(cache_key)
                return cached

        where_sql, params = self._domain_where_clause(
            caller_domain=caller_domain, include_all_domains=include_all_domains
        )
        conn = self._connect(readonly=True)
        try:
            frows = conn.execute(
                f"SELECT * FROM self_facts WHERE {where_sql} ORDER BY updated_at DESC",
                tuple(params),
            ).fetchall()
            preloaded_ev = self._preload_evidence(conn)
            allowed_ids = {str(r["id"]) for r in frows}

            fact_ents: dict[str, set[str]] = {}
            norm_to_label: dict[str, str] = {}
            if allowed_ids:
                erows = conn.execute(
                    "SELECT fact_id, entity_norm, entity_label FROM self_fact_entities"
                ).fetchall()
                for er in erows:
                    fid = str(er["fact_id"])
                    if fid not in allowed_ids:
                        continue
                    enorm = str(er["entity_norm"])
                    fact_ents.setdefault(fid, set()).add(enorm)
                    if enorm not in norm_to_label:
                        try:
                            norm_to_label[enorm] = str(
                                self.vault.open(self._ent_aad(fid, enorm), er["entity_label"])
                            )
                        except Exception:
                            pass

            links_by_node: dict[str, list[tuple[str, str, float]]] = {}
            if allowed_ids:
                lrows = conn.execute(
                    "SELECT src_id, dst_id, relation, weight FROM self_fact_links"
                ).fetchall()
                for lr in lrows:
                    s, d, rel, w = (
                        str(lr["src_id"]),
                        str(lr["dst_id"]),
                        str(lr["relation"]),
                        float(lr["weight"]),
                    )
                    if s in allowed_ids and d in allowed_ids:
                        links_by_node.setdefault(s, []).append((d, rel, w))
                        links_by_node.setdefault(d, []).append((s, rel, w))

            docs: list[FactIndexDoc] = []
            for r in frows:
                item, raw_vec = self._decode_fact_row(r, ts=ts, preloaded_evidence=preloaded_ev)
                docs.append(
                    FactIndexDoc(
                        doc_id=item["id"],
                        topic=item["topic"],
                        text=item["text"],
                        tags=tuple(item["tags"]),
                        entities=tuple(item["entities"]),
                        entity_norms=frozenset(fact_ents.get(item["id"], ())),
                        heat=int(item["heat"]),
                        updated_at=float(item["updated_at"]),
                        vector=raw_vec,
                        payload=item,
                    )
                )
        finally:
            conn.close()

        index = HybridFactIndex.build(
            docs,
            links_by_node={k: tuple(v) for k, v in links_by_node.items()},
            norm_to_label=norm_to_label,
            embedding_model=self.s.embedding_model,
        )
        with self._lock:
            self._index_cache[cache_key] = index
            self._index_cache.move_to_end(cache_key)
            while len(self._index_cache) > self._index_cache_max:
                self._index_cache.popitem(last=False)
        return index

    def recall(
        self,
        *,
        query: str = "",
        caller_domain: str = "",
        include_all_domains: bool = False,
        categories: Sequence[str] | None = None,
        sources: Sequence[str] | None = None,
        limit: int = 6,
        query_vector: bytes | None = None,
        include_superseded: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Domain-isolated hybrid FTS5 + vector + 1-hop entity recall over `self_facts`."""
        if not self._has_db():
            return []
        ts = float(self._now() if now is None else now)
        index = self._get_or_build_index(
            caller_domain=caller_domain,
            include_all_domains=include_all_domains,
            ts=ts,
        )
        cat_set = (
            {str(c).strip().lower() for c in categories if str(c).strip()} if categories else None
        )
        src_set = {str(s).strip() for s in sources if str(s).strip()} if sources else None
        clean_caller = str(caller_domain or "").strip()

        eligible: set[str] = set()
        for did, doc in index.docs.items():
            p = doc.payload
            # Defense-in-depth domain filter in addition to SQL WHERE guard
            if not include_all_domains:
                if p["visibility_tier"] == "self_social":
                    if not clean_caller or p["domain_scope"] != clean_caller:
                        continue
                elif p["visibility_tier"] != "self_personal":
                    continue
            if not include_superseded:
                v_from = float(p["valid_from"])
                v_until = p["valid_until"]
                is_active = (
                    p["superseded_by"] is None
                    and v_from <= ts
                    and (v_until is None or float(v_until) > ts)
                )
                if not is_active:
                    continue
            if cat_set is not None and str(p["category"]).lower() not in cat_set:
                continue
            if src_set is not None and str(p["source"]) not in src_set:
                continue
            eligible.add(did)

        return index.search(
            query=query,
            eligible_ids=eligible,
            query_vector=query_vector,
            limit=limit,
            expand_hops=1,
            now=ts,
        )

    def list_facts(
        self,
        *,
        caller_domain: str = "",
        include_all_domains: bool = False,
        visibility_tier: str | None = None,
        domain_scope: str | None = None,
        source: str | None = None,
        category: str | None = None,
        include_superseded: bool = False,
        limit: int = 50,
        offset: int = 0,
        now: float | None = None,
    ) -> dict[str, Any]:
        """List Self facts enforcing identical domain isolation as `recall`."""
        if not self._has_db():
            return {"items": [], "total": 0}
        self.initialize()
        ts = float(self._now() if now is None else now)
        where_sql, params = self._domain_where_clause(
            caller_domain=caller_domain, include_all_domains=include_all_domains
        )
        clauses = [where_sql]
        if visibility_tier:
            clauses.append("visibility_tier = ?")
            params.append(str(visibility_tier).strip())
        if domain_scope:
            clauses.append("domain_scope = ?")
            params.append(str(domain_scope).strip())
        if source:
            clauses.append("source = ?")
            params.append(str(source).strip())
        if category:
            clauses.append("category = ?")
            params.append(str(category).strip().lower())

        sql_where = " AND ".join(clauses)
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM self_facts WHERE {sql_where} ORDER BY updated_at DESC",
                tuple(params),
            ).fetchall()
            preloaded_ev = self._preload_evidence(conn)
            items: list[dict[str, Any]] = []
            for r in rows:
                fact, _ = self._decode_fact_row(r, ts=ts, preloaded_evidence=preloaded_ev)
                if not include_superseded and not fact["is_active"]:
                    continue
                items.append(fact)
        finally:
            conn.close()
        total = len(items)
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        return {"items": items[off : off + bounded], "total": total}

    def load_graph_facts(
        self,
        *,
        include_superseded: bool = False,
        limit: int = 2000,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Read-only export of Self facts across all domains with ephemeral unit `vector_np`.

        Never creates `self.sqlite3`, never mutates rows, and honors `limit` up to 5000.
        """
        if not self._has_db():
            return []
        ts = float(self._now() if now is None else now)
        bounded = max(1, min(int(limit), 5000))
        with self._lock:
            conn = self._connect(readonly=True)
            try:
                try:
                    if include_superseded:
                        rows = conn.execute(
                            "SELECT * FROM self_facts ORDER BY updated_at DESC"
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM self_facts WHERE superseded_by IS NULL "
                            "ORDER BY updated_at DESC"
                        ).fetchall()
                    preloaded_ev = self._preload_evidence(conn)
                except sqlite3.OperationalError:
                    return []
                items: list[dict[str, Any]] = []
                for r in rows:
                    fact, raw_vec = self._decode_fact_row(r, ts=ts, preloaded_evidence=preloaded_ev)
                    if not include_superseded and not fact["is_active"]:
                        continue
                    vec_np: np.ndarray | None = None
                    if fact.get("vector_kind") == "semantic" and raw_vec is not None:
                        arr = semantic_blob_to_numpy(raw_vec)
                        if arr is not None and bool(np.any(arr)):
                            arr64 = np.asarray(arr, dtype=np.float64)
                            if bool(np.all(np.isfinite(arr64))):
                                nrm = float(np.linalg.norm(arr64))
                                if math.isfinite(nrm) and nrm > 1e-8:
                                    vec_np = arr64 / nrm
                    fact["vector_np"] = vec_np
                    items.append(fact)
                    if len(items) >= bounded:
                        break
                return items
            finally:
                conn.close()

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        if not self._has_db():
            return {
                "self_events_count": 0,
                "self_facts_count": 0,
                "self_active_facts_count": 0,
                "self_personal_count": 0,
                "self_social_count": 0,
                "legacy_vector_count": 0,
            }
        self.initialize()
        ts = float(self._now() if now is None else now)
        conn = self._connect(readonly=True)
        try:
            events_cnt = int(conn.execute("SELECT COUNT(*) FROM self_events").fetchone()[0])
            facts_cnt = int(conn.execute("SELECT COUNT(*) FROM self_facts").fetchone()[0])
            active_where = (
                "superseded_by IS NULL AND valid_from <= ? "
                "AND (valid_until IS NULL OR valid_until > ?)"
            )
            active_cnt = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM self_facts WHERE {active_where}", (ts, ts)
                ).fetchone()[0]
            )
            personal_cnt = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM self_facts "
                    f"WHERE visibility_tier='self_personal' AND {active_where}",
                    (ts, ts),
                ).fetchone()[0]
            )
            social_cnt = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM self_facts "
                    f"WHERE visibility_tier='self_social' AND {active_where}",
                    (ts, ts),
                ).fetchone()[0]
            )
            legacy_vec_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM self_facts "
                    "WHERE vector_kind != 'semantic' AND superseded_by IS NULL"
                ).fetchone()[0]
            )
        finally:
            conn.close()
        return {
            "self_events_count": events_cnt,
            "self_facts_count": facts_cnt,
            "self_active_facts_count": active_cnt,
            "self_personal_count": personal_cnt,
            "self_social_count": social_cnt,
            "legacy_vector_count": legacy_vec_cnt,
        }

    def list_backfill_facts(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """List active Self facts missing semantic embeddings for isolated background backfill."""
        if not self._has_db():
            return []
        self.initialize()
        bounded = max(1, min(int(limit), 500))
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT id, visibility_tier, domain_scope, payload_blob "
                "FROM self_facts WHERE vector_kind != 'semantic' AND superseded_by IS NULL "
                "ORDER BY updated_at DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            jobs: list[dict[str, Any]] = []
            for r in rows:
                fid = str(r["id"])
                tier = str(r["visibility_tier"])
                dscope = str(r["domain_scope"])
                try:
                    data = self.vault.open(self._fact_aad(tier, dscope, fid), r["payload_blob"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                topic = str(data.get("topic") or "")
                text = str(data.get("text") or "")
                tags = list(data.get("tags") or [])
                entities = list(data.get("entities") or [])
                embed_text = build_self_embed_text(
                    self.s.embedding_model,
                    topic=topic,
                    text=text,
                    tags=tags,
                    entities=entities,
                )
                if embed_text:
                    jobs.append({"fact_id": fid, "topic": topic, "text": embed_text})
            return jobs
        finally:
            conn.close()

    def apply_backfill_facts(self, updates: Sequence[tuple[str, bytes | None]]) -> int:
        """Apply freshly computed E1 float16 vectors to `self_facts`."""
        valid = [
            (str(fid), bytes(blob))
            for fid, blob in updates
            if fid and is_semantic_blob(blob) and blob is not None
        ]
        if not valid:
            return 0
        self.initialize()
        updated = 0
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for fid, raw_vec in valid:
                    vblob = seal_vector_blob(self.vault, self._vec_aad(fid), raw_vec)
                    cur = conn.execute(
                        "UPDATE self_facts SET vector_blob=?, vector_kind='semantic' WHERE id=?",
                        (vblob, fid),
                    )
                    if cur.rowcount:
                        updated += 1
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if updated:
                self._index_cache.clear()
        return updated
