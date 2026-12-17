"""Replay a frozen Zone 2 snapshot with the installed raw dialogue extractor.

Default is offline. The only writable mount needed for extraction is checkpoints/.
A separate renderer can re-open all validated answers without sending dialogue again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hakimi_memory.agy_context import masked
from hakimi_memory.auth import clean_text, contains_secret
from hakimi_memory.config import Settings
from hakimi_memory.entities import EntityEvidence, EntityResolver
from hakimi_memory.pipeline.archiver import _batch_hash
from hakimi_memory.pipeline.fact_extractor import FACT_JSON_SCHEMA, RAW_FACT_PROMPT, FactExtractor
from hakimi_memory.pipeline.llm_router import HermesProvider, LLMProviderError, LLMRouter
from hakimi_memory.pipeline.raw_dialogue import DialoguePart, dialogue_parts
from hakimi_memory.storage.archive_plan import ArchivePlan
from hakimi_memory.storage.conversations import Conversation, Turn
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault
from scripts.neon_exchange import read_reply, task, write_tasks
from scripts.rebuild_owner_entities import _BLOCKS, atomic_file, emit, read_snapshot, snapshot

JSON = dict[str, Any]


def shield(value: str, secrets: list[str]) -> str:
    """Also mask login paths, embedded IDs and secret-shaped blocks before splitting."""
    safe = masked(value, secrets)
    safe = _BLOCKS.sub(lambda m: "*" * len(m[0]), safe)
    normalized = clean_text(safe)
    if masked(normalized, secrets) != normalized or _BLOCKS.search(normalized):
        safe = _BLOCKS.sub(lambda m: "*" * len(m[0]), masked(normalized, secrets))
    if contains_secret(clean_text(safe), secrets):
        raise ValueError("unsafe_input")
    return safe


@dataclass
class Segment:
    number: int
    plan: ArchivePlan
    run: int

    @property
    def batch_id(self) -> str:
        return "raw_" + _batch_hash(self.plan)[:24]

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(e["id"] for e in self.plan.events)

    @property
    def context(self) -> tuple[str, ...]:
        return tuple(e["id"] for e in self.plan.previous_turns)


class History:
    """Resolve turns once, using the same origin, revision and adjacency tests as live."""

    def __init__(self, db: sqlite3.Connection, s: Settings, vault: Vault):
        self.s = s
        self.vault = vault
        self.entity_resolver = EntityResolver(s)
        self.evidence: dict[str, EntityEvidence] = {}
        self.safe: dict[str, JSON] = {}
        self.sessions: dict[str, str] = {}
        self.runs: dict[str, int] = {}
        self.segments: list[Segment] = []
        self.stats: Counter[str] = Counter()
        secrets = s.configured_secrets()
        owner = OwnerStore(s, vault)
        groups = defaultdict(list)
        runs: list[tuple[str, list[Turn]]] = []
        for row in db.execute(
            "SELECT e.*,a.position_blob FROM events e LEFT JOIN agy_origins a ON a.event_id=e.id "
            "ORDER BY e.timestamp_utc,e.seq"
        ):
            event = owner._decode_event_row(db, row, include_amendments=False)
            turn = Turn.resolve(owner, event, row["position_blob"])
            if turn.key:
                groups[turn.key].append(turn)
            else:
                runs.append(("unassigned", [turn]))
            pair = {k: str(event["dialogue"].get(k) or "") for k in ("user", "assistant")}
            self.evidence[turn.id] = EntityEvidence(turn.source, **pair)
            safe = {role: shield(text, secrets) for role, text in pair.items()}
            self.stats["masked_fields"] += sum(pair[k] != safe[k] for k in pair)
            self.stats["chars"] += sum(map(len, pair.values()))
            self.stats["masked_chars"] += sum(map(len, safe.values()))
            self.safe[turn.id] = {
                "id": turn.id,
                "timestamp_utc": event["timestamp_utc"],
                "timestamp_epoch": turn.timestamp,
                "source_client": turn.source,
                "archive_state": event["archive_state"],
                "dialogue": safe,
            }
        for group in groups.values():
            # A historical audit partitions every immutable event, including
            # earlier answer versions. Keep the original replay batches stable.
            chain = Conversation.build(owner, group, group_replies=False)
            for turn, linked in zip(chain.turns, chain.linked, strict=True):
                self.sessions[turn.id] = chain.id
                if not linked:
                    runs.append(("steps" if chain.by_step else "time", []))
                runs[-1][1].append(turn)
        size = s.archive_batch_size
        for run, (order, turns) in enumerate(runs):
            events = [self.safe[t.id] for t in turns]
            for t in turns:
                self.runs[t.id] = run
            for i in range(0, len(events), size):
                plan = ArchivePlan(
                    len(events),
                    events[i : i + size],
                    order,
                    previous_turns=tuple(events[max(0, i - 2) : i]),
                )
                self.segments.append(Segment(-1, plan, run))
        self.segments.sort(key=lambda b: b.plan.events[0]["timestamp_epoch"])
        for number, seg in enumerate(self.segments):
            seg.number = number
        assigned = [eid for seg in self.segments for eid in seg.ids]
        if len(assigned) != len(set(assigned)) or set(assigned) != self.safe.keys():
            raise ValueError("incomplete_partition")
        self.stats.update(
            turns=len(assigned),
            conversations=len(groups),
            runs=len(runs),
            unidentified=len(assigned) - len(self.sessions),
            parts_with_prior=sum(bool(b.context) for b in self.segments),
            batches=len(self.segments),
        )

    def entity_evidence(self, ids: list[str]) -> dict[str, EntityEvidence]:
        return {eid: self.evidence[eid] for eid in ids}


def open_history(root: Path, s: Settings) -> tuple[History, str]:
    base, digest = snapshot(root)
    if base.resolve() == s.owner_db_path.resolve() or base.parent.is_symlink():
        raise ValueError("refuse_service_database")
    vault = Vault(s.effective_encryption_key)
    with closing(read_snapshot(base)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("invalid_snapshot")
        return History(db, s, vault), digest


def isolated(s: Settings) -> HermesProvider:
    if (
        s.hermes_base_url.rstrip("/") != "http://hermes-agent:8642/p/memory-isolated"
        or not s.hermes_cleanup_sessions
        or not s.hermes_model
        or s.background_workers_enabled
        or s.gdrive_export_enabled
        or s.inspector_enabled
        or s.vertex_enabled
        or s.gemini_api_key.get_secret_value()
    ):
        raise ValueError("requires_isolated_profile")
    return HermesProvider(
        base_url=s.hermes_base_url,
        api_key=s.hermes_api_key.get_secret_value(),
        provider=s.hermes_provider,
        model=s.hermes_model,
        reasoning_effort=s.hermes_reasoning_effort,
        timeout_seconds=600,
        cleanup_sessions=True,
    )


def validate(value: JSON, part: DialoguePart, secrets: list[str]) -> None:
    facts = value.get("facts") if isinstance(value, dict) else None
    if not isinstance(facts, list) or len(facts) > 12:
        raise ValueError("invalid_facts")
    for item in facts:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(k), str) and clean_text(item[k]) for k in ("topic", "text")
        ):
            raise ValueError("invalid_fact")
        for label in ("tags", "entities"):
            if not isinstance(item.get(label, []), list) or not all(
                isinstance(e, str) for e in item.get(label, [])
            ):
                raise ValueError("invalid_labels")
        part.resolve(item.get("evidence_event_ids"))
        content = clean_text(json.dumps(item, ensure_ascii=False))
        if masked(content, secrets) != content or contains_secret(content, secrets):
            raise ValueError("sensitive_output")


class MissingPart(Exception):
    pass


def decode_reply(raw: str) -> JSON:
    """An HTTP 200 from Hermes can carry a provider error instead of a reply."""
    try:
        return json.loads(LLMRouter._extract_json_text(raw))
    except json.JSONDecodeError:
        low = raw.casefold()
        if "monthly" in low and "allowance" in low and "reached" in low:
            emit(event="paused", reason="monthly_allowance")
            raise RuntimeError("monthly_allowance") from None
        raise


class Journal:
    """Bind each encrypted response to the application request and immutable input."""

    def __init__(
        self,
        root: Path,
        digest: str,
        history: History,
        provider: HermesProvider | None = None,
        *,
        plan_only: bool = False,
        prepare_vertex: bool = False,
    ):
        self.h, self.provider, self.plan_only = history, provider, plan_only
        self.digest = digest
        self.exchange = root / "vertex" / "replay"
        self.queue: list[JSON] | None = [] if prepare_vertex else None
        if provider and (prepare_vertex or (root / "vertex").exists()):
            raise ValueError("no_hermes_calls_in_vertex_copy")
        if self.exchange.is_symlink() or self.exchange.parent.is_symlink():
            raise ValueError("invalid_vertex_folder")
        self.folder = root / "checkpoints"
        if self.folder.is_symlink() or not self.folder.is_dir():
            raise ValueError("invalid_checkpoint_folder")
        self.secrets = history.s.configured_secrets()
        s = history.s
        self.base = history.vault.digest(
            "raw-history:v1",
            digest,
            s.hermes_provider,
            s.hermes_model,
            s.hermes_reasoning_effort,
            RAW_FACT_PROMPT,
            FACT_JSON_SCHEMA,
        )
        self.stats: Counter[str] = Counter()

    def path(self, seg: Segment, index: int) -> Path:
        return self.folder / f"{seg.number:05d}.{index:03d}.enc"

    async def extract(self, seg: Segment) -> list[JSON]:
        router = PartRouter(self, seg)
        res = await FactExtractor(self.h, router).prepare_from_events(
            seg.batch_id, seg.plan.events, seg.plan.previous_turns
        )
        if router.index != len(router.parts):
            raise ValueError("part_count_changed")
        for item in res:
            refs = set(item["evidence_event_ids"])
            if not refs.intersection(seg.ids) or not refs <= set(seg.context + seg.ids):
                raise ValueError("out_of_scope_reference")
            if any(self.h.runs[eid] != seg.run for eid in refs):
                raise ValueError("cross_run_reference")
            for origin in item["entity_origins"].values():
                witness = set(origin["evidence_event_ids"])
                if not witness or not witness <= refs:
                    raise ValueError("unsupported_entity")
        self.stats.update(completed_batches=1, completed_turns=len(seg.ids), facts=len(res))
        return res


class PartRouter:
    def __init__(self, journal: Journal, seg: Segment):
        self.j, self.seg, self.index = journal, seg, 0
        self.parts = list(
            dialogue_parts(seg.plan.events, journal.secrets, previous=seg.plan.previous_turns)
        )

    async def generate_json(
        self, *, zone: str, system_prompt: str, user_prompt: str, json_schema: JSON, **opts: Any
    ) -> tuple[JSON, None]:
        j, seg, i = self.j, self.seg, self.index
        part = self.parts[i]
        self.index += 1
        if (
            zone != "owner"
            or system_prompt != RAW_FACT_PROMPT
            or json_schema != FACT_JSON_SCHEMA
            or contains_secret(user_prompt, j.secrets)
            or json.loads(user_prompt)
            != {
                "events": part.events,
                "previous_context": part.previous,
                "valid_event_ids": list(part.ids),
            }
        ):
            raise ValueError("unexpected_request")
        j.stats["calls"] += 1
        j.stats["request_chars"] += len(user_prompt)
        j.stats["max_chars"] = max(j.stats["max_chars"], len(user_prompt))
        if j.plan_only:
            return {"facts": []}, None
        vault = j.h.vault
        key = vault.digest(j.base, seg.ids, seg.context, i, part.ids, user_prompt, opts)
        path = j.path(seg, i)
        if path.is_file():
            if (j.exchange / "out" / path.name).exists():
                raise ValueError("duplicate_source")
            value = vault.open(key, path.read_bytes())
            validate(value, part, j.secrets)
            j.stats["reused"] += 1
            return value, None
        if j.exchange.is_dir():
            item = task("replay", seg.number, i, system_prompt, user_prompt, json_schema)
            if j.queue is not None:
                j.queue.append(item)
                return {"facts": []}, None
            value = read_reply(j.exchange / "out", vault, j.digest, item)
            if value is not None:
                validate(value, part, j.secrets)
                j.stats["vertex_verified"] += 1
                return value, None
        if not j.provider:
            raise MissingPart
        for attempt in range(1, 4):
            tick = time.monotonic()
            emit(event="request", batch=seg.number, part=i, attempt=attempt)
            try:
                resp = await j.provider.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    json_schema=json_schema,
                    job_id=f"raw-trial-{uuid.uuid4().hex}",
                    max_tokens=opts["max_tokens"],
                    temperature=opts["temperature"],
                )
                value = decode_reply(resp.text)
                validate(value, part, j.secrets)
                if path.exists():
                    raise RuntimeError("concurrent_extraction")
                atomic_file(path, vault.seal(key, {"facts": value["facts"]}))
                j.stats["saved"] += 1
                emit(
                    event="saved",
                    batch=seg.number,
                    part=i,
                    count=len(value["facts"]),
                    duration=round(time.monotonic() - tick, 2),
                )
                return value, None
            except (LLMProviderError, ValueError, TypeError, KeyError) as exc:
                code = exc.code if isinstance(exc, LLMProviderError) else type(exc).__name__
                if isinstance(exc, ValueError) and str(exc) in {
                    "sensitive_output",
                    "unknown_raw_evidence",
                    "context_only_evidence",
                    "invalid_facts",
                    "invalid_fact",
                    "invalid_labels",
                }:
                    code = str(exc)
                emit(event="retry", batch=seg.number, part=i, reason=code, attempt=attempt)
                if attempt < 3:
                    await asyncio.sleep((70 if code == "hermes_rate_limited" else 5) * attempt)
        raise MissingPart


async def run(
    root: Path, s: Settings, action: str, jobs: int, only: list[int] | None = None
) -> None:
    history, digest = open_history(root, s)
    emit(event="history", **history.stats)
    provider = isolated(s) if action == "run" else None
    journal = Journal(
        root,
        digest,
        history,
        provider,
        plan_only=action == "plan",
        prepare_vertex=action == "prepare-vertex",
    )
    todo = [history.segments[i] for i in sorted(set(only))] if only else history.segments
    failures = []
    iterator = iter(todo)

    async def consume():
        consecutive = 0
        for seg in iterator:
            try:
                rows = await journal.extract(seg)
            except MissingPart:
                failures.append(seg.number)
                consecutive += 1
                if provider:
                    emit(event="deferred", batch=seg.number)
                    if consecutive >= 3:
                        return
                continue
            consecutive = 0
            if provider:
                emit(event="batch", batch=seg.number, turns=len(seg.ids), facts=len(rows))

    try:
        await asyncio.gather(*(consume() for _ in range(jobs)))
    finally:
        if provider:
            await provider.close()
    if journal.queue is not None:
        if failures or only or not journal.exchange.is_dir():
            raise ValueError("incomplete_vertex_plan")
        write_tasks(root, history.vault, digest, "replay", journal.queue, journal.secrets)
        emit(
            event="vertex_plan",
            tasks=len(journal.queue),
            hermes=journal.stats["reused"],
            batches=len({item["batch"] for item in journal.queue}),
        )
        return
    emit(
        event="finished",
        selected=len(todo),
        failed=len(failures),
        missing=failures[:20],
        **journal.stats,
    )
    if journal.stats["completed_batches"] != len(todo):
        raise SystemExit(2)


def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/trial"))
    parser.add_argument(
        "--action", choices=("plan", "run", "verify", "prepare-vertex"), default="plan"
    )
    parser.add_argument("--jobs", type=int, choices=(1, 2), default=1)
    parser.add_argument("--only", type=int, nargs="+")
    args = parser.parse_args()
    asyncio.run(run(args.root, Settings(), args.action, args.jobs, args.only))


if __name__ == "__main__":
    main()
