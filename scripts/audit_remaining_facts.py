"""Blind-review the conservative supplement outside the previous sample, via Mac AGY.

The NAS modes run offline with /history read-only and a separate /review directory.
Only the encrypted request queue and authenticated grades persist. On the Mac run
scripts.agy_raw_audit mac with the bridge below as AGY_AUDIT_READER.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
from pathlib import Path

from hakimi_memory.config import Settings
from hakimi_memory.vault import Vault
from scripts.agy_raw_audit import (
    AGY,
    ORIGIN,
    STAGE,
    bridge,
    compact,
    review_input,
    validate_receipt,
)
from scripts.audit_raw_history import (
    FACT_SPEC,
    FACTS,
    check_fact,
    fact_cases,
    load_auto,
    make_claim,
    quality_report,
)
from scripts.benchmark_raw_history import rank
from scripts.compare_raw_history import target_dir
from scripts.neon_exchange import JSON, filename, seal_once, task
from scripts.raw_trial_checks import pack
from scripts.replay_raw_history import History, open_history

DOMAIN = "owner:conservative-review:agy:v1"


def batches_for(cases: JSON, budget: int = 24000) -> list[JSON]:
    """Fit short cases around longer ones without splitting any original evidence."""
    sizes = {k: len(json.dumps(c, ensure_ascii=False)) for k, c in cases.items()}
    bins: list[tuple[int, JSON]] = []
    for k in sorted(cases, key=lambda key: (-sizes[key], rank("supplement:" + key))):
        size = sizes[k]
        for i, (cost, group) in enumerate(bins):
            if len(group) < 4 and cost + size <= budget:
                group[k] = cases[k]
                bins[i] = (cost + size, group)
                break
        else:
            bins.append((size, {k: cases[k]}))
    return [b for _, group in bins for b in pack(group, budget=budget)]


def remaining(root: Path, h: History, digest: str) -> tuple[JSON, JSON]:
    folder = target_dir(root, "final")
    facts, scopes = load_auto(folder, h)
    chosen = h.vault.open("raw-selection:" + digest, (folder / "selection.enc").read_bytes())
    if scopes["supplement"] != set(chosen["accepted"]["supplement"]):
        raise ValueError("selection_changed")
    cases, groups, stats = fact_cases(facts, scopes, h)
    base = root / "reviews" / STAGE
    prior = h.vault.open(STAGE + ":" + digest, base.with_suffix(".enc").read_bytes())
    if prior["groups"] != groups or prior["verdicts"].keys() != cases.keys():
        raise ValueError("previous_sample_changed")
    grades = {k: check_fact(prior["verdicts"][k], c) for k, c in cases.items()}
    if quality_report(groups, stats, grades) != json.loads(base.with_suffix(".json").read_bytes()):
        raise ValueError("previous_report_changed")
    missing = scopes["supplement"] - grades.keys()
    return {k: make_claim(facts[k], h) for k in sorted(missing)}, facts


def make_queue(cases: JSON, digest: str, secrets: list[str]) -> JSON:
    tasks = []
    ids = []
    for i, batch in enumerate(batches_for(cases)):
        values = {"cases": list(batch.values())}
        job = task(STAGE, i, 0, FACTS, compact(values), FACT_SPEC)
        if review_input(job, secrets) != values:
            raise ValueError("invalid_review_input")
        tasks.append(job)
        ids.append(list(batch))
    flat = [fid for rows in ids for fid in rows]
    if len(flat) != len(cases) or set(flat) != cases.keys() or not tasks:
        raise ValueError("incomplete_review_queue")
    return dict(model=AGY, snapshot=digest, tasks=tasks, ids=ids)


def checked_dir(dest: Path) -> Path:
    folder = dest / "reviews/agy"
    if any(not d.is_dir() or d.is_symlink() for d in (dest, folder.parent, folder)):
        raise ValueError("unsafe_output")
    if (dest / "vertex").exists():
        raise ValueError("mixed_backend")
    return folder


def load_queue(dest: Path, v: Vault) -> JSON:
    checked_dir(dest)
    path = dest / "queue.enc"
    if path.is_symlink():
        raise ValueError("unsafe_queue")
    result = v.open(DOMAIN + ":queue", path.read_bytes())
    if result["model"] != AGY or any(
        j["batch"] != i or j["stage"] != STAGE or j["part"] != 0
        for i, j in enumerate(result["tasks"])
    ):
        raise ValueError("changed_queue")
    return result


def exchange(dest: Path, v: Vault, secrets: list[str], message: JSON) -> JSON:
    q = load_queue(dest, v)
    if message["action"] == "pending" and not 0 <= message["take"] <= 500:
        raise ValueError("invalid_count")
    if message["action"] == "pending" and (dest / "pause").exists():
        raise ValueError("queue_paused")
    result = bridge(dest, v, DOMAIN + q["snapshot"], q["tasks"], secrets, message)
    # A drain must never discard an in-flight judgment. Acknowledge the verified
    # receipt before asking the Mac to stop picking up new work from its local list.
    if message["action"] == "store" and (dest / "pause").exists():
        return {**result, "paused": True}
    return result


def collect(
    dest: Path, v: Vault, queue: JSON, cases: JSON, secrets: list[str]
) -> tuple[JSON, JSON]:
    folder = checked_dir(dest)
    if queue != load_queue(dest, v):
        raise ValueError("regenerated_queue_differs")
    if {f.name for f in folder.glob("*.enc")} != {filename(t) for t in queue["tasks"]}:
        raise ValueError("incomplete_receipts")
    grades: JSON = {}
    usage = Counter()
    for ids, job in zip(queue["ids"], queue["tasks"], strict=True):
        context = v.digest(ORIGIN, DOMAIN + queue["snapshot"], job)
        path = folder / filename(job)
        if path.is_symlink():
            raise ValueError("unsafe_receipt")
        receipt = v.open(context, path.read_bytes())
        result = validate_receipt(job, receipt, secrets)
        usage.update(receipt["usage"])
        for i, (k, verdict) in enumerate(zip(ids, result["results"], strict=True)):
            if k in grades or verdict["case"] != f"C{i + 1}":
                raise ValueError("invalid_grade_binding")
            grades[k] = check_fact(verdict, cases[k])
    if grades.keys() != cases.keys():
        raise ValueError("unknown_or_missing_fact")
    return grades, dict(usage)


def evaluate(root: Path, dest: Path, h: History, digest: str, mode: str) -> JSON:
    cases, facts = remaining(root, h, digest)
    v = h.vault
    secrets = h.s.configured_secrets()
    queue = make_queue(cases, digest, secrets)
    folder = checked_dir(dest)
    path = dest / "queue.enc"
    partial = {k for k, c in cases.items() if c["names"] != facts[k]["entities"]}
    info = dict(
        model=AGY,
        proposed=len(cases),
        batches=len(queue["tasks"]),
        partial_label_visibility=len(partial),
    )
    if mode == "prepare":
        if not path.exists() and not path.is_symlink():
            if any(folder.iterdir()):
                raise ValueError("receipts_without_queue")
            seal_once(path, v.seal(DOMAIN + ":queue", queue))
        if queue != load_queue(dest, v):
            raise ValueError("queue_changed")
        return info
    grades, usage = collect(dest, v, queue, cases, secrets)
    groups = {"pending_sample": sorted(cases)}
    for k in sorted(cases):
        groups.setdefault(facts[k]["category"], []).append(k)
    report = quality_report(groups, {n: {"sampled": len(g)} for n, g in groups.items()}, grades)
    report.update(info, usage=usage)
    result = dict(
        snapshot=digest, model=AGY, verdicts=grades, hidden=sorted(partial), report=report
    )
    sealed = dest / "grades.enc"
    context = DOMAIN + ":grades:" + digest
    if mode == "collect" and not sealed.exists() and not sealed.is_symlink():
        seal_once(sealed, v.seal(context, result))
    if sealed.is_symlink() or v.open(context, sealed.read_bytes()) != result:
        raise ValueError("changed_grade_report")
    return report


def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "bridge", "status", "collect", "verify"))
    args = parser.parse_args()
    s = Settings()
    v = Vault(s.effective_encryption_key)
    root = Path("/history")
    dest = Path("/review")
    if args.mode == "bridge":
        print(compact(exchange(dest, v, s.configured_secrets(), json.load(sys.stdin))))
    elif args.mode == "status":
        queue = load_queue(dest, v)
        folder = checked_dir(dest)
        done = [i for i, j in enumerate(queue["tasks"]) if (folder / filename(j)).is_file()]
        print(
            compact(
                dict(
                    batches=len(queue["tasks"]),
                    saved=len(done),
                    total=sum(map(len, queue["ids"])),
                    received=sum(len(queue["ids"][i]) for i in done),
                )
            )
        )
    else:
        h, digest = open_history(root, s)
        print(compact(evaluate(root, dest, h, digest, args.mode)))


if __name__ == "__main__":
    main()
