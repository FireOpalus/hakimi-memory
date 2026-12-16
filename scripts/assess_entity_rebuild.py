"""Construct two disposable Zone 2 graph projections from encrypted replay checkpoints."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from hakimi_memory.agy_context import LEGACY_CONVERSATIONS, is_follow_up, link_turns
from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.entities import OWNER_LABEL, _mentioned
from hakimi_memory.entity_backfill import backfill_entities
from hakimi_memory.storage.agy_index import _stored_position
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, open_vector_blob, semantic_blob_to_numpy, tokenize_cjk_terms
from scripts.embed_trial_facts import document, key, load_vectors, valid
from scripts.rebuild_owner_entities import (
    JSON,
    Batch,
    Checkpoints,
    archive_input,
    atomic_file,
    batches,
    fact_input,
    read_snapshot,
    resolve,
    snapshot,
    validate_facts,
)

# Both migrated and direct raw extractions keep their original-turn obligation.
AUTO = ("episode:", "events:raw_", "events:legacy_")

# Only these public project names and the owner's existing handle may leave the experiment.
LABELS = (
    "BOISER",
    "哈基米",
    "DX4600",
    "Antigravity",
    "Gemini",
    "Codex",
    "Hermes",
    "hakimi-memory",
    "hakimi-surf",
    "Blender",
    "OpenClaw",
    "Vertex AI",
)
AGY = frozenset({"antigravity_mac", "antigravity_cloud"})


@dataclass
class ContextIndex:
    groups: dict[str, int]
    followups: dict[str, str | None]
    stats: dict[str, int]
    unresolved: set[str] = field(default_factory=set)

    def mixed(self, evidence: set[str]) -> bool:
        return len({self.groups[e] for e in evidence}) > 1

    def confirmed_cross(self, evidence: set[str]) -> bool:
        return self.mixed(evidence - self.unresolved)

    def missing_task(self, evidence: set[str]) -> bool:
        return any(self.followups[e] not in evidence for e in evidence if e in self.followups)


def conversations(db: sqlite3.Connection, s: Settings, v: Vault) -> ContextIndex:
    """Respect the AGY import overlay. A migration bucket is never a conversation."""
    owner = OwnerStore(s, v)
    groups = {}
    positions = {}
    events = []
    unresolved = set()
    buckets: dict[tuple[str, str, str], int] = {}
    stats = Counter()
    for row in db.execute(
        "SELECT e.*, a.position_blob FROM events e LEFT JOIN agy_origins a "
        "ON a.event_id=e.id ORDER BY e.seq"
    ):
        eid, source, conv = row["id"], row["source_client"], row["conversation_id"]
        if source in AGY:
            ev = owner._decode_event_row(db, row, include_amendments=False)
            events.append(ev)
            position = _stored_position(owner, ev, row["position_blob"])
            if row["position_blob"] is not None and position is None:
                raise ValueError("invalid_origin_overlay")
            if position:
                positions[eid] = position
                stats["corrected_conversations"] += int(conv != position.conversation)
                conv = position.conversation
            elif conv in LEGACY_CONVERSATIONS:
                stats["unresolved_legacy"] += 1
                conv = ""
        bucket = (source, "conversation", conv) if conv else (source, "unresolved", eid)
        if not conv:
            unresolved.add(eid)
        groups[eid] = buckets.setdefault(bucket, len(buckets))
    linked = link_turns(events, positions, s.configured_secrets())
    short = {
        e["id"]: linked[e["id"]].event_ids[0] if e["id"] in linked else None
        for e in events
        if is_follow_up(e["dialogue"]["user"])
    }
    stats["positioned"] = len(positions)
    stats["followups"] = len(short)
    stats["linked_followups"] = len(linked)
    return ContextIndex(groups, short, dict(stats), unresolved)


def normalized(text: str) -> str:
    # Keep digits and operator signs to avoid collapsing different versions, prices, etc.
    return re.sub(r"[\s。．，、,;；：:!?？！]+", "", text.casefold())


def terms(topic: str, text: str) -> frozenset[str]:
    return frozenset(tokenize_cjk_terms(f"{topic} {text}"))


@dataclass
class Proposed:
    batch: Batch
    item: JSON
    index: int

    @property
    def key(self) -> str:
        return f"trial_{self.batch.number:04d}_{self.index:02d}"

    @property
    def evidence(self) -> set[str]:
        return set(self.item["evidence_event_ids"])


async def collect(
    groups: list[Batch], cp: Checkpoints, s: Settings, *, partial: bool = False
) -> tuple[list[Proposed], JSON]:
    proposed: list[Proposed] = []
    stats = Counter()
    cited = set()
    witnesses = set()
    turns = set()
    origins = Counter()
    counts = Counter()
    for b in groups:
        summary = cp.load(b, "summary", archive_input(b))
        data = cp.load(b, "facts", fact_input(b, summary)) if summary is not None else None
        if summary is None or data is None:
            if not partial:
                raise ValueError(f"missing_checkpoint_{b.number}")
            continue
        records = await resolve(b, summary, validate_facts(data, b), s)
        stats["completed_batches"] += 1
        stats["model_proposals"] += len(data["facts"])
        stats["valid_facts"] += len(records)
        stats["batches_without_facts"] += int(not records)
        stats["proposed_labels"] += sum(len(item["entities"]) for item in data["facts"])
        available = set(b.mapping.values())
        if turns & available:
            raise ValueError("multiple_replays_for_single_turn")
        turns.update(available)
        counts[b.mode] += len(available)
        for j, record in enumerate(records):
            p = Proposed(b, record, j)
            if not p.evidence or not p.evidence <= available:
                raise ValueError("uncited_fact")
            if set(record["entities"]) != set(record["entity_origins"]):
                raise ValueError("missing_entity_provenance")
            cited.update(p.evidence)
            for name, origin in record["entity_origins"].items():
                source = set(origin["evidence_event_ids"])
                if not source or not source <= p.evidence:
                    raise ValueError("inconsistent_reference")
                witnesses.update(source)
                origins[origin["kind"]] += 1
                if name == OWNER_LABEL:
                    stats["owner_" + origin["kind"]] += 1
                if normalized(name) not in normalized(record["topic"] + record["text"]):
                    stats["label_not_literal_in_fact"] += 1
            stats["named_facts"] += int(bool(record["entities"]))
            stats["supersession_suggestions"] += int(bool(record["supersedes_topic"]))
            proposed.append(p)
    uncited = turns - cited
    return proposed, {
        "pipeline": dict(stats),
        "origins": dict(origins),
        "groups": len(groups),
        "turns": len(turns),
        "turns_by_mode": dict(counts),
        "cited": len(cited),
        "witnesses": len(witnesses),
        "uncited": len(uncited),
    }


def read_facts(db: sqlite3.Connection, vault: Vault) -> list[JSON]:
    evidence: dict[str, set[str]] = defaultdict(set)
    for f, eid in db.execute("select fact_id,event_id from fact_evidence"):
        evidence[f].add(eid)
    out = []
    for r in db.execute("select * from semantic_facts order by created_at,id"):
        fid = r["id"]
        data = vault.open("owner-memory:e:" + fid, r["payload_blob"])
        out.append(
            {
                **data,
                "id": fid,
                "source": r["source"],
                "category": r["category"],
                "evidence_event_ids": sorted(evidence[fid]),
                "superseded": r["superseded_by"] is not None,
            }
        )
    return out


def rescan_prior(db: sqlite3.Connection, owner: OwnerStore, rows: list[JSON]) -> dict[str, int]:
    """Evaluate even historical, superseded rows without making them current."""
    total = Counter()
    for r in rows:
        direct = not r["source"].startswith(AUTO)
        evidence = None if direct else owner.entity_evidence(r["evidence_event_ids"], conn=db)
        if evidence is not None and set(evidence) != set(r["evidence_event_ids"]):
            raise ValueError("prior_fact_evidence_missing")
        additions = owner.entity_resolver.additions(
            r["topic"], r["text"], existing=r["entities"], evidence=evidence
        )
        total["checked"] += 1
        total["direct_checked"] += int(direct)
        total["direct_unlabeled"] += int(direct and not r["entities"] and not additions)
        total["superseded_checked"] += int(r["superseded"])
        total["possible_links"] += len(additions)
        if r["superseded"]:
            total["superseded_possible_links"] += len(additions)
    return dict(total)


class DuplicateIndex:
    """Exact repeated statements and high-overlap pairs are kept out of automatic additions."""

    def __init__(self) -> None:
        self.bodies: set[str] = set()
        self.documents: list[frozenset[str]] = []
        self.postings: dict[str, list[int]] = defaultdict(list)
        self.topics: dict[str, set[str]] = defaultdict(set)

    def add(self, row: JSON) -> None:
        self.bodies.add(normalized(row["text"]))
        self.topics[normalized(row["topic"])].update(row["evidence_event_ids"])
        words = terms(row["topic"], row["text"])
        pos = len(self.documents)
        self.documents.append(words)
        for word in words:
            self.postings[word].append(pos)

    def match(self, row: JSON) -> str | None:
        if normalized(row["text"]) in self.bodies:
            return "exact_repeat"
        if self.topics.get(normalized(row["topic"]), set()).intersection(row["evidence_event_ids"]):
            return "same_topic_and_source"
        words = terms(row["topic"], row["text"])
        if len(words) < 4:
            return None
        for pos in {i for w in words for i in self.postings.get(w, ())}:
            other = self.documents[pos]
            if len(words & other) >= 0.78 * len(words | other):
                return "lexical_overlap"
        return None


def matching_pairs(items: list[JSON], vectors: list[bytes]) -> dict[int, set[int]]:
    """Use the Inspector's cosine gates. Match only against rows actually kept."""
    if not items:
        return {}
    if len(items) != len(vectors) or not all(valid(v) for v in vectors):
        raise ValueError("missing_semantic_vectors")
    terms = [f["topic"].strip().casefold() for f in items]
    mat = np.vstack([semantic_blob_to_numpy(v) for v in vectors]).astype(np.float32)
    matches: dict[int, set[int]] = defaultdict(set)
    for start in range(0, len(items), 128):
        scores = mat[start : start + 128] @ mat.T
        for offset, row in enumerate(scores):
            i = start + offset
            for j in np.flatnonzero(row[:i] >= 0.86):
                if row[j] >= 0.90 or terms[i] == terms[j]:
                    matches[i].add(int(j))
    return matches


