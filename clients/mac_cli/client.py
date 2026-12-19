"""High-level hakimi-memory thin client with 4-tier routing, hot cache & outbox.

Pure Python 3.9+ standard library only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import (
    CLIENT_VERSION,
    ClientConfig,
    default_event_id,
    source_badge_for,
    source_digest,
)
from .local_store import (
    HotCacheStore,
    OutboxStore,
    RamDiskCache,
    _normalize_workspace_brief,
    render_session_context,
)
from .router import EndpointRouter, HttpError

_SCP_WS_RE = re.compile(
    r"^(?:(?P<user>[^@/\s:]+)@)?(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]):(?P<path>[^?\s#]+)$"
)
_CASE_INSENSITIVE_HOSTS = frozenset({"github.com", "bitbucket.org"})


def _normalize_remote_to_ws_id(remote_url: str) -> str:
    raw = str(remote_url or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    host = ""
    hostname = ""
    path = ""
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme.lower() not in (
            "http",
            "https",
            "ssh",
            "git",
            "git+https",
            "git+http",
            "git+ssh",
        ):
            return ""
        hostname = (parsed.hostname or "").strip().lower()
        if not hostname:
            return ""
        try:
            port = parsed.port
        except ValueError:
            return ""
        default_ports = {"http": 80, "https": 443, "ssh": 22, "git": 9418}
        base_scheme = parsed.scheme.lower().split("+")[-1]
        host = (
            f"{hostname}:{port}"
            if port is not None and default_ports.get(base_scheme) != port
            else hostname
        )
        path = parsed.path.strip().strip("/")
    else:
        m = _SCP_WS_RE.match(raw)
        if not m or "\\" in raw:
            return ""
        hostname = m.group("host").lower()
        host = hostname
        path = m.group("path").strip().strip("/")
    while path.lower().endswith(".git"):
        path = path[:-4].rstrip("/")
    segs = [s for s in path.split("/") if s and s not in (".", "..")]
    if not host or not segs:
        return ""
    norm_path = "/".join(segs).lower() if hostname in _CASE_INSENSITIVE_HOSTS else "/".join(segs)
    return f"{host}/{norm_path}"


def _fast_resolve_cwd_ws_id(cwd: str | Path | None) -> str:
    if not cwd:
        return ""
    try:
        target = Path(cwd).expanduser()
        if not target.exists():
            return ""
        resolved = target.resolve()
    except (OSError, RuntimeError):
        return ""
    if resolved.is_file():
        resolved = resolved.parent
    cur = resolved
    git_root: Path | None = None
    git_dir: Path | None = None
    while True:
        marker = cur / ".git"
        if marker.exists():
            git_root = cur
            if marker.is_file():
                try:
                    first = marker.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                    if first.lower().startswith("gitdir:"):
                        git_dir = (cur / first.split(":", 1)[1].strip()).resolve()
                except (OSError, IndexError):
                    git_dir = None
            else:
                git_dir = marker
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    if git_dir is not None:
        commondir = git_dir / "commondir"
        if commondir.is_file():
            try:
                rel = commondir.read_text(encoding="utf-8", errors="replace").strip()
                if rel:
                    git_dir = (git_dir / rel).resolve()
            except OSError:
                pass
        cfg_file = git_dir / "config"
        if cfg_file.is_file():
            try:
                in_origin = False
                for line in cfg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if s.startswith("[") and s.endswith("]"):
                        in_origin = s[1:-1].strip().lower() == 'remote "origin"'
                    elif in_origin and "=" in s:
                        k, v = s.split("=", 1)
                        if k.strip().lower() == "url":
                            ws = _normalize_remote_to_ws_id(v.strip().strip('"'))
                            if ws:
                                return ws
            except OSError:
                pass

    anchor = git_root if git_root is not None else resolved
    real_str = os.path.realpath(str(anchor))
    digest = hashlib.sha256(real_str.encode("utf-8")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(real_str).name or "workspace")
    safe = re.sub(r"\.{2,}", "-", safe).strip("._-")[:48] or "workspace"
    return f"local:{safe}:{digest}"


def _parse_timestamps(
    raw_timestamp: str | None,
    tz_name: str,
) -> tuple[str, str, str]:
    """Return (timestamp_utc_iso, local_timestamp, local_date)."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc  # noqa: UP017
    if raw_timestamp:
        try:
            dt = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
            dt = dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)
        except ValueError as exc:
            raise ValueError("Invalid timestamp; use ISO 8601") from exc
    else:
        dt = datetime.now(tz)
    dt_utc = dt.astimezone(timezone.utc)  # noqa: UP017
    return (
        dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        dt.strftime("%Y-%m-%d %H:%M:%S"),
        dt.strftime("%Y-%m-%d"),
    )


