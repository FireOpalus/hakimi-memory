"""Exercise queries and worker writes while their model calls are suspended."""

import asyncio
import gc
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from hakimi_memory.exporter import _DriveUploader


def _pause_embedding(service, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    embed = service.embedder.embed_one

    async def delayed(text, **kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), timeout=3)
        return await embed(text, **kwargs)

    monkeypatch.setattr(service.embedder, "embed_one", delayed)
    return started, release


@pytest.mark.parametrize("invalidate", [False, True])
async def test_in_flight_query_keeps_snapshot(service, monkeypatch, invalidate):
    started, release = _pause_embedding(service, monkeypatch)
    vector = service.embedder._vec("blue")
    event = service.owner.ingest_event(user_text="blue", assistant_text="red", embedding=vector)
    task = asyncio.create_task(service.retriever.recall("blue"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        if invalidate:
            service.retriever.invalidate()
        else:
            service.owner.ingest_event(user_text="green", assistant_text="white")
        await service.retriever.debug_search("blue", query_vector=vector)
    finally:
        release.set()
        result = await task
    assert event["id"] in {hit["id"] for hit in result["items"]}


async def test_validity_changes_without_writes(service):
    service.owner.record_fact(source="test", topic="colour", text="blue", now=100, valid_until=200)
    service.owner.record_fact(source="test", topic="colour", text="green", now=100, valid_from=200)
    for now, expected in ((150, "blue"), (200, "green"), (210, "green")):
        recall = await service.retriever.recall("colour", now=now)
        debug = await service.retriever.debug_search("colour", now=now)
        assert [h["text"] for h in recall["items"]] == [expected]
        assert [h["id"] for h in debug["results"]] == [recall["items"][0]["id"]]
        all_hits = await service.retriever.recall("", now=now, include_superseded=True)
        assert {h["text"]: h["is_active"] for h in all_hits["items"]} == {
            "blue": now < 200,
            "green": now >= 200,
        }


async def test_backfill_visible_to_warm_index_and_duplicate_jobs_ignored(service):
    service.s.conversation_summary_turns = 60
    owner = service.owner
    owner.ingest_event(user_text="u", assistant_text="a")
    owner.record_fact(source="test", topic="colour", text="blue")
    owner.save_episode(
        episode_id="ep",
        batch_id="batch",
        period="week",
        month="2026-10",
        start_ts=100,
        end_ts=200,
        overview="a week",
        bullets=[],
    )
    assert service.retriever.snapshot_stats()["semantic_vectors"] == 0
    duplicate_jobs = owner.select_backfill_jobs()
    assert await service.workers.run_backfill_pass() == 3
    assert service.retriever.snapshot_stats()["semantic_vectors"] == 3
    cursor = owner.cursor()
    assert owner.apply_backfill(duplicate_jobs, [service.embedder._vec("other")] * 3) == 0
    assert owner.cursor() == cursor


async def test_edits_during_backfill_discard_only_stale_rows(service, monkeypatch):
    owner = service.owner
    started, release = _pause_embedding(service, monkeypatch)
    entry = owner.add_notebook_entry(section="manual_memo", content="blue")["entry"]
    owner.upsert_note_doc(slug="demo", content="text", category="before", created_at=100)
    owner.record_fact(source="test", topic="colour", text="red", dedupe_key="k", now=100)
    owner.ingest_event(user_text="unchanged", assistant_text="reply")
    task = asyncio.create_task(service.workers.run_backfill_pass())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        owner.update_notebook_entry(entry["id"], content="white")
        owner.upsert_note_doc(
            slug="demo", content="text", category="after", mode="replace", created_at=100
        )
        owner.record_fact(source="test", topic="colour", text="pink", dedupe_key="k", now=100)
    finally:
        release.set()
        changed = await task
    assert changed == 1
    pending = {j.layer: j.text for j in owner.select_backfill_jobs()}
    assert pending == {
        "notebook": "title: none | text: white",
        "notes": "title: demo | text: after text",
        "facts": "title: colour | text: pink",
    }
    assert await service.workers.run_backfill_pass() == 3
    assert owner.load_all_notebook_vectors()[0][1] == service.embedder._vec(
        "title: none | text: white"
    )
    assert owner.load_all_notes_vectors()[0][1] == service.embedder._vec(
        "title: demo | text: after text"
    )
    assert not owner.select_backfill_candidates()


@pytest.mark.parametrize("fail_export", [True, False])
async def test_export_and_backup_fail_independently(service, monkeypatch, fail_export):
    worker = service.workers
    worker.s.gdrive_export_enabled = True
    both_started = asyncio.Event()

    async def export():
        await asyncio.wait_for(both_started.wait(), timeout=2)
        if fail_export:
            raise RuntimeError("simulated export failure")
        return {"drive_uploaded": 1}

    async def backup():
        both_started.set()
        if not fail_export:
            raise RuntimeError("simulated backup failure")
        return {"verified": True}

    export_mock = AsyncMock(side_effect=export)
    backup_mock = AsyncMock(side_effect=backup)
    monkeypatch.setattr(worker.exporter, "run_markdown_export", export_mock)
    monkeypatch.setattr(worker.exporter, "run_encrypted_backup", backup_mock)
    monkeypatch.setattr(worker._stop, "wait", AsyncMock(return_value=True))
    await asyncio.wait_for(worker._export_backup_loop(), timeout=3)
    export_mock.assert_awaited_once()
    backup_mock.assert_awaited_once()
    assert (worker.last_export_at is None) == fail_export
    assert (worker.last_backup_at is not None) == fail_export


async def test_backup_retries_same_verified_file_without_rebuilding(service, tmp_path, monkeypatch):
    cfg = service.s
    cfg.gdrive_export_enabled = True
    cfg.background_workers_enabled = True
    cfg.local_backup_dir = tmp_path / "backups"
    cfg.gdrive_oauth_file = str(tmp_path / "mock-oauth.json")
    cfg.gdrive_backup_folder_id = "mock-target"
    worker = service.workers
    # No OAuth file. A local, decryptable backup must still be produced.
    result = await worker.run_backup()
    assert result["verified"] and result["drive_status"] == "missing_oauth"
    assert result["drive_file_id"] is None
    backup_path = Path(result["backup_file"])
    verified = service.exporter.verify_encrypted_backup(backup_path, service.vault)
    assert sorted(verified["databases"]) == ["owner.sqlite3", "world.sqlite3"]
    first_backup = worker.last_backup_at
    assert first_backup and worker.backup_retry_at and not worker.last_backup_upload_at

    await asyncio.to_thread(Path(cfg.gdrive_oauth_file).write_text, "{}")
    monkeypatch.setattr(_DriveUploader, "_access_token", AsyncMock(return_value="mock-token"))
    upload = AsyncMock(side_effect=[OSError("test"), "mock-file"])
    monkeypatch.setattr(_DriveUploader, "upload_bytes", upload)
    worker.backup_retry_at = 0
    await worker._backup_if_due()
    assert worker.backup_drive_status == "failed"
    assert worker.backup_drive_error == "OSError"
    assert not worker.last_backup_upload_at
    worker.backup_retry_at = 0
    await worker._backup_if_due()
    assert worker.last_backup_at == first_backup
    assert worker.last_backup_upload_at and not worker.backup_retry_at
    assert worker.backup_drive_status == "uploaded" and worker.backup_drive_error is None
    assert upload.await_count == 2
    ciphertext = await asyncio.to_thread(backup_path.read_bytes)
    assert all(call.kwargs["data"] == ciphertext for call in upload.await_args_list)
    assert list(cfg.local_backup_dir.iterdir()) == [backup_path]


def test_retired_index_closes_after_last_reader(service):
    snapshot = service.retriever._get_snapshot(100)
    connection = snapshot.fts
    service.retriever.invalidate()
    assert connection.execute("SELECT 1").fetchone() == (1,)
    del snapshot
    gc.collect()
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")
