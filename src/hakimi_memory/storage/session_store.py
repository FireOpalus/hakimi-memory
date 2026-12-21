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
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..auth import ApiError, contains_secret, redact_secrets, scope_hash, validate_session_scope
from ..config import Settings
from ..pipeline.embedder import build_titled_doc_text, doc_doc_cos_threshold
from ..vault import (
    _CJK_GLUE_BIGRAMS,
    Vault,
    cosine_similarity_blobs,
    hash_vector_192,
    hybrid_score,
    is_semantic_blob,
    resolve_vector_similarity,
    seal_vector_blob,
    semantic_blob_to_numpy,
    tokenize_cjk_terms,
    try_open_vector_blob,
    weighted_lexical_overlap_norm,
)
from .sqlite_util import (
    build_fts5_match_query,
    check_not_symlink,
    cjk_fts_text,
    db_fingerprint,
    ensure_private_db_file,
    open_sqlite,
)

MAX_ENTRIES = 512
VALID_SLOTS = frozenset({"alias", "preferences", "boundaries", "state", "relationship"})
VALID_CATEGORIES = frozenset({"event", "milestone", "slang", "habit", "consensus", "open_question"})
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_COMPATIBLE_CATEGORY_PAIRS = frozenset(
    {
        frozenset(("event", "milestone")),
        frozenset(("slang", "habit")),
    }
)


def _categories_compatible(cat_a: str, cat_b: str) -> bool:
    if cat_a == cat_b:
        return True
    return frozenset((cat_a, cat_b)) in _COMPATIBLE_CATEGORY_PAIRS


def _merged_category(old_cat: str, new_cat: str) -> str:
    if old_cat == new_cat:
        return new_cat
    pair = {old_cat, new_cat}
    if "milestone" in pair:
        return "milestone"
    if "habit" in pair:
        return "habit"
    return new_cat


FLEX_CAPACITY_DELAYS = (60, 120)
RECENT_SLICE_WINDOW_DAYS = 7
RECENT_SLICE_WINDOW_SECONDS = RECENT_SLICE_WINDOW_DAYS * 86400.0
MAX_CACHED_SESSIONS = 16
MAX_INDEXED_RAW_MESSAGES = 20_000
RAW_PROXIMITY_GAP = 3
DEFAULT_CLAIM_MAX_SLICES = 16
DEFAULT_CLAIM_MAX_MESSAGES = 60
DEFAULT_CLAIM_MAX_CHARS = 18_000
_PROCESS_STARTED_AT = time.time()


@dataclass(frozen=True, slots=True)
class _ChronicleDoc:
    id: str
    topic: str
    text: str
    tags: tuple[str, ...]
    terms: frozenset[str]
    heat: int
    updated: float
    legacy_vec: bytes | None


@dataclass(frozen=True, slots=True)
class _RawMessageDoc:
    seq: int
    created_at: float
    role: str
    user_id: str
    speaker: str
    text: str
    terms: frozenset[str]


class _SessionIndexSnapshot:
    """In-memory zero-disk-plaintext CJK FTS5 + NumPy snapshot for one isolated Zone 1 scope."""

    def __init__(self, signature: tuple[Any, ...]) -> None:
        self.signature = signature
        self.chronicles: dict[str, _ChronicleDoc] = {}
        self.sem_ids: list[str] = []
        self.sem_id_to_idx: dict[str, int] = {}
        self.sem_matrix: np.ndarray | None = None
        self.sem_dim: int = 0
        self.raw_by_seq: dict[int, _RawMessageDoc] = {}
        self.raw_seqs: list[int] = []
        self.fts = sqlite3.connect(":memory:", check_same_thread=False)
        self.fts.execute("PRAGMA temp_store=MEMORY")
        weakref.finalize(self, self.fts.close)
        self.fts.execute(
            "CREATE VIRTUAL TABLE fts_chronicles USING fts5("
            "cid UNINDEXED, tokens, tokenize='unicode61')"
        )
        self.fts.execute(
            "CREATE VIRTUAL TABLE fts_raw USING fts5(seq UNINDEXED, tokens, tokenize='unicode61')"
        )
        self.fts_lock = threading.Lock()


_SESSION_NOISE_CHARS: frozenset[str] = frozenset(
    "的了是在我有和就不人都一个上也很到说要去你会着没看这那吧吗呢啊哦嗯呀嘛喵"
    "把被给让从对为与及或但而并且之以于么什怎能可做想得地还再又太更最只才已经"
    "他她它其此些每各该某们昨今天明哈嘻嘿喔呃"
)


def _has_strong_lexical_match(
    q_terms: set[str] | frozenset[str],
    doc_terms: set[str] | frozenset[str],
) -> bool:
    """Require at least one discriminative token (filter out pure stopword/glue overlaps)."""
    matched = q_terms & doc_terms
    if not matched:
        return False
    for t in matched:
        if t.isascii():
            if len(t) >= 2:
                return True
            continue
        if len(t) >= 2:
            if t not in _CJK_GLUE_BIGRAMS and not all(ch in _SESSION_NOISE_CHARS for ch in t):
                return True
        elif len(q_terms) <= 2 and t not in _SESSION_NOISE_CHARS:
            return True
    return False


def _format_raw_excerpt(
    msg: _RawMessageDoc,
    prev_msg: _RawMessageDoc | None,
    *,
    tz: Any,
    secrets: list[str],
) -> str:
    clean_body = redact_secrets(" ".join(msg.text.split()), secrets).strip()
    if not clean_body:
        return ""
    speaker = msg.speaker or (
        f"用户{msg.user_id}" if msg.user_id else ("助手" if msg.role == "assistant" else "群友")
    )
    prefix = ""
    if msg.created_at > 0:
        try:
            dt = datetime.fromtimestamp(msg.created_at, tz)
            prefix = f"[{dt.strftime('%m-%d %H:%M')}] "
        except (OSError, OverflowError, ValueError):
            prefix = ""
    line = f"{prefix}{speaker}: {clean_body}"
    if (
        len(clean_body) < 24
        and prev_msg is not None
        and prev_msg.text
        and (
            msg.created_at <= 0
            or prev_msg.created_at <= 0
            or 0.0 <= msg.created_at - prev_msg.created_at <= 300.0
        )
    ):
        prev_body = redact_secrets(" ".join(prev_msg.text.split()), secrets).strip()
        if prev_body:
            prev_speaker = prev_msg.speaker or (
                f"用户{prev_msg.user_id}"
                if prev_msg.user_id
                else ("助手" if prev_msg.role == "assistant" else "群友")
            )
            line = f"{prefix}{prev_speaker}: {prev_body[:70]} | {speaker}: {clean_body}"
    return line[:260]


