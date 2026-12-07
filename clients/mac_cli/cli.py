#!/usr/bin/env python3
"""hakimi-mem: Zero-dependency Python 3.9+ CLI for hakimi-memory.

Supports 4-tier auto-routing (LAN -> P2P Mesh -> KR HTTPS -> Offline SQLite),
hybrid recall, evidence inspection, immutable event amendments, hot-cache sync,
and offline outbox replay.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from mac_cli.client import HakimiMemoryClient
    from mac_cli.config import (
        DEFAULT_HTTPS_URL,
        DEFAULT_LAN_URL,
        ClientConfig,
        atomic_write_private,
        default_unified_config_path,
    )
    from mac_cli.router import HttpError
else:
    from .client import HakimiMemoryClient
    from .config import (
        DEFAULT_HTTPS_URL,
        DEFAULT_LAN_URL,
        ClientConfig,
        atomic_write_private,
        default_unified_config_path,
    )
    from .router import HttpError


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _cmd_init_config(args: argparse.Namespace) -> dict:
    target = (
        Path(args.config).expanduser().resolve() if args.config else default_unified_config_path()
    )
    if target.exists() and not args.force:
        raise FileExistsError(f"Config already exists: {target} (use --force to overwrite)")
    payload = {
        "mode": args.mode,
        "client_name": args.client_name,
        "endpoints": {
            "lan": args.lan_url,
            "mesh": args.mesh_url,
            "https": args.https_url,
        },
        "token_env": "HAKIMI_MEMORY_TOKEN",
        "token_file": str(target.parent / "token"),
        "probe_timeout_ms": 150,
        "https_probe_timeout_ms": 2000,
        "route_cache_ttl_seconds": 60,
        "session_start_timeout_seconds": 1.5,
        "max_context_chars": 32000,
        "max_notebook_chars": 6000,
        "inject_recent": 20,
        "timezone": "Asia/Shanghai",
    }
    atomic_write_private(target, _dump(payload))
    return {"written": str(target), "mode": args.mode, "permissions": "0600"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hakimi-mem", description=__doc__)
    parser.add_argument(
        "--config", help="Path to unified client config JSON (~/.hakimi-memory/config.json)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init-config", help="Create a 0600 ~/.hakimi-memory/config.json template"
    )
    p_init.add_argument("--mode", choices=("legacy", "unified"), default="legacy")
    p_init.add_argument("--client-name", default="antigravity_mac")
    p_init.add_argument("--lan-url", default=DEFAULT_LAN_URL)
    p_init.add_argument("--mesh-url", default="")
    p_init.add_argument("--https-url", default=DEFAULT_HTTPS_URL)
    p_init.add_argument("--force", action="store_true")

    for name in ("status", "doctor"):
        p_st = sub.add_parser(name, help="Show active route, server health, hot cache & outbox")
        p_st.add_argument("--probe", action="store_true", help="Bypass 60s route cache")

    sub.add_parser("route-probe", help="Probe all 4 routing tiers and print latency diagnostics")

    p_ctx = sub.add_parser("context", help="Fetch rendered SessionStart context (1.5s budget)")
    p_ctx.add_argument("--timeout", type=float, default=None)
    p_ctx.add_argument("--raw-meta", action="store_true", help="Print JSON with context + meta")

    p_sync = sub.add_parser(
        "sync-cache", help="Pull /v1/sync/hot-cache into ~/.hakimi-memory/cache.sqlite3"
    )
    p_sync.add_argument(
        "--full", action="store_true", help="Force full snapshot instead of cursor delta"
    )

    p_flush = sub.add_parser("flush-outbox", help="Replay pending offline turns idempotently")
    p_flush.add_argument("--batch-size", type=int, default=50)

    for name in ("recall", "search"):
        p_rec = sub.add_parser(
            name, help="Hybrid recall (FTS5 + vector + 1-hop RRF, offline fallback)"
        )
        p_rec.add_argument("query")
        p_rec.add_argument("--limit", type=int, default=10)
        p_rec.add_argument("--include-evidence", action="store_true")

    p_list = sub.add_parser("list-short", help="List active recent events")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--source-client", default=None)

    p_ev = sub.add_parser(
        "evidence", help="Fetch immutable Layer 0 events or Layer 2 episodes by ID"
    )
    p_ev.add_argument("ids", nargs="+")

    p_rec_turn = sub.add_parser("record", help="Record one dialogue turn (write-ahead outbox)")
    p_rec_turn.add_argument("--user")
    p_rec_turn.add_argument("--assistant")
    p_rec_turn.add_argument("--tag")
    p_rec_turn.add_argument("--timestamp")
    p_rec_turn.add_argument("--source")
    p_rec_turn.add_argument("--conversation-id", default="")
    p_rec_turn.add_argument(
        "--json-file", help="JSON with user/assistant/tag/timestamp/source; '-' for stdin"
    )

    p_note = sub.add_parser("note", help="Append an evergreen notebook memo or /notes document")
    p_note.add_argument("text", nargs="?")
    p_note.add_argument("--file", help="UTF-8 file, or '-' for stdin")
    p_note.add_argument("--section", default="manual_memo")
    p_note.add_argument("--title", default=None)
    p_note.add_argument("--slug", default=None)
    p_note.add_argument("--tag", action="append", default=[])
    p_note.add_argument("--pinned", action="store_true")

    p_amend = sub.add_parser(
        "amend", help="Attach a non-destructive amendment to an immutable event"
    )
    p_amend.add_argument("event_id")
    p_amend.add_argument("content")
    p_amend.add_argument(
        "--kind", choices=("note", "correction", "tag_override", "retraction_note"), default="note"
    )

    p_arch = sub.add_parser("archive", help="Trigger server-side DX4600 batch archival")
    p_arch.add_argument("--force", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init-config":
            print(_dump(_cmd_init_config(args)), end="")
            return 0

        cfg = ClientConfig.load(args.config)
        client = HakimiMemoryClient(cfg)

        if args.command in ("status", "doctor"):
            out = client.status(force_probe=bool(args.probe))
        elif args.command == "route-probe":
            out = {
                "probes": client.router.probe_all(),
                "selected": client.router.select_route(force_probe=True).to_dict(),
            }
        elif args.command == "context":
            ctx, meta = client.session_start_context(timeout_seconds=args.timeout)
            if args.raw_meta:
                out = {"meta": meta, "context": ctx}
            else:
                print(ctx)
                return 0
        elif args.command == "sync-cache":
            out = client.sync_hot_cache(force_full=bool(args.full))
        elif args.command == "flush-outbox":
            out = client.flush_outbox(batch_size=args.batch_size)
        elif args.command in ("recall", "search"):
            out = client.recall(
                args.query, top_k=args.limit, include_evidence=bool(args.include_evidence)
            )
        elif args.command == "list-short":
            out = client.list_recent(limit=args.limit, source_client=args.source_client)
        elif args.command == "evidence":
            out = {"items": client.get_evidence(args.ids)}
        elif args.command == "record":
            if args.json_file:
                raw = (
                    sys.stdin.read()
                    if args.json_file == "-"
                    else Path(args.json_file).read_text(encoding="utf-8")
                )
                vals = json.loads(raw)
                if not isinstance(vals, dict):
                    raise ValueError("Record JSON must be an object")
                out = client.record_turn(
                    vals.get("user", ""),
                    vals.get("assistant", ""),
                    conversation_id=str(vals.get("conversation_id") or ""),
                    timestamp=vals.get("timestamp"),
                    tag=vals.get("tag"),
                    source=vals.get("source"),
                    dedupe_key=vals.get("dedupe_key"),
                )
            else:
                out = client.record_turn(
                    args.user or "",
                    args.assistant or "",
                    conversation_id=args.conversation_id,
                    timestamp=args.timestamp,
                    tag=args.tag,
                    source=args.source,
                )
        elif args.command == "note":
            if args.file:
                text = (
                    sys.stdin.read()
                    if args.file == "-"
                    else Path(args.file).read_text(encoding="utf-8")
                )
            else:
                text = args.text or ""
            out = client.add_note(
                text,
                section=args.section,
                title=args.title,
                tags=args.tag,
                pinned=bool(args.pinned),
                slug=args.slug,
            )
        elif args.command == "amend":
            out = client.amend_event(args.event_id, args.content, kind=args.kind)
        elif args.command == "archive":
            out = client.trigger_archive(force=bool(args.force))
        else:
            raise ValueError(f"Unknown command: {args.command}")

        print(_dump(out), end="")
        return 0
    except (HttpError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
