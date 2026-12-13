"""Tests for checkup rule calibration (false-positive elimination + strict regressions)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics, _is_log_or_recap_fact
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.pipeline.llm_router import LLMRouter

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SCOPE,
    FakeEmbedder,
    FakeLLMProvider,
)

BASE_TS = 1_800_000_000.0
DAY = 86_400.0
REQUIRED_CHECK_KEYS = frozenset(
    {
        "id",
        "title",
        "category",
        "status",
        "severity",
        "count",
        "score_penalty",
        "summary",
        "metrics",
        "items",
        "can_autofix",
    }
)


def _make_service(
    tmp_path: Path,
    vault_key: str,
    *,
    embedder: Any | None = None,
    archive_threshold: int = 40,
) -> MemoryService:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        archive_threshold=archive_threshold,
        archive_batch_size=10,
        local_export_dir=tmp_path / "exports",
        local_backup_dir=tmp_path / "backups",
    )
    emb = embedder if embedder is not None else FakeEmbedder()
    router = LLMRouter(
        s,
        primary=FakeLLMProvider("openclaw", model="openclaw/main"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s, embedder=emb, llm_router=router)
    svc.initialize()
    return svc


def _assert_ui_schema_contract(report: dict[str, Any]) -> None:
    """Guarantee 100% compatibility with views_overview_checkup.js."""
    assert isinstance(report["generated_at"], str)
    assert 0 <= int(report["health_score"]) <= 100
    assert report["status"] in {"healthy", "warn", "critical"}
    sc = report["summary_counts"]
    assert sc["total_checks"] == len(report["checks"]) == 8
    for chk in report["checks"]:
        assert REQUIRED_CHECK_KEYS.issubset(chk.keys()), f"Missing keys in {chk.get('id')}"
        assert chk["status"] in {"ok", "warn", "critical"}
        assert chk["severity"] in {"info", "warn", "critical"}
        assert isinstance(chk["count"], int) and chk["count"] >= 0
        assert isinstance(chk["score_penalty"], int) and chk["score_penalty"] >= 0
        assert isinstance(chk["summary"], str) and chk["summary"]
        assert isinstance(chk["metrics"], dict)
        assert isinstance(chk["items"], list)
        assert isinstance(chk["can_autofix"], bool)


def _add_session_slice(
    svc: MemoryService,
    *,
    seq: int,
    created_at: float,
    status: str,
    attempted_at: float | None,
    error: str | None = None,
) -> str:
    sl = svc.sessions.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=seq,
        last_seq=seq,
        messages=[{"seq": seq, "role": "user", "text": f"slice message {seq}"}],
        created_at=created_at,
    )
    sid = str(sl["slice_id"])
    _, _, db_path = svc.sessions.db_path(PINNED_SCOPE)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE memory_slice_jobs SET status=?, attempted_at=?, error=? WHERE id=?",
            (status, attempted_at, error, sid),
        )
        conn.commit()
    finally:
        conn.close()
    return sid


# ---------------------------------------------------------------------------
# Helper Unit Tests
# ---------------------------------------------------------------------------


def test_is_log_or_recap_fact_classification() -> None:
    assert _is_log_or_recap_fact({"category": "turn_recap", "source": "surf_tg"}) is True
    assert _is_log_or_recap_fact({"category": "TURN_RECAP", "source": "other"}) is True
    assert _is_log_or_recap_fact({"category": "event", "source": "minecraft"}) is True
    assert _is_log_or_recap_fact({"category": "event", "source": "chat:telegram"}) is True
    assert _is_log_or_recap_fact({"category": "event", "source": "chat:onebot"}) is True

    assert _is_log_or_recap_fact({"category": "event", "source": "episode:ep_1"}) is False
    assert _is_log_or_recap_fact({"category": "infra", "source": "antigravity_mac"}) is False
    assert _is_log_or_recap_fact({"category": "preference", "source": "tg_private"}) is False


# ---------------------------------------------------------------------------
# 1. archive_backlog: Legacy vs Recent Zone 1 Slices
# ---------------------------------------------------------------------------


def test_archive_backlog_ignores_legacy_slices_and_catches_recent(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key, archive_threshold=40)

    # Seed 12 legacy failed slices (>7d old) + 3 legacy unconfirmed (1 with NULL attempted_at)
    for i in range(12):
        _add_session_slice(
            svc,
            seq=i + 1,
            created_at=BASE_TS - 25 * DAY,
            status="failed",
            attempted_at=BASE_TS - 20 * DAY,
            error="legacy_timeout",
        )
    for i in range(2):
        _add_session_slice(
            svc,
            seq=100 + i,
            created_at=BASE_TS - 18 * DAY,
            status="unconfirmed",
            attempted_at=BASE_TS - 18 * DAY,
            error="archive_interrupted",
        )
    _add_session_slice(
        svc,
        seq=103,
        created_at=BASE_TS - 15 * DAY,
        status="unconfirmed",
        attempted_at=None,
        error="legacy_null_attempted",
    )

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report)

    arch = next(c for c in report["checks"] if c["id"] == "archive_backlog")
    assert arch["status"] == "ok"
    assert arch["severity"] == "info"
    assert arch["count"] == 0
    assert arch["score_penalty"] == 0
    assert arch["items"] == []
    assert "历史" in arch["summary"]

    m = arch["metrics"]
    assert m["session_failed_slices"] == 12
    assert m["session_unconfirmed_slices"] == 3
    assert m["recent_failed_slices"] == 0
    assert m["legacy_failed_slices"] == 12
    assert m["recent_unconfirmed_slices"] == 0
    assert m["legacy_unconfirmed_slices"] == 3
    assert m["recent_window_days"] == 7

    # Constellation graph should NOT mark session node with warning for purely legacy slices
    cg = diag.build_constellation_graph(now=BASE_TS)
    sess_nodes = [n for n in cg["nodes"] if n["kind"] == "session"]
    assert len(sess_nodes) == 1
    assert sess_nodes[0]["issues"] == []

    # Add 9 recent failed slices (within 7d, incl. 1 retried old slice & 1 recent NULL attempted_at)
    for i in range(7):
        _add_session_slice(
            svc,
            seq=200 + i,
            created_at=BASE_TS - 2 * DAY,
            status="failed",
            attempted_at=BASE_TS - 1 * DAY,
            error="vertex_call_failed",
        )
    _add_session_slice(
        svc,
        seq=208,
        created_at=BASE_TS - 30 * DAY,
        status="failed",
        attempted_at=BASE_TS - 2 * DAY,
        error="vertex_call_failed",
    )
    _add_session_slice(
        svc,
        seq=209,
        created_at=BASE_TS - 1 * DAY,
        status="failed",
        attempted_at=None,
        error="recent_null_attempted",
    )

    report_warn = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report_warn)
    arch_w = next(c for c in report_warn["checks"] if c["id"] == "archive_backlog")
    assert arch_w["status"] == "warn"
    assert arch_w["severity"] == "warn"
    assert arch_w["count"] == 9
    assert arch_w["score_penalty"] == 6
    assert arch_w["metrics"]["recent_failed_slices"] == 9
    assert arch_w["metrics"]["legacy_failed_slices"] == 12
    assert arch_w["metrics"]["session_failed_slices"] == 21
    assert len(arch_w["items"]) == 1
    assert arch_w["items"][0]["count"] == 9
    assert arch_w["items"][0]["legacy_count"] == 12

    # 10th recent failed slice pushes archive_backlog to critical!
    _add_session_slice(
        svc,
        seq=210,
        created_at=BASE_TS - 1 * DAY,
        status="failed",
        attempted_at=BASE_TS - 0.5 * DAY,
        error="vertex_call_failed",
    )
    report_crit = diag.run_checkup(now=BASE_TS)
    arch_c = next(c for c in report_crit["checks"] if c["id"] == "archive_backlog")
    assert arch_c["status"] == "critical"
    assert arch_c["severity"] == "critical"
    assert arch_c["metrics"]["recent_failed_slices"] == 10


def test_archive_backlog_severe_zone2_still_critical(tmp_path: Path, vault_key: str) -> None:
    svc = _make_service(tmp_path, vault_key, archive_threshold=4)
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    for i in range(12):  # 12 >= threshold * 3 (12)
        svc.owner.ingest_event(
            event_id=f"ev_z2_{i}",
            dedupe_key=f"z2-{i}",
            user_text=f"Zone 2 待归档测试消息 {i}",
            assistant_text="收到。",
            timestamp_utc=BASE_TS - i * 60,
            embedding=emb.embed_sync(f"待归档 {i}"),
        )
    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    arch = next(c for c in report["checks"] if c["id"] == "archive_backlog")
    assert arch["status"] == "critical"
    assert arch["metrics"]["events_active"] == 12


# ---------------------------------------------------------------------------
# 2. duplicate_facts: Skip Log/Recap Facts, Keep Distilled Duplicates Strict
# ---------------------------------------------------------------------------


def test_duplicate_facts_skips_minecraft_and_turn_recap_but_catches_distilled(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_dup_src",
        dedupe_key="dup-src",
        user_text="确认项目记忆库运行在绿联 DX4600 私有网络上。",
        assistant_text="已记下。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("绿联 DX4600 记忆库"),
    )

    # Identical vectors for different-date MC logs & raw chat turns
    mc_vec = emb.embed_sync("MC游玩小记 石器阶段 砍树挖矿")
    svc.owner.record_fact(
        fact_id="mc_day1",
        source="minecraft",
        topic="MC游玩:2026-12-10:1797000001",
        text="MC游玩小记(90分钟,石器阶段):见闻: 在森林边缘砍树挖矿建小屋。",
        category="event",
        tags=("minecraft", "MC游玩"),
        embedding=mc_vec,
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="mc_day2",
        source="minecraft",
        topic="MC游玩:2026-12-11:1797086401",
        text="MC游玩小记(90分钟,石器阶段):见闻: 在森林边缘砍树挖矿建小屋。",
        category="event",
        tags=("minecraft", "MC游玩"),
        embedding=mc_vec,
        now=BASE_TS - 2 * DAY,
    )

    chat_vec = emb.embed_sync("早安宝宝 晚安宝宝 日常问候")
    svc.owner.record_fact(
        fact_id="tg_turn_1",
        source="chat:telegram",
        topic="telegram_turn",
        text="早安宝宝，今天也要加油哦！",
        category="turn_recap",
        embedding=chat_vec,
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="tg_turn_2",
        source="chat:telegram",
        topic="telegram_turn",
        text="晚安宝宝，记得早点休息！",
        category="turn_recap",
        embedding=chat_vec,
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="qq_turn_1",
        source="chat:onebot",
        topic="onebot_turn",
        text="早安宝宝，今天也要加油哦！",
        category="turn_recap",
        embedding=chat_vec,
        now=BASE_TS - 1 * DAY,
    )

    # Distilled non-duplicate baseline fact
    svc.owner.record_fact(
        fact_id="distilled_clean",
        source="episode:ep_1",
        topic="绿联 DX4600 网络拓扑",
        text="记忆中枢部署在绿联 DX4600，经由局域网和内网隧道稳定访问。",
        category="infra",
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("绿联 DX4600 局域网 隧道"),
        now=BASE_TS - DAY,
    )

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report)
    dup = next(c for c in report["checks"] if c["id"] == "duplicate_facts")
    assert dup["status"] == "ok"
    assert dup["count"] == 0
    assert dup["score_penalty"] == 0
    assert dup["can_autofix"] is False
    assert dup["metrics"]["skipped_log_recap_facts"] == 5
    assert dup["metrics"]["active_facts_scanned"] == 1
    assert dup["metrics"]["duplicate_pairs"] == 0

    # Now add a genuine duplicate distilled fact -> MUST be caught strictly!
    svc.owner.record_fact(
        fact_id="distilled_dup",
        source="episode:ep_2",
        topic="绿联 DX4600 网络拓扑",
        text="记忆中枢部署在绿联 DX4600，经由局域网和内网隧道稳定访问",
        category="infra",
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("绿联 DX4600 局域网 隧道"),
        now=BASE_TS - 12 * 3600,
    )

    report2 = diag.run_checkup(now=BASE_TS)
    dup2 = next(c for c in report2["checks"] if c["id"] == "duplicate_facts")
    assert dup2["status"] == "warn"
    assert dup2["count"] == 1
    assert dup2["score_penalty"] == 3
    assert dup2["can_autofix"] is True
    assert dup2["metrics"]["skipped_log_recap_facts"] == 5
    assert dup2["metrics"]["active_facts_scanned"] == 2
    pair = dup2["items"][0]
    assert {pair["duplicate_fact_id"], pair["canonical_fact_id"]} == {
        "distilled_clean",
        "distilled_dup",
    }


# ---------------------------------------------------------------------------
# 3. orphan_evidence: Exempt Log/Recap Empty Evidence, Keep Broken & Distilled Strict
# ---------------------------------------------------------------------------


def test_orphan_evidence_exempts_log_recap_empty_but_catches_broken_and_distilled(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_valid_1",
        dedupe_key="valid-1",
        user_text="记录一条正常的 Layer 0 原话证据。",
        assistant_text="已保存。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("正常原话证据"),
    )

    # Exempt log/recap facts with empty evidence
    svc.owner.record_fact(
        fact_id="mc_empty_ev",
        source="minecraft",
        topic="MC里程碑:铁器阶段",
        text="在 Minecraft 世界里成功冶炼出第一批铁锭并进入铁器阶段。",
        category="event",
        evidence_event_ids=(),
        embedding=emb.embed_sync("铁器阶段 铁锭"),
        now=BASE_TS - DAY,
    )
    svc.owner.record_fact(
        fact_id="recap_empty_ev",
        source="chat:telegram",
        topic="telegram_turn",
        text="今天晚饭吃了寿喜锅，非常开心。",
        category="turn_recap",
        evidence_event_ids=(),
        embedding=emb.embed_sync("晚饭 寿喜锅"),
        now=BASE_TS - DAY,
    )
    # Valid distilled fact WITH evidence
    svc.owner.record_fact(
        fact_id="distilled_with_ev",
        source="episode:ep_10",
        topic="饮食偏好",
        text="BOISER 非常喜欢日式寿喜锅配无菌蛋。",
        category="preference",
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("日式寿喜锅 无菌蛋"),
        now=BASE_TS - DAY,
    )

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report)
    oe = next(c for c in report["checks"] if c["id"] == "orphan_evidence")
    assert oe["status"] == "ok"
    assert oe["count"] == 0
    assert oe["score_penalty"] == 0
    assert oe["metrics"]["missing_fact_evidence_refs"] == 0
    assert oe["metrics"]["missing_episode_evidence_refs"] == 0
    assert oe["metrics"]["active_facts_without_evidence"] == 0
    assert oe["metrics"]["exempt_log_recap_facts_without_evidence"] == 2

    # Regression 1: distilled fact WITHOUT evidence -> MUST be warned & penalized
    svc.owner.record_fact(
        fact_id="distilled_no_ev",
        source="episode:ep_11",
        topic="工作习惯",
        text="写完核心模块后习惯立刻补齐针对性单元测试。",
        category="preference",
        evidence_event_ids=(),
        embedding=emb.embed_sync("单元测试 习惯"),
        now=BASE_TS - DAY,
    )
    # Regression 2: broken evidence ref (even on a minecraft fact!) -> MUST be caught strictly!
    svc.owner.record_fact(
        fact_id="mc_broken_ref",
        source="minecraft",
        topic="MC游玩:2026-12-12:999",
        text="MC游玩小记(90分钟,铁器阶段):见闻: 探索废弃矿井。",
        category="event",
        evidence_event_ids=("ev_does_not_exist",),
        embedding=emb.embed_sync("废弃矿井 探索"),
        now=BASE_TS - DAY,
    )

    report2 = diag.run_checkup(now=BASE_TS)
    oe2 = next(c for c in report2["checks"] if c["id"] == "orphan_evidence")
    assert oe2["status"] == "warn"
    assert oe2["count"] == 2
    assert oe2["score_penalty"] == 5  # 1 * 4 (broken ref) + 1 (empty distilled fact)
    assert oe2["metrics"]["missing_fact_evidence_refs"] == 1
    assert oe2["metrics"]["active_facts_without_evidence"] == 1
    assert oe2["metrics"]["exempt_log_recap_facts_without_evidence"] == 2
    kinds = {it["kind"] for it in oe2["items"]}
    assert kinds == {"missing_event_ref_fact", "fact_empty_evidence"}


# ---------------------------------------------------------------------------
# 4. bitemporal_hygiene: Skip Log/Recap Topic Grouping, Keep All Integrity Checks Strict
# ---------------------------------------------------------------------------


def test_bitemporal_hygiene_skips_log_recap_topic_conflicts_and_keeps_strict_checks(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_bt_1",
        dedupe_key="bt-1",
        user_text="讨论 IDE 选型与日常对话。",
        assistant_text="好的。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("IDE 选型"),
    )

    # Generic log topics with many distinct active entries (turn_recap & minecraft)
    for idx, txt in enumerate(
        (
            "今天天气真不错，出门买杯拿铁。",
            "晚上继续推进项目测试验收。",
            "周末打算去公园散步放松一下。",
        )
    ):
        svc.owner.record_fact(
            fact_id=f"tg_recap_{idx}",
            source="chat:telegram",
            topic="telegram_turn",
            text=txt,
            category="turn_recap",
            embedding=emb.embed_sync(txt),
            now=BASE_TS - (3 - idx) * DAY,
        )
    for idx, txt in enumerate(("群里讨论新游戏上线时间。", "大家约好周五晚上一起联机开黑。")):
        svc.owner.record_fact(
            fact_id=f"qq_recap_{idx}",
            source="chat:onebot",
            topic="onebot_turn",
            text=txt,
            category="turn_recap",
            embedding=emb.embed_sync(txt),
            now=BASE_TS - (2 - idx) * DAY,
        )

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report)
    bt = next(c for c in report["checks"] if c["id"] == "bitemporal_hygiene")
    assert bt["status"] == "ok"
    assert bt["count"] == 0
    assert bt["score_penalty"] == 0
    assert bt["metrics"]["conflicting_active_topics"] == 0
    assert bt["metrics"]["skipped_log_recap_facts"] == 5

    # Regression 1: genuine conflicting active distilled facts on same topic -> MUST catch!
    svc.owner.record_fact(
        fact_id="dist_conf_1",
        source="episode:ep_20",
        topic="默认主力终端",
        text="BOISER 日常主力终端软件使用 iTerm2 配合 zsh。",
        category="preference",
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("iTerm2 zsh"),
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="dist_conf_2",
        source="episode:ep_21",
        topic="默认主力终端",
        text="BOISER 日常主力终端软件已全面切换为 Ghostty。",
        category="preference",
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("Ghostty 终端"),
        now=BASE_TS - DAY,
    )
    # Regression 2: inverted window on a turn_recap fact -> STILL strictly caught!
    svc.owner.record_fact(
        fact_id="recap_inverted",
        source="chat:telegram",
        topic="telegram_turn",
        text="一条有效时间窗口倒置的异常会话记录。",
        category="turn_recap",
        valid_from=BASE_TS - DAY,
        valid_until=BASE_TS - 5 * DAY,
        embedding=emb.embed_sync("异常窗口倒置"),
        now=BASE_TS - DAY,
    )

    report2 = diag.run_checkup(now=BASE_TS)
    bt2 = next(c for c in report2["checks"] if c["id"] == "bitemporal_hygiene")
    assert bt2["status"] == "warn"
    assert bt2["metrics"]["conflicting_active_topics"] == 1
    assert bt2["metrics"]["inverted_windows"] == 1
    assert bt2["metrics"]["skipped_log_recap_facts"] == 5


# ---------------------------------------------------------------------------
# 5. graph_hygiene: Allow Validly Superseded Historical Entities, Keep Corruptions Strict
# ---------------------------------------------------------------------------


def test_graph_hygiene_allows_superseded_historical_entities_and_catches_real_issues(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_gr_1",
        dedupe_key="gr-1",
        user_text="主力模型从旧版本升级到新版本。",
        assistant_text="已更新版本链。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("主力模型升级"),
    )

    svc.owner.record_fact(
        fact_id="fact_old_v1",
        source="episode:ep_30",
        topic="主力模型版本",
        text="旧版本主力推理模型部署在 DX4600 并接入 OpenClaw。",
        category="infra",
        entities=("DX4600", "OpenClaw", "GeminiOld"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 20 * DAY,
        embedding=emb.embed_sync("旧版本主力推理模型"),
        now=BASE_TS - 20 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_new_v2",
        source="episode:ep_31",
        topic="主力模型版本",
        text="新版本主力推理模型部署在 DX4600 并接入 OpenClaw 与 Vertex。",
        category="infra",
        entities=("DX4600", "OpenClaw", "VertexAI"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 2 * DAY,
        supersede_id="fact_old_v1",
        embedding=emb.embed_sync("新版本主力推理模型"),
        now=BASE_TS - 2 * DAY,
    )

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report)
    gh = next(c for c in report["checks"] if c["id"] == "graph_hygiene")
    assert gh["status"] == "ok"
    assert gh["count"] == 0
    assert gh["score_penalty"] == 0
    assert gh["items"] == []
    assert gh["metrics"]["orphan_entities"] == 0
    assert gh["metrics"]["inactive_fact_entities"] == 0
    assert gh["metrics"]["historical_superseded_fact_entities"] == 3
    assert gh["metrics"]["broken_links"] == 0
    assert gh["metrics"]["self_loops"] == 0
    assert gh["metrics"]["stale_links"] == 0

    # Now inject real graph anomalies:
    # (a) expired non-superseded fact with entity -> inactive_fact_entity
    svc.owner.record_fact(
        fact_id="fact_expired_only",
        source="episode:ep_32",
        topic="临时任务窗口",
        text="一项已过期但没有被新事实取代的临时任务。",
        category="event",
        entities=("TempTask",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 10 * DAY,
        valid_until=BASE_TS - 5 * DAY,
        embedding=emb.embed_sync("临时任务窗口"),
        now=BASE_TS - 10 * DAY,
    )
    # (b) broken superseded_by target with entity -> inactive_fact_entity (NOT valid historical!)
    svc.owner.record_fact(
        fact_id="fact_broken_sup_ent",
        source="episode:ep_33",
        topic="损坏取代链",
        text="指向不存在新版本的失效语义事实。",
        category="infra",
        entities=("BrokenRefEntity",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 10 * DAY,
        valid_until=BASE_TS - 2 * DAY,
        superseded_by_override="fact_missing_successor",
        embedding=emb.embed_sync("损坏取代链"),
        now=BASE_TS - 10 * DAY,
    )
    # (c) orphan entity, broken link, self-loop, and stale non-supersedes link
    conn = svc.owner._connect(readonly=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ent_blob = svc.owner.vault.seal("owner-memory:ent:ghost:norm", "GhostEntity")
        conn.execute(
            "INSERT INTO fact_entities(fact_id, entity_norm, entity_label) VALUES (?,?,?)",
            ("fact_deleted_ghost", "deadbeef11223344", ent_blob),
        )
        conn.execute(
            "INSERT INTO fact_links(src_id, dst_id, relation, weight, created_at) "
            "VALUES (?,?,?,?,?)",
            ("fact_new_v2", "fact_missing_node", "related", 1.0, BASE_TS),
        )
        conn.execute(
            "INSERT INTO fact_links(src_id, dst_id, relation, weight, created_at) "
            "VALUES (?,?,?,?,?)",
            ("fact_new_v2", "fact_new_v2", "self_ref", 1.0, BASE_TS),
        )
        conn.execute(
            "INSERT INTO fact_links(src_id, dst_id, relation, weight, created_at) "
            "VALUES (?,?,?,?,?)",
            ("fact_new_v2", "fact_old_v1", "relates_to", 0.8, BASE_TS),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    report2 = diag.run_checkup(now=BASE_TS)
    gh2 = next(c for c in report2["checks"] if c["id"] == "graph_hygiene")
    assert gh2["status"] == "warn"
    assert gh2["metrics"]["orphan_entities"] == 1
    assert gh2["metrics"]["inactive_fact_entities"] == 2
    assert gh2["metrics"]["historical_superseded_fact_entities"] == 3
    assert gh2["metrics"]["broken_links"] == 1
    assert gh2["metrics"]["self_loops"] == 1
    assert gh2["metrics"]["stale_links"] == 1
    assert gh2["score_penalty"] == 10


# ---------------------------------------------------------------------------
# 6. End-to-End Production-Mirror Healthy Score Verification (Read-Only Check)
# ---------------------------------------------------------------------------


def test_production_mirror_healthy_db_scores_100_without_mutating_data(
    tmp_path: Path, vault_key: str
) -> None:
    """Mirror healthy DX4600 state (legacy slices + MC + turn_recap + superseded entities)."""
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb, archive_threshold=40)

    ev = svc.owner.ingest_event(
        event_id="ev_prod_1",
        dedupe_key="prod-1",
        source_client="antigravity_mac",
        tag="infra",
        user_text="确认三区记忆架构与定期备份策略。",
        assistant_text="已确认并记录。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("三区记忆架构 备份策略"),
    )
    svc.owner.record_fact(
        fact_id="fact_ep_old",
        source="episode:ep_1",
        topic="冷备存储目录",
        text="早期加密冷备存放在本地临时归档目录中。",
        category="infra",
        entities=("DX4600", "Backup"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 30 * DAY,
        embedding=emb.embed_sync("早期加密冷备"),
        now=BASE_TS - 30 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_ep_cur",
        source="episode:ep_2",
        topic="冷备存储目录",
        text="正式加密冷备通过 VACUUM INTO 写入 Hakimi_Memory_Backup。",
        category="infra",
        entities=("DX4600", "Backup"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 2 * DAY,
        supersede_id="fact_ep_old",
        embedding=emb.embed_sync("正式加密冷备 VACUUM INTO"),
        now=BASE_TS - 2 * DAY,
    )

    # Minecraft templates + turn_recap logs with empty evidence
    mc_vec = emb.embed_sync("MC游玩小记 模板")
    for i in range(4):
        svc.owner.record_fact(
            fact_id=f"mc_log_{i}",
            source="minecraft",
            topic=f"MC游玩:2026-12-0{i + 1}:179700000{i}",
            text="MC游玩小记(90分钟,石器阶段):见闻: 采集木头与铁矿并修建据点。",
            category="event",
            embedding=mc_vec,
            now=BASE_TS - (10 - i) * DAY,
        )
    turn_vec = emb.embed_sync("早安宝宝")
    for i, text in enumerate(
        (
            "BOISER: 早安宝宝，今天也要加油！ / 哈基米: 早安喵~",
            "BOISER: 晚安宝宝，准备睡觉啦。 / 哈基米: 晚安好梦喵~",
            "BOISER: 午安宝宝，记得按时吃饭！ / 哈基米: 知道啦喵~",
        )
    ):
        svc.owner.record_fact(
            fact_id=f"turn_{i}",
            source="chat:telegram",
            topic="telegram_turn",
            text=text,
            category="turn_recap",
            embedding=turn_vec,
            now=BASE_TS - (5 - i) * DAY,
        )

    # Legacy pre-migration Zone 1 failed slices (>7d old)
    for i in range(10):
        _add_session_slice(
            svc,
            seq=i + 1,
            created_at=BASE_TS - 22 * DAY,
            status="failed",
            attempted_at=BASE_TS - 21 * DAY,
            error="pre_migration_failed",
        )

    owner_stats_before = svc.owner.stats(now=BASE_TS)
    session_stats_before = svc.sessions.stats(PINNED_SCOPE, now=BASE_TS)

    diag = MemoryDiagnostics(svc)
    report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(report)

    assert report["health_score"] == 100
    assert report["status"] == "healthy"
    assert report["summary_counts"] == {
        "total_checks": 8,
        "ok": 8,
        "warn": 0,
        "critical": 0,
        "total_issues": 0,
    }

    # Checkup is strictly read-only: zero mutations to owner or session stores
    assert svc.owner.stats(now=BASE_TS) == owner_stats_before
    assert svc.sessions.stats(PINNED_SCOPE, now=BASE_TS) == session_stats_before
