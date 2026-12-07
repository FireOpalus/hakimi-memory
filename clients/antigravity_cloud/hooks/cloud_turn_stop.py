#!/usr/bin/env python3
"""Stop hook for Antigravity Cloud Sandbox (unified hakimi-memory v2).

Pushes completed real turns directly to hakimi-memory HTTPS (/v1/events/batch)
with local outbox resilience and zero local archival overhead.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PARENT_DIR = SCRIPT_DIR.parent
for p in (SCRIPT_DIR, PARENT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from cloud_boot import CloudMemoryClient, is_local_mac_host  # noqa: E402

IGNORE_EXACT = {"test", "测试", "ping", "test connection"}


def _clean_user_input(text: str) -> str:
    if "<USER_REQUEST>" in text and "</USER_REQUEST>" in text:
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
        if m:
            return m.group(1).strip()
    return text.strip()


def _visible_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type", "text") in (
                "text",
                "input_text",
                "output_text",
            ):
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    if isinstance(value, dict):
        for k in ("text", "content", "parts", "items"):
            if k in value:
                return _visible_text(value[k])
    return ""


def _latest_turn(path: Path, conversation_id: str) -> dict | None:
    lines = path.read_text(encoding="utf-8").splitlines()
    response = None
    last_resp_seen = False
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx].strip()
        if not line:
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            return None
        kind = str(event.get("type", "")).upper()
        role = None
        text = ""
        if kind == "USER_INPUT":
            role = "user"
            text = _clean_user_input(
                _visible_text(event.get("content", event.get("userInput", "")))
            )
        elif kind == "PLANNER_RESPONSE":
            role = "assistant"
            text = _visible_text(event.get("content", event.get("plannerResponse", "")))
        else:
            msg = event.get("message", event)
            if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                role = str(msg["role"])
                text = _visible_text(msg.get("content", ""))
                if role == "user":
                    text = _clean_user_input(text)
        status = str(event.get("status", "DONE")).upper()
        truncated = event.get("truncated_fields", event.get("truncatedFields", []))
        is_complete = status in ("DONE", "COMPLETE", "COMPLETED", "SUCCESS", "FINISHED") and not (
            isinstance(truncated, list)
            and any(f in ("content", "userInput", "plannerResponse") for f in truncated)
        )
        if role == "assistant":
            if not last_resp_seen:
                last_resp_seen = True
                if not is_complete:
                    return None
            if response is None and text.strip() and is_complete:
                response = (event, text)
        elif role == "user":
            if response is None or not text.strip() or not is_complete:
                return None
            step = event.get("step_index", event.get("stepIdx", event.get("id", idx)))
            source = json.dumps(
                ["antigravity", conversation_id, f"step:{step}"],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            return {
                "user": text,
                "assistant": response[1],
                "source": source,
                "timestamp": event.get("created_at", event.get("timestamp")),
                "conversation_id": conversation_id,
            }
    return None


def _meaningful(user: str, assistant: str) -> bool:
    return (
        any(c.isalnum() for c in user)
        and any(c.isalnum() for c in assistant)
        and user.strip().casefold() not in IGNORE_EXACT
    )


def _is_subagent(payload: dict) -> bool:
    if payload.get("isSubagent") is True or str(payload.get("parentConversationId") or "").strip():
        return True
    cid = str(payload.get("conversationId") or "").strip()
    rid = str(payload.get("rootConversationId") or "").strip()
    if cid and rid and cid != rid:
        return True
    return bool(
        str(payload.get("agentName") or "").strip()
        or str(payload.get("subagentType") or "").strip()
    )


def _is_cloud_model_allowed(model_name: object) -> bool:
    if model_name is None:
        return True
    if not isinstance(model_name, str):
        return False
    norm = model_name.strip().lower()
    return norm in ("", "auto", "default", "inherit") or "gemini" in norm


def process_cloud_stop(payload: dict, *, dry_run: bool = False) -> tuple[dict, dict]:
    allow = {"decision": "allow"}

    def skip(reason: str) -> tuple[dict, dict]:
        return allow, {"recorded": False, "reason": reason}

    if os.environ.get("MEMORY_KEEPER_ARCHIVE_WORKER") == "1":
        return skip("isolated_archive_worker")
    if is_local_mac_host():
        return skip("yielded_to_local_mac_plugin")
    if not _is_cloud_model_allowed(payload.get("modelName")):
        return skip("model_not_enabled")
    if _is_subagent(payload):
        return skip("subagent_not_enabled")
    if payload.get("fullyIdle") is False:
        return skip("background_tasks_active")

    reason = str(payload.get("terminationReason", "")).casefold()
    if bool(payload.get("error")) or any(
        w in reason for w in ("error", "cancel", "abort", "max_step", "limit", "interrupt")
    ):
        return skip("incomplete_execution")

    conversation = payload.get("conversationId")
    raw_path = payload.get("transcriptPath")
    if (
        not isinstance(conversation, str)
        or not conversation
        or not isinstance(raw_path, str)
        or not raw_path
    ):
        return skip("missing_conversation_or_transcript")

    tpath = Path(raw_path).expanduser()
    if not tpath.is_absolute() or not tpath.is_file():
        return skip("transcript_unavailable")

    turn = _latest_turn(tpath, conversation)
    if turn is None:
        return skip("no_completed_turn")
    if not _meaningful(turn["user"], turn["assistant"]):
        return skip("ignored_test_or_punctuation")
    if dry_run:
        return allow, {
            "recorded": False,
            "reason": "dry_run",
            "user_chars": len(turn["user"]),
            "assistant_chars": len(turn["assistant"]),
        }

    client = CloudMemoryClient(timeout_seconds=5.0)
    res = client.record_batch([turn])
    return allow, {"recorded": True, **res}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    protocol = {"decision": "allow"}
    try:
        raw = sys.stdin.read(1_048_577)
        payload = json.loads(raw) if raw.strip() else {}
        protocol, res = process_cloud_stop(
            payload if isinstance(payload, dict) else {}, dry_run=args.dry_run
        )
        print(
            json.dumps(
                {"component": "hakimi-cloud-memory", "event": "cloud_stop_processed", **res},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "component": "hakimi-cloud-memory",
                    "event": "cloud_stop_failed",
                    "error": type(exc).__name__,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
    print(json.dumps(protocol, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
