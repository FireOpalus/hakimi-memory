"""Tests for 3-tier progressive constellation loading and read-only preview proxy caching."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from hakimi_memory import inspector_app as inspector_app_mod
from hakimi_memory.diagnostics import MemoryDiagnostics, _slice_galaxy_from_full
from hakimi_memory.inspector_app import CSP_HEADER, create_inspector_app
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


def test_live_constellation_cache_persists_past_30s_and_invalidates_on_write_or_expiry(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, svc = _seed_progressive_db(tmp_path, vault_key, episodes_enabled=True)
    diag = MemoryDiagnostics(svc)
    assert diag._constellation_cache_max == 12
    assert diag._topic_model_cache_max == 8

    clock = {"t": BASE_TS + 10_000.0}
    monkeypatch.setattr(svc.owner, "_now", lambda: clock["t"])

    build_calls = 0
    orig_preload = svc.owner._preload_fact_evidence

    def _counting_preload(conn):
        nonlocal build_calls
        build_calls += 1
        return orig_preload(conn)

    monkeypatch.setattr(svc.owner, "_preload_fact_evidence", _counting_preload)

    # 1. Cold live build
    g1 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert build_calls == 1

    # 2. +45s and +120s simulated live clock advance -> zero rebuilds (no 30s forced expiry!)
    clock["t"] += 45.0
    g2 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert g2 is g1
    assert build_calls == 1

    clock["t"] += 75.0  # +120s total
    g3 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert g3 is g1
    assert build_calls == 1

    # 3. Immediate invalidation on owner.record_fact(...) (also carries future valid_until)
    expiry_ts = clock["t"] + 30.0
    svc.owner.record_fact(
        fact_id="f_temp_expiry",
        source="unit",
        topic="临时缓存失效测试",
        text="用于验证写入立即失效与 valid_until 过期失效",
        tags=["dx4600"],
        entities=["DX4600"],
        valid_until=expiry_ts,
        embedding=pack_semantic_vector([1.0, 0.05, 0.0, 0.0]),
        now=clock["t"],
    )
    g4 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert g4 is not g1
    assert build_calls == 2
    assert any(n["id"] == "fact:f_temp_expiry" for n in g4["nodes"])

    # 4. Immediate invalidation on owner.ingest_events(...)
    svc.owner.ingest_events(
        [
            {
                "event_id": "ev_live_new",
                "dedupe_key": "live-new-1",
                "user_text": "新增实时对话事件触发缓存刷新",
                "assistant_text": "立即同步新 cursor",
                "timestamp_utc": clock["t"] + 1.0,
            }
        ]
    )
    g5 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert g5 is not g4
    assert build_calls == 3
    assert any(n["id"] == "event:ev_live_new" for n in g5["nodes"])

    # 5. Advancing past valid_until increments expired_until_count -> immediate invalidation!
    clock["t"] = expiry_ts + 5.0
    g6 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert g6 is not g5
    assert build_calls == 4

    # 6. Further +90s idle advance with no new writes/expiries -> stays warm!
    clock["t"] += 90.0
    g7 = diag.build_constellation_graph(tier="full", include_topics=True, include_checkup=False)
    assert g7 is g6
    assert build_calls == 4


def test_constellation_etag_304_refresh_bypass_and_warm_gzip_parity(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, svc = _seed_progressive_db(tmp_path, vault_key, episodes_enabled=True)
    app = create_inspector_app(s, service=svc)
    headers = auth_header(INSPECTOR_TOKEN)
    params = {"tier": "full", "include_topics": "true", "include_checkup": "false"}

    gzip_calls = 0
    orig_compress = inspector_app_mod.gzip.compress

    def _counting_compress(*args, **kwargs):
        nonlocal gzip_calls
        gzip_calls += 1
        return orig_compress(*args, **kwargs)

    monkeypatch.setattr(inspector_app_mod.gzip, "compress", _counting_compress)

    with TestClient(app) as client:
        # 1. Cold gzip request populates pre-encoded JSON/Gzip cache & returns ETag
        r1 = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params=params,
        )
        assert r1.status_code == 200
        assert r1.headers["cache-control"] == "no-store"
        assert "Accept-Encoding" in r1.headers["vary"]
        assert r1.headers.get("content-encoding") == "gzip"
        etag = r1.headers.get("etag", "")
        assert etag.startswith('"') and etag.endswith('"') and len(etag) == 26
        assert gzip_calls == 1
        payload1 = r1.json()
        assert len(r1.content) >= 2048

        # 2. Warm gzip request reuses cached gzip bytes (0 extra compressions) & exact parity
        r2 = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip, deflate, br"},
            params=params,
        )
        assert r2.status_code == 200
        assert r2.headers["etag"] == etag
        assert r2.headers.get("content-encoding") == "gzip"
        assert r2.headers["cache-control"] == "no-store"
        assert gzip_calls == 1
        assert r2.json() == payload1

        # 3. Identity request serves pre-encoded JSON bytes with matching ETag & parity
        r_plain = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "identity"},
            params=params,
        )
        assert r_plain.status_code == 200
        assert r_plain.headers["etag"] == etag
        assert "content-encoding" not in r_plain.headers
        assert r_plain.headers["cache-control"] == "no-store"
        assert gzip_calls == 1
        assert r_plain.json() == payload1

        # 4. Matching If-None-Match (exact, weak W/, comma-separated) -> 304 Not Modified
        for inm in (etag, f"W/{etag}", f'"other-0000", W/{etag}'):
            r_304 = client.get(
                GRAPH,
                headers={**headers, "Accept-Encoding": "gzip", "If-None-Match": inm},
                params=params,
            )
            assert r_304.status_code == 304
            assert r_304.content == b""
            assert r_304.headers["etag"] == etag
            assert r_304.headers["cache-control"] == "no-store"
            assert "Accept-Encoding" in r_304.headers["vary"]
        assert gzip_calls == 1

        # 5. refresh=1 bypasses 304 and clears/rebuilds encoded cache
        r_ref = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip", "If-None-Match": etag},
            params={**params, "refresh": "1"},
        )
        assert r_ref.status_code == 200
        assert r_ref.headers["cache-control"] == "no-store"
        assert r_ref.headers.get("content-encoding") == "gzip"
        assert gzip_calls == 2
        assert r_ref.json()["tier"] == "full"

        # 6. /api/actions/invalidate-index clears encoded response cache cleanly
        assert len(app.state.encoded_graph_cache) >= 1
        r_inv = client.post("/api/actions/invalidate-index", headers=headers)
        assert r_inv.status_code == 200
        assert len(app.state.encoded_graph_cache) == 0


def test_constellation_tier_galaxy_lod_projection_enrichment_and_warm_full_hit(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, svc = _seed_progressive_db(tmp_path, vault_key, episodes_enabled=True)
    seed_ts = time.time() - 1800.0

    # Add real conversation turns (long text > 160 chars to test preview<=140 & text<=100 caps)
    long_user = "BOISER 长提问内容：" + ("星图性能优化与懒加载架构设计细节" * 10)
    long_asst = "哈基米详细回复：" + ("采用双画布分层渲染与银河LOD投影方案" * 10)
    svc.owner.ingest_events(
        [
            {
                "event_id": "ev_c0",
                "dedupe_key": "conv-turn-0",
                "source_client": "antigravity_mac",
                "conversation_id": "conv-galaxy-alpha",
                "user_text": long_user,
                "assistant_text": long_asst,
                "timestamp_utc": seed_ts + 10.0,
                "embedding": pack_semantic_vector([1.0, 0.0, 0.0, 0.0]),
            },
            {
                "event_id": "ev_c1",
                "dedupe_key": "conv-turn-1",
                "source_client": "antigravity_mac",
                "conversation_id": "conv-galaxy-alpha",
                "user_text": "继续讨论第二轮对话与原话按需展开",
                "assistant_text": "好的，第二轮将复用同一会话节点",
                "timestamp_utc": seed_ts + 25.0,
                "embedding": pack_semantic_vector([1.0, 0.02, 0.0, 0.0]),
            },
        ]
    )
    # Fact citing BOTH turns in the same conversation -> must project ONE deduplicated edge!
    svc.owner.record_fact(
        fact_id="f_conv_cite",
        source="antigravity_mac",
        topic="银河 LOD 投影契约",
        text="事实对原话的引用在 galaxy 层投影为 fact -> conversation 边。",
        tags=["galaxy"],
        entities=["GalaxyUI"],
        evidence_event_ids=["ev_c0", "ev_c1"],
        embedding=pack_semantic_vector([1.0, 0.01, 0.0, 0.0]),
        now=seed_ts + 30.0,
    )
    # Seed Self Memory node & Zone K Knowledge node
    svc.self_store.record_experience(
        source="minecraft",
        topic="银河测试自身经历",
        text="验证 tier=galaxy 完整保留 self_fact 节点。",
        visibility_tier="self_personal",
        domain_scope="minecraft:server:main",
        now=seed_ts + 35.0,
    )
    svc.knowledge.upsert_document_with_chunks(
        title="星图性能架构说明",
        summary="验证 tier=galaxy 完整保留 Zone K 知识卡片。",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        tags=["galaxy"],
        entities=["GalaxyUI"],
        evidence_event_ids=["ev_c0"],
        chunks=[
            {
                "modality": "text",
                "section_heading": "Overview",
                "text": "星图性能架构与知识环外圈节点。",
                "vector": pack_semantic_vector([0.0, 1.0, 0.0, 0.0]),
            }
        ],
    )

    build_calls = 0
    orig_preload = svc.owner._preload_fact_evidence

    def _counting_preload(conn):
        nonlocal build_calls
        build_calls += 1
        return orig_preload(conn)

    monkeypatch.setattr(svc.owner, "_preload_fact_evidence", _counting_preload)

    headers = auth_header(INSPECTOR_TOKEN)
    common = {
        "compact_events": "true",
        "include_topics": "true",
        "include_checkup": "false",
    }

    with TestClient(create_inspector_app(s, service=svc)) as client:
        # 1. Request tier="galaxy" cold -> builds full once, caches both full & galaxy
        r_galaxy = client.get(GRAPH, headers=headers, params={**common, "tier": "galaxy"})
        assert r_galaxy.status_code == 200
        galaxy = r_galaxy.json()
        assert build_calls == 1
        assert galaxy["tier"] == "galaxy"

        # Omits event nodes; keeps conversation, session, fact, entity, episode, self, knowledge
        galaxy_kinds = set(galaxy["counts"]["by_kind"])
        assert "event" not in galaxy_kinds
        assert all(n["kind"] != "event" for n in galaxy["nodes"])
        assert {
            "fact",
            "entity",
            "conversation",
            "episode",
            "notebook",
            "note",
            "session",
            "self_fact",
            "knowledge_card",
        } <= galaxy_kinds
        assert galaxy["counts"]["deferred_events"] == 8  # 6 base + 2 conversation events

        # Projected deduplicated evidence edge fact:f_conv_cite -> conversation:<cid>
        conv_nodes = [n for n in galaxy["nodes"] if n["kind"] == "conversation"]
        assert len(conv_nodes) >= 1
        conv_node = conv_nodes[0]
        cid = conv_node["raw_id"]
        cnid = conv_node["id"]
        assert "fact:f_conv_cite" in conv_node["meta"]["cited_fact_ids"]

        proj_edges = [
            e for e in galaxy["edges"] if e["source"] == "fact:f_conv_cite" and e["target"] == cnid
        ]
        assert len(proj_edges) == 1
        pe = proj_edges[0]
        assert pe["id"] == f"proj_ev:f_conv_cite:{cid}"
        assert pe["kind"] == "evidence"
        assert pe["relation"] == "evidenced_in"
        assert pe["weight"] == 0.55
        assert pe["directed"] is True
        assert pe["xray_only"] is False
        assert pe["meta"] == {"projected_conversation": True}

        # Conversation turns enriched with compact preview <= 140 and text <= 100
        assert len(galaxy["conversations"]) >= 1
        turn0 = galaxy["conversations"][0]["turns"][0]
        assert 0 < len(turn0["preview"]) <= 140
        assert 0 < len(turn0["text"]) <= 100

        # topic_map omits event:* keys and populates conversation:* entry
        tm_galaxy = galaxy["topic_map"]
        assert all(not k.startswith("event:") for k in tm_galaxy["by_node"])
        assert all(not k.startswith("event:") for k in tm_galaxy["node_coords"])
        assert cnid in tm_galaxy["by_node"]
        assert len(tm_galaxy["by_node"][cnid]) >= 1

        # 2. Immediately following tier="full" request is an instant warm cache hit!
        r_full = client.get(GRAPH, headers=headers, params={**common, "tier": "full"})
        assert r_full.status_code == 200
        full = r_full.json()
        assert build_calls == 1  # ZERO DB rebuild!
        assert full["tier"] == "full"
        assert galaxy["expected_node_count"] == full["expected_node_count"] == len(full["nodes"])
        assert full["counts"]["by_kind"]["event"] == galaxy["counts"]["deferred_events"]
        assert tm_galaxy["by_node"][cnid] == full["topic_map"]["by_node"][cnid]

        # Full graph was NEVER mutated in place by galaxy slicing
        full_conv = next(n for n in full["nodes"] if n["id"] == cnid)
        assert "cited_fact_ids" not in full_conv["meta"]
        assert "preview" not in full["conversations"][0]["turns"][0]

    # 3. Direct check of majority-vote fallback + earlier_replies enrichment
    full_copy = copy.deepcopy(full)
    full_copy["topic_map"]["by_node"].pop(cnid, None)
    full_copy["conversations"][0]["turns"][0]["earlier_replies"] = [
        {"id": "ev_c1", "created_at": seed_ts + 25.0, "reply_step": 1}
    ]
    sliced = _slice_galaxy_from_full(full_copy)
    assert cnid in sliced["topic_map"]["by_node"]
    assert len(sliced["topic_map"]["by_node"][cnid]) in (1, 2)
    reply_turn = sliced["conversations"][0]["turns"][0]["earlier_replies"][0]
    assert 0 < len(reply_turn["preview"]) <= 140
    assert 0 < len(reply_turn["text"]) <= 100
    assert "preview" not in full_copy["conversations"][0]["turns"][0]["earlier_replies"][0]


def test_csp_worker_src_self_and_preview_proxy_tier_galaxy() -> None:
    # 1. Strict CSP includes worker-src 'self' with zero external URLs or blob:
    assert "worker-src 'self'" in CSP_HEADER
    assert "script-src 'self'" in CSP_HEADER
    assert "default-src 'self'" in CSP_HEADER
    assert "frame-ancestors 'none'" in CSP_HEADER
    assert "https://" not in CSP_HEADER
    assert "blob:" not in CSP_HEADER

    # 2. Preview proxy supports tier="galaxy" slicing & warms cache for subsequent tier="full"
    fixtures = _make_upstream_fixtures(total_facts=12)
    full_payload = fixtures["full"]
    # Attach a conversation hub + conversation_key on events + conversations list
    full_payload["nodes"].append(
        {
            "id": "conversation:c0",
            "raw_id": "c0",
            "kind": "conversation",
            "zone": 2,
            "label": "代理测试会话",
            "subtitle": "[Mac] · 2 轮会话",
            "preview": "BOISER: 提问 0",
            "text": "提问 0",
            "category": "conversation",
            "source": "antigravity_mac",
            "source_badge": "[Mac]",
            "tags": [],
            "entities": [],
            "heat": 4,
            "pinned": False,
            "vector_kind": "none",
            "created_at": BASE_TS,
            "updated_at": BASE_TS + 10,
            "valid_from": BASE_TS,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {"order": "time", "turn_count": 2},
            "degree": 1,
        }
    )
    for node in full_payload["nodes"]:
        if node["id"] in {"event:e0", "event:e1"}:
            node["meta"]["conversation_key"] = "c0"
    full_payload["conversations"] = [
        {
            "id": "c0",
            "source_badge": "[Mac]",
            "order": "time",
            "title": "代理测试会话",
            "turns": [
                {
                    "id": "e0",
                    "created_at": BASE_TS,
                    "linked": False,
                    "earlier_replies": [{"id": "e1", "created_at": BASE_TS + 1}],
                }
            ],
        }
    ]
    full_payload["counts"]["nodes"] = len(full_payload["nodes"])
    full_payload["counts"]["by_kind"]["conversation"] = 1
    # Intentionally omit conversation:c0 from upstream topic_map["by_node"] to test vote fallback
    full_payload["topic_map"]["by_node"].pop("conversation:c0", None)

    valid_auth = "Bearer secret-inspector-galaxy"
    hits = {"constellation": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization", "") != valid_auth:
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        if request.url.path == GRAPH:
            hits["constellation"] += 1
            return httpx.Response(200, json=full_payload)
        return httpx.Response(404, json={"error": "not_found"})

    proxy_app = create_proxy_app(
        "http://dx4600.invalid:12151",
        transport=httpx.MockTransport(_handler),
    )

    with TestClient(proxy_app) as client:
        r_galaxy = client.get(
            GRAPH,
            headers={"Authorization": valid_auth},
            params={"tier": "galaxy", "include_topics": "true"},
        )
        assert r_galaxy.status_code == 200
        assert "worker-src 'self'" in r_galaxy.headers["content-security-policy"]
        assert r_galaxy.headers["cache-control"] == "no-store"
        assert hits["constellation"] == 1

        gdata = r_galaxy.json()
        assert gdata["tier"] == "galaxy"
        assert all(n["kind"] != "event" for n in gdata["nodes"])
        assert "event" not in gdata["counts"]["by_kind"]
        assert gdata["counts"]["deferred_events"] == 40
        assert gdata["expected_node_count"] == len(full_payload["nodes"])
        conv = next(n for n in gdata["nodes"] if n["id"] == "conversation:c0")
        assert conv["meta"]["cited_fact_ids"] == ["fact:f0"]
        assert any(
            e["id"] == "proj_ev:f0:c0"
            and e["source"] == "fact:f0"
            and e["target"] == "conversation:c0"
            and e["meta"].get("projected_conversation") is True
            for e in gdata["edges"]
        )
        assert "conversation:c0" in gdata["topic_map"]["by_node"]
        assert all(not k.startswith("event:") for k in gdata["topic_map"]["by_node"])
        t0 = gdata["conversations"][0]["turns"][0]
        assert 0 < len(t0["preview"]) <= 140
        assert 0 < len(t0["text"]) <= 100
        assert 0 < len(t0["earlier_replies"][0]["preview"]) <= 140

        # Subsequent tier="full" hits warm proxy cache (0 extra upstream calls)
        r_full = client.get(
            GRAPH,
            headers={"Authorization": valid_auth},
            params={"tier": "full", "include_topics": "true"},
        )
        assert r_full.status_code == 200
        assert hits["constellation"] == 1
        fdata = r_full.json()
        assert fdata["tier"] == "full"
        assert fdata["counts"]["by_kind"]["event"] == 40

        # Unauthenticated tier="galaxy" must never leak cached payload
        r_unauth = client.get(GRAPH, params={"tier": "galaxy", "include_topics": "true"})
        assert r_unauth.status_code == 401
        assert "fact:f0" not in r_unauth.text


def test_warm_constellation_skips_heavy_self_stats_and_preencodes_companion_full(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, svc = _seed_progressive_db(tmp_path, vault_key, episodes_enabled=True)
    seed_ts = time.time() - 1200.0
    svc.self_store.record_experience(
        source="minecraft",
        topic="预编码测试自身经历",
        text="验证 warm 命中不触发重型 self_stats 也不重复查库。",
        visibility_tier="self_personal",
        domain_scope="minecraft:server:main",
        now=seed_ts,
    )
    svc.world.upsert_public_experience(
        source="bilibili_surf",
        topic="预编码测试公共经历",
        summary="验证 world_fp 缓存与写入失效。",
        tags=["galaxy"],
        lineage_id="lin_preencode_pub_1",
        now=seed_ts + 5.0,
    )
    svc.knowledge.upsert_document_with_chunks(
        title="预编码测试知识卡",
        summary="验证 knowledge_fp 缓存与写入失效。",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        tags=["galaxy"],
        entities=["GalaxyUI"],
        chunks=[
            {
                "modality": "text",
                "section_heading": "Intro",
                "text": "预编码测试知识切片。",
                "vector": pack_semantic_vector([0.0, 1.0, 0.0, 0.0]),
            }
        ],
    )

    app = create_inspector_app(s, service=svc)
    headers = auth_header(INSPECTOR_TOKEN)
    common = {
        "compact_events": "true",
        "include_topics": "true",
        "include_checkup": "false",
    }

    counts = {
        "self_stats": 0,
        "self_raw_stats": 0,
        "k_stats": 0,
        "world_stats": 0,
        "gzip": 0,
        "json_dumps": 0,
    }
    orig_self_stats = MemoryDiagnostics.self_stats
    orig_self_raw = svc.self_store.stats
    orig_k_stats = svc.knowledge.stats
    orig_world_stats = MemoryDiagnostics.world_stats
    orig_compress = inspector_app_mod.gzip.compress
    orig_dumps = inspector_app_mod.json.dumps

    def _spy_self_stats(self, *args, **kwargs):
        counts["self_stats"] += 1
        return orig_self_stats(self, *args, **kwargs)

    def _spy_self_raw(*args, **kwargs):
        counts["self_raw_stats"] += 1
        return orig_self_raw(*args, **kwargs)

    def _spy_k_stats(*args, **kwargs):
        counts["k_stats"] += 1
        return orig_k_stats(*args, **kwargs)

    def _spy_world_stats(self, *args, **kwargs):
        counts["world_stats"] += 1
        return orig_world_stats(self, *args, **kwargs)

    def _spy_compress(*args, **kwargs):
        counts["gzip"] += 1
        return orig_compress(*args, **kwargs)

    def _spy_dumps(*args, **kwargs):
        counts["json_dumps"] += 1
        return orig_dumps(*args, **kwargs)

    monkeypatch.setattr(MemoryDiagnostics, "self_stats", _spy_self_stats)
    monkeypatch.setattr(svc.self_store, "stats", _spy_self_raw)
    monkeypatch.setattr(svc.knowledge, "stats", _spy_k_stats)
    monkeypatch.setattr(MemoryDiagnostics, "world_stats", _spy_world_stats)
    monkeypatch.setattr(inspector_app_mod.gzip, "compress", _spy_compress)
    monkeypatch.setattr(inspector_app_mod.json, "dumps", _spy_dumps)

    with TestClient(app) as client:
        # 1. Cold tier=galaxy builds & pre-encodes BOTH galaxy and companion full
        r_cold = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params={**common, "tier": "galaxy"},
        )
        assert r_cold.status_code == 200
        assert r_cold.headers.get("content-encoding") == "gzip"
        etag = r_cold.headers["etag"]
        assert counts["self_stats"] == 0
        assert counts["self_raw_stats"] == 1
        assert counts["k_stats"] == 1
        assert counts["world_stats"] == 1
        assert counts["gzip"] == 2
        assert counts["json_dumps"] == 2

        # 2. Warm tier=galaxy & 304 make ZERO store stats queries and ZERO re-encodes
        r_warm = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params={**common, "tier": "galaxy"},
        )
        assert r_warm.status_code == 200
        assert r_warm.headers["etag"] == etag
        r_304 = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip", "If-None-Match": etag},
            params={**common, "tier": "galaxy"},
        )
        assert r_304.status_code == 304
        assert counts["self_stats"] == 0
        assert counts["self_raw_stats"] == 1
        assert counts["k_stats"] == 1
        assert counts["world_stats"] == 1
        assert counts["gzip"] == 2
        assert counts["json_dumps"] == 2

        # 3. Very first tier=full right after tier=galaxy hits pre-encoded gzip with 0 re-encodes!
        r_full = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params={**common, "tier": "full"},
        )
        assert r_full.status_code == 200
        assert r_full.headers.get("content-encoding") == "gzip"
        assert r_full.json()["tier"] == "full"
        assert counts["self_stats"] == 0
        assert counts["self_raw_stats"] == 1
        assert counts["k_stats"] == 1
        assert counts["world_stats"] == 1
        assert counts["gzip"] == 2
        assert counts["json_dumps"] == 2

        # 4. Writing to self/world/knowledge immediately invalidates fp-memo & constellation cache
        svc.self_store.record_experience(
            source="minecraft",
            topic="新增自身经历触发失效",
            text="写入 self.sqlite3 立即刷新缓存。",
            visibility_tier="self_personal",
            domain_scope="minecraft:server:main",
            now=seed_ts + 40.0,
        )
        r_after_self = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params={**common, "tier": "galaxy"},
        )
        assert r_after_self.status_code == 200
        assert counts["self_stats"] == 0
        assert counts["self_raw_stats"] == 2
        assert any(n["label"] == "新增自身经历触发失效" for n in r_after_self.json()["nodes"])

        svc.world.upsert_public_experience(
            source="bilibili_surf",
            topic="新增公共经历触发失效",
            summary="写入 world.sqlite3 立即刷新缓存。",
            tags=["galaxy"],
            lineage_id="lin_preencode_pub_2",
            now=seed_ts + 45.0,
        )
        r_after_world = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params={**common, "tier": "galaxy"},
        )
        assert r_after_world.status_code == 200
        assert counts["world_stats"] == 2
        assert any(n["label"] == "新增公共经历触发失效" for n in r_after_world.json()["nodes"])

        svc.knowledge.upsert_document_with_chunks(
            title="新增知识卡触发失效",
            summary="写入 knowledge.sqlite3 立即刷新缓存。",
            origin="manual_note",
            category="architecture",
            modality="markdown",
            tags=["galaxy"],
            chunks=[
                {
                    "modality": "text",
                    "section_heading": "New",
                    "text": "新知识切片。",
                    "vector": pack_semantic_vector([0.0, 1.0, 0.0, 0.0]),
                }
            ],
        )
        r_after_k = client.get(
            GRAPH,
            headers={**headers, "Accept-Encoding": "gzip"},
            params={**common, "tier": "galaxy"},
        )
        assert r_after_k.status_code == 200
        assert counts["k_stats"] == 2
        assert any(n["label"] == "新增知识卡触发失效" for n in r_after_k.json()["nodes"])


def test_galaxy_deferred_telemetry_and_qq_group_flag_exact_parity(
    tmp_path: Path, vault_key: str
) -> None:
    s, svc = _seed_progressive_db(tmp_path, vault_key, episodes_enabled=False)
    seed_ts = time.time() - 900.0
    svc.owner.ingest_events(
        [
            {
                "event_id": "ev_qq_only",
                "dedupe_key": "qq-only-turn",
                "source_client": "qq_group",
                "conversation_id": "conv-qq-only",
                "user_text": "群聊原话内容",
                "assistant_text": "群聊回复内容",
                "timestamp_utc": seed_ts + 12.0,
            }
        ]
    )
    svc.owner.record_fact(
        fact_id="f_qq_ev_only",
        source="archive",
        topic="纯群聊证据事实",
        text="BOISER 在群聊里提过的测试偏好",
        category="preference",
        tags=["dx4600"],
        entities=["DX4600"],
        evidence_event_ids=["ev_qq_only"],
        now=seed_ts + 20.0,
    )
    svc.knowledge.upsert_document_with_chunks(
        title="遥测测试卡",
        summary="带原话证据的知识卡片",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        tags=["dx4600"],
        entities=["DX4600"],
        evidence_event_ids=["ev0"],
        chunks=[
            {
                "modality": "text",
                "section_heading": "S",
                "text": "知识正文",
                "vector": pack_semantic_vector([1.0, 0.0, 0.0, 0.0]),
            }
        ],
    )

    diag = MemoryDiagnostics(svc)
    galaxy = diag.build_constellation_graph(
        tier="galaxy", compact_events=True, include_topics=True, include_checkup=False
    )
    full = diag.build_constellation_graph(
        tier="full", compact_events=True, include_topics=True, include_checkup=False
    )

    dt = galaxy["deferred_telemetry"]
    assert isinstance(dt, dict)
    assert len(dt["event_births"]) == galaxy["counts"]["deferred_events"]
    assert len(galaxy["nodes"]) + len(dt["event_births"]) == len(full["nodes"])

    non_proj_galaxy_edges = [
        e for e in galaxy["edges"] if not (e.get("meta") or {}).get("projected_conversation")
    ]
    assert len(non_proj_galaxy_edges) + len(dt["event_only_edges"]) + len(
        dt["kept_to_event_edges"]
    ) == len(full["edges"])
    # Verify knowledge_evidence bit (flags & 2) is tagged on Zone K -> event edge
    assert any((entry[2] & 2) != 0 for entry in dt["kept_to_event_edges"])
    # Verify fact backed exclusively by qq_group events gets all_qq_group_evidence=True
    qq_fact = next(n for n in galaxy["nodes"] if n["id"] == "fact:f_qq_ev_only")
    assert qq_fact["meta"].get("all_qq_group_evidence") is True
    # Verify full graph was not mutated in place
    full_qq_fact = next(n for n in full["nodes"] if n["id"] == "fact:f_qq_ev_only")
    assert "all_qq_group_evidence" not in full_qq_fact["meta"]
