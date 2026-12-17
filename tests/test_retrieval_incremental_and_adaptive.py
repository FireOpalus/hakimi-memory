"""Tests for incremental Layer-0 event snapshot caching and adaptive raw-events fallback."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.retrieval import HybridRetriever
from hakimi_memory.storage.agy_index import AgyIndex, import_origins
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, pack_semantic_vector, semantic_blob_to_numpy

from .conftest import OWNER_TOKEN, auth_header

NOW = 1_805_000_000.0
DAY = 86_400.0


def _sim_vec(similarity: float, orth_axis: int, *, dim: int = 64) -> bytes:
    """Unit vector with exact cosine `similarity` along axis 0 and orthogonal component."""
    arr = np.zeros(dim, dtype=np.float32)
    arr[0] = similarity
    arr[orth_axis] = math.sqrt(max(0.0, 1.0 - similarity * similarity))
    return pack_semantic_vector(arr.tolist())


def _axis_vec(axis: int, *, dim: int = 64) -> bytes:
    arr = np.zeros(dim, dtype=np.float32)
    arr[axis] = 1.0
    return pack_semantic_vector(arr.tolist())


def _aligned_vec(base_blob: bytes, similarity: float, orth_slot: int) -> bytes:
    """Unit vector with exact cosine `similarity` to `base_blob` and orthogonal residual."""
    u = semantic_blob_to_numpy(base_blob)
    assert u is not None
    dim = int(u.shape[0])
    e = np.zeros(dim, dtype=np.float32)
    e[(orth_slot + 1) % dim] = 1.0
    orth = e - float(np.dot(e, u)) * u
    norm = float(np.linalg.norm(orth))
    if norm < 1e-5:
        e = np.zeros(dim, dtype=np.float32)
        e[(orth_slot + 2) % dim] = 1.0
        orth = e - float(np.dot(e, u)) * u
        norm = float(np.linalg.norm(orth))
    orth = orth / norm
    vec = similarity * u + math.sqrt(max(0.0, 1.0 - similarity * similarity)) * orth
    return pack_semantic_vector(vec.tolist())


class _CountingQueryEmbedder:
    def __init__(self, *, dim: int = 64) -> None:
        self.dim = dim
        self.calls = 0

    async def embed_one(
        self, query: str, *, task_type: str = "RETRIEVAL_QUERY", **_kw: Any
    ) -> bytes:
        assert query and task_type == "RETRIEVAL_QUERY"
        self.calls += 1
        return _axis_vec(0, dim=self.dim)

    async def close(self) -> None:
        return None


def _spy_vault_opens(vault: Vault, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Record every `vault.open` call bucketed by context category."""
    seen: dict[str, list[str]] = {"event_payload": [], "event_vector": [], "other": []}
    orig_open = vault.open

    def _wrapped(context: str, blob: bytes) -> Any:
        if context.startswith("owner:event:"):
            seen["event_payload"].append(context)
        elif context.startswith("owner:event_vec:"):
            seen["event_vector"].append(context)
        else:
            seen["other"].append(context)
        return orig_open(context, blob)

    monkeypatch.setattr(vault, "open", _wrapped)
    return seen


def _make_owner(
    tmp_path: Path,
    *,
    subdir: str = "data",
    dim: int = 64,
    vault_key: str | None = None,
) -> tuple[Settings, OwnerStore, str]:
    key = vault_key or Vault.generate_key()
    s = Settings(
        memory_data_dir=tmp_path / subdir,
        memory_encryption_key=key,
        token_antigravity_mac=OWNER_TOKEN,
        embedding_dim=dim,
        background_workers_enabled=False,
        sqlite_durable=False,
        recall_event_slots=0,
    )
    owner = OwnerStore(s, Vault(key), clock=lambda: NOW)
    owner.initialize()
    return s, owner, key


