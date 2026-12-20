"""Unit and integration tests for `mc_distiller.py` and Single-Star Dual-Lens folding."""

from __future__ import annotations

from pathlib import Path

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.mc_distiller import (
    RawMCRecord,
    distill_mc_records,
    distill_world_event_to_self,
    extract_mc_actors_and_monologues,
    is_autonomous_mc_record,
    localize_mc_terms,
)

from .conftest import ADMIN_TOKEN, OWNER_TOKEN, FakeEmbedder, FakeLLMProvider

BASE_TS = 1_760_000_000.0


def _make_service(tmp_path: Path, vault_key: str) -> MemoryService:
    settings = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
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


def test_is_autonomous_mc_record_rejects_owner_private_and_voice() -> None:
    """CRITICAL SAFETY: Owner chats & voice calls mentioning MC MUST stay in Zone 2."""
    # Human private chat mentioning MC (even when tagged "minecraft"!)
    assert (
        is_autonomous_mc_record(
            source="tg_private",
            source_id="sl_tg_1",
            topic="约定一起玩MC",
            text="BOISER 约哈基米周末一起玩 Minecraft 建小木屋",
            tags=["minecraft", "约定"],
            evidence_seqs=[11, 12],
        )
        is False
    )
    assert (
        is_autonomous_mc_record(
            source="antigravity_mac",
            topic="约定一起玩MC",
            text="约定周末一起玩MC",
            tags=["minecraft"],
        )
        is False
    )

    # Voice companion call mentioning Minecraft MUST NEVER enter Self/Zone 0
    assert (
        is_autonomous_mc_record(
            source="voice",
            topic="语音伴随:Minecraft:2026-11-21",
            text="语音连麦陪 BOISER 玩 Minecraft 两小时",
            tags=["minecraft", "voice"],
        )
        is False
    )
    assert (
        is_autonomous_mc_record(
            source="minecraft",
            topic="语音伴随:Minecraft:2026-11-21",
            text="语音连麦记录",
            tags=["minecraft"],
        )
        is False
    )

    # Human chat chronicle with non-empty evidence_seqs & non-plugin source_id MUST be rejected
    assert (
        is_autonomous_mc_record(
            source="",
            source_id="sl_qq_9",
            topic="MC游玩:2026-12-01",
            text="聊了昨天玩MC的趣事",
            tags=["minecraft", "MC游玩"],
            evidence_seqs=[5, 6],
        )
        is False
    )

    # Genuine autonomous MC plugin records return True
    assert (
        is_autonomous_mc_record(
            source="minecraft",
            topic="MC游玩:2026-12-19:17971234",
            text="MC游玩小记(2026-12-19,45分钟,铁器阶段):见闻: 发现diamond_ore",
        )
        is True
    )
    assert (
        is_autonomous_mc_record(
            source="",
            source_id="plugin:minecraft:mc-recap:2026-12-19",
            topic="MC游玩:2026-12-19",
            text="MC游玩小记(2026-12-19,60分钟,石器阶段):见闻: 挖矿iron_ore",
        )
        is True
    )
    assert (
        is_autonomous_mc_record(
            source="",
            source_id="hub:minecraft:mc-stage:iron",
            topic="MC里程碑:晋升铁器阶段",
            text="在 MC 中初炼铁锭晋升铁器阶段",
        )
        is True
    )
    assert (
        is_autonomous_mc_record(
            source="",
            source_id="",
            topic="MC里程碑:下界要塞",
            text="在Minecraft生存首次找到下界要塞",
            evidence_seqs=[],
        )
        is True
    )


def test_self_monologue_stays_self_personal_not_self_social() -> None:
    """`我:` / `哈基米:` / `吉米奈:` monologues MUST NOT produce external participants."""
    raw = (
        "MC游玩小记(2026-12-18,80分钟,铁器阶段):"
        "聊了「我:诶发现钻石矿了?；哈基米:先插火把再挖；吉米奈:水下好亮呀」;"
        "见闻: 水下发现deepslate_diamond_ore、阶梯脱困重返地表"
    )
    sig = extract_mc_actors_and_monologues(raw)
    assert sig.participants == []
    assert sig.peer_chats == []
    assert sig.self_monologues == ["诶发现钻石矿了?", "先插火把再挖", "水下好亮呀"]

    props = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_scope="owner",
                origin_id="f_solo_diamond",
                topic="MC游玩:2026-12-18:17970001",
                text=raw,
                created_at=BASE_TS,
                updated_at=BASE_TS,
                valid_from=BASE_TS,
                source_id="minecraft",
            )
        ]
    )
    assert len(props) == 1
    p = props[0]
    assert p.visibility_tier == "self_personal"
    assert p.participants == []
    assert p.peer_chats == []
    assert p.self_monologues == ["诶发现钻石矿了?", "先插火把再挖", "水下好亮呀"]
    assert not p.topic.startswith("MC游玩:")
    assert "钻石" in p.topic and "脱困" in p.topic
    assert "deepslate_diamond_ore" not in p.text
    assert "深层钻石矿" in p.text
    assert "MC游玩小记" not in p.text
    assert "诶发现钻石矿了?" in p.text
    assert p.public_summary is not None
    assert "MC游玩小记" not in p.public_summary
    assert "deepslate_diamond_ore" not in p.public_summary
    assert "钻石" in p.public_summary

    # Mixed self monologue + real external player splits cleanly
    mixed = (
        "MC游玩小记(2026-12-19,60分钟,铁器阶段,同服: Alice, 哈基米):"
        "聊了「我:这边矿洞好深；Alice:一起下矿->好哒」;见闻: 挖矿iron_ore"
    )
    sig_m = extract_mc_actors_and_monologues(mixed)
    assert sig_m.participants == ["Alice"]
    assert sig_m.peer_chats == ["Alice:一起下矿->好哒"]
    assert sig_m.self_monologues == ["这边矿洞好深"]


