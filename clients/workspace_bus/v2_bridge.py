"""Lightweight stdlib HTTP bridge from V1 local Workspace Bus to V2 Workspace Memory.

Aligned with the fixed V2 REST contract:
- POST /v1/workspaces/entries
- GET  /v1/workspaces/entries
- GET  /v1/workspaces/brief
- POST /v1/workspaces/recall
- POST /v1/workspaces/entries/{entry_id}/supersede

Workspace identity is sent strictly in the `X-Hakimi-Workspace` header (never in URL
or query params) and authentication in `Authorization: Bearer <token>`.
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .redact import redact_text
from .store import HIGH_SIGNAL_KINDS, WorkspaceBus
from .workspace_id import validate_workspace_id

ENV_WORKSPACE_URL = "HAKIMI_WORKSPACE_URL"
ENV_WORKSPACE_TOKEN = "HAKIMI_WORKSPACE_TOKEN"
ENV_WORKSPACE_TIMEOUT = "HAKIMI_WORKSPACE_TIMEOUT"

WORKSPACE_HEADER = "X-Hakimi-Workspace"
DEFAULT_V2_ROUTE_PREFIX = "/v1/workspaces"
_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\Z")


class V2BridgeError(RuntimeError):
    """Structured HTTP / config error from the V2 Workspace Bridge (never leaks token)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"[{self.status}:{self.code}] {self.message}")


