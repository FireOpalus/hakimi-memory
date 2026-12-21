"""Tests for backward-compatible 3rd semantic SVD Z-axis (`topic_z` and `node_z`)."""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics, _slice_galaxy_from_full
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.topic_layout import (
    SECOND_RATIO,
    FittedTopicModel,
    _complete_basis_2d,
    _complete_z_axis,
    build_topic_map,
    fit_topic_model,
)
from hakimi_memory.vault import pack_semantic_vector

from .conftest import ADMIN_TOKEN, OWNER_TOKEN, FakeEmbedder, FakeLLMProvider

BASE_TS = 1_760_000_000.0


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


def _is_four_decimal_scalar(val: Any, *, lo: float = -1.0, hi: float = 1.0) -> bool:
    if not isinstance(val, int | float) or isinstance(val, bool):
        return False
    fval = float(val)
    if not math.isfinite(fval) or fval < lo or fval > hi:
        return False
    return abs(fval - round(fval, 4)) <= 1e-9


def _is_four_decimal_pair(pair: Any) -> bool:
    return (
        isinstance(pair, list) and len(pair) == 2 and all(_is_four_decimal_scalar(v) for v in pair)
    )


def _load_preview_module():
    script_path = (
        Path(__file__).resolve().parents[1] / "scripts" / "preview_galaxy_constellation.py"
    )
    mod_name = "_test_preview_galaxy_constellation_3d"
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(mod_name, None)
    return mod