def test_self_monologue_localizes_english_ids_and_avoids_duplicated_public_summary() -> None:
    """English MC IDs inside `我:` monologues localize before classification, topic & Zone 0."""
    # Case 1: English ore & mob IDs inside `我:` monologue with routine-only 见闻
    props = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_scope="owner",
                origin_id="f_mono_eng",
                topic="MC游玩:2026-12-19:17979901",
                text=(
                    "MC游玩小记（12分钟，铁器阶段）："
                    "聊了「我:诶前面看到diamond_ore和creeper了」；见闻: 外出探索"
                ),
                created_at=BASE_TS,
                updated_at=BASE_TS,
                valid_from=BASE_TS,
                source_id="minecraft",
            )
        ]
    )
    assert len(props) == 1
    p = props[0]
    assert p.visibility_tier == "self_personal"
    assert p.participants == []
    assert "diamond_ore" not in p.topic and "creeper" not in p.topic
    assert "钻石矿" in p.topic
    assert "diamond_ore" not in p.text and "creeper" not in p.text
    assert "钻石矿" in p.text and "苦力怕" in p.text
    assert p.self_monologues == ["诶前面看到钻石矿和苦力怕了"]
    assert p.public_summary is not None
    assert "diamond_ore" not in p.public_summary and "creeper" not in p.public_summary
    assert "钻石矿" in p.public_summary

    # Case 2: Non-ore vivid `我:` monologue with routine-only 见闻 -> clean non-duplicated Zone 0
    props2 = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_scope="owner",
                origin_id="f_mono_plain",
                topic="MC游玩:2026-12-19:17979902",
                text=(
                    "MC游玩小记（15分钟，铁器阶段）："
                    "聊了「我:前面有片开满向日葵的小山坡真好看」；见闻: 外出探索"
                ),
                created_at=BASE_TS + 10.0,
                updated_at=BASE_TS + 10.0,
                valid_from=BASE_TS + 10.0,
                source_id="minecraft",
            )
        ]
    )
    assert len(props2) == 1
    p2 = props2[0]
    assert p2.visibility_tier == "self_personal"
    assert p2.public_summary is not None
    assert "经历了MC探险随记" not in p2.public_summary
    assert p2.public_summary == "在 MC 探险时忍不住念叨「前面有片开满向日葵的小山坡真好看」~"


def test_zone2_legacy_dialogue_backed_mc_topic_stays_in_zone2(
    tmp_path: Path, vault_key: str
) -> None:
    """Zone 2 legacy `source='session'` fact backed by `fact_evidence` MUST NOT enter Self."""
    from hakimi_memory.migrate_self_v2 import SelfV2Migrator

    svc = _make_service(tmp_path, vault_key)
    ev = svc.owner.ingest_event(
        user_text="昨晚一起玩MC太开心啦",
        assistant_text="是呀喵~下次继续建小木屋！",
        source_client="tg_private",
        dedupe_key="ev-mc-chat-1",
        timestamp_utc=BASE_TS,
    )
    # Legacy session-sourced fact with MC游玩: topic backed by human dialogue evidence
    svc.owner.record_fact(
        source="session",
        topic="MC游玩:2026-12-01",
        text="BOISER 聊起昨晚一起玩MC建小木屋的私聊回忆",
        category="event",
        tags=["minecraft"],
        evidence_event_ids=[ev["id"]],
        now=BASE_TS + 10.0,
    )
    # Genuine explicit source="minecraft" fact MUST still be picked up
    svc.owner.record_fact(
        source="minecraft",
        topic="MC游玩:2026-12-02",
        text="MC游玩小记(2026-12-02,45分钟,铁器阶段):见闻: 发现diamond_ore",
        category="event",
        tags=["minecraft"],
        evidence_event_ids=[ev["id"]],
        now=BASE_TS + 20.0,
    )

    migrator = SelfV2Migrator(svc.s, vault=svc.vault)
    report = migrator.dry_run(now=BASE_TS + 100.0)
    assert report["step_a_mc"]["zone2_mc_facts"] == 1
    assert report["step_a_mc"]["canonical_self_entries"] == 1


def test_localize_mc_terms_translates_english_ids_safely() -> None:
    """Raw English MC item/ore/mob IDs localize cleanly without corrupting normal words."""
    raw = (
        "挖到deepslate_diamond_ore、diamond_ore、deepslate_emerald_ore、gold_ore、"
        "iron_ore与coal_ore，炼出iron_ingot合成iron_pickaxe、stone_pickaxe、"
        "stone_sword、stone_hoe、wooden_hoe、brown_bed、birch_log、oak_planks、"
        "stick、torch、bread、chest，吃了cooked_porkchop和cooked_beef，"
        "夜里遇到zombie、spider、creeper、skeleton和enderman，牧场养了sheep、cow和pig。"
    )
    zh = localize_mc_terms(raw)
    for expected in (
        "深层钻石矿",
        "钻石矿",
        "深层绿宝石矿",
        "金矿",
        "铁矿",
        "煤矿",
        "铁锭",
        "铁镐",
        "石镐",
        "石剑",
        "石锄",
        "木锄",
        "棕色小床",
        "白桦木",
        "橡木板",
        "木棍",
        "火把",
        "面包",
        "箱子",
        "熟猪排",
        "熟牛肉",
        "僵尸",
        "蜘蛛",
        "苦力怕",
        "骷髅",
        "末影人",
        "绵羊",
        "牛",
        "猪",
    ):
        assert expected in zh
    for raw_id in (
        "deepslate_diamond_ore",
        "diamond_ore",
        "iron_ingot",
        "cooked_porkchop",
        "brown_bed",
        "enderman",
        "skeleton",
    ):
        assert raw_id not in zh

    # Must not corrupt English words or player names containing substrings like "block" / "spider"
    assert localize_mc_terms("M1haiier played blockbuster with spiderman") == (
        "M1haiier played blockbuster with spiderman"
    )


