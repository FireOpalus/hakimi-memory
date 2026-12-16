"""Offline recovery of a multi-case audit that exhausted its output budget.

Give each independent case a separate request. Keep the parent queue, model,
prompt, grade schema and candidate aliases fixed. Preserve the component
receipts and require an exact recomputation of any assembled checkpoint.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from collections import Counter
from pathlib import Path

from hakimi_memory.config import Settings
from hakimi_memory.vault import Vault
from scripts.neon_exchange import (
    JSON,
    LEVEL,
    MODEL,
    ROUTE,
    filename,
    read_reply,
    seal_once,
    task,
    write_tasks,
)
from scripts.rebuild_owner_entities import emit, snapshot
from scripts.vertex_raw_history import canonical, inputs


def split(item: JSON, secrets: list[str]) -> list[JSON]:
    stage = item["stage"]
    if stage not in {"final-facts", "final-answers"} or item["part"] != 0:
        raise ValueError("only_audit_batches")
    original = inputs(item, secrets)
    cases = original["cases"]
    if len(cases) < 2 or set(original) != {"cases"}:
        raise ValueError("cannot_split")
    jobs = []
    for index, case in enumerate(cases, 1):
        payload = {"cases": [dict(case, case="C1")]}
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        job = task(stage, item["batch"], index, item["system"], text, item["schema"])
        if inputs(job, secrets) != payload:
            raise ValueError("case_changed")
        jobs.append(job)
    return jobs


def checked_dir(root: Path, *names: str) -> Path:
    for name in names:
        root = root / name
        if root.is_symlink() or not root.is_dir():
            raise ValueError("unsafe_exchange_folder")
    return root


def recover(root: Path, v: Vault, digest: str, item: JSON, secrets: list[str], mode: str) -> int:
    parts = split(item, secrets)
    stage = item["stage"]
    out = checked_dir(root, "vertex", stage, "out")
    dest = out / filename(item)
    folder = checked_dir(root, "review-parts", f"{item['batch']:05d}")
    sub = checked_dir(folder, "vertex", stage)
    replies = checked_dir(sub, "out")
    if dest.is_symlink() or (sub / "requests.enc").is_symlink():
        raise ValueError("unsafe_checkpoint")
    if mode == "prepare":
        if dest.exists():
            raise FileExistsError("already_complete")
        write_tasks(folder, v, digest, stage, parts, secrets)
        return len(parts)
    if mode not in ("collect", "verify"):
        raise ValueError("invalid_mode")
    sealed = v.open(ROUTE + ":queue:" + stage, (sub / "requests.enc").read_bytes())
    if sealed != dict(snapshot=digest, tasks=parts):
        raise ValueError("different_cases")
    if {p.name for p in replies.glob("*.enc")} != {filename(j) for j in parts}:
        raise ValueError("incomplete_split")
    rows = []
    usage = Counter()
    receipts = {}
    for job in parts:
        result = read_reply(replies, v, digest, job)
        if result is None or result != canonical(stage, inputs(job, secrets), result, secrets):
            raise ValueError("invalid_part")
        (row,) = result["results"]
        rows.append(dict(row, case=f"C{job['part']}"))
        blob = (replies / filename(job)).read_bytes()
        data = v.open(v.digest(ROUTE, digest, job), blob)
        counts = data["usage"]
        if (
            data["result"] != result
            or set(counts) != {"prompt", "cached", "output", "thoughts", "total"}
            or any(type(n) is not int or n < 0 for n in counts.values())
        ):
            raise ValueError("invalid_part_receipt")
        receipts[filename(job)] = hashlib.sha256(blob).hexdigest()
        usage.update(counts)
    combined = canonical(stage, inputs(item, secrets), {"results": rows}, secrets)
    data = dict(
        backend="vertex",
        model=MODEL,
        level=LEVEL,
        result=combined,
        usage=dict(usage),
        assembled_from=receipts,
    )
    context = v.digest(ROUTE, digest, item)
    if mode == "collect" and not dest.exists():
        seal_once(dest, v.seal(context, data))
    if v.open(context, dest.read_bytes()) != data or read_reply(out, v, digest, item) != combined:
        raise ValueError("different_parent")
    return len(parts)


def main() -> None:
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=("final-facts", "final-answers"))
    p.add_argument("batch", type=int)
    p.add_argument("mode", choices=("prepare", "collect", "verify"))
    p.add_argument("--root", type=Path, default=Path("/trial"))
    args = p.parse_args()
    s = Settings()
    root = args.root.resolve()
    v = Vault(s.effective_encryption_key)
    _, digest = snapshot(root)
    file = checked_dir(root, "vertex", args.stage) / "requests.enc"
    if file.is_symlink():
        raise ValueError("unsafe_source")
    original = v.open(ROUTE + ":queue:" + args.stage, file.read_bytes())
    (job,) = [item for item in original["tasks"] if item["batch"] == args.batch]
    if original["snapshot"] != digest or job["stage"] != args.stage:
        raise ValueError("wrong_audit")
    n = recover(root, v, digest, job, s.configured_secrets(), args.mode)
    emit(event=args.mode, stage=args.stage, batch=args.batch, cases=n)


if __name__ == "__main__":
    main()
