"""Tests for bi-temporal semantic_facts Markdown export in MemoryExporter."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from hakimi_memory.config import LEGACY_FROZEN_DRIVE_FOLDER_ID, Settings
from hakimi_memory.exporter import MemoryExporter
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.storage.world_store import WorldStore
from hakimi_memory.vault import Vault


def _utc_epoch(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()


def _make_exporter(
    settings: Settings,
    *,
    clock_now: float | None = None,
) -> tuple[MemoryExporter, OwnerStore, WorldStore, Vault]:
    vault = Vault(settings.effective_encryption_key)
    clock = (lambda: clock_now) if clock_now is not None else None
    owner = OwnerStore(settings, vault, clock=clock) if clock else OwnerStore(settings, vault)
    world = WorldStore(settings, vault)
    owner.initialize()
    world.initialize()
    return MemoryExporter(settings, vault, owner, world), owner, world, vault


def test_exporter_empty_facts_preserves_baseline_tree(settings: Settings) -> None:
    assert settings.conversation_summary_turns == 0
    assert settings.episodes_enabled is False
    exporter, owner, _, _ = _make_exporter(settings)
    owner.add_notebook_entry(section="pinned_contract", title="契约", content="保持只读红线")
    owner.upsert_note_doc(slug="arch_note", content="# 架构笔记\nOK")

    files = exporter.render_export_files()
    assert set(files.keys()) == {"notebook.md", "notes/arch_note.md"}
    assert not any(k.startswith("facts/") for k in files)
    assert not any(k.startswith("long_term/") for k in files)


@pytest.mark.asyncio
async def test_exporter_renders_active_and_monthly_facts_when_episodes_disabled(
    settings: Settings, tmp_path: Path
) -> None:
    # Default production config: conversation_summary_turns == 0 -> episodes_enabled is False
    assert settings.conversation_summary_turns == 0
    assert settings.episodes_enabled is False
    assert settings.memory_timezone == "Asia/Shanghai"

    fixed_now = _utc_epoch(2026, 12, 20, 12, 0)
    exporter, owner, _, _ = _make_exporter(settings, clock_now=fixed_now)

    owner.add_notebook_entry(section="pinned_contract", title="红线", content="绝不触碰旧目录")
    owner.upsert_note_doc(slug="dev_memo", content="# 开发备忘\n保留 notes 导出")

    # Seed a legacy episode row to confirm long_term/* stays omitted while episodes_enabled=False
    owner.save_episode(
        episode_id="ep_legacy_1",
        batch_id="batch_legacy_1",
        period="2026-10-01",
        month="2026-10",
        start_ts=_utc_epoch(2026, 10, 1, 2, 0),
        end_ts=_utc_epoch(2026, 10, 1, 3, 0),
        overview="旧版摘要不应在 episodes_enabled=False 时导出",
        bullets=["旧版条目"],
        tags=["legacy"],
        mark_events_archived=False,
    )

    # 1. October fact that gets superseded in December
    ts_oct_old = _utc_epoch(2026, 10, 10, 2, 0)  # 2026-10-10 10:00:00 Asia/Shanghai
    old_pref = owner.record_fact(
        source="antigravity_mac",
        topic="primary_model",
        text="主力推理模型使用 gemini-3-pro",
        category="preference",
        tags=["llm", "model"],
        entities=["gemini-3-pro", "Vertex"],
        evidence_event_ids=["ev_oct_01"],
        valid_from=ts_oct_old,
        now=ts_oct_old,
    )

    # 2. UTC-to-Asia/Shanghai month boundary timestamp:
    # 2026-11-30 20:30 UTC == 2026-12-01 04:30 Asia/Shanghai -> MUST bucket into facts/2026-12.md!
    ts_dec_boundary = _utc_epoch(2026, 11, 30, 20, 30)
    new_pref = owner.record_fact(
        source="antigravity_mac",
        topic="primary_model",
        text="主力推理模型升级为 gemini-4-neon",
        category="preference",
        tags=["llm", "neon"],
        entities=["gemini-4-neon", "Hermes"],
        evidence_event_ids=["ev_dec_01", "ev_dec_02"],
        valid_from=ts_dec_boundary,
        supersedes_topic="primary_model",
        heat_override=5,
        now=ts_dec_boundary,
    )
    assert new_pref["superseded_ids"] == [old_pref["id"]]

    # 3. Populate remaining canonical categories + custom category + expired valid_until fact
    ts_dec_02 = _utc_epoch(2026, 12, 2, 6, 0)  # 2026-12-02 14:00:00 CST
    owner.record_fact(
        source="antigravity_mac",
        topic="zone1_isolation",
        text="Zone 1 群聊压缩严禁调用 Owner Hermes",
        category="decision",
        tags=["security", "zone1"],
        entities=["Zone 1", "Hermes"],
        evidence_event_ids=["ev_dec_03"],
        valid_from=ts_dec_02,
        heat_override=4,
        now=ts_dec_02,
    )
    ts_dec_05 = _utc_epoch(2026, 12, 5, 1, 15)
    owner.record_fact(
        source="antigravity_mac",
        topic="workspace_v2_ship",
        text="DX4600 完成话题星图与工作区 V2 上线",
        category="milestone",
        tags=["release"],
        entities=["DX4600"],
        evidence_event_ids=["ev_dec_04"],
        valid_from=ts_dec_05,
        heat_override=3,
        now=ts_dec_05,
    )
    ts_dec_08 = _utc_epoch(2026, 12, 8, 4, 0)
    owner.record_fact(
        source="antigravity_mac",
        topic="macbook_air_fanless",
        text="本地开发机为无风扇 MacBook Air，测试保持低并发",
        category="fact",
        tags=["hardware"],
        entities=["MacBook Air"],
        evidence_event_ids=["ev_dec_05"],
        valid_from=ts_dec_08,
        heat_override=2,
        now=ts_dec_08,
    )
    ts_dec_10 = _utc_epoch(2026, 12, 10, 9, 0)
    owner.record_fact(
        source="antigravity_mac",
        topic="backup_drill",
        text="完成 SQLite VACUUM INTO 冷备恢复演练",
        category="event",
        tags=["backup"],
        entities=["SQLite"],
        evidence_event_ids=["ev_dec_06"],
        valid_from=ts_dec_10,
        now=ts_dec_10,
    )
    ts_dec_12 = _utc_epoch(2026, 12, 12, 10, 0)
    owner.record_fact(
        source="antigravity_mac",
        topic="workspace_bus_lease",
        text="跨 harness 协作先跑 temp-workspace brief 检查路径租约",
        category="workflow_rule",
        tags=["swarm", "codex"],
        entities=["temp-workspace"],
        evidence_event_ids=["ev_dec_07"],
        valid_from=ts_dec_12,
        now=ts_dec_12,
    )
    # Expired by valid_until (without superseded_by) earlier in December
    ts_dec_03 = _utc_epoch(2026, 12, 3, 0, 0)
    ts_dec_04 = _utc_epoch(2026, 12, 4, 0, 0)
    expired_fact = owner.record_fact(
        source="antigravity_mac",
        topic="temp_freeze_window",
        text="临时维护窗口冻结发布 24 小时",
        category="event",
        tags=["ops"],
        entities=["DX4600"],
        evidence_event_ids=["ev_dec_expired"],
        valid_from=ts_dec_03,
        valid_until=ts_dec_04,
        now=ts_dec_03,
    )

    rendered = exporter.render_export_files()
    assert "notebook.md" in rendered
    assert "notes/dev_memo.md" in rendered
    assert not any(k.startswith("long_term/") for k in rendered)
    assert "facts/active_facts.md" in rendered
    assert "facts/2026-10.md" in rendered
    assert "facts/2026-12.md" in rendered
    # Must NOT spill into 2026-11 because 2026-11-30 20:30 UTC is 2026-12-01 04:30 in Asia/Shanghai
    assert "facts/2026-11.md" not in rendered

    active_md = rendered["facts/active_facts.md"]
    # Verify canonical category ordering followed by custom category
    cat_positions = [
        active_md.index("(preference)"),
        active_md.index("(decision)"),
        active_md.index("(milestone)"),
        active_md.index("(fact)"),
        active_md.index("(event)"),
        active_md.index("(workflow_rule)"),
    ]
    assert cat_positions == sorted(cat_positions)

    # Active facts include all required metadata and exclude superseded/expired facts
    assert "primary_model" in active_md
    assert "主力推理模型升级为 gemini-4-neon" in active_md
    assert "2026-12-01 04:30:00" in active_md
    assert "gemini-4-neon, Hermes" in active_md
    assert "#llm #neon" in active_md
    assert "热度 (heat): 5" in active_md
    assert "`ev_dec_01`, `ev_dec_02`" in active_md
    assert "主力推理模型使用 gemini-3-pro" not in active_md
    assert "临时维护窗口冻结发布 24 小时" not in active_md

    # Verify October monthly file marks superseded entry, valid_until, superseded_by & evidence
    oct_md = rendered["facts/2026-10.md"]
    assert "## [SUPERSEDED] primary_model" in oct_md
    assert old_pref["id"] in oct_md
    assert f"`{new_pref['id']}`" in oct_md
    assert "2026-10-10 10:00:00" in oct_md
    assert "失效时间 (valid_until): 2026-12-01 04:30:00" in oct_md
    assert "`ev_oct_01`" in oct_md

    # Verify December monthly file chronological order & active vs expired markers
    dec_md = rendered["facts/2026-12.md"]
    assert "## [ACTIVE] primary_model" in dec_md
    assert "## [SUPERSEDED] temp_freeze_window" in dec_md
    assert expired_fact["id"] in dec_md
    assert "`ev_dec_expired`" in dec_md
    p_dec_01 = dec_md.index("## [ACTIVE] primary_model")
    p_dec_02 = dec_md.index("## [ACTIVE] zone1_isolation")
    p_dec_03 = dec_md.index("## [SUPERSEDED] temp_freeze_window")
    p_dec_05 = dec_md.index("## [ACTIVE] workspace_v2_ship")
    p_dec_12 = dec_md.index("## [ACTIVE] workspace_bus_lease")
    assert p_dec_01 < p_dec_02 < p_dec_03 < p_dec_05 < p_dec_12

    # Verify run_markdown_export() local rendering writes all files cleanly
    out_dir = tmp_path / "Antigravity_Memory_Export"
    res = await exporter.run_markdown_export(local_dir=out_dir)
    assert res["files_rendered"] == len(rendered)
    assert Path(res["local_dir"]) == out_dir
    assert (out_dir / "notebook.md").is_file()
    assert (out_dir / "notes" / "dev_memo.md").is_file()
    assert (out_dir / "facts" / "active_facts.md").read_text(encoding="utf-8") == active_md
    assert (out_dir / "facts" / "2026-10.md").read_text(encoding="utf-8") == oct_md
    assert (out_dir / "facts" / "2026-12.md").read_text(encoding="utf-8") == dec_md

    # When episodes_enabled is True, long_term/YYYY-MM.md is ALSO preserved alongside facts/*.md
    settings_with_ep = settings.model_copy(update={"conversation_summary_turns": 20})
    assert settings_with_ep.episodes_enabled is True
    exporter_ep = MemoryExporter(settings_with_ep, exporter.vault, owner, exporter.world)
    files_with_ep = exporter_ep.render_export_files()
    assert "long_term/2026-10.md" in files_with_ep
    assert "facts/active_facts.md" in files_with_ep
    assert "facts/2026-12.md" in files_with_ep


def test_exporter_paginates_over_200_facts_cleanly(settings: Settings) -> None:
    fixed_now = _utc_epoch(2026, 12, 20, 12, 0)
    exporter, owner, _, _ = _make_exporter(settings, clock_now=fixed_now)

    total_facts = 215
    base_ts = _utc_epoch(2026, 12, 1, 0, 0)
    for i in range(total_facts):
        ts = base_ts + i * 60.0
        owner.record_fact(
            source="antigravity_mac",
            topic=f"bulk_topic_{i:03d}",
            text=f"批量语义事实内容第 {i:03d} 条",
            category="fact" if i % 2 == 0 else "decision",
            tags=[f"batch{i % 5}"],
            entities=[f"Entity_{i % 7}"],
            evidence_event_ids=[f"ev_bulk_{i:03d}"],
            valid_from=ts,
            fact_id=f"om_bulk_{i:03d}",
            now=ts,
        )
    # Supersede one early fact so pagination covers both active and superseded records
    sup_ts = base_ts + total_facts * 60.0
    owner.record_fact(
        source="antigravity_mac",
        topic="bulk_topic_000",
        text="批量语义事实内容第 000 条（已更新）",
        category="fact",
        evidence_event_ids=["ev_bulk_000_v2"],
        valid_from=sup_ts,
        supersedes_topic="bulk_topic_000",
        fact_id="om_bulk_000_v2",
        now=sup_ts,
    )

    calls: list[tuple[bool, int, int]] = []
    orig_list_facts = owner.list_facts

    def spy_list_facts(
        *,
        include_superseded: bool = False,
        category: str | None = None,
        entity: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        calls.append((include_superseded, limit, offset))
        return orig_list_facts(
            include_superseded=include_superseded,
            category=category,
            entity=entity,
            limit=limit,
            offset=offset,
        )

    owner.list_facts = spy_list_facts  # type: ignore[method-assign]
    rendered = exporter.render_export_files()

    # 216 total facts -> two pages of limit=200 (offset=0 and offset=200)
    assert calls == [(True, 200, 0), (True, 200, 200)]

    active_md = rendered["facts/active_facts.md"]
    dec_md = rendered["facts/2026-12.md"]
    assert "当前生效：215 条（历史总计：216 条）" in active_md
    assert "om_bulk_000_v2" in active_md
    assert "`om_bulk_000`" not in active_md
    for i in range(1, total_facts):
        assert f"om_bulk_{i:03d}" in active_md
        assert f"om_bulk_{i:03d}" in dec_md
    assert "## [SUPERSEDED] bulk_topic_000" in dec_md
    assert "## [ACTIVE] bulk_topic_000" in dec_md


@pytest.mark.asyncio
async def test_exporter_all_superseded_and_drive_sub_cache_and_safety_guards(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed_now = _utc_epoch(2026, 12, 20, 12, 0)
    oauth_file = tmp_path / "drive_oauth.json"
    oauth_file.write_text(
        '{"client_id":"cid","client_secret":"csec","refresh_token":"rtok"}',
        encoding="utf-8",
    )
    drive_settings = settings.model_copy(
        update={
            "gdrive_export_enabled": True,
            "gdrive_oauth_file": str(oauth_file),
            "gdrive_export_folder_name": "Antigravity_Memory_Export",
        }
    )
    exporter, owner, _, _ = _make_exporter(drive_settings, clock_now=fixed_now)

    # Only an expired fact -> 0 active facts, 1 historical fact
    t1 = _utc_epoch(2026, 12, 1, 0, 0)
    t2 = _utc_epoch(2026, 12, 2, 0, 0)
    owner.record_fact(
        source="antigravity_mac",
        topic="ephemeral_notice",
        text="已过期的阶段性事实",
        category="event",
        evidence_event_ids=["ev_exp_1"],
        valid_from=t1,
        valid_until=t2,
        now=t1,
    )

    folder_creations: list[tuple[str, list[str] | None]] = []
    uploaded_files: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.method == "POST" and "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "tok_test"})
        if req.method == "GET" and "drive/v3/files" in url:
            return httpx.Response(200, json={"files": []})
        if req.method == "POST" and url.startswith("https://www.googleapis.com/drive/v3/files"):
            import json as _json

            meta = _json.loads(req.content.decode("utf-8"))
            name = meta["name"]
            parents = meta.get("parents")
            folder_creations.append((name, parents))
            return httpx.Response(200, json={"id": f"fld_{name}"})
        if req.method == "POST" and "upload/drive/v3/files" in url:
            raw = req.content.decode("utf-8", errors="replace")
            import re as _re

            m_name = _re.search(r'"name":\s*"([^"]+)"', raw)
            m_parent = _re.search(r'"parents":\s*\["([^"]+)"\]', raw)
            assert m_name and m_parent
            uploaded_files.append((m_parent.group(1), m_name.group(1)))
            return httpx.Response(200, json={"id": f"file_{m_name.group(1)}"})
        raise AssertionError(f"unexpected Drive HTTP call: {req.method} {url}")

    real_async_client = httpx.AsyncClient

    def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched_client)

    out_dir = tmp_path / "export_drive_test"
    res = await exporter.run_markdown_export(local_dir=out_dir)
    assert res["files_rendered"] == 3  # notebook.md, facts/active_facts.md, facts/2026-12.md
    assert res["drive_uploaded"] == 3

    # Verify sub_cache created 'facts' folder once under root and uploaded both facts/*.md there
    assert folder_creations == [
        ("Antigravity_Memory_Export", None),
        ("facts", ["fld_Antigravity_Memory_Export"]),
    ]
    assert ("fld_Antigravity_Memory_Export", "notebook.md") in uploaded_files
    assert ("fld_facts", "active_facts.md") in uploaded_files
    assert ("fld_facts", "2026-12.md") in uploaded_files
    assert "当前生效：0 条（历史总计：1 条）" in (out_dir / "facts" / "active_facts.md").read_text(
        encoding="utf-8"
    )

    # Verify path-escape guard still blocks any malicious relative key
    monkeypatch.setattr(exporter, "render_export_files", lambda: {"facts/../../escape.md": "nope"})
    with pytest.raises(PermissionError, match="export_path_escape"):
        await exporter.run_markdown_export(local_dir=tmp_path / "escape_check")

    # Verify frozen legacy Drive folder ID guard remains active
    frozen_exporter = MemoryExporter(
        settings.model_copy(update={"gdrive_export_folder_id": LEGACY_FROZEN_DRIVE_FOLDER_ID}),
        exporter.vault,
        owner,
        exporter.world,
    )
    with pytest.raises(PermissionError, match="legacy_antigravity_memory_frozen"):
        await frozen_exporter.run_markdown_export(local_dir=tmp_path / "safe_out")


def test_exporter_redacts_secrets_in_fact_markdown(settings: Settings) -> None:
    exporter, _, _, _ = _make_exporter(settings)
    secret_tok = settings.token_admin.get_secret_value()
    assert len(secret_tok) >= 8
    raw_facts = [
        {
            "id": "om_sec_1",
            "category": "fact",
            "topic": f"admin_tok_{secret_tok}",
            "text": f"绝不泄露 {secret_tok} 或 sk-abcdefghijklmnopqrstuvwxyz1234",
            "tags": ["security"],
            "entities": ["Admin"],
            "heat": 1,
            "created_at": 1796000000.0,
            "updated_at": 1796000000.0,
            "valid_from": 1796000000.0,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": ["ev_sec_1"],
        }
    ]
    out = exporter._render_fact_files(raw_facts)
    for content in out.values():
        assert secret_tok not in content
        assert "sk-abcdefghijklmnopqrstuvwxyz1234" not in content
        assert "[凭证已隐去]" in content