def owner_support(p: Proposed) -> str:
    owner = p.item["entity_origins"].get(OWNER_LABEL)
    if not owner:
        return "none"
    if owner["kind"] == "owner_statement":
        return "owner_statement"
    if any(
        e["id"] in owner["evidence_event_ids"] and _mentioned(OWNER_LABEL, e["user"])
        for e in p.batch.events
    ):
        return "user_mention"
    return "assistant_only"


def review_reason(p: Proposed, prior: set[str], contexts: ContextIndex) -> str | None:
    """Extra review queue for a conservative supplement. Never changes the model result."""
    row = p.item
    if p.batch.mode == "active":
        return "not_archived"
    if p.evidence <= prior:
        return "evidence_already_covered"
    if row["supersedes_topic"]:
        return "supersession"
    if not row["entities"]:
        return "unlabeled"
    if len(p.evidence) > 5:
        return "broad_citation"
    if contexts.mixed(p.evidence):
        return "mixed_conversations" if contexts.confirmed_cross(p.evidence) else "unresolved_group"
    if contexts.missing_task(p.evidence):
        return "short_without_task"
    title_and_text = row["topic"] + " " + row["text"]
    if re.search(r"mem_\d+|\[已遮盖\]|\[凭证已隐去\]", title_and_text):
        return "masked_content"
    if owner_support(p) == "assistant_only":
        return "assistant_only_owner"
    if owner_support(p) == "user_mention":
        return "owner_mention_needs_review"
    if any(
        origin["kind"] not in {"owner_statement", "mention"}
        and not _mentioned(name, title_and_text)
        for name, origin in row["entity_origins"].items()
    ):
        return "label_missing_in_fact"
    if not any(
        set(origin["evidence_event_ids"]) - prior for origin in row["entity_origins"].values()
    ):
        return "no_direct_new_witness"
    return None


