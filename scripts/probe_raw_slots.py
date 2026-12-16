"""Exploratory only. Stress-test mixing facts with raw hits on read-only trial copies."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from hakimi_memory.config import Settings
from scripts.benchmark_raw_history import checked_variant, find
from scripts.compare_raw_history import VARIANTS, copy_service, target_dir
from scripts.embed_trial_facts import QUERY, key, load_vectors
from scripts.rebuild_owner_entities import atomic_file, emit
from scripts.replay_raw_history import open_history

JSON = dict[str, Any]


def merge(mixed: list[JSON], raw: list[JSON], reserve: int) -> list[JSON]:
    """Preserve the highest mixed ranks while guaranteeing the first N raw hits."""
    if not 0 <= reserve <= 5 or any(r["layer"] != "events" for r in raw):
        raise ValueError("invalid_reservation")
    included = {("events", r["id"]) for r in raw[:reserve]}
    for r in mixed:
        if len(included) == 5:
            break
        included.add((r["layer"], r["id"]))
    out = []
    for r in mixed + raw[:reserve]:
        k = (r["layer"], r["id"])
        if k in included:
            included.remove(k)
            out.append(r)
    return out


def count_hits(counts: Counter, mixed: list[JSON], items: list[JSON], target: str) -> None:
    base, current = find(mixed, target), find(items, target)
    counts["cases"] += 1
    for metric in ("event", "visible", "cited", "traceable"):
        counts[metric] += int(metric in current)
        counts["gained_" + metric] += int(metric in current and metric not in base)
        counts["lost_" + metric] += int(metric in base and metric not in current)
    kept = {(r["layer"], r["id"]) for r in items}
    for r in mixed:
        if (r["layer"], r["id"]) not in kept:
            counts["dropped_" + r["layer"]] += 1


async def trial(root: Path, target: str, only: list[int] | None) -> JSON:
    settings = Settings()
    h, digest = open_history(root, settings)
    folder = target_dir(root, target)
    m = json.loads((folder / "metrics.json").read_bytes())
    if m["snapshot_sha256"] != digest or m["extraction"]["partial"] != bool(only):
        raise ValueError("invalid_snapshot")
    replayed = {k for b in h.segments if not only or b.number in only for k in b.ids}
    if len(replayed) != m["extraction"]["completed_turns"]:
        raise ValueError("wrong_batch_set")
    name = target + ("-sample" if only else "")
    data = h.vault.open(
        "retrieval-runs:" + digest, (root / "benchmark" / (name + ".enc")).read_bytes()
    )
    vectors = load_vectors(root / "benchmark/vectors.enc", h.vault)
    when = datetime.fromisoformat((root / "captured_at.txt").read_text().strip()).timestamp()
    report = {}
    base_orders = {}
    for version in VARIANTS:
        summary = Counter()
        grouped = {}
        db = checked_variant(folder, version)
        with tempfile.TemporaryDirectory() as work:
            svc = copy_service(db, Path(work) / version, settings)
            svc.agy.refresh()
            snap = svc.retriever._get_snapshot(when)
            for step in ("normal", "raw_index"):
                if step == "raw_index":
                    # Only the RAM-based FTS scratch index on this disposable process is filtered.
                    # Do not change the eligibility, graph, vectors, or source SQLite database.
                    with snap.fts_lock:
                        if snap.fts.execute("PRAGMA database_list").fetchone()[2]:
                            raise ValueError("not_in_memory")
                        snap.fts.execute("SAVEPOINT event_subset")
                        snap.fts.execute("DELETE FROM fts_docs WHERE layer!='events'")
                        if snap.fts.execute("SELECT COUNT(*) FROM fts_docs").fetchone()[0] != len(
                            h.safe
                        ):
                            raise ValueError("incomplete_events_index")
                for i, case in enumerate(data["cases"]):
                    query = case["query"]
                    kwargs = dict(
                        limit=5, query_vector=vectors[key(h.vault, query, QUERY)], now=when
                    )
                    raw = (await svc.retriever.recall(query, layers=["events"], **kwargs))["items"]
                    order = [r["id"] for r in raw]
                    if version == "baseline":
                        base_orders[step, i] = order
                    summary["same_as_baseline_" + step] += int(order == base_orders[step, i])
                    if step == "raw_index":
                        continue
                    mixed = (await svc.retriever.recall(query, **kwargs))["items"]
                    saved = data["results"][version][i]
                    for scope, items in (("mixed", mixed), ("events", raw)):
                        summary[scope + "_order_repeated"] += int(
                            [r["id"] for r in items] == saved[scope + "_order"]
                        )
                        summary[scope + "_hits_repeated"] += int(
                            find(items, case["target"]) == saved[scope]
                        )
                    for n in (0, 1, 2, 3, 4):
                        reserved = merge(mixed, raw, n)
                        group = case["kind"]
                        keys = [group]
                        if case["target"] in replayed:
                            keys.append(group + "/replayed")
                        for key_name in keys:
                            counter = grouped.setdefault(key_name, {}).setdefault(str(n), Counter())
                            count_hits(counter, mixed, reserved, case["target"])
                if svc.retriever._get_snapshot(when) is not snap:
                    raise ValueError("index_replaced")
                emit(event="checked", variant=version, step=step, questions=len(data["cases"]))
            with snap.fts_lock:
                snap.fts.execute("ROLLBACK TO event_subset")
                snap.fts.execute("RELEASE event_subset")
            svc.retriever.invalidate()
            del svc, snap
        report[version] = dict(summary=summary, groups=grouped)
    return report


async def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path("/trial"))
    p.add_argument("--target", default="final")
    p.add_argument("--only", type=int, nargs="+")
    args = p.parse_args()
    root = args.root.resolve()
    output = root / "reviews"
    if output.is_symlink() or not output.is_dir():
        raise ValueError("unsafe_reviews")
    report = await trial(root, args.target, args.only)
    path = output / (args.target + "-slots.json")
    if path.exists():
        raise FileExistsError("result_exists")
    atomic_file(path, json.dumps(report, sort_keys=True, indent=2).encode())


if __name__ == "__main__":
    asyncio.run(main())
