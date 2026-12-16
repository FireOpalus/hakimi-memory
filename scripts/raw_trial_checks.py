"""Blinded checks of frozen trial inputs using short case IDs and encrypted checkpoints."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hakimi_memory.auth import contains_secret
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.llm_router import LLMProviderError
from hakimi_memory.vault import Vault
from scripts.neon_exchange import read_reply, task, write_tasks
from scripts.rebuild_owner_entities import atomic_file, emit
from scripts.replay_raw_history import decode_reply, isolated

JSON = dict[str, Any]


def pack(cases: dict[str, JSON], *, limit: int = 4, budget: int = 24500) -> list[dict[str, JSON]]:
    result = []
    size = 0
    batch = {}
    for label, case in cases.items():
        cost = len(json.dumps(case, ensure_ascii=False))
        if batch and (len(batch) >= limit or size + cost > budget):
            result.append(batch)
            batch = {}
            size = 0
        if cost > 100000:
            raise ValueError("oversized_case")
        batch[label] = dict(case, case=f"C{len(batch) + 1}")
        size += cost
    if batch:
        result.append(batch)
    return result


def schema(fields: dict[str, JSON]) -> JSON:
    columns = {"case": {"type": "string"}, **fields}
    return {
        "type": "object",
        "required": ["results"],
        "properties": {
            "results": {
                "type": "array",
                "items": {"type": "object", "required": list(columns), "properties": columns},
            }
        },
    }


async def evaluate(
    batches: list[dict[str, JSON]],
    folder: Path,
    settings: Settings,
    digest: str,
    stage: str,
    system: str,
    spec: JSON,
    check: Callable[[JSON, JSON], JSON],
    *,
    run: bool = False,
    jobs: int = 1,
    prepare_vertex: bool = False,
) -> dict[str, JSON]:
    if jobs not in (1, 2) or not await asyncio.to_thread(
        lambda: folder.is_dir() and not folder.is_symlink()
    ):
        raise ValueError("unsafe_evaluation")
    exchange = folder.parent / "vertex" / stage
    via_vertex = stage in ("final-answers", "final-facts") and exchange.is_dir()
    if (prepare_vertex and not via_vertex) or (run and exchange.parent.is_dir()):
        raise ValueError("incompatible_evaluation_route")
    provider = isolated(settings) if run else None
    pending = []
    v = Vault(settings.effective_encryption_key)
    base = v.digest(
        "raw-evaluation:v1",
        digest,
        stage,
        system,
        spec,
        settings.hermes_model,
        settings.hermes_provider,
        settings.hermes_reasoning_effort,
    )
    secrets = settings.configured_secrets()
    results = {}
    queue = iter(enumerate(batches))
    failures = []
    emit(event="review_plan", stage=stage, batches=len(batches), cases=sum(map(len, batches)))

    def verified(answer: JSON, batch: dict[str, JSON]) -> dict[str, JSON]:
        if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
            raise ValueError("missing_results")
        local = {case["case"]: label for label, case in batch.items()}
        out = {}
        for row in answer["results"]:
            if not isinstance(row, dict) or row.get("case") not in local:
                raise ValueError("unknown_case")
            label = local[row["case"]]
            if label in out:
                raise ValueError("duplicate_case")
            out[label] = check(row, batch[label])
        if out.keys() != batch.keys():
            raise ValueError("incomplete_answer")
        return out

    async def one(i: int, batch: dict[str, JSON]) -> None:
        prompt = json.dumps(
            {"cases": list(batch.values())}, ensure_ascii=False, separators=(",", ":")
        )
        if contains_secret(prompt, secrets):
            raise ValueError("unsafe_evaluation_request")
        context = v.digest(base, i, batch)
        path = folder / f"{stage}.{i:04d}.enc"
        if via_vertex:
            if path.is_file() or exchange.is_symlink() or exchange.parent.is_symlink():
                raise ValueError("conflicting_evaluation")
            item = task(stage, i, 0, system, prompt, spec)
            if prepare_vertex:
                pending.append(item)
                return
            data = read_reply(exchange / "out", v, digest, item)
            if data is None:
                raise ValueError("missing_vertex_verdict")
            results.update(verified(data, batch))
            return
        if path.exists():
            results.update(verified(v.open(context, path.read_bytes()), batch))
            return
        if not provider:
            raise ValueError("missing_evaluation_checkpoint")
        for attempt in range(1, 4):
            start = time.monotonic()
            emit(event="request", stage=stage, batch=i, attempt=attempt)
            try:
                response = await provider.generate_json(
                    system_prompt=system,
                    user_prompt=prompt,
                    json_schema=spec,
                    job_id=f"blind-{uuid.uuid4().hex}",
                    max_tokens=4096,
                    temperature=0.0,
                )
                if contains_secret(response.text, secrets):
                    raise ValueError("unsafe_answer")
                reply = decode_reply(response.text)
                verdicts = verified(reply, batch)
                if path.exists():
                    raise RuntimeError("concurrent_evaluation")
                # Never retain extraneous response text, explanations or model metadata.
                stored = {"results": [dict(verdicts[k], case=batch[k]["case"]) for k in batch]}
                if verified(stored, batch) != verdicts:
                    raise ValueError("noncanonical_grade")
                atomic_file(path, v.seal(context, stored))
                results.update(verdicts)
                emit(
                    event="saved",
                    stage=stage,
                    batch=i,
                    count=len(batch),
                    duration=round(time.monotonic() - start, 2),
                )
                return
            except (LLMProviderError, ValueError, KeyError, TypeError) as exc:
                code = exc.code if isinstance(exc, LLMProviderError) else type(exc).__name__
                emit(event="retry", stage=stage, batch=i, attempt=attempt, reason=code)
                if attempt < 3:
                    await asyncio.sleep((60 if code == "hermes_rate_limited" else 5) * attempt)
        failures.append(i)

    async def work():
        for i, batch in queue:
            if len(failures) >= 4:
                break
            await one(i, batch)

    try:
        await asyncio.gather(*(work() for _ in range(jobs)))
    finally:
        if provider:
            await provider.close()
    if prepare_vertex:
        if len(pending) != len(batches):
            raise ValueError("incomplete_vertex_plan")
        write_tasks(
            folder.parent, v, digest, stage, sorted(pending, key=lambda t: t["batch"]), secrets
        )
        emit(event="vertex_plan", stage=stage, tasks=len(pending))
        return {}
    emit(event="review_complete", stage=stage, checked=len(results), failed=failures)
    if failures or len(results) != sum(map(len, batches)):
        raise RuntimeError("evaluation_incomplete")
    return results
