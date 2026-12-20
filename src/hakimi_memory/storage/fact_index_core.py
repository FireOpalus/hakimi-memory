"""Shared zero-disk-plaintext hybrid fact index core and fail-closed public outbound gate.

Reusable by `SelfStore` (`self.sqlite3`) and `WorldStore` (`world.sqlite3` `public_experiences`):
- In-memory SQLite FTS5 (`unicode61`) with CJK unigram/bigram tokenization (zero plaintext on disk).
- E1 float16 NumPy semantic vector cosine scoring with 192-dim hash vector fallback.
- 1-hop entity + explicit link graph corroboration/expansion strictly bounded to `eligible_ids`.
- Recency decay, heat boost, smooth score calibration, and greedy MMR diversity reranking.
- Deterministic Fail-Closed `scrub_public_projection` outbound gate and `contains_coordinate_hint`.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
import unicodedata
import weakref
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..auth import CREDENTIAL_RE, ROLE_TAG_RE, clean_text, contains_secret
from ..pipeline.embedder import doc_doc_cos_threshold
from ..vault import (
    DEFAULT_DECAY_SECONDS,
    DEFAULT_LEGACY_LEX_WEIGHT,
    DEFAULT_LEGACY_WEIGHT,
    DEFAULT_SEMANTIC_LEX_WEIGHT,
    DEFAULT_SEMANTIC_WEIGHT,
    calibrate_score,
    cosine_similarity_blobs,
    hash_vector_192,
    is_semantic_blob,
    semantic_blob_to_numpy,
    tokenize_cjk_terms,
    weighted_lexical_overlap_norm,
)
from .sqlite_util import build_fts5_match_query, cjk_fts_text

CHANNEL_LIMIT = 120
GRAPH_HOP_ENTITY_FACTOR = 0.84
GRAPH_HOP_LINK_BASE = 0.76
GRAPH_HOP_CAP = 0.92
GRAPH_CORROB_ENTITY_BASE = 0.045
GRAPH_CORROB_LINK_BASE = 0.055
GRAPH_CORROB_CAP = 0.07
GRAPH_HUB_DEGREE_PIVOT = 8
MMR_SIM_THRESHOLD = 0.88
MMR_PENALTY_WEIGHT = 0.16

_COORD_AXIS_RE = re.compile(
    r"(?i)(?:\bx\s*[:=：]\s*-?\d+|\b[xyz]\s*[:=：]\s*-?\d+(?:\s*[,，\s]+\s*[xyz]\s*[:=：]\s*-?\d+)+)"
)
_COORD_TRIPLE_RE = re.compile(
    r"[\(\（\[]\s*-?\d{1,7}\s*[,，]\s*-?\d{1,4}\s*[,，]\s*-?\d{1,7}\s*[\)\）\]]"
)
_COORD_LABELED_RE = re.compile(
    r"(?i)(?:坐标|coords?|xyz|pos)\s*[:=：]?\s*-?\d{1,7}(?:\s*[,，\s/]+\s*-?\d{1,7}){1,2}"
)
_URL_RE = re.compile(r"(?i)\bhttps?://\S+")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
_HOST_PORT_RE = re.compile(r"(?i)\b(?:localhost|[a-z0-9-]+(?:\.[a-z0-9-]+)+):\d{2,5}\b")
_PEER_MARKERS: tuple[str, ...] = ("同服:", "同服：", "聊了「")


def contains_coordinate_hint(text: str) -> bool:
    """Detect 3D world/server coordinate hints for write-time clamping and outbound gating."""
    raw = str(text or "")
    if not raw:
        return False
    return bool(
        _COORD_AXIS_RE.search(raw) or _COORD_TRIPLE_RE.search(raw) or _COORD_LABELED_RE.search(raw)
    )


def scrub_public_projection(
    public_summary: str | None,
    *,
    forbidden_names: Sequence[str] = (),
    tainted_by_owner: bool = False,
    secrets: Sequence[str] = (),
    max_chars: int = 360,
) -> tuple[str | None, str | None]:
    """Deterministic Fail-Closed outbound gate before projecting any text to Zone 0.

    Returns `(clean_text, None)` on pass or `(None, reject_reason)` on fail.
    """
    if tainted_by_owner:
        return (None, "tainted_by_owner")
    if public_summary is None:
        return (None, "empty_summary")

    raw_stripped = "".join(
        c for c in str(public_summary) if c in "\n\t" or not unicodedata.category(c).startswith("C")
    ).strip()
    nfkc_cleaned = clean_text(raw_stripped)
    if not raw_stripped or not nfkc_cleaned:
        return (None, "empty_summary")

    secret_tuple = tuple(str(s) for s in secrets if s)
    for variant in (raw_stripped, nfkc_cleaned):
        if contains_secret(variant, secret_tuple) or CREDENTIAL_RE.search(variant):
            return (None, "secret_detected")
        if _URL_RE.search(variant):
            return (None, "url_detected")
        if _IPV4_RE.search(variant) or _HOST_PORT_RE.search(variant):
            return (None, "network_address_detected")
        if contains_coordinate_hint(variant):
            return (None, "coordinate_detected")
        for marker in _PEER_MARKERS:
            if marker in variant:
                return (None, "peer_marker_detected")

    raw_cf = raw_stripped.casefold()
    nfkc_cf = nfkc_cleaned.casefold()
    for raw_name in forbidden_names:
        name = clean_text(str(raw_name or ""))
        if len(name) >= 2:
            nf = name.casefold()
            if nf in raw_cf or nf in nfkc_cf:
                return (None, "forbidden_name_detected")

    safe = ROLE_TAG_RE.sub("[untrusted_role=", raw_stripped)
    safe = (
        safe.replace("[CQ:", "［CQ:")
        .replace("@everyone", "＠everyone")
        .replace("@all", "＠all")
        .replace("@全体成员", "＠全体成员")
    )
    safe = " ".join(safe.split()).strip()
    if not safe:
        return (None, "empty_summary")

    limit = max(1, int(max_chars))
    if len(safe) > limit:
        safe = safe[:limit].rstrip()
    return (safe, None) if safe else (None, "empty_summary")


def _entity_hub_specificity(degree: int) -> float:
    if degree <= GRAPH_HUB_DEGREE_PIVOT:
        return 1.0
    return max(0.55, 1.0 / (1.0 + 0.15 * math.log(float(degree) / GRAPH_HUB_DEGREE_PIVOT)))


def _fts_rrf(rank: int) -> float:
    return max(0.0, 1.0 - rank / CHANNEL_LIMIT) / (60.0 + 3.0 * rank)


@dataclass(frozen=True, slots=True)
class FactIndexDoc:
    """Normalized in-memory record indexed by `HybridFactIndex`."""

    doc_id: str
    topic: str
    text: str
    tags: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    entity_norms: frozenset[str] = frozenset()
    heat: int = 1
    updated_at: float = 0.0
    vector: bytes | None = None
    payload: dict[str, Any] = field(default_factory=dict)


class HybridFactIndex:
    """In-memory zero-disk-plaintext FTS5 + float16 NumPy + 1-hop graph + MMR search index."""

    def __init__(self, *, embedding_model: str = "gemini-embedding-2") -> None:
        self.embedding_model = embedding_model
        self.docs: dict[str, FactIndexDoc] = {}
        self.terms: dict[str, frozenset[str]] = {}
        self.sem_ids: list[str] = []
        self.sem_id_to_idx: dict[str, int] = {}
        self.sem_matrix: np.ndarray | None = None
        self.sem_dim: int = 0
        self.legacy_vecs: dict[str, bytes] = {}
        self.norm_to_ids: dict[str, frozenset[str]] = {}
        self.norm_to_label: dict[str, str] = {}
        self.links_by_node: dict[str, tuple[tuple[str, str, float], ...]] = {}
        self.fts = sqlite3.connect(":memory:", check_same_thread=False)
        self.fts.execute("PRAGMA temp_store=MEMORY")
        weakref.finalize(self, self.fts.close)
        self.fts.execute(
            "CREATE VIRTUAL TABLE fts_docs USING fts5("
            "doc_id UNINDEXED, tokens, tokenize='unicode61')"
        )
        self.fts_lock = threading.Lock()

    @classmethod
    def build(
        cls,
        docs: Sequence[FactIndexDoc],
        *,
        links_by_node: dict[str, tuple[tuple[str, str, float], ...]] | None = None,
        norm_to_label: dict[str, str] | None = None,
        embedding_model: str = "gemini-embedding-2",
    ) -> HybridFactIndex:
        idx = cls(embedding_model=embedding_model)
        idx.links_by_node = dict(links_by_node or {})
        idx.norm_to_label = dict(norm_to_label or {})

        sem_rows: list[tuple[str, np.ndarray]] = []
        fts_batch: list[tuple[str, str]] = []
        norm_map: dict[str, set[str]] = {}

        for doc in docs:
            did = doc.doc_id
            idx.docs[did] = doc
            search_text = " ".join(
                p
                for p in (
                    doc.topic,
                    doc.text,
                    " ".join(doc.tags),
                    " ".join(doc.entities),
                )
                if p
            )
            idx.terms[did] = frozenset(tokenize_cjk_terms(search_text))
            fts_batch.append((did, cjk_fts_text(search_text)))

            for enorm in doc.entity_norms:
                norm_map.setdefault(enorm, set()).add(did)

            raw_vec = doc.vector
            if raw_vec is not None:
                if is_semantic_blob(raw_vec):
                    arr = semantic_blob_to_numpy(raw_vec)
                    if arr is not None:
                        sem_rows.append((did, arr))
                else:
                    idx.legacy_vecs[did] = raw_vec

        idx.norm_to_ids = {k: frozenset(v) for k, v in norm_map.items()}

        if fts_batch:
            with idx.fts_lock:
                idx.fts.executemany("INSERT INTO fts_docs(doc_id, tokens) VALUES (?, ?)", fts_batch)
                idx.fts.commit()

        if sem_rows:
            dim = int(sem_rows[0][1].shape[0])
            compatible = [(did, arr) for did, arr in sem_rows if int(arr.shape[0]) == dim]
            if compatible:
                idx.sem_dim = dim
                idx.sem_ids = [did for did, _ in compatible]
                idx.sem_id_to_idx = {did: i for i, did in enumerate(idx.sem_ids)}
                idx.sem_matrix = np.vstack([arr for _, arr in compatible]).astype(
                    np.float32, copy=False
                )
        return idx

    def _mmr_rerank(
        self,
        pool: list[tuple[str, float, int]],
        *,
        limit: int,
        sim_threshold: float,
    ) -> list[tuple[str, float, int]]:
        if len(pool) <= 1 or limit <= 1:
            return pool[:limit]

        sem_positions: list[int] = []
        sem_row_ids: list[int] = []
        for pos, (did, _sc, _hop) in enumerate(pool):
            ridx = self.sem_id_to_idx.get(did)
            if ridx is not None:
                sem_positions.append(pos)
                sem_row_ids.append(ridx)

        sim_lookup: dict[tuple[int, int], float] = {}
        if self.sem_matrix is not None and len(sem_positions) >= 2:
            sub = self.sem_matrix[sem_row_ids]
            gram = sub @ sub.T
            m = len(sem_positions)
            for i in range(m):
                pi = sem_positions[i]
                for j in range(i + 1, m):
                    val = float(gram[i, j])
                    if val > sim_threshold:
                        pj = sem_positions[j]
                        clamped = min(1.0, val)
                        sim_lookup[(pi, pj)] = clamped
                        sim_lookup[(pj, pi)] = clamped

        legacy_positions = [
            pos
            for pos, (did, _sc, _hop) in enumerate(pool)
            if did not in self.sem_id_to_idx and did in self.legacy_vecs
        ]
        if len(legacy_positions) >= 2:
            for i in range(len(legacy_positions)):
                pi = legacy_positions[i]
                va = self.legacy_vecs[pool[pi][0]]
                for j in range(i + 1, len(legacy_positions)):
                    pj = legacy_positions[j]
                    sim = cosine_similarity_blobs(va, self.legacy_vecs[pool[pj][0]])
                    if sim is not None and sim > MMR_SIM_THRESHOLD:
                        clamped = min(1.0, float(sim))
                        sim_lookup[(pi, pj)] = clamped
                        sim_lookup[(pj, pi)] = clamped

        updated = [float(self.docs[did].updated_at) for did, _sc, _hop in pool]
        selected_pos: list[int] = [0]
        selected_out: list[tuple[str, float, int]] = [pool[0]]
        remaining = list(range(1, len(pool)))
        denom = max(1e-6, 1.0 - sim_threshold)

        while remaining and len(selected_out) < limit:
            best_idx = -1
            best_key: tuple[float, int, float] | None = None
            best_adj = 0.0

            for idx_in_rem, pos in enumerate(remaining):
                _did, base_sc, hop = pool[pos]
                max_pen = 0.0
                for spos in selected_pos:
                    sim = sim_lookup.get((pos, spos))
                    if sim is not None and sim > sim_threshold:
                        excess = min(1.0, (sim - sim_threshold) / denom)
                        pen = MMR_PENALTY_WEIGHT * (excess**1.5)
                        if pen > max_pen:
                            max_pen = pen
                adj_sc = max(0.0, base_sc - max_pen)
                sort_key = (adj_sc, -hop, updated[pos])
                if best_key is None or sort_key > best_key:
                    best_key = sort_key
                    best_idx = idx_in_rem
                    best_adj = adj_sc

            chosen_pos = remaining.pop(best_idx)
            selected_pos.append(chosen_pos)
            c_did, _c_sc, c_hop = pool[chosen_pos]
            selected_out.append((c_did, best_adj, c_hop))
        return selected_out

    def search(
        self,
        *,
        query: str = "",
        eligible_ids: set[str] | frozenset[str] | None = None,
        query_vector: bytes | None = None,
        limit: int = 6,
        expand_hops: int = 1,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Run hybrid FTS5 + vector + 1-hop entity/link graph + recency + MMR search."""
        bounded = max(1, min(int(limit), 50))
        ref_ts = float(time.time() if now is None else now)
        eligible = (
            set(self.docs.keys())
            if eligible_ids is None
            else (set(eligible_ids) & set(self.docs.keys()))
        )
        if not eligible:
            return []

        q_clean = clean_text(query)
        used_sem_query = is_semantic_blob(query_vector)

        # Empty query & no query vector: return most recent / hottest eligible items
        if not q_clean and not used_sem_query:
            ordered = sorted(
                (self.docs[did] for did in eligible),
                key=lambda d: (d.updated_at, d.heat, d.doc_id),
                reverse=True,
            )[:bounded]
            out: list[dict[str, Any]] = []
            for doc in ordered:
                age = max(0.0, ref_ts - float(doc.updated_at))
                rec_bonus = 0.06 * math.exp(-age / DEFAULT_DECAY_SECONDS)
                heat_bonus = min(max(0, int(doc.heat)), 10) * 0.005
                sc = calibrate_score(0.50 + rec_bonus + heat_bonus)
                out.append({**doc.payload, "score": round(sc, 4), "via_hop": 0})
            return out

        # Channel 1: SQLite FTS5 BM25
        fts_bm25_pos: dict[str, float] = {}
        fts_query = build_fts5_match_query(q_clean) if q_clean else ""
        if fts_query:
            with self.fts_lock:
                try:
                    rows = self.fts.execute(
                        "SELECT doc_id, bm25(fts_docs) AS rank "
                        "FROM fts_docs WHERE fts_docs MATCH ? "
                        "ORDER BY rank ASC LIMIT ?",
                        (fts_query, CHANNEL_LIMIT),
                    ).fetchall()
                    for r in rows:
                        did = str(r[0])
                        if did in eligible:
                            fts_bm25_pos[did] = max(0.0, -float(r[1]))
                except sqlite3.OperationalError:
                    pass

        # Channel 2: Semantic float16 matrix + legacy 192d hash fallback
        vec_scores: dict[str, float] = {}
        vec_used_sem: dict[str, bool] = {}
        if used_sem_query and self.sem_matrix is not None:
            q_arr = semantic_blob_to_numpy(query_vector)
            if q_arr is not None and int(q_arr.shape[0]) == self.sem_dim:
                dots = self.sem_matrix @ q_arr
                for row_i, did in enumerate(self.sem_ids):
                    if did in eligible:
                        sim = max(0.0, min(1.0, float(dots[row_i])))
                        if math.isfinite(sim) and sim > 0.0:
                            vec_scores[did] = sim
                            vec_used_sem[did] = True
        if q_clean and self.legacy_vecs:
            leg_qvec = hash_vector_192(q_clean)
            for did, raw_lvec in self.legacy_vecs.items():
                if did in eligible and did not in vec_scores:
                    sim = cosine_similarity_blobs(leg_qvec, raw_lvec)
                    if sim is not None and sim > 0.0:
                        vec_scores[did] = sim
                        vec_used_sem[did] = False

        # Direct lexical + topic/entity exact matches + RRF + recency + heat
        q_terms = tokenize_cjk_terms(q_clean) if q_clean else set()
        q_lower = q_clean.lower()
        fts_ranks = {did: i for i, did in enumerate(fts_bm25_pos)}
        top_bm25 = fts_bm25_pos[next(iter(fts_ranks))] if fts_ranks else 0.0
        vec_order = sorted(vec_scores, key=vec_scores.__getitem__, reverse=True)[:CHANNEL_LIMIT]
        vec_ranks = {did: i for i, did in enumerate(vec_order)}

        candidates: set[str] = set(fts_ranks) | set(vec_ranks)
        if q_lower:
            for did in eligible:
                doc = self.docs[did]
                topic_l = doc.topic.lower()
                if (
                    topic_l
                    and (
                        (len(topic_l) >= 2 and topic_l in q_lower)
                        or (len(q_lower) >= 2 and q_lower in topic_l)
                    )
                ) or any(
                    (len(e.lower()) >= 2 and e.lower() in q_lower)
                    or (len(q_lower) >= 2 and q_lower in e.lower())
                    for e in doc.entities
                ):
                    candidates.add(did)

        direct_raw: dict[str, float] = {}
        for did in candidates:
            doc = self.docs[did]
            doc_terms = self.terms.get(did, frozenset())
            weighted_lex = (
                weighted_lexical_overlap_norm(q_terms, doc_terms, doc_term_count=len(doc_terms))
                if q_terms
                else 0.0
            )
            topic_l = doc.topic.lower()
            topic_hit = bool(
                q_lower
                and topic_l
                and (
                    (len(topic_l) >= 2 and topic_l in q_lower)
                    or (len(q_lower) >= 2 and q_lower in topic_l)
                )
            )
            entity_hit = any(
                q_lower
                and (
                    (len(e.lower()) >= 2 and e.lower() in q_lower)
                    or (len(q_lower) >= 2 and q_lower in e.lower())
                )
                for e in doc.entities
            )
            lex_norm = weighted_lex
            if did in fts_ranks:
                r_idx = fts_ranks[did]
                rank_decay = 1.0 / (1.0 + 0.12 * r_idx)
                bm25_rel = (
                    max(0.0, min(1.0, fts_bm25_pos.get(did, 0.0) / top_bm25))
                    if top_bm25 > 1e-6
                    else 1.0 / (1.0 + 0.15 * r_idx)
                )
                fts_sig = 0.65 * bm25_rel + 0.35 * rank_decay
                if weighted_lex > 0.0:
                    lex_norm = min(1.0, 0.70 * weighted_lex + 0.30 * fts_sig)
                else:
                    lex_norm = min(0.35, 0.35 * fts_sig)
            if topic_hit:
                lex_norm = max(lex_norm, min(0.90, 0.55 + 0.35 * weighted_lex))
            if entity_hit:
                lex_norm = max(lex_norm, min(0.92, 0.60 + 0.32 * weighted_lex))

            v_sim = vec_scores.get(did, 0.0)
            u_sem = vec_used_sem.get(did, False)
            is_hit = (
                v_sim >= 0.35 or lex_norm >= 0.08 or topic_hit or entity_hit or did in fts_ranks
            )
            if not is_hit:
                continue

            if u_sem:
                base_val = max(
                    v_sim,
                    DEFAULT_SEMANTIC_WEIGHT * v_sim + DEFAULT_SEMANTIC_LEX_WEIGHT * lex_norm,
                )
            else:
                base_val = max(
                    v_sim,
                    DEFAULT_LEGACY_WEIGHT * v_sim + DEFAULT_LEGACY_LEX_WEIGHT * lex_norm,
                )
            if base_val <= 0.0:
                continue

            fts_rrf = _fts_rrf(fts_ranks[did]) if did in fts_ranks else 0.0
            vec_rrf = 1.0 / (60.0 + vec_ranks[did]) if did in vec_ranks else 0.0
            rrf_boost = min(0.09, (fts_rrf + vec_rrf) * 2.7)
            age_sec = max(0.0, ref_ts - float(doc.updated_at))
            recency_bonus = 0.06 * math.exp(-age_sec / DEFAULT_DECAY_SECONDS)
            heat_bonus = min(max(0, int(doc.heat)), 10) * 0.005
            raw_score = base_val + recency_bonus + heat_bonus + rrf_boost
            if raw_score > 0.0:
                direct_raw[did] = raw_score

        # Channel 3: 1-hop entity & link graph expansion (strictly bounded to `eligible`)
        expanded_raw: dict[str, tuple[float, int]] = {
            did: (sc, 0) for did, sc in direct_raw.items()
        }
        if expand_hops >= 1 and direct_raw:
            seed_ids = sorted(
                (did for did in direct_raw if direct_raw[did] >= 0.25),
                key=lambda k: direct_raw[k],
                reverse=True,
            )[: min(max(3, bounded), 8)]
            if not seed_ids:
                seed_ids = sorted(direct_raw, key=lambda k: direct_raw[k], reverse=True)[:1]

            corrob_edges: dict[str, list[float]] = {}
            hop_floor: dict[str, float] = {}
            pure_hop: dict[str, float] = {}

            for sid in seed_ids:
                seed_cal = calibrate_score(direct_raw[sid])
                for enorm in self.docs[sid].entity_norms:
                    ent_ids = self.norm_to_ids.get(enorm, ())
                    deg = sum(1 for nid in ent_ids if nid in eligible)
                    spec = _entity_hub_specificity(deg)
                    eff_w = GRAPH_HOP_ENTITY_FACTOR * spec
                    for nid in ent_ids:
                        if nid == sid or nid not in eligible:
                            continue
                        hop_score = min(GRAPH_HOP_CAP, seed_cal * eff_w)
                        if nid in direct_raw:
                            corrob_edges.setdefault(nid, []).append(
                                GRAPH_CORROB_ENTITY_BASE * seed_cal * spec
                            )
                            if hop_score > hop_floor.get(nid, 0.0):
                                hop_floor[nid] = hop_score
                        elif hop_score > pure_hop.get(nid, 0.0):
                            pure_hop[nid] = hop_score

                for nid, rel, weight in self.links_by_node.get(sid, ()):
                    if nid == sid or nid not in eligible or rel == "supersedes":
                        continue
                    w_val = float(weight)
                    w_factor = min(0.95, max(0.45, GRAPH_HOP_LINK_BASE * w_val))
                    hop_score = min(GRAPH_HOP_CAP, seed_cal * w_factor)
                    if nid in direct_raw:
                        w_norm = min(1.35, max(0.5, w_val))
                        corrob_edges.setdefault(nid, []).append(
                            GRAPH_CORROB_LINK_BASE * seed_cal * w_norm
                        )
                        if hop_score > hop_floor.get(nid, 0.0):
                            hop_floor[nid] = hop_score
                    elif hop_score > pure_hop.get(nid, 0.0):
                        pure_hop[nid] = hop_score

            for nid, edges in corrob_edges.items():
                edges_sorted = sorted(edges, reverse=True)
                corrob_total = min(
                    GRAPH_CORROB_CAP,
                    edges_sorted[0] + 0.35 * sum(edges_sorted[1:]),
                )
                boosted = max(direct_raw[nid] + corrob_total, hop_floor.get(nid, 0.0))
                expanded_raw[nid] = (boosted, 0)

            for nid, hsc in pure_hop.items():
                expanded_raw[nid] = (hsc, 1)

        # Calibrate + greedy MMR diversity rerank
        cal_pool: list[tuple[str, float, int]] = [
            (did, calibrate_score(raw_sc), via_hop)
            for did, (raw_sc, via_hop) in expanded_raw.items()
        ]
        cal_pool.sort(
            key=lambda item: (item[1], -item[2], self.docs[item[0]].updated_at),
            reverse=True,
        )
        mmr_pool_size = max(20, bounded * 4)
        sim_threshold = doc_doc_cos_threshold(MMR_SIM_THRESHOLD, self.embedding_model)
        ranked = self._mmr_rerank(
            cal_pool[:mmr_pool_size],
            limit=bounded,
            sim_threshold=sim_threshold,
        )
        return [
            {
                **self.docs[did].payload,
                "score": round(max(0.0, min(1.0, sc)), 4),
                "via_hop": via_hop,
            }
            for did, sc, via_hop in ranked
        ]
