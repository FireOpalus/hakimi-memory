"""Tests for notebook/notes E1 vectors, DB migration, head+tail sampling, query cache, coverage."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.pipeline.embedder import EmbeddingService
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.owner_store import OwnerStore, sample_head_tail_text
from hakimi_memory.vault import (
    Vault,
    hash_vector_192,
    is_semantic_blob,
    pack_semantic_vector,
    try_open_vector_blob,
)

from .conftest import ADMIN_TOKEN, OWNER_TOKEN, FakeLLMProvider

BASE_TS = 1_800_000_000.0


def _make_settings(tmp_path: Path, vault_key: str) -> Settings:
    return Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        local_export_dir=tmp_path / "exports",
        local_backup_dir=tmp_path / "backups",
    )


def _make_service(
    tmp_path: Path,
    vault_key: str,
    *,
    embedder: Any | None = None,
) -> MemoryService:
    s = _make_settings(tmp_path, vault_key)
    emb = embedder if embedder is not None else SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    router = LLMRouter(
        s,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s, embedder=emb, llm_router=router)
    svc.initialize()
    return svc


# ---------------------------------------------------------------------------
# 1. Live Schema Migration from Pre-Existing DB (Zero Data Loss, Idempotent)
# ---------------------------------------------------------------------------


def test_live_schema_migration_adds_vector_columns_without_data_loss(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key)
    vault = Vault(vault_key)
    s.memory_data_dir.mkdir(parents=True, exist_ok=True)
    db_path = s.owner_db_path

    # Build a legacy owner.sqlite3 without vector_blob / vector_kind on notebook & notes tables
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta_state(key, value) VALUES ('cursor', '7');
            CREATE TABLE events (
                id TEXT PRIMARY KEY, seq INTEGER NOT NULL, dedupe_key TEXT UNIQUE NOT NULL,
                source_client TEXT NOT NULL, conversation_id TEXT NOT NULL DEFAULT '',
                timestamp_utc REAL NOT NULL, local_date TEXT NOT NULL,
                tag_digest TEXT NOT NULL DEFAULT '', payload_blob BLOB NOT NULL,
                verbatim_sha256 TEXT NOT NULL, archive_state TEXT NOT NULL DEFAULT 'active',
                batch_id TEXT, vector_blob BLOB, vector_kind TEXT NOT NULL DEFAULT 'none',
                created_at REAL NOT NULL
            );
            CREATE TABLE notebook_entries (
                id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, section TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 1, sort_order INTEGER NOT NULL DEFAULT 1000,
                payload_blob BLOB NOT NULL, content_sha256 TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE notes_docs (
                id TEXT PRIMARY KEY, slug TEXT UNIQUE NOT NULL,
                category TEXT NOT NULL DEFAULT 'general', payload_blob BLOB NOT NULL,
                content_sha256 TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            """
        )
        ev_payload = vault.seal(
            "owner:event:mem_legacy_ev_1",
            {
                "dialogue": {"user": "旧库原话不能被改动", "assistant": "严格保持不可变"},
                "verbatim": 'BOISER: "旧库原话不能被改动"\n哈基米: "严格保持不可变"',
                "tag": "legacy",
                "timestamp": "2026-12-01 12:00:00",
                "metadata": {},
            },
        )
        ev_sha = hashlib.sha256(
            'BOISER: "旧库原话不能被改动"\n哈基米: "严格保持不可变"'.encode()
        ).hexdigest()
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "mem_legacy_ev_1",
                1,
                "legacy-dk-1",
                "antigravity_mac",
                "c1",
                BASE_TS - 100.0,
                "2026-12-01",
                "td",
                ev_payload,
                ev_sha,
                "active",
                None,
                None,
                "none",
                BASE_TS - 100.0,
            ),
        )

        nb_content = "DX4600 永远只绑定局域网 IPv4，严禁暴露公网 IPv6。"
        nb_blob = vault.seal(
            "owner:notebook:nb_legacy_1",
            {
                "title": "安全红线",
                "content": nb_content,
                "tags": ["security"],
                "source_client": "antigravity_mac",
                "original_heading": "",
            },
        )
        conn.execute(
            "INSERT INTO notebook_entries VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "nb_legacy_1",
                "nb:legacy:1",
                "pinned_contract",
                1,
                10,
                nb_blob,
                hashlib.sha256(nb_content.encode()).hexdigest(),
                BASE_TS - 50.0,
                BASE_TS - 50.0,
            ),
        )

        note_content = "# 迁移测试笔记\n旧数据库中的 Markdown 笔记内容。"
        note_blob = vault.seal(
            "owner:note:doc_legacy_1",
            {
                "title": "迁移测试笔记",
                "content": note_content,
                "tags": ["migration"],
                "source_client": "antigravity_mac",
            },
        )
        conn.execute(
            "INSERT INTO notes_docs VALUES (?,?,?,?,?,?,?)",
            (
                "doc_legacy_1",
                "legacy-migration-note",
                "code",
                note_blob,
                hashlib.sha256(note_content.encode()).hexdigest(),
                BASE_TS - 40.0,
                BASE_TS - 40.0,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # Open with OwnerStore -> triggers idempotent migration
    store = OwnerStore(s, vault)
    store.initialize()
    # Second initialization on fresh OwnerStore instance must also be a clean no-op
    store2 = OwnerStore(s, vault)
    store2.initialize()

    # Verify columns and indexes exist
    rconn = store._connect(readonly=True)
    try:
        nb_cols = {str(r["name"]) for r in rconn.execute("PRAGMA table_info(notebook_entries)")}
        note_cols = {str(r["name"]) for r in rconn.execute("PRAGMA table_info(notes_docs)")}
        assert {"vector_blob", "vector_kind"} <= nb_cols
        assert {"vector_blob", "vector_kind"} <= note_cols
        idx_names = {
            str(r["name"])
            for r in rconn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_notebook_vkind" in idx_names
        assert "idx_notes_vkind" in idx_names
        # Layer 0 raw payload_blob is byte-for-byte untouched
        ev_row = rconn.execute(
            "SELECT payload_blob, verbatim_sha256 FROM events WHERE id='mem_legacy_ev_1'"
        ).fetchone()
        assert bytes(ev_row["payload_blob"]) == ev_payload
        assert str(ev_row["verbatim_sha256"]) == ev_sha
    finally:
        rconn.close()

    # Existing rows survived intact with vector_kind='none' and vec=None
    nb_vecs = store.load_all_notebook_vectors()
    assert len(nb_vecs) == 1
    assert nb_vecs[0][0]["id"] == "nb_legacy_1"
    assert nb_vecs[0][0]["content"] == nb_content
    assert nb_vecs[0][0]["vector_kind"] == "none"
    assert nb_vecs[0][1] is None

    note_vecs = store.load_all_notes_vectors()
    assert len(note_vecs) == 1
    assert note_vecs[0][0]["id"] == "doc_legacy_1"
    assert note_vecs[0][0]["slug"] == "legacy-migration-note"
    assert note_vecs[0][0]["content"] == note_content
    assert note_vecs[0][0]["vector_kind"] == "none"
    assert note_vecs[0][1] is None


# ---------------------------------------------------------------------------
# 2. Notebook & Notes Backfill, Vector Load/Update, Fernet Context & Invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notebook_and_notes_backfill_load_and_content_change_invalidation(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    mutations: list[tuple[str, str]] = []
    svc.owner._mutation_cb = lambda layer, item_id: mutations.append((layer, item_id))

    nb_res = svc.owner.add_notebook_entry(
        section="pinned_contract",
        title="核心架构契约",
        content="所有向量均以 Fernet 密文存储，绝不落盘明文。",
        tags=("security", "vault"),
        pinned=True,
    )
    nb_id = nb_res["entry"]["id"]
    assert nb_res["entry"]["vector_kind"] == "none"

    note_res = svc.owner.upsert_note_doc(
        slug="architecture-memo",
        category="code",
        title="记忆系统架构速记",
        content="Zone 2 与 Zone 1 物理分库隔离。",
        tags=("architecture",),
    )
    doc_id = note_res["doc"]["id"]
    assert note_res["doc"]["vector_kind"] == "none"

    # Also add an unvectorized event to verify notebook & notes are prioritized ahead of events
    svc.owner.ingest_event(
        event_id="ev_priority_1",
        dedupe_key="prio-1",
        user_text="普通聊天消息",
        assistant_text="普通回复",
        embedding=None,
    )

    cands = svc.owner.select_backfill_candidates(limit=10)
    layers = [c[0] for c in cands]
    assert layers[:2] == ["notebook", "notes"]
    assert layers[2] == "events"
    assert cands[0][1] == nb_id
    assert "核心架构契约" in cands[0][2] and "security" in cands[0][2]
    assert cands[1][1] == doc_id
    assert "记忆系统架构速记" in cands[1][2] and "code" in cands[1][2]

    # Invalid / legacy blobs must be rejected without cursor bump
    cur_before = svc.owner.cursor()
    assert svc.owner.update_notebook_vector(nb_id, hash_vector_192("bad")) is False
    assert svc.owner.update_note_vector(doc_id, b"not-e1") is False
    assert svc.owner.update_notebook_vector("nb_missing", pack_semantic_vector([1.0, 0.0])) is False
    assert svc.owner.update_note_vector("slug_missing", pack_semantic_vector([1.0, 0.0])) is False
    assert svc.owner.cursor() == cur_before

    # Run background worker backfill pass -> embeds notebook, notes, and event
    mutations.clear()
    updated = await svc.workers.run_backfill_pass(limit=10)
    assert updated == 3
    assert svc.owner.cursor() >= cur_before + 2
    assert ("notebook", nb_id) in mutations
    assert ("notes", doc_id) in mutations
    assert svc.owner.select_backfill_candidates(limit=10) == []

    # Verify load_all_notebook_vectors & load_all_notes_vectors match list_* dicts + valid E1 blobs
    nb_list = svc.owner.list_notebook_entries()
    nb_vecs = svc.owner.load_all_notebook_vectors()
    assert len(nb_vecs) == 1
    assert nb_vecs[0][0] == nb_list[0]
    assert nb_vecs[0][0]["vector_kind"] == "semantic"
    assert is_semantic_blob(nb_vecs[0][1])

    note_list = svc.owner.list_note_docs()
    note_vecs = svc.owner.load_all_notes_vectors()
    assert len(note_vecs) == 1
    assert note_vecs[0][0] == note_list[0]
    assert note_vecs[0][0]["vector_kind"] == "semantic"
    assert is_semantic_blob(note_vecs[0][1])

    # Verify Fernet sealing context directly in SQLite (gAAAAA ciphertext, context-bound!)
    conn = svc.owner._connect(readonly=True)
    try:
        nb_row = conn.execute(
            "SELECT vector_blob FROM notebook_entries WHERE id=?", (nb_id,)
        ).fetchone()
        nb_raw_blob = bytes(nb_row["vector_blob"])
        note_row = conn.execute(
            "SELECT vector_blob FROM notes_docs WHERE id=?", (doc_id,)
        ).fetchone()
        note_raw_blob = bytes(note_row["vector_blob"])
        assert nb_raw_blob.startswith(b"gAAAAA")
        assert note_raw_blob.startswith(b"gAAAAA")
        assert (
            try_open_vector_blob(svc.vault, f"owner:notebook_vec:{nb_id}", nb_raw_blob)
            == (nb_vecs[0][1])
        )
        assert try_open_vector_blob(svc.vault, "owner:notebook_vec:wrong", nb_raw_blob) is None
        assert (
            try_open_vector_blob(svc.vault, f"owner:note_vec:{doc_id}", note_raw_blob)
            == (note_vecs[0][1])
        )
        assert try_open_vector_blob(svc.vault, "owner:note_vec:wrong", note_raw_blob) is None
    finally:
        conn.close()

    # update_note_vector also works by slug and uses canonical doc_id context!
    custom_vec = pack_semantic_vector([0.6, 0.8] + [0.0] * (EMBEDDING_DIM - 2))
    cur_pre_slug = svc.owner.cursor()
    assert svc.owner.update_note_vector("architecture-memo", custom_vec) is True
    assert svc.owner.cursor() == cur_pre_slug + 1
    assert svc.owner.load_all_notes_vectors()[0][1] == custom_vec

    # Metadata-only notebook edit (pinned toggle, same content/title/tags) keeps E1 vector
    svc.owner.update_notebook_entry(nb_id, pinned=False)
    assert svc.owner.load_all_notebook_vectors()[0][0]["vector_kind"] == "semantic"

    # Content change invalidates notebook & note vectors so backfill re-embeds them
    svc.owner.update_notebook_entry(nb_id, content="修订后的契约内容：新增双端冷备校验。")
    nb_after = svc.owner.load_all_notebook_vectors()[0]
    assert nb_after[0]["vector_kind"] == "none"
    assert nb_after[1] is None

    svc.owner.upsert_note_doc(
        slug="architecture-memo",
        content="追加新的检索优化结论。",
        mode="append",
    )
    note_after = svc.owner.load_all_notes_vectors()[0]
    assert note_after[0]["vector_kind"] == "none"
    assert note_after[1] is None

    re_cands = svc.owner.select_backfill_candidates(limit=10)
    assert [(layer, iid) for layer, iid, _ in re_cands] == [("notebook", nb_id), ("notes", doc_id)]

    # Passing optional embedding directly during add/upsert stores semantic immediately
    direct_vec = emb.embed_sync("直接写入语义向量")
    nb_direct = svc.owner.add_notebook_entry(
        section="preference",
        title="直写向量测试",
        content="创建时直接传入 E1 语义向量。",
        embedding=direct_vec,
    )
    assert nb_direct["entry"]["vector_kind"] == "semantic"
    note_direct = svc.owner.upsert_note_doc(
        slug="direct-embed-note",
        content="创建笔记时直接传入 E1 向量。",
        embedding=direct_vec,
    )
    assert note_direct["doc"]["vector_kind"] == "semantic"


# ---------------------------------------------------------------------------
# 3. Head+Tail Sampling for Long Events (Boundary Cases + Backfill Integration)
# ---------------------------------------------------------------------------


def test_sample_head_tail_text_boundaries_and_event_backfill(
    tmp_path: Path, vault_key: str
) -> None:
    assert sample_head_tail_text("") == ""
    assert sample_head_tail_text("short text") == "short text"
    exact = "A" * 1500
    assert sample_head_tail_text(exact) == exact

    # 1501 chars -> head 1000 + "\n...\n" + tail 500
    long_text = ("H" * 1000) + ("M" * 500) + "T"
    sampled = sample_head_tail_text(long_text)
    assert sampled == f"{'H' * 1000}\n...\n{'M' * 499}T"

    # Zero-tail / zero-head / zero-max edge cases (guard against Python [-0:] slice bug!)
    assert sample_head_tail_text("abcdef", max_chars=0) == ""
    assert sample_head_tail_text("abcdef", max_chars=3, head_chars=2, tail_chars=0) == "ab"
    assert sample_head_tail_text("abcdef", max_chars=3, head_chars=0, tail_chars=2) == "ef"
    assert sample_head_tail_text("abcdef", max_chars=3, head_chars=0, tail_chars=0) == "abc"

    # Integration with OwnerStore.select_backfill_candidates for long dialogues
    s = _make_settings(tmp_path, vault_key)
    store = OwnerStore(s, Vault(vault_key))
    store.initialize()

    long_user = "USER_OPENING_TOPIC " + ("x" * 6400) + " USER_FINAL_QUESTION_END"
    long_asst = "ASST_INTRO_ANALYSIS " + ("y" * 6400) + " ASST_FINAL_CONCLUSION_42"
    ev = store.ingest_event(
        event_id="ev_long_dialogue",
        dedupe_key="long-dlg-1",
        tag="research",
        user_text=long_user,
        assistant_text=long_asst,
        embedding=None,
    )

    cands = store.select_backfill_candidates(limit=5)
    assert len(cands) == 1
    layer, item_id, text_to_embed = cands[0]
    assert layer == "events"
    assert item_id == ev["id"]
    assert text_to_embed.startswith("title: research | text: ")
    assert "USER_OPENING_TOPIC" in text_to_embed
    assert "USER_FINAL_QUESTION_END" in text_to_embed
    assert "ASST_INTRO_ANALYSIS" in text_to_embed
    assert "ASST_FINAL_CONCLUSION_42" in text_to_embed
    assert "\n...\n" in text_to_embed


# ---------------------------------------------------------------------------
# 4. Query Embedding Short-TTL In-Memory LRU Cache (Hit, Expiry, LRU, Isolation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_query_embedding_ttl_lru_cache_and_strict_isolation(
    tmp_path: Path, vault_key: str
) -> None:
    s = _make_settings(tmp_path, vault_key)
    vault = Vault(vault_key)
    owner = OwnerStore(s, vault)
    owner.initialize()

    now_box = [1000.0]
    api_calls: list[tuple[str, list[str]]] = []

    def _extract_texts(contents: Any) -> list[str]:
        out: list[str] = []
        for item in contents:
            if isinstance(item, str):
                out.append(item)
            else:
                parts = getattr(item, "parts", None) or []
                out.append("".join(str(getattr(p, "text", "") or "") for p in parts))
        return out

    class _FakeResp:
        def __init__(self, contents: list[Any], call_idx: int) -> None:
            self.embeddings = []
            for idx, txt in enumerate(_extract_texts(contents)):
                # Deterministic unique vector per (text, call_idx) so cache hits vs misses show up
                vec = [0.0] * s.embedding_dim
                vec[0] = float((sum(ord(c) for c in txt) % 97) + 1)
                vec[1] = float(call_idx + idx + 1)
                self.embeddings.append(type("E", (), {"values": vec})())

    class _FakeModels:
        async def embed_content(self, *, model: str, contents: list[Any], config: Any) -> _FakeResp:
            task = str(getattr(config, "task_type", ""))
            texts = _extract_texts(contents)
            api_calls.append((task, texts))
            return _FakeResp(texts, len(api_calls))

    fake_client = type("C", (), {"aio": type("A", (), {"models": _FakeModels()})()})()
    embedder = EmbeddingService(
        s,
        owner,
        vertex_client=fake_client,
        query_cache_ttl=60.0,
        query_cache_max=2,
        monotonic_clock=lambda: now_box[0],
    )

    # 1. Query cache hit (same query within TTL does not re-call API)
    q1_a = await embedder.embed_one("Stronghold Solver 进度", task_type="RETRIEVAL_QUERY")
    q1_b = await embedder.embed_one(
        "Stronghold Solver 进度", task_type="RETRIEVAL_QUERY", use_owner_cache=False
    )
    assert is_semantic_blob(q1_a)
    assert q1_a == q1_b
    assert len(api_calls) == 1

    # 2. Strict isolation: NEVER written to owner.sqlite3 embedding_cache or _mem_cache
    conn = owner._connect(readonly=True)
    try:
        cached_rows = int(conn.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0])
    finally:
        conn.close()
    assert cached_rows == 0
    assert len(embedder._mem_cache) == 0
    assert len(embedder._query_cache) == 1

    # Verify exact SHA-256(f"{model}:{dim}:{task_type}:{wire_text}") key
    expected_wire_q = f"task: {s.embedding_query_task} | query: Stronghold Solver 进度"
    expected_qkey = hashlib.sha256(
        f"{s.embedding_model}:{s.embedding_dim}:RETRIEVAL_QUERY:{expected_wire_q}".encode()
    ).hexdigest()
    assert expected_qkey in embedder._query_cache

    # 3. Document embedding with same text does NOT collide with query cache & uses owner cache
    doc_blob = await embedder.embed_one("Stronghold Solver 进度", task_type="RETRIEVAL_DOCUMENT")
    assert is_semantic_blob(doc_blob)
    assert doc_blob != q1_a
    assert len(api_calls) == 2

    conn = owner._connect(readonly=True)
    try:
        cached_rows_after_doc = int(
            conn.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0]
        )
    finally:
        conn.close()
    assert cached_rows_after_doc == 1

    # 4. LRU eviction with max=2: touch q1, insert q2 and q3 -> q2 gets evicted if q1 touched last
    await embedder.embed_one("query two", task_type="RETRIEVAL_QUERY")
    assert len(api_calls) == 3
    assert len(embedder._query_cache) == 2
    # Refresh q1 recency -> q2 is now least recently used
    assert await embedder.embed_one("Stronghold Solver 进度", task_type="RETRIEVAL_QUERY") == q1_a
    assert len(api_calls) == 3
    # Insert q3 -> evicts q2, keeps q1 & q3
    await embedder.embed_one("query three", task_type="RETRIEVAL_QUERY")
    assert len(api_calls) == 4
    assert len(embedder._query_cache) == 2
    assert await embedder.embed_one("Stronghold Solver 进度", task_type="RETRIEVAL_QUERY") == q1_a
    assert len(api_calls) == 4  # q1 still cached!
    await embedder.embed_one("query two", task_type="RETRIEVAL_QUERY")
    assert len(api_calls) == 5  # q2 was evicted and had to be re-embedded!

    # 5. TTL expiry: advancing clock past 60s expires cached query and triggers fresh call
    now_box[0] += 61.0
    q1_fresh = await embedder.embed_one("Stronghold Solver 进度", task_type="RETRIEVAL_QUERY")
    assert len(api_calls) == 6
    assert q1_fresh != q1_a


