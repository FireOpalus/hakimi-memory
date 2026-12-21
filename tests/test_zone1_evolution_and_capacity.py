"""Zone 1 P0 capacity/evidence fixes & P2 group memory evolution tests."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.pipeline.session_compressor import SessionCompressor
from hakimi_memory.storage.session_store import (
    MAX_ENTRIES,
    VALID_CATEGORIES,
    VALID_SLOTS,
    SessionStoreManager,
)
from hakimi_memory.vault import Vault, pack_semantic_vector, seal_vector_blob

from .conftest import (
    PINNED_SCOPE,
    SESSION_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)


def _basis_vec(dim: int, idx: int, *, eps: float = 0.0, alt_idx: int = 0) -> bytes:
    """Create a deterministic unit vector along axis `idx` (with optional slight tilt)."""
    vals = [0.0] * dim
    vals[idx % dim] = 1.0
    if eps != 0.0:
        vals[alt_idx % dim] += eps
    return pack_semantic_vector(vals)


def test_zone1_idempotent_schema_migration_on_legacy_db(settings: Settings) -> None:
    """Pre-existing Zone 1 DBs open read-only and auto-migrate schema idempotently on write."""
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)
    clean, shash, path = mgr.db_path(PINNED_SCOPE)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Create a legacy-schema Zone 1 DB (no archived, archived_owner_legacy, or revision tables).
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE session_meta (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            identity BLOB NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            migrated INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE rolling_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            summary BLOB,
            expires REAL NOT NULL DEFAULT 0,
            epoch INTEGER NOT NULL DEFAULT 0,
            version INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO rolling_state(singleton) VALUES (1);
        CREATE TABLE member_profiles (
            member_id TEXT NOT NULL,
            slot TEXT NOT NULL,
            payload BLOB NOT NULL,
            expires REAL NOT NULL DEFAULT 0,
            locked INTEGER NOT NULL DEFAULT 0,
            deleted INTEGER NOT NULL DEFAULT 0,
            updated REAL NOT NULL,
            source_id TEXT NOT NULL,
            PRIMARY KEY(member_id, slot)
        );
        CREATE TABLE chronicle_events (
            id TEXT PRIMARY KEY,
            payload BLOB NOT NULL,
            vector BLOB NOT NULL,
            heat INTEGER NOT NULL DEFAULT 1,
            created REAL NOT NULL,
            updated REAL NOT NULL,
            locked INTEGER NOT NULL DEFAULT 0,
            deleted INTEGER NOT NULL DEFAULT 0,
            source_id TEXT NOT NULL
        );
        CREATE TABLE cold_history_slices (
            id TEXT PRIMARY KEY,
            payload BLOB NOT NULL,
            epoch INTEGER NOT NULL,
            first_seq INTEGER NOT NULL,
            last_seq INTEGER NOT NULL,
            kind TEXT NOT NULL,
            created REAL NOT NULL
        );
        CREATE TABLE memory_slice_jobs (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending',
            attempt TEXT,
            batch_id TEXT,
            attempted_at REAL,
            error TEXT,
            flex_failures INTEGER NOT NULL DEFAULT 0,
            retry_at INTEGER NOT NULL DEFAULT 0,
            screened INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE memory_covered (seq INTEGER PRIMARY KEY, epoch INTEGER NOT NULL);
        CREATE TABLE memory_control (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            ready INTEGER NOT NULL DEFAULT 1,
            mirror_enabled INTEGER,
            mirror_payload BLOB,
            last_nightly TEXT
        );
        INSERT INTO memory_control(singleton, ready) VALUES (1, 1);
        """
    )
    conn.execute(
        "INSERT INTO session_meta(singleton, identity, enabled, migrated) VALUES (1, ?, 1, 0)",
        (vault.seal(f"session:{shash}", clean),),
    )
    cid = "legacy0123456789abcdef01"
    conn.execute(
        "INSERT INTO chronicle_events VALUES (?,?,?,2,1700000000.0,1700000000.0,0,0,'legacy')",
        (
            cid,
            vault.seal(
                f"session:{shash}:e:{cid}",
                {
                    "topic": "老群史",
                    "category": "event",
                    "text": "建群第一天的旧记忆",
                    "tags": ["建群"],
                    "evidence_seqs": [1],
                },
            ),
            seal_vector_blob(vault, f"session:{shash}:v:{cid}", _basis_vec(32, 0)),
        ),
    )
    conn.commit()
    conn.close()

    # Read-only operations succeed cleanly even before any write upgrades the file.
    st_ro = mgr.stats(clean)
    assert st_ro["dual_entries_count"] == 1
    assert st_ro["archived_entries_count"] == 0
    assert st_ro["archived_owner_legacy"] is False
    vw_ro = mgr.view(clean)
    assert len(vw_ro["entries"]) == 1
    assert vw_ro["entries"][0]["topic"] == "老群史"

    # First read-write open idempotently migrates schema in place without losing rows.
    rec = mgr.record_chronicle(
        clean,
        topic="新群史",
        text="升级后新写入的群记忆",
        category="milestone",
        tags=["升级"],
        embedding=_basis_vec(32, 1),
        created_at=1700000500.0,
    )
    assert rec["recorded"] is True
    assert mgr.stats(clean)["dual_entries_count"] == 2

    # Verify new columns and revision tables exist on disk.
    with closing(sqlite3.connect(path)) as check_conn:
        meta_cols = {r[1] for r in check_conn.execute("PRAGMA table_info(session_meta)")}
        prof_cols = {r[1] for r in check_conn.execute("PRAGMA table_info(member_profiles)")}
        chron_cols = {r[1] for r in check_conn.execute("PRAGMA table_info(chronicle_events)")}
        tables = {
            r[0] for r in check_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "archived_owner_legacy" in meta_cols
    assert "archived" in prof_cols
    assert "archived" in chron_cols
    assert "chronicle_revisions" in tables
    assert "profile_revisions" in tables


def _seed_chronicles_raw(
    mgr: SessionStoreManager,
    scope: str,
    *,
    active_count: int,
    deleted_tombstones: int = 0,
    already_archived: int = 0,
    all_locked: bool = False,
    low_heat_unlocked_idx: int = 0,
    low_heat_locked_idx: int = 1,
) -> tuple[str, str]:
    """Directly seed synthetic chronicles to test exact 512 soft-cap behavior quickly."""
    opened = mgr._open_or_init(scope, create=True, readonly=False)
    assert opened is not None
    conn, _clean, shash = opened
    base_ts = 1_790_000_000.0
    low_unlocked_id = ""
    low_locked_id = ""
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        for i in range(active_count):
            cid = f"act_{i:04d}_0000000000000000"[:24]
            # Spread seeded vectors across axes 0..59 so axes 60..63 stay strictly orthogonal.
            dim = 64
            vec = pack_semantic_vector(
                [
                    1.0 if j == (i % 60) else (0.5 if j == ((i // 60 + 1) * 7 % 60) else 0.0)
                    for j in range(dim)
                ]
            )
            if i == low_heat_unlocked_idx and not all_locked:
                heat, upd, locked = 1, base_ts - 10_000.0, 0
                low_unlocked_id = cid
            elif i == low_heat_locked_idx and not all_locked:
                heat, upd, locked = 1, base_ts - 20_000.0, 1
                low_locked_id = cid
            else:
                heat = 5 + (i % 20)
                upd = base_ts + float(i)
                locked = 1 if all_locked else 0
            data = {
                "topic": f"历史事件{i}",
                "category": "event",
                "text": f"第 {i} 条活跃历史群史内容",
                "tags": [f"t{i}"],
                "evidence_seqs": [],
            }
            conn.execute(
                "INSERT INTO chronicle_events("
                "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
                ") VALUES (?,?,?,?,?,?,?,?,?,0)",
                (
                    cid,
                    mgr.vault.seal(mgr._ctx(shash, f"e:{cid}"), data),
                    seal_vector_blob(mgr.vault, mgr._ctx(shash, f"v:{cid}"), vec),
                    heat,
                    upd,
                    upd,
                    locked,
                    0,
                    "seed",
                ),
            )
        for j in range(deleted_tombstones):
            cid = f"del_{j:04d}_0000000000000000"[:24]
            data = {"topic": f"已删{j}", "category": "event", "text": "", "tags": []}
            conn.execute(
                "INSERT INTO chronicle_events("
                "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
                ") VALUES (?,?,?,?,?,?,0,1,'seed',0)",
                (
                    cid,
                    mgr.vault.seal(mgr._ctx(shash, f"e:{cid}"), data),
                    seal_vector_blob(mgr.vault, mgr._ctx(shash, f"v:{cid}"), _basis_vec(64, j)),
                    1,
                    base_ts,
                    base_ts,
                ),
            )
        for k in range(already_archived):
            cid = f"arc_{k:04d}_0000000000000000"[:24]
            data = {
                "topic": f"已归档{k}",
                "category": "event",
                "text": f"冷归档内容 {k}",
                "tags": ["cold"],
                "evidence_seqs": [],
            }
            conn.execute(
                "INSERT INTO chronicle_events("
                "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
                ") VALUES (?,?,?,?,?,?,0,0,'seed',1)",
                (
                    cid,
                    mgr.vault.seal(mgr._ctx(shash, f"e:{cid}"), data),
                    seal_vector_blob(mgr.vault, mgr._ctx(shash, f"v:{cid}"), _basis_vec(64, k)),
                    1,
                    base_ts,
                    base_ts,
                ),
            )
        conn.execute("UPDATE memory_control SET ready=1 WHERE singleton=1")
        conn.execute("COMMIT")
    mgr._invalidate_index(shash)
    return low_unlocked_id, low_locked_id


@pytest.mark.asyncio
async def test_zone1_512_cap_auto_archives_instead_of_silent_drop(settings: Settings) -> None:
    """At 512 active + tombstones, new chronicles auto-archive lowest-heat unlocked entries."""
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)

    # 1. Tombstones + archived entries MUST NOT count toward MAX_ENTRIES (512).
    scope_tomb = "home:onebot:10001:group:51201"
    _seed_chronicles_raw(
        mgr, scope_tomb, active_count=100, deleted_tombstones=450, already_archived=50
    )
    r_ok = mgr.record_chronicle(
        scope_tomb,
        topic="不被墓碑阻塞的新事件",
        text="即使总行数达到600，活跃仅100，也不触发归档或丢弃",
        category="event",
        tags=["容量"],
        embedding=_basis_vec(64, 63),
        created_at=1_791_000_000.0,
    )
    assert r_ok["recorded"] is True
    st_tomb = mgr.stats(scope_tomb)
    assert st_tomb["dual_entries_count"] == 101
    assert st_tomb["archived_entries_count"] == 50

    # 2. Full 512 active + tombstones: lowest-heat unlocked entry is auto-archived; locked spared!
    scope_full = "home:onebot:10001:group:51202"
    low_unlocked_id, low_locked_id = _seed_chronicles_raw(
        mgr, scope_full, active_count=MAX_ENTRIES, deleted_tombstones=20, already_archived=3
    )
    assert mgr.stats(scope_full)["dual_entries_count"] == MAX_ENTRIES

    # Append a slice and run SessionCompressor (commit_extraction path!).
    mgr.append_slice(
        scope_full,
        epoch=0,
        first_seq=1,
        last_seq=1,
        kind="fold",
        messages=[
            {
                "seq": 1,
                "role": "user",
                "user_id": "9001",
                "speaker": "阿哲",
                "text": "我们终于拿下全服首通纪念杯了！",
                "created_at": 1_792_000_000.0,
            }
        ],
    )
    fake_llm = FakeLLMProvider(
        "vertex",
        responses=[
            json.dumps(
                {
                    "profiles": [],
                    "chronicles": [
                        {
                            "topic": "全服首通里程碑",
                            "category": "milestone",
                            "text": "群友合力拿下全服首通纪念杯",
                            "tags": ["首通", "纪念"],
                            "evidence_seqs": [1],
                        }
                    ],
                },
                ensure_ascii=False,
            )
        ],
    )
    comp = SessionCompressor(
        mgr,
        LLMRouter(settings, primary=FakeLLMProvider("hermes"), fallback=fake_llm),
        embedder=FakeEmbedder(dim=64),
    )
    res = await comp.compress_scope(scope_full)
    assert res["status"] == "compressed"
    assert res["chronicles_written"] == 1

    st_full = mgr.stats(scope_full)
    assert st_full["dual_entries_count"] == MAX_ENTRIES
    assert st_full["archived_entries_count"] == 4  # 3 pre-existing + 1 auto-archived

    all_entries = {e["id"]: e for e in mgr.view(scope_full, include_archived=True)["entries"]}
    assert all_entries[f"e:{low_unlocked_id}"]["archived"] is True
    assert all_entries[f"e:{low_locked_id}"]["archived"] is False
    assert any(
        e.get("topic") == "全服首通里程碑" and not e.get("archived") for e in all_entries.values()
    )

    # 3. Edge case: ALL 512 active chronicles are locked=1 -> strict 512 active cap enforced!
    # Direct record_chronicle refuses active insert (recorded=False) without breaching 512.
    scope_locked = "home:onebot:10001:group:51203"
    _seed_chronicles_raw(mgr, scope_locked, active_count=MAX_ENTRIES, all_locked=True)
    rec_over = mgr.record_chronicle(
        scope_locked,
        topic="全锁上限保护",
        text="当512条全部锁定时严格维持512活跃上限不突破",
        category="consensus",
        tags=["保护"],
        embedding=_basis_vec(64, 62),
        created_at=1_792_000_100.0,
    )
    assert rec_over["recorded"] is False
    assert mgr.stats(scope_locked)["dual_entries_count"] == MAX_ENTRIES


@pytest.mark.asyncio
async def test_zone1_semantic_evolution_merge_and_revisions(settings: Settings) -> None:
    """Near-duplicate compatible chronicles merge in place and preserve revision history."""
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)
    scope = "home:onebot:10001:group:61001"

    # Two very close semantic vectors (cosine ~ 0.995 > doc_doc_cos_threshold(0.84, ...))
    vec_a = _basis_vec(32, 3, eps=0.0, alt_idx=4)
    vec_b = _basis_vec(32, 3, eps=0.05, alt_idx=4)
    vec_c = _basis_vec(32, 3, eps=0.04, alt_idx=5)

    r1 = mgr.record_chronicle(
        scope,
        topic="周末火锅计划",
        text="群里讨论周六去吃重庆老火锅",
        category="event",
        tags=["火锅", "聚餐"],
        evidence_seqs=[10],
        embedding=vec_a,
        created_at=1_793_000_000.0,
    )
    assert r1["recorded"] is True

    # Compatible category (event -> milestone) with near-duplicate vector evolves canonical entry!
    r2 = mgr.record_chronicle(
        scope,
        topic="周六火锅达成之约",
        text="群里最终敲定周六晚上七点在重庆老火锅集合聚餐",
        category="milestone",
        tags=["重庆老火锅", "约定"],
        evidence_seqs=[15],
        embedding=vec_b,
        created_at=1_793_000_600.0,
    )
    assert r2["recorded"] is True
    assert r2["id"] == r1["id"]
    assert r2["merged"] is True

    # Incompatible category (slang vs milestone) with identical vector MUST NOT merge!
    r3 = mgr.record_chronicle(
        scope,
        topic="火锅暗号口癖",
        text="群友把加班戏称为刷火锅副本",
        category="slang",
        tags=["口癖"],
        evidence_seqs=[20],
        embedding=vec_c,
        created_at=1_793_000_900.0,
    )
    assert r3["recorded"] is True
    assert r3["id"] != r1["id"]

    # slang + habit ARE compatible -> merges into r3!
    r4 = mgr.record_chronicle(
        scope,
        topic="周五火锅副本习惯",
        text="每周五下班后群友固定喊一声刷火锅副本打卡",
        category="habit",
        tags=["周五打卡"],
        evidence_seqs=[25],
        embedding=vec_a,
        created_at=1_793_001_200.0,
    )
    assert r4["recorded"] is True
    assert r4["id"] == r3["id"]
    assert r4["merged"] is True

    entries = {e["id"]: e for e in mgr.view(scope)["entries"]}
    assert len(entries) == 2
    merged_hotpot = entries[r1["id"]]
    assert merged_hotpot["heat"] == 2
    assert merged_hotpot["category"] == "milestone"
    assert merged_hotpot["topic"] == "周六火锅达成之约"
    assert set(merged_hotpot["evidence_seqs"]) == {10, 15}
    assert {"火锅", "聚餐", "重庆老火锅", "约定"}.issubset(set(merged_hotpot["tags"]))

    revs = mgr.list_chronicle_revisions(scope, r1["id"])
    assert len(revs) == 1
    assert revs[0]["topic"] == "周末火锅计划"
    assert revs[0]["text"] == "群里讨论周六去吃重庆老火锅"

    # Profile revision history + relationship slot end-to-end via SessionCompressor
    mgr.append_slice(
        scope,
        epoch=0,
        first_seq=30,
        last_seq=30,
        kind="fold",
        messages=[
            {
                "seq": 30,
                "role": "user",
                "user_id": "8001",
                "speaker": "小琳",
                "text": "我平时和哈基米像一起追番的老搭档一样",
                "created_at": 1_793_002_000.0,
            }
        ],
    )
    llm1 = FakeLLMProvider(
        "vertex",
        responses=[
            json.dumps(
                {
                    "profiles": [
                        {
                            "member_id": "8001",
                            "slot": "relationship",
                            "text": "和哈基米是一起追番的老搭档",
                            "evidence_seq": 30,
                            "quote": "我平时和哈基米像一起追番的老搭档一样",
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
    comp1 = SessionCompressor(
        mgr, LLMRouter(settings, primary=FakeLLMProvider("hermes"), fallback=llm1)
    )
    c1 = await comp1.compress_scope(scope)
    assert c1["profiles_written"] == 1

    mgr.append_slice(
        scope,
        epoch=0,
        first_seq=31,
        last_seq=31,
        kind="fold",
        messages=[
            {
                "seq": 31,
                "role": "user",
                "user_id": "8001",
                "speaker": "小琳",
                "text": "现在我们不仅是追番老搭档，还常一起联机打生存",
                "created_at": 1_793_003_000.0,
            }
        ],
    )
    llm2 = FakeLLMProvider(
        "vertex",
        responses=[
            json.dumps(
                {
                    "profiles": [
                        {
                            "member_id": "8001",
                            "slot": "relationship",
                            "text": "和哈基米是追番老搭档且经常一起联机打生存",
                            "evidence_seq": 31,
                            "quote": "现在我们不仅是追番老搭档，还常一起联机打生存",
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
    comp2 = SessionCompressor(
        mgr, LLMRouter(settings, primary=FakeLLMProvider("hermes"), fallback=llm2)
    )
    c2 = await comp2.compress_scope(scope)
    assert c2["profiles_written"] == 1

    pre = mgr.prefetch(scope, user_id="8001", query="", recall=False)
    assert "联机打生存" in pre["speaker_profile"]["relationship"]
    pro_revs = mgr.list_profile_revisions(scope, "8001", "relationship")
    assert len(pro_revs) == 1
    assert pro_revs[0]["text"] == "和哈基米是一起追番的老搭档"


def test_zone1_prune_protects_evidence_referenced_cold_slices(settings: Settings) -> None:
    """prune() NEVER deletes cold slices referenced by active/archived chronicles or profiles."""
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)
    scope = "home:onebot:10001:group:62001"
    now = 1_800_000_000.0
    old_ts = now - 120 * 86400.0

    sl1 = mgr.append_slice(
        scope,
        epoch=0,
        first_seq=1,
        last_seq=3,
        kind="fold",
        created_at=old_ts,
        messages=[
            {"seq": 1, "role": "user", "user_id": "3001", "text": "前情"},
            {"seq": 2, "role": "user", "user_id": "3001", "text": "我是后端架构师，不喝含糖饮料"},
            {"seq": 3, "role": "assistant", "text": "收到"},
        ],
    )
    sl2 = mgr.append_slice(
        scope,
        epoch=0,
        first_seq=4,
        last_seq=6,
        kind="fold",
        created_at=old_ts,
        messages=[
            {"seq": 4, "role": "user", "user_id": "3002", "text": "来定个里程碑"},
            {"seq": 5, "role": "user", "user_id": "3002", "text": "今天群里首次全员打卡成功"},
            {"seq": 6, "role": "assistant", "text": "恭喜"},
        ],
    )
    sl3 = mgr.append_slice(
        scope,
        epoch=0,
        first_seq=7,
        last_seq=9,
        kind="fold",
        created_at=old_ts,
        messages=[
            {"seq": 7, "role": "user", "user_id": "3003", "text": "纯闲聊无引用消息"},
            {"seq": 9, "role": "assistant", "text": "嗯嗯"},
        ],
    )

    # Mark all 3 slices done and wire:
    # - Slice 1 referenced by non-deleted profile (source_seq=2)
    # - Slice 2 referenced by ARCHIVED non-deleted chronicle (evidence_seqs=[5])
    # - Slice 3 unreferenced!
    c_res = mgr.record_chronicle(
        scope,
        topic="全员打卡里程碑",
        text="群里首次全员打卡成功",
        category="milestone",
        evidence_seqs=[5],
        created_at=old_ts,
    )
    ver = mgr.view(scope)["version"]
    mgr.edit_many(scope, version=ver, edits=[{"id": c_res["id"], "action": "archive"}])

    opened = mgr._open_or_init(scope, create=False, readonly=False)
    assert opened is not None
    conn, _, shash = opened
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        for sid in (sl1["slice_id"], sl2["slice_id"], sl3["slice_id"]):
            conn.execute("UPDATE memory_slice_jobs SET status='done' WHERE id=?", (sid,))
        conn.execute(
            "INSERT INTO member_profiles("
            "member_id, slot, payload, expires, locked, deleted, updated, source_id, archived"
            ") VALUES (?,?,?,?,0,0,?,?,0)",
            (
                "3001",
                "preferences",
                vault.seal(
                    f"session:{shash}:p:3001:preferences",
                    {"text": "不喝含糖饮料", "source_seq": 2},
                ),
                0.0,
                old_ts,
                sl1["slice_id"],
            ),
        )
        conn.execute("COMMIT")

    pruned = mgr.prune(scope, cold_slice_days=30, now=now)
    assert pruned["cold_history_slices"] == 1

    opened2 = mgr._open_or_init(scope, create=False, readonly=True)
    assert opened2 is not None
    conn2, _, _ = opened2
    with closing(conn2):
        remaining = {
            str(r["id"]) for r in conn2.execute("SELECT id FROM cold_history_slices").fetchall()
        }
    assert remaining == {sl1["slice_id"], sl2["slice_id"]}


def test_zone1_api_archive_unarchive_entries_and_new_categories(
    client: TestClient, service: MemoryService
) -> None:
    """HTTP API supports milestone/habit categories, archive/unarchive, and include_archived."""
    assert {"alias", "preferences", "boundaries", "state", "relationship"} == VALID_SLOTS
    assert VALID_CATEGORIES == {
        "event",
        "milestone",
        "slang",
        "habit",
        "consensus",
        "open_question",
    }
    hdr = auth_header(SESSION_TOKEN)

    r_ms = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=hdr,
        json={
            "topic": "百日纪念",
            "text": "群聊成立一百天大家一起发烟花庆祝",
            "category": "milestone",
            "tags": ["纪念"],
        },
    )
    assert r_ms.status_code == 200 and r_ms.json()["recorded"] is True
    cid = r_ms.json()["id"]

    r_hab = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=hdr,
        json={
            "topic": "深夜早安打卡",
            "text": "群友习惯凌晨两点互道早安",
            "category": "habit",
            "tags": ["习惯"],
        },
    )
    assert r_hab.status_code == 200 and r_hab.json()["recorded"] is True

    # Archive milestone via PUT /{scope}/entries
    entries_before = client.get(f"/v1/sessions/{PINNED_SCOPE}/entries", headers=hdr).json()
    assert len(entries_before["entries"]) == 2
    ar = client.put(
        f"/v1/sessions/{PINNED_SCOPE}/entries",
        headers=hdr,
        json={"version": entries_before["version"], "edits": [{"id": cid, "action": "archive"}]},
    )
    assert ar.status_code == 200

    # Default GET /entries hides archived; include_archived=true reveals it!
    active_only = client.get(f"/v1/sessions/{PINNED_SCOPE}/entries", headers=hdr).json()
    assert len(active_only["entries"]) == 1
    with_arch = client.get(
        f"/v1/sessions/{PINNED_SCOPE}/entries?include_archived=true", headers=hdr
    ).json()
    assert len(with_arch["entries"]) == 2
    st = client.get(f"/v1/sessions/{PINNED_SCOPE}/stats", headers=hdr).json()
    assert st["dual_entries_count"] == 1
    assert st["archived_entries_count"] == 1
    assert st["archived_owner_legacy"] is False

    # Prefetch & probe_resonance exclude archived chronicle
    pf = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1001", "query": "百日纪念 烟花", "recall": True},
    ).json()
    assert pf["chronicle_recall"] == []

    # Unarchive brings it back to active recall
    un = client.put(
        f"/v1/sessions/{PINNED_SCOPE}/entries",
        headers=hdr,
        json={"version": active_only["version"], "edits": [{"id": cid, "action": "unarchive"}]},
    )
    assert un.status_code == 200
    pf2 = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "1001", "query": "百日纪念 烟花", "recall": True},
    ).json()
    assert len(pf2["chronicle_recall"]) == 1

    # set_archived_owner_legacy toggles enabled & archived_owner_legacy reversibly
    flag_on = service.sessions.set_archived_owner_legacy(PINNED_SCOPE, True)
    assert flag_on["enabled"] is False and flag_on["archived_owner_legacy"] is True
    st_arch = client.get(f"/v1/sessions/{PINNED_SCOPE}/stats", headers=hdr).json()
    assert st_arch["enabled"] is False and st_arch["archived_owner_legacy"] is True

    flag_off = service.sessions.set_archived_owner_legacy(PINNED_SCOPE, False)
    assert flag_off["enabled"] is True and flag_off["archived_owner_legacy"] is False
    st_restored = client.get(f"/v1/sessions/{PINNED_SCOPE}/stats", headers=hdr).json()
    assert st_restored["enabled"] is True and st_restored["archived_owner_legacy"] is False
