"""Tests for Workspace V2 and Zone 1 slice queue diagnostics & Inspector Overview integration."""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.pipeline.llm_router import LLMRouter

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SCOPE,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

INSPECTOR_TOKEN = "test-inspector-ws-z1-token-987654321"
WS_ALPHA = "github.com/fireopalus/hakimi-memory"
WS_BETA = "local:hakimi-memory:a1b2c3d4e5f6"
BASE_TS = 1_800_000_000.0
DAY = 86_400.0


def _make_service(
    tmp_path: Path,
    vault_key: str,
    *,
    embedder: Any | None = None,
    archive_threshold: int = 40,
) -> MemoryService:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        inspector_enabled=True,
        inspector_token=INSPECTOR_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        archive_threshold=archive_threshold,
        archive_batch_size=10,
        local_export_dir=tmp_path / "exports",
        local_backup_dir=tmp_path / "backups",
    )
    emb = embedder if embedder is not None else FakeEmbedder()
    router = LLMRouter(
        s,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s, embedder=emb, llm_router=router)
    svc.initialize()
    return svc


def _zone_bytes(info: dict[str, Any]) -> int:
    return int(info["db_bytes"]) + int(info["wal_bytes"]) + int(info["shm_bytes"])


# ---------------------------------------------------------------------------
# 1. storage_summary() & Inspector /api/overview + Static UI Check
# ---------------------------------------------------------------------------


