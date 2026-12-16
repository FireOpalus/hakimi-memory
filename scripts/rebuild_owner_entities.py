"""Isolated replay of all Zone 2 dialogues. This worker never opens a writable owner DB."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hakimi_memory.auth import clean_text, contains_secret, redact_secrets
from hakimi_memory.config import Settings
from hakimi_memory.entities import EntityEvidence, EntityResolver
from hakimi_memory.pipeline.archiver import (
    ARCHIVE_JSON_SCHEMA,
    ARCHIVE_SYSTEM_PROMPT,
    validate_archive_payload,
)
from hakimi_memory.pipeline.fact_extractor import (
    FACT_JSON_SCHEMA,
    FACT_SYSTEM_PROMPT,
    FactExtractor,
)
from hakimi_memory.pipeline.llm_router import HermesProvider, LLMProviderError, LLMRouter
from hakimi_memory.vault import Vault

# Never include arbitrary file content, a URL credential, or real event IDs in logs.
_BLOCKS = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)"
    r"|(?:https?|socks5h?)://[^/\s@:]+:[^/\s@]+@"
    r"|(?:authorization|set-cookie|cookie)\s*[:=][^\n]{5,}"
    r"""|(?:api[_-]?key|private[_-]?key|client[_-]?secret|access[_-]?token|refresh[_-]?token"""
    r"""|passwd|password|密码|口令|密钥|令牌|[\w-]+_(?:token|key|secret))['"]?\s*[:=：]\s*"""
    r"""(?:'[^']+'|"[^"]+"|[^\s,;]+)"""
    r"|\b(?:sk-|ghp_|github_pat_|xox[a-z]-|AIza|ya29\.|1//|AKIA)[0-9A-Za-z./_+=-]{12,}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(?<![a-zA-Z0-9+_-])[a-zA-Z0-9+_-]{44,}={0,2}(?![a-zA-Z0-9+_-])"
    r"|(?:/Users/|/home/|[A-Z]:\\Users\\)[^/\\\s]+(?=[/\\])"
    r"|\bmem_[0-9a-z_-]+",
    re.I | re.S,
)
EXTRA = (
    "\n每个事件只有本次请求中的短编号，如 mem_01。不得引用文本中其他编号。"
    "只抽取可追溯的具体事实，保留相关的专名、项目、人物、设备和场所。"
    "优先写明谁做了什么。区分用户明确自述、助手建议、引述、虚构角色和例子。"
    "省略凭证、隐私标识、代码路径及敏感内容。不要把会话来源或说话人当作默认参与者。"
    "称呼、问候、文件路径、日志、示例中出现的名字不能单独证明谁是事实主体。"
)
FACT_EXTRA = (
    "\n每条事实的引用应能单独支持它，使用对应条目中最小充分的证据集合。"
    "保留具体的辨识性主体名及实体原始拼写，不将关系人合并。"
    "不要只写项目状态或完成任务这样的泛标题，事实最多 12 条。"
)
JSON = dict[str, Any]


def scrub(text: str, secrets: list[str]) -> str:
    masked = _BLOCKS.sub("[已遮盖]", clean_text(text))
    out = redact_secrets(masked, secrets)
    if contains_secret(out, secrets):
        raise ValueError("unredacted_secret")
    return out


def emit(**fields: Any) -> None:
    print(json.dumps({"time": int(time.time()), **fields}, sort_keys=True), flush=True)


