#!/usr/bin/env python3
"""SessionStart hook for Antigravity Cloud Sandbox (unified hakimi-memory v2).

Replaces Google Drive bootstrap prompts with direct HTTPS fetch from
hakimi-memory (hard 1.5s budget + local warm-cache fallback).
"""

from __future__ import annotations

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

from cloud_boot import CloudClientError, CloudMemoryClient, is_local_mac_host  # noqa: E402


def _is_cloud_model_allowed(model_name: object) -> bool:
    if model_name is None:
        return True
    if not isinstance(model_name, str):
        return False
    norm = model_name.strip().lower()
    if norm in ("", "auto", "default", "inherit"):
        return True
    return (
        re.match(r"^gemini(?:$|[-_\s]+[a-z0-9])", norm, re.IGNORECASE) is not None
        or "gemini" in norm
    )


def _is_subagent(payload: dict) -> bool:
    if payload.get("isSubagent") is True:
        return True
    if str(payload.get("parentConversationId") or "").strip():
        return True
    cid = str(payload.get("conversationId") or "").strip()
    rid = str(payload.get("rootConversationId") or "").strip()
    if cid and rid and cid != rid:
        return True
    return bool(
        str(payload.get("agentName") or "").strip()
        or str(payload.get("subagentType") or "").strip()
    )


def _emit(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False))


def _diag(event: str, **fields: object) -> None:
    print(
        json.dumps(
            {"component": "hakimi-cloud-memory", "event": event, **fields}, ensure_ascii=False
        ),
        file=sys.stderr,
    )


def main() -> int:
    if os.environ.get("MEMORY_KEEPER_ARCHIVE_WORKER") == "1" or is_local_mac_host():
        _emit({})
        return 0
    try:
        raw = sys.stdin.read(1_048_577)
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            _emit({})
            return 0
        if not _is_cloud_model_allowed(payload.get("modelName")):
            _emit({})
            _diag("cloud_session_skipped", reason="model_not_enabled")
            return 0
        if _is_subagent(payload):
            _emit({})
            _diag("cloud_session_skipped", reason="subagent_not_enabled")
            return 0

        client = CloudMemoryClient(timeout_seconds=1.5)
        ctx, meta = client.cloud_boot(timeout_s=1.5, flush_first=False)
        _emit({"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]})
        _diag("cloud_context_injected", **meta)
    except CloudClientError as exc:
        if exc.code == "missing_auth":
            hint = (
                "【哈基米云端记忆中枢 · 未配置令牌】\n"
                "当前云端沙盒尚未配置 `HAKIMI_MEMORY_TOKEN`，暂无法连接 `hakimi-memory`。"
                "请提醒 BOISER 在插件设置或环境变量中填入 `antigravity_cloud` 令牌后重试。"
            )
            _emit({"injectSteps": [{"systemMessage": {"systemMessage": hint}}]})
            _diag("cloud_missing_token")
        else:
            _emit({})
            _diag("cloud_session_start_failed", error=exc.code or str(exc))
    except Exception as exc:
        _emit({})
        _diag("cloud_session_start_failed", error=type(exc).__name__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
