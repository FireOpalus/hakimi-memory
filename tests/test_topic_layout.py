"""Offline evaluation must not use citations for placement or emit evidence text."""

import json
from contextlib import closing

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hakimi_memory import topic_layout
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.topic_layout import build_topic_map, rank_turns, unit
from hakimi_memory.vault import pack_semantic_vector
from scripts.evaluate_topic_layout import centered, from_backup

from .conftest import ADMIN_TOKEN, OWNER_TOKEN, SESSION_TOKEN, WORLD_TOKEN, auth_header


def test_topic_trial_counts_cross_references_without_training_on_them(service, tmp_path):
    owner = service.owner
    vectors = [pack_semantic_vector(v) for v in ([1, 0, 0], [0, 1, 0], [0, 0, 1])]
    for i, vector in enumerate(vectors):
        owner.ingest_event(
            event_id=f"fixture-{i}",
            source_client="antigravity_mac",
            conversation_id=f"thread-{i}",
            user_text=f"PRIVATE_USER_{i}",
            assistant_text=f"PRIVATE_REPLY_{i}",
            embedding=vector,
            timestamp_utc=100 + 10 * i,
        )
    for i, vector in enumerate(vectors):
        owner.record_fact(
            source="fixture",
            topic=f"PRIVATE_TOPIC_{i}",
            text=f"PRIVATE_CLAIM_{i}",
            evidence_event_ids=[f"fixture-{i}", f"fixture-{(i + 1) % 3}"],
            embedding=vector,
        )
    backup, _ = service.exporter._vacuum_snapshot_and_encrypt(tmp_path / "archives")
    with closing(owner._connect(readonly=True)) as db:
        before = list(db.iterdump())
    report = from_backup(backup, service.s, 3, 0.55, None)
    assert report["citations"] == 6 and report["cited_events"] == 3
    assert report["sizes"] == [1, 1, 1] and report["sessions"] == 3
    for mode in ("session", "local", "adaptive"):
        result = report["modes"][mode]
        assert result["same"] == 3 and result["average_facts"] == 1
        assert sum(n for _, _, n in result["cross"]) == 3
    assert report["modes"]["two"]["average_facts"] == 2
    assert all(term not in json.dumps(report) for term in ["PRIVATE", "fixture-", "thread-"])
    with closing(owner._connect(readonly=True)) as db:
        assert before == list(db.iterdump())


def test_topic_trial_refuses_missing_or_mixed_vectors():
    one = pack_semantic_vector([1, 0, 0])
    for other in (None, pack_semantic_vector([0, 1])):
        with pytest.raises(ValueError, match="compatible_semantic_vectors"):
            centered([(None, one), (None, other)])


def _graph_fixture():
    nodes = {}
    vectors = {}
    edges = []

    def add(key, vector=None, *, enabled=True, words=(), **extra):
        kind = key.split(":")[0]
        nodes[key] = {
            "id": key,
            "kind": kind,
            "zone": 2,
            "is_active": enabled,
            "entities": list(words),
            "meta": {},
            "label": "test",
            "text": "",
            **extra,
        }
        if vector:
            vectors[key] = pack_semantic_vector(vector)

    def link(a, b, kind):
        edges.append({"source": a, "target": b, "kind": kind})

    for i, (vector, term) in enumerate([([1, 0, 0], "Quartz"), ([0, 1, 0], "Cobalt")]):
        for j in range(3):
            add(f"fact:{i}{j}", vector, words=(term, "Shared"))
        add(f"event:{i}", vector, meta={"conversation_key": "c"})
        link(f"fact:{i}0", "entity:shared", "has_entity")
    add("entity:shared")
    add("event:earlier", [0, 1, 0], meta={"conversation_key": "c", "reply_to": "0"})
    link("event:0", "event:earlier", "reply_version")
    add("conversation:c")
    add("session:private", [1, 0, 0], zone=1)
    add("workspace:hidden", [0, 1, 0], zone=3)
    add("note:tag")
    link("note:tag", "fact:00", "tag_affinity")
    add("notebook:project", text="使用 QUARTZ。")
    add("note:similar", text="动手做 SuperQuartz 或 2Quartz。")
    add("note:common", text="Shared")
    add("episode:s")
    link("episode:s", "event:1", "evidence")
    return nodes, edges, vectors


def test_topics_attach_real_nodes_without_learning_from_citations():
    nodes, edges, vectors = _graph_fixture()
    before = json.dumps([nodes, edges])
    data = build_topic_map(nodes, edges, vectors)
    assert before == json.dumps([nodes, edges])
    ids = data["by_node"]
    a, b = ids["fact:00"], ids["fact:10"]
    assert a != b and len(a) == len(b) == 1
    assert ids["event:0"] == ids["note:tag"] == ids["notebook:project"] == a
    assert ids["event:1"] == ids["episode:s"] == ids["event:earlier"] == b
    assert set(ids["conversation:c"]) == set(ids["entity:shared"]) == set(a + b)
    assert ids["conversation:c"][0] == min(a + b)  # older versions do not cast extra votes
    assert set(ids).isdisjoint(
        {"session:private", "workspace:hidden", "note:similar", "note:common"}
    )
    edges.append({"kind": "evidence", "source": "fact:10", "target": "event:0"})
    assert build_topic_map(nodes, edges, vectors) == data
    assert (
        build_topic_map(dict(reversed(nodes.items())), edges[::-1], dict(reversed(vectors.items())))
        == data
    )


