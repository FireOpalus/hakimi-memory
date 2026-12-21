"""Standalone FastAPI application for the Hakimi Memory Inspector & Diagnostics Hub (port 12151).

Security & isolation guarantees:
- Runs on its own dedicated port (default 127.0.0.1:12151), never merged into client port 12150.
- Fail-closed authentication: requires HAKIMI_INSPECTOR_TOKEN (fallback HAKIMI_TOKEN_ADMIN).
  If neither is configured, all protected endpoints and login return HTTP 503.
- Supports Authorization: Bearer <token> OR HMAC-SHA256 signed HttpOnly, SameSite=Strict cookie
  (never stores the raw token in cookies; constant-time digest checks everywhere).
- Cross-origin / cross-port localhost CSRF protection on cookie-authenticated mutations
  (including /api/auth/logout): validates Origin against Host and Sec-Fetch-Site when present.
- Strict security headers (CSP without external CDNs, sandboxed CSP on Zone K binary assets,
  nosniff, X-Frame-Options: DENY, no-referrer).
- Strictly read-only on Layer 0 events (immutable ledger; controlled writes are limited to
  bi-temporal supersede-fact, fact triage decisions, Zone K knowledge vault CRUD/distill,
  and admin backfill/export/backup/index-invalidation actions).
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import inspect
import json
import mimetypes
import secrets
import sqlite3
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .api.routes_knowledge import (
    _ASSET_CSP,
    _INLINE_ASSET_MIMES,
    _safe_ascii_disposition_filename,
    decode_upload_b64,
    run_knowledge_distill,
    run_knowledge_search,
)
from .api.schemas import (
    KnowledgeDistillRequest,
    KnowledgeSearchRequest,
)
from .api.schemas import (
    KnowledgeIngestTextRequest as _BaseKnowledgeIngestTextRequest,
)
from .api.schemas import (
    KnowledgeUpdateRequest as _BaseKnowledgeUpdateRequest,
)
from .api.schemas import (
    KnowledgeUploadRequest as _BaseKnowledgeUploadRequest,
)
from .app import MemoryService
from .auth import ApiError, new_request_id
from .config import Settings
from .diagnostics import MemoryDiagnostics
from .entities import embedding_labels
from .pipeline.embedder import build_titled_doc_text
from .storage.sqlite_util import open_sqlite

SESSION_COOKIE_NAME = "hakimi_inspector_session"
SESSION_TTL_SECONDS = 12 * 3600
INSPECTOR_UI_DIR = Path(__file__).resolve().parent / "inspector_ui"

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "worker-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_FALLBACK_SHELL_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Hakimi Memory Inspector</title>
</head>
<body>
  <main id="app">
    <h1>Hakimi Memory Inspector</h1>
    <p>Inspector UI assets not found in inspector_ui/.</p>
  </main>
</body>
</html>
"""

_VERSIONED_ASSET_SUFFIXES = {".js", ".mjs", ".css"}

_MIME_OVERRIDES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class SupersedeFactRequest(BaseModel):
    duplicate_fact_id: str = Field(min_length=1, max_length=128)
    canonical_fact_id: str = Field(min_length=1, max_length=128)
    dry_run: bool = Field(default=True)


class DismissDuplicateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact_id_a: str = Field(min_length=1, max_length=128)
    fact_id_b: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=200)


class UndismissDuplicateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact_id_a: str = Field(min_length=1, max_length=128)
    fact_id_b: str = Field(min_length=1, max_length=128)


class DebugSearchRequest(BaseModel):
    query: str = Field(default="", max_length=2000)
    layers: list[str] | None = Field(default=None)
    top_k: int = Field(default=10, ge=1, le=50)
    as_of: float | int | str | None = Field(default=None)
    source_filter: str | list[str] | None = Field(default=None)
    tag_filter: str | list[str] | None = Field(default=None)
    include_superseded: bool = Field(default=False)
    enable_fts: bool = Field(default=True)
    enable_vector: bool = Field(default=True)
    enable_graph: bool = Field(default=True)
    enable_recency: bool = Field(default=True)
    expand_hops: int = Field(default=1, ge=0, le=2)
    include_raw_evidence: bool = Field(default=False)


class BenchmarkRunRequest(BaseModel):
    top_k: int = Field(default=5, ge=1, le=20)


class InspectorBackfillRequest(BaseModel):
    zone: Literal["owner", "self", "world", "sessions", "workspaces", "knowledge", "all"] = "all"
    limit: int = Field(default=32, ge=1, le=200)


class InspectorCandidateImportItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str | None = Field(default=None, max_length=128)
    source: str = Field(default="triage_inbox", max_length=64)
    topic: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=1200)
    category: str = Field(default="fact", max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=16)
    entities: list[str] = Field(default_factory=list, max_length=32)
    entity_origins: dict[str, Any] | None = None
    evidence_event_ids: list[str] = Field(default_factory=list, max_length=64)
    valid_from: float | None = None
    valid_until: float | None = None
    supersede_id: str | None = Field(default=None, max_length=128)
    supersedes_topic: str | None = Field(default=None, max_length=120)
    dedupe_key: str | None = Field(default=None, max_length=256)


class InspectorCandidateImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[InspectorCandidateImportItem] = Field(min_length=1, max_length=500)
    batch_id: str | None = Field(default=None, max_length=128)


class InspectorCandidateDecideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "skip", "reset"]
    supersede_id: str | None = Field(default=None, max_length=128)


class InspectorCandidateBatchDecideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_ids: list[str] = Field(min_length=1, max_length=200)
    action: Literal["approve", "skip", "reset"]


class KnowledgeUploadRequest(_BaseKnowledgeUploadRequest):
    entities: list[str] = Field(default_factory=list, max_length=32)
    related_memory_ids: list[str] = Field(default_factory=list, max_length=32)


class KnowledgeIngestTextRequest(_BaseKnowledgeIngestTextRequest):
    entities: list[str] = Field(default_factory=list, max_length=32)
    related_memory_ids: list[str] = Field(default_factory=list, max_length=32)


class KnowledgeUpdateRequest(_BaseKnowledgeUpdateRequest):
    entities: list[str] | None = Field(default=None, max_length=32)
    related_memory_ids: list[str] | None = Field(default=None, max_length=32)


# ---------------------------------------------------------------------------
# Fail-Closed Auth & HMAC-SHA256 Cookie Signing
# ---------------------------------------------------------------------------


def _iso_utc(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, UTC).isoformat().replace("+00:00", "Z")


def _resolve_inspector_token(
    settings: Settings,
) -> tuple[str, Literal["inspector_token", "admin_token", "unconfigured"]]:
    insp = settings.inspector_token.get_secret_value().strip()
    if insp:
        return insp, "inspector_token"
    admin = settings.token_admin.get_secret_value().strip()
    if admin:
        return admin, "admin_token"
    return "", "unconfigured"


def _cookie_signing_key(expected_token: str) -> bytes:
    return hmac.digest(
        expected_token.encode("utf-8"),
        b"hakimi-inspector-session-v1",
        "sha256",
    )


