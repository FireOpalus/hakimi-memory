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
        assert "MC 探险与成长" in layout_js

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
