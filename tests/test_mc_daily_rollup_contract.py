"""Contract tests verifying hakimi-memory handles MC daily-rolled-up facts & milestones cleanly."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from tests.conftest import OWNER_TOKEN, SESSION_TOKEN, auth_header

_OWNER_HEADERS = auth_header(OWNER_TOKEN)
_SESS_SCOPE = "home:onebot:10001:private:20000"
_SESS_HEADERS = {
    **auth_header(SESSION_TOKEN),
    "X-Hakimi-Session-Scope": _SESS_SCOPE,
}


def test_mc_daily_rollup_upserts_in_place_and_keeps_milestones_separate(
    client: TestClient,
) -> None:
    """Multiple same-day MC游玩 writes upsert 1 fact; new day & MC里程碑 stay separate."""
    base_ts = time.time() - 2 * 86400.0

    # 1. Rare milestone stays a standalone permanent semantic fact.
    ms_resp = client.post(
        "/v1/facts",
        headers=_OWNER_HEADERS,
        json={
            "source": "minecraft",
            "topic": "MC里程碑:铁器阶段",
            "text": "在Minecraft生存晋升至铁器阶段!(装备:iron_pickaxe,shield)",
            "category": "event",
            "tags": ["minecraft", "MC里程碑", "iron"],
            "dedupe_key": "minecraft:mc-stage:iron",
            "now": base_ts,
        },
    )
    assert ms_resp.status_code == 200
    ms_body = ms_resp.json()
    assert ms_body["created"] is True
    assert ms_body["heat"] == 1
    assert ms_body["vector_kind"] == "semantic"

    # 2. Three 90-min sessions on 2026-12-13 all target stable daily dedupe_key & topic.
    s1 = client.post(
        "/v1/facts",
        headers=_OWNER_HEADERS,
        json={
            "source": "minecraft",
            "topic": "MC游玩:2026-12-13",
            "text": "MC游玩小记(2026-12-13,90分钟,铁器阶段):见闻: 挖矿iron_ore、熔炼iron_ingot",
            "category": "event",
            "tags": ["minecraft", "MC游玩"],
            "dedupe_key": "minecraft:mc-recap:2026-12-13",
            "now": base_ts + 100.0,
        },
    )
    assert s1.status_code == 200
    b1 = s1.json()
    assert b1["created"] is True
    assert b1["heat"] == 1

    s2 = client.post(
        "/v1/facts",
        headers=_OWNER_HEADERS,
        json={
            "source": "minecraft",
            "topic": "MC游玩:2026-12-13",
            "text": (
                "MC游玩小记(2026-12-13,2次共149分钟,铁器阶段,同服: M1haiier):"
                "聊了「M1haiier:一起下矿->好哒」;"
                "见闻: 挖矿iron_ore、熔炼iron_ingot、发现diamond_ore"
            ),
            "category": "event",
            "tags": ["minecraft", "MC游玩", "M1haiier"],
            "dedupe_key": "minecraft:mc-recap:2026-12-13",
            "now": base_ts + 5500.0,
        },
    )
    assert s2.status_code == 200
    b2 = s2.json()
    assert b2["id"] == b1["id"]
    assert b2["created"] is False
    assert b2["heat"] == 2

    s3 = client.post(
        "/v1/facts",
        headers=_OWNER_HEADERS,
        json={
            "source": "minecraft",
            "topic": "MC游玩:2026-12-13",
            "text": (
                "MC游玩小记(2026-12-13,3次共239分钟,钻石阶段,同服: M1haiier):"
                "聊了「M1haiier:一起下矿->好哒」;"
                "见闻: 挖矿iron_ore、发现diamond_ore、合成diamond_pickaxe"
            ),
            "category": "event",
            "tags": ["minecraft", "MC游玩", "M1haiier"],
            "dedupe_key": "minecraft:mc-recap:2026-12-13",
            "now": base_ts + 11000.0,
        },
    )
    assert s3.status_code == 200
    b3 = s3.json()
    assert b3["id"] == b1["id"]
    assert b3["created"] is False
    assert b3["heat"] == 3
    assert b3["vector_kind"] == "semantic"

    # 3. Next calendar day creates its own separate daily fact without touching 2026-12-13.
    day2 = client.post(
        "/v1/facts",
        headers=_OWNER_HEADERS,
        json={
            "source": "minecraft",
            "topic": "MC游玩:2026-12-14",
            "text": "MC游玩小记(2026-12-14,60分钟,钻石阶段):见闻: 外出探索",
            "category": "event",
            "tags": ["minecraft", "MC游玩"],
            "dedupe_key": "minecraft:mc-recap:2026-12-14",
            "now": base_ts + 86400.0,
        },
    )
    assert day2.status_code == 200
    bd2 = day2.json()
    assert bd2["created"] is True
    assert bd2["id"] != b1["id"]

    # 4. List facts: exactly 3 rows total (1 milestone + 2 daily rollups, zero per-90m spam).
    listed = client.get("/v1/facts", headers=_OWNER_HEADERS).json()
    assert listed["total"] == 3
    by_topic = {f["topic"]: f for f in listed["items"]}
    assert set(by_topic.keys()) == {
        "MC里程碑:铁器阶段",
        "MC游玩:2026-12-13",
        "MC游玩:2026-12-14",
    }
    assert by_topic["MC游玩:2026-12-13"]["heat"] == 3
    assert "3次共239分钟" in by_topic["MC游玩:2026-12-13"]["text"]
    assert "M1haiier" in by_topic["MC游玩:2026-12-13"]["tags"]
    assert by_topic["MC里程碑:铁器阶段"]["heat"] == 1

    # 5. Recall finds both the rolled-up daily play log and the milestone cleanly.
    rec = client.post(
        "/v1/recall",
        headers=_OWNER_HEADERS,
        json={"query": "M1haiier diamond_pickaxe", "layers": ["facts"], "limit": 5},
    ).json()
    assert any(it["topic"] == "MC游玩:2026-12-13" for it in rec["items"])


def test_mc_daily_rollup_zone1_chronicle_upserts_in_place(client: TestClient) -> None:
    """Zone 1 chronicle also collapses repeated same-day MC游玩:YYYY-MM-DD writes to 1 row."""
    scope_seg = "home%3Aonebot%3A10001%3Aprivate%3A20000"
    en = client.post(
        f"/v1/sessions/{scope_seg}/enable",
        headers=_SESS_HEADERS,
        json={"enabled": True},
    )
    assert en.status_code == 200

    for text in (
        "MC游玩小记(2026-12-13,90分钟,石器阶段):见闻: 挖矿iron_ore",
        "MC游玩小记(2026-12-13,2次共180分钟,铁器阶段):见闻: 挖矿iron_ore、晋升铁器阶段",
    ):
        resp = client.post(
            f"/v1/sessions/{scope_seg}/chronicles",
            headers=_SESS_HEADERS,
            json={
                "topic": "MC游玩:2026-12-13",
                "text": text,
                "category": "event",
                "tags": ["minecraft", "MC游玩"],
                "source_id": "plugin:minecraft:mc-recap:2026-12-13",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["recorded"] is True

    view = client.get(f"/v1/sessions/{scope_seg}/view", headers=_SESS_HEADERS).json()
    mc_entries = [e for e in view["entries"] if e["topic"] == "MC游玩:2026-12-13"]
    assert len(mc_entries) == 1
    assert "2次共180分钟" in mc_entries[0]["text"]
    assert "晋升铁器阶段" in mc_entries[0]["text"]