def _overwrite_db_inplace(src_db: Path, dst_db: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{dst_db}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    orig_ino = dst_db.stat().st_ino
    shutil.copyfile(src_db, dst_db)
    assert dst_db.stat().st_ino == orig_ino


def _unlink_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        if target.exists():
            target.unlink()


# ---------------------------------------------------------------------------
# Part A: Incremental Layer-0 Event Cache Across invalidate()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("use_agy", [False, True])
async def test_zero_event_redecryptions_across_fact_notebook_note_mutations_and_invalidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_agy: bool,
) -> None:
    s, owner, _ = _make_owner(tmp_path, subdir=f"data_{use_agy}")
    emb = _CountingQueryEmbedder(dim=64)

    # Seed 6 Layer-0 events: multi-turn AGY thread (with secret to verify masked excerpt reuse),
    # a long head+tail turn, and non-AGY turns with both semantic and legacy hash vectors.
    for idx in range(4):
        owner.ingest_event(
            event_id=f"ev_thread_{idx}",
            dedupe_key=f"dk-thread-{idx}",
            source_client="antigravity_mac",
            conversation_id="conv-alpha",
            tag="infra",
            user_text=(
                f"检查 HeliosCache 第 {idx} 阶段状态，鉴权 {OWNER_TOKEN}"
                if idx != 2
                else "HeliosCache 写入放大系数成功降到 1.12 倍"
            ),
            assistant_text=f"阶段 {idx} 校验完成。",
            timestamp_utc=NOW - 600 + idx * 10,
            metadata={
                "user_step": idx * 4,
                "assistant_step": idx * 4 + 1,
                **({"previous_user_step": (idx - 1) * 4} if idx > 0 else {}),
            },
            embedding=_sim_vec(0.82 - 0.03 * idx, idx + 1) if idx % 2 == 0 else None,
        )
    owner.ingest_event(
        event_id="ev_long",
        dedupe_key="dk-long",
        source_client="tg_private",
        conversation_id="tg-chat",
        tag="perf",
        user_text=("常规日志铺垫内容。" * 200) + "尾段关键结论：QuartzBus 零拷贝延迟仅 0.35ms。",
        assistant_text="已记录 QuartzBus 零拷贝延迟。",
        timestamp_utc=NOW - 300,
        embedding=_sim_vec(0.75, 8),
    )
    owner.ingest_event(
        event_id="ev_legacy",
        dedupe_key="dk-legacy",
        source_client="qq_private",
        conversation_id="qq-chat",
        tag="memo",
        user_text="周末备份磁带校验全部通过",
        assistant_text="收到！",
        timestamp_utc=NOW - 200,
    )

    owner.record_fact(
        fact_id="fact_init",
        source="antigravity_mac",
        topic="HeliosCache 指标",
        text="HeliosCache 写入放大优化进展。",
        entities=["HeliosCache"],
        evidence_event_ids=["ev_thread_2"],
        embedding=_sim_vec(0.88, 10),
        now=NOW - 100,
    )

    agy = AgyIndex(owner) if use_agy else None
    if agy is not None:
        agy.refresh()
    calls = _spy_vault_opens(owner.vault, monkeypatch)
    retriever = HybridRetriever(s, owner, embedder=emb, agy=agy)

    # 1. Cold build decrypts all 6 event payloads once (and 3 semantic event vectors;
    #    legacy hash vectors are stored encrypted too -> all 6 non-null vector_blobs opened once).
    st0 = retriever.snapshot_stats(now=NOW)
    assert st0["by_layer"]["events"] == 6
    assert st0["event_cache"]["payload_decrypts"] == 6
    assert st0["event_cache"]["hits"] == 0
    assert st0["event_cache"]["fts_inserts"] == 6
    assert len(calls["event_payload"]) == 6

    calls["event_payload"].clear()
    calls["event_vector"].clear()

    # 2. Mutate Layer-2 Facts + explicit invalidate() -> 0 event payload or vector decryptions!
    owner.record_fact(
        fact_id="fact_new",
        source="antigravity_mac",
        topic="QuartzBus 架构",
        text="QuartzBus 采用共享内存环形队列实现零拷贝。",
        entities=["QuartzBus"],
        embedding=_sim_vec(0.91, 11),
        now=NOW - 50,
    )
    retriever.invalidate()

    rec_after_fact = await retriever.recall(
        "HeliosCache 写入放大", limit=6, include_raw_evidence=False, now=NOW
    )
    assert rec_after_fact["items"]
    assert calls["event_payload"] == []
    assert calls["event_vector"] == []
    st1 = retriever.snapshot_stats(now=NOW)
    assert st1["event_cache"]["payload_decrypts"] == 0
    assert st1["event_cache"]["vector_decrypts"] == 0
    assert st1["event_cache"]["fts_inserts"] == 0
    assert st1["event_cache"]["hits"] == 6
    assert st1["event_cache"]["total_payload_decrypts"] == 6

    # 3. Mutate Layer-1 Notebook & Notes + explicit invalidate() -> STILL 0 event decryptions!
    nb_id = owner.add_notebook_entry(
        section="pinned_contract",
        title="HeliosCache 运维规范",
        content="生产环境保持 HeliosCache 压缩比监控阈值 < 1.25。",
        tags=["infra"],
        created_at=NOW - 30,
    )["entry"]["id"]
    owner.update_notebook_vector(nb_id, _sim_vec(0.86, 12))
    owner.upsert_note_doc(
        slug="quartz-notes",
        category="code",
        title="QuartzBus 调优笔记",
        content="记录 QuartzBus 零拷贝通道压测参数与 NUMA 绑核策略。",
        tags=["perf"],
        embedding=_sim_vec(0.84, 13),
        created_at=NOW - 20,
    )
    retriever.invalidate()

    for query in ("HeliosCache 写入放大", "QuartzBus 零拷贝延迟", "备份磁带校验"):
        warm_rec = await retriever.recall(query, limit=8, now=NOW)
        warm_dbg = await retriever.debug_search(query, top_k=8, now=NOW)
        assert calls["event_payload"] == []
        assert calls["event_vector"] == []

        # Fresh cold retriever must produce 100% identical outputs & breakdowns!
        cold_agy = AgyIndex(owner) if use_agy else None
        if cold_agy is not None:
            cold_agy.refresh()
        cold = HybridRetriever(s, owner, embedder=_CountingQueryEmbedder(dim=64), agy=cold_agy)
        cold_rec = await cold.recall(query, limit=8, now=NOW)
        cold_dbg = await cold.debug_search(query, top_k=8, now=NOW)

        assert warm_rec["items"] == cold_rec["items"]
        assert warm_dbg["results"] == cold_dbg["results"]
        for it in warm_rec["items"]:
            if "conversation_context" in it:
                assert OWNER_TOKEN not in json.dumps(it["conversation_context"], ensure_ascii=False)
        calls["event_payload"].clear()
        calls["event_vector"].clear()

    st2 = retriever.snapshot_stats(now=NOW)
    assert st2["event_cache"]["total_payload_decrypts"] == 6


