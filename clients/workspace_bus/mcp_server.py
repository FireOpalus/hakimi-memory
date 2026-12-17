#!/usr/bin/env python3
"""Minimal zero-dependency MCP JSON-RPC 2.0 stdio server for the Workspace Bus.

Follows `clients/mac_cli/mcp_stdio_bridge.py` conventions (Python 3.9+ stdlib only)
and exposes: `bus_brief`, `bus_post`, `bus_read`, `bus_claim`, `bus_renew`, `bus_release`.
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from workspace_bus import BUS_VERSION
    from workspace_bus.store import VALID_KINDS, RamdiskUnavailableError, WorkspaceBus
else:
    from . import BUS_VERSION
    from .store import VALID_KINDS, RamdiskUnavailableError, WorkspaceBus

MCP_PROTOCOL_VERSION = "2025-03-26"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "bus_brief",
        "description": (
            "Fetch compact Workspace Bus session briefing: storage_mode, ramdisk_available, "
            "active leases, recent high-signal cards, and counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 12},
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "allow_disk_fallback": {"type": "boolean"},
            },
        },
    },
    {
        "name": "bus_post",
        "description": (
            "Explicitly publish a credential-redacted coordination card to the local "
            "Workspace Bus (idempotent per workspace when dedupe_key is set)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "harness": {"type": "string", "minLength": 1},
                "kind": {"type": "string", "enum": list(VALID_KINDS)},
                "summary": {"type": "string", "minLength": 1},
                "body": {"type": "string", "default": ""},
                "files": {"type": "array", "items": {"type": "string"}},
                "commit_sha": {"type": "string", "default": ""},
                "refs": {"type": "array", "items": {"type": "string"}},
                "conversation_id": {"type": "string", "default": ""},
                "tags": {"type": "array", "items": {"type": "string"}},
                "dedupe_key": {"type": "string"},
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "allow_disk_fallback": {"type": "boolean"},
            },
            "required": ["harness", "kind", "summary"],
        },
    },
    {
        "name": "bus_read",
        "description": (
            "Read Workspace Bus messages chronologically after `since` cursor with "
            "optional kind, harness, and unpromoted_only filters."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 30},
                "kind": {"type": "string", "enum": list(VALID_KINDS)},
                "harness": {"type": "string"},
                "unpromoted_only": {"type": "boolean", "default": False},
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "allow_disk_fallback": {"type": "boolean"},
            },
        },
    },
    {
        "name": "bus_claim",
        "description": (
            "Claim exclusive path-prefix lease(s) on the Workspace Bus and return an "
            "opaque lease_token (shown once). Distinct instance_ids conflict atomically "
            "even within the same harness unless force=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "harness": {"type": "string", "minLength": 1},
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
                "ttl": {"type": "number", "exclusiveMinimum": 0, "default": 1800},
                "worktree": {"type": "string", "default": ""},
                "branch": {"type": "string", "default": ""},
                "intent": {"type": "string", "default": ""},
                "instance_id": {"type": "string"},
                "owner_pid": {"type": "integer", "minimum": 1},
                "lease_token": {"type": "string"},
                "force": {"type": "boolean", "default": False},
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "allow_disk_fallback": {"type": "boolean"},
            },
            "required": ["harness", "paths"],
        },
    },
    {
        "name": "bus_renew",
        "description": (
            "Renew an active Workspace Bus lease TTL (verifies lease_token unless force=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lease_id": {"type": "string", "minLength": 1},
                "lease_token": {"type": "string"},
                "ttl": {"type": "number", "exclusiveMinimum": 0, "default": 1800},
                "force": {"type": "boolean", "default": False},
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "allow_disk_fallback": {"type": "boolean"},
            },
            "required": ["lease_id"],
        },
    },
    {
        "name": "bus_release",
        "description": (
            "Release active Workspace Bus lease(s) by lease_id, instance_id, and/or harness "
            "(verifies lease_token unless force=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lease_id": {"type": "string"},
                "lease_token": {"type": "string"},
                "instance_id": {"type": "string"},
                "harness": {"type": "string"},
                "force": {"type": "boolean", "default": False},
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "allow_disk_fallback": {"type": "boolean"},
            },
        },
    },
]


def _tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _require_int(value: Any, *, field: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    return value


def _require_opt_int(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    return value


def _require_float(value: Any, *, field: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{field} must be a finite number")
    return val


def _require_bool(value: Any, *, field: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def _require_opt_bool(value: Any, *, field: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def _require_str(value: Any, *, field: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def _require_opt_str(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def _require_str_list(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array of strings")
    return value


class WorkspaceBusMcpServer:
    """JSON-RPC 2.0 MCP stdio server wrapping WorkspaceBus."""

    def __init__(
        self,
        bus: WorkspaceBus | None = None,
        *,
        bus_dir: str | Path | None = None,
        allow_disk_fallback: bool | None = None,
    ) -> None:
        self._default_bus = bus
        if bus is not None:
            self._bus_dir: str | Path | None = (
                bus.bus_dir if bus.storage_mode == "explicit_dir" else None
            )
            if allow_disk_fallback is not None:
                self._allow_disk_fallback: bool | None = allow_disk_fallback
            elif bus.storage_mode == "disk_fallback":
                self._allow_disk_fallback = True
            else:
                self._allow_disk_fallback = None
        else:
            self._bus_dir = bus_dir
            self._allow_disk_fallback = allow_disk_fallback

    def _resolve_bus(self, args: dict[str, Any]) -> WorkspaceBus:
        ws_override = _require_opt_str(args.get("workspace_id"), field="workspace_id")
        cwd_override = _require_opt_str(args.get("cwd"), field="cwd")
        fallback_override = _require_opt_bool(
            args.get("allow_disk_fallback"), field="allow_disk_fallback"
        )
        effective_fallback = (
            fallback_override if fallback_override is not None else self._allow_disk_fallback
        )
        if ws_override or cwd_override or fallback_override is not None:
            return WorkspaceBus(
                workspace_id=ws_override or None,
                cwd=cwd_override or None,
                bus_dir=self._bus_dir,
                allow_disk_fallback=effective_fallback,
            )
        if self._default_bus is None:
            self._default_bus = WorkspaceBus(
                bus_dir=self._bus_dir,
                allow_disk_fallback=effective_fallback,
            )
        return self._default_bus

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        has_id = "id" in msg
        req_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        # Per JSON-RPC 2.0, notifications omit `id` and expect no response.
        # Also suppress explicit-null `notifications/*` MCP messages.
        if not has_id or (req_id is None and method.startswith("notifications/")):
            return None

        params_raw = msg.get("params")
        if params_raw is None:
            params: dict[str, Any] = {}
        elif isinstance(params_raw, dict):
            params = params_raw
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: expected object"},
            }

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hakimi-workspace-bus", "version": BUS_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: missing tool name"},
                }
            raw_args = params.get("arguments")
            if raw_args is None:
                tool_args: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                tool_args = raw_args
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: arguments must be object",
                    },
                }
            result = self._dispatch_tool(tool_name, tool_args)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            bus = self._resolve_bus(args)

            if name == "bus_brief":
                limit = _require_int(args.get("limit"), field="limit", default=12)
                return _tool_result(bus.brief(limit=limit))

            if name == "bus_post":
                harness = _require_str(args.get("harness"), field="harness")
                kind = _require_str(args.get("kind"), field="kind")
                summary = _require_str(args.get("summary"), field="summary")
                body = _require_str(args.get("body"), field="body", default="")
                files = _require_str_list(args.get("files"), field="files")
                commit_sha = _require_str(args.get("commit_sha"), field="commit_sha", default="")
                refs = _require_str_list(args.get("refs"), field="refs")
                conversation_id = _require_str(
                    args.get("conversation_id"), field="conversation_id", default=""
                )
                tags = _require_str_list(args.get("tags"), field="tags")
                dedupe_key = _require_opt_str(args.get("dedupe_key"), field="dedupe_key")
                res = bus.post(
                    harness=harness,
                    kind=kind,
                    summary=summary,
                    body=body,
                    files=files,
                    commit_sha=commit_sha,
                    refs=refs,
                    conversation_id=conversation_id,
                    tags=tags,
                    dedupe_key=dedupe_key,
                )
                return _tool_result(res)

            if name == "bus_read":
                since = _require_int(args.get("since"), field="since", default=0)
                limit = _require_int(args.get("limit"), field="limit", default=30)
                kind = _require_opt_str(args.get("kind"), field="kind")
                harness = _require_opt_str(args.get("harness"), field="harness")
                unpromoted_only = _require_bool(
                    args.get("unpromoted_only"), field="unpromoted_only", default=False
                )
                res = bus.read(
                    since=since,
                    limit=limit,
                    kind=kind,
                    harness=harness,
                    unpromoted_only=unpromoted_only,
                )
                return _tool_result(res)

            if name == "bus_claim":
                harness = _require_str(args.get("harness"), field="harness")
                paths = _require_str_list(args.get("paths"), field="paths")
                ttl = _require_float(args.get("ttl"), field="ttl", default=1800.0)
                worktree = _require_str(args.get("worktree"), field="worktree", default="")
                branch = _require_str(args.get("branch"), field="branch", default="")
                intent = _require_str(args.get("intent"), field="intent", default="")
                instance_id = _require_opt_str(args.get("instance_id"), field="instance_id")
                owner_pid = _require_opt_int(args.get("owner_pid"), field="owner_pid")
                lease_token = _require_opt_str(args.get("lease_token"), field="lease_token")
                force = _require_bool(args.get("force"), field="force", default=False)
                res = bus.claim(
                    harness=harness,
                    paths=paths,
                    ttl=ttl,
                    worktree=worktree,
                    branch=branch,
                    intent=intent,
                    force=force,
                    instance_id=instance_id,
                    owner_pid=owner_pid,
                    lease_token=lease_token,
                )
                return _tool_result(res, is_error=not res["claimed"])

            if name == "bus_renew":
                lease_id = _require_str(args.get("lease_id"), field="lease_id")
                lease_token = _require_opt_str(args.get("lease_token"), field="lease_token")
                ttl = _require_float(args.get("ttl"), field="ttl", default=1800.0)
                force = _require_bool(args.get("force"), field="force", default=False)
                res = bus.renew(
                    lease_id=lease_id,
                    ttl=ttl,
                    lease_token=lease_token,
                    force=force,
                )
                return _tool_result(res, is_error=not res["renewed"])

            if name == "bus_release":
                lease_id = _require_opt_str(args.get("lease_id"), field="lease_id")
                lease_token = _require_opt_str(args.get("lease_token"), field="lease_token")
                instance_id = _require_opt_str(args.get("instance_id"), field="instance_id")
                harness = _require_opt_str(args.get("harness"), field="harness")
                force = _require_bool(args.get("force"), field="force", default=False)
                res = bus.release(
                    lease_id=lease_id,
                    harness=harness,
                    lease_token=lease_token,
                    instance_id=instance_id,
                    force=force,
                )
                return _tool_result(res, is_error=bool(res.get("error")))

            return _tool_result({"error": f"Unknown tool: {name}"}, is_error=True)
        except RamdiskUnavailableError as exc:
            return _tool_result({"error": str(exc), "code": exc.code}, is_error=True)
        except (ValueError, PermissionError, OSError, sqlite3.Error) as exc:
            return _tool_result({"error": str(exc)}, is_error=True)

    def serve_forever(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        in_stream = sys.stdin if stdin is None else stdin
        out_stream = sys.stdout if stdout is None else stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
                out_stream.write(json.dumps(err, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue
            if not isinstance(msg, dict):
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
                out_stream.write(json.dumps(err, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue
            try:
                resp = self.handle_message(msg)
            except Exception:
                if "id" in msg:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": msg.get("id"),
                        "error": {"code": -32603, "message": "Internal error"},
                    }
                else:
                    resp = None
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
        return 0


def main() -> int:
    return WorkspaceBusMcpServer().serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
