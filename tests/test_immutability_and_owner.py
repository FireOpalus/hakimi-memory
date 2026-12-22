"""Layer 0 immutability, notebook/notes, bi-temporal facts, hybrid recall & MCP tests."""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService

from .conftest import OWNER_TOKEN, auth_header


def test_layer0_immutability_and_idempotent_dedupe(
    client: TestClient, service: MemoryService
) -> None:
    payload = {
        "dedupe_key": "antigravity:conv1:step1",
        "source_client": "antigravity_mac",
        "conversation_id": "conv1",
        "dialogue": {"user": "初次见面喵", "assistant": "你好 BOISER 喵~"},
        "tag": "greeting",
    }
    r1 = client.post("/v1/events", headers=auth_header(OWNER_TOKEN), json=payload)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["recorded"] is True and d1["duplicate"] is False
    ev_id = d1["id"]

    # Duplicate dedupe_key returns HTTP 200 duplicate=True (for outbox idempotency)
    r2 = client.post("/v1/events", headers=auth_header(OWNER_TOKEN), json=payload)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["recorded"] is False and d2["duplicate"] is True and d2["id"] == ev_id

    # PUT / PATCH / DELETE on Layer 0 event MUST fail with 405 immutable_ledger
    for method in ("PUT", "PATCH", "DELETE"):
        bad = client.request(method, f"/v1/events/{ev_id}", headers=auth_header(OWNER_TOKEN))
        assert bad.status_code == 405
        assert bad.json()["error"]["code"] == "immutable_ledger"

    # Raw SQLite trigger blocks payload mutation & deletion
    conn = service.owner._connect(readonly=False)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="immutable_layer0_event"):
            conn.execute("UPDATE events SET payload_blob=? WHERE id=?", (b"tampered", ev_id))
        with pytest.raises(sqlite3.IntegrityError, match="immutable_layer0_event"):
            conn.execute("DELETE FROM events WHERE id=?", (ev_id,))
    finally:
        conn.close()

    # Non-destructive amendment succeeds and attaches to event read
    amd = client.post(
        f"/v1/events/{ev_id}/amendments",
        headers=auth_header(OWNER_TOKEN),
        json={"kind": "note", "content": "补充备注：当晚很开心"},
    )
    assert amd.status_code == 201
    fetched = client.get(f"/v1/events/{ev_id}", headers=auth_header(OWNER_TOKEN)).json()
    assert len(fetched["amendments"]) == 1
    assert fetched["amendments"][0]["content"] == "补充备注：当晚很开心"
    assert fetched["dialogue"]["user"] == "初次见面喵"


def test_notebook_revisions_rollback_and_notes_cjk_slugs(client: TestClient) -> None:
    c1 = client.post(
        "/v1/notebook",
        headers=auth_header(OWNER_TOKEN),
        json={
            "section": "pinned_contract",
            "title": "称呼独占",
            "content": "主人只用于 BOISER",
            "tags": ["contract"],
            "dedupe_key": "contract:name",
        },
    )
    assert c1.status_code == 201
    entry_id = c1.json()["entry"]["id"]

    # Dedupe idempotency
    c_dup = client.post(
        "/v1/notebook",
        headers=auth_header(OWNER_TOKEN),
        json={
            "section": "pinned_contract",
            "title": "称呼独占",
            "content": "different",
            "dedupe_key": "contract:name",
        },
    )
    assert c_dup.status_code == 200 and c_dup.json()["created"] is False

    # Patch saves revision, rollback restores original
    upd = client.patch(
        f"/v1/notebook/{entry_id}",
        headers=auth_header(OWNER_TOKEN),
        json={"content": "修订版内容", "reason": "test_edit"},
    )
    assert upd.status_code == 200
    assert upd.json()["entry"]["content"] == "修订版内容"

    revs = client.get(
        f"/v1/notebook/{entry_id}/revisions", headers=auth_header(OWNER_TOKEN)
    ).json()["revisions"]
    assert len(revs) >= 2
    orig_rev_id = revs[0]["id"]  # saved pre-edit snapshot
    rb = client.post(
        f"/v1/notebook/{entry_id}/rollback",
        headers=auth_header(OWNER_TOKEN),
        json={"revision_id": orig_rev_id},
    )
    assert rb.status_code == 200
    assert rb.json()["entry"]["content"] == "主人只用于 BOISER"

    # CJK slug allowed, traversal blocked
    note_ok = client.post(
        "/v1/notes",
        headers=auth_header(OWNER_TOKEN),
        json={"slug": "卫戍协议_notes", "content": "# 卫戍协议\n第一条笔记", "tags": ["game"]},
    )
    assert note_ok.status_code == 201
    note_bad = client.post(
        "/v1/notes",
        headers=auth_header(OWNER_TOKEN),
        json={"slug": "../etc/passwd", "content": "nope"},
    )
    assert note_bad.status_code == 422


