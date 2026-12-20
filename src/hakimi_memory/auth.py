"""Unforgeable scoped capability authentication, scope validation, and taint sanitizer."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from .config import Settings, ZoneType

CANONICAL_SCOPE_RE = re.compile(
    r"^[A-Za-z0-9_.-]{1,64}:[a-z][a-z0-9_]{0,47}:[A-Za-z0-9_.-]{1,64}:(group|private):[A-Za-z0-9_.-]{1,128}$"
)
WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9._/:-]{2,160}\Z")
CASE_INSENSITIVE_WORKSPACE_HOSTS: frozenset[str] = frozenset({"github.com", "bitbucket.org"})
SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9_.\u3400-\u9fff-]{0,127}$")

CREDENTIAL_RE = re.compile(
    r"(?i)(?:(?:api[_ -]?key|password|passwd|token|secret|sessdata|bili_jct|密钥|密码)"
    r"\s*[:=：]\s*\S{6,}|bearer\s+\S+|\bsk-[A-Za-z0-9_-]{16,}|\bAIza[0-9A-Za-z_-]{20,}"
    r"|-----BEGIN [^-]+PRIVATE KEY-----)"
)
ROLE_TAG_RE = re.compile(r"\[role=", re.IGNORECASE)


class ApiError(HTTPException):
    """Structured API error carrying stable error.code without leaking secrets."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.code = code
        self.error_message = message
        super().__init__(status_code=status_code, detail=message)


@dataclass(frozen=True, slots=True)
class Principal:
    """Verified caller identity and zone capability."""

    principal: str
    zone: ZoneType
    allowed_scopes: frozenset[str] | None = None

    def can_access_zone(self, required: set[ZoneType] | frozenset[ZoneType]) -> bool:
        return self.zone in required

    def can_access_scope(self, scope: str) -> bool:
        if self.zone == "admin":
            return True
        if self.zone != "session":
            return False
        if self.allowed_scopes is None or "*" in self.allowed_scopes:
            return True
        return scope in self.allowed_scopes

    def can_access_workspace(self, workspace_id: str) -> bool:
        if self.zone in {"admin", "owner"}:
            return True
        if self.zone != "workspace":
            return False
        if not self.allowed_scopes or "*" in self.allowed_scopes:
            return False
        try:
            clean = validate_workspace_id(workspace_id)
        except ApiError:
            return False
        return clean in self.allowed_scopes


