"""Background async supervisor for embedding backfill, 40->20 archival, and Drive export/backup."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..config import Settings
from ..exporter import MemoryExporter
from ..storage.owner_store import OwnerStore
from .archiver import EpisodeArchiver
from .embedder import EmbeddingService
from .fact_extractor import FactExtractor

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
    ) -> None:
        self.s = settings
        self.owner = owner_store
        self.embedder = embedder
        self.archiver = archiver
        self.fact_extractor = fact_extractor
        self.exporter = exporter
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()
        self._embed_wakeup = asyncio.Event()
        self._archive_wakeup = asyncio.Event()
        self.last_export_at: float | None = None
        self.last_backup_at: float | None = None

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
        candidates = self.owner.select_backfill_candidates(limit=limit)
        if not candidates:
            return 0
        texts = [c[2] for c in candidates]
        blobs = await self.embedder.embed_texts(texts, task_type="RETRIEVAL_DOCUMENT")
        updated = 0
        for (layer, item_id, _txt), blob in zip(candidates, blobs, strict=False):
            if blob is None:
                continue
            ok = False
            if layer == "facts":
                ok = self.owner.update_fact_vector(item_id, blob)
            elif layer == "episodes":
                ok = self.owner.update_episode_vector(item_id, blob)
            elif layer == "events":
                ok = self.owner.update_event_vector(item_id, blob)
            elif layer == "notebook":
                ok = self.owner.update_notebook_vector(item_id, blob)
            elif layer == "notes":
                ok = self.owner.update_note_vector(item_id, blob)
            if ok:
                updated += 1
        return updated

    async def _embed_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_backfill_pass(limit=24)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("event=embed_loop_error exc=%s", type(exc).__name__)
            self._embed_wakeup.clear()
            try:
                await asyncio.wait_for(self._embed_wakeup.wait(), timeout=self.s.embed_poll_seconds)
            except TimeoutError:
                pass

    async def _archive_loop(self) -> None:
        while not self._stop.is_set():
            try:
                res = await self.archiver.archive_once(force=False)
                if res.get("archived") and res.get("episode"):
                    await self.fact_extractor.extract_from_episode(res["episode"])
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
        while not self._stop.is_set():
            now = time.time()
            try:
                if self.s.gdrive_export_enabled:
                    if (
                        self.last_export_at is None
                        or now - self.last_export_at >= self.s.gdrive_export_interval_seconds
                    ):
                        await self.exporter.run_markdown_export()
                        self.last_export_at = time.time()
                    if (
                        self.last_backup_at is None
                        or now - self.last_backup_at >= self.s.gdrive_backup_interval_seconds
                    ):
                        await self.exporter.run_encrypted_backup()
                        self.last_backup_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event=export_backup_loop_error exc=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60.0)
            except TimeoutError:
                pass

    def status(self) -> dict[str, Any]:
        return {
            "embed_queue_depth": len(self.owner.select_backfill_candidates(limit=100)),
            "archive_queue_depth": self.owner.stats()["archive_pending_count"],
            "last_export_at": self.last_export_at,
            "last_backup_at": self.last_backup_at,
        }
