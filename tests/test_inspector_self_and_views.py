"""Tests for Zone 1 session labels, Self + Zone 0 Public Experiences diagnostics, and UI views."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.pipeline.llm_router import LLMRouter

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

INSPECTOR_TOKEN = "test-inspector-self-views-token-20261219"
BASE_TS = 1_760_000_000.0
TG_PRIVATE_SCOPE = "home:telegram:998877:private:7634350007"
QQ_GROUP_SCOPE = "home:onebot:3891000:group:879101013"
CUSTOM_SCOPE = "home:discord:bot42:group:guild-room"


def _make_service(tmp_path: Path, vault_key: str) -> MemoryService:
    settings = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        inspector_enabled=True,
        inspector_token=INSPECTOR_TOKEN,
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
    return svc


def test_zone1_session_labels_distinguish_tg_private_and_qq_group_and_archived(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key)
    svc.sessions.record_chronicle(
        TG_PRIVATE_SCOPE,
        topic="私聊记录",
        text="Telegram 私聊测试条目",
        category="event",
        created_at=BASE_TS,
    )
    svc.sessions.record_chronicle(
        QQ_GROUP_SCOPE,
        topic="群聊记录",
        text="QQ 群聊测试条目",
        category="consensus",
        created_at=BASE_TS + 10,
    )
    svc.sessions.record_chronicle(
        CUSTOM_SCOPE,
        topic="自定义平台",
        text="Discord 频道测试",
        category="event",
        created_at=BASE_TS + 20,
    )

    app = create_inspector_app(svc.s, service=svc)
    with TestClient(app) as client:
        resp = client.get("/api/constellation", headers=auth_header(INSPECTOR_TOKEN))
        assert resp.status_code == 200
        nodes_by_raw = {n["raw_id"]: n for n in resp.json()["nodes"] if n.get("kind") == "session"}

        tg_node = nodes_by_raw[TG_PRIVATE_SCOPE]
        assert tg_node["label"] == "Telegram 私聊 7634350007"
        assert "群" not in tg_node["label"]
        assert tg_node["session_kind"] == "private"
        assert tg_node["platform"] == "telegram"
        assert tg_node["archived_owner_legacy"] is False
        assert tg_node["tags"] == []

        qq_node = nodes_by_raw[QQ_GROUP_SCOPE]
        assert qq_node["label"] == "QQ 群 879101013"
        assert qq_node["session_kind"] == "group"
        assert qq_node["platform"] == "onebot"
        assert qq_node["archived_owner_legacy"] is False

        custom_node = nodes_by_raw[CUSTOM_SCOPE]
        assert custom_node["label"] == "discord 群 guild-room"
        assert custom_node["session_kind"] == "group"
        assert custom_node["platform"] == "discord"

        # Explore sessions endpoint returns enriched labels as well
        exp = client.get("/api/explore/sessions", headers=auth_header(INSPECTOR_TOKEN))
        assert exp.status_code == 200
        exp_by_scope = {s["scope"]: s for s in exp.json()["items"]}
        assert exp_by_scope[TG_PRIVATE_SCOPE]["display_label"] == "Telegram 私聊 7634350007"
        assert exp_by_scope[TG_PRIVATE_SCOPE]["session_kind"] == "private"
        assert exp_by_scope[QQ_GROUP_SCOPE]["display_label"] == "QQ 群 879101013"

        # Mark TG private session as archived_owner_legacy and verify label + tag update
        if hasattr(svc.sessions, "set_archived_owner_legacy"):
            svc.sessions.set_archived_owner_legacy(TG_PRIVATE_SCOPE, True)
        else:
            orig_list = svc.sessions.list_sessions

            def _patched_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                rows = orig_list(*args, **kwargs)
                return [
                    {**r, "archived_owner_legacy": r["scope"] == TG_PRIVATE_SCOPE} for r in rows
                ]

            svc.sessions.list_sessions = _patched_list  # type: ignore[method-assign]

        resp2 = client.get(
            "/api/graph/constellation?refresh=true", headers=auth_header(INSPECTOR_TOKEN)
        )
        assert resp2.status_code == 200
        tg_archived = next(
            n
            for n in resp2.json()["nodes"]
            if n.get("kind") == "session" and n.get("raw_id") == TG_PRIVATE_SCOPE
        )
        assert tg_archived["label"] == "Telegram 私聊 7634350007 · 归档"
        assert tg_archived["archived_owner_legacy"] is True
        assert "archived_owner_legacy" in tg_archived["tags"]


def test_self_and_world_experiences_in_overview_api_and_constellation(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key)
    app = create_inspector_app(svc.s, service=svc)

    # 1. Empty self.sqlite3 degrades cleanly and never fails
    with TestClient(app) as client:
        ov0 = client.get("/api/overview", headers=auth_header(INSPECTOR_TOKEN))
        assert ov0.status_code == 200
        body0 = ov0.json()
        assert body0["self"]["self_events_count"] == 0
        assert body0["self"]["self_facts_count"] == 0
        assert body0["self"]["self_personal_count"] == 0
        assert body0["self"]["self_social_count"] == 0
        assert body0["world"]["public_experiences_count"] == 0

        # Unauthenticated requests must be rejected
        assert client.get("/api/self/facts").status_code == 401
        assert client.get("/api/world/experiences").status_code == 401

    # 2. Seed Self personal + Self social + Zone 0 public experience + Zone 2 lineage fact
    shared_lineage = "lin_mc_castle_20261219"
    personal_res = svc.self_store.record_experience(
        source="minecraft",
        topic="独自修建石英灯塔",
        text="今天一个人在海边采集石英块并完成了灯塔主体。",
        visibility_tier="self_personal",
        domain_scope="minecraft:server:main",
        tags=["minecraft", "building"],
        lineage_id=shared_lineage,
        now=BASE_TS,
    )
    social_res = svc.self_store.record_experience(
        source="minecraft",
        topic="矿洞探险协作",
        text="在深层矿洞一起探险，挖到了一组钻石。",
        visibility_tier="self_personal",  # Must be clamped to self_social due to participants
        domain_scope="minecraft:server:main",
        participants=["AliceMC"],
        chat_highlights=["AliceMC: 这边有钻石！"],
        tags=["minecraft", "coop"],
        now=BASE_TS + 60,
    )
    assert social_res["effective_tier"] == "self_social"

    pub_summary_text = "在方块世界海边收集材料并完成了一座发光灯塔，夜晚视野很漂亮。"
    pub_res = svc.world.upsert_public_experience(
        source="minecraft",
        topic="海边灯塔建成",
        summary=pub_summary_text,
        tags=["minecraft", "building"],
        lineage_id=shared_lineage,
        now=BASE_TS + 10,
    )
    assert pub_res["recorded"] is True

    # Standalone Zone 0 public experience with no matching Self fact
    standalone_pub_res = svc.world.upsert_public_experience(
        source="world_patrol",
        topic="独立公共见闻",
        summary="在公共频道偶遇大家讨论星空摄影，氛围特别温馨。",
        tags=["world", "astronomy"],
        lineage_id="lin_standalone_world_only",
        now=BASE_TS + 15,
    )
    assert standalone_pub_res["recorded"] is True

    z2_fact = svc.owner.record_fact(
        source="minecraft",
        category="milestone",
        topic="灯塔落成回顾",
        text="BOISER 听说哈基米在海边建好了灯塔。",
        tags=["minecraft", f"lineage:{shared_lineage}"],
        now=BASE_TS + 20,
    )
    # Auto-generated 28-char Self lineage_id (`lin_<24hex>`) stored via `lin:<id>` (32 chars)
    social_lineage = str(social_res["lineage_id"])
    assert social_lineage.startswith("lin_") and len(social_lineage) == 28
    z2_social_fact = svc.owner.record_fact(
        source="minecraft",
        category="event",
        topic="深层矿洞挖钻回顾",
        text="BOISER 得知哈基米在深层矿洞挖到了钻石。",
        tags=["minecraft", f"lin:{social_lineage}"],
        now=BASE_TS + 70,
    )

    with TestClient(app) as client:
        # Overview stats
        ov = client.get("/api/overview", headers=auth_header(INSPECTOR_TOKEN))
        assert ov.status_code == 200
        ov_data = ov.json()
        assert ov_data["self"]["self_events_count"] == 2
        assert ov_data["self"]["self_facts_count"] == 2
        assert ov_data["self"]["self_personal_count"] == 1
        assert ov_data["self"]["self_social_count"] == 1
        assert ov_data["self"]["self_with_public_lens"] == 1
        assert ov_data["world"]["public_experiences_count"] == 2

        # GET /api/self/facts with filters
        all_self = client.get("/api/self/facts", headers=auth_header(INSPECTOR_TOKEN))
        assert all_self.status_code == 200
        assert all_self.json()["total"] == 2

        only_social = client.get(
            "/api/self/facts?tier=self_social&domain_scope=minecraft:server:main&source=minecraft&limit=10",
            headers=auth_header(INSPECTOR_TOKEN),
        )
        assert only_social.status_code == 200
        social_items = only_social.json()["items"]
        assert len(social_items) == 1
        assert social_items[0]["id"] == social_res["fact_id"]
        assert social_items[0]["visibility_tier"] == "self_social"
        assert social_items[0]["has_public_lens"] is False

        only_personal = client.get(
            "/api/self/facts?tier=self_personal",
            headers=auth_header(INSPECTOR_TOKEN),
        )
        assert only_personal.status_code == 200
        personal_items = only_personal.json()["items"]
        assert [it["id"] for it in personal_items] == [personal_res["fact_id"]]
        assert personal_items[0]["has_public_lens"] is True
        assert personal_items[0]["public_summary"] == pub_summary_text
        assert personal_items[0]["public_experience_id"] == pub_res["id"]

        # GET /api/world/experiences
        world_exp = client.get("/api/world/experiences", headers=auth_header(INSPECTOR_TOKEN))
        assert world_exp.status_code == 200
        pub_items = world_exp.json()["items"]
        assert len(pub_items) == 2
        pub_by_id = {it["id"]: it for it in pub_items}
        assert pub_by_id[pub_res["id"]]["lineage_id"] == shared_lineage
        assert pub_by_id[standalone_pub_res["id"]]["lineage_id"] == "lin_standalone_world_only"

        # GET /api/constellation (+ /api/graph/constellation parity)
        const_resp = client.get(
            "/api/constellation?refresh=true", headers=auth_header(INSPECTOR_TOKEN)
        )
        assert const_resp.status_code == 200
        graph = const_resp.json()
        nodes_by_id = {n["id"]: n for n in graph["nodes"]}

        self_personal_nid = f"self:{personal_res['fact_id']}"
        self_social_nid = f"self:{social_res['fact_id']}"
        folded_pub_nid = f"pubexp:{pub_res['id']}"
        standalone_pub_nid = f"pubexp:{standalone_pub_res['id']}"
        z2_nid = f"fact:{z2_fact['id']}"
        z2_social_nid = f"fact:{z2_social_fact['id']}"

        # Single-Star Dual-Lens folding: matching public_experience folds directly onto self_fact
        assert self_personal_nid in nodes_by_id
        sp_node = nodes_by_id[self_personal_nid]
        assert sp_node["kind"] == "self_fact"
        assert sp_node["zone"] == "self"
        assert sp_node["visibility_tier"] == "self_personal"
        assert sp_node["domain_scope"] == "minecraft:server:main"
        assert sp_node["lineage_id"] == shared_lineage
        assert sp_node["source_badge"] == "[Self]"
        assert sp_node["has_public_lens"] is True
        assert sp_node["public_summary"] == pub_summary_text
        assert sp_node["public_experience_id"] == pub_res["id"]
        assert sp_node["meta"]["has_public_lens"] is True
        assert sp_node["meta"]["public_summary"] == pub_summary_text
        assert sp_node["meta"]["public_experience_id"] == pub_res["id"]
        # ZERO duplicate pubexp:<id> node when folded onto a parent self_fact
        assert folded_pub_nid not in nodes_by_id

        assert self_social_nid in nodes_by_id
        ss_node = nodes_by_id[self_social_nid]
        assert ss_node["kind"] == "self_fact"
        assert ss_node["zone"] == "self"
        assert ss_node["visibility_tier"] == "self_social"
        assert ss_node["has_public_lens"] is False
        assert ss_node["public_summary"] == ""
        assert ss_node["public_experience_id"] is None
        assert ss_node["meta"]["has_public_lens"] is False

        # Standalone public_experience without matching self_fact still renders
        assert standalone_pub_nid in nodes_by_id
        assert nodes_by_id[standalone_pub_nid]["kind"] == "public_experience"
        assert nodes_by_id[standalone_pub_nid]["zone"] == 0
        assert nodes_by_id[standalone_pub_nid]["lineage_id"] == "lin_standalone_world_only"
        assert nodes_by_id[standalone_pub_nid]["source_badge"] == "[Z0]"

        assert graph["stats"]["self_with_public_lens"] == 1
        assert graph["counts"]["self_with_public_lens"] == 1

        projection_edges = [e for e in graph["edges"] if e["kind"] == "projection"]
        pairs = {(e["source"], e["target"]) for e in projection_edges}
        assert (self_personal_nid, folded_pub_nid) not in pairs
        assert (z2_nid, self_personal_nid) in pairs
        assert nodes_by_id[z2_social_nid]["lineage_id"] == social_lineage
        assert (z2_social_nid, self_social_nid) in pairs
        assert (self_social_nid, folded_pub_nid) not in pairs
        assert (self_social_nid, standalone_pub_nid) not in pairs

        # Diagnostics.overview() helper parity
        diag = MemoryDiagnostics(svc)
        ov_helper = diag.overview()
        assert ov_helper["self"]["self_facts_count"] == 2
        assert ov_helper["self"]["self_with_public_lens"] == 1
        assert ov_helper["world"]["public_experiences_count"] == 2


def test_inspector_ui_assets_expose_domain_filters_and_accurate_labels(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key)
    app = create_inspector_app(svc.s, service=svc)

    with TestClient(app) as client:
        html = client.get("/").text
        for domain in ("all", "owner", "self", "sessions", "world"):
            assert f'data-domain="{domain}"' in html
        assert "主人私有 (Z2)" in html
        assert "自身记忆 (Self)" in html
        assert "会话记忆 (Z1)" in html
        assert "公共世界 (Z0)" in html
        assert "知识舱" in html

        hud_js = client.get("/static/graph_hud.js").text
        assert "self_fact" in hud_js
        assert "public_experience" in hud_js
        assert "自身记忆" in hud_js
        assert "公共经历" in hud_js
        assert "会话记忆" in hud_js
        assert "自身完整记忆" in hud_js
        assert "对外公开切面" in hud_js
        assert "has_public_lens" in hud_js
        assert "setDomainView" in hud_js

        const_js = client.get("/static/constellation.js").text
        assert "群聊卫星星团" not in const_js
        assert "社交会话星团" in const_js
        assert "自身记忆轨道" not in const_js
        assert "公共经历星团" not in const_js
        assert "setDomainView" in const_js
        assert "isSelfNebula" in const_js
        assert "has_public_lens" in const_js

        layout_js = client.get("/static/galaxy_layout.js").text
        assert "self_orbit" not in layout_js
        assert "world_orbit" not in layout_js
        assert "isSelfNebula" in layout_js
        assert "self_cluster_id" in layout_js
        assert "MC 探险与成长" not in layout_js
        assert "B站冲浪与见闻" not in layout_js

        exp_js = client.get("/static/views_explorer.js").text
        assert "/api/self/facts" in exp_js
        assert "/api/world/experiences" in exp_js
        assert "个人经历" in exp_js
        assert "场域社交" in exp_js
        assert "domain_scope" in exp_js
        assert "公开经历" in exp_js
        assert "公开切面" in exp_js
        assert "可公开" in exp_js
        assert "仅自身" in exp_js

        ov_js = client.get("/static/views_overview_checkup.js").text
        assert "自身记忆" in ov_js
        assert "公开经历" in ov_js
        assert "具备公开切面" in ov_js
        assert "会话记忆" in ov_js
        assert "群聊记忆" not in ov_js

        # CSP / XSS hygiene: zero innerHTML or external CDNs in updated JS files
        for asset in (
            "/static/graph_hud.js",
            "/static/constellation.js",
            "/static/galaxy_layout.js",
            "/static/topic_map.js",
            "/static/views_explorer.js",
            "/static/views_overview_checkup.js",
        ):
            src = client.get(asset).text
            assert "innerHTML" not in src
            assert "outerHTML" not in src
            assert "insertAdjacentHTML" not in src
            assert "https://cdn" not in src


def _unit_vec_blob(vals: list[float]) -> bytes:
    import numpy as np

    from hakimi_memory.vault import pack_semantic_vector

    arr = np.asarray(vals, dtype=np.float32)
    nrm = float(np.linalg.norm(arr))
    if nrm > 1e-8:
        arr = arr / nrm
    return pack_semantic_vector(arr.tolist())


def test_self_hybrid_topic_homing_invariants_and_tier_parity(
    tmp_path: Path, vault_key: str
) -> None:
    """Plan A: Self Memory Hybrid Topic Homing, zero Zone-2 pollution, and galaxy/full parity."""
    import json
    import math

    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    # Seed 3 clean orthogonal Zone-2 topics (2 facts per topic => deterministic group_count == 3)
    v_t0_a = _unit_vec_blob([1.0, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_t0_b = _unit_vec_blob([1.0, -0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_t1_a = _unit_vec_blob([0.0, 1.0, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_t1_b = _unit_vec_blob([0.0, 1.0, -0.05, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_t2_a = _unit_vec_blob([0.0, 0.0, 1.0, 0.05, 0.0, 0.0, 0.0, 0.0])
    v_t2_b = _unit_vec_blob([0.0, 0.0, 1.0, -0.05, 0.0, 0.0, 0.0, 0.0])

    lineage_t2 = "lin_self_topic2_bridge"

    f0_a = svc.owner.record_fact(
        source="antigravity_mac",
        category="architecture",
        topic="内存索引架构",
        text="BOISER 与 哈基米 讨论混合检索架构设计。",
        entities=["BOISER", "哈基米"],
        embedding=v_t0_a,
        now=BASE_TS,
    )
    svc.owner.record_fact(
        source="antigravity_mac",
        category="architecture",
        topic="索引缓存策略",
        text="BOISER 优化了只读内存索引。",
        entities=["BOISER", "哈基米"],
        embedding=v_t0_b,
        now=BASE_TS + 1,
    )
    f1_a = svc.owner.record_fact(
        source="antigravity_mac",
        category="project",
        topic="Blender 三维布景",
        text="在 Blender 中导入骨骼动画与灯光布景。",
        entities=["Blender"],
        embedding=v_t1_a,
        now=BASE_TS + 2,
    )
    svc.owner.record_fact(
        source="antigravity_mac",
        category="project",
        topic="Blender 渲染管线",
        text="Blender Eevee 渲染 24fps 质检视频。",
        entities=["Blender"],
        embedding=v_t1_b,
        now=BASE_TS + 3,
    )
    f2_a = svc.owner.record_fact(
        source="antigravity_mac",
        category="milestone",
        topic="MC 石英灯塔回顾",
        text="BOISER 记录了石英灯塔的落成。",
        tags=[f"lineage:{lineage_t2}"],
        embedding=v_t2_a,
        now=BASE_TS + 4,
    )
    svc.owner.record_fact(
        source="antigravity_mac",
        category="event",
        topic="MC 农场扩展",
        text="在主世界扩建了自动化小麦农场。",
        embedding=v_t2_b,
        now=BASE_TS + 5,
    )

    # Baseline Zone-2 topic_map BEFORE any self_facts exist (zero-pollution baseline)
    g_before = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, refresh=True, now=BASE_TS + 50
    )
    topic_map_before = g_before["topic_map"]
    assert topic_map_before["group_count"] == 3
    by_node_before = topic_map_before["by_node"]
    tid0 = by_node_before[f"fact:{f0_a['id']}"][0]
    tid1 = by_node_before[f"fact:{f1_a['id']}"][0]
    tid2 = by_node_before[f"fact:{f2_a['id']}"][0]
    assert len({tid0, tid1, tid2}) == 3

    # 1) High-similarity self_personal aligned with Topic 0 (+ slight blend toward Topic 1)
    sf_sem_high = svc.self_store.record_experience(
        source="antigravity_mac",
        topic="检索架构感悟",
        text="独立思考了内存索引的召回精度。",
        visibility_tier="self_personal",
        embedding=_unit_vec_blob([0.96, 0.08, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        now=BASE_TS + 10,
    )

    # 2) Secondary-topic dual blend (Topic 0 primary, Topic 1 secondary >= 0.55 * best_sim)
    sf_sem_dual = svc.self_store.record_experience(
        source="antigravity_mac",
        topic="架构与三维联动",
        text="把检索架构和三维渲染结合起来。",
        visibility_tier="self_personal",
        embedding=_unit_vec_blob([0.74, 0.67, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        now=BASE_TS + 11,
    )

    # 3) Orthogonal self_personal along dim 4 => best_sim ~ 0 => independent
    sf_orth = svc.self_store.record_experience(
        source="song_studio",
        topic="夜间吉他随想",
        text="自己弹了一段即兴清音吉他。",
        visibility_tier="self_personal",
        embedding=_unit_vec_blob([0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]),
        now=BASE_TS + 12,
    )

    # 4) self_social with moderate cosine (~0.26: above 0.22 personal, BELOW 0.34 social!)
    # With mean ~ [1/3, 1/3, 1/3, 0...], vector [0.55, 0.25, 0.25, 0, 0, 0.75, 0, 0] gives
    # centered cosine ~0.26 against tid0 (< 0.34, > 0.05).
    v_social_mid = _unit_vec_blob([0.55, 0.25, 0.25, 0.0, 0.0, 0.75, 0.0, 0.0])
    sf_social_mid = svc.self_store.record_experience(
        source="minecraft",
        topic="服务器闲聊片段",
        text="和同服好友闲聊架构梗。",
        visibility_tier="self_social",
        domain_scope="minecraft:server:alpha",
        participants=["ServerPal"],
        embedding=v_social_mid,
        now=BASE_TS + 13,
    )

    # 5) self_social with strong alignment (> 0.34) => homed via semantic
    sf_social_strong = svc.self_store.record_experience(
        source="minecraft",
        topic="同服农场共建",
        text="和朋友一起在主世界建自动化农场。",
        visibility_tier="self_social",
        domain_scope="minecraft:server:alpha",
        participants=["ServerPal"],
        embedding=_unit_vec_blob([0.0, 0.0, 0.98, 0.0, 0.0, 0.2, 0.0, 0.0]),
        now=BASE_TS + 14,
    )

    # 6) lineage_id projection WITHOUT semantic vector (legacy hash only) => homed via lineage
    sf_lineage = svc.self_store.record_experience(
        source="minecraft",
        topic="石英灯塔施工日志",
        text="一步步堆好了灯塔顶部。",
        visibility_tier="self_personal",
        lineage_id=lineage_t2,
        embedding=None,
        now=BASE_TS + 15,
    )

    # 7) Non-core entity fallback WITHOUT semantic vector => homed via entity -> tid1 (@Blender)
    sf_entity_ok = svc.self_store.record_experience(
        source="blender_lab",
        topic="三维材质实验",
        text="测试新的节点材质着色器。",
        visibility_tier="self_personal",
        entities=["Blender"],
        embedding=None,
        now=BASE_TS + 16,
    )

    # 8) Core-only entities (BOISER / 哈基米 / Hakimi) WITHOUT semantic vector => stays independent!
    sf_entity_core_only = svc.self_store.record_experience(
        source="daily",
        topic="日常小记",
        text="普通日常随手记。",
        visibility_tier="self_personal",
        entities=["BOISER", "哈基米", "Hakimi"],
        embedding=None,
        now=BASE_TS + 17,
    )

    g_full = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, tier="full", refresh=True, now=BASE_TS + 50
    )

    # HARD INVARIANT 1: Zone-2 topic_map MUST BE BYTE-FOR-BYTE IDENTICAL after adding self_facts!
    assert g_full["topic_map"] == topic_map_before
    assert not any(k.startswith("self:") for k in g_full["topic_map"]["by_node"])

    # HARD INVARIANT 2: Graph is 100% JSON-serializable (no raw numpy vectors leaked)
    json.dumps(g_full)

    nodes_full = {n["id"]: n for n in g_full["nodes"]}

    # Verify Case 1: High-sim self_personal
    m1 = nodes_full[f"self:{sf_sem_high['fact_id']}"]["meta"]
    assert m1["homing_mode"] == "homed"
    assert m1["homing_source"] == "semantic"
    assert m1["primary_topic_id"] == tid0
    assert isinstance(m1["topic_affinity_score"], float) and m1["topic_affinity_score"] >= 0.85
    assert isinstance(m1["topic_affinity_angle"], float)
    assert -math.pi <= m1["topic_affinity_angle"] <= math.pi
    assert isinstance(m1["semantic_coord"], list) and len(m1["semantic_coord"]) == 2
    assert all(-1.0 <= c <= 1.0 for c in m1["semantic_coord"])

    # Verify Case 2: Dual-topic secondary detection
    m2 = nodes_full[f"self:{sf_sem_dual['fact_id']}"]["meta"]
    assert m2["homing_mode"] == "homed"
    assert m2["homing_source"] == "semantic"
    assert m2["primary_topic_id"] == tid0
    assert m2["secondary_topic_id"] == tid1

    # Verify Case 3: Orthogonal self_personal stays independent
    m3 = nodes_full[f"self:{sf_orth['fact_id']}"]["meta"]
    assert m3["homing_mode"] == "independent"
    assert m3["homing_source"] == "none"
    assert m3["primary_topic_id"] is None

    # Verify Case 4: self_social below 0.34 stays independent, keeps orientation angle hint
    m4 = nodes_full[f"self:{sf_social_mid['fact_id']}"]["meta"]
    assert m4["homing_mode"] == "independent"
    assert m4["homing_source"] == "none"
    assert m4["primary_topic_id"] == tid0
    assert isinstance(m4["topic_affinity_score"], float)
    assert 0.05 < m4["topic_affinity_score"] < 0.34
    assert isinstance(m4["topic_affinity_angle"], float)

    # Verify Case 5: self_social above 0.34 homes via semantic
    m5 = nodes_full[f"self:{sf_social_strong['fact_id']}"]["meta"]
    assert m5["homing_mode"] == "homed"
    assert m5["homing_source"] == "semantic"
    assert m5["primary_topic_id"] == tid2
    assert isinstance(m5["topic_affinity_score"], float) and m5["topic_affinity_score"] >= 0.34

    # Verify Case 6: lineage_id forces homed via lineage even without semantic vector
    m6 = nodes_full[f"self:{sf_lineage['fact_id']}"]["meta"]
    assert m6["homing_mode"] == "homed"
    assert m6["homing_source"] == "lineage"
    assert m6["primary_topic_id"] == tid2
    assert m6["topic_affinity_score"] == 1.0
    assert isinstance(m6["topic_affinity_angle"], float)
    assert m6["semantic_coord"] is None

    # Verify Case 7: Non-core entity fallback homes to @Blender's topic (tid1)
    m7 = nodes_full[f"self:{sf_entity_ok['fact_id']}"]["meta"]
    assert m7["homing_mode"] == "homed"
    assert m7["homing_source"] == "entity"
    assert m7["primary_topic_id"] == tid1
    assert m7["topic_affinity_score"] == 1.0
    assert m7["semantic_coord"] is None

    # Verify Case 8: Core hubs (BOISER / 哈基米 / Hakimi) MUST NOT trigger entity homing
    m8 = nodes_full[f"self:{sf_entity_core_only['fact_id']}"]["meta"]
    assert m8["homing_mode"] == "independent"
    assert m8["homing_source"] == "none"
    assert m8["primary_topic_id"] is None

    # Verify homed self_fact nodes clear self_cluster_* fields
    for homed_meta in (m1, m2, m5, m6, m7):
        assert homed_meta["self_cluster_id"] is None
        assert homed_meta["self_cluster_label"] is None
        assert homed_meta["self_cluster_terms"] == []
        assert homed_meta["self_cluster_angle"] is None

    # Verify small independent set (< 6 vectorized nodes) falls back cleanly to self_general
    for ind_meta in (m3, m4, m8):
        assert ind_meta["self_cluster_id"] == "self_general"
        assert ind_meta["self_cluster_label"] == "哈基米自身记忆"
        assert ind_meta["self_cluster_terms"] == ["独立记忆"]
        assert ind_meta["self_cluster_angle"] == m4["topic_affinity_angle"]

    # HARD INVARIANT 4: tier="galaxy" preserves every self_fact & homing/cluster meta identically!
    g_galaxy = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, tier="galaxy", refresh=False, now=BASE_TS + 50
    )
    nodes_galaxy = {n["id"]: n for n in g_galaxy["nodes"]}
    homing_keys = (
        "homing_mode",
        "homing_source",
        "primary_topic_id",
        "secondary_topic_id",
        "topic_affinity_score",
        "topic_affinity_angle",
        "semantic_coord",
        "self_cluster_id",
        "self_cluster_label",
        "self_cluster_terms",
        "self_cluster_angle",
    )
    self_ids_full = {nid for nid, n in nodes_full.items() if n["kind"] == "self_fact"}
    self_ids_galaxy = {nid for nid, n in nodes_galaxy.items() if n["kind"] == "self_fact"}
    assert self_ids_galaxy == self_ids_full
    for snid in self_ids_full:
        for hk in homing_keys:
            assert nodes_galaxy[snid]["meta"][hk] == nodes_full[snid]["meta"][hk]


def test_self_homing_single_topic_fallback(tmp_path: Path, vault_key: str) -> None:
    """When Zone 2 has group_count == 1, single-topic cosine >= 0.45 homes self_personal only."""
    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    v_only = _unit_vec_blob([1.0, 0.0, 0.0, 0.0])
    svc.owner.record_fact(
        source="antigravity_mac",
        category="project",
        topic="唯一主题事实",
        text="单一聚类主题测试。",
        embedding=v_only,
        now=BASE_TS,
    )

    sf_match = svc.self_store.record_experience(
        source="antigravity_mac",
        topic="高度一致自身经历",
        text="和唯一主题完全一致。",
        visibility_tier="self_personal",
        embedding=_unit_vec_blob([0.9, 0.4359, 0.0, 0.0]),
        now=BASE_TS + 5,
    )
    sf_social = svc.self_store.record_experience(
        source="minecraft",
        topic="场域社交经历",
        text="即使相似也不在单主题语义兜底中归巢。",
        visibility_tier="self_social",
        domain_scope="minecraft:server:s1",
        participants=["Friend1"],
        embedding=v_only,
        now=BASE_TS + 6,
    )
    sf_orth = svc.self_store.record_experience(
        source="song_studio",
        topic="正交经历",
        text="完全无关的自身经历。",
        visibility_tier="self_personal",
        embedding=_unit_vec_blob([0.0, 1.0, 0.0, 0.0]),
        now=BASE_TS + 7,
    )

    g = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, refresh=True, now=BASE_TS + 20
    )
    assert g["topic_map"]["group_count"] == 1
    nodes = {n["id"]: n for n in g["nodes"]}

    mm = nodes[f"self:{sf_match['fact_id']}"]["meta"]
    assert mm["homing_mode"] == "homed"
    assert mm["homing_source"] == "semantic"
    assert mm["primary_topic_id"] == 0
    assert mm["topic_affinity_score"] is not None and mm["topic_affinity_score"] >= 0.45
    assert mm["semantic_coord"] == [0.0, 0.0]

    ms = nodes[f"self:{sf_social['fact_id']}"]["meta"]
    assert ms["homing_mode"] == "independent"
    assert ms["homing_source"] == "none"

    mo = nodes[f"self:{sf_orth['fact_id']}"]["meta"]
    assert mo["homing_mode"] == "independent"
    assert mo["homing_source"] == "none"


def test_zone_k_auto_entity_manual_related_and_cross_modal_memory_linking(
    tmp_path: Path, vault_key: str
) -> None:
    """Zone K emits auto entity mentions, manual related_memory_ids, cross-modal Top-3 links,
    and preserves every knowledge_memory / knowledge_entity edge identically in tier='galaxy'."""
    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    # Basis vectors in R^8 for raw unified multimodal cosine checks
    v_portrait = _unit_vec_blob([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_sim_92 = _unit_vec_blob([0.92, 0.3919, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_sim_85 = _unit_vec_blob([0.85, 0.0, 0.5268, 0.0, 0.0, 0.0, 0.0, 0.0])
    v_sim_78 = _unit_vec_blob([0.78, 0.0, 0.0, 0.6258, 0.0, 0.0, 0.0, 0.0])
    v_sim_66 = _unit_vec_blob([0.66, 0.0, 0.0, 0.0, 0.7513, 0.0, 0.0, 0.0])
    v_sim_57 = _unit_vec_blob([0.57, 0.0, 0.0, 0.0, 0.0, 0.8216, 0.0, 0.0])
    v_orth = _unit_vec_blob([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0])

    # Seed Zone 2 entities (@哈基米, @BOISER, @Blender, @DX4600) + facts + notebook + self_fact
    nb_res = svc.owner.add_notebook_entry(
        section="pinned_contract",
        title="哈基米人设小本本",
        content="紫发粉金异色瞳猫耳少女，佩戴星形发饰。",
        embedding=v_portrait,
        created_at=BASE_TS,
    )
    nb_nid = f"notebook:{nb_res['entry']['id']}"

    f_high1 = svc.owner.record_fact(
        source="antigravity_mac",
        category="identity",
        topic="哈基米立绘特征",
        text="哈基米拥有紫发与粉金异色瞳。",
        entities=["哈基米", "BOISER"],
        embedding=v_sim_92,
        now=BASE_TS + 1,
    )
    f_high2 = svc.owner.record_fact(
        source="antigravity_mac",
        category="project",
        topic="Blender 三维立绘模型",
        text="在 Blender 里制作了猫耳少女的三维形象。",
        entities=["Blender"],
        embedding=v_sim_78,
        now=BASE_TS + 2,
    )
    f_high3 = svc.owner.record_fact(
        source="antigravity_mac",
        category="infra",
        topic="DX4600 渲染归档",
        text="立绘成品备份在 DX4600 NAS。",
        entities=["DX4600"],
        embedding=v_sim_66,
        now=BASE_TS + 3,
    )
    f_mid = svc.owner.record_fact(
        source="antigravity_mac",
        category="project",
        topic="边界相似度事实",
        text="用于校验跨模态 0.52 与文本 0.62 阈值差异。",
        embedding=v_sim_57,
        now=BASE_TS + 4,
    )
    f_orth = svc.owner.record_fact(
        source="antigravity_mac",
        category="infra",
        topic="完全正交运维记录",
        text="路由器防火墙端口策略。",
        embedding=v_orth,
        now=BASE_TS + 5,
    )

    sf_portrait = svc.self_store.record_experience(
        source="self",
        topic="自拍星形发饰",
        text="很喜欢自己戴星形发饰的样子。",
        visibility_tier="self_personal",
        embedding=v_sim_85,
        now=BASE_TS + 6,
    )
    sf_nid = f"self:{sf_portrait['fact_id']}"

    # Discover entity node IDs from baseline graph
    g_base = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, refresh=True, now=BASE_TS + 10
    )
    ent_by_name = {
        str(n["meta"]["entity_name"]).casefold(): n["id"]
        for n in g_base["nodes"]
        if n["kind"] == "entity"
    }
    hakimi_enid = ent_by_name["哈基米"]
    boiser_enid = ent_by_name["boiser"]
    blender_enid = ent_by_name["blender"]
    dx_enid = ent_by_name["dx4600"]

    # Knowledge Doc 1: Image portrait (manual notebook + auto entity mentions + cross-modal Top 3)
    k_img = svc.knowledge.upsert_document_with_chunks(
        title="Hakimi 紫发立绘原画",
        summary="使用 Blender 渲染并存档的高清立绘。",
        origin="imported_file",
        category="concept",
        modality="image",
        tags=["DX4600"],
        entities=[],
        related_memory_ids=[nb_nid],
        chunks=[
            {
                "modality": "image",
                "text": "Hakimi 紫发猫耳立绘",
                "vector": v_portrait,
            }
        ],
        now=BASE_TS + 20,
    )["doc"]
    k_img_nid = f"knowledge:{k_img['id']}"

    # Knowledge Doc 2: Text doc with vector v_portrait (threshold 0.62: links >= 0.62, skips 0.57)
    k_txt = svc.knowledge.upsert_document_with_chunks(
        title="角色美术规范",
        summary="记录配色与发饰规范。",
        origin="manual_note",
        category="concept",
        modality="markdown",
        chunks=[
            {
                "modality": "text",
                "text": "配色规范",
                "vector": v_portrait,
            }
        ],
        now=BASE_TS + 21,
    )["doc"]
    k_txt_nid = f"knowledge:{k_txt['id']}"

    # Knowledge Doc 3: Explicit entity + manual entity related_memory_id (dedup & weight priority)
    k_prio = svc.knowledge.upsert_document_with_chunks(
        title="BOISER 的 Blender 手册",
        summary="BOISER 整理的 Blender 操作指南。",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        entities=["Blender"],
        related_memory_ids=[boiser_enid],
        chunks=[{"modality": "text", "text": "操作指南"}],
        now=BASE_TS + 22,
    )["doc"]
    k_prio_nid = f"knowledge:{k_prio['id']}"

    g_full = diag.build_constellation_graph(
        include_topics=True, include_knowledge=True, tier="full", refresh=True, now=BASE_TS + 50
    )
    nodes_full = {n["id"]: n for n in g_full["nodes"]}
    edges_full = g_full["edges"]

    # 1. Verify related_memory_ids persisted in knowledge node meta
    assert nodes_full[k_img_nid]["meta"]["related_memory_ids"] == [nb_nid]

    # 2. Verify auto entity mentions on Image Doc (@哈基米 via "Hakimi", @Blender, @DX4600)
    img_ent_edges = {
        e["target"]: e
        for e in edges_full
        if e["kind"] == "knowledge_entity" and e["source"] == k_img_nid
    }
    assert hakimi_enid in img_ent_edges
    assert blender_enid in img_ent_edges
    assert dx_enid in img_ent_edges
    for enid in (hakimi_enid, blender_enid, dx_enid):
        assert img_ent_edges[enid]["meta"]["link_source"] == "auto_mention"
        assert img_ent_edges[enid]["weight"] == 0.58

    # 3. Verify manual + cross-modal knowledge_memory edges on Image Doc
    img_mem_edges = [
        e for e in edges_full if e["kind"] == "knowledge_memory" and e["source"] == k_img_nid
    ]
    manual_edges = [e for e in img_mem_edges if e["meta"].get("link_source") == "manual"]
    auto_cm_edges = [e for e in img_mem_edges if e["meta"].get("link_source") == "cross_modal"]

    assert len(manual_edges) == 1
    assert manual_edges[0]["target"] == nb_nid
    assert manual_edges[0]["relation"] == "手动关联"
    assert manual_edges[0]["weight"] == 0.88
    assert manual_edges[0]["meta"]["target_kind"] == "notebook"

    # Auto cross-modal skips manually linked notebook, capped at Top 3 highest sims:
    # f_high1 (0.92), sf_portrait (0.85), f_high2 (0.78); skips f_high3 (0.66), f_mid, f_orth.
    assert len(auto_cm_edges) == 3
    auto_cm_targets = [e["target"] for e in auto_cm_edges]
    assert auto_cm_targets == [f"fact:{f_high1['id']}", sf_nid, f"fact:{f_high2['id']}"]
    assert f"fact:{f_high3['id']}" not in auto_cm_targets
    assert f"fact:{f_orth['id']}" not in auto_cm_targets
    assert all(e["relation"].startswith("跨模态关联 ") for e in auto_cm_edges)
    assert auto_cm_edges[1]["meta"]["target_kind"] == "self_fact"

    # 4. Text modality threshold (0.62): Top 3 are notebook (1.0), f_high1 (0.92), sf (0.85)
    txt_mem_edges = [
        e for e in edges_full if e["kind"] == "knowledge_memory" and e["source"] == k_txt_nid
    ]
    assert len(txt_mem_edges) == 3
    assert all(e["meta"]["link_source"] == "semantic" for e in txt_mem_edges)
    assert all(e["relation"].startswith("语义关联 ") for e in txt_mem_edges)
    assert f"fact:{f_mid['id']}" not in {e["target"] for e in txt_mem_edges}

    # Low-sim text doc (< 0.62) emits zero semantic links, while image (>= 0.52) links cross-modal
    v_orth_57 = _unit_vec_blob([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.57, 0.8216])
    k_txt_57 = svc.knowledge.upsert_document_with_chunks(
        title="弱相关纯文本",
        summary="余弦 0.57 不应触发文本语义关联。",
        origin="manual_note",
        category="concept",
        modality="markdown",
        chunks=[{"modality": "text", "text": "弱相关", "vector": v_orth_57}],
        now=BASE_TS + 24,
    )["doc"]
    k_img_57 = svc.knowledge.upsert_document_with_chunks(
        title="跨模态图片 0.57",
        summary="余弦 0.57 应触发跨模态关联。",
        origin="imported_file",
        category="concept",
        modality="image",
        chunks=[{"modality": "image", "text": "图片", "vector": v_orth_57}],
        now=BASE_TS + 25,
    )["doc"]

    g_full2 = diag.build_constellation_graph(
        include_topics=True, include_knowledge=True, tier="full", refresh=True, now=BASE_TS + 60
    )
    edges_full2 = g_full2["edges"]
    assert not any(
        e["kind"] == "knowledge_memory" and e["source"] == f"knowledge:{k_txt_57['id']}"
        for e in edges_full2
    )
    img57_edges = [
        e
        for e in edges_full2
        if e["kind"] == "knowledge_memory" and e["source"] == f"knowledge:{k_img_57['id']}"
    ]
    assert [e["target"] for e in img57_edges] == [f"fact:{f_orth['id']}"]
    assert img57_edges[0]["meta"]["link_source"] == "cross_modal"

    # 5. Verify manual > explicit > auto_mention deduplication & weights on k_prio
    prio_ent_edges = [
        e for e in edges_full2 if e["kind"] == "knowledge_entity" and e["source"] == k_prio_nid
    ]
    prio_by_target = {e["target"]: e for e in prio_ent_edges}
    assert len(prio_ent_edges) == len(prio_by_target)  # zero duplicate edges
    assert prio_by_target[boiser_enid]["meta"]["link_source"] == "manual"
    assert prio_by_target[boiser_enid]["weight"] == 0.85
    assert prio_by_target[blender_enid]["meta"]["link_source"] == "explicit"
    assert prio_by_target[blender_enid]["weight"] == 0.70

    # 6. Verify fallback alias `notebook:main` resolves to primary pinned notebook:nb_* node
    # and deduplicates cleanly against cross-modal auto-linking (zero duplicate edges).
    k_alias = svc.knowledge.upsert_document_with_chunks(
        title="别名小本本测试图",
        summary="验证 notebook:main 兜底别名。",
        origin="imported_file",
        category="concept",
        modality="image",
        related_memory_ids=["notebook:main"],
        chunks=[{"modality": "image", "text": "兜底别名测试", "vector": v_portrait}],
        now=BASE_TS + 26,
    )["doc"]
    k_alias_nid = f"knowledge:{k_alias['id']}"

    g_full3 = diag.build_constellation_graph(
        include_topics=True, include_knowledge=True, tier="full", refresh=True, now=BASE_TS + 65
    )
    alias_mem_edges = [
        e
        for e in g_full3["edges"]
        if e["kind"] == "knowledge_memory" and e["source"] == k_alias_nid
    ]
    alias_manual = [e for e in alias_mem_edges if e["meta"].get("link_source") == "manual"]
    alias_auto = [e for e in alias_mem_edges if e["meta"].get("link_source") == "cross_modal"]
    assert len(alias_manual) == 1
    assert alias_manual[0]["target"] == nb_nid
    assert alias_manual[0]["relation"] == "手动关联"
    assert alias_manual[0]["weight"] == 0.88
    assert alias_manual[0]["meta"]["target_kind"] == "notebook"
    # Auto cross-modal skips the already manually linked primary notebook (zero duplicate!)
    assert nb_nid not in {e["target"] for e in alias_auto}
    assert len(alias_auto) == 3

    # 7. Verify tier="galaxy" preserves ALL knowledge_memory & knowledge_entity edges identically!
    g_galaxy = diag.build_constellation_graph(
        include_topics=True, include_knowledge=True, tier="galaxy", refresh=False, now=BASE_TS + 65
    )
    km_full = [
        (e["source"], e["target"], e["kind"], e["relation"], e["weight"], e["meta"])
        for e in g_full3["edges"]
        if e["kind"] in ("knowledge_memory", "knowledge_entity")
    ]
    km_galaxy = [
        (e["source"], e["target"], e["kind"], e["relation"], e["weight"], e["meta"])
        for e in g_galaxy["edges"]
        if e["kind"] in ("knowledge_memory", "knowledge_entity")
    ]
    assert km_galaxy == km_full
    assert any(item[2] == "knowledge_memory" for item in km_galaxy)


def test_independent_self_semantic_thematic_clustering_and_auto_naming(
    tmp_path: Path, vault_key: str
) -> None:
    """Independent Self memories sharing source='bilibili_surf' cluster semantically by topic,
    auto-name without channel prefixes or hardcoded buckets, preserve Zone-2 zero-pollution,
    and keep exact tier='galaxy' vs tier='full' parity."""
    import json
    import math

    from hakimi_memory.diagnostics import _name_self_cluster

    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    # 1. Seed 3 orthogonal Zone-2 topics in dims 0, 1, 2 (group_count == 3)
    z2_specs = [
        ("内存架构", "混合检索索引架构设计", [1.0, 0.04, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        ("缓存策略", "只读内存索引缓存策略", [1.0, -0.04, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        ("三维布景", "Blender 三维场景与灯光", [0.0, 1.0, 0.04, 0.0, 0.0, 0.0, 0.0, 0.0]),
        ("渲染管线", "Blender 24fps 质检渲染", [0.0, 1.0, -0.04, 0.0, 0.0, 0.0, 0.0, 0.0]),
        ("方块灯塔", "主世界海边石英灯塔建筑", [0.0, 0.0, 1.0, 0.04, 0.0, 0.0, 0.0, 0.0]),
        ("农场扩展", "自动化小麦农场搭建记录", [0.0, 0.0, 1.0, -0.04, 0.0, 0.0, 0.0, 0.0]),
    ]
    for idx, (topic, text, vec) in enumerate(z2_specs):
        svc.owner.record_fact(
            source="antigravity_mac",
            category="project",
            topic=topic,
            text=text,
            embedding=_unit_vec_blob(vec),
            now=BASE_TS + idx,
        )

    g_before = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, tier="full", refresh=True, now=BASE_TS + 100
    )
    topic_map_before = g_before["topic_map"]
    assert topic_map_before["group_count"] == 3

    # 2. Seed 1 homed self_fact (strongly aligned with Zone-2 dim 0)
    sf_homed = svc.self_store.record_experience(
        source="bilibili_surf",
        topic="B站看片：检索索引架构思考",
        text="和主人的内存索引架构非常相关。",
        visibility_tier="self_personal",
        tags=["bilibili_surf", "B站看片"],
        embedding=_unit_vec_blob([0.96, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        now=BASE_TS + 10,
    )

    # 3. Seed 9 independent self_facts ALL with source="bilibili_surf" across 2 distinct topics:
    #    - 5 Esports items (dim 4 + mild dim-0 affinity ~0.12 so homed=False, angle valid)
    #    - 4 Chip/Hardware items (dim 5 + mild dim-1 affinity ~0.12 so homed=False, angle valid)
    esports_specs = [
        (
            "B站看片：为什么英雄联盟LPL今年观赛人数变化这么大",
            [0.22, 0.08, 0.08, 0.0, 0.96, 0.02, 0.0, 0.0],
        ),
        (
            "B站看片：【深度复盘】LPL夏季赛BLG对阵GENG关键团战",
            [0.21, 0.08, 0.08, 0.0, 0.96, -0.02, 0.02, 0.0],
        ),
        (
            "B站看片：S16全球总决赛Faker英雄池深度解析",
            [0.20, 0.08, 0.08, 0.0, 0.95, 0.01, -0.02, 0.0],
        ),
        ("B站看片：LoL电竞战队BLG与GENG战术对比", [0.22, 0.07, 0.08, 0.0, 0.95, -0.01, 0.01, 0.0]),
        (
            "B站看片：LPL春季赛电竞解说经典名场面盘点",
            [0.21, 0.08, 0.07, 0.0, 0.96, 0.0, -0.01, 0.0],
        ),
    ]
    chip_specs = [
        (
            "B站看片：实测英伟达显卡与华为芯片算力对比",
            [0.08, 0.22, 0.08, 0.0, 0.01, 0.96, 0.0, 0.0],
        ),
        (
            "B站看片：【硬核科普】英伟达数据中心芯片功耗揭秘",
            [0.08, 0.21, 0.08, 0.0, -0.01, 0.96, 0.02, 0.0],
        ),
        (
            "B站看片：华为昇腾芯片如何追赶英伟达显卡",
            [0.08, 0.20, 0.08, 0.0, 0.02, 0.95, -0.02, 0.0],
        ),
        (
            "B站看片：数据中心GPU显卡与芯片散热架构解析",
            [0.07, 0.22, 0.08, 0.0, -0.02, 0.95, 0.01, 0.0],
        ),
    ]
    esports_ids: list[str] = []
    for i, (title, vec) in enumerate(esports_specs):
        res = svc.self_store.record_experience(
            source="bilibili_surf",
            topic=title,
            text=f"观看了 {title} 的内容记录。",
            visibility_tier="self_personal",
            tags=["bilibili_surf", "B站看片", "视频"],
            entities=["LPL"] if i < 2 else [],
            embedding=_unit_vec_blob(vec),
            now=BASE_TS + 20 + i,
        )
        esports_ids.append(f"self:{res['fact_id']}")

    chip_ids: list[str] = []
    for i, (title, vec) in enumerate(chip_specs):
        res = svc.self_store.record_experience(
            source="bilibili_surf",
            topic=title,
            text=f"观看了 {title} 的内容记录。",
            visibility_tier="self_personal",
            tags=["bilibili_surf", "B站看片", "视频"],
            entities=["英伟达"] if i < 2 else [],
            embedding=_unit_vec_blob(vec),
            now=BASE_TS + 30 + i,
        )
        chip_ids.append(f"self:{res['fact_id']}")

    # Non-vector independent node sharing entity "LPL" attaches to Esports cluster
    sf_nonvec_lpl = svc.self_store.record_experience(
        source="bilibili_surf",
        topic="B站看片：LPL转会期传闻随手记",
        text="记录一条无语义向量的LPL转会信息。",
        visibility_tier="self_personal",
        tags=["bilibili_surf"],
        entities=["LPL"],
        embedding=None,
        now=BASE_TS + 40,
    )
    # Non-vector independent node with only core/channel tags falls back to self_general
    sf_nonvec_general = svc.self_store.record_experience(
        source="bilibili_surf",
        topic="B站看片：随手刷到的风景短片",
        text="没有特定标签的零散记录。",
        visibility_tier="self_personal",
        tags=["bilibili_surf", "哈基米"],
        entities=["BOISER"],
        embedding=None,
        now=BASE_TS + 41,
    )

    g_full = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, tier="full", refresh=True, now=BASE_TS + 100
    )

    # HARD INVARIANT 1: Zone-2 topic_map has zero pollution
    assert g_full["topic_map"] == topic_map_before
    assert not any(k.startswith("self:") for k in g_full["topic_map"]["by_node"])

    # HARD INVARIANT 2: 100% JSON serializable (zero raw vector leakage)
    json.dumps(g_full)

    nodes_full = {n["id"]: n for n in g_full["nodes"]}

    # Verify homed self_fact keeps null/empty cluster metadata
    homed_meta = nodes_full[f"self:{sf_homed['fact_id']}"]["meta"]
    assert homed_meta["homing_mode"] == "homed"
    assert homed_meta["self_cluster_id"] is None
    assert homed_meta["self_cluster_label"] is None
    assert homed_meta["self_cluster_terms"] == []
    assert homed_meta["self_cluster_angle"] is None

    # Verify Esports (5 + 1 non-vector LPL = 6) -> self_topic_0, Chip (4) -> self_topic_1
    esports_cids = {nodes_full[nid]["meta"]["self_cluster_id"] for nid in esports_ids}
    chip_cids = {nodes_full[nid]["meta"]["self_cluster_id"] for nid in chip_ids}
    assert esports_cids == {"self_topic_0"}
    assert chip_cids == {"self_topic_1"}

    # Non-vector LPL node attached cleanly to Esports cluster; unattached falls back to self_general
    nonvec_lpl_meta = nodes_full[f"self:{sf_nonvec_lpl['fact_id']}"]["meta"]
    assert nonvec_lpl_meta["homing_mode"] == "independent"
    assert nonvec_lpl_meta["self_cluster_id"] == "self_topic_0"

    nonvec_gen_meta = nodes_full[f"self:{sf_nonvec_general['fact_id']}"]["meta"]
    assert nonvec_gen_meta["homing_mode"] == "independent"
    assert nonvec_gen_meta["self_cluster_id"] == "self_general"
    assert nonvec_gen_meta["self_cluster_label"] == "哈基米自身记忆"
    assert nonvec_gen_meta["self_cluster_terms"] == ["独立记忆"]

    # Verify meaningful, non-hardcoded, prefix-free cluster labels/terms & valid angles
    m_esp = nodes_full[esports_ids[0]]["meta"]
    m_chip = nodes_full[chip_ids[0]]["meta"]
    for meta_c in (m_esp, m_chip):
        lbl = meta_c["self_cluster_label"]
        terms = meta_c["self_cluster_terms"]
        ang = meta_c["self_cluster_angle"]
        assert isinstance(lbl, str) and 2 <= len(lbl) <= 20
        assert "B站看片" not in lbl
        assert "B站冲浪" not in lbl
        assert "为什么" not in lbl
        assert isinstance(terms, list) and len(terms) >= 2
        assert all("B站看片" not in t and "bilibili" not in t.lower() for t in terms)
        assert isinstance(ang, float) and math.isfinite(ang)
        assert -math.pi <= ang <= math.pi

    assert "LPL" in m_esp["self_cluster_terms"] or "LPL" in m_esp["self_cluster_label"]
    assert any(k in m_chip["self_cluster_label"] for k in ("英伟达", "芯片", "显卡", "数据中心"))
    assert m_esp["self_cluster_label"] != m_chip["self_cluster_label"]
    assert m_esp["self_cluster_angle"] != m_chip["self_cluster_angle"]

    # HARD INVARIANT 3: Exact tier="galaxy" vs tier="full" parity
    g_galaxy = diag.build_constellation_graph(
        include_topics=True,
        include_knowledge=False,
        tier="galaxy",
        refresh=False,
        now=BASE_TS + 100,
    )
    json.dumps(g_galaxy)
    nodes_galaxy = {n["id"]: n for n in g_galaxy["nodes"]}
    cluster_keys = (
        "homing_mode",
        "self_cluster_id",
        "self_cluster_label",
        "self_cluster_terms",
        "self_cluster_angle",
    )
    for nid, n_full in nodes_full.items():
        if n_full["kind"] != "self_fact":
            continue
        assert nid in nodes_galaxy
        for ck in cluster_keys:
            assert nodes_galaxy[nid]["meta"][ck] == n_full["meta"][ck]

    # Verify CJK phrase subsumption & mixed-token extraction directly via _name_self_cluster
    movie_nodes = [
        {
            "id": "self:m1",
            "label": "B站看片：《流浪地球3》预告解析，信息量爆炸",
            "entities": [],
            "tags": ["B站看片"],
        },
        {
            "id": "self:m2",
            "label": "B站看片：流浪地球3细节逐帧拆解汇总",
            "entities": [],
            "tags": ["bilibili_surf"],
        },
        {
            "id": "self:m3",
            "label": "B站看片：【一口气看完】流浪地球3时间线整理",
            "entities": [],
            "tags": [],
        },
    ]
    ai_nodes = [
        {
            "id": "self:a1",
            "label": "B站看片：GPT-6.3 Astra 编程实测对比",
            "entities": [],
            "tags": [],
        },
        {
            "id": "self:a2",
            "label": "B站看片：GPT-6.3 与 DeepSeek 代码评测",
            "entities": [],
            "tags": [],
        },
        {
            "id": "self:a3",
            "label": "B站看片：DeepSeek 新模型 vs Claude 深度解析",
            "entities": [],
            "tags": [],
        },
    ]
    all_sample = movie_nodes + ai_nodes
    movie_lbl, movie_terms = _name_self_cluster(movie_nodes, all_sample)
    assert "流浪地球3" in movie_lbl
    assert "浪地" not in movie_terms
    assert "B站看片" not in movie_lbl
    assert "一口气" not in movie_lbl

    ai_lbl, ai_terms = _name_self_cluster(ai_nodes, all_sample)
    assert "GPT-6.3" in ai_terms
    assert "DeepSeek" in ai_terms
    assert "GPT-6.3" in ai_lbl and "DeepSeek" in ai_lbl


def test_independent_self_small_set_fallback_to_self_general(
    tmp_path: Path, vault_key: str
) -> None:
    """Fewer than 6 vectorized independent Self nodes cleanly fall back to self_general."""
    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    # 4 independent vectorized self_facts (< 6 threshold) across 2 orthogonal directions
    ids: list[str] = []
    for idx, (topic, vec) in enumerate(
        [
            ("B站看片：手工奶酪发酵原理", [0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]),
            ("B站看片：植物油与炸鸡口感", [0.0, 0.0, 0.0, 0.0, 0.99, 0.1, 0.0, 0.0]),
            ("B站看片：3D打印桌面支架", [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0]),
            ("B站看片：HDMI 2.1 接口科普", [0.0, 0.0, 0.0, 0.0, 0.1, 0.99, 0.0, 0.0]),
        ]
    ):
        res = svc.self_store.record_experience(
            source="bilibili_surf",
            topic=topic,
            text=topic,
            visibility_tier="self_personal",
            embedding=_unit_vec_blob(vec),
            now=BASE_TS + idx,
        )
        ids.append(f"self:{res['fact_id']}")

    g = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, tier="full", refresh=True, now=BASE_TS + 20
    )
    nodes = {n["id"]: n for n in g["nodes"]}
    for snid in ids:
        m = nodes[snid]["meta"]
        assert m["homing_mode"] == "independent"
        assert m["self_cluster_id"] == "self_general"
        assert m["self_cluster_label"] == "哈基米自身记忆"
        assert m["self_cluster_terms"] == ["独立记忆"]
        assert m["self_cluster_angle"] is None


def test_independent_self_singleton_absorption_and_diverse_naming() -> None:
    """Singleton clusters merge into nearest sibling centroid and diverse titles name cleanly."""
    import numpy as np

    from hakimi_memory.diagnostics import _cluster_independent_self_nodes, _name_self_cluster

    # Build 7 independent self_fact nodes:
    # - 3 Food items near dim 0
    # - 3 Horror/Mystery items near dim 1
    # - 1 outlier near dim 2 with slightly higher similarity to Food (dim 0) than Horror (dim 1)
    specs = [
        ("f1", "B站看片：为什么超市里的奶酪和炸鸡这么好吃", [0.98, 0.0, 0.05, 0.0, 0.0, 0.0]),
        ("f2", "B站看片：一口气看完！不同植物油炸鸡口感对比", [0.97, 0.02, 0.04, 0.0, 0.0, 0.0]),
        ("f3", "B站看片：探店餐厅手工蔬菜与芝士奶酪", [0.96, -0.02, 0.06, 0.0, 0.0, 0.0]),
        ("h1", "B站看片：实拍废弃百年墓地与恐怖鬼屋", [0.0, 0.98, 0.0, 0.0, 0.0, 0.0]),
        ("h2", "B站看片：盘点全球真实鬼屋与墓地传说", [0.02, 0.97, 0.0, 0.0, 0.0, 0.0]),
        ("h3", "B站看片：生化丧尸病毒爆发科学解析", [-0.02, 0.96, 0.0, 0.0, 0.0, 0.0]),
        ("s1", "B站看片：炸鸡配可乐热量实测", [0.35, -0.10, 0.93, 0.0, 0.0, 0.0]),
    ]
    nodes_map: dict[str, dict[str, Any]] = {}
    self_vec_by_node: dict[str, np.ndarray] = {}
    for raw_id, title, raw_vec in specs:
        nid = f"self:{raw_id}"
        arr = np.asarray(raw_vec, dtype=np.float64)
        arr = arr / float(np.linalg.norm(arr))
        self_vec_by_node[nid] = arr
        nodes_map[nid] = {
            "id": nid,
            "raw_id": raw_id,
            "kind": "self_fact",
            "zone": "self",
            "label": title,
            "text": title,
            "entities": [],
            "tags": ["bilibili_surf", "B站看片"],
            "heat": 1,
            "created_at": BASE_TS,
            "meta": {"homing_mode": "independent", "topic_affinity_angle": None},
        }

    _cluster_independent_self_nodes(
        nodes_map=nodes_map,
        self_vec_by_node=self_vec_by_node,
        topic_centroids=None,
        fact_mean_vec=None,
        centroid_dim=None,
        topic_coords=[],
        basis_2d=None,
    )

    cluster_sizes: dict[str, int] = {}
    for nid in nodes_map:
        cid = nodes_map[nid]["meta"]["self_cluster_id"]
        assert cid is not None and cid.startswith("self_topic_")
        cluster_sizes[cid] = cluster_sizes.get(cid, 0) + 1

    # No singleton cluster (size 1) may remain after absorption
    assert len(cluster_sizes) >= 2
    assert all(sz >= 2 for sz in cluster_sizes.values())
    assert (
        nodes_map["self:f1"]["meta"]["self_cluster_id"]
        != nodes_map["self:h1"]["meta"]["self_cluster_id"]
    )

    food_lbl = nodes_map["self:f1"]["meta"]["self_cluster_label"]
    horror_lbl = nodes_map["self:h1"]["meta"]["self_cluster_label"]
    assert any(k in food_lbl for k in ("炸鸡", "奶酪", "植物油"))
    assert any(k in horror_lbl for k in ("鬼屋", "墓地", "丧尸", "病毒"))

    # Empty-keyword fallback must condense title cleanly and never emit hardcoded channel names
    sparse_nodes = [
        {
            "id": "self:x1",
            "raw_id": "x1",
            "label": "B站看片：为什么什么都没有",
            "text": "",
            "entities": [],
            "tags": [],
            "heat": 5,
            "created_at": BASE_TS,
        },
        {
            "id": "self:x2",
            "raw_id": "x2",
            "label": "B站看片：真的吗",
            "text": "",
            "entities": [],
            "tags": [],
            "heat": 1,
            "created_at": BASE_TS,
        },
    ]
    fb_lbl, _fb_terms = _name_self_cluster(sparse_nodes, sparse_nodes)
    assert isinstance(fb_lbl, str) and len(fb_lbl) > 0
    assert "B站看片" not in fb_lbl
    assert "B站冲浪" not in fb_lbl


def test_preview_script_galaxy_slice_edge_flags_include_knowledge_memory() -> None:
    """preview_galaxy_constellation.py edge flags match diagnostics.py for knowledge_memory."""
    import importlib.util
    import sys

    script_path = (
        Path(__file__).resolve().parents[1] / "scripts" / "preview_galaxy_constellation.py"
    )
    mod_name = "_test_preview_galaxy_constellation"
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(mod_name, None)

    full_payload = {
        "nodes": [
            {"id": "knowledge:k1", "raw_id": "k1", "kind": "knowledge_doc", "zone": 4, "meta": {}},
            {
                "id": "event:e1",
                "raw_id": "e1",
                "kind": "event",
                "zone": 2,
                "created_at": 100.0,
                "meta": {},
            },
        ],
        "edges": [
            {
                "id": "km:k1:e1",
                "source": "knowledge:k1",
                "target": "event:e1",
                "kind": "knowledge_memory",
                "xray_only": False,
                "meta": {},
            }
        ],
        "conversations": [],
        "counts": {"nodes": 2, "edges": 1},
    }
    from hakimi_memory.diagnostics import _slice_galaxy_from_full

    sliced_preview = mod._slice_galaxy_from_full_payload(full_payload)
    sliced_diag = _slice_galaxy_from_full(full_payload)
    assert sliced_preview["deferred_telemetry"]["kept_to_event_edges"] == [["knowledge:k1", 0, 2]]
    assert (
        sliced_preview["deferred_telemetry"]["kept_to_event_edges"]
        == sliced_diag["deferred_telemetry"]["kept_to_event_edges"]
    )