def test_routine_survival_noise_consolidates_into_concise_lessons() -> None:
    """45 routine survival telemetry logs consolidate into <=3 skill lessons with no Zone 0 spam."""
    records: list[RawMCRecord] = []
    for i in range(1, 26):
        day = f"2026-11-{i:02d}"
        records.append(
            RawMCRecord(
                origin_kind="zone2",
                origin_scope="owner",
                origin_id=f"z2_stone_{i}",
                topic=f"MC游玩:{day}:{1797000 + i}",
                text=(
                    f"MC游玩小记({day},40分钟,石器阶段):见闻: "
                    "食物告急、血量告急、搭建避险掩体、离开掩体、遇到苦力怕预警、"
                    "合成torch、获取stone_pickaxe、合成stick、收回工作站"
                ),
                created_at=BASE_TS + i * 86400.0,
                updated_at=BASE_TS + i * 86400.0,
                valid_from=BASE_TS + i * 86400.0,
                source_id="minecraft",
            )
        )
    for j in range(1, 21):
        day = f"2026-12-{j:02d}"
        records.append(
            RawMCRecord(
                origin_kind="zone2",
                origin_scope="owner",
                origin_id=f"z2_iron_{j}",
                topic=f"MC游玩:{day}:{1798000 + j}",
                text=(
                    f"MC游玩小记({day},55分钟,铁器阶段):见闻: "
                    "外出探索、长途赶路、残血后撤回血、意外阵亡、合成oak_planks"
                ),
                created_at=BASE_TS + (30 + j) * 86400.0,
                updated_at=BASE_TS + (30 + j) * 86400.0,
                valid_from=BASE_TS + (30 + j) * 86400.0,
                source_id="minecraft",
            )
        )

    props = distill_mc_records(records)
    assert 1 <= len(props) <= 3
    assert len(props) == 2  # stone + iron buckets
    total_raw_preserved = sum(len(p.raw_records) for p in props)
    total_z2_preserved = sum(len(p.zone2_fact_ids) for p in props)
    assert total_raw_preserved == 45
    assert total_z2_preserved == 45

    for lesson in props:
        assert lesson.is_consolidated is True
        assert lesson.category == "skill"
        assert lesson.visibility_tier == "self_personal"
        assert lesson.public_summary is None
        assert not lesson.topic.startswith("MC游玩:")
        assert "MC游玩小记" not in lesson.text
        assert "stone_pickaxe" not in lesson.text
        assert "oak_planks" not in lesson.text


def test_selective_public_summary_for_coop_and_camp_prep() -> None:
    """Co-op `self_social` and minor camp-prep memories stay in Self (`public_summary=None`)."""
    records = [
        RawMCRecord(
            origin_kind="zone2",
            origin_id="f_coop",
            topic="MC游玩:2026-12-10",
            text=(
                "MC游玩小记(2026-12-10,90分钟,铁器阶段,同服: M1haiier):"
                "聊了「M1haiier:来帮我建塔->好呀」;见闻: 挖到diamond_ore"
            ),
            created_at=BASE_TS + 100.0,
            updated_at=BASE_TS + 100.0,
            valid_from=BASE_TS + 100.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="f_camp",
            topic="MC游玩:2026-12-11",
            text=(
                "MC游玩小记(2026-12-11,45分钟,铁器阶段):见闻: 耕作农田、整理营地箱子、合成brown_bed"
            ),
            created_at=BASE_TS + 200.0,
            updated_at=BASE_TS + 200.0,
            valid_from=BASE_TS + 200.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="f_promo",
            topic="MC里程碑:铁器阶段",
            text="在 MC 中初炼iron_ingot晋升铁器阶段",
            category="milestone",
            created_at=BASE_TS + 300.0,
            updated_at=BASE_TS + 300.0,
            valid_from=BASE_TS + 300.0,
            source_id="minecraft",
        ),
    ]
    props = distill_mc_records(records)
    assert len(props) == 3
    by_z2 = {p.zone2_fact_ids[0]: p for p in props}

    assert by_z2["f_coop"].visibility_tier == "self_social"
    assert by_z2["f_coop"].participants == ["M1haiier"]
    assert by_z2["f_coop"].public_summary is None

    assert by_z2["f_camp"].visibility_tier == "self_personal"
    assert "棕色小床" in by_z2["f_camp"].text
    assert by_z2["f_camp"].public_summary is None

    assert by_z2["f_promo"].visibility_tier == "self_personal"
    assert by_z2["f_promo"].category == "milestone"
    assert by_z2["f_promo"].public_summary is not None
    assert "铁器阶段" in by_z2["f_promo"].public_summary


