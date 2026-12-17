"""High-level hakimi-memory thin client with 4-tier routing, hot cache & outbox.

Pure Python 3.9+ standard library only.
"""

from __future__ import annotations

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
from .local_store import HotCacheStore, OutboxStore, render_session_context
from .router import EndpointRouter, HttpError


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
    ) -> tuple[str, dict[str, Any]]:
        """Fetch SessionStart context under a hard wall-clock ceiling (default 1.5s).

        Falls back immediately to local ~/.hakimi-memory/cache.sqlite3 + pending
        outbox on timeout, offline route, or transport error.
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

        def _fetch_online() -> None:
            try:
                query_params: dict[str, Any] = {
                    "client": self.config.client_name,
                    "max_chars": eff_max_chars,
                    "max_notebook_chars": eff_nb_chars,
                    "recent_limit": eff_recent,
                    "include_resonance": "true" if include_resonance else "false",
                }
                if clean_hint:
                    query_params["query"] = clean_hint
                data, route = self.router.request_json(
                    "GET",
                    "/v1/session-context",
                    query=query_params,
                    timeout_s=max(0.05, deadline - time.monotonic()),
                    deadline=deadline,
                )
                result_box["data"] = data
                result_box["route"] = route
                # The server's rendered active-only window may have dropped long turns.
                # Keep the first response if the optional history fetch times out.
                if self.config.compact_history and eff_recent > 0:
                    history, _ = self.router.request_json(
                        "GET",
                        "/v1/events",
                        query={
                            "archive_state": "all",
                            "limit": min(50, eff_recent),
                            "order": "desc",
                        },
                        timeout_s=max(0.05, deadline - time.monotonic() - 0.05),
                        deadline=deadline - 0.05,
                    )
                    items = history.get("items", [])
                    if items and len(items) >= len(data.get("recent") or []):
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
            # Warm local cache asynchronously-safe (<5ms) so Tier 4 stays fresh.
            try:
                self.cache.update_from_session_context(data)
            except Exception:
                pass
            # Merge any unsynced local outbox turns so they stay visible immediately.
            pending = self.outbox.pending_events(limit=20)
            merged_data = dict(data)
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
            return rendered, {
                "tier": route.name,
                "tier_num": route.tier,
                "offline": False,
                "latency_ms": round(elapsed_ms, 2),
                "chars": len(rendered),
                "recent_count": len(merged_data.get("recent") or []),
                "cursor": data.get("cursor"),
                "pending_outbox": len(pending),
            }

        # Hard timeout or offline fallback -> Tier 4 local SQLite hot cache + outbox.
        fallback_reason = "session_start_timeout"
        if finished and "error" in result_box:
            err = result_box["error"]
            fallback_reason = getattr(err, "code", "") or str(err) or type(err).__name__
        pending = self.outbox.pending_events(limit=50)
        offline_data = self.cache.build_session_context_data(
            recent_limit=eff_recent,
            pending_outbox_events=pending,
            context_hint=clean_hint,
        )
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
        return rendered, {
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
        try:
            resp, route = self.router.request_json("POST", "/v1/recall", body=body)
            resp["tier"] = route.name
            resp["offline"] = False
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
            return {
                "query": query.strip(),
                "used_semantic_vector": False,
                "items": items,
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
