#!/usr/bin/env python3
"""Safe, idempotent JSON merge patcher for DX4600 openclaw.json.

Adds the hakimi-memory Streamable HTTP MCP server entry (and optionally enables
gateway.http.endpoints.chatCompletions for hakimi-memory Priority-1 summarizer)
without disturbing any existing OpenClaw configuration.

Pure Python 3.9+ standard library only. NEVER logs or echoes raw tokens.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_MCP_URL = "http://hakimi-memory:12150/mcp"


def build_mcp_entry(url: str, token_value: str) -> dict[str, Any]:
    return {
        "transport": "streamable-http",
        "url": url.rstrip("/"),
        "headers": {
            "Authorization": f"Bearer {token_value}",
        },
        "supportsParallelToolCalls": True,
        "connectionTimeoutMs": 10000,
        "requestTimeoutMs": 30000,
    }


def apply_patch_dict(
    config: dict[str, Any],
    *,
    mcp_url: str = DEFAULT_MCP_URL,
    token_value: str = "${HAKIMI_TOKEN_OPENCLAW_OWNER}",
    server_name: str = "hakimi-memory",
    enable_chat_completions: bool = False,
) -> dict[str, Any]:
    """Return a deep-copied patched openclaw.json dict without mutating input."""
    patched = copy.deepcopy(config)
    mcp_section = patched.setdefault("mcp", {})
    if not isinstance(mcp_section, dict):
        raise ValueError("Existing openclaw.json 'mcp' key is not an object")
    servers = mcp_section.setdefault("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Existing openclaw.json 'mcp.servers' key is not an object")
    servers[server_name] = build_mcp_entry(mcp_url, token_value)

    if enable_chat_completions:
        gw = patched.setdefault("gateway", {})
        if not isinstance(gw, dict):
            raise ValueError("Existing openclaw.json 'gateway' key is not an object")
        http_cfg = gw.setdefault("http", {})
        if not isinstance(http_cfg, dict):
            raise ValueError("Existing openclaw.json 'gateway.http' key is not an object")
        endpoints = http_cfg.setdefault("endpoints", {})
        if not isinstance(endpoints, dict):
            raise ValueError("Existing openclaw.json 'gateway.http.endpoints' key is not an object")
        cc = endpoints.setdefault("chatCompletions", {})
        if not isinstance(cc, dict):
            raise ValueError(
                "Existing openclaw.json 'gateway.http.endpoints.chatCompletions' "
                "key is not an object"
            )
        cc["enabled"] = True

    return patched


def _atomic_write_preserving_mode(path: Path, content: str) -> None:
    mode = None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    fd, tmp_name = tempfile.mkstemp(prefix=".openclaw-", suffix=".tmp", dir=str(path.parent))
    try:
        if os.name == "posix" and mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Path to openclaw.json")
    parser.add_argument("--mcp-url", default=DEFAULT_MCP_URL)
    parser.add_argument("--server-name", default="hakimi-memory")
    parser.add_argument(
        "--token-env",
        default="HAKIMI_TOKEN_OPENCLAW_OWNER",
        help="Environment variable holding openclaw_owner Bearer token",
    )
    parser.add_argument(
        "--use-placeholder",
        action="store_true",
        help="Write ${HAKIMI_TOKEN_OPENCLAW_OWNER} placeholder instead of expanding env var",
    )
    parser.add_argument(
        "--enable-chat-completions",
        action="store_true",
        help="Also set gateway.http.endpoints.chatCompletions.enabled = true",
    )
    parser.add_argument("--backup", action="store_true", default=True)
    parser.add_argument("--no-backup", action="store_false", dest="backup")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        cfg_path = args.config.expanduser().resolve()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"openclaw.json not found: {cfg_path}")
        raw = cfg_path.read_text(encoding="utf-8")
        current = json.loads(raw)
        if not isinstance(current, dict):
            raise ValueError("openclaw.json root must be a JSON object")

        if args.use_placeholder:
            token_value = f"${{{args.token_env}}}"
        else:
            token_value = (os.environ.get(args.token_env) or "").strip()
            if not token_value:
                raise ValueError(
                    f"Environment variable {args.token_env} is empty "
                    "(pass --use-placeholder to write a template)"
                )

        patched = apply_patch_dict(
            current,
            mcp_url=args.mcp_url,
            token_value=token_value,
            server_name=args.server_name,
            enable_chat_completions=bool(args.enable_chat_completions),
        )
        summary = {
            "config": str(cfg_path),
            "server_name": args.server_name,
            "mcp_url": args.mcp_url.rstrip("/"),
            "chat_completions_enabled": bool(args.enable_chat_completions),
            "token_mode": "placeholder" if args.use_placeholder else f"env:{args.token_env}",
            "dry_run": bool(args.dry_run),
        }
        if args.dry_run:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        backup_path = None
        if args.backup:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup_path = cfg_path.with_name(f"{cfg_path.name}.bak-{stamp}")
            shutil.copy2(cfg_path, backup_path)
            summary["backup"] = str(backup_path)

        rendered = json.dumps(patched, ensure_ascii=False, indent=2) + "\n"
        _atomic_write_preserving_mode(cfg_path, rendered)
        summary["applied"] = True
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
