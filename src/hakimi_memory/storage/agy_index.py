"""Encrypted Zone 2 derived data for AGY. No plaintext excerpts or FTS on disk."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from ..agy_context import (
    LEGACY_CONVERSATIONS,
    Position,
    TurnContext,
    dialogue_turns,
    link_turns,
    masked,
)
from ..passages import AGY_SOURCES, Span, event_body, split_passages
from ..pipeline.embedder import is_gemini_embedding_2
from ..vault import seal_vector_blob, semantic_blob_to_numpy, try_open_vector_blob
from .owner_store import OwnerStore

# Changing an input, the model, the task or dimension changes its keyed cache identity.
CACHE_PREFIX = "agy-v1:"


def _position_ctx(owner: OwnerStore, event: dict) -> str:
    return "owner:agy-position:" + owner.vault.digest(
        event["id"], event["source_client"], event["timestamp_epoch"], event["verbatim_sha256"]
    )


def _stored_position(owner: OwnerStore, ev: dict, blob: bytes | None) -> Position | None:
    data = ev["metadata"]
    conversation = ev["conversation_id"]
    if blob is not None:
        data = owner.vault.open(_position_ctx(owner, ev), blob)
        conversation = data["conversation_id"]
    position = Position.parse(conversation, data, allow_archive=blob is not None)
    if blob is not None and position and "backup_segment" in data:
        segment = data["backup_segment"]
        if not isinstance(segment, str) or not segment.strip() or segment == conversation:
            raise ValueError("invalid AGY backup segment")
        return replace(position, segment=segment)
    return position


def _read_events(owner: OwnerStore, after: int = -1) -> list[tuple[dict, bytes | None]]:
    with closing(owner._connect(readonly=True)) as db:
        return [
            (owner._decode_event_row(db, row, include_amendments=False), row["position_blob"])
            for row in db.execute(
                "SELECT e.*,a.position_blob FROM events e "
                "LEFT JOIN agy_origins a ON a.event_id=e.id "
                "WHERE e.seq>? AND e.source_client IN (?,?) ORDER BY e.seq",
                (after, *AGY_SOURCES),
            )
        ]


def import_origins(owner: OwnerStore, manifest: Iterable[dict]) -> dict[str, int]:
    """Require a one-to-one match in both directions. Existing verified bindings are immutable."""
    candidates = defaultdict(set)
    for item in manifest:
        source = item["source_client"]
        if source not in AGY_SOURCES:
            raise ValueError("unsupported AGY origin source")
        sig = source, item["timestamp"], item["verbatim_sha256"]
        candidates[sig].add(Position.parse(item["conversation_id"], item, allow_archive=True))

    events = defaultdict(list)
    for event, blob in _read_events(owner):
        sig = event["source_client"], int(event["timestamp_epoch"]), event["verbatim_sha256"]
        events[sig].append((event, blob))

    inserts = []
    recovered = skipped = 0
    for sig, positions in candidates.items():
        if len(positions) != 1 or None in positions or len(events.get(sig, [])) != 1:
            skipped += 1
            continue
        (position,) = positions
        ((ev, blob),) = events[sig]
        if hashlib.sha256(ev["verbatim"].encode()).hexdigest() != sig[2]:
            raise ValueError("invalid immutable AGY evidence")
        legacy = ev["conversation_id"] in LEGACY_CONVERSATIONS
        if position.earlier_reply or position.reply is None:
            identity = json.dumps(
                ["antigravity", position.conversation, f"step:{position.step}"],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if (
                not legacy
                or ev["source_client"] != "antigravity_mac"
                or hashlib.sha256(identity.encode()).hexdigest() != ev["dedupe_key"]
            ):
                skipped += 1
                continue
        if not legacy:
            native = Position.parse(ev["conversation_id"], ev["metadata"])
            if not native or replace(native, previous=position.previous) != position:
                skipped += 1
                continue
        if blob is not None and _stored_position(owner, ev, blob) != position:
            raise ValueError("conflicting AGY position")
        recovered += int(legacy)
        if blob is None:
            data = {
                "conversation_id": position.conversation,
                "user_step": position.step,
                "assistant_step": position.reply,
                "previous_user_step": position.previous,
                "earlier_reply": position.earlier_reply,
                "archive_only": position.reply is None,
            }
            inserts.append((ev["id"], owner.vault.seal(_position_ctx(owner, ev), data)))
    if inserts:
        with owner._lock, closing(owner._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("INSERT INTO agy_origins(event_id,position_blob) VALUES (?,?)", inserts)
    return {
        "matched": len(candidates) - skipped,
        "recovered": recovered,
        "added": len(inserts),
        "unmatched_or_ambiguous": skipped,
    }


@dataclass(frozen=True, slots=True)
class IndexedTurn:
    body: str
    passages: tuple[tuple[Span, str], ...]
    position: Position | None
    context: TurnContext | None = None
    context_key: str = ""


@dataclass(frozen=True, slots=True)
class AgyView:
    turns: dict[str, IndexedTurn]
    vectors: dict[str, np.ndarray]
    generation: int

    def annotate(self, event: dict[str, Any]) -> dict[str, Any]:
        """Add side information to an owner response. Preserve original Layer 0 fields."""
        turn = self.turns.get(event["id"])
        if not turn:
            return event
        info: dict[str, Any] = {}
        if turn.position and event["conversation_id"] in LEGACY_CONVERSATIONS:
            info.update(
                conversation_id=turn.position.conversation,
                user_step=turn.position.step,
                assistant_step=turn.position.reply,
                earlier_reply=turn.position.earlier_reply,
            )
            if turn.position.reply is None:
                info["archive_only"] = True
        if turn.context:
            info["previous_event_ids"] = list(turn.context.event_ids)
            info["excerpt"] = turn.context.excerpt
            if turn.context.archived:
                info["relation"] = "previous_archived_turn"
        return {**event, "event_context": info} if info else event

    def stats(self) -> dict[str, int]:
        turns = list(self.turns.values())
        keys = [key for turn in turns for _, key in turn.passages]
        contexts = [t.context_key for t in turns if t.context]
        return {
            "events": len(turns),
            "positioned": sum(t.position is not None for t in turns),
            "archive_positions": sum(
                t.position is not None and t.position.reply is None for t in turns
            ),
            "passages": len(keys),
            "passage_vectors": sum(k in self.vectors for k in keys),
            "contexts": len(contexts),
            "archive_contexts": sum(t.context is not None and t.context.archived for t in turns),
            "context_vectors": sum(k in self.vectors for k in contexts),
            "pending": len(set(keys + contexts).difference(self.vectors)),
        }


class AgyIndex:
    """Incremental append-only planning, content-addressed embeddings and immutable views."""

    def __init__(self, owner: OwnerStore):
        self.owner = owner
        self.model = owner.s.embedding_model
        self.dim = owner.s.embedding_dim
        self._secrets = owner.s.configured_secrets()
        self._lock = threading.RLock()
        self._backfill_lock = asyncio.Lock()
        self._last_seq = -1
        self._events: list[dict] = []
        self._pending: dict[str, str] = {}
        self.view = AgyView({}, {}, 0)
        self.failures = 0

    def _key(self, text: str) -> str:
        parts: list[Any] = [CACHE_PREFIX, self.model, self.dim, "RETRIEVAL_DOCUMENT"]
        if is_gemini_embedding_2(self.model):
            parts.append("emb2-titled-v1")
        parts.append(text)
        return CACHE_PREFIX + self.owner.vault.digest(*parts)

    def graph_turns(self, until: float) -> list[dict[str, Any]]:
        """Read one consistent, bounded-excerpt view without invoking the embedder."""
        with self._lock:
            view = self.refresh()
            events = self._events
        contexts = {key: t.context for key, t in view.turns.items() if t.context}
        return dialogue_turns(events, contexts, self._secrets, until=until)

    def _checked(self, raw: bytes | None) -> np.ndarray | None:
        arr = semantic_blob_to_numpy(raw)
        if arr is None or arr.size != self.dim or not np.any(arr):
            return None
        arr.setflags(write=False)
        return arr

    def _load_cache(self) -> dict[str, np.ndarray]:
        vectors = {}
        with closing(self.owner._connect(readonly=True)) as db:
            for key, blob in db.execute(
                "SELECT content_hash,vector_blob FROM embedding_cache "
                "WHERE content_hash GLOB ? AND model=? AND dim=?",
                (CACHE_PREFIX + "*", self.model, self.dim),
            ):
                raw = try_open_vector_blob(self.owner.vault, f"owner:emb_cache:{key}", blob)
                arr = self._checked(raw)
                if arr is not None:
                    vectors[key] = arr
        return vectors

    def refresh(self, *, reload: bool = False) -> AgyView:
        """Read new events by immutable seq. Recompute links for out-of-order arrivals."""
        with self._lock:
            initial = reload or self._last_seq < 0
            rows = _read_events(self.owner, -1 if initial else self._last_seq)
            if not initial and not rows:
                return self.view
            vectors = self._load_cache() if initial else self.view.vectors
            turns = {} if initial else self.view.turns.copy()
            events = [] if initial else self._events.copy()
            pending = {} if initial else self._pending.copy()

            def schedule(text: str) -> str:
                key = self._key(text)
                if key not in vectors:
                    pending[key] = text
                return key

            for ev, blob in rows:
                body = event_body(ev)
                safe = masked(body, self._secrets)
                pieces = tuple(
                    (span, schedule(span.extract(safe))) for span in split_passages(body)
                )
                turns[ev["id"]] = IndexedTurn(body, pieces, _stored_position(self.owner, ev, blob))
                events.append(ev)

            positions = {k: t.position for k, t in turns.items() if t.position}
            links = link_turns(events, positions, self._secrets)
            for key, turn in turns.items():
                ctx = links.get(key)
                if turn.context != ctx:
                    turns[key] = replace(
                        turn, context=ctx, context_key=schedule(ctx.document) if ctx else ""
                    )
            # A late turn can replace a pending derived context. Never send obsolete inputs.
            needed = {k for turn in turns.values() for _, k in turn.passages}
            needed.update(turn.context_key for turn in turns.values() if turn.context)
            self._pending = {k: t for k, t in pending.items() if k in needed}
            self._events = events
            self._last_seq = events[-1]["seq"] if events else 0
            self.view = AgyView(turns, vectors, self.view.generation + 1)
            return self.view

    def _commit(self, results: list[tuple[str, bytes | None]]) -> int:
        with self._lock:
            updates = {}
            rows = []
            for key, raw in results:
                if key not in self._pending:
                    continue
                arr = self._checked(raw)
                if arr is None:
                    # Give other passages a turn before retrying a failed input.
                    self._pending[key] = self._pending.pop(key)
                    self.failures += 1
                    continue
                updates[key] = arr
                sealed = seal_vector_blob(self.owner.vault, f"owner:emb_cache:{key}", raw)
                rows.append((key, self.model, self.dim, sealed, time.time()))
            if not rows:
                return 0
            with self.owner._lock, closing(self.owner._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "INSERT OR REPLACE INTO embedding_cache "
                    "(content_hash,model,dim,vector_blob,created_at) VALUES (?,?,?,?,?)",
                    rows,
                )
            for key in updates:
                self._pending.pop(key)
            self.view = replace(
                self.view, vectors=self.view.vectors | updates, generation=self.view.generation + 1
            )
            return len(rows)

    async def backfill(self, embedder: Any, *, limit: int = 32) -> int:
        """Never use developer fallback, truncated input, a hash vector or a stale cache entry."""
        async with self._backfill_lock:
            await asyncio.to_thread(self.refresh)
            with self._lock:
                jobs = list(self._pending.items())[: max(0, limit)]
            if not jobs:
                return 0

            results: list[tuple[str, bytes | None]] | None = None
            batch_fn = getattr(embedder, "embed_strict_batch", None)
            if callable(batch_fn) and len(jobs) > 1:
                try:
                    vecs = await batch_fn([t for _, t in jobs])
                    if len(vecs) == len(jobs):
                        results = [(k, v) for (k, _), v in zip(jobs, vecs, strict=True)]
                except Exception:
                    results = None

            if results is None:

                async def encode(key: str, text: str) -> tuple[str, bytes | None]:
                    try:
                        return key, await embedder.embed_strict(text)
                    except Exception:
                        return key, None

                results = await asyncio.gather(*(encode(k, t) for k, t in jobs))
            return await asyncio.to_thread(self._commit, results)
