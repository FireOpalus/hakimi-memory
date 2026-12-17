"""Mac/ASGI contract tests with isolated SQLite files and no listening socket."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from clients.mac_cli.client import HakimiMemoryClient
from clients.mac_cli.config import ClientConfig
from clients.mac_cli.local_store import HotCacheStore

from .conftest import OWNER_TOKEN, auth_header


@pytest.fixture
def mac(client, tmp_path, monkeypatch):
    def request(method, path, *, query=None, body=None, **kwargs):
        res = client.request(
            method, path, params=query, json=body, headers=auth_header(OWNER_TOKEN)
        )
        res.raise_for_status()
        return res.json(), SimpleNamespace(name="in_process", tier=1)

    mac = HakimiMemoryClient(ClientConfig(mode="unified", cache_dir=tmp_path / "mac"))
    monkeypatch.setattr(mac.router, "request_json", request)
    return mac


def test_session_start_cannot_acknowledge_a_full_sync(mac, service):
    before = mac.sync_hot_cache()["cursor"]
    service.owner.upsert_note_doc(slug="new-note", content="new text")
    _, meta = mac.session_start_context()
    assert not meta["offline"]
    assert mac.cache.stats()["seen_cursor"] > before
    assert mac.cache.cursor() == before
    assert mac.sync_hot_cache()["cache"]["notes_docs"] == 1
    assert not mac.sync_hot_cache()["full_snapshot"]


def test_complete_cache_survives_truncated_session_context(mac, service):
    dialogue = {"user": "u" * 16000, "assistant": "a" * 24000}
    event = service.owner.ingest_event(
        user_text=dialogue["user"], assistant_text=dialogue["assistant"]
    )
    service.owner.add_notebook_entry(section="manual_memo", content="notebook" * 300)
    mac.sync_hot_cache()
    original = mac.cache.build_session_context_data()["notebook"]
    assert len(original) > 256
    rendered, meta = mac.session_start_context(max_notebook_chars=256)
    assert not meta["offline"]
    assert "context_excerpt_only" in rendered
    assert mac.cache.build_session_context_data()["notebook"] == original
    evidence = mac.cache.get_evidence([event["id"]])[0]
    assert evidence["dialogue"] == dialogue
    assert not evidence["context_excerpt_only"]


def test_excerpt_only_cache_identifies_partial_data_until_full_sync(mac, service):
    event = service.owner.ingest_event(user_text="blue" * 4000, assistant_text="a" * 24000)
    service.owner.add_notebook_entry(section="manual_memo", content="notebook" * 300)
    _, meta = mac.session_start_context(max_notebook_chars=256)
    assert not meta["offline"]
    assert mac.cache.cursor() is None
    ctx = mac.cache.build_session_context_data()
    assert ctx["notebook_truncated"] and ctx["recent"][0]["context_excerpt_only"]
    assert mac.cache.get_evidence([event["id"]])[0]["context_excerpt_only"]
    assert mac.cache.search("blue")[0]["context_excerpt_only"]
    assert mac.sync_hot_cache()["full_snapshot"]
    assert not mac.cache.build_session_context_data()["notebook_truncated"]
    assert not mac.cache.get_evidence([event["id"]])[0]["context_excerpt_only"]


def test_cache_upgrade_and_rollback_do_not_acknowledge_partial_snapshot(tmp_path):
    cache = HotCacheStore(tmp_path / "mac")
    with closing(cache._connect()) as db, db:
        db.execute("ALTER TABLE recent_events DROP COLUMN context_excerpt_only")
        cache._set_meta(db, "cursor", "100")
    cache = HotCacheStore(tmp_path / "mac")
    assert cache.cursor() is None
    cache.apply_hot_cache_payload({"cursor": 1, "full_snapshot": True})
    with pytest.raises(sqlite3.IntegrityError):
        cache.apply_hot_cache_payload(
            {
                "cursor": 2,
                "full_snapshot": True,
                "recent_events": [{"id": "a", "dedupe_key": "k"}, {"id": "b", "dedupe_key": "k"}],
            }
        )
    assert cache.cursor() == 1
    assert cache.stats()["recent_events"] == 0


def test_hot_cache_upgrade_clears_legacy_episodes_and_syncs_recent_facts(mac, service):
    service.owner.record_fact(
        source="antigravity_mac",
        topic="去情景归档",
        text="离线热缓存直接保留近期语义事实，不再缓存旧情景归档。",
        category="decision",
        entities=["hakimi-memory"],
    )
    with closing(mac.cache._connect()) as db, db:
        db.execute("DROP TABLE recent_facts")
        db.execute(
            "INSERT INTO recent_episodes (id, overview) VALUES (?, ?)",
            ("archive_old", "旧情景归档摘要"),
        )
        mac.cache._set_meta(db, "sync_cursor", "999999")

    reopened = HotCacheStore(mac.config.cache_dir, timezone_name=mac.config.timezone)
    assert reopened.cursor() is None
    assert reopened.stats()["recent_episodes"] == 0
    assert reopened.search("旧情景归档摘要") == []

    mac.cache = reopened
    sync_res = mac.sync_hot_cache()
    assert sync_res["full_snapshot"]
    assert mac.cache.stats()["recent_episodes"] == 0
    assert mac.cache.stats()["recent_facts"] >= 1
    hits = mac.cache.search("近期语义事实")
    assert hits and hits[0]["layer"] == "facts"
