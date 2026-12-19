"""Zone V2 Per-Workspace Isolated REST routes (`/v1/workspaces/*`).

Security invariants:
- Fixed paths only; workspace ID is passed exclusively via a single `X-Hakimi-Workspace` header
  (never in URL path, query parameters, or JSON body).
- Auth & workspace authorization run via `require_workspace_access` BEFORE opening/creating any DB
  file or calling any embedder.
- Embeddings strictly pass `use_owner_cache=False` and receive pre-redacted text.
- NEVER opens `owner.sqlite3`, `world.sqlite3`, or `sessions/*.sqlite3`, and NEVER invokes Owner
  LLM / Hermes / AGY paths.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from ..auth import ApiError, Principal, require_owner_zone, require_workspace_access
from ..storage.workspace_store import build_workspace_embed_text, redact_workspace_text
from ..vault import decode_b64_vector
from .schemas import (
    WorkspaceEntryCreateRequest,
    WorkspaceRecallRequest,
    WorkspaceSupersedeRequest,
)

router = APIRouter(prefix="/v1/workspaces", tags=["zone-v2-workspaces"])

_SAFE_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\Z")


def _svc(request: Request) -> Any:
    return request.app.state.service


def _validate_entry_id(entry_id: str) -> str:
    clean = str(entry_id or "")
    if not _SAFE_ENTRY_ID_RE.fullmatch(clean) or ".." in clean:
        raise ApiError(422, "invalid_entry_id", "Invalid workspace entry ID.")
    return clean


@router.post("/entries")
async def workspace_record_entry(
    request: Request,
    body: WorkspaceEntryCreateRequest,
    ws_ctx: tuple[Principal, str] = Depends(require_workspace_access),
) -> dict[str, Any]:
    _principal, clean_ws = ws_ctx
    svc = _svc(request)

    emb = decode_b64_vector(body.embedding_b64)
    if emb is None and svc.embedder is not None:
        secrets = svc.s.configured_secrets()
        redacted_summary = redact_workspace_text(body.summary, secrets)
        if redacted_summary:
            redacted_body = redact_workspace_text(body.body, secrets)
            redacted_files = " ".join(
                fc for f in body.files[:32] if (fc := redact_workspace_text(f, secrets))
            )
            redacted_tags = " ".join(
                tc for t in body.tags[:32] if (tc := redact_workspace_text(t, secrets))
            )
            doc_text = build_workspace_embed_text(
                svc.s.embedding_model,
                summary=redacted_summary,
                body=redacted_body,
                files=redacted_files,
                tags=redacted_tags,
                kind=body.kind,
                harness=body.harness,
                max_chars=12000,
            )
            if doc_text.strip():
                emb = await svc.embedder.embed_one(
                    doc_text,
                    task_type="RETRIEVAL_DOCUMENT",
                    use_owner_cache=False,
                )

    return svc.workspaces.record_entry(
        clean_ws,
        kind=body.kind,
        harness=body.harness,
        summary=body.summary,
        body=body.body,
        files=body.files,
        commit_sha=body.commit_sha,
        tags=body.tags,
        conversation_id=body.conversation_id,
        refs=body.refs,
        dedupe_key=body.dedupe_key,
        embedding=emb,
        now=body.now,
        meta=body.meta,
    )


@router.get("/entries")
async def workspace_list_entries(
    request: Request,
    ws_ctx: tuple[Principal, str] = Depends(require_workspace_access),
    after_seq: int = Query(default=0, ge=0),
    kind: str | None = Query(default=None, max_length=32),
    harness: str | None = Query(default=None, max_length=64),
    include_superseded: bool = Query(default=False),
    limit: int = Query(default=30, ge=1, le=200),
) -> dict[str, Any]:
    _principal, clean_ws = ws_ctx
    return _svc(request).workspaces.list_entries(
        clean_ws,
        after_seq=after_seq,
        kind=kind,
        harness=harness,
        include_superseded=include_superseded,
        limit=limit,
    )


@router.get("/brief")
async def workspace_brief(
    request: Request,
    ws_ctx: tuple[Principal, str] = Depends(require_workspace_access),
    limit_decisions: int = Query(default=8, ge=0, le=50),
    limit_recent: int = Query(default=8, ge=0, le=50),
) -> dict[str, Any]:
    _principal, clean_ws = ws_ctx
    return _svc(request).workspaces.brief(
        clean_ws,
        limit_decisions=limit_decisions,
        limit_recent=limit_recent,
    )


@router.post("/recall")
async def workspace_recall(
    request: Request,
    body: WorkspaceRecallRequest,
    ws_ctx: tuple[Principal, str] = Depends(require_workspace_access),
) -> dict[str, Any]:
    _principal, clean_ws = ws_ctx
    svc = _svc(request)

    qvec = decode_b64_vector(body.query_vector_b64)
    if qvec is None and body.query.strip() and svc.embedder is not None:
        redacted_query = redact_workspace_text(body.query, svc.s.configured_secrets())
        if redacted_query:
            qvec = await svc.embedder.embed_one(
                redacted_query,
                task_type="RETRIEVAL_QUERY",
                use_owner_cache=False,
            )

    return svc.workspaces.recall(
        clean_ws,
        query=body.query,
        query_vector=qvec,
        kinds=body.kinds,
        harness=body.harness,
        include_superseded=body.include_superseded,
        limit=body.limit,
        now=body.now,
    )


@router.post("/entries/{entry_id}/supersede")
async def workspace_supersede_entry(
    request: Request,
    entry_id: str,
    body: WorkspaceSupersedeRequest,
    ws_ctx: tuple[Principal, str] = Depends(require_workspace_access),
) -> dict[str, Any]:
    _principal, clean_ws = ws_ctx
    safe_entry_id = _validate_entry_id(entry_id)
    return _svc(request).workspaces.supersede_entry(
        clean_ws,
        safe_entry_id,
        superseded_by=body.superseded_by,
        harness=body.harness,
        now=body.now,
    )


@router.get("/list")
async def workspace_list_all(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    """List all existing workspaces (STRICTLY owner|admin only; 403 for workspace tokens)."""
    return {"workspaces": _svc(request).workspaces.list_workspaces()}