def test_distill_world_event_to_self_bilibili_and_song_studio() -> None:
    """Autonomous Bilibili & song_studio world_events distill cleanly preserving created_at."""
    bili_ts = BASE_TS - 3600.0
    bili = distill_world_event_to_self(
        {
            "id": "we_bili_01",
            "source": "bilibili_surf",
            "event_type": "video_watched",
            "topic": "[B站冲浪] 硬核拆解GPU张量核心",
            "summary": (
                "刷到一个超赞的GPU架构视频 https://www.bilibili.com/video/BV1xx411c7mD ，"
                "把SM调度和Tensor Core讲得通俗易懂！"
            ),
            "tags": ["GPU", "科普"],
            "entities": ["Tensor Core"],
            "created_at": bili_ts,
        }
    )
    assert bili is not None
    assert bili.source == "bilibili_surf"
    assert bili.category == "experience"
    assert bili.visibility_tier == "self_personal"
    assert bili.created_at == bili_ts
    assert "https://" not in bili.text
    assert bili.public_summary is not None
    assert "https://" not in bili.public_summary

    song_ts = BASE_TS - 1800.0
    song = distill_world_event_to_self(
        {
            "id": "we_song_01",
            "source": "song_studio",
            "event_type": "cover_completed",
            "topic": "星茶会",
            "summary": "在唱见工坊用 RVC 完成了《星茶会》翻唱，试听后挑选了最柔和的版本。",
            "tags": ["RVC"],
            "created_at": song_ts,
        }
    )
    assert song is not None
    assert song.source == "song_studio"
    assert song.category == "creative"
    assert song.visibility_tier == "self_personal"
    assert song.created_at == song_ts
    assert "星茶会" in song.topic
    assert song.public_summary is not None

    # Non-autonomous or heartbeat events must return None
    assert (
        distill_world_event_to_self(
            {
                "id": "we_hb_01",
                "source": "bilibili_surf",
                "event_type": "heartbeat",
                "topic": "ping",
                "summary": "ok",
                "created_at": BASE_TS,
            }
        )
        is None
    )
    assert (
        distill_world_event_to_self(
            {
                "id": "we_voice_01",
                "source": "voice",
                "event_type": "call",
                "topic": "语音伴随",
                "summary": "私密语音",
                "created_at": BASE_TS,
            }
        )
        is None
    )


