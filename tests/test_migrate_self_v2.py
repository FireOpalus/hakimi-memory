"""Tests for reversible P3 historical MC + Owner private Zone 1 migration (`migrate_self_v2`)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hakimi_memory.config import Settings
from hakimi_memory.main import main as cli_main
from hakimi_memory.migrate_self_v2 import (
    SelfV2Migrator,
    build_sanitized_mc_public_candidate,
    extract_mc_social_signals,
)
from hakimi_memory.storage.fact_index_core import scrub_public_projection
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.storage.self_store import SelfStore
from hakimi_memory.storage.session_store import SessionStoreManager
from hakimi_memory.storage.world_store import WorldStore
from hakimi_memory.vault import Vault

TG_OWNER_SCOPE = "home:telegram:bot_tg:private:7634350007"
QQ_OWNER_SCOPE = "home:onebot:10001:private:20000"
QQ_GROUP_SCOPE = "home:onebot:10001:group:879101013"
MC_DOMAIN = "minecraft:server:main"


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    """Return relative-path -> sha256 map for every file under `root`."""
    if not root.exists():
        return {}
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _build_dx4600_fixture(settings: Settings) -> dict[str, Any]:
    """Create a realistic DX4600-like multi-zone dataset.

    - TG Zone 1: 72 autonomous MC chronicles (15 highlights + 57 routine survival logs)
      + 1 Owner-private MC chat (`约定一起玩MC`, MUST stay in Zone 2!)
      + 9 pre-12-08 non-MC chronicles + 1 profile + cold slices
    - QQ Zone 1: 22 MC chronicles (overlapping subset of TG, -120s earlier created_at)
      + 34 pre-12-10 non-MC chronicles + 1 profile + cold slices
    - Zone 2 owner.sqlite3: 68 MC semantic_facts (overlapping subset) + 2 already-covered events
      + 1 pre-existing non-MC semantic_fact
      + 1 voice companion call (`语音伴随:Minecraft:2026-11-21`, MUST stay active in Zone 2!)
    - Zone 0 world.sqlite3: 2 autonomous world_events (`bilibili_surf`, `song_studio`) + 1 heartbeat
    - Unrelated QQ group Zone 1 DB (must stay untouched)
    """
    vault = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, vault)
    owner.initialize()
    world = WorldStore(settings, vault)
    world.initialize()
    sessions = SessionStoreManager(settings, vault)

    base_ts = time.time() - 80 * 86400.0

    # ---- 1. Seed TG Zone 1 (72 autonomous MC + 1 Owner MC chat + 9 non-MC + 1 profile) ----
    tg_mc_specs: list[dict[str, Any]] = []
    coop_indices = {3, 6, 9, 12}
    for i in range(1, 73):
        month = 10 if i <= 31 else (11 if i <= 61 else 12)
        day = i if i <= 31 else (i - 31 if i <= 61 else i - 61)
        year = 2026
        date_str = f"{year:04d}-{month:02d}-{day:02d}"
        ts_i = base_ts + i * 86400.0
        if i == 1:
            # Solo underwater diamond + Hakimi self-monologue (`我:`) -> self_personal + public!
            topic = f"MC游玩:{date_str}:17970001"
            text = (
                f"MC游玩小记({date_str},85分钟,铁器阶段):"
                "聊了「我:诶发现钻石矿了?」;"
                "见闻: 水下发现deepslate_diamond_ore、阶梯脱困重返地表"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 5:
            topic = "MC里程碑:铁器阶段"
            text = "在 MC 中初炼iron_ingot晋升铁器阶段"
            cat = "milestone"
            tags = ["minecraft", "MC里程碑"]
        elif i == 10:
            topic = "MC里程碑:下界要塞"
            text = "在Minecraft生存首次找到下界要塞并击败烈焰人(2026-11-24)"
            cat = "event"
            tags = ["minecraft", "MC里程碑"]
        elif i == 15:
            # Minor camp-prep highlight -> self_personal, NO Zone 0 public summary
            topic = f"MC游玩:{date_str}"
            text = (
                f"MC游玩小记({date_str},50分钟,铁器阶段):"
                "见闻: 耕作农田、整理营地箱子、合成brown_bed"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 20:
            # Coordinate-bearing MC note: MUST clamp to self_social & never project to Zone 0!
            topic = f"MC游玩:{date_str}"
            text = (
                f"MC游玩小记({date_str},75分钟,铁器阶段):见闻: 标记秘密基地坐标 x=120, y=64, z=-300"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 25:
            # Co-op note with player name in body -> self_social, NO Zone 0 public summary
            topic = f"MC游玩:{date_str}"
            text = (
                f"MC游玩小记({date_str},95分钟,钻石阶段,同服: M1haiier):"
                "聊了「M1haiier:来帮我建塔->好呀」;"
                "见闻: 帮M1haiier修了瞭望塔顶层"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩", "M1haiier"]
        elif i in coop_indices:
            # Co-op social MC sessions -> self_social, NO Zone 0 public summary
            topic = f"MC游玩:{date_str}"
            text = (
                f"MC游玩小记({date_str},110分钟,铁器阶段,同服: M1haiier, Alice):"
                f"聊了「M1haiier:一起下矿第{i}次->冲鸭」;"
                f"见闻: 挖矿iron_ore、探索峡谷编号{i:02d}"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩", "M1haiier", "Alice"]
        elif i == 18:
            topic = f"MC游玩:{date_str}"
            text = f"MC游玩小记({date_str},60分钟,铁器阶段):见闻: 发现emerald_ore"
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 22:
            topic = f"MC游玩:{date_str}"
            text = f"MC游玩小记({date_str},65分钟,铁器阶段):见闻: 矿洞发现gold_ore"
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 30:
            topic = f"MC游玩:{date_str}"
            text = f"MC游玩小记({date_str},70分钟,铁器阶段):见闻: 夜遇enderman与skeleton箭雨突围"
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 35:
            topic = f"MC游玩:{date_str}"
            text = f"MC游玩小记({date_str},55分钟,石器阶段):见闻: 盖小木屋时险遭zombie偷袭"
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i == 40:
            topic = f"MC游玩:{date_str}"
            text = f"MC游玩小记({date_str},80分钟,钻石阶段):见闻: 发现diamond_ore"
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        elif i <= 45:
            # Routine stone-age survival noise (consolidates into 1 skill lesson!)
            topic = f"MC游玩:{date_str}:{1797000 + i}"
            text = (
                f"MC游玩小记({date_str},40分钟,石器阶段):见闻: "
                "食物告急、血量告急、搭建避险掩体、离开掩体、遇到creeper预警、"
                "合成torch、获取stone_pickaxe、合成stick、收回工作站"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩"]
        else:
            # Routine iron-age survival noise (consolidates into 1 skill lesson!)
            topic = f"MC游玩:{date_str}:{1798000 + i}"
            text = (
                f"MC游玩小记({date_str},50分钟,铁器阶段):见闻: "
                "外出探索、长途赶路、残血后撤回血、意外阵亡、合成oak_planks"
            )
            cat = "event"
            tags = ["minecraft", "MC游玩"]

        tg_mc_specs.append(
            {
                "idx": i,
                "date": date_str,
                "topic": topic,
                "text": text,
                "category": cat,
                "tags": tags,
                "ts": ts_i,
            }
        )
        sessions.record_chronicle(
            TG_OWNER_SCOPE,
            topic=topic,
            text=text,
            category=cat,
            tags=tags,
            source_id=f"plugin:minecraft:mc-recap:{date_str}",
            created_at=ts_i,
        )

    # CRITICAL SAFETY FIXTURE: Human private conversation about MC in TG Zone 1!
    sessions.record_chronicle(
        TG_OWNER_SCOPE,
        topic="约定一起玩MC",
        text="2026-11-18 BOISER 在TG私聊约定周末一起玩MC建小木屋",
        category="event",
        tags=["minecraft", "约定"],
        evidence_seqs=[1, 2],
        source_id="sl_tg_1",
        created_at=base_ts + 12 * 86400.0 + 1800.0,
    )

    # TG cold slices: 9 pre-12-08 user+assistant turns + 1 post-12-08 already-covered turn
    tg_msgs: list[dict[str, Any]] = []
    for k in range(1, 10):
        u_seq = k * 2 - 1
        a_seq = k * 2
        turn_ts = base_ts + 12 * 86400.0 + k * 3600.0
        tg_msgs.append(
            {
                "seq": u_seq,
                "role": "user",
                "user_id": "7634350007",
                "speaker": "BOISER",
                "text": f"TG历史私聊第{k}件事：我想把论文实验编号TG{k:02d}的图表配色改清爽点",
                "created_at": turn_ts,
            }
        )
        tg_msgs.append(
            {
                "seq": a_seq,
                "role": "assistant",
                "text": f"好哒喵~已记下TG{k:02d}的配色调整方案！",
                "created_at": turn_ts + 15.0,
            }
        )
        sessions.record_chronicle(
            TG_OWNER_SCOPE,
            topic=f"TG历史配色讨论{k:02d}",
            text=f"2026-11-{10 + k:02d} BOISER在TG私聊提出把实验TG{k:02d}图表配色改清爽",
            category="event",
            tags=["论文", f"TG{k:02d}"],
            evidence_seqs=[u_seq, a_seq],
            source_id="sl_tg_1",
            created_at=turn_ts,
        )

    # 10th turn on TG is already present in owner.sqlite3 (must NOT be duplicated!)
    tg_covered_ts = base_ts + 25 * 86400.0
    tg_covered_u = "已经同步进Owner库的TG消息：今晚检查DX4600容器状态"
    tg_covered_a = "收到，这就检查DX4600容器状态。"
    tg_msgs.extend(
        [
            {
                "seq": 19,
                "role": "user",
                "user_id": "7634350007",
                "speaker": "BOISER",
                "text": tg_covered_u,
                "created_at": tg_covered_ts,
            },
            {
                "seq": 20,
                "role": "assistant",
                "text": tg_covered_a,
                "created_at": tg_covered_ts + 10.0,
            },
        ]
    )
    sessions.append_slice(
        TG_OWNER_SCOPE,
        epoch=0,
        first_seq=1,
        last_seq=20,
        kind="fold",
        messages=tg_msgs,
        created_at=base_ts + 25 * 86400.0,
    )
    # Seed 1 TG owner profile referencing seq=1
    opened_tg = sessions._open_or_init(TG_OWNER_SCOPE, create=False, readonly=False)
    assert opened_tg is not None
    conn_tg, _, shash_tg = opened_tg
    with closing(conn_tg):
        conn_tg.execute("BEGIN IMMEDIATE")
        conn_tg.execute(
            "INSERT INTO member_profiles("
            "member_id, slot, payload, expires, locked, deleted, updated, source_id, archived"
            ") VALUES (?,?,?,?,0,0,?,?,0)",
            (
                "7634350007",
                "preferences",
                vault.seal(
                    f"session:{shash_tg}:p:7634350007:preferences",
                    {"text": "论文图表偏好低饱和清爽学术配色", "source_seq": 1},
                ),
                0.0,
                base_ts + 13 * 86400.0,
                "sl_tg_1",
            ),
        )
        conn_tg.execute("COMMIT")

    # ---- 2. Seed QQ Zone 1 (22 MC overlapping TG + 34 pre-12-10 non-MC + 1 profile + slices) ----
    # Make QQ copies for i=1..22 have EARLIER created_at (-120s) to verify earliest-ts preservation!
    for spec in tg_mc_specs[:22]:
        sessions.record_chronicle(
            QQ_OWNER_SCOPE,
            topic=spec["topic"],
            text=spec["text"],
            category=spec["category"],
            tags=spec["tags"],
            source_id=f"hub:minecraft:mc-recap:{spec['date']}",
            created_at=spec["ts"] - 120.0,
        )

    qq_msgs: list[dict[str, Any]] = []
    for k in range(1, 35):
        u_seq = k * 2 - 1
        a_seq = k * 2
        turn_ts = base_ts + 2 * 86400.0 + k * 3600.0
        qq_msgs.append(
            {
                "seq": u_seq,
                "role": "user",
                "user_id": "20000",
                "speaker": "BOISER",
                "text": f"QQ历史私聊记录编号QQ{k:02d}：今天去买了手冲咖啡豆",
                "created_at": turn_ts,
            }
        )
        qq_msgs.append(
            {
                "seq": a_seq,
                "role": "assistant",
                "text": f"好香呀喵~记下QQ{k:02d}的手冲咖啡豆打卡！",
                "created_at": turn_ts + 12.0,
            }
        )
        q_month = 11 if k <= 16 else 12
        q_day = 14 + k if k <= 16 else k - 16
        sessions.record_chronicle(
            QQ_OWNER_SCOPE,
            topic=f"QQ日常咖啡打卡{k:02d}",
            text=(f"2026-{q_month:02d}-{q_day:02d} BOISER在QQ私聊分享第QQ{k:02d}次手冲咖啡豆体验"),
            category="event",
            tags=["咖啡", f"QQ{k:02d}"],
            evidence_seqs=[u_seq, a_seq],
            source_id="sl_qq_1",
            created_at=turn_ts,
        )

    qq_covered_ts = base_ts + 26 * 86400.0
    qq_covered_u = "已经同步进Owner库的QQ消息：明天下午三点开组会"
    qq_covered_a = "明白啦，明午三点组会我记着呢。"
    qq_msgs.extend(
        [
            {
                "seq": 69,
                "role": "user",
                "user_id": "20000",
                "speaker": "BOISER",
                "text": qq_covered_u,
                "created_at": qq_covered_ts,
            },
            {
                "seq": 70,
                "role": "assistant",
                "text": qq_covered_a,
                "created_at": qq_covered_ts + 8.0,
            },
        ]
    )
    sessions.append_slice(
        QQ_OWNER_SCOPE,
        epoch=0,
        first_seq=1,
        last_seq=70,
        kind="fold",
        messages=qq_msgs,
        created_at=base_ts + 26 * 86400.0,
    )
    opened_qq = sessions._open_or_init(QQ_OWNER_SCOPE, create=False, readonly=False)
    assert opened_qq is not None
    conn_qq, _, shash_qq = opened_qq
    with closing(conn_qq):
        conn_qq.execute("BEGIN IMMEDIATE")
        conn_qq.execute(
            "INSERT INTO member_profiles("
            "member_id, slot, payload, expires, locked, deleted, updated, source_id, archived"
            ") VALUES (?,?,?,?,0,0,?,?,0)",
            (
                "20000",
                "boundaries",
                vault.seal(
                    f"session:{shash_qq}:p:20000:boundaries",
                    {"text": "晚上十一点后不要推送非紧急提醒", "source_seq": 1},
                ),
                0.0,
                base_ts + 4 * 86400.0,
                "sl_qq_1",
            ),
        )
        conn_qq.execute("COMMIT")

    # ---- 3. Seed Zone 2 owner.sqlite3 (68 MC facts + 2 covered events + 1 non-MC fact) ----
    owner.ingest_event(
        user_text=tg_covered_u,
        assistant_text=tg_covered_a,
        source_client="tg_private",
        dedupe_key="live-tg-covered-1",
        timestamp_utc=tg_covered_ts,
    )
    owner.ingest_event(
        user_text=qq_covered_u,
        assistant_text=qq_covered_a,
        source_client="qq_private",
        dedupe_key="live-qq-covered-1",
        timestamp_utc=qq_covered_ts,
    )
    owner.record_fact(
        source="antigravity_mac",
        topic="现有主人非MC事实",
        text="DX4600 运行 hakimi-memory 端口 12150",
        category="fact",
        tags=["infra"],
        now=base_ts + 20 * 86400.0,
    )
    # CRITICAL SAFETY FIXTURE: Voice companion call mentioning Minecraft MUST stay in Zone 2!
    owner.record_fact(
        source="voice",
        topic="语音伴随:Minecraft:2026-11-21",
        text="和 BOISER 语音连麦一起玩 Minecraft 聊了两个小时",
        category="event",
        tags=["minecraft", "voice"],
        now=base_ts + 21 * 86400.0,
        created_at_override=base_ts + 21 * 86400.0,
    )
    for spec in tg_mc_specs[:68]:
        owner.record_fact(
            source="minecraft",
            topic=spec["topic"],
            text=spec["text"],
            category=spec["category"],
            tags=spec["tags"],
            dedupe_key=(
                "minecraft:mc-stage:nether"
                if spec["idx"] == 10
                else (
                    "minecraft:mc-stage:iron"
                    if spec["idx"] == 5
                    else f"minecraft:mc-recap:{spec['date']}"
                )
            ),
            now=spec["ts"] + 60.0,
            created_at_override=spec["ts"] + 60.0,
        )

    # ---- 3b. Seed Zone 0 world.sqlite3 world_events (Bilibili + Song Studio + heartbeat) ----
    bili_ts = base_ts + 15 * 86400.0
    song_ts = base_ts + 18 * 86400.0
    world.record_world_event(
        source="bilibili_surf",
        event_type="video_watched",
        topic="[B站冲浪] 量子计算可视化科普",
        summary=(
            "在B站刷到一个超清晰的量子比特可视化视频 "
            "https://www.bilibili.com/video/BV1test12345 ，把布洛赫球讲透了！"
        ),
        tags=["B站", "科普"],
        entities=["量子计算"],
        dedupe_key="bili:BV1test12345",
        ttl_seconds=3600.0,  # Already expired relative to now, yet MUST still be discovered!
        now=bili_ts,
    )
    world.record_world_event(
        source="song_studio",
        event_type="cover_completed",
        topic="打上花火",
        summary="在唱见工坊完成《打上花火》翻唱试听并选定了最清澈的版本。",
        tags=["翻唱", "RVC"],
        dedupe_key="song:fireworks",
        now=song_ts,
    )
    world.record_world_event(
        source="bilibili_surf",
        event_type="heartbeat",
        topic="ping",
        summary="crawler ok",
        dedupe_key="bili:hb",
        now=base_ts + 19 * 86400.0,
    )

    # ---- 4. Seed unrelated Group Zone 1 DB (MUST NOT be touched!) ----
    sessions.record_chronicle(
        QQ_GROUP_SCOPE,
        topic="群友日常黑话",
        text="群里大家天天说稳如老狗",
        category="slang",
        tags=["黑话"],
        created_at=base_ts + 10 * 86400.0,
    )

    return {
        "base_ts": base_ts,
        "tg_mc_specs": tg_mc_specs,
        "bili_ts": bili_ts,
        "song_ts": song_ts,
    }


def test_mc_social_extraction_and_fail_closed_scrub() -> None:
    """Verify deterministic social marker extraction & fail-closed public sanitization."""
    raw = (
        "MC游玩小记（2026-12-13，2次共149分钟，铁器阶段，同服: M1haiier, Alice）："
        "聊了「M1haiier:一起下矿->好哒」；见闻: 挖矿iron_ore、发现diamond_ore"
    )
    parts, chats = extract_mc_social_signals(raw)
    assert parts == ["M1haiier", "Alice"]
    assert chats == ["M1haiier:一起下矿->好哒"]

    cand = build_sanitized_mc_public_candidate(raw)
    assert "同服:" not in cand
    assert "聊了「" not in cand
    assert "M1haiier" not in cand
    assert "Alice" not in cand
    clean, rej = scrub_public_projection(cand, forbidden_names=parts)
    assert rej is None and clean is not None
    assert "发现diamond_ore" in clean

    # Player name leaking in body fails closed!
    leaked = build_sanitized_mc_public_candidate(
        "MC游玩小记(2026-12-13,60分钟,同服: M1haiier):见闻: 帮M1haiier盖房子"
    )
    clean_bad, rej_bad = scrub_public_projection(leaked, forbidden_names=["M1haiier"])
    assert clean_bad is None and rej_bad == "forbidden_name_detected"

    # Self-monologue `我:` MUST NOT pollute external participants or peer chats!
    solo_mono = (
        "MC游玩小记(2026-12-18,60分钟,铁器阶段):"
        "聊了「我:诶发现钻石矿了?」;见闻: 水下发现deepslate_diamond_ore"
    )
    mono_parts, mono_chats = extract_mc_social_signals(solo_mono)
    assert mono_parts == []
    assert mono_chats == []

    # Coordinates fail closed!
    coord_clean, coord_rej = scrub_public_projection(
        "MC游玩小记(2026-12-13):见闻: 秘密基地 x=120, y=64, z=-300"
    )
    assert coord_clean is None and coord_rej == "coordinate_detected"


def test_migrate_self_v2_dx4600_fixture_dry_run_apply_verify_rollback(
    settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full E2E: dry-run (0 bytes mutated) -> apply + recall gate + archive -> exact rollback."""
    fx = _build_dx4600_fixture(settings)
    data_dir = settings.memory_data_dir
    key = settings.effective_encryption_key
    manifest_path = tmp_path / "manifests" / "self_v2_manifest.json"

    # Capture exact pre-migration byte hashes of every file in data_dir.
    hashes_before = _snapshot_tree_hashes(data_dir)
    assert not settings.self_db_path.exists()
    assert settings.world_db_path.exists()

    # ---- 1. Default mode is --dry-run via main.py CLI (`migrate-self-v2`) -> 0 bytes mutated ----
    with pytest.raises(SystemExit) as exc_dry:
        cli_main(
            [
                "migrate-self-v2",
                "--data-dir",
                str(data_dir),
                "--encryption-key",
                key,
                "--owner-scope",
                TG_OWNER_SCOPE,
                "--owner-scope",
                QQ_OWNER_SCOPE,
                "--mc-domain-scope",
                MC_DOMAIN,
            ]
        )
    assert exc_dry.value.code == 0
    dry_report = json.loads(capsys.readouterr().out)
    assert dry_report["mode"] == "dry_run"
    assert dry_report["mutated"] is False
    # Autonomous MC ONLY: `约定一起玩MC` & `语音伴随:Minecraft:2026-11-21` are excluded!
    assert dry_report["step_a_mc"]["raw_mc_total"] == 72 + 22 + 68
    assert dry_report["step_a_mc"]["zone1_mc_records"] == 94
    assert dry_report["step_a_mc"]["zone2_mc_facts"] == 68
    # 14 high-signal highlights + 3 consolidated memories (2 survival + 1 camp lifestyle) = 17!
    assert dry_report["step_a_mc"]["highlight_entries"] == 14
    assert dry_report["step_a_mc"]["consolidated_lesson_entries"] == 3
    assert dry_report["step_a_mc"]["canonical_self_entries"] == 17
    assert dry_report["step_a_mc"]["self_social_entries"] == 6  # 4 coop + idx 20 coords + idx 25
    assert dry_report["step_a_mc"]["self_personal_entries"] == 11
    # Curated Zone 0 MC projections: 8 share-worthy solo highlights ONLY!
    assert dry_report["step_a_mc"]["public_projections_eligible"] == 8
    assert dry_report["step_a_mc"]["public_projections_rejected"] == 9

    # Autonomous world_events (bilibili_surf + song_studio; heartbeat ignored)
    assert dry_report["step_a_world_events"]["world_events_scanned"] == 3
    assert dry_report["step_a_world_events"]["promotable_self_entries"] == 2
    assert dry_report["step_a_world_events"]["public_projections_eligible"] == 2

    # Non-MC Owner facts include `约定一起玩MC` (+1 on top of 9 TG + 34 QQ = 44 chronicles)!
    assert dry_report["step_b_reconciliation"]["missing_turns_to_backfill"] == 9 + 34
    assert dry_report["step_b_reconciliation"]["already_covered_turns"] == 2
    assert dry_report["step_b_reconciliation"]["non_mc_chronicles_to_promote"] == 9 + 1 + 34
    assert dry_report["step_b_reconciliation"]["non_mc_profiles_to_promote"] == 2

    # STRICT 0-byte mutation check after --dry-run!
    assert _snapshot_tree_hashes(data_dir) == hashes_before
    assert not settings.self_db_path.exists()

    # ---- 2. --apply --manifest <path> via CLI ----
    with pytest.raises(SystemExit) as exc_apply:
        cli_main(
            [
                "migrate-self-v2",
                "--data-dir",
                str(data_dir),
                "--encryption-key",
                key,
                "--owner-scope",
                TG_OWNER_SCOPE,
                "--owner-scope",
                QQ_OWNER_SCOPE,
                "--mc-domain-scope",
                MC_DOMAIN,
                "--apply",
                "--manifest",
                str(manifest_path),
            ]
        )
    assert exc_apply.value.code == 0
    apply_report = json.loads(capsys.readouterr().out)
    assert apply_report["mode"] == "apply"
    assert apply_report["verified"] is True
    assert apply_report["mc_self_facts_written"] == 17
    assert apply_report["world_events_promoted"] == 2
    assert apply_report["self_facts_written"] == 19
    assert apply_report["public_experiences_written"] == 10  # 8 curated MC + 2 world_events
    assert apply_report["superseded_owner_mc_facts"] == 68
    assert apply_report["backfilled_events"] == 43
    assert (
        apply_report["promoted_owner_facts"] == 46
    )  # 44 chronicles (incl. 约定一起玩MC) + 2 profs
    assert set(apply_report["archived_scopes"]) == {TG_OWNER_SCOPE, QQ_OWNER_SCOPE}

    # Manifest saved with strict 0600 permissions
    assert manifest_path.is_file()
    assert stat.S_IMODE(os.stat(manifest_path).st_mode) == 0o600

    # Verify SelfStore: 17 distilled MC + 2 promoted world_events, ALL raw MC preserved in events!
    vault = Vault(key)
    self_store = SelfStore(settings, vault)
    s_stats = self_store.stats()
    assert s_stats["self_facts_count"] == 19
    assert s_stats["self_events_count"] >= 72 + 22 + 68 + 2
    assert s_stats["self_social_count"] == 6
    assert s_stats["self_personal_count"] == 13  # 11 MC personal + 2 world_events

    all_self_facts = self_store.list_facts(include_all_domains=True, limit=100)["items"]
    for sf in all_self_facts:
        assert not sf["topic"].startswith("MC游玩:")
        assert "约定一起玩MC" not in sf["topic"]
        assert "语音伴随:" not in sf["topic"]
        assert "deepslate_diamond_ore" not in sf["text"]
        assert "brown_bed" not in sf["text"]

    # Verify solo underwater diamond (`我:` monologue) stayed `self_personal` with earliest QQ ts!
    diamond_hits = self_store.recall(query="水下初遇钻石矿", include_all_domains=True, limit=5)
    assert diamond_hits
    assert diamond_hits[0]["visibility_tier"] == "self_personal"
    assert diamond_hits[0]["participants"] == []
    expected_earliest = fx["tg_mc_specs"][0]["ts"] - 120.0
    assert abs(diamond_hits[0]["created_at"] - expected_earliest) < 1e-3

    # Verify Bilibili & Song Studio world_events promoted with original created_at!
    bili_hits = self_store.recall(query="量子计算", include_all_domains=True, limit=5)
    assert bili_hits and bili_hits[0]["source"] == "bilibili_surf"
    assert abs(bili_hits[0]["created_at"] - fx["bili_ts"]) < 1e-3

    song_hits = self_store.recall(query="打上花火", include_all_domains=True, limit=5)
    assert song_hits and song_hits[0]["source"] == "song_studio"
    assert song_hits[0]["category"] == "creative"
    assert abs(song_hits[0]["created_at"] - fx["song_ts"]) < 1e-3

    # Verify self_social entry is visible in MC_DOMAIN but invisible to another domain!
    coop_fact = next(
        f for f in all_self_facts if f["visibility_tier"] == "self_social" and f["participants"]
    )
    soc_in = self_store.recall(
        query=coop_fact["topic"], caller_domain=MC_DOMAIN, include_all_domains=False, limit=5
    )
    assert any(h["id"] == coop_fact["id"] for h in soc_in)
    soc_out = self_store.recall(
        query=coop_fact["topic"], caller_domain="other:domain", include_all_domains=False, limit=5
    )
    assert not any(h["id"] == coop_fact["id"] for h in soc_out)

    # Verify Zone 0 public_experiences: 10 clean curated entries, ZERO leaks/URLs/robotic headers!
    world_store = WorldStore(settings, vault)
    pub_items = world_store.list_public_experiences(limit=200)
    assert len(pub_items) == 10
    for pub in pub_items:
        blob = f"{pub['topic']} {pub['summary']} {' '.join(pub['tags'])}"
        assert "M1haiier" not in blob
        assert "Alice" not in blob
        assert "同服:" not in blob
        assert "聊了「" not in blob
        assert "x=120" not in blob
        assert "MC游玩小记" not in blob
        assert "https://" not in blob
        assert "约定一起玩MC" not in blob
        assert "语音伴随:" not in blob
        assert pub["lineage_id"]

    # Verify OwnerStore: `约定一起玩MC` & `语音伴随:Minecraft:2026-11-21` stayed 100% in Zone 2!
    owner_store = OwnerStore(settings, vault)
    all_evs = owner_store.list_events(archive_state="all", limit=200)["items"]
    assert len(all_evs) == 45
    backfilled_evs = [e for e in all_evs if e["dedupe_key"].startswith("z1-backfill:")]
    assert len(backfilled_evs) == 43
    assert any(e["source_client"] == "tg_private" for e in backfilled_evs)
    assert any(e["source_client"] == "qq_private" for e in backfilled_evs)

    active_owner_facts = owner_store.list_facts(include_superseded=False, limit=200)["items"]
    # 1 pre-existing non-MC + 1 voice Minecraft + 44 chronicles (incl. 约定一起玩MC) + 2 profiles
    assert len(active_owner_facts) == 2 + 46
    assert not any(f["source"] == "minecraft" for f in active_owner_facts)
    assert any(f["topic"] == "约定一起玩MC" for f in active_owner_facts)
    assert any(f["topic"] == "语音伴随:Minecraft:2026-11-21" for f in active_owner_facts)
    promoted_tg = [f for f in active_owner_facts if f["topic"] == "TG历史配色讨论01"]
    assert len(promoted_tg) == 1 and len(promoted_tg[0]["evidence_event_ids"]) >= 1
    promoted_qq = [f for f in active_owner_facts if f["topic"] == "QQ日常咖啡打卡01"]
    assert len(promoted_qq) == 1 and len(promoted_qq[0]["evidence_event_ids"]) >= 1

    # Verify legacy Owner Zone 1 DBs archived (enabled=0, archived_owner_legacy=1) with 0 rows lost!
    sessions = SessionStoreManager(settings, vault)
    tg_st = sessions.stats(TG_OWNER_SCOPE)
    qq_st = sessions.stats(QQ_OWNER_SCOPE)
    grp_st = sessions.stats(QQ_GROUP_SCOPE)
    assert tg_st["enabled"] is False and tg_st["archived_owner_legacy"] is True
    assert tg_st["dual_entries_count"] == 72 + 1 + 9 + 1  # ALL original rows preserved intact!
    assert qq_st["enabled"] is False and qq_st["archived_owner_legacy"] is True
    assert qq_st["dual_entries_count"] == 22 + 34 + 1  # ALL original rows preserved intact!
    assert grp_st["enabled"] is True and grp_st["archived_owner_legacy"] is False

    # ---- 3. --rollback <manifest_path> restores exact pre-migration state ----
    with pytest.raises(SystemExit) as exc_rb:
        cli_main(
            [
                "migrate-self-v2",
                "--data-dir",
                str(data_dir),
                "--encryption-key",
                key,
                "--rollback",
                str(manifest_path),
            ]
        )
    assert exc_rb.value.code == 0
    rb_report = json.loads(capsys.readouterr().out)
    assert rb_report["mode"] == "rollback"
    assert set(rb_report["restored_scopes"]) == {TG_OWNER_SCOPE, QQ_OWNER_SCOPE}

    # Verify exact pre-migration state restored across ALL zones!
    assert not settings.self_db_path.exists()
    world_after_rb = WorldStore(settings, vault)
    assert world_after_rb.list_public_experiences(limit=200) == []

    owner_after_rb = OwnerStore(settings, vault)
    assert owner_after_rb.list_events(archive_state="all", limit=200)["total"] == 2
    active_after_rb = owner_after_rb.list_facts(include_superseded=False, limit=200)["items"]
    assert len(active_after_rb) == 68 + 2
    assert sum(1 for f in active_after_rb if f["source"] == "minecraft") == 68
    assert any(f["topic"] == "语音伴随:Minecraft:2026-11-21" for f in active_after_rb)

    tg_after_rb = sessions.stats(TG_OWNER_SCOPE)
    qq_after_rb = sessions.stats(QQ_OWNER_SCOPE)
    assert tg_after_rb["enabled"] is True and tg_after_rb["archived_owner_legacy"] is False
    assert tg_after_rb["dual_entries_count"] == 72 + 1 + 9 + 1
    assert qq_after_rb["enabled"] is True and qq_after_rb["archived_owner_legacy"] is False
    assert qq_after_rb["dual_entries_count"] == 22 + 34 + 1


