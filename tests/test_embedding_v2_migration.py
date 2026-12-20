"""Tests for Gemini Embedding 2 migration: wire formatting, batch safety, thresholds & script."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from google.genai import types

from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.pipeline.embedder import (
    EmbeddingService,
    build_titled_doc_text,
    doc_doc_cos_threshold,
    format_embedding_wire_text,
    is_gemini_embedding_2,
    is_global_only_embedding_model,
)
from hakimi_memory.retrieval import MMR_SIM_THRESHOLD, HybridRetriever
from hakimi_memory.storage.agy_index import AgyIndex
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.storage.session_store import SessionStoreManager
from hakimi_memory.storage.workspace_store import WorkspaceStoreManager
from hakimi_memory.vault import (
    Vault,
    cosine_similarity_blobs,
    is_semantic_blob,
    pack_semantic_vector,
    semantic_blob_to_numpy,
    try_open_vector_blob,
)
from scripts.migrate_embeddings_v2 import expected_embedding_spec, run_migration
from scripts.migrate_embeddings_v2 import main as migrate_main


def _extract_wire_texts(contents: Any) -> list[str]:
    out: list[str] = []
    for item in contents:
        if isinstance(item, str):
            out.append(item)
        else:
            parts = getattr(item, "parts", None) or []
            out.append("".join(str(getattr(p, "text", "") or "") for p in parts))
    return out


def _deterministic_vec(text: str, dim: int = 768) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    vals = [0.0] * dim
    for i in range(min(32, dim)):
        vals[i] = ((digest[i] / 255.0) - 0.5) * 2.0
    vals[0] = abs(vals[0]) + 1.0
    return vals


def _make_settings(tmp_path: Path, vault_key: str, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "memory_data_dir": tmp_path / "data",
        "memory_encryption_key": vault_key,
        "sqlite_durable": False,
        "background_workers_enabled": False,
        "vertex_enabled": False,
    }
    base.update(overrides)
    return Settings(**base)


def test_config_defaults_and_pure_helpers() -> None:
    s = Settings(vertex_enabled=False, sqlite_durable=False)
    assert s.embedding_model == "gemini-embedding-2"
    assert s.vertex_embedding_location == "global"
    assert s.embedding_dim == 768
    assert s.embedding_query_task == "question answering"

    # Model classifiers
    assert is_gemini_embedding_2("gemini-embedding-2") is True
    assert is_gemini_embedding_2("models/gemini-embedding-2-preview") is True
    assert is_gemini_embedding_2("  publishers/google/models/GEMINI-EMBEDDING-2  ") is True
    assert is_gemini_embedding_2("gemini-embedding-001") is False
    assert is_gemini_embedding_2("") is False

    assert is_global_only_embedding_model("gemini-embedding-2") is True
    assert is_global_only_embedding_model("gemini-embedding-2-preview") is False
    assert is_global_only_embedding_model("gemini-embedding-001") is False

    # Doc-doc cosine threshold helper
    assert doc_doc_cos_threshold(0.88, "gemini-embedding-2") == 0.85
    assert doc_doc_cos_threshold(0.86, "gemini-embedding-2") == 0.83
    assert doc_doc_cos_threshold(0.90, "gemini-embedding-2") == 0.87
    assert doc_doc_cos_threshold(0.80, "gemini-embedding-2") == 0.77
    assert doc_doc_cos_threshold(0.78, "gemini-embedding-2") == 0.75
    assert doc_doc_cos_threshold(0.88, "gemini-embedding-001") == 0.88
    assert MMR_SIM_THRESHOLD == 0.88

    # build_titled_doc_text
    assert build_titled_doc_text("gemini-embedding-2", "", "") == ""
    assert (
        build_titled_doc_text("gemini-embedding-2", "My | Topic\nLine", "Body text")
        == "title: My Topic Line | text: Body text"
    )
    assert (
        build_titled_doc_text("gemini-embedding-2", None, "Only body")
        == "title: none | text: Only body"
    )
    assert (
        build_titled_doc_text("gemini-embedding-2", "Only Title", "")
        == "title: Only Title | text: Only Title"
    )
    assert (
        build_titled_doc_text("gemini-embedding-001", "My Topic", "Body text")
        == "My Topic Body text"
    )
    assert (
        len(build_titled_doc_text("gemini-embedding-2", "T", "x" * 20000, max_chars=12000)) == 12000
    )

    # format_embedding_wire_text: Emb2 prefixes + idempotency + legacy 001 no-op
    q_wire = format_embedding_wire_text(
        "双黑洞星图进度", model="gemini-embedding-2", task_type="RETRIEVAL_QUERY"
    )
    assert q_wire == "task: question answering | query: 双黑洞星图进度"
    assert (
        format_embedding_wire_text(q_wire, model="gemini-embedding-2", task_type="RETRIEVAL_QUERY")
        == q_wire
    )

    sim_wire = format_embedding_wire_text(
        "same meaning", model="gemini-embedding-2", task_type="SEMANTIC_SIMILARITY"
    )
    assert sim_wire == "task: sentence similarity | query: same meaning"
    assert (
        format_embedding_wire_text(
            sim_wire, model="gemini-embedding-2", task_type="SEMANTIC_SIMILARITY"
        )
        == sim_wire
    )

    doc_wire = format_embedding_wire_text(
        "raw passage", model="gemini-embedding-2", task_type="RETRIEVAL_DOCUMENT"
    )
    assert doc_wire == "title: none | text: raw passage"
    assert (
        format_embedding_wire_text(
            doc_wire, model="gemini-embedding-2", task_type="RETRIEVAL_DOCUMENT"
        )
        == doc_wire
    )
    titled = build_titled_doc_text("gemini-embedding-2", "DX4600", "Docker cutover")
    assert (
        format_embedding_wire_text(
            titled, model="gemini-embedding-2", task_type="RETRIEVAL_DOCUMENT"
        )
        == titled
    )

    # Legacy gemini-embedding-001 stays completely unprefixed
    assert (
        format_embedding_wire_text(
            "  raw query  ", model="gemini-embedding-001", task_type="RETRIEVAL_QUERY"
        )
        == "raw query"
    )
    assert (
        format_embedding_wire_text(
            "raw doc", model="gemini-embedding-001", task_type="RETRIEVAL_DOCUMENT"
        )
        == "raw doc"
    )


def test_effective_vertex_embedding_location_guard(tmp_path: Path, vault_key: str) -> None:
    s_ga_bad = _make_settings(
        tmp_path,
        vault_key,
        embedding_model="gemini-embedding-2",
        vertex_embedding_location="us-central1",
    )
    assert EmbeddingService(s_ga_bad).effective_vertex_embedding_location() == "global"

    s_ga_ok = _make_settings(
        tmp_path,
        vault_key,
        embedding_model="gemini-embedding-2",
        vertex_embedding_location="global",
    )
    assert EmbeddingService(s_ga_ok).effective_vertex_embedding_location() == "global"

    s_preview = _make_settings(
        tmp_path,
        vault_key,
        embedding_model="gemini-embedding-2-preview",
        vertex_embedding_location="us-central1",
    )
    assert EmbeddingService(s_preview).effective_vertex_embedding_location() == "us-central1"

    s_legacy = _make_settings(
        tmp_path,
        vault_key,
        embedding_model="gemini-embedding-001",
        vertex_embedding_location="us-central1",
    )
    assert EmbeddingService(s_legacy).effective_vertex_embedding_location() == "us-central1"

    s_legacy_global = _make_settings(
        tmp_path,
        vault_key,
        embedding_model="gemini-embedding-001",
        vertex_embedding_location="global",
    )
    assert EmbeddingService(s_legacy_global).effective_vertex_embedding_location() == "us-central1"


@pytest.mark.asyncio
async def test_batch_content_wrapping_unconditional_count_check_and_cache_isolation(
    tmp_path: Path, vault_key: str
) -> None:
    s_emb2 = _make_settings(tmp_path, vault_key, embedding_model="gemini-embedding-2")
    vault = Vault(vault_key)
    owner = OwnerStore(s_emb2, vault)
    owner.initialize()

    recorded_calls: list[tuple[str, Any, Any]] = []

    class _FakeModels:
        async def embed_content(self, *, model: str, contents: Any, config: Any) -> Any:
            recorded_calls.append((model, contents, config))
            wire = _extract_wire_texts(contents)
            return SimpleNamespace(
                embeddings=[
                    SimpleNamespace(
                        values=_deterministic_vec(t, s_emb2.embedding_dim),
                        statistics=SimpleNamespace(truncated=None),
                    )
                    for t in wire
                ]
            )

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=_FakeModels()))
    embedder = EmbeddingService(s_emb2, owner, vertex_client=fake_client)

    # 1. Batch len > 1 on Emb2 MUST wrap as list[types.Content]
    docs = [
        build_titled_doc_text(s_emb2.embedding_model, "Alpha", "First document"),
        "Second untitled document",
        "Third long doc " + ("z" * 11500),
    ]
    blobs = await embedder.embed_texts(docs, task_type="RETRIEVAL_DOCUMENT")
    assert len(blobs) == 3 and all(is_semantic_blob(b) for b in blobs)
    assert len(recorded_calls) == 1
    _model, sent_contents, _cfg = recorded_calls[0]
    assert isinstance(sent_contents, list)
    assert all(isinstance(item, types.Content) for item in sent_contents)
    sent_texts = _extract_wire_texts(sent_contents)
    assert sent_texts[0] == "title: Alpha | text: First document"
    assert sent_texts[1] == "title: none | text: Second untitled document"
    # Lifted 14,000-char cap preserves >8,000-char documents intact
    assert len(sent_texts[2]) > 11000

    # 2. embed_strict_batch handles truncated=None cleanly and wraps list[types.Content]
    strict_blobs = await embedder.embed_strict_batch(["strict one", "strict two"])
    assert len(strict_blobs) == 2 and all(is_semantic_blob(b) for b in strict_blobs)
    assert all(isinstance(item, types.Content) for item in recorded_calls[-1][1])
    assert recorded_calls[-1][2].auto_truncate is False

    # 3. Unconditional ValueError on len(embs) != len(texts) EVEN when strict=False!
    class _FusedBugModels:
        async def embed_content(self, *, model: str, contents: Any, config: Any) -> Any:
            # Simulates google-genai fused 1-vector bug for N=2 inputs
            return SimpleNamespace(
                embeddings=[
                    SimpleNamespace(
                        values=_deterministic_vec("fused", s_emb2.embedding_dim),
                        statistics=SimpleNamespace(truncated=False),
                    )
                ]
            )

    buggy_client = SimpleNamespace(aio=SimpleNamespace(models=_FusedBugModels()))
    with pytest.raises(ValueError, match="unexpected embedding count"):
        await embedder._call_client(
            buggy_client, ["doc1", "doc2"], "RETRIEVAL_DOCUMENT", strict=False
        )

    # embed_texts catches the error and refuses to assign a corrupted fused vector to out[0]
    buggy_embedder = EmbeddingService(s_emb2, owner, vertex_client=buggy_client)
    corrupted = await buggy_embedder.embed_texts(
        ["fresh doc a", "fresh doc b"], task_type="RETRIEVAL_DOCUMENT", use_owner_cache=False
    )
    assert corrupted == [None, None]

    # 4. Cache key isolation across models, dims, and query_task prefix schemes
    k_emb2_doc = embedder._hash_key(
        format_embedding_wire_text(
            "hello", model="gemini-embedding-2", task_type="RETRIEVAL_DOCUMENT"
        ),
        "RETRIEVAL_DOCUMENT",
    )
    s_001 = s_emb2.model_copy(update={"embedding_model": "gemini-embedding-001"})
    emb_001 = EmbeddingService(s_001, owner, vertex_client=fake_client)
    k_001_doc = emb_001._hash_key(
        format_embedding_wire_text(
            "hello", model="gemini-embedding-001", task_type="RETRIEVAL_DOCUMENT"
        ),
        "RETRIEVAL_DOCUMENT",
    )
    assert k_emb2_doc != k_001_doc

    q_qa = embedder._query_cache_key(
        format_embedding_wire_text(
            "hello",
            model="gemini-embedding-2",
            task_type="RETRIEVAL_QUERY",
            query_task="question answering",
        ),
        "RETRIEVAL_QUERY",
    )
    q_sr = embedder._query_cache_key(
        format_embedding_wire_text(
            "hello",
            model="gemini-embedding-2",
            task_type="RETRIEVAL_QUERY",
            query_task="search result",
        ),
        "RETRIEVAL_QUERY",
    )
    assert q_qa != q_sr
    await embedder.close()


@pytest.mark.asyncio
async def test_doc_doc_thresholds_follow_model(tmp_path: Path, vault_key: str) -> None:
    """Verify MMR, duplicate detection, and tombstone thresholds adapt by -0.03 on Emb2."""

    def _pair_at_cos(target: float, axis: int = 0) -> tuple[bytes, bytes]:
        v_a = [0.0] * 768
        v_b = [0.0] * 768
        v_a[axis] = 1.0
        v_b[axis] = target
        v_b[axis + 1] = float(np.sqrt(1.0 - target**2))
        a = pack_semantic_vector(v_a)
        b = pack_semantic_vector(v_b)
        sim = cosine_similarity_blobs(a, b)
        assert sim is not None and abs(sim - target) < 0.002
        return a, b

    # 1. Duplicate facts: cos=0.845 is between Emb2 same_topic (0.83) and Emb001 (0.86)
    v_dup_a, v_dup_b = _pair_at_cos(0.845, axis=0)
    # 2. Tombstone gate: cos=0.765 is between Emb2 (0.75) and Emb001 (0.78)
    v_tomb_a, v_tomb_b = _pair_at_cos(0.765, axis=4)
    # 3. MMR diversity gate: cos=0.865 is between Emb2 (0.85) and Emb001 (0.88)
    v_mmr_a, v_mmr_b = _pair_at_cos(0.865, axis=8)

    vault = Vault(vault_key)
    for model, is_emb2 in (("gemini-embedding-001", False), ("gemini-embedding-2", True)):
        sub = tmp_path / model
        s = _make_settings(sub, vault_key, embedding_model=model)
        owner = OwnerStore(s, vault)
        owner.initialize()
        fa = owner.record_fact(
            source="test",
            topic="Dup Topic",
            text="Alpha unique wording",
            category="fact",
            embedding=v_dup_a,
            now=1700000100.0,
        )
        fb = owner.record_fact(
            source="test",
            topic="Dup Topic",
            text="Beta different wording",
            category="fact",
            embedding=v_dup_b,
            now=1700000200.0,
        )
        retriever = HybridRetriever(s, owner)
        svc_stub = SimpleNamespace(
            s=s,
            owner=owner,
            world=SimpleNamespace(db_path=sub / "world.sqlite3"),
            sessions=SimpleNamespace(sessions_dir=sub / "sessions"),
            retriever=retriever,
        )
        diag = MemoryDiagnostics(svc_stub)
        fa_full = owner.get_fact(fa["id"])
        fb_full = owner.get_fact(fb["id"])
        assert fa_full is not None and fb_full is not None
        active = [(fa_full, v_dup_a, "semantic"), (fb_full, v_dup_b, "semantic")]
        _rep, dup_pairs = diag._check_duplicate_facts_with_pairs(active)
        assert bool(dup_pairs) is is_emb2

        # Tombstone gate check
        sess_mgr = SessionStoreManager(s, vault)
        scope = "surf:onebot:bot1:group:777777"
        created = sess_mgr.record_chronicle(
            scope,
            topic="Old Slang",
            text="original phrasing",
            category="slang",
            embedding=v_tomb_a,
            created_at=1700000100.0,
        )
        ver = sess_mgr.view(scope)["version"]
        sess_mgr.edit_many(scope, version=ver, edits=[{"id": created["id"], "action": "delete"}])
        re_res = sess_mgr.record_chronicle(
            scope,
            topic="Different Topic",
            text="completely new phrasing",
            category="slang",
            embedding=v_tomb_b,
            created_at=1700000200.0,
        )
        assert re_res["recorded"] is (not is_emb2)

        # MMR gate check
        owner_mmr = OwnerStore(_make_settings(sub / "mmr", vault_key, embedding_model=model), vault)
        owner_mmr.initialize()
        f1 = owner_mmr.record_fact(
            source="test",
            topic="MMR A",
            text="First item for MMR check",
            category="fact",
            embedding=v_mmr_a,
            now=1700000100.0,
        )
        f2 = owner_mmr.record_fact(
            source="test",
            topic="MMR B",
            text="Second item for MMR check",
            category="fact",
            embedding=v_mmr_b,
            now=1700000200.0,
        )
        retr_mmr = HybridRetriever(owner_mmr.s, owner_mmr)
        snap = retr_mmr._get_snapshot(1700000300.0)
        pool = [(f"facts:{f1['id']}", 0.90, 0), (f"facts:{f2['id']}", 0.85, 0)]
        thresh = doc_doc_cos_threshold(MMR_SIM_THRESHOLD, model)
        ranked = retr_mmr._mmr_rerank(pool, snap, limit=2, sim_threshold=thresh)
        pen = ranked[1][3]
        assert (pen > 0.0) is is_emb2


@pytest.mark.asyncio
async def test_migrate_embeddings_v2_end_to_end_multi_zone(
    tmp_path: Path,
    vault_key: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full end-to-end test of scripts/migrate_embeddings_v2.py across all zones + verify-only."""
    data_dir = tmp_path / "data"
    s_old = _make_settings(
        tmp_path,
        vault_key,
        memory_data_dir=data_dir,
        embedding_model="gemini-embedding-001",
        vertex_embedding_location="us-central1",
        agy_index_enabled=True,
    )
    vault = Vault(vault_key)
    owner = OwnerStore(s_old, vault)
    owner.initialize()
    sessions = SessionStoreManager(s_old, vault)
    workspaces = WorkspaceStoreManager(s_old, vault)

    old_vec = pack_semantic_vector([1.0, 0.0] + [0.0] * 766)

    # 1. Seed OwnerStore: notebook, notes, active + superseded facts, pending candidate,
    #    events (AGY source so AgyIndex has passages & context links), and old 001 cache.
    nb = owner.add_notebook_entry(section="manual_memo", title="Memo Title", content="Memo body")
    owner.update_notebook_vector(nb["entry"]["id"], old_vec)

    owner.upsert_note_doc(slug="design-note", title="Design", category="arch", content="Note body")
    owner.update_note_vector("design-note", old_vec)

    ep_ev = owner.ingest_event(
        event_id="ev_agy_1",
        dedupe_key="agy-1",
        source_client="antigravity_mac",
        conversation_id="conv_migr_1",
        tag="infra",
        user_text="先确认 DX4600 向量迁移计划",
        assistant_text="好的，我们会保留 Layer 0 不可变触发器并全量升级至 768 维。",
        metadata={"user_step": 1, "assistant_step": 2},
        embedding=old_vec,
        timestamp_utc=1700000100.0,
    )
    owner.ingest_event(
        event_id="ev_agy_2",
        dedupe_key="agy-2",
        source_client="antigravity_mac",
        conversation_id="conv_migr_1",
        tag="infra",
        user_text="继续吧，记得处理历史 superseded facts",
        assistant_text="明白，迁移脚本会同时更新 active 和 superseded 事实向量。",
        metadata={"user_step": 3, "assistant_step": 4, "previous_user_step": 1},
        embedding=old_vec,
        timestamp_utc=1700000200.0,
    )

    f_old = owner.record_fact(
        source="test",
        topic="Embedding Model",
        text="Using gemini-embedding-001 on us-central1",
        category="decision",
        evidence_event_ids=[ep_ev["id"]],
        embedding=old_vec,
        now=1700000150.0,
    )
    f_new = owner.record_fact(
        source="test",
        topic="Embedding Model",
        text="Upgrading to gemini-embedding-2 on global",
        category="decision",
        supersede_id=f_old["id"],
        evidence_event_ids=[ep_ev["id"]],
        embedding=old_vec,
        now=1700000250.0,
    )
    assert owner.get_fact(f_old["id"])["superseded_by"] == f_new["id"]

    # Seed pending fact_candidate with old semantic vector
    owner.import_fact_candidates(
        [
            {
                "id": "fc_pending_1",
                "topic": "Pending Topic",
                "text": "Candidate staged before cutover",
                "category": "fact",
                "embedding": old_vec,
            }
        ],
        batch_id="batch_pre",
        now=1700000260.0,
    )

    # Seed old 001 cache entry to verify --prune-old-cache
    owner.put_cached_embedding(
        "legacy_hash_001", model="gemini-embedding-001", dim=768, raw_vec=old_vec
    )

    # Record Layer 0 raw payload hashes before migration to verify strict immutability
    with owner._connect(readonly=True) as conn:
        ev_before = {
            str(r["id"]): (bytes(r["payload_blob"]), str(r["verbatim_sha256"]))
            for r in conn.execute("SELECT id, payload_blob, verbatim_sha256 FROM events").fetchall()
        }

    # 2. Seed Zone 1 session DB: active chronicle + locked tombstone
    scope = "surf:onebot:bot1:group:999999"
    old_vec_tomb = pack_semantic_vector([0.0, 1.0] + [0.0] * 766)
    sessions.record_chronicle(
        scope,
        topic="群聊部署梗",
        text="DX4600 一键稳如老狗",
        category="slang",
        tags=["dx4600"],
        embedding=old_vec,
        created_at=1700000300.0,
    )
    tomb = sessions.record_chronicle(
        scope,
        topic="废弃口癖",
        text="已经删掉的旧梗",
        category="slang",
        tags=["old"],
        embedding=old_vec_tomb,
        created_at=1700000310.0,
    )
    v_before = sessions.view(scope)["version"]
    sessions.edit_many(scope, version=v_before, edits=[{"id": tomb["id"], "action": "delete"}])
    with sessions._open_or_init(scope, create=False, readonly=True)[0] as sconn:
        sess_updated_before = {
            str(r["id"]): float(r["updated"])
            for r in sconn.execute("SELECT id, updated FROM chronicle_events").fetchall()
        }
        sess_ver_before = int(
            sconn.execute("SELECT version FROM rolling_state WHERE singleton=1").fetchone()[
                "version"
            ]
        )

    # 3. Seed Zone V2 workspace DB: active + superseded entries (record updated_at & cursor!)
    ws_id = "github.com/fireopalus/hakimi-memory"
    w1 = workspaces.record_entry(
        ws_id,
        kind="decision",
        harness="antigravity",
        summary="Original embedding architecture",
        body="Used gemini-embedding-001 initially",
        tags=["embedding"],
        embedding=old_vec,
        now=1700000400.0,
    )["entry"]
    w2 = workspaces.record_entry(
        ws_id,
        kind="decision",
        harness="codex",
        summary="Emb2 cutover architecture",
        body="Switch to gemini-embedding-2 at global 768d",
        tags=["embedding", "emb2"],
        embedding=old_vec,
        now=1700000500.0,
    )["entry"]
    workspaces.supersede_entry(ws_id, w1["id"], superseded_by=w2["id"], now=1700000550.0)
    with workspaces._open_or_init(ws_id, create=False, readonly=True)[0] as wconn:
        ws_cursor_before = int(
            wconn.execute("SELECT cursor FROM workspace_meta WHERE singleton=1").fetchone()[
                "cursor"
            ]
        )
        ws_updated_before = {
            str(r["id"]): float(r["updated_at"])
            for r in wconn.execute("SELECT id, updated_at FROM workspace_entries").fetchall()
        }

    # 4. Run migration on gemini-embedding-2 with a fake Vertex client injecting 1 transient failure
    s_new = _make_settings(
        tmp_path,
        vault_key,
        memory_data_dir=data_dir,
        embedding_model="gemini-embedding-2",
        vertex_embedding_location="global",
        embedding_query_task="question answering",
        agy_index_enabled=True,
    )
    seen_models: list[str] = []
    flaky_once = {"done": False}

    class _MigrFakeModels:
        async def embed_content(self, *, model: str, contents: Any, config: Any) -> Any:
            seen_models.append(model)
            if not flaky_once["done"]:
                flaky_once["done"] = True
                raise TimeoutError("transient 503")
            wire = _extract_wire_texts(contents)
            if len(wire) > 1:
                assert all(isinstance(c, types.Content) for c in contents)
            return SimpleNamespace(
                embeddings=[
                    SimpleNamespace(
                        values=_deterministic_vec(f"emb2::{t}", s_new.embedding_dim),
                        statistics=SimpleNamespace(truncated=None),
                    )
                    for t in wire
                ]
            )

    fake_vertex = SimpleNamespace(aio=SimpleNamespace(models=_MigrFakeModels()))
    owner_new = OwnerStore(s_new, vault)
    embedder_new = EmbeddingService(s_new, owner_new, vertex_client=fake_vertex)

    report = await run_migration(
        s_new,
        concurrency=2,
        batch_size=2,
        verify_only=False,
        prune_old_cache=True,
        embedder=embedder_new,
        backoff_base=0.001,
    )
    await embedder_new.close()

    assert report["verified"] is True
    assert report["status"] == "ok"
    assert report["target_spec"] == expected_embedding_spec(s_new)
    assert report["migration"]["total_failed"] == 0
    assert report["migration"]["pruned_old_cache_rows"] == 1
    assert report["migration"]["owner"]["facts"]["active_updated"] == 1
    assert report["migration"]["owner"]["facts"]["superseded_updated"] == 1
    assert report["migration"]["owner"]["events"]["updated"] == 2
    assert report["migration"]["owner"]["fact_candidates"]["reembedded"] == 1
    assert report["migration"]["sessions"]["active_updated"] == 1
    assert report["migration"]["sessions"]["tombstones_reembedded"] == 1
    assert report["migration"]["workspaces"]["entries_updated"] == 2
    assert report["migration"]["agy_index"]["pending"] == 0
    assert report["migration"]["agy_index"]["drained"] > 0

    # Privacy check: ZERO private text, topics, entity names, scopes, or record IDs in JSON output!
    serialized = json.dumps(report, ensure_ascii=False)
    for forbidden in (
        "DX4600",
        "ev_agy_1",
        "fc_pending_1",
        "surf:onebot:bot1:group:999999",
        "github.com/fireopalus/hakimi-memory",
        "群聊部署梗",
        "Memo Title",
        "Embedding Model",
    ):
        assert forbidden not in serialized

    # Verify OwnerStore: spec saved, old cache pruned, BOTH active & superseded vectors changed,
    # and Layer 0 payload_blob & verbatim_sha256 strictly unchanged!
    assert owner_new.get_embedding_spec() == expected_embedding_spec(s_new)
    with owner_new._connect(readonly=True) as conn:
        for r in conn.execute("SELECT id, payload_blob, verbatim_sha256, vector_blob FROM events"):
            assert (bytes(r["payload_blob"]), str(r["verbatim_sha256"])) == ev_before[str(r["id"])]
            vec = try_open_vector_blob(vault, f"owner:event_vec:{r['id']}", r["vector_blob"])
            assert vec is not None and vec != old_vec

        for fid in (f_old["id"], f_new["id"]):
            row = conn.execute(
                "SELECT vector_blob, vector_kind FROM semantic_facts WHERE id=?", (fid,)
            ).fetchone()
            assert row["vector_kind"] == "semantic"
            vec = try_open_vector_blob(vault, f"owner-memory:v:{fid}", row["vector_blob"])
            assert vec is not None and vec != old_vec

        old_cache_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM embedding_cache WHERE model='gemini-embedding-001'"
            ).fetchone()[0]
        )
        assert old_cache_cnt == 0

    # Verify Zone 1: updated preserved, rolling_state.version bumped once, vectors updated!
    with sessions._open_or_init(scope, create=False, readonly=True)[0] as sconn:
        sess_ver_after = int(
            sconn.execute("SELECT version FROM rolling_state WHERE singleton=1").fetchone()[
                "version"
            ]
        )
        assert sess_ver_after == sess_ver_before + 1
        shash = sessions.db_path(scope)[1]
        for r in sconn.execute("SELECT id, updated, vector FROM chronicle_events"):
            assert float(r["updated"]) == sess_updated_before[str(r["id"])]
            vec = try_open_vector_blob(vault, f"session:{shash}:v:{r['id']}", r["vector"])
            assert vec is not None and vec not in {old_vec, old_vec_tomb}

    # Verify Zone V2: updated_at and workspace_meta.cursor strictly preserved, vectors updated!
    with workspaces._open_or_init(ws_id, create=False, readonly=True)[0] as wconn:
        ws_cursor_after = int(
            wconn.execute("SELECT cursor FROM workspace_meta WHERE singleton=1").fetchone()[
                "cursor"
            ]
        )
        assert ws_cursor_after == ws_cursor_before
        whash = workspaces.db_path(ws_id)[1]
        for r in wconn.execute(
            "SELECT id, updated_at, vector_blob, vector_kind FROM workspace_entries"
        ):
            assert float(r["updated_at"]) == ws_updated_before[str(r["id"])]
            assert r["vector_kind"] == "semantic"
            vec = try_open_vector_blob(
                vault, f"workspace:{whash}:workspace_entries:vector:{r['id']}", r["vector_blob"]
            )
            assert vec is not None and vec != old_vec
            arr = semantic_blob_to_numpy(vec)
            assert arr is not None and arr.size == 768

    # Verify --verify-only CLI exits 0 with verified=True and does not write!
    verify_report = await run_migration(s_new, verify_only=True)
    assert verify_report["verified"] is True
    assert verify_report["migration"]["skipped"] is True

    monkeypatch.setenv("HAKIMI_MEMORY_ENCRYPTION_KEY", vault_key)
    monkeypatch.setenv("HAKIMI_AGY_INDEX_ENABLED", "true")
    monkeypatch.setenv("HAKIMI_VERTEX_ENABLED", "false")
    rc = await asyncio.to_thread(migrate_main, ["--data-dir", str(data_dir), "--verify-only"])
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["verified"] is True
    assert cli_payload["verify_only"] is True
    assert cli_payload["verification"]["agy_index"]["pending"] == 0


