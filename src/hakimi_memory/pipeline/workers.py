"""Background async supervisor for embedding backfill, session archives and Drive backups."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import Settings
from ..exporter import MemoryExporter
from ..storage.agy_index import AgyIndex
from ..storage.knowledge_store import KnowledgeStore
from ..storage.owner_store import OwnerStore
from ..storage.self_store import SelfStore
from ..storage.workspace_store import WorkspaceStoreManager
from ..storage.world_store import WorldStore
from .archiver import EpisodeArchiver
from .embedder import EmbeddingService
from .fact_extractor import FactExtractor
from .session_compressor import SessionCompressor

log = logging.getLogger("hakimi_memory.workers")


class BackgroundSupervisor:
    """Lightweight cooperative background workers (zero MacBook load; runs on DX4600)."""

    def __init__(
        self,
        settings: Settings,
        owner_store: OwnerStore,
        embedder: EmbeddingService,
        archiver: EpisodeArchiver,
        fact_extractor: FactExtractor,
        exporter: MemoryExporter,
        *,
        agy: AgyIndex | None = None,
        session_compressor: SessionCompressor | None = None,
        workspaces: WorkspaceStoreManager | None = None,
        knowledge: KnowledgeStore | None = None,
        self_store: SelfStore | None = None,
        world_store: WorldStore | None = None,
    ) -> None:
        self.s = settings
        self.owner = owner_store
        self.embedder = embedder
        self.archiver = archiver
        self.fact_extractor = fact_extractor
        self.exporter = exporter
        self.agy = agy
        self.session_compressor = session_compressor
        self.workspaces = workspaces
        self.knowledge = knowledge
        self.self_store = self_store
        self.world_store = world_store
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()
        self._embed_wakeup = asyncio.Event()
        self._archive_wakeup = asyncio.Event()
        self.last_export_at: float | None = None
        self.last_backup_at: float | None = None
        self.last_export_error: str | None = None
        self.last_backup_error: str | None = None
        self.last_backup_upload_at: float | None = None
        self.backup_drive_status: str | None = None
        self.backup_drive_error: str | None = None
        self.backup_retry_at: float | None = None
        self._pending_backup: tuple[Path, str] | None = None
        self._backup_lock = asyncio.Lock()

    def notify_event_ingested(self) -> None:
        self._embed_wakeup.set()
        self._archive_wakeup.set()

    def start(self) -> None:
        if not self.s.background_workers_enabled or self._tasks:
            return
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._embed_loop(), name="hakimi-mem-embed"),
            asyncio.create_task(self._archive_loop(), name="hakimi-mem-archive"),
            asyncio.create_task(self._export_backup_loop(), name="hakimi-mem-export"),
        ]
        if self.session_compressor is not None:
            self._tasks.append(
                asyncio.create_task(
                    self._session_compress_loop(), name="hakimi-mem-session-compress"
                )
            )

    async def stop(self) -> None:
        self._stop.set()
        self._embed_wakeup.set()
        self._archive_wakeup.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def run_backfill_pass(self, *, limit: int = 32) -> int:
        jobs = self.owner.select_backfill_jobs(limit=limit)
        if not jobs:
            return 0
        blobs = await self.embedder.embed_texts(
            [job.text for job in jobs], task_type="RETRIEVAL_DOCUMENT"
        )
        return self.owner.apply_backfill(jobs, blobs)

    async def run_session_backfill_pass(self, *, limit: int = 32) -> int:
        if self.session_compressor is None:
            return 0
        jobs = self.session_compressor.sessions.list_backfill_chronicles(limit=limit)
        if not jobs:
            return 0
        # STRICT ZONE ISOLATION: Zone 1 session texts MUST NEVER populate Zone 2 owner cache.
        blobs = await self.embedder.embed_texts(
            [job["text"] for job in jobs],
            task_type="RETRIEVAL_DOCUMENT",
            use_owner_cache=False,
        )
        updates = [(job["scope"], job["cid"], blob) for job, blob in zip(jobs, blobs, strict=True)]
        return self.session_compressor.sessions.apply_backfill_chronicles(updates)

    async def run_workspace_backfill_pass(self, *, limit: int = 32) -> int:
        if self.workspaces is None:
            return 0
        jobs = self.workspaces.list_backfill_entries(limit=limit)
        if not jobs:
            return 0
        # STRICT ZONE ISOLATION: Zone V2 workspace texts MUST NEVER populate Zone 2 owner cache.
        blobs = await self.embedder.embed_texts(
            [job["text"] for job in jobs],
            task_type="RETRIEVAL_DOCUMENT",
            use_owner_cache=False,
        )
        updates = [
            (job["workspace_id"], job["entry_id"], blob)
            for job, blob in zip(jobs, blobs, strict=True)
        ]
        return self.workspaces.apply_backfill_entries(updates)

    async def run_knowledge_backfill_pass(self, *, limit: int = 32) -> int:
        if self.knowledge is None or not self.s.knowledge_enabled:
            return 0
        jobs = self.knowledge.list_backfill_chunks(limit=limit)
        if not jobs:
            return 0
        # STRICT ZONE ISOLATION: Zone K chunks MUST NEVER populate Zone 2 owner cache.
        blobs = await self.embedder.embed_texts(
            [job["embed_text"] for job in jobs],
            task_type="RETRIEVAL_DOCUMENT",
            use_owner_cache=False,
        )
        updates = [(job["chunk_id"], blob) for job, blob in zip(jobs, blobs, strict=True)]
        return self.knowledge.apply_backfill_chunks(updates)

    async def run_self_backfill_pass(self, *, limit: int = 32) -> int:
        if self.self_store is None:
            return 0
        jobs = self.self_store.list_backfill_facts(limit=limit)
        if not jobs:
            return 0
        # STRICT ZONE ISOLATION: Self texts MUST NEVER populate Zone 2 owner cache.
        blobs = await self.embedder.embed_texts(
            [job["text"] for job in jobs],
            task_type="RETRIEVAL_DOCUMENT",
            use_owner_cache=False,
        )
        updates = [(job["fact_id"], blob) for job, blob in zip(jobs, blobs, strict=True)]
        return self.self_store.apply_backfill_facts(updates)

    async def run_world_backfill_pass(self, *, limit: int = 32) -> int:
        if self.world_store is None:
            return 0
        jobs = self.world_store.list_backfill_public_experiences(limit=limit)
        if not jobs:
            return 0
        # STRICT ZONE ISOLATION: Zone 0 public texts MUST NEVER populate Zone 2 owner cache.
        blobs = await self.embedder.embed_texts(
            [job["text"] for job in jobs],
            task_type="RETRIEVAL_DOCUMENT",
            use_owner_cache=False,
        )
        updates = [(job["experience_id"], blob) for job, blob in zip(jobs, blobs, strict=True)]
        return self.world_store.apply_backfill_public_experiences(updates)

    async def run_session_compress_pass(self, *, max_scopes: int = 4) -> int:
        if self.session_compressor is None:
            return 0
        due_scopes = self.session_compressor.sessions.list_due_pending_scopes(limit=max_scopes)
        processed = 0
        for scope in due_scopes:
            if self._stop.is_set():
                break
            try:
                res = await self.session_compressor.compress_scope(scope, max_batches=1)
                if res.get("status") == "compressed":
                    processed += int(res.get("batches_processed", 1))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug(
                    "event=session_compress_sweep_error scope=%s exc=%s",
                    scope,
                    type(exc).__name__,
                )
        return processed

    async def _session_compress_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_session_compress_pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=session_compress_loop_error exc=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.s.session_compress_poll_seconds
                )
                return
            except TimeoutError:
                pass

    async def _embed_loop(self) -> None:
        while not self._stop.is_set():
            self._embed_wakeup.clear()
            try:
                await self.run_backfill_pass(limit=24)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=embed_loop_error exc=%s", type(exc).__name__)
            try:
                await self.run_session_backfill_pass(limit=16)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=session_embed_loop_error exc=%s", type(exc).__name__)
            try:
                await self.run_workspace_backfill_pass(limit=16)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=workspace_embed_loop_error exc=%s", type(exc).__name__)
            try:
                await self.run_knowledge_backfill_pass(limit=16)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=knowledge_embed_loop_error exc=%s", type(exc).__name__)
            try:
                await self.run_self_backfill_pass(limit=16)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=self_embed_loop_error exc=%s", type(exc).__name__)
            try:
                await self.run_world_backfill_pass(limit=16)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=world_embed_loop_error exc=%s", type(exc).__name__)
            if self.agy is not None:
                try:
                    await self.agy.backfill(self.embedder, limit=12)
                except Exception as exc:
                    log.warning("event=agy_index_error exc=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._embed_wakeup.wait(), timeout=self.s.embed_poll_seconds)
            except TimeoutError:
                pass

    async def _archive_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.archiver.process_once(extractor=self.fact_extractor)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=archive_loop_error exc=%s", type(exc).__name__)
            self._archive_wakeup.clear()
            try:
                await asyncio.wait_for(
                    self._archive_wakeup.wait(), timeout=self.s.archive_poll_seconds
                )
            except TimeoutError:
                pass

    async def _export_backup_loop(self) -> None:
        # Each task owns its schedule, so even a slow Drive export cannot delay a backup.
        if self._stop.is_set():
            return
        await asyncio.gather(
            self._periodic("markdown_export", self._export_if_due),
            self._periodic("encrypted_backup", self._backup_if_due),
        )

    async def _periodic(self, name: str, run: Callable[[], Awaitable[None]]) -> None:
        while True:
            if self.s.gdrive_export_enabled:
                try:
                    await run()
                except Exception as exc:
                    log.warning("event=%s_error exc=%s", name, type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60.0)
                return
            except TimeoutError:
                if self._stop.is_set():
                    return

    async def run_export(self) -> dict[str, Any]:
        try:
            result = await self.exporter.run_markdown_export()
        except Exception as exc:
            self.last_export_error = type(exc).__name__
            raise
        self.last_export_at = time.time()
        self.last_export_error = None
        return result

    async def _export_if_due(self) -> None:
        if (
            self.last_export_at is None
            or time.time() - self.last_export_at >= self.s.gdrive_export_interval_seconds
        ):
            await self.run_export()

    def _record_upload(self, result: dict[str, Any]) -> None:
        self.backup_drive_status = result.get("drive_status")
        self.backup_drive_error = result.get("drive_error")
        if self.backup_drive_status == "uploaded":
            self.last_backup_upload_at = time.time()
        if self.s.background_workers_enabled and self.backup_drive_status in {
            "failed",
            "missing_oauth",
        }:
            self.backup_retry_at = time.time() + 60
        else:
            self._pending_backup = None
            self.backup_retry_at = None

    async def run_backup(self) -> dict[str, Any]:
        async with self._backup_lock:
            try:
                result = await self.exporter.run_encrypted_backup()
                if not result.get("verified"):
                    raise RuntimeError("backup_verification_failed")
            except Exception as exc:
                self.last_backup_error = type(exc).__name__
                raise
            self.last_backup_at = time.time()
            self.last_backup_error = None
            if result.get("drive_status") in {"failed", "missing_oauth"}:
                self._pending_backup = (Path(result["backup_file"]), result["sha256"])
            self._record_upload(result)
            return result

    async def _backup_if_due(self) -> None:
        if (
            self.last_backup_at is None
            or time.time() - self.last_backup_at >= self.s.gdrive_backup_interval_seconds
        ):
            await self.run_backup()
            return
        # Retry only the newest verified file, without creating another local snapshot.
        async with self._backup_lock:
            if (
                self._pending_backup is not None
                and self.backup_retry_at is not None
                and time.time() >= self.backup_retry_at
            ):
                result = await self.exporter.upload_backup(*self._pending_backup)
                self._record_upload(result)

    def status(self, *, iso_dates: bool = False) -> dict[str, Any]:
        def stamp(ts: float | None) -> str | float | None:
            if iso_dates and ts is not None:
                return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")
            return ts

        return {
            "embed_queue_depth": len(self.owner.select_backfill_candidates(limit=100)),
            "workspace_embed_queue_depth": (
                len(self.workspaces.list_backfill_entries(limit=100))
                if self.workspaces is not None
                else 0
            ),
            "knowledge_embed_queue_depth": (
                len(self.knowledge.list_backfill_chunks(limit=100))
                if (self.knowledge is not None and self.s.knowledge_enabled)
                else 0
            ),
            "self_embed_queue_depth": (
                len(self.self_store.list_backfill_facts(limit=100))
                if self.self_store is not None
                else 0
            ),
            "world_embed_queue_depth": (
                len(self.world_store.list_backfill_public_experiences(limit=100))
                if self.world_store is not None
                else 0
            ),
            **(
                {"agy_index": {**self.agy.view.stats(), "failed_attempts": self.agy.failures}}
                if self.agy is not None
                else {}
            ),
            "archive_queue_depth": self.owner.stats()["archive_pending_count"],
            "last_export_at": stamp(self.last_export_at),
            "last_backup_at": stamp(self.last_backup_at),
            "last_export_error": self.last_export_error,
            "last_backup_error": self.last_backup_error,
            "last_backup_upload_at": stamp(self.last_backup_upload_at),
            "backup_drive_status": self.backup_drive_status,
            "backup_drive_error": self.backup_drive_error,
            "backup_retry_at": stamp(self.backup_retry_at),
        }
