#!/usr/bin/env python3
"""hakimi-mem: Zero-dependency Python 3.9+ CLI for hakimi-memory.

Supports 4-tier auto-routing (LAN -> P2P Mesh -> KR HTTPS -> Offline SQLite),
hybrid recall, evidence inspection, immutable event amendments, hot-cache sync,
and offline outbox replay.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.parse
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from mac_cli.client import HakimiMemoryClient
    from mac_cli.config import (
        DEFAULT_HTTPS_URL,
        DEFAULT_LAN_URL,
        DEFAULT_MESH_URL,
        DEFAULT_SSH_REMOTE_HOST,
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
        DEFAULT_MESH_URL,
        DEFAULT_SSH_REMOTE_HOST,
        ClientConfig,
        atomic_write_private,
        default_unified_config_path,
    )
    from .router import HttpError


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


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


def _is_ignored_cwd(resolved: Path) -> bool:
    if resolved == Path(resolved.anchor) or not resolved.name:
        return True
    if resolved.name.lower() in ("tmp", "temp"):
        return True
    if str(resolved) in _IGNORED_FIXED_DIRS:
        return True
    candidates: list[Path] = []
    try:
        candidates.append(Path.home().resolve())
    except (OSError, RuntimeError):
        pass
    env_home = os.environ.get("HOME", "").strip()
    if env_home:
        try:
            candidates.append(Path(env_home).expanduser().resolve())
        except (OSError, RuntimeError):
            pass
    try:
        import pwd

        pw_home = pwd.getpwuid(os.getuid()).pw_dir
        if pw_home:
            candidates.append(Path(pw_home).resolve())
    except (ImportError, KeyError, AttributeError, OSError, RuntimeError):
        pass
    try:
        candidates.append(Path(tempfile.gettempdir()).resolve())
    except (OSError, RuntimeError):
        pass
    return any(resolved == cand for cand in candidates)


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


def derive_cwd_hint(cwd: str | Path) -> str:
    """Derive a clean repo/project hint from git remote or directory basename."""
    raw_str = str(cwd or "").strip()
    if not raw_str:
        return ""
    try:
        expanded = Path(raw_str).expanduser()
        if not expanded.exists():
            return ""
        target = expanded.resolve()
    except (OSError, RuntimeError):
        return ""
    if target.is_file():
        target = target.parent
    if _is_ignored_cwd(target):
        return ""

    cur = target
    while not _is_ignored_cwd(cur):
        marker = cur / ".git"
        if marker.exists():
            remote_url = _read_git_remote_url(marker)
            remote_hint = _parse_git_remote_hint(remote_url) if remote_url else ""
            if remote_hint:
                return remote_hint
            return cur.name
        if cur.parent == cur:
            break
        cur = cur.parent

    return target.name


def resolve_context_hint(hint: str | None = None, cwd: str | Path | None = None) -> str:
    clean_hint = " ".join(str(hint or "").split())[:500]
    if clean_hint:
        return clean_hint
    if cwd:
        return " ".join(derive_cwd_hint(cwd).split())[:500]
    return ""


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
            "ssh_remote": args.ssh_remote,
        },
        "token_env": "HAKIMI_MEMORY_TOKEN",
        "token_file": str(target.parent / "token"),
        "probe_timeout_ms": 150,
        "https_probe_timeout_ms": 2000,
        "route_cache_ttl_seconds": 300,
        "session_start_timeout_seconds": 1.5,
        "query_embed_timeout_ms": 850,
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
    p_init.add_argument("--mesh-url", default=DEFAULT_MESH_URL)
    p_init.add_argument("--https-url", default=DEFAULT_HTTPS_URL)
    p_init.add_argument("--ssh-remote", default=DEFAULT_SSH_REMOTE_HOST)
    p_init.add_argument("--force", action="store_true")

    for name in ("status", "doctor"):
        p_st = sub.add_parser(name, help="Show active route, server health, hot cache & outbox")
        p_st.add_argument("--probe", action="store_true", help="Bypass 60s route cache")

    sub.add_parser("route-probe", help="Probe all 4 routing tiers and print latency diagnostics")

    p_ctx = sub.add_parser("context", help="Fetch rendered SessionStart context (1.5s budget)")
    p_ctx.add_argument("--timeout", type=float, default=None)
    p_ctx.add_argument("--raw-meta", action="store_true", help="Print JSON with context + meta")
    p_ctx.add_argument(
        "--hint",
        default=os.environ.get("HAKIMI_CONTEXT_HINT", ""),
        help="Optional SessionStart recall query hint (default: $HAKIMI_CONTEXT_HINT)",
    )
    p_ctx.add_argument(
        "--cwd",
        default="",
        help="Optional directory to derive a repo/project hint when --hint is empty",
    )
    p_ctx.add_argument(
        "--conversation-id",
        default=os.environ.get("HAKIMI_CONVERSATION_ID", ""),
        help="Optional conversation ID for RamDisk sessions/<id>.json snapshot",
    )
    p_ctx.add_argument(
        "--workspace-id",
        default=os.environ.get("HAKIMI_WORKSPACE_ID", ""),
        help="Optional canonical workspace ID for RamDisk workspace_brief injection",
    )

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
        p_rec.add_argument("--layer", action="append", default=[])
        p_rec.add_argument("--source-client", action="append", default=[])
        p_rec.add_argument("--include-evidence", action="store_true")

    p_read_conv = sub.add_parser(
        "read-conversation",
        help="Read full original turns around a recalled event (no model call)",
    )
    p_read_conv.add_argument("event_id")
    p_read_conv.add_argument("--before", type=int, default=2)
    p_read_conv.add_argument("--after", type=int, default=2)
    p_read_conv.add_argument("--time-start", type=float, default=None)
    p_read_conv.add_argument("--time-end", type=float, default=None)

    p_review_conv = sub.add_parser(
        "review-conversation",
        help="Request an on-demand cited review of a whole private conversation",
    )
    p_review_conv.add_argument("event_id")

    p_list = sub.add_parser("list-short", help="List recent events")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--source-client", default=None)
    p_list.add_argument(
        "--archive-state",
        choices=("active", "summarized", "archived", "all"),
        default="active",
    )

    p_ev = sub.add_parser("evidence", help="Fetch immutable Layer 0 verbatim events by ID")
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

    p_arch = sub.add_parser(
        "archive",
        help="Trigger server-side DX4600 fact-extraction batch (legacy archive-now endpoint)",
    )
    p_arch.add_argument("--force", action="store_true")

    p_focus = sub.add_parser(
        "focus",
        help="Fetch top distinct cross-client conversation threads (/v1/focus)",
    )
    p_focus.add_argument("--limit-threads", type=int, default=4)
    p_focus.add_argument("--turns-per-thread", type=int, default=2)
    p_focus.add_argument("--source-client", default=None)

    p_tl = sub.add_parser(
        "timeline",
        help="Trace bi-temporal entity evolution timeline (/v1/entities/<entity>/timeline)",
    )
    p_tl.add_argument("entity")
    p_tl.add_argument("--limit", type=int, default=50)
    p_tl.add_argument("--include-evidence", action="store_true")

    p_k = sub.add_parser("knowledge", help="Manage isolated Zone K Knowledge Vault (/v1/knowledge)")
    ksub = p_k.add_subparsers(dest="k_action", required=True)

    pk_list = ksub.add_parser("list", help="List Zone K knowledge documents")
    pk_list.add_argument("--origin", default=None)
    pk_list.add_argument("--category", default=None)
    pk_list.add_argument("--modality", default=None)
    pk_list.add_argument("--tag", default=None)
    pk_list.add_argument("--include-archived", action="store_true")
    pk_list.add_argument("--limit", type=int, default=100)

    pk_search = ksub.add_parser("search", help="Hybrid FTS5 + 768d search in Zone K")
    pk_search.add_argument("query")
    pk_search.add_argument("--top-k", type=int, default=10)
    pk_search.add_argument("--origin", default=None)
    pk_search.add_argument("--category", default=None)
    pk_search.add_argument("--modality", default=None)
    pk_search.add_argument("--tag", default=None)

    pk_imp = ksub.add_parser("import", help="Import PDF/LaTeX/Markdown/Image/Code into Zone K")
    pk_imp.add_argument("file")
    pk_imp.add_argument("--title", default=None)
    pk_imp.add_argument("--category", default="research")
    pk_imp.add_argument("--tag", action="append", default=[])
    pk_imp.add_argument("--caption", default="")
    pk_imp.add_argument("--pinned", action="store_true")

    pk_note = ksub.add_parser("note", help="Create a manual Markdown/LaTeX/Code knowledge card")
    pk_note.add_argument("title")
    pk_note.add_argument("content", nargs="?")
    pk_note.add_argument("--file", default=None, help="UTF-8 file, or '-' for stdin")
    pk_note.add_argument("--category", default="concept")
    pk_note.add_argument("--modality", choices=("markdown", "latex", "code"), default="markdown")
    pk_note.add_argument("--tag", action="append", default=[])
    pk_note.add_argument("--pinned", action="store_true")

    pk_distill = ksub.add_parser("distill", help="Trigger strict curation distillation in Zone K")
    pk_distill.add_argument("--limit", type=int, default=30)
    pk_distill.add_argument("--dry-run", action="store_true")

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
            context_hint = resolve_context_hint(args.hint, args.cwd)
            ctx_kwargs: dict[str, object] = {
                "timeout_seconds": args.timeout,
                "context_hint": context_hint,
            }
            if args.conversation_id:
                ctx_kwargs["conversation_id"] = args.conversation_id
            if args.workspace_id:
                ctx_kwargs["workspace_id"] = args.workspace_id
            if args.cwd:
                ctx_kwargs["cwd"] = args.cwd
            ctx, meta = client.session_start_context(**ctx_kwargs)  # type: ignore[arg-type]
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
                args.query,
                top_k=args.limit,
                layers=args.layer or None,
                source_clients=args.source_client or None,
                include_evidence=bool(args.include_evidence),
            )
        elif args.command == "read-conversation":
            time_range = None
            if args.time_start is not None or args.time_end is not None:
                time_range = {"start": args.time_start, "end": args.time_end}
            out = client.read_conversation(
                args.event_id,
                before=args.before,
                after=args.after,
                time_range=time_range,
            )
        elif args.command == "review-conversation":
            out = client.review_conversation(args.event_id)
        elif args.command == "list-short":
            out = client.list_recent(
                limit=args.limit,
                archive_state=args.archive_state,
                source_client=args.source_client,
            )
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
        elif args.command == "focus":
            out = client.latest_focus(
                limit_threads=args.limit_threads,
                turns_per_thread=args.turns_per_thread,
                source_client=args.source_client,
            )
        elif args.command == "timeline":
            out = client.entity_timeline(
                args.entity,
                include_evidence=bool(args.include_evidence),
                limit=args.limit,
            )
        elif args.command == "knowledge":
            if args.k_action == "list":
                out = client.knowledge_list(
                    origin=args.origin,
                    category=args.category,
                    modality=args.modality,
                    tag=args.tag,
                    include_archived=bool(args.include_archived),
                    limit=args.limit,
                )
            elif args.k_action == "search":
                out = client.knowledge_search(
                    args.query,
                    top_k=args.top_k,
                    origin=args.origin,
                    category=args.category,
                    modality=args.modality,
                    tag=args.tag,
                )
            elif args.k_action == "import":
                out = client.knowledge_upload(
                    args.file,
                    title=args.title,
                    category=args.category,
                    tags=args.tag,
                    caption=args.caption,
                    pinned=bool(args.pinned),
                )
            elif args.k_action == "note":
                if args.file:
                    body_text = (
                        sys.stdin.read()
                        if args.file == "-"
                        else Path(args.file).read_text(encoding="utf-8")
                    )
                else:
                    body_text = args.content or ""
                out = client.knowledge_ingest_text(
                    args.title,
                    body_text,
                    category=args.category,
                    modality=args.modality,
                    tags=args.tag,
                    pinned=bool(args.pinned),
                )
            elif args.k_action == "distill":
                out = client.knowledge_distill(
                    limit=args.limit,
                    dry_run=bool(args.dry_run),
                )
            else:
                raise ValueError(f"Unknown knowledge action: {args.k_action}")
        else:
            raise ValueError(f"Unknown command: {args.command}")

        print(_dump(out), end="")
        return 0
    except (HttpError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