@pytest.mark.asyncio
async def test_incremental_event_ingest_decrypts_only_newly_added_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, owner, _ = _make_owner(tmp_path)
    emb = _CountingQueryEmbedder(dim=64)

    for idx in range(5):
        owner.ingest_event(
            event_id=f"ev_base_{idx}",
            dedupe_key=f"base-{idx}",
            source_client="antigravity_mac",
            tag="base",
            user_text=f"基线对话记录第 {idx} 条",
            assistant_text="已归档基线记录。",
            timestamp_utc=NOW - 500 + idx * 20,
            embedding=_sim_vec(0.60, idx + 1),
        )

    retriever = HybridRetriever(s, owner, embedder=emb)
    assert retriever.snapshot_stats(now=NOW)["event_cache"]["payload_decrypts"] == 5

    calls = _spy_vault_opens(owner.vault, monkeypatch)
    owner.ingest_events(
        [
            {
                "event_id": "ev_inc_1",
                "dedupe_key": "inc-1",
                "source_client": "antigravity_mac",
                "tag": "zephyr",
                "user_text": "新增增量事件：ZephyrKernel 调度片调整为 2ms",
                "assistant_text": "已确认 ZephyrKernel 2ms 配置。",
                "timestamp_utc": NOW - 40,
                "embedding": _sim_vec(0.93, 15),
            },
            {
                "event_id": "ev_inc_2",
                "dedupe_key": "inc-2",
                "source_client": "tg_private",
                "tag": "zephyr",
                "user_text": "补充测试 ZephyrKernel 抢占唤醒抖动",
                "assistant_text": "抖动低于 15 微秒。",
                "timestamp_utc": NOW - 20,
                "embedding": _sim_vec(0.87, 16),
            },
        ]
    )
    retriever.invalidate()

    res = await retriever.recall("ZephyrKernel 调度片", limit=5, now=NOW)
    assert [it["id"] for it in res["items"][:2]] == ["ev_inc_1", "ev_inc_2"]
    assert set(calls["event_payload"]) == {"owner:event:ev_inc_1", "owner:event:ev_inc_2"}
    assert set(calls["event_vector"]) == {"owner:event_vec:ev_inc_1", "owner:event_vec:ev_inc_2"}

    ec = retriever.snapshot_stats(now=NOW)["event_cache"]
    assert ec["cached_entries"] == 7
    assert ec["total_payload_decrypts"] == 7

    cold = HybridRetriever(s, owner, embedder=_CountingQueryEmbedder(dim=64))
    assert res["items"] == (await cold.recall("ZephyrKernel 调度片", limit=5, now=NOW))["items"]


