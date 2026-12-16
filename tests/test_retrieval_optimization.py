"""Comprehensive unit & integration tests for Layer 3 Hybrid Retrieval optimizations."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hakimi_memory.config import Settings
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.retrieval import (
    LAYER_WEIGHT_DISTILLED_FACT,
    LAYER_WEIGHT_EPISODE,
    LAYER_WEIGHT_EVENT,
    LAYER_WEIGHT_LOG_RECAP_FACT,
    LAYER_WEIGHT_NOTE,
    LAYER_WEIGHT_NOTEBOOK,
    HybridRetriever,
)
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import (
    Vault,
    calibrate_score,
    hybrid_score,
    lexical_overlap_norm,
    pack_semantic_vector,
    tokenize_cjk_terms,
    weighted_lexical_overlap_norm,
)

BASE_TS = 1_800_000_000.0
DAY = 86_400.0


def _make_store(tmp_path: Path, *, now: float = BASE_TS) -> tuple[Settings, OwnerStore]:
    key = Vault.generate_key()
    settings = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=key,
        background_workers_enabled=False,
        sqlite_durable=False,
    )
    vault = Vault(key)
    owner = OwnerStore(settings, vault, clock=lambda: now)
    owner.initialize()
    return settings, owner


def _basis_vec(index: int, *, dim: int = 64) -> bytes:
    vec = np.zeros(dim, dtype=np.float32)
    vec[index] = 1.0
    return pack_semantic_vector(vec.tolist())


def _mixed_vec(weights: dict[int, float], *, dim: int = 64) -> bytes:
    vec = np.zeros(dim, dtype=np.float32)
    for idx, val in weights.items():
        vec[idx] = val
    return pack_semantic_vector(vec.tolist())


# ---------------------------------------------------------------------------
# 1. Vault Lexical Non-Inflation & Smooth Top-End Score Calibration
# ---------------------------------------------------------------------------


def test_vault_lexical_non_inflation_and_smooth_calibration() -> None:
    query = "Stronghold Solver 训练进展"
    q_terms = tokenize_cjk_terms(query)

    # Focused short matching doc vs 3,000-char noisy background chat with common CJK glue terms
    focused_doc = tokenize_cjk_terms(
        "Stronghold Solver 训练进展顺利，双末影之眼三角测量误差小于十格。"
    )
    diverse_noise_chunks = [
        f"今天我们聊了很多日常系统配置和接口问题第{i}段，可以已经一个这个那个什么怎么没有不是"
        f"就是还是但是因为所以如果时候一下现在然后其实目前最近觉得需要应该可能，"
        f"顺便提到模型训练和进入下一阶段展示结果以及巡检编号{i:03d}与模块{chr(0x4E00 + i)}。"
        for i in range(60)
    ]
    noisy_long_doc = tokenize_cjk_terms("".join(diverse_noise_chunks))
    assert len(noisy_long_doc) > 300

    lex_focused = weighted_lexical_overlap_norm(q_terms, focused_doc)
    lex_noisy = weighted_lexical_overlap_norm(q_terms, noisy_long_doc)
    assert lex_focused > 0.78
    assert lex_noisy < 0.30
    assert lex_focused - lex_noisy > 0.50

    # Pure stopword/glue overlap gets heavily dampened instead of hitting 1.0
    glue_query = tokenize_cjk_terms("我们的记忆系统现在怎么样了")
    glue_only_doc = tokenize_cjk_terms(
        "我们现在可以看看这个事情怎么样了，已经没有问题，就是这样一下而已。"
    )
    assert weighted_lexical_overlap_norm(glue_query, glue_only_doc) < 0.35

    # Length-aware lexical_overlap_norm does not saturate at 6 terms on long queries/docs
    assert lexical_overlap_norm(6, 20, doc_term_count=1000) < 0.30
    assert lexical_overlap_norm(6, 6, doc_term_count=60) == 1.0

    # Smooth score calibration: linear up to knee, strictly monotonic & <1.0 above knee
    assert calibrate_score(0.0) == 0.0
    assert calibrate_score(0.50) == pytest.approx(0.50, abs=1e-6)
    assert calibrate_score(0.85) == pytest.approx(0.85, abs=1e-6)

    highs = [calibrate_score(x) for x in (0.90, 0.98, 1.05, 1.15, 1.25)]
    assert all(0.85 < s < 1.0 for s in highs)
    assert highs == sorted(highs) and len(set(round(s, 4) for s in highs)) == len(highs)

    # hybrid_score preserves strict ordering at the top end without pinning to 1.0
    h1 = hybrid_score(0.95, 1.0, used_semantic=True, age_seconds=0.0, heat=10)
    h2 = hybrid_score(0.88, 0.90, used_semantic=True, age_seconds=0.0, heat=5)
    assert 0.85 < h2 < h1 < 1.0


# ---------------------------------------------------------------------------
# 2. Notebook & Notes E1 Semantic Vector Ranking vs Legacy Hash Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notebook_and_notes_e1_vectors_beat_legacy_hash_on_paraphrase(
    tmp_path: Path,
) -> None:
    settings, owner = _make_store(tmp_path)
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)

    # Notebook entry & Note doc about oat latte / monocular 3D mocap with zero lexical overlap
    # against their paraphrase queries!
    nb_res = owner.add_notebook_entry(
        section="preference",
        title="日常饮品偏好",
        content="习惯喝少冰无糖燕麦拿铁，下午偏爱深度烘焙浓缩。",
        tags=("coffee",),
        pinned=True,
        created_at=BASE_TS - 2 * DAY,
    )
    nb_id = nb_res["entry"]["id"]

    owner.upsert_note_doc(
        slug="mocap-notes",
        category="thesis",
        title="VGGT 与 GVHMR 实验速记",
        content="重点关注 VGGT-1B 相机估计与 GVHMR 人体动捕重定向及脚底滑动抑制。",
        tags=("thesis", "3d"),
        created_at=BASE_TS - 2 * DAY,
    )

    # Add an unrelated distractor fact with E1 semantic vector so sem_matrix exists
    owner.record_fact(
        fact_id="fact_distractor",
        source="antigravity_mac",
        topic="机械键盘维护",
        text="静音红轴机械键盘清灰保养流程。",
        tags=("hardware",),
        embedding=emb.embed_sync("机械键盘 静音红轴 清灰"),
        now=BASE_TS - DAY,
    )

    retriever = HybridRetriever(settings, owner, embedder=emb)

    # 1) BEFORE E1 vectors are attached -> notebook & notes use legacy hash fallback and miss
    #    pure semantic paraphrase queries.
    dbg_nb_legacy = await retriever.debug_search(
        "早上买什么提神饮料最合胃口",
        layers=("notebook", "facts"),
        top_k=5,
        now=BASE_TS,
    )
    nb_hit_legacy = next((r for r in dbg_nb_legacy["results"] if r["id"] == nb_id), None)
    assert nb_hit_legacy is None or nb_hit_legacy["score_breakdown"]["used_semantic"] is False

    # 2) Attach E1 semantic vectors to notebook & notes via OwnerStore APIs!
    assert owner.update_notebook_vector(
        nb_id,
        emb.embed_sync("日常饮品偏好 少冰无糖燕麦拿铁 深度烘焙浓缩"),
    )
    assert owner.update_note_vector(
        "mocap-notes",
        emb.embed_sync("VGGT GVHMR 人体动捕 重定向 脚底滑动"),
    )

    snap = retriever._get_snapshot(BASE_TS)
    assert f"notebook:{nb_id}" in snap.sem_key_to_idx
    assert "notes:mocap-notes" in snap.sem_key_to_idx
    assert f"notebook:{nb_id}" not in snap.legacy_vecs
    assert "notes:mocap-notes" not in snap.legacy_vecs

    # Natural-language paraphrase queries now hit notebook & notes at rank #1 via E1 vectors!
    dbg_nb_e1 = await retriever.debug_search(
        "早上买什么提神饮料最合胃口",
        layers=("notebook", "facts"),
        top_k=5,
        now=BASE_TS,
    )
    assert dbg_nb_e1["results"][0]["id"] == nb_id
    assert dbg_nb_e1["results"][0]["layer"] == "notebook"
    assert dbg_nb_e1["results"][0]["score_breakdown"]["used_semantic"] is True
    assert dbg_nb_e1["results"][0]["score_breakdown"]["vec_sim"] > 0.70

    dbg_note_e1 = await retriever.debug_search(
        "单目影像还原人物骨架姿态方案",
        layers=("notes", "facts"),
        top_k=5,
        now=BASE_TS,
    )
    assert dbg_note_e1["results"][0]["id"] == "mocap-notes"
    assert dbg_note_e1["results"][0]["layer"] == "notes"
    assert dbg_note_e1["results"][0]["score_breakdown"]["used_semantic"] is True
    assert dbg_note_e1["results"][0]["score_breakdown"]["vec_sim"] > 0.70


@pytest.mark.asyncio
async def test_snapshot_fallback_when_owner_lacks_notebook_notes_vector_methods(
    tmp_path: Path,
) -> None:
    """Verify safe getattr fallback to list_notebook_entries / list_note_docs."""
    settings, owner = _make_store(tmp_path)
    nb_id = owner.add_notebook_entry(
        section="pinned_contract",
        title="回退验证条目",
        content="确认旧版存储代理缺少向量接口时仍可安全回退到哈希向量。",
        pinned=True,
        created_at=BASE_TS - DAY,
    )["entry"]["id"]
    owner.upsert_note_doc(
        slug="fallback-note",
        category="code",
        title="旧接口兼容备忘",
        content="回退读取 notes_docs 列表并保留 FTS5 精确检索。",
        created_at=BASE_TS - DAY,
    )

    class _LegacyOwnerProxy:
        def __init__(self, inner: OwnerStore) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            if name in ("load_all_notebook_vectors", "load_all_notes_vectors"):
                raise AttributeError(name)
            return getattr(self._inner, name)

    retriever = HybridRetriever(settings, _LegacyOwnerProxy(owner))  # type: ignore[arg-type]
    rec = await retriever.recall("回退验证条目", layers=("notebook",), limit=3, now=BASE_TS)
    assert rec["items"] and rec["items"][0]["id"] == nb_id

    rec_note = await retriever.recall("旧接口兼容备忘", layers=("notes",), limit=3, now=BASE_TS)
    assert rec_note["items"] and rec_note["items"][0]["id"] == "fallback-note"


# ---------------------------------------------------------------------------
# 3. Event Head+Tail FTS + Lexical Non-Inflation + Score Separation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_long_event_head_tail_fts_and_non_saturation_ordering(tmp_path: Path) -> None:
    settings, owner = _make_store(tmp_path)

    # Long (>2,400 chars) event whose decisive conclusion lives only at the tail
    head_noise = "前期讨论环境依赖与日志格式细节，记录常规调试步骤。" * 95
    tail_conclusion = "最终定论：启用 ZetaFlux 零拷贝压缩通道后吞吐提升四倍。"
    assert len(head_noise) > 2000
    owner.ingest_event(
        event_id="ev_long_tail",
        dedupe_key="long-tail-1",
        source_client="antigravity_mac",
        tag="perf",
        user_text=head_noise + tail_conclusion,
        assistant_text="收到，已确认 ZetaFlux 零拷贝压缩通道结论。",
        timestamp_utc=BASE_TS - 3600,
        embedding=_basis_vec(0),
    )

    # 5 diverse noisy 3,000-char background chats sharing common CJK chars/bigrams
    for i in range(5):
        body = "".join(
            f"这是第{i}轮日常记录第{j}段，今天可以看看系统运行状态，已经没有发现严重异常，"
            f"然后顺便聊了模型训练和进入下一阶段展示结果以及日志归档编号{i}_{j}。"
            for j in range(32)
        )
        owner.ingest_event(
            event_id=f"ev_bg_noise_{i}",
            dedupe_key=f"bg-noise-{i}",
            source_client="antigravity_mac",
            tag="chat",
            user_text=body,
            assistant_text="好的收到，继续跟进日常安排喵~",
            timestamp_utc=BASE_TS - 1800 * (i + 1),
            embedding=_basis_vec(10 + i),
        )

    # 5 progressively stronger distinct matches for "Stronghold Solver 训练进展"
    # (top hits have raw pre-calibration score > 1.0, which previously flat-clamped to 1.0000)
    q_vec = _basis_vec(1)
    strengths = [
        (
            "fact_s1",
            0.94,
            "Stronghold Solver 训练进展",
            "Stronghold Solver 训练进展突破，精度达标。",
            6,
        ),
        ("fact_s2", 0.89, "Stronghold Solver 指标", "Stronghold Solver 训练阶段损失稳定收敛。", 4),
        ("fact_s3", 0.84, "Stronghold 策略评估", "Stronghold Solver 评估集表现良好。", 3),
        ("fact_s4", 0.78, "Solver 强化学习", "Solver 训练超参数微调记录。", 2),
        ("fact_s5", 0.71, "末地要塞求解实验", "实验对比训练方案。", 1),
    ]
    for idx, (fid, cos_target, topic, text, heat) in enumerate(strengths):
        # Craft vector with exact cosine similarity `cos_target` to q_vec and orthogonal tail
        orth = math.sqrt(max(0.0, 1.0 - cos_target * cos_target))
        v = _mixed_vec({1: cos_target, 20 + idx: orth})
        owner.record_fact(
            fact_id=fid,
            source="antigravity_mac",
            topic=topic,
            text=text,
            category="project",
            tags=("stronghold",),
            embedding=v,
            now=BASE_TS - 600 * (idx + 1),
            heat_override=heat,
        )

    retriever = HybridRetriever(settings, owner)

    # Tail conclusion is searchable via FTS while display snippet remains clean [:500]
    dbg_tail = await retriever.debug_search(
        "ZetaFlux 零拷贝压缩通道",
        layers=("events",),
        top_k=3,
        now=BASE_TS,
    )
    assert dbg_tail["results"]
    top_tail = dbg_tail["results"][0]
    assert top_tail["id"] == "ev_long_tail"
    assert "ZetaFlux" not in top_tail["text"].split("\n哈基米:")[0]  # user snippet stayed [:500]
    assert len(top_tail["text"]) < 1100

    # Top-5 strong hits keep strict ordering separation (<1.0, never flat-clamped to 1.0000),
    # and noisy 3,000-char background events do NOT inflate to lex=1.0 or score>=0.80.
    dbg = await retriever.debug_search(
        "Stronghold Solver 训练进展",
        top_k=10,
        query_vector=q_vec,
        now=BASE_TS,
    )
    top5 = dbg["results"][:5]
    top5_ids = [r["id"] for r in top5]
    assert top5_ids == ["fact_s1", "fact_s2", "fact_s3", "fact_s4", "fact_s5"]
    top5_scores = [r["score"] for r in top5]
    assert all(s < 1.0 for s in top5_scores), f"Top-5 saturated at 1.0: {top5_scores}"
    assert len(set(top5_scores)) == 5, f"Top-5 lost score separation: {top5_scores}"
    assert top5_scores == sorted(top5_scores, reverse=True)

    for r in dbg["results"]:
        if r["id"].startswith("ev_bg_noise_"):
            assert r["score_breakdown"]["lexical_score"] < 0.35
            assert r["score"] < 0.70


# ---------------------------------------------------------------------------
# 4. Moderate Layer Priors (Distilled Fact vs Log/Recap + Event Still #1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_layer_priors_and_top_matching_event_ranks_first(tmp_path: Path) -> None:
    settings, owner = _make_store(tmp_path)
    settings.conversation_summary_turns = 60

    # Identical semantic vector & matching text across all 6 layer prior buckets
    shared_text = "PrismCore 量子缓存一致性协议参数校准记录"
    q_vec = _basis_vec(2)
    doc_vec = _mixed_vec({2: 0.80, 30: 0.60})  # exact cosine 0.80

    nb_id = owner.add_notebook_entry(
        section="manual_memo",
        title="PrismCore 校准",
        content=shared_text,
        tags=("prism",),
        pinned=False,
        created_at=BASE_TS - DAY,
    )["entry"]["id"]
    owner.update_notebook_vector(nb_id, doc_vec)

    owner.record_fact(
        fact_id="fact_distilled",
        source="antigravity_mac",
        topic="PrismCore 校准",
        text=shared_text,
        category="infra",
        tags=("prism",),
        embedding=doc_vec,
        now=BASE_TS - DAY,
        heat_override=3,
    )
    owner.save_episode(
        episode_id="ep_prism",
        batch_id="batch_p1",
        period="2026-12-01 ~ 2026-12-02",
        month="2026-12",
        start_ts=BASE_TS - 2 * DAY,
        end_ts=BASE_TS - DAY,
        overview=shared_text,
        bullets=(),
        tags=("prism",),
        evidence_event_ids=(),
        mark_events_archived=False,
        embedding=doc_vec,
        created_at=BASE_TS - DAY,
    )
    owner.upsert_note_doc(
        slug="note-prism",
        category="code",
        title="PrismCore 校准",
        content=shared_text,
        tags=("prism",),
        embedding=doc_vec,
        created_at=BASE_TS - DAY,
    )
    owner.ingest_event(
        event_id="ev_prism",
        dedupe_key="ev-prism-1",
        source_client="antigravity_mac",
        tag="prism",
        user_text=shared_text,
        assistant_text="已记录。",
        timestamp_utc=BASE_TS - DAY,
        embedding=doc_vec,
    )
    owner.record_fact(
        fact_id="fact_turn_recap",
        source="antigravity_mac",
        topic="PrismCore 校准",
        text=shared_text,
        category="turn_recap",
        tags=("prism",),
        embedding=doc_vec,
        now=BASE_TS - DAY,
        heat_override=3,
    )
    owner.record_fact(
        fact_id="fact_mc_log",
        source="minecraft",
        topic="PrismCore 校准",
        text=shared_text,
        category="event",
        tags=("prism",),
        embedding=doc_vec,
        now=BASE_TS - DAY,
        heat_override=3,
    )
    owner.record_fact(
        fact_id="fact_chat_log",
        source="chat:telegram",
        topic="PrismCore 校准",
        text=shared_text,
        category="event",
        tags=("prism",),
        embedding=doc_vec,
        now=BASE_TS - DAY,
        heat_override=3,
    )

    retriever = HybridRetriever(settings, owner)
    dbg = await retriever.debug_search(
        "PrismCore 量子缓存一致性协议",
        top_k=12,
        enable_graph=False,
        query_vector=q_vec,
        now=BASE_TS,
    )
    by_id = {r["id"]: r for r in dbg["results"]}

    assert by_id[nb_id]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_NOTEBOOK
    assert by_id["fact_distilled"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_DISTILLED_FACT
    assert by_id["ep_prism"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_EPISODE
    assert by_id["note-prism"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_NOTE
    assert by_id["ev_prism"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_EVENT
    assert (
        by_id["fact_turn_recap"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_LOG_RECAP_FACT
    )
    assert by_id["fact_mc_log"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_LOG_RECAP_FACT
    assert by_id["fact_chat_log"]["score_breakdown"]["layer_weight"] == LAYER_WEIGHT_LOG_RECAP_FACT

    # Distilled fact strictly beats every log/recap fact on identical relevance
    for recap_id in ("fact_turn_recap", "fact_mc_log", "fact_chat_log"):
        assert by_id["fact_distilled"]["score"] > by_id[recap_id]["score"]

    # Now add a Layer 0 event that is clearly the best semantic match (cos=0.98 vs 0.80)
    # -> Layer 0 event MUST still cleanly rank #1 despite layer_weight=1.00 vs 1.05!
    owner.ingest_event(
        event_id="ev_best_match",
        dedupe_key="ev-best-match",
        source_client="antigravity_mac",
        tag="prism",
        user_text="PrismCore 量子缓存一致性协议最终验收全部通过，延时 0.4ms。",
        assistant_text="太棒了，已记录 PrismCore 量子缓存一致性协议验收结果。",
        timestamp_utc=BASE_TS - 300,
        embedding=_mixed_vec({2: 0.98, 40: 0.199}),
    )
    dbg2 = await retriever.debug_search(
        "PrismCore 量子缓存一致性协议",
        top_k=5,
        enable_graph=False,
        query_vector=q_vec,
        now=BASE_TS,
    )
    assert dbg2["results"][0]["id"] == "ev_best_match"
    assert dbg2["results"][0]["layer"] == "events"


# ---------------------------------------------------------------------------
# 5. 1-Hop Entity Graph Corroboration Boost + Expansion + enable_graph=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("event_slots", [0, 1, 2])
async def test_graph_corroboration_boost_pure_1hop_and_ablation(
    tmp_path: Path, event_slots: int
) -> None:
    settings, owner = _make_store(tmp_path)
    settings.recall_event_slots = event_slots
    q_vec = _basis_vec(3)

    # Seed fact (top direct hit)
    owner.record_fact(
        fact_id="fact_seed",
        source="antigravity_mac",
        topic="NebulaDB 主节点架构",
        text="NebulaDB 主节点负责分布式事务提交与分片元数据调度。",
        category="infra",
        entities=("NebulaCluster",),
        embedding=_mixed_vec({3: 0.94, 41: 0.341}),
        now=BASE_TS - DAY,
        heat_override=4,
    )
    # Two directly-retrieved facts with IDENTICAL text/vector/heat/timestamp:
    # one shares entity NebulaCluster + explicit link with fact_seed, one is unlinked.
    sibling_vec_a = _mixed_vec({3: 0.72, 42: 0.694})
    sibling_vec_b = _mixed_vec({3: 0.72, 43: 0.694})
    owner.record_fact(
        fact_id="fact_corrob",
        source="antigravity_mac",
        topic="NebulaDB 副本同步",
        text="NebulaDB 副本节点通过 Raft 日志流实现异步热备。",
        category="infra",
        entities=("NebulaCluster",),
        links=({"dst_id": "fact_seed", "relation": "replicates", "weight": 1.1},),
        embedding=sibling_vec_a,
        now=BASE_TS - 2 * DAY,
        heat_override=2,
    )
    owner.record_fact(
        fact_id="fact_unlinked",
        source="antigravity_mac",
        topic="NebulaDB 副本同步",
        text="NebulaDB 副本节点通过 Raft 日志流实现异步热备。",
        category="infra",
        entities=(),
        embedding=sibling_vec_b,
        now=BASE_TS - 2 * DAY,
        heat_override=2,
    )
    # Pure 1-Hop neighbor (zero lexical & zero vector overlap with query!)
    owner.record_fact(
        fact_id="fact_pure_hop",
        source="antigravity_mac",
        topic="冷备磁带轮换周期",
        text="每周日凌晨自动执行离线加密冷备校验并封存校验摘要。",
        category="security",
        entities=("NebulaCluster",),
        embedding=_basis_vec(50),
        now=BASE_TS - 3 * DAY,
        heat_override=2,
    )
    # Background noisy events that previously crushed 0.72 1-hop scores
    for i in range(4):
        owner.ingest_event(
            event_id=f"ev_bg_{i}",
            dedupe_key=f"ev-bg-{i}",
            source_client="tg_private",
            tag="chat",
            user_text=(
                f"日常闲聊第{i}条，随便提一下主节点这个词，其余都是无关的周末聚餐与天气安排。" * 15
            ),
            assistant_text="好的知道了喵~",
            timestamp_utc=BASE_TS - 600 * (i + 1),
            embedding=_mixed_vec({3: 0.45, 51 + i: 0.893}),
        )

    retriever = HybridRetriever(settings, owner)

    # With enable_graph=True:
    # 1) fact_corrob gets positive additive corroboration boost (via_hop=0) & beats fact_unlinked!
    # 2) fact_pure_hop surfaces in Top-5 (via_hop=1) ahead of noisy background events!
    dbg_on = await retriever.debug_search(
        "NebulaDB 主节点架构",
        top_k=5,
        enable_graph=True,
        query_vector=q_vec,
        now=BASE_TS,
    )
    by_id_on = {r["id"]: r for r in dbg_on["results"]}
    assert "fact_corrob" in by_id_on and "fact_unlinked" in by_id_on
    assert by_id_on["fact_corrob"]["via_hop"] == 0
    assert by_id_on["fact_corrob"]["score_breakdown"]["graph_boost"] >= 0.03
    assert len(by_id_on["fact_corrob"]["score_breakdown"]["graph_paths"]) >= 1
    assert by_id_on["fact_unlinked"]["score_breakdown"]["graph_boost"] == 0.0
    assert by_id_on["fact_corrob"]["score"] > by_id_on["fact_unlinked"]["score"]

    assert "fact_pure_hop" in by_id_on, f"Pure 1-hop missed Top-5: {list(by_id_on)}"
    assert by_id_on["fact_pure_hop"]["via_hop"] == 1
    assert by_id_on["fact_pure_hop"]["score_breakdown"]["graph_boost"] > 0.70
    assert dbg_on["query_analysis"]["candidate_counts"]["graph_expanded"] >= 1

    # With enable_graph=False: zero corroboration boost and zero pure 1-hop expansion
    dbg_off = await retriever.debug_search(
        "NebulaDB 主节点架构",
        top_k=8,
        enable_graph=False,
        query_vector=q_vec,
        now=BASE_TS,
    )
    by_id_off = {r["id"]: r for r in dbg_off["results"]}
    assert "fact_pure_hop" not in by_id_off
    assert dbg_off["query_analysis"]["candidate_counts"]["graph_expanded"] == 0
    for r in dbg_off["results"]:
        assert r["score_breakdown"]["graph_boost"] == 0.0
        assert r["score_breakdown"]["graph_paths"] == []


# ---------------------------------------------------------------------------
# 6. Fast In-Memory MMR Diversity Reranking (< 0.5ms)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mmr_deduplicates_near_identical_events_and_runs_submillisecond(
    tmp_path: Path,
) -> None:
    settings, owner = _make_store(tmp_path)
    settings.conversation_summary_turns = 60
    q_vec = _basis_vec(5)

    # 4 near-identical events (pairwise cosine > 0.98)
    for i in range(4):
        ev_vec = _mixed_vec({5: 0.95 - 0.005 * i, 12: 0.30, 15 + i: 0.02})
        owner.ingest_event(
            event_id=f"ev_dup_{i}",
            dedupe_key=f"mmr-dup-{i}",
            source_client="qq_private",
            tag="stronghold",
            user_text=f"Stronghold 速通定位记录第 {i} 次：两次投掷末影之眼误差小于十格。",
            assistant_text="定位非常精准！",
            timestamp_utc=BASE_TS - 300 * (i + 1),
            embedding=ev_vec,
        )

    # Complementary distinct fact & episode (lower raw cosine than duplicates, orthogonal subspace)
    owner.record_fact(
        fact_id="fact_comp",
        source="antigravity_mac",
        topic="Stronghold 定位算法",
        text="三角测量求解器结合下界八倍坐标换算，支持快速规划传送门路线。",
        category="project",
        tags=("stronghold",),
        embedding=_mixed_vec({5: 0.84, 31: 0.542}),
        now=BASE_TS - 2 * DAY,
        heat_override=3,
    )
    owner.save_episode(
        episode_id="ep_comp",
        batch_id="batch_mmr_1",
        period="2026-12-01 ~ 2026-12-03",
        month="2026-12",
        start_ts=BASE_TS - 4 * DAY,
        end_ts=BASE_TS - 2 * DAY,
        overview="整理 Stronghold 速通测试报告与三次种子实战回放记录。",
        bullets=("下界通道验证全部命中",),
        tags=("stronghold",),
        evidence_event_ids=(),
        mark_events_archived=False,
        embedding=_mixed_vec({5: 0.83, 32: 0.558}),
        created_at=BASE_TS - 2 * DAY,
    )

    retriever = HybridRetriever(settings, owner)
    dbg = await retriever.debug_search(
        "Stronghold 定位算法 末影之眼",
        top_k=5,
        enable_graph=False,
        query_vector=q_vec,
        now=BASE_TS,
    )
    top5 = dbg["results"]
    top3_ids = [r["id"] for r in top5[:3]]

    # Rank #1 is untouched (mmr_penalty == 0.0)
    assert top5[0]["score_breakdown"]["mmr_penalty"] == 0.0
    # Top-3 surfaces complementary fact & episode rather than 3 near-duplicate events!
    assert "fact_comp" in top3_ids
    assert "ep_comp" in top3_ids
    # Near-duplicate events beyond the first selected one incur positive MMR penalty
    dup_hits = [r for r in top5 if r["id"].startswith("ev_dup_")]
    if len(dup_hits) >= 2:
        assert any(r["score_breakdown"]["mmr_penalty"] > 0.0 for r in dup_hits[1:])

    # Scores remain monotonically non-increasing after MMR
    scores = [r["score"] for r in top5]
    assert scores == sorted(scores, reverse=True)

    # Benchmark pure in-memory _mmr_rerank speed over 40 candidates (expect < 1ms, typically <0.2ms)
    snap = retriever._get_snapshot(BASE_TS)
    pool = [(k, 0.90 - 0.005 * i, 0) for i, k in enumerate(snap.sem_keys[:40])]
    t0 = time.perf_counter()
    for _ in range(20):
        retriever._mmr_rerank(pool, snap, limit=10)
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 20.0
    assert avg_ms < 1.0, f"MMR rerank too slow: {avg_ms:.3f}ms"


# ---------------------------------------------------------------------------
# 7. Exact Parity Between recall() and debug_search() + UI Breakdown Schema
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recall_and_debug_search_exact_parity_and_ui_breakdown(tmp_path: Path) -> None:
    settings, owner = _make_store(tmp_path)
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)

    nb_id = owner.add_notebook_entry(
        section="pinned_contract",
        title="DX4600 端口规范",
        content="DX4600 客户端 API 监听 IPv4 12150 端口，Inspector 监听 12151 端口。",
        tags=("dx4600", "port"),
        pinned=True,
        created_at=BASE_TS - 3 * DAY,
    )["entry"]["id"]
    owner.update_notebook_vector(nb_id, emb.embed_sync("DX4600 12150 12151 端口"))

    owner.record_fact(
        fact_id="fact_p1",
        source="antigravity_mac",
        topic="DX4600 记忆中枢",
        text="绿联 DX4600 运行 hakimi-memory 容器，暴露 12150 与 12151 端口。",
        category="infra",
        tags=("dx4600",),
        entities=("DX4600", "hakimi-memory"),
        embedding=emb.embed_sync("DX4600 绿联 12150 12151 hakimi-memory"),
        now=BASE_TS - DAY,
        heat_override=4,
    )
    owner.record_fact(
        fact_id="fact_p2",
        source="antigravity_mac",
        topic="Headscale 直连规则",
        text="外出访问 DX4600 时优先走 Headscale WireGuard 100.64 网格直连。",
        category="network",
        tags=("network",),
        entities=("DX4600", "Headscale"),
        links=({"dst_id": "fact_p1", "relation": "connects", "weight": 1.2},),
        embedding=emb.embed_sync("Headscale WireGuard 100.64 网格直连"),
        now=BASE_TS - 2 * DAY,
        heat_override=3,
    )
    owner.ingest_event(
        event_id="ev_p1",
        dedupe_key="ev-p1",
        source_client="antigravity_mac",
        tag="dx4600",
        user_text="确认 DX4600 的 12150 端口配置完成。",
        assistant_text="已确认 12150 和 12151 均已就绪。",
        timestamp_utc=BASE_TS - 1200,
        embedding=emb.embed_sync("DX4600 12150 12151"),
    )

    retriever = HybridRetriever(settings, owner, embedder=emb)
    for query in ("DX4600 12150 端口", "记忆中枢容器部署在哪个端口"):
        rec = await retriever.recall(query, limit=5, expand_hops=1, now=BASE_TS)
        dbg = await retriever.debug_search(
            query, top_k=5, enable_graph=True, expand_hops=1, now=BASE_TS
        )

        rec_sig = [
            (
                it["id"],
                it["layer"],
                it["score"],
                it["via_hop"],
                it["lexical_score"],
                it["vector_score"],
            )
            for it in rec["items"]
        ]
        dbg_sig = [
            (
                r["id"],
                r["layer"],
                r["score"],
                r["via_hop"],
                r["score_breakdown"]["lexical_score"],
                r["score_breakdown"]["vec_sim"],
            )
            for r in dbg["results"]
        ]
        assert rec_sig == dbg_sig, (
            f"Parity mismatch on {query!r}:\nrecall={rec_sig}\ndebug={dbg_sig}"
        )

        # Confirm full Inspector UI views_debugger_benchmark.js breakdown contract
        required_keys = {
            "fts_rank",
            "fts_rrf",
            "vec_rank",
            "vec_rrf",
            "vec_sim",
            "used_semantic",
            "lexical_score",
            "base_hybrid",
            "rrf_boost",
            "graph_boost",
            "graph_paths",
            "recency_decay",
            "age_days",
            "heat",
            "heat_factor",
            "layer_weight",
            "raw_rrf",
            "mmr_penalty",
            "final_score",
        }
        for r in dbg["results"]:
            assert required_keys <= set(r["score_breakdown"].keys())
