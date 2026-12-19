"""Zone 2 OwnerStore facade: physically isolated owner.sqlite3 with private ledger & shares."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..auth import sanitize_text
from ..config import Settings
from ..entities import EntityEvidence, EntityResolver, embedding_labels
from ..pipeline.embedder import build_titled_doc_text
from ..vault import Vault, is_semantic_blob, seal_vector_blob, try_open_vector_blob
from .owner_events import OwnerEventsMixin, _bump_cursor
from .owner_knowledge import OwnerKnowledgeMixin
from .owner_schema import OWNER_POST_MIGRATION_STATEMENTS, OWNER_SCHEMA_STATEMENTS
from .sqlite_util import ensure_private_db_file, open_sqlite

MAX_PENDING_OWNER_LEDGER = 100

# Trusted SQL identifiers and the corresponding Vault context prefixes.
_VECTOR_TARGETS = {
    "events": ("events", "owner:event_vec"),
    "episodes": ("episodes", "owner:episode_vec"),
    "facts": ("semantic_facts", "owner-memory:v"),
    "notebook": ("notebook_entries", "owner:notebook_vec"),
    "notes": ("notes_docs", "owner:note_vec"),
}


@dataclass(frozen=True, slots=True)
class BackfillJob:
    layer: str
    item_id: str
    text: str
    payload_blob: bytes


def sample_head_tail_text(
    text: str,
    *,
    max_chars: int = 1500,
    head_chars: int = 1000,
    tail_chars: int = 500,
) -> str:
    """Preserve opening context and closing conclusions when sampling long text."""
    raw = "" if text is None else str(text)
    limit = max(0, int(max_chars))
    if limit == 0:
        return ""
    if len(raw) <= limit:
        return raw
    h = max(0, int(head_chars))
    t = max(0, int(tail_chars))
    if h == 0 and t == 0:
        return raw[:limit]
    if t == 0:
        return raw[:h]
    if h == 0:
        return raw[-t:]
    return f"{raw[:h]}\n...\n{raw[-t:]}"


class OwnerStore(OwnerEventsMixin, OwnerKnowledgeMixin):
    """Zone 2 encrypted store (`owner.sqlite3`). NEVER opened by Zone 0/1 tokens."""

    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        *,
        db_path: Path | None = None,
        clock: Callable[[], float] = time.time,
        on_mutation: Callable[[str, str], None] | None = None,
    ) -> None:
        self.s = settings
        self.vault = vault
        self.entity_resolver = EntityResolver(settings)
        self.db_path = Path(db_path) if db_path is not None else settings.owner_db_path
        self._clock = clock
        self._mutation_cb = on_mutation
        self._lock = threading.RLock()
        self._initialized = False

    def _tz(self) -> Any:
        return self.s.tz

    def entity_evidence(
        self, ids: Sequence[str], *, conn: sqlite3.Connection | None = None
    ) -> dict[str, EntityEvidence]:
        """Read the cited, unformatted dialogues in one Zone 2 query."""
        if not ids:
            return {}
        if conn is None:
            with closing(self._connect(readonly=True)) as reader:
                return self.entity_evidence(ids, conn=reader)
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, source_client, payload_blob FROM events WHERE id IN ({placeholders})",
            tuple(ids),
        )
        result = {}
        for row in rows:
            eid = str(row["id"])
            data = self.vault.open(f"owner:event:{eid}", row["payload_blob"])
            dialogue = data.get("dialogue") or {}
            result[eid] = self.entity_resolver.evidence(
                str(row["source_client"]),
                str(dialogue.get("user", "")),
                str(dialogue.get("assistant", "")),
            )
        return result

    def _now(self) -> float:
        return float(self._clock())

    def _secrets(self) -> list[str]:
        return self.s.configured_secrets()

    def _on_mutation(self, layer: str, item_id: str) -> None:
        if self._mutation_cb is not None:
            self._mutation_cb(layer, item_id)

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        return open_sqlite(
            self.db_path,
            readonly=readonly,
            durable=self.s.sqlite_durable,
            root=self.s.memory_data_dir,
        )

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        """Idempotently add missing columns on pre-existing owner.sqlite3 databases."""
        for table in ("notebook_entries", "notes_docs"):
            cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if "vector_blob" not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN vector_blob BLOB")
            if "vector_kind" not in cols:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN vector_kind TEXT NOT NULL DEFAULT 'none'"
                )

    def _ensure_initialized(self) -> None:
        if self._initialized and self.db_path.exists():
            return
        with self._lock:
            if self._initialized and self.db_path.exists():
                return
            ensure_private_db_file(self.db_path, root=self.s.memory_data_dir)
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for stmt in OWNER_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                self._migrate_schema(conn)
                for stmt in OWNER_POST_MIGRATION_STATEMENTS:
                    conn.execute(stmt)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._initialized = True

    def initialize(self) -> None:
        self._ensure_initialized()

    def cursor(self) -> int:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()
            return int(row["value"]) if row else 0
        finally:
            conn.close()

    def get_embedding_spec(self) -> str | None:
        """Read the persisted ``model:dim:query_task`` embedding spec from ``meta_state``."""
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT value FROM meta_state WHERE key='embedding_spec'").fetchone()
            return str(row["value"]) if row is not None else None
        finally:
            conn.close()

    def set_embedding_spec(self, spec: str) -> None:
        """Persist the active ``model:dim:query_task`` embedding spec in ``meta_state``."""
        clean = str(spec or "").strip()
        if not clean:
            raise ValueError("embedding_spec must be non-empty")
        self._ensure_initialized()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR REPLACE INTO meta_state(key, value) VALUES ('embedding_spec', ?)",
                    (clean,),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Embedding Content-Hash Cache (Zero duplicate Vertex billing)
    # ------------------------------------------------------------------

    def get_cached_embedding(self, content_hash: str, *, model: str, dim: int) -> bytes | None:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT vector_blob FROM embedding_cache "
                "WHERE content_hash=? AND model=? AND dim=?",
                (content_hash, model, int(dim)),
            ).fetchone()
            if row is None:
                return None
            vec = try_open_vector_blob(
                self.vault, f"owner:emb_cache:{content_hash}", row["vector_blob"]
            )
            return vec if is_semantic_blob(vec) else None
        finally:
            conn.close()

    def put_cached_embedding(
        self, content_hash: str, *, model: str, dim: int, raw_vec: bytes
    ) -> None:
        if not is_semantic_blob(raw_vec):
            return
        self._ensure_initialized()
        now = self._now()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                vblob = seal_vector_blob(self.vault, f"owner:emb_cache:{content_hash}", raw_vec)
                conn.execute(
                    "INSERT OR REPLACE INTO embedding_cache("
                    "content_hash, model, dim, vector_blob, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (content_hash, model, int(dim), vblob, now),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Zone 2 Private Event Ledger (visibility='owner_private' ONLY)
    # ------------------------------------------------------------------

    def _decode_owner_ledger_row(self, row: sqlite3.Row, *, now: float) -> dict[str, Any]:
        body = self.vault.open(f"event-ledger:{row['id']}", row["body_blob"])
        if not isinstance(body, dict):
            body = {}
        expires_at = float(row["expires_at"])
        status = str(row["status"])
        if status == "pending" and expires_at <= now:
            status = "expired"
        return {
            "id": str(row["id"]),
            "dedupe_key": row["dedupe_key"],
            "source_module": str(row["source_module"]),
            "target_module": str(row["target_module"]),
            "event_type": str(row["event_type"]),
            "visibility": "owner_private",
            "status": status,
            "created_at": float(row["created_at"]),
            "due_at": float(row["due_at"]),
            "expires_at": expires_at,
            "updated_at": float(row["updated_at"]),
            "consumed_at": float(row["consumed_at"]) if row["consumed_at"] is not None else None,
            "consumed_by": str(row["consumed_by"] or ""),
            "summary": str(body.get("summary") or ""),
            "payload": body.get("payload") if isinstance(body.get("payload"), dict) else {},
        }

    def post_owner_ledger(
        self,
        *,
        source_module: str,
        event_type: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        target_module: str = "",
        dedupe_key: str | None = None,
        due_at: float | None = None,
        ttl_seconds: float = 3 * 86400.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        ts = float(self._now() if now is None else now)
        secrets = self._secrets()
        clean_src = sanitize_text(source_module, secrets, max_chars=64)
        clean_tgt = sanitize_text(target_module, secrets, max_chars=64)
        clean_type = sanitize_text(event_type, secrets, max_chars=64)
        clean_sum = sanitize_text(summary, secrets, max_chars=400)
        eff_due = ts if due_at is None else max(0.0, float(due_at))
        clamped_ttl = max(300.0, min(float(ttl_seconds), 14 * 86400.0))
        expires_at = min(ts + 30 * 86400.0, max(ts, eff_due) + clamped_ttl)
        norm_key: str | None = None
        if dedupe_key and dedupe_key.strip():
            rk = sanitize_text(dedupe_key, secrets, max_chars=128)
            if rk:
                prefix = f"{clean_src}:"
                norm_key = rk if rk.startswith(prefix) else f"{prefix}{rk}"[:128]
        clean_payload = dict(payload or {})

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE owner_ledger SET status='expired', updated_at=? "
                    "WHERE status='pending' AND expires_at<=?",
                    (ts, ts),
                )
                existing = (
                    conn.execute(
                        "SELECT id, created_at, status FROM owner_ledger WHERE dedupe_key=?",
                        (norm_key,),
                    ).fetchone()
                    if norm_key
                    else None
                )
                if existing is not None:
                    row_id = str(existing["id"])
                    created_at = (
                        float(existing["created_at"]) if existing["status"] == "pending" else ts
                    )
                    blob = self.vault.seal(
                        f"event-ledger:{row_id}", {"summary": clean_sum, "payload": clean_payload}
                    )
                    conn.execute(
                        "UPDATE owner_ledger SET source_module=?, target_module=?, event_type=?, "
                        "status='pending', created_at=?, due_at=?, expires_at=?, updated_at=?, "
                        "consumed_at=NULL, consumed_by='', body_blob=? WHERE id=?",
                        (
                            clean_src,
                            clean_tgt,
                            clean_type,
                            created_at,
                            eff_due,
                            expires_at,
                            ts,
                            blob,
                            row_id,
                        ),
                    )
                else:
                    row_id = uuid.uuid4().hex
                    created_at = ts
                    blob = self.vault.seal(
                        f"event-ledger:{row_id}", {"summary": clean_sum, "payload": clean_payload}
                    )
                    conn.execute(
                        "INSERT INTO owner_ledger("
                        "id, dedupe_key, source_module, target_module, event_type, "
                        "visibility, status, created_at, due_at, expires_at, updated_at, "
                        "consumed_at, consumed_by, body_blob"
                        ") VALUES (?,?,?,?,?,'owner_private','pending',?,?,?,?,NULL,'',?)",
                        (
                            row_id,
                            norm_key,
                            clean_src,
                            clean_tgt,
                            clean_type,
                            created_at,
                            eff_due,
                            expires_at,
                            ts,
                            blob,
                        ),
                    )
                excess = (
                    int(
                        conn.execute(
                            "SELECT COUNT(*) FROM owner_ledger WHERE status='pending'"
                        ).fetchone()[0]
                    )
                    - MAX_PENDING_OWNER_LEDGER
                )
                if excess > 0:
                    conn.execute(
                        "UPDATE owner_ledger SET status='expired', updated_at=? WHERE id IN ("
                        "SELECT id FROM owner_ledger WHERE status='pending' AND id!=? "
                        "ORDER BY updated_at ASC LIMIT ?)",
                        (ts, row_id, excess),
                    )
                _bump_cursor(conn)
                row = conn.execute("SELECT * FROM owner_ledger WHERE id=?", (row_id,)).fetchone()
                out = self._decode_owner_ledger_row(row, now=ts)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return out

    def read_owner_ledger(
        self,
        *,
        source_module: str | None = None,
        target_module: str | None = None,
        event_type: str | None = None,
        only_due: bool = False,
        include_settled: bool = False,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_initialized()
        ts = float(self._now() if now is None else now)
        clauses: list[str] = []
        params: list[Any] = []
        if not include_settled:
            clauses.append("status='pending' AND expires_at>?")
            params.append(ts)
        if only_due:
            clauses.append("due_at<=?")
            params.append(ts)
        if source_module:
            clauses.append("source_module=?")
            params.append(source_module)
        if target_module:
            clauses.append("target_module=?")
            params.append(target_module)
        if event_type:
            clauses.append("event_type=?")
            params.append(event_type)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM owner_ledger {where} ORDER BY due_at ASC, created_at ASC LIMIT ?",
                (*params, max(1, min(int(limit), 200))),
            ).fetchall()
            return [self._decode_owner_ledger_row(r, now=ts) for r in rows]
        finally:
            conn.close()

    def consume_owner_ledger(
        self,
        id_or_key: str,
        *,
        consumer: str = "",
        allowed_sources: set[str] | None = None,
        now: float | None = None,
    ) -> bool:
        self._ensure_initialized()
        ts = float(self._now() if now is None else now)
        target = id_or_key.strip()
        if not target:
            return False
        cand_keys = [target]
        if consumer and not target.startswith(f"{consumer}:"):
            cand_keys.append(f"{consumer}:{target}")
        if allowed_sources:
            for s in sorted(allowed_sources):
                pref = f"{s}:{target}"
                if pref not in cand_keys:
                    cand_keys.append(pref)
        ph = ",".join("?" for _ in cand_keys)
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    f"SELECT id, source_module, status, expires_at FROM owner_ledger "
                    f"WHERE id=? OR dedupe_key IN ({ph}) LIMIT 1",
                    (target, *cand_keys),
                ).fetchone()
                if row is None or row["status"] != "pending" or float(row["expires_at"]) <= ts:
                    conn.execute("COMMIT")
                    return False
                if allowed_sources is not None and str(row["source_module"]) not in allowed_sources:
                    conn.execute("COMMIT")
                    return False
                conn.execute(
                    "UPDATE owner_ledger SET status='consumed', consumed_at=?, "
                    "consumed_by=?, updated_at=? WHERE id=?",
                    (ts, consumer[:64], ts, row["id"]),
                )
                _bump_cursor(conn)
                conn.execute("COMMIT")
                return True
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Zone 2 Owner Pending Shares (is_owner=1 ONLY)
    # ------------------------------------------------------------------

    def upsert_owner_share(
        self,
        *,
        share_id: str | None = None,
        dedupe_key: str | None = None,
        target_scope: str,
        score: float = 0.0,
        novelty: float = 0.5,
        expires_at: float,
        topic_key: str = "",
        source_event_id: str = "",
        payload: dict[str, Any],
        created_at: float | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        now = float(self._now() if created_at is None else created_at)
        sid = (share_id or "").strip() or f"sh_{uuid.uuid4().hex[:20]}"
        dk = (dedupe_key or "").strip() or None
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if dk:
                    ex = conn.execute(
                        "SELECT id FROM owner_pending_shares WHERE dedupe_key=?", (dk,)
                    ).fetchone()
                    if ex is not None:
                        sid = str(ex["id"])
                blob = self.vault.seal(f"share-resonance:{target_scope}:{sid}", payload)
                conn.execute(
                    "INSERT INTO owner_pending_shares("
                    "id, dedupe_key, target_scope, is_owner, status, score, novelty, created_at, "
                    "expires_at, delivered_at, topic_key, source_event_id, payload_blob"
                    ") VALUES (?,?,?,1,'pending',?,?,?,?,NULL,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    "status='pending', score=excluded.score, novelty=excluded.novelty, "
                    "expires_at=excluded.expires_at, topic_key=excluded.topic_key, "
                    "source_event_id=excluded.source_event_id, payload_blob=excluded.payload_blob",
                    (
                        sid,
                        dk,
                        target_scope,
                        float(score),
                        float(novelty),
                        now,
                        float(expires_at),
                        topic_key,
                        source_event_id,
                        blob,
                    ),
                )
                _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"id": sid, "status": "pending", "is_owner": True}

    def list_owner_shares(
        self,
        *,
        target_scope: str | None = None,
        status: str = "pending",
        source_event_ids: list[str] | None = None,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_initialized()
        ts = float(self._now() if now is None else now)
        clauses: list[str] = []
        params: list[Any] = []
        if target_scope:
            clauses.append("target_scope=?")
            params.append(target_scope)
        if status and status != "all":
            clauses.append("status=?")
            params.append(status)
            if status == "pending":
                clauses.append("expires_at>?")
                params.append(ts)
        if source_event_ids:
            ph = ",".join("?" for _ in source_event_ids)
            clauses.append(f"source_event_id IN ({ph})")
            params.extend(source_event_ids)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM owner_pending_shares {where} "
                "ORDER BY score DESC, created_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 100))),
            ).fetchall()
            out = []
            for r in rows:
                sid = str(r["id"])
                scope = str(r["target_scope"])
                data = self.vault.open(f"share-resonance:{scope}:{sid}", r["payload_blob"])
                out.append(
                    {
                        "id": sid,
                        "dedupe_key": r["dedupe_key"],
                        "target_scope": scope,
                        "is_owner": True,
                        "status": str(r["status"]),
                        "score": float(r["score"]),
                        "novelty": float(r["novelty"]),
                        "created_at": float(r["created_at"]),
                        "expires_at": float(r["expires_at"]),
                        "delivered_at": float(r["delivered_at"])
                        if r["delivered_at"] is not None
                        else None,
                        "topic_key": str(r["topic_key"]),
                        "source_event_id": str(r["source_event_id"]),
                        **({k: v for k, v in data.items()} if isinstance(data, dict) else {}),
                    }
                )
            return out
        finally:
            conn.close()

    def update_owner_share_status(
        self, share_id: str, *, status: str, delivered_at: float | None = None
    ) -> bool:
        self._ensure_initialized()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE owner_pending_shares SET status=?, "
                    "delivered_at=COALESCE(?, delivered_at) WHERE id=?",
                    (status, delivered_at, share_id),
                )
                if cur.rowcount:
                    _bump_cursor(conn)
                conn.execute("COMMIT")
                return int(cur.rowcount or 0) > 0
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_owner_engagement(self, target_scope: str) -> dict[str, Any]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT * FROM owner_share_engagement WHERE target_scope=?", (target_scope,)
            ).fetchone()
            if row is None:
                return {
                    "target_scope": target_scope,
                    "is_owner": True,
                    "last_shared_at": 0.0,
                    "last_engaged_at": 0.0,
                    "streak": 0,
                    "ignore_streak": 0,
                    "boost": 0.0,
                    "updated_at": 0.0,
                }
            return {
                "target_scope": str(row["target_scope"]),
                "is_owner": True,
                "last_shared_at": float(row["last_shared_at"]),
                "last_engaged_at": float(row["last_engaged_at"]),
                "streak": int(row["streak"]),
                "ignore_streak": int(row["ignore_streak"]),
                "boost": float(row["boost"]),
                "updated_at": float(row["updated_at"]),
            }
        finally:
            conn.close()

    def update_owner_engagement(
        self,
        target_scope: str,
        *,
        action: str,
        boost_step: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        ts = float(self._now() if now is None else now)
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM owner_share_engagement WHERE target_scope=?",
                    (target_scope,),
                ).fetchone()
                if row is None:
                    last_shared = 0.0
                    last_engaged = 0.0
                    streak = 0
                    ignore_streak = 0
                    boost = 0.0
                else:
                    last_shared = float(row["last_shared_at"])
                    last_engaged = float(row["last_engaged_at"])
                    streak = int(row["streak"])
                    ignore_streak = int(row["ignore_streak"])
                    boost = float(row["boost"])
                if action == "shared":
                    last_shared = ts
                elif action == "engaged":
                    last_engaged = ts
                    streak += 1
                    ignore_streak = 0
                    boost = min(0.15, boost + (0.05 if boost_step is None else float(boost_step)))
                elif action == "ignored":
                    streak = 0
                    ignore_streak += 1
                    boost = max(-0.20, boost - (0.06 if boost_step is None else float(boost_step)))
                conn.execute(
                    "INSERT INTO owner_share_engagement("
                    "target_scope, last_shared_at, last_engaged_at, streak, "
                    "ignore_streak, boost, updated_at"
                    ") VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(target_scope) DO UPDATE SET "
                    "last_shared_at=excluded.last_shared_at, "
                    "last_engaged_at=excluded.last_engaged_at, "
                    "streak=excluded.streak, ignore_streak=excluded.ignore_streak, "
                    "boost=excluded.boost, updated_at=excluded.updated_at",
                    (target_scope, last_shared, last_engaged, streak, ignore_streak, boost, ts),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {
            "target_scope": target_scope,
            "is_owner": True,
            "last_shared_at": last_shared,
            "last_engaged_at": last_engaged,
            "streak": streak,
            "ignore_streak": ignore_streak,
            "boost": boost,
            "updated_at": ts,
        }

    def import_owner_engagement_row(
        self,
        *,
        target_scope: str,
        last_shared_at: float,
        last_engaged_at: float,
        streak: int,
        ignore_streak: int,
        boost: float,
        updated_at: float,
    ) -> None:
        self._ensure_initialized()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO owner_share_engagement("
                    "target_scope, last_shared_at, last_engaged_at, streak, "
                    "ignore_streak, boost, updated_at"
                    ") VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(target_scope) DO UPDATE SET "
                    "last_shared_at=excluded.last_shared_at, "
                    "last_engaged_at=excluded.last_engaged_at, "
                    "streak=excluded.streak, ignore_streak=excluded.ignore_streak, "
                    "boost=excluded.boost, updated_at=excluded.updated_at",
                    (
                        target_scope,
                        float(last_shared_at),
                        float(last_engaged_at),
                        int(streak),
                        int(ignore_streak),
                        float(boost),
                        float(updated_at),
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Stats & Backfill Candidate Selection
    # ------------------------------------------------------------------

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        self._ensure_initialized()
        ts = float(self._now() if now is None else now)
        conn = self._connect(readonly=True)
        try:
            ev_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN archive_state='active' THEN 1 ELSE 0 END), 0) AS active, "
                "COALESCE(SUM(CASE WHEN archive_state='summarized' "
                "THEN 1 ELSE 0 END), 0) AS summarized, "
                "COALESCE(SUM(CASE WHEN archive_state='archived' "
                "THEN 1 ELSE 0 END), 0) AS archived, "
                "COALESCE(SUM(CASE WHEN vector_kind='semantic' THEN 1 ELSE 0 END), 0) AS sem "
                "FROM events"
            ).fetchone()
            ep_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN vector_kind='semantic' THEN 1 ELSE 0 END), 0) AS sem "
                "FROM episodes"
            ).fetchone()
            fact_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN superseded_by IS NULL AND valid_from<=? "
                "AND (valid_until IS NULL OR valid_until>?) THEN 1 ELSE 0 END), 0) AS active, "
                "COALESCE(SUM(CASE WHEN superseded_by IS NOT NULL "
                "THEN 1 ELSE 0 END), 0) AS superseded, "
                "COALESCE(SUM(CASE WHEN vector_kind='semantic' THEN 1 ELSE 0 END), 0) AS sem "
                "FROM semantic_facts",
                (ts, ts),
            ).fetchone()
            ent_cnt = int(conn.execute("SELECT COUNT(*) FROM fact_entities").fetchone()[0])
            link_cnt = int(conn.execute("SELECT COUNT(*) FROM fact_links").fetchone()[0])
            nb_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN vector_kind='semantic' THEN 1 ELSE 0 END), 0) AS sem "
                "FROM notebook_entries"
            ).fetchone()
            notes_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN vector_kind='semantic' THEN 1 ELSE 0 END), 0) AS sem "
                "FROM notes_docs"
            ).fetchone()
            nb_cnt = int(nb_row["total"] or 0)
            notes_cnt = int(notes_row["total"] or 0)
            cursor = int(
                conn.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()["value"]
            )
        finally:
            conn.close()

        ev_total = int(ev_row["total"] or 0)
        ev_active = int(ev_row["active"] or 0)
        ep_total = int(ep_row["total"] or 0)
        fact_total = int(fact_row["total"] or 0)
        return {
            "cursor": cursor,
            "events_total": ev_total,
            "events_active": ev_active,
            "events_summarized": int(ev_row["summarized"] or 0),
            "events_archived": int(ev_row["archived"] or 0),
            "episodes_count": ep_total,
            "total_entries": fact_total,
            "active_entries": int(fact_row["active"] or 0),
            "superseded_entries": int(fact_row["superseded"] or 0),
            "semantic_entries": int(fact_row["sem"] or 0),
            "entities_count": ent_cnt,
            "links_count": link_cnt,
            "notebook_entries": nb_cnt,
            "notes_docs": notes_cnt,
            "vector_coverage": {
                "events": round(int(ev_row["sem"] or 0) / ev_total, 4) if ev_total else 1.0,
                "episodes": round(int(ep_row["sem"] or 0) / ep_total, 4) if ep_total else 1.0,
                "facts": round(int(fact_row["sem"] or 0) / fact_total, 4) if fact_total else 1.0,
                "notebook": round(int(nb_row["sem"] or 0) / nb_cnt, 4) if nb_cnt else 1.0,
                "notes": round(int(notes_row["sem"] or 0) / notes_cnt, 4) if notes_cnt else 1.0,
            },
            "archive_threshold": self.s.archive_threshold,
            "archive_batch_size": self.s.archive_batch_size,
            "archive_pending_count": max(
                0,
                (ev_active - (self.s.archive_threshold - self.s.archive_batch_size))
                // self.s.archive_batch_size,
            )
            if ev_active >= self.s.archive_threshold
            else 0,
        }

    def format_notebook_embed_text(self, data: dict[str, Any]) -> str:
        body = " ".join(
            p
            for p in (
                " ".join(str(t) for t in (data.get("tags") or ())).strip(),
                str(data.get("content") or "").strip(),
            )
            if p
        )
        return build_titled_doc_text(
            self.s.embedding_model,
            str(data.get("title") or "").strip(),
            body,
            max_chars=12000,
        )

    def format_note_embed_text(self, slug: str, category: str, data: dict[str, Any]) -> str:
        body = " ".join(
            p
            for p in (
                str(category or "").strip(),
                " ".join(str(t) for t in (data.get("tags") or ())).strip(),
                str(data.get("content") or "").strip(),
            )
            if p
        )
        return build_titled_doc_text(
            self.s.embedding_model,
            str(data.get("title") or slug or "").strip(),
            body,
            max_chars=12000,
        )

    def format_fact_embed_text(self, data: dict[str, Any]) -> str:
        explicit = embedding_labels(data.get("entities") or [], data.get("entity_origins") or {})
        body = " ".join(
            p
            for p in (
                str(data.get("text") or "").strip(),
                " ".join(str(t) for t in (data.get("tags") or ())).strip(),
                " ".join(explicit).strip(),
            )
            if p
        )
        return build_titled_doc_text(
            self.s.embedding_model,
            str(data.get("topic") or "").strip(),
            body,
            max_chars=12000,
        )

    def format_episode_embed_text(self, period: str, data: dict[str, Any]) -> str:
        body = " ".join(
            p
            for p in (
                " ".join(str(t) for t in (data.get("tags") or ())).strip(),
                str(data.get("overview") or "").strip(),
                " ".join(str(b) for b in (data.get("bullets") or ())).strip(),
            )
            if p
        )
        return build_titled_doc_text(
            self.s.embedding_model,
            str(period or "").strip(),
            body,
            max_chars=12000,
        )

    def format_event_embed_text(self, data: dict[str, Any]) -> str:
        dlg = data.get("dialogue") or {}
        u_part = sample_head_tail_text(
            str(dlg.get("user", "")), max_chars=6000, head_chars=3600, tail_chars=2400
        )
        a_part = sample_head_tail_text(
            str(dlg.get("assistant", "")), max_chars=6000, head_chars=3600, tail_chars=2400
        )
        body = f"{u_part} {a_part}".strip()
        return build_titled_doc_text(
            self.s.embedding_model,
            str(data.get("tag") or "").strip(),
            body,
            max_chars=12400,
        )

    def select_backfill_candidates(self, *, limit: int = 32) -> list[tuple[str, str, str]]:
        """Return the compact projection used by status and diagnostic callers."""
        return [(j.layer, j.item_id, j.text) for j in self.select_backfill_jobs(limit=limit)]

    def select_backfill_jobs(self, *, limit: int = 32) -> list[BackfillJob]:
        """Select the text and its encrypted revision in the same SQLite row."""
        self._ensure_initialized()
        if limit <= 0:
            return []
        out: list[BackfillJob] = []
        conn = self._connect(readonly=True)
        try:
            for r in conn.execute(
                "SELECT id, payload_blob FROM notebook_entries WHERE vector_kind!='semantic' "
                "ORDER BY pinned DESC, sort_order ASC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall():
                data = self.vault.open(f"owner:notebook:{r['id']}", r["payload_blob"])
                txt = self.format_notebook_embed_text(data)
                if txt:
                    out.append(BackfillJob("notebook", str(r["id"]), txt, r["payload_blob"]))
                if len(out) >= limit:
                    return out

            rem = limit - len(out)
            for r in conn.execute(
                "SELECT id, slug, category, payload_blob FROM notes_docs "
                "WHERE vector_kind!='semantic' ORDER BY updated_at DESC LIMIT ?",
                (rem,),
            ).fetchall():
                data = self.vault.open(f"owner:note:{r['id']}", r["payload_blob"])
                txt = self.format_note_embed_text(
                    str(r["slug"] or ""), str(r["category"] or ""), data
                )
                if txt:
                    out.append(BackfillJob("notes", str(r["id"]), txt, r["payload_blob"]))
                if len(out) >= limit:
                    return out

            rem = limit - len(out)
            for r in conn.execute(
                "SELECT id, payload_blob FROM semantic_facts "
                "WHERE superseded_by IS NULL AND vector_kind!='semantic' "
                "ORDER BY updated_at DESC LIMIT ?",
                (rem,),
            ).fetchall():
                data = self.vault.open(f"owner-memory:e:{r['id']}", r["payload_blob"])
                txt = self.format_fact_embed_text(data)
                if txt:
                    out.append(BackfillJob("facts", str(r["id"]), txt, r["payload_blob"]))
                if len(out) >= limit:
                    return out

            rem = limit - len(out)
            for r in conn.execute(
                "SELECT id, period, payload_blob FROM episodes WHERE vector_kind!='semantic' "
                "ORDER BY end_ts DESC LIMIT ?",
                (rem if self.s.episodes_enabled else 0,),
            ).fetchall():
                data = self.vault.open(f"owner:episode:{r['id']}", r["payload_blob"])
                txt = self.format_episode_embed_text(str(r["period"] or ""), data)
                if txt:
                    out.append(BackfillJob("episodes", str(r["id"]), txt, r["payload_blob"]))
                if len(out) >= limit:
                    return out

            rem = limit - len(out)
            for r in conn.execute(
                "SELECT id, payload_blob FROM events WHERE vector_kind!='semantic' "
                "ORDER BY seq DESC LIMIT ?",
                (rem,),
            ).fetchall():
                data = self.vault.open(f"owner:event:{r['id']}", r["payload_blob"])
                txt = self.format_event_embed_text(data)
                if txt:
                    out.append(BackfillJob("events", str(r["id"]), txt, r["payload_blob"]))
                if len(out) >= limit:
                    return out
        finally:
            conn.close()
        return out

    def apply_backfill(self, jobs: Sequence[BackfillJob], vectors: Sequence[bytes | None]) -> int:
        return self._write_vectors(
            (job.layer, job.item_id, vec, job.payload_blob)
            for job, vec in zip(jobs, vectors, strict=True)
            if vec is not None
        )

    def _write_vectors(self, updates: Iterable[tuple[str, str, bytes, bytes | None]]) -> int:
        """Commit a batch together. Background writes must still match their source row."""
        self._ensure_initialized()
        changed: list[tuple[str, str]] = []
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for layer, item_id, raw_vec, expected in updates:
                    if not is_semantic_blob(raw_vec) or not item_id:
                        continue
                    table, prefix = _VECTOR_TARGETS[layer]
                    if layer == "notes" and expected is None:
                        row = conn.execute(
                            "SELECT id FROM notes_docs WHERE id=? OR slug=? "
                            "ORDER BY (id=?) DESC LIMIT 1",
                            (item_id, item_id, item_id),
                        ).fetchone()
                        if row is None:
                            continue
                        item_id = str(row["id"])
                    sealed = seal_vector_blob(self.vault, f"{prefix}:{item_id}", raw_vec)
                    sql = f"UPDATE {table} SET vector_blob=?, vector_kind='semantic' WHERE id=?"
                    params: list[Any] = [sealed, item_id]
                    if expected is not None:
                        # Every content or metadata edit re-seals the payload, even when the
                        # timestamp and body hash stay the same. A stale job remains eligible
                        # for the next pass unless another worker already filled the vector.
                        sql += " AND payload_blob=? AND vector_kind!='semantic'"
                        params.append(expected)
                        if layer == "facts":
                            sql += " AND superseded_by IS NULL"
                    if conn.execute(sql, params).rowcount > 0:
                        _bump_cursor(conn)
                        changed.append((layer, item_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()
        for layer, item_id in changed:
            self._on_mutation(layer, item_id)
        return len(changed)

    def update_notebook_vector(self, entry_id: str, raw_vec: bytes) -> bool:
        return bool(self._write_vectors([("notebook", (entry_id or "").strip(), raw_vec, None)]))

    def update_note_vector(self, doc_id_or_slug: str, raw_vec: bytes) -> bool:
        return bool(self._write_vectors([("notes", (doc_id_or_slug or "").strip(), raw_vec, None)]))

    def update_fact_vector(self, fact_id: str, raw_vec: bytes) -> bool:
        return bool(self._write_vectors([("facts", fact_id, raw_vec, None)]))

    def update_event_vector(self, event_id: str, raw_vec: bytes) -> bool:
        return bool(self._write_vectors([("events", event_id, raw_vec, None)]))

    def update_episode_vector(self, episode_id: str, raw_vec: bytes) -> bool:
        return bool(self._write_vectors([("episodes", episode_id, raw_vec, None)]))

    def content_hash(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
