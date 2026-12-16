"""Prepare a sealed, add-only Zone 2 plan from verified blind reviews.

Replay only cached checkpoints, compare against a fresh read-only SQLite backup,
and materialize new rows via OwnerStore on a disposable copy. No live writes.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from hakimi_memory.config import Settings
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import open_vector_blob
from scripts.apply_reviewed_facts import CONTEXT, checked_plan, guard, selected
from scripts.assess_entity_rebuild import (
    Proposed,
    choose,
    conversations,
    matching_pairs,
    normalized,
    read_facts,
)
from scripts.audit_raw_history import (
    answer_cases,
    check_answers,
    check_fact,
    fact_cases,
    load_auto,
    paired_report,
    quality_report,
)
from scripts.compare_raw_history import collect, copy_service, relation, target_dir
from scripts.embed_trial_facts import DIM, MODEL, document, key, load_vectors
from scripts.rebuild_owner_entities import atomic_file, read_snapshot
from scripts.replay_raw_history import History, open_history, shield
from scripts.score_raw_coverage import REDACTIONS, quantities

JSON = dict[str, Any]
PASS = {"ground": "full", "voice": "ok", "labels": "all", "value": "lasting"}
FIELDS = ("source", "topic", "text", "tags", "category", "entities", "entity_origins")


def reviewed(root: Path, h: History, digest: str) -> tuple[JSON, set[str], set[str], JSON]:
    folder = target_dir(root, "final")
    metrics = json.loads((folder / "metrics.json").read_bytes())
    if metrics["snapshot_sha256"] != digest or metrics["extraction"]["partial"]:
        raise ValueError("incomplete_replay")
    facts, scopes = load_auto(folder, h)
    picked = h.vault.open("raw-selection:" + digest, (folder / "selection.enc").read_bytes())
    supplement = scopes["supplement"]
    if not supplement or supplement != set(picked["accepted"]["supplement"]):
        raise ValueError("selection_mismatch")
    data = h.vault.open("retrieval-runs:" + digest, (root / "benchmark/final.enc").read_bytes())
    cases, samples, stats = fact_cases(facts, scopes, h)
    questions, groups, _ = answer_cases(data, facts, h)

    def verify(stage, labels, requests, validate, aggregate):
        name = "final-" + stage
        path = root / "reviews" / name
        review = h.vault.open(name + ":" + digest, path.with_suffix(".enc").read_bytes())
        if review["groups"] != labels or review["verdicts"].keys() != requests.keys():
            raise ValueError("unmatched_reviews")
        grades = {k: validate(review["verdicts"][k], case) for k, case in requests.items()}
        if aggregate(grades) != json.loads(path.with_suffix(".json").read_bytes()):
            raise ValueError("changed_review")
        return grades

    grades = verify(
        "facts", samples, cases, check_fact, lambda r: quality_report(samples, stats, r)
    )
    answers = verify(
        "answers", groups, questions, check_answers, lambda r: paired_report(groups, r, data)
    )
    blocked = set()
    for i, result in answers.items():
        for name, labels in groups[i].items():
            ids = data["results"][name][int(i)]["candidates"]
            blocked.update(
                k for k, label in zip(ids, labels, strict=True) if label in result["conflict"]
            )
    good = {
        k
        for k in supplement & grades.keys()
        if grades[k] == PASS and cases[k]["names"] == facts[k]["entities"]
    }
    counts = dict(
        supplement=len(supplement),
        reviewed=len(supplement & grades.keys()),
        supported=len(good),
        conflicting=len(good & blocked),
    )
    return facts, good - blocked, blocked, counts


def screen(
    p: Proposed,
    h: History,
    live: History,
    amended: set[str],
    old_topics: set[str],
    covered: set[str],
) -> str | None:
    refs = p.evidence
    row = p.item
    if not refs or refs & amended or refs & covered:
        return "covered_or_amended"
    if relation(refs, live) != "one_run" or any(
        live.sessions[e] != h.sessions.get(e)
        or live.safe[e] != h.safe[e]
        or live.safe[e]["archive_state"] != "archived"
        for e in refs
    ):
        return "evidence_changed"
    if normalized(row["topic"]) in old_topics or row.get("supersedes_topic"):
        return "existing_topic_or_change"
    if any(
        not origin["evidence_event_ids"] or not set(origin["evidence_event_ids"]) <= refs
        for origin in row["entity_origins"].values()
    ):
        return "unsupported_label"
    doc = document(row)
    secrets = live.s.configured_secrets()
    if shield(doc, secrets) != doc or REDACTIONS.search(doc):
        return "sensitive"
    # Require literal support for quantities. A timestamp can support its actual date.
    texts = [part for e in refs for part in live.safe[e]["dialogue"].values()]
    values = set().union(*(quantities(t) for t in texts))
    dates = [live.safe[e]["timestamp_utc"][:10] for e in refs]
    claim = row["topic"] + " " + row["text"]
    for date in dates:
        if date in claim:
            claim = claim.replace(date, " ")
    if quantities(claim) - values:
        return "check_number"
    return None


async def accepted(root: Path, h: History, digest: str, db: sqlite3.Connection) -> tuple:
    return await screen_approved(root, h, digest, db, *reviewed(root, h, digest))


async def screen_approved(
    root: Path,
    h: History,
    digest: str,
    db: sqlite3.Connection,
    facts: JSON,
    good: set[str],
    blocked: set[str],
    report: JSON,
) -> tuple:
    """Apply the same evidence and duplicate checks to an already verified selection."""
    if good & blocked or not good <= facts.keys():
        raise ValueError("invalid_review_set")
    if not good or not all(re.fullmatch(r"trial_\d+_\d+", k) for k in good):
        raise ValueError("no_reviewed_facts")
    # No provider is configured by collect(). Missing checkpoints abort the replay.
    rows, _ = await collect(h, root, digest, only=sorted({int(k.split("_")[1]) for k in good}))
    proposals = [p for p in rows if p.key in good]
    if {p.key for p in proposals} != good:
        raise ValueError("missing_approved_checkpoint")
    old = read_facts(db, h.vault)
    covered = {e for f in old for e in f["evidence_event_ids"]}
    topics = {normalized(f["topic"]) for f in old}
    amended = {r[0] for r in db.execute("SELECT event_id FROM event_amendments")}
    live = History(db, h.s, h.vault)
    contexts = conversations(db, h.s, h.vault)
    held = Counter()
    candidates = []
    for p in proposals:
        prior = facts[p.key]
        if any(p.item[k] != prior[k] for k in FIELDS) or p.evidence != set(
            prior["evidence_event_ids"]
        ):
            raise ValueError("changed_claim")
        reason = screen(p, h, live, amended, topics, covered)
        if reason:
            held[reason] += 1
        else:
            candidates.append(p)

    saved = {
        fid: open_vector_blob(h.vault, "owner-memory:v:" + fid, blob)
        for fid, blob in db.execute("SELECT id,vector_blob FROM semantic_facts")
    }
    cache = load_vectors(root / "embeddings/vectors.enc", h.vault)
    vectors = {p.key: cache[key(h.vault, document(p.item))] for p in candidates}
    # Always include superseded and manual facts in overlap checks, along with
    # rejected answer candidates even if they were absent from the live store.
    previous = {f["id"] for f in old}
    rejected = [facts[k] for k in sorted(blocked - previous) if k.startswith("trial_")]
    rejected_vecs = [
        cache[key(h.vault, shield(document(f), h.s.configured_secrets()))] for f in rejected
    ]
    overlap = matching_pairs(
        rejected + [p.item for p in candidates],
        rejected_vecs + [vectors[p.key] for p in candidates],
    )
    veto = set(range(len(rejected)))
    clean = [p for i, p in enumerate(candidates, len(rejected)) if not overlap.get(i, set()) & veto]
    if len(clean) < len(candidates):
        held["near_conflict"] = len(candidates) - len(clean)
    near = matching_pairs(
        old + [p.item for p in clean],
        [saved[f["id"]] for f in old] + [vectors[p.key] for p in clean],
    )
    chosen, reasons = choose(old, clean, near, contexts, conservative=True)
    held.update(reasons.values())
    if len(chosen) + sum(held.values()) != len(good):
        raise ValueError("incomplete_screen")
    report.update(
        held=dict(held),
        eligible=len(chosen),
        new_events=len({e for p in chosen for e in p.evidence}),
        categories=dict(Counter(p.item["category"] for p in chosen)),
    )
    return chosen, vectors, report


def materialize(
    owner: OwnerStore,
    h: History,
    proposals: list[Proposed],
    vectors: dict[str, bytes],
    original: str,
) -> JSON:
    """Let the production writer seal each row under its final ID on the clone only."""
    ids = []
    with closing(owner._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not proposals or guard(db, set()) != original:
            raise ValueError("unexpected_copy_or_empty_batch")
        for p in proposals:
            row = p.item
            fid = "om_" + owner.vault.digest(CONTEXT, row["dedupe_key"])[:20]
            when = max(h.safe[e]["timestamp_epoch"] for e in p.evidence)
            dk = owner.vault.digest("owner-memory-dedupe", row["dedupe_key"][:128])
            if (
                row.get("supersedes_topic")
                or db.execute(
                    "SELECT 1 FROM semantic_facts WHERE id=? OR dedupe_key=?", (fid, dk)
                ).fetchone()
            ):
                raise ValueError("write_collision")
            result = owner.record_fact(
                **{k: row[k] for k in FIELDS},
                dedupe_key=row["dedupe_key"],
                evidence_event_ids=row["evidence_event_ids"],
                embedding=vectors[p.key],
                now=when,
                valid_from=when,
                fact_id=fid,
                _transaction=db,
            )
            if result["id"] != fid or not result["created"] or result["superseded_ids"]:
                raise ValueError("unexpected_update")
            saved, vec = owner._decode_fact_row(
                db,
                db.execute("SELECT * FROM semantic_facts WHERE id=?", (fid,)).fetchone(),
                ts=when,
            )
            if (
                not saved["is_active"]
                or vec != vectors[p.key]
                or any(saved[k] != row[k] for k in FIELDS)
                or set(saved["evidence_event_ids"]) != p.evidence
            ):
                raise ValueError("unexpected_saved_value")
            ids.append(fid)
        if guard(db, set(ids)) != original:
            raise ValueError("existing_graph_mutated")
        groups = [ids[:5]] + [ids[i : i + 20] for i in range(5, len(ids), 20)]
        return dict(
            guard=original,
            embedding=[owner.s.embedding_model, owner.s.embedding_dim],
            batches=[selected(db, group) for group in groups],
        )


def check_paths(current: Path, dest: Path, s: Settings) -> None:
    if (
        current.is_symlink()
        or current.stat().st_mode & 0o222
        or current.resolve() == s.owner_db_path.resolve()
        or Path(str(current) + "-wal").exists()
        or dest.exists()
        or dest.is_symlink()
    ):
        raise ValueError("use_frozen_copy_and_new_destination")


async def prepare(root: Path, current: Path, dest: Path, s: Settings) -> JSON:
    if (s.embedding_model, s.embedding_dim) != (MODEL, DIM):
        raise ValueError("trial_model_mismatch")
    check_paths(current, dest, s)
    h, digest = open_history(root, s)
    with closing(read_snapshot(current)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("invalid_snapshot")
        original = guard(db, set())
        chosen, vectors, report = await accepted(root, h, digest, db)
    with tempfile.TemporaryDirectory() as work:
        owner = copy_service(current, Path(work) / "staged", s).owner
        plan = materialize(owner, h, chosen, vectors, original)
        payload = h.vault.seal(CONTEXT, plan)
        sha = hashlib.sha256(payload).hexdigest()
        checked_plan(owner, payload, sha)
    atomic_file(dest, payload)
    report.update(sha256=sha, batches=[len(b["semantic_facts"]) for b in plan["batches"]])
    return report


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(prepare(args.history, args.snapshot, args.output, Settings())),
            sort_keys=True,
        )
    )
