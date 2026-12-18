"""Tests for 2D semantic manifold coordinates, affinity matrix, and notebook/note projection."""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np

from hakimi_memory.topic_layout import SECOND_RATIO, build_topic_map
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
        v = rng.normal(size=dim)
        for prev in basis:
            v = v - float(v @ prev) * prev
        basis.append(v / float(np.linalg.norm(v)))
    return basis


def _packed_unit(vec: np.ndarray) -> bytes:
    arr = np.asarray(vec, dtype=np.float64)
    arr = arr / max(1e-9, float(np.linalg.norm(arr)))
    return pack_semantic_vector(arr.tolist())


def _is_four_decimal_bounded(pair: list[float]) -> bool:
    if not isinstance(pair, list) or len(pair) != 2:
        return False
    for val in pair:
        if not isinstance(val, int | float) or isinstance(val, bool):
            return False
        fval = float(val)
        if not math.isfinite(fval) or fval < -1.0 or fval > 1.0:
            return False
        if abs(fval - round(fval, 4)) > 1e-9:
            return False
    return True


def test_backward_compatibility_and_zero_raw_vector_leakage():
    rng = np.random.default_rng(11)
    dim = 768
    dirs = _orthonormal_basis(rng, 3, dim)
    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    edges: list[dict[str, Any]] = []

    for c_idx, direction in enumerate(dirs):
        for j in range(11):
            fid = f"fact:c{c_idx}_{j}"
            nodes[fid] = _make_node(
                fid,
                label=f"SECRET_LABEL_{c_idx}_{j}",
                text=f"PRIVATE_CONTENT_{c_idx}_{j}",
                entities=(f"Domain{c_idx}",),
            )
            vectors[fid] = _packed_unit(direction + 0.04 * rng.normal(size=dim))
        ev_id = f"event:e{c_idx}"
        nodes[ev_id] = _make_node(
            ev_id,
            label=f"SECRET_TURN_{c_idx}",
            text=f"RAW_DIALOGUE_TEXT_{c_idx}",
        )
        vectors[ev_id] = _packed_unit(direction + 0.03 * rng.normal(size=dim))

    nodes["session:z1"] = _make_node("session:z1", zone=1)
    vectors["session:z1"] = _packed_unit(dirs[0])
    nodes["workspace:z3"] = _make_node("workspace:z3", zone=3)
    vectors["workspace:z3"] = _packed_unit(dirs[1])
    nodes["entity:dom0"] = _make_node("entity:dom0")
    edges.append({"source": "fact:c0_0", "target": "entity:dom0", "kind": "has_entity"})

    before_nodes = json.dumps(nodes, sort_keys=True)
    before_edges = json.dumps(edges, sort_keys=True)
    result = build_topic_map(nodes, edges, vectors)

    assert json.dumps(nodes, sort_keys=True) == before_nodes
    assert json.dumps(edges, sort_keys=True) == before_edges
    assert result["version"] == 1
    assert result["secondary_ratio"] == SECOND_RATIO
    assert result["group_count"] == 3
    assert "session:z1" not in result["by_node"]
    assert "workspace:z3" not in result["by_node"]
    assert "session:z1" not in result["node_coords"]
    assert "workspace:z3" not in result["node_coords"]
    assert "entity:dom0" not in result["node_coords"]
    assert result["by_node"]["entity:dom0"] == result["by_node"]["fact:c0_0"]

    serialized = json.dumps(result)
    for forbidden in ("SECRET_", "PRIVATE_", "RAW_DIALOGUE", "embedding"):
        assert forbidden not in serialized
    # Compact payload: 36 nodes should serialize well under 4KB (nowhere near 768-dim raw vectors).
    assert len(serialized) < 4096


def test_semantic_proximity_preserved_in_topic_affinity_and_topic_coords():
    rng = np.random.default_rng(2026)
    dim = 64
    base, o0, o1, o2 = _orthonormal_basis(rng, 4, dim)
    # Cluster 0 and Cluster 1 are strongly related; Cluster 2 is orthogonal to both.
    d0 = o0
    d1 = 0.80 * o0 + 0.60 * o1
    d2 = o2

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    for c_idx, direction in enumerate((d0, d1, d2)):
        for j in range(11):
            fid = f"fact:g{c_idx}_{j}"
            nodes[fid] = _make_node(fid)
            vectors[fid] = _packed_unit(
                0.25 * base + 0.75 * direction + 0.02 * rng.normal(size=dim)
            )

    data = build_topic_map(nodes, [], vectors)
    assert data["group_count"] == 3

    g0 = data["by_node"]["fact:g0_0"][0]
    g1 = data["by_node"]["fact:g1_0"][0]
    g2 = data["by_node"]["fact:g2_0"][0]
    assert len({g0, g1, g2}) == 3

    affinity = data["topic_affinity"]
    assert len(affinity) == 3 and all(len(row) == 3 for row in affinity)
    for i in range(3):
        assert affinity[i][i] == 1.0
        for j in range(3):
            assert affinity[i][j] == affinity[j][i]
            assert 0.0 <= affinity[i][j] <= 1.0
    assert affinity[g0][g1] > 0.15
    assert affinity[g0][g1] > affinity[g0][g2]
    assert affinity[g0][g1] > affinity[g1][g2]

    coords = data["topic_coords"]
    assert len(coords) == 3
    for pt in coords:
        assert _is_four_decimal_bounded(pt)
        r = math.hypot(pt[0], pt[1])
        assert 0.479 <= r <= 0.961

    p0, p1, p2 = coords[g0], coords[g1], coords[g2]
    d01 = math.hypot(p0[0] - p1[0], p0[1] - p1[1])
    d02 = math.hypot(p0[0] - p2[0], p0[1] - p2[1])
    d12 = math.hypot(p1[0] - p2[0], p1[1] - p2[1])
    assert min(d01, d02, d12) >= 0.34
    assert d01 < d02
    assert d01 < d12


