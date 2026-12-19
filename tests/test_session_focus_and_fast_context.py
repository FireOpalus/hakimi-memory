"""Tests for single-RTT SessionStart, sub-timeout fallback, focus, timeline & triage APIs."""

from __future__ import annotations

import asyncio
import base64
import gc
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from hakimi_memory.api.mcp_server import MCP_TOOLS
from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.retrieval import HybridRetriever
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import (
    Vault,
    is_semantic_blob,
    pack_semantic_vector,
)

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    SESSION_TOKEN,
    WORLD_TOKEN,
    auth_header,
)

NOW = 1_806_000_000.0


def _sim_vec(similarity: float, orth_axis: int, *, dim: int = 64) -> bytes:
    arr = np.zeros(dim, dtype=np.float32)
    arr[0] = similarity
    arr[orth_axis % dim] = math.sqrt(max(0.0, 1.0 - similarity * similarity))
    return pack_semantic_vector(arr.tolist())


def _axis_vec(axis: int, *, dim: int = 64) -> bytes:
    arr = np.zeros(dim, dtype=np.float32)
    arr[axis % dim] = 1.0
    return pack_semantic_vector(arr.tolist())


def _make_owner(
    tmp_path: Path, *, subdir: str = "owner_data", dim: int = 64
) -> tuple[Settings, OwnerStore]:
    key = Vault.generate_key()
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
    return s, owner


