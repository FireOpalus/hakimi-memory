"""Collect completed, visible Antigravity main turns for unified Stop and reconciliation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .client import HakimiMemoryClient
from .config import ClientConfig, default_event_id, source_digest

_ARCHIVE = re.compile(r"\s*\[MEMORY_KEEPER_ARCHIVE_(?:DONE|DEFERRED):[^\]]+\]\s*")
_COMPLETE = {"DONE", "COMPLETE", "COMPLETED", "SUCCESS", "FINISHED"}


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "content", "parts", "items"):
            if key in value:
                return _text(value[key])
    if isinstance(value, list):
        return "\n".join(
            p if isinstance(p, str) else p["text"]
            for p in value
            if isinstance(p, str)
            or (
                isinstance(p, dict)
                and p.get("type", "text") in ("text", "input_text", "output_text")
                and isinstance(p.get("text"), str)
            )
        )
    return ""


def _done(event: dict) -> bool:
    truncated = event.get("truncated_fields") or event.get("truncatedFields") or []
    return (
        str(event.get("status", "DONE")).upper() in _COMPLETE
        and not event.get("error")
        and not set(truncated).intersection(("content", "userInput", "plannerResponse"))
    )


def parse_time(value: str) -> datetime:
    # macOS Python 3.9 accepts only three or six fractional digits.
    iso = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    iso = re.sub(r"\.(\d{1,5})(?=[+-]|$)", lambda m: "." + m[1].ljust(6, "0"), iso)
    t = datetime.fromisoformat(iso)
    if t.tzinfo is None:
        raise ValueError("AGY timestamps must include a time zone")
    return t


def dialogue_hash(user: str, assistant: str) -> str:
    return source_digest(f'BOISER: "{user}"\n哈基米: "{assistant}"')


@dataclass
class Turn:
    conversation: str
    stamp: str
    step: Any
    offset: int
    user: str
    assistant: str = ""
    reply_step: Any = None
    model: str = ""
    previous_user_step: Any = None

    @property
    def source(self) -> str:
        index = f"step:{self.step}" if self.step is not None else f"offset:{self.offset}"
        return json.dumps(
            ["antigravity", self.conversation, index], ensure_ascii=False, separators=(",", ":")
        )

    @property
    def key(self) -> str:
        return source_digest(self.source)

    @property
    def digest(self) -> str:
        return dialogue_hash(self.user, self.assistant)

    @property
    def revision_key(self) -> str:
        return source_digest(f"agy-reply:{self.key}:{self.digest}")

    def event(self, client: str, tz: Any, *, previous: str = "", origin: str = "") -> dict:
        ts = parse_time(self.stamp) if self.stamp else datetime.now(timezone.utc)  # noqa: UP017
        key = self.revision_key if previous else self.key
        metadata = {
            "source_raw": self.source,
            "model_name": self.model,
            "user_step": self.step,
            "assistant_step": self.reply_step,
            "turn_key": self.key,
        }
        if self.previous_user_step is not None:
            metadata["previous_user_step"] = self.previous_user_step
        if previous:
            metadata["previous_event_id"] = previous
        if origin:
            metadata["recovered_from"] = origin
        return {
            "id": default_event_id(key),
            "dedupe_key": key,
            "source_client": client,
            "conversation_id": self.conversation,
            "timestamp_utc": ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),  # noqa: UP017
            "local_date": ts.astimezone(tz).date().isoformat(),
            "dialogue": {"user": self.user, "assistant": self.assistant},
            "metadata": metadata,
        }


def _is_worker_input(text: str) -> bool:
    """Check the original envelope before parsing nested user-supplied XML."""
    return bool(re.match(r"(?:<USER_REQUEST>\s*)?\[HAKIMI_INDEPENDENT_TASK_V1\]\r?\n", text))


def read_turns(path: Path, conversation: str, ignore: list[str]) -> list[Turn]:
    """Keep user boundaries even when a user or answer is invalid.

    A trailing tool invocation, error or canceled response invalidates an earlier progress
    message. Never read tool results, internal reasoning, or system messages as dialogue.
    """
    ignored = {s.strip().casefold() for s in ignore}
    turns: list[Turn] = []
    current = None
    with path.open("rb") as stream:
        while True:
            offset = stream.tell()
            line = stream.readline()
            if not line:
                break
            if not line.strip():
                continue
            event = json.loads(line)
            kind = str(event.get("type") or "").upper()
            msg = event["message"] if isinstance(event.get("message"), dict) else event
            role = msg.get("role") if not kind or kind == "MESSAGE" else None
            step = event.get("step_index", event.get("stepIdx", event.get("id")))
            if kind == "USER_INPUT" or role == "user":
                text = _text(msg.get("content", event.get("userInput", ""))).strip()
                # Live hooks are suppressed. Exclude complete independent
                # sessions, including schema repairs, from offline reconciliation.
                if not turns and _is_worker_input(text):
                    return []
                wrapped = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
                if wrapped:
                    text = wrapped[1].strip()
                if not turns and _is_worker_input(text):
                    return []
                if (
                    not _done(event)
                    or text.casefold() in ignored
                    or not any(ch.isalnum() for ch in text)
                ):
                    text = ""
                # An unfinished, skipped or canceled user turn breaks the continuation chain.
                previous_step = (
                    current.step if current and current.user and current.assistant else -1
                )
                if not (type(previous_step) is int and type(step) is int and previous_step < step):
                    previous_step = -1
                current = Turn(
                    conversation,
                    event.get("created_at") or event.get("timestamp") or "",
                    step,
                    offset,
                    text,
                    previous_user_step=previous_step,
                )
                turns.append(current)
            elif current is not None and (kind == "PLANNER_RESPONSE" or role == "assistant"):
                text = _text(msg.get("content", event.get("plannerResponse", "")))
                current.assistant = ""
                current.reply_step = (
                    step if str(event.get("status", "DONE")).upper() in _COMPLETE else None
                )
                if (
                    _done(event)
                    and not event.get("tool_calls")
                    and not event.get("toolCalls")
                    and not msg.get("tool_calls")
                    and any(ch.isalnum() for ch in text)
                    and not _ARCHIVE.fullmatch(text)
                ):
                    current.assistant = text
                    current.model = str(event.get("model") or "")
            elif current is not None and kind in ("ERROR_MESSAGE", "CANCELED", "ABORTED"):
                current.assistant = ""
                current.reply_step = None
    return turns


def _read_live(path: Path, conversation: str, ignore: list[str]) -> list[Turn]:
    turns = read_turns(path, conversation, ignore)
    if path.name == "transcript.jsonl" and turns:
        full = path.with_name("transcript_full.jsonl")
        if full.is_file():
            # AGY writes the two logs separately. Match each complete boundary so that
            # a lagging full log can fill older excerpts but never revive a cancellation.
            matches = {
                (t.source, t.stamp, t.reply_step): t
                for t in read_turns(full, conversation, ignore)
                if t.reply_step is not None and t.user and t.assistant
            }
            return [matches.get((t.source, t.stamp, t.reply_step), t) for t in turns]
    return turns


def capture_completed(
    cfg: ClientConfig,
    path: Path,
    conversation: str,
    model: str,
    *,
    aborted: bool,
    dry_run: bool,
) -> dict:
    """Called only after the main-session and archive-worker checks in the Stop hook."""
    from zoneinfo import ZoneInfo

    start = parse_time(cfg.agy_capture_from)
    turns = _read_live(path, conversation, cfg.ignore_exact_user_messages)
    candidates = []
    for turn in turns:
        if not turn.user or not turn.assistant:
            continue
        if turn.stamp:
            if parse_time(turn.stamp) < start:
                continue
        elif turn is not turns[-1]:
            continue
        turn.model = turn.model or (model if turn is turns[-1] else "")
        if not cfg.agy_capture_all_models and not re.match(
            r"^gemini(?:$|[-_\s]+[a-z0-9])", turn.model.strip(), re.I
        ):
            continue
        candidates.append(turn)

    canceled = turns[-1] if aborted and turns else None
    ready = [t for t in candidates if t is not canceled]
    if dry_run:
        return {
            "recorded": False,
            "reason": "dry_run",
            "mode": "unified",
            "completed": len(ready),
            "user_step": ready[-1].step if ready else None,
            "assistant_step": ready[-1].reply_step if ready else None,
        }
    if not candidates:
        return {"recorded": False, "queued": 0, "reason": "no_completed_turn", "mode": "unified"}

    client = HakimiMemoryClient(cfg)
    queued = client.outbox.enqueue_approved_turns(
        candidates, canceled, cfg.client_name, ZoneInfo(cfg.timezone)
    )
    for event in queued:
        try:
            client.cache.upsert_event(event)
        except Exception:
            # Cache failure cannot invalidate the durable queue.
            pass
    result = client.flush_outbox()
    if result["flushed"]:
        client._maybe_refresh_hot_cache()
    return {
        "recorded": bool(result["recorded"]),
        "queued": len(queued),
        "pending_outbox": result["remaining"],
        "flushed_count": result["flushed"],
        "duplicates": result["duplicates"],
        "mode": "unified",
        "archive_dispatch": "server_side_dx4600",
        "tier": result["tier"],
    }
