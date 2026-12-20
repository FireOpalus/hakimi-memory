"""Zone 0 Public World REST routes (`/v1/world/*`) with strict Zone 2 owner_private split."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from ..auth import (
    ApiError,
    Principal,
    require_world_experience_read_zone,
    require_world_or_owner_zone,
    require_world_write_zone,
    sanitize_text,
)
from ..storage.world_store import WorldStore
from ..vault import decode_b64_vector
from .schemas import (
    EngagementUpdateRequest,
    LedgerConsumeRequest,
    LedgerPostRequest,
    PendingShareCreateRequest,
    PendingSharePatchRequest,
    PublicExperienceRecallRequest,
    PublicInteractionRequest,
    WorldEventCreateRequest,
)

router = APIRouter(prefix="/v1/world", tags=["zone0-world"])


def _svc(request: Request) -> Any:
    return request.app.state.service


def _assert_owner_private_allowed(p: Principal) -> None:
    if p.zone not in {"owner", "admin"}:
        raise ApiError(
            403,
            "owner_private_forbidden",
            f"Token zone '{p.zone}' cannot access owner_private or is_owner=true resources.",
        )


def _assert_world_group_allowed(p: Principal) -> None:
    if p.zone not in {"world", "admin"}:
        raise ApiError(
            403,
            "zone_forbidden",
            f"Token zone '{p.zone}' is not permitted on Zone 0 group share/engagement resources.",
        )


# ---- Event Ledger ----


@router.post("/ledger")
async def post_ledger(
    request: Request,
    body: LedgerPostRequest,
    p: Principal = Depends(require_world_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    if p.zone in {"owner", "admin"} and "visibility" not in body.model_fields_set:
        raise ApiError(
            422, "validation_error", "Owner and admin ledger writes require explicit visibility."
        )
    if body.visibility == "owner_private":
        _assert_owner_private_allowed(p)
        return svc.owner.post_owner_ledger(
            source_module=body.source_module,
            target_module=body.target_module,
            event_type=body.event_type,
            summary=body.summary,
            payload=body.payload,
            dedupe_key=body.dedupe_key,
            due_at=body.due_at,
            ttl_seconds=body.ttl_seconds,
            now=body.now,
        )
    return svc.world.post_ledger(
        source_module=body.source_module,
        target_module=body.target_module,
        event_type=body.event_type,
        summary=body.summary,
        payload=body.payload,
        dedupe_key=body.dedupe_key,
        due_at=body.due_at,
        ttl_seconds=body.ttl_seconds,
        now=body.now,
    )


@router.get("/ledger")
async def read_ledger(
    request: Request,
    p: Principal = Depends(require_world_or_owner_zone),
    source_module: str | None = Query(default=None),
    target_module: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    include_owner_private: bool = Query(default=False),
    only_due: bool = Query(default=False),
    include_settled: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=50),
    now: float | None = Query(default=None),
) -> dict[str, Any]:
    svc = _svc(request)
    ts = float(time.time() if now is None else now)
    if include_owner_private:
        _assert_owner_private_allowed(p)
    # Fetch full matching set before slicing to `limit` so pending_count/due_count/due_digest
    # remain accurate even when callers pass `limit=1` (e.g. status_counts).
    all_items = svc.world.read_ledger(
        source_module=source_module,
        target_module=target_module,
        event_type=event_type,
        only_due=only_due,
        include_settled=include_settled,
        limit=200,
        now=ts,
    )
    if include_owner_private:
        owner_items = svc.owner.read_owner_ledger(
            source_module=source_module,
            target_module=target_module,
            event_type=event_type,
            only_due=only_due,
            include_settled=include_settled,
            limit=200,
            now=ts,
        )
        all_items = sorted(
            [*all_items, *owner_items],
            key=lambda x: (
                0 if x["status"] == "pending" and x["expires_at"] > ts else 1,
                0 if x["due_at"] <= ts else 1,
                x["due_at"],
                x["created_at"],
            ),
        )

    pending_cnt, due_cnt, due_digest, next_upcoming = WorldStore.compute_due_digest(all_items, ts)
    return {
        "items": all_items[:limit],
        "pending_count": pending_cnt,
        "due_count": due_cnt,
        "due_digest": due_digest,
        "next_upcoming": next_upcoming,
    }


@router.post("/ledger/{id_or_key}/consume")
async def consume_ledger(
    request: Request,
    id_or_key: str,
    body: LedgerConsumeRequest,
    p: Principal = Depends(require_world_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    allowed = set(body.allowed_sources) if body.allowed_sources is not None else None
    if body.allow_owner_private:
        _assert_owner_private_allowed(p)
    consumed = svc.world.consume_ledger(
        id_or_key,
        consumer=body.consumer,
        allowed_sources=allowed,
        now=body.now,
    )
    if not consumed and body.allow_owner_private:
        consumed = svc.owner.consume_owner_ledger(
            id_or_key,
            consumer=body.consumer,
            allowed_sources=allowed,
            now=body.now,
        )
    return {"consumed": consumed}


# ---- Public Interactions ----


@router.post("/public-interactions")
async def post_public_interaction(
    request: Request,
    body: PublicInteractionRequest,
    _p: Principal = Depends(require_world_write_zone),
) -> dict[str, Any]:
    recorded = _svc(request).world.record_public_interaction(
        reply_id=body.reply_id,
        scope=body.scope,
        expected_epoch=body.expected_epoch,
        group_name=body.group_name,
        platform=body.platform,
        bot_id=body.bot_id,
        speakers=body.speakers,
        bot_reply=body.bot_reply,
        message=body.message,
        created_at=body.created_at,
    )
    return {"recorded": recorded}


@router.get("/public-interactions")
async def get_public_interactions(
    request: Request,
    _p: Principal = Depends(require_world_or_owner_zone),
    platform: str | None = Query(default=None),
    bot_id: str | None = Query(default=None),
    limit: int = Query(default=15, ge=1, le=100),
    max_age_seconds: float = Query(default=43200.0, ge=60.0),
) -> dict[str, Any]:
    items = _svc(request).world.list_public_interactions(
        platform=platform,
        bot_id=bot_id,
        limit=limit,
        max_age_seconds=max_age_seconds,
    )
    return {"items": items}


@router.delete("/public-interactions/{scope}")
async def clear_public_interactions(
    request: Request,
    scope: str,
    _p: Principal = Depends(require_world_write_zone),
    epoch: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    eff_epoch = epoch
    if eff_epoch is None:
        try:
            body = await request.json()
            if isinstance(body, dict) and "epoch" in body:
                eff_epoch = int(body["epoch"])
        except Exception:
            pass
    if eff_epoch is None or eff_epoch < 0:
        raise ApiError(422, "validation_error", "Query parameter ?epoch=<int> is required.")
    _svc(request).world.clear_public_group(scope, epoch=eff_epoch)
    return {"cleared": True, "scope": scope, "epoch": eff_epoch}


# ---- Pending Shares & Engagement ----


@router.post("/pending-shares")
async def post_pending_share(
    request: Request,
    body: PendingShareCreateRequest,
    p: Principal = Depends(require_world_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    share_payload = {
        **body.payload,
        "source": body.source,
        "event_type": body.event_type,
        "title": body.title,
        "summary": body.summary,
        "matched_memories": body.matched_memories,
    }
    if body.is_owner:
        _assert_owner_private_allowed(p)
        return svc.owner.upsert_owner_share(
            share_id=body.id,
            dedupe_key=body.dedupe_key,
            target_scope=body.target_scope,
            score=body.score,
            novelty=body.novelty,
            expires_at=body.expires_at,
            topic_key=body.topic_key,
            source_event_id=body.source_event_id,
            payload=share_payload,
            created_at=body.created_at,
        )
    _assert_world_group_allowed(p)
    return svc.world.upsert_group_share(
        share_id=body.id,
        dedupe_key=body.dedupe_key,
        target_scope=body.target_scope,
        score=body.score,
        novelty=body.novelty,
        expires_at=body.expires_at,
        topic_key=body.topic_key,
        source_event_id=body.source_event_id,
        payload=share_payload,
        created_at=body.created_at,
    )


@router.get("/pending-shares")
async def get_pending_shares(
    request: Request,
    p: Principal = Depends(require_world_or_owner_zone),
    target_scope: str | None = Query(default=None),
    is_owner: bool = Query(default=False),
    status: str = Query(default="pending"),
    source_event_ids: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    now: float | None = Query(default=None),
) -> dict[str, Any]:
    svc = _svc(request)
    se_ids = (
        [x.strip() for x in source_event_ids.split(",") if x.strip()] if source_event_ids else None
    )
    if is_owner:
        _assert_owner_private_allowed(p)
        items = svc.owner.list_owner_shares(
            target_scope=target_scope,
            status=status,
            source_event_ids=se_ids,
            limit=limit,
            now=now,
        )
        return {"items": items}
    _assert_world_group_allowed(p)
    items = svc.world.list_group_shares(
        target_scope=target_scope,
        status=status,
        source_event_ids=se_ids,
        limit=limit,
        now=now,
    )
    return {"items": items}


@router.patch("/pending-shares/{share_id}")
async def patch_pending_share(
    request: Request,
    share_id: str,
    body: PendingSharePatchRequest,
    p: Principal = Depends(require_world_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    if body.is_owner:
        _assert_owner_private_allowed(p)
        ok = svc.owner.update_owner_share_status(
            share_id, status=body.status, delivered_at=body.delivered_at
        )
        return {"updated": ok, "id": share_id, "status": body.status}
    _assert_world_group_allowed(p)
    ok = svc.world.update_group_share_status(
        share_id, status=body.status, delivered_at=body.delivered_at
    )
    return {"updated": ok, "id": share_id, "status": body.status}


@router.get("/engagement/{target_scope}")
async def get_engagement(
    request: Request,
    target_scope: str,
    p: Principal = Depends(require_world_or_owner_zone),
    is_owner: bool = Query(default=False),
) -> dict[str, Any]:
    svc = _svc(request)
    if is_owner:
        _assert_owner_private_allowed(p)
        return svc.owner.get_owner_engagement(target_scope)
    _assert_world_group_allowed(p)
    return svc.world.get_group_engagement(target_scope)


@router.post("/engagement/{target_scope}")
async def update_engagement(
    request: Request,
    target_scope: str,
    body: EngagementUpdateRequest,
    p: Principal = Depends(require_world_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    if body.is_owner:
        _assert_owner_private_allowed(p)
        return svc.owner.update_owner_engagement(
            target_scope, action=body.action, boost_step=body.boost_step, now=body.now
        )
    _assert_world_group_allowed(p)
    return svc.world.update_group_engagement(
        target_scope, action=body.action, boost_step=body.boost_step, now=body.now
    )


# ---- Public World Events ----


@router.post("/events")
async def post_world_event(
    request: Request,
    body: WorldEventCreateRequest,
    _p: Principal = Depends(require_world_or_owner_zone),
) -> dict[str, Any]:
    return _svc(request).world.record_world_event(
        source=body.source,
        event_type=body.event_type,
        topic=body.topic,
        summary=body.summary,
        tags=body.tags,
        entities=body.entities,
        metadata=body.metadata,
        dedupe_key=body.dedupe_key,
        ttl_seconds=body.ttl_seconds,
        now=body.now,
    )


@router.get("/events")
async def list_world_events(
    request: Request,
    _p: Principal = Depends(require_world_or_owner_zone),
    source: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    since: float | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    items = _svc(request).world.list_world_events(
        source=source,
        event_type=event_type,
        since=since,
        limit=limit,
    )
    return {"items": items}


# ---- Long-Term Public Experiences (Read-Only Recall & Listing) ----


@router.post("/experiences/recall")
async def recall_public_experiences(
    request: Request,
    body: PublicExperienceRecallRequest,
    _p: Principal = Depends(require_world_experience_read_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    qvec = decode_b64_vector(body.query_vector_b64)
    if qvec is None and body.query.strip() and svc.embedder is not None:
        clean_q = sanitize_text(body.query, svc.s.configured_secrets(), max_chars=2000)
        if clean_q:
            qvec = await svc.embedder.embed_one(
                clean_q,
                task_type="RETRIEVAL_QUERY",
                use_owner_cache=False,
            )
    items = await asyncio.to_thread(
        svc.world.recall_public_experiences,
        query=body.query,
        sources=body.sources,
        limit=body.limit,
        query_vector=qvec,
        now=body.now,
    )
    return {"items": items}


@router.get("/experiences")
async def list_public_experiences(
    request: Request,
    _p: Principal = Depends(require_world_experience_read_zone),
    source: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    items = await asyncio.to_thread(
        _svc(request).world.list_public_experiences,
        limit=limit,
        source=source,
    )
    return {"items": items}
