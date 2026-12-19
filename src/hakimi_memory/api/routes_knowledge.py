"""Zone K Isolated Knowledge Vault REST routes (`/v1/knowledge/*`, owner|admin ONLY).

Strictly isolated from Zone 0 (world), Zone 1 (session), and Zone V2 (workspace) tokens.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from ..auth import ApiError, Principal, require_owner_zone
from .schemas import (
    KnowledgeDistillRequest,
    KnowledgeIngestTextRequest,
    KnowledgeSearchRequest,
    KnowledgeUpdateRequest,
    KnowledgeUploadRequest,
)

router = APIRouter(prefix="/v1/knowledge", tags=["knowledge"])

_INLINE_ASSET_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp", "application/pdf"}
)
_MIME_FALLBACK_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
}
_SAFE_ASCII_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ASSET_CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"


def _safe_ascii_disposition_filename(filename: str, mime_type: str, doc_id: str) -> str:
    base = Path(str(filename or "").replace("\\", "/")).name
    raw_stem = Path(base).stem if base else ""
    raw_suffix = Path(base).suffix if base else ""
    safe_stem = _SAFE_ASCII_FILENAME_RE.sub("_", raw_stem).strip("._")[:96]
    safe_suffix = re.sub(r"[^A-Za-z0-9.]+", "", raw_suffix)[:16]
    if safe_suffix and not safe_suffix.startswith("."):
        safe_suffix = f".{safe_suffix}"
    if not safe_suffix:
        safe_suffix = _MIME_FALLBACK_EXT.get(mime_type, "")
    if not safe_stem:
        safe_stem = _SAFE_ASCII_FILENAME_RE.sub("_", str(doc_id or "asset")).strip("._")[:48]
        if not safe_stem:
            safe_stem = "asset"
    return f"{safe_stem}{safe_suffix}"


def _svc(request: Request) -> Any:
    return request.app.state.service


def decode_upload_b64(raw_b64: str, *, max_bytes: int) -> bytes:
    """Decode base64 upload payload (accepting optional data-URL prefix) with strict bounds."""
    cleaned = str(raw_b64 or "").strip()
    if cleaned.startswith("data:") and "," in cleaned[:128]:
        cleaned = cleaned.split(",", 1)[1].strip()
    if not cleaned:
        raise ApiError(422, "empty_file", "Uploaded base64 payload is empty.")
    # Fast pre-check before allocating decoded buffer
    if len(cleaned) > int(max_bytes * 1.4) + 1024:
        raise ApiError(
            413,
            "file_too_large",
            f"Uploaded payload exceeds max allowed size ({max_bytes} bytes).",
        )
    try:
        raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ApiError(422, "invalid_base64", "Invalid base64 encoding in content_b64.") from exc
    if not raw:
        raise ApiError(422, "empty_file", "Decoded upload payload is empty.")
    if len(raw) > max_bytes:
        raise ApiError(
            413,
            "file_too_large",
            f"Uploaded file exceeds max allowed size ({max_bytes} bytes).",
        )
    return raw


async def run_knowledge_search(svc: Any, body: KnowledgeSearchRequest) -> dict[str, Any]:
    started = time.monotonic()
    q_text = str(body.query or "").strip()
    q_vec: bytes | None = None
    if q_text and svc.embedder is not None:
        try:
            q_vec = await svc.embedder.embed_one(
                q_text,
                task_type="RETRIEVAL_QUERY",
                use_owner_cache=False,
            )
        except Exception:
            q_vec = None
    hits = await asyncio.to_thread(
        svc.knowledge.search,
        q_text,
        query_vec=q_vec,
        top_k=body.top_k,
        origin=body.origin or None,
        category=body.category or None,
        modality=body.modality or None,
        tag=body.tag or None,
        include_archived=body.include_archived,
    )
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    return {
        "query": q_text,
        "elapsed_ms": elapsed_ms,
        "hits": hits,
    }


async def run_knowledge_distill(svc: Any, body: KnowledgeDistillRequest) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    if body.event_ids:
        for raw_eid in body.event_ids:
            eid = str(raw_eid or "").strip()
            if not eid:
                continue
            ev = await asyncio.to_thread(svc.owner.get_event, eid)
            if ev is not None:
                events.append(ev)
    else:
        page = await asyncio.to_thread(
            svc.owner.list_events,
            archive_state="all",
            limit=body.limit,
            order="desc",
        )
        events = list(reversed(page.get("items") or []))
    return await svc.knowledge_distiller.distill_events(
        events,
        dry_run=body.dry_run,
        auto_mode=False,
        allow_heuristic_fallback=True,
    )


def _require_knowledge_enabled(svc: Any) -> None:
    if not svc.s.knowledge_enabled:
        raise ApiError(503, "knowledge_disabled", "Zone K Knowledge Vault is disabled.")


@router.get("/stats")
async def knowledge_stats(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    return await asyncio.to_thread(svc.knowledge.stats)


@router.get("/docs")
async def knowledge_list_docs(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    origin: str | None = Query(default=None),
    category: str | None = Query(default=None),
    modality: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    include_archived: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    stats = await asyncio.to_thread(svc.knowledge.stats)
    items = await asyncio.to_thread(
        svc.knowledge.list_documents,
        origin=origin or None,
        category=category or None,
        modality=modality or None,
        tag=tag or None,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
    )
    return {"stats": stats, "items": items}


@router.get("/docs/{doc_id}")
async def knowledge_get_doc(
    doc_id: str,
    request: Request,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    doc = await asyncio.to_thread(svc.knowledge.get_document, doc_id, include_chunks=True)
    if doc is None:
        raise ApiError(404, "knowledge_doc_not_found", f"Knowledge doc '{doc_id}' not found.")
    chunks = doc.pop("chunks", [])
    return {"doc": doc, "chunks": chunks}


@router.get("/docs/{doc_id}/asset")
async def knowledge_get_doc_asset(
    doc_id: str,
    request: Request,
    _p: Principal = Depends(require_owner_zone),
) -> Response:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    asset = await asyncio.to_thread(svc.knowledge.get_document_asset, doc_id)
    if asset is None:
        raise ApiError(
            404,
            "knowledge_asset_not_found",
            f"Knowledge asset for '{doc_id}' not found.",
        )
    mime = str(asset["mime_type"] or "application/octet-stream").strip().lower()
    disp = "inline" if mime in _INLINE_ASSET_MIMES else "attachment"
    safe_fname = _safe_ascii_disposition_filename(asset.get("filename", ""), mime, doc_id)
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600",
        "Content-Security-Policy": _ASSET_CSP,
        "Content-Disposition": f'{disp}; filename="{safe_fname}"',
    }
    return Response(content=asset["data"], media_type=mime, headers=headers)


@router.post("/search")
async def knowledge_search(
    request: Request,
    body: KnowledgeSearchRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    return await run_knowledge_search(svc, body)


@router.post("/upload")
async def knowledge_upload(
    request: Request,
    body: KnowledgeUploadRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    if len(body.content_b64) > 256 * 1024:
        raw_bytes = await asyncio.to_thread(
            decode_upload_b64,
            body.content_b64,
            max_bytes=svc.s.knowledge_max_upload_bytes,
        )
    else:
        raw_bytes = decode_upload_b64(body.content_b64, max_bytes=svc.s.knowledge_max_upload_bytes)
    return await svc.knowledge_ingestor.ingest_file(
        body.filename,
        raw_bytes,
        mime_type=body.mime_type,
        title=body.title,
        category=body.category,
        tags=body.tags,
        entities=body.entities,
        caption=body.caption,
        source_uri=body.source_uri,
        preview_data_url=body.preview_data_url,
        pinned=body.pinned,
    )


@router.post("/ingest-text")
async def knowledge_ingest_text(
    request: Request,
    body: KnowledgeIngestTextRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    return await svc.knowledge_ingestor.ingest_text(
        title=body.title,
        content=body.content,
        summary=body.summary,
        origin=body.origin,
        category=body.category,
        modality=body.modality,
        tags=body.tags,
        entities=body.entities,
        evidence_event_ids=body.evidence_event_ids,
        source_uri=body.source_uri,
        formula_latex=body.formula_latex,
        pinned=body.pinned,
    )


@router.post("/distill")
async def knowledge_distill(
    request: Request,
    body: KnowledgeDistillRequest | None = None,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    return await run_knowledge_distill(svc, body or KnowledgeDistillRequest())


@router.patch("/docs/{doc_id}")
async def knowledge_update_doc(
    doc_id: str,
    request: Request,
    body: KnowledgeUpdateRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    updated = await asyncio.to_thread(
        svc.knowledge.update_document,
        doc_id,
        pinned=body.pinned,
        archived=body.archived,
        category=body.category,
        tags=body.tags,
        title=body.title,
        summary=body.summary,
    )
    if updated is None:
        raise ApiError(404, "knowledge_doc_not_found", f"Knowledge doc '{doc_id}' not found.")
    return {"status": "ok", "doc": updated}


@router.delete("/docs/{doc_id}")
async def knowledge_delete_doc(
    doc_id: str,
    request: Request,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    _require_knowledge_enabled(svc)
    deleted = await asyncio.to_thread(svc.knowledge.delete_document, doc_id)
    if not deleted:
        raise ApiError(404, "knowledge_doc_not_found", f"Knowledge doc '{doc_id}' not found.")
    return {"status": "ok", "deleted": True, "doc_id": doc_id}