@pytest.mark.asyncio
async def test_agy_index_emb2_key_isolation_and_strict_batch_fallback(
    tmp_path: Path, vault_key: str
) -> None:
    vault = Vault(vault_key)
    s_001 = _make_settings(tmp_path / "a001", vault_key, embedding_model="gemini-embedding-001")
    s_emb2 = _make_settings(tmp_path / "aemb2", vault_key, embedding_model="gemini-embedding-2")
    o_001 = OwnerStore(s_001, vault)
    o_emb2 = OwnerStore(s_emb2, vault)
    o_001.initialize()
    o_emb2.initialize()

    idx_001 = AgyIndex(o_001)
    idx_emb2 = AgyIndex(o_emb2)
    assert idx_001._key("same passage") != idx_emb2._key("same passage")

    o_emb2.ingest_event(
        event_id="ev_batch_1",
        dedupe_key="b1",
        source_client="antigravity_mac",
        conversation_id="conv_b",
        user_text="第一个段落内容",
        assistant_text="第一段回复",
        metadata={"user_step": 1, "assistant_step": 2},
    )
    o_emb2.ingest_event(
        event_id="ev_batch_2",
        dedupe_key="b2",
        source_client="antigravity_mac",
        conversation_id="conv_b",
        user_text="第二个段落内容",
        assistant_text="第二段回复",
        metadata={"user_step": 3, "assistant_step": 4, "previous_user_step": 1},
    )

    batch_calls: list[list[str]] = []
    single_calls: list[str] = []
    vec_ok = pack_semantic_vector([1.0] + [0.0] * 767)

    async def _batch_ok(texts: list[str]) -> list[bytes]:
        batch_calls.append(list(texts))
        return [vec_ok for _ in texts]

    async def _single_never(text: str) -> bytes:
        single_calls.append(text)
        return vec_ok

    written = await idx_emb2.backfill(
        SimpleNamespace(embed_strict_batch=_batch_ok, embed_strict=_single_never),
        limit=32,
    )
    assert written >= 2
    assert len(batch_calls) == 1
    assert len(single_calls) == 0
    assert idx_emb2.view.stats()["pending"] == 0

    # Verify per-item fallback when embed_strict_batch raises
    o_emb2.ingest_event(
        event_id="ev_batch_3",
        dedupe_key="b3",
        source_client="antigravity_mac",
        conversation_id="conv_b",
        user_text="第三段触发回退",
        assistant_text="第三段回复",
        metadata={"user_step": 5, "assistant_step": 6, "previous_user_step": 3},
    )

    async def _batch_fail(texts: list[str]) -> list[bytes]:
        raise RuntimeError("simulated batch failure")

    async def _single_ok(text: str) -> bytes:
        single_calls.append(text)
        return vec_ok

    written_fb = await idx_emb2.backfill(
        SimpleNamespace(embed_strict_batch=_batch_fail, embed_strict=_single_ok),
        limit=32,
    )
    assert written_fb >= 1
    assert len(single_calls) == written_fb
    assert idx_emb2.view.stats()["pending"] == 0


