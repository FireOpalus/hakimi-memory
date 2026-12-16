"""Complete the fact blind review with the Mac AGY CLI and a network-free NAS reader.

The Mac receives masked cases over SSH, never storage keys or SQLite files. Each
print-mode request uses a fresh conversation in the user's normal AGY profile.
Only validated categorical judgments, provenance and usage return to the NAS.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shlex
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.neon_exchange import JSON, ROUTE, filename, read_reply, seal_once
from scripts.rebuild_owner_entities import atomic_file, emit, snapshot
from scripts.vertex_raw_history import canonical, inputs

MAX_JOBS = 20
START_INTERVAL = 2.5
STAGE = "final-facts"
AGY = "gemini-4-neon-xhigh"
ORIGIN = "agy-cli:" + AGY + ":v1"
OPTIONS = dict(
    toolPermission="strict",
    enableTerminalSandbox=True,
    allowNonWorkspaceAccess=False,
    disableSlashCommands=True,
    showThinking=False,
    useG1Credits=False,
    modelProvider="",
    permissions={
        "allow": [],
        "ask": [],
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "mcp(*)",
            "mcp(*/*)",
        ],
    },
)


def compact(row):
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"))


def review_input(job: JSON, secrets: list[str]) -> JSON:
    if job["stage"] != STAGE or job["part"] != 0:
        raise ValueError("not_a_fact_review")
    value = inputs(job, secrets)
    if set(value) != {"cases"}:
        raise ValueError("unexpected_review_input")
    for case in value["cases"]:
        if set(case) != {"case", "names", "claim", "evidence"} or not case["evidence"]:
            raise ValueError("invalid_claim")
        if any(set(e) != {"date", "user", "assistant"} for e in case["evidence"]):
            raise ValueError("unexpected_evidence_fields")
    return value


def parse_cli(job: JSON, stdout: str) -> JSON:
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    (init,) = [row["init"] for row in events if row["event"] == "init"]
    (result,) = [row["result"] for row in events if row["event"] == "result"]
    if init.get("model") != AGY or init.get("permission_mode") != "strict":
        raise ValueError("unexpected_cli_config")
    retried = False
    for row in events:
        if row["event"] not in {"init", "step_update", "result"}:
            raise ValueError("unexpected_cli_event")
        if row["event"] == "step_update" and row["step_update"]["step_type"] not in {
            "user_input",
            "system_message",
            "agent_response",
            "finish",
        }:
            step = row["step_update"]
            # An error notification is not a judgment. Reject the whole batch
            # even when AGY recovered internally, and check all subsequent steps.
            if step["step_type"] in {"error", "error_message", "retry"}:
                note = compact(step).lower()
                if "quota" in note or "429" in note or "rate limit" in note:
                    raise RuntimeError("cli_limit")
                retried = True
                continue
            raise ValueError("unexpected_cli_tool")
    if retried and result["status"] == "SUCCESS":
        raise ValueError("cli_retried")
    if result["status"] != "SUCCESS":
        raise ValueError("unsuccessful_cli")
    answer = json.loads(result["response"])
    if isinstance(result.get("structured_output"), dict) and result["structured_output"] != answer:
        raise ValueError("inconsistent_cli_output")
    grade = canonical(STAGE, review_input(job, []), answer, [])
    usage = {
        k: result["usage"][k]
        for k in (
            "input_tokens",
            "output_tokens",
            "thinking_tokens",
            "cache_read_tokens",
            "total_tokens",
        )
    }
    return dict(backend="agy-cli", model=AGY, level="XHIGH", result=grade, usage=usage)


def run_cli(job: JSON) -> JSON:
    review_input(job, [])
    prompt = (
        job["system"] + "\n只根据本条消息中的材料独立判断。禁止调用任何工具。\n" + job["prompt"]
    )
    packet = compact(dict(event="user", message={"content": prompt})) + "\n"
    args = [
        str(Path.home() / ".local/bin/agy"),
        "--model",
        AGY,
        "--effort",
        "xhigh",
        "--settings",
        compact(OPTIONS),
        "--sandbox",
        "--disable-slash-commands",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        "1200s",
        "--json-schema",
        compact(job["schema"]),
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            ("AGY_AUDIT_", "HAKIMI_", "VERTEX_", "GOOGLE_CLOUD_", "GEMINI_API_", "GOOGLE_API_")
        )
    }
    proc = subprocess.run(args, input=packet, capture_output=True, text=True, timeout=1260, env=env)
    if proc.returncode:
        if any(m in (proc.stderr + proc.stdout).lower() for m in ("quota", "rate limit", "429")):
            raise RuntimeError("cli_limit")
        raise RuntimeError("cli_error")
    return parse_cli(job, proc.stdout)


def remote(msg: JSON) -> JSON:
    cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=32",
        "DX4600-remote",
        "bash -c " + shlex.quote(os.environ["AGY_AUDIT_READER"]),
    ]
    for delay in (0, 4, 12):
        if delay:
            time.sleep(delay)
        try:
            r = subprocess.run(cmd, input=compact(msg), capture_output=True, text=True, timeout=95)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            return json.loads(r.stdout)
        if r.returncode != 255:
            raise RuntimeError("private_reader_failed")
    raise RuntimeError("ssh_failed")


async def mac(take: int, jobs: int, skip: list[int]) -> None:
    if not 1 <= jobs <= MAX_JOBS or not 0 <= take <= 500:
        raise ValueError("invalid_worker_count")
    batch = await asyncio.to_thread(remote, dict(action="pending", take=take, skip=skip))
    queue = iter(batch["items"])
    workers = min(jobs, len(batch["items"]))
    emit(
        event="mac_plan",
        selected=len(batch["items"]),
        missing=batch["missing"],
        model=AGY,
        workers=workers,
    )
    if not workers:
        return
    if len({i["task"]["batch"] for i in batch["items"]}) != len(batch["items"]):
        raise ValueError("duplicate_assignment")
    errors = []
    stop = asyncio.Event()
    # Each save opens a separate offline NAS reader. Bound those independently
    # of inference so simultaneous completions cannot overload SSH or Docker.
    writers = asyncio.Semaphore(2)
    loop = asyncio.get_running_loop()

    async def consume(worker: int):
        if worker >= 3 and START_INTERVAL:
            # Stagger CLI startup in the shared user profile. The first three
            # can start together, as in the smaller runs.
            try:
                await asyncio.wait_for(stop.wait(), timeout=(worker - 2) * START_INTERVAL)
            except TimeoutError:
                pass
        while not stop.is_set():
            item = next(queue, None)
            if item is None:
                break
            job, token = item["task"], item["binding"]
            index = job["batch"]
            emit(event="start", batch=index)
            started = time.monotonic()
            try:
                receipt = await loop.run_in_executor(pool, run_cli, job)
                async with writers:
                    response = await asyncio.to_thread(
                        remote, dict(action="store", batch=index, binding=token, receipt=receipt)
                    )
                if response == {"saved": index, "paused": True}:
                    stop.set()
                elif response != {"saved": index}:
                    raise ValueError("missing_confirmation")
                emit(
                    event="saved",
                    batch=index,
                    count=len(receipt["result"]["results"]),
                    duration=round(time.monotonic() - started),
                    usage=receipt["usage"],
                )
            except Exception as exc:
                # An unverified result stays out of the archive. An isolated
                # transient notice or bad label does not invalidate other jobs.
                if not isinstance(exc, ValueError) or str(exc) not in {
                    "cli_retried",
                    "mismatched_labels",
                    "incomplete_verdicts",
                    "unexpected_case",
                    "unknown_grade",
                }:
                    stop.set()
                errors.append(index)
                emit(
                    event="failed",
                    batch=index,
                    reason=type(exc).__name__,
                    code=str(exc)
                    if str(exc)
                    in {
                        "unexpected_cli_config",
                        "unexpected_cli_tool",
                        "unexpected_cli_event",
                        "inconsistent_cli_output",
                        "cli_error",
                        "cli_limit",
                        "cli_retried",
                        "private_reader_failed",
                        "ssh_failed",
                        "mismatched_labels",
                        "unknown_grade",
                        "incomplete_verdicts",
                        "unexpected_case",
                        "unsuccessful_cli",
                    }
                    else "other",
                )

    # asyncio's default pool can be smaller than the requested CLI concurrency.
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="agy") as pool:
        await asyncio.gather(*(consume(i) for i in range(workers)))
    if stop.is_set() or errors:
        emit(event="drained", failed=len(errors))
    if errors:
        raise SystemExit(2)


def validate_receipt(item, received, secrets):
    if set(received) != {"backend", "model", "level", "result", "usage"} or (
        received["backend"],
        received["model"],
        received["level"],
    ) != ("agy-cli", AGY, "XHIGH"):
        raise ValueError("wrong_agent")
    usage = received["usage"]
    if set(usage) != {
        "input_tokens",
        "output_tokens",
        "thinking_tokens",
        "cache_read_tokens",
        "total_tokens",
    } or any(type(x) is not int or x < 0 for x in usage.values()):
        raise ValueError("unverified_usage")
    result = canonical(STAGE, review_input(item, secrets), received["result"], secrets)
    if received["result"] != result:
        raise ValueError("noncanonical_grade")
    return result


def read_queue(root, v, digest):
    folder = root / "vertex" / STAGE
    source = folder / "requests.enc"
    if any(
        p.is_symlink()
        for p in (folder.parent, folder, source, root / "reviews", root / "reviews/agy")
    ):
        raise ValueError("unsafe_path")
    data = v.open(ROUTE + ":queue:" + STAGE, source.read_bytes())
    items = data["tasks"]
    if data["snapshot"] != digest or any(
        t["batch"] != i or t["stage"] != STAGE or t["part"] != 0 for i, t in enumerate(items)
    ):
        raise ValueError("unrecognized_batch")
    return items


def bridge(root, v, digest, items, secrets, msg):
    primary = root / "vertex" / STAGE / "out"
    folder = root / "reviews/agy"
    if msg["action"] == "pending":
        todo = []
        for j in items:
            if (primary / filename(j)).exists() or (folder / filename(j)).exists():
                continue
            if j["batch"] in msg["skip"]:
                continue
            review_input(j, secrets)
            todo.append(dict(task=j, binding=v.digest(ORIGIN, digest, j)))
        return dict(missing=len(todo), items=todo[: msg["take"]])
    if msg["action"] != "store" or not 0 <= msg["batch"] < len(items):
        raise ValueError("unknown_action")
    job = items[msg["batch"]]
    token = v.digest(ORIGIN, digest, job)
    dst = folder / filename(job)
    if token != msg["binding"] or (primary / dst.name).exists() or dst.is_symlink():
        raise ValueError("duplicate_or_unbound")
    payload = msg["receipt"]
    validate_receipt(job, payload, secrets)
    if not dst.exists():
        seal_once(dst, v.seal(token, payload))
    if v.open(token, dst.read_bytes()) != payload:
        raise ValueError("conflicting_receipt")
    return dict(saved=job["batch"])


def collect(root, s, v, digest, items, verify):
    from scripts.audit_raw_history import fact_cases, load_auto, quality_report
    from scripts.raw_trial_checks import pack
    from scripts.replay_raw_history import open_history

    h, actual = open_history(root, s)
    folder = root / "results/final"
    meta = json.loads((folder / "metrics.json").read_bytes())
    if actual != digest or meta["snapshot_sha256"] != digest or meta["extraction"]["partial"]:
        raise ValueError("snapshot_mismatch")
    cases, samples, stats = fact_cases(*load_auto(folder, h), h)
    batches = pack(cases, limit=4, budget=24000)
    dest = root / "reviews"
    verdicts = {}
    origin = {}
    usage = Counter()
    secrets = s.configured_secrets()
    for job, batch in zip(items, batches, strict=True):
        prompt = review_input(job, secrets)
        if prompt != {"cases": list(batch.values())}:
            raise ValueError("case_set_changed")
        prior = read_reply(root / "vertex" / STAGE / "out", v, digest, job)
        path = dest / "agy" / filename(job)
        if path.is_symlink() or path.exists() == (prior is not None):
            raise ValueError("duplicate_or_missing_source")
        if prior is not None:
            source = "vertex"
            result = canonical(STAGE, prompt, prior, secrets)
        else:
            source = "agy-cli"
            receipt = v.open(v.digest(ORIGIN, digest, job), path.read_bytes())
            result = validate_receipt(job, receipt, secrets)
            usage.update(receipt["usage"])
        for label, row in zip(batch, result["results"], strict=True):
            if label in verdicts or batch[label]["case"] != row["case"]:
                raise ValueError("case_mismatch")
            origin[label] = source
            verdicts[label] = {k: q for k, q in row.items() if k != "case"}
    if verdicts.keys() != cases.keys():
        raise ValueError("grade_set_incomplete")
    report = quality_report(samples, stats, verdicts)
    report["origins"] = dict(Counter(origin.values()))
    report["agy_usage"] = dict(usage)
    report["by_grader"] = {}
    for source in sorted(set(origin.values())):
        ids = {k for k, vv in origin.items() if vv == source}
        group = {n: [key for key in chosen if key in ids] for n, chosen in samples.items()}
        counts = {n: {"sampled": len(chosen)} for n, chosen in group.items()}
        report["by_grader"][source] = quality_report(group, counts, verdicts)["groups"]
    stats_only = json.dumps(
        {k: report[k] for k in ("distinct", "groups")}, sort_keys=True, indent=2
    ).encode()
    private = dict(verdicts=verdicts, groups=samples, grader=origin)
    sealed = dest / (STAGE + ".enc")
    if not verify and not sealed.exists():
        seal_once(sealed, v.seal(STAGE + ":" + digest, private))
    if v.open(STAGE + ":" + digest, sealed.read_bytes()) != private:
        raise ValueError("private_report_changed")
    for path, blob in (
        (dest / (STAGE + ".json"), stats_only),
        (dest / "final-graders.json", json.dumps(report, sort_keys=True, indent=2).encode()),
    ):
        if not verify and not path.exists():
            atomic_file(path, blob)
        if path.read_bytes() != blob:
            raise ValueError("report_changed")
    emit(event="verified", cases=len(verdicts), by_grader=report["origins"])


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("mac", "bridge", "collect", "verify"))
    p.add_argument("--take", type=int, default=500)
    p.add_argument("--jobs", type=int, choices=range(1, MAX_JOBS + 1), default=1)
    p.add_argument("--skip", type=int, nargs="*", default=[])
    args = p.parse_args()
    if args.mode == "mac":
        asyncio.run(mac(args.take, args.jobs, args.skip))
        return
    from hakimi_memory.config import Settings
    from hakimi_memory.vault import Vault

    root = Path("/trial")
    s = Settings()
    v = Vault(s.effective_encryption_key)
    _, digest = snapshot(root)
    items = read_queue(root, v, digest)
    if args.mode == "bridge":
        print(compact(bridge(root, v, digest, items, s.configured_secrets(), json.load(sys.stdin))))
    else:
        collect(root, s, v, digest, items, args.mode == "verify")


if __name__ == "__main__":
    main()
