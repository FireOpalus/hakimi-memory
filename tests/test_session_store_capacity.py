"""Tests for Zone 1 SessionStoreManager strict 512 active capacity cap & stale replay."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.auth import ApiError
from hakimi_memory.config import Settings
from hakimi_memory.storage import session_store
from hakimi_memory.storage.session_store import SessionStoreManager
from hakimi_memory.vault import Vault, pack_semantic_vector, seal_vector_blob

from .conftest import PINNED_SCOPE, SESSION_TOKEN, auth_header


def _basis_vec(dim: int, idx: int) -> bytes:
    vals = [0.0] * dim
    vals[idx % dim] = 1.0
    return pack_semantic_vector(vals)


def _seed_chronicles(
    mgr: SessionStoreManager,
    scope: str,
    *,
    count: int,
    locked_indices: set[int] | None = None,
    base_ts: float = 1_790_000_000.0,
) -> list[str]:
    locked_set = locked_indices or set()
    opened = mgr._open_or_init(scope, create=True, readonly=False)
    assert opened is not None
    conn, _clean, shash = opened
    ids: list[str] = []
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        for i in range(count):
            topic = f"容量事件{i}"
            cid = mgr.vault.digest("chronicle-topic", shash, "event", topic.lower())[:24]
            ids.append(cid)
            ts = base_ts + float(i * 10)
            data = {
                "topic": topic,
                "category": "event",
                "text": f"活跃编年史内容 {i}",
                "tags": [f"tag{i}"],
                "evidence_seqs": [],
            }
            conn.execute(
                "INSERT INTO chronicle_events("
                "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
                ") VALUES (?,?,?,?,?,?,?,0,'seed',0)",
                (
                    cid,
                    mgr.vault.seal(mgr._ctx(shash, f"e:{cid}"), data),
                    seal_vector_blob(mgr.vault, mgr._ctx(shash, f"v:{cid}"), _basis_vec(64, i)),
                    1 + i,
                    ts,
                    ts,
                    1 if i in locked_set else 0,
                ),
            )
        conn.execute("UPDATE memory_control SET ready=1 WHERE singleton=1")
        conn.execute("COMMIT")
    mgr._invalidate_index(shash)
    return ids


def _seed_profiles(
    mgr: SessionStoreManager,
    scope: str,
    *,
    count: int,
    locked_indices: set[int] | None = None,
    base_ts: float = 1_790_000_000.0,
) -> list[tuple[str, str]]:
    locked_set = locked_indices or set()
    opened = mgr._open_or_init(scope, create=True, readonly=False)
    assert opened is not None
    conn, _clean, shash = opened
    pairs: list[tuple[str, str]] = []
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        for i in range(count):
            uid = str(80000 + i)
            slot = "preferences"
            pairs.append((uid, slot))
            ts = base_ts + float(i * 10)
            conn.execute(
                "INSERT INTO member_profiles("
                "member_id, slot, payload, expires, locked, deleted, updated, source_id, archived"
                ") VALUES (?,?,?,0,?,0,?,'seed',0)",
                (
                    uid,
                    slot,
                    mgr.vault.seal(mgr._ctx(shash, f"p:{uid}:{slot}"), {"text": f"成员偏好 {i}"}),
                    1 if i in locked_set else 0,
                    ts,
                ),
            )
        conn.execute("COMMIT")
    mgr._invalidate_index(shash)
    return pairs


def _active_counts(mgr: SessionStoreManager, scope: str) -> tuple[int, int]:
    opened = mgr._open_or_init(scope, create=False, readonly=True)
    assert opened is not None
    conn, _, _ = opened
    with closing(conn):
        p_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM member_profiles WHERE deleted=0 AND archived=0"
            ).fetchone()[0]
        )
        c_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=0"
            ).fetchone()[0]
        )
    return p_cnt, c_cnt


def test_session_store_full_locked_record_and_commit_extraction_strict_cap(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_store, "MAX_ENTRIES", 3)
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)
    scope = "home:onebot:10001:group:71001"
    base_ts = 1_790_000_000.0

    _seed_chronicles(mgr, scope, count=3, locked_indices={0, 1, 2}, base_ts=base_ts)
    _seed_profiles(mgr, scope, count=3, locked_indices={0, 1, 2}, base_ts=base_ts)
    ver_before = mgr.view(scope)["version"]

    # 1. Direct record_chronicle when all active chronicles are locked -> recorded=False, no bump.
    rec = mgr.record_chronicle(
        scope,
        topic="全锁直写拦截",
        text="不允许突破 512 活跃上限",
        category="event",
        embedding=_basis_vec(64, 50),
        created_at=base_ts + 500.0,
    )
    assert rec == {"recorded": False, "id": None}
    assert mgr.view(scope)["version"] == ver_before
    assert _active_counts(mgr, scope) == (3, 3)

    # 2. commit_extraction on full-locked DB -> stores new profile & chronicle as archived=1
    #    so extracted facts are preserved in cold archive without breaching MAX_ENTRIES.
    mgr.append_slice(
        scope,
        epoch=0,
        first_seq=1,
        last_seq=1,
        kind="fold",
        messages=[
            {
                "seq": 1,
                "role": "user",
                "user_id": "90001",
                "speaker": "阿兰",
                "text": "我喜欢骑公路车，今天组团骑行了五十公里",
                "created_at": base_ts + 600.0,
            }
        ],
    )
    snap = mgr.claim_pending_slices(scope)
    assert snap is not None
    res = mgr.commit_extraction(
        scope,
        snap,
        profiles=[
            {
                "member_id": "90001",
                "slot": "preferences",
                "text": "喜欢骑公路车",
                "evidence_seq": 1,
                "quote": "我喜欢骑公路车",
                "valid_days": 0,
            }
        ],
        chronicles=[
            {
                "topic": "全锁提取归档",
                "category": "event",
                "text": "群友组团骑行五十公里",
                "tags": ["骑行"],
                "evidence_seqs": [1],
            }
        ],
        chronicle_embeddings=[_basis_vec(64, 55)],
    )
    assert res["committed"] is True
    assert res["profiles_written"] == 1
    assert res["chronicles_written"] == 1
    assert _active_counts(mgr, scope) == (3, 3)

    all_entries = {e["id"]: e for e in mgr.view(scope, include_archived=True)["entries"]}
    assert all_entries["p:90001:preferences"]["archived"] is True
    assert any(
        e.get("topic") == "全锁提取归档" and e.get("archived") is True for e in all_entries.values()
    )

    # 3. Updating an already-active unlocked chronicle succeeds in place even when others lock.
    opened = mgr._open_or_init(scope, create=False, readonly=False)
    assert opened is not None
    conn, _, shash = opened
    cid0 = vault.digest("chronicle-topic", shash, "event", "容量事件0")[:24]
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE chronicle_events SET locked=0 WHERE id=?", (cid0,))
        conn.execute("COMMIT")
    upd = mgr.record_chronicle(
        scope,
        topic="容量事件0",
        text="原位更新未锁定活跃条目",
        category="event",
        embedding=_basis_vec(64, 0),
        created_at=base_ts + 700.0,
    )
    assert upd["recorded"] is True
    assert _active_counts(mgr, scope) == (3, 3)


def test_session_store_profile_auto_archive_and_stale_chronicle_replay(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_store, "MAX_ENTRIES", 3)
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)
    scope = "home:onebot:10001:group:71002"
    base_ts = 1_791_000_000.0

    c_ids = _seed_chronicles(mgr, scope, count=3, locked_indices=set(), base_ts=base_ts)
    p_pairs = _seed_profiles(mgr, scope, count=3, locked_indices={0}, base_ts=base_ts)

    # Seed an archived chronicle with newer updated timestamp to test stale replay guard.
    opened = mgr._open_or_init(scope, create=False, readonly=False)
    assert opened is not None
    conn, _, shash = opened
    stale_cid = vault.digest("chronicle-topic", shash, "event", "归档新版本")[:24]
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO chronicle_events("
            "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
            ") VALUES (?,?,?,2,?,?,0,0,'seed',1)",
            (
                stale_cid,
                vault.seal(
                    mgr._ctx(shash, f"e:{stale_cid}"),
                    {"topic": "归档新版本", "category": "event", "text": "新版", "tags": []},
                ),
                seal_vector_blob(vault, mgr._ctx(shash, f"v:{stale_cid}"), _basis_vec(64, 60)),
                base_ts + 500.0,
                base_ts + 500.0,
            ),
        )
        conn.execute("COMMIT")
    ver_before = mgr.view(scope)["version"]

    # Stale replay must return recorded=False without evicting active chronicles or bumping version.
    stale_res = mgr.record_chronicle(
        scope,
        topic="归档新版本",
        text="过期回放",
        category="event",
        embedding=_basis_vec(64, 60),
        created_at=base_ts + 100.0,
    )
    assert stale_res == {"recorded": False, "id": None}
    assert mgr.view(scope)["version"] == ver_before
    assert _active_counts(mgr, scope) == (3, 3)

    # Profile commit_extraction at cap with unlocked profiles archives oldest UNLOCKED (index 1,
    # sparing locked index 0!) and keeps active profiles strictly == 3.
    mgr.append_slice(
        scope,
        epoch=0,
        first_seq=1,
        last_seq=1,
        kind="fold",
        messages=[
            {
                "seq": 1,
                "role": "user",
                "user_id": "90002",
                "speaker": "小陈",
                "text": "我喜欢喝无糖苏打水",
                "created_at": base_ts + 800.0,
            }
        ],
    )
    snap = mgr.claim_pending_slices(scope)
    assert snap is not None
    mgr.commit_extraction(
        scope,
        snap,
        profiles=[
            {
                "member_id": "90002",
                "slot": "preferences",
                "text": "喜欢喝无糖苏打水",
                "evidence_seq": 1,
                "quote": "我喜欢喝无糖苏打水",
                "valid_days": 0,
            }
        ],
        chronicles=[],
    )
    assert _active_counts(mgr, scope) == (3, 3)
    all_entries = {e["id"]: e for e in mgr.view(scope, include_archived=True)["entries"]}
    assert all_entries[f"p:{p_pairs[0][0]}:preferences"]["archived"] is False  # locked spared
    assert all_entries[f"p:{p_pairs[1][0]}:preferences"]["archived"] is True  # oldest unlocked
    assert all_entries["p:90002:preferences"]["archived"] is False
    # All original chronicles untouched
    assert all(all_entries[f"e:{cid}"]["archived"] is False for cid in c_ids)


def test_session_store_edit_many_capacity_rollback_and_http_409(
    client: TestClient, service: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_store, "MAX_ENTRIES", 3)
    mgr = service.sessions
    scope = PINNED_SCOPE
    base_ts = 1_792_000_000.0

    # 3 active chronicles (0 unlocked, 1 & 2 locked) + 3 active profiles (0 unlocked, 1 & 2 locked)
    c_ids = _seed_chronicles(mgr, scope, count=3, locked_indices={1, 2}, base_ts=base_ts)
    p_pairs = _seed_profiles(mgr, scope, count=3, locked_indices={1, 2}, base_ts=base_ts)

    opened = mgr._open_or_init(scope, create=False, readonly=False)
    assert opened is not None
    conn, _, shash = opened
    with closing(conn):
        conn.execute("BEGIN IMMEDIATE")
        for cid, locked, deleted, archived in (
            ("c_arc_locked", 1, 0, 1),
            ("c_arc_free", 0, 0, 1),
            ("c_deleted", 0, 1, 0),
        ):
            conn.execute(
                "INSERT INTO chronicle_events("
                "id, payload, vector, heat, created, updated, locked, deleted, source_id, archived"
                ") VALUES (?,?,?,5,?,?,?,?,'seed',?)",
                (
                    cid,
                    mgr.vault.seal(
                        mgr._ctx(shash, f"e:{cid}"),
                        {"topic": cid, "category": "event", "text": cid, "tags": []},
                    ),
                    seal_vector_blob(mgr.vault, mgr._ctx(shash, f"v:{cid}"), _basis_vec(64, 40)),
                    base_ts,
                    base_ts,
                    locked,
                    deleted,
                    archived,
                ),
            )
        for uid, deleted, archived in (("91001", 0, 1), ("91002", 1, 0)):
            conn.execute(
                "INSERT INTO member_profiles("
                "member_id, slot, payload, expires, locked, deleted, updated, source_id, archived"
                ") VALUES (?,'preferences',?,0,0,?,?,'seed',?)",
                (
                    uid,
                    mgr.vault.seal(mgr._ctx(shash, f"p:{uid}:preferences"), {"text": f"p-{uid}"}),
                    deleted,
                    base_ts,
                    archived,
                ),
            )
        conn.execute("COMMIT")

    # 1. Multi-edit batch exceeding locked capacity rolls back ENTIRE batch!
    v1 = mgr.view(scope, include_archived=True)["version"]
    with pytest.raises(ApiError) as exc_info:
        mgr.edit_many(
            scope,
            version=v1,
            edits=[
                {"id": "e:c_arc_locked", "action": "unarchive"},
                {"id": "e:c_arc_free", "action": "unarchive"},
            ],
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "memory_capacity_full"
    assert mgr.view(scope)["version"] == v1
    assert _active_counts(mgr, scope) == (3, 3)

    # 2. Multi-edit [unarchive c_arc_free, unlock c_ids[0]]:
    #    Step 1 archives c_ids[0]; Step 2 reads live archived=1 so c_ids[0] stays archived!
    r_batch = mgr.edit_many(
        scope,
        version=v1,
        edits=[
            {"id": "e:c_arc_free", "action": "unarchive"},
            {"id": f"e:{c_ids[0]}", "action": "unlock"},
        ],
    )
    assert _active_counts(mgr, scope) == (3, 3)
    by_id = {e["id"]: e for e in mgr.view(scope, include_archived=True)["entries"]}
    assert by_id[f"e:{c_ids[0]}"]["archived"] is True
    assert by_id["e:c_arc_free"]["archived"] is False

    # 3. Edit deleted chronicle -> auto-archives c_arc_free, locks c_deleted -> all 3 active locked!
    r_edit_del = mgr.edit_many(
        scope,
        version=r_batch["version"],
        edits=[{"id": "e:c_deleted", "action": "edit", "text": "人工恢复编年史"}],
    )
    assert _active_counts(mgr, scope) == (3, 3)

    # 4. HTTP PUT /v1/sessions/{scope}/entries returns 409 memory_capacity_full for BOTH
    #    unarchive AND edit-archived when all 3 active chronicles are locked.
    hdr = auth_header(SESSION_TOKEN)
    for edit_item in (
        {"id": "e:c_arc_free", "action": "unarchive"},
        {"id": "e:c_arc_free", "action": "edit", "text": "试图突破上限"},
    ):
        resp = client.put(
            f"/v1/sessions/{scope}/entries",
            headers=hdr,
            json={"version": r_edit_del["version"], "edits": [edit_item]},
        )
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "memory_capacity_full"

    # 5. Batch [delete locked active, unarchive archived] frees a slot first -> HTTP 200!
    resp_ok = client.put(
        f"/v1/sessions/{scope}/entries",
        headers=hdr,
        json={
            "version": r_edit_del["version"],
            "edits": [
                {"id": f"e:{c_ids[1]}", "action": "delete"},
                {"id": "e:c_arc_free", "action": "unarchive"},
            ],
        },
    )
    assert resp_ok.status_code == 200
    assert _active_counts(mgr, scope) == (3, 3)

    # 6. Profile reactivation via edit_many:
    #    - edit deleted 91002 archives unlocked p_pairs[0], locking all 3 active profiles.
    r_prof = mgr.edit_many(
        scope,
        version=resp_ok.json()["version"],
        edits=[{"id": "p:91002:preferences", "action": "edit", "text": "恢复画像"}],
    )
    assert _active_counts(mgr, scope) == (3, 3)
    by_id2 = {e["id"]: e for e in mgr.view(scope, include_archived=True)["entries"]}
    assert by_id2[f"p:{p_pairs[0][0]}:preferences"]["archived"] is True

    #    - now all 3 active profiles are locked -> unarchive & edit archived 91001 reject with 409!
    for edit_item in (
        {"id": "p:91001:preferences", "action": "unarchive"},
        {"id": "p:91001:preferences", "action": "edit", "text": "突破画像上限"},
    ):
        with pytest.raises(ApiError) as prof_exc:
            mgr.edit_many(scope, version=r_prof["version"], edits=[edit_item])
        assert prof_exc.value.status_code == 409
        assert prof_exc.value.code == "memory_capacity_full"


def test_session_store_stats_reports_true_count_without_limit(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_store, "MAX_ENTRIES", 3)
    vault = Vault(settings.effective_encryption_key)
    mgr = SessionStoreManager(settings, vault)
    scope = "home:onebot:10001:group:71003"
    _seed_chronicles(mgr, scope, count=5)
    _seed_profiles(mgr, scope, count=4)

    st = mgr.stats(scope)
    assert st["dual_entries_count"] == 9
    # Verify raw DB row counts agree
    _, _, path = mgr.db_path(scope)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM chronicle_events").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM member_profiles").fetchone()[0] == 4
