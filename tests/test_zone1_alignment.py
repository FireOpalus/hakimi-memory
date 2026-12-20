"""Zone 1 alignment tests: FTS5/NumPy snapshot, raw recall, chunking, backoff & backfill."""

from __future__ import annotations

import json
import time
from contextlib import closing
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.pipeline.session_compressor import SessionCompressor
from hakimi_memory.storage.session_store import SessionStoreManager
from hakimi_memory.vault import (
    Vault,
    hash_vector_192,
    is_semantic_blob,
    seal_vector_blob,
    try_open_vector_blob,
)

from .conftest import (
    ADMIN_TOKEN,
    OTHER_SCOPE,
    PINNED_SCOPE,
    SESSION_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)


def test_zone1_raw_recall_fts_stopword_filtering_and_isolation(
    client: TestClient, service: MemoryService
) -> None:
    hdr = auth_header(SESSION_TOKEN)

    # Append cold slice (still pending/uncompressed!) with specific topic and generic chatter.
    r_slice = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/slices",
        headers=hdr,
        json={
            "epoch": 0,
            "first_seq": 1,
            "last_seq": 5,
            "kind": "fold",
            "messages": [
                {
                    "seq": 1,
                    "role": "user",
                    "user_id": "1001",
                    "speaker": "群友甲",
                    "text": "我们昨天怎么了 哈哈哈",
                    "created_at": 1_797_000_000.0,
                },
                {
                    "seq": 2,
                    "role": "user",
                    "user_id": "1002",
                    "speaker": "群友乙",
                    "text": "昨晚群里推荐的那个路由开源库叫啥来着",
                    "created_at": 1_797_000_060.0,
                },
                {
                    "seq": 3,
                    "role": "user",
                    "user_id": "1001",
                    "speaker": "群友甲",
                    "text": "叫 LiteLLM",
                    "created_at": 1_797_000_090.0,
                },
                {
                    "seq": 4,
                    "role": "user",
                    "user_id": "1003",
                    "speaker": "群友丙",
                    "text": "我这边测试 token=sk-live-secret9999999999999 报错了",
                    "created_at": 1_797_000_120.0,
                },
                {
                    "seq": 5,
                    "role": "user",
                    "user_id": "1002",
                    "speaker": "群友乙",
                    "text": "下次周末去吃重庆老火锅吧",
                    "created_at": 1_797_000_500.0,
                },
            ],
        },
    )
    assert r_slice.status_code == 200 and r_slice.json()["status"] == "pending"

    # Raw recall finds "LiteLLM" even with zero chronicles and stitches short reply context.
    p_hit = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1002", "query": "LiteLLM", "recall": True},
    ).json()
    assert p_hit["chronicle_recall"] == []
    assert len(p_hit["raw_recall"]) == 1
    assert "LiteLLM" in p_hit["raw_recall"][0]
    assert "路由开源库" in p_hit["raw_recall"][0]

    # Stopword/glue-only query MUST NOT trigger false raw or chronicle hits.
    client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=hdr,
        json={
            "topic": "火锅聚餐",
            "text": "我们昨天讨论去吃重庆老火锅",
            "category": "event",
            "tags": ["火锅"],
        },
    )
    p_noise = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1002", "query": "我们昨天怎么了", "recall": True},
    ).json()
    assert p_noise["chronicle_recall"] == []
    assert p_noise["raw_recall"] == []

    # Secret inside raw slice is redacted before returning in raw_recall.
    p_sec = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1003", "query": "测试报错", "recall": True},
    ).json()
    for line in p_sec["raw_recall"]:
        assert "sk-live-secret9999999999999" not in line

    # Strict cross-scope isolation: OTHER_SCOPE cannot see PINNED_SCOPE raw slices.
    p_other = client.post(
        f"/v1/sessions/{OTHER_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1002", "query": "LiteLLM", "recall": True},
    ).json()
    assert p_other["raw_recall"] == []
    assert p_other["chronicle_recall"] == []

    # Cache invalidation: newly appended slice becomes immediately searchable.
    client.post(
        f"/v1/sessions/{PINNED_SCOPE}/slices",
        headers=hdr,
        json={
            "epoch": 0,
            "first_seq": 6,
            "last_seq": 6,
            "kind": "fold",
            "messages": [
                {
                    "seq": 6,
                    "role": "user",
                    "user_id": "1002",
                    "speaker": "群友乙",
                    "text": "刚试了 SymbiYosys 形式化验证工具",
                    "created_at": 1_797_000_900.0,
                }
            ],
        },
    )
    p_fresh = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1002", "query": "SymbiYosys", "recall": True},
    ).json()
    assert any("SymbiYosys" in line for line in p_fresh["raw_recall"])


