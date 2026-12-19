"""Idempotent multi-zone migration script for Gemini Embedding 2 (768d, inline prefixes).

Re-embeds all vector-bearing records across:
- Zone 2 (`owner.sqlite3`): `notebook_entries`, `notes_docs`, `episodes`, ALL `semantic_facts`
  (both active and superseded), pending `fact_candidates`, and ALL `events` (updating ONLY
  `vector_blob`/`vector_kind`; Layer 0 immutability triggers remain untouched).
- Zone 1 (`sessions/*.sqlite3`): active `chronicle_events` (`deleted=0`) and proxy-eligible
  tombstones (`deleted=1` with non-empty `topic`/`tags`) with `use_owner_cache=False`,
  updating `vector` only while preserving `updated` and bumping `rolling_state.version` once
  per session DB.
- Zone V2 (`workspaces/*.sqlite3`): all `workspace_entries` with `use_owner_cache=False`,
  updating ONLY `vector_blob` & `vector_kind='semantic'` WITHOUT modifying `updated_at` or
  `workspace_meta.cursor`.
- Zone K (`knowledge.sqlite3`): all `knowledge_chunks` with `use_owner_cache=False`,
  updating ONLY `vector_blob` & `vector_kind='semantic'` WITHOUT modifying `updated_at` on
  `knowledge_docs`, and updating `knowledge_meta.embedding_spec`.
- `AgyIndex` (when `HAKIMI_AGY_INDEX_ENABLED=true`): drains all pending passages and
  follow-up contexts via `embed_strict_batch` (with per-item `embed_strict` fallback).

Emits strictly aggregate JSON statistics to stdout (ZERO private text, scopes, entity names,
or record IDs) and works cleanly inside a read-only container rootfs (`/app/data:rw`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np

from hakimi_memory.auth import scope_hash
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.embedder import (
    EmbeddingService,
    build_titled_doc_text,
)
from hakimi_memory.storage.agy_index import AgyIndex
from hakimi_memory.storage.knowledge_store import KnowledgeStore
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.storage.sqlite_util import open_sqlite
from hakimi_memory.storage.workspace_store import (
    build_workspace_embed_text,
    redact_workspace_text,
)
from hakimi_memory.vault import (
    Vault,
    seal_vector_blob,
    semantic_blob_to_numpy,
    try_open_vector_blob,
)

log = logging.getLogger("hakimi_memory.migrate_v2")

_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}\Z")


def expected_embedding_spec(settings: Settings) -> str:
    return f"{settings.embedding_model}:{settings.embedding_dim}:{settings.embedding_query_task}"


def _is_valid_dim_semantic(blob: bytes | None, expected_dim: int) -> bool:
    arr = semantic_blob_to_numpy(blob)
    return arr is not None and int(arr.size) == int(expected_dim) and bool(np.any(arr))


def _clear_cooldowns(embedder: Any) -> None:
    if hasattr(embedder, "_vertex_cooldown_until"):
        embedder._vertex_cooldown_until = 0.0
    if hasattr(embedder, "_dev_cooldown_until"):
        embedder._dev_cooldown_until = 0.0


async def _embed_batch_with_retry(
    embedder: Any,
    texts: Sequence[str],
    *,
    expected_dim: int,
    use_owner_cache: bool,
    max_retries: int,
    backoff_base: float,
) -> list[bytes | None]:
    items = list(texts)
    if not items:
        return []
    out: list[bytes | None] = [None] * len(items)
    pending_idx = list(range(len(items)))

    for attempt in range(max(1, max_retries)):
        if not pending_idx:
            break
        batch_texts = [items[i] for i in pending_idx]
        try:
            blobs = await embedder.embed_texts(
                batch_texts,
                task_type="RETRIEVAL_DOCUMENT",
                use_owner_cache=use_owner_cache,
            )
        except Exception:
            blobs = [None] * len(batch_texts)

        next_pending: list[int] = []
        for idx, blob in zip(pending_idx, blobs, strict=False):
            if _is_valid_dim_semantic(blob, expected_dim):
                out[idx] = bytes(blob)  # type: ignore[arg-type]
            else:
                next_pending.append(idx)
        if len(blobs) < len(pending_idx):
            next_pending.extend(pending_idx[len(blobs) :])
        pending_idx = next_pending

        if pending_idx and attempt + 1 < max(1, max_retries):
            delay = max(0.0, backoff_base * (2**attempt))
            if delay > 0:
                await asyncio.sleep(delay)
            _clear_cooldowns(embedder)

    # Per-item fallback for any stubborn failures in the batch.
    if pending_idx:
        for idx in list(pending_idx):
            for attempt in range(max(1, min(3, max_retries))):
                _clear_cooldowns(embedder)
                try:
                    blob = await embedder.embed_one(
                        items[idx],
                        task_type="RETRIEVAL_DOCUMENT",
                        use_owner_cache=use_owner_cache,
                    )
                except Exception:
                    blob = None
                if _is_valid_dim_semantic(blob, expected_dim):
                    out[idx] = bytes(blob)  # type: ignore[arg-type]
                    break
                if attempt + 1 < max(1, min(3, max_retries)):
                    delay = max(0.0, backoff_base * (2**attempt))
                    if delay > 0:
                        await asyncio.sleep(delay)
    return out


async def _embed_records_concurrently(
    embedder: Any,
    records: Sequence[tuple[Any, str]],
    *,
    expected_dim: int,
    use_owner_cache: bool,
    concurrency: int,
    batch_size: int,
    max_retries: int,
    backoff_base: float,
) -> list[tuple[Any, bytes | None]]:
    if not records:
        return []
    sem = asyncio.Semaphore(max(1, concurrency))
    step = max(1, batch_size)
    chunks = [records[i : i + step] for i in range(0, len(records), step)]

    async def _run_chunk(
        chunk: Sequence[tuple[Any, str]],
    ) -> list[tuple[Any, bytes | None]]:
        async with sem:
            blobs = await _embed_batch_with_retry(
                embedder,
                [txt for _, txt in chunk],
                expected_dim=expected_dim,
                use_owner_cache=use_owner_cache,
                max_retries=max_retries,
                backoff_base=backoff_base,
            )
            return [(meta, blob) for (meta, _), blob in zip(chunk, blobs, strict=True)]

    chunk_results = await asyncio.gather(*(_run_chunk(c) for c in chunks))
    merged: list[tuple[Any, bytes | None]] = []
    for part in chunk_results:
        merged.extend(part)
    return merged


async def _migrate_owner(
    owner: OwnerStore,
    embedder: Any,
    settings: Settings,
    *,
    concurrency: int,
    batch_size: int,
    max_retries: int,
    backoff_base: float,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "present": owner.db_path.exists(),
        "notebook": {"total": 0, "updated": 0, "skipped_empty": 0, "failed": 0},
        "notes": {"total": 0, "updated": 0, "skipped_empty": 0, "failed": 0},
        "episodes": {"total": 0, "updated": 0, "skipped_empty": 0, "failed": 0},
        "facts": {
            "total": 0,
            "active_total": 0,
            "superseded_total": 0,
            "updated": 0,
            "active_updated": 0,
            "superseded_updated": 0,
            "skipped_empty": 0,
            "failed": 0,
        },
        "events": {"total": 0, "updated": 0, "skipped_empty": 0, "failed": 0},
        "fact_candidates": {"pending_total": 0, "reembedded": 0, "cleared": 0, "failed": 0},
    }
    if not owner.db_path.exists():
        return stats

    dim = int(settings.embedding_dim)
    layer_jobs: dict[str, list[tuple[Any, str]]] = {
        "notebook": [],
        "notes": [],
        "episodes": [],
        "facts": [],
        "events": [],
    }
    pending_cands_reembed: list[tuple[str, str]] = []
    pending_cands_clear: list[str] = []

    with closing(owner._connect(readonly=True)) as conn:
        for r in conn.execute(
            "SELECT id, payload_blob FROM notebook_entries "
            "ORDER BY pinned DESC, sort_order ASC, updated_at DESC"
        ).fetchall():
            stats["notebook"]["total"] += 1
            rid = str(r["id"])
            data = owner.vault.open(f"owner:notebook:{rid}", r["payload_blob"])
            txt = owner.format_notebook_embed_text(data)
            if txt:
                layer_jobs["notebook"].append((rid, txt))
            else:
                stats["notebook"]["skipped_empty"] += 1

        for r in conn.execute(
            "SELECT id, slug, category, payload_blob FROM notes_docs ORDER BY updated_at DESC"
        ).fetchall():
            stats["notes"]["total"] += 1
            rid = str(r["id"])
            data = owner.vault.open(f"owner:note:{rid}", r["payload_blob"])
            txt = owner.format_note_embed_text(str(r["slug"] or ""), str(r["category"] or ""), data)
            if txt:
                layer_jobs["notes"].append((rid, txt))
            else:
                stats["notes"]["skipped_empty"] += 1

        for r in conn.execute(
            "SELECT id, period, payload_blob FROM episodes ORDER BY end_ts DESC"
        ).fetchall():
            stats["episodes"]["total"] += 1
            rid = str(r["id"])
            data = owner.vault.open(f"owner:episode:{rid}", r["payload_blob"])
            txt = owner.format_episode_embed_text(str(r["period"] or ""), data)
            if txt:
                layer_jobs["episodes"].append((rid, txt))
            else:
                stats["episodes"]["skipped_empty"] += 1

        for r in conn.execute(
            "SELECT id, payload_blob, superseded_by FROM semantic_facts ORDER BY updated_at DESC"
        ).fetchall():
            stats["facts"]["total"] += 1
            is_superseded = r["superseded_by"] is not None
            if is_superseded:
                stats["facts"]["superseded_total"] += 1
            else:
                stats["facts"]["active_total"] += 1
            rid = str(r["id"])
            data = owner.vault.open(f"owner-memory:e:{rid}", r["payload_blob"])
            txt = owner.format_fact_embed_text(data)
            if txt:
                layer_jobs["facts"].append(((rid, is_superseded), txt))
            else:
                stats["facts"]["skipped_empty"] += 1

        for r in conn.execute("SELECT id, payload_blob FROM events ORDER BY seq DESC").fetchall():
            stats["events"]["total"] += 1
            rid = str(r["id"])
            data = owner.vault.open(f"owner:event:{rid}", r["payload_blob"])
            txt = owner.format_event_embed_text(data)
            if txt:
                layer_jobs["events"].append((rid, txt))
            else:
                stats["events"]["skipped_empty"] += 1

        has_fc = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_candidates'"
            ).fetchone()
            is not None
        )
        if has_fc:
            for r in conn.execute(
                "SELECT id, payload_blob, vector_kind FROM fact_candidates WHERE status='pending'"
            ).fetchall():
                stats["fact_candidates"]["pending_total"] += 1
                cid = str(r["id"])
                vkind = str(r["vector_kind"] or "none")
                if vkind == "semantic":
                    payload = owner.vault.open(f"owner:fact_cand:{cid}", r["payload_blob"])
                    txt = (
                        owner.format_fact_embed_text(dict(payload))
                        if isinstance(payload, dict)
                        else ""
                    )
                    if txt:
                        pending_cands_reembed.append((cid, txt))
                    else:
                        pending_cands_clear.append(cid)
                elif vkind != "none":
                    pending_cands_clear.append(cid)

    for layer in ("notebook", "notes", "episodes", "facts", "events"):
        records = layer_jobs[layer]
        if not records:
            continue
        embedded = await _embed_records_concurrently(
            embedder,
            records,
            expected_dim=dim,
            use_owner_cache=True,
            concurrency=concurrency,
            batch_size=batch_size,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        updates: list[tuple[str, str, bytes, bytes | None]] = []
        superseded_flags: dict[str, bool] = {}
        for meta, blob in embedded:
            if layer == "facts":
                rid, is_sup = meta
                superseded_flags[rid] = is_sup
            else:
                rid = meta
            if blob is not None and _is_valid_dim_semantic(blob, dim):
                # expected=None updates both active AND superseded facts and events' vectors only.
                updates.append((layer, rid, blob, None))
            else:
                stats[layer]["failed"] += 1

        if updates:
            written = owner._write_vectors(updates)
            stats[layer]["updated"] += written
            if layer == "facts":
                for _, rid, _, _ in updates:
                    if superseded_flags.get(rid):
                        stats["facts"]["superseded_updated"] += 1
                    else:
                        stats["facts"]["active_updated"] += 1

    # Pending fact_candidates: re-embed those with semantic vectors; clear stale non-semantic ones.
    cand_updates: list[tuple[str, bytes]] = []
    if pending_cands_reembed:
        embedded_cands = await _embed_records_concurrently(
            embedder,
            pending_cands_reembed,
            expected_dim=dim,
            use_owner_cache=True,
            concurrency=concurrency,
            batch_size=batch_size,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        for cid, blob in embedded_cands:
            if blob is not None and _is_valid_dim_semantic(blob, dim):
                cand_updates.append((cid, blob))
            else:
                stats["fact_candidates"]["failed"] += 1

    if cand_updates or pending_cands_clear:
        with owner._lock:
            conn = owner._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for cid, blob in cand_updates:
                    sealed = seal_vector_blob(owner.vault, f"owner:fact_cand_vec:{cid}", blob)
                    cur = conn.execute(
                        "UPDATE fact_candidates SET vector_blob=?, vector_kind='semantic' "
                        "WHERE id=? AND status='pending'",
                        (sealed, cid),
                    )
                    stats["fact_candidates"]["reembedded"] += max(0, int(cur.rowcount or 0))
                for cid in pending_cands_clear:
                    cur = conn.execute(
                        "UPDATE fact_candidates SET vector_blob=NULL, vector_kind='none' "
                        "WHERE id=? AND status='pending'",
                        (cid,),
                    )
                    stats["fact_candidates"]["cleared"] += max(0, int(cur.rowcount or 0))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    return stats


async def _migrate_sessions(
    vault: Vault,
    embedder: Any,
    settings: Settings,
    *,
    concurrency: int,
    batch_size: int,
    max_retries: int,
    backoff_base: float,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "dbs_total": 0,
        "dbs_updated": 0,
        "active_total": 0,
        "active_updated": 0,
        "tombstones_total": 0,
        "tombstones_reembedded": 0,
        "skipped_empty": 0,
        "failed": 0,
    }
    sessions_dir = settings.sessions_dir
    if not sessions_dir.exists() or sessions_dir.is_symlink():
        return stats

    dim = int(settings.embedding_dim)
    for path in sorted(sessions_dir.glob("*.sqlite3")):
        if path.is_symlink():
            continue
        shash = path.stem
        if not _SHA256_HEX_RE.fullmatch(shash):
            continue
        stats["dbs_total"] += 1
        records: list[tuple[tuple[str, bool], str]] = []
        with closing(
            open_sqlite(
                path, readonly=True, durable=settings.sqlite_durable, root=settings.memory_data_dir
            )
        ) as conn:
            meta = conn.execute("SELECT identity FROM session_meta WHERE singleton=1").fetchone()
            if meta is None:
                continue
            # Validate session identity AAD before touching any rows.
            _ = str(vault.open(f"session:{shash}", meta["identity"]))
            rows = conn.execute(
                "SELECT id, payload, deleted, locked FROM chronicle_events ORDER BY updated DESC"
            ).fetchall()
            for r in rows:
                cid = str(r["id"])
                is_deleted = bool(r["deleted"])
                data = vault.open(f"session:{shash}:e:{cid}", r["payload"])
                topic = str(data.get("topic") or "").strip()
                tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]
                if is_deleted:
                    stats["tombstones_total"] += 1
                    if topic or tags:
                        doc_text = build_titled_doc_text(
                            settings.embedding_model, topic, " ".join(tags), max_chars=12000
                        )
                        if doc_text:
                            records.append(((cid, True), doc_text))
                else:
                    stats["active_total"] += 1
                    text = str(data.get("text") or "").strip()
                    body_text = f"{text} {' '.join(tags)}".strip()
                    if not body_text:
                        stats["skipped_empty"] += 1
                        continue
                    doc_text = build_titled_doc_text(
                        settings.embedding_model, topic, body_text, max_chars=12000
                    )
                    if doc_text:
                        records.append(((cid, False), doc_text))
                    else:
                        stats["skipped_empty"] += 1

        if not records:
            continue

        # STRICT ZONE ISOLATION: Zone 1 texts NEVER touch Zone 2 owner embedding_cache.
        embedded = await _embed_records_concurrently(
            embedder,
            records,
            expected_dim=dim,
            use_owner_cache=False,
            concurrency=concurrency,
            batch_size=batch_size,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        valid_updates: list[tuple[str, bool, bytes]] = []
        for (cid, is_del), blob in embedded:
            if blob is not None and _is_valid_dim_semantic(blob, dim):
                valid_updates.append((cid, is_del, blob))
            else:
                stats["failed"] += 1

        if not valid_updates:
            continue

        conn = open_sqlite(
            path, readonly=False, durable=settings.sqlite_durable, root=settings.memory_data_dir
        )
        try:
            conn.execute("BEGIN IMMEDIATE")
            changed = 0
            for cid, is_del, blob in valid_updates:
                sealed = seal_vector_blob(vault, f"session:{shash}:v:{cid}", blob)
                # Update ONLY vector; preserve updated timestamp, heat, locked, deleted, payload.
                cur = conn.execute(
                    "UPDATE chronicle_events SET vector=? WHERE id=?",
                    (sealed, cid),
                )
                rc = max(0, int(cur.rowcount or 0))
                changed += rc
                if rc > 0:
                    if is_del:
                        stats["tombstones_reembedded"] += rc
                    else:
                        stats["active_updated"] += rc
            if changed > 0:
                conn.execute("UPDATE rolling_state SET version=version+1 WHERE singleton=1")
                stats["dbs_updated"] += 1
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return stats


async def _migrate_workspaces(
    vault: Vault,
    embedder: Any,
    settings: Settings,
    *,
    concurrency: int,
    batch_size: int,
    max_retries: int,
    backoff_base: float,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "dbs_total": 0,
        "dbs_updated": 0,
        "entries_total": 0,
        "entries_updated": 0,
        "skipped_empty": 0,
        "failed": 0,
    }
    ws_dir = settings.workspaces_dir
    if not ws_dir.exists() or ws_dir.is_symlink():
        return stats

    dim = int(settings.embedding_dim)
    secrets = settings.configured_secrets()
    for path in sorted(ws_dir.glob("*.sqlite3")):
        if path.is_symlink():
            continue
        whash = path.stem
        if not _SHA256_HEX_RE.fullmatch(whash):
            continue
        stats["dbs_total"] += 1
        records: list[tuple[str, str]] = []
        with closing(
            open_sqlite(
                path, readonly=True, durable=settings.sqlite_durable, root=settings.memory_data_dir
            )
        ) as conn:
            meta = conn.execute(
                "SELECT workspace_id_blob FROM workspace_meta WHERE singleton = 1"
            ).fetchone()
            if meta is None:
                continue
            ws_id = str(vault.open(f"workspace:{whash}:workspace_meta:singleton", meta[0]))
            if scope_hash(ws_id) != whash:
                continue
            rows = conn.execute(
                "SELECT id, kind, harness, payload_blob FROM workspace_entries ORDER BY seq DESC"
            ).fetchall()
            for r in rows:
                stats["entries_total"] += 1
                eid = str(r["id"])
                payload = vault.open(
                    f"workspace:{whash}:workspace_entries:payload:{eid}", r["payload_blob"]
                )
                if not isinstance(payload, dict):
                    stats["skipped_empty"] += 1
                    continue
                redacted_summary = redact_workspace_text(payload.get("summary") or "", secrets)
                if not redacted_summary:
                    stats["skipped_empty"] += 1
                    continue
                redacted_body = redact_workspace_text(payload.get("body") or "", secrets)
                raw_files = list(payload.get("files") or [])[:32]
                raw_tags = list(payload.get("tags") or [])[:32]
                redacted_files = " ".join(
                    fc for f in raw_files if (fc := redact_workspace_text(f, secrets))
                )
                redacted_tags = " ".join(
                    tc for t in raw_tags if (tc := redact_workspace_text(t, secrets))
                )
                doc_text = build_workspace_embed_text(
                    settings.embedding_model,
                    summary=redacted_summary,
                    body=redacted_body,
                    files=redacted_files,
                    tags=redacted_tags,
                    kind=str(r["kind"] or ""),
                    harness=str(r["harness"] or ""),
                    max_chars=12000,
                )
                if doc_text:
                    records.append((eid, doc_text))
                else:
                    stats["skipped_empty"] += 1

        if not records:
            continue

        # STRICT ZONE ISOLATION: Zone V2 workspace texts NEVER touch Zone 2 owner cache.
        embedded = await _embed_records_concurrently(
            embedder,
            records,
            expected_dim=dim,
            use_owner_cache=False,
            concurrency=concurrency,
            batch_size=batch_size,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        valid_updates: list[tuple[str, bytes]] = []
        for eid, blob in embedded:
            if blob is not None and _is_valid_dim_semantic(blob, dim):
                valid_updates.append((eid, blob))
            else:
                stats["failed"] += 1

        if not valid_updates:
            continue

        conn = open_sqlite(
            path, readonly=False, durable=settings.sqlite_durable, root=settings.memory_data_dir
        )
        try:
            conn.execute("BEGIN IMMEDIATE")
            changed = 0
            for eid, blob in valid_updates:
                sealed = seal_vector_blob(
                    vault, f"workspace:{whash}:workspace_entries:vector:{eid}", blob
                )
                # Update ONLY vector_blob & vector_kind; DO NOT touch updated_at or cursor!
                cur = conn.execute(
                    "UPDATE workspace_entries "
                    "SET vector_blob = ?, vector_kind = 'semantic' WHERE id = ?",
                    (sealed, eid),
                )
                changed += max(0, int(cur.rowcount or 0))
            if changed > 0:
                stats["entries_updated"] += changed
                stats["dbs_updated"] += 1
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return stats


async def _migrate_knowledge(
    settings: Settings,
    vault: Vault,
    embedder: Any,
    *,
    concurrency: int = 3,
    batch_size: int = 32,
    max_retries: int = 5,
    backoff_base: float = 1.0,
) -> dict[str, Any]:
    kdb_path = settings.knowledge_db_path
    stats: dict[str, Any] = {
        "present": kdb_path.exists(),
        "docs_total": 0,
        "chunks_total": 0,
        "chunks_updated": 0,
        "skipped_empty": 0,
        "failed": 0,
        "embedding_spec_written": False,
    }
    if not kdb_path.exists() or kdb_path.is_symlink():
        return stats

    dim = int(settings.embedding_dim)
    kstore = KnowledgeStore(settings, vault)
    kstore.initialize()

    records: list[tuple[str, str]] = []
    with closing(kstore._connect(readonly=True)) as conn:
        docs_by_id: dict[str, tuple[str, list[str]]] = {}
        for dr in conn.execute("SELECT id, payload_blob FROM knowledge_docs").fetchall():
            did = str(dr["id"])
            stats["docs_total"] += 1
            opened_doc = kstore.vault.open(f"knowledge:doc:{did}", dr["payload_blob"])
            if isinstance(opened_doc, dict):
                doc_title = str(opened_doc.get("title") or did)
                doc_tags = [
                    str(t).strip() for t in (opened_doc.get("tags") or []) if str(t).strip()
                ]
            else:
                doc_title = did
                doc_tags = []
            docs_by_id[did] = (doc_title, doc_tags)

        for cr in conn.execute(
            "SELECT id, doc_id, section_heading, payload_blob "
            "FROM knowledge_chunks ORDER BY doc_id ASC, chunk_index ASC"
        ).fetchall():
            stats["chunks_total"] += 1
            cid = str(cr["id"])
            did = str(cr["doc_id"])
            doc_title, doc_tags = docs_by_id.get(did, (did, []))
            ch_open = kstore.vault.open(f"knowledge:chunk:{cid}", cr["payload_blob"])
            if not isinstance(ch_open, dict):
                ch_open = {}
            heading = str(cr["section_heading"] or "").strip()
            full_title = f"{doc_title} — {heading}" if heading else doc_title
            body = " ".join(
                p
                for p in (
                    str(ch_open.get("text") or "").strip(),
                    str(ch_open.get("caption") or "").strip(),
                    str(ch_open.get("formula_latex") or "").strip(),
                    " ".join(doc_tags),
                )
                if p
            ).strip()
            embed_text = build_titled_doc_text(
                settings.embedding_model,
                full_title,
                body or full_title,
                max_chars=12000,
            )
            if embed_text:
                records.append((cid, embed_text))
            else:
                stats["skipped_empty"] += 1

    valid_updates: list[tuple[str, bytes]] = []
    if records:
        # STRICT ZONE ISOLATION: Zone K texts NEVER touch Zone 2 owner embedding_cache.
        embedded = await _embed_records_concurrently(
            embedder,
            records,
            expected_dim=dim,
            use_owner_cache=False,
            concurrency=concurrency,
            batch_size=batch_size,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        for cid, blob in embedded:
            if blob is not None and _is_valid_dim_semantic(blob, dim):
                valid_updates.append((cid, blob))
            else:
                stats["failed"] += 1

    if valid_updates or stats["failed"] == 0:
        with kstore._lock:
            conn = kstore._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                changed = 0
                for cid, blob in valid_updates:
                    sealed = seal_vector_blob(vault, f"knowledge:vec:{cid}", blob)
                    # Update ONLY vector_blob & vector_kind; NEVER change knowledge_docs.updated_at.
                    cur = conn.execute(
                        "UPDATE knowledge_chunks "
                        "SET vector_blob = ?, vector_kind = 'semantic' WHERE id = ?",
                        (sealed, cid),
                    )
                    changed += max(0, int(cur.rowcount or 0))
                stats["chunks_updated"] += changed
                if stats["failed"] == 0:
                    spec_str = kstore._embedding_spec()
                    conn.execute(
                        "INSERT INTO knowledge_meta("
                        "singleton, cursor, embedding_spec, updated_at"
                        ") VALUES(1, 1, ?, ?) "
                        "ON CONFLICT(singleton) DO UPDATE SET "
                        "cursor = cursor + ?, "
                        "embedding_spec = excluded.embedding_spec, "
                        "updated_at = excluded.updated_at",
                        (spec_str, time.time(), 1 if changed > 0 else 0),
                    )
                    stats["embedding_spec_written"] = True
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if changed > 0:
            kstore.invalidate_index()

    return stats


async def _migrate_agy_index(
    owner: OwnerStore,
    embedder: Any,
    settings: Settings,
    *,
    concurrency: int,
    batch_size: int,
    max_retries: int,
    backoff_base: float,
) -> dict[str, Any]:
    if not settings.agy_index_enabled or not owner.db_path.exists():
        return {
            "enabled": bool(settings.agy_index_enabled),
            "drained": 0,
            "failed": 0,
            "pending": 0,
        }

    dim = int(settings.embedding_dim)
    agy = AgyIndex(owner)
    view = agy.refresh(reload=True)
    initial_pending = view.stats()["pending"]
    if initial_pending == 0:
        return {"enabled": True, "drained": 0, "failed": 0, "pending": 0, **view.stats()}

    sem = asyncio.Semaphore(max(1, concurrency))
    step = max(1, batch_size)
    drained = 0
    failed = 0
    pending_items = list(agy._pending.items())
    chunks = [pending_items[i : i + step] for i in range(0, len(pending_items), step)]

    async def _run_strict_chunk(
        chunk: Sequence[tuple[str, str]],
    ) -> list[tuple[str, bytes | None]]:
        async with sem:
            batch_fn = getattr(embedder, "embed_strict_batch", None)
            if callable(batch_fn) and len(chunk) > 1:
                for attempt in range(max(1, max_retries)):
                    try:
                        vecs = await batch_fn([t for _, t in chunk])
                        if len(vecs) == len(chunk) and all(
                            _is_valid_dim_semantic(v, dim) for v in vecs
                        ):
                            return [(k, bytes(v)) for (k, _), v in zip(chunk, vecs, strict=True)]
                    except Exception:
                        pass
                    if attempt + 1 < max(1, max_retries):
                        delay = max(0.0, backoff_base * (2**attempt))
                        if delay > 0:
                            await asyncio.sleep(delay)

            # Fallback per-item via embed_strict.
            results: list[tuple[str, bytes | None]] = []
            for key, text in chunk:
                vec: bytes | None = None
                for attempt in range(max(1, min(3, max_retries))):
                    try:
                        candidate = await embedder.embed_strict(text)
                        if _is_valid_dim_semantic(candidate, dim):
                            vec = bytes(candidate)
                            break
                    except Exception:
                        vec = None
                    if attempt + 1 < max(1, min(3, max_retries)):
                        delay = max(0.0, backoff_base * (2**attempt))
                        if delay > 0:
                            await asyncio.sleep(delay)
                results.append((key, vec))
            return results

    chunk_results = await asyncio.gather(*(_run_strict_chunk(c) for c in chunks))
    all_results: list[tuple[str, bytes | None]] = []
    for part in chunk_results:
        all_results.extend(part)
    failed = sum(1 for _, vec in all_results if vec is None)
    drained = agy._commit(all_results)
    final_stats = agy.refresh(reload=True).stats()
    return {
        "enabled": True,
        "initial_pending": initial_pending,
        "drained": drained,
        "failed": failed,
        **final_stats,
    }


def _prune_old_embedding_cache(owner: OwnerStore, settings: Settings) -> int:
    if not owner.db_path.exists():
        return 0
    with owner._lock:
        conn = owner._connect(readonly=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM embedding_cache WHERE model != ? OR dim != ?",
                (settings.embedding_model, int(settings.embedding_dim)),
            )
            deleted = max(0, int(cur.rowcount or 0))
            conn.execute("COMMIT")
            return deleted
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def verify_all_zones(settings: Settings, vault: Vault) -> dict[str, Any]:
    """Read-only verification of 100% E1 semantic vector coverage across all zones."""
    dim = int(settings.embedding_dim)
    exp_spec = expected_embedding_spec(settings)
    issues: list[str] = []

    owner_report: dict[str, Any] = {"present": settings.owner_db_path.exists()}
    if settings.owner_db_path.exists():
        with closing(
            open_sqlite(
                settings.owner_db_path,
                readonly=True,
                durable=settings.sqlite_durable,
                root=settings.memory_data_dir,
            )
        ) as conn:
            spec_row = conn.execute(
                "SELECT value FROM meta_state WHERE key='embedding_spec'"
            ).fetchone()
            actual_spec = str(spec_row["value"]) if spec_row is not None else None
            owner_report["embedding_spec"] = actual_spec
            owner_report["embedding_spec_matches"] = actual_spec == exp_spec
            if actual_spec != exp_spec:
                issues.append("owner_embedding_spec_mismatch")

            layer_specs = (
                ("notebook", "notebook_entries", "owner:notebook_vec"),
                ("notes", "notes_docs", "owner:note_vec"),
                ("episodes", "episodes", "owner:episode_vec"),
                ("facts", "semantic_facts", "owner-memory:v"),
                ("events", "events", "owner:event_vec"),
            )
            layers_out: dict[str, dict[str, Any]] = {}
            for name, table, prefix in layer_specs:
                total = 0
                valid = 0
                active_total = 0
                active_valid = 0
                superseded_total = 0
                superseded_valid = 0
                sql = (
                    f"SELECT id, vector_blob, vector_kind, superseded_by FROM {table}"
                    if name == "facts"
                    else f"SELECT id, vector_blob, vector_kind FROM {table}"
                )
                for r in conn.execute(sql).fetchall():
                    total += 1
                    rid = str(r["id"])
                    vkind = str(r["vector_kind"] or "none")
                    vec = try_open_vector_blob(vault, f"{prefix}:{rid}", r["vector_blob"])
                    ok = vkind == "semantic" and _is_valid_dim_semantic(vec, dim)
                    if ok:
                        valid += 1
                    if name == "facts":
                        if r["superseded_by"] is not None:
                            superseded_total += 1
                            if ok:
                                superseded_valid += 1
                        else:
                            active_total += 1
                            if ok:
                                active_valid += 1
                cov = round(valid / total, 4) if total else 1.0
                entry: dict[str, Any] = {"total": total, "semantic_valid": valid, "coverage": cov}
                if name == "facts":
                    entry.update(
                        {
                            "active_total": active_total,
                            "active_valid": active_valid,
                            "superseded_total": superseded_total,
                            "superseded_valid": superseded_valid,
                        }
                    )
                layers_out[name] = entry
                if valid < total:
                    issues.append(f"owner_{name}_incomplete:{valid}/{total}")
            owner_report["layers"] = layers_out

            cache_rows = conn.execute(
                "SELECT model, dim, COUNT(*) AS cnt FROM embedding_cache GROUP BY model, dim"
            ).fetchall()
            owner_report["embedding_cache_groups"] = [
                {"model": str(r["model"]), "dim": int(r["dim"]), "count": int(r["cnt"])}
                for r in cache_rows
            ]

            has_fc = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_candidates'"
                ).fetchone()
                is not None
            )
            if has_fc:
                fc_rows = conn.execute(
                    "SELECT id, vector_blob, vector_kind FROM fact_candidates "
                    "WHERE status='pending'"
                ).fetchall()
                fc_total = len(fc_rows)
                fc_sem_valid = 0
                fc_none = 0
                fc_invalid = 0
                for r in fc_rows:
                    vkind = str(r["vector_kind"] or "none")
                    if vkind == "none" and r["vector_blob"] is None:
                        fc_none += 1
                    elif vkind == "semantic":
                        vec = try_open_vector_blob(
                            vault, f"owner:fact_cand_vec:{r['id']}", r["vector_blob"]
                        )
                        if _is_valid_dim_semantic(vec, dim):
                            fc_sem_valid += 1
                        else:
                            fc_invalid += 1
                    else:
                        fc_invalid += 1
                owner_report["pending_fact_candidates"] = {
                    "total": fc_total,
                    "semantic_valid": fc_sem_valid,
                    "cleared_none": fc_none,
                    "invalid": fc_invalid,
                }
                if fc_invalid > 0:
                    issues.append(f"owner_fact_candidates_invalid:{fc_invalid}")

    sessions_report: dict[str, Any] = {
        "dbs_total": 0,
        "active_total": 0,
        "active_valid": 0,
        "active_coverage": 1.0,
        "tombstones_total": 0,
        "tombstones_semantic_valid": 0,
    }
    if settings.sessions_dir.exists() and not settings.sessions_dir.is_symlink():
        for path in sorted(settings.sessions_dir.glob("*.sqlite3")):
            if path.is_symlink() or not _SHA256_HEX_RE.fullmatch(path.stem):
                continue
            shash = path.stem
            sessions_report["dbs_total"] += 1
            with closing(
                open_sqlite(
                    path,
                    readonly=True,
                    durable=settings.sqlite_durable,
                    root=settings.memory_data_dir,
                )
            ) as conn:
                for r in conn.execute(
                    "SELECT id, vector, deleted FROM chronicle_events"
                ).fetchall():
                    vec = try_open_vector_blob(vault, f"session:{shash}:v:{r['id']}", r["vector"])
                    ok = _is_valid_dim_semantic(vec, dim)
                    if r["deleted"]:
                        sessions_report["tombstones_total"] += 1
                        if ok:
                            sessions_report["tombstones_semantic_valid"] += 1
                    else:
                        sessions_report["active_total"] += 1
                        if ok:
                            sessions_report["active_valid"] += 1
    if sessions_report["active_total"]:
        sessions_report["active_coverage"] = round(
            sessions_report["active_valid"] / sessions_report["active_total"], 4
        )
    if sessions_report["active_valid"] < sessions_report["active_total"]:
        issues.append(
            f"sessions_active_incomplete:{sessions_report['active_valid']}/{sessions_report['active_total']}"
        )

    workspaces_report: dict[str, Any] = {
        "dbs_total": 0,
        "entries_total": 0,
        "entries_valid": 0,
        "coverage": 1.0,
    }
    if settings.workspaces_dir.exists() and not settings.workspaces_dir.is_symlink():
        for path in sorted(settings.workspaces_dir.glob("*.sqlite3")):
            if path.is_symlink() or not _SHA256_HEX_RE.fullmatch(path.stem):
                continue
            whash = path.stem
            workspaces_report["dbs_total"] += 1
            with closing(
                open_sqlite(
                    path,
                    readonly=True,
                    durable=settings.sqlite_durable,
                    root=settings.memory_data_dir,
                )
            ) as conn:
                for r in conn.execute(
                    "SELECT id, vector_blob, vector_kind FROM workspace_entries"
                ).fetchall():
                    workspaces_report["entries_total"] += 1
                    vec = try_open_vector_blob(
                        vault,
                        f"workspace:{whash}:workspace_entries:vector:{r['id']}",
                        r["vector_blob"],
                    )
                    if str(r["vector_kind"] or "") == "semantic" and _is_valid_dim_semantic(
                        vec, dim
                    ):
                        workspaces_report["entries_valid"] += 1
    if workspaces_report["entries_total"]:
        workspaces_report["coverage"] = round(
            workspaces_report["entries_valid"] / workspaces_report["entries_total"], 4
        )
    if workspaces_report["entries_valid"] < workspaces_report["entries_total"]:
        issues.append(
            f"workspaces_incomplete:{workspaces_report['entries_valid']}/{workspaces_report['entries_total']}"
        )

    knowledge_report: dict[str, Any] = {
        "present": settings.knowledge_db_path.exists(),
        "docs_total": 0,
        "chunks_total": 0,
        "chunks_valid": 0,
        "coverage": 1.0,
    }
    if settings.knowledge_db_path.exists() and not settings.knowledge_db_path.is_symlink():
        exp_k_spec = f"{settings.embedding_model}:{int(settings.embedding_dim)}"
        with closing(
            open_sqlite(
                settings.knowledge_db_path,
                readonly=True,
                durable=settings.sqlite_durable,
                root=settings.memory_data_dir,
            )
        ) as conn:
            km_row = conn.execute(
                "SELECT embedding_spec FROM knowledge_meta WHERE singleton=1"
            ).fetchone()
            actual_k_spec = str(km_row["embedding_spec"]) if km_row is not None else None
            knowledge_report["embedding_spec"] = actual_k_spec
            knowledge_report["embedding_spec_matches"] = actual_k_spec == exp_k_spec
            if actual_k_spec != exp_k_spec:
                issues.append("knowledge_embedding_spec_mismatch")
            doc_cnt_row = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()
            knowledge_report["docs_total"] = int(doc_cnt_row[0]) if doc_cnt_row else 0
            for r in conn.execute(
                "SELECT id, vector_blob, vector_kind FROM knowledge_chunks"
            ).fetchall():
                knowledge_report["chunks_total"] += 1
                vec = try_open_vector_blob(vault, f"knowledge:vec:{r['id']}", r["vector_blob"])
                if str(r["vector_kind"] or "") == "semantic" and _is_valid_dim_semantic(vec, dim):
                    knowledge_report["chunks_valid"] += 1
        if knowledge_report["chunks_total"]:
            knowledge_report["coverage"] = round(
                knowledge_report["chunks_valid"] / knowledge_report["chunks_total"], 4
            )
        if knowledge_report["chunks_valid"] < knowledge_report["chunks_total"]:
            issues.append(
                f"knowledge_incomplete:"
                f"{knowledge_report['chunks_valid']}/{knowledge_report['chunks_total']}"
            )

    agy_report: dict[str, Any] = {"enabled": bool(settings.agy_index_enabled)}
    if settings.agy_index_enabled and settings.owner_db_path.exists():
        owner_ro = OwnerStore(settings, vault)
        agy_stats = AgyIndex(owner_ro).refresh(reload=True).stats()
        agy_report.update(agy_stats)
        if agy_stats.get("pending", 0) > 0:
            issues.append(f"agy_pending:{agy_stats['pending']}")

    return {
        "verified": len(issues) == 0,
        "issues": issues,
        "owner": owner_report,
        "sessions": sessions_report,
        "workspaces": workspaces_report,
        "knowledge": knowledge_report,
        "agy_index": agy_report,
    }


async def run_migration(
    settings: Settings,
    *,
    concurrency: int = 3,
    batch_size: int = 32,
    verify_only: bool = False,
    prune_old_cache: bool = False,
    embedder: EmbeddingService | None = None,
    max_retries: int = 5,
    backoff_base: float = 1.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    key = settings.effective_encryption_key
    if not key:
        raise RuntimeError("Missing HAKIMI_MEMORY_ENCRYPTION_KEY / HAKIMI_ENCRYPTION_KEY.")
    vault = Vault(key)
    eff_conc = max(1, int(concurrency))
    eff_batch = max(1, int(batch_size))
    exp_spec = expected_embedding_spec(settings)

    migration_stats: dict[str, Any] = {"skipped": bool(verify_only)}
    pruned_cache_rows = 0

    if not verify_only:
        owner = OwnerStore(settings, vault)
        owns_embedder = embedder is None
        emb = (
            embedder
            if embedder is not None
            else EmbeddingService(settings, owner if owner.db_path.exists() else None, timeout=45.0)
        )
        if owns_embedder and hasattr(emb, "_sem"):
            emb._sem = asyncio.Semaphore(max(4, eff_conc))

        try:
            owner_mig = await _migrate_owner(
                owner,
                emb,
                settings,
                concurrency=eff_conc,
                batch_size=eff_batch,
                max_retries=max_retries,
                backoff_base=backoff_base,
            )
            sessions_mig = await _migrate_sessions(
                vault,
                emb,
                settings,
                concurrency=eff_conc,
                batch_size=eff_batch,
                max_retries=max_retries,
                backoff_base=backoff_base,
            )
            workspaces_mig = await _migrate_workspaces(
                vault,
                emb,
                settings,
                concurrency=eff_conc,
                batch_size=eff_batch,
                max_retries=max_retries,
                backoff_base=backoff_base,
            )
            knowledge_mig = await _migrate_knowledge(
                settings,
                vault,
                emb,
                concurrency=eff_conc,
                batch_size=eff_batch,
                max_retries=max_retries,
                backoff_base=backoff_base,
            )
            agy_mig = await _migrate_agy_index(
                owner,
                emb,
                settings,
                concurrency=eff_conc,
                batch_size=eff_batch,
                max_retries=max_retries,
                backoff_base=backoff_base,
            )

            total_failed = (
                sum(
                    int(owner_mig[k]["failed"])
                    for k in ("notebook", "notes", "episodes", "facts", "events", "fact_candidates")
                )
                + int(sessions_mig["failed"])
                + int(workspaces_mig["failed"])
                + int(knowledge_mig["failed"])
                + int(agy_mig.get("failed", 0))
            )

            if prune_old_cache and owner.db_path.exists():
                pruned_cache_rows = _prune_old_embedding_cache(owner, settings)

            spec_written = False
            if total_failed == 0 and owner.db_path.exists():
                owner.set_embedding_spec(exp_spec)
                spec_written = True

            migration_stats = {
                "skipped": False,
                "total_failed": total_failed,
                "pruned_old_cache_rows": pruned_cache_rows,
                "embedding_spec_written": spec_written,
                "owner": owner_mig,
                "sessions": sessions_mig,
                "workspaces": workspaces_mig,
                "knowledge": knowledge_mig,
                "agy_index": agy_mig,
            }
        finally:
            if owns_embedder:
                await emb.close()

    verification = verify_all_zones(settings, vault)
    elapsed_seconds = round(time.perf_counter() - t0, 3)

    return {
        "status": "ok" if verification["verified"] else "failed",
        "verified": bool(verification["verified"]),
        "verify_only": bool(verify_only),
        "prune_old_cache": bool(prune_old_cache),
        "target_spec": exp_spec,
        "model": settings.embedding_model,
        "dim": int(settings.embedding_dim),
        "query_task": settings.embedding_query_task,
        "vertex_embedding_location": settings.vertex_embedding_location,
        "concurrency": eff_conc,
        "batch_size": eff_batch,
        "elapsed_seconds": elapsed_seconds,
        "migration": migration_stats,
        "verification": verification,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Idempotent Gemini Embedding 2 multi-zone vector migration."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override HAKIMI_MEMORY_DATA_DIR (defaults to Settings.memory_data_dir).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=3,
        help="Maximum concurrent embedding batch calls (default: 3).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=32,
        help="Items per embedding batch (default: 32).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Read-only verification of 100%% E1 semantic vector coverage and spec parity.",
    )
    parser.add_argument(
        "--prune-old-cache",
        action="store_true",
        help="Delete embedding_cache rows whose (model, dim) differ from the active target.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    args = _parse_args(argv)
    overrides: dict[str, Any] = {"background_workers_enabled": False}
    if args.data_dir is not None:
        overrides["memory_data_dir"] = args.data_dir
    settings = Settings(**overrides)
    report = asyncio.run(
        run_migration(
            settings,
            concurrency=args.concurrency,
            batch_size=args.batch_size,
            verify_only=args.verify_only,
            prune_old_cache=args.prune_old_cache,
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
