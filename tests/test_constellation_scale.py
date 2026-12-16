"""Scale, projection and evidence regressions for the authenticated Inspector."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.inspector_app import create_inspector_app

from .conftest import OWNER_TOKEN, auth_header
from .test_inspector_and_diagnostics import BASE_TS, INSPECTOR_TOKEN, _make_service, _make_settings

GRAPH = "/api/graph/constellation"


def test_all_layers_without_a_sql_parameter_ceiling(
    tmp_path: Path, vault_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _make_settings(tmp_path, vault_key)
    s.conversation_summary_turns = 60
    svc = _make_service(s)
    owner = svc.owner
    for start in range(0, 203, 50):
        owner.ingest_events(
            [
                {
                    "event_id": f"e{i}",
                    "dedupe_key": f"turn-{i}",
                    "user_text": f"提问 {i}",
                    "assistant_text": f"回答 {i}",
                    "timestamp_utc": BASE_TS + i,
                }
                for i in range(start, min(start + 50, 203))
            ]
        )
    for i in range(103):
        owner.save_episode(
            episode_id=f"ep{i}",
            batch_id=f"b{i}",
            period="测试",
            month="2027-01",
            start_ts=BASE_TS + i,
            end_ts=BASE_TS + i,
            overview=f"归档 {i}",
            bullets=["测试"],
            tags=[],
            evidence_event_ids=[f"e{i}"],
            mode="test",
        )
        owner.add_notebook_entry(section="pinned_contract", title=f"条目 {i}", content=f"内容 {i}")
        owner.upsert_note_doc(slug=f"note-{i}", category="code", title=f"笔记 {i}", content="正文")
    for i in range(503):
        owner.record_fact(
            fact_id=f"f{i}",
            source="unit",
            topic=f"主题 {i}",
            text=f"事实 {i}",
            entities=["BOISER"] if i == 0 else ["Map"],
            links=[{"dst_id": "f0"}] if i == 502 else [],
            evidence_event_ids=["e0"],
            now=BASE_TS + i,
        )

    # Avoid creating eighty-three independent group databases for this projection test.
    sessions = [
        dict(
            scope=f"group:test:{i}",
            scope_hash=f"{i:016x}",
            dual_entries_count=0,
            epoch=1,
            version=1,
        )
        for i in range(83)
    ]
    monkeypatch.setattr(svc.sessions, "list_sessions", lambda **_: sessions)
    connect = owner._connect

    def limited_connection(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 64)
        return conn

    monkeypatch.setattr(owner, "_connect", limited_connection)
    headers = auth_header(INSPECTOR_TOKEN)
    with TestClient(create_inspector_app(s, service=svc)) as client:
        full = client.get(GRAPH, headers=headers).raise_for_status().json()
        assert full["counts"]["by_kind"] == {
            "fact": 503,
            "event": 203,
            "episode": 103,
            "entity": 2,
            "notebook": 103,
            "note": 103,
            "session": 83,
        }
        assert not any(full["truncated"].values())
        assert any(n["label"] == "@BOISER" and n["degree"] == 1 for n in full["nodes"])
        assert any(e["kind"] == "fact_link" for e in full["edges"])
        limits = {
            "facts": 501,
            "events": 201,
            "episodes": 101,
            "notebook": 101,
            "notes": 101,
            "sessions": 81,
        }
        custom = (
            client.get(GRAPH, headers=headers, params={f"max_{k}": v for k, v in limits.items()})
            .raise_for_status()
            .json()
        )
        assert custom["counts"]["by_kind"] == {
            "fact": 501,
            "event": 201,
            "episode": 101,
            "entity": 1,
            "notebook": 101,
            "note": 101,
            "session": 81,
        }
        assert custom["truncated"] == dict.fromkeys(limits, True)
        assert not any(e["kind"] == "fact_link" for e in custom["edges"])
        ids = {n["id"] for n in custom["nodes"]}
        assert "event:e0" in ids
        assert all({e["source"], e["target"]} <= ids for e in custom["edges"])


def test_compact_events_are_lazy_and_limits_are_independent(tmp_path: Path, vault_key: str) -> None:
    s = _make_settings(tmp_path, vault_key)
    svc = _make_service(s)
    owner = svc.owner
    owner.ingest_events(
        [
            {
                "event_id": f"e{i}",
                "dedupe_key": f"turn-{i}",
                "user_text": "问题" * 101 + f"user-end-{i}",
                "assistant_text": "回复" * 101 + f"reply-end-{i}",
                "timestamp_utc": BASE_TS + i,
            }
            for i in range(2)
        ]
    )
    owner.add_amendment("e0", content="修订原话注释")
    owner.record_fact(fact_id="f0", source="unit", topic="旧", text="旧事实", entities=["旧实体"])
    owner.record_fact(
        fact_id="f1",
        source="unit",
        topic="新",
        text="新事实",
        supersede_id="f0",
        entities=["新实体"],
        evidence_event_ids=["e0"],
    )
    with TestClient(create_inspector_app(s, service=svc)) as client:
        assert client.get(GRAPH, headers=auth_header(OWNER_TOKEN)).status_code in (401, 403)
        client.headers.update(auth_header(INSPECTOR_TOKEN))
        zipped = client.get(GRAPH, headers={"Accept-Encoding": "gzip"}).raise_for_status()
        assert zipped.headers["content-encoding"] == "gzip"
        assert zipped.headers["vary"] == "Accept-Encoding"
        assert zipped.headers["cache-control"] == "no-store"
        full = zipped.json()
        assert full["counts"]["by_kind"] == {"event": 2, "fact": 2, "entity": 2}
        original = next(n for n in full["nodes"] if n["id"] == "event:e0")
        assert original["meta"]["dialogue"]["assistant"].endswith("reply-end-0")
        params = {
            "max_events": 1,
            "max_facts": 1,
            "include_superseded": False,
            "compact_events": True,
        }
        response = client.get(GRAPH, params=params).raise_for_status()
        data = response.json()
        assert data["counts"]["by_kind"] == {"event": 1, "fact": 1, "entity": 1}
        assert {k for k, flag in data["truncated"].items() if flag} == {"events"}
        assert "user-end-" not in response.text and "reply-end-" not in response.text
        event = next(n for n in data["nodes"] if n["kind"] == "event")
        assert event["raw_id"] == "e0"  # Referenced evidence outranks the newer turn.
        assert event["meta"]["compact"] and event["meta"]["amendments_count"] == 1
        assert "dialogue" not in event["meta"] and len(event["text"]) == 140
        detail = client.get("/api/explore/events/e0").raise_for_status().json()
        assert detail["dialogue"] == original["meta"]["dialogue"]
        assert len(detail["amendments"]) == 1
        for key in full["truncated"]:
            assert client.get(GRAPH, params={f"max_{key}": 0}).status_code == 422
        identity = client.get(
            GRAPH, params={"max_events": 10**12}, headers={"Accept-Encoding": "gzip;q=0, identity"}
        ).raise_for_status()
        assert "content-encoding" not in identity.headers
        large = identity.json()
        assert large["counts"] == full["counts"]
        assert not any(large["truncated"].values())
    with pytest.raises(ValueError):
        MemoryDiagnostics(svc).build_constellation_graph(max_facts=-1)