def test_vault_payloads_and_fts_never_store_inline_prefixes(tmp_path: Path, vault_key: str) -> None:
    s = _make_settings(tmp_path, vault_key, embedding_model="gemini-embedding-2")
    vault = Vault(vault_key)
    owner = OwnerStore(s, vault)
    owner.initialize()

    ev = owner.ingest_event(
        event_id="ev_hygiene",
        dedupe_key="hygiene-1",
        tag="infra",
        user_text="原始用户提问",
        assistant_text="原始助手回答",
    )
    fact = owner.record_fact(
        source="test",
        topic="Hygiene Topic",
        text="Clean fact text without wire prefix",
        category="fact",
        evidence_event_ids=[ev["id"]],
    )
    stored_ev = owner.get_event(ev["id"])
    stored_fact = owner.get_fact(fact["id"])
    assert stored_ev is not None
    assert stored_fact is not None
    assert "title:" not in stored_ev["dialogue"]["user"]
    assert "title:" not in stored_ev["dialogue"]["assistant"]
    assert "title:" not in stored_fact["topic"]
    assert "title:" not in stored_fact["text"]

    # Backfill job carries wire prefix strictly in memory for embedding, never in SQLite!
    jobs = {j.layer: j.text for j in owner.select_backfill_jobs(limit=10)}
    assert jobs["events"].startswith("title: infra | text: ")
    assert jobs["facts"].startswith("title: Hygiene Topic | text: ")
