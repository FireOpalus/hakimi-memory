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
import tempfile
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PARENT_DIR = SCRIPT_DIR.parent
for p in (SCRIPT_DIR, PARENT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from cloud_boot import CloudClientError, CloudMemoryClient, is_local_mac_host  # noqa: E402

_SCP_REMOTE_RE = re.compile(r"^(?:[^@:/\s]+@)?(?P<host>[A-Za-z0-9.-]{2,}):(?P<path>[^:\s]+)$")
_IGNORED_FIXED_DIRS = frozenset(
    {
        "/",
        "/tmp",
        "/private/tmp",
        "/var",
        "/private/var",
        "/var/tmp",
        "/private/var/tmp",
        "/private",
        "/Users",
        "/home",
        "/root",
        "/etc",
        "/private/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/opt",
        "/dev",
        "/proc",
        "/sys",
    }
)


def _clean_user_input(text: str) -> str:
    if "<USER_REQUEST>" in text and "</USER_REQUEST>" in text:
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
        if m:
            return m.group(1).strip()
    return text.strip()


def _is_ignored_workspace_dir(resolved: Path) -> bool:
    if resolved == Path(resolved.anchor) or not resolved.name:
        return True
    if resolved.name.lower() in ("tmp", "temp", ".gemini"):
        return True
    if str(resolved) in _IGNORED_FIXED_DIRS:
        return True
    homes: list[Path] = []
    for raw_home in (os.environ.get("HOME", "").strip(), str(Path.home())):
        if raw_home:
            try:
                homes.append(Path(raw_home).expanduser().resolve())
            except (OSError, RuntimeError):
                pass
    try:
        import pwd

        pw_home = pwd.getpwuid(os.getuid()).pw_dir
        if pw_home:
            homes.append(Path(pw_home).resolve())
    except (ImportError, KeyError, AttributeError, OSError, RuntimeError):
        pass
    for h in homes:
        if resolved == h:
            return True
        gemini_dir = h / ".gemini"
        scratch_root = gemini_dir / "antigravity" / "scratch"
        if resolved in (gemini_dir, gemini_dir / "antigravity", scratch_root):
            return True
        if gemini_dir in resolved.parents and scratch_root not in resolved.parents:
            return True
    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if resolved == tmp_root:
            return True
    except (OSError, RuntimeError):
        pass
    if resolved in (
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var/tmp"),
        Path("/private/var/tmp"),
    ):
        return True
    return False


def _strip_dot_git(path_str: str) -> str:
    cleaned = path_str.strip().strip("/")
    while cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned


def _parse_git_remote_hint(remote_url: str) -> str:
    raw = str(remote_url or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        scheme = parsed.scheme.lower()
        cleaned = _strip_dot_git(parsed.path)
        segments = [seg for seg in cleaned.split("/") if seg and seg not in (".", "..")]
        if not segments:
            return ""
        if scheme == "file":
            last = segments[-1]
            return "" if last.lower() in ("tmp", "temp") else last
        if scheme in ("http", "https", "ssh", "git", "git+https", "git+http", "git+ssh"):
            return "/".join(segments)
        return ""
    if "\\" not in raw:
        match = _SCP_REMOTE_RE.match(raw)
        if match:
            cleaned = _strip_dot_git(match.group("path"))
            segments = [seg for seg in cleaned.split("/") if seg and seg not in (".", "..")]
            if segments:
                return "/".join(segments)
    local_clean = _strip_dot_git(raw.replace("\\", "/"))
    base = Path(local_clean).name.strip()
    if base and base not in (".", "..") and base.lower() not in ("tmp", "temp"):
        return base
    return ""


def _read_git_remote_url(git_marker: Path) -> str:
    git_dir = git_marker
    if git_marker.is_file():
        try:
            lines = git_marker.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        if not lines or not lines[0].lower().startswith("gitdir:"):
            return ""
        rel = lines[0].split(":", 1)[1].strip()
        try:
            git_dir = (git_marker.parent / rel).resolve()
        except OSError:
            return ""
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            rel_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if rel_common:
                git_dir = (git_dir / rel_common).resolve()
        except OSError:
            pass
    cfg_path = git_dir / "config"
    if not cfg_path.is_file():
        return ""
    try:
        raw_cfg = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    in_origin = False
    in_any_remote = False
    fallback_url = ""
    for line in raw_cfg.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            header_low = stripped[1:-1].strip().lower()
            in_origin = header_low == 'remote "origin"'
            in_any_remote = header_low.startswith('remote "')
            continue
        if (in_origin or in_any_remote) and "=" in stripped:
            key, val = stripped.split("=", 1)
            if key.strip().lower() == "url":
                cleaned_val = val.strip().strip('"')
                if in_origin and cleaned_val:
                    return cleaned_val
                if in_any_remote and cleaned_val and not fallback_url:
                    fallback_url = cleaned_val
    return fallback_url


def derive_workspace_hint(payload: Mapping[str, Any]) -> str:
    candidates: list[str] = []
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidates.append(cwd.strip())

    for raw in candidates:
        try:
            expanded = Path(raw).expanduser()
            if not expanded.exists():
                continue
            target = expanded.resolve()
        except (OSError, RuntimeError):
            continue
        if target.is_file():
            target = target.parent
        if _is_ignored_workspace_dir(target):
            continue

        cur = target
        while not _is_ignored_workspace_dir(cur):
            marker = cur / ".git"
            if marker.exists():
                remote_url = _read_git_remote_url(marker)
                remote_hint = _parse_git_remote_hint(remote_url) if remote_url else ""
                return remote_hint or cur.name
            if cur.parent == cur:
                break
            cur = cur.parent
        return target.name
    return ""


def build_session_context_hint(payload: Mapping[str, Any]) -> str:
    ws_hint = " ".join(derive_workspace_hint(payload).split())
    raw_user = payload.get("lastUserInput")
    user_hint = " ".join(_clean_user_input(raw_user).split()) if isinstance(raw_user, str) else ""
    if ws_hint and user_hint:
        repo_base = Path(ws_hint).name.lower()
        if repo_base and repo_base in user_hint.lower():
            return user_hint[:500]
        return f"{ws_hint} {user_hint}"[:500]
    return (ws_hint or user_hint)[:500]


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

        context_hint = build_session_context_hint(payload)
        client = CloudMemoryClient(timeout_seconds=1.5)
        ctx, meta = client.cloud_boot(
            timeout_s=1.5,
            flush_first=False,
            context_hint=context_hint,
        )
        _emit({"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]})
        _diag("cloud_context_injected", has_hint=bool(context_hint), **meta)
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
