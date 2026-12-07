"""Zone 0 (world.sqlite3) and Zone 1 (per-session isolated SQLite) full parity tests."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService

from .conftest import (
    OTHER_SCOPE,
    OWNER_TOKEN,
    PINNED_SCOPE,
    SESSION_TOKEN,
    WORLD_TOKEN,
    auth_header,
)


def test_zone0_ledger_public_interactions_and_shares(client: TestClient) -> None:
    # Public ledger via world token
    r_pub = client.post(
        "/v1/world/ledger",
        headers=auth_header(WORLD_TOKEN),
        json={
            "source_module": "minecraft",
            "event_type": "milestone",
            "summary": "挖到第一颗钻石",
            "dedupe_key": "diamond_1",
            "visibility": "public",
        },
    )
    assert r_pub.status_code == 200
    assert r_pub.json()["visibility"] == "public"

    # Owner-private ledger via owner token (physically in owner.sqlite3)
    r_priv = client.post(
        "/v1/world/ledger",
        headers=auth_header(OWNER_TOKEN),
        json={
            "source_module": "owner_chat",
            "event_type": "owner_commitment",
            "summary": "提醒 BOISER 今晚早点睡",
            "dedupe_key": "sleep_1",
            "visibility": "owner_private",
        },
    )
    assert r_priv.status_code == 200
    assert r_priv.json()["visibility"] == "owner_private"

    # World read sees ONLY public item
    w_list = client.get("/v1/world/ledger", headers=auth_header(WORLD_TOKEN)).json()
    assert len(w_list["items"]) == 1
    assert w_list["items"][0]["visibility"] == "public"

    # Owner read with include_owner_private sees BOTH; limit=1 still reports pending_count=2
    o_list = client.get(
        "/v1/world/ledger?include_owner_private=true", headers=auth_header(OWNER_TOKEN)
    ).json()
    assert len(o_list["items"]) == 2
    o_lim1 = client.get(
        "/v1/world/ledger?include_owner_private=true&limit=1", headers=auth_header(OWNER_TOKEN)
    ).json()
    assert len(o_lim1["items"]) == 1 and o_lim1["pending_count"] == 2 and o_lim1["due_count"] == 2

    # Consume public ledger
    cons = client.post(
        "/v1/world/ledger/minecraft:diamond_1/consume",
        headers=auth_header(WORLD_TOKEN),
        json={"consumer": "minecraft"},
    )
    assert cons.json()["consumed"] is True

    # Public interactions with atomic epoch guard & DELETE ?epoch=
    pi = client.post(
        "/v1/world/public-interactions",
        headers=auth_header(WORLD_TOKEN),
        json={
            "reply_id": "rep_1",
            "scope": PINNED_SCOPE,
            "expected_epoch": 1,
            "group_name": "测试群",
            "platform": "onebot",
            "bot_id": "10001",
            "speakers": [{"nickname": "群友A", "user_id": "222", "excerpt": "你好"}],
            "bot_reply": "喵哈喽",
        },
    )
    assert pi.status_code == 200 and pi.json()["recorded"] is True
    got_pi = client.get(
        "/v1/world/public-interactions?platform=onebot&bot_id=10001",
        headers=auth_header(OWNER_TOKEN),
    ).json()
    assert len(got_pi["items"]) == 1

    clr = client.delete(
        f"/v1/world/public-interactions/{PINNED_SCOPE}?epoch=2",
        headers=auth_header(WORLD_TOKEN),
    )
    assert clr.status_code == 200 and clr.json()["cleared"] is True
    # Stale epoch=1 insert must be rejected
    stale = client.post(
        "/v1/world/public-interactions",
        headers=auth_header(WORLD_TOKEN),
        json={
            "reply_id": "rep_stale",
            "scope": PINNED_SCOPE,
            "expected_epoch": 1,
            "group_name": "测试群",
            "platform": "onebot",
            "bot_id": "10001",
            "speakers": [],
            "bot_reply": "stale",
        },
    )
    assert stale.json()["recorded"] is False

    # Pending shares ownership split
    sh_grp = client.post(
        "/v1/world/pending-shares",
        headers=auth_header(WORLD_TOKEN),
        json={
            "target_scope": PINNED_SCOPE,
            "is_owner": False,
            "title": "群友梗",
            "summary": "新视频",
            "score": 0.72,
            "expires_at": 9999999999.0,
        },
    ).json()
    sh_own = client.post(
        "/v1/world/pending-shares",
        headers=auth_header(OWNER_TOKEN),
        json={
            "target_scope": "home:onebot:10001:private:777",
            "is_owner": True,
            "title": "给主人的私密共鸣",
            "summary": "刚刚想起之前聊过的话题",
            "score": 0.88,
            "expires_at": 9999999999.0,
        },
    ).json()
    assert sh_grp["is_owner"] is False and sh_own["is_owner"] is True
    assert (
        len(
            client.get("/v1/world/pending-shares", headers=auth_header(WORLD_TOKEN)).json()["items"]
        )
        == 1
    )
    assert (
        len(
            client.get(
                "/v1/world/pending-shares?is_owner=true", headers=auth_header(OWNER_TOKEN)
            ).json()["items"]
        )
        == 1
    )


def test_zone1_session_isolation_dual_parity_and_cold_immutability(
    client: TestClient, service: MemoryService
) -> None:
    hdr = auth_header(SESSION_TOKEN)

    # Record chronicle in PINNED_SCOPE
    c1 = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=hdr,
        json={
            "topic": "通宵翻车",
            "text": "群友立 Flag 说十点睡结果通宵打游戏",
            "category": "event",
            "tags": ["flag", "熬夜"],
        },
    )
    assert c1.status_code == 200 and c1.json()["recorded"] is True

    # Prefetch on PINNED_SCOPE finds it; OTHER_SCOPE is completely empty (strict isolation!)
    p1 = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "12345", "query": "通宵打游戏", "recall": True},
    ).json()
    assert len(p1["chronicle_recall"]) == 1

    p2 = client.post(
        f"/v1/sessions/{OTHER_SCOPE}/prefetch",
        headers=hdr,
        json={"user_id": "12345", "query": "通宵打游戏", "recall": True},
    ).json()
    assert p2["chronicle_recall"] == []

    # Probe resonance strictly scoped
    res1 = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/probe-resonance",
        headers=hdr,
        json={"query_text": "通宵打游戏", "limit": 2},
    ).json()
    assert len(res1["items"]) == 1
    res2 = client.post(
        f"/v1/sessions/{OTHER_SCOPE}/probe-resonance",
        headers=hdr,
        json={"query_text": "通宵打游戏", "limit": 2},
    ).json()
    assert res2["items"] == []

    # Optimistic concurrency version check on edit_many + locked tombstone blocks rewrite
    view = client.get(f"/v1/sessions/{PINNED_SCOPE}/view", headers=hdr).json()
    ver = view["version"]
    chron_id = view["entries"][0]["id"]
    stale_edit = client.put(
        f"/v1/sessions/{PINNED_SCOPE}/entries",
        headers=hdr,
        json={"version": ver + 99, "edits": [{"id": chron_id, "action": "delete"}]},
    )
    assert stale_edit.status_code == 409
    assert stale_edit.json()["error"]["code"] == "session_changed"

    del_ok = client.put(
        f"/v1/sessions/{PINNED_SCOPE}/entries",
        headers=hdr,
        json={"version": ver, "edits": [{"id": chron_id, "action": "delete"}]},
    )
    assert del_ok.status_code == 200

    # Re-recording locked deleted topic is blocked
    blocked = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=hdr,
        json={"topic": "通宵翻车", "text": "试图复活", "category": "event"},
    )
    assert blocked.json()["recorded"] is False

    # Append immutable cold_history_slice & verify BEFORE UPDATE trigger
    sl = client.post(
        f"/v1/sessions/{PINNED_SCOPE}/slices",
        headers=hdr,
        json={
            "epoch": 0,
            "first_seq": 1,
            "last_seq": 2,
            "kind": "fold",
            "messages": [
                {"seq": 1, "role": "user", "user_id": "555", "text": "我喜欢喝乌龙茶"},
                {"seq": 2, "role": "assistant", "text": "记下来了"},
            ],
        },
    ).json()
    assert sl["status"] == "pending"

    opened = service.sessions._open_or_init(PINNED_SCOPE, create=False, readonly=False)
    assert opened is not None
    conn, _, _ = opened
    try:
        with pytest.raises(sqlite3.IntegrityError, match="immutable cold history"):
            conn.execute(
                "UPDATE cold_history_slices SET kind='tampered' WHERE id=?", (sl["slice_id"],)
            )
    finally:
        conn.close()
