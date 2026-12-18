"""Tests for 3-tier progressive constellation loading and read-only preview proxy caching."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.vault import pack_semantic_vector

from .conftest import PINNED_SCOPE, auth_header
from .test_inspector_and_diagnostics import BASE_TS, INSPECTOR_TOKEN, _make_service, _make_settings

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from preview_galaxy_constellation import create_proxy_app  # noqa: E402

GRAPH = "/api/graph/constellation"


def _seed_progressive_db(tmp_path: Path, vault_key: str, *, episodes_enabled: bool = False):
    s = _make_settings(tmp_path, vault_key)
    s.conversation_summary_turns = 60 if episodes_enabled else 0
    svc = _make_service(s)
    owner = svc.owner
    seed_ts = time.time() - 3600.0

    owner.ingest_events(
        [
            {
                "event_id": f"ev{i}",
                "dedupe_key": f"turn-{i}",
                "user_text": f"测试原话提问 {i}",
                "assistant_text": f"测试原话回复 {i}",
                "timestamp_utc": seed_ts + i * 10,
            }
            for i in range(6)
        ]
    )

    if episodes_enabled:
        owner.save_episode(
            episode_id="ep1",
            batch_id="batch-1",
            period="2026-01",
            month="2026-01",
            start_ts=seed_ts,
            end_ts=seed_ts + 50,
            overview="阶段性情景摘要",
            bullets=["关键进展"],
            tags=["dx4600"],
            evidence_event_ids=["ev0", "ev1"],
            mode="test",
        )

    # Two orthogonal semantic clusters so build_topic_map produces >= 2 topics.
    v_alpha = [1.0, 0.0, 0.0, 0.0]
    v_beta = [0.0, 1.0, 0.0, 0.0]
    for i in range(3):
        owner.record_fact(
            fact_id=f"fa{i}",
            source="unit",
            topic=f"DX4600 架构 {i}",
            text=f"DX4600 加密存储与部署策略 {i}",
            tags=["dx4600"],
            entities=["DX4600", "BOISER"],
            evidence_event_ids=["ev0"],
            embedding=pack_semantic_vector([v_alpha[0], 0.02 * i, 0.0, 0.0]),
            now=seed_ts + 100 + i,
        )
    owner.record_fact(
        fact_id="fb_old",
        source="unit",
        topic="旧版渲染策略",
        text="旧版同心圆星图布局策略",
        tags=["galaxy"],
        entities=["GalaxyUI"],
        evidence_event_ids=["ev1"],
        embedding=pack_semantic_vector([0.0, 1.0, 0.02, 0.0]),
        now=seed_ts + 110,
    )
    owner.record_fact(
        fact_id="fb0",
        source="unit",
        topic="星系流形渲染",
        text="星系采用 2D 语义流形与渐进加载渲染",
        tags=["galaxy"],
        entities=["GalaxyUI", "BOISER"],
        supersede_id="fb_old",
        links=[{"dst_id": "fa0", "relation": "relates"}],
        evidence_event_ids=["ev2"],
        embedding=pack_semantic_vector(v_beta),
        now=seed_ts + 120,
    )
    owner.record_fact(
        fact_id="fb1",
        source="unit",
        topic="星系微闪动效",
        text="深色天文台模式支持克制微闪动效",
        tags=["galaxy"],
        entities=["GalaxyUI"],
        evidence_event_ids=["ev3"],
        embedding=pack_semantic_vector([0.0, 1.0, 0.0, 0.05]),
        now=seed_ts + 130,
    )

    owner.add_notebook_entry(
        section="pinned_contract",
        title="核心约定",
        content="保持只读预览与严格 CSP",
        tags=["dx4600"],
        pinned=True,
    )
    owner.upsert_note_doc(
        slug="galaxy-notes",
        category="architecture",
        title="星图设计手记",
        content="三层渐进式载入降低首屏等待。",
        tags=["galaxy"],
    )

    # Create a real Zone 1 session SQLite file so sessions_dir glob finds it without decryption.
    svc.sessions.record_chronicle(
        PINNED_SCOPE,
        topic="群聊共识",
        text="群聊测试消息",
        created_at=seed_ts + 200,
    )
    return s, svc


def test_constellation_tier_core_vs_full_and_include_checkup_skip(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, svc = _seed_progressive_db(tmp_path, vault_key, episodes_enabled=True)

    checkup_calls = 0
    orig_run_checkup = MemoryDiagnostics.run_checkup

    def _counting_checkup(self, *args, **kwargs):
        nonlocal checkup_calls
        checkup_calls += 1
        return orig_run_checkup(self, *args, **kwargs)

    monkeypatch.setattr(MemoryDiagnostics, "run_checkup", _counting_checkup)
    headers = auth_header(INSPECTOR_TOKEN)

    with TestClient(create_inspector_app(s, service=svc)) as client:
        # 1. Stage 1: tier=core, include_checkup=false -> skips checkup & events/episodes/sessions
        r_core = client.get(
            GRAPH,
            headers=headers,
            params={"tier": "core", "include_checkup": "false", "include_topics": "true"},
        )
        assert r_core.status_code == 200
        assert r_core.headers["cache-control"] == "no-store"
        core = r_core.json()

        assert checkup_calls == 0
        assert core["tier"] == "core"
        assert core["checkup_pending"] is True
        assert core["health_score"] is None
        assert core["health_status"] == "pending"
        assert core["summary_counts"] == {}
        assert core["duplicate_pairs"] == []
        assert core["conversations"] == []
        assert core["episode_threads"] == []
        assert core["dialogue_turns"] == []

        core_kinds = set(core["counts"]["by_kind"])
        assert core_kinds == {"fact", "entity", "notebook", "note"}
        assert all(
            n["kind"] not in {"event", "episode", "conversation", "session"} for n in core["nodes"]
        )
        # 6 events + 1 episode + 1 session sqlite3 file
        assert core["expected_node_count"] == len(core["nodes"]) + 6 + 1 + 1
        assert "topic_map" in core
        assert core["topic_map"]["group_count"] >= 2
        assert "fact:fa0" in core["topic_map"]["by_node"]
        assert "fact:fb0" in core["topic_map"]["by_node"]

        # 2. Stage 2: tier=full, include_checkup=false -> includes all layers, still skips checkup
        r_full_fast = client.get(
            GRAPH,
            headers=headers,
            params={
                "tier": "full",
                "include_checkup": "false",
                "include_topics": "true",
                "compact_events": "true",
            },
        )
        assert r_full_fast.status_code == 200
        full_fast = r_full_fast.json()

        assert checkup_calls == 0
        assert full_fast["tier"] == "full"
        assert full_fast["checkup_pending"] is True
        assert full_fast["health_score"] is None
        assert full_fast["health_status"] == "pending"
        assert full_fast["expected_node_count"] == len(full_fast["nodes"])
        assert {"fact", "entity", "notebook", "note", "event", "episode", "session"} <= set(
            full_fast["counts"]["by_kind"]
        )
        # Topic cluster geometry & core assignments stay identical across Stage 1 -> Stage 2!
        assert core["topic_map"]["topic_coords"] == full_fast["topic_map"]["topic_coords"]
        for n in core["nodes"]:
            if n["id"] in core["topic_map"]["by_node"]:
                assert (
                    core["topic_map"]["by_node"][n["id"]]
                    == full_fast["topic_map"]["by_node"][n["id"]]
                )

        # 3. Default backward-compatible call (tier=full, include_checkup=true)
        r_default = client.get(GRAPH, headers=headers)
        assert r_default.status_code == 200
        default_data = r_default.json()
        assert checkup_calls == 1
        assert default_data["tier"] == "full"
        assert default_data["checkup_pending"] is False
        assert isinstance(default_data["health_score"], int)
        assert 0 <= default_data["health_score"] <= 100
        assert default_data["health_status"] in {"healthy", "warn", "critical"}
        assert default_data["summary_counts"]["total_checks"] >= 1
        assert default_data["expected_node_count"] == len(default_data["nodes"])

        # 4. Core honors include_superseded=false and max_facts
        r_core_filtered = client.get(
            GRAPH,
            headers=headers,
            params={
                "tier": "core",
                "include_checkup": "false",
                "include_superseded": "false",
                "max_facts": 2,
            },
        )
        assert r_core_filtered.status_code == 200
        filtered = r_core_filtered.json()
        assert filtered["counts"]["by_kind"]["fact"] == 2
        assert filtered["truncated"]["facts"] is True
        assert all(n["raw_id"] != "fb_old" for n in filtered["nodes"] if n["kind"] == "fact")

        # 5. Validation preserved: max_*=0 and invalid tier still return HTTP 422
        assert client.get(GRAPH, headers=headers, params={"max_facts": 0}).status_code == 422
        assert client.get(GRAPH, headers=headers, params={"max_events": 0}).status_code == 422
        assert client.get(GRAPH, headers=headers, params={"tier": "bogus"}).status_code == 422


def _make_upstream_fixtures(total_facts: int = 215) -> dict[str, Any]:
    """Build synthetic upstream DX4600 payloads (facts across 2 pages + full constellation)."""
    facts_list: list[dict[str, Any]] = []
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    for i in range(total_facts):
        fid = f"f{i}"
        ent = "DX4600" if i % 2 == 0 else "GalaxyUI"
        sup = "f0" if i == 1 else None
        fact_rec = {
            "id": fid,
            "topic": f"核心主题 {i}",
            "text": f"语义事实正文 {i}",
            "category": "fact",
            "source": "antigravity_mac",
            "tags": ["dx4600" if i % 2 == 0 else "galaxy"],
            "entities": [ent],
            "heat": 8 if i < 5 else 3,
            "vector_kind": "semantic",
            "created_at": BASE_TS + i,
            "updated_at": BASE_TS + i,
            "valid_from": BASE_TS + i,
            "valid_until": None,
            "superseded_by": sup,
            "is_active": sup is None,
            "evidence_event_ids": [f"e{i % 5}"],
        }
        facts_list.append(fact_rec)
        nodes.append(
            {
                "id": f"fact:{fid}",
                "raw_id": fid,
                "kind": "fact",
                "zone": 2,
                "label": fact_rec["topic"],
                "subtitle": "fact · [Mac]",
                "preview": fact_rec["text"],
                "text": fact_rec["text"],
                "category": "fact",
                "source": "antigravity_mac",
                "source_badge": "[Mac]",
                "tags": fact_rec["tags"],
                "entities": fact_rec["entities"],
                "heat": fact_rec["heat"],
                "pinned": False,
                "vector_kind": "semantic",
                "created_at": fact_rec["created_at"],
                "updated_at": fact_rec["updated_at"],
                "valid_from": fact_rec["valid_from"],
                "valid_until": None,
                "superseded_by": sup,
                "is_active": fact_rec["is_active"],
                "evidence_event_ids": fact_rec["evidence_event_ids"],
                "issues": [],
                "meta": {},
                "degree": 1,
            }
        )

    for eid, name in (("entity:dx", "DX4600"), ("entity:gx", "GalaxyUI")):
        nodes.append(
            {
                "id": eid,
                "raw_id": eid.split(":")[1],
                "kind": "entity",
                "zone": 2,
                "label": f"@{name}",
                "subtitle": "实体枢纽",
                "preview": name,
                "text": name,
                "category": "entity",
                "source": "graph",
                "source_badge": "[Entity]",
                "tags": [],
                "entities": [name],
                "heat": 6,
                "pinned": False,
                "vector_kind": "none",
                "created_at": BASE_TS,
                "updated_at": BASE_TS,
                "valid_from": BASE_TS,
                "valid_until": None,
                "superseded_by": None,
                "is_active": True,
                "evidence_event_ids": [],
                "issues": [],
                "meta": {"entity_name": name, "fact_count": total_facts // 2, "fact_ids": []},
                "degree": total_facts // 2,
            }
        )
    edges.append(
        {
            "id": "e:0",
            "source": "fact:f0",
            "target": "entity:dx",
            "kind": "has_entity",
            "relation": "mentions",
            "weight": 0.85,
            "directed": False,
            "xray_only": False,
            "meta": {},
        }
    )

    nb_entry = {
        "id": "nb1",
        "section": "pinned_contract",
        "title": "小本本契约",
        "content": "严禁写操作",
        "tags": ["dx4600"],
        "pinned": True,
        "source_client": "notebook",
        "created_at": BASE_TS,
        "updated_at": BASE_TS,
        "revisions": [],
    }
    note_doc = {
        "slug": "design-note",
        "category": "code",
        "title": "设计笔记",
        "content": "渐进式加载代理缓存",
        "tags": ["galaxy"],
        "source_client": "notes",
        "created_at": BASE_TS,
        "updated_at": BASE_TS,
        "chars": 9,
    }
    nodes.append(
        {
            "id": "notebook:nb1",
            "raw_id": "nb1",
            "kind": "notebook",
            "zone": 2,
            "label": "小本本契约",
            "subtitle": "小本本 · pinned_contract · 置顶",
            "preview": "严禁写操作",
            "text": "严禁写操作",
            "category": "pinned_contract",
            "source": "notebook",
            "source_badge": "[Notebook]",
            "tags": ["dx4600"],
            "entities": [],
            "heat": 9,
            "pinned": True,
            "vector_kind": "legacy_hash",
            "created_at": BASE_TS,
            "updated_at": BASE_TS,
            "valid_from": BASE_TS,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {"section": "pinned_contract", "revisions_count": 0, "revisions": []},
            "degree": 1,
        }
    )
    nodes.append(
        {
            "id": "note:design-note",
            "raw_id": "design-note",
            "kind": "note",
            "zone": 2,
            "label": "设计笔记",
            "subtitle": "笔记 · code",
            "preview": "渐进式加载代理缓存",
            "text": "渐进式加载代理缓存",
            "category": "code",
            "source": "notes",
            "source_badge": "[Notes]",
            "tags": ["galaxy"],
            "entities": [],
            "heat": 5,
            "pinned": False,
            "vector_kind": "legacy_hash",
            "created_at": BASE_TS,
            "updated_at": BASE_TS,
            "valid_from": BASE_TS,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {"slug": "design-note", "chars": 9},
            "degree": 1,
        }
    )

    for i in range(40):
        ev_id = f"event:e{i}"
        nodes.append(
            {
                "id": ev_id,
                "raw_id": f"e{i}",
                "kind": "event",
                "zone": 2,
                "label": f"原话 {i}",
                "subtitle": f"[Mac] · #{i} · active",
                "preview": f"BOISER: 提问 {i}",
                "text": f"提问 {i}",
                "category": "active",
                "source": "antigravity_mac",
                "source_badge": "[Mac]",
                "tags": ["dialogue"],
                "entities": [],
                "heat": 3,
                "pinned": False,
                "vector_kind": "semantic",
                "created_at": BASE_TS + i,
                "updated_at": BASE_TS + i,
                "valid_from": BASE_TS + i,
                "valid_until": None,
                "superseded_by": None,
                "is_active": True,
                "evidence_event_ids": [f"e{i}"],
                "issues": [],
                "meta": {"seq": i, "compact": True, "amendments_count": 0},
                "degree": 1,
            }
        )
        edges.append(
            {
                "id": f"e:ev:{i}",
                "source": "fact:f0",
                "target": ev_id,
                "kind": "evidence",
                "relation": "evidenced_by",
                "weight": 0.58,
                "directed": True,
                "xray_only": False,
                "meta": {},
            }
        )

    nodes.append(
        {
            "id": "session:z1room",
            "raw_id": "group:test:room",
            "kind": "session",
            "zone": 1,
            "label": "群 test:room",
            "subtitle": "Zone 1 独立会话",
            "preview": "group:test:room",
            "text": "group:test:room",
            "category": "zone1_session",
            "source": "test",
            "source_badge": "[Z1]",
            "tags": [],
            "entities": [],
            "heat": 4,
            "pinned": False,
            "vector_kind": "none",
            "created_at": BASE_TS,
            "updated_at": BASE_TS,
            "valid_from": BASE_TS,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {"scope": "group:test:room"},
            "degree": 0,
        }
    )

    by_node = {n["id"]: [0 if i % 2 == 0 else 1] for i, n in enumerate(nodes) if n["zone"] == 2}
    node_coords = {n["id"]: [0.5, -0.25] for n in nodes if n["kind"] in {"fact", "event"}}
    full_constellation = {
        "generated_at": "2026-12-18T16:00:00Z",
        "health_score": 94,
        "health_status": "healthy",
        "summary_counts": {"total_checks": 8, "ok": 8, "warn": 0, "critical": 0, "total_issues": 0},
        "time_range": {"min_ts": BASE_TS, "max_ts": BASE_TS + 500, "now_ts": BASE_TS + 500},
        "counts": {
            "nodes": len(nodes),
            "edges": len(edges),
            "by_kind": {
                "fact": total_facts,
                "entity": 2,
                "notebook": 1,
                "note": 1,
                "event": 40,
                "session": 1,
            },
            "issue_nodes": 0,
            "duplicate_pairs": 0,
        },
        "nodes": nodes,
        "edges": edges,
        "dialogue_turns": [],
        "episode_threads": [],
        "conversations": [],
        "duplicate_pairs": [],
        "truncated": {
            "facts": False,
            "events": False,
            "episodes": False,
            "notebook": False,
            "notes": False,
            "sessions": False,
        },
        "topic_map": {
            "version": 1,
            "group_count": 2,
            "secondary_ratio": 0.55,
            "topic_affinity": [[1.0, 0.2], [0.2, 1.0]],
            "topic_coords": [[0.72, 0.0], [-0.72, 0.0]],
            "by_node": by_node,
            "node_coords": node_coords,
        },
    }
    overview = {
        "owner": {"events_total": 40, "episodes_count": 0},
        "sessions": {"count": 1},
    }
    return {
        "facts": facts_list,
        "notebook": {"entries": [nb_entry], "total": 1},
        "notes": {"items": [note_doc], "total": 1, "categories": ["code"]},
        "overview": overview,
        "full": full_constellation,
    }


def test_proxy_auth_isolation_and_read_only_guards() -> None:
    fixtures = _make_upstream_fixtures(total_facts=12)
    valid_auth = "Bearer secret-inspector-a"
    valid_cookie = "hakimi_inspector_session=signed-cookie-a"
    hits = {"constellation": 0, "overview": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        cookie = request.headers.get("cookie", "")
        if auth != valid_auth and cookie != valid_cookie:
            return httpx.Response(
                401,
                json={"error": {"code": "unauthorized", "message": "Auth required"}},
            )
        path = request.url.path
        if path == GRAPH:
            hits["constellation"] += 1
            return httpx.Response(200, json=fixtures["full"])
        if path == "/api/overview":
            hits["overview"] += 1
            return httpx.Response(200, json=fixtures["overview"])
        if path == "/api/explore/facts":
            return httpx.Response(
                200, json={"items": fixtures["facts"], "total": len(fixtures["facts"])}
            )
        if path == "/api/explore/notebook":
            return httpx.Response(200, json=fixtures["notebook"])
        if path == "/api/explore/notes":
            return httpx.Response(200, json=fixtures["notes"])
        return httpx.Response(404, json={"error": "not_found"})

    proxy_app = create_proxy_app(
        "http://dx4600.invalid:12151",
        transport=httpx.MockTransport(_handler),
    )

    with TestClient(proxy_app) as client:
        # Warm cache under User A's bearer token
        ok_full = client.get(
            GRAPH,
            headers={"Authorization": valid_auth},
            params={"tier": "full", "include_topics": "true"},
        )
        assert ok_full.status_code == 200
        assert ok_full.headers["cache-control"] == "no-store"
        assert "default-src 'self'" in ok_full.headers["content-security-policy"]
        assert hits["constellation"] == 1

        # Unauthenticated request (missing BOTH Cookie & Authorization) MUST NEVER hit cache
        for tier in ("core", "full"):
            r_unauth = client.get(GRAPH, params={"tier": tier, "include_topics": "true"})
            assert r_unauth.status_code == 401
            assert "fact:f0" not in r_unauth.text

        # Different / invalid auth header MUST NEVER read User A's cache and MUST NOT be cached
        for bad_hdrs in (
            {"Authorization": "Bearer wrong-token"},
            {"Cookie": "hakimi_inspector_session=forged-cookie"},
        ):
            r_bad_core = client.get(
                GRAPH,
                headers=bad_hdrs,
                params={"tier": "core", "include_topics": "true"},
            )
            assert r_bad_core.status_code == 401
            assert "fact:f0" not in r_bad_core.text

            r_bad_full = client.get(
                GRAPH,
                headers=bad_hdrs,
                params={"tier": "full", "include_topics": "true"},
            )
            assert r_bad_full.status_code == 401

        # Mutating endpoints stay strictly blocked with 403 read_only_preview
        r_mut = client.post(
            "/api/checkup/supersede-fact",
            headers={"Authorization": valid_auth},
            json={"duplicate_fact_id": "f1", "canonical_fact_id": "f0", "dry_run": True},
        )
        assert r_mut.status_code == 403
        assert r_mut.json() == {"error": "read_only_preview"}


def test_proxy_tier1_cold_synthesis_coalescing_warm_slice_and_refresh() -> None:
    fixtures = _make_upstream_fixtures(total_facts=215)
    valid_auth = "Bearer secret-inspector-b"
    state: dict[str, Any] = {
        "full_calls": 0,
        "full_queries": [],
        "overview_calls": 0,
        "facts_pages": [],
        "full_delay": 0.16,
    }

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization", "") != valid_auth:
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        parsed = urlsplit(str(request.url))
        qs = parse_qs(parsed.query)
        path = parsed.path

        if path == GRAPH:
            state["full_calls"] += 1
            state["full_queries"].append(dict(qs))
            if state["full_delay"] > 0:
                await asyncio.sleep(state["full_delay"])
            payload = json.loads(json.dumps(fixtures["full"]))
            payload["health_score"] = 90 + state["full_calls"]
            return httpx.Response(200, json=payload)

        if path == "/api/overview":
            state["overview_calls"] += 1
            return httpx.Response(200, json=fixtures["overview"])

        if path == "/api/explore/facts":
            limit = int(qs.get("limit", ["200"])[0])
            offset = int(qs.get("offset", ["0"])[0])
            status = qs.get("status", ["all"])[0]
            state["facts_pages"].append((status, offset, limit))
            items = fixtures["facts"]
            if status == "active":
                items = [f for f in items if f["is_active"]]
            return httpx.Response(
                200,
                json={"items": items[offset : offset + limit], "total": len(items)},
            )

        if path == "/api/explore/notebook":
            return httpx.Response(200, json=fixtures["notebook"])

        if path == "/api/explore/notes":
            return httpx.Response(200, json=fixtures["notes"])

        return httpx.Response(404, json={"error": "not_found"})

    proxy_app = create_proxy_app(
        "http://dx4600.invalid:12151",
        transport=httpx.MockTransport(_handler),
    )
    hdrs = {"Authorization": valid_auth}
    base_params = {"compact_events": "true", "include_topics": "true", "include_superseded": "true"}

    with TestClient(proxy_app) as client:
        # 1. Cold Tier-1: fast synthesis beats slow full fetch (while full fetch runs in bg)
        t0 = time.perf_counter()
        r_core_cold = client.get(
            GRAPH,
            headers=hdrs,
            params={**base_params, "tier": "core", "include_checkup": "false"},
        )
        cold_elapsed = time.perf_counter() - t0
        assert r_core_cold.status_code == 200
        core_cold = r_core_cold.json()

        assert core_cold["tier"] == "core"
        assert core_cold["checkup_pending"] is True
        assert core_cold["health_score"] is None
        assert set(core_cold["counts"]["by_kind"]) == {"fact", "entity", "notebook", "note"}
        assert core_cold["counts"]["by_kind"]["fact"] == 215
        assert core_cold["counts"]["by_kind"]["entity"] == 2
        # Paginated both pages (offset 0 and offset 200)
        assert ("all", 0, 200) in state["facts_pages"]
        assert ("all", 200, 200) in state["facts_pages"]
        edge_kinds = {e["kind"] for e in core_cold["edges"]}
        assert {"has_entity", "supersedes", "tag_affinity"} <= edge_kinds
        # 215 facts + 2 entities + 1 notebook + 1 note + 40 events + 1 session = 260
        assert core_cold["expected_node_count"] == 260
        assert cold_elapsed < 0.14  # Beat the 0.16s delayed upstream full fetch

        # 2. Immediately request Stage 2 (tier=full): MUST coalesce onto the single in-flight fetch!
        r_full = client.get(
            GRAPH,
            headers=hdrs,
            params={**base_params, "tier": "full", "include_checkup": "false"},
        )
        assert r_full.status_code == 200
        full = r_full.json()
        assert state["full_calls"] == 1
        # Proxy-only params stripped before forwarding to untouched DX4600
        forwarded_q = state["full_queries"][0]
        assert "tier" not in forwarded_q
        assert "include_checkup" not in forwarded_q
        assert "refresh" not in forwarded_q
        assert full["tier"] == "full"
        assert full["checkup_pending"] is False
        assert full["health_score"] == 91
        assert full["expected_node_count"] == len(full["nodes"]) == 260

        # 3. Warm cache Tier-1 slice: zero upstream hits, < 15ms, carries sliced topic_map!
        overview_before = state["overview_calls"]
        t_warm = time.perf_counter()
        r_core_warm = client.get(
            GRAPH,
            headers=hdrs,
            params={**base_params, "tier": "core", "include_checkup": "false"},
        )
        warm_ms = (time.perf_counter() - t_warm) * 1000.0
        assert r_core_warm.status_code == 200
        core_warm = r_core_warm.json()
        assert state["full_calls"] == 1
        assert state["overview_calls"] == overview_before
        assert warm_ms < 50.0  # Well under 15ms compute (50ms budget includes TestClient overhead)
        assert core_warm["tier"] == "core"
        assert core_warm["expected_node_count"] == 260
        assert set(core_warm["counts"]["by_kind"]) == {"fact", "entity", "notebook", "note"}
        assert "topic_map" in core_warm
        warm_ids = {n["id"] for n in core_warm["nodes"]}
        assert set(core_warm["topic_map"]["by_node"]) <= warm_ids
        assert set(core_warm["topic_map"]["node_coords"]) <= warm_ids
        assert "event:e0" not in core_warm["topic_map"]["by_node"]

        # 4. refresh=1 bypasses warm cache and triggers a fresh upstream fetch
        state["full_delay"] = 0.0
        r_refresh = client.get(
            GRAPH,
            headers=hdrs,
            params={**base_params, "tier": "full", "refresh": "1"},
        )
        assert r_refresh.status_code == 200
        assert state["full_calls"] == 2
        assert r_refresh.json()["health_score"] == 92

        # 5. tier=core with refresh=1 also bypasses warm cache; if full finishes fast, slices it
        r_core_refresh = client.get(
            GRAPH,
            headers=hdrs,
            params={**base_params, "tier": "core", "include_checkup": "false", "refresh": "1"},
        )
        assert r_core_refresh.status_code == 200
        assert state["full_calls"] == 3
        r_full_after = client.get(
            GRAPH,
            headers=hdrs,
            params={**base_params, "tier": "full", "include_checkup": "false"},
        )
        assert r_full_after.status_code == 200
        assert r_full_after.json()["health_score"] == 93


def test_proxy_cache_bounds_lru_eviction_and_non_200_never_cached() -> None:
    fixtures = _make_upstream_fixtures(total_facts=8)
    valid_auth = "Bearer secret-inspector-lru"
    calls: list[str] = []
    fail_mode = {"active": True}

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization", "") != valid_auth:
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        if request.url.path == GRAPH:
            calls.append(request.url.query.decode("utf-8"))
            if fail_mode["active"]:
                return httpx.Response(500, json={"error": "transient_upstream_failure"})
            return httpx.Response(200, json=fixtures["full"])
        return httpx.Response(500, json={"error": "transient_upstream_failure"})

    proxy_app = create_proxy_app(
        "http://dx4600.invalid:12151",
        transport=httpx.MockTransport(_handler),
    )
    hdrs = {"Authorization": valid_auth}

    with TestClient(proxy_app) as client:
        # Non-200 responses must never be cached
        r_err = client.get(GRAPH, headers=hdrs, params={"tier": "full", "max_facts": 1})
        assert r_err.status_code == 500
        fail_mode["active"] = False
        r_ok = client.get(GRAPH, headers=hdrs, params={"tier": "full", "max_facts": 1})
        assert r_ok.status_code == 200
        assert len(calls) == 2

        # Fill 4 distinct query variants (max_facts=1..4) -> all cached
        for mf in (2, 3, 4):
            resp = client.get(GRAPH, headers=hdrs, params={"tier": "full", "max_facts": mf})
            assert resp.status_code == 200
        # 5th entry evicts oldest (max_facts=1)
        resp5 = client.get(GRAPH, headers=hdrs, params={"tier": "full", "max_facts": 5})
        assert resp5.status_code == 200
        count_before = len(calls)
        # max_facts=5 is warm -> no upstream hit
        resp5_warm = client.get(GRAPH, headers=hdrs, params={"tier": "full", "max_facts": 5})
        assert resp5_warm.status_code == 200
        assert len(calls) == count_before
        # max_facts=1 was evicted -> triggers upstream hit
        resp1_again = client.get(GRAPH, headers=hdrs, params={"tier": "full", "max_facts": 1})
        assert resp1_again.status_code == 200
        assert len(calls) == count_before + 1

