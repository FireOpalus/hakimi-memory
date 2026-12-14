"""Zone 1 per-session physically isolated store (`sessions/<sha256(scope)>.sqlite3`).

Full DualMemory parity:
- One encrypted SQLite file per canonical scope (`ns:platform:bot_id:kind:conv_id`).
- `cold_history_slices` protected by SQLite BEFORE UPDATE immutability trigger.
- Respects locked entries, deleted-locked similarity tombstones (>= 0.78), MAX_ENTRIES=512,
  optimistic version concurrency (409 session_changed), and strictly isolated prefetch/resonance.
- NEVER opens owner.sqlite3 or world.sqlite3.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..auth import ApiError, scope_hash, validate_session_scope
from ..config import Settings
from ..vault import (
    Vault,
    cosine_similarity_blobs,
    hash_vector_192,
    hybrid_score,
    is_semantic_blob,
    lexical_overlap_norm,
    resolve_vector_similarity,
    seal_vector_blob,
    tokenize_cjk_terms,
    try_open_vector_blob,
)
from .sqlite_util import check_not_symlink, ensure_private_db_file, open_sqlite

MAX_ENTRIES = 512
VALID_SLOTS = frozenset({"alias", "preferences", "boundaries", "state"})
VALID_CATEGORIES = frozenset({"event", "slang", "consensus", "open_question"})
FLEX_CAPACITY_DELAYS = (60, 120)
RECENT_SLICE_WINDOW_DAYS = 7
RECENT_SLICE_WINDOW_SECONDS = RECENT_SLICE_WINDOW_DAYS * 86400.0
_PROCESS_STARTED_AT = time.time()

SESSION_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS session_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        identity BLOB NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
        migrated INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rolling_state (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        summary BLOB,
        expires REAL NOT NULL DEFAULT 0,
        epoch INTEGER NOT NULL DEFAULT 0,
        version INTEGER NOT NULL DEFAULT 0
    )
    """,
    "INSERT OR IGNORE INTO rolling_state(singleton) VALUES (1)",
    """
    CREATE TABLE IF NOT EXISTS member_profiles (
        member_id TEXT NOT NULL,
        slot TEXT NOT NULL,
        payload BLOB NOT NULL,
        expires REAL NOT NULL DEFAULT 0,
        locked INTEGER NOT NULL DEFAULT 0,
        deleted INTEGER NOT NULL DEFAULT 0,
        updated REAL NOT NULL,
        source_id TEXT NOT NULL,
        PRIMARY KEY(member_id, slot)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chronicle_events (
        id TEXT PRIMARY KEY,
        payload BLOB NOT NULL,
        vector BLOB NOT NULL,
        heat INTEGER NOT NULL DEFAULT 1,
        created REAL NOT NULL,
        updated REAL NOT NULL,
        locked INTEGER NOT NULL DEFAULT 0,
        deleted INTEGER NOT NULL DEFAULT 0,
        source_id TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cold_history_slices (
        id TEXT PRIMARY KEY,
        payload BLOB NOT NULL,
        epoch INTEGER NOT NULL,
        first_seq INTEGER NOT NULL,
        last_seq INTEGER NOT NULL,
        kind TEXT NOT NULL,
        created REAL NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS cold_immutable
    BEFORE UPDATE ON cold_history_slices
    BEGIN
        SELECT RAISE(ABORT, 'immutable cold history');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_slice_jobs (
        id TEXT PRIMARY KEY REFERENCES cold_history_slices(id),
        status TEXT NOT NULL DEFAULT 'pending',
        attempt TEXT,
        batch_id TEXT,
        attempted_at REAL,
        error TEXT,
        flex_failures INTEGER NOT NULL DEFAULT 0,
        retry_at INTEGER NOT NULL DEFAULT 0,
        screened INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS memory_jobs_by_status_batch ON memory_slice_jobs(status, batch_id)",
    "CREATE TABLE IF NOT EXISTS memory_covered (seq INTEGER PRIMARY KEY, epoch INTEGER NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS memory_control (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        ready INTEGER NOT NULL DEFAULT 0,
        mirror_enabled INTEGER,
        mirror_payload BLOB,
        last_nightly TEXT
    )
    """,
    "INSERT OR IGNORE INTO memory_control(singleton) VALUES (1)",
)


