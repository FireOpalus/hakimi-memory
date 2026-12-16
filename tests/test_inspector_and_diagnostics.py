"""Comprehensive tests for MemoryDiagnostics, HybridRetriever.debug_search, and Inspector Hub."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService, create_app
from hakimi_memory.config import LEGACY_FROZEN_DRIVE_FOLDER_ID, Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.inspector_app import (
    SESSION_COOKIE_NAME,
    create_inspector_app,
    mint_session_cookie,
    verify_session_cookie,
)
from hakimi_memory.main import serve_dual_servers
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.vault import Vault

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SCOPE,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

INSPECTOR_TOKEN = "test-inspector-token-xyz987654321"
BASE_TS = 1_800_000_000.0
DAY = 86_400.0


def _make_settings(
    tmp_path: Path,
    vault_key: str,
    *,
    inspector_token: str = INSPECTOR_TOKEN,
    token_admin: str = ADMIN_TOKEN,
    inspector_enabled: bool = True,
    inspector_port: int = 12151,
    memory_port: int = 12150,
    archive_threshold: int = 4,
    gdrive_export_folder_id: str = "",
) -> Settings:
    return Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=token_admin,
        inspector_enabled=inspector_enabled,
        inspector_host="127.0.0.1",
        inspector_port=inspector_port,
        memory_port=memory_port,
        inspector_token=inspector_token,
        background_workers_enabled=False,
        sqlite_durable=False,
        archive_threshold=archive_threshold,
        archive_batch_size=2,
        local_export_dir=tmp_path / "exports",
        local_backup_dir=tmp_path / "backups",
        gdrive_export_folder_id=gdrive_export_folder_id,
    )


def _make_service(
    settings: Settings,
    *,
    embedder: Any | None = None,
) -> MemoryService:
    emb = embedder if embedder is not None else FakeEmbedder()
    primary = FakeLLMProvider("hermes", model="hermes-agent")
    fallback = FakeLLMProvider("vertex", model="gemini-4-hydrogen")
    router = LLMRouter(settings, primary=primary, fallback=fallback)
    svc = MemoryService(settings, embedder=emb, llm_router=router)
    svc.initialize()
    return svc


# ---------------------------------------------------------------------------
# 1. Diagnostics Engine: All 8 Check Categories & Safe Supersede Action
# ---------------------------------------------------------------------------


def test_diagnostics_healthy_baseline_all_8_checks(tmp_path: Path, vault_key: str) -> None:
    s = _make_settings(tmp_path, vault_key, archive_threshold=10)
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(s, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_clean_1",
        dedupe_key="clean-1",
        source_client="antigravity_mac",
        tag="hakimi-memory",
        user_text="确认 DX4600 记忆中枢运行端口为 12150 与 12151。",
        assistant_text="已确认双端口隔离架构，所有数据均以 Fernet 密文落盘。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("DX4600 记忆中枢 12150 12151"),
    )
    svc.owner.record_fact(
        fact_id="fact_clean_1",
        source="antigravity_mac",
        topic="DX4600 端口规范",
        text="绿联 DX4600 客户端 API 监听 12150，独立 Inspector 监听 12151。",
        category="infra",
        tags=("infra", "port"),
        entities=("DX4600",),
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("DX4600 端口规范 12150 12151"),
        now=BASE_TS - DAY,
    )
    svc.world.post_ledger(
        source_module="surf",
        event_type="notice",
        summary="Public healthy notice",
        now=BASE_TS,
    )

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)

    assert report["health_score"] == 100
    assert report["status"] == "healthy"
    assert report["summary_counts"]["total_checks"] == 8
    assert report["summary_counts"]["total_issues"] == 0

    check_ids = [c["id"] for c in report["checks"]]
    assert check_ids == [
        "duplicate_facts",
        "fragmented_facts",
        "orphan_evidence",
        "graph_hygiene",
        "bitemporal_hygiene",
        "embedding_coverage",
        "archive_backlog",
        "storage_security",
    ]
    sec = next(c for c in report["checks"] if c["id"] == "storage_security")
    assert sec["status"] == "ok"
    assert sec["metrics"]["sqlite_checks"]["owner"]["ok"] is True
    assert sec["metrics"]["sqlite_checks"]["world"]["ok"] is True
    assert sec["metrics"]["fernet_blobs_verified"] >= 3
    assert sec["metrics"]["non_fernet_blobs"] == 0
    assert sec["metrics"]["zone_isolation_violations"] == 0
    assert sec["metrics"]["legacy_drive_safe"] is True


def test_diagnostics_detects_all_issue_types_and_safe_supersede(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key, archive_threshold=4)
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(s, embedder=emb)

    # Create 4 active events -> hits archive_threshold=4 (and 1 has legacy_hash embedding)
    for i in range(4):
        svc.owner.ingest_event(
            event_id=f"ev_bg_{i}",
            dedupe_key=f"bg-{i}",
            source_client="antigravity_mac" if i < 2 else "tg_private",
            tag="infra",
            user_text=f"日常开发对话记录第 {i} 条，讨论内存诊断与归档。",
            assistant_text=f"收到第 {i} 条对话记录。",
            timestamp_utc=BASE_TS - (5 - i) * DAY,
            embedding=emb.embed_sync(f"开发对话 {i}") if i < 3 else None,
        )

    # 1. Exact duplicate facts (canon has higher heat + evidence; dup has extra evidence)
    dup_vec = emb.embed_sync("绿联 DX4600 客户端端口监听 12150")
    svc.owner.record_fact(
        fact_id="fact_dup_canon",
        source="antigravity_mac",
        topic="DX4600 监听端口",
        text="绿联 DX4600 记忆中枢客户端监听 IPv4 12150 端口！",
        category="infra",
        entities=("DX4600",),
        evidence_event_ids=("ev_bg_0",),
        embedding=dup_vec,
        heat_override=5,
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_dup_copy",
        source="tg_private",
        topic="DX4600 监听端口",
        text="绿联 DX4600 记忆中枢客户端监听 IPv4 12150 端口",
        category="infra",
        entities=("DX4600",),
        evidence_event_ids=("ev_bg_1",),
        embedding=dup_vec,
        heat_override=1,
        now=BASE_TS - DAY,
    )

    # 2. Fragmented / low-value fact (< 12 chars & low value)
    svc.owner.record_fact(
        fact_id="fact_frag",
        source="antigravity_mac",
        topic="杂项",
        text="好的",
        category="event",
        evidence_event_ids=("ev_bg_0",),
        embedding=emb.embed_sync("好的"),
        now=BASE_TS - DAY,
    )

    # 3. Orphan evidence: fact with missing event ref, fact with empty evidence, episode w/ missing
    svc.owner.record_fact(
        fact_id="fact_orphan_ev",
        source="antigravity_mac",
        topic="不存在的事件溯源",
        text="这条语义事实引用了一个根本不存在的 Layer 0 事件编号。",
        category="event",
        evidence_event_ids=("ev_missing_999",),
        embedding=emb.embed_sync("不存在的事件溯源"),
        now=BASE_TS - DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_no_ev",
        source="antigravity_mac",
        topic="无证据溯源事实",
        text="这条活跃语义事实没有绑定任何原话证据事件编号。",
        category="event",
        evidence_event_ids=(),
        embedding=None,  # Also contributes to legacy_hash embedding_coverage!
        now=BASE_TS - DAY,
    )
    svc.owner.save_episode(
        episode_id="ep_orphan_1",
        batch_id="batch_orphan_1",
        period="2026-12-01 ~ 2026-12-02",
        month="2026-12",
        start_ts=BASE_TS - 10 * DAY,
        end_ts=BASE_TS - 9 * DAY,
        overview="包含断链事件引用的归档情景。",
        bullets=("测试断链事件检测",),
        evidence_event_ids=("ev_missing_ep_888",),
        mark_events_archived=False,
        embedding=emb.embed_sync("归档情景"),
        created_at=BASE_TS - 9 * DAY,
    )

    # 4. Bi-temporal conflicting active facts on same topic with distinct texts
    svc.owner.record_fact(
        fact_id="fact_conflict_a",
        source="antigravity_mac",
        topic="主力编辑器选择",
        text="当前日常主力代码编辑器为 Neovim 搭配 LSP 插件集合。",
        category="preference",
        evidence_event_ids=("ev_bg_0",),
        embedding=emb.embed_sync("Neovim LSP"),
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_conflict_b",
        source="antigravity_mac",
        topic="主力编辑器选择",
        text="当前日常主力代码编辑器已切换为 Antigravity IDE 桌面端。",
        category="preference",
        evidence_event_ids=("ev_bg_1",),
        embedding=emb.embed_sync("Antigravity IDE"),
        now=BASE_TS - DAY,
    )

    # 5. Inject graph_hygiene & bitemporal_hygiene anomalies directly into SQLite
    svc.owner.record_fact(
        fact_id="fact_cycle_a",
        source="antigravity_mac",
        topic="版本环路测试A",
        text="用于测试 superseded_by 双向环路检测的语义事实节点甲。",
        category="config",
        evidence_event_ids=("ev_bg_0",),
        embedding=emb.embed_sync("环路A"),
        now=BASE_TS - 4 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_cycle_b",
        source="antigravity_mac",
        topic="版本环路测试B",
        text="用于测试 superseded_by 双向环路检测的语义事实节点乙。",
        category="config",
        evidence_event_ids=("ev_bg_1",),
        embedding=emb.embed_sync("环路B"),
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_broken_sup",
        source="antigravity_mac",
        topic="断链取代测试",
        text="用于测试 superseded_by 指向缺失事实且时间窗口倒置的记录。",
        category="config",
        evidence_event_ids=("ev_bg_0",),
        valid_from=BASE_TS - DAY,
        valid_until=BASE_TS - 5 * DAY,  # inverted window!
        superseded_by_override="fact_nonexistent_target",
        embedding=emb.embed_sync("断链取代"),
        now=BASE_TS - DAY,
    )

    conn = svc.owner._connect(readonly=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Cycle: fact_cycle_a <-> fact_cycle_b (and missing valid_until on cycle_a!)
        conn.execute(
            "UPDATE semantic_facts SET superseded_by='fact_cycle_b', valid_until=NULL "
            "WHERE id='fact_cycle_a'"
        )
        conn.execute(
            "UPDATE semantic_facts SET superseded_by='fact_cycle_a', valid_until=? "
            "WHERE id='fact_cycle_b'",
            (BASE_TS - 2 * DAY,),
        )
        # Orphan entity, broken link, self-loop link
        ent_blob = svc.owner.vault.seal("owner-memory:ent:ghost:norm", "GhostEntity")
        conn.execute(
            "INSERT INTO fact_entities(fact_id, entity_norm, entity_label) VALUES (?,?,?)",
            ("fact_ghost_missing", "deadbeef00112233", ent_blob),
        )
        conn.execute(
            "INSERT INTO fact_links(src_id, dst_id, relation, weight, created_at) "
            "VALUES (?,?,?,?,?)",
            ("fact_dup_canon", "fact_missing_neighbor", "related", 1.0, BASE_TS),
        )
        conn.execute(
            "INSERT INTO fact_links(src_id, dst_id, relation, weight, created_at) "
            "VALUES (?,?,?,?,?)",
            ("fact_dup_canon", "fact_dup_canon", "self_ref", 1.0, BASE_TS),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    # 6. Zone 1 session with failed & unconfirmed archive slices
    sl1 = svc.sessions.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=1,
        last_seq=2,
        messages=[{"seq": 1, "role": "user", "content": "group chat slice 1"}],
        created_at=BASE_TS - DAY,
    )
    sl2 = svc.sessions.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=3,
        last_seq=4,
        messages=[{"seq": 3, "role": "user", "content": "group chat slice 2"}],
        created_at=BASE_TS - DAY,
    )
    _, _, sess_db_path = svc.sessions.db_path(PINNED_SCOPE)
    sconn = sqlite3.connect(str(sess_db_path))
    try:
        sconn.execute("UPDATE memory_slice_jobs SET status='failed' WHERE id=?", (sl1["slice_id"],))
        sconn.execute(
            "UPDATE memory_slice_jobs SET status='unconfirmed' WHERE id=?", (sl2["slice_id"],)
        )
        sconn.commit()
    finally:
        sconn.close()

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    checks = {c["id"]: c for c in report["checks"]}

    assert report["health_score"] < 85
    assert report["status"] in ("warn", "critical")

    # duplicate_facts
    assert checks["duplicate_facts"]["count"] >= 1
    assert checks["duplicate_facts"]["can_autofix"] is True
    dup_pair = next(
        it
        for it in checks["duplicate_facts"]["items"]
        if it["duplicate_fact_id"] == "fact_dup_copy"
    )
    assert dup_pair["canonical_fact_id"] == "fact_dup_canon"
    assert dup_pair["match_type"] == "exact"

    # fragmented_facts
    frag_ids = {it["fact_id"] for it in checks["fragmented_facts"]["items"]}
    assert "fact_frag" in frag_ids

    # orphan_evidence
    ev_m = checks["orphan_evidence"]["metrics"]
    assert ev_m["missing_fact_evidence_refs"] >= 1
    assert ev_m["missing_episode_evidence_refs"] >= 1
    assert ev_m["active_facts_without_evidence"] >= 1

    # graph_hygiene
    gm = checks["graph_hygiene"]["metrics"]
    assert gm["orphan_entities"] >= 1
    assert gm["broken_links"] >= 1
    assert gm["self_loops"] >= 1

    # bitemporal_hygiene
    bm = checks["bitemporal_hygiene"]["metrics"]
    assert bm["supersede_cycles"] >= 1
    assert bm["broken_superseded_refs"] >= 1
    assert bm["inverted_windows"] >= 1
    assert bm["superseded_missing_valid_until"] >= 1
    assert bm["conflicting_active_topics"] >= 1
    assert checks["bitemporal_hygiene"]["status"] == "critical"

    # embedding_coverage
    em = checks["embedding_coverage"]["metrics"]
    assert em["missing_or_legacy"] >= 2
    assert em["overall_coverage"] < 1.0

    # archive_backlog
    am = checks["archive_backlog"]["metrics"]
    assert am["events_active"] == 4
    assert am["session_failed_slices"] == 1
    assert am["session_unconfirmed_slices"] == 1
    assert checks["archive_backlog"]["status"] == "warn"

    # Safe supersede dry_run vs apply (verifying Layer 0 immutability!)
    ev_before = [svc.owner.get_event(f"ev_bg_{i}") for i in range(4)]

    preview = diag.supersede_fact(
        duplicate_fact_id="fact_dup_copy",
        canonical_fact_id="fact_dup_canon",
        dry_run=True,
        now=BASE_TS,
    )
    assert preview["dry_run"] is True
    assert preview["applied"] is False
    assert preview["layer0_untouched"] is True
    assert preview["merged_evidence_ids"] == ["ev_bg_1"]
    assert svc.owner.get_fact("fact_dup_copy")["superseded_by"] is None

    applied = diag.supersede_fact(
        duplicate_fact_id="fact_dup_copy",
        canonical_fact_id="fact_dup_canon",
        dry_run=False,
        now=BASE_TS,
    )
    assert applied["dry_run"] is False
    assert applied["applied"] is True
    assert applied["layer0_untouched"] is True
    assert applied["duplicate_fact"]["superseded_by"] == "fact_dup_canon"
    assert applied["duplicate_fact"]["valid_until"] == BASE_TS
    assert set(applied["canonical_fact"]["evidence_event_ids"]) == {"ev_bg_0", "ev_bg_1"}

    # Layer 0 events are byte-for-byte untouched!
    ev_after = [svc.owner.get_event(f"ev_bg_{i}") for i in range(4)]
    assert ev_after == ev_before

    # Duplicate count for that pair is now gone!
    report_after = diag.run_checkup(now=BASE_TS)
    dup_after = next(c for c in report_after["checks"] if c["id"] == "duplicate_facts")
    assert not any(it["duplicate_fact_id"] == "fact_dup_copy" for it in dup_after["items"])


def test_diagnostics_storage_security_catches_non_fernet_blob_and_legacy_drive_guard(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(
        tmp_path,
        vault_key,
        gdrive_export_folder_id=LEGACY_FROZEN_DRIVE_FOLDER_ID,
    )
    svc = _make_service(s)
    # Tamper a world_events row with raw plaintext (non-Fernet) bytes to verify detection
    svc.world.record_world_event(
        source="surf",
        event_type="note",
        topic="t",
        summary="clean summary",
        now=BASE_TS,
    )
    wconn = svc.world._connect(readonly=False)
    try:
        wconn.execute("UPDATE world_events SET payload_blob=?", (b'{"plaintext":"oops"}',))
        wconn.commit()
    finally:
        wconn.close()

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    sec = next(c for c in report["checks"] if c["id"] == "storage_security")
    assert sec["status"] == "critical"
    assert sec["metrics"]["non_fernet_blobs"] >= 1
    assert sec["metrics"]["legacy_drive_safe"] is False
    kinds = {it["kind"] for it in sec["items"]}
    assert "non_fernet_blob" in kinds
    assert "legacy_drive_guard_violation" in kinds


# ---------------------------------------------------------------------------
# 2. HybridRetriever.debug_search() & Zero Impact on Standard recall()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debug_search_breakdowns_toggles_bitemporal_graph_and_recall_parity(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key)
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(s, embedder=emb)

    t_old = BASE_TS - 60 * DAY
    t_hist = BASE_TS - 30 * DAY
    t_switch = BASE_TS - 5 * DAY

    svc.owner.ingest_event(
        event_id="ev_dbg_1",
        dedupe_key="dbg-1",
        source_client="tg_private",
        tag="coffee",
        user_text="最喜欢少冰无糖燕麦拿铁。",
        assistant_text="记住啦。",
        timestamp_utc=BASE_TS - 2 * DAY,
        embedding=emb.embed_sync("燕麦拿铁 少冰无糖"),
    )

    # Semantic paraphrase fact
    svc.owner.record_fact(
        fact_id="fact_latte",
        source="tg_private",
        topic="饮品口味",
        text="BOISER 习惯喝少冰无糖燕麦拿铁，下午写代码偏爱深度烘焙浓缩。",
        tags=("coffee", "pref"),
        entities=("BOISER",),
        evidence_event_ids=("ev_dbg_1",),
        embedding=emb.embed_sync("BOISER 习惯喝少冰无糖燕麦拿铁，下午写代码偏爱深度烘焙浓缩。"),
        now=BASE_TS - 2 * DAY,
    )

    # 1-hop graph pair (shared entity + explicit link)
    svc.owner.record_fact(
        fact_id="fact_seed",
        source="antigravity_mac",
        topic="代号泰坦存储阵列",
        text="代号泰坦存储阵列采用四盘位 RAID5 企业级机械硬盘。",
        tags=("storage",),
        entities=("ProjectTitan",),
        embedding=emb.embed_sync("代号泰坦存储阵列 RAID5 四盘位"),
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_hop",
        source="antigravity_mac",
        topic="山特不间断电源策略",
        text="客厅机柜配备山特城堡款 UPS 电源，断电五分钟后平滑关机。",
        tags=("power",),
        entities=("ProjectTitan",),
        links=({"dst_id": "fact_seed", "relation": "protects", "weight": 1.3},),
        embedding=emb.embed_sync("山特城堡款 UPS 不间断电源"),
        now=BASE_TS - 2 * DAY,
    )

    # Bi-temporal superseded pair
    svc.owner.record_fact(
        fact_id="fact_model_old",
        source="antigravity_mac",
        topic="主力推理模型配置",
        text="默认主力推理模型配置为 Gemini 2.5 Pro。",
        tags=("llm",),
        valid_from=t_old,
        embedding=emb.embed_sync("主力推理模型 Gemini 2.5 Pro"),
        now=t_old,
    )
    svc.owner.record_fact(
        fact_id="fact_model_new",
        source="antigravity_mac",
        topic="主力推理模型配置",
        text="默认主力推理模型已升级为 Gemini 4 Hydrogen。",
        tags=("llm",),
        valid_from=t_switch,
        supersede_id="fact_model_old",
        embedding=emb.embed_sync("主力推理模型 Gemini 4 Hydrogen"),
        now=t_switch,
    )

    # Baseline standard recall BEFORE debug_search
    recall_before = await svc.retriever.recall("代号泰坦存储阵列 RAID5", limit=5, now=BASE_TS)

    # 1. 1-hop graph path attribution + full breakdown fields
    dbg_graph = await svc.retriever.debug_search(
        "代号泰坦存储阵列 RAID5",
        layers=("facts",),
        top_k=5,
        enable_graph=True,
        now=BASE_TS,
    )
    qa = dbg_graph["query_analysis"]
    assert qa["vector_mode"] == "semantic"
    assert len(qa["cjk_terms"]) > 0
    assert qa["fts_query"]
    for stage in ("snapshot", "embed", "fts", "vector", "graph", "fusion", "total"):
        assert stage in qa["timing_ms"]
    assert dbg_graph["snapshot_stats"]["semantic_vectors"] >= 5

    hop_hit = next((r for r in dbg_graph["results"] if r["id"] == "fact_hop"), None)
    assert hop_hit is not None
    assert hop_hit["via_hop"] == 1
    bd = hop_hit["score_breakdown"]
    assert bd["graph_boost"] > 0.0
    assert len(bd["graph_paths"]) >= 1
    path_rels = {p["relation"] for p in bd["graph_paths"]}
    assert "shared_entity" in path_rels or "protects" in path_rels
    for req_key in (
        "fts_rank",
        "fts_rrf",
        "vec_rank",
        "vec_rrf",
        "vec_sim",
        "lexical_score",
        "graph_boost",
        "graph_paths",
        "recency_decay",
        "age_days",
        "heat",
        "heat_factor",
        "layer_weight",
        "raw_rrf",
        "final_score",
    ):
        assert req_key in bd

    # Disabling 1-hop graph removes fact_hop!
    dbg_no_graph = await svc.retriever.debug_search(
        "代号泰坦存储阵列 RAID5",
        layers=("facts",),
        top_k=5,
        enable_graph=False,
        now=BASE_TS,
    )
    assert all(r["id"] != "fact_hop" for r in dbg_no_graph["results"])

    # 2. Channel ablation toggles on semantic paraphrase query
    dbg_fts_only = await svc.retriever.debug_search(
        "早上买什么提神饮料最合胃口",
        layers=("facts",),
        enable_fts=True,
        enable_vector=False,
        enable_graph=False,
        now=BASE_TS,
    )
    assert dbg_fts_only["query_analysis"]["vector_mode"] == "none"
    assert all(r["id"] != "fact_latte" for r in dbg_fts_only["results"])

    dbg_vec_only = await svc.retriever.debug_search(
        "早上买什么提神饮料最合胃口",
        layers=("facts",),
        enable_fts=False,
        enable_vector=True,
        enable_graph=False,
        enable_recency=False,
        now=BASE_TS,
    )
    assert dbg_vec_only["query_analysis"]["vector_mode"] == "semantic"
    assert dbg_vec_only["results"][0]["id"] == "fact_latte"
    assert dbg_vec_only["results"][0]["score_breakdown"]["recency_decay"] == 0.0

    # 3. Bi-temporal as_of: current excludes old; historical ISO & float recover old & exclude new
    dbg_now = await svc.retriever.debug_search("主力推理模型配置", layers=("facts",), now=BASE_TS)
    now_ids = [r["id"] for r in dbg_now["results"]]
    assert "fact_model_new" in now_ids
    assert "fact_model_old" not in now_ids

    hist_iso = datetime.fromtimestamp(t_hist, UTC).isoformat().replace("+00:00", "Z")
    dbg_hist = await svc.retriever.debug_search(
        "主力推理模型配置",
        layers=("facts",),
        as_of=hist_iso,
        now=BASE_TS,
    )
    hist_ids = [r["id"] for r in dbg_hist["results"]]
    assert "fact_model_old" in hist_ids
    assert "fact_model_new" not in hist_ids
    assert dbg_hist["results"][0]["temporal"]["is_active"] is True

    # Regression (#16/#18): historical as_of with include_superseded=True MUST still exclude
    # future facts whose valid_from > as_of.
    dbg_hist_sup = await svc.retriever.debug_search(
        "主力推理模型配置",
        layers=("facts",),
        as_of=t_hist,
        include_superseded=True,
        now=BASE_TS,
    )
    hist_sup_ids = [r["id"] for r in dbg_hist_sup["results"]]
    assert "fact_model_old" in hist_sup_ids
    assert "fact_model_new" not in hist_sup_ids

    # 4. Source & tag filter (including case-insensitive badge & raw source ID matching, #16/#18)
    dbg_filtered = await svc.retriever.debug_search(
        "燕麦拿铁",
        source_filter="tg_private",
        tag_filter="#coffee",
        now=BASE_TS,
    )
    assert len(dbg_filtered["results"]) >= 1
    assert all(r["source"] == "tg_private" for r in dbg_filtered["results"])

    for badge_filter in ("TG", "[TG]", "tg"):
        dbg_tg = await svc.retriever.debug_search(
            "燕麦拿铁",
            source_filter=badge_filter,
            now=BASE_TS,
        )
        assert len(dbg_tg["results"]) >= 1, f"source_filter={badge_filter!r} returned empty"
        assert all(r["source"] == "tg_private" for r in dbg_tg["results"])

    for agy_filter in ("AGY", "[AGY]", "agy", "antigravity_mac"):
        dbg_agy = await svc.retriever.debug_search(
            "主力推理模型配置",
            layers=("facts",),
            source_filter=agy_filter,
            now=BASE_TS,
        )
        assert any(r["id"] == "fact_model_new" for r in dbg_agy["results"]), (
            f"source_filter={agy_filter!r} missed fact_model_new"
        )
        assert all(r["source"] == "antigravity_mac" for r in dbg_agy["results"])

    # 5. Zero impact on standard recall()
    recall_after = await svc.retriever.recall("代号泰坦存储阵列 RAID5", limit=5, now=BASE_TS)
    assert [(it["id"], it["score"], it["via_hop"]) for it in recall_after["items"]] == [
        (it["id"], it["score"], it["via_hop"]) for it in recall_before["items"]
    ]


# ---------------------------------------------------------------------------
# 3. Standalone Inspector Auth, Security Headers, UI Serving, APIs & Isolation
# ---------------------------------------------------------------------------


def test_inspector_fail_closed_when_unconfigured(tmp_path: Path, vault_key: str) -> None:
    s = _make_settings(tmp_path, vault_key, inspector_token="", token_admin="")
    svc = _make_service(s)
    app = create_inspector_app(s, service=svc)
    with TestClient(app) as client:
        # Unauthenticated healthz & auth status still work
        hz = client.get("/api/healthz")
        assert hz.status_code == 200
        assert hz.json()["service"] == "hakimi-memory-inspector"

        st = client.get("/api/auth/status")
        assert st.status_code == 200
        assert st.json() == {
            "authenticated": False,
            "configured": False,
            "auth_mode": "unconfigured",
            "method": None,
        }

        # Login & every protected route MUST fail closed with 503
        login = client.post("/api/auth/login", json={"token": "anything"})
        assert login.status_code == 503
        assert login.json()["error"]["code"] == "inspector_unconfigured"

        for method, path in (
            ("GET", "/api/overview"),
            ("GET", "/api/checkup"),
            ("GET", "/api/graph/constellation"),
            ("POST", "/api/debug/search"),
            ("GET", "/api/explore/events"),
            ("POST", "/api/benchmark/run"),
        ):
            r = client.request(method, path, json={} if method == "POST" else None)
            assert r.status_code == 503, f"Expected 503 on {method} {path}, got {r.status_code}"


def test_inspector_invalidates_cached_imports_after_release(tmp_path: Path, vault_key: str) -> None:
    settings = _make_settings(tmp_path, vault_key)
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text(
        '<link href="/static/styles.css"><script type="module" src="/static/app.js"></script>'
    )
    (ui / "styles.css").write_text("body { color: white }")
    (ui / "app.js").write_text('import "./constellation.js";')

    def load_release(module: str) -> str:
        (ui / "constellation.js").write_text(module)
        with TestClient(create_inspector_app(settings, ui_dir=ui)) as client:
            root = client.get("/")
            assert root.headers["cache-control"] == "no-cache"
            match = re.search(r'src="(/static/[a-f0-9]{16}/)app\.js"', root.text)
            assert match
            prefix = match.group(1)
            assert f'href="{prefix}styles.css"' in root.text
            for name in ("app.js", "constellation.js", "styles.css"):
                response = client.get(prefix + name)
                assert response.content == (ui / name).read_bytes()
                assert "immutable" in response.headers["cache-control"]
                assert client.get("/static/" + name).headers["cache-control"] == "no-cache"
            return prefix

    first = load_release("export const version = 1;")
    assert load_release("export const version = 1;") == first
    assert load_release("export const version = 2;") != first
    (ui / "styles.css").write_text("body { color: silver }")
    assert load_release("export const version = 1;") != first


def test_inspector_auth_cookie_bearer_security_headers_and_static_shell(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key, inspector_token=INSPECTOR_TOKEN)
    svc = _make_service(s)
    svc.owner.ingest_event(
        event_id="ev_secret_check",
        dedupe_key="sec-1",
        user_text="PRIVATE_MEM_MARKER_ONLY_IN_ZONE2",
        assistant_text="绝密对话内容不应该出现在首页静态HTML里。",
    )
    app = create_inspector_app(s, service=svc)

    with TestClient(app) as client:
        # Static shell `/` returns HTML with zero leaked memory data & strict security headers
        root = client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers["content-type"]
        assert "PRIVATE_MEM_MARKER_ONLY_IN_ZONE2" not in root.text
        assert root.headers["x-content-type-options"] == "nosniff"
        assert root.headers["x-frame-options"] == "DENY"
        assert root.headers["referrer-policy"] == "no-referrer"
        csp = root.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "https://" not in csp  # zero external CDNs

        # Static asset serving + zero external CDNs + path traversal refusal
        assert "https://" not in root.text
        assert re.search(r'src="/static/[a-f0-9]{16}/app\.js"', root.text)
        assert re.search(r'href="/static/[a-f0-9]{16}/styles\.css"', root.text)
        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        assert css.headers["x-content-type-options"] == "nosniff"
        js = client.get("/static/app.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        for extra_js in ("/static/constellation.js", "/static/graph_hud.js"):
            ejs = client.get(extra_js)
            assert ejs.status_code == 200
            assert "javascript" in ejs.headers["content-type"]
        trav = client.get("/static/../inspector_app.py")
        assert trav.status_code == 404

        # Unauthenticated API rejected with 401 + security headers + no-store
        unauth = client.get("/api/overview")
        assert unauth.status_code == 401
        assert unauth.headers["cache-control"] == "no-store"
        assert unauth.headers["x-frame-options"] == "DENY"

        # Query-param token strictly rejected
        qtok = client.get(f"/api/overview?token={INSPECTOR_TOKEN}")
        assert qtok.status_code == 401

        # Invalid token rejected on login & bearer
        bad_login = client.post("/api/auth/login", json={"token": "wrong-token"})
        assert bad_login.status_code == 401
        assert bad_login.json()["error"]["code"] == "invalid_token"
        bad_bearer = client.get("/api/overview", headers=auth_header("wrong-token"))
        assert bad_bearer.status_code == 401

        # Valid Bearer auth works
        ok_bearer = client.get("/api/overview", headers=auth_header(INSPECTOR_TOKEN))
        assert ok_bearer.status_code == 200

        # Cookie login flow: HttpOnly, SameSite=Strict, signed (never raw token)
        login = client.post("/api/auth/login", json={"token": INSPECTOR_TOKEN})
        assert login.status_code == 200
        assert login.json()["authenticated"] is True
        set_cookie = login.headers.get("set-cookie", "")
        assert SESSION_COOKIE_NAME in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "samesite=strict" in set_cookie.lower()
        assert INSPECTOR_TOKEN not in set_cookie  # raw token NEVER stored in cookie!

        # Cookie grants access & status reflects method='cookie'
        st = client.get("/api/auth/status")
        assert st.status_code == 200
        assert st.json()["authenticated"] is True
        assert st.json()["method"] == "cookie"
        assert st.json()["auth_mode"] == "inspector_token"

        ov = client.get("/api/overview")
        assert ov.status_code == 200

        # Tampered / expired cookies rejected
        expired_cookie = mint_session_cookie(INSPECTOR_TOKEN, ttl_seconds=-10)
        assert verify_session_cookie(expired_cookie, INSPECTOR_TOKEN) is False
        tampered_cookie = "9999999999." + "a" * 32 + "." + "b" * 64
        assert verify_session_cookie(tampered_cookie, INSPECTOR_TOKEN) is False

        # Logout clears cookie and revokes access
        lo = client.post("/api/auth/logout")
        assert lo.status_code == 200
        assert lo.json()["authenticated"] is False
        after_lo = client.get("/api/overview")
        assert after_lo.status_code == 401


def test_inspector_falls_back_to_admin_token_when_inspector_token_unset(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key, inspector_token="", token_admin=ADMIN_TOKEN)
    svc = _make_service(s)
    app = create_inspector_app(s, service=svc)
    with TestClient(app) as client:
        st = client.get("/api/auth/status")
        assert st.json()["configured"] is True
        assert st.json()["auth_mode"] == "admin_token"

        r = client.get("/api/overview", headers=auth_header(ADMIN_TOKEN))
        assert r.status_code == 200


def test_inspector_all_api_endpoints_layer0_immutability_and_zero_secret_leaks(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key, inspector_token=INSPECTOR_TOKEN)
    s.conversation_summary_turns = 60
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(s, embedder=emb)

    now_ts = time.time()

    # Seed rich multi-zone data
    ev1 = svc.owner.ingest_event(
        event_id="ev_api_1",
        dedupe_key="api-ev-1",
        source_client="antigravity_mac",
        tag="hakimi-memory",
        user_text="Inspector 全量接口验证事件，测试反向链接与不可变性。",
        assistant_text="已记录不可变 Layer 0 原话。",
        timestamp_utc=now_ts - 2 * DAY,
        embedding=None,  # intentional legacy_hash so backfill updates it!
    )
    svc.owner.add_amendment(ev1["id"], kind="note", content="附加修订说明", author="boiser")

    svc.owner.record_fact(
        fact_id="fact_api_canon",
        source="antigravity_mac",
        topic="Inspector 接口验证",
        text="独立 Inspector 端口提供完整只读探索、体检与召回评测接口。",
        category="infra",
        tags=("inspector",),
        entities=("InspectorHub", "DX4600"),
        evidence_event_ids=(ev1["id"],),
        embedding=emb.embed_sync("Inspector 端口 探索 体检"),
        heat_override=4,
        now=now_ts - DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_api_dup",
        source="tg_private",
        topic="Inspector 接口验证",
        text="独立 Inspector 端口提供完整只读探索、体检与召回评测接口",
        category="infra",
        tags=("inspector",),
        entities=("InspectorHub",),
        evidence_event_ids=(),
        embedding=emb.embed_sync("Inspector 端口 探索 体检"),
        heat_override=1,
        now=now_ts - DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_api_neighbor",
        source="antigravity_mac",
        topic="关联邻居节点",
        text="通过共享实体 InspectorHub 关联的邻居语义事实节点。",
        category="infra",
        entities=("InspectorHub",),
        links=({"dst_id": "fact_api_canon", "relation": "supports", "weight": 1.2},),
        evidence_event_ids=(ev1["id"],),
        embedding=emb.embed_sync("关联邻居节点"),
        now=now_ts - DAY,
    )
    svc.owner.save_episode(
        episode_id="ep_api_1",
        batch_id="batch_api_1",
        period="2026-12-01 ~ 2026-12-06",
        month="2026-12",
        start_ts=now_ts - 6 * DAY,
        end_ts=now_ts - DAY,
        overview="Inspector 开发与测试情景归档。",
        bullets=("完成 8 项体检引擎", "完成独立端口安全隔离"),
        tags=("inspector",),
        evidence_event_ids=(ev1["id"],),
        mark_events_archived=False,
        embedding=emb.embed_sync("Inspector 开发情景"),
        created_at=now_ts - DAY,
    )
    nb_res = svc.owner.add_notebook_entry(
        section="pinned_contract",
        title="核心契约",
        content="严禁篡改 Layer 0 原话。",
        tags=("contract",),
        pinned=True,
    )
    svc.owner.update_notebook_entry(nb_res["entry"]["id"], content="严禁篡改或删除 Layer 0 原话。")
    svc.owner.upsert_note_doc(
        slug="inspector-notes",
        category="code",
        title="Inspector 设计笔记",
        content="独立端口 12151，零外部 CDN。",
        tags=("inspector",),
    )
    svc.sessions.record_chronicle(
        PINNED_SCOPE,
        topic="群聊共识",
        text="每周五晚联机测试记忆系统。",
        created_at=now_ts,
    )
    svc.world.post_ledger(
        source_module="surf",
        event_type="ping",
        summary="Public world ledger entry",
        now=now_ts,
    )
    svc.world.record_public_interaction(
        reply_id="reply_world_1",
        scope=PINNED_SCOPE,
        expected_epoch=0,
        group_name="测试群",
        platform="onebot",
        bot_id="10001",
        speakers=[{"id": "u_1", "name": "群友A"}],
        bot_reply="公共交互回复内容",
        message={"text": "大家好"},
        created_at=now_ts - 0.9 * DAY,
    )

    app = create_inspector_app(s, service=svc)
    hdrs = auth_header(INSPECTOR_TOKEN)
    secrets_to_guard = [INSPECTOR_TOKEN, ADMIN_TOKEN, OWNER_TOKEN, vault_key]
    all_responses_text: list[str] = []

    with TestClient(app) as client:
        # 1. Overview
        r_ov = client.get("/api/overview", headers=hdrs)
        assert r_ov.status_code == 200
        ov = r_ov.json()
        assert ov["ports"]["inspector_port"] == 12151
        assert ov["ports"]["memory_port"] == 12150
        assert ov["owner"]["events_total"] == 1
        assert ov["sessions"]["count"] == 1
        assert "antigravity_mac" in ov["client_activity"]
        all_responses_text.append(r_ov.text)

        # 2. Checkup & Supersede Fact (dry_run + apply + 409 on re-apply)
        r_chk = client.get("/api/checkup", headers=hdrs)
        assert r_chk.status_code == 200
        assert len(r_chk.json()["checks"]) == 8
        all_responses_text.append(r_chk.text)

        r_dry = client.post(
            "/api/checkup/supersede-fact",
            headers=hdrs,
            json={
                "duplicate_fact_id": "fact_api_dup",
                "canonical_fact_id": "fact_api_canon",
                "dry_run": True,
            },
        )
        assert r_dry.status_code == 200
        assert r_dry.json()["dry_run"] is True
        assert r_dry.json()["applied"] is False

        r_sup = client.post(
            "/api/checkup/supersede-fact",
            headers=hdrs,
            json={
                "duplicate_fact_id": "fact_api_dup",
                "canonical_fact_id": "fact_api_canon",
                "dry_run": False,
            },
        )
        assert r_sup.status_code == 200
        assert r_sup.json()["applied"] is True
        assert r_sup.json()["layer0_untouched"] is True

        r_dup_again = client.post(
            "/api/checkup/supersede-fact",
            headers=hdrs,
            json={
                "duplicate_fact_id": "fact_api_dup",
                "canonical_fact_id": "fact_api_canon",
                "dry_run": False,
            },
        )
        assert r_dup_again.status_code == 409

        # 3. Debug Search (valid + invalid as_of -> 422)
        r_dbg = client.post(
            "/api/debug/search",
            headers=hdrs,
            json={"query": "Inspector 接口验证", "top_k": 5, "enable_graph": True},
        )
        assert r_dbg.status_code == 200
        dbg = r_dbg.json()
        assert len(dbg["results"]) >= 1
        assert "score_breakdown" in dbg["results"][0]
        all_responses_text.append(r_dbg.text)

        r_bad_asof = client.post(
            "/api/debug/search",
            headers=hdrs,
            json={"query": "test", "as_of": "not-a-timestamp"},
        )
        assert r_bad_asof.status_code == 422

        # 4. Explorer Endpoints (Events + Reverse Links + Layer 0 Immutability)
        r_evs = client.get("/api/explore/events?q=反向链接", headers=hdrs)
        assert r_evs.status_code == 200
        assert r_evs.json()["total"] == 1
        all_responses_text.append(r_evs.text)

        r_ev_det = client.get(f"/api/explore/events/{ev1['id']}", headers=hdrs)
        assert r_ev_det.status_code == 200
        ev_det = r_ev_det.json()
        assert len(ev_det["amendments"]) == 1
        assert any(f["id"] == "fact_api_canon" for f in ev_det["reverse_facts"])
        assert any(ep["id"] == "ep_api_1" for ep in ev_det["reverse_episodes"])
        all_responses_text.append(r_ev_det.text)

        # Layer 0 Immutability: DELETE / PUT / PATCH strictly forbidden (405)
        for verb in ("DELETE", "PUT", "PATCH"):
            r_mut = client.request(verb, f"/api/explore/events/{ev1['id']}", headers=hdrs)
            assert r_mut.status_code == 405
            assert r_mut.json()["error"]["code"] == "immutable_ledger"

        # Facts + 1-Hop Ego Graph
        r_facts = client.get("/api/explore/facts?status=all", headers=hdrs)
        assert r_facts.status_code == 200
        assert r_facts.json()["counts"]["superseded"] == 1
        assert r_facts.json()["counts"]["active"] == 2
        all_responses_text.append(r_facts.text)

        r_graph = client.get("/api/explore/facts/fact_api_canon/graph", headers=hdrs)
        assert r_graph.status_code == 200
        gr = r_graph.json()
        assert gr["center_id"] == "fact_api_canon"
        node_ids = {n["id"] for n in gr["nodes"]}
        assert "fact_api_canon" in node_ids
        assert "fact_api_neighbor" in node_ids
        assert any(n["kind"] == "entity" and n["label"] == "InspectorHub" for n in gr["nodes"])
        all_responses_text.append(r_graph.text)

        # Episodes, Notebook (with revisions), Notes, Sessions (+detail), World
        r_eps = client.get("/api/explore/episodes", headers=hdrs)
        assert r_eps.status_code == 200 and r_eps.json()["total"] == 1
        all_responses_text.append(r_eps.text)

        r_nb = client.get("/api/explore/notebook", headers=hdrs)
        assert r_nb.status_code == 200
        assert r_nb.json()["total"] == 1
        assert len(r_nb.json()["entries"][0]["revisions"]) == 2
        all_responses_text.append(r_nb.text)

        r_notes = client.get("/api/explore/notes", headers=hdrs)
        assert r_notes.status_code == 200 and r_notes.json()["total"] == 1
        all_responses_text.append(r_notes.text)

        r_sess = client.get("/api/explore/sessions", headers=hdrs)
        assert r_sess.status_code == 200 and r_sess.json()["total"] == 1
        all_responses_text.append(r_sess.text)

        r_sdet = client.get(f"/api/explore/sessions/detail?scope={PINNED_SCOPE}", headers=hdrs)
        assert r_sdet.status_code == 200 and r_sdet.json()["scope"] == PINNED_SCOPE
        all_responses_text.append(r_sdet.text)

        r_world = client.get("/api/explore/world", headers=hdrs)
        assert r_world.status_code == 200
        world_data = r_world.json()
        assert len(world_data["ledger"]) == 1
        assert world_data["stats"]["public_interactions_count"] == 1
        assert len(world_data["interactions"]) == world_data["stats"]["public_interactions_count"]
        all_responses_text.append(r_world.text)

        # include_settled=false still honors the 12h active window for interactions
        r_world_active = client.get("/api/explore/world?include_settled=false", headers=hdrs)
        assert r_world_active.status_code == 200
        assert r_world_active.json()["interactions"] == []

        # 4b. Full Constellation Graph endpoint (all kinds, checkup annotations & X-Ray edges)
        r_const = client.get("/api/graph/constellation", headers=hdrs)
        assert r_const.status_code == 200
        cg = r_const.json()
        assert 0 <= cg["health_score"] <= 100
        assert cg["time_range"]["min_ts"] <= cg["time_range"]["max_ts"]
        cg_nodes = {n["id"]: n for n in cg["nodes"]}
        assert "fact:fact_api_canon" in cg_nodes
        assert "fact:fact_api_dup" in cg_nodes
        assert "fact:fact_api_neighbor" in cg_nodes
        assert f"event:{ev1['id']}" in cg_nodes
        assert "episode:ep_api_1" in cg_nodes
        assert any(n["kind"] == "entity" and n["label"] == "@InspectorHub" for n in cg["nodes"])
        assert any(n["kind"] == "notebook" for n in cg["nodes"])
        assert any(n["kind"] == "note" for n in cg["nodes"])
        assert any(n["kind"] == "session" and n["zone"] == 1 for n in cg["nodes"])
        # Superseded edge & fact_link edge present
        assert any(
            e["kind"] == "supersedes"
            and e["source"] == "fact:fact_api_canon"
            and e["target"] == "fact:fact_api_dup"
            for e in cg["edges"]
        )
        assert any(e["kind"] == "fact_link" and e["relation"] == "supports" for e in cg["edges"])
        all_responses_text.append(r_const.text)

        # 5. Benchmark Run
        r_bench = client.post("/api/benchmark/run", headers=hdrs, json={"top_k": 5})
        assert r_bench.status_code == 200
        bench = r_bench.json()
        assert bench["summary_metrics"]["recall_at_5"] == 1.0
        assert len(bench["ablations"]) == 4
        all_responses_text.append(r_bench.text)

        # 6. Safe Admin Actions (backfill, export, backup, invalidate-index)
        r_bf = client.post("/api/actions/backfill", headers=hdrs, json={"limit": 10})
        assert r_bf.status_code == 200
        assert r_bf.json()["updated"] >= 1
        all_responses_text.append(r_bf.text)

        r_exp = client.post("/api/actions/export", headers=hdrs)
        assert r_exp.status_code == 200 and r_exp.json()["action"] == "export"
        all_responses_text.append(r_exp.text)

        r_bak = client.post("/api/actions/backup", headers=hdrs)
        assert r_bak.status_code == 200 and r_bak.json()["action"] == "backup"
        all_responses_text.append(r_bak.text)

        r_inv = client.post("/api/actions/invalidate-index", headers=hdrs)
        assert r_inv.status_code == 200
        assert "snapshot_stats" in r_inv.json()
        all_responses_text.append(r_inv.text)

    # Zero secret leakage across EVERY single Inspector API response!
    joined = "\n".join(all_responses_text)
    for secret in secrets_to_guard:
        assert secret not in joined, "Secret leaked in Inspector API response!"


# ---------------------------------------------------------------------------
# 4. Dual-Port Separation & Config Invariants
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dual_port_config_isolation_and_same_port_rejection(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key, inspector_token=INSPECTOR_TOKEN)
    # inspector_token must be registered in configured_secrets() for redaction
    assert INSPECTOR_TOKEN in s.configured_secrets()
    assert s.inspector_host == "127.0.0.1"
    assert s.inspector_port == 12151
    assert s.memory_port == 12150

    # Main client API port (12150) MUST NOT expose Inspector routes!
    svc = _make_service(s)
    main_app = create_app(s, service=svc)
    with TestClient(main_app) as main_client:
        for path in (
            "/api/overview",
            "/api/checkup",
            "/api/graph/constellation",
            "/api/debug/search",
            "/api/benchmark/run",
        ):
            resp = main_client.get(path, headers=auth_header(ADMIN_TOKEN))
            assert resp.status_code == 404, f"Main API unexpectedly exposed {path}"

    # serve_dual_servers must refuse identical memory_port and inspector_port
    bad_s = _make_settings(tmp_path, vault_key, memory_port=12150, inspector_port=12150)
    with pytest.raises(ValueError, match="must differ"):
        await serve_dual_servers(bad_s, service=svc)

    # Verify Vault key generation sanity & clean shutdown
    assert len(Vault.generate_key()) >= 32
    assert json.loads(json.dumps({"port": s.inspector_port}))["port"] == 12151
