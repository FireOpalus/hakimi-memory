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