# ---------------------------------------------------------------------------
# 5. Diagnostics embedding_coverage & OwnerStore stats() vector_coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embedding_coverage_and_stats_include_notebook_and_notes(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_cov_1",
        dedupe_key="cov-1",
        user_text="确认小本本与笔记覆盖率指标。",
        assistant_text="已确认。",
        timestamp_utc=BASE_TS - 3600.0,
        embedding=emb.embed_sync("覆盖率指标"),
    )
    svc.owner.record_fact(
        fact_id="fact_cov_1",
        source="antigravity_mac",
        topic="向量覆盖率监控",
        text="体检引擎应透明追踪小本本与笔记的 E1 语义向量覆盖率。",
        evidence_event_ids=(ev["id"],),
        embedding=emb.embed_sync("向量覆盖率监控"),
        now=BASE_TS - 3600.0,
    )
    nb = svc.owner.add_notebook_entry(
        section="pinned_contract",
        title="覆盖率契约",
        content="小本本也必须具备 E1 语义向量。",
    )
    note = svc.owner.upsert_note_doc(
        slug="coverage-note",
        category="code",
        title="覆盖率笔记",
        content="笔记同样纳入 Backfill 与体检追踪。",
    )

    stats_before = svc.owner.stats(now=BASE_TS)
    assert stats_before["vector_coverage"]["facts"] == 1.0
    assert stats_before["vector_coverage"]["events"] == 1.0
    assert stats_before["vector_coverage"]["notebook"] == 0.0
    assert stats_before["vector_coverage"]["notes"] == 0.0

    diag = MemoryDiagnostics(svc)
    rep_before = diag.run_checkup(now=BASE_TS)
    cov_before = next(c for c in rep_before["checks"] if c["id"] == "embedding_coverage")
    assert cov_before["status"] == "warn"
    assert cov_before["count"] == 2
    assert cov_before["metrics"]["layers"]["notebook"] == {
        "total": 1,
        "semantic": 0,
        "legacy_hash": 0,
        "none": 1,
        "coverage": 0.0,
    }
    assert cov_before["metrics"]["layers"]["notes"] == {
        "total": 1,
        "semantic": 0,
        "legacy_hash": 0,
        "none": 1,
        "coverage": 0.0,
    }
    item_pairs = {(it["layer"], it["item_id"]) for it in cov_before["items"]}
    assert ("notebook", nb["entry"]["id"]) in item_pairs
    assert ("notes", note["doc"]["id"]) in item_pairs

    # Backfill resolves missing notebook & notes vectors -> 100% coverage & 100 health score!
    updated = await svc.workers.run_backfill_pass(limit=10)
    assert updated == 2

    stats_after = svc.owner.stats(now=BASE_TS)
    assert stats_after["vector_coverage"]["notebook"] == 1.0
    assert stats_after["vector_coverage"]["notes"] == 1.0

    rep_after = diag.run_checkup(now=BASE_TS)
    cov_after = next(c for c in rep_after["checks"] if c["id"] == "embedding_coverage")
    assert cov_after["status"] == "ok"
    assert cov_after["count"] == 0
    assert cov_after["score_penalty"] == 0
    assert cov_after["metrics"]["overall_coverage"] == 1.0
    assert cov_after["metrics"]["layers"]["notebook"]["coverage"] == 1.0
    assert cov_after["metrics"]["layers"]["notes"]["coverage"] == 1.0
    assert rep_after["health_score"] == 100