def test_topic_projection_handles_partial_windows_and_missing_vectors():
    nodes, edges, vectors = _graph_fixture()
    assert build_topic_map(nodes, edges, {})["group_count"] == 0
    vectors["fact:11"] = pack_semantic_vector([0, 0, 0])
    vectors["fact:12"] = pack_semantic_vector([1, 0])
    vectors["event:0"] = b"malformed"
    vectors["event:1"] = pack_semantic_vector([1, 1])
    vectors["event:hidden"] = pack_semantic_vector([1, 0, 0])
    edges.append({"kind": "evidence", "source": "fact:00", "target": "event:0"})
    data = build_topic_map(nodes, edges, vectors)
    ids = data["by_node"]
    assert ids["event:0"] == ids["fact:00"]
    assert set(ids).isdisjoint({"event:1", "event:hidden", "fact:11", "fact:12"})
    assert data["group_count"] == 2
    for k, n in nodes.items():
        if k.startswith("fact:1"):
            n["is_active"] = False
    data = build_topic_map(nodes, edges, vectors)
    assert data["group_count"] == 1
    assert "fact:10" not in data["by_node"]
    assert "event:earlier" not in data["by_node"]


def test_topic_context_only_uses_confirmed_neighbors_and_no_second_hop():
    scores = np.array(
        [[1.0, 0.0, 0.0], [0.10, 0.20, 0.0], [0.0, 0.03, 0.16], [1.0, 0.55, 0.3], [1.0, 0.549, 0.2]]
    )
    initial = scores.copy()
    first, second, both = rank_turns(scores, [(0, 1), (1, 2)], 0.55)
    # Row 1 borrows row 0, row 2 must never borrow row 0 through row 1.
    assert first.tolist() == [0, 0, 2, 0, 0]
    assert second[3] == 1 and both[3] and not both[4]
    assert np.array_equal(initial, scores)
    assert rank_turns(scores, [(1, 2)], 0.55)[0][1] == 1


def test_event_score_blocks_use_one_archive_mean_and_handle_identical_rows(monkeypatch):
    monkeypatch.setattr(topic_layout, "_BLOCK_SIZE", 5)
    rng = np.random.default_rng(42)
    centers = unit(rng.normal(size=(4, 23)))
    fact_mean = centers.mean(axis=0, keepdims=True)
    x = unit(rng.normal(size=(17, 23)))

    def rows(ids):
        assert len(ids) <= 5
        return x[ids]

    result = topic_layout._event_scores(list(range(len(x))), rows, centers, fact_mean)
    np.testing.assert_allclose(result, unit(x - x.mean(axis=0)) @ centers.T)
    x[:] = x[0]
    result = topic_layout._event_scores(list(range(len(x))), rows, centers, fact_mean)
    np.testing.assert_allclose(result, unit(x - fact_mean) @ centers.T)


def test_topic_api_is_opt_in_scoped_and_readonly(service, monkeypatch):
    service.s.inspector_token = SecretStr("isolated-inspector-123456")
    owner = service.owner
    for i in range(6):
        vector = pack_semantic_vector([1, i % 2, 0])
        owner.ingest_event(
            event_id=f"e{i}",
            user_text=f"private-turn-{i}",
            assistant_text=f"private-answer-{i}",
            embedding=vector,
            timestamp_utc=i + 10,
        )
        owner.record_fact(
            fact_id=f"f{i}",
            source="unit",
            topic=f"private-topic-{i}",
            text=f"own-claim-{i}",
            evidence_event_ids=[f"e{i}"],
            embedding=vector,
        )
    monkeypatch.setattr(
        service.sessions,
        "list_sessions",
        lambda **_: [
            {"scope": "home:group:private", "epoch": 1, "version": 1, "dual_entries_count": 2}
        ],
    )

    def reject(*a, **kw):
        pytest.fail("topic generation must not call a provider")

    monkeypatch.setattr(service.embedder, "embed_one", reject)
    monkeypatch.setattr(service.llm_router, "generate_json", reject)
    url = "/api/graph/constellation"
    with TestClient(create_inspector_app(service.s, service=service)) as client:
        params = {"compact_events": True, "include_topics": True, "max_facts": 4, "max_events": 3}
        for token in [OWNER_TOKEN, SESSION_TOKEN, WORLD_TOKEN, ADMIN_TOKEN]:
            assert client.get(url, headers=auth_header(token), params=params).status_code in (
                401,
                403,
            )
        client.headers.update(auth_header(service.s.effective_inspector_token))
        with closing(owner._connect(readonly=True)) as db:
            before = list(db.iterdump())
        result = client.get(url, params=params).raise_for_status()
        assert result.headers["cache-control"] == "no-store"
        graph = result.json()
        extra = graph.pop("topic_map")
        assert extra["group_count"] == 2 and extra["secondary_ratio"] == 0.55
        assert all(
            k not in json.dumps(extra) for k in ("private", "owner", "answer", "claim", "embedding")
        )
        assert set(extra["by_node"]) == {n["id"] for n in graph["nodes"] if n["zone"] == 2}
        assert all(
            type(i) is int and 0 <= i < 2 for groups in extra["by_node"].values() for i in groups
        )
        assert graph["truncated"]["facts"] and graph["truncated"]["events"]
        assert graph["counts"]["by_kind"] == {"fact": 4, "event": 3, "session": 1}
        assert all("dialogue" not in n["meta"] for n in graph["nodes"])
        params.pop("include_topics")
        plain = client.get(url, params=params).raise_for_status().json()
        assert "topic_map" not in plain
        assert plain["edges"] == graph["edges"] and plain["counts"] == graph["counts"]
        for n, m in zip(plain["nodes"], graph["nodes"], strict=True):
            if n["kind"] == "session":
                for row in [n, m]:
                    row.pop("updated_at")
                    row.pop("created_at")
            assert n == m
        with closing(owner._connect(readonly=True)) as db:
            assert before == list(db.iterdump())