@pytest.mark.asyncio
async def test_vector_backfill_archive_state_agy_origins_and_db_reset_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, owner, key = _make_owner(tmp_path)
    s.conversation_summary_turns = 60
    emb = _CountingQueryEmbedder(dim=64)

    # Ingest 3 legacy-conversation AGY turns without semantic vectors initially
    turns_spec = [
        ("ev_bf_0", 0, "提案一：冷光；提案二：琥珀暖光 LED 阵列"),
        ("ev_bf_1", 4, "采用琥珀暖光方案并限制功率"),
        ("ev_bf_2", 8, "验收完成，色温稳定在 3000K"),
    ]
    verbatims: dict[str, str] = {}
    for idx, (eid, _step, user_txt) in enumerate(turns_spec):
        asst_txt = f"答复 {eid}"
        identity = json.dumps(
            ["antigravity", "conv-recovered", f"step:{idx * 4}"],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        dk = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        owner.ingest_event(
            event_id=eid,
            dedupe_key=dk,
            source_client="antigravity_mac",
            conversation_id="legacy_antigravity",
            tag="lighting",
            user_text=user_txt,
            assistant_text=asst_txt,
            timestamp_utc=int(NOW - 300 + idx * 10),
        )
        verbatims[eid] = owner.get_event(eid)["verbatim_sha256"]

    retriever = HybridRetriever(s, owner, embedder=emb)
    st_init = retriever.snapshot_stats(now=NOW)
    assert st_init["semantic_vectors"] == 0
    assert st_init["legacy_vectors"] == 3

    # 1) Backfill semantic vectors on ONLY 2 of the 3 events:
    #    0 retriever payload decryptions, exactly 2 vector decryptions!
    jobs = [j for j in owner.select_backfill_jobs() if j.layer == "events"]
    target_jobs = [j for j in jobs if j.item_id in {"ev_bf_0", "ev_bf_1"}]
    assert len(target_jobs) == 2
    applied = owner.apply_backfill(target_jobs, [_sim_vec(0.94, 3), _sim_vec(0.89, 4)])
    assert applied == 2
    calls = _spy_vault_opens(owner.vault, monkeypatch)
    retriever.invalidate()

    dbg_bf = await retriever.debug_search("琥珀暖光", top_k=5, now=NOW)
    assert calls["event_payload"] == []
    assert set(calls["event_vector"]) == {"owner:event_vec:ev_bf_0", "owner:event_vec:ev_bf_1"}
    assert dbg_bf["snapshot_stats"]["semantic_vectors"] == 2
    assert dbg_bf["snapshot_stats"]["legacy_vectors"] == 1
    by_id = {r["id"]: r for r in dbg_bf["results"]}
    assert by_id["ev_bf_0"]["score_breakdown"]["used_semantic"] is True
    assert by_id["ev_bf_0"]["category"] == "active"
    assert by_id["ev_bf_0"]["score_breakdown"]["heat"] == 2

    # 2) Transition archive_state active -> archived:
    #    0 payload decryptions, 0 vector decryptions, heat drops live from 2 -> 1!
    calls["event_payload"].clear()
    calls["event_vector"].clear()
    owner.save_episode(
        episode_id="ep_light",
        batch_id="batch_light_1",
        period="2026-12-17",
        month="2026-12",
        start_ts=NOW - 400,
        end_ts=NOW - 250,
        overview="展厅琥珀暖光照明验收",
        bullets=("色温 3000K",),
        evidence_event_ids=("ev_bf_0", "ev_bf_1"),
        mark_events_archived=True,
        created_at=NOW - 100,
    )
    retriever.invalidate()

    dbg_arch = await retriever.debug_search("", layers=("events",), top_k=5, now=NOW)
    assert calls["event_payload"] == []
    assert calls["event_vector"] == []
    by_id_arch = {r["id"]: r for r in dbg_arch["results"]}
    assert by_id_arch["ev_bf_0"]["category"] == "archived"
    assert by_id_arch["ev_bf_0"]["score_breakdown"]["heat"] == 1
    assert by_id_arch["ev_bf_2"]["category"] == "active"
    assert by_id_arch["ev_bf_2"]["score_breakdown"]["heat"] == 2

    # 3) Import AGY origins (agy_origins advances without touching events table!):
    #    0 event payload decryptions, while live conversation_context links appear!
    manifest = [
        {
            "source_client": "antigravity_mac",
            "conversation_id": "conv-recovered",
            "timestamp": int(NOW - 300 + idx * 10),
            "verbatim_sha256": verbatims[eid],
            "user_step": step,
            "assistant_step": step + 1,
            "previous_user_step": (idx - 1) * 4 if idx > 0 else -1,
        }
        for idx, (eid, step, _) in enumerate(turns_spec)
    ]
    imp = import_origins(owner, manifest)
    assert imp["added"] == 3
    calls["event_payload"].clear()
    calls["event_vector"].clear()
    retriever.invalidate()

    rec_orig = await retriever.recall("琥珀暖光方案", layers=("events",), limit=5, now=NOW)
    assert calls["event_payload"] == []
    hit_mid = next(it for it in rec_orig["items"] if it["id"] == "ev_bf_1")
    assert [x["id"] for x in hit_mid["conversation_context"]["before"]] == ["ev_bf_0"]
    assert [x["id"] for x in hit_mid["conversation_context"]["after"]] == ["ev_bf_2"]

    # 4) DB reset handling at the EXACT same path — both in-place overwrite (same inode!)
    #    and unlink+recreate (new inode): stale cached events and FTS tokens must vanish!
    _, replacement_owner, _ = _make_owner(tmp_path, subdir="replacement", vault_key=key)
    replacement_owner.ingest_event(
        event_id="ev_bf_0",  # Reuse an old event_id with completely different content!
        dedupe_key="reset-dk-0",
        source_client="antigravity_mac",
        tag="fresh",
        user_text="全新数据库：HyperionVault 密钥轮换演练通过",
        assistant_text="演练完成。",
        timestamp_utc=NOW - 10,
        embedding=_axis_vec(6),
    )
    # Remove WAL/SHM if present and copy in-place onto owner.db_path (preserving POSIX inode!)
    _overwrite_db_inplace(replacement_owner.db_path, owner.db_path)
    retriever.invalidate()

    assert (await retriever.recall("琥珀暖光", limit=5, now=NOW))["items"] == []
    fresh_hits = (await retriever.recall("HyperionVault 密钥轮换", limit=5, now=NOW))["items"]
    assert [it["id"] for it in fresh_hits] == ["ev_bf_0"]
    assert "HyperionVault" in fresh_hits[0]["text"]
    assert retriever.snapshot_stats(now=NOW)["event_cache"]["cached_entries"] == 1

    # Also test unlink + recreate at the same path (new inode)
    _unlink_db_files(owner.db_path)
    owner._initialized = False
    owner.initialize()
    owner.ingest_event(
        event_id="ev_reborn",
        dedupe_key="reborn-1",
        source_client="tg_private",
        tag="reborn",
        user_text="重建空库后的唯一记录：SolsticeEngine 启动成功",
        assistant_text="OK",
        timestamp_utc=NOW - 5,
    )
    retriever.invalidate()

    assert (await retriever.recall("HyperionVault", limit=5, now=NOW))["items"] == []
    reborn_hits = (await retriever.recall("SolsticeEngine", limit=5, now=NOW))["items"]
    assert [it["id"] for it in reborn_hits] == ["ev_reborn"]
    assert retriever.snapshot_stats(now=NOW)["event_cache"]["cached_entries"] == 1


# ---------------------------------------------------------------------------
# Part B: Server-Side Adaptive Raw-Events Fallback (`adaptive_events_fallback`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adaptive_events_fallback_rescues_uncited_turns_with_zero_extra_embed_calls(
    tmp_path: Path,
) -> None:
    s, owner, _ = _make_owner(tmp_path)
    assert s.recall_event_slots == 0
    emb = _CountingQueryEmbedder(dim=64)

    # An older non-matching turn cited by a distilled fact (does NOT match OrionMesh query!)
    owner.ingest_event(
        event_id="ev_unrelated_cited",
        dedupe_key="ev-unrel",
        source_client="antigravity_mac",
        tag="misc",
        user_text="整理上周会议纪要目录结构",
        assistant_text="好的，目录已更新。",
        timestamp_utc=NOW - 2 * DAY,
        embedding=_axis_vec(25),
    )

    # Two uncited raw turns containing exact verbatim numbers not copied into high-level facts!
    owner.ingest_event(
        event_id="ev_raw_uncited_1",
        dedupe_key="ev-raw-1",
        source_client="antigravity_mac",
        tag="orion",
        user_text="OrionMesh 网关压测原始记录：P99 延迟 1.82ms，丢包率 0.00%",
        assistant_text="记录下 OrionMesh 网关 P99 1.82ms 原始指标。",
        timestamp_utc=NOW - 400,
        embedding=_sim_vec(0.76, 18),
    )
    owner.ingest_event(
        event_id="ev_raw_uncited_2",
        dedupe_key="ev-raw-2",
        source_client="tg_private",
        tag="orion",
        user_text="OrionMesh 网关双活切换实测耗时 37ms",
        assistant_text="双活切换 37ms 已确认。",
        timestamp_utc=NOW - 350,
        embedding=_sim_vec(0.73, 19),
    )

    # 8 higher-scoring facts (none citing a query-matching turn) that normally fill all top-8 slots
    for i in range(8):
        owner.record_fact(
            fact_id=f"fact_orion_{i}",
            source="antigravity_mac",
            topic="OrionMesh 网关架构",
            text=f"OrionMesh 网关模块分片与连接池策略条目 {i}。",
            tags=["orion"],
            entities=["OrionMesh"],
            evidence_event_ids=["ev_unrelated_cited"] if i == 0 else [],
            embedding=_sim_vec(0.95 - 0.01 * i, i + 2),
            now=NOW - 100 - i,
        )

    retriever = HybridRetriever(s, owner, embedder=emb)

    # 1. Default recall (adaptive_events_fallback=False): 0 events in top-8, 1 embed_one call.
    base_res = await retriever.recall("OrionMesh 网关", limit=8, now=NOW)
    assert len(base_res["items"]) == 8
    assert all(it["layer"] == "facts" for it in base_res["items"])
    assert emb.calls == 1

    # 2. Adaptive fallback with limit=5 -> reserves min(2, max(1, 5 // 4)) == 1 uncited event,
    #    using ONLY 1 embed_one call total for the query (0 extra embed_one calls!).
    fb5 = await retriever.recall("OrionMesh 网关", limit=5, adaptive_events_fallback=True, now=NOW)
    assert emb.calls == 2
    assert len(fb5["items"]) == 5
    assert [it["layer"] for it in fb5["items"]] == ["facts"] * 4 + ["events"]
    assert fb5["items"][-1]["id"] == "ev_raw_uncited_1"

    # 3. Adaptive fallback with limit=8 -> reserves min(2, max(1, 8 // 4)) == 2 uncited events,
    #    never picking ev_unrelated_cited, with 0 extra embed_one calls and exact debug parity!
    fb8 = await retriever.recall("OrionMesh 网关", limit=8, adaptive_events_fallback=True, now=NOW)
    assert emb.calls == 3
    assert len(fb8["items"]) == 8
    assert [it["id"] for it in fb8["items"] if it["layer"] == "events"] == [
        "ev_raw_uncited_1",
        "ev_raw_uncited_2",
    ]

    dbg8 = await retriever.debug_search(
        "OrionMesh 网关", top_k=8, adaptive_events_fallback=True, now=NOW
    )
    assert emb.calls == 4
    assert [(r["layer"], r["id"], r["score"]) for r in dbg8["results"]] == [
        (it["layer"], it["id"], it["score"]) for it in fb8["items"]
    ]
    assert dbg8["query_analysis"]["toggles"]["adaptive_events_fallback"] is True
    assert dbg8["query_analysis"]["candidate_counts"]["events_added_by_adaptive_fallback"] == 2
    for r in dbg8["results"]:
        if r["layer"] == "events":
            assert r["score_breakdown"]["adaptive_event_fallback"] is True
            assert r["score_breakdown"]["event_reservation"] is True

    # 4. Guard rails: bounded < 5, empty query, single-layer, or excluded events do NOT trigger
    for q, kw in (
        ("OrionMesh 网关", {"limit": 4}),
        ("", {"limit": 8}),
        ("OrionMesh 网关", {"limit": 8, "layers": ["facts"]}),
        ("OrionMesh 网关", {"limit": 8, "layers": ["events"]}),
        ("OrionMesh 网关", {"limit": 8, "layers": ["facts", "notebook"]}),
    ):
        off_items = (await retriever.recall(q, adaptive_events_fallback=False, now=NOW, **kw))[
            "items"
        ]
        on_items = (await retriever.recall(q, adaptive_events_fallback=True, now=NOW, **kw))[
            "items"
        ]
        assert on_items == off_items