def test_bitemporal_facts_1hop_graph_and_hybrid_recall(client: TestClient) -> None:
    # Record initial thesis fact
    f1 = client.post(
        "/v1/facts",
        headers=auth_header(OWNER_TOKEN),
        json={
            "source": "antigravity_mac",
            "topic": "thesis_stage",
            "text": "BOISER 正在准备硕士开题报告",
            "category": "milestone",
            "entities": ["BOISER", "硕士论文"],
            "dedupe_key": "thesis:stage",
        },
    ).json()

    # Supersede topic -> old row preserved with superseded_by
    f2 = client.post(
        "/v1/facts",
        headers=auth_header(OWNER_TOKEN),
        json={
            "source": "antigravity_mac",
            "topic": "thesis_stage",
            "text": "BOISER 开题报告通过，进入论文写稿期",
            "category": "milestone",
            "entities": ["BOISER", "硕士论文"],
            "supersedes_topic": "thesis_stage",
            "dedupe_key": "thesis:stage",
        },
    ).json()
    assert f1["id"] in f2["superseded_ids"]

    # Record a 1-hop neighbor sharing entity "硕士论文"
    f3 = client.post(
        "/v1/facts",
        headers=auth_header(OWNER_TOKEN),
        json={
            "source": "antigravity_mac",
            "topic": "advisor_feedback",
            "text": "后续使用 Gemini 4 Carbon 辅助精修章节结构",
            "category": "plan",
            "entities": ["硕士论文", "Gemini 4 Carbon"],
        },
    ).json()

    # Hybrid recall should find active f2 and pull 1-hop neighbor f3 via shared entity "硕士论文"
    rec = client.post(
        "/v1/recall",
        headers=auth_header(OWNER_TOKEN),
        json={"query": "开题报告通过", "limit": 6, "expand_hops": 1, "layers": ["facts"]},
    ).json()
    ids = [it["id"] for it in rec["items"]]
    assert f2["id"] in ids
    assert f1["id"] not in ids  # superseded excluded by default
    assert f3["id"] in ids  # 1-hop entity expansion!

    # Session context includes badges and hot-cache incremental cursor
    client.post(
        "/v1/events",
        headers=auth_header(OWNER_TOKEN),
        json={
            "source_client": "qq_private",
            "dedupe_key": "qq:turn:1",
            "user": "测试<tag>转义",
            "assistant": "好的收到喵",
        },
    )
    ctx = client.get("/v1/session-context", headers=auth_header(OWNER_TOKEN)).json()
    assert ctx["rendered_context"].startswith("【哈基米记忆中枢已连接】")
    assert "\\u003ctag\\u003e" in ctx["rendered_context"]
    assert any(ev["source_badge"] == "[QQ]" for ev in ctx["recent"])

    hc1 = client.get("/v1/sync/hot-cache", headers=auth_header(OWNER_TOKEN)).json()
    assert hc1["full_snapshot"] is True
    hc2 = client.get(
        f"/v1/sync/hot-cache?since_cursor={hc1['cursor']}", headers=auth_header(OWNER_TOKEN)
    ).json()
    assert hc2["full_snapshot"] is False


def test_mcp_streamable_http_tools(client: TestClient) -> None:
    hdr = auth_header(OWNER_TOKEN)
    init = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
    )
    assert init.status_code == 200
    assert init.json()["result"]["serverInfo"]["name"] == "hakimi-memory"

    # Trailing slash /mcp/ MUST also succeed directly (no 307 redirect, #24-4)
    ping_slash = client.post(
        "/mcp/",
        headers=hdr,
        json={"jsonrpc": "2.0", "id": 99, "method": "ping"},
        follow_redirects=False,
    )
    assert ping_slash.status_code == 200
    assert ping_slash.json()["result"] == {}

    listed = client.post(
        "/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    )
    tool_names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert {
        "memory_recall",
        "memory_get_evidence",
        "memory_add_note",
        "memory_record_experience",
        "memory_list_recent",
        "memory_status",
        "memory_amend_event",
    } <= tool_names

    # Call memory_record_experience -> memory_recall round-trip
    rec_exp = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "memory_record_experience",
                "arguments": {
                    "summary": "Hermes 完成了 DX4600 磁盘健康巡检，全部 SSD 正常",
                    "topic": "dx4600_ssd_check",
                    "entities": ["DX4600", "SSD"],
                    "source": "hermes",
                },
            },
        },
    )
    assert rec_exp.status_code == 200
    assert rec_exp.json()["result"]["isError"] is False

    recall_mcp = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "memory_recall", "arguments": {"query": "DX4600 磁盘健康巡检"}},
        },
    )
    parsed = json.loads(recall_mcp.json()["result"]["content"][0]["text"])
    assert any("DX4600" in it["text"] for it in parsed["items"])

    # memory_record_experience with optional evidence_event_ids persists deduplicated refs
    ev_resp = client.post(
        "/v1/events",
        headers=hdr,
        json={
            "id": "mem_exp_ev_01",
            "dedupe_key": "exp-ev-01",
            "source_client": "antigravity_mac",
            "dialogue": {
                "user": "确认把财务系统指针写进里程碑。",
                "assistant": "已按分层方案落盘。",
            },
        },
    )
    assert ev_resp.status_code == 200

    rec_with_ev = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "memory_record_experience",
                "arguments": {
                    "summary": "DX4600 完成财务系统隔离部署并接通只读 MCP",
                    "topic": "hakimi_finance_launch",
                    "entities": ["DX4600", "hakimi-finance"],
                    "source": "antigravity",
                    "evidence_event_ids": ["mem_exp_ev_01", " mem_exp_ev_01 ", ""],
                },
            },
        },
    )
    assert rec_with_ev.status_code == 200
    assert rec_with_ev.json()["result"]["isError"] is False
    rec_payload = json.loads(rec_with_ev.json()["result"]["content"][0]["text"])
    listed = client.get("/v1/facts", headers=hdr).json()["items"]
    matched = next(f for f in listed if f["id"] == rec_payload["id"])
    assert matched["category"] == "experience"
    assert matched["evidence_event_ids"] == ["mem_exp_ev_01"]

    # Non-list evidence_event_ids fails validation cleanly via MCP isError
    rec_bad_ev = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "memory_record_experience",
                "arguments": {
                    "summary": "invalid evidence type",
                    "topic": "bad_ev_type",
                    "evidence_event_ids": "mem_exp_ev_01",
                },
            },
        },
    )
    assert rec_bad_ev.status_code == 200
    assert rec_bad_ev.json()["result"]["isError"] is True
