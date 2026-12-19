"""Tests for adaptive 3-stage spherical topic clustering (micro-KMeans -> UPGMA -> Silhouette)."""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np
import pytest

from hakimi_memory.topic_layout import (
    SECOND_RATIO,
    build_topic_map,
    fit,
    fit_topic_model,
)
from hakimi_memory.vault import pack_semantic_vector


def _make_node(
    key: str,
    *,
    zone: int = 2,
    is_active: bool = True,
    entities: tuple[str, ...] = (),
    label: str = "node",
    text: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    kind = key.split(":", 1)[0]
    return {
        "id": key,
        "kind": kind,
        "zone": zone,
        "is_active": is_active,
        "entities": list(entities),
        "meta": dict(meta or {}),
        "label": label,
        "text": text,
    }


def _orthonormal_basis(rng: np.random.Generator, count: int, dim: int) -> list[np.ndarray]:
    basis: list[np.ndarray] = []
    for _ in range(count):
        vec = rng.normal(size=dim)
        for prev in basis:
            vec = vec - float(vec @ prev) * prev
        basis.append(vec / float(np.linalg.norm(vec)))
    return basis


def _packed_unit(vec: np.ndarray) -> bytes:
    arr = np.asarray(vec, dtype=np.float64)
    arr = arr / max(1e-9, float(np.linalg.norm(arr)))
    return pack_semantic_vector(arr.tolist())


def _is_valid_coord_pair(pair: list[float]) -> bool:
    if not isinstance(pair, list) or len(pair) != 2:
        return False
    for val in pair:
        if not isinstance(val, int | float) or isinstance(val, bool):
            return False
        fval = float(val)
        if not math.isfinite(fval) or fval < -1.0 or fval > 1.0:
            return False
    return True


def test_severely_imbalanced_clusters_keep_giant_unified_and_small_independent():
    rng = np.random.default_rng(20261219)
    dim = 64
    sizes = (120, 50, 8, 7)
    dirs = _orthonormal_basis(rng, len(sizes), dim)

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    cluster_keys: list[list[str]] = []

    for c_idx, (direction, size) in enumerate(zip(dirs, sizes, strict=True)):
        keys: list[str] = []
        for j in range(size):
            fid = f"fact:imbal_{c_idx}_{j:03d}"
            nodes[fid] = _make_node(
                fid,
                label=f"PRIVATE_LABEL_{c_idx}_{j}",
                text=f"SECRET_TEXT_{c_idx}_{j}",
            )
            vectors[fid] = _packed_unit(direction + 0.05 * rng.normal(size=dim))
            keys.append(fid)
        cluster_keys.append(keys)

    result = build_topic_map(nodes, [], vectors)

    assert result["version"] == 1
    assert result["secondary_ratio"] == SECOND_RATIO
    assert result["group_count"] == 4

    by_node = result["by_node"]
    assigned_ids: list[int] = []
    for keys in cluster_keys:
        groups = {tuple(by_node[k]) for k in keys}
        # Every true cluster — including the 120-point giant — stays unified as 1 cluster.
        assert len(groups) == 1
        group_tuple = next(iter(groups))
        assert len(group_tuple) == 1
        assigned_ids.append(group_tuple[0])

    # Giant (120), medium (50), and both small orthogonal clusters (8 & 7) stay distinct.
    assert len(set(assigned_ids)) == 4

    affinity = result["topic_affinity"]
    assert len(affinity) == 4 and all(len(row) == 4 for row in affinity)
    for i in range(4):
        assert affinity[i][i] == 1.0
        for j in range(4):
            assert affinity[i][j] == affinity[j][i]
            assert 0.0 <= affinity[i][j] <= 1.0

    assert len(result["topic_coords"]) == 4
    assert all(_is_valid_coord_pair(pt) for pt in result["topic_coords"])
    assert set(result["node_coords"]) == set(nodes)
    assert all(_is_valid_coord_pair(pt) for pt in result["node_coords"].values())

    serialized = json.dumps(result)
    assert "PRIVATE_LABEL_" not in serialized
    assert "SECRET_TEXT_" not in serialized


def test_adaptive_discovery_exceeds_ten_cluster_ceiling():
    rng = np.random.default_rng(1212)
    dim = 64
    true_k = 12
    per_cluster = 10
    dirs = _orthonormal_basis(rng, true_k, dim)

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    cluster_keys: list[list[str]] = []

    for c_idx, direction in enumerate(dirs):
        keys: list[str] = []
        for j in range(per_cluster):
            fid = f"fact:k12_{c_idx:02d}_{j:02d}"
            nodes[fid] = _make_node(fid)
            vectors[fid] = _packed_unit(direction + 0.04 * rng.normal(size=dim))
            keys.append(fid)
        cluster_keys.append(keys)

    result = build_topic_map(nodes, [], vectors)

    # Hardcoded 10-cluster cap is gone: all 12 well-separated clusters are discovered.
    assert result["group_count"] == true_k

    by_node = result["by_node"]
    discovered_ids: set[int] = set()
    for keys in cluster_keys:
        group_set = {by_node[k][0] for k in keys}
        assert len(group_set) == 1
        discovered_ids.add(next(iter(group_set)))
    assert len(discovered_ids) == true_k

    assert len(result["topic_affinity"]) == true_k
    assert all(len(row) == true_k for row in result["topic_affinity"])
    assert len(result["topic_coords"]) == true_k
    assert all(_is_valid_coord_pair(pt) for pt in result["topic_coords"])
    assert set(result["node_coords"]) == set(nodes)
    assert all(_is_valid_coord_pair(pt) for pt in result["node_coords"].values())


def test_adaptive_discovery_supports_high_k_up_to_20():
    rng = np.random.default_rng(1818)
    dim = 64
    true_k = 18
    per_cluster = 12
    dirs = _orthonormal_basis(rng, true_k, dim)

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    cluster_keys: list[list[str]] = []

    for c_idx, direction in enumerate(dirs):
        keys: list[str] = []
        for j in range(per_cluster):
            fid = f"fact:k18_{c_idx:02d}_{j:02d}"
            nodes[fid] = _make_node(fid)
            vectors[fid] = _packed_unit(direction + 0.03 * rng.normal(size=dim))
            keys.append(fid)
        cluster_keys.append(keys)

    result = build_topic_map(nodes, [], vectors)
    assert result["group_count"] == true_k

    by_node = result["by_node"]
    discovered_ids = {next(iter({by_node[k][0] for k in keys})) for keys in cluster_keys}
    for keys in cluster_keys:
        assert len({by_node[k][0] for k in keys}) == 1
    assert len(discovered_ids) == true_k
    assert len(result["topic_coords"]) == true_k
    assert all(_is_valid_coord_pair(pt) for pt in result["topic_coords"])


def test_adaptive_clustering_is_order_invariant_and_has_zero_citation_leakage():
    rng = np.random.default_rng(7331)
    dim = 64
    sizes = (60, 25, 7, 6)
    dirs = _orthonormal_basis(rng, len(sizes), dim)

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    edges: list[dict[str, Any]] = []

    for c_idx, (direction, size) in enumerate(zip(dirs, sizes, strict=True)):
        for j in range(size):
            fid = f"fact:c{c_idx}_{j:02d}"
            nodes[fid] = _make_node(
                fid,
                label=f"PRIVATE_FACT_{c_idx}_{j}",
                text=f"CONFIDENTIAL_CLAIM_{c_idx}_{j}",
                entities=(f"Topic{c_idx}Hub",),
            )
            vectors[fid] = _packed_unit(direction + 0.04 * rng.normal(size=dim))
        ev_id = f"event:e{c_idx}"
        nodes[ev_id] = _make_node(
            ev_id,
            label=f"PRIVATE_EVENT_{c_idx}",
            text=f"RAW_TURN_{c_idx}",
            meta={"conversation_key": f"conv{c_idx}"},
        )
        vectors[ev_id] = _packed_unit(direction + 0.03 * rng.normal(size=dim))
        nodes[f"conversation:conv{c_idx}"] = _make_node(f"conversation:conv{c_idx}")

    baseline = build_topic_map(nodes, edges, vectors)
    assert baseline["group_count"] == 4

    # Reversing dict insertion order and edge list order produces identical output.
    reversed_result = build_topic_map(
        dict(reversed(nodes.items())),
        edges[::-1],
        dict(reversed(vectors.items())),
    )
    assert reversed_result == baseline

    # Adding cross-cluster citation (`evidence`) edges must not alter fitted topics or coordinates.
    edges_with_citations = [
        *edges,
        {"kind": "evidence", "source": "fact:c0_00", "target": "event:e3"},
        {"kind": "evidence", "source": "fact:c3_00", "target": "event:e0"},
        {"kind": "evidence", "source": "fact:c1_00", "target": "event:e2"},
        {"kind": "evidence", "source": "fact:c2_00", "target": "event:e1"},
    ]
    cited_result = build_topic_map(nodes, edges_with_citations, vectors)
    assert cited_result == baseline

    serialized = json.dumps(baseline)
    for forbidden in ("PRIVATE_FACT_", "CONFIDENTIAL_CLAIM_", "PRIVATE_EVENT_", "RAW_TURN_"):
        assert forbidden not in serialized


def test_small_n_and_exact_duplicate_directions():
    # Small N < 6 with >= 3 distinct directions cleanly resolves to k=2.
    for n in (3, 4, 5):
        rng = np.random.default_rng(100 + n)
        dirs = _orthonormal_basis(rng, n, 16)
        nodes = {f"fact:s{i}": _make_node(f"fact:s{i}") for i in range(n)}
        vectors = {f"fact:s{i}": _packed_unit(dirs[i]) for i in range(n)}
        res = build_topic_map(nodes, [], vectors)
        assert res["group_count"] == 2
        assert len(res["topic_coords"]) == 2
        assert len(res["topic_affinity"]) == 2

    # n >= 6 with exactly 3 duplicated orthogonal directions recovers all 3 groups.
    nodes_dup: dict[str, dict[str, Any]] = {}
    vecs_dup: dict[str, bytes] = {}
    basis = ([1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0])
    for c_idx, vec in enumerate(basis):
        for j in range(3):
            fid = f"fact:d{c_idx}_{j}"
            nodes_dup[fid] = _make_node(fid)
            vecs_dup[fid] = pack_semantic_vector(vec)
    res_dup = build_topic_map(nodes_dup, [], vecs_dup)
    assert res_dup["group_count"] == 3
    ids = [res_dup["by_node"][f"fact:d{c}_0"][0] for c in range(3)]
    assert len(set(ids)) == 3
    for c_idx in range(3):
        assert len({res_dup["by_node"][f"fact:d{c_idx}_{j}"][0] for j in range(3)}) == 1


def test_single_cluster_assigns_old_events_and_docs_to_group_zero():
    vec = pack_semantic_vector([1.0, 0.0, 0.0, 0.0])
    ortho_vec = pack_semantic_vector([0.0, 1.0, 0.0, 0.0])
    nodes = {
        "fact:active_1": _make_node("fact:active_1", is_active=True),
        "fact:old_1": _make_node("fact:old_1", is_active=False),
        "fact:old_ortho": _make_node("fact:old_ortho", is_active=False),
        "event:ev_1": _make_node("event:ev_1", meta={"conversation_key": "c1"}),
        "event:ev_ortho": _make_node("event:ev_ortho"),
        "notebook:nb_1": _make_node("notebook:nb_1"),
        "note:slug_1": _make_node("note:slug_1"),
        "note:slug_ortho": _make_node("note:slug_ortho"),
        "conversation:c1": _make_node("conversation:c1"),
    }
    vectors = {
        "fact:active_1": vec,
        "fact:old_1": vec,
        "fact:old_ortho": ortho_vec,
        "event:ev_1": vec,
        "event:ev_ortho": ortho_vec,
        "notebook:nb_1": vec,
        "note:slug_1": vec,
        "note:slug_ortho": ortho_vec,
    }
    res = build_topic_map(nodes, [], vectors)
    assert res["group_count"] == 1
    assert res["by_node"]["fact:active_1"] == [0]
    assert res["by_node"]["fact:old_1"] == [0]
    assert res["by_node"]["event:ev_1"] == [0]
    assert res["by_node"]["notebook:nb_1"] == [0]
    assert res["by_node"]["note:slug_1"] == [0]
    assert res["by_node"]["conversation:c1"] == [0]
    assert "fact:old_ortho" not in res["by_node"]
    assert "event:ev_ortho" not in res["by_node"]
    assert "note:slug_ortho" not in res["by_node"]
    assert res["topic_coords"] == [[0.0, 0.0]]
    assert set(res["node_coords"]) == set(vectors)


def test_fit_masks_zero_norm_rows_and_guards_few_nonzero_rows():
    # Include multiple zero-norm rows alongside 2 valid orthogonal clusters.
    x = np.array(
        [
            [0.0, 0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0, 0.0],
            [0.99, 0.14, 0.0, 0.0],
            [0.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.14, 0.99, 0.0, 0.0],
        ],
        dtype=np.float64,
    )
    for seed in range(12):
        score, labels, centers = fit(x, 2, seed)
        assert math.isfinite(float(score))
        assert centers.shape == (2, 4)
        # Neither fitted centroid may collapse to a zero vector.
        assert np.all(np.linalg.norm(centers, axis=1) > 0.9)
        assert labels[1] == labels[2]
        assert labels[4] == labels[5]
        assert labels[1] != labels[4]

    # Fewer than k non-zero rows must cleanly raise too_few_distinct_vectors.
    mostly_zero = np.array(
        [
            [0.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0, 0.0],
        ],
        dtype=np.float64,
    )
    with pytest.raises(ValueError, match="too_few_distinct_vectors"):
        fit(mostly_zero, 2, 0)


def test_core_vs_full_fact_node_coords_invariance_and_fitted_model_reuse():
    rng = np.random.default_rng(4242)
    dim = 32
    dirs = _orthonormal_basis(rng, 4, dim)

    core_nodes: dict[str, dict[str, Any]] = {}
    core_vectors: dict[str, bytes] = {}
    for c_idx in range(3):
        for j in range(6):
            fid = f"fact:inv_{c_idx}_{j}"
            core_nodes[fid] = _make_node(fid)
            core_vectors[fid] = _packed_unit(dirs[c_idx] + 0.08 * rng.normal(size=dim))
    core_nodes["notebook:nb_inv"] = _make_node("notebook:nb_inv")
    core_vectors["notebook:nb_inv"] = _packed_unit(dirs[0] + 0.05 * rng.normal(size=dim))

    core_map = build_topic_map(core_nodes, [], core_vectors)
    fitted = fit_topic_model(core_nodes, core_vectors)

    # Full graph adds dozens of high-variance events along an orthogonal direction.
    full_nodes = dict(core_nodes)
    full_vectors = dict(core_vectors)
    for k in range(40):
        eid = f"event:extra_{k:02d}"
        full_nodes[eid] = _make_node(eid)
        full_vectors[eid] = _packed_unit(dirs[3] * 1.5 + 0.35 * rng.normal(size=dim))

    full_map = build_topic_map(full_nodes, [], full_vectors)
    full_map_reused = build_topic_map(full_nodes, [], full_vectors, fitted=fitted)

    assert full_map == full_map_reused
    assert full_map["group_count"] == core_map["group_count"]
    assert full_map["topic_coords"] == core_map["topic_coords"]
    assert full_map["topic_affinity"] == core_map["topic_affinity"]
    for key in core_vectors:
        assert full_map["node_coords"][key] == core_map["node_coords"][key]