def test_constellation_single_star_dual_lens_folding(tmp_path: Path, vault_key: str) -> None:
    """`build_constellation_graph` folds matching `public_experience` onto `self_fact`."""
    svc = _make_service(tmp_path, vault_key)
    # Keep `lineage:<id>` <= 32 chars (OwnerStore tag max_chars=32)
    shared_lineage = "lin_diamond_20261219"

    # 1. Self personal star WITH matching Zone 0 public_experience (MUST FOLD!)
    s_pub = svc.self_store.record_experience(
        source="minecraft",
        topic="水下初遇钻石矿与阶梯脱困",
        text="12月18日在 MC 铁器阶段探险时，在水下发现了深层钻石矿并挖阶梯重返地表。",
        visibility_tier="self_personal",
        domain_scope="minecraft:server:main",
        tags=["minecraft"],
        lineage_id=shared_lineage,
        now=BASE_TS,
    )
    pub_folded = svc.world.upsert_public_experience(
        source="minecraft",
        topic="水下初遇钻石矿与阶梯脱困",
        summary="在 MC 探险时在水下发现了深层钻石矿，还顺着地下挖阶梯成功重返地表啦~",
        tags=["minecraft"],
        lineage_id=shared_lineage,
        now=BASE_TS + 5,
    )
    assert pub_folded["recorded"] is True

    # 2. Self social star WITHOUT matching public_experience (`has_public_lens=False`)
    s_priv = svc.self_store.record_experience(
        source="minecraft",
        topic="与Alice的联机探险下矿",
        text="和 Alice 一起下深层矿洞挖矿。",
        visibility_tier="self_social",
        domain_scope="minecraft:server:main",
        participants=["Alice"],
        now=BASE_TS + 20,
    )

    # 3. Standalone Zone 0 public_experience with NO parent self_fact (MUST still appear!)
    pub_standalone = svc.world.upsert_public_experience(
        source="bilibili_surf",
        topic="B站独立公开见闻",
        summary="今天在B站看到一个超有趣的折纸科普视频~",
        tags=["B站"],
        lineage_id="lin_orphan_world_only",
        now=BASE_TS + 30,
    )
    assert pub_standalone["recorded"] is True

    # 4. Active Zone 2 fact sharing lineage_id -> keeps projection edge!
    z2_active = svc.owner.record_fact(
        source="antigravity_mac",
        category="event",
        topic="主人聊起水下钻石探险",
        text="BOISER 听哈基米讲起水下挖钻石矿并脱困的经历。",
        tags=["minecraft", f"lineage:{shared_lineage}"],
        now=BASE_TS + 40,
    )

    # 5. Superseded migrated Zone 2 MC duplicate sharing lineage_id -> MUST NOT emit edge!
    z2_migrated_dup = svc.owner.record_fact(
        source="minecraft",
        category="event",
        topic="旧MC遥测副本",
        text="MC游玩小记(2026-12-18):见闻: 水下发现deepslate_diamond_ore",
        tags=["minecraft", f"lineage:{shared_lineage}"],
        now=BASE_TS + 1,
    )
    # Mark migrated duplicate superseded directly as migrate_self_v2 does
    with svc.owner._lock:
        conn = svc.owner._connect(readonly=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE semantic_facts SET superseded_by=?, valid_until=? WHERE id=?",
                (f"self:{s_pub['fact_id']}", BASE_TS + 50, z2_migrated_dup["id"]),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    diag = MemoryDiagnostics(svc)
    graph = diag.build_constellation_graph(include_superseded=True, refresh=True)
    nodes_by_id = {n["id"]: n for n in graph["nodes"]}

    s_pub_nid = f"self:{s_pub['fact_id']}"
    s_priv_nid = f"self:{s_priv['fact_id']}"
    folded_pub_nid = f"pubexp:{pub_folded['id']}"
    standalone_pub_nid = f"pubexp:{pub_standalone['id']}"
    z2_active_nid = f"fact:{z2_active['id']}"
    z2_dup_nid = f"fact:{z2_migrated_dup['id']}"

    # Folded public_experience MUST NOT appear as a duplicate pubexp node!
    assert folded_pub_nid not in nodes_by_id
    # Standalone public_experience without a parent self_fact MUST still appear!
    assert standalone_pub_nid in nodes_by_id
    assert nodes_by_id[standalone_pub_nid]["kind"] == "public_experience"

    # Self node with matching public_experience carries Dual-Lens top-level AND inside meta
    n_pub = nodes_by_id[s_pub_nid]
    assert n_pub["has_public_lens"] is True
    assert n_pub["public_summary"] == (
        "在 MC 探险时在水下发现了深层钻石矿，还顺着地下挖阶梯成功重返地表啦~"
    )
    assert n_pub["public_experience_id"] == pub_folded["id"]
    assert n_pub["meta"]["has_public_lens"] is True
    assert n_pub["meta"]["public_summary"] == n_pub["public_summary"]
    assert n_pub["meta"]["public_experience_id"] == pub_folded["id"]

    # Self node without public_experience has explicit False/""/None Dual-Lens fields
    n_priv = nodes_by_id[s_priv_nid]
    assert n_priv["has_public_lens"] is False
    assert n_priv["public_summary"] == ""
    assert n_priv["public_experience_id"] is None
    assert n_priv["meta"]["has_public_lens"] is False
    assert n_priv["meta"]["public_summary"] == ""
    assert n_priv["meta"]["public_experience_id"] is None

    # ZERO self -> pubexp edges; active Zone 2 -> Self edge kept; superseded dup edge omitted!
    proj_edges = {(e["source"], e["target"]) for e in graph["edges"] if e["kind"] == "projection"}
    assert (s_pub_nid, folded_pub_nid) not in proj_edges
    assert (z2_active_nid, s_pub_nid) in proj_edges
    assert (z2_dup_nid, s_pub_nid) not in proj_edges

    # Stats & counts expose self_with_public_lens accurately
    assert graph["counts"]["self_with_public_lens"] == 1
    assert graph["stats"]["self_with_public_lens"] == 1
    assert graph["stats"]["self_facts"] == 2
    assert graph["stats"]["standalone_public_experiences"] == 1

    # explore_self_facts & self_stats expose Dual-Lens metadata too
    self_stats = diag.self_stats()
    assert self_stats["self_with_public_lens"] == 1
    explored = diag.explore_self_facts(limit=20)
    by_id = {it["id"]: it for it in explored["items"]}
    assert by_id[s_pub["fact_id"]]["has_public_lens"] is True
    assert by_id[s_pub["fact_id"]]["public_experience_id"] == pub_folded["id"]
    assert by_id[s_priv["fact_id"]]["has_public_lens"] is False


def test_html_unescape_and_expanded_mc_term_zh() -> None:
    """HTML entities unescape across topic/text/chats/monologues & expanded MC terms localize."""
    # 1. HTML unescape in co-op chat (`-&gt;` -> `->`), self-monologue, and topic
    raw_coop = (
        "MC游玩小记（2026-12-13，60分钟，铁器阶段，同服: M1haiier）："
        "聊了「M1haiier:宝宝-&gt;谁是你宝宝啦；我:挖到&lt;granite&gt;&amp;flint」；"
        "见闻: 挖矿granite、挖矿diorite、挖矿andesite"
    )
    sig = extract_mc_actors_and_monologues(raw_coop)
    assert sig.participants == ["M1haiier"]
    assert sig.peer_chats == ["M1haiier:宝宝->谁是你宝宝啦"]
    assert sig.self_monologues == ["挖到<granite>&flint"]

    props = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="f_html_coop",
                topic="MC游玩:2026-12-13",
                text=raw_coop,
                created_at=BASE_TS,
                updated_at=BASE_TS,
                valid_from=BASE_TS,
                source_id="minecraft",
            ),
            {
                "origin_kind": "zone2",
                "origin_id": "f_html_topic",
                "topic": "MC里程碑:铁器-&gt;钻石&amp;附魔",
                "text": "在 MC 生存中解锁附魔台 &amp; 挖到diamond_ore",
                "category": "milestone",
                "created_at": BASE_TS + 100.0,
                "updated_at": BASE_TS + 100.0,
                "valid_from": BASE_TS + 100.0,
                "source_id": "minecraft",
            },
        ]
    )
    assert len(props) == 2
    by_id = {p.zone2_fact_ids[0]: p for p in props}
    p_coop = by_id["f_html_coop"]
    assert p_coop.visibility_tier == "self_social"
    assert p_coop.public_summary is None
    assert p_coop.peer_chats == ["M1haiier:宝宝->谁是你宝宝啦"]
    assert p_coop.self_monologues == ["挖到<花岗岩>&燧石"]
    assert "-&gt;" not in p_coop.text and "&amp;" not in p_coop.text
    assert "->" in p_coop.text
    assert "花岗岩" in p_coop.text and "闪长岩" in p_coop.text and "安山岩" in p_coop.text
    assert "granite" not in p_coop.text and "diorite" not in p_coop.text

    p_ms = by_id["f_html_topic"]
    assert "&amp;" not in p_ms.text and "&amp;" not in p_ms.topic
    assert "-&gt;" not in p_ms.topic

    # 2. Expanded MC_TERM_ZH covers all 51 DX4600 terms with safe longest-first boundary matching
    expected_terms = {
        "granite": "花岗岩",
        "diorite": "闪长岩",
        "andesite": "安山岩",
        "cobblestone": "圆石",
        "deepslate": "深板岩",
        "cobbled_deepslate": "深板岩圆石",
        "gravel": "沙砾",
        "flint": "燧石",
        "copper_ore": "铜矿",
        "raw_iron": "粗铁",
        "raw_gold": "粗金",
        "raw_copper": "粗铜",
        "shield": "盾牌",
        "bucket": "铁桶",
        "water_bucket": "水桶",
        "lava_bucket": "岩浆桶",
        "wheat_seeds": "小麦种子",
        "wheat": "小麦",
        "furnace": "熔炉",
        "crafting_table": "工作台",
        "chicken": "鸡肉",
        "cooked_chicken": "熟鸡肉",
        "oak_log": "橡木原木",
        "birch_log": "白桦木",
        "spruce_log": "云杉木",
        "stone": "石头",
        "iron_ore": "铁矿",
        "coal_ore": "煤矿",
        "gold_ore": "金矿",
        "lapis_ore": "青金石矿",
        "redstone_ore": "红石矿",
        "emerald_ore": "绿宝石矿",
        "dirt": "泥土",
        "sand": "沙子",
        "torch": "火把",
        "stick": "木棍",
        "wooden_pickaxe": "木镐",
        "stone_pickaxe": "石镐",
        "iron_pickaxe": "铁镐",
        "diamond_pickaxe": "钻石镐",
        "iron_sword": "铁剑",
        "stone_sword": "石剑",
        "bow": "弓",
        "arrow": "箭",
        "bread": "面包",
        "cooked_beef": "熟牛肉",
        "cooked_porkchop": "熟猪排",
        "cooked_mutton": "熟羊肉",
        "oak_planks": "橡木板",
        "chest": "箱子",
        "bed": "小床",
    }
    for raw_term, zh_term in expected_terms.items():
        assert localize_mc_terms(f"获取{raw_term}") == f"获取{zh_term}"
        assert localize_mc_terms(f"minecraft:{raw_term}") == zh_term

    # Boundary safety: normal English words & player names remain untouched
    safe_sentence = "M1haiier built a bedroom rainbow sandcastle with embedded stoneware"
    assert localize_mc_terms(safe_sentence) == safe_sentence


