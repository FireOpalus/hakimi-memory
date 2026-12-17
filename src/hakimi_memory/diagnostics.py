"""Read-only Memory Checkup Engine, Explorer Queries, and Safe Bi-temporal Dedup Action."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import time
import unicodedata
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .auth import ApiError
from .config import (
    LEGACY_FROZEN_DRIVE_FOLDER_ID,
    LEGACY_FROZEN_DRIVE_FOLDER_NAME,
    source_badge_for,
)
from .storage.archive_plan import _active_turn_ids
from .storage.episode_threads import EpisodeThreads
from .storage.owner_events import _bump_cursor
from .storage.session_store import RECENT_SLICE_WINDOW_DAYS, RECENT_SLICE_WINDOW_SECONDS
from .storage.sqlite_util import open_sqlite
from .topic_layout import build_topic_map
from .vault import (
    is_semantic_blob,
    semantic_blob_to_numpy,
    tokenize_cjk_terms,
    try_open_vector_blob,
)

_PUNCT_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_SEMVER_RE = re.compile(r"\bv?(\d+\.\d+(?:\.\d+)+)\b", re.IGNORECASE)
_ISSUE_PR_RE = re.compile(r"(?:(?:\bpr|\bissue)\s*#?|#)(\d{2,})\b", re.IGNORECASE)
_LOW_VALUE_TEXTS = frozenset(
    {
        "ok",
        "okay",
        "yes",
        "no",
        "none",
        "null",
        "n/a",
        "test",
        "todo",
        "好的",
        "嗯",
        "嗯嗯",
        "是的",
        "收到",
        "了解",
        "无",
        "暂无",
    }
)
_OWNER_LEAK_MARKERS = ("owner_private", "owner:event:", "owner-memory:e:", "owner:notebook:")
_FERNET_PREFIX = b"gAAAAA"


def _iso_utc(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, UTC).isoformat().replace("+00:00", "Z")


def _normalize_dedupe_text(topic: str, text: str) -> str:
    raw = unicodedata.normalize("NFKC", f"{topic} {text}").casefold()
    return _PUNCT_SPACE_RE.sub("", raw)


def _is_log_or_recap_fact(fact: dict[str, Any]) -> bool:
    """Return True for chronological event logs / raw chat recaps, not distilled facts."""
    category = str(fact.get("category") or "").strip().casefold()
    source = str(fact.get("source") or "").strip().casefold()
    return category == "turn_recap" or source == "minecraft" or source.startswith("chat:")


def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size) if path.exists() and not path.is_symlink() else 0
    except OSError:
        return 0


def _db_file_sizes(db_path: Path) -> dict[str, Any]:
    exists = db_path.exists() and not db_path.is_symlink()
    wal = Path(f"{db_path}-wal")
    shm = Path(f"{db_path}-shm")
    return {
        "path": db_path.name,
        "exists": exists,
        "db_bytes": _file_size(db_path),
        "wal_bytes": _file_size(wal),
        "shm_bytes": _file_size(shm),
    }


def _quick_check_sqlite(db_path: Path, *, root: Path, durable: bool) -> tuple[bool, str]:
    if not db_path.exists():
        return True, "not_created"
    conn: sqlite3.Connection | None = None
    try:
        conn = open_sqlite(db_path, readonly=True, durable=durable, root=root)
        rows = conn.execute("PRAGMA quick_check").fetchall()
        vals = [str(r[0]) for r in rows]
        ok = len(vals) == 1 and vals[0].lower() == "ok"
        return ok, "; ".join(vals) if vals else "empty"
    except Exception as exc:
        return False, f"error:{type(exc).__name__}"
    finally:
        if conn is not None:
            conn.close()


class MemoryDiagnostics:
    """Comprehensive read-only diagnostics + single safe bi-temporal supersede action."""

    def __init__(self, service: Any) -> None:
        self.svc = service
        self.s = service.s
        self.owner = service.owner
        self.world = service.world
        self.sessions = service.sessions
        self.retriever = service.retriever

    # ------------------------------------------------------------------
    # Storage & Client Overview Helpers
    # ------------------------------------------------------------------

    def storage_summary(self) -> dict[str, Any]:
        owner_sz = {**_db_file_sizes(self.owner.db_path), "encrypted": True}
        world_sz = {**_db_file_sizes(self.world.db_path), "encrypted": True}

        sess_count = 0
        sess_db = 0
        sess_wal = 0
        sess_shm = 0
        if self.sessions.sessions_dir.exists() and not self.sessions.sessions_dir.is_symlink():
            for p in self.sessions.sessions_dir.glob("*.sqlite3"):
                if p.is_symlink():
                    continue
                sess_count += 1
                sz = _db_file_sizes(p)
                sess_db += sz["db_bytes"]
                sess_wal += sz["wal_bytes"]
                sess_shm += sz["shm_bytes"]

        ws_count = 0
        ws_db = 0
        ws_wal = 0
        ws_shm = 0
        ws_dir = self.s.workspaces_dir
        if ws_dir.exists() and not ws_dir.is_symlink():
            for p in ws_dir.glob("*.sqlite3"):
                if p.is_symlink():
                    continue
                ws_count += 1
                sz = _db_file_sizes(p)
                ws_db += sz["db_bytes"]
                ws_wal += sz["wal_bytes"]
                ws_shm += sz["shm_bytes"]

        total_bytes = (
            owner_sz["db_bytes"]
            + owner_sz["wal_bytes"]
            + owner_sz["shm_bytes"]
            + world_sz["db_bytes"]
            + world_sz["wal_bytes"]
            + world_sz["shm_bytes"]
            + sess_db
            + sess_wal
            + sess_shm
            + ws_db
            + ws_wal
            + ws_shm
        )
        return {
            "data_dir": str(self.s.memory_data_dir),
            "owner": owner_sz,
            "world": world_sz,
            "sessions": {
                "count": sess_count,
                "db_bytes": sess_db,
                "wal_bytes": sess_wal,
                "shm_bytes": sess_shm,
            },
            "workspaces": {
                "count": ws_count,
                "db_bytes": ws_db,
                "wal_bytes": ws_wal,
                "shm_bytes": ws_shm,
            },
            "total_bytes": total_bytes,
        }

    def client_activity_detailed(self) -> dict[str, dict[str, Any]]:
        self.owner.initialize()
        base = self.owner.client_activity()
        conn = self.owner._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT source_client, COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN archive_state='active' THEN 1 ELSE 0 END), 0) AS active "
                "FROM events GROUP BY source_client ORDER BY total DESC"
            ).fetchall()
        finally:
            conn.close()

        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            src = str(r["source_client"])
            act = base.get(src, {})
            out[src] = {
                "badge": source_badge_for(src),
                "count": int(r["total"] or 0),
                "active_count": int(r["active"] or 0),
                "latest_timestamp": act.get("latest_timestamp"),
                "latest_iso": act.get("latest_iso"),
                "latest_tag": act.get("latest_tag", "dialogue"),
            }
        return out

    # ------------------------------------------------------------------
    # Full 8-Category Memory Checkup Engine (100% Read-Only)
    # ------------------------------------------------------------------

    def run_checkup(self, *, now: float | None = None) -> dict[str, Any]:
        ts = float(self.owner._now() if now is None else now)
        self.owner.initialize()
        self.world.initialize()

        conn = self.owner._connect(readonly=True)
        try:
            facts_raw: list[tuple[dict[str, Any], bytes | None, str]] = []
            for row in conn.execute(
                "SELECT * FROM semantic_facts ORDER BY updated_at DESC"
            ).fetchall():
                item, vec = self.owner._decode_fact_row(conn, row, ts=ts)
                facts_raw.append((item, vec, str(row["topic_digest"])))

            facts_by_id = {f["id"]: f for f, _, _ in facts_raw}
            active_facts = [(f, v, td) for f, v, td in facts_raw if f["is_active"]]

            checks = [
                self._check_duplicate_facts(active_facts),
                self._check_fragmented_facts(active_facts),
                self._check_orphan_evidence(conn, facts_by_id),
                self._check_graph_hygiene(conn, facts_by_id),
                self._check_bitemporal_hygiene(facts_raw, facts_by_id),
                self._check_embedding_coverage(conn),
                self._check_archive_backlog(ts, owner_conn=conn),
                self._check_storage_security(conn),
            ]
        finally:
            conn.close()

        total_penalty = sum(int(c["score_penalty"]) for c in checks)
        health_score = max(0, min(100, 100 - total_penalty))
        n_ok = sum(1 for c in checks if c["status"] == "ok")
        n_warn = sum(1 for c in checks if c["status"] == "warn")
        n_crit = sum(1 for c in checks if c["status"] == "critical")
        total_issues = sum(int(c["count"]) for c in checks)

        if n_crit > 0 or health_score < 60:
            overall = "critical"
        elif n_warn > 0 or health_score < 85:
            overall = "warn"
        else:
            overall = "healthy"

        return {
            "generated_at": _iso_utc(ts),
            "health_score": health_score,
            "status": overall,
            "summary_counts": {
                "total_checks": len(checks),
                "ok": n_ok,
                "warn": n_warn,
                "critical": n_crit,
                "total_issues": total_issues,
            },
            "checks": checks,
        }

    @staticmethod
    def _canonical_rank_key(fact: dict[str, Any]) -> tuple[int, int, int, int, float, str]:
        return (
            len(fact.get("evidence_event_ids") or ()),
            int(fact.get("heat") or 0),
            1 if fact.get("vector_kind") == "semantic" else 0,
            len(str(fact.get("text") or "")),
            float(fact.get("updated_at") or 0.0),
            str(fact.get("id") or ""),
        )

    @classmethod
    def _orient_duplicate_pair(
        cls, f1: dict[str, Any], f2: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        n1 = _normalize_dedupe_text(str(f1.get("topic") or ""), str(f1.get("text") or ""))
        n2 = _normalize_dedupe_text(str(f2.get("topic") or ""), str(f2.get("text") or ""))
        if n1 != n2:
            vf1 = float(f1.get("valid_from") or f1.get("updated_at") or 0.0)
            vf2 = float(f2.get("valid_from") or f2.get("updated_at") or 0.0)
            if abs(vf1 - vf2) >= 300.0:
                return (f1, f2) if vf1 > vf2 else (f2, f1)
        if cls._canonical_rank_key(f1) >= cls._canonical_rank_key(f2):
            return (f1, f2)
        return (f2, f1)

    @staticmethod
    def _has_distinct_facet_conflict(f1: dict[str, Any], f2: dict[str, Any], sim: float) -> bool:
        if sim >= 0.96:
            return False
        t1 = str(f1.get("topic") or "").strip().casefold()
        t2 = str(f2.get("topic") or "").strip().casefold()
        if t1 and t1 == t2:
            return False

        full1 = f"{f1.get('topic') or ''} {f1.get('text') or ''}"
        full2 = f"{f2.get('topic') or ''} {f2.get('text') or ''}"

        vers1 = {m.lower() for m in _SEMVER_RE.findall(full1)}
        vers2 = {m.lower() for m in _SEMVER_RE.findall(full2)}
        if (vers1 - vers2) and (vers2 - vers1):
            return True

        prs1 = set(_ISSUE_PR_RE.findall(full1))
        prs2 = set(_ISSUE_PR_RE.findall(full2))
        if (prs1 - prs2) and (prs2 - prs1):
            return True

        src1 = str(f1.get("source") or "").strip()
        src2 = str(f2.get("source") or "").strip()
        if src1 and src1 == src2 and src1.startswith("events:raw_") and sim < 0.945:
            return True

        return False

    def _check_duplicate_facts(
        self, active_facts: list[tuple[dict[str, Any], bytes | None, str]]
    ) -> dict[str, Any]:
        candidate_facts = [entry for entry in active_facts if not _is_log_or_recap_fact(entry[0])]
        skipped_log_recap = len(active_facts) - len(candidate_facts)
        n = len(candidate_facts)
        # Track best duplicate match per duplicate_fact_id so each dup appears at most once
        best_match: dict[str, tuple[float, str, dict[str, Any], dict[str, Any]]] = {}

        def _record_pair(
            f1: dict[str, Any], f2: dict[str, Any], sim: float, match_type: str
        ) -> None:
            canon, dup = self._orient_duplicate_pair(f1, f2)
            prev = best_match.get(dup["id"])
            if prev is None or sim > prev[0]:
                best_match[dup["id"]] = (sim, match_type, canon, dup)

        # 1. Exact normalized duplicates (O(N))
        by_norm: dict[str, list[dict[str, Any]]] = {}
        for fact, _, _ in candidate_facts:
            norm = _normalize_dedupe_text(fact["topic"], fact["text"])
            if norm:
                by_norm.setdefault(norm, []).append(fact)
        for group in by_norm.values():
            if len(group) > 1:
                ordered = sorted(group, key=self._canonical_rank_key, reverse=True)
                canon = ordered[0]
                for dup in ordered[1:]:
                    _record_pair(canon, dup, 1.0, "exact")

        # 2. Semantic vector cosine similarity (vectorized NumPy dot product)
        sem_entries: list[tuple[dict[str, Any], np.ndarray]] = []
        for fact, vec, _ in candidate_facts:
            if is_semantic_blob(vec):
                arr = semantic_blob_to_numpy(vec)
                if arr is not None:
                    sem_entries.append((fact, arr))
        if len(sem_entries) >= 2:
            dim = int(sem_entries[0][1].shape[0])
            aligned = [(f, a) for f, a in sem_entries if a.shape[0] == dim]
            if len(aligned) >= 2:
                mat = np.vstack([a for _, a in aligned]).astype(np.float32, copy=False)
                sim_mat = mat @ mat.T
                m = len(aligned)
                for i in range(m):
                    fi = aligned[i][0]
                    ti = fi["topic"].strip().casefold()
                    for j in range(i + 1, m):
                        sim = float(sim_mat[i, j])
                        if sim < 0.86:
                            continue
                        fj = aligned[j][0]
                        same_topic = bool(ti and ti == fj["topic"].strip().casefold())
                        if sim >= 0.90 or (same_topic and sim >= 0.86):
                            if self._has_distinct_facet_conflict(fi, fj, sim):
                                continue
                            _record_pair(fi, fj, min(1.0, sim), "semantic")

        # 3. Lexical Jaccard overlap using inverted index for speed
        term_sets: list[frozenset[str]] = []
        inv_idx: dict[str, list[int]] = {}
        for idx, (fact, _, _) in enumerate(candidate_facts):
            ts_set = frozenset(tokenize_cjk_terms(f"{fact['topic']} {fact['text']}"))
            term_sets.append(ts_set)
            if len(ts_set) >= 4:
                for tok in ts_set:
                    bucket = inv_idx.setdefault(tok, [])
                    if len(bucket) < 120:
                        bucket.append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for idx in range(n):
            t_i = term_sets[idx]
            if len(t_i) < 4:
                continue
            cand_counts: dict[int, int] = {}
            for tok in t_i:
                for j in inv_idx.get(tok, ()):
                    if j > idx:
                        cand_counts[j] = cand_counts.get(j, 0) + 1
            for j, shared in cand_counts.items():
                if shared < 3 or (idx, j) in seen_pairs:
                    continue
                seen_pairs.add((idx, j))
                t_j = term_sets[j]
                if len(t_j) < 4:
                    continue
                union_sz = len(t_i | t_j)
                jaccard = shared / union_sz if union_sz else 0.0
                if jaccard >= 0.78:
                    fi_lex = candidate_facts[idx][0]
                    fj_lex = candidate_facts[j][0]
                    if self._has_distinct_facet_conflict(fi_lex, fj_lex, jaccard):
                        continue
                    _record_pair(fi_lex, fj_lex, jaccard, "lexical")

        items = [
            {
                "duplicate_fact_id": dup["id"],
                "canonical_fact_id": canon["id"],
                "similarity": round(float(sim), 4),
                "match_type": mtype,
                "duplicate_topic": dup["topic"],
                "duplicate_text": dup["text"],
                "canonical_topic": canon["topic"],
                "canonical_text": canon["text"],
                "duplicate_heat": dup["heat"],
                "canonical_heat": canon["heat"],
                "duplicate_evidence_count": len(dup["evidence_event_ids"]),
                "canonical_evidence_count": len(canon["evidence_event_ids"]),
            }
            for sim, mtype, canon, dup in sorted(
                best_match.values(), key=lambda x: x[0], reverse=True
            )
        ]

        cnt = len(items)
        status = "ok" if cnt == 0 else "warn"
        penalty = min(15, cnt * 3)
        skipped_note = (
            f"（已跳过 {skipped_log_recap} 条日志/会话流水记录，不参与去重合并）"
            if skipped_log_recap > 0
            else ""
        )
        return {
            "id": "duplicate_facts",
            "title": "重复语义事实检测",
            "category": "quality",
            "status": status,
            "severity": "info" if cnt == 0 else "warn",
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"未发现重复活跃语义事实。{skipped_note}"
                if cnt == 0
                else (
                    f"发现 {cnt} 条高度相似或完全重复的活跃语义事实，"
                    f"可安全执行合并标记过时（不触碰 Layer 0 原话）。{skipped_note}"
                )
            ),
            "metrics": {
                "active_facts_scanned": n,
                "skipped_log_recap_facts": skipped_log_recap,
                "duplicate_pairs": cnt,
            },
            "items": items[:100],
            "can_autofix": cnt > 0,
        }

    def _check_fragmented_facts(
        self, active_facts: list[tuple[dict[str, Any], bytes | None, str]]
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for fact, _, _ in active_facts:
            txt = str(fact.get("text") or "").strip()
            topic = str(fact.get("topic") or "").strip()
            reasons: list[str] = []
            if len(txt) < 12:
                reasons.append("too_short")
            if not topic:
                reasons.append("empty_topic")
            if txt.casefold() in _LOW_VALUE_TEXTS or len(tokenize_cjk_terms(txt)) < 2:
                reasons.append("low_value")
            if reasons:
                items.append(
                    {
                        "fact_id": fact["id"],
                        "topic": topic,
                        "text": txt,
                        "category": fact["category"],
                        "text_length": len(txt),
                        "reasons": reasons,
                        "updated_at": fact["updated_at"],
                    }
                )
        cnt = len(items)
        status = "ok" if cnt == 0 else "warn"
        penalty = min(10, cnt * 2)
        return {
            "id": "fragmented_facts",
            "title": "碎片化 / 低价值事实",
            "category": "quality",
            "status": status,
            "severity": "info" if cnt == 0 else "warn",
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                "所有活跃语义事实内容完整、信息量充足。"
                if cnt == 0
                else f"发现 {cnt} 条过短（<12字）、缺少主题或低信息量的活跃事实。"
            ),
            "metrics": {"active_facts_scanned": len(active_facts), "fragmented_count": cnt},
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_orphan_evidence(
        self, conn: sqlite3.Connection, facts_by_id: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        event_ids = {str(r[0]) for r in conn.execute("SELECT id FROM events").fetchall()}
        items: list[dict[str, Any]] = []
        missing_fact_refs = 0
        missing_ep_refs = 0
        empty_ev_facts = 0
        exempt_empty_ev_facts = 0

        for r in conn.execute("SELECT fact_id, event_id FROM fact_evidence").fetchall():
            fid = str(r["fact_id"])
            ev_id = str(r["event_id"])
            if ev_id not in event_ids:
                missing_fact_refs += 1
                fact = facts_by_id.get(fid)
                items.append(
                    {
                        "kind": "missing_event_ref_fact",
                        "fact_id": fid,
                        "event_id": ev_id,
                        "topic": fact["topic"] if fact else "",
                        "detail": f"fact_evidence 引用了不存在的 Layer 0 event '{ev_id}'",
                    }
                )

        for r in conn.execute("SELECT episode_id, event_id FROM episode_evidence").fetchall():
            ep_id = str(r["episode_id"])
            ev_id = str(r["event_id"])
            if ev_id not in event_ids:
                missing_ep_refs += 1
                items.append(
                    {
                        "kind": "missing_event_ref_episode",
                        "episode_id": ep_id,
                        "event_id": ev_id,
                        "detail": f"episode_evidence 引用了不存在的 Layer 0 event '{ev_id}'",
                    }
                )

        for fact in facts_by_id.values():
            if fact["is_active"] and not fact["evidence_event_ids"]:
                if _is_log_or_recap_fact(fact):
                    exempt_empty_ev_facts += 1
                    continue
                empty_ev_facts += 1
                items.append(
                    {
                        "kind": "fact_empty_evidence",
                        "fact_id": fact["id"],
                        "topic": fact["topic"],
                        "detail": "活跃语义事实缺少 Layer 0 原话证据溯源 (evidence_event_ids 为空)",
                    }
                )

        broken_total = missing_fact_refs + missing_ep_refs
        cnt = len(items)
        if broken_total >= 5:
            status = "critical"
            severity = "critical"
        elif cnt > 0:
            status = "warn"
            severity = "warn"
        else:
            status = "ok"
            severity = "info"

        penalty = min(15, broken_total * 4 + min(6, empty_ev_facts))
        exempt_note = (
            f"（另有 {exempt_empty_ev_facts} 条日志/会话流水记录已豁免原话证据校验）"
            if exempt_empty_ev_facts > 0
            else ""
        )
        return {
            "id": "orphan_evidence",
            "title": "证据链溯源完整性",
            "category": "integrity",
            "status": status,
            "severity": severity,
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"所有提炼语义事实与情景均具备完整的 Layer 0 证据链引用。{exempt_note}"
                if cnt == 0
                else (
                    f"发现 {broken_total} 处断链事件引用"
                    f"（事实 {missing_fact_refs} / 情景 {missing_ep_refs}），"
                    f"另有 {empty_ev_facts} 条提炼语义事实未绑定原话证据。{exempt_note}"
                )
            ),
            "metrics": {
                "missing_fact_evidence_refs": missing_fact_refs,
                "missing_episode_evidence_refs": missing_ep_refs,
                "active_facts_without_evidence": empty_ev_facts,
                "exempt_log_recap_facts_without_evidence": exempt_empty_ev_facts,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_graph_hygiene(
        self, conn: sqlite3.Connection, facts_by_id: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        orphan_entities = 0
        inactive_entities = 0
        historical_superseded_entities = 0
        broken_links = 0
        self_loops = 0
        stale_links = 0

        for r in conn.execute("SELECT fact_id, entity_norm FROM fact_entities").fetchall():
            fid = str(r["fact_id"])
            enorm = str(r["entity_norm"])
            fact = facts_by_id.get(fid)
            if fact is None:
                orphan_entities += 1
                items.append(
                    {
                        "kind": "orphan_entity_missing_fact",
                        "fact_id": fid,
                        "entity_norm": enorm[:16],
                        "detail": f"fact_entities 指向不存在的事实 '{fid}'",
                    }
                )
            elif not fact["is_active"]:
                sup = fact.get("superseded_by")
                if sup is not None and sup != fid and sup in facts_by_id:
                    historical_superseded_entities += 1
                else:
                    inactive_entities += 1
                    items.append(
                        {
                            "kind": "inactive_fact_entity",
                            "fact_id": fid,
                            "entity_norm": enorm[:16],
                            "topic": fact["topic"],
                            "detail": f"fact_entities 关联到已过时/非活跃事实 '{fid}'",
                        }
                    )

        for r in conn.execute("SELECT src_id, dst_id, relation, weight FROM fact_links").fetchall():
            src = str(r["src_id"])
            dst = str(r["dst_id"])
            rel = str(r["relation"])
            src_f = facts_by_id.get(src)
            dst_f = facts_by_id.get(dst)
            if src == dst:
                self_loops += 1
                items.append(
                    {
                        "kind": "self_loop_link",
                        "src_id": src,
                        "dst_id": dst,
                        "relation": rel,
                        "detail": f"fact_links 存在自环边 '{src}' -> '{dst}'",
                    }
                )
            elif src_f is None or dst_f is None:
                broken_links += 1
                items.append(
                    {
                        "kind": "broken_link_missing_fact",
                        "src_id": src,
                        "dst_id": dst,
                        "relation": rel,
                        "detail": f"fact_links 边 ({src} -[{rel}]-> {dst}) 存在缺失节点",
                    }
                )
            elif rel != "supersedes" and (not src_f["is_active"] or not dst_f["is_active"]):
                stale_links += 1
                items.append(
                    {
                        "kind": "stale_link_inactive_fact",
                        "src_id": src,
                        "dst_id": dst,
                        "relation": rel,
                        "detail": f"非 supersedes 关联边 ({src} -[{rel}]-> {dst}) 连接了非活跃事实",
                    }
                )

        severe = orphan_entities + broken_links + self_loops
        cnt = len(items)
        status = "ok" if cnt == 0 else "warn"
        penalty = min(10, severe * 3 + min(4, inactive_entities + stale_links))
        hist_note = (
            f"（另有 {historical_superseded_entities} 条已取代事实的历史实体索引，"
            "保留用于双时态 as_of 图谱回溯）"
            if historical_superseded_entities > 0
            else ""
        )
        return {
            "id": "graph_hygiene",
            "title": "1-Hop 实体与图谱健康度",
            "category": "graph",
            "status": status,
            "severity": "info" if cnt == 0 else "warn",
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"实体索引与显式图谱边全部健康有效。{hist_note}"
                if cnt == 0
                else (
                    f"发现 {severe} 处孤立/断链图谱记录"
                    f"（孤立实体 {orphan_entities}、断链边 {broken_links}、自环 {self_loops}），"
                    f"另有 {inactive_entities + stale_links} 处关联非活跃节点。{hist_note}"
                )
            ),
            "metrics": {
                "orphan_entities": orphan_entities,
                "inactive_fact_entities": inactive_entities,
                "historical_superseded_fact_entities": historical_superseded_entities,
                "broken_links": broken_links,
                "self_loops": self_loops,
                "stale_links": stale_links,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_bitemporal_hygiene(
        self,
        facts_raw: list[tuple[dict[str, Any], bytes | None, str]],
        facts_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        broken_refs = 0
        cycles = 0
        inverted_windows = 0
        missing_valid_until = 0
        conflicting_topics = 0
        skipped_log_recap = 0

        reported_cycle_nodes: set[str] = set()
        active_by_topic: dict[str, list[dict[str, Any]]] = {}

        for fact, _, _ in facts_raw:
            fid = fact["id"]
            sup = fact["superseded_by"]
            v_from = float(fact["valid_from"])
            v_until = fact["valid_until"]

            if v_until is not None and float(v_until) < v_from:
                inverted_windows += 1
                items.append(
                    {
                        "kind": "inverted_validity_window",
                        "fact_id": fid,
                        "topic": fact["topic"],
                        "detail": f"valid_until ({v_until}) 早于 valid_from ({v_from})",
                    }
                )

            if sup is not None:
                if v_until is None:
                    missing_valid_until += 1
                    items.append(
                        {
                            "kind": "superseded_missing_valid_until",
                            "fact_id": fid,
                            "related_fact_ids": [sup],
                            "topic": fact["topic"],
                            "detail": f"事实已被 '{sup}' 取代但缺少 valid_until 截止时间戳",
                        }
                    )
                if sup not in facts_by_id:
                    broken_refs += 1
                    items.append(
                        {
                            "kind": "broken_superseded_ref",
                            "fact_id": fid,
                            "related_fact_ids": [sup],
                            "topic": fact["topic"],
                            "detail": f"superseded_by 指向不存在的事实 '{sup}'",
                        }
                    )
                else:
                    # Cycle detection along superseded_by chain
                    visited: list[str] = [fid]
                    seen: set[str] = {fid}
                    cur: str | None = sup
                    while cur is not None and cur in facts_by_id:
                        if cur in seen:
                            if fid not in reported_cycle_nodes:
                                cycles += 1
                                reported_cycle_nodes.update(visited)
                                items.append(
                                    {
                                        "kind": "supersede_cycle",
                                        "fact_id": fid,
                                        "related_fact_ids": visited + [cur],
                                        "topic": fact["topic"],
                                        "detail": (
                                            "superseded_by 链存在环路: "
                                            + " -> ".join(visited + [cur])
                                        ),
                                    }
                                )
                            break
                        seen.add(cur)
                        visited.append(cur)
                        cur = facts_by_id[cur]["superseded_by"]

            if fact["is_active"]:
                if _is_log_or_recap_fact(fact):
                    skipped_log_recap += 1
                else:
                    tkey = fact["topic"].strip().casefold()
                    if tkey:
                        active_by_topic.setdefault(tkey, []).append(fact)

        for _tkey, grp in active_by_topic.items():
            if len(grp) <= 1:
                continue
            distinct_norms = {_normalize_dedupe_text(f["topic"], f["text"]) for f in grp}
            if len(distinct_norms) > 1:
                conflicting_topics += 1
                items.append(
                    {
                        "kind": "conflicting_active_topic",
                        "fact_id": grp[0]["id"],
                        "related_fact_ids": [f["id"] for f in grp],
                        "topic": grp[0]["topic"],
                        "detail": (
                            f"同一主题 '{grp[0]['topic']}' 下存在 {len(grp)} 条内容不同的活跃事实，"
                            "可能存在未取代的历史冲突"
                        ),
                    }
                )

        cnt = len(items)
        if cycles > 0 or broken_refs > 0 or inverted_windows > 0:
            status = "critical" if (cycles > 0 or broken_refs >= 3) else "warn"
            severity = status
        elif cnt > 0:
            status = "warn"
            severity = "warn"
        else:
            status = "ok"
            severity = "info"

        penalty = min(
            20,
            cycles * 10
            + broken_refs * 5
            + inverted_windows * 4
            + missing_valid_until * 2
            + conflicting_topics * 2,
        )
        skipped_note = (
            f"（已忽略 {skipped_log_recap} 条日志/会话流水记录的同主题冲突分组）"
            if skipped_log_recap > 0
            else ""
        )
        return {
            "id": "bitemporal_hygiene",
            "title": "双时态版本链与冲突检查",
            "category": "temporal",
            "status": status,
            "severity": severity,
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"双时态有效窗口与 superseded_by 演化链完整无冲突。{skipped_note}"
                if cnt == 0
                else (
                    f"发现 {cnt} 项双时态异常（环路 {cycles}、断链引用 {broken_refs}、"
                    f"窗口倒置 {inverted_windows}、同主题潜在冲突 {conflicting_topics}）。"
                    f"{skipped_note}"
                )
            ),
            "metrics": {
                "broken_superseded_refs": broken_refs,
                "supersede_cycles": cycles,
                "inverted_windows": inverted_windows,
                "superseded_missing_valid_until": missing_valid_until,
                "conflicting_active_topics": conflicting_topics,
                "skipped_log_recap_facts": skipped_log_recap,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_embedding_coverage(self, conn: sqlite3.Connection) -> dict[str, Any]:
        layers_info: dict[str, dict[str, Any]] = {}
        queries = (
            (
                "facts",
                "SELECT vector_kind, COUNT(*) AS c FROM semantic_facts "
                "WHERE superseded_by IS NULL GROUP BY vector_kind",
            ),
            ("episodes", "SELECT vector_kind, COUNT(*) AS c FROM episodes GROUP BY vector_kind"),
            ("events", "SELECT vector_kind, COUNT(*) AS c FROM events GROUP BY vector_kind"),
            (
                "notebook",
                "SELECT vector_kind, COUNT(*) AS c FROM notebook_entries GROUP BY vector_kind",
            ),
            ("notes", "SELECT vector_kind, COUNT(*) AS c FROM notes_docs GROUP BY vector_kind"),
        )
        total_all = 0
        sem_all = 0
        missing_all = 0
        for layer, sql in queries:
            counts = {"semantic": 0, "legacy_hash": 0, "none": 0}
            for r in conn.execute(sql).fetchall():
                vk = str(r["vector_kind"] or "none")
                c = int(r["c"] or 0)
                if vk in counts:
                    counts[vk] += c
                else:
                    counts["none"] += c
            ltotal = sum(counts.values())
            lsem = counts["semantic"]
            lmiss = ltotal - lsem
            total_all += ltotal
            sem_all += lsem
            missing_all += lmiss
            layers_info[layer] = {
                "total": ltotal,
                "semantic": lsem,
                "legacy_hash": counts["legacy_hash"],
                "none": counts["none"],
                "coverage": round(lsem / ltotal, 4) if ltotal else 1.0,
            }

        ws_counts = {"semantic": 0, "legacy_hash": 0, "none": 0}
        ws_dir = self.s.workspaces_dir
        if ws_dir.exists() and not ws_dir.is_symlink():
            for p in sorted(
                (cand for cand in ws_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                if p.is_symlink():
                    continue
                w_conn: sqlite3.Connection | None = None
                try:
                    w_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    has_entries = (
                        w_conn.execute(
                            "SELECT 1 FROM sqlite_master "
                            "WHERE type='table' AND name='workspace_entries'"
                        ).fetchone()
                        is not None
                    )
                    if has_entries:
                        for wr in w_conn.execute(
                            "SELECT vector_kind, COUNT(*) AS c FROM workspace_entries "
                            "WHERE superseded_by IS NULL GROUP BY vector_kind"
                        ).fetchall():
                            vk = str(wr["vector_kind"] or "none")
                            c = int(wr["c"] or 0)
                            if vk in ws_counts:
                                ws_counts[vk] += c
                            else:
                                ws_counts["none"] += c
                except Exception:
                    continue
                finally:
                    if w_conn is not None:
                        w_conn.close()

        ws_total = sum(ws_counts.values())
        ws_sem = ws_counts["semantic"]
        ws_non_sem = ws_total - ws_sem
        ws_cov = round(ws_sem / ws_total, 4) if ws_total else 1.0
        layers_info["workspaces"] = {
            "total": ws_total,
            "semantic": ws_sem,
            "legacy_hash": ws_counts["legacy_hash"],
            "none": ws_counts["none"],
            "coverage": ws_cov,
        }

        overall_cov = round(sem_all / total_all, 4) if total_all else 1.0
        sample_candidates = self.owner.select_backfill_candidates(limit=20)
        items: list[dict[str, Any]] = [
            {
                "layer": layer,
                "item_id": item_id,
                "preview": txt[:120],
                "detail": f"{layer}:{item_id} 尚未升级为 E1 语义向量",
            }
            for layer, item_id, txt in sample_candidates
        ]
        if ws_non_sem > 0:
            items.append(
                {
                    "layer": "workspaces",
                    "item_id": "workspaces_v2",
                    "severity": "info",
                    "preview": (
                        f"Workspace V2 共有 {ws_non_sem}/{ws_total} 条活跃卡片"
                        "使用离线 legacy_hash 向量"
                    ),
                    "detail": (
                        f"Workspace V2 活跃条目语义向量覆盖率 {ws_cov * 100:.1f}% "
                        f"({ws_sem}/{ws_total})，离线 legacy_hash 卡片不计入健康扣分"
                    ),
                }
            )

        if missing_all == 0:
            status = "ok"
            severity = "info"
            penalty = 0
        else:
            status = "warn"
            severity = "warn"
            penalty = min(10, max(2, int(round((1.0 - overall_cov) * 10))))

        ws_note = (
            f"（Workspace V2 活跃条目: {ws_sem}/{ws_total} E1 语义向量）" if ws_total > 0 else ""
        )
        return {
            "id": "embedding_coverage",
            "title": "E1 语义向量覆盖率",
            "category": "vectors",
            "status": status,
            "severity": severity,
            "count": missing_all,
            "score_penalty": penalty,
            "summary": (
                f"全部 {total_all} 条可向量化记忆均已覆盖 E1 语义向量 (100%)。{ws_note}"
                if missing_all == 0
                else (
                    f"语义向量总覆盖率 {overall_cov * 100:.1f}%（{sem_all}/{total_all}），"
                    f"尚有 {missing_all} 条处于 legacy_hash 或缺失状态，"
                    f"可运行 Backfill 补齐。{ws_note}"
                )
            ),
            "metrics": {
                "total_docs": total_all,
                "semantic_docs": sem_all,
                "missing_or_legacy": missing_all,
                "overall_coverage": overall_cov,
                "workspaces_entries_total": ws_total,
                "workspaces_semantic_entries": ws_sem,
                "workspaces_coverage": ws_cov,
                "layers": layers_info,
            },
            "items": items,
            "can_autofix": False,
        }

    def _check_archive_backlog(
        self, ts: float, *, owner_conn: sqlite3.Connection | None = None
    ) -> dict[str, Any]:
        ostats = self.owner.stats(now=ts)
        sessions = self.sessions.list_sessions(
            now=ts, recent_window_seconds=RECENT_SLICE_WINDOW_SECONDS
        )
        active_events = int(ostats["events_active"])
        threshold = int(self.s.archive_threshold)
        batch_sz = max(1, int(self.s.archive_batch_size))
        logical_active_turns = active_events
        if not self.s.episodes_enabled and active_events > 0:
            own_conn = owner_conn is None
            db = self.owner._connect(readonly=True) if own_conn else owner_conn
            assert db is not None
            try:
                logical_active_turns = len(_active_turn_ids(self.owner, db))
            finally:
                if own_conn:
                    db.close()

        effective_active = active_events if self.s.episodes_enabled else logical_active_turns
        if self.s.episodes_enabled:
            pending_batches = int(ostats["archive_pending_count"])
        elif effective_active < threshold:
            pending_batches = 0
        else:
            reserve = max(0, threshold - batch_sz)
            pending_batches = max(1, (effective_active - reserve + batch_sz - 1) // batch_sz)

        items: list[dict[str, Any]] = []
        if effective_active >= threshold:
            items.append(
                {
                    "kind": "owner_archive_backlog",
                    "count": effective_active,
                    "events_active": active_events,
                    "threshold": threshold,
                    "pending_batches": pending_batches,
                    "detail": (
                        f"Zone 2 活跃事件数 ({active_events}) 已达到归档阈值 ({threshold})，"
                        f"待归档批次: {pending_batches}"
                        if self.s.episodes_enabled
                        else (
                            f"Zone 2 活跃逻辑轮次 ({logical_active_turns}，"
                            f"原始事件 {active_events}) 已达到归档阈值 ({threshold})，"
                            f"待归档批次: {pending_batches}"
                        )
                    ),
                }
            )

        failed_total = 0
        unconfirmed_total = 0
        recent_failed_total = 0
        legacy_failed_total = 0
        recent_unconfirmed_total = 0
        legacy_unconfirmed_total = 0
        for sess in sessions:
            f_cnt = int(sess.get("archive_failed_slices") or 0)
            u_cnt = int(sess.get("archive_unconfirmed_slices") or 0)
            rf_cnt = int(sess["recent_failed_slices"] if "recent_failed_slices" in sess else f_cnt)
            lf_cnt = int(
                sess["legacy_failed_slices"]
                if "legacy_failed_slices" in sess
                else max(0, f_cnt - rf_cnt)
            )
            ru_cnt = int(
                sess["recent_unconfirmed_slices"] if "recent_unconfirmed_slices" in sess else u_cnt
            )
            lu_cnt = int(
                sess["legacy_unconfirmed_slices"]
                if "legacy_unconfirmed_slices" in sess
                else max(0, u_cnt - ru_cnt)
            )
            failed_total += f_cnt
            unconfirmed_total += u_cnt
            recent_failed_total += rf_cnt
            legacy_failed_total += lf_cnt
            recent_unconfirmed_total += ru_cnt
            legacy_unconfirmed_total += lu_cnt
            if rf_cnt > 0:
                items.append(
                    {
                        "kind": "session_failed_slices",
                        "scope": sess["scope"],
                        "count": rf_cnt,
                        "legacy_count": lf_cnt,
                        "detail": (
                            f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                            f"{rf_cnt} 个归档失败切片 (failed)"
                            + (f"（另有 {lf_cnt} 个历史切片仅作留存）" if lf_cnt > 0 else "")
                        ),
                    }
                )
            if ru_cnt > 0:
                items.append(
                    {
                        "kind": "session_unconfirmed_slices",
                        "scope": sess["scope"],
                        "count": ru_cnt,
                        "legacy_count": lu_cnt,
                        "detail": (
                            f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                            f"{ru_cnt} 个未确认切片 (unconfirmed)"
                            + (f"（另有 {lu_cnt} 个历史切片仅作留存）" if lu_cnt > 0 else "")
                        ),
                    }
                )

        known_hashes = {
            str(sess.get("scope_hash") or "") for sess in sessions if sess.get("scope_hash")
        }
        zone1_pending_slices = 0
        recent_cutoff = ts - RECENT_SLICE_WINDOW_SECONDS
        sess_dir = self.sessions.sessions_dir
        if sess_dir.exists() and not sess_dir.is_symlink():
            for p in sorted(
                (cand for cand in sess_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                if p.is_symlink():
                    continue
                s_conn: sqlite3.Connection | None = None
                try:
                    s_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    s_tables = {
                        str(r[0])
                        for r in s_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if "memory_slice_jobs" not in s_tables:
                        continue
                    job_cols = {
                        str(r["name"])
                        for r in s_conn.execute("PRAGMA table_info(memory_slice_jobs)").fetchall()
                    }
                    if "status" not in job_cols:
                        continue

                    cur_epoch: int | None = None
                    if "rolling_state" in s_tables and "cold_history_slices" in s_tables:
                        rrow = s_conn.execute(
                            "SELECT epoch FROM rolling_state WHERE singleton=1"
                        ).fetchone()
                        if rrow is not None:
                            cur_epoch = int(rrow["epoch"])

                    retry_cond = (
                        "(j.retry_at IS NULL OR j.retry_at <= 0 OR j.retry_at <= ?)"
                        if "retry_at" in job_cols
                        else "1=1"
                    )
                    retry_params: tuple[Any, ...] = (int(ts),) if "retry_at" in job_cols else ()
                    if cur_epoch is not None and "id" in job_cols:
                        p_row = s_conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM memory_slice_jobs j "
                            f"LEFT JOIN cold_history_slices c ON c.id = j.id "
                            f"WHERE j.status='pending' AND (c.epoch IS NULL OR c.epoch=?) "
                            f"AND {retry_cond}",
                            (cur_epoch, *retry_params),
                        ).fetchone()
                    else:
                        p_row = s_conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM memory_slice_jobs j "
                            f"WHERE j.status='pending' AND {retry_cond}",
                            retry_params,
                        ).fetchone()
                    zone1_pending_slices += int(p_row["cnt"] or 0) if p_row is not None else 0

                    if p.stem not in known_hashes:
                        if (
                            "attempted_at" in job_cols
                            and "cold_history_slices" in s_tables
                            and "id" in job_cols
                        ):
                            f_rows = s_conn.execute(
                                "SELECT "
                                "CASE WHEN COALESCE(NULLIF(j.attempted_at, 0), c.created) IS NULL "
                                "OR COALESCE(NULLIF(j.attempted_at, 0), c.created)>=? "
                                "THEN 1 ELSE 0 END AS is_recent, "
                                "COUNT(*) AS cnt "
                                "FROM memory_slice_jobs j "
                                "LEFT JOIN cold_history_slices c ON c.id = j.id "
                                "WHERE j.status='failed' "
                                "GROUP BY is_recent",
                                (recent_cutoff,),
                            ).fetchall()
                            db_rf = sum(int(r["cnt"] or 0) for r in f_rows if bool(r["is_recent"]))
                            db_lf = sum(
                                int(r["cnt"] or 0) for r in f_rows if not bool(r["is_recent"])
                            )
                        elif "attempted_at" in job_cols:
                            f_rows = s_conn.execute(
                                "SELECT "
                                "CASE WHEN j.attempted_at IS NULL OR j.attempted_at<=0 "
                                "OR j.attempted_at>=? "
                                "THEN 1 ELSE 0 END AS is_recent, "
                                "COUNT(*) AS cnt "
                                "FROM memory_slice_jobs j "
                                "WHERE j.status='failed' "
                                "GROUP BY is_recent",
                                (recent_cutoff,),
                            ).fetchall()
                            db_rf = sum(int(r["cnt"] or 0) for r in f_rows if bool(r["is_recent"]))
                            db_lf = sum(
                                int(r["cnt"] or 0) for r in f_rows if not bool(r["is_recent"])
                            )
                        else:
                            f_row = s_conn.execute(
                                "SELECT COUNT(*) AS cnt FROM memory_slice_jobs "
                                "WHERE status='failed'"
                            ).fetchone()
                            db_rf = int(f_row["cnt"] or 0) if f_row is not None else 0
                            db_lf = 0
                        failed_total += db_rf + db_lf
                        recent_failed_total += db_rf
                        legacy_failed_total += db_lf
                        if db_rf > 0:
                            items.append(
                                {
                                    "kind": "session_failed_slices",
                                    "scope": f"sessions/{p.name}",
                                    "count": db_rf,
                                    "legacy_count": db_lf,
                                    "detail": (
                                        f"Zone 1 会话库 ({p.name}) 近 {RECENT_SLICE_WINDOW_DAYS} 天"
                                        f"存在 {db_rf} 个归档失败切片 (failed)"
                                        + (
                                            f"（另有 {db_lf} 个历史切片仅作留存）"
                                            if db_lf > 0
                                            else ""
                                        )
                                    ),
                                }
                            )
                except Exception:
                    continue
                finally:
                    if s_conn is not None:
                        s_conn.close()

        zone1_failed_slices = recent_failed_total
        heavy_zone1_pending = zone1_pending_slices >= 20
        if heavy_zone1_pending:
            items.append(
                {
                    "kind": "zone1_pending_slices_backlog",
                    "count": zone1_pending_slices,
                    "threshold": 20,
                    "detail": (
                        f"Zone 1 待压缩到期切片积压过多 ({zone1_pending_slices} >= 20)，"
                        "请检查会话压缩后台队列或隔离模型路由"
                    ),
                }
            )

        issue_count = (
            (1 if effective_active >= threshold else 0)
            + recent_failed_total
            + recent_unconfirmed_total
            + (1 if heavy_zone1_pending else 0)
        )
        if recent_failed_total >= 10 or effective_active >= threshold * 3:
            status = "critical"
            severity = "critical"
        elif issue_count > 0:
            status = "warn"
            severity = "warn"
        else:
            status = "ok"
            severity = "info"

        penalty = min(
            15,
            (5 if effective_active >= threshold else 0)
            + min(6, recent_failed_total * 2)
            + min(4, recent_unconfirmed_total)
            + (4 if heavy_zone1_pending else 0),
        )
        legacy_total = legacy_failed_total + legacy_unconfirmed_total
        legacy_note = (
            f"（另有 {legacy_total} 个超过 {RECENT_SLICE_WINDOW_DAYS} 天的历史迁移/旧失败切片："
            f"failed={legacy_failed_total} / unconfirmed={legacy_unconfirmed_total}，仅作信息留存）"
            if legacy_total > 0
            else ""
        )
        pending_note = f" / pending_due={zone1_pending_slices}" if heavy_zone1_pending else ""
        zone2_label = (
            f"Zone 2 活跃事件 {active_events}/{threshold}"
            if self.s.episodes_enabled
            else (
                f"Zone 2 活跃逻辑轮次 {logical_active_turns}/{threshold}"
                + (f"（原始事件 {active_events}）" if active_events != logical_active_turns else "")
            )
        )
        return {
            "id": "archive_backlog",
            "title": "归档积压与会话切片队列",
            "category": "pipeline",
            "status": status,
            "severity": severity,
            "count": issue_count,
            "score_penalty": penalty,
            "summary": (
                f"归档管线通畅：{zone2_label}，"
                f"Zone 1 近 {RECENT_SLICE_WINDOW_DAYS} 天无异常切片。{legacy_note}"
                if issue_count == 0
                else (
                    f"检测到归档积压或近期异常切片：{zone2_label}，"
                    f"Zone 1 近 {RECENT_SLICE_WINDOW_DAYS} 天 failed={recent_failed_total} / "
                    f"unconfirmed={recent_unconfirmed_total}{pending_note}。{legacy_note}"
                )
            ),
            "metrics": {
                "events_active": active_events,
                "logical_active_turns": logical_active_turns,
                "archive_threshold": threshold,
                "archive_pending_batches": pending_batches,
                "sessions_count": len(sessions),
                "session_failed_slices": failed_total,
                "session_unconfirmed_slices": unconfirmed_total,
                "recent_failed_slices": recent_failed_total,
                "legacy_failed_slices": legacy_failed_total,
                "recent_unconfirmed_slices": recent_unconfirmed_total,
                "legacy_unconfirmed_slices": legacy_unconfirmed_total,
                "zone1_failed_slices": zone1_failed_slices,
                "zone1_pending_slices": zone1_pending_slices,
                "recent_window_days": RECENT_SLICE_WINDOW_DAYS,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_storage_security(self, owner_conn: sqlite3.Connection) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        storage = self.storage_summary()

        # 1. SQLite PRAGMA quick_check across Owner, World, and Session DBs
        db_checks: dict[str, dict[str, Any]] = {}
        ok_owner, msg_owner = _quick_check_sqlite(
            self.owner.db_path, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
        )
        db_checks["owner"] = {"ok": ok_owner, "result": msg_owner}
        if not ok_owner:
            items.append(
                {
                    "kind": "sqlite_integrity_failed",
                    "target": "owner.sqlite3",
                    "detail": f"owner.sqlite3 PRAGMA quick_check 失败: {msg_owner}",
                }
            )

        ok_world, msg_world = _quick_check_sqlite(
            self.world.db_path, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
        )
        db_checks["world"] = {"ok": ok_world, "result": msg_world}
        if not ok_world:
            items.append(
                {
                    "kind": "sqlite_integrity_failed",
                    "target": "world.sqlite3",
                    "detail": f"world.sqlite3 PRAGMA quick_check 失败: {msg_world}",
                }
            )

        session_dbs_checked = 0
        session_dbs_failed = 0
        if self.sessions.sessions_dir.exists():
            for p in sorted(self.sessions.sessions_dir.glob("*.sqlite3")):
                session_dbs_checked += 1
                ok_s, msg_s = _quick_check_sqlite(
                    p, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
                )
                if not ok_s:
                    session_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"sessions/{p.name}",
                            "detail": f"Zone 1 会话库 PRAGMA quick_check 失败: {msg_s}",
                        }
                    )

        # 2. Fernet ciphertext verification (gAAAAA prefix) on Owner & World DBs
        blobs_verified = 0
        unencrypted_blobs = 0
        owner_blob_tables = (
            ("events", "payload_blob"),
            ("semantic_facts", "payload_blob"),
            ("episodes", "payload_blob"),
            ("notebook_entries", "payload_blob"),
            ("notes_docs", "payload_blob"),
            ("owner_ledger", "body_blob"),
            ("agy_origins", "position_blob"),
            ("embedding_cache", "vector_blob"),
        )
        for tbl, col in owner_blob_tables:
            for r in owner_conn.execute(
                f"SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200"
            ).fetchall():
                blobs_verified += 1
                raw = bytes(r[0])
                if not raw.startswith(_FERNET_PREFIX):
                    unencrypted_blobs += 1
                    items.append(
                        {
                            "kind": "non_fernet_blob",
                            "target": f"owner.{tbl}.{col}",
                            "detail": f"检测到非 Fernet 密文前缀的 payload ({tbl}.{col})",
                        }
                    )

        # 3. Zone 0 isolation verification on world.sqlite3
        zone_leaks = 0
        world_conn = self.world._connect(readonly=True)
        try:
            world_blob_tables = (
                ("event_ledger", "body_blob"),
                ("public_interactions", "payload"),
                ("pending_shares", "payload_blob"),
                ("world_events", "payload_blob"),
            )
            for tbl, col in world_blob_tables:
                for r in world_conn.execute(
                    f"SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200"
                ).fetchall():
                    blobs_verified += 1
                    raw = bytes(r[0])
                    if not raw.startswith(_FERNET_PREFIX):
                        unencrypted_blobs += 1
                        items.append(
                            {
                                "kind": "non_fernet_blob",
                                "target": f"world.{tbl}.{col}",
                                "detail": f"检测到非 Fernet 密文前缀的 payload (world.{tbl}.{col})",
                            }
                        )

            bad_vis = int(
                world_conn.execute(
                    "SELECT COUNT(*) FROM event_ledger WHERE visibility != 'public'"
                ).fetchone()[0]
            )
            bad_owner_sh = int(
                world_conn.execute(
                    "SELECT COUNT(*) FROM pending_shares WHERE is_owner != 0"
                ).fetchone()[0]
            )
            if bad_vis > 0 or bad_owner_sh > 0:
                zone_leaks += bad_vis + bad_owner_sh
                items.append(
                    {
                        "kind": "zone_isolation_violation",
                        "target": "world.sqlite3",
                        "detail": (
                            f"world.sqlite3 发现非法跨区记录: non_public_ledger={bad_vis}, "
                            f"is_owner_shares={bad_owner_sh}"
                        ),
                    }
                )

            # Check decrypted world texts for owner markers or secrets
            secrets = [s for s in self.s.configured_secrets() if len(s) >= 8]
            for tbl, ctx_prefix, col in (
                ("event_ledger", "event-ledger:", "body_blob"),
                ("world_events", "world:event:", "payload_blob"),
            ):
                for r in world_conn.execute(f"SELECT id, {col} FROM {tbl} LIMIT 200").fetchall():
                    try:
                        opened = self.world.vault.open(f"{ctx_prefix}{r['id']}", r[col])
                        blob_str = str(opened)
                    except Exception:
                        continue
                    if any(m in blob_str for m in _OWNER_LEAK_MARKERS) or any(
                        sec in blob_str for sec in secrets
                    ):
                        zone_leaks += 1
                        items.append(
                            {
                                "kind": "world_owner_marker_leak",
                                "target": f"world.{tbl}:{r['id']}",
                                "detail": "world.sqlite3 载荷中检测到 Owner 私有标记或敏感凭证特征",
                            }
                        )
        finally:
            world_conn.close()

        # 4. Workspace V2 (workspaces/*.sqlite3) symlink, permission, quick_check & leak audit
        workspace_dbs_checked = 0
        workspace_dbs_failed = 0
        ws_dir = self.s.workspaces_dir
        if ws_dir.is_symlink():
            workspace_dbs_failed += 1
            items.append(
                {
                    "kind": "workspace_symlink_detected",
                    "target": "workspaces",
                    "detail": "workspaces 目录检测到非法符号链接 (symlink)",
                }
            )
        elif ws_dir.exists():
            if os.name == "posix":
                try:
                    dir_mode = stat.S_IMODE(ws_dir.lstat().st_mode) & 0o777
                except OSError:
                    dir_mode = -1
                if dir_mode != 0o700:
                    items.append(
                        {
                            "kind": "workspace_permission_violation",
                            "target": "workspaces",
                            "detail": (
                                "workspaces 目录权限异常 "
                                f"({oct(dir_mode) if dir_mode >= 0 else 'unknown'})，必须为 0o700"
                            ),
                        }
                    )
            for p in sorted(
                (cand for cand in ws_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                workspace_dbs_checked += 1
                if p.is_symlink() or Path(f"{p}-wal").is_symlink() or Path(f"{p}-shm").is_symlink():
                    workspace_dbs_failed += 1
                    items.append(
                        {
                            "kind": "workspace_symlink_detected",
                            "target": f"workspaces/{p.name}",
                            "detail": (
                                f"Workspace V2 数据库检测到非法符号链接: workspaces/{p.name}"
                            ),
                        }
                    )
                    continue
                if os.name == "posix":
                    try:
                        f_mode = stat.S_IMODE(p.lstat().st_mode) & 0o777
                    except OSError:
                        f_mode = -1
                    if f_mode != 0o600:
                        items.append(
                            {
                                "kind": "workspace_permission_violation",
                                "target": f"workspaces/{p.name}",
                                "detail": (
                                    "Workspace V2 数据库文件权限异常 "
                                    f"({oct(f_mode) if f_mode >= 0 else 'unknown'})，必须为 0o600"
                                ),
                            }
                        )
                ok_w, msg_w = _quick_check_sqlite(
                    p, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
                )
                if not ok_w:
                    workspace_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"workspaces/{p.name}",
                            "detail": f"Workspace V2 数据库 PRAGMA quick_check 失败: {msg_w}",
                        }
                    )
                    continue

                w_conn: sqlite3.Connection | None = None
                try:
                    w_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    ws_tables = {
                        str(r[0])
                        for r in w_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if "workspace_meta" in ws_tables:
                        for mr in w_conn.execute(
                            "SELECT workspace_id_blob FROM workspace_meta "
                            "WHERE workspace_id_blob IS NOT NULL LIMIT 10"
                        ).fetchall():
                            blobs_verified += 1
                            if not bytes(mr[0]).startswith(_FERNET_PREFIX):
                                unencrypted_blobs += 1
                                items.append(
                                    {
                                        "kind": "non_fernet_blob",
                                        "target": (
                                            f"workspaces/{p.name}.workspace_meta.workspace_id_blob"
                                        ),
                                        "detail": (
                                            "检测到非 Fernet 密文前缀的 payload "
                                            f"(workspaces/{p.name}.workspace_meta)"
                                        ),
                                    }
                                )
                    if "workspace_entries" in ws_tables:
                        for br in w_conn.execute(
                            "SELECT payload_blob, vector_blob FROM workspace_entries LIMIT 200"
                        ).fetchall():
                            for col_name in ("payload_blob", "vector_blob"):
                                val_b = br[col_name]
                                if val_b is None:
                                    continue
                                blobs_verified += 1
                                if not bytes(val_b).startswith(_FERNET_PREFIX):
                                    unencrypted_blobs += 1
                                    items.append(
                                        {
                                            "kind": "non_fernet_blob",
                                            "target": (
                                                f"workspaces/{p.name}.workspace_entries.{col_name}"
                                            ),
                                            "detail": (
                                                "检测到非 Fernet 密文前缀的 payload "
                                                f"(workspaces/{p.name}.workspace_entries.{col_name})"
                                            ),
                                        }
                                    )
                        for wr in w_conn.execute(
                            "SELECT id, dedupe_key, kind, harness, content_sha256, vector_kind "
                            "FROM workspace_entries"
                        ).fetchall():
                            leaked_cols: list[str] = []
                            for col_name in (
                                "id",
                                "dedupe_key",
                                "kind",
                                "harness",
                                "content_sha256",
                                "vector_kind",
                            ):
                                raw_val = str(wr[col_name] or "").casefold()
                                if raw_val and any(m in raw_val for m in _OWNER_LEAK_MARKERS):
                                    leaked_cols.append(col_name)
                            if leaked_cols:
                                zone_leaks += len(leaked_cols)
                                items.append(
                                    {
                                        "kind": "workspace_owner_marker_leak",
                                        "target": f"workspaces/{p.name}:{wr['id']}",
                                        "columns": leaked_cols,
                                        "detail": (
                                            f"Workspace V2 明文列 ({', '.join(leaked_cols)}) "
                                            "检测到 Owner 私有标记越界泄漏"
                                        ),
                                    }
                                )
                except Exception as exc:
                    workspace_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"workspaces/{p.name}",
                            "detail": (
                                f"Workspace V2 数据库审计读取失败: error:{type(exc).__name__}"
                            ),
                        }
                    )
                finally:
                    if w_conn is not None:
                        w_conn.close()
        db_checks["workspaces"] = {
            "ok": workspace_dbs_failed == 0,
            "checked": workspace_dbs_checked,
            "failed": workspace_dbs_failed,
        }

        # 5. Legacy frozen Drive folder safety check
        legacy_violation = False
        for fid in (self.s.gdrive_export_folder_id, self.s.gdrive_backup_folder_id):
            if fid.strip() == LEGACY_FROZEN_DRIVE_FOLDER_ID:
                legacy_violation = True
        for fname in (self.s.gdrive_export_folder_name, self.s.gdrive_backup_folder_name):
            if fname.strip().casefold() == LEGACY_FROZEN_DRIVE_FOLDER_NAME.casefold():
                legacy_violation = True
        for ldir in (self.s.memory_data_dir, self.s.local_export_dir, self.s.local_backup_dir):
            if ldir is not None and LEGACY_FROZEN_DRIVE_FOLDER_NAME in ldir.resolve().parts:
                legacy_violation = True
        if legacy_violation:
            items.append(
                {
                    "kind": "legacy_drive_guard_violation",
                    "target": "config",
                    "detail": "配置路径或目录 ID 命中冻结只读的旧版 Antigravity_Memory！",
                }
            )

        cnt = len(items)
        status = "ok" if cnt == 0 else "critical"
        severity = "info" if cnt == 0 else "critical"
        penalty = 0 if cnt == 0 else min(40, cnt * 20)
        return {
            "id": "storage_security",
            "title": "SQLite 完整性与 Fernet 加密隔离",
            "category": "security",
            "status": status,
            "severity": severity,
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"所有数据库 quick_check 通过，已抽检 {blobs_verified} 条 "
                "Fernet 密文载荷且 Zone 0/2/V2 零越界。"
                if cnt == 0
                else f"发现 {cnt} 项严重存储完整性或加密隔离异常，请立即排查！"
            ),
            "metrics": {
                "sqlite_checks": db_checks,
                "session_dbs_checked": session_dbs_checked,
                "session_dbs_failed": session_dbs_failed,
                "workspace_dbs_checked": workspace_dbs_checked,
                "workspace_dbs_failed": workspace_dbs_failed,
                "fernet_blobs_verified": blobs_verified,
                "non_fernet_blobs": unencrypted_blobs,
                "zone_isolation_violations": zone_leaks,
                "legacy_drive_safe": not legacy_violation,
                "storage": storage,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    # ------------------------------------------------------------------
    # Safe Write Hygiene Action: Supersede Duplicate Fact (Zero Layer 0 touch!)
    # ------------------------------------------------------------------

    def supersede_fact(
        self,
        *,
        duplicate_fact_id: str,
        canonical_fact_id: str,
        dry_run: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        dup_id = str(duplicate_fact_id or "").strip()
        canon_id = str(canonical_fact_id or "").strip()
        if not dup_id or not canon_id:
            raise ApiError(
                422,
                "validation_error",
                "Both duplicate_fact_id and canonical_fact_id are required.",
            )
        if dup_id == canon_id:
            raise ApiError(
                422,
                "validation_error",
                "duplicate_fact_id and canonical_fact_id must be different.",
            )

        ts = float(self.owner._now() if now is None else now)
        self.owner.initialize()

        dup_fact = self.owner.get_fact(dup_id)
        if dup_fact is None:
            raise ApiError(404, "fact_not_found", f"Duplicate fact '{dup_id}' not found.")
        canon_fact = self.owner.get_fact(canon_id)
        if canon_fact is None:
            raise ApiError(404, "fact_not_found", f"Canonical fact '{canon_id}' not found.")

        if dup_fact["superseded_by"] is not None:
            raise ApiError(
                409,
                "already_superseded",
                f"Fact '{dup_id}' is already superseded by '{dup_fact['superseded_by']}'.",
            )
        if canon_fact["superseded_by"] is not None:
            raise ApiError(
                409,
                "canonical_not_active",
                f"Canonical fact '{canon_id}' is already superseded and cannot be canonical.",
            )

        dup_ev = set(dup_fact.get("evidence_event_ids") or ())
        canon_ev = set(canon_fact.get("evidence_event_ids") or ())
        merged_ev = sorted(dup_ev - canon_ev)

        actions = [
            f"Mark semantic_facts[{dup_id}].superseded_by = '{canon_id}'",
            f"Set semantic_facts[{dup_id}].valid_until = {ts:.2f}",
            f"Add fact_links edge '{canon_id}' -[supersedes]-> '{dup_id}'",
            (
                f"Copy {len(merged_ev)} evidence_event_ids to '{canon_id}' "
                "(Layer 0 events untouched)"
                if merged_ev
                else "No additional evidence_event_ids to copy (Layer 0 events untouched)"
            ),
        ]

        if dry_run:
            return {
                "dry_run": True,
                "applied": False,
                "duplicate_fact_id": dup_id,
                "canonical_fact_id": canon_id,
                "duplicate_fact": dup_fact,
                "canonical_fact": canon_fact,
                "merged_evidence_ids": merged_ev,
                "valid_until": ts,
                "actions": actions,
                "layer0_untouched": True,
            }

        with self.owner._lock:
            conn = self.owner._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row_dup = conn.execute(
                    "SELECT id, superseded_by FROM semantic_facts WHERE id=?", (dup_id,)
                ).fetchone()
                row_canon = conn.execute(
                    "SELECT id, superseded_by FROM semantic_facts WHERE id=?", (canon_id,)
                ).fetchone()
                if row_dup is None or row_canon is None:
                    raise ApiError(404, "fact_not_found", "Target fact no longer exists.")
                if row_dup["superseded_by"] is not None:
                    raise ApiError(
                        409,
                        "already_superseded",
                        f"Fact '{dup_id}' is already superseded.",
                    )
                if row_canon["superseded_by"] is not None:
                    raise ApiError(
                        409,
                        "canonical_not_active",
                        f"Canonical fact '{canon_id}' is no longer active.",
                    )

                conn.execute(
                    "UPDATE semantic_facts SET superseded_by=?, "
                    "valid_until=CASE WHEN valid_until IS NULL OR valid_until>? "
                    "THEN ? ELSE valid_until END, "
                    "updated_at=? WHERE id=? AND superseded_by IS NULL",
                    (canon_id, ts, ts, ts, dup_id),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO fact_links("
                    "src_id, dst_id, relation, weight, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (canon_id, dup_id, "supersedes", 1.0, ts),
                )
                for ev_id in merged_ev:
                    conn.execute(
                        "INSERT OR IGNORE INTO fact_evidence(fact_id, event_id) VALUES (?,?)",
                        (canon_id, ev_id),
                    )
                _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        self.retriever.invalidate()
        updated_dup = self.owner.get_fact(dup_id)
        updated_canon = self.owner.get_fact(canon_id)
        return {
            "dry_run": False,
            "applied": True,
            "duplicate_fact_id": dup_id,
            "canonical_fact_id": canon_id,
            "duplicate_fact": updated_dup,
            "canonical_fact": updated_canon,
            "merged_evidence_ids": merged_ev,
            "valid_until": ts,
            "actions": actions,
            "layer0_untouched": True,
        }

    # ------------------------------------------------------------------
    # Explorer Read-Only Queries (Events + Reverse Links, Facts + Ego Graph, etc.)
    # ------------------------------------------------------------------

    def explore_events(
        self,
        *,
        source: str | None = None,
        archive_state: str = "all",
        tag: str | None = None,
        q: str | None = None,
        limit: int = 30,
        offset: int = 0,
        order: str = "desc",
    ) -> dict[str, Any]:
        self.owner.initialize()
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        direction = "ASC" if str(order).lower() == "asc" else "DESC"

        clauses: list[str] = []
        params: list[Any] = []
        if archive_state and archive_state != "all":
            clauses.append("archive_state=?")
            params.append(archive_state)
        if source:
            clauses.append("source_client=?")
            params.append(source)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        conn = self.owner._connect(readonly=True)
        try:
            sources = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT source_client FROM events ORDER BY source_client ASC"
                ).fetchall()
            ]
            rows = conn.execute(
                f"SELECT * FROM events {where} ORDER BY timestamp_utc {direction}, seq {direction}",
                params,
            ).fetchall()
            tag_needle = tag.strip().lstrip("#").casefold() if tag else ""
            q_needle = q.strip().casefold() if q else ""

            all_tags: set[str] = set()
            matched: list[dict[str, Any]] = []
            for r in rows:
                ev = self.owner._decode_event_row(conn, r, include_amendments=True)
                if ev["tag"]:
                    all_tags.add(ev["tag"])
                if tag_needle and tag_needle not in ev["tag"].casefold():
                    continue
                if q_needle:
                    hay = (
                        f"{ev['id']} {ev['source_client']} {ev['tag']} "
                        f"{ev['dialogue'].get('user', '')} {ev['dialogue'].get('assistant', '')}"
                    ).casefold()
                    if q_needle not in hay:
                        continue
                ev["amendments_count"] = len(ev["amendments"])
                matched.append(ev)
        finally:
            conn.close()

        return {
            "items": matched[off : off + bounded],
            "total": len(matched),
            "limit": bounded,
            "offset": off,
            "sources": sources,
            "tags": sorted(all_tags),
        }

    def get_event_with_reverse_links(self, event_id: str) -> dict[str, Any] | None:
        self.owner.initialize()
        ts = self.owner._now()
        conn = self.owner._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None:
                return None
            ev = self.owner._decode_event_row(conn, row, include_amendments=True)

            # Reverse-linked semantic facts citing this event
            frows = conn.execute(
                "SELECT sf.* FROM semantic_facts sf "
                "JOIN fact_evidence fe ON fe.fact_id = sf.id "
                "WHERE fe.event_id=? ORDER BY sf.updated_at DESC",
                (event_id,),
            ).fetchall()
            reverse_facts: list[dict[str, Any]] = []
            for fr in frows:
                fact, _ = self.owner._decode_fact_row(conn, fr, ts=ts)
                reverse_facts.append(
                    {
                        "id": fact["id"],
                        "topic": fact["topic"],
                        "text": fact["text"],
                        "category": fact["category"],
                        "is_active": fact["is_active"],
                        "valid_from": fact["valid_from"],
                        "valid_until": fact["valid_until"],
                        "superseded_by": fact["superseded_by"],
                        "updated_at": fact["updated_at"],
                    }
                )

            # Reverse-linked episodes citing this event
            erows = conn.execute(
                "SELECT ep.* FROM episodes ep "
                "JOIN episode_evidence ee ON ee.episode_id = ep.id "
                "WHERE ee.event_id=? ORDER BY ep.end_ts DESC",
                (event_id,),
            ).fetchall()
            reverse_episodes: list[dict[str, Any]] = []
            for er in erows:
                ep = self.owner._decode_episode_row(conn, er, include_events=False)
                reverse_episodes.append(
                    {
                        "id": ep["id"],
                        "batch_id": ep["batch_id"],
                        "period": ep["period"],
                        "month": ep["month"],
                        "overview": ep["overview"],
                        "tags": ep["tags"],
                    }
                )
        finally:
            conn.close()

        ev["reverse_facts"] = reverse_facts
        ev["reverse_episodes"] = reverse_episodes
        return ev

    def explore_facts(
        self,
        *,
        status: str = "active",
        category: str | None = None,
        tag: str | None = None,
        entity: str | None = None,
        q: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.owner.initialize()
        ts = self.owner._now()
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        conn = self.owner._connect(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM semantic_facts ORDER BY updated_at DESC").fetchall()
            link_counts: dict[str, int] = {}
            for lr in conn.execute("SELECT src_id, dst_id FROM fact_links").fetchall():
                s_id = str(lr["src_id"])
                d_id = str(lr["dst_id"])
                link_counts[s_id] = link_counts.get(s_id, 0) + 1
                link_counts[d_id] = link_counts.get(d_id, 0) + 1

            categories: set[str] = set()
            cnt_active = 0
            cnt_sup = 0
            cnt_all = 0
            matched: list[dict[str, Any]] = []

            tag_needle = tag.strip().lstrip("#").casefold() if tag else ""
            ent_needle = entity.strip().casefold() if entity else ""
            q_needle = q.strip().casefold() if q else ""

            for r in rows:
                fact, _ = self.owner._decode_fact_row(conn, r, ts=ts)
                cnt_all += 1
                is_superseded = fact["superseded_by"] is not None
                if fact["is_active"]:
                    cnt_active += 1
                if is_superseded:
                    cnt_sup += 1
                if fact["category"]:
                    categories.add(fact["category"])

                if status == "active" and not fact["is_active"]:
                    continue
                if status == "superseded" and not is_superseded:
                    continue
                if category and fact["category"] != category:
                    continue
                if tag_needle and not any(tag_needle in t.casefold() for t in fact["tags"]):
                    continue
                if ent_needle and not any(ent_needle in e.casefold() for e in fact["entities"]):
                    continue
                if q_needle:
                    hay = (
                        f"{fact['id']} {fact['topic']} {fact['text']} "
                        f"{' '.join(fact['tags'])} {' '.join(fact['entities'])}"
                    ).casefold()
                    if q_needle not in hay:
                        continue
                fact["links_count"] = link_counts.get(fact["id"], 0)
                fact["evidence_count"] = len(fact["evidence_event_ids"])
                matched.append(fact)
        finally:
            conn.close()

        return {
            "items": matched[off : off + bounded],
            "total": len(matched),
            "limit": bounded,
            "offset": off,
            "categories": sorted(categories),
            "counts": {"active": cnt_active, "superseded": cnt_sup, "all": cnt_all},
        }

    def get_fact_ego_graph(self, fact_id: str) -> dict[str, Any] | None:
        self.owner.initialize()
        ts = self.owner._now()
        center = self.owner.get_fact(fact_id)
        if center is None:
            return None

        conn = self.owner._connect(readonly=True)
        try:
            # Build entity norms for center fact
            ent_rows = conn.execute(
                "SELECT entity_norm, entity_label FROM fact_entities WHERE fact_id=?",
                (fact_id,),
            ).fetchall()
            nodes_map: dict[str, dict[str, Any]] = {
                fact_id: {
                    "id": fact_id,
                    "kind": "fact",
                    "label": center["topic"] or fact_id,
                    "topic": center["topic"],
                    "text": center["text"],
                    "category": center["category"],
                    "is_center": True,
                    "is_active": center["is_active"],
                    "heat": center["heat"],
                }
            }
            edges: list[dict[str, Any]] = []
            seen_edges: set[tuple[str, str, str]] = set()
            neighbor_fact_ids: set[str] = set()

            def _add_edge(src: str, dst: str, kind: str, relation: str, weight: float) -> None:
                key = (src, dst, f"{kind}:{relation}")
                if key not in seen_edges:
                    seen_edges.add(key)
                    edges.append(
                        {
                            "source": src,
                            "target": dst,
                            "kind": kind,
                            "relation": relation,
                            "weight": round(float(weight), 3),
                        }
                    )

            for er in ent_rows:
                enorm = str(er["entity_norm"])
                try:
                    elabel = str(
                        self.owner.vault.open(
                            f"owner-memory:ent:{fact_id}:{enorm}", er["entity_label"]
                        )
                    )
                except Exception:
                    elabel = enorm[:12]
                ent_node_id = f"ent:{enorm[:16]}"
                peer_rows = conn.execute(
                    "SELECT fact_id FROM fact_entities WHERE entity_norm=?", (enorm,)
                ).fetchall()
                peer_ids = [str(pr["fact_id"]) for pr in peer_rows]
                nodes_map[ent_node_id] = {
                    "id": ent_node_id,
                    "kind": "entity",
                    "label": elabel,
                    "fact_count": len(peer_ids),
                }
                _add_edge(fact_id, ent_node_id, "has_entity", "mentions", 1.0)
                for pid in peer_ids:
                    if pid != fact_id:
                        neighbor_fact_ids.add(pid)
                        _add_edge(ent_node_id, pid, "shared_entity", "shared_entity", 0.72)

            # Direct explicit fact_links
            for lk in center.get("links") or ():
                src = str(lk["src_id"])
                dst = str(lk["dst_id"])
                rel = str(lk["relation"])
                w = float(lk["weight"])
                other = dst if src == fact_id else src
                if other != fact_id:
                    neighbor_fact_ids.add(other)
                _add_edge(src, dst, "fact_link", rel, w)

            # Decode all neighbor facts
            if neighbor_fact_ids:
                ph = ",".join("?" for _ in neighbor_fact_ids)
                nrows = conn.execute(
                    f"SELECT * FROM semantic_facts WHERE id IN ({ph})",
                    tuple(neighbor_fact_ids),
                ).fetchall()
                found_neighbors: set[str] = set()
                for nr in nrows:
                    nf, _ = self.owner._decode_fact_row(conn, nr, ts=ts)
                    found_neighbors.add(nf["id"])
                    nodes_map[nf["id"]] = {
                        "id": nf["id"],
                        "kind": "fact",
                        "label": nf["topic"] or nf["id"],
                        "topic": nf["topic"],
                        "text": nf["text"],
                        "category": nf["category"],
                        "is_center": False,
                        "is_active": nf["is_active"],
                        "heat": nf["heat"],
                    }
                # Prune edges pointing to missing facts
                valid_node_ids = set(nodes_map)
                edges = [
                    e
                    for e in edges
                    if e["source"] in valid_node_ids and e["target"] in valid_node_ids
                ]
        finally:
            conn.close()

        return {
            "center_id": fact_id,
            "center_fact": center,
            "nodes": list(nodes_map.values()),
            "edges": edges,
        }

    def explore_episodes(
        self,
        *,
        month: str | None = None,
        tag: str | None = None,
        q: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.owner.initialize()
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        conn = self.owner._connect(readonly=True)
        try:
            months = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT month FROM episodes ORDER BY month DESC"
                ).fetchall()
            ]
        finally:
            conn.close()

        all_eps: list[dict[str, Any]] = []
        ep_off = 0
        while True:
            page = self.owner.list_episodes(month=month, tag=tag, limit=200, offset=ep_off)
            batch = page["items"]
            if not batch:
                break
            all_eps.extend(batch)
            ep_off += len(batch)
            if ep_off >= int(page["total"]):
                break
        if q and q.strip():
            needle = q.strip().casefold()
            all_eps = [
                ep
                for ep in all_eps
                if needle
                in (
                    f"{ep['id']} {ep['period']} {' '.join(ep['tags'])} "
                    f"{ep['overview']} {' '.join(ep['bullets'])}"
                ).casefold()
            ]
        return {
            "items": all_eps[off : off + bounded],
            "total": len(all_eps),
            "limit": bounded,
            "offset": off,
            "months": months,
        }

    def explore_notebook(
        self,
        *,
        section: str | None = None,
        tag: str | None = None,
        q: str | None = None,
        include_revisions: bool = True,
    ) -> dict[str, Any]:
        self.owner.initialize()
        entries = self.owner.list_notebook_entries(section=section, tag=tag)
        if q and q.strip():
            needle = q.strip().casefold()
            entries = [
                e
                for e in entries
                if needle
                in (
                    f"{e['id']} {e['section']} {e['title']} {e['content']} {' '.join(e['tags'])}"
                ).casefold()
            ]
        enriched: list[dict[str, Any]] = []
        for e in entries:
            item = dict(e)
            if include_revisions:
                item["revisions"] = self.owner.list_notebook_revisions(e["id"])
            else:
                item["revisions"] = []
            enriched.append(item)
        evergreen_md = self.owner.render_notebook_markdown(include_index=False)
        return {
            "entries": enriched,
            "total": len(enriched),
            "evergreen_markdown": evergreen_md,
            "pinned_chars": len(evergreen_md),
        }

    def explore_notes(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        self.owner.initialize()
        all_docs = self.owner.list_note_docs()
        categories = sorted({d["category"] for d in all_docs if d["category"]})
        docs = self.owner.list_note_docs(category=category, tag=tag)
        if q and q.strip():
            needle = q.strip().casefold()
            docs = [
                d
                for d in docs
                if needle
                in (
                    f"{d['slug']} {d['title']} {d['category']} {' '.join(d['tags'])} {d['content']}"
                ).casefold()
            ]
        items = [{**d, "chars": len(d["content"])} for d in docs]
        return {"items": items, "total": len(items), "categories": categories}

    def explore_sessions(self, *, q: str | None = None) -> dict[str, Any]:
        all_sessions = self.sessions.list_sessions()
        summary = {
            "count": len(all_sessions),
            "total_dual_entries": sum(int(s["dual_entries_count"]) for s in all_sessions),
            "total_dual_chars": sum(int(s["dual_chars"]) for s in all_sessions),
            "total_failed_slices": sum(int(s["archive_failed_slices"]) for s in all_sessions),
            "total_unconfirmed_slices": sum(
                int(s["archive_unconfirmed_slices"]) for s in all_sessions
            ),
        }
        items = all_sessions
        if q and q.strip():
            needle = q.strip().casefold()
            items = [s for s in all_sessions if needle in str(s["scope"]).casefold()]
        return {"items": items, "total": len(items), "summary": summary}

    def explore_world(self, *, include_settled: bool = True, limit: int = 50) -> dict[str, Any]:
        self.world.initialize()
        now = self.world._now()
        bounded = max(1, min(int(limit), 100))
        interaction_max_age = max(now, 43200.0) if include_settled else 43200.0
        return {
            "stats": self.world.stats(now=now),
            "ledger": self.world.read_ledger(
                include_settled=include_settled, limit=bounded, now=now
            ),
            "interactions": self.world.list_public_interactions(
                limit=bounded, max_age_seconds=interaction_max_age, now=now
            ),
            "shares": self.world.list_group_shares(status="all", limit=bounded, now=now),
            "world_events": self.world.list_world_events(limit=bounded, now=now),
        }

    # ------------------------------------------------------------------
    # Full Multi-Layer Constellation Graph (Graph-First Interactive UI)
    # ------------------------------------------------------------------

    def build_constellation_graph(
        self,
        *,
        include_superseded: bool = True,
        max_facts: int | None = None,
        max_events: int | None = None,
        max_episodes: int | None = None,
        max_notebook: int | None = None,
        max_notes: int | None = None,
        max_sessions: int | None = None,
        compact_events: bool = False,
        include_topics: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Load every eligible node by default. Explicit limits apply only to that layer."""
        limits = {
            "facts": max_facts,
            "events": max_events,
            "episodes": max_episodes,
            "notebook": max_notebook,
            "notes": max_notes,
            "sessions": max_sessions,
        }
        if any(n is not None and (type(n) is not int or n < 1) for n in limits.values()):
            raise ValueError("Graph limits must be positive integers or None")
        truncated = dict.fromkeys(limits, False)

        def window[T](layer: str, rows: Iterable[T]) -> Iterator[T]:
            limit = limits[layer]
            for i, row in enumerate(rows):
                if limit is not None and i >= limit:
                    truncated[layer] = True
                    break
                yield row

        self.owner.initialize()
        self.world.initialize()
        ts = float(self.owner._now() if now is None else now)

        checkup = self.run_checkup(now=ts)
        issues_by_node: dict[str, list[dict[str, Any]]] = {}
        duplicate_pairs: list[dict[str, Any]] = []

        def _push_issue(node_id: str, issue: dict[str, Any]) -> None:
            bucket = issues_by_node.setdefault(node_id, [])
            if len(bucket) < 8:
                bucket.append(issue)

        for chk in checkup.get("checks") or ():
            cid = str(chk.get("id") or "")
            sev = str(chk.get("severity") or "warn")
            items = chk.get("items") or ()
            if cid == "duplicate_facts":
                for it in items:
                    dup_id = str(it.get("duplicate_fact_id") or "")
                    canon_id = str(it.get("canonical_fact_id") or "")
                    sim = float(it.get("similarity") or 0.0)
                    mtype = str(it.get("match_type") or "semantic")
                    if dup_id and canon_id:
                        duplicate_pairs.append(dict(it))
                        _push_issue(
                            f"fact:{dup_id}",
                            {
                                "check": cid,
                                "severity": "warn",
                                "label": f"重复事实 ({round(sim * 100)}%)",
                                "detail": f"与主事实 {canon_id} 高度重复 ({mtype})",
                                "partner_id": f"fact:{canon_id}",
                                "duplicate_fact_id": dup_id,
                                "canonical_fact_id": canon_id,
                                "similarity": sim,
                                "match_type": mtype,
                            },
                        )
            elif cid == "fragmented_facts":
                for it in items:
                    fid = str(it.get("fact_id") or "")
                    if fid:
                        _push_issue(
                            f"fact:{fid}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "碎片/低信息量",
                                "detail": ", ".join(it.get("reasons") or ()),
                            },
                        )
            elif cid == "orphan_evidence":
                for it in items:
                    fid = str(it.get("fact_id") or "")
                    ep_id = str(it.get("episode_id") or "")
                    if fid:
                        _push_issue(
                            f"fact:{fid}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "断链/缺失证据",
                                "detail": str(it.get("detail") or ""),
                            },
                        )
                    elif ep_id:
                        _push_issue(
                            f"episode:{ep_id}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "情景证据断链",
                                "detail": str(it.get("detail") or ""),
                            },
                        )
            elif cid in {"graph_hygiene", "bitemporal_hygiene"}:
                for it in items:
                    fid = str(it.get("fact_id") or it.get("src_id") or "")
                    if fid:
                        _push_issue(
                            f"fact:{fid}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "图谱异常" if cid == "graph_hygiene" else "双时态异常",
                                "detail": str(it.get("detail") or ""),
                            },
                        )
            elif cid == "embedding_coverage":
                for it in items:
                    layer = str(it.get("layer") or "")
                    iid = str(it.get("item_id") or "")
                    prefix = {"facts": "fact", "episodes": "episode", "events": "event"}.get(layer)
                    if prefix and iid:
                        _push_issue(
                            f"{prefix}:{iid}",
                            {
                                "check": cid,
                                "severity": "warn",
                                "label": "待补齐语义向量",
                                "detail": str(it.get("detail") or ""),
                            },
                        )

        nodes_map: dict[str, dict[str, Any]] = {}
        topic_vectors: dict[str, bytes] = {}
        edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str]] = set()
        timestamps: list[float] = []

        def _track_ts(val: Any) -> None:
            try:
                f = float(val)
            except (TypeError, ValueError):
                return
            if f > 0:
                timestamps.append(f)

        def _add_edge(
            src: str,
            dst: str,
            kind: str,
            relation: str,
            weight: float = 1.0,
            *,
            directed: bool = False,
            xray_only: bool = False,
            meta: dict[str, Any] | None = None,
        ) -> None:
            if src == dst:
                return
            key = (src, dst, f"{kind}:{relation}")
            if key in seen_edges:
                return
            seen_edges.add(key)
            edges.append(
                {
                    "id": f"e:{len(edges)}",
                    "source": src,
                    "target": dst,
                    "kind": kind,
                    "relation": relation,
                    "weight": round(float(weight), 3),
                    "directed": directed,
                    "xray_only": xray_only,
                    "meta": meta or {},
                }
            )

        entity_label_by_norm: dict[str, str] = {}
        entity_fact_ids: dict[str, list[str]] = {}
        fact_tag_index: dict[str, list[tuple[int, str]]] = {}
        entity_name_to_node: dict[str, str] = {}
        referenced_event_ids: set[str] = set()

        conn = self.owner._connect(readonly=True)
        try:
            conn.execute("BEGIN")
            # 1. Layer 2 Semantic Facts
            fact_rows = conn.execute(
                "SELECT * FROM semantic_facts WHERE ? OR superseded_by IS NULL "
                "ORDER BY heat DESC, updated_at DESC",
                (include_superseded,),
            )
            kept_facts: list[dict[str, Any]] = []
            for row in window("facts", fact_rows):
                fact, vector = self.owner._decode_fact_row(conn, row, ts=ts)
                if include_topics and vector:
                    topic_vectors[f"fact:{fact['id']}"] = vector
                kept_facts.append(fact)

            kept_fact_ids = {f["id"] for f in kept_facts}
            for fact in kept_facts:
                fid = fact["id"]
                nid = f"fact:{fid}"
                _track_ts(fact["valid_from"])
                _track_ts(fact["created_at"])
                _track_ts(fact["updated_at"])
                if fact["valid_until"] is not None:
                    _track_ts(fact["valid_until"])
                ev_ids = list(fact.get("evidence_event_ids") or ())
                referenced_event_ids.update(ev_ids)
                for tg in fact.get("tags") or ():
                    tkey = str(tg).strip().casefold()
                    if tkey:
                        fact_tag_index.setdefault(tkey, []).append((int(fact["heat"]), nid))
                nodes_map[nid] = {
                    "id": nid,
                    "raw_id": fid,
                    "kind": "fact",
                    "zone": 2,
                    "label": fact["topic"] or fid,
                    "subtitle": f"{fact['category']} · {source_badge_for(fact['source'])}",
                    "preview": fact["text"][:260],
                    "text": fact["text"],
                    "category": fact["category"],
                    "source": fact["source"],
                    "source_badge": source_badge_for(fact["source"]),
                    "tags": list(fact.get("tags") or ()),
                    "entities": list(fact.get("entities") or ()),
                    "heat": int(fact.get("heat") or 1),
                    "pinned": False,
                    "vector_kind": str(fact.get("vector_kind") or "none"),
                    "created_at": fact["created_at"],
                    "updated_at": fact["updated_at"],
                    "valid_from": fact["valid_from"],
                    "valid_until": fact["valid_until"],
                    "superseded_by": fact["superseded_by"],
                    "is_active": bool(fact["is_active"]),
                    "evidence_event_ids": ev_ids,
                    "issues": issues_by_node.get(nid, []),
                    "meta": {},
                }

            # 2. Entities connected to kept facts
            if kept_fact_ids:
                # A placeholder per ID (twice for links) exceeds SQLite's variable limit
                # on large graphs. Stream the indices and filter before decryption.
                ent_rows = conn.execute(
                    "SELECT fact_id, entity_norm, entity_label FROM fact_entities"
                )
                for er in ent_rows:
                    fid = str(er["fact_id"])
                    if fid not in kept_fact_ids:
                        continue
                    enorm = str(er["entity_norm"])
                    enid = f"entity:{enorm[:16]}"
                    if enorm not in entity_label_by_norm:
                        try:
                            elabel = str(
                                self.owner.vault.open(
                                    f"owner-memory:ent:{fid}:{enorm}", er["entity_label"]
                                )
                            )
                        except Exception:
                            elabel = enorm[:12]
                        entity_label_by_norm[enorm] = elabel
                    entity_fact_ids.setdefault(enorm, []).append(fid)
                    _add_edge(f"fact:{fid}", enid, "has_entity", "mentions", 0.85)

                for enorm, fids in entity_fact_ids.items():
                    enid = f"entity:{enorm[:16]}"
                    elabel = entity_label_by_norm.get(enorm, enorm[:12])
                    uniq_fids = sorted(set(fids))
                    # Derive entity birth time from earliest linked fact
                    e_times = [
                        float(nodes_map[f"fact:{fid}"]["valid_from"])
                        for fid in uniq_fids
                        if f"fact:{fid}" in nodes_map
                    ]
                    e_birth = min(e_times) if e_times else ts
                    entity_name_to_node[elabel.strip().casefold()] = enid
                    nodes_map[enid] = {
                        "id": enid,
                        "raw_id": enorm[:16],
                        "kind": "entity",
                        "zone": 2,
                        "label": f"@{elabel}",
                        "subtitle": f"实体枢纽 · 关联 {len(uniq_fids)} 条事实",
                        "preview": f"共享实体 @{elabel}，连接 {len(uniq_fids)} 条语义事实。",
                        "text": elabel,
                        "category": "entity",
                        "source": "graph",
                        "source_badge": "[Entity]",
                        "tags": [],
                        "entities": [elabel],
                        "heat": min(10, 2 + len(uniq_fids)),
                        "pinned": False,
                        "vector_kind": "none",
                        "created_at": e_birth,
                        "updated_at": ts,
                        "valid_from": e_birth,
                        "valid_until": None,
                        "superseded_by": None,
                        "is_active": True,
                        "evidence_event_ids": [],
                        "issues": [],
                        "meta": {
                            "entity_name": elabel,
                            "fact_count": len(uniq_fids),
                            "fact_ids": uniq_fids,
                        },
                    }

                # Explicit fact_links between kept facts
                link_rows = conn.execute("SELECT src_id, dst_id, relation, weight FROM fact_links")
                for lr in link_rows:
                    if lr["src_id"] not in kept_fact_ids or lr["dst_id"] not in kept_fact_ids:
                        continue
                    src_f = f"fact:{lr['src_id']}"
                    dst_f = f"fact:{lr['dst_id']}"
                    rel = str(lr["relation"] or "relates")
                    ekind = "supersedes" if rel == "supersedes" else "fact_link"
                    _add_edge(
                        src_f,
                        dst_f,
                        ekind,
                        rel,
                        float(lr["weight"] or 1.0),
                        directed=True,
                    )

            # Ensure superseded_by links appear even if fact_links missed one
            for fact in kept_facts:
                sup = fact.get("superseded_by")
                if sup and sup in kept_fact_ids:
                    _add_edge(
                        f"fact:{sup}",
                        f"fact:{fact['id']}",
                        "supersedes",
                        "supersedes",
                        1.0,
                        directed=True,
                    )

            # 3. Layer 2 Episodes
            paths = EpisodeThreads(conn, self.owner, ts, episodes=self.s.episodes_enabled)
            visible_episodes: set[str] = set()
            ep_rows = (
                conn.execute("SELECT * FROM episodes ORDER BY end_ts DESC")
                if self.s.episodes_enabled
                else ()
            )
            for er in window("episodes", ep_rows):
                ep = self.owner._decode_episode_row(conn, er, include_events=False)
                visible_episodes.add(ep["id"])
                eid = f"episode:{ep['id']}"
                _track_ts(ep["start_ts"])
                _track_ts(ep["end_ts"])
                ev_ids = list(ep.get("evidence_event_ids") or ())
                referenced_event_ids.update(ev_ids)
                nodes_map[eid] = {
                    "id": eid,
                    "raw_id": ep["id"],
                    "kind": "episode",
                    "zone": 2,
                    "label": ep["period"] or ep["id"],
                    "subtitle": f"情景归档 · {len(ev_ids)} 条原话",
                    "preview": ep["overview"][:260],
                    "text": ep["overview"],
                    "category": ep["month"],
                    "source": "episode_archive",
                    "source_badge": "[Episode]",
                    "tags": list(ep.get("tags") or ()),
                    "entities": [],
                    "heat": 5,
                    "pinned": False,
                    "vector_kind": str(ep.get("vector_kind") or "none"),
                    "created_at": ep["created_at"],
                    "updated_at": ep["end_ts"],
                    "valid_from": ep["start_ts"],
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": ev_ids,
                    "issues": issues_by_node.get(eid, []),
                    "meta": {
                        "batch_id": ep["batch_id"],
                        "period": ep["period"],
                        "month": ep["month"],
                        "bullets": list(ep.get("bullets") or ()),
                    },
                }

            # 4. Stream full history. A finite window prefers referenced, then recent turns.
            def event_rows() -> Iterator[sqlite3.Row]:
                if max_events is None:
                    yield from conn.execute(
                        "SELECT * FROM events ORDER BY timestamp_utc DESC, seq DESC"
                    )
                    return
                ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT id FROM events ORDER BY timestamp_utc DESC, seq DESC"
                    )
                ]
                ids.sort(key=lambda eid: eid not in referenced_event_ids)
                for eid in window("events", ids):
                    yield conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()

            amendments = dict(
                conn.execute("SELECT event_id, COUNT(*) FROM event_amendments GROUP BY event_id")
            )
            for r in event_rows():
                ev = self.owner._decode_event_row(conn, r, include_amendments=False)
                paths.add(ev)
                evid = f"event:{ev['id']}"
                if include_topics and r["vector_blob"]:
                    vector = try_open_vector_blob(
                        self.owner.vault, f"owner:event_vec:{ev['id']}", r["vector_blob"]
                    )
                    if vector:
                        topic_vectors[evid] = vector
                _track_ts(ev["timestamp_epoch"])
                user_txt = str(ev["dialogue"].get("user") or "").strip()
                asst_txt = str(ev["dialogue"].get("assistant") or "").strip()
                short_lbl = (user_txt[:22] + ("…" if len(user_txt) > 22 else "")) or ev["tag"]
                nodes_map[evid] = {
                    "id": evid,
                    "raw_id": ev["id"],
                    "kind": "event",
                    "zone": 2,
                    "label": short_lbl,
                    "subtitle": f"{ev['source_badge']} · #{ev['seq']} · {ev['archive_state']}",
                    "preview": f"BOISER: {user_txt[:140]}\n哈基米: {asst_txt[:140]}",
                    "text": user_txt[:140] if compact_events else user_txt,
                    "category": ev["archive_state"],
                    "source": ev["source_client"],
                    "source_badge": ev["source_badge"],
                    "tags": [ev["tag"]] if ev["tag"] else [],
                    "entities": [],
                    "heat": 3 if ev["archive_state"] == "active" else 2,
                    "pinned": False,
                    "vector_kind": str(ev.get("vector_kind") or "none"),
                    "created_at": ev["timestamp_epoch"],
                    "updated_at": ev["timestamp_epoch"],
                    "valid_from": ev["timestamp_epoch"],
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": [ev["id"]],
                    "issues": issues_by_node.get(evid, []),
                    "meta": {
                        "seq": ev["seq"],
                        "timestamp_iso": ev.get("timestamp") or _iso_utc(ev["timestamp_epoch"]),
                        "archive_state": ev["archive_state"],
                        "amendments_count": amendments.get(ev["id"], 0),
                        **({"compact": True} if compact_events else {"dialogue": ev["dialogue"]}),
                    },
                }

            # A window only changes rendered nodes. Resolve the remaining archive evidence
            # in this same snapshot, so a hidden middle segment never becomes a shortcut.
            if truncated["events"]:
                paths.complete_window(conn, nodes_map)
            episode_threads, thread_edges = (
                paths.project(visible_episodes) if visible_episodes else ([], [])
            )
            for edge in thread_edges:
                _add_edge(**edge)

            # Each private conversation anchors its contiguous runs. The remaining
            # links go from one original turn to the next, never through a summary.
            conversations = paths.conversations(nodes_map)
            for convo in conversations:
                members = convo["turns"]
                hub = f"conversation:{convo['id']}"
                # A time slider can stop between the first saved response and
                # its revision. Only versions inside the current window count.
                first = min(
                    (t for m in members for t in (m, *m.get("earlier_replies", ()))),
                    key=lambda t: t["created_at"],
                )
                root = nodes_map[f"event:{first['id']}"]
                nodes_map[hub] = {
                    "id": hub,
                    "raw_id": convo["id"],
                    "kind": "conversation",
                    "zone": 2,
                    "label": root["label"],
                    "subtitle": f"{convo['source_badge']} · 原话会话",
                    "preview": root["preview"],
                    "text": root["text"],
                    "category": "conversation",
                    "source": root["source"],
                    "source_badge": convo["source_badge"],
                    "tags": [],
                    "entities": [],
                    "heat": 4,
                    "pinned": False,
                    "vector_kind": "none",
                    "created_at": first["created_at"],
                    "valid_from": first["created_at"],
                    "updated_at": max(m["created_at"] for m in members),
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": [],
                    "issues": [],
                    "meta": {"order": convo["order"], "turn_count": len(members)},
                }
                for i, member in enumerate(members):
                    target = f"event:{member['id']}"
                    nodes_map[target]["meta"].update(
                        conversation_key=convo["id"],
                        conversation_index=i,
                    )
                    # Keep original evidence nodes and citations intact. Earlier
                    # Stop replies are siblings within a turn, never its neighbors.
                    for version_index, reply in enumerate(member.get("earlier_replies", [])):
                        earlier = f"event:{reply['id']}"
                        nodes_map[earlier]["meta"].update(
                            conversation_key=convo["id"],
                            conversation_index=i,
                            reply_index=version_index,
                            reply_to=member["id"],
                        )
                        _add_edge(
                            target,
                            earlier,
                            "reply_version",
                            "同轮较早回复",
                            0.42,
                            meta={"conversation_key": convo["id"]},
                        )
                    if member["linked"]:
                        meta = {"conversation_key": convo["id"]}
                        relation = "下一轮" if convo["order"] == "steps" else "时间相邻"
                        if member.get("archive_only"):
                            meta["archived"] = True
                            relation = "后续存档"
                        _add_edge(
                            f"event:{members[i - 1]['id']}",
                            target,
                            "next_turn",
                            relation,
                            0.66,
                            directed=True,
                            meta=meta,
                        )
                    else:
                        _add_edge(
                            hub,
                            target,
                            "conversation_start",
                            "会话片段",
                            0.76,
                            meta={"conversation_key": convo["id"]},
                        )

            # Link facts & episodes -> kept Layer 0 events
            for fact in kept_facts:
                fnid = f"fact:{fact['id']}"
                for ev_id in fact.get("evidence_event_ids") or ():
                    evnid = f"event:{ev_id}"
                    if evnid in nodes_map:
                        _add_edge(fnid, evnid, "evidence", "evidenced_by", 0.58, directed=True)

            for nid, node in list(nodes_map.items()):
                if node["kind"] == "episode":
                    for ev_id in node.get("evidence_event_ids") or ():
                        evnid = f"event:{ev_id}"
                        if evnid in nodes_map:
                            _add_edge(nid, evnid, "evidence", "summarizes", 0.68, directed=True)

        finally:
            conn.close()

        # Only connect nodes already in the graph window. The inspector uses the compact
        # turn list to follow a conversation across the window without adding every event.
        dialogue = self.svc.agy.graph_turns(ts) if self.svc.agy is not None else []
        for turn in dialogue:
            if "previous_id" not in turn:
                continue
            src, dst = f"event:{turn['previous_id']}", f"event:{turn['id']}"
            if src in nodes_map and dst in nodes_map:
                _add_edge(
                    src,
                    dst,
                    "followup",
                    "存档跟进" if turn["archived"] else "后续对话",
                    0.75,
                    directed=True,
                    meta={"archived": turn["archived"]},
                )

        # 5. Layer 1 Notebook entries & Notes docs
        def _bridge_by_tags(node_id: str, tags: list[str]) -> None:
            linked = 0
            for tg in tags:
                tkey = str(tg).strip().casefold()
                if not tkey:
                    continue
                if tkey in entity_name_to_node:
                    _add_edge(
                        node_id,
                        entity_name_to_node[tkey],
                        "tag_affinity",
                        f"#{tkey}",
                        0.42,
                    )
                    linked += 1
                elif tkey in fact_tag_index:
                    best_fnid = sorted(fact_tag_index[tkey], reverse=True)[0][1]
                    _add_edge(node_id, best_fnid, "tag_affinity", f"#{tkey}", 0.35)
                    linked += 1
                if linked >= 2:
                    break

        for nb in window("notebook", self.owner.list_notebook_entries()):
            nbid = f"notebook:{nb['id']}"
            _track_ts(nb["created_at"])
            _track_ts(nb["updated_at"])
            revs = self.owner.list_notebook_revisions(nb["id"])
            nodes_map[nbid] = {
                "id": nbid,
                "raw_id": nb["id"],
                "kind": "notebook",
                "zone": 2,
                "label": nb["title"] or nb["section"],
                "subtitle": f"小本本 · {nb['section']}" + (" · 置顶" if nb["pinned"] else ""),
                "preview": nb["content"][:260],
                "text": nb["content"],
                "category": nb["section"],
                "source": nb["source_client"] or "notebook",
                "source_badge": source_badge_for(nb["source_client"] or "notebook"),
                "tags": list(nb.get("tags") or ()),
                "entities": [],
                "heat": 9 if nb["pinned"] else 4,
                "pinned": bool(nb["pinned"]),
                "vector_kind": "legacy_hash",
                "created_at": nb["created_at"],
                "updated_at": nb["updated_at"],
                "valid_from": nb["created_at"],
                "valid_until": None,
                "superseded_by": None,
                "is_active": True,
                "evidence_event_ids": [],
                "issues": [],
                "meta": {
                    "section": nb["section"],
                    "revisions_count": len(revs),
                    "revisions": revs,
                },
            }
            _bridge_by_tags(nbid, list(nb.get("tags") or ()))

        for doc in window("notes", self.owner.list_note_docs()):
            docid = f"note:{doc['slug']}"
            _track_ts(doc["created_at"])
            _track_ts(doc["updated_at"])
            nodes_map[docid] = {
                "id": docid,
                "raw_id": doc["slug"],
                "kind": "note",
                "zone": 2,
                "label": doc["title"] or doc["slug"],
                "subtitle": f"笔记 · {doc['category']}",
                "preview": doc["content"][:260],
                "text": doc["content"],
                "category": doc["category"],
                "source": doc["source_client"] or "notes",
                "source_badge": source_badge_for(doc["source_client"] or "notes"),
                "tags": list(doc.get("tags") or ()),
                "entities": [],
                "heat": 5,
                "pinned": False,
                "vector_kind": "legacy_hash",
                "created_at": doc["created_at"],
                "updated_at": doc["updated_at"],
                "valid_from": doc["created_at"],
                "valid_until": None,
                "superseded_by": None,
                "is_active": True,
                "evidence_event_ids": [],
                "issues": [],
                "meta": {"slug": doc["slug"], "chars": len(doc["content"])},
            }
            _bridge_by_tags(docid, list(doc.get("tags") or ()))

        # 6. Zone 1 Isolated Sessions (outer-orbit isolated nodes)
        sessions = self.sessions.list_sessions(
            now=ts, recent_window_seconds=RECENT_SLICE_WINDOW_SECONDS
        )
        for sess in window("sessions", sessions):
            scope = str(sess["scope"])
            shash = str(sess.get("scope_hash") or scope)
            sid = f"session:{shash[:16]}"
            parts = scope.split(":")
            short_scope = f"{parts[1]}:{parts[-1]}" if len(parts) >= 2 else scope
            s_issues: list[dict[str, Any]] = []
            f_cnt = int(sess.get("archive_failed_slices") or 0)
            u_cnt = int(sess.get("archive_unconfirmed_slices") or 0)
            rf_cnt = int(sess["recent_failed_slices"] if "recent_failed_slices" in sess else f_cnt)
            ru_cnt = int(
                sess["recent_unconfirmed_slices"] if "recent_unconfirmed_slices" in sess else u_cnt
            )
            if rf_cnt > 0:
                s_issues.append(
                    {
                        "check": "archive_backlog",
                        "severity": "warn",
                        "label": f"近期失败切片 {rf_cnt}",
                        "detail": (
                            f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                            f"{rf_cnt} 个归档失败切片"
                        ),
                    }
                )
            if ru_cnt > 0:
                s_issues.append(
                    {
                        "check": "archive_backlog",
                        "severity": "warn",
                        "label": f"近期待确认切片 {ru_cnt}",
                        "detail": (
                            f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 {ru_cnt} 个未确认切片"
                        ),
                    }
                )
            nodes_map[sid] = {
                "id": sid,
                "raw_id": scope,
                "kind": "session",
                "zone": 1,
                "label": f"群 {short_scope}",
                "subtitle": f"Zone 1 独立会话 · {sess['dual_entries_count']} 条 DualMemory",
                "preview": (
                    f"物理隔离会话库 {scope} (E{sess['epoch']}/V{sess['version']}，"
                    f"failed={f_cnt}，unconfirmed={u_cnt})"
                ),
                "text": scope,
                "category": "zone1_session",
                "source": parts[1] if len(parts) >= 2 else "session",
                "source_badge": "[Z1]",
                "tags": [],
                "entities": [],
                "heat": 4,
                "pinned": False,
                "vector_kind": "none",
                "created_at": ts,
                "updated_at": ts,
                "valid_from": min(timestamps) if timestamps else ts,
                "valid_until": None,
                "superseded_by": None,
                "is_active": True,
                "evidence_event_ids": [],
                "issues": s_issues,
                "meta": dict(sess),
            }

        # 7. Checkup X-Ray Duplicate Arcs
        for dp in duplicate_pairs:
            d_nid = f"fact:{dp['duplicate_fact_id']}"
            c_nid = f"fact:{dp['canonical_fact_id']}"
            if d_nid in nodes_map and c_nid in nodes_map:
                pct = int(round(float(dp["similarity"]) * 100))
                _add_edge(
                    d_nid,
                    c_nid,
                    "duplicate",
                    f"重复 {pct}%",
                    float(dp["similarity"]),
                    directed=True,
                    xray_only=True,
                    meta=dp,
                )

        # Compute degree (normal edges only) & summary stats
        degree_counts: dict[str, int] = {}
        for e in edges:
            if not e["xray_only"]:
                degree_counts[e["source"]] = degree_counts.get(e["source"], 0) + 1
                degree_counts[e["target"]] = degree_counts.get(e["target"], 0) + 1

        by_kind: dict[str, int] = {}
        issue_nodes = 0
        for nid, node in nodes_map.items():
            node["degree"] = degree_counts.get(nid, 0)
            k = str(node["kind"])
            by_kind[k] = by_kind.get(k, 0) + 1
            if node["issues"]:
                issue_nodes += 1

        # The oldest linked task can predate every star in the loaded window.
        for turn in dialogue:
            _track_ts(turn["created_at"])
        min_ts = min(timestamps) if timestamps else ts - 86400.0
        max_ts = max(max(timestamps), ts) if timestamps else ts

        return {
            "generated_at": _iso_utc(ts),
            "health_score": checkup["health_score"],
            "health_status": checkup["status"],
            "summary_counts": checkup["summary_counts"],
            "time_range": {
                "min_ts": round(min_ts, 3),
                "max_ts": round(max_ts, 3),
                "now_ts": round(ts, 3),
            },
            "counts": {
                "nodes": len(nodes_map),
                "edges": len(edges),
                "by_kind": by_kind,
                "issue_nodes": issue_nodes,
                "duplicate_pairs": len(duplicate_pairs),
            },
            "nodes": list(nodes_map.values()),
            "edges": edges,
            "dialogue_turns": dialogue,
            "episode_threads": episode_threads,
            "conversations": conversations,
            "duplicate_pairs": duplicate_pairs,
            "truncated": truncated,
            **(
                {"topic_map": build_topic_map(nodes_map, edges, topic_vectors)}
                if include_topics
                else {}
            ),
        }