@pytest.mark.asyncio
async def test_adaptive_fallback_respects_grounded_fact_citation_low_confidence_and_graph_hops(
    tmp_path: Path,
) -> None:
    # Subcase A: Returned fact cites a query-matching turn & top_score >= 0.55 -> NO fallback!
    s, owner, _ = _make_owner(tmp_path, subdir="grounded")
    emb = _CountingQueryEmbedder(dim=64)

    owner.ingest_event(
        event_id="ev_cited_match",
        dedupe_key="ev-cited-match",
        source_client="antigravity_mac",
        tag="kronos",
        user_text="KronosScheduler 批处理窗口锁定在凌晨三点",
        assistant_text="已锁定凌晨三点。",
        timestamp_utc=NOW - 300,
        embedding=_sim_vec(0.74, 14),
    )
    owner.ingest_event(
        event_id="ev_other_uncited",
        dedupe_key="ev-other-uncited",
        source_client="antigravity_mac",
        tag="kronos",
        user_text="KronosScheduler 监控告警静默期十分钟",
        assistant_text="已配置。",
        timestamp_utc=NOW - 280,
        embedding=_sim_vec(0.70, 15),
    )
    for i in range(5):
        owner.record_fact(
            fact_id=f"fact_kr_{i}",
            source="antigravity_mac",
            topic="KronosScheduler 规则",
            text=f"KronosScheduler 调度配置事实 {i}",
            entities=["KronosScheduler"],
            evidence_event_ids=["ev_cited_match"] if i == 2 else [],
            embedding=_sim_vec(0.92 - 0.02 * i, i + 2),
            now=NOW - 100 - i,
        )

    retriever = HybridRetriever(s, owner, embedder=emb)
    grounded_res = await retriever.debug_search(
        "KronosScheduler", top_k=5, adaptive_events_fallback=True, now=NOW
    )
    assert all(r["layer"] == "facts" for r in grounded_res["results"])
    assert (
        grounded_res["query_analysis"]["candidate_counts"]["events_added_by_adaptive_fallback"] == 0
    )

    # Subcase B: Low confidence (top calibrated score < 0.55) with < 2 events present ->
    # triggers fallback EVEN IF a weak fact cited an event, rescuing uncited raw turns!
    s_low, owner_low, _ = _make_owner(tmp_path, subdir="low_conf")
    owner_low.ingest_event(
        event_id="ev_low_cited",
        dedupe_key="low-cited",
        source_client="antigravity_mac",
        tag="misc",
        user_text="偶发记录 alpha",
        assistant_text="ok",
        timestamp_utc=NOW - 45 * DAY,
        embedding=_sim_vec(0.36, 10),
    )
    owner_low.ingest_event(
        event_id="ev_low_uncited",
        dedupe_key="low-uncited",
        source_client="antigravity_mac",
        tag="misc",
        user_text="偶发记录 beta 原始线索",
        assistant_text="ok",
        timestamp_utc=NOW - 45 * DAY,
        embedding=_sim_vec(0.39, 11),
    )
    for i in range(5):
        owner_low.record_fact(
            fact_id=f"fact_low_{i}",
            # log/recap prior (0.94) + old timestamp keeps calibrated score < 0.55
            source="minecraft",
            category="turn_recap",
            topic="无关主题",
            text=f"低置信语义近似记录 {i}",
            evidence_event_ids=["ev_low_cited"] if i == 0 else [],
            embedding=_sim_vec(0.49 - 0.01 * i, i + 2),
            now=NOW - 30 * DAY - i,
            heat_override=2,
        )

    low_retriever = HybridRetriever(s_low, owner_low, embedder=_CountingQueryEmbedder(dim=64))
    low_off = await low_retriever.debug_search(
        "完全不同措辞的模糊追问", top_k=5, enable_fts=True, adaptive_events_fallback=False, now=NOW
    )
    assert all(r["layer"] == "facts" for r in low_off["results"])
    low_dbg = await low_retriever.debug_search(
        "完全不同措辞的模糊追问", top_k=5, enable_fts=True, adaptive_events_fallback=True, now=NOW
    )
    assert low_dbg["results"][0]["score"] < 0.55
    rescued_ids = [r["id"] for r in low_dbg["results"] if r["layer"] == "events"]
    assert rescued_ids == ["ev_low_uncited"]

    # Subcase C: Pure 1-hop graph neighbor protection at the cutoff!
    s_gr, owner_gr, _ = _make_owner(tmp_path, subdir="graph_guard")
    for i in range(4):
        owner_gr.record_fact(
            fact_id=f"fact_direct_{i}",
            source="antigravity_mac",
            topic="AegisDB 核心架构",
            text=f"AegisDB 直接命中事实 {i}",
            entities=["AegisMesh"] if i == 0 else [],
            embedding=_sim_vec(0.95 - 0.01 * i, i + 2),
            now=NOW - 50 - i,
            heat_override=4,
        )
    # Pure 1-hop graph neighbor (0 lexical & 0 vector overlap with query, via_hop == 1)
    owner_gr.record_fact(
        fact_id="fact_pure_hop",
        source="antigravity_mac",
        topic="异地冷备电源柜",
        text="双路市电冗余自动切换。",
        entities=["AegisMesh"],
        links=[{"dst_id": "fact_direct_0", "relation": "powers", "weight": 1.3}],
        embedding=_axis_vec(28),
        now=NOW - 60,
        heat_override=3,
    )
    # Weak uncited event (score ~0.43 < pure 1-hop ~0.82) MUST NOT displace fact_pure_hop!
    owner_gr.ingest_event(
        event_id="ev_weak_raw",
        dedupe_key="weak-raw",
        source_client="tg_private",
        tag="chat",
        user_text="顺带提一句闲聊背景",
        assistant_text="收到",
        timestamp_utc=NOW - 20 * DAY,
        embedding=_sim_vec(0.40, 20),
    )
    gr_retriever = HybridRetriever(s_gr, owner_gr, embedder=_CountingQueryEmbedder(dim=64))
    gr_res = await gr_retriever.recall(
        "AegisDB 核心架构", limit=5, expand_hops=1, adaptive_events_fallback=True, now=NOW
    )
    hop_item = next((it for it in gr_res["items"] if it["id"] == "fact_pure_hop"), None)
    assert hop_item is not None and hop_item["via_hop"] == 1
    assert all(it["layer"] == "facts" for it in gr_res["items"])