def choose(
    old: list[JSON],
    new: list[Proposed],
    near: dict[int, set[int]],
    contexts: ContextIndex,
    *,
    conservative: bool,
) -> tuple[list[Proposed], dict[str, str]]:
    index = DuplicateIndex()
    kept: set[int] = set()
    covered = set()
    chosen = []
    held = {}
    for i, r in enumerate(old):
        covered.update(r["evidence_event_ids"])
        if conservative or not r["source"].startswith(AUTO):
            index.add(r)
            kept.add(i)
    for i, p in enumerate(new, len(old)):
        reason = index.match(p.item)
        if not reason and near.get(i, set()) & kept:
            reason = "semantic_overlap"
        if not reason and conservative:
            reason = review_reason(p, covered, contexts)
        if reason:
            held[p.key] = reason
        else:
            index.add(p.item)
            chosen.append(p)
            kept.add(i)
    return chosen, held


def _keep_direct_facts(owner: OwnerStore) -> None:
    """Move old model-generated rows and indices aside inside a disposable clone only."""
    with closing(owner._connect(readonly=False)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE trial_prior_facts AS SELECT * FROM semantic_facts "
            "WHERE " + " OR ".join("source GLOB ?" for _ in AUTO),
            tuple(prefix + "*" for prefix in AUTO),
        )
        ids = "(SELECT id FROM trial_prior_facts)"
        for name, predicate in (
            ("fact_entities", f"fact_id IN {ids}"),
            ("fact_evidence", f"fact_id IN {ids}"),
            ("fact_links", f"src_id IN {ids} OR dst_id IN {ids}"),
        ):
            conn.execute(
                f"CREATE TABLE trial_prior_{name} AS SELECT * FROM {name} WHERE {predicate}"
            )
            conn.execute(f"DELETE FROM {name} WHERE {predicate}")
        conn.execute(f"DELETE FROM semantic_facts WHERE id IN {ids}")


