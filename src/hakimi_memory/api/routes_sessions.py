"""Zone 1 Per-Session Isolated REST routes (`/v1/sessions/{scope}/*`).

Physically touches ONLY `data/sessions/<sha256(scope)>.sqlite3` — NEVER owner or world DB!
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from ..auth import require_session_access
from ..pipeline.embedder import build_titled_doc_text
from ..vault import decode_b64_vector
from .schemas import (
    ResonanceProbeRequest,
    SessionChronicleRequest,
    SessionClearRequest,
    SessionCompressRequest,
    SessionEnableRequest,
    SessionEntriesEditRequest,
    SessionPrefetchRequest,
    SessionPruneRequest,
    SessionSliceRequest,
)

router = APIRouter(prefix="/v1/sessions", tags=["zone1-sessions"])


def _svc(request: Request) -> Any:
    return request.app.state.service


@router.post("/{scope}/prefetch")
async def session_prefetch(
    request: Request,
    scope: str,
    body: SessionPrefetchRequest,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    svc = _svc(request)
    qvec = decode_b64_vector(body.query_vector_b64)
    if qvec is None and body.recall and body.query.strip() and svc.embedder is not None:
        qvec = await svc.embedder.embed_one(
            body.query, task_type="RETRIEVAL_QUERY", use_owner_cache=False
        )
    return svc.sessions.prefetch(
        clean_scope,
        query=body.query,
        user_id=body.user_id,
        bot_id=body.bot_id,
        related_user_ids=body.related_user_ids,
        recall=body.recall,
        allow_dual_profile=body.allow_dual_profile,
        query_vector=qvec,
        limit=body.limit,
        raw_limit=body.raw_limit,
    )


@router.post("/{scope}/probe-resonance")
async def session_probe_resonance(
    request: Request,
    scope: str,
    body: ResonanceProbeRequest,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    svc = _svc(request)
    qvec = decode_b64_vector(body.query_vector_b64)
    if qvec is None and body.query_text.strip() and svc.embedder is not None:
        qvec = await svc.embedder.embed_one(
            body.query_text, task_type="RETRIEVAL_QUERY", use_owner_cache=False
        )
    items = svc.sessions.probe_resonance(
        clean_scope,
        query_text=body.query_text,
        query_vector=qvec,
        limit=body.limit,
        now=body.now,
    )
    return {"items": items}


@router.post("/{scope}/chronicles")
async def session_record_chronicle(
    request: Request,
    scope: str,
    body: SessionChronicleRequest,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    svc = _svc(request)
    emb = decode_b64_vector(body.embedding_b64)
    if emb is None and svc.embedder is not None:
        doc_text = build_titled_doc_text(
            svc.s.embedding_model,
            body.topic,
            f"{body.text} {' '.join(body.tags)}".strip(),
            max_chars=12000,
        )
        if doc_text:
            emb = await svc.embedder.embed_one(
                doc_text, task_type="RETRIEVAL_DOCUMENT", use_owner_cache=False
            )
    return svc.sessions.record_chronicle(
        clean_scope,
        topic=body.topic,
        text=body.text,
        category=body.category,
        tags=body.tags,
        source_id=body.source_id,
        created_at=body.created_at,
        embedding=emb,
    )


@router.post("/{scope}/slices")
async def session_append_slice(
    request: Request,
    scope: str,
    body: SessionSliceRequest,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    return _svc(request).sessions.append_slice(
        clean_scope,
        epoch=body.epoch,
        first_seq=body.first_seq,
        last_seq=body.last_seq,
        kind=body.kind,
        messages=body.messages,
        slice_id=body.id,
        created_at=body.created_at,
    )


@router.post("/{scope}/compress")
async def session_compress(
    request: Request,
    scope: str,
    body: SessionCompressRequest | None = None,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    opts = body or SessionCompressRequest()
    return await _svc(request).session_compressor.compress_scope(
        clean_scope,
        force=opts.force,
        retry_failed=opts.retry_failed,
        include_unconfirmed=opts.include_unconfirmed,
        max_batches=opts.max_batches,
        epoch=opts.epoch,
        messages=opts.messages,
    )


@router.get("/{scope}/view")
async def session_view(
    request: Request,
    scope: str,
    query: str = Query(default="", max_length=200),
    include_archived: bool = Query(default=False),
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    return _svc(request).sessions.view(clean_scope, query=query, include_archived=include_archived)


@router.get("/{scope}/entries")
async def session_entries(
    request: Request,
    scope: str,
    query: str = Query(default="", max_length=200),
    include_archived: bool = Query(default=False),
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    return _svc(request).sessions.view(clean_scope, query=query, include_archived=include_archived)


@router.get("/{scope}/stats")
async def session_stats(
    request: Request,
    scope: str,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    return _svc(request).sessions.stats(clean_scope)


@router.put("/{scope}/entries")
async def session_edit_entries(
    request: Request,
    scope: str,
    body: SessionEntriesEditRequest,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    svc = _svc(request)
    edit_dicts = [e.model_dump() for e in body.edits]
    chron_embeddings: dict[str, bytes] = {}
    chron_edits = [
        e for e in edit_dicts if e.get("action") == "edit" and str(e.get("id", "")).startswith("e:")
    ]
    if chron_edits and svc.embedder is not None:
        existing_view = svc.sessions.view(clean_scope, include_archived=True)
        entry_by_id = {
            str(entry["id"]): entry
            for entry in existing_view.get("entries") or []
            if entry.get("kind") == "chronicle"
        }
        doc_texts: list[str] = []
        for e in chron_edits:
            existing_entry = entry_by_id.get(str(e["id"])) or {}
            tags_str = " ".join(str(t) for t in (existing_entry.get("tags") or []))
            body_text = f"{str(e.get('text') or '').strip()} {tags_str}".strip()
            doc_texts.append(
                build_titled_doc_text(
                    svc.s.embedding_model,
                    str(existing_entry.get("topic") or ""),
                    body_text,
                    max_chars=12000,
                )
            )
        vecs = await svc.embedder.embed_texts(
            doc_texts, task_type="RETRIEVAL_DOCUMENT", use_owner_cache=False
        )
        for e, vec in zip(chron_edits, vecs, strict=True):
            if vec is not None:
                chron_embeddings[str(e["id"])] = vec
    return svc.sessions.edit_many(
        clean_scope,
        version=body.version,
        edits=edit_dicts,
        chronicle_embeddings=chron_embeddings or None,
    )


@router.post("/{scope}/enable")
async def session_enable(
    request: Request,
    scope: str,
    body: SessionEnableRequest,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    return _svc(request).sessions.set_enabled(clean_scope, body.enabled)


@router.post("/{scope}/clear")
async def session_clear(
    request: Request,
    scope: str,
    body: SessionClearRequest | None = None,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    return _svc(request).sessions.clear(clean_scope, epoch=body.epoch if body else None)


@router.post("/{scope}/prune")
async def session_prune(
    request: Request,
    scope: str,
    body: SessionPruneRequest | None = None,
) -> dict[str, Any]:
    _p, clean_scope = require_session_access(request, scope)
    opts = body or SessionPruneRequest()
    return _svc(request).sessions.prune(
        clean_scope,
        cold_slice_days=opts.cold_slice_days,
        soft_delete_days=opts.soft_delete_days,
        locked_tombstone_days=opts.locked_tombstone_days,
        now=opts.now,
    )