def test_zone1_prune_preserves_cold_slices_by_default(
    client: TestClient, service: MemoryService
) -> None:
    hdr = auth_header(SESSION_TOKEN)
    now = time.time()
    old_ts = now - 120 * 86400.0

    sl = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/slices",
        headers=hdr,
        json={
            "epoch": 0,
            "first_seq": 1,
            "last_seq": 1,
            "kind": "fold",
            "created_at": old_ts,
            "messages": [
                {
                    "seq": 1,
                    "role": "user",
                    "user_id": "2001",
                    "speaker": "老群友",
                    "text": "一百二十天前提过的 Verilator 仿真技巧",
                    "created_at": old_ts,
                }
            ],
        },
    ).json()
    # Mark slice done and insert an expired state profile directly.
    opened = service.sessions._open_or_init(PINNED_SCOPE, create=False, readonly=False)
    assert opened is not None
    conn, _, shash = opened
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE memory_slice_jobs SET status='done' WHERE id=?", (sl["slice_id"],))
        conn.execute(
            "INSERT INTO member_profiles("
            "member_id, slot, payload, expires, locked, deleted, updated, source_id"
            ") VALUES (?,?,?,?,0,0,?,?)",
            (
                "2001",
                "state",
                service.vault.seal(f"session:{shash}:p:2001:state", {"text": "感冒中"}),
                now - 3600.0,
                old_ts,
                sl["slice_id"],
            ),
        )
        conn.execute("COMMIT")

    # Default prune keeps cold_history_slices intact while pruning expired state profile.
    pruned_default = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prune",
        headers=hdr,
        json={"now": now},
    ).json()
    assert pruned_default["cold_history_slices"] == 0
    assert pruned_default["member_profiles"] == 1

    # Old raw message remains searchable!
    hit = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "2001", "query": "Verilator", "recall": True},
    ).json()
    assert any("Verilator" in line for line in hit["raw_recall"])

    # Explicit positive cold_slice_days still prunes when intentionally requested.
    pruned_explicit = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prune",
        headers=hdr,
        json={"cold_slice_days": 60, "now": now},
    ).json()
    assert pruned_explicit["cold_history_slices"] == 1


def test_zone1_edit_keeps_semantic_vector_and_admin_backfill_upgrades_legacy(
    client: TestClient, service: MemoryService
) -> None:
    sess_hdr = auth_header(SESSION_TOKEN)
    admin_hdr = auth_header(ADMIN_TOKEN)

    c_resp = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=sess_hdr,
        json={
            "topic": "芯片验证",
            "text": "群里聊过 OpenTitan 芯片验证",
            "category": "event",
            "tags": ["芯片", "验证"],
        },
    ).json()
    assert c_resp["recorded"] is True
    chron_id = c_resp["id"]
    cid = chron_id[2:]

    view = client.get(f"/v1/sessions/{PINNED_SCOPE}/view", headers=sess_hdr).json()
    edit_res = client.put(
        f"/v1/sessions/{PINNED_SCOPE}/entries",
        headers=sess_hdr,
        json={
            "version": view["version"],
            "edits": [{"id": chron_id, "action": "edit", "text": "群里深入讨论了 OpenTitan 验证"}],
        },
    )
    assert edit_res.status_code == 200

    # Verify stored vector is still E1 semantic, NOT degraded to 192-dim legacy hash!
    opened = service.sessions._open_or_init(PINNED_SCOPE, create=False, readonly=False)
    assert opened is not None
    conn, _, shash = opened
    with closing(conn):
        row = conn.execute("SELECT vector FROM chronicle_events WHERE id=?", (cid,)).fetchone()
        vec = try_open_vector_blob(service.vault, f"session:{shash}:v:{cid}", row["vector"])
        assert is_semantic_blob(vec)

        # Downgrade to legacy 192-dim hash to test /v1/admin/backfill zone="sessions".
        conn.execute("BEGIN IMMEDIATE")
        legacy_sealed = seal_vector_blob(
            service.vault,
            f"session:{shash}:v:{cid}",
            hash_vector_192("群里深入讨论了 OpenTitan 验证"),
        )
        conn.execute("UPDATE chronicle_events SET vector=? WHERE id=?", (legacy_sealed, cid))
        conn.execute("COMMIT")

    bf = client.post(
        "/v1/admin/backfill",
        headers=admin_hdr,
        json={"zone": "sessions", "limit": 10},
    )
    assert bf.status_code == 200
    assert bf.json() == {"zone": "sessions", "updated": 1}

    opened2 = service.sessions._open_or_init(PINNED_SCOPE, create=False, readonly=True)
    assert opened2 is not None
    conn2, _, shash2 = opened2
    with closing(conn2):
        row2 = conn2.execute("SELECT vector FROM chronicle_events WHERE id=?", (cid,)).fetchone()
        vec2 = try_open_vector_blob(service.vault, f"session:{shash2}:v:{cid}", row2["vector"])
        assert is_semantic_blob(vec2)