def _fingerprint(c: sqlite3.Connection, table: str) -> bytes:
    h = hashlib.sha256()
    for row in c.execute(f"SELECT * FROM {table} ORDER BY rowid"):
        for cell in row:
            value = cell if isinstance(cell, bytes) else repr(cell).encode()
            h.update(type(cell).__name__.encode())
            h.update(len(value).to_bytes(8, "big"))
            h.update(value)
    return h.digest()


def _verify_integrity(
    db: sqlite3.Connection, old: sqlite3.Connection, v: Vault, rows: list[JSON], *, fresh: bool
) -> None:
    if (
        db.execute("pragma integrity_check").fetchone()[0] != "ok"
        or db.execute("pragma foreign_key_check").fetchone()
    ):
        raise ValueError("database_integrity")
    for table in (
        "events",
        "episodes",
        "episode_evidence",
        "event_amendments",
        "notebook_entries",
        "notebook_revisions",
        "notes_docs",
        "notes_revisions",
        "embedding_cache",
        "agy_origins",
        "owner_ledger",
        "owner_pending_shares",
        "owner_share_engagement",
    ):
        if _fingerprint(old, table) != _fingerprint(db, table):
            raise ValueError("original_payload_changed")
    original = {r["id"]: dict(r) for r in old.execute("select * from semantic_facts")}
    for table in ("fact_evidence", "fact_entities", "fact_links"):
        before = {tuple(r) for r in old.execute(f"SELECT * FROM {table}")}
        after = {tuple(r) for r in db.execute(f"SELECT * FROM {table}") if r[0] in original}
        if fresh:
            after.update(tuple(r) for r in db.execute(f"SELECT * FROM trial_prior_{table}"))
        if not before <= after or (table != "fact_entities" and before != after):
            raise ValueError("original_edges_changed")
    current = {r["id"]: dict(r) for r in db.execute("select * from semantic_facts")}
    if fresh:
        current.update({r["id"]: dict(r) for r in db.execute("select * from trial_prior_facts")})
    for fid, prior in original.items():
        now = current[fid]
        for column, value in prior.items():
            if column != "payload_blob" and value != now[column]:
                raise ValueError("prior_fact_metadata_changed")
        a, b = [v.open("owner-memory:e:" + fid, r["payload_blob"]) for r in (prior, now)]
        if not set(a["entities"]) <= set(b["entities"]):
            raise ValueError("prior_label_lost")
        if any(
            b.get("entity_origins", {}).get(name) != origin
            for name, origin in a.get("entity_origins", {}).items()
        ):
            raise ValueError("prior_provenance_changed")
        for column in ("entities", "entity_origins"):
            a.pop(column, None)
            b.pop(column, None)
        if a != b:
            raise ValueError("prior_fact_body_changed")
    expected = {
        (r["id"], v.digest("owner-memory-entity", n.lower().strip())): n
        for r in rows
        for n in r["entities"]
    }
    actual = {}
    for f, n, label in db.execute("select fact_id,entity_norm,entity_label from fact_entities"):
        actual[f, n] = v.open(f"owner-memory:ent:{f}:{n}", label)
    if expected != actual:
        raise ValueError("mismatched_entity_index")
    real = {r[0] for r in db.execute("select id from events")}
    for item in rows:
        if item["id"] in original:
            continue
        evidence = set(item["evidence_event_ids"])
        if not evidence or not evidence <= real:
            raise ValueError("missing_original_event")
        for label in item["entities"]:
            linked = set(item["entity_origins"][label]["evidence_event_ids"])
            if not linked or not linked <= evidence:
                raise ValueError("missing_cited_witness")