def mint_session_cookie(
    expected_token: str, *, ttl_seconds: int = SESSION_TTL_SECONDS, now: float | None = None
) -> str:
    """Create an HMAC-SHA256 signed session token (never embeds the raw admin/inspector token)."""
    exp = int((time.time() if now is None else now) + ttl_seconds)
    nonce = secrets.token_hex(16)
    payload = f"{exp}.{nonce}"
    sig = hmac.new(
        _cookie_signing_key(expected_token), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def verify_session_cookie(
    cookie_value: str | None, expected_token: str, *, now: float | None = None
) -> bool:
    if not cookie_value or not expected_token:
        return False
    parts = cookie_value.strip().split(".")
    if len(parts) != 3:
        return False
    exp_str, nonce, sig = parts
    if not exp_str.isdigit() or len(nonce) != 32 or len(sig) != 64:
        return False
    ts = time.time() if now is None else now
    if int(exp_str) <= ts:
        return False
    payload = f"{exp_str}.{nonce}"
    expected_sig = hmac.new(
        _cookie_signing_key(expected_token), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def _inspect_request_auth(
    request: Request,
) -> tuple[bool, Literal["cookie", "bearer"] | None, str, str]:
    """Return (authenticated, method, auth_mode, error_code)."""
    cfg: Settings = request.app.state.settings
    expected_token, mode = _resolve_inspector_token(cfg)
    if not expected_token:
        return False, None, mode, "inspector_unconfigured"

    # Never accept tokens in URL query parameters
    if "token" in request.query_params or "access_token" in request.query_params:
        return False, None, mode, "invalid_token"

    auth_header = request.headers.get("authorization", "")
    if auth_header:
        parts = auth_header.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            if hmac.compare_digest(parts[1].strip(), expected_token):
                return True, "bearer", mode, ""
        return False, None, mode, "invalid_token"

    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    if verify_session_cookie(cookie_val, expected_token):
        return True, "cookie", mode, ""

    return False, None, mode, "unauthorized"


_SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})


def _enforce_cookie_csrf(request: Request) -> None:
    """Reject cross-origin/cross-port cookie mutations when browser Origin/Sec-Fetch-Site fail."""
    if request.method.upper() in _SAFE_HTTP_METHODS:
        return
    origin = request.headers.get("origin")
    if origin is not None:
        origin_clean = origin.strip()
        host = (request.headers.get("host") or "").strip().lower()
        parsed_netloc = urllib.parse.urlsplit(origin_clean).netloc.lower()
        if origin_clean.lower() == "null" or not parsed_netloc or parsed_netloc != host:
            raise ApiError(
                403,
                "csrf_rejected",
                "Cross-origin state-changing request rejected by CSRF guard.",
            )
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() not in {"same-origin", "none"}:
            raise ApiError(
                403,
                "csrf_rejected",
                "Cross-site state-changing request rejected by CSRF guard.",
            )


def require_inspector_auth(request: Request) -> str:
    ok, method, _mode, err = _inspect_request_auth(request)
    if ok and method is not None:
        if method == "cookie":
            _enforce_cookie_csrf(request)
        return method
    if err == "inspector_unconfigured":
        raise ApiError(
            503,
            "inspector_unconfigured",
            "Inspector authentication token is not configured "
            "(set HAKIMI_INSPECTOR_TOKEN or HAKIMI_TOKEN_ADMIN).",
        )
    if err == "invalid_token":
        raise ApiError(401, "invalid_token", "Invalid inspector authentication credentials.")
    raise ApiError(401, "unauthorized", "Inspector authentication required.")


def _apply_security_headers(response: Response, *, is_api: bool, req_id: str) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Content-Security-Policy", CSP_HEADER)
    response.headers["X-Request-Id"] = req_id
    if is_api:
        response.headers.setdefault("Cache-Control", "no-store")
    else:
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