class HakimiMemoryClient:
    """Thin client coordinating 4-tier routing, Tier 4 SQLite hot cache, and offline outbox."""

    def __init__(
        self,
        config: ClientConfig | None = None,
        *,
        config_path: str | Path | None = None,
    ) -> None:
        self.config = config if config is not None else ClientConfig.load(config_path)
        self.router = EndpointRouter(self.config)
        self.cache = HotCacheStore(self.config.cache_dir, timezone_name=self.config.timezone)
        self.outbox = OutboxStore(self.config.cache_dir)
        self.ramdisk = RamDiskCache(self.config.ramdisk_dir)

    def known_cursor_token(self) -> str:
        st = self.cache.stats()
        cur = st.get("seen_cursor")
        if cur is None:
            cur = st.get("cursor")
        return self.ramdisk.read_cursor_token(fallback_cursor=cur)

    def _gather_workspace_brief(
        self,
        *,
        workspace_id: str = "",
        context_hint: str = "",
        cwd: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Read up to 5 active decision/architecture/pitfall cards from RamDisk (<2ms)."""
        env_bus_raw = (os.environ.get("HAKIMI_BUS_DIR") or "").strip()
        rd_dir = self.config.ramdisk_dir
        if rd_dir is None and not env_bus_raw:
            return None

        bus_dirs: list[Path] = []
        brief_dirs: list[Path] = []
        if env_bus_raw:
            eb = Path(env_bus_raw).expanduser()
            bus_dirs.append(eb)
            brief_dirs.append(eb / "workspaces")
        if rd_dir is not None:
            brief_dirs.append(rd_dir / "workspaces")
            sib_bus = rd_dir.parent / "workspace_bus"
            if sib_bus not in bus_dirs:
                bus_dirs.append(sib_bus)
                brief_dirs.append(sib_bus / "workspaces")

        candidate_ws_ids: list[str] = []

        def _add_ws(val: str) -> None:
            clean = val.strip().strip("/")
            if len(clean) >= 2 and clean not in candidate_ws_ids:
                candidate_ws_ids.append(clean)

        explicit_ws = workspace_id.strip() or (os.environ.get("HAKIMI_WORKSPACE_ID") or "").strip()
        if explicit_ws:
            if "/" in explicit_ws and not explicit_ws.lower().startswith("local:"):
                h_part, p_part = explicit_ws.split("/", 1)
                if h_part.lower().split(":", 1)[0] in _CASE_INSENSITIVE_HOSTS:
                    _add_ws(f"{h_part.lower()}/{p_part.lower()}")
                else:
                    _add_ws(f"{h_part.lower()}/{p_part}")
            else:
                _add_ws(explicit_ws)

        if cwd is not None:
            cwd_ws = _fast_resolve_cwd_ws_id(cwd)
            if cwd_ws:
                _add_ws(cwd_ws)

        clean_hint = " ".join(str(context_hint or "").split())
        first_tok = clean_hint.split()[0] if clean_hint else ""
        if first_tok and "/" in first_tok and ".." not in first_tok:
            tok_clean = first_tok.strip(".,;:()[]{}\"'")
            if tok_clean.count("/") >= 2:
                h_part, p_part = tok_clean.split("/", 1)
                if h_part.lower().split(":", 1)[0] in _CASE_INSENSITIVE_HOSTS:
                    _add_ws(f"{h_part.lower()}/{p_part.lower()}")
                else:
                    _add_ws(f"{h_part.lower()}/{p_part}")
            elif tok_clean.count("/") == 1:
                _add_ws(f"github.com/{tok_clean.lower()}")
                _add_ws(f"bitbucket.org/{tok_clean.lower()}")
                _add_ws(f"gitlab.com/{tok_clean}")
                _add_ws(tok_clean.lower())

        # Also check cached workspace_brief_*.json files if hint mentions a repo name.
        if clean_hint and not candidate_ws_ids:
            hint_low = clean_hint.casefold()
            for bdir in brief_dirs:
                if not bdir.exists() or bdir.is_symlink() or not bdir.is_dir():
                    continue
                try:
                    for p in bdir.glob("workspace_brief_*.json"):
                        if p.is_symlink() or not p.is_file():
                            continue
                        obj = json.loads(p.read_text(encoding="utf-8"))
                        ws_val = (
                            str(obj.get("workspace_id") or "").strip()
                            if isinstance(obj, dict)
                            else ""
                        )
                        if not ws_val:
                            continue
                        tail = ws_val.split("/", 1)[-1].casefold()
                        base_name = (
                            ws_val.split(":")[-2].casefold()
                            if ws_val.startswith("local:")
                            else ws_val.rsplit("/", 1)[-1].casefold()
                        )
                        if (tail and tail in hint_low) or (
                            len(base_name) >= 3 and base_name in hint_low
                        ):
                            _add_ws(ws_val)
                except (OSError, ValueError, UnicodeError):
                    continue

        if not candidate_ws_ids:
            return None

        for ws_cand in candidate_ws_ids:
            ws_hash = hashlib.sha256(ws_cand.encode("utf-8")).hexdigest()
            cards: list[dict[str, Any]] = []
            seen_sigs: set[str] = set()

            # 1) Read local RamDisk WorkspaceBus SQLite DB directly (<0.5ms, read-only).
            for bdir in bus_dirs:
                db_file = bdir / f"{ws_hash}.sqlite3"
                if not db_file.exists() or db_file.is_symlink() or not db_file.is_file():
                    continue
                try:
                    uri = f"file:{urllib.parse.quote(str(db_file))}?mode=ro"
                    conn = sqlite3.connect(uri, uri=True, timeout=0.05)
                    conn.row_factory = sqlite3.Row
                    try:
                        rows = conn.execute(
                            """
                            SELECT id, dedupe_key, harness, kind, summary, body, files_json
                            FROM messages
                            WHERE kind IN ('decision', 'architecture', 'pitfall')
                            ORDER BY seq DESC
                            LIMIT 8
                            """
                        ).fetchall()
                    finally:
                        conn.close()
                    for r in rows:
                        summary = str(r["summary"] or "").strip()
                        if not summary:
                            continue
                        sig = f"{r['kind']}:{summary}"
                        if sig in seen_sigs:
                            continue
                        seen_sigs.add(sig)
                        cards.append(
                            {
                                "id": str(r["id"] or ""),
                                "kind": str(r["kind"] or "decision"),
                                "harness": str(r["harness"] or ""),
                                "summary": summary,
                                "body": str(r["body"] or "").strip(),
                                "files": json.loads(r["files_json"] or "[]"),
                            }
                        )
                except (sqlite3.Error, OSError, ValueError):
                    continue

            # 2) Merge cached V2 brief JSON from RamDisk (<0.2ms).
            brief_fname = f"workspace_brief_{ws_hash[:12]}.json"
            for bf_dir in brief_dirs:
                bf_path = bf_dir / brief_fname
                if not bf_path.exists() or bf_path.is_symlink() or not bf_path.is_file():
                    continue
                try:
                    bf_obj = json.loads(bf_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeError):
                    continue
                if not isinstance(bf_obj, dict):
                    continue
                raw_sources: list[Any] = []
                if isinstance(bf_obj.get("cards"), list):
                    raw_sources.extend(bf_obj["cards"])
                rb = bf_obj.get("remote_brief")
                if isinstance(rb, dict):
                    for lk in ("active_decisions", "decisions", "cards", "recent_entries", "items"):
                        if isinstance(rb.get(lk), list):
                            raw_sources.extend(rb[lk])
                for item in raw_sources:
                    if not isinstance(item, dict):
                        continue
                    kind = str(item.get("kind") or "decision").strip()
                    if kind not in ("decision", "architecture", "pitfall"):
                        continue
                    summary = str(item.get("summary") or "").strip()
                    if not summary:
                        continue
                    sig = f"{kind}:{summary}"
                    if sig in seen_sigs:
                        continue
                    seen_sigs.add(sig)
                    cards.append(
                        {
                            "id": str(item.get("id") or ""),
                            "kind": kind,
                            "harness": str(item.get("harness") or ""),
                            "summary": summary,
                            "body": str(item.get("body") or "").strip(),
                            "files": list(item.get("files") or [])
                            if isinstance(item.get("files"), list)
                            else [],
                        }
                    )

            normalized = _normalize_workspace_brief({"workspace_id": ws_cand, "cards": cards[:5]})
            if normalized is not None:
                return normalized

        return None

    # ------------------------------------------------------------------
    # SessionStart (hard 1.5s timeout -> instant Tier 4 hot cache)
    # ------------------------------------------------------------------
    def session_start_context(
        self,
        *,
        timeout_seconds: float | None = None,
        max_chars: int | None = None,
        max_notebook_chars: int | None = None,
        recent_limit: int | None = None,
        include_resonance: bool = True,
        context_hint: str = "",
        conversation_id: str = "",
        workspace_id: str = "",
        cwd: str | Path | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Fetch SessionStart context under a hard wall-clock ceiling (default 1.5s).

        Falls back immediately to local RamDisk snapshot + ~/.hakimi-memory/cache.sqlite3
        + pending outbox on timeout, offline route, or transport error.
        """
        started = time.monotonic()
        budget = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else self.config.session_start_timeout_seconds
        )
        deadline = started + max(0.05, budget)
        eff_max_chars = int(max_chars if max_chars is not None else self.config.max_context_chars)
        eff_nb_chars = int(
            max_notebook_chars if max_notebook_chars is not None else self.config.max_notebook_chars
        )
        eff_recent = int(recent_limit if recent_limit is not None else self.config.inject_recent)

        result_box: dict[str, Any] = {}
        done_event = threading.Event()
        clean_hint = " ".join(str(context_hint or "").split())[:500]
        eff_cid = str(conversation_id or os.environ.get("HAKIMI_CONVERSATION_ID") or "").strip()
        ws_brief = self._gather_workspace_brief(
            workspace_id=workspace_id,
            context_hint=clean_hint,
            cwd=cwd,
        )

        def _fetch_online() -> None:
            try:
                query_params: dict[str, Any] = {
                    "client": self.config.client_name,
                    "max_chars": eff_max_chars,
                    "max_notebook_chars": eff_nb_chars,
                    "recent_limit": eff_recent,
                    "include_resonance": "true" if include_resonance else "false",
                }
                if self.config.compact_history:
                    query_params["recent_archive_state"] = "all"
                rem_s = max(0.05, deadline - time.monotonic())
                if clean_hint:
                    query_params["query"] = clean_hint
                    embed_budget_ms = max(
                        100,
                        min(
                            int(self.config.query_embed_timeout_ms),
                            int((rem_s - 0.35) * 1000),
                        ),
                    )
                    query_params["query_embed_timeout_ms"] = embed_budget_ms
                data, route = self.router.request_json(
                    "GET",
                    "/v1/session-context",
                    query=query_params,
                    timeout_s=rem_s,
                    deadline=deadline,
                )
                result_box["data"] = data
                result_box["route"] = route
                # Single-RTT fast path: v2.1+ honors recent_archive_state=all directly.
                # Fall back to GET /v1/events ONLY on older servers lacking recall_mode/thread_focus
                # where len(recent) < eff_recent and total_active < eff_recent.
                if self.config.compact_history and eff_recent > 0:
                    recent_items = (
                        data.get("recent") if isinstance(data.get("recent"), list) else []
                    )
                    target_recent = min(50, eff_recent)
                    total_act = int(data.get("total_active") or 0)
                    has_single_rtt = (
                        "recall_mode" in data
                        or "thread_focus" in data
                        or any(
                            isinstance(ev, dict) and ev.get("archive_state") == "archived"
                            for ev in recent_items
                        )
                    )
                    if (
                        not has_single_rtt
                        and len(recent_items) < target_recent
                        and total_act < target_recent
                    ):
                        history, _ = self.router.request_json(
                            "GET",
                            "/v1/events",
                            query={
                                "archive_state": "all",
                                "limit": target_recent,
                                "order": "desc",
                            },
                            timeout_s=max(0.05, deadline - time.monotonic() - 0.05),
                            deadline=deadline - 0.05,
                        )
                        items = history.get("items", [])
                        if items and len(items) >= len(recent_items):
                            result_box["data"] = {**data, "recent": list(reversed(items))}
            except Exception as exc:
                result_box["error"] = exc
            finally:
                done_event.set()

        worker = threading.Thread(target=_fetch_online, daemon=True)
        worker.start()

        wait_budget = max(0.01, deadline - time.monotonic())
        finished = done_event.wait(timeout=wait_budget)

        if (
            (finished or self.config.compact_history)
            and "data" in result_box
            and "route" in result_box
        ):
            data = result_box["data"]
            route = result_box["route"]
            # Merge any unsynced local outbox turns so they stay visible immediately.
            pending = self.outbox.pending_events(limit=20)
            merged_data = dict(data)
            if ws_brief is not None and "workspace_brief" not in merged_data:
                merged_data["workspace_brief"] = ws_brief
            if clean_hint:
                merged_data.setdefault("context_hint", clean_hint)
            if pending:
                existing_recent = list(data.get("recent") or [])
                existing_ids = {str(e.get("id") or "") for e in existing_recent if e.get("id")}
                existing_dkeys = {
                    str(e.get("dedupe_key") or "") for e in existing_recent if e.get("dedupe_key")
                }
                for item in pending:
                    key = str(item.get("dedupe_key") or "")
                    ev_id = str(item.get("id") or (default_event_id(key) if key else ""))
                    if (ev_id and ev_id in existing_ids) or (key and key in existing_dkeys):
                        continue
                    if not ev_id and not key:
                        continue
                    if ev_id:
                        existing_ids.add(ev_id)
                    if key:
                        existing_dkeys.add(key)
                    sc = str(item.get("source_client") or self.config.client_name)
                    existing_recent.append(
                        {
                            "id": ev_id,
                            "dedupe_key": key,
                            "source_client": sc,
                            "source_badge": source_badge_for(sc),
                            "timestamp_utc": item.get("timestamp_utc") or "",
                            "tag": item.get("tag") or "日常交流",
                            "dialogue": item.get("dialogue") or {},
                            "pending_sync": True,
                        }
                    )
                merged_data["recent"] = existing_recent

            snap_path = self.ramdisk.write_session_snapshot(
                merged_data,
                conversation_id=eff_cid,
                context_hint=clean_hint,
            )
            if snap_path:
                merged_data["ramdisk_snapshot"] = snap_path

            # Warm local cache asynchronously-safe (<5ms) so Tier 4 stays fresh.
            try:
                self.cache.update_from_session_context(merged_data)
            except Exception:
                pass

            rendered = render_session_context(
                merged_data,
                max_chars=eff_max_chars,
                max_notebook_chars=eff_nb_chars,
                inject_recent=eff_recent,
                route_tier=route.name,
                offline=False,
                timezone_name=self.config.timezone,
                compact_history=self.config.compact_history,
            )
            elapsed_ms = (time.monotonic() - started) * 1000.0
            meta_online: dict[str, Any] = {
                "tier": route.name,
                "tier_num": route.tier,
                "offline": False,
                "latency_ms": round(elapsed_ms, 2),
                "chars": len(rendered),
                "recent_count": len(merged_data.get("recent") or []),
                "cursor": data.get("cursor"),
                "pending_outbox": len(pending),
            }
            if data.get("recall_mode"):
                meta_online["recall_mode"] = data["recall_mode"]
            if snap_path:
                meta_online["ramdisk_snapshot"] = snap_path
            return rendered, meta_online

        # Hard timeout or offline fallback -> RamDisk latest_context.json + Tier 4 SQLite + outbox.
        fallback_reason = "session_start_timeout"
        if finished and "error" in result_box:
            err = result_box["error"]
            fallback_reason = getattr(err, "code", "") or str(err) or type(err).__name__
        pending = self.outbox.pending_events(limit=50)
        offline_data = self.cache.build_session_context_data(
            recent_limit=eff_recent,
            pending_outbox_events=pending,
            context_hint=clean_hint,
            ramdisk_dir=self.config.ramdisk_dir,
        )
        if ws_brief is not None and "workspace_brief" not in offline_data:
            offline_data["workspace_brief"] = ws_brief
        snap_path = self.ramdisk.write_session_snapshot(
            offline_data,
            conversation_id=eff_cid,
            context_hint=clean_hint,
        )
        if snap_path:
            offline_data["ramdisk_snapshot"] = snap_path
        rendered = render_session_context(
            offline_data,
            max_chars=eff_max_chars,
            max_notebook_chars=eff_nb_chars,
            inject_recent=eff_recent,
            route_tier="offline",
            offline=True,
            timezone_name=self.config.timezone,
            compact_history=self.config.compact_history,
        )
        elapsed_ms = (time.monotonic() - started) * 1000.0
        meta_off: dict[str, Any] = {
            "tier": "offline",
            "tier_num": 4,
            "offline": True,
            "fallback_reason": fallback_reason,
            "latency_ms": round(elapsed_ms, 2),
            "chars": len(rendered),
            "recent_count": len(offline_data.get("recent") or []),
            "cursor": offline_data.get("cursor"),
            "pending_outbox": len(pending),
        }
        if snap_path:
            meta_off["ramdisk_snapshot"] = snap_path
        return rendered, meta_off

    # ------------------------------------------------------------------
    # Stop / Event Ingest + Offline Outbox Idempotent Replay
    # ------------------------------------------------------------------
    def record_turn(
        self,
        user: str,
        assistant: str,
        *,
        conversation_id: str = "",
        timestamp: str | None = None,
        tag: str | None = None,
        source: str | None = None,
        dedupe_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        flush_pending: bool = True,
        refresh_cache_if_stale: bool = False,
    ) -> dict[str, Any]:
        """Durably record one dialogue turn with write-ahead outbox & idempotent delivery."""
        if (
            not isinstance(user, str)
            or not user.strip()
            or not isinstance(assistant, str)
            or not assistant.strip()
        ):
            raise ValueError("Both sides of a complete dialogue are required")
        if tag is not None and (not isinstance(tag, str) or not tag.strip() or len(tag) > 128):
            raise ValueError("tag must be a nonempty string of at most 128 characters")

        ts_utc, ts_local, local_date = _parse_timestamps(timestamp, self.config.timezone)
        raw_source = source or ("manual:" + uuid.uuid4().hex)
        dkey = (dedupe_key or source_digest(raw_source)).strip()
        event_id = default_event_id(dkey)

        existing = self.outbox.lookup(dkey)
        if existing is not None and existing["status"] == "sent":
            return {
                "recorded": False,
                "duplicate": True,
                "reason": "duplicate",
                "id": existing["event_id"],
                "dedupe_key": dkey,
                "queued_offline": False,
            }

        meta = dict(metadata or {})
        if source:
            meta.setdefault("source_raw", source)

        event_payload: dict[str, Any] = {
            "id": event_id,
            "dedupe_key": dkey,
            "source_client": self.config.client_name,
            "conversation_id": str(conversation_id or ""),
            "timestamp_utc": ts_utc,
            "local_date": local_date,
            "dialogue": {"user": user, "assistant": assistant},
            "metadata": meta,
        }
        if tag:
            event_payload["tag"] = tag.strip()

        # Write-ahead into local durable outbox and warm local hot cache immediately.
        self.outbox.enqueue_event(event_payload)
        self.ramdisk.bump_write_generation()
        try:
            self.cache.upsert_event(
                {
                    **event_payload,
                    "timestamp": ts_local,
                    "source_badge": source_badge_for(self.config.client_name),
                }
            )
        except Exception:
            pass

        if not flush_pending:
            return {
                "recorded": True,
                "duplicate": False,
                "id": event_id,
                "dedupe_key": dkey,
                "tier": "offline",
                "queued_offline": True,
                "pending_outbox": self.outbox.counts()["pending"],
            }

        flush_res = self.flush_outbox(batch_size=50)
        item_res = flush_res.get("by_dedupe_key", {}).get(dkey)

        if item_res is not None:
            if refresh_cache_if_stale:
                self._maybe_refresh_hot_cache()
            return {
                "recorded": bool(item_res.get("recorded", False)),
                "duplicate": bool(item_res.get("duplicate", False)),
                "reason": "duplicate" if item_res.get("duplicate") else "recorded",
                "id": str(item_res.get("id") or event_id),
                "dedupe_key": dkey,
                "tier": flush_res.get("tier", "online"),
                "queued_offline": False,
                "flushed_count": flush_res.get("flushed", 0),
                "pending_outbox": flush_res.get("remaining", 0),
            }

        return {
            "recorded": True,
            "duplicate": False,
            "reason": "queued_offline",
            "id": event_id,
            "dedupe_key": dkey,
            "tier": "offline",
            "queued_offline": True,
            "error": flush_res.get("error", "offline"),
            "pending_outbox": self.outbox.counts()["pending"],
        }

    def flush_outbox(self, *, batch_size: int = 50) -> dict[str, Any]:
        """Replay pending offline events idempotently via POST /v1/events(/batch)."""
        chunk_limit = max(1, min(100, int(batch_size)))
        total_flushed = 0
        total_recorded = 0
        total_duplicates = 0
        last_tier = "offline"
        last_error = ""
        by_key: dict[str, dict[str, Any]] = {}

        while True:
            pending = self.outbox.pending_events(limit=chunk_limit)
            if not pending:
                break
            clean_events = [
                {k: v for k, v in item.items() if not k.startswith("_")} for item in pending
            ]
            keys = [str(ev["dedupe_key"]) for ev in clean_events]
            try:
                if len(clean_events) == 1:
                    resp, route = self.router.request_json(
                        "POST",
                        "/v1/events",
                        body=clean_events[0],
                    )
                    items_resp = [resp]
                else:
                    resp, route = self.router.request_json(
                        "POST",
                        "/v1/events/batch",
                        body={"events": clean_events},
                    )
                    items_resp = list(resp.get("results") or [])
                last_tier = route.name

                sent_keys: list[str] = []
                for idx, ev in enumerate(clean_events):
                    dkey = str(ev["dedupe_key"])
                    r = (
                        items_resp[idx]
                        if idx < len(items_resp) and isinstance(items_resp[idx], dict)
                        else {}
                    )
                    # Both recorded=True and duplicate=True are idempotent success.
                    if r.get("recorded") or r.get("duplicate") or r.get("id"):
                        sent_keys.append(dkey)
                        by_key[dkey] = r
                        if r.get("duplicate"):
                            total_duplicates += 1
                        else:
                            total_recorded += 1
                self.outbox.mark_sent(sent_keys)
                total_flushed += len(sent_keys)
                if len(sent_keys) < len(clean_events):
                    remaining_keys = [k for k in keys if k not in set(sent_keys)]
                    self.outbox.mark_failed(remaining_keys, "partial_batch_ack", permanent=False)
                    break
                if len(pending) < chunk_limit:
                    break
            except HttpError as exc:
                last_error = exc.code or str(exc)
                if exc.status in (400, 422) and len(clean_events) > 1:
                    # Isolate single malformed item so valid queued turns still flush.
                    self._flush_items_individually(clean_events, by_key)
                    total_flushed = len(by_key)
                    break
                permanent = exc.status in (400, 422)
                self.outbox.mark_failed(keys, last_error, permanent=permanent)
                break

        if total_flushed > 0:
            self.ramdisk.bump_write_generation()
            try:
                self.outbox.prune_sent(keep_days=7)
            except Exception:
                pass

        return {
            "flushed": total_flushed,
            "recorded": total_recorded,
            "duplicates": total_duplicates,
            "remaining": self.outbox.counts()["pending"],
            "tier": last_tier,
            "error": last_error,
            "by_dedupe_key": by_key,
        }

    def _flush_items_individually(
        self,
        events: list[dict[str, Any]],
        by_key: dict[str, dict[str, Any]],
    ) -> None:
        for ev in events:
            dkey = str(ev["dedupe_key"])
            try:
                resp, _ = self.router.request_json("POST", "/v1/events", body=ev)
                self.outbox.mark_sent([dkey])
                by_key[dkey] = resp
            except HttpError as exc:
                self.outbox.mark_failed(
                    [dkey],
                    exc.code or str(exc),
                    permanent=exc.status in (400, 422),
                )
                if exc.retryable:
                    break

    def _maybe_refresh_hot_cache(self) -> None:
        try:
            age = time.time() - self.cache.synced_at()
            if age >= self.config.hot_cache_sync_interval_seconds:
                self.sync_hot_cache(timeout_s=1.5)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Hot Cache Sync, Recall, Evidence, Notebook, Amendments, Status
    # ------------------------------------------------------------------
    def sync_hot_cache(
        self,
        *,
        force_full: bool = False,
        recent_limit: int = 50,
        episodes_days: int | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "recent_limit": recent_limit,
        }
        if episodes_days is not None:
            query["episodes_days"] = int(episodes_days)
        if not force_full:
            cur = self.cache.cursor()
            if cur is not None:
                query["since_cursor"] = cur
        data, route = self.router.request_json(
            "GET",
            "/v1/sync/hot-cache",
            query=query,
            timeout_s=timeout_s or max(self.config.request_timeout_seconds, 6.0),
        )
        stats = self.cache.apply_hot_cache_payload(data)
        if data.get("cursor") is not None:
            try:
                self.ramdisk.update_cursor(int(data["cursor"]))
            except (TypeError, ValueError):
                pass
        return {
            "synced": True,
            "tier": route.name,
            "full_snapshot": bool(data.get("full_snapshot", True)),
            "cursor": data.get("cursor"),
            "cache": stats,
        }

    def recall(
        self,
        query: str,
        *,
        top_k: int = 10,
        layers: list[str] | None = None,
        source_clients: list[str] | None = None,
        time_range: dict[str, Any] | None = None,
        include_evidence: bool = False,
        expand_hops: int = 1,
    ) -> dict[str, Any]:
        if not query or not query.strip():
            raise ValueError("Search query cannot be empty")
        body: dict[str, Any] = {
            "query": query.strip(),
            "limit": max(1, min(50, int(top_k))),
            "expand_hops": int(expand_hops),
            "include_raw_evidence": bool(include_evidence),
        }
        if layers:
            body["layers"] = list(layers)
        if source_clients:
            body["source_clients"] = list(source_clients)
        if time_range:
            body["time_range"] = time_range

        cursor_token = self.known_cursor_token()
        cached_hit = self.ramdisk.get_query("recall", body, cursor_token=cursor_token)
        if cached_hit is not None:
            cached_hit["from_ramdisk_cache"] = True
            self.ramdisk.write_latest_recall(cached_hit)
            return cached_hit

        try:
            resp, route = self.router.request_json("POST", "/v1/recall", body=body)
            resp["tier"] = route.name
            resp["offline"] = False
            self.ramdisk.put_query(
                "recall",
                body,
                resp,
                cursor_token=cursor_token,
                is_recall=True,
            )
            return resp
        except HttpError as exc:
            if not exc.retryable and exc.status not in (0, 401):
                raise
            items = self.cache.search(
                query.strip(),
                limit=top_k,
                layers=layers,
                source_clients=source_clients,
            )
            offline_resp = {
                "query": query.strip(),
                "used_semantic_vector": False,
                "items": items,
                "tier": "offline",
                "offline": True,
                "fallback_reason": exc.code or str(exc),
            }
            self.ramdisk.write_latest_recall(offline_resp)
            return offline_resp

    def latest_focus(
        self,
        *,
        limit_threads: int = 4,
        turns_per_thread: int = 2,
        source_client: str | None = None,
    ) -> dict[str, Any]:
        """Fetch top distinct conversation threads across clients (with RamDisk fallback)."""
        query_params: dict[str, Any] = {
            "limit_threads": max(1, min(10, int(limit_threads))),
            "turns_per_thread": max(1, min(5, int(turns_per_thread))),
        }
        if source_client:
            query_params["source_client"] = source_client
        cursor_token = self.known_cursor_token()
        cached = self.ramdisk.get_query("focus", query_params, cursor_token=cursor_token)
        if cached is not None:
            cached["from_ramdisk_cache"] = True
            return cached
        try:
            resp, route = self.router.request_json("GET", "/v1/focus", query=query_params)
            resp["tier"] = route.name
            resp["offline"] = False
            self.ramdisk.put_query("focus", query_params, resp, cursor_token=cursor_token)
            return resp
        except HttpError as exc:
            if not exc.retryable and exc.status not in (0, 401):
                raise
            fallback = self.cache.latest_focus(
                limit_threads=int(query_params["limit_threads"]),
                turns_per_thread=int(query_params["turns_per_thread"]),
                source_clients=[source_client] if source_client else None,
                pending_outbox_events=self.outbox.pending_events(limit=50),
                ramdisk_dir=self.config.ramdisk_dir,
            )
            return {
                **fallback,
                "tier": "offline",
                "offline": True,
                "fallback_reason": exc.code or str(exc),
            }

    def entity_timeline(
        self,
        entity: str,
        *,
        include_evidence: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Fetch chronological bi-temporal evolution timeline for an entity."""
        clean_ent = str(entity or "").strip()
        if not clean_ent:
            raise ValueError("entity is required")
        query_params: dict[str, Any] = {
            "include_evidence": "true" if include_evidence else "false",
            "limit": max(1, min(300, int(limit))),
        }
        cache_key_params = {"entity": clean_ent, **query_params}
        cursor_token = self.known_cursor_token()
        cached = self.ramdisk.get_query("timeline", cache_key_params, cursor_token=cursor_token)
        if cached is not None:
            cached["from_ramdisk_cache"] = True
            return cached
        encoded = urllib.parse.quote(clean_ent, safe="")
        try:
            resp, route = self.router.request_json(
                "GET",
                f"/v1/entities/{encoded}/timeline",
                query=query_params,
            )
            resp["tier"] = route.name
            resp["offline"] = False
            self.ramdisk.put_query("timeline", cache_key_params, resp, cursor_token=cursor_token)
            return resp
        except HttpError as exc:
            if not exc.retryable and exc.status not in (0, 401):
                raise
            fallback = self.cache.entity_timeline(
                clean_ent,
                include_evidence=include_evidence,
                limit=int(query_params["limit"]),
            )
            return {
                **fallback,
                "tier": "offline",
                "offline": True,
                "fallback_reason": exc.code or str(exc),
            }

    def read_conversation(
        self,
        event_id: str,
        *,
        before: int = 2,
        after: int = 2,
        time_range: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read full, unmodified owner turns around a recalled event without a model call."""
        clean = str(event_id or "").strip()
        if not clean:
            raise ValueError("event_id is required")
        encoded = urllib.parse.quote(clean, safe="")
        query: dict[str, Any] = {
            "before": max(0, min(10, int(before))),
            "after": max(0, min(10, int(after))),
        }
        if isinstance(time_range, dict):
            if time_range.get("start") is not None:
                query["time_start"] = time_range["start"]
            if time_range.get("end") is not None:
                query["time_end"] = time_range["end"]
        resp, route = self.router.request_json(
            "GET",
            f"/v1/events/{encoded}/conversation",
            query=query,
        )
        resp["tier"] = route.name
        resp["offline"] = False
        return resp

    def review_conversation(
        self,
        event_id: str,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Request an on-demand cited review of an entire private conversation (no DB write)."""
        clean = str(event_id or "").strip()
        if not clean:
            raise ValueError("event_id is required")
        encoded = urllib.parse.quote(clean, safe="")
        resp, route = self.router.request_json(
            "POST",
            f"/v1/events/{encoded}/conversation-review",
            timeout_s=max(self.config.request_timeout_seconds, float(timeout_s)),
        )
        resp["tier"] = route.name
        resp["offline"] = False
        return resp

    def get_evidence(
        self, ids: list[str], *, include_amendments: bool = True
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        offline_ids: list[str] = []
        for item_id in ids:
            clean = str(item_id).strip()
            if not clean:
                continue
            encoded = urllib.parse.quote(clean, safe="")
            path = (
                f"/v1/episodes/{encoded}"
                if clean.startswith(("archive_", "ep_"))
                else f"/v1/events/{encoded}"
            )
            try:
                resp, route = self.router.request_json("GET", path)
                if not include_amendments and "amendments" in resp:
                    resp = dict(resp)
                    resp.pop("amendments", None)
                resp["tier"] = route.name
                results.append(resp)
            except HttpError as exc:
                if exc.status == 404:
                    results.append({"id": clean, "error": "not_found"})
                elif exc.retryable:
                    offline_ids.append(clean)
                else:
                    raise
        if offline_ids:
            results.extend(self.cache.get_evidence(offline_ids))
        return results

    def list_recent(
        self,
        *,
        limit: int = 20,
        archive_state: str = "active",
        source_client: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "archive_state": archive_state,
            "limit": max(1, min(200, int(limit))),
            "order": "desc",
        }
        if source_client:
            query["source_client"] = source_client
        try:
            resp, route = self.router.request_json("GET", "/v1/events", query=query)
            resp["tier"] = route.name
            resp["offline"] = False
            return resp
        except HttpError as exc:
            if not exc.retryable:
                raise
            items = self.cache.list_recent(
                limit=limit,
                source_filter=source_client,
                pending_outbox_events=self.outbox.pending_events(limit=50),
            )
            return {
                "items": list(reversed(items)),
                "total": len(items),
                "tier": "offline",
                "offline": True,
            }

    def add_note(
        self,
        content: str,
        *,
        section: str = "manual_memo",
        title: str | None = None,
        tags: list[str] | None = None,
        pinned: bool = False,
        slug: str | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        if not content or not content.strip():
            raise ValueError("Note content cannot be empty")
        if section == "note_doc" and slug:
            body: dict[str, Any] = {
                "slug": slug.strip(),
                "content": content,
                "tags": list(tags or []),
                "mode": "append",
                "source_client": self.config.client_name,
            }
            if title:
                body["title"] = title
            if category:
                body["category"] = category
            resp, route = self.router.request_json("POST", "/v1/notes", body=body)
            self.ramdisk.bump_write_generation()
            resp["tier"] = route.name
            return resp

        body = {
            "section": section,
            "content": content,
            "tags": list(tags or []),
            "pinned": bool(pinned),
            "source_client": self.config.client_name,
        }
        if title:
            body["title"] = title
        resp, route = self.router.request_json("POST", "/v1/notebook", body=body)
        self.ramdisk.bump_write_generation()
        resp["tier"] = route.name
        return resp

    def amend_event(
        self,
        event_id: str,
        content: str,
        *,
        kind: str = "note",
        author: str = "boiser",
    ) -> dict[str, Any]:
        """Attach a non-destructive amendment to an immutable Layer 0 event."""
        if not event_id or not event_id.strip():
            raise ValueError("event_id is required")
        if not content or not content.strip():
            raise ValueError("Amendment content cannot be empty")
        encoded_id = urllib.parse.quote(event_id.strip(), safe="")
        resp, route = self.router.request_json(
            "POST",
            f"/v1/events/{encoded_id}/amendments",
            body={"kind": kind, "content": content.strip(), "author": author},
        )
        self.ramdisk.bump_write_generation()
        resp["tier"] = route.name
        return resp

    def record_experience(
        self,
        summary: str,
        *,
        topic: str | None = None,
        entities: list[str] | None = None,
        tags: list[str] | None = None,
        source: str | None = None,
        visibility: str = "owner_private",
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        if not summary or not summary.strip():
            raise ValueError("Experience summary cannot be empty")
        src = source or self.config.client_name
        if visibility == "public":
            body: dict[str, Any] = {
                "source": src,
                "event_type": "experience",
                "topic": topic or "experience",
                "summary": summary.strip(),
                "tags": list(tags or []),
                "entities": list(entities or []),
            }
            if dedupe_key:
                body["dedupe_key"] = dedupe_key
            resp, route = self.router.request_json("POST", "/v1/world/events", body=body)
            self.ramdisk.bump_write_generation()
            resp["tier"] = route.name
            return resp

        body = {
            "source": src,
            "topic": topic or "experience",
            "text": summary.strip(),
            "category": "experience",
            "tags": list(tags or []),
            "entities": list(entities or []),
        }
        if dedupe_key:
            body["dedupe_key"] = dedupe_key
        resp, route = self.router.request_json("POST", "/v1/facts", body=body)
        self.ramdisk.bump_write_generation()
        resp["tier"] = route.name
        return resp

    def trigger_archive(self, *, force: bool = False) -> dict[str, Any]:
        """Legacy/manual server-side batch trigger (episodic summaries are being retired)."""
        resp, route = self.router.request_json(
            "POST",
            "/v1/episodes/archive-now",
            body={"force": bool(force)},
            timeout_s=max(self.config.request_timeout_seconds, 15.0),
        )
        resp["tier"] = route.name
        return resp

    def status(self, *, force_probe: bool = False) -> dict[str, Any]:
        route = self.router.select_route(force_probe=force_probe)
        result: dict[str, Any] = {
            "client_version": CLIENT_VERSION,
            "mode": self.config.mode,
            "config": self.config.to_safe_dict(),
            "route": route.to_dict(),
            "hot_cache": self.cache.stats(),
            "outbox": self.outbox.counts(),
            "server": None,
        }
        if route.is_online:
            try:
                server_status, active_route = self.router.request_json("GET", "/v1/status")
                result["route"] = active_route.to_dict()
                result["server"] = server_status
            except HttpError as exc:
                result["server_error"] = {
                    "status": exc.status,
                    "code": exc.code,
                    "message": str(exc),
                }
        return result

    def mcp_call(self, rpc_payload: dict[str, Any], *, timeout_s: float = 15.0) -> dict[str, Any]:
        """Forward a JSON-RPC 2.0 MCP call to POST /mcp using 4-tier routing."""
        resp, _route = self.router.request_json(
            "POST",
            "/mcp",
            body=rpc_payload,
            timeout_s=timeout_s,
            extra_headers={"Accept": "application/json, text/event-stream"},
        )
        return resp

    # ------------------------------------------------------------------
    # Zone K Isolated Knowledge Vault
    # ------------------------------------------------------------------

    def knowledge_list(
        self,
        *,
        origin: str | None = None,
        category: str | None = None,
        modality: str | None = None,
        tag: str | None = None,
        include_archived: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "include_archived": "true" if include_archived else "false",
            "limit": max(1, min(500, int(limit))),
        }
        if origin:
            query["origin"] = origin
        if category:
            query["category"] = category
        if modality:
            query["modality"] = modality
        if tag:
            query["tag"] = tag
        resp, route = self.router.request_json("GET", "/v1/knowledge/docs", query=query)
        resp["tier"] = route.name
        return resp

    def knowledge_search(
        self,
        query: str,
        *,
        top_k: int = 10,
        origin: str | None = None,
        category: str | None = None,
        modality: str | None = None,
        tag: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "query": str(query or "").strip(),
            "top_k": max(1, min(50, int(top_k))),
        }
        if origin:
            body["origin"] = origin
        if category:
            body["category"] = category
        if modality:
            body["modality"] = modality
        if tag:
            body["tag"] = tag
        resp, route = self.router.request_json("POST", "/v1/knowledge/search", body=body)
        resp["tier"] = route.name
        return resp

    def knowledge_upload(
        self,
        file_path: str | Path,
        *,
        title: str | None = None,
        category: str = "research",
        tags: list[str] | None = None,
        caption: str = "",
        source_uri: str = "",
        pinned: bool = False,
    ) -> dict[str, Any]:
        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        raw = path.read_bytes()
        body: dict[str, Any] = {
            "filename": path.name,
            "content_b64": base64.b64encode(raw).decode("ascii"),
            "category": category,
            "tags": list(tags or []),
            "caption": caption,
            "source_uri": source_uri or str(path),
            "pinned": bool(pinned),
        }
        if title:
            body["title"] = title
        resp, route = self.router.request_json(
            "POST",
            "/v1/knowledge/upload",
            body=body,
            timeout_s=max(self.config.request_timeout_seconds, 30.0),
        )
        resp["tier"] = route.name
        return resp

    def knowledge_ingest_text(
        self,
        title: str,
        content: str,
        *,
        summary: str = "",
        category: str = "concept",
        modality: str = "markdown",
        tags: list[str] | None = None,
        entities: list[str] | None = None,
        source_uri: str = "",
        pinned: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "title": str(title or "").strip(),
            "content": str(content or "").strip(),
            "summary": summary,
            "category": category,
            "modality": modality,
            "tags": list(tags or []),
            "entities": list(entities or []),
            "source_uri": source_uri,
            "pinned": bool(pinned),
        }
        resp, route = self.router.request_json("POST", "/v1/knowledge/ingest-text", body=body)
        resp["tier"] = route.name
        return resp

    def knowledge_distill(
        self,
        *,
        event_ids: list[str] | None = None,
        limit: int = 30,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "limit": max(1, min(100, int(limit))),
            "dry_run": bool(dry_run),
        }
        if event_ids:
            body["event_ids"] = list(event_ids)
        resp, route = self.router.request_json(
            "POST",
            "/v1/knowledge/distill",
            body=body,
            timeout_s=max(self.config.request_timeout_seconds, 30.0),
        )
        resp["tier"] = route.name
        return resp
