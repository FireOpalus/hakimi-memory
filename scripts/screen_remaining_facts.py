"""Recheck the blinded AGY supplement against a frozen owner snapshot.

Read-only. Return counts only, never an import plan, IDs, claim text or vectors.
Mount both the historical trial and the review directory read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from hakimi_memory.config import Settings
from scripts.audit_remaining_facts import DOMAIN, evaluate
from scripts.embed_trial_facts import DIM, MODEL
from scripts.prepare_reviewed_facts import PASS, reviewed, screen_approved
from scripts.rebuild_owner_entities import read_snapshot
from scripts.replay_raw_history import open_history

JSON = dict[str, Any]


def select(grades: JSON, hidden: set[str], blocked: set[str]) -> tuple[set[str], JSON]:
    """Count the first reason for holding each item. Hidden aliases were never graded."""
    if not hidden <= grades.keys():
        raise ValueError("unbound_labels")
    held = Counter()
    passed = set()
    for key, verdict in grades.items():
        if verdict.keys() != PASS.keys():
            raise ValueError("incomplete_grade")
        if verdict["ground"] != PASS["ground"]:
            held["unsupported"] += 1
        elif verdict["voice"] != PASS["voice"]:
            held["attribution"] += 1
        elif verdict["labels"] != PASS["labels"] or key in hidden:
            held["unverified_names"] += 1
        elif verdict["value"] != PASS["value"]:
            held["short_lived"] += 1
        else:
            passed.add(key)
    return passed - blocked, dict(
        reviewed=len(grades),
        review_held=dict(held),
        supported=len(passed),
        conflicting=len(passed & blocked),
    )


def frozen(path: Path, s: Settings) -> None:
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_mode & 0o222
        or path.resolve() == s.owner_db_path.resolve()
        or any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal"))
    ):
        raise ValueError("use_frozen_snapshot")


async def assess(root: Path, dest: Path, current: Path, s: Settings) -> JSON:
    frozen(current, s)
    if (s.embedding_model, s.embedding_dim) != (MODEL, DIM):
        raise ValueError("trial_model_mismatch")
    history, digest = open_history(root, s)
    # Recreate each case from the old evidence and authenticate every AGY response.
    report = evaluate(root, dest, history, digest, "verify")
    verified = history.vault.open(DOMAIN + ":grades:" + digest, (dest / "grades.enc").read_bytes())
    facts, first, blocked, prior = reviewed(root, history, digest)
    grades = verified["verdicts"]
    if (
        verified["report"] != report
        or len(grades) + prior["reviewed"] != prior["supplement"]
        or first & grades.keys()
        or not grades.keys() <= facts.keys()
    ):
        raise ValueError("review_scope_changed")
    good, counts = select(grades, set(verified["hidden"]), blocked)
    with closing(read_snapshot(current)) as db:
        if (
            db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("invalid_frozen_copy")
        counts["snapshot"] = {
            table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("events", "semantic_facts", "episodes")
        }
        if good:
            _, _, counts = await screen_approved(
                root, history, digest, db, facts, good, blocked, counts
            )
        else:
            counts.update(held={}, eligible=0, new_events=0, categories={})
        if db.total_changes:
            raise ValueError("unexpected_write")
    if (
        sum(counts["held"].values()) + counts["eligible"] + counts["conflicting"]
        != counts["supported"]
    ):
        raise ValueError("screen_incomplete")
    return counts


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("history", type=Path)
    p.add_argument("review", type=Path)
    p.add_argument("snapshot", type=Path)
    args = p.parse_args()
    result = asyncio.run(assess(args.history, args.review, args.snapshot, Settings()))
    print(json.dumps(result, sort_keys=True))