class _ForbiddenEmbedder:
    async def embed_one(self, *args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("embed_one must NOT be called when enable_vector=False")


class _SlowEmbedder:
    def __init__(self, delay_s: float = 0.18, *, dim: int = 64) -> None:
        self.delay_s = delay_s
        self.dim = dim
        self.calls = 0
        self.cache_hits = 0
        self.completed = 0
        self.cancelled = 0
        self._cache: dict[tuple[str, str], bytes] = {}

    async def embed_one(
        self, text: str, *, task_type: str = "RETRIEVAL_QUERY", **_kw: Any
    ) -> bytes:
        self.calls += 1
        key = (task_type, text)
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        try:
            await asyncio.sleep(self.delay_s)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        vec = _axis_vec(0, dim=self.dim)
        self._cache[key] = vec
        self.completed += 1
        return vec


class _SlowFailingEmbedder:
    def __init__(self, delay_s: float = 0.12) -> None:
        self.delay_s = delay_s
        self.calls = 0
        self.raised = 0
        self.cancelled = 0

    async def embed_one(
        self, text: str, *, task_type: str = "RETRIEVAL_QUERY", **_kw: Any
    ) -> bytes:
        self.calls += 1
        try:
            await asyncio.sleep(self.delay_s)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.raised += 1
        raise ConnectionError("DX4600 late Vertex TLS reset after sub-timeout")


class _FailingEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    async def embed_one(
        self, text: str, *, task_type: str = "RETRIEVAL_QUERY", **_kw: Any
    ) -> bytes:
        self.calls += 1
        raise ConnectionError("DX4600 cold TLS proxy reset")


class _FastAxisEmbedder:
    def __init__(self, *, dim: int = 64) -> None:
        self.dim = dim
        self.calls = 0

    async def embed_one(
        self, text: str, *, task_type: str = "RETRIEVAL_QUERY", **_kw: Any
    ) -> bytes:
        self.calls += 1
        return _axis_vec(0, dim=self.dim)


@pytest.mark.asyncio
async def test_recall_enable_vector_false_skips_embedder_and_preserves_fts_and_graph(
    tmp_path: Path,
) -> None:
    s, owner = _make_owner(tmp_path)
    owner.ingest_event(
        event_id="ev_fts_1",
        dedupe_key="dk-fts-1",
        source_client="antigravity_mac",
        conversation_id="conv-fts",
        tag="storage",
        user_text="排查 NebulaRaft 心跳超时与日志复制抖动",
        assistant_text="已定位 NebulaRaft 心跳参数为 150ms。",
        timestamp_utc=NOW - 120,
        embedding=_sim_vec(0.90, 2),
    )
    owner.record_fact(
        fact_id="fact_seed",
        source="antigravity_mac",
        topic="NebulaRaft 仲裁",
        text="NebulaRaft 使用三节点仲裁队列。",
        entities=["NebulaRaft"],
        embedding=_sim_vec(0.92, 3),
        now=NOW - 80,
    )
    owner.record_fact(
        fact_id="fact_hop",
        source="antigravity_mac",
        topic="异地容灾机柜",
        text="配备双路 UPS 电源保护。",
        entities=["NebulaRaft"],
        embedding=_axis_vec(19),
        now=NOW - 60,
    )

    retriever = HybridRetriever(s, owner, embedder=_ForbiddenEmbedder())
    res = await retriever.recall(
        "NebulaRaft 心跳",
        limit=8,
        enable_vector=False,
        expand_hops=1,
        query_vector=_axis_vec(0),
        now=NOW,
    )
    assert res["used_semantic_vector"] is False
    ids = [it["id"] for it in res["items"]]
    assert "ev_fts_1" in ids
    assert "fact_seed" in ids
    assert "fact_hop" in ids
    assert all(it["vector_score"] == 0.0 for it in res["items"])


def test_single_rtt_session_context_recent_archive_state_all_and_active_count(
    service: MemoryService,
    client: TestClient,
) -> None:
    owner = service.owner
    now = time.time()
    owner.add_notebook_entry(
        section="pinned_contract",
        title="核心契约",
        content="保持单次 RTT SessionStart 高速注入。",
    )
    # Ingest 3 older turns and archive 2 of them via save_episode
    for idx in range(3):
        owner.ingest_event(
            event_id=f"ev_hist_{idx}",
            dedupe_key=f"hist-{idx}",
            source_client="antigravity_mac",
            conversation_id="conv-main",
            tag="arch",
            user_text=f"历史回合 {idx} <script>alert(1)</script> " + ("铺垫文本" * 180),
            assistant_text=f"历史答复 {idx} " + ("详细结论" * 220),
            timestamp_utc=now - 500 + idx * 20,
        )
    owner.save_episode(
        episode_id="ep_hist_1",
        batch_id="batch_hist_1",
        period="2026-12-17",
        month="2026-12",
        start_ts=now - 600,
        end_ts=now - 470,
        overview="归档前两轮历史记录",
        bullets=("完成前两轮归档",),
        evidence_event_ids=("ev_hist_0", "ev_hist_1"),
        mark_events_archived=True,
        created_at=now - 400,
    )
    # Ingest 1 fresh active turn -> total events = 4 (2 archived, 2 active)
    owner.ingest_event(
        event_id="ev_active_new",
        dedupe_key="active-new",
        source_client="tg_private",
        conversation_id="tg-1",
        tag="sync",
        user_text="最新活跃提问",
        assistant_text="最新活跃回答",
        timestamp_utc=now - 30,
    )

    hdr = auth_header(OWNER_TOKEN)

    # 1. Default recent_archive_state="active": returns only the 2 active turns
    res_active = client.get("/v1/session-context?recent_limit=20", headers=hdr)
    assert res_active.status_code == 200
    body_active = res_active.json()
    assert body_active["total_active"] == 2
    assert [e["id"] for e in body_active["recent"]] == ["ev_hist_2", "ev_active_new"]

    # 2. Single-RTT recent_archive_state="all" with tight max_chars=3000:
    #    JSON `recent` delivers ALL 4 turns (archived + active) in 1 HTTP call,
    #    `total_active` STILL reports 2 (active backlog), and `rendered_context` <= 3000 chars!
    res_all = client.get(
        "/v1/session-context?recent_limit=20&recent_archive_state=all&max_chars=3000",
        headers=hdr,
    )
    assert res_all.status_code == 200
    body_all = res_all.json()
    assert body_all["total_active"] == 2
    assert body_all["omitted"] == 0
    assert [e["id"] for e in body_all["recent"]] == [
        "ev_hist_0",
        "ev_hist_1",
        "ev_hist_2",
        "ev_active_new",
    ]
    assert [e["archive_state"] for e in body_all["recent"]] == [
        "archived",
        "archived",
        "active",
        "active",
    ]
    assert len(body_all["rendered_context"]) <= 3000
    assert "<script>" not in body_all["rendered_context"]

    # 3. Invalid recent_archive_state rejected with 422
    bad = client.get("/v1/session-context?recent_archive_state=invalid", headers=hdr)
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_session_context_sub_timeout_embedding_fallback_and_hybrid_semantic(
    tmp_path: Path,
) -> None:
    s, owner = _make_owner(tmp_path)
    # Seed 6 distilled facts + 1 uncited raw event matching "ChronoGate"
    owner.ingest_event(
        event_id="ev_chrono_raw",
        dedupe_key="chrono-raw",
        source_client="antigravity_mac",
        conversation_id="conv-chrono",
        tag="gateway",
        user_text="ChronoGate 代理握手实测耗时 41ms",
        assistant_text="已记录 ChronoGate 41ms 基线。",
        timestamp_utc=NOW - 100,
        embedding=_sim_vec(0.75, 8),
    )
    for idx in range(5):
        owner.record_fact(
            fact_id=f"fact_chrono_{idx}",
            source="antigravity_mac",
            topic="ChronoGate 路由策略",
            text=f"ChronoGate 路由子规则 {idx}",
            entities=["ChronoGate"],
            embedding=_sim_vec(0.93 - 0.01 * idx, idx + 1),
            now=NOW - 60 + idx,
        )
    # 1-Hop entity neighbor with zero lexical overlap to verify graph still runs in fast fallback!
    owner.record_fact(
        fact_id="fact_chrono_hop",
        source="antigravity_mac",
        topic="边缘节点证书轮换",
        text="每三十天自动签发 mTLS 证书。",
        entities=["ChronoGate"],
        embedding=_axis_vec(21),
        now=NOW - 40,
    )

    # A) Default 850ms budget allows a slower (~600ms) embedding to succeed with hybrid_semantic
    assert s.session_context_embed_timeout_ms == 850
    slow_ok_emb = _SlowEmbedder(delay_s=0.60, dim=64)
    r_default = HybridRetriever(s, owner, embedder=slow_ok_emb)
    ctx_sem = await r_default.build_session_context(
        query="ChronoGate 路由",
        now=NOW,
    )
    assert ctx_sem["recall_mode"] == "hybrid_semantic"
    assert slow_ok_emb.calls == 1
    assert slow_ok_emb.completed == 1
    assert slow_ok_emb.cancelled == 0
    assert any(f["id"].startswith("fact_chrono_") for f in ctx_sem["recalled_facts"])
    assert [e["id"] for e in ctx_sem["recalled_events"]] == ["ev_chrono_raw"]
    assert '"recall_mode": "hybrid_semantic"' in ctx_sem["rendered_context"]

    # B) Sub-timeout fast fallback (180ms > 60ms timeout) returns lexical_fast_fallback quickly
    #    WITHOUT cancelling the shielded task; after background completion, a second call hits
    #    the warm query cache and succeeds with hybrid_semantic.
    slow_emb = _SlowEmbedder(delay_s=0.18, dim=64)
    r_slow = HybridRetriever(s, owner, embedder=slow_emb)
    t0 = time.perf_counter()
    ctx_timeout = await r_slow.build_session_context(
        query="ChronoGate 路由",
        query_embed_timeout_ms=60,
        now=NOW,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 240.0
    assert slow_emb.calls == 1
    assert slow_emb.cancelled == 0
    assert slow_emb.completed == 0
    assert ctx_timeout["recall_mode"] == "lexical_fast_fallback"
    assert ctx_timeout["recalled_facts"]
    assert [e["id"] for e in ctx_timeout["recalled_events"]] == ["ev_chrono_raw"]
    assert '"recall_mode": "lexical_fast_fallback"' in ctx_timeout["rendered_context"]

    await asyncio.sleep(0.22)
    assert slow_emb.cancelled == 0
    assert slow_emb.completed == 1
    assert not r_slow._bg_embed_tasks

    ctx_warm = await r_slow.build_session_context(
        query="ChronoGate 路由",
        query_embed_timeout_ms=60,
        now=NOW,
    )
    assert ctx_warm["recall_mode"] == "hybrid_semantic"
    assert slow_emb.calls == 2
    assert slow_emb.cache_hits == 1
    assert any(f["id"].startswith("fact_chrono_") for f in ctx_warm["recalled_facts"])

    # C) Raising embedder -> immediate lexical_fast_fallback
    fail_emb = _FailingEmbedder()
    r_fail = HybridRetriever(s, owner, embedder=fail_emb)
    ctx_err = await r_fail.build_session_context(
        query="ChronoGate 路由",
        query_embed_timeout_ms=850,
        now=NOW,
    )
    assert fail_emb.calls == 1
    assert ctx_err["recall_mode"] == "lexical_fast_fallback"
    assert ctx_err["recalled_facts"]

    # D) Slow embedder raising AFTER query_embed_timeout_ms=50 expires must not emit
    #    unhandled asyncio task exception warnings.
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))
    try:
        late_fail_emb = _SlowFailingEmbedder(delay_s=0.12)
        r_late = HybridRetriever(s, owner, embedder=late_fail_emb)
        t_late = time.perf_counter()
        ctx_late = await r_late.build_session_context(
            query="ChronoGate 路由",
            query_embed_timeout_ms=50,
            now=NOW,
        )
        assert (time.perf_counter() - t_late) * 1000.0 < 200.0
        assert ctx_late["recall_mode"] == "lexical_fast_fallback"
        assert late_fail_emb.raised == 0

        await asyncio.sleep(0.18)
        gc.collect()
        await asyncio.sleep(0)
        assert late_fail_emb.calls == 1
        assert late_fail_emb.cancelled == 0
        assert late_fail_emb.raised == 1
        assert not r_late._bg_embed_tasks
        assert loop_errors == []
    finally:
        loop.set_exception_handler(prev_handler)

    # E) Empty query -> recall_mode == "none"
    fast_emb = _FastAxisEmbedder(dim=64)
    r_fast = HybridRetriever(s, owner, embedder=fast_emb)
    ctx_empty = await r_fast.build_session_context(query=None, now=NOW)
    assert ctx_empty["recall_mode"] == "none"


