"""Offline coverage and evidence checks for a complete or explicitly scoped trial.

All identities, original texts and per-question outcomes stay in the encrypted trial.
Lexical warnings are review indicators only. They cannot establish factual accuracy.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from hakimi_memory.config import Settings
from scripts.assess_entity_rebuild import read_facts
from scripts.benchmark_raw_history import ancestors, checked_variant, measure
from scripts.compare_raw_history import AUTO, VARIANTS, collect, target_dir
from scripts.rebuild_owner_entities import atomic_file, emit, read_snapshot
from scripts.replay_raw_history import History, open_history

JSON = dict[str, Any]
# Skip version fragments, identifiers, file paths and isolated small counts.
NUMBERS = re.compile(r"(?<![A-Za-z0-9_./])(?:\d{2,}|\d+\.\d+)(?![A-Za-z0-9_./])")
REDACTIONS = re.compile(r"\*{4,}|\[已遮盖\]|\[凭证已隐去\]")


def quantities(text: str) -> set[str]:
    return set(NUMBERS.findall(unicodedata.normalize("NFKC", text)))


def evidence_screen(facts: list[JSON], h: History, replayed: set[str]) -> JSON:
    """Screen active automatic rows only. Match numbers to the actual cited dialogue."""
    counts = Counter()
    for fact in facts:
        if fact["superseded"] or not fact["source"].startswith(AUTO):
            continue
        refs = set(fact["evidence_event_ids"])
        if not refs or not refs <= h.safe.keys():
            raise ValueError("missing_source")
        counts["auto"] += 1
        counts["all_refs_replayed"] += int(refs <= replayed)
        counts["any_ref_replayed"] += int(bool(refs & replayed))
        claim = fact["text"]
        counts["masked_text"] += int(bool(REDACTIONS.search(claim)))
        values = quantities(claim)
        if values:
            seen = set()
            for eid in refs:
                for content in h.safe[eid]["dialogue"].values():
                    seen.update(quantities(content))
            counts["with_numbers"] += 1
            missing = values - seen
            if missing:
                counts["unmatched_number"] += 1
                dates = {
                    n for eid in refs for n in re.findall(r"\d+", h.safe[eid]["timestamp_utc"][:10])
                }
                # IDs, punctuation and units can defeat the strict token boundaries.
                # Substrings are an ambiguity bucket, never proof that a value is correct.
                texts = [v for eid in refs for v in h.safe[eid]["dialogue"].values()]
                if missing <= dates:
                    counts["date_possible"] += 1
                elif all(any(v in text for text in texts) for v in missing - dates):
                    counts["substring_only"] += 1
                else:
                    counts["number_to_review"] += 1
            if refs <= replayed:
                counts["covered_with_numbers"] += 1
                counts["covered_unmatched_number"] += int(bool(values - seen))
    return dict(counts)


def split_recall(data: JSON, replayed: set[str], events: set[str]) -> JSON:
    cases, results = data["cases"], data["results"]
    if (
        set(results) != set(VARIANTS)
        or any(len(r) != len(cases) for r in results.values())
        or any(c["target"] not in events for c in cases)
        or not replayed <= events
    ):
        raise ValueError("invalid_coverage_inputs")
    totals = {}
    for name, population in (("replayed", replayed), ("pending", events - replayed)):
        take = [i for i, case in enumerate(cases) if case["target"] in population]
        totals[name] = measure(
            {v: [rows[i] for i in take] for v, rows in results.items()},
            [cases[i] for i in take],
        )
    return totals


async def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path("/trial"))
    p.add_argument("--target", default="final")
    p.add_argument("--only", type=int, nargs="+")
    args = p.parse_args()
    root = args.root.resolve()
    path = target_dir(root, args.target)
    bench = root / "benchmark"
    dest = root / "reviews"
    if not dest.is_dir() or any(d.is_symlink() for d in (path, bench, dest)):
        raise ValueError("unsafe_directories")
    h, digest = open_history(root, Settings())
    m = json.loads((path / "metrics.json").read_bytes())
    if m["snapshot_sha256"] != digest or m["extraction"]["partial"] != bool(args.only):
        raise ValueError("different_population")
    proposals, stats = await collect(h, root, digest, only=args.only)
    replayed = {
        i for part in h.segments if not args.only or part.number in args.only for i in part.ids
    }
    if stats != {k: v for k, v in m["extraction"].items() if k != "partial"} or stats[
        "completed_turns"
    ] != len(replayed):
        raise ValueError("replay_changed")
    chosen = h.vault.open("raw-selection:" + digest, (path / "selection.enc").read_bytes())
    ids = {p.key for p in proposals}
    if ids != set(chosen["accepted"]["rebuilt"]):
        raise ValueError("different_selection")
    for name in ("dedup", "supplement"):
        kept, blocked = set(chosen["accepted"][name]), set(chosen["held"][name])
        if kept & blocked or kept | blocked != ids:
            raise ValueError("selection_gap")
    risk = {}
    new_risk = {}
    for name in VARIANTS:
        with closing(read_snapshot(checked_variant(path, name))) as db:
            rows = read_facts(db, h.vault)
        if {r["id"] for r in rows} & ids != set(chosen["accepted"][name]):
            raise ValueError("projection_drift")
        risk[name] = evidence_screen(rows, h, replayed)
        new_risk[name] = evidence_screen([r for r in rows if r["id"] in ids], h, replayed)
    name = args.target + ("-sample" if args.only else "")
    data = h.vault.open("retrieval-runs:" + digest, (bench / (name + ".enc")).read_bytes())
    fixed = h.vault.open("origin-probes:" + digest, (bench / "plan.enc").read_bytes())
    if (
        fixed != ancestors(root, h)
        or [c for c in data["cases"] if c["kind"] != "rewrite"] != fixed
        or measure(data["results"], data["cases"])
        != json.loads((bench / (name + ".json")).read_bytes())
    ):
        raise ValueError("different_benchmark")
    report = dict(
        replayed=len(replayed),
        pending=len(h.safe) - len(replayed),
        extra_context=len({i for proposal in proposals for i in proposal.evidence} - replayed),
        screened=risk,
        additions=new_risk,
        recall=split_recall(data, replayed, set(h.safe)),
    )
    output = dest / (args.target + "-coverage.json")
    blob = json.dumps(report, sort_keys=True, indent=2).encode()
    if output.exists() and output.read_bytes() != blob:
        raise ValueError("coverage_changed")
    if not output.exists():
        atomic_file(output, blob)
    emit(
        event="verified", turns=len(replayed), proposals=len(proposals), queries=len(data["cases"])
    )


if __name__ == "__main__":
    asyncio.run(main())
