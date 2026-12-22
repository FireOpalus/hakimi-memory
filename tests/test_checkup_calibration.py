"""Tests for checkup rule calibration (false-positive elimination + strict regressions)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import (
    MemoryDiagnostics,
    _extract_explicit_dates,
    _extract_repo_slugs,
    _is_log_or_recap_fact,
    _is_valid_superseded_ref,
)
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
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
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
    assert _is_log_or_recap_fact({"category": "event", "source": "voice_companion"}) is True
    assert _is_log_or_recap_fact({"category": "event", "source": "VOICE_COMPANION"}) is True
    assert (
        _is_log_or_recap_fact(
            {
                "category": "event",
                "source": "qq_private",
                "topic": "语音伴随:Minecraft:2026-11-21",
            }
        )
        is True
    )
    assert (
        _is_log_or_recap_fact(
            {"category": "event", "source": "qq_private", "topic": "语音伴随：深夜通话:2026-12-01"}
        )
        is True
    )

    assert _is_log_or_recap_fact({"category": "event", "source": "episode:ep_1"}) is False
    assert _is_log_or_recap_fact({"category": "infra", "source": "antigravity_mac"}) is False
    assert _is_log_or_recap_fact({"category": "preference", "source": "tg_private"}) is False
    assert (
        _is_log_or_recap_fact(
            {"category": "event", "source": "qq_private", "topic": "约定一起玩MC"}
        )
        is False
    )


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
        text="旧版本主力推理模型部署在 DX4600 并接入 Hermes。",
        category="infra",
        entities=("DX4600", "Hermes", "GeminiOld"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 20 * DAY,
        embedding=emb.embed_sync("旧版本主力推理模型"),
        now=BASE_TS - 20 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_new_v2",
        source="episode:ep_31",
        topic="主力模型版本",
        text="新版本主力推理模型部署在 DX4600 并接入 Hermes 与 Vertex。",
        category="infra",
        entities=("DX4600", "Hermes", "VertexAI"),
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


# ---------------------------------------------------------------------------
# 7. Cross-Zone `self:` Supersede Validation (bitemporal_hygiene + graph_hygiene)
# ---------------------------------------------------------------------------


def test_cross_zone_self_supersede_validation_and_readonly_preload(
    tmp_path: Path, vault_key: str
) -> None:
    # Direct helper contract
    facts_map = {"om_live": {"id": "om_live"}}
    assert _is_valid_superseded_ref("om_live", facts_map, set()) is True
    assert _is_valid_superseded_ref("self:sf_valid", facts_map, {"sf_valid"}) is True
    assert _is_valid_superseded_ref("self:sf_ghost", facts_map, {"sf_valid"}) is False
    assert _is_valid_superseded_ref("self:", facts_map, {"sf_valid", ""}) is False
    assert _is_valid_superseded_ref("om_missing", facts_map, {"sf_valid"}) is False

    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    diag = MemoryDiagnostics(svc)

    # Strictly read-only: run_checkup MUST NEVER create self.sqlite3 when absent
    assert not svc.self_store.db_path.exists()
    empty_report = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(empty_report)
    assert not svc.self_store.db_path.exists()
    assert diag._preload_self_fact_ids() == set()

    # Empty SQLite file without `self_facts` table must degrade cleanly to empty set
    svc.self_store.db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_conn = sqlite3.connect(str(svc.self_store.db_path))
    tmp_conn.close()
    assert diag._preload_self_fact_ids() == set()
    svc.self_store.db_path.unlink()

    # Create a real Zone Self fact in self.sqlite3
    svc.self_store.initialize()
    sf_res = svc.self_store.record_experience(
        source="minecraft",
        topic="铁器阶段自驱探索",
        text="在 Minecraft 世界独自挖矿冶炼第一批铁锭。",
        domain_scope="game:minecraft",
        visibility_tier="self_personal",
        category="experience",
        entities=("Minecraft",),
        embedding=emb.embed_sync("铁器阶段自驱探索"),
        now=BASE_TS - 2 * DAY,
    )
    sf_id = str(sf_res["fact_id"])

    ev = svc.owner.ingest_event(
        event_id="ev_cz_1",
        dedupe_key="cz-1",
        user_text="确认旧版 MC 遥测记录已迁移到 Zone Self。",
        assistant_text="已归档。",
        timestamp_utc=BASE_TS - 5 * DAY,
        embedding=emb.embed_sync("迁移到 Zone Self"),
    )
    svc.owner.record_fact(
        fact_id="om_migrated_to_self",
        source="minecraft",
        topic="旧MC铁器遥测",
        text="早期写入 Zone 2 的 Minecraft 铁器阶段探索日志，已跨区迁移至 Zone Self。",
        category="event",
        entities=("Minecraft", "IronAge"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 10 * DAY,
        valid_until=BASE_TS - 2 * DAY,
        superseded_by_override=f"self:{sf_id}",
        embedding=emb.embed_sync("早期 Minecraft 铁器探索"),
        now=BASE_TS - 10 * DAY,
    )

    rep_ok = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep_ok)
    assert rep_ok["health_score"] == 100
    assert rep_ok["status"] == "healthy"
    bt_ok = next(c for c in rep_ok["checks"] if c["id"] == "bitemporal_hygiene")
    gh_ok = next(c for c in rep_ok["checks"] if c["id"] == "graph_hygiene")
    assert bt_ok["status"] == "ok"
    assert bt_ok["count"] == 0
    assert bt_ok["metrics"]["broken_superseded_refs"] == 0
    assert bt_ok["metrics"]["cross_zone_self_supersedes"] == 1
    assert gh_ok["status"] == "ok"
    assert gh_ok["count"] == 0
    assert gh_ok["metrics"]["inactive_fact_entities"] == 0
    assert gh_ok["metrics"]["historical_superseded_fact_entities"] == 2

    # Backwards-compatible direct calls omitting self_fact_ids (default None)
    conn = svc.owner._connect(readonly=True)
    try:
        pre_ev = svc.owner._preload_fact_evidence(conn)
        raw_rows = [
            (
                *svc.owner._decode_fact_row(conn, r, ts=BASE_TS, preloaded_evidence=pre_ev),
                str(r["topic_digest"]),
            )
            for r in conn.execute("SELECT * FROM semantic_facts").fetchall()
        ]
        by_id = {f["id"]: f for f, _, _ in raw_rows}
        direct_bt = diag._check_bitemporal_hygiene(raw_rows, by_id)
        direct_gh = diag._check_graph_hygiene(conn, by_id)
        assert direct_bt["status"] == "ok"
        assert direct_bt["metrics"]["cross_zone_self_supersedes"] == 1
        assert direct_gh["status"] == "ok"
        assert direct_gh["metrics"]["historical_superseded_fact_entities"] == 2
    finally:
        conn.close()

    # Negative regression: dangling `self:sf_nonexistent` MUST still be flagged in BOTH checks!
    svc.owner.record_fact(
        fact_id="om_dangling_self_ref",
        source="minecraft",
        topic="断链跨区取代",
        text="指向不存在 Zone Self 事实的损坏跨区取代记录。",
        category="event",
        entities=("GhostSelfEntity",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 8 * DAY,
        valid_until=BASE_TS - DAY,
        superseded_by_override="self:sf_nonexistent_ghost",
        embedding=emb.embed_sync("断链跨区取代"),
        now=BASE_TS - 8 * DAY,
    )

    rep_bad = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep_bad)
    bt_bad = next(c for c in rep_bad["checks"] if c["id"] == "bitemporal_hygiene")
    gh_bad = next(c for c in rep_bad["checks"] if c["id"] == "graph_hygiene")
    assert bt_bad["status"] == "warn"
    assert bt_bad["metrics"]["broken_superseded_refs"] == 1
    assert bt_bad["metrics"]["cross_zone_self_supersedes"] == 1
    assert any(
        it["kind"] == "broken_superseded_ref" and it["fact_id"] == "om_dangling_self_ref"
        for it in bt_bad["items"]
    )
    assert gh_bad["status"] == "warn"
    assert gh_bad["metrics"]["inactive_fact_entities"] == 1
    assert gh_bad["metrics"]["historical_superseded_fact_entities"] == 2
    assert any(
        it["kind"] == "inactive_fact_entity" and it["fact_id"] == "om_dangling_self_ref"
        for it in gh_bad["items"]
    )


# ---------------------------------------------------------------------------
# 8. Voice Companion Recap Exemption in orphan_evidence (Positive + Negative)
# ---------------------------------------------------------------------------


def test_orphan_evidence_exempts_voice_companion_recaps_but_catches_real_orphans(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    # Voice call recaps naturally have no text cold-slice evidence_event_ids
    svc.owner.record_fact(
        fact_id="om_voice_qq_recap",
        source="qq_private",
        topic="语音伴随:Minecraft:2026-11-21",
        text="与 BOISER 实时语音联机 Minecraft 一起挖矿与建造营地。",
        category="event",
        evidence_event_ids=(),
        embedding=emb.embed_sync("语音伴随 Minecraft 联机"),
        now=BASE_TS - 5 * DAY,
    )
    svc.owner.record_fact(
        fact_id="om_voice_src_recap",
        source="voice_companion",
        topic="深夜实时通话回顾",
        text="与 BOISER 进行实时语音伴随聊天，分享日常与游戏趣事。",
        category="event",
        evidence_event_ids=(),
        embedding=emb.embed_sync("深夜实时语音聊天"),
        now=BASE_TS - 3 * DAY,
    )

    diag = MemoryDiagnostics(svc)
    rep = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep)
    oe = next(c for c in rep["checks"] if c["id"] == "orphan_evidence")
    assert oe["status"] == "ok"
    assert oe["count"] == 0
    assert oe["score_penalty"] == 0
    assert oe["metrics"]["active_facts_without_evidence"] == 0
    assert oe["metrics"]["exempt_log_recap_facts_without_evidence"] == 2

    # Negative 1: regular qq_private distilled fact without evidence MUST still be caught
    svc.owner.record_fact(
        fact_id="om_qq_real_orphan",
        source="qq_private",
        topic="约定一起玩MC",
        text="BOISER 约好周末有空时一起联机玩 Minecraft。",
        category="event",
        evidence_event_ids=(),
        embedding=emb.embed_sync("约定周末玩MC"),
        now=BASE_TS - 2 * DAY,
    )
    # Negative 2: voice_companion recap with a broken evidence ref MUST still be caught
    svc.owner.record_fact(
        fact_id="om_voice_broken_ref",
        source="voice_companion",
        topic="语音伴随:断链测试",
        text="用于校验带断链证据引用的语音伴随记录仍会被严格捕获。",
        category="event",
        evidence_event_ids=("ev_missing_voice_999",),
        embedding=emb.embed_sync("语音伴随断链测试"),
        now=BASE_TS - DAY,
    )

    rep2 = diag.run_checkup(now=BASE_TS)
    oe2 = next(c for c in rep2["checks"] if c["id"] == "orphan_evidence")
    assert oe2["status"] == "warn"
    assert oe2["metrics"]["active_facts_without_evidence"] == 1
    assert oe2["metrics"]["missing_fact_evidence_refs"] == 1
    assert oe2["metrics"]["exempt_log_recap_facts_without_evidence"] == 2
    assert {it["kind"] for it in oe2["items"]} == {"fact_empty_evidence", "missing_event_ref_fact"}


# ---------------------------------------------------------------------------
# 9. Dated Milestone, Release Tag & Sibling Facet Disambiguation in Duplicates
# ---------------------------------------------------------------------------


def test_distinct_facet_conflict_release_tags_dates_and_sibling_topics(
    tmp_path: Path, vault_key: str
) -> None:
    import numpy as np

    from hakimi_memory.vault import pack_semantic_vector

    # Helper check for date expansion and year-less compatibility
    assert _extract_explicit_dates("2026年12月17–18日完成升级") == {
        (2026, 12, 17),
        (2026, 12, 18),
    }
    assert _extract_explicit_dates("2026-12-19 上线验证") == {(2026, 12, 19)}
    assert _extract_explicit_dates("12月18日 复盘记录") == {(None, 12, 18)}
    assert _extract_explicit_dates("v2026.1.2 驱动") == set()

    # (a) Mutually exclusive release/image tags -> True for sim < 0.95, False for same tag / >= 0.96
    f_tag_a = {
        "topic": "Goal V22 镜像上线",
        "text": "部署镜像 hakimi-memory:goal-v22-20261218 至 DX4600。",
        "category": "milestone",
        "source": "antigravity_mac",
    }
    f_tag_b = {
        "topic": "Zone K 观测台镜像上线",
        "text": "部署镜像 hakimi-memory:zonek-observatory-20261219 至 DX4600。",
        "category": "milestone",
        "source": "antigravity_mac",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_tag_a, f_tag_b, 0.92) is True
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_tag_a, f_tag_b, 0.96) is False
    f_tag_same = {
        "topic": "Goal V22 镜像部署记录",
        "text": "已部署镜像 hakimi-memory:goal-v22-20261218 并确认健康检查通过。",
        "category": "milestone",
        "source": "antigravity_mac",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_tag_a, f_tag_same, 0.92) is False
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {
                "topic": "Surf rev A",
                "text": "上线 hakimi-surf:rev-a1b2c3d9",
                "category": "milestone",
            },
            {
                "topic": "Surf rev B",
                "text": "上线 hakimi-surf:rev-998877aa",
                "category": "milestone",
            },
            0.91,
        )
        is True
    )

    # (b) Mutually exclusive explicit calendar dates (exempting open_question & preference)
    f_date_1 = {
        "topic": "星图前端阶段一优化",
        "text": "2026年12月17–18日完成记忆星图核心节点布局调优。",
        "category": "milestone",
    }
    f_date_2 = {
        "topic": "星图观测台二期联调",
        "text": "2026-12-19 完成星图观测台二期接口联调验收。",
        "category": "milestone",
    }
    f_date_overlap = {
        "topic": "星图布局压测验收",
        "text": "12月18日完成记忆星图核心节点布局压测验收。",
        "category": "milestone",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_date_1, f_date_2, 0.92) is True
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_date_1, f_date_overlap, 0.92) is False

    # Same-topic facts MUST still return False even with disjoint dates/tags
    f_same_topic_a = {
        "topic": "DX4600 镜像发布",
        "text": "2026-12-18 上线 hakimi-memory:goal-v22-20261218。",
        "category": "milestone",
    }
    f_same_topic_b = {
        "topic": "DX4600 镜像发布",
        "text": "2026-12-19 上线 hakimi-memory:zonek-observatory-20261219。",
        "category": "milestone",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_same_topic_a, f_same_topic_b, 0.91) is (
        False
    )

    # open_question -> event and preference pairs MUST NEVER be suppressed by date/sibling rules
    f_oq = {
        "topic": "学唱枝垂樱",
        "text": "2026-11-20 BOISER 提议哈基米有空可以学唱枝垂樱。",
        "category": "open_question",
    }
    f_ev = {
        "topic": "枝垂樱练唱完成",
        "text": "2026-12-15 哈基米学会了枝垂樱副歌并唱给 BOISER 听。",
        "category": "event",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_oq, f_ev, 0.89) is False

    f_pref_1 = {
        "topic": "字体审美习惯",
        "text": "2026-11-01 偏好使用 JetBrains Mono 等宽字体。",
        "category": "preference",
    }
    f_pref_2 = {
        "topic": "终端显示设置",
        "text": "2026-12-10 终端统一使用 JetBrains Mono 等宽字体。",
        "category": "preference",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_pref_1, f_pref_2, 0.89) is False

    # (c) Distinct sibling topics in moderate similarity band (< 0.905) vs genuine shared-token dups
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {
                "topic": "hakimi-memory 索引特性",
                "text": "启用 FTS5 CJK 双字分词检索。",
                "category": "infra",
            },
            {
                "topic": "hakimi-memory 归档特性",
                "text": "启用冷热分层归档批处理。",
                "category": "infra",
            },
            0.89,
        )
        is True
    )
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {
                "topic": "B站小号巡逻风控待修复",
                "text": "B站小号巡逻遇到风控验证，暂时暂停等待修复。",
                "category": "event",
            },
            {
                "topic": "B站小号巡逻风控暂停待处理",
                "text": "B站小号巡逻因风控触发暂停，留待后续处理。",
                "category": "event",
            },
            0.89,
        )
        is False
    )
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {
                "topic": "约定一起玩MC",
                "text": "BOISER 约好忙完后一起玩 Minecraft。",
                "category": "event",
            },
            {
                "topic": "等忙完一起玩MC约定",
                "text": "等这段时间忙完后和 BOISER 一起联机玩 Minecraft。",
                "category": "event",
            },
            0.89,
        )
        is False
    )

    # End-to-end checkup under gemini-embedding-2 (dup_any_topic_cos = 0.87)
    s_emb2 = Settings(
        memory_data_dir=tmp_path / "data_emb2",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        embedding_model="gemini-embedding-2-exp-03-07",
        local_export_dir=tmp_path / "exports_emb2",
        local_backup_dir=tmp_path / "backups_emb2",
    )
    router_emb2 = LLMRouter(
        s_emb2,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s_emb2, embedder=FakeEmbedder(), llm_router=router_emb2)
    svc.initialize()
    ev = svc.owner.ingest_event(
        event_id="ev_facet_e2e",
        dedupe_key="facet-e2e",
        user_text="核查发布里程碑、兄弟特性与真实重复事实。",
        assistant_text="收到。",
        timestamp_utc=BASE_TS - DAY,
    )

    def _near_blob(angle_deg: float, axis: int) -> bytes:
        rad = np.deg2rad(angle_deg)
        v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        v[axis] = float(np.cos(rad))
        v[axis + 1] = float(np.sin(rad))
        return pack_semantic_vector(v.tolist())

    # 1) Distinct dated release-tag milestones at cos(23 deg) ~= 0.9205 -> NOT duplicate
    svc.owner.record_fact(
        fact_id="ms_goal_v22",
        source="antigravity_mac",
        topic="Goal V22 发布上线",
        text="2026-12-18 在 DX4600 上线镜像 hakimi-memory:goal-v22-20261218。",
        category="milestone",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(0.0, axis=0),
        valid_from=BASE_TS - 2 * DAY,
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="ms_zonek_obs",
        source="antigravity_mac",
        topic="Zone K 观测台上线",
        text="2026-12-19 在 DX4600 上线镜像 hakimi-memory:zonek-observatory-20261219。",
        category="milestone",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(23.0, axis=0),
        valid_from=BASE_TS - DAY,
        now=BASE_TS - DAY,
    )

    # 2) Distinct sibling topics in Emb2 band cos(27 deg) ~= 0.8910 (< 0.905) -> NOT duplicate
    svc.owner.record_fact(
        fact_id="sib_index_feat",
        source="antigravity_mac",
        topic="hakimi-memory 索引特性",
        text="启用 FTS5 CJK 双字分词检索以提升长文本召回。",
        category="infra",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(0.0, axis=20),
        valid_from=BASE_TS - 2 * DAY,
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="sib_archive_feat",
        source="antigravity_mac",
        topic="hakimi-memory 归档特性",
        text="启用冷热分层归档批处理以维持索引轻量。",
        category="infra",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(27.0, axis=20),
        valid_from=BASE_TS - DAY,
        now=BASE_TS - DAY,
    )

    # 3) Genuine open_question -> event pair at cos(27 deg) ~= 0.8910 -> MUST be caught!
    svc.owner.record_fact(
        fact_id="oq_shidare",
        source="antigravity_mac",
        topic="学唱枝垂樱",
        text="2026-11-20 BOISER 问哈基米要不要学唱枝垂樱。",
        category="open_question",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(0.0, axis=10),
        valid_from=BASE_TS - 25 * DAY,
        now=BASE_TS - 25 * DAY,
    )
    svc.owner.record_fact(
        fact_id="ev_shidare",
        source="antigravity_mac",
        topic="枝垂樱学唱进展",
        text="2026-12-15 哈基米已学会唱枝垂樱并完成验收。",
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(27.0, axis=10),
        valid_from=BASE_TS - DAY,
        now=BASE_TS - DAY,
    )

    # 4) Genuine shared-token duplicate pair at cos(27 deg) ~= 0.8910 -> MUST be caught!
    svc.owner.record_fact(
        fact_id="bili_risk_old",
        source="antigravity_mac",
        topic="B站小号巡逻风控待修复",
        text="B站小号巡逻遇到风控验证，暂时暂停等待修复。",
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(0.0, axis=30),
        valid_from=BASE_TS - 3 * DAY,
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="bili_risk_new",
        source="antigravity_mac",
        topic="B站小号巡逻风控暂停待处理",
        text="B站小号巡逻因风控触发暂停，留待后续处理。",
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(27.0, axis=30),
        valid_from=BASE_TS - DAY,
        now=BASE_TS - DAY,
    )

    diag = MemoryDiagnostics(svc)
    rep = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep)
    dup = next(c for c in rep["checks"] if c["id"] == "duplicate_facts")
    assert dup["count"] == 2
    pairs = {(it["duplicate_fact_id"], it["canonical_fact_id"]) for it in dup["items"]}
    assert pairs == {("oq_shidare", "ev_shidare"), ("bili_risk_old", "bili_risk_new")}


def test_standing_rule_vs_episodic_event_facet_disambiguation(
    tmp_path: Path, vault_key: str
) -> None:
    import numpy as np

    from hakimi_memory.vault import pack_semantic_vector

    f_rule = {
        "topic": "MC开启死亡不掉落",
        "text": "用户在MC中告知助手已开启死亡不掉落,鼓励其大胆和僵尸对轰。",
        "category": "consensus",
    }
    f_story = {
        "topic": "MC死亡不掉落乌龙事件",
        "text": (
            "助手在MC中被蜘蛛和僵尸围殴阵亡后委屈哭诉两手空空,"
            "用户提醒已开启死亡不掉落,助手才反应过来剑还在背包里。"
        ),
        "category": "event",
    }

    # Positive: standing rule (`consensus`/`rule`/`constraint`) vs episodic `event` at sim < 0.90
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_rule, f_story, 0.8766) is True
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_story, f_rule, 0.88) is True
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {**f_rule, "category": "rule"}, f_story, 0.88
        )
        is True
    )
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {**f_rule, "category": "constraint"}, f_story, 0.88
        )
        is True
    )

    # Negative guard (a): substring topic MUST still return False (caught as duplicate)
    f_sub = {
        "topic": "MC开启死亡不掉落规则",
        "text": "用户在MC服务器确认开启了死亡不掉落规则。",
        "category": "event",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_rule, f_sub, 0.88) is False

    # Negative guard (b): high-sim (>= 0.90) consensus vs event MUST still return False
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_rule, f_story, 0.92) is False

    # Negative guard (c): open_question vs event MUST still return False
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {
                "topic": "约定学唱枝垂樱",
                "text": "BOISER 与哈基米约定找时间学唱枝垂樱。",
                "category": "open_question",
            },
            {
                "topic": "学唱枝垂樱",
                "text": "哈基米已经学会唱枝垂樱并完成验收。",
                "category": "event",
            },
            0.88,
        )
        is False
    )

    # End-to-end checkup under gemini-embedding-2 (dup_any_topic_cos = 0.87):
    # cos(28 deg) ~= 0.8829 -> standing consensus + later event both stay active with 0 duplicates
    s_emb2 = Settings(
        memory_data_dir=tmp_path / "data_rule_event",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        embedding_model="gemini-embedding-2-exp-03-07",
        local_export_dir=tmp_path / "exports_rule_event",
        local_backup_dir=tmp_path / "backups_rule_event",
    )
    router_emb2 = LLMRouter(
        s_emb2,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s_emb2, embedder=FakeEmbedder(), llm_router=router_emb2)
    svc.initialize()

    def _near_blob(angle_deg: float, axis: int = 0) -> bytes:
        rad = np.deg2rad(angle_deg)
        v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        v[axis] = float(np.cos(rad))
        v[axis + 1] = float(np.sin(rad))
        return pack_semantic_vector(v.tolist())

    ev = svc.owner.ingest_event(
        event_id="ev_mc_keepinv",
        dedupe_key="mc-keepinv",
        user_text="确认 MC 死亡不掉落规则与后续乌龙趣事。",
        assistant_text="记好啦。",
        timestamp_utc=BASE_TS - 5 * DAY,
        embedding=_near_blob(0.0, axis=10),
    )

    svc.owner.record_fact(
        fact_id="om_mc_rule",
        source="qq_private",
        topic=f_rule["topic"],
        text=f_rule["text"],
        category="consensus",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(0.0, axis=0),
        valid_from=BASE_TS - 6 * DAY,
        now=BASE_TS - 6 * DAY,
    )
    svc.owner.record_fact(
        fact_id="om_mc_story",
        source="qq_private",
        topic=f_story["topic"],
        text=f_story["text"],
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(28.0, axis=0),  # cos(28 deg) ~= 0.8829
        valid_from=BASE_TS - DAY,
        now=BASE_TS - DAY,
    )

    diag = MemoryDiagnostics(svc)
    rep = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep)
    dup_chk = next(c for c in rep["checks"] if c["id"] == "duplicate_facts")
    assert dup_chk["count"] == 0
    assert dup_chk["status"] == "ok"
    assert rep["health_score"] == 100
    assert rep["status"] == "healthy"


# ---------------------------------------------------------------------------
# 10. Disjoint owner/repo Slug Guard in Duplicate Facet Disambiguation
# ---------------------------------------------------------------------------


def test_extract_repo_slugs_and_disjoint_owner_repo_facet_guard(
    tmp_path: Path, vault_key: str
) -> None:
    import numpy as np

    from hakimi_memory.vault import pack_semantic_vector

    # Real example: FireOpalus/TRPG-editor vs FireOpalus/lore-chronicle with origin/main & HTTP 404
    text_trpg = "仓库 FireOpalus/TRPG-editor 同步到 origin/main 时解决冲突并推送成功。"
    text_lore = "仓库 FireOpalus/lore-chronicle 推送到 origin/main 报错 HTTP 404，需核对权限。"
    assert _extract_repo_slugs(text_trpg) == {"fireopalus/trpg-editor"}
    assert _extract_repo_slugs(text_lore) == {"fireopalus/lore-chronicle"}

    # CJK adjacency, trailing period, backticks, and .git suffix normalization
    assert _extract_repo_slugs("更新仓库FireOpalus/TRPG-editor.git。") == {"fireopalus/trpg-editor"}
    assert _extract_repo_slugs("Synced `FireOpalus/lore-chronicle`.") == {
        "fireopalus/lore-chronicle"
    }
    # URL followed immediately by CJK punctuation/ideographs must not swallow subsequent repo slug
    assert _extract_repo_slugs(
        "参考https://github.com/FireOpalus/TRPG-editor（见仓库FireOpalus/lore-chronicle）"
    ) == {"fireopalus/lore-chronicle"}
    assert _extract_repo_slugs("参考https://example.com/foo/bar、FireOpalus/TRPG-editor：说明") == {
        "fireopalus/trpg-editor"
    }

    # Strict false-positive exclusions: URLs, paths, dates, MIME, git refs, generic dirs & files
    noise_samples = (
        "https://github.com/FireOpalus/TRPG-editor http://example.com/foo/bar",
        "访问https://api.example.io/org/proj 查看详情",
        "/Users/boiser/Projects/hakimi-memory ./foo/bar ../baz/qux ~/Projects/demo",
        "git@github.com:FireOpalus/TRPG-editor tag:foo/bar",
        "2026/12 100/100 2026/v1 abc/123 a/bc ab/c",
        "text/plain image/png audio/mpeg video/mp4 application/json",
        "origin/main upstream/master remotes/origin refs/heads heads/main tags/v1",
        "src/main tests/unit docs/guide app/server api/health v1/recall v2/sync "
        "run/docker var/log etc/nginx usr/local tmp/cache opt/app bin/bash lib/python "
        "dev/null home/boiser users/boiser volume1/docker volume2/data scripts/deploy "
        "clients/mac data/owner config/default dist/out build/release static/css node_modules/pkg",
        "hakimi_memory/inspector_ui/app.js myorg/myrepo/subdir",
        "hakimi_memory/diagnostics.py inspector_ui/app.js",
        "GET/POST HTTP/HTTPS read/write yes/no true/false owner/admin CI/CD",
    )
    for sample in noise_samples:
        assert _extract_repo_slugs(sample) == set(), f"False positive on: {sample!r}"

    # Direct _has_distinct_facet_conflict checks
    f_trpg = {
        "topic": "TRPG-editor 远端推送",
        "text": text_trpg,
        "category": "event",
    }
    f_lore = {
        "topic": "lore-chronicle 远端推送异常",
        "text": text_lore,
        "category": "event",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_trpg, f_lore, 0.92) is True
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_trpg, f_lore, 0.96) is False

    # Same repo (case-insensitive) -> MUST return False (not disjoint)
    f_trpg_same = {
        "topic": "TRPG-editor 推送确认",
        "text": "已确认 fireopalus/trpg-editor 的 origin/main 推送正常。",
        "category": "event",
    }
    assert MemoryDiagnostics._has_distinct_facet_conflict(f_trpg, f_trpg_same, 0.92) is False

    # Same topic -> MUST return False
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            {**f_trpg, "topic": "Git 推送排障"},
            {**f_lore, "topic": "Git 推送排障"},
            0.92,
        )
        is False
    )

    # Only one side mentions a repo -> MUST return False
    assert (
        MemoryDiagnostics._has_distinct_facet_conflict(
            f_trpg,
            {
                "topic": "Git 推送排障记录",
                "text": "推送到 origin/main 时遇到冲突并修复。",
                "category": "event",
            },
            0.92,
        )
        is False
    )

    # End-to-end checkup under gemini-embedding-2 (dup_any_topic_cos = 0.87)
    s_emb2 = Settings(
        memory_data_dir=tmp_path / "data_repo_guard",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        embedding_model="gemini-embedding-2-exp-03-07",
        local_export_dir=tmp_path / "exports_repo_guard",
        local_backup_dir=tmp_path / "backups_repo_guard",
    )
    router_emb2 = LLMRouter(
        s_emb2,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s_emb2, embedder=FakeEmbedder(), llm_router=router_emb2)
    svc.initialize()

    def _near_blob(angle_deg: float, axis: int = 0) -> bytes:
        rad = np.deg2rad(angle_deg)
        v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        v[axis] = float(np.cos(rad))
        v[axis + 1] = float(np.sin(rad))
        return pack_semantic_vector(v.tolist())

    ev = svc.owner.ingest_event(
        event_id="ev_repo_guard",
        dedupe_key="repo-guard",
        user_text="核查不同 GitHub 仓库的推送记录。",
        assistant_text="已记录。",
        timestamp_utc=BASE_TS - 2 * DAY,
        embedding=_near_blob(0.0, axis=40),
    )

    # Disjoint repos at cos(20 deg) ~= 0.9397 -> NOT duplicate
    svc.owner.record_fact(
        fact_id="om_repo_trpg",
        source="antigravity_mac",
        topic="TRPG-editor 远端推送",
        text=text_trpg,
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(0.0, axis=0),
        valid_from=BASE_TS - 2 * DAY,
        now=BASE_TS - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id="om_repo_lore",
        source="antigravity_mac",
        topic="lore-chronicle 远端推送异常",
        text=text_lore,
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(20.0, axis=0),
        valid_from=BASE_TS - DAY,
        now=BASE_TS - DAY,
    )

    diag = MemoryDiagnostics(svc)
    rep = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep)
    dup_chk = next(c for c in rep["checks"] if c["id"] == "duplicate_facts")
    assert dup_chk["count"] == 0
    assert dup_chk["status"] == "ok"
    assert rep["health_score"] == 100

    # Same repo genuine duplicate at cos(-20 deg) ~= 0.9397 (40 deg from lore) -> STILL caught!
    svc.owner.record_fact(
        fact_id="om_repo_trpg_dup",
        source="antigravity_mac",
        topic="TRPG-editor 推送状态确认",
        text="已核实 fireopalus/trpg-editor 同步到 origin/main 并推送成功。",
        category="event",
        evidence_event_ids=(ev["id"],),
        embedding=_near_blob(-20.0, axis=0),
        valid_from=BASE_TS - 12 * 3600,
        now=BASE_TS - 12 * 3600,
    )
    rep2 = diag.run_checkup(now=BASE_TS)
    dup_chk2 = next(c for c in rep2["checks"] if c["id"] == "duplicate_facts")
    assert dup_chk2["count"] == 1
    assert {
        dup_chk2["items"][0]["duplicate_fact_id"],
        dup_chk2["items"][0]["canonical_fact_id"],
    } == {"om_repo_trpg", "om_repo_trpg_dup"}


# ---------------------------------------------------------------------------
# 14. Explicit Experience Empty-Evidence Exemption in orphan_evidence
# ---------------------------------------------------------------------------


def test_orphan_evidence_exempts_explicit_experience_empty_but_catches_broken_and_distilled(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    # Positive: explicit cross-client experience (via memory_record_experience) without evidence
    svc.owner.record_fact(
        fact_id="om_exp_explicit_empty",
        source="antigravity",
        topic="hakimi-finance 财务系统上线",
        text="在 DX4600 上完成个人财务知识库独立隔离部署并接入只读 MCP。",
        category="experience",
        evidence_event_ids=(),
        embedding=emb.embed_sync("DX4600 财务系统 上线"),
        now=BASE_TS - 2 * DAY,
    )

    diag = MemoryDiagnostics(svc)
    rep = diag.run_checkup(now=BASE_TS)
    _assert_ui_schema_contract(rep)
    oe = next(c for c in rep["checks"] if c["id"] == "orphan_evidence")
    assert oe["status"] == "ok"
    assert oe["count"] == 0
    assert oe["score_penalty"] == 0
    assert oe["metrics"]["active_facts_without_evidence"] == 0
    assert oe["metrics"]["exempt_log_recap_facts_without_evidence"] == 0
    assert oe["metrics"]["exempt_experience_facts_without_evidence"] == 1
    assert "1 条主动写入经验记录" in oe["summary"]

    # Negative 1: explicit experience with a BROKEN evidence ref MUST still be caught strictly
    svc.owner.record_fact(
        fact_id="om_exp_broken_ref",
        source="hermes",
        topic="DX4600 巡检断链测试",
        text="用于验证主动写入的经验若携带不存在的 Layer 0 事件引用仍会被严格捕获。",
        category="experience",
        evidence_event_ids=("ev_missing_exp_404",),
        embedding=emb.embed_sync("巡检 断链 测试"),
        now=BASE_TS - DAY,
    )
    # Negative 2: distilled fact from Layer 0 (events:/episode:) with empty evidence MUST be caught
    svc.owner.record_fact(
        fact_id="om_exp_distilled_empty",
        source="events:raw_batch_01",
        topic="提炼阶段空证据体验记录",
        text="来自 Layer 0 提炼批次的空证据事实即使标记为 experience 也不可豁免。",
        category="experience",
        evidence_event_ids=(),
        embedding=emb.embed_sync("提炼 批次 空证据"),
        now=BASE_TS - DAY,
    )

    rep2 = diag.run_checkup(now=BASE_TS)
    oe2 = next(c for c in rep2["checks"] if c["id"] == "orphan_evidence")
    assert oe2["status"] == "warn"
    assert oe2["score_penalty"] == 5  # 1 * 4 (broken ref) + 1 (empty distilled fact)
    assert oe2["metrics"]["missing_fact_evidence_refs"] == 1
    assert oe2["metrics"]["active_facts_without_evidence"] == 1
    assert oe2["metrics"]["exempt_experience_facts_without_evidence"] == 1
    assert {it["kind"] for it in oe2["items"]} == {"missing_event_ref_fact", "fact_empty_evidence"}

    # Non-regression: explicit experience facts still participate in duplicate detection
    svc.owner.record_fact(
        fact_id="om_exp_explicit_dup",
        source="hermes",
        topic="hakimi-finance 财务系统上线",
        text="在 DX4600 上完成个人财务知识库独立隔离部署并接入只读 MCP。",
        category="experience",
        evidence_event_ids=(),
        embedding=emb.embed_sync("DX4600 财务系统 上线"),
        now=BASE_TS - 12 * 3600,
    )
    rep3 = diag.run_checkup(now=BASE_TS)
    dup_chk = next(c for c in rep3["checks"] if c["id"] == "duplicate_facts")
    assert any(
        {it["duplicate_fact_id"], it["canonical_fact_id"]}
        == {"om_exp_explicit_empty", "om_exp_explicit_dup"}
        for it in dup_chk["items"]
    )