def test_topic_z_and_node_z_k4_k8_bounds_determinism_and_2d_invariance() -> None:
    for true_k, per_cluster, seed in ((4, 10, 404), (8, 16, 808)):
        rng = np.random.default_rng(seed)
        dim = 64
        dirs = _orthonormal_basis(rng, true_k, dim)

        nodes: dict[str, dict[str, Any]] = {}
        vectors: dict[str, bytes] = {}
        edges: list[dict[str, Any]] = []

        for c_idx, direction in enumerate(dirs):
            for j in range(per_cluster):
                fid = f"fact:c{c_idx}_{j:02d}"
                nodes[fid] = _make_node(
                    fid,
                    label=f"SECRET_TOPIC_{c_idx}_{j}",
                    text=f"PRIVATE_FACT_BODY_{c_idx}_{j}",
                    entities=(f"Hub{c_idx}",),
                )
                vectors[fid] = _packed_unit(direction + 0.04 * rng.normal(size=dim))
            ev_id = f"event:e{c_idx}"
            nodes[ev_id] = _make_node(
                ev_id,
                label=f"SECRET_TURN_{c_idx}",
                text=f"RAW_TURN_TEXT_{c_idx}",
            )
            vectors[ev_id] = _packed_unit(direction + 0.03 * rng.normal(size=dim))

        # Inactive fact, doc, non-vector entity/conversation, and non-Zone-2 nodes
        nodes["fact:old_0"] = _make_node("fact:old_0", is_active=False)
        vectors["fact:old_0"] = _packed_unit(dirs[0] + 0.02 * rng.normal(size=dim))
        nodes["notebook:nb_0"] = _make_node("notebook:nb_0")
        vectors["notebook:nb_0"] = _packed_unit(dirs[1] + 0.02 * rng.normal(size=dim))
        nodes["entity:hub0"] = _make_node("entity:hub0")
        edges.append({"source": "fact:c0_00", "target": "entity:hub0", "kind": "has_entity"})
        nodes["conversation:conv0"] = _make_node("conversation:conv0")
        nodes["session:z1"] = _make_node("session:z1", zone=1)
        vectors["session:z1"] = _packed_unit(dirs[0])
        nodes["workspace:z3"] = _make_node("workspace:z3", zone=3)
        vectors["workspace:z3"] = _packed_unit(dirs[1])

        fitted = fit_topic_model(nodes, vectors)
        first = build_topic_map(nodes, edges, vectors)
        second = build_topic_map(
            dict(reversed(nodes.items())),
            edges[::-1],
            dict(reversed(vectors.items())),
        )
        reused = build_topic_map(nodes, edges, vectors, fitted=fitted)

        assert first == second == reused
        assert first["group_count"] == true_k

        # 2D invariance: strict 2-element pairs
        assert len(first["topic_coords"]) == true_k
        assert all(_is_four_decimal_pair(pt) for pt in first["topic_coords"])
        expected_vec_keys = {k for k in vectors if nodes[k]["zone"] == 2}
        assert set(first["node_coords"]) == expected_vec_keys
        assert all(_is_four_decimal_pair(pt) for pt in first["node_coords"].values())

        # Centroid 3rd SVD axis & symmetrically scaled topic_z in [-0.92, 0.92]
        assert fitted.z_axis is not None
        assert fitted.z_axis.shape == (dim,)
        assert abs(float(np.linalg.norm(fitted.z_axis)) - 1.0) < 1e-6
        for b_vec in fitted.initial_basis:
            assert abs(float(fitted.z_axis @ b_vec)) < 1e-6

        topic_z = first["topic_z"]
        assert isinstance(topic_z, list) and len(topic_z) == true_k
        assert all(_is_four_decimal_scalar(v, lo=-0.92, hi=0.92) for v in topic_z)
        assert abs(max(abs(v) for v in topic_z) - 0.92) < 1e-4
        assert fitted.topic_z == topic_z

        # node_z coverage, bounds, and 4-decimal rounding
        node_z = first["node_z"]
        assert isinstance(node_z, dict)
        assert set(node_z) == expected_vec_keys
        assert "entity:hub0" not in node_z
        assert "conversation:conv0" not in node_z
        assert "session:z1" not in node_z
        assert "workspace:z3" not in node_z
        assert all(_is_four_decimal_scalar(v) for v in node_z.values())

        # Semantic Z cohesion: facts in the highest-Z topic sit far above lowest-Z topic
        hi_tid = int(np.argmax(topic_z))
        lo_tid = int(np.argmin(topic_z))
        hi_facts = [
            k
            for k in expected_vec_keys
            if k.startswith("fact:c") and first["by_node"][k] == [hi_tid]
        ]
        lo_facts = [
            k
            for k in expected_vec_keys
            if k.startswith("fact:c") and first["by_node"][k] == [lo_tid]
        ]
        assert hi_facts and lo_facts
        hi_mean_z = float(np.mean([node_z[k] for k in hi_facts]))
        lo_mean_z = float(np.mean([node_z[k] for k in lo_facts]))
        assert hi_mean_z > 0.35
        assert lo_mean_z < -0.35
        assert hi_mean_z - lo_mean_z > 0.8

        # Zero raw vector / private text leakage
        serialized = json.dumps(first)
        for forbidden in ("SECRET_", "PRIVATE_", "RAW_TURN", "embedding"):
            assert forbidden not in serialized