def test_session_context_route_uses_settings_embed_timeout_and_allows_override(
    service: MemoryService,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_timeouts: list[int] = []
    orig_build = service.retriever.build_session_context

    async def _spy_build(**kwargs: Any) -> dict[str, Any]:
        seen_timeouts.append(int(kwargs["query_embed_timeout_ms"]))
        return await orig_build(**kwargs)

    monkeypatch.setattr(service.retriever, "build_session_context", _spy_build)
    hdr = auth_header(OWNER_TOKEN)

    # Default from Settings (850ms) when query_embed_timeout_ms is omitted
    r_default = client.get("/v1/session-context", headers=hdr)
    assert r_default.status_code == 200
    assert seen_timeouts[-1] == 850

    # Custom HAKIMI_SESSION_CONTEXT_EMBED_TIMEOUT_MS setting honored when param omitted
    monkeypatch.setattr(service.s, "session_context_embed_timeout_ms", 1200)
    r_cfg = client.get("/v1/session-context", headers=hdr)
    assert r_cfg.status_code == 200
    assert seen_timeouts[-1] == 1200

    # Explicit query param overrides setting
    r_override = client.get("/v1/session-context?query_embed_timeout_ms=320", headers=hdr)
    assert r_override.status_code == 200
    assert seen_timeouts[-1] == 320

    # Env var HAKIMI_SESSION_CONTEXT_EMBED_TIMEOUT_MS binds to Settings
    monkeypatch.setenv("HAKIMI_SESSION_CONTEXT_EMBED_TIMEOUT_MS", "950")
    assert Settings(_env_file=None).session_context_embed_timeout_ms == 950

    # Bounds [50, 5000] enforced
    assert (
        client.get("/v1/session-context?query_embed_timeout_ms=49", headers=hdr).status_code == 422
    )
    assert (
        client.get("/v1/session-context?query_embed_timeout_ms=5001", headers=hdr).status_code
        == 422
    )


@pytest.mark.asyncio
async def test_latest_focus_thread_grouping_reply_collapsing_and_rest_endpoint(
    service: MemoryService,
    client: TestClient,
) -> None:
    owner = service.owner
    base_ts = time.time() - 600.0

    # Thread 1 (older): AGY thesis thread with a secret & long dialogue to verify masking + caps
    for i in range(3):
        owner.ingest_event(
            event_id=f"ev_thesis_{i}",
            dedupe_key=f"thesis-{i}",
            source_client="antigravity_mac",
            conversation_id="conv-thesis",
            tag="thesis",
            user_text=f"论文第 {i} 节修改，密钥 {OWNER_TOKEN} " + ("补充背景说明" * 60),
            assistant_text=f"第 {i} 节润色完毕 " + ("学术段落展开" * 80),
            timestamp_utc=base_ts + i * 10,
            metadata={
                "user_step": i * 4,
                "assistant_step": i * 4 + 1,
                **({"previous_user_step": (i - 1) * 4} if i > 0 else {}),
            },
        )

    # Thread 2: Telegram private thread
    for i in range(2):
        owner.ingest_event(
            event_id=f"ev_tg_{i}",
            dedupe_key=f"tg-{i}",
            source_client="tg_private",
            conversation_id="tg-room-42",
            tag="chat",
            user_text=f"Telegram 消息 {i}",
            assistant_text=f"Telegram 回复 {i}",
            timestamp_utc=base_ts + 100 + i * 10,
        )

    # Thread 3: Un-threaded CLI events (empty conversation_id -> fallback by source + tag + date)
    for i in range(2):
        owner.ingest_event(
            event_id=f"ev_hermes_{i}",
            dedupe_key=f"hermes-{i}",
            source_client="hermes",
            conversation_id="",
            local_date="2026-12-17",
            tag="ops",
            user_text=f"Hermes 巡检 {i}",
            assistant_text=f"巡检正常 {i}",
            timestamp_utc=base_ts + 200 + i * 10,
        )

    # Thread 4 (newest & noisy): 12 turns in a /swarm AGY window + regenerated reply on step 44!
    for i in range(12):
        step = i * 4
        owner.ingest_event(
            event_id=f"ev_swarm_{i}",
            dedupe_key=f"swarm-{i}",
            source_client="antigravity_mac",
            conversation_id="conv-noisy-swarm",
            tag="code",
            user_text=f"Swarm worker progress {i}",
            assistant_text=f"Draft reply {i}",
            timestamp_utc=base_ts + 300 + i * 5,
            metadata={
                "user_step": step,
                "assistant_step": step + 1,
                **({"previous_user_step": step - 4} if i > 0 else {}),
            },
        )
    # Regenerated final reply for the SAME logical turn (step 44, referencing ev_swarm_11)
    owner.ingest_event(
        event_id="ev_swarm_11_v2",
        dedupe_key="swarm-11-v2",
        source_client="antigravity_mac",
        conversation_id="conv-noisy-swarm",
        tag="code",
        user_text="Swarm worker progress 11",
        assistant_text="Final merged reply 11",
        timestamp_utc=base_ts + 365,
        metadata={
            "user_step": 44,
            "assistant_step": 46,
            "previous_user_step": 40,
            "previous_event_id": "ev_swarm_11",
        },
    )

    focus = await service.retriever.latest_focus(limit_threads=4, turns_per_thread=2)
    assert focus["total_threads_in_window"] == 4
    assert focus["lookback_events"] == 120
    threads = focus["threads"]
    assert len(threads) == 4

    # Ordered by latest turn timestamp_epoch DESC: swarm -> hermes -> tg -> thesis
    assert [t["conversation_id"] for t in threads] == [
        "conv-noisy-swarm",
        "",
        "tg-room-42",
        "conv-thesis",
    ]
    assert [t["source_badge"] for t in threads] == ["[AGY]", "[Hermes]", "[TG]", "[AGY]"]

    # Swarm thread collapsed ev_swarm_11 + ev_swarm_11_v2 into 12 logical turns (not 13!)
    swarm_th = threads[0]
    assert swarm_th["turn_count_in_window"] == 12
    assert swarm_th["latest_event_id"] == "ev_swarm_11_v2"
    assert [x["id"] for x in swarm_th["tail_turns"]] == ["ev_swarm_10", "ev_swarm_11_v2"]
    assert swarm_th["tail_turns"][-1]["assistant"] == "Final merged reply 11"

    # Thesis thread respects <=220 user / <=260 assistant char limits and masks OWNER_TOKEN!
    thesis_th = threads[3]
    assert thesis_th["turn_count_in_window"] == 3
    assert [x["id"] for x in thesis_th["tail_turns"]] == ["ev_thesis_1", "ev_thesis_2"]
    for turn in thesis_th["tail_turns"]:
        assert len(turn["user"]) <= 220
        assert len(turn["assistant"]) <= 260
        assert OWNER_TOKEN not in turn["user"]

    # GET /v1/focus with source_client filter
    hdr = auth_header(OWNER_TOKEN)
    r_focus = client.get(
        "/v1/focus?limit_threads=3&turns_per_thread=1&source_client=tg_private", headers=hdr
    )
    assert r_focus.status_code == 200
    f_json = r_focus.json()
    assert len(f_json["threads"]) == 1
    assert f_json["threads"][0]["conversation_id"] == "tg-room-42"
    assert len(f_json["threads"][0]["tail_turns"]) == 1

    # SessionStart includes thread_focus and strictly obeys ultra-tight max_chars=1024
    r_ctx_tight = client.get(
        "/v1/session-context?max_chars=1024&include_thread_focus=true", headers=hdr
    )
    assert r_ctx_tight.status_code == 200
    tight_json = r_ctx_tight.json()
    assert len(tight_json["thread_focus"]) == 4
    assert len(tight_json["rendered_context"]) <= 1024

    r_ctx_no_focus = client.get("/v1/session-context?include_thread_focus=false", headers=hdr)
    assert r_ctx_no_focus.status_code == 200
    assert r_ctx_no_focus.json()["thread_focus"] == []


def _install_dummy_triage_and_timeline_if_missing(
    service: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Attach lightweight contract-compliant methods if storage-triage branch isn't merged yet."""
    state: dict[str, Any] = {
        "candidates": {},
        "decide_calls": [],
        "batch_calls": [],
        "workspace_backfill_limits": [],
    }
    owner = service.owner

    if not hasattr(owner, "get_entity_timeline"):

        def _get_entity_timeline(
            entity: str, *, include_evidence: bool = False, limit: int = 100
        ) -> dict[str, Any]:
            return {
                "entity": entity,
                "matched_aliases": [entity],
                "active_count": 1,
                "historical_count": 1,
                "total": 2,
                "chains": [
                    {
                        "chain_id": "chain_1",
                        "head_fact_id": "om_v2",
                        "is_active": True,
                        "step_count": 2,
                        "fact_ids": ["om_v1", "om_v2"],
                    }
                ],
                "items": [
                    {"id": "om_v1", "superseded_by": "om_v2", "include_evidence": include_evidence},
                    {"id": "om_v2", "superseded_by": None, "limit_seen": limit},
                ],
            }

        monkeypatch.setattr(owner, "get_entity_timeline", _get_entity_timeline, raising=False)

    if not hasattr(owner, "import_fact_candidates"):

        def _import_fact_candidates(
            items: list[dict[str, Any]], *, batch_id: str | None = None, now: float | None = None
        ) -> dict[str, Any]:
            eff_batch = batch_id or "batch_auto"
            ids: list[str] = []
            for idx, it in enumerate(items):
                cid = str(it.get("id") or f"fc_{len(state['candidates']) + idx + 1}")
                has_sem = is_semantic_blob(it.get("embedding"))
                state["candidates"][cid] = {
                    **it,
                    "id": cid,
                    "batch_id": eff_batch,
                    "status": "pending",
                    "has_semantic_vector": has_sem,
                    "vector_kind": "semantic" if has_sem else "none",
                    "promoted_fact_id": None,
                }
                ids.append(cid)
            return {
                "batch_id": eff_batch,
                "imported": len(ids),
                "duplicates": 0,
                "skipped": 0,
                "ids": ids,
            }

        def _list_fact_candidates(
            *,
            status: str = "pending",
            category: str | None = None,
            batch_id: str | None = None,
            q: str | None = None,
            include_evidence: bool = True,
            limit: int = 50,
            offset: int = 0,
        ) -> dict[str, Any]:
            vals = [
                {k: v for k, v in c.items() if k != "embedding"}
                for c in state["candidates"].values()
                if (status == "all" or c["status"] == status)
                and (not category or c.get("category") == category)
                and (not batch_id or c.get("batch_id") == batch_id)
                and (
                    not q or q.casefold() in f"{c.get('topic', '')} {c.get('text', '')}".casefold()
                )
            ]
            return {
                "items": vals[offset : offset + limit],
                "total": len(vals),
                "counts_by_status": {"pending": len(vals)},
                "counts_by_category": {},
            }

        def _get_fact_candidate(candidate_id: str) -> dict[str, Any] | None:
            return state["candidates"].get(candidate_id)

        def _decide_fact_candidate(
            candidate_id: str,
            *,
            action: str,
            embedding: bytes | None = None,
            supersede_id: str | None = None,
            now: float | None = None,
        ) -> dict[str, Any]:
            cand = state["candidates"][candidate_id]
            state["decide_calls"].append(
                {
                    "candidate_id": candidate_id,
                    "action": action,
                    "has_embedding": is_semantic_blob(embedding),
                    "supersede_id": supersede_id,
                }
            )
            if action == "approve":
                fact = owner.record_fact(
                    source=str(cand.get("source") or "triage_import"),
                    topic=str(cand["topic"]),
                    text=str(cand["text"]),
                    category=str(cand.get("category") or "fact"),
                    entities=list(cand.get("entities") or []),
                    supersede_id=supersede_id,
                    embedding=embedding if embedding is not None else cand.get("embedding"),
                )
                cand["status"] = "approved"
                cand["promoted_fact_id"] = fact["id"]
            elif action == "skip":
                cand["status"] = "skipped"
            elif action == "reset":
                cand["status"] = "pending"
            return {
                "candidate": {k: v for k, v in cand.items() if k != "embedding"},
                "action": action,
            }

        def _batch_decide_fact_candidates(
            candidate_ids: list[str],
            *,
            action: str,
            embeddings_by_id: dict[str, bytes] | None = None,
            now: float | None = None,
        ) -> dict[str, Any]:
            state["batch_calls"].append(
                {
                    "candidate_ids": list(candidate_ids),
                    "action": action,
                    "embedded_ids": sorted((embeddings_by_id or {}).keys()),
                }
            )
            results = []
            for cid in candidate_ids:
                emb = (embeddings_by_id or {}).get(cid)
                results.append(_decide_fact_candidate(cid, action=action, embedding=emb))
            return {
                "updated": len(results),
                "approved": sum(1 for _ in results if action == "approve"),
                "skipped": sum(1 for _ in results if action == "skip"),
                "reset": sum(1 for _ in results if action == "reset"),
                "results": results,
            }

        monkeypatch.setattr(owner, "import_fact_candidates", _import_fact_candidates, raising=False)
        monkeypatch.setattr(owner, "list_fact_candidates", _list_fact_candidates, raising=False)
        monkeypatch.setattr(owner, "get_fact_candidate", _get_fact_candidate, raising=False)
        monkeypatch.setattr(owner, "decide_fact_candidate", _decide_fact_candidate, raising=False)
        monkeypatch.setattr(
            owner, "batch_decide_fact_candidates", _batch_decide_fact_candidates, raising=False
        )

    if not hasattr(service.workers, "run_workspace_backfill_pass"):

        async def _run_ws_backfill(*, limit: int = 32) -> int:
            state["workspace_backfill_limits"].append(limit)
            return 3

        monkeypatch.setattr(
            service.workers, "run_workspace_backfill_pass", _run_ws_backfill, raising=False
        )

    return state


def test_entity_timeline_triage_endpoints_admin_workspace_backfill_and_auth(
    service: MemoryService,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_dummy_triage_and_timeline_if_missing(service, monkeypatch)
    owner_hdr = auth_header(OWNER_TOKEN)
    admin_hdr = auth_header(ADMIN_TOKEN)

    # Seed initial fact for timeline / supersede testing
    old_fact = service.owner.record_fact(
        source="antigravity_mac",
        topic="DX4600 路由端口",
        text="DX4600 默认监听 12149 端口。",
        category="decision",
        entities=["DX4600"],
        embedding=service.embedder._vec("DX4600 12149"),
    )

    # 1. Import 3 triage candidates (one carrying an E1 semantic vector via embedding_b64)
    pre_vec_b64 = base64.b64encode(service.embedder._vec("DX4600 预计算向量")).decode("ascii")
    imp = client.post(
        "/v1/facts/candidates/import",
        headers=owner_hdr,
        json={
            "batch_id": "triage_2026_12",
            "items": [
                {
                    "id": "cand_no_vec_1",
                    "topic": "DX4600 路由端口",
                    "text": "DX4600 现已统一监听 12150 端口。",
                    "category": "decision",
                    "entities": ["DX4600"],
                },
                {
                    "id": "cand_has_vec_2",
                    "topic": "RamDisk 缓存策略",
                    "text": "RamDisk 会话快照默认保留最近 32 条。",
                    "category": "preference",
                    "entities": ["RamDisk"],
                    "embedding_b64": pre_vec_b64,
                },
                {
                    "id": "cand_no_vec_3",
                    "topic": "Headscale Mesh 地址",
                    "text": "DX4600 Mesh IP 固定为 100.64.0.1。",
                    "category": "fact",
                    "entities": ["DX4600", "Headscale"],
                },
            ],
        },
    )
    assert imp.status_code == 200
    assert imp.json()["imported"] == 3

    # 2. GET /v1/facts/candidates must NOT collide with /v1/facts/{fact_id}
    listed = client.get(
        "/v1/facts/candidates?status=pending&batch_id=triage_2026_12",
        headers=owner_hdr,
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 3

    # Prime retriever snapshot before deciding so we can verify retriever.invalidate() is triggered!
    _ = service.retriever.snapshot_stats()
    assert service.retriever._snap is not None

    # 3. Single decide (approve cand_no_vec_1 superseding old_fact -> embeds & invalidates)
    calls_before = len(service.embedder.calls)
    dec1 = client.post(
        "/v1/facts/candidates/cand_no_vec_1/decide",
        headers=owner_hdr,
        json={"action": "approve", "supersede_id": old_fact["id"]},
    )
    assert dec1.status_code == 200
    assert len(service.embedder.calls) == calls_before + 1

    # Recall immediately sees the newly promoted semantic fact without stale snapshot
    rec = client.post("/v1/recall", headers=owner_hdr, json={"query": "12150 端口", "limit": 5})
    assert rec.status_code == 200
    assert any("12150" in it["text"] for it in rec.json()["items"])

    # 4. Batch decide (approve cand_has_vec_2 [already has vector!] + cand_no_vec_3 [needs embed])
    calls_before_batch = len(service.embedder.calls)
    bdec = client.post(
        "/v1/facts/candidates/batch-decide",
        headers=owner_hdr,
        json={
            "candidate_ids": ["cand_has_vec_2", "cand_no_vec_3"],
            "action": "approve",
        },
    )
    assert bdec.status_code == 200
    assert bdec.json()["approved"] == 2
    # Only cand_no_vec_3 needed an embedding call!
    assert len(service.embedder.calls) == calls_before_batch + 1

    # 5. GET /v1/entities/{entity}/timeline
    tl = client.get(
        "/v1/entities/DX4600/timeline?include_evidence=true&limit=50", headers=owner_hdr
    )
    assert tl.status_code == 200
    tl_json = tl.json()
    assert tl_json["entity"] == "DX4600"
    assert tl_json["total"] >= 2
    assert tl_json["chains"]

    # 6. POST /v1/admin/backfill supports zone="workspaces" and zone="all"
    bf_ws = client.post(
        "/v1/admin/backfill",
        headers=admin_hdr,
        json={"zone": "workspaces", "limit": 25},
    )
    assert bf_ws.status_code == 200
    assert bf_ws.json()["zone"] == "workspaces"
    if state["workspace_backfill_limits"]:
        assert state["workspace_backfill_limits"] == [25]

    bf_all = client.post(
        "/v1/admin/backfill",
        headers=admin_hdr,
        json={"zone": "all", "limit": 10},
    )
    assert bf_all.status_code == 200
    assert bf_all.json()["zone"] == "all"

    # 7. Strict Zone Isolation: world & session tokens get 403 on all new owner/admin endpoints
    for tok in (WORLD_TOKEN, SESSION_TOKEN):
        h = auth_header(tok)
        assert client.get("/v1/focus", headers=h).status_code == 403
        assert client.get("/v1/entities/DX4600/timeline", headers=h).status_code == 403
        assert client.get("/v1/facts/candidates", headers=h).status_code == 403
        assert (
            client.post(
                "/v1/facts/candidates/import",
                headers=h,
                json={"items": [{"topic": "t", "text": "x"}]},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/facts/candidates/cand_no_vec_1/decide",
                headers=h,
                json={"action": "skip"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/facts/candidates/batch-decide",
                headers=h,
                json={"candidate_ids": ["cand_no_vec_1"], "action": "skip"},
            ).status_code
            == 403
        )
        assert (
            client.post("/v1/admin/backfill", headers=h, json={"zone": "workspaces"}).status_code
            == 403
        )


def test_mcp_11_tools_list_and_dispatch_latest_focus_and_entity_timeline(
    service: MemoryService,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_dummy_triage_and_timeline_if_missing(service, monkeypatch)
    service.owner.ingest_event(
        event_id="ev_mcp_focus_1",
        dedupe_key="mcp-focus-1",
        source_client="antigravity_mac",
        conversation_id="conv-mcp-focus",
        tag="mcp",
        user_text="验证 MCP 11 工具列表与 focus 分发",
        assistant_text="MCP focus 与 timeline 工具均已就绪。",
        timestamp_utc=time.time() - 10,
    )
    hdr = auth_header(OWNER_TOKEN)

    # 1. tools/list advertises all 13 tools (11 core + 2 Zone K knowledge tools)
    assert len(MCP_TOOLS) == 13
    listed = client.post(
        "/mcp",
        headers=hdr,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert listed.status_code == 200
    tools = {t["name"]: t for t in listed.json()["result"]["tools"]}
    assert len(tools) == 13
    expected_names = {
        "memory_recall",
        "memory_read_conversation",
        "memory_review_conversation",
        "memory_get_evidence",
        "memory_add_note",
        "memory_record_experience",
        "memory_list_recent",
        "memory_status",
        "memory_amend_event",
        "memory_latest_focus",
        "memory_entity_timeline",
        "memory_search_knowledge",
        "memory_save_knowledge",
    }
    assert set(tools) == expected_names
    assert tools["memory_entity_timeline"]["inputSchema"]["required"] == ["entity"]
    assert (
        tools["memory_latest_focus"]["inputSchema"]["properties"]["limit_threads"]["default"] == 4
    )

    # 2. tools/call -> memory_latest_focus
    call_focus = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "memory_latest_focus",
                "arguments": {
                    "limit_threads": 3,
                    "turns_per_thread": 2,
                    "source_clients": ["antigravity_mac"],
                },
            },
        },
    )
    assert call_focus.status_code == 200
    res_focus = call_focus.json()["result"]
    assert res_focus["isError"] is False
    parsed_focus = json.loads(res_focus["content"][0]["text"])
    assert len(parsed_focus["threads"]) == 1
    assert parsed_focus["threads"][0]["conversation_id"] == "conv-mcp-focus"

    # 3. tools/call -> memory_entity_timeline
    call_tl = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "memory_entity_timeline",
                "arguments": {"entity": "DX4600", "include_evidence": True, "limit": 25},
            },
        },
    )
    assert call_tl.status_code == 200
    res_tl = call_tl.json()["result"]
    assert res_tl["isError"] is False
    parsed_tl = json.loads(res_tl["content"][0]["text"])
    assert parsed_tl["entity"] == "DX4600"

    # Empty entity returns structured MCP tool error
    call_bad = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "memory_entity_timeline", "arguments": {"entity": "  "}},
        },
    )
    assert call_bad.status_code == 200
    assert call_bad.json()["result"]["isError"] is True