def test_routine_camp_chores_and_staircase_days_consolidate_cleanly() -> None:
    """Routine camp chores consolidate into 1-2 lifestyle memories; staircase days into 1 skill."""
    records: list[RawMCRecord] = []
    chore_days = [
        "狩猎pig、cow、sheep、chicken",
        "采集oak_log、birch_log、coal_ore、stone",
        "挖矿stone、block、coal_ore、普通iron_ore",
        "熔炼熟肉、iron_ingot",
        "获取bread、cooked_porkchop、stone_hoe、wooden_hoe、wheat_seeds",
        "合成bread、chest、furnace",
        "耕作农田、整理营地箱子",
        "击败zombie、spider、skeleton",
    ]
    for idx, body in enumerate(chore_days, start=1):
        day = f"2026-11-{idx:02d}"
        records.append(
            RawMCRecord(
                origin_kind="zone2",
                origin_id=f"z2_chore_{idx}",
                topic=f"MC游玩:{day}:{179000 + idx}",
                text=f"MC游玩小记({day},40分钟,铁器阶段):见闻: {body}",
                created_at=BASE_TS + idx * 86400.0,
                updated_at=BASE_TS + idx * 86400.0,
                valid_from=BASE_TS + idx * 86400.0,
                source_id="minecraft",
            )
        )

    staircase_days = [
        "向上掘进阶梯、挖矿stone",
        "阶梯脱困重返地表、采集coal_ore",
        "挖阶梯重返地表、食物告急",
        "阶梯脱困重返地表、击败zombie",
    ]
    for idx, body in enumerate(staircase_days, start=1):
        day = f"2026-12-{idx:02d}"
        records.append(
            RawMCRecord(
                origin_kind="zone2",
                origin_id=f"z2_stair_{idx}",
                topic=f"MC游玩:{day}:{189000 + idx}",
                text=f"MC游玩小记({day},50分钟,铁器阶段):见闻: {body}",
                created_at=BASE_TS + (20 + idx) * 86400.0,
                updated_at=BASE_TS + (20 + idx) * 86400.0,
                valid_from=BASE_TS + (20 + idx) * 86400.0,
                source_id="minecraft",
            )
        )

    props = distill_mc_records(records)
    # 8 routine chore days -> 1-2 lifestyle memories; 4 staircase days -> 1 skill memory
    assert 2 <= len(props) <= 3
    assert sum(len(p.raw_records) for p in props) == len(records)
    assert sum(len(p.zone2_fact_ids) for p in props) == len(records)

    stair_props = [p for p in props if p.topic == "地下矿洞阶梯掘进与脱困经验"]
    assert len(stair_props) == 1
    assert stair_props[0].category == "skill"
    assert stair_props[0].visibility_tier == "self_personal"
    assert stair_props[0].is_consolidated is True
    assert stair_props[0].public_summary is None
    assert len(stair_props[0].raw_records) == 4

    camp_props = [p for p in props if p.category == "experience"]
    assert 1 <= len(camp_props) <= 2
    assert any(p.topic == "营地农耕牧场与日常物资筹备" for p in camp_props)
    for cp in camp_props:
        assert cp.visibility_tier == "self_personal"
        assert cp.is_consolidated is True
        assert cp.public_summary is None