def test_k0_k1_k2_k3_coplanar_and_large_streaming_residual_z_axis() -> None:
    # 1. k = 0 empty vectors keeps exact backward-compatible minimal dict
    empty = build_topic_map({"fact:a": _make_node("fact:a")}, [], {})
    assert empty == {
        "version": 1,
        "group_count": 0,
        "secondary_ratio": SECOND_RATIO,
        "by_node": {},
    }
    empty_fit = fit_topic_model({"fact:a": _make_node("fact:a")}, {})
    assert empty_fit.group_count == 0
    assert empty_fit.topic_z == []
    assert empty_fit.z_axis is None

    # 2. k = 1 identical vectors -> topic_z=[0.0], node_z=0.0, finite & valid
    nodes_k1 = {f"fact:one_{i}": _make_node(f"fact:one_{i}") for i in range(4)}
    vecs_k1 = {f"fact:one_{i}": pack_semantic_vector([1.0, 0.0, 0.0, 0.0]) for i in range(4)}
    res_k1 = build_topic_map(nodes_k1, [], vecs_k1)
    assert res_k1["group_count"] == 1
    assert res_k1["topic_coords"] == [[0.0, 0.0]]
    assert res_k1["topic_z"] == [0.0]
    assert set(res_k1["node_z"]) == set(nodes_k1)
    assert all(v == 0.0 for v in res_k1["node_z"].values())

    # 2b. k = 1 with genuine 3D semantic spread among non-active/doc vectors -> residual z_axis!
    rng_k1 = np.random.default_rng(101)
    dim_k1 = 16
    nodes_k1_spread = dict(nodes_k1)
    vecs_k1_spread = {f"fact:one_{i}": _packed_unit(np.eye(dim_k1)[0]) for i in range(4)}
    for j in range(6):
        nid = f"note:doc_{j}"
        nodes_k1_spread[nid] = _make_node(nid)
        vecs_k1_spread[nid] = _packed_unit(
            0.4 * np.eye(dim_k1)[0] + 0.6 * rng_k1.normal(size=dim_k1)
        )
    res_k1_spread = build_topic_map(nodes_k1_spread, [], vecs_k1_spread)
    assert res_k1_spread["group_count"] == 1
    assert res_k1_spread["topic_z"] == [0.0]
    doc_zs = [res_k1_spread["node_z"][f"note:doc_{j}"] for j in range(6)]
    assert all(_is_four_decimal_scalar(v) for v in doc_zs)
    assert max(abs(v) for v in doc_zs) > 0.1

    # 3. k = 2 with 3D intra-cluster spread -> topic_z=[0.0, 0.0], genuine residual Z thickness!
    rng_k2 = np.random.default_rng(202)
    dim_k2 = 32
    o0, o1, o2, o3 = _orthonormal_basis(rng_k2, 4, dim_k2)
    nodes_k2: dict[str, dict[str, Any]] = {}
    vecs_k2: dict[str, bytes] = {}
    for i in range(8):
        sign_y = 1.0 if i % 2 == 0 else -1.0
        sign_z = 1.0 if (i // 2) % 2 == 0 else -1.0
        nodes_k2[f"fact:a{i}"] = _make_node(f"fact:a{i}")
        vecs_k2[f"fact:a{i}"] = _packed_unit(o0 + 0.14 * sign_y * o2 + 0.11 * sign_z * o3)
        nodes_k2[f"fact:b{i}"] = _make_node(f"fact:b{i}")
        vecs_k2[f"fact:b{i}"] = _packed_unit(o1 + 0.14 * sign_y * o2 + 0.11 * sign_z * o3)
    fit_k2 = fit_topic_model(nodes_k2, vecs_k2)
    res_k2 = build_topic_map(nodes_k2, [], vecs_k2, fitted=fit_k2)
    assert res_k2["group_count"] == 2
    assert res_k2["topic_z"] == [0.0, 0.0]
    assert fit_k2.z_axis is None
    assert all(_is_four_decimal_pair(pt) for pt in res_k2["topic_coords"])
    assert all(_is_four_decimal_scalar(v) for v in res_k2["node_z"].values())
    k2_vals = list(res_k2["node_z"].values())
    assert max(k2_vals) > 0.15 and min(k2_vals) < -0.15

    # Verify residual z_axis is unit-norm and strictly orthogonal to basis_2d
    all_k2_ids = sorted(vecs_k2)
    from hakimi_memory.vault import semantic_blob_to_numpy

    mat_k2 = {k: semantic_blob_to_numpy(vecs_k2[k]) for k in all_k2_ids}

    def rows_k2(ids: list[str]) -> np.ndarray:
        arr = np.stack([mat_k2[k] for k in ids]).astype("float64")
        return arr / np.maximum(1e-9, np.linalg.norm(arr, axis=1, keepdims=True))

    assert fit_k2.mean is not None and fit_k2.centers is not None
    c_mean_k2 = fit_k2.centers.mean(axis=0, keepdims=True)
    b2_k2 = _complete_basis_2d(
        all_k2_ids,
        set(),
        rows_k2,
        fit_k2.mean,
        fit_k2.mean,
        False,
        c_mean_k2,
        list(fit_k2.initial_basis),
    )
    z_res_k2 = _complete_z_axis(
        all_k2_ids, set(), rows_k2, fit_k2.mean, fit_k2.mean, False, c_mean_k2, b2_k2, None
    )
    assert abs(float(np.linalg.norm(z_res_k2)) - 1.0) < 1e-6
    assert abs(float(z_res_k2 @ b2_k2[0])) < 1e-6
    assert abs(float(z_res_k2 @ b2_k2[1])) < 1e-6

    # 4. k = 3 (coplanar centroids s[2] ~ 0) gets genuine residual 3D thickness
    rng_k3 = np.random.default_rng(303)
    dirs_k3 = _orthonormal_basis(rng_k3, 4, 24)
    nodes_k3: dict[str, dict[str, Any]] = {}
    vecs_k3: dict[str, bytes] = {}
    z_offsets_k3 = np.linspace(-0.09, 0.09, 8)
    for c_idx in range(3):
        for j in range(8):
            fid = f"fact:t3_{c_idx}_{j}"
            nodes_k3[fid] = _make_node(fid)
            vecs_k3[fid] = _packed_unit(
                dirs_k3[c_idx] + float(z_offsets_k3[j]) * dirs_k3[3] + 0.02 * rng_k3.normal(size=24)
            )
    res_k3 = build_topic_map(nodes_k3, [], vecs_k3)
    assert res_k3["group_count"] == 3
    assert res_k3["topic_z"] == [0.0, 0.0, 0.0]
    k3_vals = list(res_k3["node_z"].values())
    assert all(_is_four_decimal_scalar(v) for v in k3_vals)
    assert max(k3_vals) > 0.15 and min(k3_vals) < -0.15

    # 5. Degenerate coplanar k=4 centroids in R^2 plane + out-of-plane node spread -> clean fallback
    nodes_cp: dict[str, dict[str, Any]] = {}
    vecs_cp: dict[str, bytes] = {}
    angles = (0.0, math.pi / 2.0, math.pi, 3.0 * math.pi / 2.0)
    z_offsets_cp = np.linspace(-0.06, 0.06, 8)
    for c_idx, ang in enumerate(angles):
        base = np.array([math.cos(ang), math.sin(ang), 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
        for j in range(8):
            fid = f"fact:cp_{c_idx}_{j}"
            nodes_cp[fid] = _make_node(fid)
            z_eps = float(z_offsets_cp[j])
            vecs_cp[fid] = _packed_unit(base + np.array([0.0, 0.0, z_eps, 0.0, 0.0, 0.0]))
    res_cp = build_topic_map(nodes_cp, [], vecs_cp)
    assert res_cp["group_count"] == 4
    assert res_cp["topic_z"] == [0.0, 0.0, 0.0, 0.0]
    assert all(_is_four_decimal_scalar(v) for v in res_cp["node_z"].values())
    cp_vals = list(res_cp["node_z"].values())
    assert max(cp_vals) > 0.15 and min(cp_vals) < -0.15

    # 6. Streaming block path (> _BLOCK_SIZE=512) for residual z_axis
    rng_big = np.random.default_rng(513)
    dim_big = 16
    b0, b1 = _orthonormal_basis(rng_big, 2, dim_big)
    nodes_big: dict[str, dict[str, Any]] = {}
    vecs_big: dict[str, bytes] = {}
    for i in range(530):
        fid = f"fact:big_{i:04d}"
        nodes_big[fid] = _make_node(fid)
        base = b0 if i < 265 else b1
        vecs_big[fid] = _packed_unit(base + 0.07 * rng_big.normal(size=dim_big))
    res_big_a = build_topic_map(nodes_big, [], vecs_big)
    res_big_b = build_topic_map(
        dict(reversed(nodes_big.items())), [], dict(reversed(vecs_big.items()))
    )
    assert res_big_a == res_big_b
    assert res_big_a["group_count"] == 2
    assert res_big_a["topic_z"] == [0.0, 0.0]
    big_vals = list(res_big_a["node_z"].values())
    assert all(_is_four_decimal_scalar(v) for v in big_vals)
    assert max(big_vals) > 0.15 and min(big_vals) < -0.15


def test_fitted_topic_model_legacy_constructor_and_tier_reuse_parity() -> None:
    for true_k, seed in ((2, 122), (4, 144)):
        rng = np.random.default_rng(seed)
        dim = 32
        dirs = _orthonormal_basis(rng, true_k + 2, dim)

        core_nodes: dict[str, dict[str, Any]] = {}
        core_vectors: dict[str, bytes] = {}
        for c_idx in range(true_k):
            for j in range(8):
                fid = f"fact:p{c_idx}_{j}"
                core_nodes[fid] = _make_node(fid)
                core_vectors[fid] = _packed_unit(
                    dirs[c_idx]
                    + 0.09 * rng.normal(size=dim)
                    + 0.06 * (1.0 if j % 2 == 0 else -1.0) * dirs[true_k]
                )
        core_nodes["fact:old_shared"] = _make_node("fact:old_shared", is_active=False)
        core_vectors["fact:old_shared"] = _packed_unit(dirs[0] + 0.04 * dirs[true_k])
        core_nodes["notebook:nb_shared"] = _make_node("notebook:nb_shared")
        core_vectors["notebook:nb_shared"] = _packed_unit(dirs[1] + 0.04 * dirs[true_k])

        core_map = build_topic_map(core_nodes, [], core_vectors)
        fitted = fit_topic_model(core_nodes, core_vectors)

        # Legacy 10-arg positional FittedTopicModel constructor (no topic_z / z_axis passed)
        legacy_fitted = FittedTopicModel(
            fitted.dim,
            fitted.fact_keys,
            fitted.mean,
            fitted.labels,
            fitted.centers,
            fitted.group_count,
            fitted.topic_pts,
            fitted.initial_basis,
            fitted.topic_affinity,
            fitted.topic_coords,
        )
        assert legacy_fitted.topic_z == []
        assert legacy_fitted.z_axis is None

        # Full adds 40 high-variance events along an orthogonal direction
        full_nodes = dict(core_nodes)
        full_vectors = dict(core_vectors)
        for idx in range(40):
            eid = f"event:ev_{idx:02d}"
            full_nodes[eid] = _make_node(eid)
            full_vectors[eid] = _packed_unit(dirs[true_k + 1] * 1.4 + 0.35 * rng.normal(size=dim))

        full_fresh = build_topic_map(full_nodes, [], full_vectors)
        full_reused = build_topic_map(full_nodes, [], full_vectors, fitted=fitted)
        full_legacy = build_topic_map(full_nodes, [], full_vectors, fitted=legacy_fitted)

        assert full_fresh == full_reused == full_legacy
        assert full_fresh["topic_z"] == core_map["topic_z"]
        assert full_fresh["topic_coords"] == core_map["topic_coords"]
        for key in core_vectors:
            assert full_fresh["node_coords"][key] == core_map["node_coords"][key]
            assert full_fresh["node_z"][key] == core_map["node_z"][key]


def test_slice_galaxy_and_preview_helpers_preserve_topic_z_and_strip_events() -> None:
    preview_mod = _load_preview_module()

    full_payload: dict[str, Any] = {
        "generated_at": "2026-12-21T10:00:00Z",
        "health_score": 95,
        "health_status": "healthy",
        "summary_counts": {"total_checks": 5},
        "time_range": {"min_ts": BASE_TS, "max_ts": BASE_TS + 100.0, "now_ts": BASE_TS + 100.0},
        "counts": {"nodes": 5, "edges": 2, "by_kind": {"fact": 2, "notebook": 1, "event": 2}},
        "nodes": [
            {"id": "fact:f0", "raw_id": "f0", "kind": "fact", "zone": 2, "meta": {}},
            {"id": "fact:f1", "raw_id": "f1", "kind": "fact", "zone": 2, "meta": {}},
            {"id": "notebook:nb0", "raw_id": "nb0", "kind": "notebook", "zone": 2, "meta": {}},
            {
                "id": "event:e0",
                "raw_id": "e0",
                "kind": "event",
                "zone": 2,
                "created_at": BASE_TS,
                "meta": {},
            },
            {
                "id": "event:e1",
                "raw_id": "e1",
                "kind": "event",
                "zone": 2,
                "created_at": BASE_TS + 5,
                "meta": {},
            },
        ],
        "edges": [],
        "conversations": [],
        "truncated": {},
        "topic_map": {
            "version": 1,
            "group_count": 4,
            "secondary_ratio": SECOND_RATIO,
            "topic_affinity": [
                [1.0, 0.1, 0.1, 0.1],
                [0.1, 1.0, 0.1, 0.1],
                [0.1, 0.1, 1.0, 0.1],
                [0.1, 0.1, 0.1, 1.0],
            ],
            "topic_coords": [[0.8, 0.0], [0.0, 0.8], [-0.8, 0.0], [0.0, -0.8]],
            "topic_z": [0.92, -0.92, 0.31, -0.31],
            "by_node": {
                "fact:f0": [0],
                "fact:f1": [1],
                "notebook:nb0": [2],
                "event:e0": [0],
                "event:e1": [1],
            },
            "node_coords": {
                "fact:f0": [0.75, 0.05],
                "fact:f1": [0.02, 0.77],
                "notebook:nb0": [-0.71, 0.03],
                "event:e0": [0.71, 0.01],
                "event:e1": [0.04, 0.73],
            },
            "node_z": {
                "fact:f0": 0.8812,
                "fact:f1": -0.8745,
                "notebook:nb0": 0.295,
                "event:e0": 0.8123,
                "event:e1": -0.7991,
            },
        },
    }
    snapshot_before = copy.deepcopy(full_payload)

    diag_galaxy = _slice_galaxy_from_full(full_payload)
    prev_galaxy = preview_mod._slice_galaxy_from_full_payload(full_payload)
    prev_core = preview_mod._slice_core_from_full_payload(full_payload, include_checkup=False)

    # Full payload was never mutated in place
    assert full_payload == snapshot_before

    for sliced in (diag_galaxy, prev_galaxy, prev_core):
        tm = sliced["topic_map"]
        assert tm["topic_z"] == [0.92, -0.92, 0.31, -0.31]
        assert tm["topic_z"] is not full_payload["topic_map"]["topic_z"]
        assert tm["node_z"] == {
            "fact:f0": 0.8812,
            "fact:f1": -0.8745,
            "notebook:nb0": 0.295,
        }
        assert all(not k.startswith("event:") for k in tm["node_z"])
        assert set(tm["node_z"]) == set(tm["node_coords"])

    # Mutating sliced copies never leaks back into source
    diag_galaxy["topic_map"]["topic_z"].append(0.5)
    diag_galaxy["topic_map"]["node_z"]["fact:f0"] = -1.0
    assert full_payload == snapshot_before


def test_end_to_end_diagnostics_core_galaxy_full_z_parity_and_zone2_purity(
    tmp_path: Path, vault_key: str
) -> None:
    settings = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        inspector_enabled=True,
        inspector_token="test-token-3d-z",
        background_workers_enabled=False,
        sqlite_durable=False,
        local_export_dir=tmp_path / "exports",
        local_backup_dir=tmp_path / "backups",
    )
    router = LLMRouter(
        settings,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(settings, embedder=FakeEmbedder(), llm_router=router)
    svc.initialize()
    diag = MemoryDiagnostics(svc)

    rng = np.random.default_rng(20261221)
    dim = 16
    dirs = _orthonormal_basis(rng, 5, dim)

    # Seed 4 distinct Zone-2 topics (4 facts each => group_count == 4, s[2] > 1e-9)
    fact_nids: list[str] = []
    for c_idx in range(4):
        for j in range(4):
            res = svc.owner.record_fact(
                source="antigravity_mac",
                category="architecture",
                topic=f"三维语义主题 {c_idx}-{j}",
                text=f"验证 3D 语义 Z 轴的测试事实 {c_idx}-{j}。",
                embedding=_packed_unit(dirs[c_idx] + 0.03 * rng.normal(size=dim)),
                now=BASE_TS + c_idx * 10 + j,
            )
            fact_nids.append(f"fact:{res['id']}")

    # Seed events with semantic vectors
    svc.owner.ingest_events(
        [
            {
                "event_id": f"ev_3d_{i}",
                "dedupe_key": f"ev-3d-{i}",
                "source_client": "antigravity_mac",
                "conversation_id": "conv-3d-main",
                "user_text": f"3D 星图原话提问 {i}",
                "assistant_text": f"3D 星图原话回复 {i}",
                "timestamp_utc": BASE_TS + 100 + i,
                "embedding": _packed_unit(dirs[i % 4] + 0.05 * dirs[4]),
            }
            for i in range(6)
        ]
    )

    # Baseline full topic_map before Self / Zone K exist
    g_before = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, tier="full", refresh=True, now=BASE_TS + 200
    )
    tm_before = copy.deepcopy(g_before["topic_map"])
    assert tm_before["group_count"] == 4
    assert len(tm_before["topic_z"]) == 4
    assert max(abs(v) for v in tm_before["topic_z"]) == 0.92

    # Add Self fact and Zone K doc -> MUST NEVER pollute Zone-2 topic_map / topic_z / node_z!
    svc.self_store.record_experience(
        source="minecraft",
        topic="自身独立经历",
        text="不应进入 Zone-2 主题聚类与 Z 轴。",
        visibility_tier="self_personal",
        embedding=_packed_unit(dirs[4]),
        now=BASE_TS + 150,
    )
    svc.knowledge.upsert_document_with_chunks(
        title="外环知识卡",
        summary="Zone K 不应污染 Zone-2 主题聚类。",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        chunks=[{"modality": "text", "text": "知识切片", "vector": _packed_unit(dirs[4])}],
        now=BASE_TS + 155,
    )

    g_core = diag.build_constellation_graph(
        include_topics=True,
        include_knowledge=True,
        tier="core",
        include_checkup=False,
        refresh=True,
        now=BASE_TS + 200,
    )
    g_galaxy = diag.build_constellation_graph(
        include_topics=True,
        include_knowledge=True,
        tier="galaxy",
        include_checkup=False,
        refresh=False,
        now=BASE_TS + 200,
    )
    g_full = diag.build_constellation_graph(
        include_topics=True,
        include_knowledge=True,
        tier="full",
        include_checkup=False,
        refresh=False,
        now=BASE_TS + 200,
    )

    # Zone-2 purity invariant holds byte-for-byte
    assert g_full["topic_map"] == tm_before

    # Core vs Galaxy vs Full exact parity for topic_z and all shared facts' node_z
    assert (
        g_core["topic_map"]["topic_z"]
        == g_galaxy["topic_map"]["topic_z"]
        == g_full["topic_map"]["topic_z"]
    )
    for fnid in fact_nids:
        assert (
            g_core["topic_map"]["node_z"][fnid]
            == g_galaxy["topic_map"]["node_z"][fnid]
            == g_full["topic_map"]["node_z"][fnid]
        )

    # Deferred events appear in full only; Self/Zone K NEVER appear in any tier's node_z
    assert any(k.startswith("event:") for k in g_full["topic_map"]["node_z"])
    for tier_graph in (g_core, g_galaxy):
        nz = tier_graph["topic_map"]["node_z"]
        assert all(not k.startswith("event:") for k in nz)
    for tier_graph in (g_core, g_galaxy, g_full):
        nz = tier_graph["topic_map"]["node_z"]
        assert all(not k.startswith(("self:", "knowledge:")) for k in nz)
        assert set(nz) == set(tier_graph["topic_map"]["node_coords"])
