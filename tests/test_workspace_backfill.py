"""Tests for Workspace V2 semantic vector backfill, strict zone isolation, and explorer."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hakimi_memory.app import MemoryService
from hakimi_memory.auth import ApiError
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.workspace_store import WorkspaceStoreManager
from hakimi_memory.vault import (
    Vault,
    hash_vector_192,
    is_semantic_blob,
    open_vector_blob,
    pack_semantic_vector,
    seal_vector_blob,
)

from .conftest import FakeEmbedder, FakeLLMProvider

WS_ALPHA = "github.com/fireopalus/hakimi-memory"
WS_BETA = "local:hakimi-surf:112233aabbcc"


class RecordingZoneEmbedder(FakeEmbedder):
    """FakeEmbedder that records task_type & use_owner_cache on every call."""

    def __init__(self, owner_store: Any = None, dim: int = 32) -> None:
        super().__init__(dim=dim)
        self.owner_store = owner_store
        self.batch_invocations: list[dict[str, Any]] = []

    async def embed_texts(
        self,
        texts: list[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> list[bytes]:
        self.batch_invocations.append(
            {
                "texts": list(texts),
                "task_type": task_type,
                "use_owner_cache": use_owner_cache,
            }
        )
        out = await super().embed_texts(texts, task_type=task_type, use_owner_cache=use_owner_cache)
        if use_owner_cache and self.owner_store is not None:
            for txt, vec in zip(texts, out, strict=True):
                h = self.owner_store.content_hash(txt)
                self.owner_store.put_cached_embedding(
                    h, model="fake-emb", dim=self.dim, raw_vec=vec
                )
        return out


def test_list_and_apply_backfill_entries_repairs_legacy_and_invalid_blobs(
    settings: Settings,
) -> None:
    vault = Vault(settings.effective_encryption_key)
    store = WorkspaceStoreManager(settings, vault)

    # 1. Legacy hash entry (active) -> eligible
    r_leg = store.record_entry(
        WS_ALPHA,
        kind="decision",
        harness="antigravity",
        summary="Adopt isolated SQLite per workspace",
        body="Use token ghp_1234567890abcdefghij1234567890ab in test fixture",
        files=[f"src/file_{i}.py" for i in range(40)],
        tags=[f"tag_{i}" for i in range(32)],
        now=1000.0,
    )["entry"]
    assert r_leg["vector_kind"] == "legacy_hash"

    # 2. Already valid E1 semantic entry -> NOT eligible
    sem_vec = pack_semantic_vector([0.25] * 16)
    r_sem = store.record_entry(
        WS_ALPHA,
        kind="architecture",
        harness="codex",
        summary="Already embedded semantic card",
        embedding=sem_vec,
        now=1005.0,
    )["entry"]
    assert r_sem["vector_kind"] == "semantic"

    # 3. Superseded legacy entry -> NOT eligible
    r_sup = store.record_entry(
        WS_ALPHA,
        kind="note",
        harness="codex",
        summary="Old superseded note",
        now=990.0,
    )["entry"]
    store.supersede_entry(WS_ALPHA, r_sup["id"], superseded_by=r_leg["id"], now=1006.0)

    # 4. Row claiming vector_kind='semantic' in SQLite with non-E1 hash vector -> eligible
    r_fake_sem = store.record_entry(
        WS_BETA,
        kind="pitfall",
        harness="antigravity",
        summary="Mislabeled vector kind row",
        body="Needs repair to real E1 vector",
        now=1010.0,
    )["entry"]
    _, whash_b, path_b = store.db_path(WS_BETA)
    conn_b = sqlite3.connect(path_b)
    try:
        non_sem_sealed = seal_vector_blob(
            vault,
            f"workspace:{whash_b}:workspace_entries:vector:{r_fake_sem['id']}",
            hash_vector_192("not semantic"),
        )
        conn_b.execute(
            "UPDATE workspace_entries SET vector_kind='semantic', vector_blob=? WHERE id=?",
            (non_sem_sealed, r_fake_sem["id"]),
        )
        conn_b.commit()
    finally:
        conn_b.close()

    jobs = store.list_backfill_entries(limit=10)
    job_ids = {(j["workspace_id"], j["entry_id"]) for j in jobs}
    assert job_ids == {(WS_ALPHA, r_leg["id"]), (WS_BETA, r_fake_sem["id"])}

    alpha_job = next(j for j in jobs if j["entry_id"] == r_leg["id"])
    assert "ghp_" not in alpha_job["text"]
    assert len(alpha_job["text"]) <= 4000
    # Files capped at first 32 items matching routes_workspaces.py
    assert "src/file_31.py" in alpha_job["text"]
    assert "src/file_32.py" not in alpha_job["text"]

    # Respect limit parameter
    assert len(store.list_backfill_entries(limit=1)) == 1

    cursor_before_a = store.list_entries(WS_ALPHA)["cursor"]
    new_vec_a = pack_semantic_vector([0.5, -0.5] + [0.0] * 14)
    new_vec_b = pack_semantic_vector([0.0, 0.75] + [0.0] * 14)

    updated = store.apply_backfill_entries(
        [
            (WS_ALPHA, r_leg["id"], new_vec_a),
            (WS_ALPHA, "wse_nonexistent", new_vec_a),
            (WS_BETA, r_fake_sem["id"], None),
            (WS_BETA, r_fake_sem["id"], hash_vector_192("invalid_non_e1")),
            (WS_BETA, r_fake_sem["id"], new_vec_b),
        ]
    )
    assert updated == 2
    assert store.list_backfill_entries(limit=10) == []

    # Cursor bumped and entry upgraded to semantic
    after_a = store.list_entries(WS_ALPHA)
    assert after_a["cursor"] == cursor_before_a + 1
    upgraded_entry = store.get_entry(WS_ALPHA, r_leg["id"])
    assert upgraded_entry is not None
    assert upgraded_entry["vector_kind"] == "semantic"

    # Stored vector opens cleanly under workspace AAD and powers hybrid semantic recall
    _, whash_a, path_a = store.db_path(WS_ALPHA)
    conn_a = sqlite3.connect(path_a)
    try:
        vblob = conn_a.execute(
            "SELECT vector_blob FROM workspace_entries WHERE id=?", (r_leg["id"],)
        ).fetchone()[0]
    finally:
        conn_a.close()
    opened_vec = open_vector_blob(
        vault, f"workspace:{whash_a}:workspace_entries:vector:{r_leg['id']}", vblob
    )
    assert is_semantic_blob(opened_vec)

    recalled = store.recall(WS_ALPHA, query="isolated SQLite", query_vector=new_vec_a)
    assert any(it["id"] == r_leg["id"] for it in recalled["items"])


def test_background_supervisor_workspace_backfill_strict_zone_isolation(
    settings: Settings,
) -> None:
    primary = FakeLLMProvider("hermes", model="hermes-agent")
    fallback = FakeLLMProvider("vertex", model="gemini-4-hydrogen")
    router = LLMRouter(settings, primary=primary, fallback=fallback)
    svc = MemoryService(settings, llm_router=router)
    rec_embedder = RecordingZoneEmbedder(owner_store=svc.owner)
    svc.embedder = rec_embedder
    svc.workers.embedder = rec_embedder
    svc.initialize()

    assert svc.workers.workspaces is svc.workspaces

    svc.workspaces.record_entry(
        WS_ALPHA,
        kind="decision",
        harness="antigravity",
        summary="Backfill zone isolation verification",
        body="Workspace V2 vectors must never populate owner.sqlite3 embedding_cache",
        now=2000.0,
    )
    svc.workspaces.record_entry(
        WS_BETA,
        kind="handoff",
        harness="codex",
        summary="Cross-harness handoff card awaiting backfill",
        now=2001.0,
    )

    st_before = svc.workers.status()
    assert st_before["workspace_embed_queue_depth"] == 2

    count = asyncio.run(svc.workers.run_workspace_backfill_pass(limit=16))
    assert count == 2
    assert len(rec_embedder.batch_invocations) == 1
    call = rec_embedder.batch_invocations[0]
    assert call["task_type"] == "RETRIEVAL_DOCUMENT"
    assert call["use_owner_cache"] is False

    # Verify owner.sqlite3 embedding_cache remains 100% empty (zero cross-zone cache pollution)
    conn = sqlite3.connect(settings.owner_db_path)
    try:
        cache_rows = conn.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0]
    finally:
        conn.close()
    assert cache_rows == 0

    st_after = svc.workers.status()
    assert st_after["workspace_embed_queue_depth"] == 0


def test_explore_workspaces_filtering_pagination_and_summary(
    settings: Settings,
    tmp_path: Path,
) -> None:
    vault = Vault(settings.effective_encryption_key)
    store = WorkspaceStoreManager(settings, vault)
    sem_vec = pack_semantic_vector([0.4] * 16)

    e1 = store.record_entry(
        WS_ALPHA,
        kind="decision",
        harness="antigravity",
        summary="Use WAL mode for workspace SQLite",
        body="Improves concurrent reader throughput",
        files=["src/hakimi_memory/storage/workspace_store.py"],
        tags=["sqlite", "wal"],
        embedding=sem_vec,
        now=100.0,
    )["entry"]
    e2 = store.record_entry(
        WS_ALPHA,
        kind="pitfall",
        harness="codex",
        summary="Old pitfall before refactor",
        now=110.0,
    )["entry"]
    e3 = store.record_entry(
        WS_ALPHA,
        kind="pitfall",
        harness="codex",
        summary="Updated pitfall: never share Zone 2 cache",
        tags=["security"],
        now=120.0,
    )["entry"]
    store.supersede_entry(WS_ALPHA, e2["id"], superseded_by=e3["id"], now=125.0)

    e4 = store.record_entry(
        WS_BETA,
        kind="handoff",
        harness="antigravity",
        summary="Surf WebSocket reconnect handoff",
        files=["src/ws_client.ts"],
        tags=["websocket"],
        embedding=sem_vec,
        now=130.0,
    )["entry"]

    res = store.explore_workspaces()
    assert res["total_entries"] == 3
    assert [it["id"] for it in res["entries"]] == [e4["id"], e3["id"], e1["id"]]

    ws_by_id = {w["workspace_id"]: w for w in res["workspaces"]}
    assert set(ws_by_id) == {WS_ALPHA, WS_BETA}
    alpha_meta = ws_by_id[WS_ALPHA]
    assert alpha_meta["entries_count"] == 3
    assert alpha_meta["active_count"] == 2
    assert alpha_meta["semantic_vector_count"] == 1
    assert alpha_meta["db_bytes"] > 0
    assert alpha_meta["kinds_breakdown"] == {"decision": 1, "pitfall": 1}

    # Include superseded
    res_sup = store.explore_workspaces(workspace_id=WS_ALPHA, include_superseded=True)
    assert res_sup["total_entries"] == 3
    assert {it["id"] for it in res_sup["entries"]} == {e1["id"], e2["id"], e3["id"]}

    # Filter by kind, harness, and case-insensitive q across files/tags/summary/workspace_id
    res_kind = store.explore_workspaces(kind="pitfall")
    assert [it["id"] for it in res_kind["entries"]] == [e3["id"]]

    res_harness = store.explore_workspaces(harness="antigravity")
    assert [it["id"] for it in res_harness["entries"]] == [e4["id"], e1["id"]]

    res_q = store.explore_workspaces(q="ws_client.ts WEBSOCKET")
    assert [it["id"] for it in res_q["entries"]] == [e4["id"]]

    # Pagination
    page_1 = store.explore_workspaces(limit=2, offset=0)
    page_2 = store.explore_workspaces(limit=2, offset=2)
    assert page_1["total_entries"] == 3
    assert len(page_1["entries"]) == 2
    assert len(page_2["entries"]) == 1
    assert [it["id"] for it in page_1["entries"] + page_2["entries"]] == [
        e4["id"],
        e3["id"],
        e1["id"],
    ]

    with pytest.raises(ApiError) as exc_info:
        store.explore_workspaces(kind="invalid_kind")
    assert exc_info.value.status_code == 422
    _ = tmp_path