class TokenRegistry:
    """Constant-time lookup registry mapping Bearer tokens to scoped Principals."""

    def __init__(self, entries: list[tuple[str, Principal]]) -> None:
        self._entries: tuple[tuple[str, Principal], ...] = tuple(
            (tok, p) for tok, p in entries if tok
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> TokenRegistry:
        entries: list[tuple[str, Principal]] = []
        mapping: tuple[tuple[str, str, ZoneType], ...] = (
            ("token_antigravity_mac", "antigravity_mac", "owner"),
            ("token_antigravity_cloud", "antigravity_cloud", "owner"),
            ("token_hermes_owner", "hermes_owner", "owner"),
            ("token_openclaw_owner", "hermes_owner", "owner"),
            ("token_surf_owner", "hakimi_surf_owner", "owner"),
            ("token_surf_self", "hakimi_surf_self", "self"),
            ("token_surf_world", "hakimi_surf_world", "world"),
            ("token_surf_session", "hakimi_surf_session", "session"),
            ("token_admin", "admin", "admin"),
        )
        seen_tokens: set[str] = set()
        for attr, principal_name, zone in mapping:
            raw = getattr(settings, attr).get_secret_value().strip()
            if raw and raw not in seen_tokens:
                seen_tokens.add(raw)
                entries.append((raw, Principal(principal=principal_name, zone=zone)))

        raw_ws_allowed = [
            part.strip()
            for part in str(settings.workspace_allowed_ids or "").split(",")
            if part.strip()
        ]
        if any(item == "*" for item in raw_ws_allowed):
            raise ValueError("Wildcard '*' is forbidden in HAKIMI_WORKSPACE_ALLOWED_IDS.")
        ws_tok = settings.token_workspace.get_secret_value().strip()
        if ws_tok and ws_tok not in seen_tokens:
            if not raw_ws_allowed:
                ws_scopes: frozenset[str] = frozenset()
            else:
                try:
                    ws_scopes = frozenset(validate_workspace_id(item) for item in raw_ws_allowed)
                except ApiError as exc:
                    raise ValueError(
                        f"Invalid workspace ID in HAKIMI_WORKSPACE_ALLOWED_IDS: {exc.error_message}"
                    ) from exc
            seen_tokens.add(ws_tok)
            entries.append(
                (
                    ws_tok,
                    Principal(
                        principal="workspace",
                        zone="workspace",
                        allowed_scopes=ws_scopes,
                    ),
                )
            )

        extra_json = settings.memory_tokens_json.get_secret_value().strip()
        if extra_json:
            parsed = json.loads(extra_json)
            if not isinstance(parsed, list):
                raise ValueError("HAKIMI_MEMORY_TOKENS_JSON must be a JSON array")
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                tok = str(item.get("token") or "").strip()
                name = str(item.get("principal") or "").strip()
                zone = str(item.get("zone") or "").strip()
                if (
                    not tok
                    or not name
                    or zone
                    not in {
                        "owner",
                        "self",
                        "session",
                        "world",
                        "workspace",
                        "admin",
                    }
                ):
                    raise ValueError("Invalid entry in HAKIMI_MEMORY_TOKENS_JSON")
                raw_scopes = item.get("allowed_scopes")
                scopes: frozenset[str] | None = None
                if zone == "workspace":
                    if not isinstance(raw_scopes, list) or not raw_scopes:
                        raise ValueError(
                            "zone='workspace' in HAKIMI_MEMORY_TOKENS_JSON requires a non-empty "
                            "allowed_scopes list."
                        )
                    validated_ws: list[str] = []
                    for raw_ws in raw_scopes:
                        if not isinstance(raw_ws, str):
                            raise ValueError(
                                "zone='workspace' allowed_scopes entries must be strings."
                            )
                        if raw_ws.strip() == "*":
                            raise ValueError(
                                "Wildcard '*' is forbidden in zone='workspace' allowed_scopes."
                            )
                        try:
                            validated_ws.append(validate_workspace_id(raw_ws))
                        except ApiError as exc:
                            raise ValueError(
                                f"Invalid workspace ID in allowed_scopes: {exc.error_message}"
                            ) from exc
                    scopes = frozenset(validated_ws)
                elif isinstance(raw_scopes, list):
                    scopes = frozenset(str(s).strip() for s in raw_scopes if str(s).strip())
                entries.append(
                    (
                        tok,
                        Principal(
                            principal=name,
                            zone=zone,  # type: ignore[arg-type]
                            allowed_scopes=scopes,
                        ),
                    )
                )
        return cls(entries)

    def authenticate(self, bearer_token: str) -> Principal | None:
        if not bearer_token:
            return None
        matched: Principal | None = None
        for expected, principal in self._entries:
            if hmac.compare_digest(bearer_token, expected):
                matched = principal
        return matched


def validate_session_scope(scope: str) -> str:
    """Validate canonical Zone 1 scope format (prevents path traversal & malformed scopes)."""
    clean = str(scope or "").strip()
    if not CANONICAL_SCOPE_RE.fullmatch(clean) or ".." in clean or "/" in clean or "\\" in clean:
        raise ApiError(422, "invalid_scope", "Invalid canonical Zone 1 session scope format.")
    return clean


def scope_hash(scope: str) -> str:
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


def validate_workspace_id(workspace_id: str) -> str:
    """Validate and canonicalize a Zone V2 workspace ID (platform-aware case handling).

    Lowercases only the host for `host/path` IDs; lowercases the path ONLY for canonically
    case-insensitive hosts (`github.com`, `bitbucket.org`). Preserves exact path case for all
    other hosts and `local:` IDs so distinct repositories never collapse into one permission
    domain.
    """
    if not isinstance(workspace_id, str):
        raise ApiError(422, "invalid_workspace_id", "Workspace ID must be a string.")
    if not (2 <= len(workspace_id) <= 160):
        raise ApiError(
            422,
            "invalid_workspace_id",
            "Workspace ID length must be between 2 and 160 characters.",
        )
    if not WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise ApiError(
            422,
            "invalid_workspace_id",
            "Workspace ID contains forbidden characters.",
        )
    if (
        ".." in workspace_id
        or "//" in workspace_id
        or "::" in workspace_id
        or workspace_id.startswith(("/", ":"))
        or workspace_id.endswith(("/", ":"))
        or not any(ch.isalnum() for ch in workspace_id)
    ):
        raise ApiError(
            422,
            "invalid_workspace_id",
            "Workspace ID violates canonical path structure.",
        )
    if any(seg in {"", ".", ".."} for seg in workspace_id.split("/")):
        raise ApiError(
            422,
            "invalid_workspace_id",
            "Workspace ID contains forbidden path segments.",
        )
    if "/" in workspace_id and not workspace_id.lower().startswith("local:"):
        host_part, path_part = workspace_id.split("/", 1)
        host_lower = host_part.lower()
        bare_host = host_lower.split(":", 1)[0]
        if bare_host in CASE_INSENSITIVE_WORKSPACE_HOSTS:
            return f"{host_lower}/{path_part.lower()}"
        return f"{host_lower}/{path_part}"
    return workspace_id


def workspace_hash(workspace_id: str) -> str:
    return scope_hash(validate_workspace_id(workspace_id))


def extract_bearer(request: Request) -> str:
    # Security rule: NEVER accept tokens from query parameters.
    if "token" in request.query_params or "access_token" in request.query_params:
        raise ApiError(
            401, "invalid_token", "Bearer tokens must be passed via Authorization header."
        )
    auth = request.headers.get("authorization", "")
    if not auth:
        raise ApiError(401, "missing_auth", "Missing Authorization Bearer token.")
    parts = auth.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise ApiError(401, "invalid_token", "Malformed Authorization header.")
    return parts[1].strip()


def authenticate_request(request: Request) -> Principal:
    registry: TokenRegistry = request.app.state.token_registry
    token = extract_bearer(request)
    principal = registry.authenticate(token)
    if principal is None:
        raise ApiError(401, "invalid_token", "Invalid Bearer token.")
    request.state.principal = principal
    return principal


def require_zones(request: Request, allowed: set[ZoneType] | frozenset[ZoneType]) -> Principal:
    principal = authenticate_request(request)
    if not principal.can_access_zone(allowed):
        raise ApiError(
            403,
            "zone_forbidden",
            f"Token zone '{principal.zone}' is not permitted on this endpoint.",
        )
    return principal


def require_owner_zone(request: Request) -> Principal:
    return require_zones(request, frozenset({"owner", "admin"}))


def require_self_or_owner_zone(request: Request) -> Principal:
    return require_zones(request, frozenset({"self", "owner", "admin"}))


def require_world_or_owner_zone(request: Request) -> Principal:
    return require_zones(request, frozenset({"world", "owner", "admin"}))


def require_world_experience_read_zone(request: Request) -> Principal:
    return require_zones(request, frozenset({"world", "self", "owner", "admin"}))


def require_world_write_zone(request: Request) -> Principal:
    return require_zones(request, frozenset({"world", "admin"}))


def require_admin_zone(request: Request) -> Principal:
    return require_zones(request, frozenset({"admin"}))


def require_session_access(request: Request, scope: str) -> tuple[Principal, str]:
    principal = require_zones(request, frozenset({"session", "admin"}))
    clean_scope = validate_session_scope(scope)
    header_scope = request.headers.get("x-hakimi-session-scope", "").strip()
    if header_scope and not hmac.compare_digest(header_scope, clean_scope):
        raise ApiError(
            403,
            "scope_mismatch",
            "X-Hakimi-Session-Scope header does not match path scope.",
        )
    if not principal.can_access_scope(clean_scope):
        raise ApiError(
            403,
            "scope_mismatch",
            "Session token is not authorized for this conversation scope.",
        )
    return principal, clean_scope


def require_workspace_access(request: Request) -> tuple[Principal, str]:
    """Authenticate and authorize Zone V2 workspace calls via single X-Hakimi-Workspace header."""
    principal = require_zones(request, frozenset({"workspace", "owner", "admin"}))
    ws_headers = request.headers.getlist("x-hakimi-workspace")
    if len(ws_headers) != 1 or not ws_headers[0]:
        raise ApiError(
            422,
            "invalid_workspace_id",
            "Exactly one X-Hakimi-Workspace header is required.",
        )
    if "workspace_id" in request.query_params or "workspace" in request.query_params:
        raise ApiError(
            422,
            "workspace_conflict",
            "Workspace ID must be supplied solely in X-Hakimi-Workspace header.",
        )
    clean_ws = validate_workspace_id(ws_headers[0])
    if not principal.can_access_workspace(clean_ws):
        raise ApiError(
            403,
            "workspace_forbidden",
            "Token is not authorized to access the requested workspace.",
        )
    return principal, clean_ws


# ---------------------------------------------------------------------------
# Taint Sanitizer & Secret Hygiene
# ---------------------------------------------------------------------------


def clean_text(text: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFKC", str(text or ""))
        if c in "\n\t" or not unicodedata.category(c).startswith("C")
    ).strip()


def contains_secret(text: str, configured_secrets: list[str] | tuple[str, ...] = ()) -> bool:
    raw = str(text or "")
    if not raw:
        return False
    for secret in configured_secrets:
        if secret and len(secret) >= 8 and secret in raw:
            return True
    return bool(CREDENTIAL_RE.search(raw))


def redact_secrets(
    text: Any,
    configured_secrets: list[str] | tuple[str, ...] = (),
    *,
    replacement: str = "[凭证已隐去]",
    neutralize_role_tags: bool = True,
) -> str:
    cleaned = str(text or "")
    for secret in sorted(
        {s for s in configured_secrets if s and len(s) >= 8},
        key=len,
        reverse=True,
    ):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, replacement)
    cleaned = CREDENTIAL_RE.sub(replacement, cleaned)
    if neutralize_role_tags:
        cleaned = ROLE_TAG_RE.sub("[untrusted_role=", cleaned)
    return cleaned


def sanitize_text(
    text: Any,
    configured_secrets: list[str] | tuple[str, ...] = (),
    *,
    max_chars: int = 1000,
    reject_on_secret: bool = False,
) -> str:
    cleaned = clean_text(str(text or ""))
    if not cleaned:
        return ""
    if reject_on_secret and contains_secret(cleaned, configured_secrets):
        raise ApiError(422, "secret_detected", "Payload contains credential material.")
    redacted = redact_secrets(cleaned, configured_secrets, neutralize_role_tags=True)
    redacted = (
        redacted.replace("[CQ:", "［CQ:")
        .replace("@everyone", "＠everyone")
        .replace("@all", "＠all")
        .replace("@全体成员", "＠全体成员")
    )
    if len(redacted) <= max_chars:
        return redacted
    return redacted[:max_chars].rstrip()


def escape_host_tags(text: str) -> str:
    """Prevent literal angle brackets in transcripts from breaking host system wrappers."""
    return str(text).replace("<", "\\u003c").replace(">", "\\u003e")


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:16]}"