SESSION_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS session_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        identity BLOB NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
        migrated INTEGER NOT NULL DEFAULT 0,
        archived_owner_legacy INTEGER NOT NULL DEFAULT 0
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
        archived INTEGER NOT NULL DEFAULT 0,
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
        source_id TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chronicle_revisions (
        id TEXT PRIMARY KEY,
        chronicle_id TEXT NOT NULL,
        payload BLOB NOT NULL,
        created REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chronicle_revisions_cid "
    "ON chronicle_revisions(chronicle_id, created DESC)",
    """
    CREATE TABLE IF NOT EXISTS profile_revisions (
        id TEXT PRIMARY KEY,
        member_id TEXT NOT NULL,
        slot TEXT NOT NULL,
        payload BLOB NOT NULL,
        created REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_profile_revisions_ms "
    "ON profile_revisions(member_id, slot, created DESC)",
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
        self._index_cache: OrderedDict[str, _SessionIndexSnapshot] = OrderedDict()
        self._index_guard = threading.Lock()

    @staticmethod
    def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
        return any(
            str(r["name"]) == column for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        )

    @staticmethod
    def _has_table(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None

    @classmethod
    def _migrate_session_schema(cls, conn: sqlite3.Connection) -> None:
        """Idempotently upgrade pre-existing Zone 1 SQLite DBs in place."""
        need_meta_col = not cls._has_column(conn, "session_meta", "archived_owner_legacy")
        need_prof_col = not cls._has_column(conn, "member_profiles", "archived")
        need_chron_col = not cls._has_column(conn, "chronicle_events", "archived")
        need_crev = not cls._has_table(conn, "chronicle_revisions")
        need_prev = not cls._has_table(conn, "profile_revisions")
        if not (need_meta_col or need_prof_col or need_chron_col or need_crev or need_prev):
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            if need_meta_col and not cls._has_column(conn, "session_meta", "archived_owner_legacy"):
                conn.execute(
                    "ALTER TABLE session_meta "
                    "ADD COLUMN archived_owner_legacy INTEGER NOT NULL DEFAULT 0"
                )
            if need_prof_col and not cls._has_column(conn, "member_profiles", "archived"):
                conn.execute(
                    "ALTER TABLE member_profiles ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
                )
            if need_chron_col and not cls._has_column(conn, "chronicle_events", "archived"):
                conn.execute(
                    "ALTER TABLE chronicle_events ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
                )
            if need_crev:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS chronicle_revisions ("
                    "id TEXT PRIMARY KEY, chronicle_id TEXT NOT NULL, "
                    "payload BLOB NOT NULL, created REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chronicle_revisions_cid "
                    "ON chronicle_revisions(chronicle_id, created DESC)"
                )
            if need_prev:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS profile_revisions ("
                    "id TEXT PRIMARY KEY, member_id TEXT NOT NULL, "
                    "slot TEXT NOT NULL, payload BLOB NOT NULL, created REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_profile_revisions_ms "
                    "ON profile_revisions(member_id, slot, created DESC)"
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _invalidate_index(self, shash: str) -> None:
        with self._index_guard:
            self._index_cache.pop(shash, None)

    def _get_or_build_index(
        self,
        conn: sqlite3.Connection,
        shash: str,
        path: Path,
    ) -> _SessionIndexSnapshot:
        rrow = conn.execute("SELECT epoch, version FROM rolling_state WHERE singleton=1").fetchone()
        epoch = int(rrow["epoch"]) if rrow else 0
        version = int(rrow["version"]) if rrow else 0
        srow = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(MAX(created), 0.0) AS max_c "
            "FROM cold_history_slices WHERE epoch=?",
            (epoch,),
        ).fetchone()
        slice_cnt = int(srow["cnt"]) if srow else 0
        slice_max = float(srow["max_c"]) if srow else 0.0
        fp = db_fingerprint(path)
        sig = (fp, epoch, version, slice_cnt, slice_max)

        with self._index_guard:
            cached = self._index_cache.get(shash)
            if cached is not None and cached.signature == sig:
                self._index_cache.move_to_end(shash)
                return cached

        snap = _SessionIndexSnapshot(sig)
        sem_rows: list[tuple[str, np.ndarray]] = []
        chron_fts_batch: list[tuple[str, str]] = []

        chron_where = (
            "WHERE deleted=0 AND archived=0"
            if self._has_column(conn, "chronicle_events", "archived")
            else "WHERE deleted=0"
        )
        crows = conn.execute(
            f"SELECT id, payload, vector, heat, updated FROM chronicle_events "
            f"{chron_where} ORDER BY updated DESC"
        ).fetchall()
        for r in crows:
            cid = str(r["id"])
            try:
                data = self.vault.open(self._ctx(shash, f"e:{cid}"), r["payload"])
            except Exception:
                continue
            vec = try_open_vector_blob(self.vault, self._ctx(shash, f"v:{cid}"), r["vector"])
            topic = str(data.get("topic") or "")
            text = str(data.get("text") or "")
            tags = tuple(str(t) for t in (data.get("tags") or []) if str(t).strip())
            full_text = f"{topic} {text} {' '.join(tags)}".strip()
            sem_arr = semantic_blob_to_numpy(vec) if is_semantic_blob(vec) else None
            leg_vec = vec if (vec is not None and sem_arr is None) else None
            doc = _ChronicleDoc(
                id=cid,
                topic=topic,
                text=text,
                tags=tags,
                terms=frozenset(tokenize_cjk_terms(full_text)),
                heat=int(r["heat"]),
                updated=float(r["updated"]),
                legacy_vec=leg_vec,
            )
            snap.chronicles[cid] = doc
            if sem_arr is not None:
                if snap.sem_dim == 0:
                    snap.sem_dim = int(sem_arr.shape[0])
                if int(sem_arr.shape[0]) == snap.sem_dim:
                    sem_rows.append((cid, sem_arr))
            fts_tokens = cjk_fts_text(full_text)
            if fts_tokens:
                chron_fts_batch.append((cid, fts_tokens))

        if sem_rows:
            snap.sem_ids = [cid for cid, _ in sem_rows]
            snap.sem_id_to_idx = {cid: idx for idx, cid in enumerate(snap.sem_ids)}
            snap.sem_matrix = np.vstack([arr for _, arr in sem_rows]).astype(np.float32, copy=False)

        raw_map: dict[int, _RawMessageDoc] = {}
        srows = conn.execute(
            "SELECT id, payload, created FROM cold_history_slices "
            "WHERE epoch=? ORDER BY created ASC, id ASC",
            (epoch,),
        ).fetchall()
        for sr in srows:
            sid = str(sr["id"])
            slice_ts = float(sr["created"] or 0.0)
            try:
                msgs = self.vault.open(self._ctx(shash, f"cold:{sid}"), sr["payload"])
            except Exception:
                continue
            if not isinstance(msgs, list):
                continue
            for idx, m in enumerate(msgs):
                if not isinstance(m, dict):
                    continue
                raw_txt = str(m.get("text") or "").strip()
                if not raw_txt or raw_txt.startswith("[协议事件"):
                    continue
                seq = int(m.get("seq", idx + 1))
                if seq in raw_map:
                    continue
                created_val = m.get("memory_created_at") or m.get("created_at") or slice_ts
                try:
                    created_ts = float(created_val)
                except (TypeError, ValueError):
                    created_ts = slice_ts
                speaker = str(m.get("speaker") or m.get("sender_nickname") or "").strip()[:48]
                user_id = str(m.get("user_id") or "").strip()[:48]
                role = str(m.get("role") or "user").strip()[:16]
                searchable = f"{speaker} {raw_txt}".strip()
                raw_map[seq] = _RawMessageDoc(
                    seq=seq,
                    created_at=created_ts,
                    role=role,
                    user_id=user_id,
                    speaker=speaker,
                    text=raw_txt[:1000],
                    terms=frozenset(tokenize_cjk_terms(searchable)),
                )

        ordered_seqs = sorted(raw_map)
        if len(ordered_seqs) > MAX_INDEXED_RAW_MESSAGES:
            ordered_seqs = ordered_seqs[-MAX_INDEXED_RAW_MESSAGES:]
        raw_fts_batch: list[tuple[str, str]] = []
        for seq in ordered_seqs:
            mdoc = raw_map[seq]
            snap.raw_by_seq[seq] = mdoc
            snap.raw_seqs.append(seq)
            fts_tokens = cjk_fts_text(f"{mdoc.speaker} {mdoc.text}")
            if fts_tokens:
                raw_fts_batch.append((str(seq), fts_tokens))

        with snap.fts_lock:
            if chron_fts_batch:
                snap.fts.executemany(
                    "INSERT INTO fts_chronicles(cid, tokens) VALUES (?, ?)",
                    chron_fts_batch,
                )
            if raw_fts_batch:
                snap.fts.executemany(
                    "INSERT INTO fts_raw(seq, tokens) VALUES (?, ?)",
                    raw_fts_batch,
                )
            snap.fts.commit()

        with self._index_guard:
            self._index_cache[shash] = snap
            self._index_cache.move_to_end(shash)
            while len(self._index_cache) > MAX_CACHED_SESSIONS:
                self._index_cache.popitem(last=False)
        return snap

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
            if not readonly:
                self._migrate_session_schema(conn)
        except BaseException:
            conn.close()
            raise
        return conn, clean, shash

    def _ctx(self, shash: str, suffix: str) -> str:
        return f"session:{shash}:{suffix}"

    # ------------------------------------------------------------------
    # Prefetch & Reverse Resonance (strictly read-only, single scope DB)
    # ------------------------------------------------------------------

    def _search_chronicles_in_snapshot(
        self,
        snap: _SessionIndexSnapshot,
        *,
        query: str,
        query_vector: bytes | None,
        limit: int,
        now: float,
    ) -> list[tuple[float, _ChronicleDoc]]:
        if not snap.chronicles:
            return []
        q_clean = str(query or "").strip()
        q_terms = tokenize_cjk_terms(q_clean) if q_clean else set()
        sem_qvec = query_vector if is_semantic_blob(query_vector) else None
        q_arr = semantic_blob_to_numpy(sem_qvec) if sem_qvec is not None else None
        leg_qvec = hash_vector_192(q_clean) if q_clean else None
        if not q_terms and q_arr is None:
            return []

        bm25_ranks: dict[str, int] = {}
        fts_q = build_fts5_match_query(q_clean) if q_clean else ""
        if fts_q:
            with snap.fts_lock:
                try:
                    rows = snap.fts.execute(
                        "SELECT cid FROM fts_chronicles WHERE fts_chronicles MATCH ? "
                        "ORDER BY bm25(fts_chronicles) LIMIT 64",
                        (fts_q,),
                    ).fetchall()
                    bm25_ranks = {str(r[0]): idx for idx, r in enumerate(rows)}
                except sqlite3.OperationalError:
                    bm25_ranks = {}

        sem_scores: dict[str, float] = {}
        if (
            q_arr is not None
            and snap.sem_matrix is not None
            and snap.sem_dim == int(q_arr.shape[0])
        ):
            dots = snap.sem_matrix @ q_arr
            for cid, idx in snap.sem_id_to_idx.items():
                val = float(dots[idx])
                if math.isfinite(val):
                    sem_scores[cid] = max(0.0, min(1.0, val))

        hits: list[tuple[float, float, _ChronicleDoc]] = []
        for cid, doc in snap.chronicles.items():
            if cid in sem_scores:
                vec_sim = sem_scores[cid]
                used_sem = True
            elif doc.legacy_vec is not None:
                vec_sim, used_sem = resolve_vector_similarity(
                    doc.legacy_vec, semantic_query_vec=None, legacy_query_vec=leg_qvec
                )
            else:
                vec_sim, used_sem = (0.0, q_arr is not None)

            lex_norm = (
                weighted_lexical_overlap_norm(q_terms, doc.terms, doc_term_count=len(doc.terms))
                if q_terms
                else 0.0
            )
            strong_lex = _has_strong_lexical_match(q_terms, doc.terms) if q_terms else False
            fts_rank = bm25_ranks.get(cid)

            if used_sem:
                if not (
                    vec_sim >= 0.42
                    or (fts_rank is not None and strong_lex and lex_norm >= 0.18)
                    or (vec_sim >= 0.34 and strong_lex and lex_norm >= 0.12)
                ):
                    continue
            else:
                if not (
                    (fts_rank is not None and strong_lex and lex_norm >= 0.18)
                    or (strong_lex and lex_norm >= 0.28)
                    or vec_sim >= 0.38
                ):
                    continue

            score = hybrid_score(
                vec_sim,
                lex_norm,
                used_semantic=used_sem,
                age_seconds=now - doc.updated,
                recency_weight=0.06,
                heat=doc.heat,
                heat_step=0.005,
            )
            if fts_rank is not None and strong_lex:
                score = min(0.998, score + 0.10 / (1.0 + 0.25 * fts_rank))
            hits.append((score, doc.updated, doc))

        hits.sort(key=lambda x: (x[0], x[1]), reverse=True)
        bounded = max(1, min(int(limit), 10))
        return [(h[0], h[2]) for h in hits[:bounded]]

    def _search_raw_in_snapshot(
        self,
        snap: _SessionIndexSnapshot,
        *,
        query: str,
        raw_limit: int,
        now: float,
        exclude_texts: Sequence[str] = (),
    ) -> list[str]:
        if raw_limit <= 0 or not snap.raw_by_seq:
            return []
        q_clean = str(query or "").strip()
        if not q_clean:
            return []
        q_terms = tokenize_cjk_terms(q_clean)
        fts_q = build_fts5_match_query(q_clean)
        if not q_terms or not fts_q:
            return []

        with snap.fts_lock:
            try:
                rows = snap.fts.execute(
                    "SELECT seq FROM fts_raw WHERE fts_raw MATCH ? ORDER BY bm25(fts_raw) LIMIT 48",
                    (fts_q,),
                ).fetchall()
            except sqlite3.OperationalError:
                return []

        if not rows:
            return []

        scored: list[tuple[float, float, int, _RawMessageDoc]] = []
        for rank, row in enumerate(rows):
            try:
                seq = int(row[0])
            except (TypeError, ValueError):
                continue
            doc = snap.raw_by_seq.get(seq)
            if doc is None:
                continue
            if not _has_strong_lexical_match(q_terms, doc.terms):
                continue
            lex_norm = weighted_lexical_overlap_norm(
                q_terms, doc.terms, doc_term_count=len(doc.terms)
            )
            if lex_norm < 0.20:
                continue
            age = max(0.0, now - doc.created_at) if doc.created_at > 0 else 0.0
            recency = 0.08 * math.exp(-age / 2592000.0) if doc.created_at > 0 else 0.0
            role_bonus = 0.03 if doc.role == "user" else 0.0
            score = 0.72 * lex_norm + (0.20 / (1.0 + 0.25 * rank)) + recency + role_bonus
            scored.append((score, doc.created_at, seq, doc))

        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        secrets = self.s.configured_secrets()
        seq_pos = {seq: idx for idx, seq in enumerate(snap.raw_seqs)}
        selected_seqs: list[int] = []
        out: list[str] = []
        for _score, _ts, seq, doc in scored:
            if any(abs(seq - prev_seq) <= RAW_PROXIMITY_GAP for prev_seq in selected_seqs):
                continue
            if any(doc.text and doc.text in chron for chron in exclude_texts):
                continue
            pos = seq_pos.get(seq)
            prev_doc = (
                snap.raw_by_seq.get(snap.raw_seqs[pos - 1]) if pos is not None and pos > 0 else None
            )
            formatted = _format_raw_excerpt(doc, prev_doc, tz=self.s.tz, secrets=secrets)
            if not formatted:
                continue
            selected_seqs.append(seq)
            out.append(formatted)
            if len(out) >= raw_limit:
                break
        return out

    def active_profiles_for_members(
        self,
        scope: str,
        member_ids: Sequence[str],
        *,
        now: float | None = None,
        limit: int = 32,
    ) -> list[dict[str, Any]]:
        """Read current active member_profiles for a bounded set of member IDs."""
        clean_ids = list(dict.fromkeys(str(m).strip() for m in member_ids if str(m).strip()))[:32]
        if not clean_ids:
            return []
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return []
        conn, _clean, shash = opened
        ts = float(self._now() if now is None else now)
        try:
            ph = ",".join("?" for _ in clean_ids)
            prof_arch_clause = (
                "AND archived=0 " if self._has_column(conn, "member_profiles", "archived") else ""
            )
            rows = conn.execute(
                f"SELECT member_id, slot, payload FROM member_profiles "
                f"WHERE member_id IN ({ph}) AND deleted=0 {prof_arch_clause}"
                "AND (expires=0 OR expires>?) "
                "ORDER BY updated DESC LIMIT ?",
                (*clean_ids, ts, max(1, int(limit))),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                mid = str(r["member_id"])
                slot = str(r["slot"])
                try:
                    data = self.vault.open(self._ctx(shash, f"p:{mid}:{slot}"), r["payload"])
                except Exception:
                    continue
                txt = str(data.get("text") or "").strip()
                if txt:
                    out.append({"member_id": mid, "slot": slot, "text": txt[:200]})
            return out
        finally:
            conn.close()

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
        raw_limit: int | None = None,
    ) -> dict[str, Any]:
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return {
                "enabled": True,
                "speaker_profile": {},
                "chronicle_recall": [],
                "raw_recall": [],
            }
        conn, clean, shash = opened
        _, _, path = self.db_path(clean)
        now = self._now()
        try:
            meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
            if not meta or not meta["enabled"]:
                return {
                    "enabled": False,
                    "speaker_profile": {},
                    "chronicle_recall": [],
                    "raw_recall": [],
                }

            speaker_profile: dict[str, str] = {}
            mentioned_profiles: dict[str, dict[str, str]] = {}
            if allow_dual_profile:
                prof_arch_clause = (
                    "AND archived=0 "
                    if self._has_column(conn, "member_profiles", "archived")
                    else ""
                )
                rows = conn.execute(
                    f"SELECT slot, payload FROM member_profiles "
                    f"WHERE member_id=? AND deleted=0 {prof_arch_clause}"
                    "AND (expires=0 OR expires>?)",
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
                        f"AND deleted=0 {prof_arch_clause}AND (expires=0 OR expires>?)",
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
            raw_found: list[str] = []
            if recall:
                snap = self._get_or_build_index(conn, shash, path)
                chron_hits = self._search_chronicles_in_snapshot(
                    snap,
                    query=query,
                    query_vector=query_vector,
                    limit=limit,
                    now=now,
                )
                found = [doc.text[:350] for _, doc in chron_hits]
                eff_raw_limit = (
                    int(self.s.session_raw_recall_slots)
                    if raw_limit is None
                    else max(0, min(int(raw_limit), 4))
                )
                if eff_raw_limit > 0:
                    raw_found = self._search_raw_in_snapshot(
                        snap,
                        query=query,
                        raw_limit=eff_raw_limit,
                        now=now,
                        exclude_texts=found,
                    )
        finally:
            conn.close()

        res: dict[str, Any] = {
            "enabled": True,
            "speaker_profile": speaker_profile,
            "chronicle_recall": found,
            "raw_recall": raw_found,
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
        conn, clean, shash = opened
        _, _, path = self.db_path(clean)
        ts = float(self._now() if now is None else now)
        try:
            meta = conn.execute("SELECT enabled FROM session_meta WHERE singleton=1").fetchone()
            if not meta or not meta["enabled"]:
                return []
            snap = self._get_or_build_index(conn, shash, path)
            ranked = self._search_chronicles_in_snapshot(
                snap,
                query=q_clean,
                query_vector=sem_qvec,
                limit=max(1, min(int(limit), 10)),
                now=ts,
            )
            return [
                {
                    "id": f"e:{doc.id}",
                    "source": "dual_memory",
                    "topic": doc.topic,
                    "text": doc.text[:350],
                    "score": round(score, 4),
                    "entities": list(doc.tags),
                }
                for score, doc in ranked
            ]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Direct Chronicle Write, Cold Slices & Extraction Commits
    # ------------------------------------------------------------------

    def _save_chronicle_revision(
        self,
        conn: sqlite3.Connection,
        shash: str,
        chronicle_id: str,
        old_data: dict[str, Any],
        *,
        heat: int,
        updated: float,
        source_id: str,
        created_at: float,
    ) -> str:
        rev_id = f"crev_{uuid.uuid4().hex[:20]}"
        rev_payload = {
            **old_data,
            "heat": int(heat),
            "updated": float(updated),
            "source_id": str(source_id),
        }
        conn.execute(
            "INSERT INTO chronicle_revisions(id, chronicle_id, payload, created) VALUES (?,?,?,?)",
            (
                rev_id,
                chronicle_id,
                self.vault.seal(self._ctx(shash, f"cr:{rev_id}"), rev_payload),
                float(created_at),
            ),
        )
        return rev_id

    def _save_profile_revision(
        self,
        conn: sqlite3.Connection,
        shash: str,
        member_id: str,
        slot: str,
        old_data: dict[str, Any],
        *,
        expires: float,
        updated: float,
        source_id: str,
        created_at: float,
    ) -> str:
        rev_id = f"prev_{uuid.uuid4().hex[:20]}"
        rev_payload = {
            **old_data,
            "expires": float(expires),
            "updated": float(updated),
            "source_id": str(source_id),
        }
        conn.execute(
            "INSERT INTO profile_revisions(id, member_id, slot, payload, created) "
            "VALUES (?,?,?,?,?)",
            (
                rev_id,
                member_id,
                slot,
                self.vault.seal(self._ctx(shash, f"pr:{rev_id}"), rev_payload),
                float(created_at),
            ),
        )
        return rev_id

    def _load_chronicle_rows(self, conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT id, payload, vector, heat, created, updated, locked, deleted, "
            "source_id, archived FROM chronicle_events"
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            cid = str(r["id"])
            out[cid] = {
                "id": cid,
                "payload_blob": r["payload"],
                "vector_blob": r["vector"],
                "heat": int(r["heat"]),
                "created": float(r["created"]),
                "updated": float(r["updated"]),
                "locked": int(r["locked"]),
                "deleted": int(r["deleted"]),
                "source_id": str(r["source_id"]),
                "archived": int(r["archived"]),
                "_vec_loaded": False,
                "_vec": None,
                "_data_loaded": False,
                "_data": None,
            }
        return out

    def _row_vec(self, shash: str, entry: dict[str, Any]) -> bytes | None:
        if not entry["_vec_loaded"]:
            entry["_vec"] = try_open_vector_blob(
                self.vault, self._ctx(shash, f"v:{entry['id']}"), entry["vector_blob"]
            )
            entry["_vec_loaded"] = True
        return entry["_vec"]

    def _row_data(self, shash: str, entry: dict[str, Any]) -> dict[str, Any] | None:
        if not entry["_data_loaded"]:
            try:
                opened = self.vault.open(
                    self._ctx(shash, f"e:{entry['id']}"), entry["payload_blob"]
                )
                entry["_data"] = opened if isinstance(opened, dict) else None
            except Exception:
                entry["_data"] = None
            entry["_data_loaded"] = True
        return entry["_data"]

    @staticmethod
    def _demote_for_capacity(
        conn: sqlite3.Connection,
        existing_by_id: dict[str, dict[str, Any]] | None,
        *,
        exclude_id: str,
    ) -> bool:
        """Ensure an active slot (< MAX_ENTRIES) is available for ``exclude_id``.

        Auto-archives lowest-utility unlocked active chronicle(s) when active count >= MAX_ENTRIES.
        Returns ``True`` if ``exclude_id`` is already active or an active slot was freed; returns
        ``False`` when all remaining active slots are locked so no space can be freed below cap.
        """
        already_active = conn.execute(
            "SELECT 1 FROM chronicle_events WHERE id=? AND deleted=0 AND archived=0",
            (exclude_id,),
        ).fetchone()
        if already_active is not None:
            return True
        active_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=0"
            ).fetchone()[0]
        )
        if active_count < MAX_ENTRIES:
            return True
        need = active_count - MAX_ENTRIES + 1
        demote_rows = conn.execute(
            "SELECT id FROM chronicle_events "
            "WHERE deleted=0 AND archived=0 AND locked=0 AND id!=? "
            "ORDER BY heat ASC, updated ASC, created ASC, id ASC LIMIT ?",
            (exclude_id, need),
        ).fetchall()
        if len(demote_rows) < need:
            return False
        for dr in demote_rows:
            did = str(dr["id"])
            conn.execute("UPDATE chronicle_events SET archived=1 WHERE id=?", (did,))
            if existing_by_id is not None and did in existing_by_id:
                existing_by_id[did]["archived"] = 1
        return True

    @staticmethod
    def _demote_profile_for_capacity(
        conn: sqlite3.Connection,
        *,
        exclude_member_id: str,
        exclude_slot: str,
    ) -> bool:
        """Ensure an active slot (< MAX_ENTRIES) is available in member_profiles.

        Auto-archives oldest unlocked active profile(s) when active count >= MAX_ENTRIES.
        Returns ``True`` if ``(exclude_member_id, exclude_slot)`` is already active or an active
        slot was freed; returns ``False`` when all remaining active slots are locked.
        """
        already_active = conn.execute(
            "SELECT 1 FROM member_profiles "
            "WHERE member_id=? AND slot=? AND deleted=0 AND archived=0",
            (exclude_member_id, exclude_slot),
        ).fetchone()
        if already_active is not None:
            return True
        active_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM member_profiles WHERE deleted=0 AND archived=0"
            ).fetchone()[0]
        )
        if active_count < MAX_ENTRIES:
            return True
        need = active_count - MAX_ENTRIES + 1
        demote_rows = conn.execute(
            "SELECT member_id, slot FROM member_profiles "
            "WHERE deleted=0 AND archived=0 AND locked=0 "
            "AND NOT (member_id=? AND slot=?) "
            "ORDER BY updated ASC, member_id ASC, slot ASC LIMIT ?",
            (exclude_member_id, exclude_slot, need),
        ).fetchall()
        if len(demote_rows) < need:
            return False
        for dr in demote_rows:
            conn.execute(
                "UPDATE member_profiles SET archived=1 WHERE member_id=? AND slot=?",
                (str(dr["member_id"]), str(dr["slot"])),
            )
        return True

    def _upsert_or_evolve_chronicle(
        self,
        conn: sqlite3.Connection,
        shash: str,
        existing_by_id: dict[str, dict[str, Any]],
        *,
        topic: str,
        text: str,
        category: str,
        tags: list[str],
        evidence_seqs: list[int],
        source_id: str,
        ts: float,
        sem_vec: bytes | None,
        archive_on_full: bool = False,
    ) -> tuple[bool, str | None, bool]:
        """Commit one chronicle with tombstone guard, semantic merge, and strict 512 active cap.

        When a new active slot is required and all ``MAX_ENTRIES`` active chronicles are locked:
        - If ``archive_on_full=False`` (``record_chronicle``): returns ``(False, None, False)``
          without writing or bumping version so active capacity is never breached.
        - If ``archive_on_full=True`` (``commit_extraction``): stores the chronicle with
          ``archived=1`` so LLM extraction work is preserved in cold archive while keeping
          active count strictly ``<= MAX_ENTRIES``.
        """
        ident = self.vault.digest("chronicle-topic", shash, category, topic.lower())[:24]
        text_vec = hash_vector_192(text)
        legacy_cand_vec = hash_vector_192(f"{text} {' '.join(tags)}")

        # 1. Locked exact-ID & locked-deleted tombstone similarity guard
        for row in existing_by_id.values():
            if not row["locked"]:
                continue
            if row["id"] == ident:
                return False, None, False
            if row["deleted"]:
                old_vec = self._row_vec(shash, row)
                if old_vec is not None:
                    if is_semantic_blob(old_vec):
                        sim = cosine_similarity_blobs(old_vec, sem_vec) if sem_vec else None
                        tomb_thresh = doc_doc_cos_threshold(0.78, self.s.embedding_model)
                    else:
                        sim = cosine_similarity_blobs(old_vec, text_vec)
                        tomb_thresh = 0.78
                    if sim is not None and sim >= tomb_thresh:
                        return False, None, False

        # 2. Exact ID match (in-place update / reactivation of unlocked chronicle)
        if ident in existing_by_id:
            old = existing_by_id[ident]
            if float(old["updated"]) > ts:
                return False, None, False
            was_inactive = bool(old["deleted"] or old["archived"])
            target_archived = 0
            if was_inactive:
                if not self._demote_for_capacity(conn, existing_by_id, exclude_id=ident):
                    if not archive_on_full:
                        return False, None, False
                    target_archived = 1
            old_data = self._row_data(shash, old) if not old["deleted"] else None
            if old_data is not None and (
                str(old_data.get("text") or "") != text or str(old_data.get("topic") or "") != topic
            ):
                self._save_chronicle_revision(
                    conn,
                    shash,
                    ident,
                    old_data,
                    heat=int(old["heat"]),
                    updated=float(old["updated"]),
                    source_id=str(old["source_id"]),
                    created_at=ts,
                )
            merged_tags = (
                list(dict.fromkeys([*(old_data.get("tags") or []), *tags]))[:8]
                if old_data is not None
                else list(tags)[:8]
            )
            merged_seqs = (
                list(dict.fromkeys([*(old_data.get("evidence_seqs") or []), *evidence_seqs]))[:64]
                if old_data is not None
                else list(evidence_seqs)[:64]
            )
            new_data = {
                "topic": topic,
                "category": category,
                "text": text,
                "tags": merged_tags,
                "evidence_seqs": merged_seqs,
            }
            packed = (
                sem_vec
                if sem_vec is not None
                else hash_vector_192(f"{text} {' '.join(merged_tags)}")
            )
            sealed_payload = self.vault.seal(self._ctx(shash, f"e:{ident}"), new_data)
            sealed_vec = seal_vector_blob(self.vault, self._ctx(shash, f"v:{ident}"), packed)
            new_heat = 1 if old["deleted"] else min(int(old["heat"]) + 1, 100)
            cur = conn.execute(
                "UPDATE chronicle_events SET payload=?, vector=?, heat=?, updated=?, "
                "deleted=0, archived=?, source_id=? WHERE id=? AND locked=0 AND updated<=?",
                (
                    sealed_payload,
                    sealed_vec,
                    new_heat,
                    ts,
                    target_archived,
                    source_id[:80],
                    ident,
                    ts,
                ),
            )
            if (cur.rowcount or 0) <= 0:
                return False, None, False
            old.update(
                payload_blob=sealed_payload,
                vector_blob=sealed_vec,
                heat=new_heat,
                updated=ts,
                deleted=0,
                archived=target_archived,
                source_id=source_id[:80],
                _vec_loaded=True,
                _vec=packed,
                _data_loaded=True,
                _data=new_data,
            )
            return True, ident, False

        # 3. Semantic evolution merge into an active unlocked chronicle of compatible category
        sem_merge_thresh = doc_doc_cos_threshold(0.84, self.s.embedding_model)
        new_dates = frozenset(_ISO_DATE_RE.findall(f"{topic} {text}"))
        best_match: tuple[float, dict[str, Any], dict[str, Any], str] | None = None
        for row in existing_by_id.values():
            if row["deleted"] or row["archived"] or row["locked"]:
                continue
            old_data = self._row_data(shash, row)
            if old_data is None:
                continue
            old_cat = str(old_data.get("category") or "event")
            if not _categories_compatible(category, old_cat):
                continue
            if new_dates:
                old_dates = frozenset(
                    _ISO_DATE_RE.findall(
                        f"{old_data.get('topic') or ''} {old_data.get('text') or ''}"
                    )
                )
                if old_dates and old_dates != new_dates:
                    continue
            old_vec = self._row_vec(shash, row)
            if old_vec is None:
                continue
            if is_semantic_blob(old_vec):
                if sem_vec is None:
                    continue
                sim = cosine_similarity_blobs(old_vec, sem_vec)
                thresh = sem_merge_thresh
            else:
                sim_a = cosine_similarity_blobs(old_vec, legacy_cand_vec)
                sim_b = cosine_similarity_blobs(old_vec, text_vec)
                cands = [v for v in (sim_a, sim_b) if v is not None]
                sim = max(cands) if cands else None
                thresh = 0.88
            if sim is not None and sim >= thresh:
                if best_match is None or sim > best_match[0]:
                    best_match = (sim, row, old_data, old_cat)

        if best_match is not None:
            _sim, target, old_data, old_cat = best_match
            target_id = str(target["id"])
            self._save_chronicle_revision(
                conn,
                shash,
                target_id,
                old_data,
                heat=int(target["heat"]),
                updated=float(target["updated"]),
                source_id=str(target["source_id"]),
                created_at=ts,
            )
            merged_tags = list(dict.fromkeys([*(old_data.get("tags") or []), *tags]))[:8]
            merged_seqs = list(
                dict.fromkeys([*(old_data.get("evidence_seqs") or []), *evidence_seqs])
            )[:64]
            eff_cat = _merged_category(old_cat, category)
            eff_updated = max(float(target["updated"]), ts)
            new_heat = min(int(target["heat"]) + 1, 100)
            new_data = {
                "topic": topic,
                "category": eff_cat,
                "text": text,
                "tags": merged_tags,
                "evidence_seqs": merged_seqs,
            }
            packed = (
                sem_vec
                if sem_vec is not None
                else hash_vector_192(f"{text} {' '.join(merged_tags)}")
            )
            sealed_payload = self.vault.seal(self._ctx(shash, f"e:{target_id}"), new_data)
            sealed_vec = seal_vector_blob(self.vault, self._ctx(shash, f"v:{target_id}"), packed)
            conn.execute(
                "UPDATE chronicle_events SET payload=?, vector=?, heat=?, updated=?, source_id=? "
                "WHERE id=? AND locked=0",
                (sealed_payload, sealed_vec, new_heat, eff_updated, source_id[:80], target_id),
            )
            target.update(
                payload_blob=sealed_payload,
                vector_blob=sealed_vec,
                heat=new_heat,
                updated=eff_updated,
                source_id=source_id[:80],
                _vec_loaded=True,
                _vec=packed,
                _data_loaded=True,
                _data=new_data,
            )
            return True, target_id, True

        # 4. Genuine new chronicle: auto-archive lowest-heat unlocked active if at/over strict cap
        target_archived = 0
        if not self._demote_for_capacity(conn, existing_by_id, exclude_id=ident):
            if not archive_on_full:
                return False, None, False
            target_archived = 1
        new_data = {
            "topic": topic,
            "category": category,
            "text": text,
            "tags": list(tags)[:8],
            "evidence_seqs": list(evidence_seqs)[:64],
        }
        packed = sem_vec if sem_vec is not None else hash_vector_192(f"{text} {' '.join(tags[:8])}")
        sealed_payload = self.vault.seal(self._ctx(shash, f"e:{ident}"), new_data)
        sealed_vec = seal_vector_blob(self.vault, self._ctx(shash, f"v:{ident}"), packed)
        conn.execute(
            "INSERT INTO chronicle_events("
            "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
            ") VALUES (?,?,?,1,?,?,0,0,?,?)",
            (ident, sealed_payload, sealed_vec, ts, ts, source_id[:80], target_archived),
        )
        existing_by_id[ident] = {
            "id": ident,
            "payload_blob": sealed_payload,
            "vector_blob": sealed_vec,
            "heat": 1,
            "created": ts,
            "updated": ts,
            "locked": 0,
            "deleted": 0,
            "source_id": source_id[:80],
            "archived": target_archived,
            "_vec_loaded": True,
            "_vec": packed,
            "_data_loaded": True,
            "_data": new_data,
        }
        return True, ident, False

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
        evidence_seqs: Sequence[int] = (),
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
        clean_seqs = list(dict.fromkeys(int(s) for s in evidence_seqs))[:64]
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
                existing_by_id = self._load_chronicle_rows(conn)
                sem_vec = bytes(embedding) if is_semantic_blob(embedding) else None
                recorded, cid, merged = self._upsert_or_evolve_chronicle(
                    conn,
                    shash,
                    existing_by_id,
                    topic=clean_topic,
                    text=clean_text,
                    category=category,
                    tags=clean_tags,
                    evidence_seqs=clean_seqs,
                    source_id=source_id,
                    ts=ts,
                    sem_vec=sem_vec,
                    archive_on_full=False,
                )
                if not recorded or cid is None:
                    conn.execute("COMMIT")
                    return {"recorded": False, "id": None}
                conn.execute("UPDATE memory_control SET ready=1 WHERE singleton=1")
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                conn.execute("COMMIT")
                self._invalidate_index(shash)
                return {"recorded": True, "id": f"e:{cid}", "merged": merged}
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
                self._invalidate_index(shash)
                return {"slice_id": ident, "status": status, "duplicate": False}
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def claim_pending_slices(
        self,
        scope: str,
        *,
        now: float | None = None,
        max_slices: int = DEFAULT_CLAIM_MAX_SLICES,
        max_messages: int = DEFAULT_CLAIM_MAX_MESSAGES,
        max_chars: int = DEFAULT_CLAIM_MAX_CHARS,
    ) -> dict[str, Any] | None:
        clean, shash, _ = self.db_path(scope)
        ts = float(self._now() if now is None else now)
        slice_limit = max(1, int(max_slices))
        msg_limit = max(1, int(max_messages))
        char_limit = max(512, int(max_chars))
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
                    "ORDER BY c.created ASC, c.id ASC LIMIT ?",
                    (epoch, int(ts), slice_limit),
                ).fetchall()
                if not pending:
                    conn.execute("COMMIT")
                    return None
                ids: list[str] = []
                messages: list[dict[str, Any]] = []
                max_created = ts
                total_chars = 0
                for row in pending:
                    sid = str(row["id"])
                    msgs = [
                        m
                        for m in self.vault.open(self._ctx(shash, f"cold:{sid}"), row["payload"])
                        if isinstance(m, dict) and m.get("archive_eligible", True)
                    ]
                    slice_chars = sum(
                        len(str(m.get("text") or "")) + len(str(m.get("speaker") or ""))
                        for m in msgs
                    )
                    if ids and (
                        len(messages) + len(msgs) > msg_limit
                        or total_chars + slice_chars > char_limit
                    ):
                        break
                    ids.append(sid)
                    messages.extend(msgs)
                    total_chars += slice_chars
                    max_created = max(max_created, float(row["created"]))
                batch_id = (
                    f"sb_{self.vault.digest('session-batch', shash, epoch, version, ids)[:24]}"
                )
                conn.executemany(
                    "UPDATE memory_slice_jobs SET status='attempted', batch_id=?, "
                    "attempted_at=?, error=NULL WHERE id=?",
                    [(batch_id, ts, sid) for sid in ids],
                )
                rem_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM cold_history_slices c "
                    "JOIN memory_slice_jobs j ON j.id = c.id "
                    "WHERE c.epoch=? AND j.status='pending' AND (j.retry_at=0 OR j.retry_at<=?)",
                    (epoch, int(ts)),
                ).fetchone()
                remaining_pending = int(rem_row["cnt"]) if rem_row else 0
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
                    "remaining_pending": remaining_pending,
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
                secrets = self.s.configured_secrets()
                for p in profiles:
                    seq = int(p.get("evidence_seq", 0))
                    src = rows_by_seq.get(seq)
                    if not src:
                        continue
                    uid = str(src.get("user_id") or "")
                    slot = str(p.get("slot") or "")
                    quote = str(p.get("quote") or "")
                    p_text = str(p.get("text") or "").strip()[:300]
                    src_text = str(src.get("text") or "")
                    valid_days = int(p.get("valid_days", 0))
                    if (
                        src.get("role") != "user"
                        or uid != str(p.get("member_id") or "")
                        or slot not in VALID_SLOTS
                        or not p_text
                        or not quote
                        or quote not in src_text
                        or contains_secret(p_text, secrets)
                        or contains_secret(quote, secrets)
                        or re.search(r"开玩笑|玩梗|反讽|假的|逗你玩|他们说|据说", src_text)
                        or (slot == "state") != (valid_days > 0)
                        or (kind == "private" and uid != conv_id)
                    ):
                        continue
                    fact_time = float(src.get("created_at") or snapshot["created"])
                    old = conn.execute(
                        "SELECT payload, expires, locked, deleted, archived, updated, source_id "
                        "FROM member_profiles WHERE member_id=? AND slot=?",
                        (uid, slot),
                    ).fetchone()
                    if old and (old["locked"] or float(old["updated"]) > fact_time):
                        continue
                    needs_new_slot = old is None or bool(old["deleted"]) or bool(old["archived"])
                    target_archived = 0
                    if needs_new_slot:
                        if not self._demote_profile_for_capacity(
                            conn, exclude_member_id=uid, exclude_slot=slot
                        ):
                            target_archived = 1
                    if old and not old["deleted"]:
                        try:
                            old_pdata = self.vault.open(
                                self._ctx(shash, f"p:{uid}:{slot}"), old["payload"]
                            )
                        except Exception:
                            old_pdata = None
                        if (
                            isinstance(old_pdata, dict)
                            and str(old_pdata.get("text") or "") != p_text
                        ):
                            self._save_profile_revision(
                                conn,
                                shash,
                                uid,
                                slot,
                                old_pdata,
                                expires=float(old["expires"]),
                                updated=float(old["updated"]),
                                source_id=str(old["source_id"]),
                                created_at=fact_time,
                            )
                    expires = fact_time + valid_days * 86400.0 if valid_days > 0 else 0.0
                    cur = conn.execute(
                        "INSERT INTO member_profiles("
                        "member_id, slot, payload, expires, locked, deleted, updated, "
                        "source_id, archived"
                        ") VALUES (?,?,?,?,0,0,?,?,?) "
                        "ON CONFLICT(member_id, slot) DO UPDATE SET "
                        "payload=excluded.payload, expires=excluded.expires, "
                        "deleted=0, archived=excluded.archived, "
                        "updated=excluded.updated, source_id=excluded.source_id "
                        "WHERE locked=0 AND updated<=excluded.updated",
                        (
                            uid,
                            slot,
                            self.vault.seal(
                                self._ctx(shash, f"p:{uid}:{slot}"),
                                {"text": p_text, "source_seq": seq},
                            ),
                            expires,
                            fact_time,
                            snapshot["id"],
                            target_archived,
                        ),
                    )
                    if (cur.rowcount or 0) > 0:
                        profiles_written += 1

                existing_by_id = self._load_chronicle_rows(conn)
                for idx, ch in enumerate(chronicles):
                    ev_seqs = [int(s) for s in (ch.get("evidence_seqs") or [])]
                    if not ev_seqs or any(s not in rows_by_seq for s in ev_seqs):
                        continue
                    cat = str(ch.get("category") or "event")
                    topic = str(ch.get("topic") or "").strip()[:80]
                    text = str(ch.get("text") or "").strip()[:500]
                    tags = [
                        str(t).strip()[:40]
                        for t in (ch.get("tags") or [])[:8]
                        if str(t).strip() and not contains_secret(str(t), secrets)
                    ]
                    if (
                        cat not in VALID_CATEGORIES
                        or not topic
                        or not text
                        or contains_secret(topic, secrets)
                        or contains_secret(text, secrets)
                    ):
                        continue
                    sem_vec = (
                        bytes(chronicle_embeddings[idx])
                        if idx < len(chronicle_embeddings)
                        and is_semantic_blob(chronicle_embeddings[idx])
                        else None
                    )
                    recorded, _cid, _merged = self._upsert_or_evolve_chronicle(
                        conn,
                        shash,
                        existing_by_id,
                        topic=topic,
                        text=text,
                        category=cat,
                        tags=tags,
                        evidence_seqs=ev_seqs,
                        source_id=str(snapshot["id"]),
                        ts=float(snapshot["created"]),
                        sem_vec=sem_vec,
                        archive_on_full=True,
                    )
                    if recorded:
                        chronicles_written += 1

                conn.execute("UPDATE memory_control SET ready=1 WHERE singleton=1")
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                conn.executemany(
                    "UPDATE memory_slice_jobs SET status='done', error=NULL, "
                    "flex_failures=0, retry_at=0 WHERE id=?",
                    [(sid,) for sid in snapshot["ids"]],
                )
                conn.execute("COMMIT")
                self._invalidate_index(shash)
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

    def defer_or_fail_slice_batch(
        self,
        scope: str,
        batch_id: str,
        ids: list[str],
        *,
        error: str,
        max_retries: int | None = None,
        base_delay_seconds: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Exponential backoff for transient compression errors; fail only after budget exhausts."""
        clean, shash, _ = self.db_path(scope)
        ts = float(self._now() if now is None else now)
        retries = (
            int(self.s.session_compress_max_retries)
            if max_retries is None
            else max(0, int(max_retries))
        )
        base_delay = (
            float(self.s.session_compress_retry_base_seconds)
            if base_delay_seconds is None
            else max(1.0, float(base_delay_seconds))
        )
        err_text = (error or "failed")[:64]
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return {"status": "failed", "retry_number": 0, "next_retry_at": 0}
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not ids:
                    conn.execute("COMMIT")
                    return {"status": "failed", "retry_number": 0, "next_retry_at": 0}
                ph = ",".join("?" for _ in ids)
                row = conn.execute(
                    f"SELECT COALESCE(MAX(flex_failures), 0) AS mf FROM memory_slice_jobs "
                    f"WHERE id IN ({ph}) AND batch_id=?",
                    (*ids, batch_id),
                ).fetchone()
                failures = int(row["mf"] if row else 0) + 1
                if failures <= retries:
                    delay = base_delay * (2 ** (failures - 1))
                    retry_at = int(math.ceil(ts + delay))
                    conn.executemany(
                        "UPDATE memory_slice_jobs "
                        "SET status='pending', attempt=NULL, batch_id=NULL, attempted_at=NULL, "
                        "error=?, flex_failures=?, retry_at=? "
                        "WHERE id=? AND batch_id=?",
                        [(err_text, failures, retry_at, sid, batch_id) for sid in ids],
                    )
                    conn.execute("COMMIT")
                    return {
                        "status": "provider_backoff",
                        "retry_number": failures,
                        "next_retry_at": retry_at,
                    }
                conn.executemany(
                    "UPDATE memory_slice_jobs "
                    "SET status='failed', error=?, flex_failures=?, retry_at=0 "
                    "WHERE id=? AND batch_id=?",
                    [(err_text, failures, sid, batch_id) for sid in ids],
                )
                conn.execute("COMMIT")
                return {
                    "status": "failed",
                    "retry_number": failures,
                    "next_retry_at": 0,
                }
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def requeue_failed(self, scope: str, *, include_unconfirmed: bool = False) -> int:
        clean, shash, _ = self.db_path(scope)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return 0
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                if include_unconfirmed:
                    cur = conn.execute(
                        "UPDATE memory_slice_jobs SET status='pending', attempt=NULL, "
                        "batch_id=NULL, attempted_at=NULL, error=NULL, flex_failures=0, retry_at=0 "
                        "WHERE status IN ('failed', 'unconfirmed') "
                        "OR (status='attempted' AND (attempted_at IS NULL OR attempted_at<?))",
                        (_PROCESS_STARTED_AT,),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE memory_slice_jobs SET status='pending', attempt=NULL, "
                        "batch_id=NULL, attempted_at=NULL, error=NULL, flex_failures=0, retry_at=0 "
                        "WHERE status='failed'"
                    )
                conn.execute("COMMIT")
                return max(0, int(cur.rowcount or 0))
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_due_pending_scopes(self, *, now: float | None = None, limit: int = 16) -> list[str]:
        """Return canonical Zone 1 scopes that currently have due pending cold slices."""
        if not self.sessions_dir.exists():
            return []
        ts = int(self._now() if now is None else now)
        due_scopes: list[str] = []
        cap = max(1, int(limit))
        for path in sorted(self.sessions_dir.glob("*.sqlite3")):
            shash = path.stem
            if not re.fullmatch(r"[a-f0-9]{64}", shash):
                continue
            try:
                conn = open_sqlite(
                    path, readonly=True, durable=self.s.sqlite_durable, root=self.s.memory_data_dir
                )
                try:
                    meta = conn.execute(
                        "SELECT identity, enabled FROM session_meta WHERE singleton=1"
                    ).fetchone()
                    if meta is None or not meta["enabled"]:
                        continue
                    rrow = conn.execute(
                        "SELECT epoch FROM rolling_state WHERE singleton=1"
                    ).fetchone()
                    if rrow is None:
                        continue
                    has_due = conn.execute(
                        "SELECT 1 FROM cold_history_slices c "
                        "JOIN memory_slice_jobs j ON j.id = c.id "
                        "WHERE c.epoch=? AND j.status='pending' "
                        "AND (j.retry_at=0 OR j.retry_at<=?) LIMIT 1",
                        (int(rrow["epoch"]), ts),
                    ).fetchone()
                    if has_due is None:
                        continue
                    scope = str(self.vault.open(f"session:{shash}", meta["identity"]))
                    due_scopes.append(scope)
                finally:
                    conn.close()
            except Exception:
                continue
            if len(due_scopes) >= cap:
                break
        return due_scopes

    # ------------------------------------------------------------------
    # Admin View, Stats, Edit, Enable, Clear, Prune, List
    # ------------------------------------------------------------------

    def _read_entries(
        self, conn: sqlite3.Connection, shash: str, *, include_archived: bool = False
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        prof_has_arch = self._has_column(conn, "member_profiles", "archived")
        chron_has_arch = self._has_column(conn, "chronicle_events", "archived")

        prof_arch_sel = "archived" if prof_has_arch else "0 AS archived"
        prof_where = "" if (include_archived or not prof_has_arch) else "WHERE archived=0 "
        for r in conn.execute(
            f"SELECT member_id, slot, payload, expires, locked, deleted, {prof_arch_sel} "
            f"FROM member_profiles {prof_where}ORDER BY deleted ASC, updated DESC"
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
                    "archived": bool(r["archived"]),
                }
            )

        chron_arch_sel = "archived" if chron_has_arch else "0 AS archived"
        chron_where = "" if (include_archived or not chron_has_arch) else "WHERE archived=0 "
        for r in conn.execute(
            f"SELECT id, payload, heat, locked, deleted, {chron_arch_sel} "
            f"FROM chronicle_events {chron_where}ORDER BY deleted ASC, updated DESC"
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
                    "archived": bool(r["archived"]),
                }
            )
        return result

    def view(
        self, scope: str, *, query: str = "", include_archived: bool = False
    ) -> dict[str, Any]:
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return {
                "epoch": 0,
                "version": 0,
                "ready": False,
                "enabled": True,
                "archived_owner_legacy": False,
                "entries": [],
                "jobs": {},
                "flex_retry": None,
                "mirror_enabled": False,
                "mirror": {"last_success": None, "last_error": None, "digest": None},
            }
        conn, _clean, shash = opened
        try:
            meta_arch_sel = (
                "archived_owner_legacy"
                if self._has_column(conn, "session_meta", "archived_owner_legacy")
                else "0 AS archived_owner_legacy"
            )
            meta = conn.execute(
                f"SELECT enabled, {meta_arch_sel} FROM session_meta WHERE singleton=1"
            ).fetchone()
            rrow = conn.execute(
                "SELECT epoch, version FROM rolling_state WHERE singleton=1"
            ).fetchone()
            crow = conn.execute(
                "SELECT ready, mirror_enabled, mirror_payload FROM memory_control WHERE singleton=1"
            ).fetchone()
            entries = self._read_entries(conn, shash, include_archived=include_archived)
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
            e
            for e in entries
            if not q or q in f"{e['id']} {e.get('topic', '')} {e.get('text', '')}".casefold()
        ]
        return {
            "epoch": int(rrow["epoch"]),
            "version": int(rrow["version"]),
            "ready": bool(crow["ready"]),
            "enabled": bool(meta["enabled"]) if meta else True,
            "archived_owner_legacy": bool(meta["archived_owner_legacy"]) if meta else False,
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
                "archived_owner_legacy": False,
                "epoch": 0,
                "version": 0,
                "ready": False,
                "dual_entries_count": 0,
                "archived_entries_count": 0,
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
            meta_arch_sel = (
                "archived_owner_legacy"
                if self._has_column(conn, "session_meta", "archived_owner_legacy")
                else "0 AS archived_owner_legacy"
            )
            meta = conn.execute(
                f"SELECT enabled, {meta_arch_sel} FROM session_meta WHERE singleton=1"
            ).fetchone()
            rrow = conn.execute(
                "SELECT epoch, version FROM rolling_state WHERE singleton=1"
            ).fetchone()
            crow = conn.execute("SELECT ready FROM memory_control WHERE singleton=1").fetchone()
            entries = self._read_entries(conn, shash, include_archived=True)
            active = [
                e
                for e in entries
                if not e["deleted"]
                and not e.get("archived")
                and (e["expires"] == 0 or e["expires"] > ts)
            ]
            archived_entries = [e for e in entries if not e["deleted"] and e.get("archived")]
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
            "archived_owner_legacy": bool(meta["archived_owner_legacy"]) if meta else False,
            "epoch": int(rrow["epoch"]),
            "version": int(rrow["version"]),
            "ready": bool(crow["ready"]) if crow else False,
            "dual_entries_count": len(active),
            "archived_entries_count": len(archived_entries),
            "dual_chars": sum(len(str(e.get("text", ""))) for e in active),
            "archive_failed_slices": recent_failed + legacy_failed,
            "archive_unconfirmed_slices": recent_unconfirmed + legacy_unconfirmed,
            "recent_failed_slices": recent_failed,
            "legacy_failed_slices": legacy_failed,
            "recent_unconfirmed_slices": recent_unconfirmed,
            "legacy_unconfirmed_slices": legacy_unconfirmed,
            "flex_retry": None,
        }

    def edit_many(
        self,
        scope: str,
        *,
        version: int,
        edits: list[dict[str, Any]],
        chronicle_embeddings: dict[str, bytes] | None = None,
    ) -> dict[str, Any]:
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
                entries = {
                    e["id"]: e for e in self._read_entries(conn, shash, include_archived=True)
                }
                for edit in edits:
                    ident = str(edit.get("id") or "")
                    action = str(edit.get("action") or "")
                    if ident not in entries or action not in {
                        "edit",
                        "delete",
                        "unlock",
                        "archive",
                        "unarchive",
                    }:
                        raise ApiError(422, "validation_error", f"Invalid edit for '{ident}'.")
                    entry = entries[ident]
                    # Read live flags from SQLite so multi-edit batches (including prior
                    # auto-archives in the same transaction) compute exact transitions.
                    if ident.startswith("p:"):
                        _, uid, slot = ident.split(":", 2)
                        live_row = conn.execute(
                            "SELECT locked, deleted, archived, expires FROM member_profiles "
                            "WHERE member_id=? AND slot=?",
                            (uid, slot),
                        ).fetchone()
                        if live_row is None:
                            raise ApiError(422, "validation_error", f"Invalid edit for '{ident}'.")
                        cur_locked = bool(live_row["locked"])
                        cur_deleted = bool(live_row["deleted"])
                        cur_archived = bool(live_row["archived"])
                        cur_expires = float(live_row["expires"])
                    else:
                        cid = ident[2:]
                        live_row = conn.execute(
                            "SELECT locked, deleted, archived FROM chronicle_events WHERE id=?",
                            (cid,),
                        ).fetchone()
                        if live_row is None:
                            raise ApiError(422, "validation_error", f"Invalid edit for '{ident}'.")
                        cur_locked = bool(live_row["locked"])
                        cur_deleted = bool(live_row["deleted"])
                        cur_archived = bool(live_row["archived"])
                        cur_expires = 0.0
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
                            "archived",
                            "heat",
                        }
                    }
                    prev_text = str(data.get("text") or "")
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

                    if action == "archive":
                        locked = int(cur_locked)
                        deleted = int(cur_deleted)
                        archived = 1
                    elif action == "unarchive":
                        locked = int(cur_locked)
                        deleted = int(cur_deleted)
                        archived = 0
                    elif action == "unlock":
                        locked = 0
                        deleted = int(cur_deleted)
                        archived = int(cur_archived)
                    elif action == "delete":
                        locked = 1
                        deleted = 1
                        archived = 0
                    else:  # edit
                        locked = 1
                        deleted = 0
                        archived = 0

                    was_active = (not cur_deleted) and (not cur_archived)
                    will_be_active = (not deleted) and (not archived)
                    payload = self.vault.seal(self._ctx(shash, ident), data)
                    if ident.startswith("p:"):
                        expiry = float(edit.get("expires", 0)) if action == "edit" else cur_expires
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
                        if will_be_active and not was_active:
                            if not self._demote_profile_for_capacity(
                                conn, exclude_member_id=uid, exclude_slot=slot
                            ):
                                raise ApiError(
                                    409,
                                    "memory_capacity_full",
                                    "Active memory capacity is full with locked entries.",
                                )
                        if action == "edit" and not cur_deleted and prev_text != data["text"]:
                            old_meta = conn.execute(
                                "SELECT expires, updated, source_id FROM member_profiles "
                                "WHERE member_id=? AND slot=?",
                                (uid, slot),
                            ).fetchone()
                            if old_meta is not None:
                                self._save_profile_revision(
                                    conn,
                                    shash,
                                    uid,
                                    slot,
                                    {**data, "text": prev_text},
                                    expires=float(old_meta["expires"]),
                                    updated=float(old_meta["updated"]),
                                    source_id=str(old_meta["source_id"]),
                                    created_at=now,
                                )
                        conn.execute(
                            "UPDATE member_profiles SET payload=?, expires=?, "
                            "locked=?, deleted=?, archived=?, updated=? "
                            "WHERE member_id=? AND slot=?",
                            (payload, expiry, locked, deleted, archived, now, uid, slot),
                        )
                        entry["expires"] = expiry
                    else:
                        if will_be_active and not was_active:
                            if not self._demote_for_capacity(conn, None, exclude_id=cid):
                                raise ApiError(
                                    409,
                                    "memory_capacity_full",
                                    "Active memory capacity is full with locked entries.",
                                )
                        if action == "edit":
                            if not cur_deleted and prev_text != data["text"]:
                                old_meta = conn.execute(
                                    "SELECT heat, updated, source_id FROM chronicle_events "
                                    "WHERE id=?",
                                    (cid,),
                                ).fetchone()
                                if old_meta is not None:
                                    self._save_chronicle_revision(
                                        conn,
                                        shash,
                                        cid,
                                        {**data, "text": prev_text},
                                        heat=int(old_meta["heat"]),
                                        updated=float(old_meta["updated"]),
                                        source_id=str(old_meta["source_id"]),
                                        created_at=now,
                                    )
                            sem_vec = (
                                chronicle_embeddings.get(ident)
                                if chronicle_embeddings is not None
                                else None
                            )
                            tag_str = " ".join(str(t) for t in (data.get("tags") or []))
                            raw_vec = (
                                bytes(sem_vec)
                                if is_semantic_blob(sem_vec)
                                else hash_vector_192(f"{data['text']} {tag_str}".strip())
                            )
                            vec = seal_vector_blob(
                                self.vault,
                                self._ctx(shash, f"v:{cid}"),
                                raw_vec,
                            )
                        else:
                            vec = conn.execute(
                                "SELECT vector FROM chronicle_events WHERE id=?", (cid,)
                            ).fetchone()["vector"]
                        conn.execute(
                            "UPDATE chronicle_events SET payload=?, vector=?, "
                            "locked=?, deleted=?, archived=?, updated=? WHERE id=?",
                            (payload, vec, locked, deleted, archived, now, cid),
                        )
                    entry["locked"] = bool(locked)
                    entry["deleted"] = bool(deleted)
                    entry["archived"] = bool(archived)
                    if action in {"edit", "delete"}:
                        entry["text"] = data["text"]
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                conn.execute("COMMIT")
                self._invalidate_index(shash)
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
                self._invalidate_index(shash)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"enabled": bool(enabled)}

    def set_archived_owner_legacy(
        self, scope: str, archived: bool, *, enabled: bool | None = None
    ) -> dict[str, Any]:
        """Toggle legacy owner-private Zone 1 archive flag and enabled state for migration."""
        clean, shash, _ = self.db_path(scope)
        eff_archived = bool(archived)
        eff_enabled = (not eff_archived) if enabled is None else bool(enabled)
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=True, readonly=False)
            assert opened is not None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE session_meta SET enabled=?, archived_owner_legacy=? WHERE singleton=1",
                    (int(eff_enabled), int(eff_archived)),
                )
                conn.execute("COMMIT")
                self._invalidate_index(shash)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {
            "scope": clean,
            "enabled": eff_enabled,
            "archived_owner_legacy": eff_archived,
        }

    def list_chronicle_revisions(self, scope: str, chronicle_id: str) -> list[dict[str, Any]]:
        """Read decrypted revision history snapshots for one Zone 1 chronicle."""
        cid = chronicle_id[2:] if chronicle_id.startswith("e:") else chronicle_id
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return []
        conn, _clean, shash = opened
        try:
            if not self._has_table(conn, "chronicle_revisions"):
                return []
            rows = conn.execute(
                "SELECT id, payload, created FROM chronicle_revisions "
                "WHERE chronicle_id=? ORDER BY created DESC, id DESC",
                (cid,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["id"])
                data = self.vault.open(self._ctx(shash, f"cr:{rid}"), r["payload"])
                out.append(
                    {
                        "id": rid,
                        "chronicle_id": f"e:{cid}",
                        "created": float(r["created"]),
                        **(data if isinstance(data, dict) else {}),
                    }
                )
            return out
        finally:
            conn.close()

    def list_profile_revisions(self, scope: str, member_id: str, slot: str) -> list[dict[str, Any]]:
        """Read decrypted revision history snapshots for one Zone 1 member profile slot."""
        opened = self._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            return []
        conn, _clean, shash = opened
        try:
            if not self._has_table(conn, "profile_revisions"):
                return []
            rows = conn.execute(
                "SELECT id, payload, created FROM profile_revisions "
                "WHERE member_id=? AND slot=? ORDER BY created DESC, id DESC",
                (str(member_id), str(slot)),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["id"])
                data = self.vault.open(self._ctx(shash, f"pr:{rid}"), r["payload"])
                out.append(
                    {
                        "id": rid,
                        "member_id": str(member_id),
                        "slot": str(slot),
                        "created": float(r["created"]),
                        **(data if isinstance(data, dict) else {}),
                    }
                )
            return out
        finally:
            conn.close()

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
                if self._has_table(conn, "chronicle_revisions"):
                    conn.execute("DELETE FROM chronicle_revisions")
                if self._has_table(conn, "profile_revisions"):
                    conn.execute("DELETE FROM profile_revisions")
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
                self._invalidate_index(shash)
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
        cold_slice_days: int | None = None,
        soft_delete_days: int = 30,
        locked_tombstone_days: int = 90,
        now: float | None = None,
    ) -> dict[str, int]:
        clean, shash, _ = self.db_path(scope)
        ts = float(self._now() if now is None else now)
        eff_cold_days = (
            int(self.s.session_cold_slice_retention_days)
            if cold_slice_days is None
            else max(0, int(cold_slice_days))
        )
        with self._scope_lock(shash):
            opened = self._open_or_init(clean, create=False, readonly=False)
            if opened is None:
                return {"cold_history_slices": 0, "member_profiles": 0, "chronicle_events": 0}
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                soft_cut = ts - max(1, int(soft_delete_days)) * 86400.0
                lock_cut = ts - max(int(soft_delete_days), int(locked_tombstone_days)) * 86400.0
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
                old_ids: list[str] = []
                if eff_cold_days > 0:
                    # Collect every evidence seq referenced by non-deleted profiles or chronicles
                    # (both active AND archived) so referenced raw slices are NEVER pruned.
                    protected_seqs: set[int] = set()
                    for pr in conn.execute(
                        "SELECT member_id, slot, payload FROM member_profiles WHERE deleted=0"
                    ).fetchall():
                        try:
                            pdata = self.vault.open(
                                self._ctx(shash, f"p:{pr['member_id']}:{pr['slot']}"),
                                pr["payload"],
                            )
                        except Exception:
                            continue
                        if isinstance(pdata, dict) and pdata.get("source_seq") is not None:
                            try:
                                protected_seqs.add(int(pdata["source_seq"]))
                            except (TypeError, ValueError):
                                pass
                    for cr in conn.execute(
                        "SELECT id, payload FROM chronicle_events WHERE deleted=0"
                    ).fetchall():
                        try:
                            cdata = self.vault.open(
                                self._ctx(shash, f"e:{cr['id']}"), cr["payload"]
                            )
                        except Exception:
                            continue
                        if isinstance(cdata, dict):
                            for raw_s in cdata.get("evidence_seqs") or ():
                                try:
                                    protected_seqs.add(int(raw_s))
                                except (TypeError, ValueError):
                                    pass

                    slice_cut = ts - eff_cold_days * 86400.0
                    for r in conn.execute(
                        "SELECT c.id, c.first_seq, c.last_seq FROM cold_history_slices c "
                        "JOIN memory_slice_jobs j ON j.id=c.id "
                        "WHERE j.status='done' AND c.created<=?",
                        (slice_cut,),
                    ).fetchall():
                        f_seq = int(r["first_seq"])
                        l_seq = int(r["last_seq"])
                        if any(f_seq <= seq <= l_seq for seq in protected_seqs):
                            continue
                        old_ids.append(str(r["id"]))
                    for sid in old_ids:
                        conn.execute("DELETE FROM memory_slice_jobs WHERE id=?", (sid,))
                        conn.execute("DELETE FROM cold_history_slices WHERE id=?", (sid,))
                conn.execute("COMMIT")
                self._invalidate_index(shash)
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

    def list_backfill_chronicles(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Select non-deleted Zone 1 chronicles whose vectors are not yet E1 semantic blobs."""
        if not self.sessions_dir.exists() or limit <= 0:
            return []
        cap = max(1, int(limit))
        jobs: list[dict[str, Any]] = []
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
                    for cr in conn.execute(
                        "SELECT id, payload, vector FROM chronicle_events "
                        "WHERE deleted=0 ORDER BY updated DESC LIMIT ?",
                        (MAX_ENTRIES,),
                    ).fetchall():
                        cid = str(cr["id"])
                        vec = try_open_vector_blob(
                            self.vault, self._ctx(shash, f"v:{cid}"), cr["vector"]
                        )
                        if is_semantic_blob(vec):
                            continue
                        data = self.vault.open(self._ctx(shash, f"e:{cid}"), cr["payload"])
                        topic = str(data.get("topic") or "").strip()
                        text = str(data.get("text") or "").strip()
                        tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]
                        body_text = f"{text} {' '.join(tags)}".strip()
                        if not body_text:
                            continue
                        doc_text = build_titled_doc_text(
                            self.s.embedding_model, topic, body_text, max_chars=12000
                        )
                        if not doc_text:
                            continue
                        jobs.append({"scope": scope, "cid": cid, "text": doc_text})
                        if len(jobs) >= cap:
                            return jobs
                finally:
                    conn.close()
            except Exception:
                continue
        return jobs

    def apply_backfill_chronicles(self, updates: Sequence[tuple[str, str, bytes | None]]) -> int:
        """Persist freshly embedded E1 vectors into Zone 1 chronicle_events."""
        by_scope: dict[str, list[tuple[str, bytes]]] = {}
        for scope, cid, blob in updates:
            if blob is not None and is_semantic_blob(blob):
                by_scope.setdefault(scope, []).append((cid, bytes(blob)))
        updated_total = 0
        for scope, items in by_scope.items():
            clean, shash, _ = self.db_path(scope)
            with self._scope_lock(shash):
                opened = self._open_or_init(clean, create=False, readonly=False)
                if opened is None:
                    continue
                conn, _, _ = opened
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    changed = 0
                    for cid, blob in items:
                        sealed = seal_vector_blob(self.vault, self._ctx(shash, f"v:{cid}"), blob)
                        cur = conn.execute(
                            "UPDATE chronicle_events SET vector=? WHERE id=? AND deleted=0",
                            (sealed, cid),
                        )
                        changed += max(0, int(cur.rowcount or 0))
                    if changed > 0:
                        conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                    conn.execute("COMMIT")
                    if changed > 0:
                        self._invalidate_index(shash)
                        updated_total += changed
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()
        return updated_total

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
