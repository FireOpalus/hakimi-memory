"""Zone 2 Owner Private REST routes (`/v1/session-context`, `/v1/events`, `/v1/notebook`, etc.)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ..auth import ApiError, Principal, require_owner_zone
from ..entities import embedding_labels
from ..pipeline.embedder import build_titled_doc_text
from ..storage.conversations import read_turn_window
from ..vault import decode_b64_vector
from .schemas import (
    AmendmentCreateRequest,
    ArchiveNowRequest,
    CandidateFactBatchDecideRequest,
    CandidateFactDecideRequest,
    CandidateFactImportRequest,
    EventBatchRequest,
    EventIngestItem,
    FactRecordRequest,
    NotebookCreateRequest,
    NotebookRollbackRequest,
    NotebookUpdateRequest,
    NoteUpsertRequest,
    RecallRequest,
    ResonanceProbeRequest,
)

router = APIRouter(prefix="/v1", tags=["zone2-owner"])


def _svc(request: Request) -> Any:
    return request.app.state.service


@router.get("/session-context")
async def session_context(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    client: str = Query(default="antigravity_mac", max_length=64),
    max_chars: int = Query(default=32000, ge=1024, le=200000),
    max_notebook_chars: int = Query(default=6000, ge=256, le=50000),
    recent_limit: int = Query(default=20, ge=0, le=50),
    recent_archive_state: Literal["active", "all"] = Query(default="active"),
    include_resonance: bool = Query(default=True),
    include_world_highlights: bool = Query(default=True),
    include_thread_focus: bool = Query(default=True),
    query: str | None = Query(default=None, max_length=500),
    query_embed_timeout_ms: int | None = Query(default=None, ge=50, le=5000),
) -> dict[str, Any]:
    svc = _svc(request)
    return await svc.retriever.build_session_context(
        client=client,
        max_chars=max_chars,
        max_notebook_chars=max_notebook_chars,
        recent_limit=recent_limit,
        recent_archive_state=recent_archive_state,
        include_resonance=include_resonance,
        include_world_highlights=include_world_highlights,
        include_thread_focus=include_thread_focus,
        query=query,
        query_embed_timeout_ms=(
            svc.s.session_context_embed_timeout_ms
            if query_embed_timeout_ms is None
            else query_embed_timeout_ms
        ),
    )


@router.get("/focus")
async def get_latest_focus(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    limit_threads: int = Query(default=4, ge=1, le=10),
    turns_per_thread: int = Query(default=2, ge=1, le=10),
    source_client: str | None = Query(default=None, max_length=64),
    lookback_events: int = Query(default=120, ge=20, le=200),
) -> dict[str, Any]:
    svc = _svc(request)
    return await svc.retriever.latest_focus(
        limit_threads=limit_threads,
        turns_per_thread=turns_per_thread,
        source_clients=[source_client] if source_client else None,
        lookback_events=lookback_events,
    )


def _event_fields(item: EventIngestItem) -> dict[str, Any]:
    try:
        user_text, assistant_text = item.resolved_dialogue()
    except ValueError as exc:
        raise ApiError(422, "validation_error", str(exc)) from exc
    return dict(
        user_text=user_text,
        assistant_text=assistant_text,
        source_client=item.source_client,
        conversation_id=item.conversation_id,
        dedupe_key=item.dedupe_key or item.source,
        event_id=item.id,
        timestamp_utc=item.timestamp_utc if item.timestamp_utc is not None else item.timestamp,
        local_date=item.local_date,
        tag=item.tag,
        verbatim=item.verbatim,
        metadata=item.metadata,
    )


@router.post("/events")
async def post_events(
    request: Request,
    payload: dict[str, Any],
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    try:
        body = (
            EventBatchRequest.model_validate(payload)
            if "events" in payload
            else EventIngestItem.model_validate(payload)
        )
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    if isinstance(body, EventBatchRequest):
        return await _ingest_batch(svc, body)
    res = await asyncio.to_thread(svc.owner.ingest_event, **_event_fields(body))
    if res["recorded"]:
        svc.workers.notify_event_ingested()
    return res


@router.post("/events/batch")
async def post_events_batch(
    request: Request,
    batch: EventBatchRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    return await _ingest_batch(_svc(request), batch)


async def _ingest_batch(svc: Any, batch: EventBatchRequest) -> dict[str, Any]:
    fields_batch = [_event_fields(item) for item in batch.events]
    results = await asyncio.to_thread(svc.owner.ingest_events, fields_batch)
    recorded = sum(1 for r in results if r["recorded"])
    duplicates = sum(1 for r in results if r["duplicate"])
    if recorded > 0:
        svc.workers.notify_event_ingested()
    last = results[-1]
    return {
        "results": [
            {
                "recorded": r["recorded"],
                "duplicate": r["duplicate"],
                "id": r["id"],
                "dedupe_key": r["dedupe_key"],
                "archive_state": r["archive_state"],
            }
            for r in results
        ],
        "recorded_count": recorded,
        "duplicate_count": duplicates,
        "active_event_count": last["active_event_count"],
        "cursor": last["cursor"],
    }


@router.get("/events")
async def list_events(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    archive_state: str = Query(default="active"),
    source_client: str | None = Query(default=None),
    since: float | None = Query(default=None),
    until: float | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    order: str = Query(default="desc"),
) -> dict[str, Any]:
    svc = _svc(request)
    result = await asyncio.to_thread(
        svc.owner.list_events,
        archive_state=archive_state,
        source_client=source_client,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
        order=order,
    )
    if svc.agy is not None and since is None and until is None:
        result["items"] = [svc.agy.view.annotate(ev) for ev in result["items"]]
    return result


@router.get("/events/{event_id}")
async def get_event(
    request: Request,
    event_id: str,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    ev = await asyncio.to_thread(svc.owner.get_event, event_id)
    if ev is None:
        raise ApiError(404, "event_not_found", f"Event '{event_id}' not found.")
    return svc.agy.view.annotate(ev) if svc.agy is not None else ev


@router.put("/events/{event_id}")
@router.patch("/events/{event_id}")
@router.delete("/events/{event_id}")
async def immutable_event_guard(
    event_id: str,
    _p: Principal = Depends(require_owner_zone),
) -> JSONResponse:
    raise ApiError(
        405,
        "immutable_ledger",
        f"Layer 0 event '{event_id}' is strictly immutable; use POST /v1/events/{{id}}/amendments.",
    )


@router.post("/events/{event_id}/amendments", status_code=201)
async def add_amendment(
    request: Request,
    event_id: str,
    body: AmendmentCreateRequest,
    p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.add_amendment,
        event_id,
        kind=body.kind,
        content=body.content,
        author=body.author or p.principal,
    )


# ---- Layer 1: Notebook & Notes ----


@router.get("/notebook")
async def get_notebook(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    section: str | None = Query(default=None),
    tag: str | None = Query(default=None),
) -> dict[str, Any]:
    svc = _svc(request)

    def _load() -> dict[str, Any]:
        entries = svc.owner.list_notebook_entries(section=section, tag=tag)
        evergreen_md = svc.owner.render_notebook_markdown(include_index=False)
        full_md = svc.owner.render_notebook_markdown(include_index=True)
        ep_count = svc.owner.stats()["episodes_count"] if svc.s.episodes_enabled else 0
        return {
            "entries": entries,
            "evergreen_markdown": evergreen_md,
            "full_markdown": full_md,
            "pinned_chars": len(evergreen_md),
            "indexed_chunks": ep_count,
        }

    return await asyncio.to_thread(_load)


@router.post("/notebook")
async def create_notebook_entry(
    request: Request,
    body: NotebookCreateRequest,
    p: Principal = Depends(require_owner_zone),
) -> JSONResponse:
    res = await asyncio.to_thread(
        _svc(request).owner.add_notebook_entry,
        section=body.section,
        title=body.title,
        content=body.content,
        tags=body.tags,
        pinned=body.pinned,
        sort_order=body.sort_order,
        dedupe_key=body.dedupe_key,
        source_client=body.source_client or p.principal,
    )
    return JSONResponse(status_code=201 if res["created"] else 200, content=res)


@router.patch("/notebook/{entry_id}")
async def update_notebook_entry(
    request: Request,
    entry_id: str,
    body: NotebookUpdateRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.update_notebook_entry,
        entry_id,
        title=body.title,
        content=body.content,
        section=body.section,
        tags=body.tags,
        pinned=body.pinned,
        reason=body.reason,
    )


@router.get("/notebook/{entry_id}/revisions")
async def list_notebook_revisions(
    request: Request,
    entry_id: str,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    revs = await asyncio.to_thread(_svc(request).owner.list_notebook_revisions, entry_id)
    return {
        "entry_id": entry_id,
        "revisions": revs,
    }


@router.post("/notebook/{entry_id}/rollback")
async def rollback_notebook_entry(
    request: Request,
    entry_id: str,
    body: NotebookRollbackRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.rollback_notebook_entry, entry_id, body.revision_id
    )


@router.get("/notes")
async def list_notes(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    category: str | None = Query(default=None),
    tag: str | None = Query(default=None),
) -> dict[str, Any]:
    docs = await asyncio.to_thread(_svc(request).owner.list_note_docs, category=category, tag=tag)
    return {
        "docs": [
            {
                "id": d["id"],
                "slug": d["slug"],
                "title": d["title"],
                "category": d["category"],
                "tags": d["tags"],
                "updated_at": d["updated_at"],
                "chars": len(d["content"]),
            }
            for d in docs
        ]
    }


@router.get("/notes/{slug}")
async def get_note(
    request: Request,
    slug: str,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    doc = await asyncio.to_thread(_svc(request).owner.get_note_doc, slug)
    if doc is None:
        raise ApiError(404, "note_not_found", f"Note '{slug}' not found.")
    return doc


@router.post("/notes")
async def upsert_note(
    request: Request,
    body: NoteUpsertRequest,
    p: Principal = Depends(require_owner_zone),
) -> JSONResponse:
    res = await asyncio.to_thread(
        _svc(request).owner.upsert_note_doc,
        slug=body.slug,
        title=body.title,
        category=body.category,
        tags=body.tags,
        content=body.content,
        mode=body.mode,
        source_client=body.source_client or p.principal,
    )
    return JSONResponse(status_code=201 if res["created"] else 200, content=res)


# ---- Layer 2: Episodes & Semantic Facts ----


@router.get("/episodes")
async def list_episodes(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    month: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.list_episodes, month=month, tag=tag, limit=limit, offset=offset
    )


@router.get("/episodes/{episode_id}")
async def get_episode(
    request: Request,
    episode_id: str,
    _p: Principal = Depends(require_owner_zone),
    include_events: bool = Query(default=False),
) -> dict[str, Any]:
    ep = await asyncio.to_thread(
        _svc(request).owner.get_episode, episode_id, include_events=include_events
    )
    if ep is None:
        raise ApiError(404, "episode_not_found", f"Episode '{episode_id}' not found.")
    return ep


@router.get("/events/{event_id}/conversation")
async def conversation_turns(
    event_id: str,
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    before: int = Query(2, ge=0, le=10),
    after: int = Query(2, ge=0, le=10),
    time_start: float | None = None,
    time_end: float | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        read_turn_window,
        _svc(request).owner,
        event_id,
        before=before,
        after=after,
        time_start=time_start,
        time_end=time_end,
    )


@router.post("/events/{event_id}/conversation-review")
async def conversation_review(
    event_id: str, request: Request, _p: Principal = Depends(require_owner_zone)
) -> dict[str, Any]:
    return await _svc(request).archiver.request_review(event_id)


@router.post("/episodes/archive-now")
async def archive_now(
    request: Request,
    body: ArchiveNowRequest | None = None,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    return await svc.archiver.process_once(
        force=bool(body.force) if body else False,
        extractor=svc.fact_extractor,
        summarize_batch=True,
    )


@router.post("/facts")
async def record_fact(
    request: Request,
    body: FactRecordRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    emb: bytes | None = None
    entities, origins = svc.owner.entity_resolver.direct(body.topic, body.text, body.entities)
    explicit = embedding_labels(entities, origins)
    body_text = " ".join(p for p in (body.text, " ".join(body.tags), " ".join(explicit)) if p)
    doc_text = build_titled_doc_text(svc.s.embedding_model, body.topic, body_text, max_chars=12000)
    if svc.embedder is not None and doc_text.strip():
        emb = await svc.embedder.embed_one(doc_text, task_type="RETRIEVAL_DOCUMENT")
    return await asyncio.to_thread(
        svc.owner.record_fact,
        source=body.source,
        topic=body.topic,
        text=body.text,
        category=body.category,
        tags=body.tags,
        entities=entities,
        entity_origins=origins,
        links=[lk.model_dump() for lk in body.links],
        evidence_event_ids=body.evidence_event_ids,
        valid_from=body.valid_from,
        valid_until=body.valid_until,
        supersedes_topic=body.supersedes_topic,
        supersede_id=body.supersede_id,
        dedupe_key=body.dedupe_key,
        embedding=emb,
        now=body.now,
    )


@router.get("/facts")
async def list_facts(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    include_superseded: bool = Query(default=False),
    category: str | None = Query(default=None),
    entity: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.list_facts,
        include_superseded=include_superseded,
        category=category,
        entity=entity,
        limit=limit,
        offset=offset,
    )


def _get_candidate_for_embed(owner: Any, candidate_id: str) -> dict[str, Any] | None:
    getter = getattr(owner, "get_fact_candidate", None) or getattr(
        owner, "get_fact_candidate_raw_for_embed", None
    )
    return getter(candidate_id) if callable(getter) else None


def _candidate_embed_text(svc: Any, cand: dict[str, Any] | None) -> str | None:
    if not cand or cand.get("has_semantic_vector") or cand.get("vector_kind") == "semantic":
        return None
    if cand.get("status") == "approved" and cand.get("promoted_fact_id"):
        return None
    topic = str(cand.get("topic") or "").strip()
    text = str(cand.get("text") or "").strip()
    tags = [str(t) for t in (cand.get("tags") or []) if str(t).strip()]
    raw_entities = [str(e) for e in (cand.get("entities") or []) if str(e).strip()]
    resolver = getattr(svc.owner, "entity_resolver", None)
    if resolver is not None and (topic or text):
        entities, origins = resolver.direct(topic, text, raw_entities)
        explicit = embedding_labels(entities, origins)
    else:
        explicit = raw_entities
    body_text = " ".join(p for p in (text, " ".join(tags), " ".join(explicit)) if p)
    model = getattr(getattr(svc, "s", None), "embedding_model", "") or getattr(
        getattr(svc.owner, "s", None), "embedding_model", ""
    )
    doc_text = build_titled_doc_text(model, topic, body_text, max_chars=12000)
    return doc_text or None


@router.get("/entities/{entity}/timeline")
async def get_entity_timeline(
    request: Request,
    entity: str,
    _p: Principal = Depends(require_owner_zone),
    include_evidence: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=300),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.get_entity_timeline,
        entity,
        include_evidence=include_evidence,
        limit=limit,
    )


@router.get("/facts/candidates")
async def list_fact_candidates(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    status: str = Query(default="pending", max_length=32),
    category: str | None = Query(default=None, max_length=64),
    batch_id: str | None = Query(default=None, max_length=128),
    q: str | None = Query(default=None, max_length=300),
    include_evidence: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _svc(request).owner.list_fact_candidates,
        status=status,
        category=category,
        batch_id=batch_id,
        q=q,
        include_evidence=include_evidence,
        limit=limit,
        offset=offset,
    )


@router.post("/facts/candidates/import")
async def import_fact_candidates(
    request: Request,
    body: CandidateFactImportRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    prepared: list[dict[str, Any]] = []
    for item in body.items:
        d = item.model_dump(exclude_none=True)
        emb_b64 = d.pop("embedding_b64", None)
        if emb_b64 and "embedding" not in d:
            vec = decode_b64_vector(emb_b64)
            if vec is not None:
                d["embedding"] = vec
        prepared.append(d)
    return await asyncio.to_thread(
        svc.owner.import_fact_candidates, prepared, batch_id=body.batch_id
    )


@router.post("/facts/candidates/batch-decide")
async def batch_decide_fact_candidates(
    request: Request,
    body: CandidateFactBatchDecideRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    embeddings_by_id: dict[str, bytes] = {}
    if body.action == "approve" and svc.embedder is not None:
        to_embed: list[tuple[str, str]] = []
        seen_cids: set[str] = set()
        for cid in body.candidate_ids:
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            cand = await asyncio.to_thread(_get_candidate_for_embed, svc.owner, cid)
            doc_text = _candidate_embed_text(svc, cand)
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
    res = await asyncio.to_thread(
        svc.owner.batch_decide_fact_candidates,
        body.candidate_ids,
        action=body.action,
        embeddings_by_id=embeddings_by_id or None,
    )
    svc.retriever.invalidate()
    return res


@router.post("/facts/candidates/{candidate_id}/decide")
async def decide_fact_candidate(
    request: Request,
    candidate_id: str,
    body: CandidateFactDecideRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    emb: bytes | None = None
    if body.action == "approve" and svc.embedder is not None:
        cand = await asyncio.to_thread(_get_candidate_for_embed, svc.owner, candidate_id)
        doc_text = _candidate_embed_text(svc, cand)
        if doc_text:
            try:
                emb = await svc.embedder.embed_one(doc_text, task_type="RETRIEVAL_DOCUMENT")
            except Exception:
                emb = None
    res = await asyncio.to_thread(
        svc.owner.decide_fact_candidate,
        candidate_id,
        action=body.action,
        embedding=emb,
        supersede_id=body.supersede_id,
    )
    svc.retriever.invalidate()
    return res


@router.get("/facts/{fact_id}")
async def get_fact(
    request: Request,
    fact_id: str,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    fact = await asyncio.to_thread(_svc(request).owner.get_fact, fact_id)
    if fact is None:
        raise ApiError(404, "fact_not_found", f"Fact '{fact_id}' not found.")
    return fact


# ---- Layer 3: Hybrid Recall & Resonance ----


@router.post("/recall")
async def recall(
    request: Request,
    body: RecallRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    limit = body.limit if body.limit is not None else (body.top_k if body.top_k is not None else 8)
    qvec = decode_b64_vector(body.query_vector_b64)
    return await svc.retriever.recall(
        body.query,
        limit=limit,
        layers=body.layers,
        source_clients=body.source_clients,
        time_start=body.time_range.start if body.time_range else None,
        time_end=body.time_range.end if body.time_range else None,
        include_superseded=body.include_superseded,
        expand_hops=body.expand_hops,
        include_raw_evidence=body.include_raw_evidence,
        adaptive_events_fallback=body.adaptive_events_fallback,
        query_vector=qvec,
        now=body.now,
    )


@router.post("/resonance/probe")
async def resonance_probe(
    request: Request,
    body: ResonanceProbeRequest,
    _p: Principal = Depends(require_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    qvec = decode_b64_vector(body.query_vector_b64)
    items = await svc.retriever.probe_resonance(
        body.query_text,
        query_vector=qvec,
        limit=body.limit,
        min_score=body.min_score,
        now=body.now,
    )
    return {"items": items}


# ---- Mac Thin-Client Hot Cache Sync ----


@router.get("/sync/hot-cache")
async def sync_hot_cache(
    request: Request,
    _p: Principal = Depends(require_owner_zone),
    since_cursor: int | None = Query(default=None, ge=0),
    recent_limit: int = Query(default=50, ge=1, le=100),
    episodes_days: int = Query(default=90, ge=1, le=365),
) -> dict[str, Any]:
    svc = _svc(request)

    def _build_hot_cache() -> dict[str, Any]:
        now = time.time()
        stats = svc.owner.stats(now=now)
        cur = stats["cursor"]
        unchanged = since_cursor is not None and int(since_cursor) == cur
        if unchanged:
            return {
                "cursor": cur,
                "generated_at": datetime.fromtimestamp(now, UTC).isoformat().replace("+00:00", "Z"),
                "full_snapshot": False,
                "notebook_evergreen_md": None,
                "notebook_entries": [],
                "notes_docs": [],
                "recent_events": [],
                "recent_episodes": [],
                "recent_facts": [],
                "resonance_hints": [],
                "server_stats": {
                    "events_total": stats["events_total"],
                    "events_active": stats["events_active"],
                    "episodes_count": stats["episodes_count"],
                    "facts_active": stats["active_entries"],
                },
            }

        recent_events = list(
            reversed(
                svc.owner.list_events(archive_state="active", limit=recent_limit, order="desc")[
                    "items"
                ]
            )
        )
        if svc.agy is not None:
            recent_events = [svc.agy.view.annotate(ev) for ev in recent_events]
        since_ts = now - int(episodes_days) * 86400.0
        recent_episodes = (
            svc.owner.list_episodes(since_ts=since_ts, limit=60)["items"]
            if svc.s.episodes_enabled
            else []
        )
        recent_facts = svc.owner.list_facts(include_superseded=False, limit=50)["items"]
        resonance_hints = svc.owner.list_owner_shares(status="pending", limit=10, now=now)
        return {
            "cursor": cur,
            "generated_at": datetime.fromtimestamp(now, UTC).isoformat().replace("+00:00", "Z"),
            "full_snapshot": True,
            "notebook_evergreen_md": svc.owner.render_notebook_markdown(include_index=False),
            "notebook_entries": svc.owner.list_notebook_entries(),
            "notes_docs": svc.owner.list_note_docs(),
            "recent_events": recent_events,
            "recent_episodes": recent_episodes,
            "recent_facts": recent_facts,
            "resonance_hints": resonance_hints,
            "server_stats": {
                "events_total": stats["events_total"],
                "events_active": stats["events_active"],
                "episodes_count": stats["episodes_count"],
                "facts_active": stats["active_entries"],
            },
        }

    return await asyncio.to_thread(_build_hot_cache)