def test_adaptive_events_fallback_rest_v1_recall_and_mcp_memory_recall(
    service: MemoryService,
    client: TestClient,
) -> None:
    assert service.s.recall_event_slots == 0
    owner = service.owner
    emb = service.embedder  # FakeEmbedder from conftest
    q_blob = emb._vec("vortexbridge timeout")
    live_now = time.time()

    # Uncited raw events with exact original words + 8 distinct facts (pairwise sim < MMR threshold)
    owner.ingest_event(
        event_id="ev_mcp_uncited_1",
        dedupe_key="mcp-uncited-1",
        source_client="antigravity_mac",
        tag="vortex",
        user_text="vortexbridge handshake timeout tuned to 450ms exact",
        assistant_text="Confirmed vortexbridge 450ms.",
        timestamp_utc=live_now - 300,
        embedding=_aligned_vec(q_blob, 0.72, 18),
    )
    owner.ingest_event(
        event_id="ev_mcp_uncited_2",
        dedupe_key="mcp-uncited-2",
        source_client="tg_private",
        tag="vortex",
        user_text="vortexbridge retry jitter cap set to 60ms",
        assistant_text="Noted 60ms.",
        timestamp_utc=live_now - 260,
        embedding=_aligned_vec(q_blob, 0.69, 19),
    )
    for i in range(8):
        owner.record_fact(
            fact_id=f"fact_vortex_{i}",
            source="antigravity_mac",
            topic="vortexbridge timeout",
            text=f"vortexbridge timeout architecture note {i}",
            tags=["vortex"],
            entities=["VortexBridge"],
            evidence_event_ids=[],
            embedding=_aligned_vec(q_blob, 0.90 - 0.01 * i, i + 1),
            now=live_now - 100 + i,
            heat_override=5,
        )

    headers = auth_header(OWNER_TOKEN)
    emb.calls.clear()

    # 1. REST POST /v1/recall defaults adaptive_events_fallback=False
    r_rest_default = client.post(
        "/v1/recall",
        headers=headers,
        json={"query": "vortexbridge timeout", "limit": 8, "now": live_now},
    )
    r_rest_default.raise_for_status()
    rest_default_items = r_rest_default.json()["items"]
    assert len(rest_default_items) == 8
    assert all(it["layer"] == "facts" for it in rest_default_items)
    assert len(emb.calls) == 1

    # 2. REST POST /v1/recall with adaptive_events_fallback=True rescues uncited turns (1 embed!)
    r_rest_fb = client.post(
        "/v1/recall",
        headers=headers,
        json={
            "query": "vortexbridge timeout",
            "limit": 8,
            "adaptive_events_fallback": True,
            "now": live_now,
        },
    )
    r_rest_fb.raise_for_status()
    rest_fb_items = r_rest_fb.json()["items"]
    assert len(emb.calls) == 2
    assert {it["id"] for it in rest_fb_items if it["layer"] == "events"} == {
        "ev_mcp_uncited_1",
        "ev_mcp_uncited_2",
    }

    # 3. MCP tools/list advertises adaptive_events_fallback with default=True
    r_tools = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}},
    ).json()
    recall_schema = next(
        t["inputSchema"] for t in r_tools["result"]["tools"] if t["name"] == "memory_recall"
    )
    assert recall_schema["properties"]["adaptive_events_fallback"] == {
        "type": "boolean",
        "default": True,
    }

    # 4. MCP tools/call memory_recall defaults adaptive_events_fallback=True (0 extra embed_one!)
    r_mcp_default = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "memory_recall",
                "arguments": {"query": "vortexbridge timeout", "top_k": 8},
            },
        },
    ).json()
    assert r_mcp_default["result"]["isError"] is False
    assert len(emb.calls) == 3
    mcp_items = json.loads(r_mcp_default["result"]["content"][0]["text"])["items"]
    assert {it["id"] for it in mcp_items if it["layer"] == "events"} == {
        "ev_mcp_uncited_1",
        "ev_mcp_uncited_2",
    }

    # 5. MCP tools/call memory_recall can explicitly opt out with adaptive_events_fallback=False
    r_mcp_off = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "memory_recall",
                "arguments": {
                    "query": "vortexbridge timeout",
                    "top_k": 8,
                    "adaptive_events_fallback": False,
                },
            },
        },
    ).json()
    assert r_mcp_off["result"]["isError"] is False
    assert len(emb.calls) == 4
    mcp_off_items = json.loads(r_mcp_off["result"]["content"][0]["text"])["items"]
    assert all(it["layer"] == "facts" for it in mcp_off_items)