def test_migrate_self_v2_recall_gate_failure_never_archives_zone1(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If recall verification gate fails, legacy Zone 1 DBs MUST remain enabled & unarchived."""
    vault = Vault(settings.effective_encryption_key)
    sessions = SessionStoreManager(settings, vault)
    sessions.record_chronicle(
        TG_OWNER_SCOPE,
        topic="MC游玩:2026-12-01",
        text="MC游玩小记(2026-12-01,60分钟,铁器阶段):见闻: 挖矿iron_ore",
        category="event",
        tags=["minecraft", "MC游玩"],
        source_id="plugin:minecraft:mc-recap:2026-12-01",
        created_at=1_796_000_000.0,
    )

    migrator = SelfV2Migrator(
        settings,
        owner_scopes=[TG_OWNER_SCOPE],
        mc_domain_scope=MC_DOMAIN,
        vault=vault,
    )

    async def _fail_gate(**kwargs: Any) -> dict[str, Any]:
        return {
            "passed": False,
            "missing_self_fact_ids": ["simulated_miss"],
        }

    monkeypatch.setattr(migrator, "_verify_recall_gate", _fail_gate)
    mpath = tmp_path / "failed_gate_manifest.json"
    res = migrator.apply(manifest_path=mpath)

    assert res["verified"] is False
    assert res["archived_scopes"] == []
    st = sessions.stats(TG_OWNER_SCOPE)
    assert st["enabled"] is True and st["archived_owner_legacy"] is False

    # Rollback still restores cleanly!
    rb = migrator.rollback(mpath)
    assert rb["mode"] == "rollback"
    assert not settings.self_db_path.exists()
