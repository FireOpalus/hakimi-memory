#!/usr/bin/env python3
"""Zero-dependency Python 3.9+ stdio MCP bridge with 4-tier auto-routing.

Speaks MCP JSON-RPC 2.0 over newline-delimited stdin/stdout so Antigravity
always gets LAN -> P2P Mesh -> KR HTTPS -> Local SQLite hot-cache failover
without placing Bearer tokens in mcp_config.json.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from mac_cli.client import HakimiMemoryClient
    from mac_cli.config import CLIENT_VERSION, ClientConfig
    from mac_cli.router import HttpError
else:
    from .client import HakimiMemoryClient
    from .config import CLIENT_VERSION, ClientConfig
    from .router import HttpError

MCP_PROTOCOL_VERSION = "2025-03-26"

OFFLINE_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "memory_recall",
        "description": (
            "4-way hybrid semantic + lexical (FTS5 CJK) + 1-hop entity graph + recency "
            "recall across Zone 2 Owner memory (falls back to local hot cache when offline). "
            'For original words use layers ["events"]. Fetch surrounding turns with '
            "memory_read_conversation or exact turns by ID with memory_get_evidence."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                "time_range": {
                    "type": "object",
                    "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
                },
                "source_clients": {"type": "array", "items": {"type": "string"}},
                "layers": {"type": "array", "items": {"type": "string"}},
                "include_evidence": {"type": "boolean", "default": False},
                "expand_hops": {"type": "integer", "minimum": 0, "maximum": 1, "default": 1},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_read_conversation",
        "description": (
            "Read full, unmodified owner turns around a recalled event, in order. Stops "
            "at ambiguous links. No model call. To continue forward, pass next_event_id as "
            "event_id with before=0 and preserve any time_range used in recall."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "minLength": 1},
                "before": {"type": "integer", "minimum": 0, "maximum": 10, "default": 2},
                "after": {"type": "integer", "minimum": 0, "maximum": 10, "default": 2},
                "time_range": {
                    "type": "object",
                    "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
                },
            },
            "required": ["event_id"],
        },
    },
    {
        "name": "memory_review_conversation",
        "description": (
            "Only on explicit request for a whole conversation review, generate a cited "
            "summary from all turns sharing the given event's private session. Calls the "
            "configured owner model. Does not save a summary or change facts. If status is "
            "processing, retry with the same event_id after poll_after_seconds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "minLength": 1}},
            "required": ["event_id"],
        },
    },
    {
        "name": "memory_get_evidence",
        "description": "Fetch exact immutable Layer 0 verbatim dialogue events (mem_*) by ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}},
                "include_amendments": {"type": "boolean", "default": True},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "memory_add_note",
        "description": "Add an evergreen notebook memo or categorized /notes document.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "section": {"type": "string"},
                "content": {"type": "string"},
                "title": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "slug": {"type": "string"},
            },
            "required": ["section", "content"],
        },
    },
    {
        "name": "memory_record_experience",
        "description": "Record a cross-client milestone or discovery.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "topic": {"type": "string"},
                "entities": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "source": {"type": "string"},
                "visibility": {"type": "string", "default": "owner_private"},
                "dedupe_key": {"type": "string"},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "memory_list_recent",
        "description": (
            "List recent cross-client interactions with [AGY]/[QQ]/[TG]/[Hermes] badges."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20},
                "source_filter": {"type": "string"},
                "archive_state": {"type": "string", "default": "active"},
            },
        },
    },
    {
        "name": "memory_status",
        "description": (
            "Inspect hakimi-memory health, routing tier, vector coverage, "
            "cache freshness, and outbox depth."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_amend_event",
        "description": "Attach a non-destructive annotation to an immutable Layer 0 event.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "content": {"type": "string"},
                "kind": {"type": "string", "default": "note"},
            },
            "required": ["event_id", "content"],
        },
    },
    {
        "name": "memory_latest_focus",
        "description": (
            "Return top distinct active conversation threads across clients "
            "([AGY]/[QQ]/[TG]/[Hermes]) with chronological tail turns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit_threads": {"type": "integer", "minimum": 1, "maximum": 10, "default": 4},
                "turns_per_thread": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                "source_clients": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "memory_entity_timeline",
        "description": (
            "Trace the chronological bi-temporal evolution timeline and supersession chains "
            "for an entity across semantic facts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity": {"type": "string", "minLength": 1},
                "include_evidence": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["entity"],
        },
    },
]

_RAMDISK_QUERY_TOOLS = frozenset({"memory_recall", "memory_latest_focus", "memory_entity_timeline"})
_WRITE_MUTATION_TOOLS = frozenset(
    {"memory_add_note", "memory_record_experience", "memory_amend_event"}
)


def _extract_mcp_result_payload(result_obj: Any) -> dict[str, Any] | None:
    if not isinstance(result_obj, dict) or result_obj.get("isError"):
        return None
    content = result_obj.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        raw_text = content[0].get("text")
        if isinstance(raw_text, str) and raw_text.strip():
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                return None
    return None


def _tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class McpStdioBridge:
    """Routes MCP JSON-RPC requests through HakimiMemoryClient with offline degradation."""

    def __init__(self, client: HakimiMemoryClient) -> None:
        self.client = client

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications carry no id and expect no response.
        if req_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hakimi-memory-bridge", "version": CLIENT_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            try:
                remote = self.client.mcp_call(
                    {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}}
                )
                if isinstance(remote.get("result"), dict) and isinstance(
                    remote["result"].get("tools"), list
                ):
                    return {"jsonrpc": "2.0", "id": req_id, "result": remote["result"]}
            except HttpError:
                pass
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": OFFLINE_TOOL_DEFINITIONS}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            cursor_token = ""
            if tool_name in _RAMDISK_QUERY_TOOLS and self.client.ramdisk.enabled:
                cursor_token = self.client.known_cursor_token()
                cached_payload = self.client.ramdisk.get_query(
                    f"mcp_{tool_name}",
                    tool_args,
                    cursor_token=cursor_token,
                )
                if cached_payload is not None:
                    cached_payload["from_ramdisk_cache"] = True
                    if tool_name == "memory_recall":
                        self.client.ramdisk.write_latest_recall(cached_payload)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": _tool_result(cached_payload),
                    }
            try:
                remote = self.client.mcp_call(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": tool_args},
                    }
                )
                if "result" in remote:
                    res_obj = remote["result"]
                    if tool_name in _RAMDISK_QUERY_TOOLS and self.client.ramdisk.enabled:
                        extracted = _extract_mcp_result_payload(res_obj)
                        if extracted is not None:
                            self.client.ramdisk.put_query(
                                f"mcp_{tool_name}",
                                tool_args,
                                extracted,
                                cursor_token=cursor_token or self.client.known_cursor_token(),
                                is_recall=(tool_name == "memory_recall"),
                            )
                    elif (
                        tool_name in _WRITE_MUTATION_TOOLS
                        and isinstance(res_obj, dict)
                        and not res_obj.get("isError")
                    ):
                        self.client.ramdisk.bump_write_generation()
                    return {"jsonrpc": "2.0", "id": req_id, "result": res_obj}
                if "error" in remote:
                    return {"jsonrpc": "2.0", "id": req_id, "error": remote["error"]}
            except HttpError as exc:
                if not exc.retryable and exc.status not in (0, 401):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": _tool_result(
                            {"error": str(exc), "code": exc.code, "status": exc.status},
                            is_error=True,
                        ),
                    }
                fallback = self._offline_tool_call(
                    tool_name, tool_args, reason=exc.code or str(exc)
                )
                return {"jsonrpc": "2.0", "id": req_id, "result": fallback}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _offline_tool_call(self, name: str, args: dict[str, Any], *, reason: str) -> dict[str, Any]:
        if name == "memory_recall":
            query = str(args.get("query") or "")
            top_k = int(args.get("top_k") or 8)
            layers = args.get("layers") if isinstance(args.get("layers"), list) else None
            source_clients = (
                args.get("source_clients") if isinstance(args.get("source_clients"), list) else None
            )
            items = self.client.cache.search(
                query,
                limit=top_k,
                layers=layers,
                source_clients=source_clients,
            )
            offline_payload = {
                "query": query,
                "offline": True,
                "fallback_reason": reason,
                "items": items,
            }
            self.client.ramdisk.write_latest_recall(offline_payload)
            return _tool_result(offline_payload)
        if name == "memory_latest_focus":
            limit_threads = int(args.get("limit_threads") or 4)
            turns_per_thread = int(args.get("turns_per_thread") or 2)
            source_clients = (
                [str(x) for x in args["source_clients"] if str(x).strip()]
                if isinstance(args.get("source_clients"), list)
                else None
            )
            focus = self.client.cache.latest_focus(
                limit_threads=limit_threads,
                turns_per_thread=turns_per_thread,
                source_clients=source_clients,
                pending_outbox_events=self.client.outbox.pending_events(limit=50),
                ramdisk_dir=self.client.config.ramdisk_dir,
            )
            return _tool_result({"offline": True, "fallback_reason": reason, **focus})
        if name == "memory_entity_timeline":
            entity = str(args.get("entity") or "")
            include_ev = bool(args.get("include_evidence", False))
            limit_tl = int(args.get("limit") or 50)
            tl = self.client.cache.entity_timeline(
                entity,
                include_evidence=include_ev,
                limit=limit_tl,
            )
            return _tool_result({"offline": True, "fallback_reason": reason, **tl})
        if name == "memory_read_conversation":
            return _tool_result(
                {
                    "offline": True,
                    "error": "server_unreachable_for_conversation_read",
                    "tool": name,
                    "fallback_reason": reason,
                    "hint": (
                        "Use memory_get_evidence or memory_list_recent "
                        "to read cached events while offline."
                    ),
                },
                is_error=True,
            )
        if name == "memory_review_conversation":
            return _tool_result(
                {
                    "offline": True,
                    "error": "server_unreachable_for_review",
                    "tool": name,
                    "fallback_reason": reason,
                },
                is_error=True,
            )
        if name == "memory_list_recent":
            limit = int(args.get("limit") or 20)
            source_filter = args.get("source_filter")
            items = self.client.cache.list_recent(
                limit=limit,
                source_filter=str(source_filter) if source_filter else None,
                pending_outbox_events=self.client.outbox.pending_events(limit=50),
            )
            return _tool_result(
                {"offline": True, "fallback_reason": reason, "items": list(reversed(items))}
            )
        if name == "memory_get_evidence":
            ids = [str(x) for x in (args.get("ids") or [])]
            return _tool_result(
                {
                    "offline": True,
                    "fallback_reason": reason,
                    "items": self.client.cache.get_evidence(ids),
                }
            )
        if name == "memory_status":
            return _tool_result(
                {
                    "offline": True,
                    "fallback_reason": reason,
                    "hot_cache": self.client.cache.stats(),
                    "outbox": self.client.outbox.counts(),
                }
            )
        return _tool_result(
            {
                "offline": True,
                "error": "server_unreachable_for_write",
                "tool": name,
                "fallback_reason": reason,
            },
            is_error=True,
        )

    def serve_forever(self, stdin=None, stdout=None) -> int:  # noqa: ANN001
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
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
        return 0


def main() -> int:
    client = HakimiMemoryClient(ClientConfig.load())
    return McpStdioBridge(client).serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