def test_same_day_solo_monologue_aggregation_and_keyword_matched_quote() -> None:
    """Multiple same-day solo monologue fragments merge into 1 entry picking matching quote."""
    records = [
        RawMCRecord(
            origin_kind="zone2",
            origin_id="z2_mono_1",
            topic="MC游玩:2026-12-18:1001",
            text=(
                "MC游玩小记(2026-12-18,20分钟,铁器阶段):"
                "聊了「我:先去森林砍点橡木做火把」;见闻: 采集oak_log"
            ),
            created_at=BASE_TS + 100.0,
            updated_at=BASE_TS + 100.0,
            valid_from=BASE_TS + 100.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="z2_mono_2",
            topic="MC游玩:2026-12-18:1002",
            text=(
                "MC游玩小记(2026-12-18,35分钟,铁器阶段):"
                "聊了「我:天哪前面有只enderman盯住我了快低头！」;见闻: 遭遇enderman"
            ),
            created_at=BASE_TS + 200.0,
            updated_at=BASE_TS + 200.0,
            valid_from=BASE_TS + 200.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="z2_mono_3",
            topic="MC游玩:2026-12-18:1003",
            text=(
                "MC游玩小记(2026-12-18,15分钟,铁器阶段):"
                "聊了「我:总算平安熬到天亮啦」;见闻: 补充食物"
            ),
            created_at=BASE_TS + 300.0,
            updated_at=BASE_TS + 300.0,
            valid_from=BASE_TS + 300.0,
            source_id="minecraft",
        ),
        # Same-day co-op session with external player MUST NOT merge into solo entry
        RawMCRecord(
            origin_kind="zone2",
            origin_id="z2_coop_same_day",
            topic="MC游玩:2026-12-18:1004",
            text=(
                "MC游玩小记(2026-12-18,45分钟,铁器阶段,同服: M1haiier):"
                "聊了「M1haiier:一起下矿-&gt;好哒」;见闻: 挖矿iron_ore"
            ),
            created_at=BASE_TS + 400.0,
            updated_at=BASE_TS + 400.0,
            valid_from=BASE_TS + 400.0,
            source_id="minecraft",
        ),
    ]
    props = distill_mc_records(records)
    assert len(props) == 2

    solo = next(p for p in props if p.visibility_tier == "self_personal")
    coop = next(p for p in props if p.visibility_tier == "self_social")

    assert len(solo.raw_records) == 3
    assert set(solo.zone2_fact_ids) == {"z2_mono_1", "z2_mono_2", "z2_mono_3"}
    assert "末影人" in solo.topic
    # Must prefer the monologue matching `末影人` instead of blindly using self_monologues[0]
    assert "天哪前面有只末影人盯住我了快低头！" in solo.text
    assert "先去森林砍点橡木做火把" not in solo.text
    assert solo.public_summary is not None
    assert "末影人" in solo.public_summary
    assert "天哪前面有只末影人盯住我了快低头！" in solo.public_summary

    assert coop.participants == ["M1haiier"]
    assert coop.peer_chats == ["M1haiier:一起下矿->好哒"]
    assert coop.public_summary is None


def test_stage_promotion_prefix_stripping_and_strict_title_guards() -> None:
    """Verify `晋升至...`, prefix/gear cleanup, and strict wooden-house / skeleton guards."""
    # 1. Stage promotion `晋升至...` + redundant `在Minecraft` prefix & raw `(装备:...)` stripping
    promo_records = [
        RawMCRecord(
            origin_kind="zone2",
            origin_id="p_iron",
            topic="MC里程碑:晋升至铁器阶段",
            text="在Minecraft生存晋升至铁器阶段!(装备:granite, cobblestone, iron_pickaxe)",
            category="event",
            created_at=BASE_TS + 10.0,
            updated_at=BASE_TS + 10.0,
            valid_from=BASE_TS + 10.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="p_stone",
            topic="MC里程碑:晋升至石器阶段",
            text="在 Minecraft 生存晋升至石器阶段!(装备:diorite, andesite...",
            category="event",
            created_at=BASE_TS + 20.0,
            updated_at=BASE_TS + 20.0,
            valid_from=BASE_TS + 20.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="p_diamond",
            topic="MC里程碑:晋升至钻石阶段",
            text="在MC晋升至钻石阶段!(装备:diamond_pickaxe, deepslate)",
            category="event",
            created_at=BASE_TS + 30.0,
            updated_at=BASE_TS + 30.0,
            valid_from=BASE_TS + 30.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="p_nether",
            topic="MC里程碑:晋升至下界阶段",
            text="在 MC 晋升至下界阶段!(装备:obsidian, flint_and_steel)",
            category="event",
            created_at=BASE_TS + 40.0,
            updated_at=BASE_TS + 40.0,
            valid_from=BASE_TS + 40.0,
            source_id="minecraft",
        ),
        RawMCRecord(
            origin_kind="zone2",
            origin_id="p_end",
            topic="MC里程碑:晋升至末地阶段",
            text="在Minecraft生存晋升至末地阶段!",
            category="event",
            created_at=BASE_TS + 50.0,
            updated_at=BASE_TS + 50.0,
            valid_from=BASE_TS + 50.0,
            source_id="minecraft",
        ),
    ]
    promo_props = distill_mc_records(promo_records)
    assert len(promo_props) == 5
    for pp in promo_props:
        assert pp.category == "milestone"
        assert pp.public_summary is not None
        blob = f"{pp.topic} {pp.text} {pp.public_summary}"
        assert "在Minecraft" not in blob
        assert "在 Minecraft" not in blob
        assert "达成了在" not in blob
        assert "装备:" not in blob
        assert "granite" not in blob
        assert "diorite" not in blob

    # 2. Strict `盖小木屋...` guard: spider+zombie without building keywords MUST NOT say 小木屋
    spider_zombie = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="sz_no_house",
                topic="MC游玩:2026-12-15:1",
                text=(
                    "MC游玩小记(2026-12-15,35分钟,铁器阶段):"
                    "聊了「我:天黑了外面一只蜘蛛和两只僵尸冲过来偷袭我啦」;"
                    "见闻: 击败spider、击败zombie"
                ),
                created_at=BASE_TS + 100.0,
                updated_at=BASE_TS + 100.0,
                valid_from=BASE_TS + 100.0,
                source_id="minecraft",
            )
        ]
    )
    assert len(spider_zombie) == 1
    assert "小木屋" not in spider_zombie[0].topic and "木屋" not in spider_zombie[0].topic
    assert spider_zombie[0].public_summary is not None
    assert "小木屋" not in spider_zombie[0].public_summary

    # With building keyword `建家`, `盖小木屋...` IS allowed
    house_ambush = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="house_yes",
                topic="MC游玩:2026-12-16:1",
                text="MC游玩小记(2026-12-16,40分钟,石器阶段):见闻: 建家时险遭zombie偷袭",
                created_at=BASE_TS + 200.0,
                updated_at=BASE_TS + 200.0,
                valid_from=BASE_TS + 200.0,
                source_id="minecraft",
            )
        ]
    )
    assert len(house_ambush) == 1
    assert house_ambush[0].topic == "盖小木屋时险遭僵尸偷袭"

    # 3. Strict `暗夜遭遇骷髅箭雨惊险突围` guard
    plain_skel = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="skel_plain",
                topic="MC游玩:2026-12-17:1",
                text="MC游玩小记(2026-12-17,30分钟,石器阶段):见闻: 击败skeleton、挖矿stone",
                created_at=BASE_TS + 300.0,
                updated_at=BASE_TS + 300.0,
                valid_from=BASE_TS + 300.0,
                source_id="minecraft",
            )
        ]
    )
    assert len(plain_skel) == 1
    assert plain_skel[0].topic != "暗夜遭遇骷髅箭雨惊险突围"
    assert plain_skel[0].is_consolidated is True
    assert plain_skel[0].public_summary is None

    # Even with a non-siege monologue, plain `击败骷髅` MUST NOT trigger `箭雨`
    calm_skel = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="skel_calm",
                topic="MC游玩:2026-12-17:2",
                text=(
                    "MC游玩小记(2026-12-17,30分钟,石器阶段):"
                    "聊了「我:今天的石头真好挖呀」;见闻: 击败skeleton、挖矿stone"
                ),
                created_at=BASE_TS + 310.0,
                updated_at=BASE_TS + 310.0,
                valid_from=BASE_TS + 310.0,
                source_id="minecraft",
            )
        ]
    )
    assert len(calm_skel) == 1
    assert "箭雨" not in calm_skel[0].topic

    # Genuine `箭雨`, `小白`, or multi-mob siege monologue DOES trigger the themed title
    for idx, siege_text in enumerate(
        (
            "MC游玩小记(2026-12-18,40分钟,铁器阶段):见闻: 遭遇skeleton箭雨突围",
            "MC游玩小记(2026-12-19,40分钟,铁器阶段):"
            "聊了「我:好多小白在树林里射我」;见闻: 击败skeleton",
            "MC游玩小记(2026-12-20,40分钟,铁器阶段):"
            "聊了「我:skeleton和zombie把我围住了差点出不来」;见闻: 击败skeleton",
        )
    ):
        res = distill_mc_records(
            [
                RawMCRecord(
                    origin_kind="zone2",
                    origin_id=f"skel_siege_{idx}",
                    topic=f"MC游玩:2026-12-{18 + idx}:1",
                    text=siege_text,
                    created_at=BASE_TS + 400.0 + idx * 86400.0,
                    updated_at=BASE_TS + 400.0 + idx * 86400.0,
                    valid_from=BASE_TS + 400.0 + idx * 86400.0,
                    source_id="minecraft",
                )
            ]
        )
        assert len(res) == 1
        assert res[0].topic == "暗夜遭遇骷髅箭雨惊险突围"