def test_node_coords_bounds_continuity_and_determinism():
    rng = np.random.default_rng(99)
    dim = 64
    o0, o1, o2, o3 = _orthonormal_basis(rng, 4, dim)
    dirs = [o0, 0.72 * o0 + 0.694 * o1, o2, o3]

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    edges: list[dict[str, Any]] = []
    for c_idx, direction in enumerate(dirs):
        for j in range(14):
            fid = f"fact:t{c_idx}_{j}"
            nodes[fid] = _make_node(fid)
            vectors[fid] = _packed_unit(direction + 0.04 * rng.normal(size=dim))

    # Inactive fact, event, and bridging event
    nodes["fact:old_0"] = _make_node("fact:old_0", is_active=False)
    vectors["fact:old_0"] = _packed_unit(dirs[0] + 0.02 * rng.normal(size=dim))
    nodes["event:ev_0"] = _make_node("event:ev_0")
    vectors["event:ev_0"] = _packed_unit(dirs[0] + 0.02 * rng.normal(size=dim))
    nodes["event:ev_bridge"] = _make_node("event:ev_bridge")
    vectors["event:ev_bridge"] = _packed_unit(0.55 * dirs[0] + 0.45 * dirs[1])
    nodes["conversation:c0"] = _make_node("conversation:c0")

    first = build_topic_map(nodes, edges, vectors)
    second = build_topic_map(
        dict(reversed(nodes.items())),
        edges[::-1],
        dict(reversed(vectors.items())),
    )
    assert first == second

    nc = first["node_coords"]
    expected_keys = {k for k in vectors if nodes[k]["zone"] == 2}
    assert set(nc) == expected_keys
    assert "conversation:c0" not in nc
    for pair in nc.values():
        assert _is_four_decimal_bounded(pair)

    # Same-topic facts land significantly closer than orthogonal-topic facts.
    same_d = math.hypot(
        nc["fact:t0_0"][0] - nc["fact:t0_1"][0],
        nc["fact:t0_0"][1] - nc["fact:t0_1"][1],
    )
    orth_d = math.hypot(
        nc["fact:t0_0"][0] - nc["fact:t3_0"][0],
        nc["fact:t0_0"][1] - nc["fact:t3_0"][1],
    )
    assert same_d < orth_d * 0.4


def test_notebook_and_note_vector_assignment_does_not_alter_fact_fit():
    rng = np.random.default_rng(77)
    dim = 32
    d0, d1, d2 = _orthonormal_basis(rng, 3, dim)

    nodes: dict[str, dict[str, Any]] = {}
    vectors: dict[str, bytes] = {}
    edges: list[dict[str, Any]] = []
    for c_idx, direction in enumerate((d0, d1, d2)):
        for j in range(11):
            fid = f"fact:f{c_idx}_{j}"
            nodes[fid] = _make_node(fid, entities=(f"Alpha{c_idx}",))
            vectors[fid] = _packed_unit(direction + 0.03 * rng.normal(size=dim))

    baseline = build_topic_map(nodes, edges, vectors)

    # Add vector-bearing notebook & note nodes:
    # - vec_only nodes have no link/tag refs -> assigned by center projection
    # - note:linked has tag_affinity to Cluster 2 while vector points to 0 -> keeps link
    nodes["notebook:vec_only"] = _make_node("notebook:vec_only", label="Arch", text="Unlinked memo")
    vectors["notebook:vec_only"] = _packed_unit(d1 + 0.02 * rng.normal(size=dim))
    nodes["note:vec_only"] = _make_node("note:vec_only", label="Guide", text="Unlinked doc")
    vectors["note:vec_only"] = _packed_unit(d2 + 0.02 * rng.normal(size=dim))
    nodes["note:linked"] = _make_node("note:linked", label="Linked", text="Tag linked")
    vectors["note:linked"] = _packed_unit(d0 + 0.02 * rng.normal(size=dim))
    edges.append({"source": "note:linked", "target": "fact:f2_0", "kind": "tag_affinity"})

    enriched = build_topic_map(nodes, edges, vectors)

    # Fitting on active facts is completely unaffected by notebook/note vectors.
    assert enriched["group_count"] == baseline["group_count"] == 3
    assert enriched["topic_affinity"] == baseline["topic_affinity"]
    assert enriched["topic_coords"] == baseline["topic_coords"]
    for key, groups in baseline["by_node"].items():
        assert enriched["by_node"][key] == groups

    g1 = enriched["by_node"]["fact:f1_0"][0]
    g2 = enriched["by_node"]["fact:f2_0"][0]
    assert enriched["by_node"]["notebook:vec_only"] == [g1]
    assert enriched["by_node"]["note:vec_only"] == [g2]
    assert enriched["by_node"]["note:linked"] == [g2]
    for doc_key in ("notebook:vec_only", "note:vec_only", "note:linked"):
        assert doc_key in enriched["node_coords"]
        assert _is_four_decimal_bounded(enriched["node_coords"][doc_key])


