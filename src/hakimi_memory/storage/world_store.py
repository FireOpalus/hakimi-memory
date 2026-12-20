"""Zone 0 public world store (world.sqlite3): public ledger, interactions, group shares, events.

Physical isolation invariant:
- NEVER contains owner_private ledger rows (enforced via CHECK(visibility = 'public')).
- NEVER contains is_owner=1 pending shares (enforced via CHECK(is_owner = 0)).
- Every write passes through the taint & credential hygiene sanitizer.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..auth import ApiError, sanitize_text
from ..config import Settings
from ..pipeline.embedder import build_titled_doc_text
from ..vault import (
    Vault,
    hash_vector_192,
    is_semantic_blob,
    seal_vector_blob,
    try_open_vector_blob,
)
from .fact_index_core import FactIndexDoc, HybridFactIndex, scrub_public_projection
from .sqlite_util import db_fingerprint, ensure_private_db_file, open_sqlite

MAX_PENDING_PUBLIC_LEDGER = 100
PUBLIC_INTERACTIONS_TTL = 43200.0
PUBLIC_INTERACTIONS_LIMIT = 500

WORLD_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS event_ledger (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        source_module TEXT NOT NULL,
        target_module TEXT NOT NULL DEFAULT '',
        event_type TEXT NOT NULL,
        visibility TEXT NOT NULL DEFAULT 'public' CHECK(visibility = 'public'),
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'consumed', 'expired')),
        created_at REAL NOT NULL,
        due_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        consumed_at REAL,
        consumed_by TEXT NOT NULL DEFAULT '',
        body_blob BLOB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_world_ledger_active "
    "ON event_ledger(status, due_at, expires_at)",
    """
    CREATE TABLE IF NOT EXISTS public_interactions (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        created REAL NOT NULL,
        payload BLOB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_public_interactions_created ON public_interactions(created)",
    """
    CREATE TABLE IF NOT EXISTS public_session_epochs (
        scope TEXT PRIMARY KEY,
        epoch INTEGER NOT NULL CHECK(epoch >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_shares (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        target_scope TEXT NOT NULL,
        is_owner INTEGER NOT NULL DEFAULT 0 CHECK(is_owner = 0),
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'delivered', 'expired', 'dismissed')),
        score REAL NOT NULL DEFAULT 0.0,
        novelty REAL NOT NULL DEFAULT 0.5,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        delivered_at REAL,
        topic_key TEXT NOT NULL DEFAULT '',
        source_event_id TEXT NOT NULL DEFAULT '',
        payload_blob BLOB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_world_shares_scope_status "
    "ON pending_shares(target_scope, status, expires_at, score DESC)",
    """
    CREATE TABLE IF NOT EXISTS share_engagement (
        target_scope TEXT PRIMARY KEY,
        last_shared_at REAL NOT NULL DEFAULT 0.0,
        last_engaged_at REAL NOT NULL DEFAULT 0.0,
        streak INTEGER NOT NULL DEFAULT 0,
        ignore_streak INTEGER NOT NULL DEFAULT 0,
        boost REAL NOT NULL DEFAULT 0.0,
        updated_at REAL NOT NULL DEFAULT 0.0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS world_events (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        source TEXT NOT NULL,
        event_type TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        payload_blob BLOB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_world_events_created ON world_events(created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS public_experiences (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        lineage_id TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        topic_digest TEXT NOT NULL,
        payload_blob BLOB NOT NULL,
        vector_blob BLOB NOT NULL,
        vector_kind TEXT NOT NULL DEFAULT 'legacy_hash',
        heat INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_world_pubexp_updated ON public_experiences(updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_world_pubexp_vkind "
    "ON public_experiences(vector_kind, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_world_pubexp_lineage ON public_experiences(lineage_id)",
)


def _sanitize_payload_dict(raw: dict[str, Any] | None, secrets: list[str]) -> dict[str, Any]:
    if not raw:
        return {}
    out: dict[str, Any] = {}
    for k, v in list(raw.items())[:24]:
        ck = sanitize_text(str(k), secrets, max_chars=48, reject_on_secret=True)
        if not ck:
            continue
        if isinstance(v, str):
            out[ck] = sanitize_text(v, secrets, max_chars=240, reject_on_secret=True)
        elif v is None or isinstance(v, bool | int | float):
            out[ck] = v
        elif isinstance(v, list | tuple):
            out[ck] = [
                sanitize_text(str(item), secrets, max_chars=120, reject_on_secret=True)
                if isinstance(item, str)
                else item
                for item in list(v)[:16]
            ]
        elif isinstance(v, dict):
            out[ck] = _sanitize_payload_dict(v, secrets)
        else:
            out[ck] = sanitize_text(str(v), secrets, max_chars=120, reject_on_secret=True)
    return out


class WorldStore:
    """Zone 0 public world SQLite store (`world.sqlite3`). Strictly zero owner_private data."""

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
        self.db_path = Path(db_path) if db_path is not None else settings.world_db_path
        self._clock = clock
        self._lock = threading.RLock()
        self._initialized = False
        self._pubexp_index_fp: tuple[int, ...] | None = None
        self._pubexp_index: HybridFactIndex | None = None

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
                for stmt in WORLD_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._initialized = True

    # ------------------------------------------------------------------
    # Public Event Ledger (visibility='public' ONLY)
    # ------------------------------------------------------------------

    def _decode_ledger_row(self, row: sqlite3.Row, *, now: float) -> dict[str, Any]:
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
            "visibility": "public",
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

    def post_ledger(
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
        self.initialize()
        ts = float(self._now() if now is None else now)
        secrets = self._secrets()
        clean_src = sanitize_text(source_module, secrets, max_chars=64, reject_on_secret=True)
        clean_tgt = sanitize_text(target_module, secrets, max_chars=64, reject_on_secret=True)
        clean_type = sanitize_text(event_type, secrets, max_chars=64, reject_on_secret=True)
        clean_sum = sanitize_text(summary, secrets, max_chars=400, reject_on_secret=True)
        if not clean_src or not clean_type or not clean_sum:
            raise ApiError(
                422, "validation_error", "Ledger source_module, event_type, and summary required."
            )
        clean_payload = _sanitize_payload_dict(payload, secrets)
        if len(json.dumps(clean_payload, ensure_ascii=False, separators=(",", ":"))) > 2048:
            raise ApiError(422, "validation_error", "Ledger payload too large.")

        norm_key: str | None = None
        if dedupe_key and dedupe_key.strip():
            rk = sanitize_text(dedupe_key, secrets, max_chars=128, reject_on_secret=True)
            if rk:
                prefix = f"{clean_src}:"
                norm_key = rk if rk.startswith(prefix) else f"{prefix}{rk}"[:128]

        eff_due = ts if due_at is None else max(0.0, float(due_at))
        clamped_ttl = max(300.0, min(float(ttl_seconds), 14 * 86400.0))
        expires_at = min(ts + 30 * 86400.0, max(ts, eff_due) + clamped_ttl)

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE event_ledger SET status='expired', updated_at=? "
                    "WHERE status='pending' AND expires_at<=?",
                    (ts, ts),
                )
                existing = (
                    conn.execute(
                        "SELECT id, created_at, status FROM event_ledger WHERE dedupe_key=?",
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
                        "UPDATE event_ledger SET source_module=?, target_module=?, event_type=?, "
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
                        "INSERT INTO event_ledger("
                        "id, dedupe_key, source_module, target_module, event_type, "
                        "visibility, status, created_at, due_at, expires_at, updated_at, "
                        "consumed_at, consumed_by, body_blob"
                        ") VALUES (?,?,?,?,?,'public','pending',?,?,?,?,NULL,'',?)",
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
                            "SELECT COUNT(*) FROM event_ledger WHERE status='pending'"
                        ).fetchone()[0]
                    )
                    - MAX_PENDING_PUBLIC_LEDGER
                )
                if excess > 0:
                    conn.execute(
                        "UPDATE event_ledger SET status='expired', updated_at=? WHERE id IN ("
                        "SELECT id FROM event_ledger WHERE status='pending' AND id!=? "
                        "ORDER BY updated_at ASC LIMIT ?)",
                        (ts, row_id, excess),
                    )
                row = conn.execute("SELECT * FROM event_ledger WHERE id=?", (row_id,)).fetchone()
                out = self._decode_ledger_row(row, now=ts)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return out

    def read_ledger(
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
        self.initialize()
        ts = float(self._now() if now is None else now)
        clauses: list[str] = ["visibility='public'"]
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
        where = "WHERE " + " AND ".join(clauses)
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM event_ledger {where} "
                "ORDER BY CASE WHEN status='pending' AND expires_at>? THEN 0 ELSE 1 END, "
                "CASE WHEN due_at<=? THEN 0 ELSE 1 END, due_at ASC, created_at ASC LIMIT ?",
                (*params, ts, ts, max(1, min(int(limit), 200))),
            ).fetchall()
            return [self._decode_ledger_row(r, now=ts) for r in rows]
        finally:
            conn.close()

    def consume_ledger(
        self,
        id_or_key: str,
        *,
        consumer: str = "",
        allowed_sources: set[str] | None = None,
        now: float | None = None,
    ) -> bool:
        self.initialize()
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
                    f"SELECT id, source_module, status, expires_at FROM event_ledger "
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
                    "UPDATE event_ledger SET status='consumed', consumed_at=?, "
                    "consumed_by=?, updated_at=? WHERE id=?",
                    (ts, consumer[:64], ts, row["id"]),
                )
                conn.execute("COMMIT")
                return True
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Public Interactions (atomic epoch guard + 12h/500 prune)
    # ------------------------------------------------------------------

    def record_public_interaction(
        self,
        *,
        reply_id: str,
        scope: str,
        expected_epoch: int,
        group_name: str,
        platform: str,
        bot_id: str,
        speakers: list[dict[str, Any]],
        bot_reply: str,
        message: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> bool:
        self.initialize()
        ts = float(self._now() if created_at is None else created_at)
        secrets = self._secrets()
        clean_reply = sanitize_text(bot_reply, secrets, max_chars=400, reject_on_secret=True)
        clean_group = sanitize_text(group_name, secrets, max_chars=120, reject_on_secret=True)
        clean_speakers = []
        for sp in speakers[:8]:
            if isinstance(sp, dict):
                clean_speakers.append(
                    {
                        "nickname": sanitize_text(
                            str(sp.get("nickname") or ""), secrets, max_chars=64
                        ),
                        "platform": str(sp.get("platform") or platform)[:48],
                        "user_id": str(sp.get("user_id") or "")[:64],
                        "excerpt": sanitize_text(
                            str(sp.get("excerpt") or ""),
                            secrets,
                            max_chars=240,
                            reject_on_secret=True,
                        ),
                    }
                )
        data = {
            "session_epoch": int(expected_epoch),
            "group_name": clean_group,
            "platform": platform,
            "bot_id": bot_id,
            "speakers": clean_speakers,
            "bot_reply": clean_reply,
            "message": dict(message or {}),
        }
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO public_session_epochs(scope, epoch) VALUES (?,?)",
                    (scope, int(expected_epoch)),
                )
                cur_row = conn.execute(
                    "SELECT epoch FROM public_session_epochs WHERE scope=?", (scope,)
                ).fetchone()
                if cur_row is None or int(cur_row["epoch"]) != int(expected_epoch):
                    conn.execute("COMMIT")
                    return False
                blob = self.vault.seal(f"public-interaction:{reply_id}", data)
                conn.execute(
                    "INSERT OR IGNORE INTO public_interactions(id, scope, created, payload) "
                    "VALUES (?,?,?,?)",
                    (reply_id, scope, ts, blob),
                )
                conn.execute(
                    "DELETE FROM public_interactions WHERE created<?",
                    (ts - PUBLIC_INTERACTIONS_TTL,),
                )
                conn.execute(
                    "DELETE FROM public_interactions WHERE id NOT IN "
                    "(SELECT id FROM public_interactions ORDER BY created DESC LIMIT ?)",
                    (PUBLIC_INTERACTIONS_LIMIT,),
                )
                conn.execute("COMMIT")
                return True
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_public_interactions(
        self,
        *,
        platform: str | None = None,
        bot_id: str | None = None,
        limit: int = 15,
        max_age_seconds: float = PUBLIC_INTERACTIONS_TTL,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self.initialize()
        ts = float(self._now() if now is None else now)
        cutoff = ts - max(60.0, float(max_age_seconds))
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT p.id, p.scope, p.created, p.payload, e.epoch "
                "FROM public_interactions p JOIN public_session_epochs e ON e.scope = p.scope "
                "WHERE p.created >= ? ORDER BY p.created DESC LIMIT 100",
                (cutoff,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    data = self.vault.open(f"public-interaction:{r['id']}", r["payload"])
                except Exception:
                    continue
                if int(data.get("session_epoch", -1)) != int(r["epoch"]):
                    continue
                if platform and str(data.get("platform") or "") != platform:
                    continue
                if bot_id and str(data.get("bot_id") or "") != bot_id:
                    continue
                out.append(
                    {
                        "id": str(r["id"]),
                        "scope": str(r["scope"]),
                        "time": float(r["created"]),
                        "group_name": str(data.get("group_name") or ""),
                        "platform": str(data.get("platform") or ""),
                        "bot_id": str(data.get("bot_id") or ""),
                        "speakers": list(data.get("speakers") or []),
                        "bot_reply": str(data.get("bot_reply") or ""),
                        "message": dict(data.get("message") or {}),
                    }
                )
                if len(out) >= max(1, min(int(limit), 100)):
                    break
            return out
        finally:
            conn.close()

    def set_public_session_epoch(self, scope: str, epoch: int) -> None:
        self.initialize()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO public_session_epochs(scope, epoch) VALUES (?,?) "
                    "ON CONFLICT(scope) DO UPDATE SET epoch=MAX(epoch, excluded.epoch)",
                    (scope, int(epoch)),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def import_group_engagement_row(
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
        self.initialize()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO share_engagement("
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

    def clear_public_group(self, scope: str, *, epoch: int) -> None:
        self.initialize()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO public_session_epochs(scope, epoch) VALUES (?,?) "
                    "ON CONFLICT(scope) DO UPDATE SET epoch=MAX(epoch, excluded.epoch)",
                    (scope, int(epoch)),
                )
                conn.execute("DELETE FROM public_interactions WHERE scope=?", (scope,))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Group Pending Shares (is_owner=0 ONLY) & Group Share Engagement
    # ------------------------------------------------------------------

    def upsert_group_share(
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
        self.initialize()
        now = float(self._now() if created_at is None else created_at)
        secrets = self._secrets()
        clean_payload = _sanitize_payload_dict(payload, secrets)
        clean_topic = sanitize_text(topic_key, secrets, max_chars=128, reject_on_secret=True)
        clean_event_id = sanitize_text(
            source_event_id, secrets, max_chars=128, reject_on_secret=True
        )
        sid = (share_id or "").strip() or f"sh_{uuid.uuid4().hex[:20]}"
        dk = (dedupe_key or "").strip() or None
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if dk:
                    ex = conn.execute(
                        "SELECT id FROM pending_shares WHERE dedupe_key=?", (dk,)
                    ).fetchone()
                    if ex is not None:
                        sid = str(ex["id"])
                blob = self.vault.seal(f"share-resonance:{target_scope}:{sid}", clean_payload)
                conn.execute(
                    "INSERT INTO pending_shares("
                    "id, dedupe_key, target_scope, is_owner, status, score, novelty, created_at, "
                    "expires_at, delivered_at, topic_key, source_event_id, payload_blob"
                    ") VALUES (?,?,?,0,'pending',?,?,?,?,NULL,?,?,?) "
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
                        clean_topic,
                        clean_event_id,
                        blob,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"id": sid, "status": "pending", "is_owner": False}

    def list_group_shares(
        self,
        *,
        target_scope: str | None = None,
        status: str = "pending",
        source_event_ids: list[str] | None = None,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self.initialize()
        ts = float(self._now() if now is None else now)
        clauses: list[str] = ["is_owner=0"]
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
        where = "WHERE " + " AND ".join(clauses)
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM pending_shares {where} "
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
                        "is_owner": False,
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

    def update_group_share_status(
        self, share_id: str, *, status: str, delivered_at: float | None = None
    ) -> bool:
        self.initialize()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE pending_shares SET status=?, "
                    "delivered_at=COALESCE(?, delivered_at) WHERE id=? AND is_owner=0",
                    (status, delivered_at, share_id),
                )
                conn.execute("COMMIT")
                return int(cur.rowcount or 0) > 0
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_group_engagement(self, target_scope: str) -> dict[str, Any]:
        self.initialize()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT * FROM share_engagement WHERE target_scope=?", (target_scope,)
            ).fetchone()
            if row is None:
                return {
                    "target_scope": target_scope,
                    "is_owner": False,
                    "last_shared_at": 0.0,
                    "last_engaged_at": 0.0,
                    "streak": 0,
                    "ignore_streak": 0,
                    "boost": 0.0,
                    "updated_at": 0.0,
                }
            return {
                "target_scope": str(row["target_scope"]),
                "is_owner": False,
                "last_shared_at": float(row["last_shared_at"]),
                "last_engaged_at": float(row["last_engaged_at"]),
                "streak": int(row["streak"]),
                "ignore_streak": int(row["ignore_streak"]),
                "boost": float(row["boost"]),
                "updated_at": float(row["updated_at"]),
            }
        finally:
            conn.close()

    def update_group_engagement(
        self,
        target_scope: str,
        *,
        action: str,
        boost_step: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        self.initialize()
        ts = float(self._now() if now is None else now)
        with self._lock:
            cur = self.get_group_engagement(target_scope)
            last_shared, last_engaged = cur["last_shared_at"], cur["last_engaged_at"]
            streak, ignore_streak, boost = cur["streak"], cur["ignore_streak"], cur["boost"]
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
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO share_engagement("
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
        return self.get_group_engagement(target_scope)

    # ------------------------------------------------------------------
    # Public World Events
    # ------------------------------------------------------------------

    def record_world_event(
        self,
        *,
        source: str,
        event_type: str,
        topic: str,
        summary: str,
        tags: list[str] | tuple[str, ...] = (),
        entities: list[str] | tuple[str, ...] = (),
        metadata: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        ttl_seconds: float = 7 * 86400.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        self.initialize()
        ts = float(self._now() if now is None else now)
        secrets = self._secrets()
        clean_src = sanitize_text(source, secrets, max_chars=64, reject_on_secret=True)
        clean_type = sanitize_text(event_type, secrets, max_chars=64, reject_on_secret=True)
        clean_topic = sanitize_text(topic, secrets, max_chars=120, reject_on_secret=True)
        clean_sum = sanitize_text(summary, secrets, max_chars=600, reject_on_secret=True)
        if not clean_src or not clean_type or not clean_sum:
            raise ApiError(
                422, "validation_error", "World event source, event_type, and summary required."
            )
        clean_tags = [
            sanitize_text(str(t), secrets, max_chars=32, reject_on_secret=True)
            for t in list(tags)[:8]
        ]
        clean_ents = [
            sanitize_text(str(e), secrets, max_chars=48, reject_on_secret=True)
            for e in list(entities)[:16]
        ]
        clean_meta = _sanitize_payload_dict(metadata, secrets)
        dk = (dedupe_key or "").strip() or None
        expires_at = ts + max(300.0, min(float(ttl_seconds), 30 * 86400.0))

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if dk:
                    ex = conn.execute(
                        "SELECT id FROM world_events WHERE dedupe_key=?", (dk,)
                    ).fetchone()
                    if ex is not None:
                        conn.execute("COMMIT")
                        return {"id": str(ex["id"]), "recorded": False, "duplicate": True}
                eid = f"we_{uuid.uuid4().hex[:20]}"
                blob = self.vault.seal(
                    f"world:event:{eid}",
                    {
                        "topic": clean_topic,
                        "summary": clean_sum,
                        "tags": [t for t in clean_tags if t],
                        "entities": [e for e in clean_ents if e],
                        "metadata": clean_meta,
                    },
                )
                conn.execute(
                    "INSERT INTO world_events("
                    "id, dedupe_key, source, event_type, created_at, expires_at, payload_blob) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (eid, dk, clean_src, clean_type, ts, expires_at, blob),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"id": eid, "recorded": True, "duplicate": False}

    def list_world_events(
        self,
        *,
        source: str | None = None,
        event_type: str | None = None,
        since: float | None = None,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self.initialize()
        ts = float(self._now() if now is None else now)
        clauses = ["expires_at>?"]
        params: list[Any] = [ts]
        if source:
            clauses.append("source=?")
            params.append(source)
        if event_type:
            clauses.append("event_type=?")
            params.append(event_type)
        if since is not None:
            clauses.append("created_at>=?")
            params.append(float(since))
        where = "WHERE " + " AND ".join(clauses)
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM world_events {where} ORDER BY created_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 100))),
            ).fetchall()
            out = []
            for r in rows:
                data = self.vault.open(f"world:event:{r['id']}", r["payload_blob"])
                out.append(
                    {
                        "id": str(r["id"]),
                        "source": str(r["source"]),
                        "event_type": str(r["event_type"]),
                        "created_at": float(r["created_at"]),
                        "expires_at": float(r["expires_at"]),
                        "topic": str(data.get("topic") or ""),
                        "summary": str(data.get("summary") or ""),
                        "tags": list(data.get("tags") or []),
                        "entities": list(data.get("entities") or []),
                        "metadata": dict(data.get("metadata") or {}),
                    }
                )
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Long-Term Public Experiences (Fail-Closed Scrubbed Projections)
    # ------------------------------------------------------------------

    def _decode_public_experience_row(
        self, row: sqlite3.Row
    ) -> tuple[dict[str, Any], bytes | None]:
        eid = str(row["id"])
        data = self.vault.open(f"world:pubexp:{eid}", row["payload_blob"])
        if not isinstance(data, dict):
            data = {}
        raw_vec = try_open_vector_blob(self.vault, f"world:pubvec:{eid}", row["vector_blob"])
        item = {
            "id": eid,
            "lineage_id": str(row["lineage_id"] or ""),
            "source": str(row["source"]),
            "topic": str(data.get("topic") or ""),
            "summary": str(data.get("summary") or ""),
            "tags": list(data.get("tags") or []),
            "heat": int(row["heat"]),
            "vector_kind": "semantic" if is_semantic_blob(raw_vec) else "legacy_hash",
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        return item, raw_vec

    def upsert_public_experience(
        self,
        *,
        source: str,
        topic: str,
        summary: str,
        tags: Sequence[str] = (),
        lineage_id: str = "",
        dedupe_key: str | None = None,
        forbidden_names: Sequence[str] = (),
        tainted_by_owner: bool = False,
        embedding: bytes | None = None,
        created_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Scrub and upsert a long-term public experience into Zone 0 (fail-closed)."""
        self.initialize()
        ts = float(self._now() if now is None else now)
        eff_created_at = float(ts if created_at is None else created_at)
        secrets = self._secrets()

        clean_summary, rej_reason = scrub_public_projection(
            summary,
            forbidden_names=forbidden_names,
            tainted_by_owner=tainted_by_owner,
            secrets=secrets,
            max_chars=360,
        )
        if clean_summary is None:
            return {"recorded": False, "id": None, "reject_reason": rej_reason}

        clean_topic, topic_rej = scrub_public_projection(
            topic,
            forbidden_names=forbidden_names,
            tainted_by_owner=tainted_by_owner,
            secrets=secrets,
            max_chars=120,
        )
        if clean_topic is None:
            return {"recorded": False, "id": None, "reject_reason": topic_rej}

        try:
            clean_src = sanitize_text(source, secrets, max_chars=64, reject_on_secret=True)
        except ApiError:
            return {"recorded": False, "id": None, "reject_reason": "secret_detected"}
        if not clean_src:
            return {"recorded": False, "id": None, "reject_reason": "empty_source"}

        clean_tags: list[str] = []
        seen_tags: set[str] = set()
        for raw_t in list(tags)[:16]:
            ct, t_rej = scrub_public_projection(
                str(raw_t or ""),
                forbidden_names=forbidden_names,
                tainted_by_owner=False,
                secrets=secrets,
                max_chars=32,
            )
            if ct and t_rej is None and ct.casefold() not in seen_tags:
                seen_tags.add(ct.casefold())
                clean_tags.append(ct)

        clean_lineage = sanitize_text(lineage_id, secrets, max_chars=128)
        dk_raw = sanitize_text(dedupe_key or "", secrets, max_chars=256)
        dk_digest = self.vault.digest("world-pubexp-dedupe", dk_raw) if dk_raw else None
        topic_digest = self.vault.digest("world-pubexp-topic", clean_topic.casefold())

        search_vec_text = " ".join(
            p for p in (clean_topic, clean_summary, " ".join(clean_tags)) if p
        )
        if is_semantic_blob(embedding) and embedding is not None:
            raw_vec = bytes(embedding)
            vkind = "semantic"
        else:
            raw_vec = hash_vector_192(search_vec_text)
            vkind = "legacy_hash"

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = (
                    conn.execute(
                        "SELECT id, lineage_id, heat FROM public_experiences WHERE dedupe_key=?",
                        (dk_digest,),
                    ).fetchone()
                    if dk_digest
                    else None
                )
                if existing is not None:
                    eid = str(existing["id"])
                    eff_lineage = clean_lineage or str(existing["lineage_id"] or "")
                    eff_heat = min(100, int(existing["heat"]) + 1)
                    created = False
                else:
                    eid = f"pe_{uuid.uuid4().hex[:20]}"
                    eff_lineage = clean_lineage
                    eff_heat = 1
                    created = True

                payload_blob = self.vault.seal(
                    f"world:pubexp:{eid}",
                    {
                        "topic": clean_topic,
                        "summary": clean_summary,
                        "tags": clean_tags,
                    },
                )
                vector_blob = seal_vector_blob(self.vault, f"world:pubvec:{eid}", raw_vec)

                if existing is not None:
                    conn.execute(
                        "UPDATE public_experiences SET lineage_id=?, source=?, topic_digest=?, "
                        "payload_blob=?, vector_blob=?, vector_kind=?, heat=?, updated_at=? "
                        "WHERE id=?",
                        (
                            eff_lineage,
                            clean_src,
                            topic_digest,
                            payload_blob,
                            vector_blob,
                            vkind,
                            eff_heat,
                            ts,
                            eid,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO public_experiences("
                        "id, dedupe_key, lineage_id, source, topic_digest, payload_blob, "
                        "vector_blob, vector_kind, heat, created_at, updated_at"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            eid,
                            dk_digest,
                            eff_lineage,
                            clean_src,
                            topic_digest,
                            payload_blob,
                            vector_blob,
                            vkind,
                            eff_heat,
                            eff_created_at,
                            ts,
                        ),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._pubexp_index = None
            self._pubexp_index_fp = None

        return {
            "recorded": True,
            "id": eid,
            "lineage_id": eff_lineage,
            "created": created,
            "heat": eff_heat,
            "vector_kind": vkind,
            "reject_reason": None,
        }

    def _get_or_build_pubexp_index(self) -> HybridFactIndex:
        self.initialize()
        fp = db_fingerprint(self.db_path)
        with self._lock:
            if self._pubexp_index is not None and self._pubexp_index_fp == fp:
                return self._pubexp_index
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT * FROM public_experiences ORDER BY updated_at DESC"
            ).fetchall()
            docs: list[FactIndexDoc] = []
            for r in rows:
                try:
                    item, raw_vec = self._decode_public_experience_row(r)
                except Exception:
                    continue
                docs.append(
                    FactIndexDoc(
                        doc_id=item["id"],
                        topic=item["topic"],
                        text=item["summary"],
                        tags=tuple(item["tags"]),
                        heat=int(item["heat"]),
                        updated_at=float(item["updated_at"]),
                        vector=raw_vec,
                        payload=item,
                    )
                )
        finally:
            conn.close()
        idx = HybridFactIndex.build(docs, embedding_model=self.s.embedding_model)
        with self._lock:
            self._pubexp_index = idx
            self._pubexp_index_fp = fp
        return idx

    def recall_public_experiences(
        self,
        *,
        query: str = "",
        sources: Sequence[str] | None = None,
        limit: int = 4,
        query_vector: bytes | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid FTS5 + vector + recency + MMR recall over Zone 0 `public_experiences`."""
        ts = float(self._now() if now is None else now)
        idx = self._get_or_build_pubexp_index()
        if sources:
            src_set = {str(s).strip() for s in sources if str(s).strip()}
            eligible = {did for did, doc in idx.docs.items() if doc.payload["source"] in src_set}
        else:
            eligible = None
        return idx.search(
            query=query,
            eligible_ids=eligible,
            query_vector=query_vector,
            limit=limit,
            expand_hops=0,
            now=ts,
        )

    def list_public_experiences(
        self,
        limit: int = 50,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        self.initialize()
        clauses: list[str] = []
        params: list[Any] = []
        if source:
            clauses.append("source=?")
            params.append(str(source).strip())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM public_experiences {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 200))),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    item, _ = self._decode_public_experience_row(r)
                    out.append(item)
                except Exception:
                    continue
            return out
        finally:
            conn.close()

    def list_backfill_public_experiences(self, *, limit: int = 50) -> list[dict[str, Any]]:
        self.initialize()
        bounded = max(1, min(int(limit), 500))
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT id, payload_blob FROM public_experiences "
                "WHERE vector_kind != 'semantic' ORDER BY updated_at DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            jobs: list[dict[str, Any]] = []
            for r in rows:
                eid = str(r["id"])
                try:
                    data = self.vault.open(f"world:pubexp:{eid}", r["payload_blob"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                topic = str(data.get("topic") or "")
                summary = str(data.get("summary") or "")
                tags = list(data.get("tags") or [])
                body = " ".join(p for p in (summary, " ".join(tags)) if p).strip()
                embed_text = build_titled_doc_text(
                    self.s.embedding_model, topic, body, max_chars=4000
                )
                if embed_text:
                    jobs.append({"experience_id": eid, "topic": topic, "text": embed_text})
            return jobs
        finally:
            conn.close()

    def apply_backfill_public_experiences(self, updates: Sequence[tuple[str, bytes | None]]) -> int:
        valid = [
            (str(eid), bytes(blob))
            for eid, blob in updates
            if eid and is_semantic_blob(blob) and blob is not None
        ]
        if not valid:
            return 0
        self.initialize()
        updated = 0
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for eid, raw_vec in valid:
                    vblob = seal_vector_blob(self.vault, f"world:pubvec:{eid}", raw_vec)
                    cur = conn.execute(
                        "UPDATE public_experiences SET vector_blob=?, vector_kind='semantic' "
                        "WHERE id=?",
                        (vblob, eid),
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
                self._pubexp_index = None
                self._pubexp_index_fp = None
        return updated

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        self.initialize()
        ts = float(self._now() if now is None else now)
        conn = self._connect(readonly=True)
        try:
            pub_pending = int(
                conn.execute(
                    "SELECT COUNT(*) FROM event_ledger WHERE status='pending' AND expires_at>?",
                    (ts,),
                ).fetchone()[0]
            )
            pub_interactions = int(
                conn.execute("SELECT COUNT(*) FROM public_interactions").fetchone()[0]
            )
            grp_shares = int(
                conn.execute(
                    "SELECT COUNT(*) FROM pending_shares WHERE status='pending' AND expires_at>?",
                    (ts,),
                ).fetchone()[0]
            )
            we_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM world_events WHERE expires_at>?", (ts,)
                ).fetchone()[0]
            )
            pub_exp_cnt = int(conn.execute("SELECT COUNT(*) FROM public_experiences").fetchone()[0])
        finally:
            conn.close()
        return {
            "public_ledger_pending": pub_pending,
            "public_interactions_count": pub_interactions,
            "group_pending_shares": grp_shares,
            "world_events_count": we_cnt,
            "public_experiences_count": pub_exp_cnt,
        }

    @staticmethod
    def compute_due_digest(
        items: list[dict[str, Any]], now: float
    ) -> tuple[int, int, str, dict[str, Any] | None]:
        pending = [it for it in items if it["status"] == "pending" and it["expires_at"] > now]
        due = [it for it in pending if it["due_at"] <= now]
        upcoming = sorted((it for it in pending if it["due_at"] > now), key=lambda x: x["due_at"])
        digest = hashlib.sha256(
            json.dumps(
                [(it["id"], it["updated_at"], it["due_at"]) for it in due], separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        return len(pending), len(due), digest, (upcoming[0] if upcoming else None)