def metrics(rows: list[JSON], groups: list[Batch], old: list[JSON], contexts: ContextIndex) -> JSON:
    edges = Counter()
    cited: set[str] = set()
    witnessed: set[str] = set()
    named: set[str] = set()
    labels = {n.lower(): n for n in LABELS}
    pairs = Counter()
    for r in rows:
        edges.update(n.strip().lower() for n in r["entities"])
        present = sorted({labels[n.lower()] for n in r["entities"] if n.lower() in labels})
        for i, a in enumerate(present):
            for b in present[:i]:
                pairs[b, a] += 1
        cited.update(r["evidence_event_ids"])
        if r["entities"]:
            named.update(r["evidence_event_ids"])
        for origin in r.get("entity_origins", {}).values():
            witnessed.update(origin["evidence_event_ids"])
    agy = {e["id"] for b in groups for e in b.events if e["source_client"] in AGY}
    imported = {eid for b in groups if b.mode == "harness" for eid in b.mapping.values()}
    short = set(contexts.followups)
    short_with_task = {
        eid
        for r in rows
        for eid in r["evidence_event_ids"]
        if eid in short and contexts.followups[eid] in r["evidence_event_ids"]
    }
    prev = {n.strip().lower() for r in old for n in r["entities"]}
    prior_cited = {eid for r in old for eid in r["evidence_event_ids"]}
    episodes: dict[str, set[str]] = defaultdict(set)
    for b in groups:
        if b.mode == "harness":
            episodes[b.parent].update(b.mapping.values())
    return {
        "facts": len(rows),
        "prior_entities_retained": len(prev & edges.keys()),
        "prior_cited_retained": len(prior_cited & cited),
        "superseded": sum(r["superseded"] for r in rows),
        "short_turns": len(short),
        "short_cited": len(short & cited),
        "short_witnesses": len(short & witnessed),
        "short_with_task": len(short_with_task),
        "named_facts": sum(bool(r["entities"]) for r in rows),
        "distinct_entities": len(edges),
        "entity_edges": sum(edges.values()),
        "shared_entities": sum(n >= 2 for n in edges.values()),
        "singletons": sum(n == 1 for n in edges.values()),
        "cited_events": len(cited),
        "cited_agy": len(agy & cited),
        "named_cited": len(named),
        "provenance_events": len(witnessed),
        "imported_cited": len(imported & cited),
        "imported_provenance": len(imported & witnessed),
        "imported_episodes_cited": sum(bool(e & cited) for e in episodes.values()),
        "imported_coverage": [len(e & cited) for e in episodes.values()],
        "imported_witnesses": [len(e & witnessed) for e in episodes.values()],
        "imported_sizes": [len(e) for e in episodes.values()],
        "selected_entities": {label: edges[label.lower()] for label in LABELS},
        "cooccurrences": [[a, b, count] for (a, b), count in sorted(pairs.items())],
    }


def quality(additions: list[Proposed], contexts: ContextIndex) -> JSON:
    owners = Counter(owner_support(p) for p in additions)
    return {
        "owner_self": owners["owner_statement"],
        "owner_mentioned_by_user": owners["user_mention"],
        "owner_assistant_only": owners["assistant_only"],
        "cross_conversation": sum(contexts.confirmed_cross(p.evidence) for p in additions),
        "unresolved_group": sum(
            contexts.mixed(p.evidence) and not contexts.confirmed_cross(p.evidence)
            for p in additions
        ),
        "short_without_task": sum(contexts.missing_task(p.evidence) for p in additions),
        "over_five_citations": sum(len(p.evidence) > 5 for p in additions),
        "without_entities": sum(not p.item["entities"] for p in additions),
        "suggested_supersessions": sum(bool(p.item["supersedes_topic"]) for p in additions),
        "new_witnesses": len(
            {
                eid
                for p in additions
                for origin in p.item["entity_origins"].values()
                for eid in origin["evidence_event_ids"]
            }
        ),
    }


