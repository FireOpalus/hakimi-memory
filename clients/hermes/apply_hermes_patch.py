#!/usr/bin/env python3
"""Safe, idempotent, comment-preserving YAML patcher for DX4600 Hermes config.yaml.

Adds or updates the `mcp_servers.hakimi-memory` Streamable HTTP MCP server entry
without stripping comments or disturbing any existing Hermes configuration.

By default writes `${HAKIMI_TOKEN_HERMES_OWNER}` so Hermes resolves the Bearer token
from HERMES_HOME/.env (/opt/data/.env) at runtime without storing raw tokens in
config.yaml. Pass `--inline-token` to expand the environment variable instead.

Pure Python 3.9+ standard library only (validates with PyYAML if installed).
NEVER logs or echoes raw tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_MCP_URL = "http://hakimi-memory:12150/mcp"
DEFAULT_SERVER_NAME = "hakimi-memory"
DEFAULT_TOKEN_ENV = "HAKIMI_TOKEN_HERMES_OWNER"
_SAFE_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _yaml_double_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _format_server_lines(
    server_name: str,
    *,
    mcp_url: str,
    token_value: str,
    timeout: int = 30,
    indent: int = 2,
) -> list[str]:
    if not _SAFE_SERVER_NAME_RE.match(server_name):
        raise ValueError(f"Unsafe MCP server name: {server_name!r}")
    p0 = " " * indent
    p1 = " " * (indent + 2)
    p2 = " " * (indent + 4)
    return [
        f"{p0}{server_name}:\n",
        f"{p1}url: {_yaml_double_quote(mcp_url.rstrip('/'))}\n",
        f"{p1}headers:\n",
        f"{p2}Authorization: {_yaml_double_quote(f'Bearer {token_value}')}\n",
        f"{p1}timeout: {int(timeout)}\n",
    ]


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def apply_patch_text(
    raw_yaml: str,
    *,
    mcp_url: str = DEFAULT_MCP_URL,
    token_value: str = "${HAKIMI_TOKEN_HERMES_OWNER}",
    server_name: str = DEFAULT_SERVER_NAME,
    timeout: int = 30,
) -> str:
    """Insert or update `mcp_servers.<server_name>` while preserving comments and formatting."""
    if "\r\n" in raw_yaml:
        newline = "\r\n"
        lines = [line + "\n" for line in raw_yaml.replace("\r\n", "\n").splitlines()]
    else:
        newline = "\n"
        lines = raw_yaml.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"

    # Find uncommented top-level `mcp_servers:` key.
    mcp_idx: int | None = None
    top_re = re.compile(r"^mcp_servers\s*:(.*)$")
    for idx, line in enumerate(lines):
        if top_re.match(line):
            mcp_idx = idx
            break

    if mcp_idx is None:
        # Append a new top-level `mcp_servers:` section cleanly at EOF.
        out = list(lines)
        if out and out[-1].strip():
            out.append("\n")
        out.append("mcp_servers:\n")
        out.extend(
            _format_server_lines(
                server_name,
                mcp_url=mcp_url,
                token_value=token_value,
                timeout=timeout,
                indent=2,
            )
        )
        rendered = "".join(out)
    else:
        m = top_re.match(lines[mcp_idx])
        assert m is not None
        inline_rest = m.group(1).split("#", 1)[0].strip()
        if inline_rest not in ("", "{}", "null", "~"):
            raise ValueError(
                f"Existing top-level 'mcp_servers' has unsupported inline value: {inline_rest!r}"
            )

        # Determine section end: first non-blank, non-comment line at indent 0.
        sec_end = len(lines)
        for idx in range(mcp_idx + 1, len(lines)):
            if not _is_blank_or_comment(lines[idx]) and _leading_spaces(lines[idx]) == 0:
                sec_end = idx
                break

        # Detect existing child indentation and whether server_name already exists.
        child_indent = 2
        entry_start: int | None = None
        entry_indent: int | None = None
        child_key_re = re.compile(r"^(\s+)([A-Za-z0-9_.\"-]+)\s*:")
        for idx in range(mcp_idx + 1, sec_end):
            line = lines[idx]
            if _is_blank_or_comment(line):
                continue
            cm = child_key_re.match(line)
            if not cm:
                continue
            ind = len(cm.group(1))
            key = cm.group(2).strip('"').strip("'")
            if entry_start is None and ind > 0:
                if child_indent == 2 and idx == mcp_idx + 1:
                    child_indent = ind
            if key == server_name and (entry_indent is None or ind <= child_indent):
                entry_start = idx
                entry_indent = ind
                child_indent = ind
                break

        # Normalize `mcp_servers: {}` or `mcp_servers: null` to `mcp_servers:\n`.
        header_line = "mcp_servers:\n"
        new_entry = _format_server_lines(
            server_name,
            mcp_url=mcp_url,
            token_value=token_value,
            timeout=timeout,
            indent=child_indent,
        )

        if entry_start is not None and entry_indent is not None:
            # Find the end of the existing server_name block.
            entry_end = entry_start + 1
            while entry_end < sec_end:
                ln = lines[entry_end]
                if not _is_blank_or_comment(ln) and _leading_spaces(ln) <= entry_indent:
                    break
                entry_end += 1
            # Preserve any trailing blank/comment lines before next sibling or section.
            while entry_end > entry_start + 1 and _is_blank_or_comment(lines[entry_end - 1]):
                entry_end -= 1
            out = (
                lines[:mcp_idx]
                + [header_line]
                + lines[mcp_idx + 1 : entry_start]
                + new_entry
                + lines[entry_end:]
            )
        else:
            # Insert right after the last non-blank content line inside `mcp_servers:`.
            insert_at = sec_end
            while insert_at > mcp_idx + 1 and _is_blank_or_comment(lines[insert_at - 1]):
                insert_at -= 1
            out = (
                lines[:mcp_idx]
                + [header_line]
                + lines[mcp_idx + 1 : insert_at]
                + new_entry
                + lines[insert_at:]
            )
        rendered = "".join(out)

    # Best-effort YAML validation when PyYAML is available in the environment.
    try:
        import yaml  # type: ignore[import-untyped]

        parsed = yaml.safe_load(rendered)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("mcp_servers"), dict):
            raise ValueError("Patched config.yaml failed YAML structure validation")
        entry = parsed["mcp_servers"].get(server_name)
        if not isinstance(entry, dict) or entry.get("url") != mcp_url.rstrip("/"):
            raise ValueError("Patched mcp_servers entry failed YAML validation")
    except ImportError:
        pass

    if newline == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    return rendered


def _atomic_write_preserving_mode(path: Path, content: str) -> None:
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    fd, tmp_name = tempfile.mkstemp(prefix=".hermes-cfg-", suffix=".tmp", dir=str(path.parent))
    try:
        if os.name == "posix":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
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
    parser.add_argument("--config", type=Path, required=True, help="Path to Hermes config.yaml")
    parser.add_argument("--mcp-url", default=DEFAULT_MCP_URL)
    parser.add_argument("--server-name", default=DEFAULT_SERVER_NAME)
    parser.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help="Environment variable name holding hermes_owner Bearer token",
    )
    parser.add_argument(
        "--inline-token",
        action="store_true",
        help="Expand env var inline instead of writing ${TOKEN_ENV} placeholder",
    )
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--backup", action="store_true", default=True)
    parser.add_argument("--no-backup", action="store_false", dest="backup")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        cfg_path = args.config.expanduser().resolve()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Hermes config.yaml not found: {cfg_path}")
        raw = cfg_path.read_text(encoding="utf-8")

        if args.inline_token:
            token_value = (os.environ.get(args.token_env) or "").strip()
            if not token_value:
                raise ValueError(
                    f"Environment variable {args.token_env} is empty "
                    "(omit --inline-token to write a ${VAR} placeholder)"
                )
        else:
            token_value = f"${{{args.token_env}}}"

        rendered = apply_patch_text(
            raw,
            mcp_url=args.mcp_url,
            token_value=token_value,
            server_name=args.server_name,
            timeout=args.timeout,
        )
        token_mode = (
            f"inline:{args.token_env}" if args.inline_token else f"env-ref:${{{args.token_env}}}"
        )
        summary = {
            "config": str(cfg_path),
            "server_name": args.server_name,
            "mcp_url": args.mcp_url.rstrip("/"),
            "token_mode": token_mode,
            "changed": rendered != raw,
            "dry_run": bool(args.dry_run),
        }
        if args.dry_run:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if args.backup:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup_path = cfg_path.with_name(f"{cfg_path.name}.bak-{stamp}")
            shutil.copy2(cfg_path, backup_path)
            summary["backup"] = str(backup_path)

        _atomic_write_preserving_mode(cfg_path, rendered)
        summary["applied"] = True
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
