"""Offline cross-check of stage effects and answer retention under raw-turn reservations.

Only count answers actually judged in a variant's separate top-three fact results.
An ungraded result in a mixed list is unknown. A visible excerpt may be truncated.
Neither is a substitute for an independent end-to-end answer evaluation.
"""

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
from scripts.audit_raw_history import (
    answer_cases,
    fact_cases,
    load_auto,
    paired_report,
    quality_report,
)
from scripts.benchmark_raw_history import checked_variant, find
from scripts.compare_raw_history import VARIANTS, copy_service, target_dir
from scripts.embed_trial_facts import QUERY, key, load_vectors
from scripts.probe_raw_slots import count_hits, merge
from scripts.rebuild_owner_entities import atomic_file, emit
from scripts.replay_raw_history import History, open_history

JSON = dict[str, Any]


def stage_maps(root: Path, h: History):
    """Split on the actual origin of each batch, never on the wording of a claim."""
    events, sources, stages = {}, {}, {}
    for name, folder in (("hermes", root / "checkpoints"), ("vertex", root / "vertex/replay/out")):
        parts = Counter(int(p.name.split(".")[0]) for p in folder.glob("*.enc"))
        if parts.keys() & stages.keys():
            raise ValueError("mixed_stage_batch")
        stages.update(dict.fromkeys(parts, name))
    if set(stages) != {b.number for b in h.segments}:
        raise ValueError("stage_mismatch")
    for b in h.segments:
        events.update(dict.fromkeys(b.ids, stages[b.number]))
        sources["events:" + b.batch_id] = stages[b.number]
    if len(sources) != len(h.segments) or len(events) != len(h.safe):
        raise ValueError("stage_collision")
    return events, sources


def count_answers(
    counts: Counter,
    mixed: list[JSON],
    items: list[JSON],
    target: str,
    judged: set[str],
) -> None:
    """Measure the survival of known answers, independently from provenance."""

    def contains(rows):
        return any(r["layer"] == "facts" and r["id"] in judged for r in rows)

    before, after = contains(mixed), contains(items)
    count_hits(counts, mixed, items, target)
    counts["full_available"] += int(bool(judged))
    counts["full_kept"] += int(after)
    counts["lost_full"] += int(before and not after)
    counts["visible_and_full"] += int(after and "visible" in find(items, target))


async def score(root: Path) -> JSON:
    folder = target_dir(root, "final")
    bench, dest = root / "benchmark", root / "reviews"
    if any(not d.is_dir() or d.is_symlink() for d in (bench, dest, folder)):
        raise ValueError("unsafe_trial_directories")
    h, digest = open_history(root, Settings())
    m = json.loads((folder / "metrics.json").read_bytes())
    if m["snapshot_sha256"] != digest or m["extraction"]["partial"]:
        raise ValueError("incomplete_trial")
    event_stage, source_stage = stage_maps(root, h)
    facts, pools = load_auto(folder, h)
    data = h.vault.open("retrieval-runs:" + digest, (bench / "final.enc").read_bytes())
    _, samples, stats = fact_cases(facts, pools, h)
    _, versions, _ = answer_cases(data, facts, h)

    def checked(stage, groups, aggregate):
        path = dest / ("final-" + stage)
        audit = h.vault.open(path.name + ":" + digest, path.with_suffix(".enc").read_bytes())
        report = json.loads(path.with_suffix(".json").read_bytes())
        if audit["groups"] != groups or aggregate(audit["verdicts"]) != report:
            raise ValueError("review_mismatch")
        return audit["verdicts"], report

    grades, _ = checked("facts", samples, lambda x: quality_report(samples, stats, x))
    answers, report = checked("answers", versions, lambda x: paired_report(versions, x, data))
    valid = {int(k) for k, v in answers.items() if v["valid"]}
    if not valid:
        raise ValueError("empty_valid_set")
    by_stage = {}
    for stage in sorted(set(event_stage.values())):
        take = {k for k in pools["rebuilt"] if source_stage[facts[k]["source"]] == stage}
        subset = {v: [k for k in samples[v] if k in take] for v in VARIANTS[1:]}
        review = {
            v: {"eligible": len(take & pools[v]), "sampled": len(ids)} for v, ids in subset.items()
        }
        by_stage[stage] = dict(
            turns=sum(v == stage for v in event_stage.values()),
            batches=sum(v == stage for v in source_stage.values()),
            quality=quality_report(subset, review, grades)["groups"],
        )
    vectors = load_vectors(bench / "vectors.enc", h.vault)
    when = datetime.fromisoformat((root / "captured_at.txt").read_text().strip()).timestamp()
    scores = {}
    for name in VARIANTS:
        db = checked_variant(folder, name)
        groups = {}
        with tempfile.TemporaryDirectory() as tmp:
            svc = copy_service(db, Path(tmp) / name, h.s)
            svc.agy.refresh()
            for i in sorted(valid):
                case = data["cases"][i]
                query, target = case["query"], case["target"]
                saved = data["results"][name][i]
                known = {
                    fid
                    for fid, label in zip(saved["candidates"], versions[str(i)][name], strict=True)
                    if label in answers[str(i)]["full"]
                }
                kwargs = dict(limit=5, query_vector=vectors[key(h.vault, query, QUERY)], now=when)
                mixed = (await svc.retriever.recall(query, **kwargs))["items"]
                raw = (await svc.retriever.recall(query, layers=["events"], **kwargs))["items"]
                for scope, hits in (("events", raw), ("mixed", mixed)):
                    if [r["id"] for r in hits] != saved[scope + "_order"] or find(
                        hits, target
                    ) != saved[scope]:
                        raise ValueError("ranking_drift")
                for n in range(5):
                    items = merge(mixed, raw, n)
                    for group in ("all", event_stage[target]):
                        counts = groups.setdefault(group, {}).setdefault(str(n), Counter())
                        count_answers(counts, mixed, items, target, known)
            svc.retriever.invalidate()
            del svc
        base = groups["all"]["0"]
        comparison = report["valid_retrieval"]["rewrite"][name]
        if (
            base["cases"] != report["valid"]
            or base["full_available"] != report["variants"][name]["sufficient"]
            or any(base[k] != comparison["mixed_" + k]["r5"] for k in ("visible", "cited"))
        ):
            raise ValueError("inconsistent_paired_scores")
        scores[name] = groups
        emit(event="checked", variant=name, questions=len(valid))
    return dict(stages=by_stage, validated_slots=scores)


async def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path("/trial"))
    root = p.parse_args().root.resolve()
    result = await score(root)
    path = root / "reviews/final-routes.json"
    blob = json.dumps(result, indent=2, sort_keys=True).encode()
    if path.is_symlink() or path.exists() and path.read_bytes() != blob:
        raise ValueError("different_result")
    if not path.exists():
        atomic_file(path, blob)


if __name__ == "__main__":
    asyncio.run(main())
