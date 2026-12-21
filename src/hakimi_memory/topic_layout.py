"""Private, ephemeral topic assignments for the inspector. Never write graph links."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .vault import semantic_blob_to_numpy

SECOND_RATIO = 0.55
_BLOCK_SIZE = 512
_VECTOR_KINDS = frozenset({"fact", "event", "notebook", "note"})
_TOPIC_R_MIN = 0.48
_TOPIC_R_MAX = 0.96
_TOPIC_MIN_DIST = 0.38
_TOPIC_RELAX_STEPS = 48
_NODE_TOPIC_BLEND = 0.64
_NODE_SVD_BLEND = 0.36
_MICRO_CLUSTER_CAP = 24
_MICRO_K_SCALE = 1.8
_ADAPTIVE_K_MAX = 20
_ADAPTIVE_SEEDS = 12
_DISTINCT_COS_TOL = 1.0 - 1e-9
_TIE_TOL = 1e-12


def unit(rows):
    return rows / np.maximum(1e-9, np.linalg.norm(rows, axis=1, keepdims=True))


def fit(x, k, seed):
    """Seeded spherical k-means. Citation edges never enter fitting or assignment."""
    norms = np.linalg.norm(x, axis=1)
    valid_mask = norms > 1e-9
    valid_idx = np.flatnonzero(valid_mask)
    if len(valid_idx) < k:
        raise ValueError("too_few_distinct_vectors")
    rng = np.random.default_rng(seed)
    first = int(rng.integers(len(x))) if len(valid_idx) == len(x) else int(rng.choice(valid_idx))
    seeds = [first]
    for _ in range(k - 1):
        distances = np.maximum(0.0, 1.0 - (x @ x[seeds].T).max(1))
        distances[~valid_mask] = 0.0
        distances[seeds] = 0.0
        total = float(distances.sum())
        if total <= 1e-9:
            raise ValueError("too_few_distinct_vectors")
        seeds.append(int(rng.choice(len(x), p=distances / total)))
    centers = x[seeds].copy()
    previous = None
    for _ in range(40):
        labels = (x @ centers.T).argmax(1)
        if previous is not None and np.array_equal(labels, previous):
            break
        previous = labels
        centers = unit(np.stack([x[labels == i].sum(0) for i in range(k)]))
    return (x @ centers.T).max(1).sum(), labels, centers


def _best_seeded_fit(x: np.ndarray, k: int) -> tuple[float, np.ndarray, np.ndarray]:
    """Select the highest-objective seeded spherical k-means fit with _TIE_TOL tie-breaking."""
    best_score = -math.inf
    best_labels: np.ndarray | None = None
    best_centers: np.ndarray | None = None
    for s in range(_ADAPTIVE_SEEDS):
        score, labels, centers = fit(x, k, s)
        score_f = float(score)
        if best_labels is None or score_f > best_score + _TIE_TOL:
            best_score = score_f
            best_labels = labels
            best_centers = centers
    assert best_labels is not None and best_centers is not None
    return best_score, best_labels, best_centers


def rank_turns(scores: np.ndarray, pairs: Iterable[tuple[int, int]], ratio: float):
    """One-hop context from verified adjacent turns only. Never propagate a smoothed score."""
    local = scores.copy()
    for a, b in pairs:
        local[a] += 0.3 * scores[b]
        local[b] += 0.3 * scores[a]
    primary, second = (-local).argsort(1)[:, :2].T
    best = local.max(1)
    allow = (best > 0) & (local[np.arange(len(local)), second] >= ratio * best)
    return primary, second, allow


def _distinct_directions(x: np.ndarray, limit: int) -> np.ndarray:
    """Return up to `limit` distinct non-zero unit directions present in `x`."""
    norms = np.linalg.norm(x, axis=1)
    valid_idx = np.flatnonzero(norms > 1e-9)
    if len(valid_idx) == 0:
        return np.empty((0, x.shape[1]), dtype=np.float64)
    reps = [x[valid_idx[0]] / norms[valid_idx[0]]]
    remaining = valid_idx[1:]
    while len(reps) < limit and len(remaining) > 0:
        sims = (x[remaining] @ reps[-1]) / norms[remaining]
        remaining = remaining[sims < _DISTINCT_COS_TOL]
        if len(remaining) > 0:
            idx = remaining[0]
            reps.append(x[idx] / norms[idx])
            remaining = remaining[1:]
    return np.stack(reps)


def _compact_labels(raw_labels: np.ndarray) -> np.ndarray:
    """Relabel cluster IDs canonically in order of first occurrence in `raw_labels`."""
    remap: dict[int, int] = {}
    out = np.empty(len(raw_labels), dtype=int)
    for idx, cid in enumerate(raw_labels.tolist()):
        key = int(cid)
        mapped = remap.get(key)
        if mapped is None:
            mapped = len(remap)
            remap[key] = mapped
        out[idx] = mapped
    return out


def _extract_micro_clusters(x: np.ndarray, reps: np.ndarray, k_target: int) -> np.ndarray | None:
    """Stage A: over-segment `x` into fine-grained spherical micro-clusters."""
    if len(reps) <= k_target:
        return _compact_labels((x @ reps.T).argmax(1))

    k_try = k_target
    while k_try >= 2:
        try:
            _, cand_labels, _ = _best_seeded_fit(x, k_try)
        except ValueError as err:
            if str(err) != "too_few_distinct_vectors":
                raise
            k_try -= 1
            continue
        compacted = _compact_labels(cand_labels)
        if int(compacted.max()) + 1 >= 2:
            return compacted
        k_try -= 1
    return None


def _upgma_partitions(
    micro_sums: np.ndarray, micro_counts: np.ndarray, max_k: int
) -> dict[int, np.ndarray]:
    """Stage B: size-unbiased spherical average-linkage (UPGMA) agglomeration down to k=2."""
    m = len(micro_counts)
    total_nodes = 2 * m - 1
    dots = np.zeros((total_nodes, total_nodes), dtype=np.float64)
    dots[:m, :m] = micro_sums @ micro_sums.T
    counts = np.zeros(total_nodes, dtype=np.float64)
    counts[:m] = micro_counts

    active = list(range(m))
    members: dict[int, list[int]] = {u: [u] for u in range(m)}
    partitions: dict[int, np.ndarray] = {}

    def record(cur_active: list[int]) -> None:
        k_cur = len(cur_active)
        if k_cur > max_k:
            return
        macro_of_micro = np.empty(m, dtype=int)
        ordered = sorted(cur_active, key=lambda cid: min(members[cid]))
        for new_id, cid in enumerate(ordered):
            for u in members[cid]:
                macro_of_micro[u] = new_id
        partitions[k_cur] = macro_of_micro

    record(active)
    next_id = m
    while len(active) > 2:
        best_sim = -math.inf
        best_a = -1
        best_b = -1
        for idx_a in range(len(active)):
            a = active[idx_a]
            ca = counts[a]
            for idx_b in range(idx_a + 1, len(active)):
                b = active[idx_b]
                # Exact unweighted average pairwise cosine similarity: dot(sum_A, sum_B) / (|A|*|B|)
                sim = float(dots[a, b]) / (ca * counts[b])
                if sim > best_sim + _TIE_TOL:
                    best_sim = sim
                    best_a = a
                    best_b = b
        active.remove(best_a)
        active.remove(best_b)
        members[next_id] = members[best_a] + members[best_b]
        counts[next_id] = counts[best_a] + counts[best_b]
        for other in active:
            merged_dot = dots[best_a, other] + dots[best_b, other]
            dots[next_id, other] = merged_dot
            dots[other, next_id] = merged_dot
        active.append(next_id)
        next_id += 1
        record(active)
    return partitions


def _spherical_silhouette(
    dot_matrix: np.ndarray,
    sq_norms: np.ndarray,
    micro_labels: np.ndarray,
    micro_counts: np.ndarray,
    macro_of_micro: np.ndarray,
    k: int,
) -> float:
    """Exact positive-hemisphere cosine silhouette score without O(n^2) allocation."""
    n = len(micro_labels)
    m = len(micro_counts)
    proj = np.zeros((m, k), dtype=np.float64)
    proj[np.arange(m), macro_of_micro] = 1.0

    dot_sums = dot_matrix @ proj
    cluster_counts = micro_counts @ proj
    labels = macro_of_micro[micro_labels]
    row_idx = np.arange(n)

    mean_sim = dot_sums / np.maximum(1.0, cluster_counts[None, :])
    own_counts = cluster_counts[labels]
    own_dots = dot_sums[row_idx, labels]
    own_sim = np.where(
        own_counts > 1.0,
        (own_dots - sq_norms) / np.maximum(1.0, own_counts - 1.0),
        1.0,
    )

    # Clamp negative similarities to 0 so antipodal centering shifts from a giant
    # cluster cannot artificially inflate b(i) when small orthogonal clusters merge.
    a = np.where(own_counts > 1.0, np.maximum(0.0, 1.0 - np.maximum(0.0, own_sim)), 0.0)
    other_dist = 1.0 - np.maximum(0.0, mean_sim)
    other_dist[row_idx, labels] = np.inf
    b = np.maximum(0.0, other_dist.min(axis=1))
    denom = np.maximum(a, b)
    scores = np.where(
        (own_counts > 1.0) & (denom > _TIE_TOL),
        (b - a) / np.maximum(_TIE_TOL, denom),
        0.0,
    )
    return float(scores.mean())


def _train(x: np.ndarray):
    """Adaptive 3-stage spherical clustering: micro-KMeans -> UPGMA -> Silhouette cut."""
    n = len(x)
    if n <= 1:
        return np.zeros(n, dtype=int), None

    k_target = min(n, _MICRO_CLUSTER_CAP, max(4, round(math.sqrt(n * _MICRO_K_SCALE))))
    reps = _distinct_directions(x, limit=k_target + 1)
    distinct_bounded = len(reps)
    if distinct_bounded <= 1:
        return np.zeros(n, dtype=int), None

    if distinct_bounded == 2:
        labels = _compact_labels((x @ reps.T).argmax(1))
        if int(labels.max()) + 1 == 2:
            centers = unit(np.stack([x[labels == i].sum(0) for i in range(2)]))
            return labels, centers
        return np.zeros(n, dtype=int), None

    if n < 6:
        try:
            _, raw_labels, _ = _best_seeded_fit(x, 2)
        except ValueError as err:
            if str(err) != "too_few_distinct_vectors":
                raise
            return np.zeros(n, dtype=int), None
        labels = _compact_labels(raw_labels)
        if int(labels.max()) + 1 == 2:
            centers = unit(np.stack([x[labels == i].sum(0) for i in range(2)]))
            return labels, centers
        return np.zeros(n, dtype=int), None

    micro_labels = _extract_micro_clusters(x, reps, k_target)
    if micro_labels is None:
        return np.zeros(n, dtype=int), None

    m = int(micro_labels.max()) + 1
    micro_sums = np.stack([x[micro_labels == u].sum(axis=0) for u in range(m)])
    micro_counts = np.array([int(np.sum(micro_labels == u)) for u in range(m)], dtype=np.float64)

    partitions = _upgma_partitions(micro_sums, micro_counts, max_k=min(_ADAPTIVE_K_MAX, m))
    dot_matrix = x @ micro_sums.T
    sq_norms = np.einsum("ij,ij->i", x, x)

    best_k = 2
    best_score = -math.inf
    for k_cand in sorted(partitions):
        score = _spherical_silhouette(
            dot_matrix,
            sq_norms,
            micro_labels,
            micro_counts,
            partitions[k_cand],
            k_cand,
        )
        if score > best_score + _TIE_TOL:
            best_score = score
            best_k = k_cand

    labels = _compact_labels(partitions[best_k][micro_labels])
    centers = unit(np.stack([x[labels == i].sum(0) for i in range(best_k)]))
    return labels, centers


def _votes(sources, membership, *, limit=None):
    weights = Counter()
    for key in sources:
        for rank, group in enumerate(membership.get(key, ())):
            weights[group] += 2 if rank == 0 else 1
    return sorted(weights, key=lambda g: (-weights[g], g))[:limit]


def _event_scores(events, rows, centers, fact_mean):
    """Center across the whole window while bounding temporary dense matrices."""

    def blocks():
        for start in range(0, len(events), _BLOCK_SIZE):
            yield start, rows(events[start : start + _BLOCK_SIZE])

    # Identical rows (including a singleton) have no variation of their own.
    # In this case the fact mean still gives a usable projection.
    mean = np.zeros_like(fact_mean)
    for _, block in blocks():
        mean += block.sum(axis=0)
    mean /= len(events)
    scores = np.empty((len(events), len(centers)))
    varies = False
    for start, block in blocks():
        block -= mean
        varies = varies or bool(np.any(np.abs(block) > 1e-9))
        scores[start : start + len(block)] = unit(block) @ centers.T
    if not varies:
        scores[:] = unit(rows(events[:1]) - fact_mean) @ centers.T
    return scores


def _named_references(nodes, membership):
    """Use whole project tokens, never substring guesses or matches against group chats."""
    names = defaultdict(set)
    for key, node in nodes.items():
        if node["kind"] != "fact" or not node["is_active"] or key not in membership:
            continue
        for term in node["entities"]:
            term = str(term).strip().casefold()
            if re.fullmatch(r"[a-z][a-z0-9._-]{3,35}", term):
                names[term].add(key)
    # A repeated, topic-specific name is useful. A hub shared across much of
    # the map should not drag unrelated notes into its largest topic.
    specific = {}
    for name, keys in names.items():
        counts = Counter(membership[key][0] for key in keys)
        if len(keys) >= 2 and max(counts.values()) >= 0.7 * len(keys):
            specific[name] = keys
    return specific


def _project_links(nodes, edges, membership):
    """Attach non-vector nodes to their own references. Nothing here changes the fitted model."""
    sources = defaultdict(list)
    for edge in edges:
        a, b = edge["source"], edge["target"]
        if edge["kind"] == "has_entity":
            sources[b].append(a)
        elif edge["kind"] == "tag_affinity":
            sources[a].append(b)
        elif edge["kind"] == "evidence":
            if nodes[a]["kind"] == "episode":
                sources[a].append(b)
            else:
                sources[b].append(a)
    conversations = defaultdict(list)
    for key, node in nodes.items():
        if node["zone"] != 2:
            continue
        if node["kind"] in {"entity", "event"} and key not in membership:
            groups = _votes(
                sources.get(key, ()), membership, limit=2 if node["kind"] == "event" else None
            )
            if groups:
                membership[key] = groups
        if node["kind"] == "event" and (cid := node["meta"].get("conversation_key")):
            # Saved variants are independent evidence, not additional turns.
            if "reply_to" not in node["meta"]:
                conversations[f"conversation:{cid}"].append(key)
    names = _named_references(nodes, membership)
    for key, node in nodes.items():
        if node["zone"] != 2 or node["kind"] not in {"conversation", "episode", "notebook", "note"}:
            continue
        groups = _votes(conversations.get(key, sources.get(key, ())), membership, limit=2)
        if not groups and node["kind"] in {"notebook", "note"}:
            text = (node["label"] + " " + node["text"]).casefold()
            words = set(re.findall(r"(?<![a-z0-9_])[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*", text))
            matches = {fid for w in words for fid in names.get(w, ())}
            groups = _votes(matches, membership, limit=1)
        if groups:
            membership[key] = groups


def _round_coord(value: float) -> float:
    clamped = max(-1.0, min(1.0, float(value)))
    if not math.isfinite(clamped):
        return 0.0
    return round(clamped, 4) + 0.0


def _canonicalize_direction(vec: np.ndarray) -> np.ndarray:
    if vec.size == 0:
        return vec
    idx = int(np.argmax(np.abs(vec)))
    return -vec if vec[idx] < 0 else vec


def _svd_flip(u: np.ndarray, vt: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    for j in range(vt.shape[0]):
        idx = int(np.argmax(np.abs(vt[j])))
        if vt[j, idx] < 0:
            vt[j] *= -1.0
            if j < u.shape[1]:
                u[:, j] *= -1.0
    return u, vt


def _compute_topic_affinity(centers: np.ndarray | None) -> list[list[float]]:
    if centers is None or len(centers) <= 1:
        return [[1.0]]
    u = unit(np.asarray(centers, dtype=np.float64))
    sim = u @ u.T
    sim = 0.5 * (sim + sim.T)
    np.fill_diagonal(sim, 1.0)
    return [[round(max(0.0, min(1.0, float(v))), 4) + 0.0 for v in row] for row in sim]


def _compute_topic_z_from_svd(
    u: np.ndarray,
    s: np.ndarray,
    vt: np.ndarray,
    k: int,
) -> tuple[list[float], np.ndarray | None]:
    """Deterministic 3rd SVD axis & symmetrically scaled topic_z in [-0.92, 0.92]."""
    if k >= 3 and len(s) >= 3 and float(s[2]) > 1e-9:
        z_axis = vt[2].copy()
        raw_z = u[:, 2] * s[2]
        raw_z = raw_z - raw_z.mean()
        max_abs = float(np.max(np.abs(raw_z)))
        if max_abs > 1e-9:
            scaled_z = (raw_z / max_abs) * 0.92
        else:
            scaled_z = np.zeros(k, dtype=np.float64)
        return [_round_coord(float(v)) for v in scaled_z], z_axis
    return [0.0] * k, None


def _compute_topic_z(
    centers: np.ndarray | None,
    group_count: int,
) -> tuple[list[float], np.ndarray | None]:
    """Compute topic_z and centroid z_axis from centers (fallback for legacy FittedTopicModel)."""
    k = max(0, int(group_count))
    if centers is None or len(centers) < 3:
        return [0.0] * k, None
    c = np.asarray(centers, dtype=np.float64)
    c_centered = c - c.mean(axis=0, keepdims=True)
    u, s, vt = np.linalg.svd(c_centered, full_matrices=False)
    u, vt = _svd_flip(u, vt)
    return _compute_topic_z_from_svd(u, s, vt, len(c))


def _compute_topic_geometry(
    centers: np.ndarray | None,
) -> tuple[np.ndarray, list[np.ndarray], list[float], np.ndarray | None]:
    """Deterministic 2D SVD/PCA + 3rd semantic Z-axis of centered topic centroids."""
    if centers is None or len(centers) <= 1:
        return np.array([[0.0, 0.0]], dtype=np.float64), [], [0.0], None

    c = np.asarray(centers, dtype=np.float64)
    k = len(c)
    c_centered = c - c.mean(axis=0, keepdims=True)
    u, s, vt = np.linalg.svd(c_centered, full_matrices=False)
    u, vt = _svd_flip(u, vt)

    basis: list[np.ndarray] = []
    for j in range(min(2, len(s))):
        if s[j] > 1e-9:
            basis.append(vt[j].copy())

    topic_z, z_axis = _compute_topic_z_from_svd(u, s, vt, k)

    if k == 2:
        if len(s) >= 1 and s[0] > 1e-9 and abs(float(u[0, 0] - u[1, 0])) > 1e-9:
            signs = np.where(u[:, 0] >= 0.0, 1.0, -1.0)
            if signs[0] == signs[1]:
                signs = np.array([1.0, -1.0], dtype=np.float64)
            pts = np.column_stack([0.72 * signs, np.zeros(2, dtype=np.float64)])
        else:
            pts = np.array([[0.72, 0.0], [-0.72, 0.0]], dtype=np.float64)
        return pts, basis, topic_z, z_axis

    pts = np.zeros((k, 2), dtype=np.float64)
    if len(s) >= 1 and s[0] > 1e-9:
        pts[:, 0] = u[:, 0] * s[0]
    if len(s) >= 2 and s[1] > 1e-9:
        pts[:, 1] = u[:, 1] * s[1]
    pts -= pts.mean(axis=0, keepdims=True)

    radii = np.linalg.norm(pts, axis=1)
    r_min = float(radii.min())
    r_max = float(radii.max())
    for i in range(k):
        r = float(radii[i])
        if r < 1e-6:
            ang = (2.0 * math.pi * i) / k
        else:
            ang = math.atan2(float(pts[i, 1]), float(pts[i, 0]))
        if r_max - r_min > 1e-6:
            target_r = 0.56 + 0.34 * (r - r_min) / (r_max - r_min)
        else:
            target_r = 0.76
        pts[i, 0] = target_r * math.cos(ang)
        pts[i, 1] = target_r * math.sin(ang)

    anchor = pts.copy()
    for step in range(_TOPIC_RELAX_STEPS):
        disp = np.zeros_like(pts)
        for i in range(k):
            for j in range(i + 1, k):
                dx = float(pts[i, 0] - pts[j, 0])
                dy = float(pts[i, 1] - pts[j, 1])
                dist = math.hypot(dx, dy)
                if dist >= _TOPIC_MIN_DIST:
                    continue
                mx = 0.5 * float(pts[i, 0] + pts[j, 0])
                my = 0.5 * float(pts[i, 1] + pts[j, 1])
                mr = math.hypot(mx, my)
                if dist < 1e-9:
                    if mr > 1e-6:
                        ux, uy = -my / mr, mx / mr
                    else:
                        ang = (2.0 * math.pi * (i + 0.5)) / k
                        ux, uy = math.cos(ang), math.sin(ang)
                else:
                    ux, uy = dx / dist, dy / dist
                    if mr > 1e-6:
                        tx, ty = -my / mr, mx / mr
                        radial_align = abs((ux * mx + uy * my) / mr)
                        if radial_align > 0.75:
                            tang_proj = ux * tx + uy * ty
                            if abs(tang_proj) < 1e-4:
                                tang_sign = 1.0 if ((i + j) % 2 == 0) else -1.0
                            else:
                                tang_sign = 1.0 if tang_proj >= 0.0 else -1.0
                            ux += 0.65 * tang_sign * tx
                            uy += 0.65 * tang_sign * ty
                            un = math.hypot(ux, uy)
                            if un > 1e-9:
                                ux /= un
                                uy /= un
                push = 0.55 * (_TOPIC_MIN_DIST - dist)
                disp[i, 0] += ux * push
                disp[i, 1] += uy * push
                disp[j, 0] -= ux * push
                disp[j, 1] -= uy * push
        tether = 0.02 if step < 24 else 0.0
        pts = pts + disp + tether * (anchor - pts)
        for i in range(k):
            r = math.hypot(float(pts[i, 0]), float(pts[i, 1]))
            if r < 1e-9:
                ang = (2.0 * math.pi * i) / k
                pts[i, 0] = _TOPIC_R_MIN * math.cos(ang)
                pts[i, 1] = _TOPIC_R_MIN * math.sin(ang)
            elif r < _TOPIC_R_MIN:
                pts[i] *= _TOPIC_R_MIN / r
            elif r > _TOPIC_R_MAX:
                pts[i] *= _TOPIC_R_MAX / r
    return pts, basis, topic_z, z_axis


def _compute_topic_coords(
    centers: np.ndarray | None,
) -> tuple[np.ndarray, list[np.ndarray]]:
    """Deterministic 2D SVD/PCA of centered topic centroids on an annular band with repulsion."""
    pts, basis, _, _ = _compute_topic_geometry(centers)
    return pts, basis


def _event_mean_info(events: list[str], rows, fact_mean: np.ndarray) -> tuple[np.ndarray, bool]:
    if not events:
        return fact_mean, False
    ev_mean = np.zeros_like(fact_mean)
    for start in range(0, len(events), _BLOCK_SIZE):
        ev_mean += rows(events[start : start + _BLOCK_SIZE]).sum(axis=0, keepdims=True)
    ev_mean /= len(events)
    varies = False
    for start in range(0, len(events), _BLOCK_SIZE):
        block = rows(events[start : start + _BLOCK_SIZE]) - ev_mean
        if bool(np.any(np.abs(block) > 1e-9)):
            varies = True
            break
    return ev_mean, varies


def _centered_node_block(
    ids: list[str],
    event_set: set[str],
    rows,
    fact_mean: np.ndarray,
    event_mean: np.ndarray,
    event_varies: bool,
    c_mean: np.ndarray,
) -> np.ndarray:
    raw = rows(ids)
    if event_varies and event_set:
        ev_mask = np.array([key in event_set for key in ids], dtype=bool)
        if bool(np.any(ev_mask)):
            means = np.where(ev_mask[:, None], event_mean, fact_mean)
        else:
            means = fact_mean
    else:
        means = fact_mean
    shifted = raw - means
    norms = np.linalg.norm(shifted, axis=1, keepdims=True)
    centered = np.where(norms > 1e-9, shifted / np.maximum(1e-9, norms), 0.0)
    return centered - c_mean


def _complete_basis_2d(
    all_ids: list[str],
    event_set: set[str],
    rows,
    fact_mean: np.ndarray,
    event_mean: np.ndarray,
    event_varies: bool,
    c_mean: np.ndarray,
    initial_basis: list[np.ndarray],
) -> np.ndarray:
    dim = fact_mean.shape[1]
    basis = [b.copy() for b in initial_basis[:2]]
    if len(basis) >= 2:
        return np.stack(basis[:2])

    def iter_residual_blocks():
        for start in range(0, len(all_ids), _BLOCK_SIZE):
            block = _centered_node_block(
                all_ids[start : start + _BLOCK_SIZE],
                event_set,
                rows,
                fact_mean,
                event_mean,
                event_varies,
                c_mean,
            )
            for b in basis:
                block = block - np.outer(block @ b, b)
            yield block

    if len(all_ids) <= _BLOCK_SIZE:
        mat = next(iter_residual_blocks(), np.zeros((0, dim), dtype=np.float64))
        if mat.shape[0] > 0:
            _, s, vt = np.linalg.svd(mat, full_matrices=False)
            for j in range(len(s)):
                if len(basis) >= 2 or s[j] <= 1e-9:
                    break
                vec = vt[j].copy()
                for b in basis:
                    vec -= float(vec @ b) * b
                nrm = float(np.linalg.norm(vec))
                if nrm > 1e-9:
                    basis.append(_canonicalize_direction(vec / nrm))
    else:
        while len(basis) < 2:
            seed_vec: np.ndarray | None = None
            best_norm = 0.0
            for block in iter_residual_blocks():
                rn = np.linalg.norm(block, axis=1)
                idx = int(np.argmax(rn))
                if float(rn[idx]) > best_norm:
                    best_norm = float(rn[idx])
                    seed_vec = block[idx].copy()
            if seed_vec is None or best_norm <= 1e-9:
                break
            v = seed_vec / best_norm
            for _ in range(16):
                acc = np.zeros(dim, dtype=np.float64)
                for block in iter_residual_blocks():
                    acc += block.T @ (block @ v)
                for b in basis:
                    acc -= float(acc @ b) * b
                nrm = float(np.linalg.norm(acc))
                if nrm <= 1e-9:
                    v = np.zeros(dim, dtype=np.float64)
                    break
                v = acc / nrm
            if float(np.linalg.norm(v)) <= 1e-9:
                break
            basis.append(_canonicalize_direction(v))

    while len(basis) < 2:
        basis.append(np.zeros(dim, dtype=np.float64))
    return np.stack(basis[:2])


def _complete_z_axis(
    all_ids: list[str],
    event_set: set[str],
    rows,
    fact_mean: np.ndarray,
    event_mean: np.ndarray,
    event_varies: bool,
    c_mean: np.ndarray,
    basis_2d: np.ndarray,
    initial_z_axis: np.ndarray | None,
) -> np.ndarray:
    """Return a deterministic unit 3rd axis orthogonal to basis_2d (zeros if degenerate)."""
    dim = fact_mean.shape[1]
    if initial_z_axis is not None:
        z_arr = np.asarray(initial_z_axis, dtype=np.float64).reshape(-1)
        if len(z_arr) == dim and bool(np.all(np.isfinite(z_arr))):
            zn = float(np.linalg.norm(z_arr))
            if zn > 1e-9:
                return z_arr / zn

    orth_basis: list[np.ndarray] = []
    for row in basis_2d:
        rn = float(np.linalg.norm(row))
        if rn > 1e-9:
            orth_basis.append(row / rn)

    def iter_residual_blocks():
        for start in range(0, len(all_ids), _BLOCK_SIZE):
            block = _centered_node_block(
                all_ids[start : start + _BLOCK_SIZE],
                event_set,
                rows,
                fact_mean,
                event_mean,
                event_varies,
                c_mean,
            )
            for b in orth_basis:
                block = block - np.outer(block @ b, b)
            yield block

    if len(all_ids) <= _BLOCK_SIZE:
        mat = next(iter_residual_blocks(), np.zeros((0, dim), dtype=np.float64))
        if mat.shape[0] > 0:
            _, s, vt = np.linalg.svd(mat, full_matrices=False)
            for j in range(len(s)):
                if s[j] <= 1e-9:
                    break
                vec = vt[j].copy()
                for b in orth_basis:
                    vec -= float(vec @ b) * b
                nrm = float(np.linalg.norm(vec))
                if nrm > 1e-9:
                    return _canonicalize_direction(vec / nrm)
    else:
        seed_vec: np.ndarray | None = None
        best_norm = 0.0
        for block in iter_residual_blocks():
            rn = np.linalg.norm(block, axis=1)
            idx = int(np.argmax(rn))
            if float(rn[idx]) > best_norm:
                best_norm = float(rn[idx])
                seed_vec = block[idx].copy()
        if seed_vec is not None and best_norm > 1e-9:
            v = seed_vec / best_norm
            for _ in range(16):
                acc = np.zeros(dim, dtype=np.float64)
                for block in iter_residual_blocks():
                    acc += block.T @ (block @ v)
                for b in orth_basis:
                    acc -= float(acc @ b) * b
                nrm = float(np.linalg.norm(acc))
                if nrm <= 1e-9:
                    v = np.zeros(dim, dtype=np.float64)
                    break
                v = acc / nrm
            if float(np.linalg.norm(v)) > 1e-9:
                return _canonicalize_direction(v)

    return np.zeros(dim, dtype=np.float64)


def _compute_node_coords_and_z(
    all_ids: list[str],
    event_set: set[str],
    rows,
    fact_mean: np.ndarray,
    event_mean: np.ndarray,
    event_varies: bool,
    centers: np.ndarray | None,
    topic_pts: np.ndarray,
    initial_basis: list[np.ndarray],
    topic_z: list[float],
    initial_z_axis: np.ndarray | None,
    membership: dict[str, list[int]],
) -> tuple[dict[str, list[float]], dict[str, float]]:
    if not all_ids:
        return {}, {}
    dim = fact_mean.shape[1]
    c_mean = (
        np.asarray(centers, dtype=np.float64).mean(axis=0, keepdims=True)
        if centers is not None and len(centers) > 0
        else np.zeros((1, dim), dtype=np.float64)
    )
    basis_ids = [nid for nid in all_ids if nid not in event_set] or all_ids
    basis_2d = _complete_basis_2d(
        basis_ids,
        event_set,
        rows,
        fact_mean,
        event_mean,
        event_varies,
        c_mean,
        initial_basis,
    )
    z_axis = _complete_z_axis(
        basis_ids,
        event_set,
        rows,
        fact_mean,
        event_mean,
        event_varies,
        c_mean,
        basis_2d,
        initial_z_axis,
    )

    raw_proj = np.empty((len(all_ids), 2), dtype=np.float64)
    raw_z_proj = np.empty(len(all_ids), dtype=np.float64)
    for start in range(0, len(all_ids), _BLOCK_SIZE):
        chunk_ids = all_ids[start : start + _BLOCK_SIZE]
        block = _centered_node_block(
            chunk_ids,
            event_set,
            rows,
            fact_mean,
            event_mean,
            event_varies,
            c_mean,
        )
        raw_proj[start : start + len(chunk_ids)] = block @ basis_2d.T
        raw_z_proj[start : start + len(chunk_ids)] = block @ z_axis

    norms = np.linalg.norm(raw_proj, axis=1)
    non_event_mask = np.array([nid not in event_set for nid in all_ids], dtype=bool)
    scale_norms = norms[non_event_mask] if bool(np.any(non_event_mask)) else norms
    scale = (
        float(np.percentile(scale_norms, 95))
        if len(scale_norms) >= 20
        else float(scale_norms.max())
    )
    if scale > 1e-9:
        global_2d = np.clip((raw_proj / scale) * 0.92, -1.0, 1.0)
    else:
        global_2d = np.zeros_like(raw_proj)

    abs_z = np.abs(raw_z_proj)
    scale_abs_z = abs_z[non_event_mask] if bool(np.any(non_event_mask)) else abs_z
    scale_z = (
        float(np.percentile(scale_abs_z, 95))
        if len(scale_abs_z) >= 20
        else float(scale_abs_z.max())
    )
    if scale_z > 1e-9:
        global_z = np.clip((raw_z_proj / scale_z) * 0.92, -1.0, 1.0)
    else:
        global_z = np.zeros_like(raw_z_proj)

    k = len(topic_pts)
    topic_z_arr = (
        np.asarray(topic_z, dtype=np.float64)
        if len(topic_z) == k
        else np.zeros(k, dtype=np.float64)
    )
    coords: dict[str, list[float]] = {}
    node_z: dict[str, float] = {}
    for i, key in enumerate(all_ids):
        groups = [g for g in membership.get(key, ()) if 0 <= g < k]
        if groups:
            weights = np.array([2.0 if rank == 0 else 1.0 for rank in range(len(groups))])
            topic_part = (weights[:, None] * topic_pts[groups]).sum(axis=0) / weights.sum()
            topic_z_part = float((weights * topic_z_arr[groups]).sum() / weights.sum())
        else:
            topic_part = np.zeros(2, dtype=np.float64)
            topic_z_part = 0.0
        blended = _NODE_TOPIC_BLEND * topic_part + _NODE_SVD_BLEND * global_2d[i]
        coords[key] = [_round_coord(float(blended[0])), _round_coord(float(blended[1]))]
        blended_z = _NODE_TOPIC_BLEND * topic_z_part + _NODE_SVD_BLEND * float(global_z[i])
        node_z[key] = _round_coord(blended_z)
    return coords, node_z


def _compute_node_coords(
    all_ids: list[str],
    event_set: set[str],
    rows,
    fact_mean: np.ndarray,
    event_mean: np.ndarray,
    event_varies: bool,
    centers: np.ndarray | None,
    topic_pts: np.ndarray,
    initial_basis: list[np.ndarray],
    membership: dict[str, list[int]],
) -> dict[str, list[float]]:
    coords, _ = _compute_node_coords_and_z(
        all_ids,
        event_set,
        rows,
        fact_mean,
        event_mean,
        event_varies,
        centers,
        topic_pts,
        initial_basis,
        [0.0] * len(topic_pts),
        None,
        membership,
    )
    return coords


@dataclass(frozen=True, slots=True)
class FittedTopicModel:
    """Reusable fitted spherical topic clustering over active Zone 2 facts."""

    dim: int
    fact_keys: tuple[str, ...]
    mean: np.ndarray | None
    labels: np.ndarray | None
    centers: np.ndarray | None
    group_count: int
    topic_pts: np.ndarray
    initial_basis: tuple[np.ndarray, ...]
    topic_affinity: list[list[float]]
    topic_coords: list[list[float]]
    topic_z: list[float] = field(default_factory=list)
    z_axis: np.ndarray | None = None


def fit_topic_model(
    nodes: dict[str, dict[str, Any]],
    vectors: dict[str, bytes],
) -> FittedTopicModel:
    """Fit spherical topic centers on active Zone 2 facts only (reusable across tiers)."""
    valid_facts: dict[str, np.ndarray] = {}
    dims: Counter[int] = Counter()
    for key in sorted(vectors):
        node = nodes.get(key)
        if not node or node["zone"] != 2 or node["kind"] != "fact" or not node["is_active"]:
            continue
        v = semantic_blob_to_numpy(vectors[key])
        if v is None or not np.any(v):
            continue
        valid_facts[key] = v
        dims[len(v)] += 1
    if not dims:
        return FittedTopicModel(
            dim=0,
            fact_keys=(),
            mean=None,
            labels=None,
            centers=None,
            group_count=0,
            topic_pts=np.array([[0.0, 0.0]], dtype=np.float64),
            initial_basis=(),
            topic_affinity=[],
            topic_coords=[],
            topic_z=[],
            z_axis=None,
        )
    dim = dims.most_common(1)[0][0]
    fact_keys = tuple(key for key, v in valid_facts.items() if len(v) == dim)
    x = unit(np.stack([valid_facts[key] for key in fact_keys]).astype("float64"))
    mean = x.mean(0, keepdims=True)
    labels, centers = _train(unit(x - mean))
    group_count = 1 if centers is None else len(centers)
    topic_pts, basis, topic_z, z_axis = _compute_topic_geometry(centers)
    topic_affinity = _compute_topic_affinity(centers)
    topic_coords = [[_round_coord(float(pt[0])), _round_coord(float(pt[1]))] for pt in topic_pts]
    return FittedTopicModel(
        dim=dim,
        fact_keys=fact_keys,
        mean=mean,
        labels=labels,
        centers=centers,
        group_count=group_count,
        topic_pts=topic_pts,
        initial_basis=tuple(basis),
        topic_affinity=topic_affinity,
        topic_coords=topic_coords,
        topic_z=topic_z,
        z_axis=z_axis,
    )


def build_topic_map(
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    vectors: dict[str, bytes],
    *,
    fitted: FittedTopicModel | None = None,
) -> dict[str, Any]:
    """Use only the owner data in this graph window. Never serialize vectors or per-turn text."""
    membership: dict[str, list[int]] = {}
    output: dict[str, Any] = {
        "version": 1,
        "group_count": 0,
        "secondary_ratio": SECOND_RATIO,
        "by_node": membership,
    }
    valid = {}
    dims = Counter()
    for key in sorted(vectors):
        node = nodes.get(key)
        if not node or node["zone"] != 2 or node["kind"] not in _VECTOR_KINDS:
            continue
        v = semantic_blob_to_numpy(vectors[key])
        if v is None or not np.any(v):
            continue
        valid[key] = v
        if node["kind"] == "fact" and node["is_active"]:
            dims[len(v)] += 1
    if not dims:
        return output
    dim = dims.most_common(1)[0][0]
    facts, old, events, docs = [], [], [], []
    for key, v in valid.items():
        if len(v) != dim:
            continue
        n = nodes[key]
        if n["kind"] == "event":
            events.append(key)
        elif n["kind"] in ("notebook", "note"):
            docs.append(key)
        elif n["is_active"]:
            facts.append(key)
        else:
            old.append(key)

    def rows(ids):
        return unit(np.stack([valid[key] for key in ids]).astype("float64"))

    if (
        fitted is not None
        and fitted.dim == dim
        and fitted.mean is not None
        and fitted.labels is not None
        and list(fitted.fact_keys) == facts
    ):
        mean = fitted.mean
        labels = fitted.labels
        centers = fitted.centers
        topic_pts = fitted.topic_pts
        basis = list(fitted.initial_basis)
        topic_affinity = [list(row) for row in fitted.topic_affinity]
        topic_coords = [list(pt) for pt in fitted.topic_coords]
        output["group_count"] = fitted.group_count
        if len(fitted.topic_z) == fitted.group_count:
            topic_z = [_round_coord(float(v)) for v in fitted.topic_z]
            z_axis = fitted.z_axis
        else:
            topic_z, z_axis = _compute_topic_z(centers, fitted.group_count)
    else:
        x = rows(facts)
        mean = x.mean(0, keepdims=True)
        labels, centers = _train(unit(x - mean))
        output["group_count"] = 1 if centers is None else len(centers)
        topic_pts, basis, topic_z, z_axis = _compute_topic_geometry(centers)
        topic_affinity = _compute_topic_affinity(centers)
        topic_coords = [
            [_round_coord(float(pt[0])), _round_coord(float(pt[1]))] for pt in topic_pts
        ]

    for key, group in zip(facts, labels, strict=True):
        membership[key] = [int(group)]
    if centers is None:
        if output["group_count"] == 1:
            mean_norm = float(np.linalg.norm(mean))
            if mean_norm > 1e-9:
                single_center = unit(mean)
                if old:
                    old_scores = (rows(old) @ single_center.T).ravel()
                    for key, sc in zip(old, old_scores, strict=True):
                        if float(sc) > 0.0:
                            membership[key] = [0]
                if events:
                    for start in range(0, len(events), _BLOCK_SIZE):
                        chunk = events[start : start + _BLOCK_SIZE]
                        ev_scores = (rows(chunk) @ single_center.T).ravel()
                        for key, sc in zip(chunk, ev_scores, strict=True):
                            if float(sc) > 0.0:
                                membership[key] = [0]
                _project_links(nodes, edges, membership)
                if docs:
                    unassigned_docs = [key for key in docs if key not in membership]
                    if unassigned_docs:
                        doc_scores = (rows(unassigned_docs) @ single_center.T).ravel()
                        for key, sc in zip(unassigned_docs, doc_scores, strict=True):
                            if float(sc) > 0.0:
                                membership[key] = [0]
            else:
                _project_links(nodes, edges, membership)
        else:
            _project_links(nodes, edges, membership)
    else:
        if old:
            scores = unit(rows(old) - mean) @ centers.T
            for key, row in zip(old, scores, strict=True):
                if row.max() > 0:
                    membership[key] = [int(row.argmax())]
        if events:
            scores = _event_scores(events, rows, centers, mean)
            index = {key: i for i, key in enumerate(events)}
            pairs = (
                (index[edge["source"]], index[edge["target"]])
                for edge in edges
                if edge["kind"] == "next_turn"
                and edge["source"] in index
                and edge["target"] in index
            )
            first, second, both = rank_turns(scores, pairs, SECOND_RATIO)
            for i, key in enumerate(events):
                if scores[i].max() > 0:
                    membership[key] = [int(first[i])]
                    if both[i]:
                        membership[key].append(int(second[i]))
        _project_links(nodes, edges, membership)
        if docs:
            unassigned_docs = [key for key in docs if key not in membership]
            if unassigned_docs:
                doc_scores = unit(rows(unassigned_docs) - mean) @ centers.T
                for key, row in zip(unassigned_docs, doc_scores, strict=True):
                    if row.max() > 0:
                        order = (-row).argsort()
                        best_idx = int(order[0])
                        groups = [best_idx]
                        if len(order) > 1 and row[order[1]] >= SECOND_RATIO * row[best_idx]:
                            groups.append(int(order[1]))
                        membership[key] = groups

    output["topic_affinity"] = topic_affinity
    output["topic_coords"] = topic_coords
    output["topic_z"] = topic_z
    all_vec_ids = sorted([*facts, *old, *events, *docs])
    event_mean, event_varies = _event_mean_info(events, rows, mean)
    node_coords, node_z = _compute_node_coords_and_z(
        all_vec_ids,
        set(events),
        rows,
        mean,
        event_mean,
        event_varies,
        centers,
        topic_pts,
        basis,
        topic_z,
        z_axis,
        membership,
    )
    output["node_coords"] = node_coords
    output["node_z"] = node_z
    return output