class SessionStoreManager:
    """Manages Zone 1 physically isolated SQLite session databases."""

    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        *,
        sessions_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.vault = vault
        self.sessions_dir = (
            Path(sessions_dir) if sessions_dir is not None else settings.sessions_dir
        )
        self._clock = clock
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _now(self) -> float:
        return float(self._clock())

    def _scope_lock(self, shash: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(shash)
            if lock is None:
                lock = threading.RLock()
                self._locks[shash] = lock
            return lock

    def db_path(self, scope: str) -> tuple[str, str, Path]:
        clean = validate_session_scope(scope)
        shash = scope_hash(clean)
        path = self.sessions_dir / f"{shash}.sqlite3"
        check_not_symlink(path, root=self.s.memory_data_dir)
        return clean, shash, path

    def _open_or_init(
        self, scope: str, *, create: bool = True, readonly: bool = False
    ) -> tuple[sqlite3.Connection, str, str] | None:
        clean, shash, path = self.db_path(scope)
        if not path.exists():
            if not create or readonly:
                return None
            ensure_private_db_file(path, root=self.s.memory_data_dir)
            conn = open_sqlite(
                path, readonly=False, durable=self.s.sqlite_durable, root=self.s.memory_data_dir
            )
            try:
                conn.execute("BEGIN IMMEDIATE")
                for stmt in SESSION_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT OR IGNORE INTO session_meta(singleton, identity, enabled, migrated) "
                    "VALUES (1, ?, 1, 0)",
                    (self.vault.seal(f"session:{shash}", clean),),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                conn.close()
                raise
            return conn, clean, shash

        conn = open_sqlite(
            path, readonly=readonly, durable=self.s.sqlite_durable, root=self.s.memory_data_dir
        )
        try:
            row = conn.execute("SELECT identity FROM session_meta WHERE singleton=1").fetchone()
            if row is not None:
                stored_scope = self.vault.open(f"session:{shash}", row["identity"])
                if stored_scope != clean:
                    raise ApiError(403, "scope_mismatch", "Session DB identity mismatch.")
        except BaseException:
            conn.close()
            raise
        return conn, clean, shash

    def _ctx(self, shash: str, suffix: str) -> str:
        return f"session:{shash}:{suffix}"

    # ------------------------------------------------------------------
    # Prefetch & Reverse Resonance (strictly read-only, single scope DB)
    # ------------------------------------------------------------------

    def prefetch(
        self,
        scope: str,
        *,
        query: str = "",
        user_id: str,
        bot_id: str = "",
        related_user_ids: Sequence[str] = (),
        recall: bool = False,
        allow_dual_profile: bool = True,
        query_vector: bytes | None = None,
        limit: int = 3,
    ) -> dict[str, Any]:
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return {"enabled": True, "speaker_profile": {}, "chronicle_recall": []}
        conn, _clean, shash = opened
        now = self._now()
        try:
            meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
            if not meta or not meta["enabled"]:
                return {"enabled": False, "speaker_profile": {}, "chronicle_recall": []}

            speaker_profile: dict[str, str] = {}
            mentioned_profiles: dict[str, dict[str, str]] = {}
            if allow_dual_profile:
                rows = conn.execute(
                    "SELECT slot, payload FROM member_profiles "
                    "WHERE member_id=? AND deleted=0 AND (expires=0 OR expires>?)",
                    (str(user_id), now),
                ).fetchall()
                for r in rows:
                    data = self.vault.open(
                        self._ctx(shash, f"p:{user_id}:{r['slot']}"), r["payload"]
                    )
                    speaker_profile[str(r["slot"])] = str(data.get("text") or "")

                peers = [
                    str(uid)
                    for uid in related_user_ids
                    if str(uid) not in {str(user_id), str(bot_id)}
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(uid))
                ][:24]
                if peers:
                    ph = ",".join("?" for _ in peers)
                    prows = conn.execute(
                        f"SELECT member_id, slot, payload FROM member_profiles "
                        f"WHERE member_id IN ({ph}) AND slot IN ('alias','preferences') "
                        "AND deleted=0 AND (expires=0 OR expires>?)",
                        (*peers, now),
                    ).fetchall()
                    raw_peers: dict[str, dict[str, str]] = {}
                    for r in prows:
                        mid = str(r["member_id"])
                        slot = str(r["slot"])
                        data = self.vault.open(self._ctx(shash, f"p:{mid}:{slot}"), r["payload"])
                        raw_peers.setdefault(mid, {})[slot] = str(data.get("text") or "")
                    for uid in peers:
                        if uid in raw_peers:
                            mentioned_profiles[uid] = raw_peers[uid]
                            if len(mentioned_profiles) >= 3:
                                break

            found: list[str] = []
            if recall:
                crows = conn.execute(
                    "SELECT id, payload, vector, heat, updated FROM chronicle_events "
                    "WHERE deleted=0 ORDER BY updated DESC LIMIT ?",
                    (MAX_ENTRIES,),
                ).fetchall()
                cards = []
                for r in crows:
                    cid = str(r["id"])
                    data = self.vault.open(self._ctx(shash, f"e:{cid}"), r["payload"])
                    vec = try_open_vector_blob(
                        self.vault, self._ctx(shash, f"v:{cid}"), r["vector"]
                    )
                    tag_str = " ".join(data.get("tags") or [])
                    text = str(data.get("text") or "")
                    cards.append((cid, text, tag_str, vec, int(r["heat"]), float(r["updated"])))
                if cards:
                    q_terms = tokenize_cjk_terms(query)
                    sem_qvec = query_vector if is_semantic_blob(query_vector) else None
                    leg_qvec = hash_vector_192(query) if query else None
                    scored = []
                    for c in cards:
                        overlap = len(q_terms & tokenize_cjk_terms(f"{c[1]} {c[2]}"))
                        sim, _ = resolve_vector_similarity(
                            c[3], semantic_query_vec=sem_qvec, legacy_query_vec=leg_qvec
                        )
                        scored.append((c, overlap, sim))
                    kw_rank = sorted(scored, key=lambda x: x[1], reverse=True)
                    vec_rank = sorted(scored, key=lambda x: x[2], reverse=True)
                    rrf = {item[0][0]: 1.0 / (60 + idx) for idx, item in enumerate(kw_rank)}
                    for idx, item in enumerate(vec_rank):
                        rrf[item[0][0]] += 1.0 / (60 + idx)
                    for c, _ov, _sim in scored:
                        rrf[c[0]] *= (
                            1.0
                            + min(c[4], 10) * 0.015
                            + 0.15 * math.exp(-max(0.0, now - c[5]) / 2592000.0)
                        )
                    ranked = sorted(scored, key=lambda x: rrf[x[0][0]], reverse=True)
                    bounded = max(1, min(int(limit), 10))
                    found = [x[0][1][:350] for x in ranked if x[1] > 0 or x[2] > 0.35][:bounded]
        finally:
            conn.close()

        res: dict[str, Any] = {
            "enabled": True,
            "speaker_profile": speaker_profile,
            "chronicle_recall": found,
        }
        if mentioned_profiles:
            res["mentioned_profiles"] = mentioned_profiles
        return res

    def probe_resonance(
        self,
        scope: str,
        *,
        query_text: str,
        query_vector: bytes | None = None,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        q_clean = str(query_text or "").strip()
        sem_qvec = query_vector if is_semantic_blob(query_vector) else None
        if not q_clean and sem_qvec is None:
            return []
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return []
        conn, _clean, shash = opened
        ts = float(self._now() if now is None else now)
        try:
            meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
            if not meta or not meta["enabled"]:
                return []
            crows = conn.execute(
                "SELECT id, payload, vector, heat, updated FROM chronicle_events "
                "WHERE deleted=0 ORDER BY updated DESC LIMIT ?",
                (MAX_ENTRIES,),
            ).fetchall()
            q_terms = tokenize_cjk_terms(q_clean) if q_clean else set()
            leg_qvec = hash_vector_192(q_clean) if q_clean else None
            hits: list[tuple[float, float, dict[str, Any]]] = []
            for r in crows:
                cid = str(r["id"])
                data = self.vault.open(self._ctx(shash, f"e:{cid}"), r["payload"])
                vec = try_open_vector_blob(self.vault, self._ctx(shash, f"v:{cid}"), r["vector"])
                text = str(data.get("text") or "")
                tags = list(data.get("tags") or [])
                topic = str(data.get("topic") or "")
                c_terms = tokenize_cjk_terms(f"{topic} {text} {' '.join(tags)}")
                overlap = len(q_terms & c_terms) if q_terms else 0
                lex_norm = lexical_overlap_norm(overlap, len(q_terms))
                vec_sim, used_sem = resolve_vector_similarity(
                    vec, semantic_query_vec=sem_qvec, legacy_query_vec=leg_qvec
                )
                if used_sem:
                    if vec_sim < 0.32 and overlap == 0:
                        continue
                elif overlap == 0 and vec_sim < 0.35:
                    continue
                score = hybrid_score(
                    vec_sim,
                    lex_norm,
                    used_semantic=used_sem,
                    age_seconds=ts - float(r["updated"]),
                    recency_weight=0.05,
                    heat=int(r["heat"]),
                    heat_step=0.004,
                )
                hits.append(
                    (
                        score,
                        float(r["updated"]),
                        {
                            "id": f"e:{cid}",
                            "source": "dual_memory",
                            "topic": topic,
                            "text": text[:350],
                            "score": round(score, 4),
                            "entities": tags,
                        },
                    )
                )
        finally:
            conn.close()
        hits.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in hits[: max(1, min(int(limit), 10))]]

    # ------------------------------------------------------------------
    # Direct Chronicle Write, Cold Slices & Extraction Commits
    # ------------------------------------------------------------------

    def record_chronicle(
        self,
        scope: str,
        *,
        topic: str,
        text: str,
        category: str = "event",
        tags: Sequence[str] = (),
        source_id: str = "",
        created_at: float | None = None,
        embedding: bytes | None = None,
    ) -> dict[str, Any]:
        clean_topic = str(topic or "").strip()
        clean_text = str(text or "").strip()
        if (
            not clean_topic
            or len(clean_topic) > 80
            or not clean_text
            or len(clean_text) > 500
            or category not in VALID_CATEGORIES
        ):
            raise ApiError(422, "validation_error", "Invalid chronicle fields.")
        clean_tags = list(
            dict.fromkeys(str(t).strip()[:40] for t in list(tags)[:8] if str(t).strip())
        )
        ts = float(self._now() if created_at is None else created_at)
        clean, shash, _ = self.db_path(scope)

        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=True, readonly=False)
            assert opened is not None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
                if not meta or not meta["enabled"]:
                    conn.execute("COMMIT")
                    return {"recorded": False, "id": None}
                ident = self.vault.digest("chronicle-topic", shash, category, clean_topic.lower())[
                    :24
                ]
                existing = conn.execute(
                    "SELECT id, locked, deleted, vector FROM chronicle_events"
                ).fetchall()
                existing_ids = {str(r["id"]) for r in existing}
                sem_vec = bytes(embedding) if is_semantic_blob(embedding) else None
                text_vec = hash_vector_192(clean_text)
                for row in existing:
                    if not row["locked"]:
                        continue
                    old_id = str(row["id"])
                    if old_id == ident:
                        conn.execute("COMMIT")
                        return {"recorded": False, "id": None}
                    if row["deleted"]:
                        old_vec = try_open_vector_blob(
                            self.vault, self._ctx(shash, f"v:{old_id}"), row["vector"]
                        )
                        if old_vec is not None:
                            if is_semantic_blob(old_vec):
                                sim = cosine_similarity_blobs(old_vec, sem_vec) if sem_vec else None
                            else:
                                sim = cosine_similarity_blobs(old_vec, text_vec)
                            if sim is not None and sim >= 0.78:
                                conn.execute("COMMIT")
                                return {"recorded": False, "id": None}
                if len(existing) >= MAX_ENTRIES and ident not in existing_ids:
                    conn.execute("COMMIT")
                    return {"recorded": False, "id": None}
                data = {
                    "topic": clean_topic,
                    "category": category,
                    "text": clean_text,
                    "tags": clean_tags,
                    "evidence_seqs": [],
                }
                packed = (
                    sem_vec
                    if sem_vec is not None
                    else hash_vector_192(f"{clean_text} {' '.join(clean_tags)}")
                )
                conn.execute(
                    "INSERT INTO chronicle_events VALUES (?,?,?,1,?,?,0,0,?) "
                    "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, "
                    "vector=excluded.vector, "
                    "heat=MIN(heat+1, 100), updated=excluded.updated, source_id=excluded.source_id "
                    "WHERE locked=0 AND updated<=excluded.updated",
                    (
                        ident,
                        self.vault.seal(self._ctx(shash, f"e:{ident}"), data),
                        seal_vector_blob(self.vault, self._ctx(shash, f"v:{ident}"), packed),
                        ts,
                        ts,
                        source_id[:80],
                    ),
                )
                conn.execute("UPDATE memory_control SET ready=1 WHERE singleton=1")
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                conn.execute("COMMIT")
                return {"recorded": True, "id": f"e:{ident}"}
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _ensure_coverage_epoch(
        self, conn: sqlite3.Connection, shash: str, epoch: int, *, imported: Sequence[int] = ()
    ) -> None:
        """Upgrade sequence-only coverage in the same transaction as append/import."""
        legacy = not any(
            row["name"] == "epoch" for row in conn.execute("PRAGMA table_info(memory_covered)")
        )
        if not legacy and not imported:
            return
        if legacy:
            conn.execute("ALTER TABLE memory_covered ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0")
            # Pruning may have removed the original slices. Preserve their coverage.
            conn.execute("UPDATE memory_covered SET epoch=?", (epoch,))

        # Old builds accepted stale slices after clear. Attribute their reservations
        # to the original epoch without editing any immutable message payload.
        stale = {}
        for row in conn.execute(
            "SELECT id, payload, epoch FROM cold_history_slices WHERE epoch!=?", (epoch,)
        ):
            messages = self.vault.open(self._ctx(shash, f"cold:{row['id']}"), row["payload"])
            for msg in messages:
                if isinstance(msg, dict) and "seq" in msg and msg.get("archive_eligible", True):
                    stale[int(msg["seq"])] = int(row["epoch"])
        if stale:
            # A current-epoch slice already accepted by an earlier writer takes priority.
            for row in conn.execute(
                "SELECT id, payload FROM cold_history_slices WHERE epoch=?", (epoch,)
            ):
                messages = self.vault.open(self._ctx(shash, f"cold:{row['id']}"), row["payload"])
                for msg in messages:
                    if isinstance(msg, dict) and "seq" in msg and msg.get("archive_eligible", True):
                        stale.pop(int(msg["seq"]), None)
        if legacy:
            conn.executemany(
                "UPDATE memory_covered SET epoch=? WHERE seq=?",
                [(old, seq) for seq, old in stale.items()],
            )
        if imported:
            conn.executemany(
                "INSERT OR IGNORE INTO memory_covered(seq, epoch) VALUES (?,?)",
                [(seq, stale.get(seq, epoch)) for seq in imported],
            )

    def append_slice(
        self,
        scope: str,
        *,
        epoch: int,
        first_seq: int,
        last_seq: int,
        kind: str = "fold",
        messages: list[dict[str, Any]],
        slice_id: str | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        if not messages:
            raise ApiError(422, "validation_error", "Cold slice messages cannot be empty.")
        ts = float(self._now() if created_at is None else created_at)
        clean, shash, _ = self.db_path(scope)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=True, readonly=False)
            assert opened is not None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Check before deduplication or claiming sequence numbers reused after clear.
                current_epoch = conn.execute(
                    "SELECT epoch FROM rolling_state WHERE singleton=1"
                ).fetchone()["epoch"]
                if int(epoch) != int(current_epoch):
                    raise ApiError(409, "session_changed", "Session epoch mismatch.")
                seqs = [int(m.get("seq", idx + 1)) for idx, m in enumerate(messages)]
                ident = (slice_id or "").strip() or self.vault.digest(
                    "cold-slice", shash, int(epoch), kind, seqs
                )[:32]
                ex = conn.execute(
                    "SELECT j.status, c.epoch FROM memory_slice_jobs j "
                    "JOIN cold_history_slices c ON c.id=j.id WHERE j.id=?",
                    (ident,),
                ).fetchone()
                if ex is not None:
                    if int(ex["epoch"]) != int(epoch):
                        raise ApiError(409, "session_changed", "Slice ID belongs to another epoch.")
                    conn.execute("COMMIT")
                    return {"slice_id": ident, "status": str(ex["status"]), "duplicate": True}

                self._ensure_coverage_epoch(conn, shash, int(epoch))
                cov_rows = conn.execute(
                    "SELECT seq FROM memory_covered WHERE epoch=? AND seq BETWEEN ? AND ?",
                    (int(epoch), min(seqs), max(seqs)),
                ).fetchall()
                covered = {int(r["seq"]) for r in cov_rows}
                enriched = []
                fresh_seqs = []
                for idx, m in enumerate(messages):
                    seq = int(m.get("seq", idx + 1))
                    is_fresh = seq not in covered
                    if is_fresh:
                        covered.add(seq)
                        fresh_seqs.append(seq)
                    enriched.append({**m, "seq": seq, "archive_eligible": is_fresh})
                status = "pending" if fresh_seqs else "covered"
                conn.execute(
                    "INSERT INTO cold_history_slices("
                    "id, payload, epoch, first_seq, last_seq, kind, created) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        ident,
                        self.vault.seal(self._ctx(shash, f"cold:{ident}"), enriched),
                        int(epoch),
                        int(first_seq),
                        int(last_seq),
                        kind[:32],
                        ts,
                    ),
                )
                conn.execute(
                    "INSERT INTO memory_slice_jobs(id, status) VALUES (?,?)",
                    (ident, status),
                )
                conn.executemany(
                    "INSERT INTO memory_covered(seq, epoch) VALUES (?,?) "
                    "ON CONFLICT(seq) DO UPDATE SET epoch=excluded.epoch",
                    [(seq, int(epoch)) for seq in fresh_seqs],
                )
                conn.execute("COMMIT")
                return {"slice_id": ident, "status": status, "duplicate": False}
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def claim_pending_slices(
        self, scope: str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        clean, shash, _ = self.db_path(scope)
        ts = float(self._now() if now is None else now)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE memory_slice_jobs SET status='unconfirmed', "
                    "error='archive_interrupted', retry_at=0 "
                    "WHERE status='attempted' AND (attempted_at IS NULL OR attempted_at<?)",
                    (_PROCESS_STARTED_AT,),
                )
                meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
                if not meta or not meta["enabled"]:
                    conn.execute("COMMIT")
                    return None
                rrow = conn.execute(
                    "SELECT epoch, version, summary FROM rolling_state WHERE singleton=1"
                ).fetchone()
                epoch, version = int(rrow["epoch"]), int(rrow["version"])
                pending = conn.execute(
                    "SELECT c.id, c.payload, c.created FROM cold_history_slices c "
                    "JOIN memory_slice_jobs j ON j.id = c.id "
                    "WHERE c.epoch=? AND j.status='pending' AND (j.retry_at=0 OR j.retry_at<=?) "
                    "ORDER BY c.created ASC, c.id ASC LIMIT 16",
                    (epoch, int(ts)),
                ).fetchall()
                if not pending:
                    conn.execute("COMMIT")
                    return None
                ids: list[str] = []
                messages: list[dict[str, Any]] = []
                max_created = ts
                for row in pending:
                    sid = str(row["id"])
                    msgs = self.vault.open(self._ctx(shash, f"cold:{sid}"), row["payload"])
                    ids.append(sid)
                    messages.extend(m for m in msgs if m.get("archive_eligible", True))
                    max_created = max(max_created, float(row["created"]))
                batch_id = (
                    f"sb_{self.vault.digest('session-batch', shash, epoch, version, ids)[:24]}"
                )
                conn.executemany(
                    "UPDATE memory_slice_jobs SET status='attempted', batch_id=?, "
                    "attempted_at=?, error=NULL WHERE id=?",
                    [(batch_id, ts, sid) for sid in ids],
                )
                conn.execute("COMMIT")
                return {
                    "scope": clean,
                    "ids": ids,
                    "id": ids[0],
                    "batch_id": batch_id,
                    "epoch": epoch,
                    "version": version,
                    "created": max_created,
                    "messages": messages,
                }
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def commit_extraction(
        self,
        scope: str,
        snapshot: dict[str, Any],
        *,
        profiles: list[dict[str, Any]],
        chronicles: list[dict[str, Any]],
        chronicle_embeddings: Sequence[bytes | None] = (),
    ) -> dict[str, Any]:
        clean, shash, _ = self.db_path(scope)
        parts = clean.split(":")
        kind = parts[3]
        conv_id = parts[4]
        profiles_written = 0
        chronicles_written = 0

        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return {"committed": False, "profiles_written": 0, "chronicles_written": 0}
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                rrow = conn.execute(
                    "SELECT epoch, version FROM rolling_state WHERE singleton=1"
                ).fetchone()
                if (int(rrow["epoch"]), int(rrow["version"])) != (
                    snapshot["epoch"],
                    snapshot["version"],
                ):
                    conn.execute("COMMIT")
                    return {"committed": False, "profiles_written": 0, "chronicles_written": 0}

                rows_by_seq = {int(m["seq"]): m for m in snapshot["messages"]}
                for p in profiles:
                    seq = int(p.get("evidence_seq", 0))
                    src = rows_by_seq.get(seq)
                    if not src:
                        continue
                    uid = str(src.get("user_id") or "")
                    slot = str(p.get("slot") or "")
                    quote = str(p.get("quote") or "")
                    src_text = str(src.get("text") or "")
                    valid_days = int(p.get("valid_days", 0))
                    if (
                        src.get("role") != "user"
                        or uid != str(p.get("member_id") or "")
                        or slot not in VALID_SLOTS
                        or not quote
                        or quote not in src_text
                        or re.search(r"开玩笑|玩梗|反讽|假的|逗你玩|他们说|据说", src_text)
                        or (slot == "state") != (valid_days > 0)
                        or (kind == "private" and uid != conv_id)
                    ):
                        continue
                    fact_time = float(src.get("created_at") or snapshot["created"])
                    old = conn.execute(
                        "SELECT locked, updated FROM member_profiles WHERE member_id=? AND slot=?",
                        (uid, slot),
                    ).fetchone()
                    if old and (old["locked"] or float(old["updated"]) > fact_time):
                        continue
                    expires = fact_time + valid_days * 86400.0 if valid_days > 0 else 0.0
                    conn.execute(
                        "INSERT INTO member_profiles VALUES (?,?,?,?,0,0,?,?) "
                        "ON CONFLICT(member_id, slot) DO UPDATE SET "
                        "payload=excluded.payload, expires=excluded.expires, deleted=0, "
                        "updated=excluded.updated, source_id=excluded.source_id "
                        "WHERE locked=0 AND updated<=excluded.updated",
                        (
                            uid,
                            slot,
                            self.vault.seal(
                                self._ctx(shash, f"p:{uid}:{slot}"),
                                {"text": str(p["text"])[:300], "source_seq": seq},
                            ),
                            expires,
                            fact_time,
                            snapshot["id"],
                        ),
                    )
                    profiles_written += 1

                existing = conn.execute(
                    "SELECT id, locked, deleted, vector FROM chronicle_events"
                ).fetchall()
                existing_ids = {str(r["id"]) for r in existing}
                for idx, ch in enumerate(chronicles):
                    ev_seqs = [int(s) for s in (ch.get("evidence_seqs") or [])]
                    if not ev_seqs or any(s not in rows_by_seq for s in ev_seqs):
                        continue
                    cat = str(ch.get("category") or "event")
                    topic = str(ch.get("topic") or "").strip()[:80]
                    text = str(ch.get("text") or "").strip()[:500]
                    tags = [
                        str(t).strip()[:40] for t in (ch.get("tags") or [])[:8] if str(t).strip()
                    ]
                    if cat not in VALID_CATEGORIES or not topic or not text:
                        continue
                    ident = self.vault.digest("chronicle-topic", shash, cat, topic.lower())[:24]
                    sem_vec = (
                        chronicle_embeddings[idx]
                        if idx < len(chronicle_embeddings)
                        and is_semantic_blob(chronicle_embeddings[idx])
                        else None
                    )
                    blocked = False
                    text_vec = hash_vector_192(text)
                    for row in existing:
                        if not row["locked"]:
                            continue
                        if str(row["id"]) == ident:
                            blocked = True
                            break
                        if row["deleted"]:
                            old_vec = try_open_vector_blob(
                                self.vault, self._ctx(shash, f"v:{row['id']}"), row["vector"]
                            )
                            if old_vec is not None:
                                sim = (
                                    cosine_similarity_blobs(old_vec, sem_vec)
                                    if is_semantic_blob(old_vec) and sem_vec
                                    else cosine_similarity_blobs(old_vec, text_vec)
                                )
                                if sim is not None and sim >= 0.78:
                                    blocked = True
                                    break
                    if blocked or (len(existing) >= MAX_ENTRIES and ident not in existing_ids):
                        continue
                    packed = (
                        sem_vec
                        if sem_vec is not None
                        else hash_vector_192(f"{text} {' '.join(tags)}")
                    )
                    conn.execute(
                        "INSERT INTO chronicle_events VALUES (?,?,?,1,?,?,0,0,?) "
                        "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, "
                        "vector=excluded.vector, "
                        "heat=MIN(heat+1, 100), updated=excluded.updated, "
                        "source_id=excluded.source_id "
                        "WHERE locked=0 AND updated<=excluded.updated",
                        (
                            ident,
                            self.vault.seal(
                                self._ctx(shash, f"e:{ident}"),
                                {
                                    "topic": topic,
                                    "category": cat,
                                    "text": text,
                                    "tags": tags,
                                    "evidence_seqs": ev_seqs,
                                },
                            ),
                            seal_vector_blob(self.vault, self._ctx(shash, f"v:{ident}"), packed),
                            snapshot["created"],
                            snapshot["created"],
                            snapshot["id"],
                        ),
                    )
                    chronicles_written += 1

                conn.execute("UPDATE memory_control SET ready=1 WHERE singleton=1")
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                conn.executemany(
                    "UPDATE memory_slice_jobs SET status='done', error=NULL, "
                    "flex_failures=0, retry_at=0 WHERE id=?",
                    [(sid,) for sid in snapshot["ids"]],
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {
            "committed": True,
            "profiles_written": profiles_written,
            "chronicles_written": chronicles_written,
        }

    def finish_slice_batch(
        self, scope: str, batch_id: str, ids: list[str], status: str, *, error: str | None = None
    ) -> None:
        clean, shash, _ = self.db_path(scope)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    "UPDATE memory_slice_jobs SET status=?, error=?, retry_at=0 "
                    "WHERE id=? AND batch_id=?",
                    [
                        (
                            status,
                            (error or status)[:64] if status != "done" else None,
                            sid,
                            batch_id,
                        )
                        for sid in ids
                    ],
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def requeue_failed(self, scope: str) -> int:
        clean, shash, _ = self.db_path(scope)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return 0
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE memory_slice_jobs SET status='pending', attempt=NULL, batch_id=NULL, "
                    "attempted_at=NULL, error=NULL, flex_failures=0, retry_at=0 "
                    "WHERE status='failed'"
                )
                conn.execute("COMMIT")
                return max(0, int(cur.rowcount or 0))
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Admin View, Stats, Edit, Enable, Clear, Prune, List
    # ------------------------------------------------------------------

    def _read_entries(self, conn: sqlite3.Connection, shash: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for r in conn.execute(
            "SELECT member_id, slot, payload, expires, locked, deleted "
            "FROM member_profiles LIMIT ?",
            (MAX_ENTRIES,),
        ).fetchall():
            ident = f"p:{r['member_id']}:{r['slot']}"
            data = self.vault.open(self._ctx(shash, ident), r["payload"])
            result.append(
                {
                    "id": ident,
                    "kind": "profile",
                    "member_id": str(r["member_id"]),
                    "slot": str(r["slot"]),
                    **data,
                    "expires": float(r["expires"]),
                    "locked": bool(r["locked"]),
                    "deleted": bool(r["deleted"]),
                }
            )
        for r in conn.execute(
            "SELECT id, payload, heat, locked, deleted FROM chronicle_events LIMIT ?",
            (MAX_ENTRIES,),
        ).fetchall():
            cid = str(r["id"])
            data = self.vault.open(self._ctx(shash, f"e:{cid}"), r["payload"])
            result.append(
                {
                    "id": f"e:{cid}",
                    "kind": "chronicle",
                    **data,
                    "heat": int(r["heat"]),
                    "expires": 0.0,
                    "locked": bool(r["locked"]),
                    "deleted": bool(r["deleted"]),
                }
            )
        return result

    def view(self, scope: str, *, query: str = "") -> dict[str, Any]:
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return {
                "epoch": 0,
                "version": 0,
                "ready": False,
                "enabled": True,
                "entries": [],
                "jobs": {},
                "flex_retry": None,
                "mirror_enabled": False,
                "mirror": {"last_success": None, "last_error": None, "digest": None},
            }
        conn, _clean, shash = opened
        try:
            meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
            rrow = conn.execute(
                "SELECT epoch, version FROM rolling_state WHERE singleton=1"
            ).fetchone()
            crow = conn.execute(
                "SELECT ready, mirror_enabled, mirror_payload FROM memory_control WHERE singleton=1"
            ).fetchone()
            entries = self._read_entries(conn, shash)
            jobs = dict(
                conn.execute(
                    "SELECT CASE WHEN status='attempted' "
                    "AND (attempted_at IS NULL OR attempted_at<?) "
                    "THEN 'unconfirmed' ELSE status END, COUNT(*) "
                    "FROM memory_slice_jobs GROUP BY 1",
                    (_PROCESS_STARTED_AT,),
                ).fetchall()
            )
            mstate = (
                self.vault.open(self._ctx(shash, "mirror"), crow["mirror_payload"])
                if crow["mirror_payload"]
                else {}
            )
        finally:
            conn.close()
        q = query.strip().casefold()
        filtered = [
            e for e in entries if not q or q in (e["id"] + str(e.get("text", ""))).casefold()
        ]
        return {
            "epoch": int(rrow["epoch"]),
            "version": int(rrow["version"]),
            "ready": bool(crow["ready"]),
            "enabled": bool(meta["enabled"]) if meta else True,
            "entries": filtered,
            "jobs": jobs,
            "flex_retry": None,
            "mirror_enabled": bool(crow["mirror_enabled"])
            if crow["mirror_enabled"] is not None
            else False,
            "mirror": {k: mstate.get(k) for k in ("last_success", "last_error", "digest")},
        }

    def stats(
        self,
        scope: str,
        *,
        now: float | None = None,
        recent_window_seconds: float = RECENT_SLICE_WINDOW_SECONDS,
    ) -> dict[str, Any]:
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return {
                "enabled": True,
                "epoch": 0,
                "version": 0,
                "ready": False,
                "dual_entries_count": 0,
                "dual_chars": 0,
                "archive_failed_slices": 0,
                "archive_unconfirmed_slices": 0,
                "recent_failed_slices": 0,
                "legacy_failed_slices": 0,
                "recent_unconfirmed_slices": 0,
                "legacy_unconfirmed_slices": 0,
                "flex_retry": None,
            }
        conn, _clean, shash = opened
        ts = float(self._now() if now is None else now)
        recent_cutoff = ts - max(0.0, float(recent_window_seconds))
        try:
            meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
            rrow = conn.execute(
                "SELECT epoch, version FROM rolling_state WHERE singleton=1"
            ).fetchone()
            crow = conn.execute("SELECT ready FROM memory_control WHERE singleton=1").fetchone()
            entries = self._read_entries(conn, shash)
            active = [
                e for e in entries if not e["deleted"] and (e["expires"] == 0 or e["expires"] > ts)
            ]
            recent_failed = 0
            legacy_failed = 0
            recent_unconfirmed = 0
            legacy_unconfirmed = 0
            for r in conn.execute(
                "SELECT "
                "CASE WHEN j.status='attempted' "
                "AND (j.attempted_at IS NULL OR j.attempted_at<?) "
                "THEN 'unconfirmed' ELSE j.status END AS eff_status, "
                "CASE WHEN COALESCE(NULLIF(j.attempted_at, 0), c.created) IS NULL "
                "OR COALESCE(NULLIF(j.attempted_at, 0), c.created)>=? "
                "THEN 1 ELSE 0 END AS is_recent, "
                "COUNT(*) AS cnt "
                "FROM memory_slice_jobs j "
                "LEFT JOIN cold_history_slices c ON c.id = j.id "
                "GROUP BY eff_status, is_recent",
                (_PROCESS_STARTED_AT, recent_cutoff),
            ).fetchall():
                st_name = str(r["eff_status"])
                cnt = int(r["cnt"] or 0)
                is_recent = bool(r["is_recent"])
                if st_name == "failed":
                    if is_recent:
                        recent_failed += cnt
                    else:
                        legacy_failed += cnt
                elif st_name == "unconfirmed":
                    if is_recent:
                        recent_unconfirmed += cnt
                    else:
                        legacy_unconfirmed += cnt
        finally:
            conn.close()
        return {
            "enabled": bool(meta["enabled"]) if meta else True,
            "epoch": int(rrow["epoch"]),
            "version": int(rrow["version"]),
            "ready": bool(crow["ready"]) if crow else False,
            "dual_entries_count": len(active),
            "dual_chars": sum(len(str(e.get("text", ""))) for e in active),
            "archive_failed_slices": recent_failed + legacy_failed,
            "archive_unconfirmed_slices": recent_unconfirmed + legacy_unconfirmed,
            "recent_failed_slices": recent_failed,
            "legacy_failed_slices": legacy_failed,
            "recent_unconfirmed_slices": recent_unconfirmed,
            "legacy_unconfirmed_slices": legacy_unconfirmed,
            "flex_retry": None,
        }

    def edit_many(self, scope: str, *, version: int, edits: list[dict[str, Any]]) -> dict[str, Any]:
        clean, shash, _ = self.db_path(scope)
        now = self._now()
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                raise ApiError(404, "session_not_found", "Session database does not exist.")
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur_ver = int(
                    conn.execute("SELECT version FROM rolling_state WHERE singleton=1").fetchone()[
                        "version"
                    ]
                )
                if cur_ver != int(version):
                    raise ApiError(409, "session_changed", "Session version mismatch.")
                entries = {e["id"]: e for e in self._read_entries(conn, shash)}
                for edit in edits:
                    ident = str(edit.get("id") or "")
                    action = str(edit.get("action") or "")
                    if ident not in entries or action not in {"edit", "delete", "unlock"}:
                        raise ApiError(422, "validation_error", f"Invalid edit for '{ident}'.")
                    entry = entries[ident]
                    data = {
                        k: v
                        for k, v in entry.items()
                        if k
                        not in {
                            "id",
                            "kind",
                            "member_id",
                            "slot",
                            "expires",
                            "locked",
                            "deleted",
                            "heat",
                        }
                    }
                    if action == "edit":
                        txt = str(edit.get("text") or "")
                        max_len = 300 if entry["kind"] == "profile" else 500
                        if not 1 <= len(txt) <= max_len:
                            raise ApiError(
                                422, "validation_error", "Edited text length out of bounds."
                            )
                        data["text"] = txt
                    elif action == "delete":
                        data["text"] = ""
                    locked = int(action != "unlock")
                    deleted = int(action == "delete" or (action == "unlock" and entry["deleted"]))
                    payload = self.vault.seal(self._ctx(shash, ident), data)
                    if ident.startswith("p:"):
                        _, uid, slot = ident.split(":", 2)
                        expiry = (
                            float(edit.get("expires", 0))
                            if action == "edit"
                            else float(entry["expires"])
                        )
                        if (
                            slot == "state"
                            and action == "edit"
                            and not (now < expiry <= now + 14 * 86400.0)
                        ):
                            raise ApiError(
                                422,
                                "validation_error",
                                "State slot requires expiry within 14 days.",
                            )
                        conn.execute(
                            "UPDATE member_profiles SET payload=?, expires=?, "
                            "locked=?, deleted=?, updated=? "
                            "WHERE member_id=? AND slot=?",
                            (payload, expiry, locked, deleted, now, uid, slot),
                        )
                    else:
                        cid = ident[2:]
                        if action == "edit":
                            vec = seal_vector_blob(
                                self.vault,
                                self._ctx(shash, f"v:{cid}"),
                                hash_vector_192(data["text"]),
                            )
                        else:
                            vec = conn.execute(
                                "SELECT vector FROM chronicle_events WHERE id=?", (cid,)
                            ).fetchone()["vector"]
                        conn.execute(
                            "UPDATE chronicle_events SET payload=?, vector=?, "
                            "locked=?, deleted=?, updated=? WHERE id=?",
                            (payload, vec, locked, deleted, now, cid),
                        )
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"status": "saved", "version": int(version) + 1}

    def set_enabled(self, scope: str, enabled: bool) -> dict[str, Any]:
        clean, shash, _ = self.db_path(scope)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=True, readonly=False)
            assert opened is not None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE session_meta SET enabled=? WHERE singleton=1", (int(bool(enabled)),)
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"enabled": bool(enabled)}

    def clear(self, scope: str, *, epoch: int | None = None) -> dict[str, Any]:
        clean, shash, _ = self.db_path(scope)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=True, readonly=False)
            assert opened is not None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                rrow = conn.execute(
                    "SELECT epoch, version FROM rolling_state WHERE singleton=1"
                ).fetchone()
                next_epoch = (
                    max(int(rrow["epoch"]) + 1, int(epoch))
                    if epoch is not None
                    else int(rrow["epoch"]) + 1
                )
                next_version = int(rrow["version"]) + 1
                conn.execute("DELETE FROM member_profiles")
                conn.execute("DELETE FROM chronicle_events")
                conn.execute("DELETE FROM memory_slice_jobs")
                conn.execute("DELETE FROM cold_history_slices")
                conn.execute("DELETE FROM memory_covered")
                conn.execute("UPDATE memory_control SET ready=0 WHERE singleton=1")
                conn.execute(
                    "UPDATE rolling_state SET summary=NULL, expires=0, epoch=?, version=? "
                    "WHERE singleton=1",
                    (next_epoch, next_version),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"status": "reset", "epoch": next_epoch, "version": next_version}

    def prune(
        self,
        scope: str,
        *,
        cold_slice_days: int = 60,
        soft_delete_days: int = 30,
        locked_tombstone_days: int = 90,
        now: float | None = None,
    ) -> dict[str, int]:
        clean, shash, _ = self.db_path(scope)
        ts = float(self._now() if now is None else now)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return {"cold_history_slices": 0, "member_profiles": 0, "chronicle_events": 0}
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                slice_cut = ts - max(1, int(cold_slice_days)) * 86400.0
                soft_cut = ts - max(1, int(soft_delete_days)) * 86400.0
                lock_cut = ts - max(int(soft_delete_days), int(locked_tombstone_days)) * 86400.0
                old_ids = [
                    str(r["id"])
                    for r in conn.execute(
                        "SELECT c.id FROM cold_history_slices c "
                        "JOIN memory_slice_jobs j ON j.id=c.id "
                        "WHERE j.status='done' AND c.created<=?",
                        (slice_cut,),
                    ).fetchall()
                ]
                for sid in old_ids:
                    conn.execute("DELETE FROM memory_slice_jobs WHERE id=?", (sid,))
                    conn.execute("DELETE FROM cold_history_slices WHERE id=?", (sid,))
                p_cur = conn.execute(
                    "DELETE FROM member_profiles "
                    "WHERE (slot='state' AND locked=0 AND expires>0 AND expires<=?) "
                    "OR (deleted=1 AND ((locked=0 AND updated<=?) OR (locked=1 AND updated<=?)))",
                    (ts, soft_cut, lock_cut),
                )
                c_cur = conn.execute(
                    "DELETE FROM chronicle_events WHERE deleted=1 "
                    "AND ((locked=0 AND updated<=?) OR (locked=1 AND updated<=?))",
                    (soft_cut, lock_cut),
                )
                conn.execute("COMMIT")
                return {
                    "cold_history_slices": len(old_ids),
                    "member_profiles": max(0, int(p_cur.rowcount or 0)),
                    "chronicle_events": max(0, int(c_cur.rowcount or 0)),
                }
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_sessions(
        self,
        *,
        now: float | None = None,
        recent_window_seconds: float = RECENT_SLICE_WINDOW_SECONDS,
    ) -> list[dict[str, Any]]:
        if not self.sessions_dir.exists():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(self.sessions_dir.glob("*.sqlite3")):
            shash = path.stem
            if not re.fullmatch(r"[a-f0-9]{64}", shash):
                continue
            try:
                conn = open_sqlite(
                    path, readonly=True, durable=self.s.sqlite_durable, root=self.s.memory_data_dir
                )
                try:
                    row = conn.execute(
                        "SELECT identity FROM session_meta WHERE singleton=1"
                    ).fetchone()
                    if row is None:
                        continue
                    scope = str(self.vault.open(f"session:{shash}", row["identity"]))
                finally:
                    conn.close()
                st = self.stats(scope, now=now, recent_window_seconds=recent_window_seconds)
                out.append({"scope": scope, "scope_hash": shash, **st})
            except Exception:
                continue
        return out