def atomic_file(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    with tmp.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def snapshot(root: Path) -> tuple[Path, str]:
    base = root / "baseline/owner.sqlite3"
    digest = (root / "baseline.sha256").read_text().split()[0]
    with base.open("rb") as fp:
        actual = hashlib.file_digest(fp, "sha256").hexdigest()
    if base.is_symlink() or base.stat().st_mode & 0o222 or digest != actual:
        raise ValueError("snapshot_must_be_immutable_and_verified")
    if (base.parent / "owner.sqlite3-wal").exists():
        raise ValueError("incomplete_snapshot")
    return base, digest


def read_snapshot(base: Path) -> sqlite3.Connection:
    db = sqlite3.connect(base.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def split_group(items: list[JSON], limit: int = 64000) -> list[list[JSON]]:
    """Preserve whole turns and chronology while splitting very long batches."""
    sizes = [len(e["user"]) + len(e["assistant"]) for e in items]
    if len(items) <= 20 and sum(sizes) <= limit:
        return [items]
    if len(items) < 2:
        raise ValueError("turn_exceeds_context_budget")
    weight = [max(size, 1) for size in sizes]
    mid = min(range(1, len(items)), key=lambda i: abs(sum(weight) - 2 * sum(weight[:i])))
    if len(items) > 20 and sum(sizes) <= limit:
        mid = len(items) // 2
    return split_group(items[:mid], limit) + split_group(items[mid:], limit)


@dataclass
class Batch:
    number: int
    parent: str
    mode: str
    events: list[JSON]

    @property
    def mapping(self) -> dict[str, str]:
        return {f"mem_{i:02d}": e["id"] for i, e in enumerate(self.events, 1)}

    @property
    def public_events(self) -> list[JSON]:
        return [dict(e, id=k) for k, e in zip(self.mapping, self.events, strict=True)]

    @property
    def period(self) -> str:
        return self.events[0]["timestamp"][:10] + " ~ " + self.events[-1]["timestamp"][:10]


def batches(db: sqlite3.Connection, vault: Vault, settings: Settings) -> list[Batch]:
    modes = {
        r["id"]: vault.open("owner:episode:" + r["id"], r["payload_blob"])["mode"]
        for r in db.execute("SELECT id,payload_blob FROM episodes")
    }
    groups: dict[str, list[JSON]] = defaultdict(list)
    seen: set[str] = set()
    secrets = settings.configured_secrets()
    for r in db.execute(
        "SELECT e.id,e.source_client,e.timestamp_utc,e.payload_blob,e.archive_state,a.episode_id "
        "FROM events e LEFT JOIN episode_evidence a ON a.event_id=e.id "
        "ORDER BY e.timestamp_utc,e.seq"
    ):
        eid = r["id"]
        if eid in seen or (r["archive_state"] == "archived") != bool(r["episode_id"]):
            raise ValueError("inconsistent_episode_membership")
        seen.add(eid)
        data = vault.open("owner:event:" + eid, r["payload_blob"])
        dialogue = data["dialogue"]
        groups[r["episode_id"] or ""].append(
            {
                "id": eid,
                "source_client": r["source_client"],
                "timestamp": data["timestamp"],
                "tag": scrub(data.get("tag", ""), secrets),
                "user": scrub(dialogue["user"], secrets),
                "assistant": scrub(dialogue["assistant"], secrets),
            }
        )
    if set(modes) != set(groups) - {""}:
        raise ValueError("unmatched_episode")
    result = []
    for parent, events in groups.items():
        for i in range(0, len(events), 20):
            for chunk in split_group(events[i : i + 20]):
                result.append(Batch(len(result), parent, modes.get(parent, "active"), chunk))
    if len(seen) != sum(len(g.events) for g in result):
        raise ValueError("coverage_mismatch")
    return result


def archive_input(batch: Batch) -> JSON:
    return {
        "batch_id": f"history_{batch.number}",
        "count": len(batch.events),
        "events": batch.public_events,
    }


def fact_input(batch: Batch, summary: JSON) -> JSON:
    return {
        "episode_id": f"trial_{batch.number}",
        "period": batch.period,
        "overview": summary["overview"],
        "overview_evidence_ids": summary["overview_evidence_ids"],
        "bullets": summary["structured_bullets"],
        "valid_event_ids": list(batch.mapping),
    }


def validate_facts(data: JSON, batch: Batch) -> JSON:
    facts = data.get("facts")
    if not isinstance(facts, list) or len(facts) > 12:
        raise ValueError("invalid_fact_list")
    valid = set(batch.mapping)
    for item in facts:
        if not isinstance(item, dict):
            raise ValueError("invalid_fact")
        ids = item.get("evidence_event_ids")
        if (
            not isinstance(ids, list)
            or not ids
            or not all(isinstance(e, str) and e in valid for e in ids)
            or any(
                not isinstance(item.get(k), str) or not item[k].strip() for k in ("topic", "text")
            )
            or not isinstance(item.get("entities"), list)
            or not all(isinstance(s, str) for s in item["entities"])
        ):
            raise ValueError("invalid_fact_evidence")
    return data


class Checkpoints:
    def __init__(self, root: Path, digest: str, vault: Vault) -> None:
        self.folder = root / "checkpoints"
        self.digest = digest
        self.vault = vault

    def key(self, batch: Batch, stage: str, request: JSON) -> str:
        fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        return f"entity-trial:v1:{self.digest}:{batch.number}:{stage}:{fingerprint}"

    def path(self, batch: Batch, stage: str) -> Path:
        return self.folder / f"{batch.number:04d}.{stage}.enc"

    def load(self, batch: Batch, stage: str, request: JSON) -> JSON | None:
        path = self.path(batch, stage)
        if not path.exists():
            return None
        return self.vault.open(self.key(batch, stage, request), path.read_bytes())

    def save(self, batch: Batch, stage: str, request: JSON, payload: JSON) -> None:
        path = self.path(batch, stage)
        if path.exists():
            raise ValueError("refusing_to_replace_checkpoint")
        atomic_file(path, self.vault.seal(self.key(batch, stage, request), payload))


class ReplaySink:
    """Use the deployed fact parser and entity resolver, capturing proposals only."""

    def __init__(self, batch: Batch, s: Settings) -> None:
        self.s = s
        self.entity_resolver = EntityResolver(s)
        self.ev = {
            k: EntityEvidence(row["source_client"], row["user"], row["assistant"])
            for k, row in zip(batch.mapping, batch.events, strict=True)
        }
        self.records: list[JSON] = []

    def entity_evidence(self, ids: Sequence[str]) -> dict[str, EntityEvidence]:
        return {k: self.ev[k] for k in ids}

    def record_fact(self, **kwargs: Any) -> JSON:
        self.records.append(kwargs)
        return {"id": str(len(self.records))}


class ReplayResponse:
    def __init__(self, data: JSON) -> None:
        self.data = data

    async def generate_json(self, **_: Any) -> tuple[JSON, None]:
        return self.data, None


async def resolve(batch: Batch, summary: JSON, data: JSON, s: Settings) -> list[JSON]:
    sink = ReplaySink(batch, s)
    episode = dict(
        summary,
        id=f"trial_{batch.number}",
        period=batch.period,
        evidence_event_ids=list(batch.mapping),
    )
    extractor = FactExtractor(sink, ReplayResponse(data))  # type: ignore[arg-type]
    await extractor.extract_from_episode(episode)
    mapping = batch.mapping
    for record in sink.records:
        record["evidence_event_ids"] = [mapping[k] for k in record["evidence_event_ids"]]
        for origin in record["entity_origins"].values():
            origin["evidence_event_ids"] = [mapping[k] for k in origin["evidence_event_ids"]]
            if not origin["evidence_event_ids"] or not set(origin["evidence_event_ids"]) <= set(
                record["evidence_event_ids"]
            ):
                raise ValueError("bad_witness")
    return sink.records


class Worker:
    def __init__(self, s: Settings, state: Checkpoints) -> None:
        self.s = s
        self.state = state
        if (
            s.hermes_base_url.rstrip("/") != "http://hermes-agent:8642/p/memory-isolated"
            or not s.hermes_model
            or not s.hermes_cleanup_sessions
        ):
            raise ValueError("requires_isolated_hermes")
        self.provider = HermesProvider(
            base_url=s.hermes_base_url,
            api_key=s.hermes_api_key.get_secret_value(),
            provider=s.hermes_provider,
            model=s.hermes_model,
            reasoning_effort=s.hermes_reasoning_effort,
            timeout_seconds=max(s.hermes_timeout_seconds, 300),
            cleanup_sessions=True,
        )

    async def run_stage(self, b: Batch, stage: str, request: JSON) -> JSON:
        cached = self.state.load(b, stage, request)
        if cached is not None:
            return cached
        is_archive = stage == "summary"
        prompt = ARCHIVE_SYSTEM_PROMPT + EXTRA if is_archive else FACT_SYSTEM_PROMPT + FACT_EXTRA
        schema = ARCHIVE_JSON_SCHEMA if is_archive else FACT_JSON_SCHEMA
        content = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
        if contains_secret(content, self.s.configured_secrets()):
            raise ValueError("unsanitized_request")
        for attempt in range(1, 4):
            started = time.monotonic()
            emit(
                batch=b.number,
                stage=stage,
                attempt=attempt,
                event="start",
                turns=len(b.events),
                chars=len(content),
            )
            try:
                response = await self.provider.generate_json(
                    system_prompt=prompt,
                    user_prompt=content,
                    json_schema=schema,
                    job_id=f"replay-{uuid.uuid4().hex}",
                    max_tokens=4096 if attempt == 1 else 6144,
                    temperature=0.2 if is_archive else 0.1,
                )
                raw = json.loads(LLMRouter._extract_json_text(response.text))
                if not isinstance(raw, dict) or contains_secret(
                    response.text, self.s.configured_secrets()
                ):
                    raise ValueError("invalid_or_sensitive_output")
                value = (
                    validate_archive_payload(raw, b.public_events)
                    if is_archive
                    else validate_facts(raw, b)
                )
                self.state.save(b, stage, request, value)
                emit(
                    event="saved",
                    batch=b.number,
                    stage=stage,
                    attempt=attempt,
                    seconds=round(time.monotonic() - started, 2),
                    count=len(value["bullets" if is_archive else "facts"]),
                )
                return value
            except (LLMProviderError, ValueError, TypeError) as exc:
                code = exc.code if isinstance(exc, LLMProviderError) else type(exc).__name__
                emit(
                    event="retry",
                    batch=b.number,
                    stage=stage,
                    reason=code,
                    attempt=attempt,
                    seconds=round(time.monotonic() - started, 2),
                )
                if attempt == 3:
                    raise RuntimeError("stage_failed") from None
                await asyncio.sleep((60 if code == "hermes_rate_limited" else 4) * attempt)
        raise RuntimeError("unreachable")

    async def process(self, b: Batch) -> None:
        summary = await self.run_stage(b, "summary", archive_input(b))
        raw = await self.run_stage(b, "facts", fact_input(b, summary))
        records = await resolve(b, summary, raw, self.s)
        emit(
            event="checked",
            batch=b.number,
            mode=b.mode,
            turns=len(b.events),
            facts=len(records),
            named=sum(bool(f["entities"]) for f in records),
            labels=len({e.casefold() for f in records for e in f["entities"]}),
            edges=sum(len(f["entities"]) for f in records),
            cited=len({eid for f in records for eid in f["evidence_event_ids"]}),
        )


async def main() -> None:
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/trial"))
    parser.add_argument(
        "--run", action="store_true", help="Send uncached batches to isolated Hermes"
    )
    parser.add_argument("--only", type=int, nargs="+")
    parser.add_argument("--jobs", type=int, choices=[1, 2], default=1)
    args = parser.parse_args()
    s = Settings()
    root = args.root.resolve()
    path, digest = snapshot(root)
    if path.resolve() == s.owner_db_path.resolve():
        raise ValueError("refuse_service_database")
    vault = Vault(s.effective_encryption_key)
    with closing(read_snapshot(path)) as db:
        groups = batches(db, vault, s)
    state = Checkpoints(root, digest, vault)
    events = [e for b in groups for e in b.events]
    emit(
        event="plan",
        batches=len(groups),
        turns=len(events),
        modes=dict(Counter(b.mode for b in groups)),
        total_chars=sum(len(e["user"]) + len(e["assistant"]) for e in events),
        max_chars=max(len(json.dumps(archive_input(b), ensure_ascii=False)) for b in groups),
        masked_fields=sum(
            any(t in e[k] for t in ["[已遮盖]", "[凭证已隐去]"])
            for e in events
            for k in ("user", "assistant")
        ),
        first_per_mode={
            m: next(b.number for b in groups if b.mode == m)
            for m in sorted({b.mode for b in groups})
        },
    )
    if not args.run:
        return
    worker = Worker(s, state)
    selected = groups if args.only is None else [groups[i] for i in sorted(set(args.only))]
    todo = [b for b in selected if not state.path(b, "facts").exists()]
    emit(event="resume", selected=len(selected), pending=len(todo), jobs=args.jobs)

    async def consume(queue: list[Batch]) -> None:
        failures = 0
        for batch in queue:
            try:
                await worker.process(batch)
                failures = 0
            except RuntimeError:
                failures += 1
                emit(event="failed", batch=batch.number)
                if failures >= 2:
                    raise

    try:
        await asyncio.gather(*(consume(todo[i :: args.jobs]) for i in range(args.jobs)))
    finally:
        await worker.provider.close()
    remaining = sum(not state.path(b, "facts").exists() for b in groups)
    emit(event="finished", remaining=remaining)
    if any(not state.path(b, "facts").exists() for b in selected):
        raise RuntimeError("incomplete_run")


if __name__ == "__main__":
    asyncio.run(main())