def test_edge_cases_k0_k1_k2_and_k8():
    # k = 0 (empty vectors)
    empty = build_topic_map({"fact:a": _make_node("fact:a")}, [], {})
    assert empty == {
        "version": 1,
        "group_count": 0,
        "secondary_ratio": SECOND_RATIO,
        "by_node": {},
    }

    # k = 1 (single active fact and identical active facts)
    for count in (1, 4):
        nodes_k1 = {f"fact:one_{i}": _make_node(f"fact:one_{i}") for i in range(count)}
        vecs_k1 = {
            f"fact:one_{i}": pack_semantic_vector([1.0, 0.0, 0.0, 0.0]) for i in range(count)
        }
        res_k1 = build_topic_map(nodes_k1, [], vecs_k1)
        assert res_k1["group_count"] == 1
        assert res_k1["topic_coords"] == [[0.0, 0.0]]
        assert res_k1["topic_affinity"] == [[1.0]]
        assert set(res_k1["node_coords"]) == set(nodes_k1)
        assert all(_is_four_decimal_bounded(pt) for pt in res_k1["node_coords"].values())

    # k = 2 (two distinct clusters -> opposite distinct points, zero NaN)
    nodes_k2: dict[str, dict[str, Any]] = {}
    vecs_k2: dict[str, bytes] = {}
    for i in range(5):
        nodes_k2[f"fact:a{i}"] = _make_node(f"fact:a{i}")
        vecs_k2[f"fact:a{i}"] = pack_semantic_vector([1.0, 0.05 * i, 0.0, 0.0])
        nodes_k2[f"fact:b{i}"] = _make_node(f"fact:b{i}")
        vecs_k2[f"fact:b{i}"] = pack_semantic_vector([0.0, 0.05 * i, 1.0, 0.0])
    res_k2 = build_topic_map(nodes_k2, [], vecs_k2)
    assert res_k2["group_count"] == 2
    tc2 = res_k2["topic_coords"]
    assert len(tc2) == 2
    assert all(_is_four_decimal_bounded(pt) for pt in tc2)
    dist_k2 = math.hypot(tc2[0][0] - tc2[1][0], tc2[0][1] - tc2[1][1])
    assert dist_k2 >= 0.34
    for pt in tc2:
        assert 0.479 <= math.hypot(pt[0], pt[1]) <= 0.961
    assert res_k2["topic_affinity"][0][0] == 1.0
    assert res_k2["topic_affinity"][1][1] == 1.0
    assert res_k2["topic_affinity"][0][1] == res_k2["topic_affinity"][1][0]
    assert all(_is_four_decimal_bounded(pt) for pt in res_k2["node_coords"].values())

    # k = 8 (224 active facts -> round(sqrt(224/3.5)) == 8, with closely correlated cluster pairs)
    rng = np.random.default_rng(808)
    dim = 64
    ortho = _orthonormal_basis(rng, 8, dim)
    dirs8 = list(ortho)
    dirs8[1] = 0.75 * ortho[0] + 0.661 * ortho[1]
    dirs8[2] = 0.72 * ortho[0] + 0.694 * ortho[2]
    nodes_k8: dict[str, dict[str, Any]] = {}
    vecs_k8: dict[str, bytes] = {}
    for c_idx, direction in enumerate(dirs8):
        for j in range(28):
            fid = f"fact:k8_{c_idx}_{j}"
            nodes_k8[fid] = _make_node(fid)
            vecs_k8[fid] = _packed_unit(direction + 0.04 * rng.normal(size=dim))
    res_k8 = build_topic_map(nodes_k8, [], vecs_k8)
    assert res_k8["group_count"] == 8
    tc8 = res_k8["topic_coords"]
    assert len(tc8) == 8
    for pt in tc8:
        assert _is_four_decimal_bounded(pt)
        r = math.hypot(pt[0], pt[1])
        assert 0.479 <= r <= 0.961
    for i in range(8):
        for j in range(i + 1, 8):
            d = math.hypot(tc8[i][0] - tc8[j][0], tc8[i][1] - tc8[j][1])
            assert d >= 0.34, f"topics {i} and {j} overlapped: dist={d:.4f}"
    aff8 = res_k8["topic_affinity"]
    assert len(aff8) == 8 and all(len(row) == 8 for row in aff8)
    assert all(_is_four_decimal_bounded(pt) for pt in res_k8["node_coords"].values())