def inspector_view(service: MemoryService, limit: int = 220) -> JSON:
    diag = MemoryDiagnostics(service)
    graph = diag.build_constellation_graph(
        max_facts=limit,
        max_events=80,
        max_episodes=40,
        max_notebook=30,
        max_notes=30,
        include_superseded=True,
    )
    kinds = Counter(n["kind"] for n in graph["nodes"])
    owner = [
        n
        for n in graph["nodes"]
        if n["kind"] == "entity" and n["label"].casefold() == "@" + OWNER_LABEL.casefold()
    ]
    if len(owner) > 1:
        raise ValueError("split_owner_hub")
    # The trial contains no session/world data. Limit comparison to fact and entity layers.
    return {
        "facts": kinds["fact"],
        "entities": kinds["entity"],
        "entity_edges": sum(e["kind"] == "has_entity" for e in graph["edges"]),
        "owner_links": owner[0]["meta"]["fact_count"] if owner else 0,
        "new_facts": sum(
            n["kind"] == "fact" and n["id"].startswith("fact:trial_") for n in graph["nodes"]
        ),
    }


def project(
    path: Path,
    folder: Path,
    settings: Settings,
    groups: list[Batch],
    name: str,
    additions: list[Proposed],
    embeddings: dict[str, bytes],
    old: list[JSON],
    contexts: ContextIndex,
) -> JSON:
    if name not in ("baseline", "rebuilt", "supplement"):
        raise ValueError("unknown_variant")
    # The directory must be new and a private sibling of the original snapshot.
    if folder.resolve().parent != path.parent.parent / "results" or folder.is_symlink():
        raise ValueError("outside_experiment")
    target = folder / name
    target.mkdir(mode=0o700, exist_ok=False)
    clone = target / "owner.sqlite3"
    with path.open("rb") as src, clone.open("xb") as dest:
        os.fchmod(dest.fileno(), 0o600)
        shutil.copyfileobj(src, dest, 1024 * 1024)
    cfg = settings.model_copy(
        update={
            "memory_data_dir": target,
            "background_workers_enabled": False,
            "gdrive_export_enabled": False,
            "agy_index_enabled": False,
            "vertex_enabled": False,
            "inspector_enabled": False,
            "local_backup_dir": None,
            "local_export_dir": None,
        }
    )
    service = MemoryService(cfg, embedder=object(), llm_router=object())
    owner = service.owner
    if owner.db_path.resolve() != clone.resolve() or owner.db_path.samefile(path):
        raise ValueError("unsafe_database_target")
    service.initialize()
    if name == "rebuilt":
        _keep_direct_facts(owner)
    report = {}
    if name != "baseline":
        report = backfill_entities(owner, apply=True)
        if backfill_entities(owner)["additional_links"]:
            raise ValueError("non_idempotent_direct_resolution")
    with closing(read_snapshot(path)) as src:
        if name == "baseline":
            report["prior_scan"] = rescan_prior(src, owner, old)
        dates = dict(src.execute("SELECT id,timestamp_utc FROM events"))
        for p in additions:
            row = p.item
            vector = embeddings[key(owner.vault, document(row))]
            # The latest cited turn is the trial's time proxy. Do not fabricate a current change.
            ts = max(dates[i] for i in p.evidence)
            source = (
                ("episode:" + p.batch.parent)
                if p.batch.parent
                else f"trial:active:{p.batch.number}"
            )
            item = owner.record_fact(
                fact_id=p.key,
                source=source,
                topic=row["topic"],
                text=row["text"],
                category=row["category"],
                tags=row["tags"],
                entities=row["entities"],
                entity_origins=row["entity_origins"],
                evidence_event_ids=row["evidence_event_ids"],
                embedding=vector,
                now=ts,
                valid_from=ts,
                dedupe_key="trial:" + p.key,
            )
            if not item["created"] or item["id"] != p.key or item["vector_kind"] != "semantic":
                raise ValueError("bad_materialization")
        with closing(owner._connect(readonly=True)) as db:
            rows = read_facts(db, owner.vault)
            _verify_integrity(db, src, owner.vault, rows, fresh=name == "rebuilt")
            by_id = {r["id"]: r for r in rows}
            blobs = dict(db.execute("SELECT id,vector_blob FROM semantic_facts"))
            for p in additions:
                saved = by_id[p.key]
                if (
                    set(saved["evidence_event_ids"]) != p.evidence
                    or saved["entities"] != p.item["entities"]
                    or saved.get("entity_origins", {}) != p.item["entity_origins"]
                    or any(saved[k] != p.item[k] for k in ("text", "topic", "category"))
                    or open_vector_blob(owner.vault, "owner-memory:v:" + p.key, blobs[p.key])
                    != embeddings[key(owner.vault, document(p.item))]
                ):
                    raise ValueError("saved_fact_differs_from_proposal")
    info = metrics(rows, groups, old, contexts)
    info.update(
        {
            "inspector": inspector_view(service),
            "inspector_400": inspector_view(service, 400),
            "old_links_added": report.get("additional_links", 0),
            "old_scanned": report.get("scanned_active_facts", 0),
            "new_facts": len(additions),
            "new_quality": quality(additions, contexts),
        }
    )
    if name == "baseline":
        info["prior_scan"] = report["prior_scan"]
    service.retriever.invalidate()
    with closing(owner._connect(readonly=False)) as db:
        if db.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise ValueError("busy_clone")
    return info


