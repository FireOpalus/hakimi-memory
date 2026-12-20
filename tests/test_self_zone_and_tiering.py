"""Tests for Self zone (`self.sqlite3`), write-time provenance clamping, fail-closed public
projection (`world.sqlite3` `public_experiences`), cross-domain isolation, immutability triggers,
backup/backfill wiring, and zero-owner-touch isolation.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService, create_app
from hakimi_memory.config import Settings
from hakimi_memory.exporter import MemoryExporter
from hakimi_memory.pipeline.embedder import EmbeddingService
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.fact_index_core import contains_coordinate_hint, scrub_public_projection
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SCOPE,
    SESSION_TOKEN,
    WORLD_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

SELF_TOKEN = "test-self-token-abcdef123456"
WORKSPACE_TOKEN = "test-workspace-token-abcdef123456"
BASE_TS = 1_760_000_000.0


def _make_full_env(tmp_path: Path, vault_key: str) -> tuple[Settings, MemoryService, TestClient]:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_surf_self=SELF_TOKEN,
        token_surf_world=WORLD_TOKEN,
        token_surf_session=SESSION_TOKEN,
        token_workspace=WORKSPACE_TOKEN,
        workspace_allowed_ids="github.com/boiser/hakimi-memory",
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
    )
    emb = FakeEmbedder()
    router = LLMRouter(
        s,
        primary=FakeLLMProvider("hermes"),
        fallback=FakeLLMProvider("vertex"),
    )
    svc = MemoryService(s, embedder=emb, llm_router=router)
    svc.initialize()
    app = create_app(s, service=svc)
    return s, svc, TestClient(app)


# ---------------------------------------------------------------------------
# 1. Fail-Closed scrub_public_projection & contains_coordinate_hint
# ---------------------------------------------------------------------------


def test_scrub_public_projection_fail_closed_gate() -> None:
    secret_val = "sk-1234567890abcdefghijklmnop"

    # Clean summary passes
    clean, rej = scrub_public_projection(
        "今天在 MC 生存模式挖到了第一颗钻石，还建了小温室。",
        forbidden_names=["Steve", "BOISER", "A"],
        secrets=[secret_val],
    )
    assert rej is None
    assert clean == "今天在 MC 生存模式挖到了第一颗钻石，还建了小温室。"

    # Tainted by owner -> rejected
    assert scrub_public_projection("干净的摘要", tainted_by_owner=True) == (
        None,
        "tainted_by_owner",
    )

    # Empty / None -> rejected
    assert scrub_public_projection(None) == (None, "empty_summary")
    assert scrub_public_projection("   \t\n  ") == (None, "empty_summary")

    # Forbidden names (case-insensitive, NFKC fullwidth bypass blocked, len >= 2; len == 1 ignored)
    assert scrub_public_projection("今天和 steve 一起去挖矿了", forbidden_names=["Steve"]) == (
        None,
        "forbidden_name_detected",
    )
    assert scrub_public_projection("今天和 Ｓｔｅｖｅ 一起去挖矿了", forbidden_names=["Steve"]) == (
        None,
        "forbidden_name_detected",
    )
    assert scrub_public_projection("帮 boiser 测试功能", forbidden_names=["BOISER"]) == (
        None,
        "forbidden_name_detected",
    )
    ok_short, rej_short = scrub_public_projection("玩了一会儿 A 路线", forbidden_names=["A"])
    assert rej_short is None and ok_short is not None

    # 3D coordinates (axis, tuple, fullwidth, labeled)
    for coord_text in (
        "基地在 x=120, y=64, z=-300 附近",
        "矿洞位置 X:-45",
        "传送门在 (120, 64, -300)",
        "传送门在（120，64，-300）",
        "营地坐标 500 72 -900",
    ):
        assert contains_coordinate_hint(coord_text) is True
        assert scrub_public_projection(coord_text) == (None, "coordinate_detected")
    assert scrub_public_projection("基地在 ｘ＝１２０ 附近") == (None, "coordinate_detected")

    # Network addresses & URLs
    assert scrub_public_projection("服务器 192.168.1.10:25565 很流畅") == (
        None,
        "network_address_detected",
    )
    assert scrub_public_projection("连上了 play.myserver.org:25565") == (
        None,
        "network_address_detected",
    )
    assert scrub_public_projection("参考 https://example.com/secret") == (
        None,
        "url_detected",
    )

    # Credentials & configured secrets
    assert scrub_public_projection(f"配置了 {secret_val}", secrets=[secret_val]) == (
        None,
        "secret_detected",
    )
    assert scrub_public_projection("api_key=abcdef1234567890") == (None, "secret_detected")

    # Raw MC peer markers
    assert scrub_public_projection("MC游玩（同服:张三）") == (None, "peer_marker_detected")
    assert scrub_public_projection("MC游玩（同服：张三）") == (None, "peer_marker_detected")
    assert scrub_public_projection("今天聊了「今晚打龙」") == (None, "peer_marker_detected")


# ---------------------------------------------------------------------------
# 2. Write-Time Provenance Clamp, Lineage, Dedupe, Supersede & Immutability
# ---------------------------------------------------------------------------


def test_write_time_clamp_lineage_dedupe_supersede_and_immutability(
    tmp_path: Path, vault_key: str
) -> None:
    _s, svc, client = _make_full_env(tmp_path, vault_key)
    with client:
        hdr_self = auth_header(SELF_TOKEN)

        # (a) Participants mechanically clamp requested self_personal -> self_social + default scope
        r1 = client.post(
            "/v1/self/experiences",
            headers=hdr_self,
            json={
                "source": "minecraft",
                "visibility_tier": "self_personal",
                "domain_scope": "",
                "topic": "联机建农田",
                "text": "和朋友一起开了小麦田",
                "participants": ["Alice"],
                "public_summary": "今天在方块世界开垦了一片小麦田",
                "dedupe_key": "mc:farm:1",
                "now": BASE_TS,
            },
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["effective_tier"] == "self_social"
        assert b1["domain_scope"] == "minecraft:default"
        assert b1["public_projected"] is True
        assert b1["public_experience_id"] is not None
        assert b1["public_reject_reason"] is None
        assert b1["lineage_id"].startswith("lin_")

        # Public experience in world.sqlite3 shares exact lineage_id
        pub_items = svc.world.list_public_experiences(limit=10)
        assert len(pub_items) == 1
        assert pub_items[0]["id"] == b1["public_experience_id"]
        assert pub_items[0]["lineage_id"] == b1["lineage_id"]
        assert "Alice" not in pub_items[0]["summary"]

        # (b) chat_highlights clamps -> self_social; player name in public_summary fails closed
        r2 = client.post(
            "/v1/self/experiences",
            headers=hdr_self,
            json={
                "source": "minecraft",
                "visibility_tier": "self_personal",
                "domain_scope": "minecraft:server:alpha",
                "topic": "矿洞聊天",
                "text": "在矿洞讨论附魔",
                "participants": ["Bob"],
                "chat_highlights": ["Bob: 要不要附魔时运"],
                "public_summary": "今天和 Bob 讨论了附魔台",
                "now": BASE_TS + 10,
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["effective_tier"] == "self_social"
        assert b2["domain_scope"] == "minecraft:server:alpha"
        assert b2["public_projected"] is False
        assert b2["public_experience_id"] is None
        assert b2["public_reject_reason"] == "forbidden_name_detected"

        # (c) Coordinate hint in text clamps self_personal -> self_social
        r3 = client.post(
            "/v1/self/experiences",
            headers=hdr_self,
            json={
                "source": "minecraft",
                "visibility_tier": "self_personal",
                "domain_scope": "",
                "topic": "下界门记录",
                "text": "主世界下界门建在 (128, 64, -256)",
                "project_to_public": True,
                "public_summary": "建好了下界门在 x=128, z=-256",
                "now": BASE_TS + 20,
            },
        )
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["effective_tier"] == "self_social"
        assert b3["domain_scope"] == "minecraft:default"
        assert b3["public_projected"] is False
        assert b3["public_reject_reason"] == "coordinate_detected"

        # (d) tainted_by_owner blocks public projection completely
        r4 = client.post(
            "/v1/self/experiences",
            headers=hdr_self,
            json={
                "source": "bilibili_surf",
                "visibility_tier": "self_personal",
                "topic": "帮主人看视频",
                "text": "主人让我看看新出的显卡评测",
                "tainted_by_owner": True,
                "public_summary": "今天看了显卡评测视频",
                "project_to_public": True,
                "now": BASE_TS + 30,
            },
        )
        assert r4.status_code == 200
        b4 = r4.json()
        assert b4["effective_tier"] == "self_personal"
        assert b4["public_projected"] is False
        assert b4["public_reject_reason"] == "tainted_by_owner"

        # (e) Dedupe upsert updates self_facts without violating self_events immutability trigger
        r1_upd = client.post(
            "/v1/self/experiences",
            headers=hdr_self,
            json={
                "source": "minecraft",
                "visibility_tier": "self_personal",
                "domain_scope": "",
                "topic": "联机建农田",
                "text": "和朋友把小麦田扩建成了自动收割农田",
                "public_summary": "今天把小麦田升级成了自动收割农田",
                "dedupe_key": "mc:farm:1",
                "now": BASE_TS + 40,
            },
        )
        assert r1_upd.status_code == 200
        b1u = r1_upd.json()
        assert b1u["event_id"] == b1["event_id"]
        assert b1u["fact_id"] == b1["fact_id"]
        assert b1u["lineage_id"] == b1["lineage_id"]
        # Monotonic clamp: self_social stays self_social even without participants on update
        assert b1u["effective_tier"] == "self_social"
        assert b1u["public_experience_id"] == b1["public_experience_id"]

        # (f) Bi-temporal supersedes_topic evolution
        solo_v1 = svc.self_store.record_experience(
            source="song_studio",
            topic="编曲偏好",
            text="最喜欢用清脆的钢琴音色",
            visibility_tier="self_personal",
            now=BASE_TS + 50,
        )
        solo_v2 = svc.self_store.record_experience(
            source="song_studio",
            topic="编曲偏好",
            text="最近改成了合成器搭配电吉他音色",
            visibility_tier="self_personal",
            supersedes_topic="编曲偏好",
            now=BASE_TS + 60,
        )
        assert solo_v1["fact_id"] in solo_v2["superseded_ids"]
        active_facts = svc.self_store.list_facts(include_all_domains=True, now=BASE_TS + 65)
        active_ids = {it["id"] for it in active_facts["items"]}
        assert solo_v2["fact_id"] in active_ids
        assert solo_v1["fact_id"] not in active_ids

        all_facts = svc.self_store.list_facts(
            include_all_domains=True, include_superseded=True, now=BASE_TS + 65
        )
        old_item = next(it for it in all_facts["items"] if it["id"] == solo_v1["fact_id"])
        assert old_item["superseded_by"] == solo_v2["fact_id"]
        assert old_item["valid_until"] == BASE_TS + 60

        # (g) Zero plaintext on disk across self.sqlite3 and world.sqlite3
        raw_self_bytes = svc.self_store.db_path.read_bytes()
        assert "自动收割农田".encode() not in raw_self_bytes
        assert b"Alice" not in raw_self_bytes
        assert b"(128, 64, -256)" not in raw_self_bytes
        raw_world_bytes = svc.world.db_path.read_bytes()
        assert "自动收割农田".encode() not in raw_world_bytes

        # (h) SQLite self_events immutability triggers block UPDATE and DELETE
        conn = svc.self_store._connect(readonly=False)
        try:
            with pytest.raises(sqlite3.IntegrityError, match="immutable_self_event"):
                conn.execute(
                    "UPDATE self_events SET source='tampered' WHERE id=?", (b1["event_id"],)
                )
            with pytest.raises(sqlite3.IntegrityError, match="immutable_self_event"):
                conn.execute("DELETE FROM self_events WHERE id=?", (b1["event_id"],))
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 3. Cross-Domain Isolation & Auth Matrix
# ---------------------------------------------------------------------------


def test_cross_domain_isolation_and_auth_matrix(tmp_path: Path, vault_key: str) -> None:
    _s, svc, client = _make_full_env(tmp_path, vault_key)
    with client:
        # Seed personal, domain Alpha, and domain Beta sharing an identical entity "星光塔"
        p_res = svc.self_store.record_experience(
            source="minecraft",
            visibility_tier="self_personal",
            topic="独狼建筑灵感",
            text="喜欢用紫水晶搭配深板岩建星光塔",
            entities=["星光塔"],
            now=BASE_TS,
        )
        a_res = svc.self_store.record_experience(
            source="minecraft",
            visibility_tier="self_social",
            domain_scope="minecraft:server:alpha",
            topic="Alpha服合照",
            text="在 Alpha 服和 AlphaFriend 在星光塔顶看日出",
            participants=["AlphaFriend"],
            entities=["星光塔"],
            now=BASE_TS + 10,
        )
        b_res = svc.self_store.record_experience(
            source="minecraft",
            visibility_tier="self_social",
            domain_scope="minecraft:server:beta",
            topic="Beta服秘密仓库",
            text="在 Beta 服和 BetaFriend 在星光塔地下藏了宝箱",
            participants=["BetaFriend"],
            entities=["星光塔"],
            now=BASE_TS + 20,
        )

        # zone="self" with caller_domain=Alpha CANNOT see Beta even with include_all_domains=True
        r_alpha = client.post(
            "/v1/self/recall",
            headers=auth_header(SELF_TOKEN),
            json={
                "query": "星光塔 BetaFriend",
                "caller_domain": "minecraft:server:alpha",
                "include_all_domains": True,
                "limit": 10,
                "now": BASE_TS + 30,
            },
        )
        assert r_alpha.status_code == 200
        alpha_ids = {it["id"] for it in r_alpha.json()["items"]}
        assert p_res["fact_id"] in alpha_ids
        assert a_res["fact_id"] in alpha_ids
        assert b_res["fact_id"] not in alpha_ids

        # zone="self" with empty caller_domain sees ONLY self_personal
        r_empty = client.post(
            "/v1/self/recall",
            headers=auth_header(SELF_TOKEN),
            json={
                "query": "星光塔",
                "caller_domain": "",
                "include_all_domains": True,
                "limit": 10,
                "now": BASE_TS + 30,
            },
        )
        assert r_empty.status_code == 200
        empty_ids = {it["id"] for it in r_empty.json()["items"]}
        assert empty_ids == {p_res["fact_id"]}

        # GET /v1/self/facts enforces domain guard even if domain_scope query param is forged
        f_alpha = client.get(
            "/v1/self/facts?caller_domain=minecraft:server:alpha"
            "&domain_scope=minecraft:server:beta&include_all_domains=true",
            headers=auth_header(SELF_TOKEN),
        )
        assert f_alpha.status_code == 200
        assert f_alpha.json()["items"] == []

        # zone="owner" with include_all_domains=True sees ALL domains
        r_owner = client.post(
            "/v1/self/recall",
            headers=auth_header(OWNER_TOKEN),
            json={
                "query": "星光塔",
                "include_all_domains": True,
                "limit": 10,
                "now": BASE_TS + 30,
            },
        )
        assert r_owner.status_code == 200
        owner_ids = {it["id"] for it in r_owner.json()["items"]}
        assert {p_res["fact_id"], a_res["fact_id"], b_res["fact_id"]}.issubset(owner_ids)

        # zone="session", "world", "workspace" MUST get 403 on all /v1/self/* endpoints
        self_probes = [
            ("POST", "/v1/self/experiences", {"source": "mc", "topic": "t", "text": "x"}),
            ("POST", "/v1/self/recall", {"query": "星光塔"}),
            ("GET", "/v1/self/facts", None),
            ("GET", "/v1/self/status", None),
        ]
        for tok in (SESSION_TOKEN, WORLD_TOKEN, WORKSPACE_TOKEN):
            for method, path, body in self_probes:
                res = client.request(method, path, headers=auth_header(tok), json=body)
                assert res.status_code == 403, f"Leak on {method} {path}: {res.status_code}"
                assert res.json()["error"]["code"] == "zone_forbidden"

        # zone="self" MUST get 403 on Owner Zone 2, Admin, and World ledger/events endpoints
        for method, path, body in (
            ("GET", "/v1/events", None),
            ("POST", "/v1/recall", {"query": "test"}),
            ("GET", "/v1/facts", None),
            ("GET", "/v1/admin/stats", None),
            ("GET", "/v1/world/ledger", None),
        ):
            res = client.request(method, path, headers=auth_header(SELF_TOKEN), json=body)
            assert res.status_code == 403, f"Self leaked into {method} {path}"

        # /v1/status for zone="self" returns ONLY self stats (never owner/world)
        st_self = client.get("/v1/status", headers=auth_header(SELF_TOKEN))
        assert st_self.status_code == 200
        st_body = st_self.json()
        assert "self" in st_body
        assert st_body["self"]["self_facts_count"] == 3
        assert st_body["self"]["self_personal_count"] == 1
        assert st_body["self"]["self_social_count"] == 2
        assert "owner" not in st_body
        assert "world" not in st_body

        # /v1/world/experiences* allows world, self, owner, admin; blocks session
        svc.world.upsert_public_experience(
            source="minecraft",
            topic="星光塔落成",
            summary="今天用紫水晶和深板岩建好了一座星光塔",
            tags=["建筑"],
            now=BASE_TS + 40,
        )
        for tok in (WORLD_TOKEN, SELF_TOKEN, OWNER_TOKEN, ADMIN_TOKEN):
            w_rec = client.post(
                "/v1/world/experiences/recall",
                headers=auth_header(tok),
                json={"query": "紫水晶 星光塔", "limit": 4, "now": BASE_TS + 50},
            )
            assert w_rec.status_code == 200
            assert len(w_rec.json()["items"]) == 1
            w_list = client.get("/v1/world/experiences", headers=auth_header(tok))
            assert w_list.status_code == 200
            assert len(w_list.json()["items"]) == 1
        assert (
            client.post(
                "/v1/world/experiences/recall",
                headers=auth_header(SESSION_TOKEN),
                json={"query": "星光塔"},
            ).status_code
            == 403
        )

        # memory_tokens_json accepts zone="self"
        extra_s = Settings(
            memory_data_dir=tmp_path / "data2",
            memory_encryption_key=vault_key,
            memory_tokens_json=json.dumps(
                [{"token": "json-self-token-9999", "principal": "extra_self", "zone": "self"}]
            ),
            background_workers_enabled=False,
            sqlite_durable=False,
        )
        from hakimi_memory.auth import TokenRegistry

        reg = TokenRegistry.from_settings(extra_s)
        prin = reg.authenticate("json-self-token-9999")
        assert prin is not None and prin.zone == "self"


# ---------------------------------------------------------------------------
# 4. Physical Isolation (Never Opens owner.sqlite3), Backfill & Backup
# ---------------------------------------------------------------------------


def test_self_and_world_never_touch_owner_sqlite_and_backfill_and_backup(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_surf_self=SELF_TOKEN,
        token_surf_world=WORLD_TOKEN,
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
    )

    class _FakeResp:
        def __init__(self, n: int) -> None:
            self.embeddings = [
                type("E", (), {"values": [0.25] * s.embedding_dim})() for _ in range(n)
            ]

    class _FakeModels:
        async def embed_content(self, *, model: str, contents: list[object], config: object):
            return _FakeResp(len(contents))

    fake_vertex = type("C", (), {"aio": type("A", (), {"models": _FakeModels()})()})()
    vault = Vault(vault_key)
    owner = OwnerStore(s, vault)
    owner.initialize()
    real_embedder = EmbeddingService(s, owner, vertex_client=fake_vertex)
    router = LLMRouter(s, primary=FakeLLMProvider("hermes"), fallback=FakeLLMProvider("vertex"))
    svc = MemoryService(s, vault=vault, embedder=real_embedder, llm_router=router)
    svc.owner = owner
    svc.embedder.owner = owner
    svc.initialize()

    # Record legacy-vector items directly before poisoning owner._connect
    svc.self_store.record_experience(
        source="minecraft",
        topic="矿井探索",
        text="在废弃矿井找到附魔金苹果",
        participants=["PlayerX"],
        domain_scope="minecraft:server:main",
        now=BASE_TS,
    )
    svc.world.upsert_public_experience(
        source="minecraft",
        topic="矿井探索",
        summary="在地下矿井里找到了一颗附魔金苹果",
        now=BASE_TS,
    )

    # Poison owner._connect so ANY access to Zone 2 owner.sqlite3 fails immediately!
    def _forbid_owner(*_args, **_kwargs):
        raise AssertionError("PHYSICAL ISOLATION VIOLATION: Self/World touched owner.sqlite3!")

    monkeypatch.setattr(owner, "_connect", _forbid_owner)

    app = create_app(s, service=svc)
    with TestClient(app) as c:
        assert (
            c.post(
                "/v1/self/experiences",
                headers=auth_header(SELF_TOKEN),
                json={
                    "source": "minecraft",
                    "topic": "种树",
                    "text": "种了一排樱花树",
                    "public_summary": "今天在山坡上种了一排樱花树",
                },
            ).status_code
            == 200
        )
        assert (
            c.post(
                "/v1/self/recall",
                headers=auth_header(SELF_TOKEN),
                json={"query": "樱花树", "caller_domain": "minecraft:server:main"},
            ).status_code
            == 200
        )
        assert (
            c.post(
                "/v1/world/experiences/recall",
                headers=auth_header(WORLD_TOKEN),
                json={"query": "樱花树"},
            ).status_code
            == 200
        )
        # Admin backfill for zone="self" and zone="world" also NEVER touches owner.sqlite3
        bf_self = c.post(
            "/v1/admin/backfill",
            headers=auth_header(ADMIN_TOKEN),
            json={"zone": "self", "limit": 20},
        )
        assert bf_self.status_code == 200 and bf_self.json()["updated"] == 1
        bf_world = c.post(
            "/v1/admin/backfill",
            headers=auth_header(ADMIN_TOKEN),
            json={"zone": "world", "limit": 20},
        )
        assert bf_world.status_code == 200 and bf_world.json()["updated"] == 1

    # Restore owner._connect to test admin stats, backup/restore, and Drive export isolation
    monkeypatch.undo()
    with TestClient(app) as c:
        adm = c.get("/v1/admin/stats", headers=auth_header(ADMIN_TOKEN))
        assert adm.status_code == 200
        adm_body = adm.json()
        assert adm_body["self"]["self_facts_count"] == 2
        assert adm_body["world"]["public_experiences_count"] == 2

    # Plaintext Drive export MUST NEVER include self_social / self.sqlite3 content
    exported_files = svc.exporter.render_export_files()
    all_exported = "\n".join(exported_files.values())
    assert "PlayerX" not in all_exported
    assert "附魔金苹果" not in all_exported

    # Encrypted cold backup includes self.sqlite3 and restores cleanly
    backup_res = asyncio.run(svc.exporter.run_encrypted_backup(local_dir=tmp_path / "backups"))
    assert backup_res["verified"] is True
    verify = MemoryExporter.verify_encrypted_backup(Path(backup_res["backup_file"]), vault)
    assert "self.sqlite3" in verify["databases"]
    assert "owner.sqlite3" in verify["databases"]
    assert "world.sqlite3" in verify["databases"]

    restore_dir = tmp_path / "restored"
    restored = MemoryExporter.restore_encrypted_backup(
        Path(backup_res["backup_file"]), vault, restore_dir
    )
    assert restored["restored"] is True
    assert "self.sqlite3" in restored["databases"]
    assert (restore_dir / "self.sqlite3").is_file()
    assert PINNED_SCOPE  # keep conftest import explicitly exercised


def test_self_store_load_graph_facts_readonly_uncapped_and_vectors(
    tmp_path: Path, vault_key: str
) -> None:
    """load_graph_facts stays strictly read-only, avoids 200 cap, and decodes unit float64 vecs."""
    import numpy as np

    from hakimi_memory.storage.self_store import SelfStore
    from hakimi_memory.vault import pack_semantic_vector

    s = Settings(
        memory_data_dir=tmp_path / "data_graph_facts",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
    )
    vault = Vault(vault_key)
    store = SelfStore(s, vault)

    # 1. Missing self.sqlite3 -> returns [] and MUST NOT create DB file
    assert not store.db_path.exists()
    assert store.load_graph_facts() == []
    assert not store.db_path.exists()

    # 2. Seed > 200 facts across personal & social domains (mix of semantic + legacy vectors)
    sem_blob = pack_semantic_vector([3.0, 4.0, 0.0, 0.0])
    for i in range(215):
        tier = "self_social" if i % 5 == 0 else "self_personal"
        store.record_experience(
            source="minecraft",
            topic=f"自经历-{i:03d}",
            text=f"第 {i} 条自身记忆内容",
            visibility_tier=tier,
            domain_scope="minecraft:server:main" if tier == "self_social" else "",
            embedding=sem_blob if i % 2 == 0 else None,
            now=BASE_TS + i,
        )

    # Add a superseded fact pair to verify include_superseded filtering
    old_res = store.record_experience(
        source="song_studio",
        topic="音色版本",
        text="旧版本音色记录",
        visibility_tier="self_personal",
        embedding=sem_blob,
        now=BASE_TS + 300,
    )
    new_res = store.record_experience(
        source="song_studio",
        topic="音色版本",
        text="新版本音色记录",
        visibility_tier="self_personal",
        supersedes_topic="音色版本",
        embedding=sem_blob,
        now=BASE_TS + 310,
    )

    # Existing list_facts() contract preserves its 200 hard cap
    listed = store.list_facts(include_all_domains=True, limit=500, now=BASE_TS + 400)
    assert listed["total"] == 216
    assert len(listed["items"]) == 200

    # load_graph_facts() returns all 216 active facts across domains without 200 truncation
    graph_active = store.load_graph_facts(include_superseded=False, limit=2000, now=BASE_TS + 400)
    assert len(graph_active) == 216
    active_ids = {f["id"] for f in graph_active}
    assert new_res["fact_id"] in active_ids
    assert old_res["fact_id"] not in active_ids

    # Semantic rows have unit-normalized float64 vector_np; legacy rows have None
    sem_rows = [f for f in graph_active if f["vector_kind"] == "semantic"]
    legacy_rows = [f for f in graph_active if f["vector_kind"] != "semantic"]
    assert len(sem_rows) > 0 and len(legacy_rows) > 0
    for f in sem_rows:
        v = f["vector_np"]
        assert isinstance(v, np.ndarray)
        assert v.dtype == np.float64
        assert v.shape == (4,)
        assert np.isclose(float(np.linalg.norm(v)), 1.0, atol=1e-5)
        assert np.allclose(v, np.array([0.6, 0.8, 0.0, 0.0]), atol=5e-3)
    for f in legacy_rows:
        assert f["vector_np"] is None

    # include_superseded=True returns all 217 rows including the superseded one
    graph_all = store.load_graph_facts(include_superseded=True, limit=2000, now=BASE_TS + 400)
    assert len(graph_all) == 217
    assert any(f["id"] == old_res["fact_id"] for f in graph_all)