def test_storage_summary_and_inspector_overview_include_workspaces(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    # Empty baseline
    empty_storage = diag.storage_summary()
    assert empty_storage["workspaces"] == {
        "count": 0,
        "db_bytes": 0,
        "wal_bytes": 0,
        "shm_bytes": 0,
    }
    assert empty_storage["total_bytes"] == (
        _zone_bytes(empty_storage["owner"])
        + _zone_bytes(empty_storage["world"])
        + _zone_bytes(empty_storage["sessions"])
    )

    # Create 2 real Workspace V2 SQLite databases
    svc.workspaces.record_entry(
        WS_ALPHA,
        kind="handoff",
        harness="codex",
        summary="Alpha workspace handoff card",
        body="Completed diagnostics wiring.",
        now=BASE_TS,
    )
    svc.workspaces.record_entry(
        WS_BETA,
        kind="decision",
        harness="antigravity",
        summary="Beta workspace architectural decision",
        now=BASE_TS,
    )

    # Place a symlinked .sqlite3 file inside workspaces_dir -> MUST be skipped by storage_summary()
    decoy_target = tmp_path / "outside_decoy.sqlite3"
    decoy_target.write_bytes(b"x" * 8192)
    symlink_db = svc.s.workspaces_dir / ("a" * 64 + ".sqlite3")
    symlink_db.symlink_to(decoy_target)

    try:
        populated = diag.storage_summary()
        ws_info = populated["workspaces"]
        assert ws_info["count"] == 2
        assert ws_info["db_bytes"] > 0
        assert populated["total_bytes"] == (
            _zone_bytes(populated["owner"])
            + _zone_bytes(populated["world"])
            + _zone_bytes(populated["sessions"])
            + _zone_bytes(ws_info)
        )
    finally:
        symlink_db.unlink()

    # Verify /api/overview returns storage.workspaces and UI bundle mentions Workspaces (V2)
    app = create_inspector_app(svc.s, service=svc)
    with TestClient(app) as client:
        ov = client.get("/api/overview", headers=auth_header(INSPECTOR_TOKEN))
        assert ov.status_code == 200
        body = ov.json()
        assert body["storage"]["workspaces"]["count"] == 2
        assert body["storage"]["workspaces"]["db_bytes"] > 0

        ui_js = client.get("/static/views_overview_checkup.js")
        assert ui_js.status_code == 200
        assert "Workspaces (V2)" in ui_js.text
        assert "storage.workspaces" in ui_js.text


# ---------------------------------------------------------------------------
# 2. _check_storage_security(): Symlinks, Permissions, Corrupt DB & Leak Markers
# ---------------------------------------------------------------------------


def test_storage_security_catches_workspace_file_and_dir_symlinks(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    # 1. Dangling / external symlink file inside workspaces/
    dangling_link = svc.s.workspaces_dir / ("f" * 64 + ".sqlite3")
    dangling_link.symlink_to(tmp_path / "nonexistent_target.sqlite3")

    rep_file_link = diag.run_checkup(now=BASE_TS)
    sec_file = next(c for c in rep_file_link["checks"] if c["id"] == "storage_security")
    assert sec_file["status"] == "critical"
    assert sec_file["metrics"]["workspace_dbs_checked"] == 1
    assert sec_file["metrics"]["workspace_dbs_failed"] == 1
    assert any(
        it["kind"] == "workspace_symlink_detected"
        and it["target"] == f"workspaces/{dangling_link.name}"
        for it in sec_file["items"]
    )
    dangling_link.unlink()

    # 2. Entire workspaces directory replaced by a symlink
    real_elsewhere = tmp_path / "external_ws_dir"
    real_elsewhere.mkdir(mode=0o700)
    (real_elsewhere / ("e" * 64 + ".sqlite3")).write_bytes(b"decoy" * 200)
    shutil.rmtree(svc.s.workspaces_dir)
    svc.s.workspaces_dir.symlink_to(real_elsewhere)

    # storage_summary() must NOT follow symlinked workspaces_dir
    assert diag.storage_summary()["workspaces"]["count"] == 0

    rep_dir_link = diag.run_checkup(now=BASE_TS)
    sec_dir = next(c for c in rep_dir_link["checks"] if c["id"] == "storage_security")
    assert sec_dir["status"] == "critical"
    assert any(
        it["kind"] == "workspace_symlink_detected" and it["target"] == "workspaces"
        for it in sec_dir["items"]
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX 0o700/0o600 permission check")
def test_storage_security_enforces_workspace_0700_dir_and_0600_file_permissions(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    svc.workspaces.record_entry(
        WS_ALPHA,
        kind="note",
        harness="codex",
        summary="Permission audit test entry",
        embedding=emb.embed_sync("Permission audit"),
        now=BASE_TS,
    )
    _, _, ws_db_path = svc.workspaces.db_path(WS_ALPHA)
    diag = MemoryDiagnostics(svc)

    # Baseline is healthy (0o700 dir, 0o600 file)
    rep_ok = diag.run_checkup(now=BASE_TS)
    assert rep_ok["health_score"] == 100

    # Loosen directory permission to 0o755 -> critical violation
    svc.s.workspaces_dir.chmod(0o755)
    try:
        rep_bad_dir = diag.run_checkup(now=BASE_TS)
        sec_dir = next(c for c in rep_bad_dir["checks"] if c["id"] == "storage_security")
        assert sec_dir["status"] == "critical"
        assert any(
            it["kind"] == "workspace_permission_violation" and it["target"] == "workspaces"
            for it in sec_dir["items"]
        )
    finally:
        svc.s.workspaces_dir.chmod(0o700)

    # Loosen DB file permission to 0o644 -> critical violation
    ws_db_path.chmod(0o644)
    try:
        rep_bad_file = diag.run_checkup(now=BASE_TS)
        sec_file = next(c for c in rep_bad_file["checks"] if c["id"] == "storage_security")
        assert sec_file["status"] == "critical"
        assert any(
            it["kind"] == "workspace_permission_violation"
            and it["target"] == f"workspaces/{ws_db_path.name}"
            for it in sec_file["items"]
        )
    finally:
        ws_db_path.chmod(0o600)

    # Restored permissions return to 100% healthy
    assert diag.run_checkup(now=BASE_TS)["health_score"] == 100


def test_storage_security_catches_workspace_corrupt_sqlite_and_owner_leak_markers(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    diag = MemoryDiagnostics(svc)

    # 1. Corrupt workspace SQLite file
    corrupt_path = svc.s.workspaces_dir / ("c" * 64 + ".sqlite3")
    corrupt_path.write_bytes(b"NOT_A_VALID_SQLITE3_HEADER_AT_ALL" * 16)
    corrupt_path.chmod(0o600)

    rep_corrupt = diag.run_checkup(now=BASE_TS)
    sec_corrupt = next(c for c in rep_corrupt["checks"] if c["id"] == "storage_security")
    assert sec_corrupt["status"] == "critical"
    assert sec_corrupt["metrics"]["workspace_dbs_failed"] == 1
    assert any(
        it["kind"] == "sqlite_integrity_failed"
        and it["target"] == f"workspaces/{corrupt_path.name}"
        for it in sec_corrupt["items"]
    )
    corrupt_path.unlink()

    # 2. _OWNER_LEAK_MARKERS in all 6 unencrypted workspace_entries metadata columns:
    #    (id, dedupe_key, kind, harness, content_sha256, vector_kind)
    res = svc.workspaces.record_entry(
        WS_ALPHA,
        kind="status",
        harness="codex",
        summary="Clean encrypted workspace payload",
        dedupe_key="clean-dk",
        embedding=emb.embed_sync("Clean payload"),
        now=BASE_TS,
    )
    _, _, ws_db_path = svc.workspaces.db_path(WS_ALPHA)
    conn = sqlite3.connect(str(ws_db_path))
    try:
        # Tamper id, dedupe_key, harness, content_sha256 on real schema
        conn.execute(
            "UPDATE workspace_entries SET "
            "id='wse_owner:event:leak1', "
            "dedupe_key='dk_owner_private_99', "
            "harness='owner-memory:e:abc', "
            "content_sha256='owner:notebook:pin' "
            "WHERE id=?",
            (res["entry"]["id"],),
        )
        conn.commit()
    finally:
        conn.close()

    # Also craft a second valid 0o600 SQLite DB without CHECK constraints to verify `kind` &
    # `vector_kind` unencrypted columns are audited for _OWNER_LEAK_MARKERS too.
    unconstrained_db = svc.s.workspaces_dir / ("d" * 64 + ".sqlite3")
    uconn = sqlite3.connect(str(unconstrained_db))
    try:
        uconn.execute(
            "CREATE TABLE workspace_entries ("
            "id TEXT PRIMARY KEY, seq INTEGER, dedupe_key TEXT, kind TEXT, harness TEXT, "
            "payload_blob BLOB, content_sha256 TEXT, vector_blob BLOB, vector_kind TEXT, "
            "superseded_by TEXT, created_at REAL, updated_at REAL)"
        )
        sealed_dummy = svc.vault.seal("workspace:dummy", {"ok": True})
        uconn.execute(
            "INSERT INTO workspace_entries VALUES (?,?,?,?,?,?,?,?,?,NULL,?,?)",
            (
                "wse_clean_id",
                1,
                "clean_dk",
                "owner_private_kind",
                "codex",
                sealed_dummy,
                "a" * 64,
                sealed_dummy,
                "owner:event:vec_kind",
                BASE_TS,
                BASE_TS,
            ),
        )
        uconn.commit()
    finally:
        uconn.close()
    unconstrained_db.chmod(0o600)

    rep_leak = diag.run_checkup(now=BASE_TS)
    sec_leak = next(c for c in rep_leak["checks"] if c["id"] == "storage_security")
    assert sec_leak["status"] == "critical"
    assert sec_leak["metrics"]["zone_isolation_violations"] >= 6
    leak_items = [it for it in sec_leak["items"] if it["kind"] == "workspace_owner_marker_leak"]
    assert len(leak_items) == 2
    flagged_cols = {col for it in leak_items for col in it["columns"]}
    assert flagged_cols == {
        "id",
        "dedupe_key",
        "kind",
        "harness",
        "content_sha256",
        "vector_kind",
    }


# ---------------------------------------------------------------------------
# 3. _check_embedding_coverage(): Active Workspace Entries & Gentle Calibration
# ---------------------------------------------------------------------------


def test_embedding_coverage_tracks_active_workspace_entries_without_penalizing_offline_cards(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    diag = MemoryDiagnostics(svc)

    # Empty workspaces baseline
    rep_empty = diag.run_checkup(now=BASE_TS)
    cov_empty = next(c for c in rep_empty["checks"] if c["id"] == "embedding_coverage")
    assert cov_empty["status"] == "ok"
    assert cov_empty["score_penalty"] == 0
    assert cov_empty["metrics"]["workspaces_entries_total"] == 0
    assert cov_empty["metrics"]["workspaces_semantic_entries"] == 0
    assert cov_empty["metrics"]["workspaces_coverage"] == 1.0

    # Add 2 offline legacy_hash cards + 1 semantic card + 1 superseded card across 2 workspaces
    old_card = svc.workspaces.record_entry(
        WS_ALPHA,
        kind="status",
        harness="codex",
        summary="Old status card to be superseded",
        embedding=emb.embed_sync("Old status"),
        now=BASE_TS - 120.0,
    )["entry"]
    sem_card = svc.workspaces.record_entry(
        WS_ALPHA,
        kind="status",
        harness="codex",
        summary="Current status card with E1 semantic embedding",
        embedding=emb.embed_sync("Current status semantic"),
        now=BASE_TS - 60.0,
    )["entry"]
    svc.workspaces.supersede_entry(
        WS_ALPHA,
        old_card["id"],
        superseded_by=sem_card["id"],
        harness="codex",
        now=BASE_TS - 30.0,
    )

    off_1 = svc.workspaces.record_entry(
        WS_ALPHA,
        kind="handoff",
        harness="claude-code",
        summary="Offline legacy_hash handoff card 1",
        embedding=None,
        now=BASE_TS - 20.0,
    )["entry"]
    off_2 = svc.workspaces.record_entry(
        WS_BETA,
        kind="pitfall",
        harness="codex",
        summary="Offline legacy_hash pitfall card 2",
        embedding=None,
        now=BASE_TS - 10.0,
    )["entry"]

    rep_mixed = diag.run_checkup(now=BASE_TS)
    cov_mixed = next(c for c in rep_mixed["checks"] if c["id"] == "embedding_coverage")
    # Superseded card excluded: 3 active entries (1 semantic, 2 legacy_hash)
    assert cov_mixed["metrics"]["workspaces_entries_total"] == 3
    assert cov_mixed["metrics"]["workspaces_semantic_entries"] == 1
    assert cov_mixed["metrics"]["workspaces_coverage"] == round(1 / 3, 4)
    assert cov_mixed["metrics"]["layers"]["workspaces"] == {
        "total": 3,
        "semantic": 1,
        "legacy_hash": 2,
        "none": 0,
        "coverage": round(1 / 3, 4),
    }
    # Gentle calibration: 0 score penalty & overall health_score == 100, with informational item
    assert cov_mixed["status"] == "ok"
    assert cov_mixed["score_penalty"] == 0
    assert rep_mixed["health_score"] == 100
    assert any(
        it["layer"] == "workspaces" and it.get("severity") == "info" for it in cov_mixed["items"]
    )

    # Supersede the 2 legacy_hash offline cards -> 100% semantic workspace coverage & empty items
    rep_sem_b = svc.workspaces.record_entry(
        WS_BETA,
        kind="pitfall",
        harness="codex",
        summary="Upgraded semantic pitfall card",
        embedding=emb.embed_sync("Upgraded semantic pitfall"),
        now=BASE_TS,
    )["entry"]
    svc.workspaces.supersede_entry(WS_ALPHA, off_1["id"], superseded_by=sem_card["id"], now=BASE_TS)
    svc.workspaces.supersede_entry(WS_BETA, off_2["id"], superseded_by=rep_sem_b["id"], now=BASE_TS)

    rep_full = diag.run_checkup(now=BASE_TS)
    cov_full = next(c for c in rep_full["checks"] if c["id"] == "embedding_coverage")
    assert cov_full["metrics"]["workspaces_entries_total"] == 2
    assert cov_full["metrics"]["workspaces_semantic_entries"] == 2
    assert cov_full["metrics"]["workspaces_coverage"] == 1.0
    assert cov_full["items"] == []


# ---------------------------------------------------------------------------
# 4. _check_archive_backlog(): Zone 1 Failed & Overdue Pending Slice Queue Health
# ---------------------------------------------------------------------------


def test_archive_backlog_zone1_pending_and_failed_slices_and_missing_table_safety(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key, archive_threshold=40)
    diag = MemoryDiagnostics(svc)

    # 1. A session SQLite file without `memory_slice_jobs` table MUST NOT crash checkup
    bare_sess = svc.s.sessions_dir / "bare_without_slice_jobs.sqlite3"
    bconn = sqlite3.connect(str(bare_sess))
    try:
        bconn.execute("CREATE TABLE notes_only (id TEXT PRIMARY KEY)")
        bconn.commit()
    finally:
        bconn.close()
    bare_sess.chmod(0o600)

    rep_bare = diag.run_checkup(now=BASE_TS)
    arch_bare = next(c for c in rep_bare["checks"] if c["id"] == "archive_backlog")
    assert arch_bare["status"] == "ok"
    assert arch_bare["metrics"]["zone1_failed_slices"] == 0
    assert arch_bare["metrics"]["zone1_pending_slices"] == 0

    # 2. Seed 5 due pending slices (< 20) + 10 future retry_at slices (not yet due)
    future_ids: list[str] = []
    for i in range(15):
        sl = svc.sessions.append_slice(
            PINNED_SCOPE,
            epoch=0,
            first_seq=i + 1,
            last_seq=i + 1,
            messages=[{"seq": i + 1, "role": "user", "text": f"msg {i + 1}"}],
            created_at=BASE_TS - 600.0,
        )
        if i >= 5:
            future_ids.append(str(sl["slice_id"]))

    _, _, sess_db_path = svc.sessions.db_path(PINNED_SCOPE)
    sconn = sqlite3.connect(str(sess_db_path))
    try:
        sconn.executemany(
            "UPDATE memory_slice_jobs SET retry_at=? WHERE id=?",
            [(int(BASE_TS + 3600), sid) for sid in future_ids],
        )
        sconn.commit()
    finally:
        sconn.close()

    rep_light = diag.run_checkup(now=BASE_TS)
    arch_light = next(c for c in rep_light["checks"] if c["id"] == "archive_backlog")
    assert arch_light["status"] == "ok"
    assert arch_light["score_penalty"] == 0
    assert arch_light["metrics"]["zone1_pending_slices"] == 5
    assert arch_light["metrics"]["zone1_failed_slices"] == 0

    # 3. Push due pending slices to 21 (>= 20 threshold) -> warning finding & modest penalty
    for i in range(15, 31):
        svc.sessions.append_slice(
            PINNED_SCOPE,
            epoch=0,
            first_seq=i + 1,
            last_seq=i + 1,
            messages=[{"seq": i + 1, "role": "user", "text": f"backlog msg {i + 1}"}],
            created_at=BASE_TS - 300.0,
        )

    rep_heavy = diag.run_checkup(now=BASE_TS)
    arch_heavy = next(c for c in rep_heavy["checks"] if c["id"] == "archive_backlog")
    assert arch_heavy["status"] == "warn"
    assert arch_heavy["severity"] == "warn"
    assert arch_heavy["metrics"]["zone1_pending_slices"] == 21
    assert arch_heavy["score_penalty"] == 4
    assert any(
        it["kind"] == "zone1_pending_slices_backlog" and it["count"] == 21
        for it in arch_heavy["items"]
    )

    # 4. Failed slice job in standalone session DB + standard session DB -> zone1_failed_slices > 0
    raw_sess = svc.s.sessions_dir / "standalone_failed_jobs.sqlite3"
    rconn = sqlite3.connect(str(raw_sess))
    try:
        rconn.execute(
            "CREATE TABLE memory_slice_jobs ("
            "id TEXT PRIMARY KEY, status TEXT NOT NULL, "
            "attempted_at REAL, retry_at INTEGER DEFAULT 0)"
        )
        rconn.execute(
            "INSERT INTO memory_slice_jobs(id, status, attempted_at, retry_at) VALUES (?,?,?,0)",
            ("sl_raw_fail_1", "failed", BASE_TS - 120.0),
        )
        rconn.commit()
    finally:
        rconn.close()
    raw_sess.chmod(0o600)

    rep_failed = diag.run_checkup(now=BASE_TS)
    arch_failed = next(c for c in rep_failed["checks"] if c["id"] == "archive_backlog")
    assert arch_failed["status"] == "warn"
    assert arch_failed["metrics"]["zone1_failed_slices"] == 1
    assert arch_failed["metrics"]["zone1_pending_slices"] == 21
    assert arch_failed["score_penalty"] == 6  # 4 (pending>=20) + 2 (1 failed slice)
    kinds = {it["kind"] for it in arch_failed["items"]}
    assert "session_failed_slices" in kinds
    assert "zone1_pending_slices_backlog" in kinds


def test_archive_backlog_counts_logical_turns_when_episodes_disabled(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key, archive_threshold=4)
    svc.s.conversation_summary_turns = 0
    diag = MemoryDiagnostics(svc)

    # 3 logical turns; turn #1 produced 3 chained Stop replies (5 raw events < 4 threshold)
    prev_id: str | None = None
    for idx, reply in enumerate(("进度 1", "进度 2", "最终回复")):
        meta: dict[str, Any] = {
            "source_raw": '["antigravity","conv-logical-1","step:0"]',
            "user_step": 0,
            "assistant_step": 2 + idx,
            "previous_user_step": -1,
        }
        if prev_id is not None:
            meta["previous_event_id"] = prev_id
        ev = svc.owner.ingest_event(
            source_client="antigravity_mac",
            conversation_id="conv-logical-1",
            user_text="第一轮问题",
            assistant_text=reply,
            timestamp_utc=BASE_TS + idx,
            metadata=meta,
        )
        prev_id = ev["id"]

    for turn_no in (1, 2):
        svc.owner.ingest_event(
            source_client="antigravity_mac",
            conversation_id="conv-logical-1",
            user_text=f"第 {turn_no + 1} 轮问题",
            assistant_text=f"第 {turn_no + 1} 轮回复",
            timestamp_utc=BASE_TS + 10 + turn_no,
            metadata={
                "source_raw": f'["antigravity","conv-logical-1","step:{turn_no * 10}"]',
                "user_step": turn_no * 10,
                "assistant_step": turn_no * 10 + 1,
                "previous_user_step": (turn_no - 1) * 10,
            },
        )

    rep_below = diag.run_checkup(now=BASE_TS + 100)
    arch_below = next(c for c in rep_below["checks"] if c["id"] == "archive_backlog")
    assert arch_below["metrics"]["events_active"] == 5
    assert arch_below["metrics"]["logical_active_turns"] == 3
    assert arch_below["status"] == "ok"
    assert arch_below["score_penalty"] == 0

    # Adding 4th logical turn reaches threshold=4 -> now warns
    svc.owner.ingest_event(
        source_client="antigravity_mac",
        conversation_id="conv-logical-1",
        user_text="第 4 轮问题",
        assistant_text="第 4 轮回复",
        timestamp_utc=BASE_TS + 30,
        metadata={
            "source_raw": '["antigravity","conv-logical-1","step:30"]',
            "user_step": 30,
            "assistant_step": 31,
            "previous_user_step": 20,
        },
    )
    rep_at = diag.run_checkup(now=BASE_TS + 100)
    arch_at = next(c for c in rep_at["checks"] if c["id"] == "archive_backlog")
    assert arch_at["metrics"]["logical_active_turns"] == 4
    assert arch_at["status"] == "warn"
    assert arch_at["score_penalty"] == 5


def test_duplicate_facts_temporal_orientation_and_distinct_facet_guards(
    tmp_path: Path, vault_key: str
) -> None:
    import numpy as np

    from hakimi_memory.vault import pack_semantic_vector

    svc = _make_service(tmp_path, vault_key)
    diag = MemoryDiagnostics(svc)

    def _near_blob(angle_deg: float, axis: int = 0) -> bytes:
        rad = np.deg2rad(angle_deg)
        v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        v[axis] = float(np.cos(rad))
        v[axis + 1] = float(np.sin(rad))
        return pack_semantic_vector(v.tolist())

    ev1 = svc.owner.ingest_event(
        source_client="antigravity_mac", user_text="q1", assistant_text="a1", timestamp_utc=BASE_TS
    )
    ev2 = svc.owner.ingest_event(
        source_client="antigravity_mac",
        user_text="q2",
        assistant_text="a2",
        timestamp_utc=BASE_TS + 10,
    )
    ev3 = svc.owner.ingest_event(
        source_client="antigravity_mac",
        user_text="q3",
        assistant_text="a3",
        timestamp_utc=BASE_TS + 1800,
    )

    # 1. Newer fact (1 evidence) vs older outdated status (2 evidences) -> newer is canonical
    old_status = svc.owner.record_fact(
        source="events:raw_old1",
        topic="agy CLI 内存盘",
        text="agy CLI 的会话目前尚未接入 agy-ramdisk 内存盘，用户决定稍后再处理。",
        category="decision",
        evidence_event_ids=[ev1["id"], ev2["id"]],
        embedding=_near_blob(0.0),
        valid_from=BASE_TS,
        now=BASE_TS,
    )
    new_status = svc.owner.record_fact(
        source="events:raw_new2",
        topic="agy CLI 内存盘热接入",
        text="已通过升级 agy-ramdisk 将 agy CLI 会话热接入共享内存盘并设置 60 MB 软上限。",
        category="milestone",
        evidence_event_ids=[ev3["id"]],
        embedding=_near_blob(24.0),  # cos(24 deg) ~= 0.9135
        valid_from=BASE_TS + 1800,
        now=BASE_TS + 1800,
    )

    # 2. Distinct semver / PR numbers / same-batch facets at cos ~= 0.92 MUST NOT false-positive
    svc.owner.record_fact(
        source="events:legacy_v1",
        topic="Antigravity写盘Bug排查",
        text="Antigravity v2.40.0 与 agy CLI v1.5.30 存在高频写盘问题。",
        category="fact",
        evidence_event_ids=[ev1["id"]],
        embedding=_near_blob(0.0, axis=10),
        valid_from=BASE_TS,
        now=BASE_TS,
    )
    svc.owner.record_fact(
        source="events:raw_v2",
        topic="Antigravity写盘实测",
        text="Antigravity 2.40.1 实测仍存在高频写盘，agy CLI 仍停留在 v1.5.30。",
        category="fact",
        evidence_event_ids=[ev2["id"]],
        embedding=_near_blob(22.0, axis=10),  # ~0.927
        valid_from=BASE_TS + 600,
        now=BASE_TS + 600,
    )

    svc.owner.record_fact(
        source="events:raw_samebatch",
        topic="Token Monitor 无法抓取桌面端",
        text="上游已合并 PR #2067 修复桌面端用量抓取。",
        category="fact",
        evidence_event_ids=[ev1["id"]],
        embedding=_near_blob(0.0, axis=20),
        valid_from=BASE_TS,
        now=BASE_TS,
    )
    svc.owner.record_fact(
        source="events:raw_samebatch",
        topic="Token Monitor 无法抓取 CLI",
        text="上游已合并 PR #1757 修复 CLI 用量抓取。",
        category="fact",
        evidence_event_ids=[ev1["id"]],
        embedding=_near_blob(23.0, axis=20),  # ~0.920
        valid_from=BASE_TS,
        now=BASE_TS,
    )

    rep = diag.run_checkup(now=BASE_TS + 3600)
    dup_chk = next(c for c in rep["checks"] if c["id"] == "duplicate_facts")
    assert dup_chk["count"] == 1
    pair = dup_chk["items"][0]
    assert pair["canonical_fact_id"] == new_status["id"]
    assert pair["duplicate_fact_id"] == old_status["id"]