@pytest.mark.asyncio
async def test_zone1_compressor_chunking_secret_masking_known_profiles_and_backoff(
    settings: Settings,
) -> None:
    # Enable 2 retries before marking failed.
    cfg = settings.model_copy(
        update={
            "session_compress_max_retries": 2,
            "session_compress_retry_base_seconds": 60.0,
        }
    )
    vault = Vault(cfg.effective_encryption_key)
    now_box = [1_797_100_000.0]
    sess_mgr = SessionStoreManager(cfg, vault, clock=lambda: now_box[0])
    embedder = FakeEmbedder()

    # Pre-seed an existing member profile so compressor passes known_profiles.
    sess_mgr.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=1,
        last_seq=1,
        kind="fold",
        messages=[
            {
                "seq": 1,
                "role": "user",
                "user_id": "5001",
                "speaker": "小王",
                "text": "我最喜欢喝乌龙茶",
                "created_at": now_box[0] - 100,
            }
        ],
    )
    p_owner = FakeLLMProvider("hermes", responses=['{"leaked": true}'], model="hermes-agent")
    fb_seed = FakeLLMProvider(
        "vertex",
        responses=[
            json.dumps(
                {
                    "profiles": [
                        {
                            "member_id": "5001",
                            "slot": "preferences",
                            "text": "喜欢喝乌龙茶",
                            "evidence_seq": 1,
                            "quote": "我最喜欢喝乌龙茶",
                            "basis": "self_report",
                            "valid_days": 0,
                        }
                    ],
                    "chronicles": [],
                },
                ensure_ascii=False,
            )
        ],
    )
    comp_seed = SessionCompressor(
        sess_mgr, LLMRouter(cfg, primary=p_owner, fallback=fb_seed), embedder
    )
    seed_res = await comp_seed.compress_scope(PINNED_SCOPE)
    assert seed_res["status"] == "compressed" and seed_res["profiles_written"] == 1
    assert len(p_owner.calls) == 0

    # Append 50 messages (> SESSION_CHUNK_MAX_MESSAGES=40) with an embedded secret.
    secret_tok = "sk-test-topsecret-1234567890abcdef"
    big_msgs: list[dict[str, Any]] = [
        {
            "seq": i,
            "role": "user",
            "user_id": "5001",
            "speaker": "小王",
            "text": (
                f"第{i}条消息 api_key={secret_tok}"
                if i == 10
                else (f"我也超爱喝冰美式 第{i}条" if i == 45 else f"群聊日常消息第 {i} 条")
            ),
            "created_at": now_box[0] + i,
        }
        for i in range(2, 52)
    ]
    sess_mgr.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=2,
        last_seq=51,
        kind="fold",
        messages=big_msgs,
    )

    fb_chunk = FakeLLMProvider(
        "vertex",
        responses=[
            # Chunk 1 echoes a secret (must be filtered out!) and one clean chronicle
            json.dumps(
                {
                    "profiles": [],
                    "chronicles": [
                        {
                            "topic": "泄露测试",
                            "category": "event",
                            "text": f"密钥是 {secret_tok}",
                            "tags": ["secret"],
                            "evidence_seqs": [10],
                        },
                        {
                            "topic": "测试事件",
                            "category": "event",
                            "text": "群里讨论了日常消息",
                            "tags": ["日常"],
                            "evidence_seqs": [5],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            # Chunk 2 merges profile preference
            json.dumps(
                {
                    "profiles": [
                        {
                            "member_id": "5001",
                            "slot": "preferences",
                            "text": "喜欢喝乌龙茶和冰美式",
                            "evidence_seq": 45,
                            "quote": "我也超爱喝冰美式 第45条",
                            "basis": "self_report",
                            "valid_days": 0,
                        }
                    ],
                    "chronicles": [],
                },
                ensure_ascii=False,
            ),
        ],
    )
    comp_chunk = SessionCompressor(
        sess_mgr, LLMRouter(cfg, primary=p_owner, fallback=fb_chunk), embedder
    )
    res_big = await comp_chunk.compress_scope(PINNED_SCOPE)
    assert res_big["status"] == "compressed"
    assert res_big["profiles_written"] == 1
    assert res_big["chronicles_written"] == 1  # secret chronicle filtered out!
    assert len(p_owner.calls) == 0
    assert len(fb_chunk.calls) == 2

    # Check chunk prompts: masked secret, included known_profiles, and chunk 2 had previous_context.
    prompt1 = json.loads(fb_chunk.calls[0]["user_prompt"])
    prompt2 = json.loads(fb_chunk.calls[1]["user_prompt"])
    assert secret_tok not in fb_chunk.calls[0]["user_prompt"]
    assert any(p["member_id"] == "5001" for p in prompt1["known_profiles"])
    assert "previous_context" not in prompt1
    assert len(prompt2["previous_context"]) == 3

    # Verify secret never entered stored entries.
    view_after = sess_mgr.view(PINNED_SCOPE)
    assert all(secret_tok not in str(e.get("text", "")) for e in view_after["entries"])

    # Now test transient failure -> exponential backoff -> eventual failed -> requeue + drain.
    sess_mgr.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=60,
        last_seq=60,
        kind="fold",
        messages=[{"seq": 60, "role": "user", "user_id": "5002", "text": "瞬态失败测试"}],
    )
    fb_err = FakeLLMProvider("vertex", fail_code="vertex_call_failed")
    comp_err = SessionCompressor(
        sess_mgr, LLMRouter(cfg, primary=p_owner, fallback=fb_err), embedder
    )

    # Attempt 1 -> provider_backoff (retry_number=1, delay 60s)
    r1 = await comp_err.compress_scope(PINNED_SCOPE)
    assert r1["status"] == "provider_backoff"
    assert r1["retry_number"] == 1
    assert r1["next_retry_at"] >= int(now_box[0] + 60)
    # Not due yet before backoff expires
    assert sess_mgr.list_due_pending_scopes() == []

    # Advance past retry 1 -> Attempt 2 -> provider_backoff (retry_number=2, delay 120s)
    now_box[0] = float(r1["next_retry_at"] + 1)
    assert PINNED_SCOPE in sess_mgr.list_due_pending_scopes()
    r2 = await comp_err.compress_scope(PINNED_SCOPE)
    assert r2["status"] == "provider_backoff"
    assert r2["retry_number"] == 2

    # Advance past retry 2 -> Attempt 3 exceeds max_retries=2 -> status="failed"
    now_box[0] = float(r2["next_retry_at"] + 1)
    r3 = await comp_err.compress_scope(PINNED_SCOPE)
    assert r3["status"] == "failed"
    assert sess_mgr.stats(PINNED_SCOPE)["archive_failed_slices"] == 1

    # Requeue failed and succeed!
    fb_ok = FakeLLMProvider("vertex", responses=['{"profiles": [], "chronicles": []}'])
    comp_ok = SessionCompressor(sess_mgr, LLMRouter(cfg, primary=p_owner, fallback=fb_ok), embedder)
    r4 = await comp_ok.compress_scope(PINNED_SCOPE, retry_failed=True)
    assert r4["status"] == "compressed"
    assert r4["requeued_failed"] == 1
    assert sess_mgr.stats(PINNED_SCOPE)["archive_failed_slices"] == 0


@pytest.mark.asyncio
async def test_zone1_unconfirmed_requeue_max_batches_and_worker_sweep(
    service: MemoryService,
) -> None:
    # Two slices of 45 msgs each (> 60 msg batch cap combined) -> claimed across 2 batches.
    for b in range(2):
        start = b * 45 + 1
        msgs = [
            {"seq": seq, "role": "user", "user_id": "7001", "text": f"批次{b}消息{seq}"}
            for seq in range(start, start + 45)
        ]
        service.sessions.append_slice(
            PINNED_SCOPE,
            epoch=0,
            first_seq=start,
            last_seq=start + 44,
            kind="fold",
            messages=msgs,
        )

    # Mark first slice unconfirmed manually to verify include_unconfirmed=True recovery.
    opened = service.sessions._open_or_init(PINNED_SCOPE, create=False, readonly=False)
    assert opened is not None
    conn, _, _ = opened
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        first_id = conn.execute(
            "SELECT id FROM cold_history_slices ORDER BY first_seq ASC LIMIT 1"
        ).fetchone()["id"]
        conn.execute(
            "UPDATE memory_slice_jobs SET status='unconfirmed', error='archive_interrupted' "
            "WHERE id=?",
            (first_id,),
        )
        conn.execute("COMMIT")

    service.llm_router.fallback = FakeLLMProvider(
        "vertex",
        responses=['{"profiles": [], "chronicles": []}'] * 6,
    )

    res = await service.session_compressor.compress_scope(
        PINNED_SCOPE,
        retry_failed=True,
        include_unconfirmed=True,
        max_batches=4,
    )
    assert res["status"] == "compressed"
    assert res["requeued_failed"] == 1
    assert res["batches_processed"] == 2
    assert res["remaining_pending"] == 0
    assert service.sessions.stats(PINNED_SCOPE)["archive_unconfirmed_slices"] == 0

    # Verify BackgroundSupervisor.run_session_compress_pass auto-processes due pending slices.
    service.sessions.append_slice(
        PINNED_SCOPE,
        epoch=0,
        first_seq=200,
        last_seq=200,
        kind="fold",
        messages=[{"seq": 200, "role": "user", "user_id": "7001", "text": "后台自动补压"}],
    )
    service.llm_router.fallback = FakeLLMProvider(
        "vertex",
        responses=['{"profiles": [], "chronicles": []}'],
    )
    processed = await service.workers.run_session_compress_pass(max_scopes=4)
    assert processed == 1
    assert service.sessions.list_due_pending_scopes() == []


@pytest.mark.asyncio
async def test_vertex_neon_xhigh_config_and_zone1_vertex_then_agy_fallback(
    settings: Settings,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hakimi_memory.pipeline.llm_router import VertexGeminiProvider

    captured: list[dict[str, Any]] = []

    class _FakeModels:
        async def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
            captured.append({"model": model, "contents": contents, "config": config})
            return SimpleNamespace(text='{"profiles": [], "chronicles": []}')

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=_FakeModels()))
    cfg_neon = Settings.model_validate(
        {
            **settings.model_dump(),
            "llm_fallback_model": "gemini-4-neon",
            "llm_fallback_thinking_level": "xhigh",
            "llm_fallback_timeout_seconds": 180.0,
        }
    )
    assert cfg_neon.llm_fallback_thinking_level == "XHIGH"
    vprov = VertexGeminiProvider(cfg_neon, client=fake_client)
    assert vprov.timeout_seconds == 180.0
    resp = await vprov.generate_json(
        system_prompt="sys", user_prompt='{"recent_messages": []}', max_tokens=2048
    )
    assert resp.model == "gemini-4-neon"
    assert len(captured) == 1
    assert captured[0]["model"] == "gemini-4-neon"
    assert captured[0]["config"].max_output_tokens == 65536
    level_val = str(captured[0]["config"].thinking_config.thinking_level)
    assert level_val.endswith("XHIGH")

    # Zone 1 vertex_then_agy: fails over to masked AGY CLI when Vertex fails, never touches Hermes.
    cfg_vta = cfg_neon.model_copy(
        update={
            "owner_llm_fallback": "agy_cli",
            "session_llm_fallback": "vertex_then_agy",
        }
    )
    p_owner = FakeLLMProvider("hermes", responses=['{"leaked": true}'])
    v_fail = FakeLLMProvider("vertex", fail_code="vertex_call_failed", model="gemini-4-neon")
    router = LLMRouter(cfg_vta, primary=p_owner, fallback=v_fail)
    assert router.agy_bridge is not None
    secret = next(s for s in cfg_vta.configured_secrets() if len(s) > 8)
    mock_gen = AsyncMock(return_value={"profiles": [], "chronicles": []})
    router.agy_bridge.generate = mock_gen  # type: ignore[method-assign]

    parsed, out_resp = await router.generate_json(
        zone="session",
        system_prompt="sys",
        user_prompt=json.dumps({"recent_messages": [{"text": f"token={secret}"}]}),
        job_id="z1-failover",
    )
    assert parsed == {"profiles": [], "chronicles": []}
    assert out_resp.provider == "agy_cli"
    assert len(p_owner.calls) == 0
    assert len(v_fail.calls) == 1
    assert mock_gen.await_count == 1
    sent_prompt = mock_gen.await_args.args[1]
    assert secret not in sent_prompt
    st = router.status()
    assert st["llm_fallback_thinking_level"] == "xhigh"
    assert st["session_llm_fallback"] == "vertex_then_agy"
    assert "vertex:gemini-4-neon -> agy_cli:" in st["zone1_fallback_backend"]
    await router.close()


@pytest.mark.asyncio
async def test_vertex_streaming_aggregation_and_agy_then_vertex_failover(
    settings: Settings,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hakimi_memory.pipeline.agy_bridge import BridgeError
    from hakimi_memory.pipeline.llm_router import VertexGeminiProvider

    stream_calls: list[dict[str, Any]] = []
    closed_flag = False

    class _FakeStreamModels:
        async def generate_content_stream(self, *, model: str, contents: str, config: Any) -> Any:
            stream_calls.append({"model": model, "contents": contents, "config": config})

            async def _gen():
                nonlocal closed_flag
                try:
                    # Simulate thought-only chunk (text=None), then split JSON chunks.
                    yield SimpleNamespace(text=None)
                    yield SimpleNamespace(text='{"profiles": [], ')
                    yield SimpleNamespace(text='"chronicles": []}')
                finally:
                    closed_flag = True

            return _gen()

    cfg = Settings.model_validate(
        {
            **settings.model_dump(),
            "owner_llm_fallback": "agy_cli",
            "session_llm_fallback": "agy_then_vertex",
            "llm_fallback_model": "gemini-4-neon",
            "llm_fallback_thinking_level": "XHIGH",
            "llm_fallback_timeout_seconds": 300.0,
        }
    )
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=_FakeStreamModels()))
    vprov = VertexGeminiProvider(cfg, client=fake_client)
    p_owner = FakeLLMProvider("hermes", responses=['{"leaked": true}'])
    router = LLMRouter(cfg, primary=p_owner, fallback=vprov)
    assert router.agy_bridge is not None
    router.agy_bridge.generate = AsyncMock(side_effect=BridgeError("agy_offline"))  # type: ignore[method-assign]

    parsed, resp = await router.generate_json(
        zone="session",
        system_prompt="sys",
        user_prompt='{"recent_messages": []}',
        job_id="z1-stream-failover",
    )
    assert parsed == {"profiles": [], "chronicles": []}
    assert resp.provider == "vertex"
    assert resp.model == "gemini-4-neon"
    assert len(p_owner.calls) == 0
    assert len(stream_calls) == 1
    assert closed_flag is True
    assert stream_calls[0]["config"].max_output_tokens == 65536
    assert str(stream_calls[0]["config"].thinking_config.thinking_level).endswith("XHIGH")
    st = router.status()
    assert st["session_llm_fallback"] == "agy_then_vertex"
    assert st["zone1_fallback_backend"].startswith("agy_cli:")
    assert "-> vertex:gemini-4-neon" in st["zone1_fallback_backend"]
    await router.close()
