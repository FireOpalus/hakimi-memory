"""CLI for the local RAM-disk Workspace Bus (`python3 -m clients.workspace_bus`)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO

from .store import (
    HIGH_SIGNAL_KINDS,
    VALID_KINDS,
    RamdiskUnavailableError,
    WorkspaceBus,
    db_filename_for_workspace,
    resolve_bus_storage,
)
from .v2_bridge import (
    AUTO_PROMOTE_KINDS,
    WORKSPACE_HEADER,
    V2BridgeConfig,
    V2BridgeError,
    V2WorkspaceBridge,
    auto_promote_workspace,
)
from .workspace_id import resolve_workspace_id

ENV_HARNESS = "HAKIMI_HARNESS"


def _fmt_ts(ts: float | None) -> str:
    if ts is None:
        return "-"
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)  # noqa: UP017
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _split_multi(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for part in raw.split(","):
            item = part.strip()
            if item:
                out.append(item)
    return out


def _add_common_flags(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    default_bool: Any = argparse.SUPPRESS if suppress else False
    default_none: Any = argparse.SUPPRESS if suppress else None
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=default_bool,
        help="Emit structured JSON output",
    )
    parser.add_argument(
        "--workspace-id",
        dest="workspace_id",
        default=default_none,
        help="Explicit canonical workspace ID override (git origin is suggestion only, never auth)",
    )
    parser.add_argument(
        "--bus-dir",
        dest="bus_dir",
        default=default_none,
        help="Override Workspace Bus storage directory (explicit_dir mode)",
    )
    parser.add_argument(
        "--cwd",
        dest="cwd",
        default=default_none,
        help="Working directory used to resolve default workspace ID",
    )
    parser.add_argument(
        "--allow-disk-fallback",
        dest="allow_disk_fallback",
        action="store_true",
        default=default_bool,
        help=(
            "Explicitly allow disk fallback (/tmp/hakimi_workspace_bus) if RAM disk is unavailable"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="temp-workspace",
        description=(
            "Zero-dependency local RAM-disk Workspace Bus for explicit-publish "
            "multi-harness coordination (fail-closed if RAM disk is unavailable)."
        ),
    )
    _add_common_flags(parser, suppress=False)

    sub = parser.add_subparsers(dest="command", required=True)

    # workspace-id
    p_ws = sub.add_parser(
        "workspace-id",
        help=(
            "Show resolved canonical workspace ID and DB path "
            "(git origin is a default suggestion only, never an authorization grant)"
        ),
    )
    _add_common_flags(p_ws, suppress=True)

    # status
    p_status = sub.add_parser(
        "status", help="Show storage_mode, ramdisk_available, writable status, and DB path"
    )
    _add_common_flags(p_status, suppress=True)

    # brief
    p_brief = sub.add_parser(
        "brief", help="Show storage mode, active leases, recent high-signal cards, and counts"
    )
    _add_common_flags(p_brief, suppress=True)
    p_brief.add_argument(
        "--limit", type=int, default=12, help="Max high-signal cards (default: 12)"
    )

    # post
    p_post = sub.add_parser("post", help="Explicitly publish a message card to the Workspace Bus")
    _add_common_flags(p_post, suppress=True)
    p_post.add_argument(
        "--harness",
        default=os.environ.get(ENV_HARNESS, ""),
        help=f"Harness identifier (or set {ENV_HARNESS})",
    )
    p_post.add_argument("--kind", required=True, choices=VALID_KINDS, help="Message card kind")
    p_post.add_argument("--summary", required=True, help="Concise one-line card summary")
    p_post.add_argument("--body", default="", help="Optional detailed body")
    p_post.add_argument(
        "--body-file", default="", help="Read body from file path (or '-' for stdin)"
    )
    p_post.add_argument(
        "--file", dest="files", action="append", default=[], help="Related file path(s)"
    )
    p_post.add_argument("--commit-sha", default="", help="Related git commit SHA")
    p_post.add_argument(
        "--ref", dest="refs", action="append", default=[], help="Reference ID/URL(s)"
    )
    p_post.add_argument("--conversation-id", default="", help="Harness conversation ID")
    p_post.add_argument("--tag", dest="tags", action="append", default=[], help="Tag(s)")
    p_post.add_argument("--dedupe-key", default=None, help="Per-workspace idempotency key")

    # read
    p_read = sub.add_parser("read", help="Read messages chronologically after a cursor")
    _add_common_flags(p_read, suppress=True)
    p_read.add_argument("--since", type=int, default=0, help="Read messages with seq > since")
    p_read.add_argument(
        "--limit", type=int, default=30, help="Max messages to return (default: 30)"
    )
    p_read.add_argument("--kind", default=None, choices=VALID_KINDS, help="Filter by kind")
    p_read.add_argument("--harness", default=None, help="Filter by harness")
    p_read.add_argument(
        "--unpromoted-only",
        action="store_true",
        help="Only include messages not yet promoted to V2",
    )

    # claim
    p_claim = sub.add_parser(
        "claim", help="Claim exclusive path-prefix lease(s) and return opaque lease_token"
    )
    _add_common_flags(p_claim, suppress=True)
    p_claim.add_argument(
        "--harness",
        default=os.environ.get(ENV_HARNESS, ""),
        help=f"Harness identifier (or set {ENV_HARNESS})",
    )
    p_claim.add_argument(
        "--instance-id",
        default=None,
        help=(
            "Caller instance ID (auto-generated per claim if omitted; distinct instances conflict)"
        ),
    )
    p_claim.add_argument(
        "--pid",
        dest="owner_pid",
        type=int,
        default=None,
        help="Long-lived owner PID for same-host crash recovery",
    )
    p_claim.add_argument(
        "--lease-token",
        default=None,
        help="Existing opaque lease_token when refreshing an identical same-instance lease",
    )
    p_claim.add_argument(
        "--path",
        dest="opt_paths",
        action="append",
        default=[],
        help="Path prefix to claim (repeatable or comma-separated)",
    )
    p_claim.add_argument("pos_paths", nargs="*", help="Positional path prefixes to claim")
    p_claim.add_argument(
        "--ttl", type=float, default=1800, help="Lease TTL in seconds (default: 1800)"
    )
    p_claim.add_argument("--worktree", default="", help="Git worktree path")
    p_claim.add_argument("--branch", default="", help="Git branch name")
    p_claim.add_argument("--intent", default="", help="Short description of edit intent")
    p_claim.add_argument(
        "--force", action="store_true", help="Claim despite conflicts / token check"
    )

    # renew
    p_renew = sub.add_parser(
        "renew", help="Renew an active lease (requires --lease-token or --force)"
    )
    _add_common_flags(p_renew, suppress=True)
    p_renew.add_argument("lease_id_pos", nargs="?", default=None, help="Lease ID to renew")
    p_renew.add_argument("--lease-id", dest="lease_id_opt", default=None, help="Lease ID to renew")
    p_renew.add_argument("--lease-token", default=None, help="Opaque lease_token returned by claim")
    p_renew.add_argument(
        "--ttl", type=float, default=1800, help="New TTL in seconds (default: 1800)"
    )
    p_renew.add_argument("--force", action="store_true", help="Force renewal without lease_token")

    # release
    p_rel = sub.add_parser(
        "release",
        help="Release lease(s) by lease ID / instance / harness (requires token or --force)",
    )
    _add_common_flags(p_rel, suppress=True)
    p_rel.add_argument("--lease-id", default=None, help="Specific lease ID to release")
    p_rel.add_argument("--lease-token", default=None, help="Opaque lease_token returned by claim")
    p_rel.add_argument("--instance-id", default=None, help="Filter leases by instance_id")
    p_rel.add_argument("--harness", default=None, help="Filter leases by harness")
    p_rel.add_argument("--force", action="store_true", help="Force release without lease_token")

    # leases
    p_leases = sub.add_parser("leases", help="List active (or all) leases")
    _add_common_flags(p_leases, suppress=True)
    p_leases.add_argument(
        "--include-expired",
        action="store_true",
        help="Include expired and released leases",
    )

    # prune
    p_prune = sub.add_parser("prune", help="Prune old messages and inactive leases")
    _add_common_flags(p_prune, suppress=True)
    p_prune.add_argument("--max-messages", type=int, default=500, help="Max messages to retain")
    p_prune.add_argument("--max-age-days", type=float, default=7, help="Max retention age in days")

    # promote (V1 -> V2)
    p_promote = sub.add_parser(
        "promote", help="Promote unpromoted V1 bus messages to remote V2 Workspace Memory"
    )
    _add_common_flags(p_promote, suppress=True)
    p_promote.add_argument(
        "--dry-run", action="store_true", help="List promotion candidates without sending requests"
    )
    p_promote.add_argument(
        "--limit", type=int, default=50, help="Max messages to scan (default: 50)"
    )
    p_promote.add_argument(
        "--kind",
        dest="kinds",
        action="append",
        default=[],
        choices=VALID_KINDS,
        help="Filter kinds to promote (default: high-signal kinds)",
    )
    p_promote.add_argument("--url", default=None, help="Override HAKIMI_WORKSPACE_URL")
    p_promote.add_argument(
        "--token-file",
        default=None,
        help="Read V2 Bearer token from file (default: HAKIMI_WORKSPACE_TOKEN env)",
    )

    # auto-promote (idempotent V1 -> V2 decision/architecture/pitfall + RamDisk brief cache)
    p_auto = sub.add_parser(
        "auto-promote",
        help=(
            "Idempotently promote unpromoted decision/architecture/pitfall cards to V2, "
            "cache workspace_brief_<hash[:12]>.json in RamDisk, and exit 0 even when offline"
        ),
    )
    _add_common_flags(p_auto, suppress=True)
    p_auto.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect promotion candidates without network calls or cache writes",
    )
    p_auto.add_argument("--limit", type=int, default=50, help="Max messages to scan (default: 50)")
    p_auto.add_argument(
        "--kind",
        dest="kinds",
        action="append",
        default=[],
        choices=VALID_KINDS,
        help="Filter kinds to promote (default: decision, architecture, pitfall)",
    )
    p_auto.add_argument("--url", default=None, help="Override HAKIMI_WORKSPACE_URL")
    p_auto.add_argument(
        "--token-file",
        default=None,
        help="Read V2 Bearer token from file (default: ~/.hakimi-memory/workspace_token)",
    )
    p_auto.add_argument(
        "--brief-cache-dir",
        default=None,
        help="Optional directory override for workspace_brief_<hash[:12]>.json",
    )

    # pull (V2 read-only)
    p_pull = sub.add_parser(
        "pull", help="Pull brief, entries, or recall results from remote V2 Workspace Memory"
    )
    _add_common_flags(p_pull, suppress=True)
    p_pull.add_argument(
        "--dry-run", action="store_true", help="Show planned V2 request without sending HTTP calls"
    )
    p_pull.add_argument("--entries", action="store_true", help="Fetch entries instead of brief")
    p_pull.add_argument("--after-seq", type=int, default=None, help="Fetch entries with seq > N")
    p_pull.add_argument(
        "--limit", type=int, default=30, help="Max entries/recall hits (default: 30)"
    )
    p_pull.add_argument("--kind", default=None, help="Filter kind for entries/recall")
    p_pull.add_argument("--harness", default=None, help="Filter harness for entries/recall")
    p_pull.add_argument(
        "--include-superseded", action="store_true", help="Include superseded V2 entries"
    )
    p_pull.add_argument("--query", default=None, help="Run hybrid recall query on V2")
    p_pull.add_argument("--limit-decisions", type=int, default=None, help="V2 brief decisions cap")
    p_pull.add_argument("--limit-recent", type=int, default=None, help="V2 brief recent cap")
    p_pull.add_argument("--url", default=None, help="Override HAKIMI_WORKSPACE_URL")
    p_pull.add_argument(
        "--token-file",
        default=None,
        help="Read V2 Bearer token from file (default: HAKIMI_WORKSPACE_TOKEN env)",
    )

    # dialogue (transparent conversation viewer: local RAM disk or remote DX4600 V2)
    p_dlg = sub.add_parser(
        "dialogue",
        help="Read full transparent workspace dialogue turns (local RAM disk or --remote V2)",
    )
    _add_common_flags(p_dlg, suppress=True)
    p_dlg.add_argument(
        "--since", type=int, default=0, help="Read turns with seq > N (default: 0, latest --limit)"
    )
    p_dlg.add_argument("--limit", type=int, default=10, help="Max dialogue turns (default: 10)")
    p_dlg.add_argument(
        "--harness", default=None, help="Filter by harness (e.g. antigravity, codex)"
    )
    p_dlg.add_argument(
        "--remote",
        action="store_true",
        help="Read from remote DX4600 V2 Workspace Memory instead of local RAM disk",
    )
    p_dlg.add_argument("--url", default=None, help="Override remote V2 URL (implies --remote)")
    p_dlg.add_argument(
        "--token-file",
        default=None,
        help="Read remote V2 Bearer token from file (default: ~/.hakimi-memory/workspace_token)",
    )
    p_dlg.add_argument(
        "--owner-token",
        action="store_true",
        help="Use ~/.hakimi-memory/token (Owner token) for remote V2 read on any Git workspace",
    )

    return parser


def _format_status_md(data: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"## Workspace Bus Status: `{data['workspace_id']}`",
            (
                f"- storage_mode: `{data['storage_mode']}` "
                f"| ramdisk_available: `{data['ramdisk_available']}` "
                f"| writable: `{data['writable']}`"
            ),
            f"- bus_dir: `{data['bus_dir']}`",
            f"- db_path: `{data['db_path']}` (exists={data['db_exists']})",
        ]
    )


def _format_brief_md(data: dict[str, Any]) -> str:
    counts = data["counts"]
    lines = [
        f"## Workspace Bus: `{data['workspace_id']}`",
        (
            f"- storage: `{data['storage_mode']}` (ramdisk_available={data['ramdisk_available']}, "
            f"writable={data['writable']})"
        ),
        (
            f"- cursor: `{data['cursor']}` | messages: `{counts['total_messages']}` "
            f"| unpromoted: `{data['unpromoted_count']}` "
            f"| active_leases: `{counts['active_leases']}`"
        ),
    ]
    leases = data["active_leases"]
    if leases:
        lines.append("\n### Active Leases")
        for lease in leases:
            paths = ", ".join(f"`{p}`" for p in lease["paths"])
            meta = [f"instance={lease['instance_id']}"]
            if lease["owner_pid"] is not None:
                meta.append(f"pid={lease['owner_pid']}")
            if lease["branch"]:
                meta.append(f"branch={lease['branch']}")
            if lease["intent"]:
                meta.append(lease["intent"])
            lines.append(
                f"- `{lease['lease_id']}` **{lease['harness']}**: {paths} "
                f"(expires {_fmt_ts(lease['expires_at'])}) — {' | '.join(meta)}"
            )
    else:
        lines.append("\n### Active Leases\n- (none)")

    cards = data["cards"]
    if cards:
        lines.append("\n### Recent High-Signal Cards")
        for card in cards:
            files_suffix = f" [{', '.join(card['files'][:3])}]" if card["files"] else ""
            lines.append(
                f"- #{card['seq']} `[{card['kind']}]` **{card['harness']}**: "
                f"{card['summary']}{files_suffix}"
            )
    else:
        lines.append("\n### Recent High-Signal Cards\n- (none)")
    return "\n".join(lines)


def _format_messages_md(data: dict[str, Any]) -> str:
    lines = [
        f"## Messages (`{data['workspace_id']}`, cursor={data['cursor']}, count={data['count']})"
    ]
    if not data["messages"]:
        lines.append("- (no messages)")
        return "\n".join(lines)
    for msg in data["messages"]:
        promo = " promoted" if msg["promoted_at"] is not None else ""
        lines.append(
            f"- #{msg['seq']} `{msg['id']}` `[{msg['kind']}]` **{msg['harness']}** "
            f"({_fmt_ts(msg['created_at'])}{promo}): {msg['summary']}"
        )
        if msg["body"]:
            first_line = msg["body"].splitlines()[0]
            preview = first_line[:160] + ("..." if len(first_line) > 160 else "")
            lines.append(f"  > {preview}")
    return "\n".join(lines)


def _format_leases_md(workspace_id: str, leases: list[dict[str, Any]]) -> str:
    lines = [f"## Leases (`{workspace_id}`, count={len(leases)})"]
    if not leases:
        lines.append("- (no leases)")
        return "\n".join(lines)
    for lease in leases:
        status = "active" if lease["active"] else ("expired" if lease["expired"] else "released")
        paths = ", ".join(f"`{p}`" for p in lease["paths"])
        intent = f" — {lease['intent']}" if lease["intent"] else ""
        lines.append(
            f"- `{lease['lease_id']}` [{status}] **{lease['harness']}** "
            f"(`{lease['instance_id']}`): {paths} "
            f"(expires {_fmt_ts(lease['expires_at'])}){intent}"
        )
    return "\n".join(lines)


def _format_dialogue_md(
    workspace_id: str,
    items: list[dict[str, Any]],
    *,
    source: str = "local",
    cursor: int = 0,
) -> str:
    lines = [
        f"## Workspace Dialogue (`{workspace_id}`, "
        f"source={source}, cursor={cursor}, count={len(items)})"
    ]
    if not items:
        lines.append("- (no dialogue turns)")
        return "\n".join(lines)
    for item in items:
        conv = item.get("conversation_id") or ""
        conv_tag = f" | conv=`{conv[:12]}`" if conv else ""
        ts = item.get("created_at", 0)
        lines.append(f"\n### #{item['seq']} [{item['harness']}] {_fmt_ts(ts)}{conv_tag}")
        body = (item.get("body") or "").strip()
        if body:
            lines.append(body)
        else:
            lines.append(item.get("summary") or "")
    return "\n".join(lines)


def _autodetect_remote_v2(
    *,
    base_url: str | None,
    token_file: str | None,
    use_owner_token: bool = False,
) -> V2BridgeConfig:
    return V2BridgeConfig.from_env(
        base_url=base_url,
        token_file=token_file,
        use_owner_token=use_owner_token,
    )


def _emit(
    payload: Any,
    *,
    as_json: bool,
    markdown: str,
    stdout: TextIO,
) -> None:
    if as_json:
        stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        stdout.write(markdown + "\n")


def run_cli(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    inp = sys.stdin if stdin is None else stdin

    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "as_json", False))
    workspace_id_arg = getattr(args, "workspace_id", None)
    bus_dir_arg = getattr(args, "bus_dir", None)
    cwd_arg = getattr(args, "cwd", None)
    allow_fallback_flag = bool(getattr(args, "allow_disk_fallback", False))
    allow_fallback_opt: bool | None = True if allow_fallback_flag else None

    try:
        if args.command == "workspace-id":
            ws_id = resolve_workspace_id(cwd=cwd_arg, workspace_id=workspace_id_arg)
            bdir, storage_mode, ramdisk_ok = resolve_bus_storage(
                bus_dir_arg, allow_disk_fallback=allow_fallback_opt
            )
            db_path = bdir / db_filename_for_workspace(ws_id)
            payload = {
                "workspace_id": ws_id,
                "bus_dir": str(bdir),
                "db_path": str(db_path),
                "storage_mode": storage_mode,
                "ramdisk_available": ramdisk_ok,
                "writable": ramdisk_ok if storage_mode == "ramdisk" else True,
            }
            _emit(payload, as_json=as_json, markdown=ws_id, stdout=out)
            return 0

        if args.command == "pull":
            ws_id = resolve_workspace_id(cwd=cwd_arg, workspace_id=workspace_id_arg)
            cfg = V2BridgeConfig.from_env(base_url=args.url, token_file=args.token_file)
            bridge = V2WorkspaceBridge(cfg)

            if args.query:
                mode = "recall"
                suffix = "recall"
                method = "POST"
                req_query: dict[str, Any] = {}
                req_body: dict[str, Any] = {"query": args.query, "limit": args.limit}
                if args.kind:
                    req_body["kinds"] = [args.kind]
                if args.harness:
                    req_body["harness"] = args.harness
                if args.include_superseded:
                    req_body["include_superseded"] = True
            elif args.entries or args.after_seq is not None or args.kind or args.harness:
                mode = "entries"
                suffix = "entries"
                method = "GET"
                req_query = {
                    "after_seq": 0 if args.after_seq is None else args.after_seq,
                    "kind": args.kind,
                    "harness": args.harness,
                    "limit": args.limit,
                }
                if args.include_superseded:
                    req_query["include_superseded"] = "true"
                req_body = {}
            else:
                mode = "brief"
                suffix = "brief"
                method = "GET"
                req_query = {}
                if args.limit_decisions is not None:
                    req_query["limit_decisions"] = args.limit_decisions
                if args.limit_recent is not None:
                    req_query["limit_recent"] = args.limit_recent
                req_body = {}

            if args.dry_run:
                planned_url = (
                    bridge.endpoint_url(suffix)
                    if cfg.base_url.strip()
                    else f"<HAKIMI_WORKSPACE_URL>/v1/workspaces/{suffix}"
                )
                dry_payload = {
                    "dry_run": True,
                    "mode": mode,
                    "method": method,
                    "url": planned_url,
                    "headers": {WORKSPACE_HEADER: ws_id},
                    "query": {k: v for k, v in req_query.items() if v is not None and v != ""},
                    "body": req_body or None,
                }
                md = (
                    f"- dry-run pull ({mode}): {method} {planned_url} [{WORKSPACE_HEADER}: {ws_id}]"
                )
                _emit(dry_payload, as_json=as_json, markdown=md, stdout=out)
                return 0

            if mode == "recall":
                data = bridge.recall(
                    ws_id,
                    query=args.query,
                    kinds=[args.kind] if args.kind else None,
                    harness=args.harness,
                    include_superseded=args.include_superseded,
                    limit=args.limit,
                )
            elif mode == "entries":
                data = bridge.list_entries(
                    ws_id,
                    after_seq=0 if args.after_seq is None else args.after_seq,
                    kind=args.kind,
                    harness=args.harness,
                    include_superseded=args.include_superseded,
                    limit=args.limit,
                )
            else:
                data = bridge.brief(
                    ws_id,
                    limit_decisions=args.limit_decisions,
                    limit_recent=args.limit_recent,
                )
            md = json.dumps(data, ensure_ascii=False, indent=2)
            _emit(data, as_json=as_json, markdown=md, stdout=out)
            return 0

        if args.command == "dialogue":
            ws_id = resolve_workspace_id(cwd=cwd_arg, workspace_id=workspace_id_arg)
            use_remote = bool(args.remote or args.url or args.token_file or args.owner_token)
            if use_remote:
                cfg = _autodetect_remote_v2(
                    base_url=args.url,
                    token_file=args.token_file,
                    use_owner_token=bool(args.owner_token),
                )
                bridge = V2WorkspaceBridge(cfg)
                data = bridge.list_entries(
                    ws_id,
                    after_seq=args.since,
                    kind="dialogue",
                    harness=args.harness,
                    limit=args.limit,
                )
                items = list(data.get("items") or [])
                if args.since == 0 and len(items) > args.limit:
                    items = items[-args.limit :]
                out_payload = {
                    "workspace_id": ws_id,
                    "source": "remote_v2",
                    "cursor": data.get("cursor", 0),
                    "items": items,
                }
                _emit(
                    out_payload,
                    as_json=as_json,
                    markdown=_format_dialogue_md(
                        ws_id, items, source="remote_v2", cursor=int(data.get("cursor", 0))
                    ),
                    stdout=out,
                )
                return 0

            bus = WorkspaceBus(
                workspace_id=workspace_id_arg,
                cwd=cwd_arg,
                bus_dir=bus_dir_arg,
                allow_disk_fallback=allow_fallback_opt,
            )
            res = bus.read(
                since=args.since,
                limit=args.limit,
                kind="dialogue",
                harness=args.harness,
                tail=(args.since == 0),
            )
            items = list(res.get("messages") or [])
            cursor = int(res.get("cursor", 0))
            out_payload = {
                "workspace_id": bus.workspace_id,
                "source": bus.storage_mode,
                "cursor": cursor,
                "items": items,
            }
            _emit(
                out_payload,
                as_json=as_json,
                markdown=_format_dialogue_md(
                    bus.workspace_id, items, source=bus.storage_mode, cursor=cursor
                ),
                stdout=out,
            )
            return 0

        bus = WorkspaceBus(
            workspace_id=workspace_id_arg,
            cwd=cwd_arg,
            bus_dir=bus_dir_arg,
            allow_disk_fallback=allow_fallback_opt,
        )

        if args.command == "status":
            data = bus.status()
            _emit(data, as_json=as_json, markdown=_format_status_md(data), stdout=out)
            return 0

        if args.command == "brief":
            data = bus.brief(limit=args.limit)
            _emit(data, as_json=as_json, markdown=_format_brief_md(data), stdout=out)
            return 0

        if args.command == "post":
            body = args.body
            if args.body_file:
                if args.body_file == "-":
                    body = inp.read()
                else:
                    body = Path(args.body_file).read_text(encoding="utf-8")
            res = bus.post(
                harness=args.harness,
                kind=args.kind,
                summary=args.summary,
                body=body,
                files=_split_multi(args.files),
                commit_sha=args.commit_sha,
                refs=[r.strip() for r in args.refs if r.strip()],
                conversation_id=args.conversation_id,
                tags=_split_multi(args.tags),
                dedupe_key=args.dedupe_key,
            )
            msg = res["message"]
            state = "duplicate" if res["duplicate"] else "posted"
            md = (
                f"- {state}: #{msg['seq']} `{msg['id']}` `[{msg['kind']}]` "
                f"**{msg['harness']}** — {msg['summary']}"
            )
            _emit(res, as_json=as_json, markdown=md, stdout=out)
            return 0

        if args.command == "read":
            data = bus.read(
                since=args.since,
                limit=args.limit,
                kind=args.kind,
                harness=args.harness,
                unpromoted_only=args.unpromoted_only,
            )
            _emit(data, as_json=as_json, markdown=_format_messages_md(data), stdout=out)
            return 0

        if args.command == "claim":
            all_paths = _split_multi(args.opt_paths) + _split_multi(args.pos_paths)
            res = bus.claim(
                harness=args.harness,
                paths=all_paths,
                ttl=args.ttl,
                worktree=args.worktree,
                branch=args.branch,
                intent=args.intent,
                force=args.force,
                instance_id=args.instance_id,
                owner_pid=args.owner_pid,
                lease_token=args.lease_token,
            )
            if res["claimed"]:
                lease = res["lease"]
                paths_str = ", ".join(f"`{p}`" for p in lease["paths"])
                forced_tag = " (forced)" if res["forced"] else ""
                md = (
                    f"- claimed{forced_tag}: `{lease['lease_id']}` **{lease['harness']}** "
                    f"(`{lease['instance_id']}`) -> {paths_str} "
                    f"(expires {_fmt_ts(lease['expires_at'])})\n"
                    f"- lease_token: `{res['lease_token']}`"
                )
                _emit(res, as_json=as_json, markdown=md, stdout=out)
                return 0

            if res.get("error"):
                md = f"- claim rejected: {res['error']}"
                _emit(res, as_json=as_json, markdown=md, stdout=out)
                return 1

            conflict_lines = ["## Lease Conflict (claim rejected)"]
            for c in res["conflicts"]:
                conflict_lines.append(
                    f"- `{c['requested_path']}` conflicts with **{c['harness']}** "
                    f"(`{c['instance_id']}`) `{c['conflicting_path']}` "
                    f"(lease `{c['lease_id']}`, expires {_fmt_ts(c['expires_at'])})"
                )
            _emit(res, as_json=as_json, markdown="\n".join(conflict_lines), stdout=out)
            return 2

        if args.command == "renew":
            lease_id = args.lease_id_opt or args.lease_id_pos or ""
            res = bus.renew(
                lease_id=lease_id,
                ttl=args.ttl,
                lease_token=args.lease_token,
                force=args.force,
            )
            if res["renewed"]:
                lease = res["lease"]
                md = f"- renewed: `{lease['lease_id']}` (expires {_fmt_ts(lease['expires_at'])})"
                _emit(res, as_json=as_json, markdown=md, stdout=out)
                return 0
            md = f"- renew failed: {res.get('error', 'unknown_error')}"
            _emit(res, as_json=as_json, markdown=md, stdout=out)
            return 1

        if args.command == "release":
            res = bus.release(
                lease_id=args.lease_id,
                harness=args.harness,
                lease_token=args.lease_token,
                instance_id=args.instance_id,
                force=args.force,
            )
            if res.get("error"):
                md = f"- release failed: {res['error']}"
                _emit(res, as_json=as_json, markdown=md, stdout=out)
                return 1
            md = (
                f"- released `{res['released']}` lease(s): "
                f"{', '.join(res['lease_ids']) or '(none)'}"
            )
            _emit(res, as_json=as_json, markdown=md, stdout=out)
            return 0

        if args.command == "leases":
            items = bus.leases(include_expired=args.include_expired)
            payload = {
                "workspace_id": bus.workspace_id,
                "storage_mode": bus.storage_mode,
                "ramdisk_available": bus.ramdisk_available,
                "leases": items,
                "count": len(items),
            }
            _emit(
                payload,
                as_json=as_json,
                markdown=_format_leases_md(bus.workspace_id, items),
                stdout=out,
            )
            return 0

        if args.command == "prune":
            res = bus.prune(max_messages=args.max_messages, max_age_days=args.max_age_days)
            md = (
                f"- pruned messages={res['deleted_messages']} leases={res['deleted_leases']} "
                f"(remaining messages={res['remaining_messages']} leases={res['remaining_leases']})"
            )
            _emit(res, as_json=as_json, markdown=md, stdout=out)
            return 0

        if args.command == "promote":
            cfg = V2BridgeConfig.from_env(base_url=args.url, token_file=args.token_file)
            bridge = V2WorkspaceBridge(cfg)
            kinds = tuple(args.kinds) if args.kinds else HIGH_SIGNAL_KINDS
            res = bridge.promote_bus_messages(
                bus,
                kinds=kinds,
                limit=args.limit,
                dry_run=args.dry_run,
            )
            if args.dry_run:
                md = (
                    f"- dry-run promote (`{bus.workspace_id}`): "
                    f"{res['candidate_count']} candidate(s)"
                )
            else:
                md = (
                    f"- promoted `{res['promoted_count']}`/{res['candidate_count']} "
                    f"(failed={len(res['failed'])})"
                )
            _emit(res, as_json=as_json, markdown=md, stdout=out)
            return 0 if not res["failed"] else 1

        if args.command == "auto-promote":
            try:
                cfg = V2BridgeConfig.from_env(base_url=args.url, token_file=args.token_file)
            except V2BridgeError as exc:
                if args.token_file or args.url:
                    raise
                cfg = V2BridgeConfig()
                fallback_err = exc.code
            else:
                fallback_err = ""
            bridge = V2WorkspaceBridge(cfg)
            kinds = tuple(args.kinds) if args.kinds else AUTO_PROMOTE_KINDS
            res = auto_promote_workspace(
                bus,
                bridge,
                kinds=kinds,
                limit=args.limit,
                dry_run=args.dry_run,
                brief_cache_dir=args.brief_cache_dir,
            )
            if fallback_err and "fallback_reason" not in res:
                res["fallback_reason"] = fallback_err
            if args.dry_run:
                md = (
                    f"- dry-run auto-promote (`{bus.workspace_id}`): "
                    f"{res['candidate_count']} candidate(s)"
                )
            else:
                state_label = "offline" if res["offline"] else "online"
                md = (
                    f"- auto-promote (`{bus.workspace_id}`, {state_label}): "
                    f"promoted `{res['promoted_count']}`/{res['candidate_count']}, "
                    f"brief_cached={res['brief_cached']} ({res.get('cached_cards_count', 0)} cards)"
                )
            _emit(res, as_json=as_json, markdown=md, stdout=out)
            return 0

        raise ValueError(f"Unknown command: {args.command}")
    except RamdiskUnavailableError as exc:
        if as_json:
            out.write(json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False) + "\n")
        else:
            err.write(f"error [{exc.code}]: {exc}\n")
        return 1
    except V2BridgeError as exc:
        if as_json:
            out.write(
                json.dumps(
                    {"error": exc.message, "code": exc.code, "status": exc.status},
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            err.write(f"error [{exc.code}]: {exc.message}\n")
        return 1
    except (ValueError, PermissionError, OSError, sqlite3.Error) as exc:
        if as_json:
            out.write(json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n")
        else:
            err.write(f"error: {exc}\n")
        return 1


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
