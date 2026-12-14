"""Regression tests for identity, epoch and atomicity at write boundaries."""

import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from tests.conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SCOPE,
    SESSION_TOKEN,
    WORLD_TOKEN,
    auth_header,
)


@pytest.mark.parametrize("token", [OWNER_TOKEN, ADMIN_TOKEN])
def test_dual_zone_ledger_writes_require_visibility(client, token):
    path = "/v1/world/ledger"
    item = {"source_module": "test", "event_type": "example", "summary": "private"}
    assert client.post(path, json=item, headers=auth_header(token)).status_code == 422
    assert client.get(path, headers=auth_header(WORLD_TOKEN)).json()["items"] == []
    for visibility in ("owner_private", "public"):
        response = client.post(
            path, json={**item, "visibility": visibility}, headers=auth_header(token)
        )
        assert response.json()["visibility"] == visibility
    public = client.post(path, json=item, headers=auth_header(WORLD_TOKEN))
    assert public.json()["visibility"] == "public"


def test_reset_blocks_old_writes_and_sequence_reuse(client, service):
    path = f"/v1/sessions/{PINNED_SCOPE}"
    headers = auth_header(SESSION_TOKEN)
    old = {"messages": [{"seq": 1, "role": "user", "text": "old"}]}
    assert client.post(path + "/slices", json=old, headers=headers).status_code == 200
    assert client.post(path + "/clear", headers=headers).json()["epoch"] == 1
    for route in ("/slices", "/compress"):
        for body in (old, {**old, "epoch": 0}, {**old, "epoch": 2}):
            rejected = client.post(path + route, json=body, headers=headers)
            assert rejected.status_code == 409
            assert rejected.json()["error"]["code"] == "session_changed"
    new = {"epoch": 1, "messages": [{"seq": 1, "role": "user", "text": "new"}]}
    assert client.post(path + "/slices", json=new, headers=headers).json()["status"] == "pending"
    assert client.post(path + "/slices", json=new, headers=headers).json()["duplicate"]
    snapshot = service.sessions.claim_pending_slices(PINNED_SCOPE)
    assert snapshot["epoch"] == 1
    assert [m["text"] for m in snapshot["messages"]] == ["new"]


@pytest.mark.parametrize("path", ["/v1/events", "/v1/events/batch"])
def test_batch_rejects_every_item_on_invalid_input(client, service, path):
    valid = {"user": "test", "assistant": "reply"}
    before = service.owner.cursor()
    for events in (
        [],
        [valid, {"user": "missing reply"}],
        [valid, {"dialogue": {**valid, "user": " "}}],
        [valid, {**valid, "timestamp": "invalid"}],
        [valid, {**valid, "timestamp_utc": "inf"}],
    ):
        rejected = client.post(path, json={"events": events}, headers=auth_header(OWNER_TOKEN))
        assert rejected.status_code == 422
        assert rejected.json()["error"]["code"] == "validation_error"
    assert service.owner.stats()["events_total"] == 0
    assert service.owner.cursor() == before
    assert not service.workers._archive_wakeup.is_set()


def test_batch_rolls_back_sql_failure_then_replays_once(service, monkeypatch):
    store = service.owner
    notify = Mock()
    monkeypatch.setattr(store, "_mutation_cb", notify)
    event = {"user_text": "test", "assistant_text": "reply", "dedupe_key": "first"}
    batch = [event, event, {**event, "dedupe_key": "last"}]
    before = store.cursor()
    with closing(store._connect()) as db:
        db.execute(
            "CREATE TRIGGER fail_last BEFORE INSERT ON events WHEN NEW.dedupe_key='last' "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            store.ingest_events(batch)
        assert store.stats()["events_total"] == 0
        assert store.cursor() == before
        notify.assert_not_called()
        db.execute("DROP TRIGGER fail_last")
    results = store.ingest_events(batch)
    assert [r["duplicate"] for r in results] == [False, True, False]
    assert all(r["duplicate"] for r in store.ingest_events(batch))
    assert store.cursor() == before + 2
    assert notify.call_count == 2


def test_pre_upgrade_stale_slice_cannot_reserve_current_sequence(service):
    sessions = service.sessions
    fields = {"first_seq": 1, "last_seq": 1}
    sessions.append_slice(
        PINNED_SCOPE,
        epoch=0,
        messages=[{"seq": 1, "text": "old"}],
        **fields,
    )
    # Reproduce an old database with stale jobs and an unversioned coverage table.
    db, _, _ = sessions._open_or_init(PINNED_SCOPE)
    with closing(db):
        db.execute("ALTER TABLE memory_covered DROP COLUMN epoch")
        db.execute("UPDATE rolling_state SET epoch=1, version=1")
        db.execute("INSERT INTO memory_covered(seq) VALUES (2)")
    assert sessions.claim_pending_slices(PINNED_SCOPE) is None
    accepted = sessions.append_slice(
        PINNED_SCOPE,
        epoch=1,
        first_seq=1,
        last_seq=2,
        messages=[{"seq": 1, "text": "new"}, {"seq": 2, "text": "already archived"}],
    )
    assert accepted["status"] == "pending"
    snapshot = sessions.claim_pending_slices(PINNED_SCOPE)
    assert [m["text"] for m in snapshot["messages"]] == ["new"]
    repeated = sessions.append_slice(
        PINNED_SCOPE,
        epoch=1,
        kind="manual",
        messages=[{"seq": 1, "text": "new"}],
        **fields,
    )
    assert repeated["status"] == "covered"
