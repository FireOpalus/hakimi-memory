"""Only send pre-masked, encrypted trial jobs via Vertex Gemini 4 Neon XHIGH.

The network worker receives the code, the service credential and one stage's
encrypted request and reply paths. It has no access to the source database.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from pathlib import Path

from google.genai import types

from hakimi_memory.auth import contains_secret
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.fact_extractor import FACT_JSON_SCHEMA, RAW_FACT_PROMPT
from hakimi_memory.pipeline.llm_router import VertexGeminiProvider, _extract_http_status
from hakimi_memory.pipeline.raw_dialogue import DialoguePart
from hakimi_memory.vault import Vault
from scripts.neon_exchange import (
    JSON,
    LEVEL,
    MODEL,
    ROUTE,
    STAGES,
    filename,
    read_reply,
    save_reply,
)
from scripts.rebuild_owner_entities import emit
from scripts.replay_raw_history import validate

MAX_OUTPUT = 65536


class IncompleteReply(Exception):
    """A billed request returned without a usable final answer."""


def inputs(item: JSON, secrets: list[str]) -> JSON:
    from scripts.audit_raw_history import ANSWER_SPEC, ANSWERS, FACT_SPEC, FACTS

    expected = {
        "replay": (RAW_FACT_PROMPT, FACT_JSON_SCHEMA),
        "final-facts": (FACTS, FACT_SPEC),
        "final-answers": (ANSWERS, ANSWER_SPEC),
    }
    if expected.get(item["stage"]) != (item["system"], item["schema"]):
        raise ValueError("unapproved_prompt")
    prompt = item["prompt"]
    if contains_secret(prompt, secrets):
        raise ValueError("unsafe_input")
    data = json.loads(prompt)
    if item["stage"] == "replay":
        current = data["events"]
        ids = [e["id"] for e in data["previous_context"] + current]
        if (
            not current
            or ids != data["valid_event_ids"]
            or ids != [f"T{i + 1}" for i in range(len(ids))]
        ):
            raise ValueError("unexpected_event_aliases")
    else:
        cases = data["cases"]
        if not 0 < len(cases) <= 4 or any(c["case"] != f"C{i + 1}" for i, c in enumerate(cases)):
            raise ValueError("unexpected_review_aliases")
    return data


def canonical(stage: str, prompt: JSON, value: JSON, secrets: list[str]) -> JSON:
    if stage == "replay":
        part = DialoguePart(
            prompt["events"], prompt["previous_context"], {k: k for k in prompt["valid_event_ids"]}
        )
        validate(value, part, secrets)
        return {"facts": value["facts"]}
    from scripts.audit_raw_history import check_answers, check_fact

    check = check_fact if stage == "final-facts" else check_answers
    expected = {c["case"]: c for c in prompt["cases"]}
    verdicts = {}
    for row in value["results"]:
        label = row["case"]
        if label not in expected or label in verdicts:
            raise ValueError("unexpected_case")
        verdicts[label] = dict(check(row, expected[label]), case=label)
    if verdicts.keys() != expected.keys():
        raise ValueError("incomplete_verdicts")
    return {"results": [verdicts[k] for k in expected]}


def enforce_request(host: str, path: str, payload: JSON) -> None:
    cfg = payload["generationConfig"]
    level = cfg["thinkingConfig"]
    if (
        host != "aiplatform.googleapis.com"
        or not path.endswith(
            "/locations/global/publishers/google/models/" + MODEL + ":generateContent"
        )
        or level not in ({"thinking_level": LEVEL}, {"thinkingLevel": LEVEL})
        or cfg.get("maxOutputTokens") != MAX_OUTPUT
        or cfg.get("responseMimeType") != "application/json"
        or not cfg.get("responseJsonSchema")
        or payload.get("tools")
        or payload.get("cachedContent")
    ):
        raise RuntimeError("unexpected_wire_config")


class Neon:
    def __init__(self, s: Settings):
        if (
            s.vertex_location != "global"
            or not s.vertex_enabled
            or not s.vertex_project
            or not Path(s.vertex_service_account_file).is_file()
            or s.vertex_api_key.get_secret_value()
            or s.gemini_api_key.get_secret_value()
            or s.hermes_api_key.get_secret_value()
            or s.hermes_base_url
            or s.background_workers_enabled
            or s.gdrive_export_enabled
            or s.inspector_enabled
            or s.agy_index_enabled
        ):
            raise ValueError("requires_isolated_vertex_worker")
        self.provider = VertexGeminiProvider(s, timeout_seconds=900, max_attempts=1)
        self.client = self.provider._get_client()
        if not self.client or self.provider._transport is None:
            raise RuntimeError("vertex_unavailable")
        self.sent = 0
        self.provider._transport.event_hooks["request"].append(self.inspect)

    async def inspect(self, request):
        enforce_request(request.url.host, request.url.path, json.loads(request.content))
        self.sent += 1

    async def answer(self, item: JSON) -> tuple[str, JSON]:
        out = await self.client.aio.models.generate_content(
            model=MODEL,
            contents=item["prompt"],
            config=types.GenerateContentConfig(
                system_instruction=item["system"],
                max_output_tokens=MAX_OUTPUT,
                thinking_config=types.ThinkingConfig(thinking_level=LEVEL),
                response_mime_type="application/json",
                response_json_schema=item["schema"],
            ),
        )
        if out.model_version != MODEL or not self.sent:
            raise RuntimeError("unconfirmed_vertex_model")
        usage = out.usage_metadata
        counts = dict(
            prompt=int(usage.prompt_token_count or 0),
            cached=int(usage.cached_content_token_count or 0),
            output=int(usage.candidates_token_count or 0),
            thoughts=int(usage.thoughts_token_count or 0),
            total=int(usage.total_token_count or 0),
        )
        emit(event="usage", batch=item["batch"], part=item["part"], **counts)
        if not out.candidates or out.candidates[0].finish_reason != types.FinishReason.STOP:
            raise IncompleteReply
        return out.text or "", counts


async def main():
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=STAGES)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--jobs", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--take", type=int)
    args = parser.parse_args()
    s = Settings()
    v = Vault(s.effective_encryption_key)
    secrets = s.configured_secrets()
    root = Path("/exchange")
    out = root / "out"
    if (
        not out.is_dir()
        or out.is_symlink()
        or (root / "requests.enc").is_symlink()
        or await asyncio.to_thread(Path("/trial/baseline").exists)
    ):
        raise ValueError("invalid_worker_mounts")
    bundle = v.open(ROUTE + ":queue:" + args.stage, (root / "requests.enc").read_bytes())
    jobs = bundle["tasks"]
    digest = bundle["snapshot"]
    if len(jobs) != len({filename(j) for j in jobs}) or any(j["stage"] != args.stage for j in jobs):
        raise ValueError("mismatched_queue")
    pending = []
    for job in jobs:
        prompt = inputs(job, secrets)
        prior = read_reply(out, v, digest, job)
        if prior is None:
            pending.append(job)
        else:
            canonical(args.stage, prompt, prior, secrets)
    emit(
        event="vertex_input",
        model=MODEL,
        level=LEVEL,
        max_output=MAX_OUTPUT,
        stage=args.stage,
        requests=len(jobs),
        reuse=len(jobs) - len(pending),
        missing=len(pending),
    )
    if not args.run or not pending:
        return
    if args.take is not None and args.take <= 0:
        raise ValueError("invalid_limit")
    todo = iter(pending[: args.take])
    service = Neon(s)
    failures = []
    stop = asyncio.Event()
    saved = 0

    async def consume():
        nonlocal saved
        for job in todo:
            if stop.is_set() or len(failures) >= 2:
                break
            prompt = inputs(job, secrets)
            info = dict(batch=job["batch"], part=job["part"])
            for n in range(1, 4):
                if stop.is_set():
                    return
                started = time.monotonic()
                emit(event="request", attempt=n, **info)
                try:
                    raw, usage = await service.answer(job)
                    if contains_secret(raw, secrets):
                        raise ValueError("sensitive_output")
                    value = canonical(args.stage, prompt, json.loads(raw), secrets)
                    save_reply(out, v, digest, job, value, usage)
                    saved += 1
                    emit(
                        event="saved",
                        count=len(value.get("facts", value.get("results", []))),
                        duration=round(time.monotonic() - started, 2),
                        **info,
                    )
                    break
                except IncompleteReply:
                    failures.append(info)
                    emit(event="deferred", reason="incomplete_generation", **info)
                    break
                except Exception as exc:
                    status = _extract_http_status(exc)
                    transient = status in (408, 429, 500, 502, 503, 504)
                    invalid = isinstance(exc, (TypeError, KeyError, ValueError)) and not status
                    why = "http_" + str(status) if status else type(exc).__name__
                    if not transient and not invalid:
                        failures.append(info)
                        stop.set()
                        emit(event="stopped", reason=why, **info)
                        return
                    emit(event="retry", attempt=n, reason=why, **info)
                    if n == 3:
                        failures.append(info)
                        emit(event="deferred", **info)
                        break
                    await asyncio.sleep((35 if transient else 3) * n)

    try:
        await asyncio.gather(*(consume() for _ in range(args.jobs)))
    finally:
        await service.provider.close()
    emit(
        event="finished", saved=saved, failed=len(failures), stage=args.stage, requests=service.sent
    )
    if failures or saved != len(pending[: args.take]):
        raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