async def run(root: Path, s: Settings, *, partial: bool, target: str) -> JSON:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", target):
        raise ValueError("invalid_run_name")
    path, digest = snapshot(root)
    if path == s.owner_db_path.resolve() or (root / "results").is_symlink():
        raise ValueError("unsafe_workspace")
    if (root / "results" / target).exists():
        raise ValueError("result_exists")
    vault = Vault(s.effective_encryption_key)
    with closing(read_snapshot(path)) as base:
        groups = batches(base, vault, s)
        contexts = conversations(base, s, vault)
        old = read_facts(base, vault)
        oldvec = {
            f: open_vector_blob(vault, "owner-memory:v:" + f, b)
            for f, b in base.execute("select id,vector_blob from semantic_facts")
        }
    cp = Checkpoints(root, digest, vault)
    rows, report = await collect(groups, cp, s, partial=partial)
    vectors = load_vectors(root / "vectors.enc", vault)
    ready = [p for p in rows if key(vault, document(p.item)) in vectors]
    if not ready or (not partial and len(ready) != len(rows)):
        raise ValueError("missing_vectors")
    all_items = old + [p.item for p in ready]
    all_vecs = [oldvec[f["id"]] for f in old] + [
        vectors[key(vault, document(p.item))] for p in ready
    ]
    near = matching_pairs(all_items, all_vecs)
    report.update(
        {
            "vectors_ready": len(ready),
            "partial": partial,
            "source_facts": len(old),
            "direct_facts": sum(not f["source"].startswith(AUTO) for f in old),
            "all_episodes": len({b.parent for b in groups if b.parent}),
            "all_agy": sum(e["source_client"] in AGY for b in groups for e in b.events),
            "all_imported": sum(len(b.events) for b in groups if b.mode == "harness"),
            "source_turns": len(contexts.groups),
            "context": contexts.stats,
            "ready_quality": quality(ready, contexts),
        }
    )
    data = {}
    choices = {}
    results = root / "results"
    await asyncio.to_thread(results.mkdir, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=results) as temp:
        folder = Path(temp)
        for name in ("baseline", "rebuilt", "supplement"):
            if name == "baseline":
                keep, held = [], {}
            else:
                keep, held = choose(old, ready, near, contexts, conservative=name == "supplement")
                choices[name] = {"kept": [p.key for p in keep], "held": held}
            data[name] = project(path, folder, s, groups, name, keep, vectors, old, contexts)
            data[name]["held"] = dict(Counter(held.values()))
        report["variants"] = data
        atomic_file(folder / "choices.enc", vault.seal("entity-trial:choices:" + digest, choices))
        atomic_file(folder / "metrics.json", json.dumps(report, sort_keys=True, indent=2).encode())
        if digest != snapshot(root)[1]:
            raise ValueError("snapshot_changed")
        await asyncio.to_thread(folder.rename, results / target)
    return report


def main() -> None:
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/trial"))
    parser.add_argument("--partial", action="store_true", help="Pilot, not a complete comparison")
    parser.add_argument("--target", required=True)
    args = parser.parse_args()
    result = asyncio.run(
        run(args.root.resolve(), Settings(), partial=args.partial, target=args.target)
    )
    print(
        json.dumps(
            {
                "turns": result["turns"],
                "partial": result["partial"],
                "ready": result["vectors_ready"],
                "variants": {
                    k: [v["facts"], v["distinct_entities"], v["entity_edges"]]
                    for k, v in result["variants"].items()
                },
            }
        )
    )


if __name__ == "__main__":
    main()