def _ui_asset_version(root: Path) -> str:
    """Keep the stylesheet and the entire ES module graph on one release."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.suffix not in _VERSIONED_ASSET_SUFFIXES or path.is_symlink() or not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()[:16]


_ENCODED_GRAPH_CACHE_MAX = 12


def _normalize_etag(tag: str) -> str:
    cleaned = tag.strip()
    if cleaned.startswith(("W/", "w/")):
        cleaned = cleaned[2:].strip()
    return cleaned


def _if_none_match_matches(header_value: str, etag: str) -> bool:
    if not header_value or not etag:
        return False
    target = _normalize_etag(etag)
    for raw_part in header_value.split(","):
        candidate = raw_part.strip()
        if not candidate:
            continue
        if candidate == "*":
            return True
        if _normalize_etag(candidate) == target:
            return True
    return False


def _accepts_gzip(accept_encoding: str) -> bool:
    for part in accept_encoding.split(","):
        token, *params = part.split(";")
        if token.strip().lower() != "gzip":
            continue
        for param in params:
            key, sep, val = param.partition("=")
            if sep and key.strip().lower() == "q":
                try:
                    if float(val.strip()) <= 0.0:
                        return False
                except ValueError:
                    pass
        return True
    return False


def _encode_graph_cached(
    data: dict[str, Any],
    encoded_cache: OrderedDict[int, tuple[dict[str, Any], bytes, bytes | None, str]] | None,
    cache_lock: threading.Lock | None,
) -> tuple[bytes, bytes | None, str]:
    key = id(data)
    if encoded_cache is not None and cache_lock is not None:
        with cache_lock:
            cached = encoded_cache.get(key)
            if cached is not None and cached[0] is data:
                encoded_cache.move_to_end(key)
                return cached[1], cached[2], cached[3]

    json_bytes = json.dumps(
        data,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    gzip_bytes = (
        gzip.compress(json_bytes, compresslevel=2, mtime=0) if len(json_bytes) >= 2048 else None
    )
    etag = f'"{hashlib.sha256(json_bytes).hexdigest()[:24]}"'

    if encoded_cache is not None and cache_lock is not None:
        with cache_lock:
            encoded_cache[key] = (data, json_bytes, gzip_bytes, etag)
            encoded_cache.move_to_end(key)
            while len(encoded_cache) > _ENCODED_GRAPH_CACHE_MAX:
                encoded_cache.popitem(last=False)

    return json_bytes, gzip_bytes, etag


def _graph_response(
    data: dict[str, Any],
    accept_encoding: str,
    *,
    if_none_match: str = "",
    refresh: bool = False,
    encoded_cache: OrderedDict[int, tuple[dict[str, Any], bytes, bytes | None, str]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> Response:
    """Serialize & gzip the chart once per cached graph object, with ETag / 304 support."""
    json_bytes, gzip_bytes, etag = _encode_graph_cached(data, encoded_cache, cache_lock)
    base_headers = {"ETag": etag, "Vary": "Accept-Encoding"}
    if not refresh and _if_none_match_matches(if_none_match, etag):
        return Response(status_code=304, headers=base_headers)
    if gzip_bytes is not None and _accepts_gzip(accept_encoding):
        return Response(
            content=gzip_bytes,
            media_type="application/json",
            headers={**base_headers, "Content-Encoding": "gzip"},
        )
    return Response(
        content=json_bytes,
        media_type="application/json",
        headers=base_headers,
    )


# ---------------------------------------------------------------------------
# FastAPI Application Factory
# ---------------------------------------------------------------------------


def create_inspector_app(
    settings: Settings | None = None,
    *,
    service: MemoryService | None = None,
    manage_service_lifecycle: bool | None = None,
    standalone: bool = True,
    ui_dir: Path | None = None,
) -> FastAPI:
    cfg = settings if settings is not None else Settings()
    svc = service if service is not None else MemoryService(cfg)
    owns_lifecycle = (
        (service is None) if manage_service_lifecycle is None else bool(manage_service_lifecycle)
    )
    diag = MemoryDiagnostics(svc)
    _encoded_graph_cache_lock = threading.Lock()
    _encoded_graph_cache: OrderedDict[int, tuple[dict[str, Any], bytes, bytes | None, str]] = (
        OrderedDict()
    )

    def _clear_encoded_graph_cache() -> None:
        with _encoded_graph_cache_lock:
            _encoded_graph_cache.clear()

    static_root = (Path(ui_dir) if ui_dir is not None else INSPECTOR_UI_DIR).resolve()
    asset_prefix = f"{_ui_asset_version(static_root)}/"

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.started_at = time.time()
        await asyncio.to_thread(svc.initialize)
        if standalone and svc.agy is not None:
            await asyncio.to_thread(svc.agy.refresh)
        try:
            yield
        finally:
            if owns_lifecycle:
                await svc.close()

    app = FastAPI(
        title="Hakimi Memory Inspector",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.settings = cfg
    app.state.service = svc
    app.state.diagnostics = diag
    app.state.encoded_graph_cache = _encoded_graph_cache
    app.state.started_at = time.time()
    app.state.standalone = bool(standalone)

    @app.middleware("http")
    async def _security_and_body_limit(request: Request, call_next):
        req_id = new_request_id()
        request.state.request_id = req_id
        is_api = request.url.path.startswith("/api/")

        content_length = request.headers.get("content-length")
        max_bytes = cfg.memory_max_body_bytes
        if request.url.path == "/api/knowledge/upload":
            max_bytes = max(max_bytes, int(cfg.knowledge_max_upload_bytes * 1.4) + 131072)
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    resp = JSONResponse(
                        status_code=413,
                        content={
                            "error": {
                                "code": "payload_too_large",
                                "message": f"Request body exceeds {max_bytes} bytes.",
                                "request_id": req_id,
                            }
                        },
                    )
                    return _apply_security_headers(resp, is_api=is_api, req_id=req_id)
            except ValueError:
                pass
        body = await request.body()
        if len(body) > max_bytes:
            resp = JSONResponse(
                status_code=413,
                content={
                    "error": {
                        "code": "payload_too_large",
                        "message": f"Request body exceeds {max_bytes} bytes.",
                        "request_id": req_id,
                    }
                },
            )
            return _apply_security_headers(resp, is_api=is_api, req_id=req_id)

        response = await call_next(request)
        return _apply_security_headers(response, is_api=is_api, req_id=req_id)

    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        req_id = getattr(request.state, "request_id", new_request_id())
        resp = JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.error_message,
                    "request_id": req_id,
                }
            },
        )
        return _apply_security_headers(
            resp, is_api=request.url.path.startswith("/api/"), req_id=req_id
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        req_id = getattr(request.state, "request_id", new_request_id())
        resp = JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "Request validation failed.",
                    "request_id": req_id,
                }
            },
        )
        return _apply_security_headers(
            resp, is_api=request.url.path.startswith("/api/"), req_id=req_id
        )

    # ------------------------------------------------------------------
    # Unauthenticated Static Shell & Health / Auth Endpoints
    # ------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def index_shell() -> Response:
        index_path = static_root / "index.html"
        if index_path.is_file() and not index_path.is_symlink():
            # Relative imports inherit the entry module's directory, not its query string.
            html = await asyncio.to_thread(index_path.read_text, encoding="utf-8")
            if cfg.episodes_enabled:
                html = html.replace('data-episodes="off"', 'data-episodes="on"', 1)
            return HTMLResponse(html.replace("/static/", f"/static/{asset_prefix}"))
        return HTMLResponse(content=_FALLBACK_SHELL_HTML, status_code=200)

    @app.get("/static/{file_path:path}", include_in_schema=False)
    async def static_asset(file_path: str) -> Response:
        versioned = file_path.startswith(asset_prefix)
        file_path = file_path.removeprefix(asset_prefix)
        if (
            not file_path
            or "\x00" in file_path
            or "\\" in file_path
            or file_path.startswith("/")
            or ".." in Path(file_path).parts
        ):
            raise ApiError(404, "not_found", "Static asset not found.")
        candidate = static_root / file_path
        if candidate.is_symlink():
            raise ApiError(404, "not_found", "Static asset not found.")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ApiError(404, "not_found", "Static asset not found.") from exc
        if not resolved.is_relative_to(static_root) or not resolved.is_file():
            raise ApiError(404, "not_found", "Static asset not found.")
        # Refuse symlinks on intermediate directories inside static_root
        cur = candidate
        while cur != static_root and cur != cur.parent:
            if cur.is_symlink():
                raise ApiError(404, "not_found", "Static asset not found.")
            cur = cur.parent
        media = _MIME_OVERRIDES.get(resolved.suffix.lower())
        if media is None:
            guessed, _ = mimetypes.guess_type(str(resolved))
            media = guessed or "application/octet-stream"
        response = FileResponse(resolved, media_type=media)
        if versioned and resolved.suffix in _VERSIONED_ASSET_SUFFIXES:
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response

    @app.get("/api/healthz")
    async def api_healthz(request: Request) -> dict[str, Any]:
        started = float(getattr(request.app.state, "started_at", time.time()))
        return {
            "status": "ok",
            "service": "hakimi-memory-inspector",
            "version": __version__,
            "uptime_seconds": round(max(0.0, time.time() - started), 2),
            "inspector_port": cfg.inspector_port,
            "memory_port": cfg.memory_port,
        }

    @app.get("/api/auth/status")
    async def api_auth_status(request: Request) -> dict[str, Any]:
        ok, method, mode, _err = _inspect_request_auth(request)
        return {
            "authenticated": ok,
            "configured": mode != "unconfigured",
            "auth_mode": mode,
            "method": method,
        }

    @app.post("/api/auth/login")
    async def api_auth_login(request: Request, body: LoginRequest) -> JSONResponse:
        expected_token, _mode = _resolve_inspector_token(cfg)
        if not expected_token:
            raise ApiError(
                503,
                "inspector_unconfigured",
                "Inspector authentication token is not configured "
                "(set HAKIMI_INSPECTOR_TOKEN or HAKIMI_TOKEN_ADMIN).",
            )
        provided = body.token.strip()
        if not provided or not hmac.compare_digest(provided, expected_token):
            raise ApiError(401, "invalid_token", "Invalid inspector token.")
        cookie_val = mint_session_cookie(expected_token, ttl_seconds=SESSION_TTL_SECONDS)
        resp = JSONResponse(
            status_code=200,
            content={"authenticated": True, "expires_in": SESSION_TTL_SECONDS},
        )
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="strict",
            secure=(request.url.scheme == "https"),
            path="/",
        )
        return resp

    @app.post("/api/auth/logout")
    async def api_auth_logout(request: Request) -> JSONResponse:
        if not request.headers.get("authorization") and request.cookies.get(SESSION_COOKIE_NAME):
            _enforce_cookie_csrf(request)
        resp = JSONResponse(status_code=200, content={"authenticated": False})
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/", httponly=True, samesite="strict")
        return resp

    # ------------------------------------------------------------------
    # Protected Overview, Checkup & Retrieval Debugger
    # ------------------------------------------------------------------

    @app.get("/api/overview")
    async def api_overview(
        request: Request,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        started = float(getattr(request.app.state, "started_at", time.time()))
        is_standalone = bool(request.app.state.standalone)

        def _build_overview() -> dict[str, Any]:
            now = time.time()
            sessions = svc.sessions.list_sessions()
            wstat = svc.workers.status(iso_dates=True)
            llm_stat = svc.llm_router.status()
            return {
                "service": "hakimi-memory",
                "version": __version__,
                "server_time_utc": _iso_utc(now),
                "uptime_seconds": round(max(0.0, now - started), 2),
                "timezone": cfg.memory_timezone,
                "ports": {
                    "memory_host": cfg.memory_host,
                    "memory_port": cfg.memory_port,
                    "inspector_host": cfg.inspector_host,
                    "inspector_port": cfg.inspector_port,
                    "standalone": is_standalone,
                },
                "owner": svc.owner.stats(now=now),
                "self": diag.self_stats(now=now),
                "client_activity": diag.client_activity_detailed(),
                "sessions": {
                    "count": len(sessions),
                    "total_dual_entries": sum(int(s["dual_entries_count"]) for s in sessions),
                    "total_dual_chars": sum(int(s["dual_chars"]) for s in sessions),
                    "total_failed_slices": sum(int(s["archive_failed_slices"]) for s in sessions),
                    "total_unconfirmed_slices": sum(
                        int(s["archive_unconfirmed_slices"]) for s in sessions
                    ),
                },
                "world": diag.world_stats(now=now),
                "knowledge": (
                    svc.knowledge.stats()
                    if (cfg.knowledge_enabled and getattr(svc, "knowledge", None) is not None)
                    else {}
                ),
                "snapshot": svc.retriever.snapshot_stats(now=now),
                "storage": diag.storage_summary(),
                "pipeline": {
                    "background_workers_enabled": cfg.background_workers_enabled,
                    **wstat,
                    "llm_router": llm_stat,
                    "embedding_model": cfg.embedding_model,
                    "embedding_dim": cfg.embedding_dim,
                },
            }

        return await asyncio.to_thread(_build_overview)

    @app.get("/api/checkup")
    async def api_checkup(
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(diag.run_checkup)

    @app.get("/api/graph/constellation")
    @app.get("/api/constellation")
    async def api_graph_constellation(
        request: Request,
        _auth: str = Depends(require_inspector_auth),
        include_superseded: bool = Query(default=True),
        max_facts: int | None = Query(default=None, ge=1),
        max_events: int | None = Query(default=None, ge=1),
        max_episodes: int | None = Query(default=None, ge=1),
        max_notebook: int | None = Query(default=None, ge=1),
        max_notes: int | None = Query(default=None, ge=1),
        max_sessions: int | None = Query(default=None, ge=1),
        compact_events: bool = Query(default=False),
        include_topics: bool = Query(default=False),
        include_knowledge: bool = Query(default=True),
        tier: Literal["core", "galaxy", "full"] = Query(default="full"),
        include_checkup: bool = Query(default=True),
        refresh: bool = Query(default=False),
    ) -> Response:
        if refresh:
            _clear_encoded_graph_cache()

        accept_encoding = request.headers.get("accept-encoding", "")
        if_none_match = request.headers.get("if-none-match", "")

        def _build_and_respond() -> Response:
            graph = diag.build_constellation_graph(
                include_superseded=include_superseded,
                max_facts=max_facts,
                max_events=max_events,
                max_episodes=max_episodes,
                max_notebook=max_notebook,
                max_notes=max_notes,
                max_sessions=max_sessions,
                compact_events=compact_events,
                include_topics=include_topics,
                include_knowledge=include_knowledge,
                tier=tier,
                include_checkup=include_checkup,
                refresh=refresh,
            )
            if tier == "galaxy":
                companion_full = diag.get_cached_companion_full(graph)
                if companion_full is not None:
                    _encode_graph_cached(
                        companion_full, _encoded_graph_cache, _encoded_graph_cache_lock
                    )
            return _graph_response(
                graph,
                accept_encoding,
                if_none_match=if_none_match,
                refresh=refresh,
                encoded_cache=_encoded_graph_cache,
                cache_lock=_encoded_graph_cache_lock,
            )

        return await asyncio.to_thread(_build_and_respond)

    @app.post("/api/checkup/supersede-fact")
    async def api_supersede_fact(
        body: SupersedeFactRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        res = await asyncio.to_thread(
            diag.supersede_fact,
            duplicate_fact_id=body.duplicate_fact_id,
            canonical_fact_id=body.canonical_fact_id,
            dry_run=body.dry_run,
        )
        if res.get("applied"):
            _clear_encoded_graph_cache()
        return res

    @app.post("/api/checkup/dismiss-duplicate")
    async def api_dismiss_duplicate(
        body: DismissDuplicateRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        res = await asyncio.to_thread(
            diag.dismiss_duplicate_pair,
            fact_id_a=body.fact_id_a,
            fact_id_b=body.fact_id_b,
            reason=body.reason,
        )
        if not res.get("already_dismissed"):
            _clear_encoded_graph_cache()
        return res

    @app.post("/api/checkup/undismiss-duplicate")
    async def api_undismiss_duplicate(
        body: UndismissDuplicateRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        res = await asyncio.to_thread(
            diag.undismiss_duplicate_pair,
            fact_id_a=body.fact_id_a,
            fact_id_b=body.fact_id_b,
        )
        if res.get("was_dismissed"):
            _clear_encoded_graph_cache()
        return res

    @app.get("/api/checkup/dismissed-duplicates")
    async def api_list_dismissed_duplicates(
        _auth: str = Depends(require_inspector_auth),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        items = await asyncio.to_thread(diag.list_dismissed_duplicates, limit=limit)
        return {"items": items, "total": len(items)}

    @app.post("/api/debug/search")
    async def api_debug_search(
        body: DebugSearchRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        try:
            return await svc.retriever.debug_search(
                body.query,
                top_k=body.top_k,
                layers=body.layers,
                as_of=body.as_of,
                source_filter=body.source_filter,
                tag_filter=body.tag_filter,
                include_superseded=body.include_superseded,
                enable_fts=body.enable_fts,
                enable_vector=body.enable_vector,
                enable_graph=body.enable_graph,
                enable_recency=body.enable_recency,
                expand_hops=body.expand_hops,
                include_raw_evidence=body.include_raw_evidence,
            )
        except ValueError as exc:
            raise ApiError(422, "validation_error", f"Invalid search parameter: {exc}") from exc

    # ------------------------------------------------------------------
    # Protected Read-Only Explorer Routes
    # ------------------------------------------------------------------

    @app.get("/api/explore/events")
    async def api_explore_events(
        _auth: str = Depends(require_inspector_auth),
        source: str | None = Query(default=None),
        archive_state: str = Query(default="all"),
        tag: str | None = Query(default=None),
        q: str | None = Query(default=None),
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        order: str = Query(default="desc"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_events,
            source=source,
            archive_state=archive_state,
            tag=tag,
            q=q,
            limit=limit,
            offset=offset,
            order=order,
        )

    @app.get("/api/explore/events/{event_id}")
    async def api_explore_event_detail(
        event_id: str,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        ev = await asyncio.to_thread(diag.get_event_with_reverse_links, event_id)
        if ev is None:
            raise ApiError(404, "event_not_found", f"Event '{event_id}' not found.")
        return ev

    @app.put("/api/explore/events/{event_id}")
    @app.patch("/api/explore/events/{event_id}")
    @app.delete("/api/explore/events/{event_id}")
    async def api_explore_event_immutable(
        event_id: str,
        _auth: str = Depends(require_inspector_auth),
    ) -> JSONResponse:
        raise ApiError(
            405,
            "immutable_ledger",
            f"Layer 0 event '{event_id}' is strictly immutable and cannot be modified or deleted.",
        )

    @app.get("/api/explore/facts")
    async def api_explore_facts(
        _auth: str = Depends(require_inspector_auth),
        status: str = Query(default="active"),
        category: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        entity: str | None = Query(default=None),
        q: str | None = Query(default=None),
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_facts,
            status=status,
            category=category,
            tag=tag,
            entity=entity,
            q=q,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/explore/facts/{fact_id}/graph")
    async def api_explore_fact_graph(
        fact_id: str,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        graph = await asyncio.to_thread(diag.get_fact_ego_graph, fact_id)
        if graph is None:
            raise ApiError(404, "fact_not_found", f"Fact '{fact_id}' not found.")
        return graph

    @app.get("/api/explore/episodes")
    async def api_explore_episodes(
        _auth: str = Depends(require_inspector_auth),
        month: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        q: str | None = Query(default=None),
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_episodes,
            month=month,
            tag=tag,
            q=q,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/explore/notebook")
    async def api_explore_notebook(
        _auth: str = Depends(require_inspector_auth),
        section: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        q: str | None = Query(default=None),
        include_revisions: bool = Query(default=True),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_notebook,
            section=section,
            tag=tag,
            q=q,
            include_revisions=include_revisions,
        )

    @app.get("/api/explore/notes")
    async def api_explore_notes(
        _auth: str = Depends(require_inspector_auth),
        category: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(diag.explore_notes, category=category, tag=tag, q=q)

    @app.get("/api/explore/sessions")
    async def api_explore_sessions(
        _auth: str = Depends(require_inspector_auth),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(diag.explore_sessions, q=q)

    @app.get("/api/explore/sessions/detail")
    async def api_explore_session_detail(
        _auth: str = Depends(require_inspector_auth),
        scope: str = Query(..., min_length=5, max_length=256),
        q: str = Query(default="", max_length=200),
    ) -> dict[str, Any]:
        view = await asyncio.to_thread(svc.sessions.view, scope, query=q)
        return {"scope": scope, **view}

    @app.get("/api/explore/world")
    async def api_explore_world(
        _auth: str = Depends(require_inspector_auth),
        include_settled: bool = Query(default=True),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_world, include_settled=include_settled, limit=limit
        )

    @app.get("/api/self/facts")
    async def api_self_facts(
        _auth: str = Depends(require_inspector_auth),
        tier: str | None = Query(default=None),
        domain_scope: str | None = Query(default=None),
        source: str | None = Query(default=None),
        include_superseded: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_self_facts,
            tier=tier,
            domain_scope=domain_scope,
            source=source,
            include_superseded=include_superseded,
            limit=limit,
        )

    @app.get("/api/world/experiences")
    async def api_world_experiences(
        _auth: str = Depends(require_inspector_auth),
        source: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_world_experiences,
            source=source,
            limit=limit,
        )

    @app.get("/api/explore/workspaces")
    async def api_explore_workspaces(
        _auth: str = Depends(require_inspector_auth),
        workspace_id: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        harness: str | None = Query(default=None),
        q: str | None = Query(default=None),
        include_superseded: bool = Query(default=False),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_workspaces,
            workspace_id=workspace_id,
            kind=kind,
            harness=harness,
            q=q,
            include_superseded=include_superseded,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/explore/entities/timeline")
    async def api_explore_entity_timeline(
        _auth: str = Depends(require_inspector_auth),
        entity: str = Query(..., min_length=1, max_length=200),
        include_evidence: bool = Query(default=True),
        limit: int = Query(default=100, ge=1, le=300),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            diag.explore_entity_timeline,
            entity,
            include_evidence=include_evidence,
            limit=limit,
        )

    # ------------------------------------------------------------------
    # Protected Fact Triage Inbox Routes
    # ------------------------------------------------------------------

    def _require_triage_owner() -> Any:
        if not hasattr(svc.owner, "list_fact_candidates"):
            raise ApiError(
                503,
                "triage_unavailable",
                "Fact triage storage is not available on this OwnerStore instance.",
            )
        return svc.owner

    def _get_candidate_for_embed(owner_store: Any, candidate_id: str) -> dict[str, Any] | None:
        getter = getattr(owner_store, "get_fact_candidate", None) or getattr(
            owner_store, "get_fact_candidate_raw_for_embed", None
        )
        if callable(getter):
            return getter(candidate_id)
        return None

    def _candidate_has_semantic_vector(cand: dict[str, Any]) -> bool:
        if "has_semantic_vector" in cand:
            return bool(cand["has_semantic_vector"])
        return str(cand.get("vector_kind") or "") == "semantic"

    def _candidate_embed_text(cand: dict[str, Any] | None) -> str | None:
        if not cand or _candidate_has_semantic_vector(cand):
            return None
        if cand.get("status") == "approved" and cand.get("promoted_fact_id"):
            return None
        topic = str(cand.get("topic") or "").strip()
        text = str(cand.get("text") or "").strip()
        tags = [str(t).strip() for t in (cand.get("tags") or ()) if str(t).strip()]
        raw_entities = [str(e).strip() for e in (cand.get("entities") or ()) if str(e).strip()]
        resolver = getattr(svc.owner, "entity_resolver", None)
        if resolver is not None and (topic or text):
            entities, origins = resolver.direct(topic, text, raw_entities)
            explicit = embedding_labels(entities, origins)
        else:
            origins = cand.get("entity_origins")
            if isinstance(origins, dict) and origins:
                explicit = embedding_labels(raw_entities, origins)
            else:
                explicit = raw_entities
        body_text = " ".join(p for p in (text, " ".join(tags), " ".join(explicit)) if p)
        doc_text = build_titled_doc_text(cfg.embedding_model, topic, body_text, max_chars=12000)
        return doc_text or None

    @app.get("/api/triage/candidates")
    async def api_triage_list_candidates(
        _auth: str = Depends(require_inspector_auth),
        status: str = Query(default="pending"),
        category: str | None = Query(default=None),
        batch_id: str | None = Query(default=None),
        q: str | None = Query(default=None),
        include_evidence: bool = Query(default=True),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        owner_store = _require_triage_owner()
        return await asyncio.to_thread(
            owner_store.list_fact_candidates,
            status=status,
            category=category,
            batch_id=batch_id,
            q=q,
            include_evidence=include_evidence,
            limit=limit,
            offset=offset,
        )

    @app.post("/api/triage/candidates/import")
    async def api_triage_import_candidates(
        body: InspectorCandidateImportRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        owner_store = _require_triage_owner()
        raw_items = [item.model_dump(exclude_none=True) for item in body.items]
        return await asyncio.to_thread(
            owner_store.import_fact_candidates,
            raw_items,
            batch_id=body.batch_id,
        )

    @app.post("/api/triage/candidates/batch-decide")
    async def api_triage_batch_decide(
        body: InspectorCandidateBatchDecideRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        owner_store = _require_triage_owner()
        embeddings_by_id: dict[str, bytes] = {}
        if body.action == "approve" and svc.embedder is not None:
            to_embed: list[tuple[str, str]] = []
            seen_ids: set[str] = set()
            for raw_cid in body.candidate_ids:
                cid = str(raw_cid or "").strip()
                if not cid or cid in seen_ids:
                    continue
                seen_ids.add(cid)
                cand = await asyncio.to_thread(_get_candidate_for_embed, owner_store, cid)
                doc_text = _candidate_embed_text(cand)
                if doc_text:
                    to_embed.append((cid, doc_text))
            if to_embed:
                try:
                    if hasattr(svc.embedder, "embed_texts"):
                        vecs = await svc.embedder.embed_texts(
                            [txt for _, txt in to_embed], task_type="RETRIEVAL_DOCUMENT"
                        )
                        for (cid, _), vec in zip(to_embed, vecs, strict=False):
                            if vec is not None:
                                embeddings_by_id[cid] = vec
                    else:
                        for cid, txt in to_embed:
                            vec = await svc.embedder.embed_one(txt, task_type="RETRIEVAL_DOCUMENT")
                            if vec is not None:
                                embeddings_by_id[cid] = vec
                except Exception:
                    pass

        result = await asyncio.to_thread(
            owner_store.batch_decide_fact_candidates,
            body.candidate_ids,
            action=body.action,
            embeddings_by_id=embeddings_by_id or None,
        )
        svc.retriever.invalidate()
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return result

    @app.post("/api/triage/candidates/{candidate_id}/decide")
    async def api_triage_decide_candidate(
        candidate_id: str,
        body: InspectorCandidateDecideRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        owner_store = _require_triage_owner()
        emb: bytes | None = None
        if body.action == "approve" and svc.embedder is not None:
            cand = await asyncio.to_thread(_get_candidate_for_embed, owner_store, candidate_id)
            doc_text = _candidate_embed_text(cand)
            if doc_text:
                try:
                    emb = await svc.embedder.embed_one(doc_text, task_type="RETRIEVAL_DOCUMENT")
                except Exception:
                    emb = None

        result = await asyncio.to_thread(
            owner_store.decide_fact_candidate,
            candidate_id,
            action=body.action,
            embedding=emb,
            supersede_id=body.supersede_id,
        )
        svc.retriever.invalidate()
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return result

    # ------------------------------------------------------------------
    # Protected Zone K Knowledge Vault Routes
    # ------------------------------------------------------------------

    def _require_knowledge() -> Any:
        if not cfg.knowledge_enabled or getattr(svc, "knowledge", None) is None:
            raise ApiError(503, "knowledge_disabled", "Zone K Knowledge Vault is disabled.")
        return svc.knowledge

    @app.get("/api/knowledge/stats")
    async def api_knowledge_stats(
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        store = _require_knowledge()
        return await asyncio.to_thread(store.stats)

    def _load_knowledge_link_targets(q: str, limit: int) -> dict[str, Any]:
        needle = str(q or "").strip().casefold()
        eff_limit = max(1, min(100, int(limit)))
        now = time.time()

        entities_out: list[dict[str, Any]] = []
        notebooks: list[dict[str, Any]] = []
        facts: list[tuple[int, int, float, dict[str, Any]]] = []
        self_facts: list[tuple[int, int, float, dict[str, Any]]] = []
        notes: list[tuple[int, float, dict[str, Any]]] = []

        owner_db = getattr(svc.owner, "db_path", None)
        if isinstance(owner_db, Path) and owner_db.exists() and not owner_db.is_symlink():
            conn = open_sqlite(
                owner_db, readonly=True, durable=cfg.sqlite_durable, root=cfg.memory_data_dir
            )
            try:
                try:
                    nb_rows = conn.execute(
                        "SELECT * FROM notebook_entries "
                        "ORDER BY pinned DESC, sort_order ASC, updated_at DESC"
                    ).fetchall()
                except sqlite3.OperationalError:
                    nb_rows = []
                for row in nb_rows:
                    try:
                        nb = svc.owner._decode_notebook_row(row)
                    except Exception:
                        continue
                    nb_id = str(nb["id"])
                    nb_title = str(nb.get("title") or "").strip() or str(
                        nb.get("section") or "主条目"
                    )
                    nb_content = str(nb.get("content") or "")
                    nb_tags = [str(t) for t in (nb.get("tags") or ())]
                    haystack = (
                        f"小本本 notebook {nb_id} {nb.get('section', '')} "
                        f"{nb_title} {' '.join(nb_tags)} {nb_content}"
                    ).casefold()
                    if needle and needle not in haystack:
                        continue
                    label = nb_title if nb_title.startswith("小本本") else f"小本本 · {nb_title}"
                    notebooks.append(
                        {
                            "id": f"notebook:{nb_id}",
                            "kind": "notebook",
                            "label": label,
                            "preview": " ".join(nb_content.split())[:140],
                        }
                    )

                active_fact_ids: set[str] = set()
                try:
                    f_rows = conn.execute(
                        "SELECT id, payload_blob, heat, valid_from, valid_until, updated_at "
                        "FROM semantic_facts "
                        "WHERE superseded_by IS NULL "
                        "ORDER BY heat DESC, updated_at DESC"
                    ).fetchall()
                except sqlite3.OperationalError:
                    f_rows = []
                for row in f_rows:
                    v_from = float(row["valid_from"])
                    v_until = float(row["valid_until"]) if row["valid_until"] is not None else None
                    if v_from > now or (v_until is not None and v_until <= now):
                        continue
                    fid = str(row["id"])
                    active_fact_ids.add(fid)
                    try:
                        data = svc.owner.vault.open(f"owner-memory:e:{fid}", row["payload_blob"])
                    except Exception:
                        continue
                    if not isinstance(data, dict):
                        continue
                    topic = str(data.get("topic") or "").strip()
                    text = str(data.get("text") or "").strip()
                    tags = [str(t) for t in (data.get("tags") or ())]
                    ents = [str(e) for e in (data.get("entities") or ())]
                    if needle:
                        title_cf = f"{fid} {topic} {' '.join(ents)}".casefold()
                        full_cf = f"{title_cf} {' '.join(tags)} {text}".casefold()
                        if needle not in full_cf:
                            continue
                        rank = 2 if needle in title_cf else 1
                    else:
                        rank = 0
                    facts.append(
                        (
                            rank,
                            int(row["heat"] or 1),
                            float(row["updated_at"] or 0.0),
                            {
                                "id": f"fact:{fid}",
                                "kind": "fact",
                                "label": topic or fid,
                                "preview": " ".join(text.split())[:140],
                            },
                        )
                    )

                entity_counts: dict[str, int] = {}
                entity_labels: dict[str, str] = {}
                try:
                    ent_rows = conn.execute(
                        "SELECT fact_id, entity_norm, entity_label FROM fact_entities"
                    ).fetchall()
                except sqlite3.OperationalError:
                    ent_rows = []
                for er in ent_rows:
                    fid = str(er["fact_id"])
                    if fid not in active_fact_ids:
                        continue
                    enorm = str(er["entity_norm"])
                    entity_counts[enorm] = entity_counts.get(enorm, 0) + 1
                    if enorm not in entity_labels:
                        try:
                            entity_labels[enorm] = str(
                                svc.owner.vault.open(
                                    f"owner-memory:ent:{fid}:{enorm}", er["entity_label"]
                                )
                            ).strip()
                        except Exception:
                            entity_labels[enorm] = enorm[:12]

                resolver_names = getattr(getattr(svc.owner, "entity_resolver", None), "_names", {})
                aliases_by_canon: dict[str, list[str]] = {}
                if isinstance(resolver_names, dict):
                    for alias_cf, canon_name in resolver_names.items():
                        if isinstance(canon_name, str):
                            aliases_by_canon.setdefault(canon_name.strip().casefold(), []).append(
                                str(alias_cf)
                            )

                ranked_entities: list[tuple[int, int, str, dict[str, Any]]] = []
                for enorm, cnt in entity_counts.items():
                    elabel = entity_labels.get(enorm) or enorm[:12]
                    enid = f"entity:{enorm[:16]}"
                    if needle:
                        alias_txt = " ".join(aliases_by_canon.get(elabel.casefold(), ()))
                        hay = f"{elabel} {enid} {alias_txt}".casefold()
                        if needle not in hay:
                            continue
                        erank = 2 if needle in elabel.casefold() else 1
                    else:
                        erank = 0
                    ranked_entities.append(
                        (
                            erank,
                            cnt,
                            elabel.casefold(),
                            {"name": elabel, "id": enid, "kind": "entity"},
                        )
                    )
                ranked_entities.sort(key=lambda item: (-item[0], -item[1], item[2]))
                entities_out = [item[3] for item in ranked_entities[:eff_limit]]

                try:
                    n_rows = conn.execute(
                        "SELECT * FROM notes_docs ORDER BY updated_at DESC"
                    ).fetchall()
                except sqlite3.OperationalError:
                    n_rows = []
                for nr in n_rows:
                    try:
                        ndoc = svc.owner._decode_note_row(nr)
                    except Exception:
                        continue
                    slug = str(ndoc["slug"])
                    ntitle = str(ndoc.get("title") or slug)
                    ncontent = str(ndoc.get("content") or "")
                    ntags = [str(t) for t in (ndoc.get("tags") or ())]
                    if needle:
                        note_cat = ndoc.get("category", "")
                        title_cf = f"笔记 note {slug} {ntitle} {note_cat}".casefold()
                        full_cf = f"{title_cf} {' '.join(ntags)} {ncontent}".casefold()
                        if needle not in full_cf:
                            continue
                        nrank = 2 if needle in title_cf else 1
                    else:
                        nrank = 0
                    notes.append(
                        (
                            nrank,
                            float(ndoc.get("updated_at") or 0.0),
                            {
                                "id": f"note:{slug}",
                                "kind": "note",
                                "label": ntitle,
                                "preview": " ".join(ncontent.split())[:140],
                            },
                        )
                    )
            finally:
                conn.close()

        self_store = getattr(svc, "self_store", None)
        self_db = getattr(self_store, "db_path", None) if self_store is not None else None
        if isinstance(self_db, Path) and self_db.exists() and not self_db.is_symlink():
            sconn = open_sqlite(
                self_db, readonly=True, durable=cfg.sqlite_durable, root=cfg.memory_data_dir
            )
            try:
                try:
                    sf_rows = sconn.execute(
                        "SELECT id, visibility_tier, domain_scope, payload_blob, heat, "
                        "valid_from, valid_until, updated_at "
                        "FROM self_facts "
                        "WHERE superseded_by IS NULL "
                        "ORDER BY heat DESC, updated_at DESC"
                    ).fetchall()
                except sqlite3.OperationalError:
                    sf_rows = []
                for sr in sf_rows:
                    v_from = float(sr["valid_from"])
                    v_until = float(sr["valid_until"]) if sr["valid_until"] is not None else None
                    if v_from > now or (v_until is not None and v_until <= now):
                        continue
                    sf_id = str(sr["id"])
                    tier = str(sr["visibility_tier"])
                    dscope = str(sr["domain_scope"])
                    try:
                        sdata = self_store.vault.open(
                            self_store._fact_aad(tier, dscope, sf_id), sr["payload_blob"]
                        )
                    except Exception:
                        continue
                    if not isinstance(sdata, dict):
                        continue
                    sf_topic = str(sdata.get("topic") or "").strip()
                    sf_text = str(sdata.get("text") or "").strip()
                    sf_tags = [str(t) for t in (sdata.get("tags") or ())]
                    sf_ents = [str(e) for e in (sdata.get("entities") or ())]
                    if needle:
                        ent_str = " ".join(sf_ents)
                        title_cf = f"自身记忆 self {sf_id} {sf_topic} {ent_str}".casefold()
                        full_cf = f"{title_cf} {' '.join(sf_tags)} {sf_text}".casefold()
                        if needle not in full_cf:
                            continue
                        srank = 2 if needle in title_cf else 1
                    else:
                        srank = 0
                    self_facts.append(
                        (
                            srank,
                            int(sr["heat"] or 1),
                            float(sr["updated_at"] or 0.0),
                            {
                                "id": f"self:{sf_id}",
                                "kind": "self_fact",
                                "label": sf_topic or sf_id,
                                "preview": " ".join(sf_text.split())[:140],
                            },
                        )
                    )
            finally:
                sconn.close()

        facts.sort(key=lambda item: (-item[0], -item[1], -item[2]))
        self_facts.sort(key=lambda item: (-item[0], -item[1], -item[2]))
        notes.sort(key=lambda item: (-item[0], -item[1]))

        fact_items = [item[3] for item in facts]
        self_items = [item[3] for item in self_facts]
        note_items = [item[2] for item in notes]

        memories_out: list[dict[str, Any]] = list(notebooks[:eff_limit])
        rem = eff_limit - len(memories_out)
        if rem > 0:
            fact_quota = max(4, (rem + 1) // 2)
            self_quota = max(2, rem // 4)
            note_quota = max(2, rem - fact_quota - self_quota)

            picked_facts = fact_items[:fact_quota]
            picked_self = self_items[:self_quota]
            picked_notes = note_items[:note_quota]

            rem_facts = fact_items[len(picked_facts) :]
            rem_self = self_items[len(picked_self) :]
            rem_notes = note_items[len(picked_notes) :]

            combined = picked_facts + picked_self + picked_notes
            if len(combined) < rem:
                combined.extend((rem_facts + rem_self + rem_notes)[: rem - len(combined)])
            memories_out.extend(combined[:rem])

        return {"entities": entities_out, "memories": memories_out}

    @app.get("/api/knowledge/link-targets")
    async def api_knowledge_link_targets(
        _auth: str = Depends(require_inspector_auth),
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, Any]:
        _require_knowledge()
        return await asyncio.to_thread(_load_knowledge_link_targets, q, limit)

    @app.get("/api/knowledge/docs")
    async def api_knowledge_list_docs(
        _auth: str = Depends(require_inspector_auth),
        origin: str | None = Query(default=None),
        category: str | None = Query(default=None),
        modality: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        include_archived: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        store = _require_knowledge()
        stats = await asyncio.to_thread(store.stats)
        items = await asyncio.to_thread(
            store.list_documents,
            origin=origin or None,
            category=category or None,
            modality=modality or None,
            tag=tag or None,
            include_archived=include_archived,
            limit=limit,
            offset=offset,
        )
        return {"stats": stats, "items": items}

    @app.get("/api/knowledge/docs/{doc_id}")
    async def api_knowledge_get_doc(
        doc_id: str,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        store = _require_knowledge()
        doc = await asyncio.to_thread(store.get_document, doc_id, include_chunks=True)
        if doc is None:
            raise ApiError(404, "knowledge_doc_not_found", f"Knowledge doc '{doc_id}' not found.")
        chunks = doc.pop("chunks", [])
        return {"doc": doc, "chunks": chunks}

    @app.get("/api/knowledge/docs/{doc_id}/asset")
    async def api_knowledge_get_doc_asset(
        doc_id: str,
        _auth: str = Depends(require_inspector_auth),
    ) -> Response:
        store = _require_knowledge()
        asset = await asyncio.to_thread(store.get_document_asset, doc_id)
        if asset is None:
            raise ApiError(
                404,
                "knowledge_asset_not_found",
                f"Knowledge asset for '{doc_id}' not found.",
            )
        mime = str(asset["mime_type"] or "application/octet-stream").strip().lower()
        disp = "inline" if mime in _INLINE_ASSET_MIMES else "attachment"
        safe_fname = _safe_ascii_disposition_filename(asset.get("filename", ""), mime, doc_id)
        return Response(
            content=asset["data"],
            media_type=mime,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=3600",
                "Content-Security-Policy": _ASSET_CSP,
                "Content-Disposition": f'{disp}; filename="{safe_fname}"',
            },
        )

    @app.post("/api/knowledge/search")
    async def api_knowledge_search(
        body: KnowledgeSearchRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        _require_knowledge()
        return await run_knowledge_search(svc, body)

    @app.post("/api/knowledge/upload")
    async def api_knowledge_upload(
        body: KnowledgeUploadRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        _require_knowledge()
        if len(body.content_b64) > 256 * 1024:
            raw_bytes = await asyncio.to_thread(
                decode_upload_b64,
                body.content_b64,
                max_bytes=cfg.knowledge_max_upload_bytes,
            )
        else:
            raw_bytes = decode_upload_b64(
                body.content_b64, max_bytes=cfg.knowledge_max_upload_bytes
            )
        res = await svc.knowledge_ingestor.ingest_file(
            body.filename,
            raw_bytes,
            mime_type=body.mime_type,
            title=body.title,
            category=body.category,
            tags=body.tags,
            entities=body.entities,
            related_memory_ids=body.related_memory_ids,
            caption=body.caption,
            source_uri=body.source_uri,
            pinned=body.pinned,
            preview_data_url=getattr(body, "preview_data_url", ""),
        )
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return res

    @app.post("/api/knowledge/ingest-text")
    async def api_knowledge_ingest_text(
        body: KnowledgeIngestTextRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        _require_knowledge()
        res = await svc.knowledge_ingestor.ingest_text(
            title=body.title,
            content=body.content,
            summary=body.summary,
            origin=body.origin,
            category=body.category,
            modality=body.modality,
            tags=body.tags,
            entities=body.entities,
            evidence_event_ids=body.evidence_event_ids,
            related_memory_ids=body.related_memory_ids,
            source_uri=body.source_uri,
            formula_latex=body.formula_latex,
            pinned=body.pinned,
        )
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return res

    @app.post("/api/knowledge/distill")
    async def api_knowledge_distill(
        body: KnowledgeDistillRequest | None = None,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        _require_knowledge()
        res = await run_knowledge_distill(svc, body or KnowledgeDistillRequest())
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return res

    @app.patch("/api/knowledge/docs/{doc_id}")
    async def api_knowledge_update_doc(
        doc_id: str,
        body: KnowledgeUpdateRequest,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        store = _require_knowledge()
        updated = await asyncio.to_thread(
            store.update_document,
            doc_id,
            pinned=body.pinned,
            archived=body.archived,
            category=body.category,
            tags=body.tags,
            entities=body.entities,
            related_memory_ids=body.related_memory_ids,
            title=body.title,
            summary=body.summary,
        )
        if updated is None:
            raise ApiError(404, "knowledge_doc_not_found", f"Knowledge doc '{doc_id}' not found.")
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return {"status": "ok", "doc": updated}

    @app.delete("/api/knowledge/docs/{doc_id}")
    async def api_knowledge_delete_doc(
        doc_id: str,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        store = _require_knowledge()
        deleted = await asyncio.to_thread(store.delete_document, doc_id)
        if not deleted:
            raise ApiError(404, "knowledge_doc_not_found", f"Knowledge doc '{doc_id}' not found.")
        diag.invalidate_caches()
        _clear_encoded_graph_cache()
        return {"status": "ok", "deleted": True, "doc_id": doc_id}

    # ------------------------------------------------------------------
    # Benchmark & Safe Admin Operations
    # ------------------------------------------------------------------

    @app.post("/api/benchmark/run")
    async def api_benchmark_run(
        body: BenchmarkRunRequest | None = None,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        try:
            from .eval_benchmark import run_builtin_benchmark
        except ImportError as exc:
            raise ApiError(
                503,
                "benchmark_unavailable",
                "eval_benchmark module is not available yet.",
            ) from exc

        top_k = body.top_k if body is not None else 5
        sig = inspect.signature(run_builtin_benchmark)
        kwargs: dict[str, Any] = {"top_k": top_k} if "top_k" in sig.parameters else {}
        if inspect.iscoroutinefunction(run_builtin_benchmark):
            return await run_builtin_benchmark(**kwargs)
        return await asyncio.to_thread(run_builtin_benchmark, **kwargs)

    @app.post("/api/actions/backfill")
    async def api_action_backfill(
        body: InspectorBackfillRequest | None = None,
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        zone = body.zone if body is not None else "all"
        limit = body.limit if body is not None else 32
        owner_updated = (
            int(await svc.workers.run_backfill_pass(limit=limit)) if zone in {"owner", "all"} else 0
        )
        self_updated = 0
        if zone in {"self", "all"} and hasattr(svc.workers, "run_self_backfill_pass"):
            self_updated = int(await svc.workers.run_self_backfill_pass(limit=limit))
        world_updated = 0
        if zone in {"world", "all"} and hasattr(svc.workers, "run_world_backfill_pass"):
            world_updated = int(await svc.workers.run_world_backfill_pass(limit=limit))
        sessions_updated = 0
        if zone in {"sessions", "all"} and hasattr(svc.workers, "run_session_backfill_pass"):
            sessions_updated = int(await svc.workers.run_session_backfill_pass(limit=limit))
        workspaces_updated = 0
        if zone in {"workspaces", "all"} and hasattr(svc.workers, "run_workspace_backfill_pass"):
            workspaces_updated = int(await svc.workers.run_workspace_backfill_pass(limit=limit))
        knowledge_updated = 0
        if zone in {"knowledge", "all"} and hasattr(svc.workers, "run_knowledge_backfill_pass"):
            knowledge_updated = int(await svc.workers.run_knowledge_backfill_pass(limit=limit))

        if owner_updated > 0:
            svc.retriever.invalidate()
            diag.invalidate_caches()
            _clear_encoded_graph_cache()
        elif knowledge_updated > 0 or self_updated > 0 or world_updated > 0:
            diag.invalidate_caches()
            _clear_encoded_graph_cache()

        def _count_remaining() -> tuple[int, int, int, int, int, int]:
            o_rem = len(svc.owner.select_backfill_candidates(limit=100))
            self_store_ref = getattr(svc, "self_store", None)
            sf_rem = (
                len(self_store_ref.list_backfill_facts(limit=100))
                if (self_store_ref is not None and hasattr(self_store_ref, "list_backfill_facts"))
                else 0
            )
            wd_rem = (
                len(svc.world.list_backfill_public_experiences(limit=100))
                if hasattr(svc.world, "list_backfill_public_experiences")
                else 0
            )
            s_rem = (
                len(svc.sessions.list_backfill_chronicles(limit=100))
                if hasattr(svc.sessions, "list_backfill_chronicles")
                else 0
            )
            w_rem = (
                len(svc.workspaces.list_backfill_entries(limit=100))
                if hasattr(svc.workspaces, "list_backfill_entries")
                else 0
            )
            k_rem = (
                len(svc.knowledge.list_backfill_chunks(limit=100))
                if (cfg.knowledge_enabled and getattr(svc, "knowledge", None) is not None)
                else 0
            )
            return o_rem, sf_rem, wd_rem, s_rem, w_rem, k_rem

        (
            owner_remaining,
            self_remaining,
            world_remaining,
            sessions_remaining,
            workspaces_remaining,
            knowledge_remaining,
        ) = await asyncio.to_thread(_count_remaining)
        total_updated = (
            owner_updated
            + self_updated
            + world_updated
            + sessions_updated
            + workspaces_updated
            + knowledge_updated
        )
        total_remaining = (
            owner_remaining
            + self_remaining
            + world_remaining
            + sessions_remaining
            + workspaces_remaining
            + knowledge_remaining
        )
        return {
            "action": "backfill",
            "zone": zone,
            "updated": total_updated,
            "by_zone": {
                "owner": owner_updated,
                "self": self_updated,
                "world": world_updated,
                "sessions": sessions_updated,
                "workspaces": workspaces_updated,
                "knowledge": knowledge_updated,
            },
            "owner_updated": owner_updated,
            "self_updated": self_updated,
            "world_updated": world_updated,
            "sessions_updated": sessions_updated,
            "workspaces_updated": workspaces_updated,
            "knowledge_updated": knowledge_updated,
            "remaining": total_remaining,
            "remaining_by_zone": {
                "owner": owner_remaining,
                "self": self_remaining,
                "world": world_remaining,
                "sessions": sessions_remaining,
                "workspaces": workspaces_remaining,
                "knowledge": knowledge_remaining,
            },
        }

    @app.post("/api/actions/export")
    async def api_action_export(
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        res = await svc.workers.run_export()
        return {"action": "export", "result": res}

    @app.post("/api/actions/backup")
    async def api_action_backup(
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        res = await svc.workers.run_backup()
        return {"action": "backup", "result": res}

    @app.post("/api/actions/invalidate-index")
    async def api_action_invalidate_index(
        _auth: str = Depends(require_inspector_auth),
    ) -> dict[str, Any]:
        def _invalidate_and_stats() -> dict[str, Any]:
            svc.retriever.invalidate()
            diag.invalidate_caches()
            _clear_encoded_graph_cache()
            return svc.retriever.snapshot_stats()

        stats = await asyncio.to_thread(_invalidate_and_stats)
        return {"action": "invalidate-index", "snapshot_stats": stats}

    return app