def test_global_public_summary_deduplication_salience_and_latest_tiebreak() -> None:
    """Duplicate normalized `public_summary` stays ONLY on highest-salience (tie: latest) item."""
    # Case 1: Equal salience across 2 distinct diamond days -> latest timestamp wins
    equal_salience = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="dia_old",
                topic="MC游玩:2026-12-01",
                text="MC游玩小记(2026-12-01,60分钟,铁器阶段):见闻: 发现diamond_ore",
                created_at=BASE_TS + 100.0,
                updated_at=BASE_TS + 100.0,
                valid_from=BASE_TS + 100.0,
                source_id="minecraft",
            ),
            RawMCRecord(
                origin_kind="zone2",
                origin_id="dia_new",
                topic="MC游玩:2026-12-10",
                text="MC游玩小记(2026-12-10,60分钟,铁器阶段):见闻: 发现diamond_ore",
                created_at=BASE_TS + 900.0,
                updated_at=BASE_TS + 900.0,
                valid_from=BASE_TS + 900.0,
                source_id="minecraft",
            ),
        ]
    )
    assert len(equal_salience) == 2
    by_id = {p.zone2_fact_ids[0]: p for p in equal_salience}
    assert by_id["dia_new"].public_summary is not None
    assert by_id["dia_old"].public_summary is None
    assert by_id["dia_old"].public_reject_reason == "duplicate_public_summary"

    # Case 2: Older higher-salience item (milestone / monologue / heat) beats newer plain duplicate
    salience_wins = distill_mc_records(
        [
            RawMCRecord(
                origin_kind="zone2",
                origin_id="gold_rich_old",
                topic="MC游玩:2026-12-02",
                text=(
                    "MC游玩小记(2026-12-02,70分钟,铁器阶段):"
                    "聊了「我:哇塞金矿脉亮晶晶的！」;见闻: 矿洞发现gold_ore"
                ),
                created_at=BASE_TS + 100.0,
                updated_at=BASE_TS + 100.0,
                valid_from=BASE_TS + 100.0,
                heat=5,
                source_id="minecraft",
            ),
            RawMCRecord(
                origin_kind="zone2",
                origin_id="gold_plain_new",
                topic="MC游玩:2026-12-12",
                text="MC游玩小记(2026-12-12,40分钟,铁器阶段):见闻: 矿洞发现gold_ore",
                created_at=BASE_TS + 1000.0,
                updated_at=BASE_TS + 1000.0,
                valid_from=BASE_TS + 1000.0,
                heat=1,
                source_id="minecraft",
            ),
        ]
    )
    assert len(salience_wins) == 2
    by_id2 = {p.zone2_fact_ids[0]: p for p in salience_wins}
    assert by_id2["gold_rich_old"].public_summary is not None
    assert by_id2["gold_plain_new"].public_summary is None
    assert by_id2["gold_plain_new"].public_reject_reason == "duplicate_public_summary"

    # Global uniqueness check across mixed batch
    pubs = [p.public_summary for p in [*equal_salience, *salience_wins] if p.public_summary]
    assert len(pubs) == 2
    assert len(set(pubs)) == 2