def load_token_from_file(path: str | Path) -> str:
    """Read a Bearer token from a local file without passing credentials via CLI argv."""
    token_path = Path(path).expanduser()
    if token_path.is_symlink():
        raise V2BridgeError(0, "invalid_token_file", "Token file must not be a symlink")
    try:
        raw = token_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise V2BridgeError(0, "invalid_token_file", f"Unable to read token file: {exc}") from None
    token = raw.strip()
    if not token:
        raise V2BridgeError(0, "missing_token", "Token file is empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise V2BridgeError(0, "invalid_token_file", "Token file contains control characters")
    return token


def _validate_entry_id(entry_id: str) -> str:
    if not isinstance(entry_id, str) or ".." in entry_id or not _ENTRY_ID_RE.fullmatch(entry_id):
        raise ValueError("entry_id must match ^[A-Za-z0-9._-]{1,128}$ without '..'")
    return entry_id


@dataclass(frozen=True)
class V2BridgeConfig:
    """Configuration for the optional V2 remote Workspace Memory bridge."""

    base_url: str = ""
    token: str = field(default="", repr=False)
    timeout: float = 10.0
    route_prefix: str = DEFAULT_V2_ROUTE_PREFIX

    @property
    def enabled(self) -> bool:
        return bool(self.base_url.strip() and self.token.strip())

    def normalized_base_url(self) -> str:
        raw = self.base_url.strip().rstrip("/")
        if not raw:
            raise V2BridgeError(0, "bridge_unconfigured", f"{ENV_WORKSPACE_URL} is not configured")
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise V2BridgeError(
                0,
                "invalid_base_url",
                "HAKIMI_WORKSPACE_URL must be an http:// or https:// URL",
            )
        return raw

    @classmethod
    def from_env(
        cls,
        *,
        base_url: str | None = None,
        token_file: str | Path | None = None,
        route_prefix: str = DEFAULT_V2_ROUTE_PREFIX,
    ) -> V2BridgeConfig:
        resolved_url = (
            base_url.strip()
            if base_url is not None and base_url.strip()
            else os.environ.get(ENV_WORKSPACE_URL, "").strip()
        )
        if token_file is not None and str(token_file).strip():
            resolved_token = load_token_from_file(token_file)
        else:
            resolved_token = os.environ.get(ENV_WORKSPACE_TOKEN, "").strip()

        raw_timeout = os.environ.get(ENV_WORKSPACE_TIMEOUT, "").strip()
        timeout = 10.0
        if raw_timeout:
            try:
                parsed = float(raw_timeout)
                if math.isfinite(parsed) and parsed > 0:
                    timeout = min(parsed, 120.0)
            except ValueError:
                pass
        return cls(
            base_url=resolved_url,
            token=resolved_token,
            timeout=timeout,
            route_prefix=route_prefix,
        )


class V2WorkspaceBridge:
    """Stdlib-only JSON HTTP client for promoting/pulling V2 Workspace Memory."""

    def __init__(self, config: V2BridgeConfig | None = None) -> None:
        self.config = config if config is not None else V2BridgeConfig.from_env()

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def endpoint_url(self, suffix: str) -> str:
        """Build fixed V2 endpoint URL (never embeds workspace_id in URL path)."""
        base = self.config.normalized_base_url()
        prefix = "/" + self.config.route_prefix.strip("/")
        clean_suffix = "/" + suffix.lstrip("/") if suffix else ""
        return f"{base}{prefix}{clean_suffix}"

    def _request_json(
        self,
        method: str,
        suffix: str,
        *,
        workspace_id: str,
        payload: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_ws = validate_workspace_id(workspace_id)
        token = self.config.token.strip()
        if not token:
            raise V2BridgeError(0, "missing_token", f"{ENV_WORKSPACE_TOKEN} is not configured")

        full_url = self.endpoint_url(suffix)
        if query:
            filtered = {k: v for k, v in query.items() if v is not None and v != ""}
            if filtered:
                full_url = f"{full_url}?{urllib.parse.urlencode(filtered)}"

        data: bytes | None = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            WORKSPACE_HEADER: clean_ws,
            "User-Agent": "hakimi-workspace-bus/0.2.0",
        }
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:  # noqa: S310
                raw_body = resp.read().decode("utf-8", errors="replace")
                if not raw_body.strip():
                    return {}
                parsed = json.loads(raw_body)
                return parsed if isinstance(parsed, dict) else {"data": parsed}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:512]
            except OSError:
                pass
            code = "http_error"
            msg = f"HTTP {exc.code}"
            try:
                err_json = json.loads(err_body)
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict):
                        code = str(err_obj.get("code") or code)
                        msg = str(err_obj.get("message") or msg)
                    elif err_json.get("detail"):
                        msg = str(err_json["detail"])
            except ValueError:
                if err_body:
                    msg = redact_text(err_body)
            raise V2BridgeError(exc.code, code, redact_text(msg)) from None
        except urllib.error.URLError as exc:
            raise V2BridgeError(0, "network_error", redact_text(str(exc.reason))) from None
        except (OSError, ValueError) as exc:
            raise V2BridgeError(0, "client_error", redact_text(str(exc))) from None

    def record_entry(self, workspace_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/workspaces/entries with `X-Hakimi-Workspace` header."""
        return self._request_json("POST", "entries", workspace_id=workspace_id, payload=entry)

    def list_entries(
        self,
        workspace_id: str,
        *,
        after_seq: int = 0,
        kind: str | None = None,
        harness: str | None = None,
        include_superseded: bool = False,
        limit: int = 30,
    ) -> dict[str, Any]:
        """GET /v1/workspaces/entries with `X-Hakimi-Workspace` header."""
        query: dict[str, Any] = {
            "after_seq": after_seq,
            "kind": kind,
            "harness": harness,
            "limit": limit,
        }
        if include_superseded:
            query["include_superseded"] = "true"
        return self._request_json("GET", "entries", workspace_id=workspace_id, query=query)

    def recall(
        self,
        workspace_id: str,
        *,
        query: str,
        kinds: Sequence[str] | None = None,
        harness: str | None = None,
        include_superseded: bool = False,
        limit: int = 10,
    ) -> dict[str, Any]:
        """POST /v1/workspaces/recall with `X-Hakimi-Workspace` header."""
        body: dict[str, Any] = {"query": query, "limit": limit}
        if kinds is not None:
            if isinstance(kinds, (str, bytes)):
                raise ValueError("kinds must be a sequence of strings, not a bare string")
            if kinds:
                body["kinds"] = list(kinds)
        if harness:
            body["harness"] = harness
        if include_superseded:
            body["include_superseded"] = True
        return self._request_json("POST", "recall", workspace_id=workspace_id, payload=body)

    def brief(
        self,
        workspace_id: str,
        *,
        limit_decisions: int | None = None,
        limit_recent: int | None = None,
    ) -> dict[str, Any]:
        """GET /v1/workspaces/brief with `X-Hakimi-Workspace` header."""
        query: dict[str, Any] = {}
        if limit_decisions is not None:
            query["limit_decisions"] = limit_decisions
        if limit_recent is not None:
            query["limit_recent"] = limit_recent
        return self._request_json("GET", "brief", workspace_id=workspace_id, query=query or None)

    def supersede_entry(
        self,
        workspace_id: str,
        entry_id: str,
        *,
        superseded_by: str,
        harness: str = "",
    ) -> dict[str, Any]:
        """POST /v1/workspaces/entries/{entry_id}/supersede with `X-Hakimi-Workspace` header."""
        clean_entry_id = _validate_entry_id(entry_id)
        body: dict[str, Any] = {"superseded_by": superseded_by}
        if harness:
            body["harness"] = harness
        return self._request_json(
            "POST",
            f"entries/{clean_entry_id}/supersede",
            workspace_id=workspace_id,
            payload=body,
        )

    def promote_bus_messages(
        self,
        bus: WorkspaceBus,
        *,
        kinds: Sequence[str] = HIGH_SIGNAL_KINDS,
        limit: int = 50,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Promote unpromoted V1 bus messages to V2 and mark succeeded ones promoted."""
        if isinstance(kinds, (str, bytes)):
            raise ValueError("kinds must be a sequence of strings, not a bare string")
        allowed_kinds = set(kinds)
        batch = bus.read(since=0, limit=limit, unpromoted_only=True)

        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for msg in batch["messages"]:
            if allowed_kinds and msg["kind"] not in allowed_kinds:
                continue
            payload = {
                "kind": msg["kind"],
                "harness": msg["harness"],
                "summary": redact_text(msg["summary"]),
                "body": redact_text(msg["body"]),
                "files": msg["files"],
                "commit_sha": msg["commit_sha"],
                "tags": msg["tags"],
                "conversation_id": msg["conversation_id"],
                "refs": msg["refs"],
                "dedupe_key": msg["dedupe_key"] or f"bus:{msg['id']}",
            }
            candidates.append((msg, payload))

        if dry_run:
            return {
                "workspace_id": bus.workspace_id,
                "dry_run": True,
                "candidate_count": len(candidates),
                "candidates": [
                    {
                        "id": msg["id"],
                        "seq": msg["seq"],
                        "kind": msg["kind"],
                        "harness": msg["harness"],
                        "summary": payload["summary"],
                        "dedupe_key": payload["dedupe_key"],
                    }
                    for msg, payload in candidates
                ],
                "promoted_count": 0,
                "promoted_ids": [],
                "failed": [],
            }

        if not self.enabled:
            raise V2BridgeError(
                0,
                "bridge_unconfigured",
                f"Set {ENV_WORKSPACE_URL} and {ENV_WORKSPACE_TOKEN} (or --token-file) to promote",
            )

        promoted_ids: list[str] = []
        failed: list[dict[str, Any]] = []
        for msg, payload in candidates:
            try:
                self.record_entry(bus.workspace_id, payload)
                promoted_ids.append(msg["id"])
            except V2BridgeError as exc:
                failed.append(
                    {
                        "id": msg["id"],
                        "status": exc.status,
                        "code": exc.code,
                        "message": exc.message,
                    }
                )

        if promoted_ids:
            bus.mark_promoted(promoted_ids)

        return {
            "workspace_id": bus.workspace_id,
            "dry_run": False,
            "candidate_count": len(candidates),
            "promoted_count": len(promoted_ids),
            "promoted_ids": promoted_ids,
            "failed": failed,
        }
