"""Independent Self memory REST routes (`/v1/self/*`).

Security invariants:
- Strictly `403` for `session`, `world`, and `workspace` tokens (`require_self_or_owner_zone`).
- `include_all_domains=True` is ONLY honored when `p.zone in {"owner", "admin"}`;
  `zone="self"` tokens are forcibly clamped to `include_all_domains=False` + `caller_domain`.
- Embeddings strictly pass `use_owner_cache=False` (NEVER touches Zone 2 `owner.sqlite3`).
- Outbound public projection runs Fail-Closed `scrub_public_projection` BEFORE embedding
  or writing to Zone 0 `world.sqlite3` `public_experiences`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from ..auth import Principal, require_self_or_owner_zone, sanitize_text
from ..pipeline.embedder import build_titled_doc_text
from ..storage.fact_index_core import scrub_public_projection
from ..storage.self_store import build_self_embed_text
from ..vault import decode_b64_vector
from .schemas import SelfExperienceRecordRequest, SelfRecallRequest

router = APIRouter(prefix="/v1/self", tags=["zone-self"])


def _svc(request: Request) -> Any:
    return request.app.state.service


@router.post("/experiences")
async def record_self_experience(
    request: Request,
    body: SelfExperienceRecordRequest,
    _p: Principal = Depends(require_self_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    secrets = svc.s.configured_secrets()

    emb = decode_b64_vector(body.embedding_b64)
    if emb is None and svc.embedder is not None:
        redacted_topic = sanitize_text(body.topic, secrets, max_chars=120)
        redacted_text = sanitize_text(body.text, secrets, max_chars=2000)
        redacted_tags = [
            t for raw in body.tags[:16] if (t := sanitize_text(str(raw), secrets, max_chars=32))
        ]
        redacted_ents = [
            e for raw in body.entities[:24] if (e := sanitize_text(str(raw), secrets, max_chars=48))
        ]
        doc_text = build_self_embed_text(
            svc.s.embedding_model,
            topic=redacted_topic,
            text=redacted_text,
            tags=redacted_tags,
            entities=redacted_ents,
        )
        if doc_text.strip():
            emb = await svc.embedder.embed_one(
                doc_text,
                task_type="RETRIEVAL_DOCUMENT",
                use_owner_cache=False,
            )

    res = await asyncio.to_thread(
        svc.self_store.record_experience,
        source=body.source,
        event_type=body.event_type,
        domain_scope=body.domain_scope,
        visibility_tier=body.visibility_tier,
        topic=body.topic,
        text=body.text,
        raw_summary=body.raw_summary,
        category=body.category,
        tags=body.tags,
        entities=body.entities,
        participants=body.participants,
        chat_highlights=body.chat_highlights,
        tainted_by_owner=body.tainted_by_owner,
        lineage_id=body.lineage_id,
        dedupe_key=body.dedupe_key,
        supersedes_topic=body.supersedes_topic,
        valid_from=body.valid_from,
        valid_until=body.valid_until,
        embedding=emb,
        now=body.now,
    )

    public_projected = False
    public_experience_id: str | None = None
    public_reject_reason: str | None = None

    if body.project_to_public:
        if body.tainted_by_owner or res.get("tainted_by_owner"):
            public_reject_reason = "tainted_by_owner"
        elif body.public_summary is not None:
            clean_pub, pre_rej = scrub_public_projection(
                body.public_summary,
                forbidden_names=body.participants,
                tainted_by_owner=bool(body.tainted_by_owner or res.get("tainted_by_owner")),
                secrets=secrets,
                max_chars=360,
            )
            if clean_pub is None:
                public_reject_reason = pre_rej
            else:
                clean_pub_topic, topic_rej = scrub_public_projection(
                    body.topic,
                    forbidden_names=body.participants,
                    tainted_by_owner=bool(body.tainted_by_owner or res.get("tainted_by_owner")),
                    secrets=secrets,
                    max_chars=120,
                )
                if clean_pub_topic is None:
                    public_reject_reason = topic_rej
                else:
                    pub_emb = decode_b64_vector(body.public_embedding_b64)
                    if pub_emb is None and svc.embedder is not None:
                        pub_doc = build_titled_doc_text(
                            svc.s.embedding_model,
                            clean_pub_topic,
                            clean_pub,
                            max_chars=4000,
                        )
                        if pub_doc.strip():
                            pub_emb = await svc.embedder.embed_one(
                                pub_doc,
                                task_type="RETRIEVAL_DOCUMENT",
                                use_owner_cache=False,
                            )
                    pub_res = await asyncio.to_thread(
                        svc.world.upsert_public_experience,
                        source=body.source,
                        topic=body.topic,
                        summary=body.public_summary,
                        tags=body.tags,
                        lineage_id=res["lineage_id"],
                        dedupe_key=body.dedupe_key,
                        forbidden_names=body.participants,
                        tainted_by_owner=bool(body.tainted_by_owner or res.get("tainted_by_owner")),
                        embedding=pub_emb,
                        now=body.now,
                    )
                    public_projected = bool(pub_res.get("recorded"))
                    public_experience_id = pub_res.get("id")
                    public_reject_reason = pub_res.get("reject_reason")

    return {
        "event_id": res["event_id"],
        "fact_id": res["fact_id"],
        "lineage_id": res["lineage_id"],
        "effective_tier": res["effective_tier"],
        "domain_scope": res["domain_scope"],
        "public_projected": public_projected,
        "public_experience_id": public_experience_id,
        "public_reject_reason": public_reject_reason,
    }


@router.post("/recall")
async def recall_self_experiences(
    request: Request,
    body: SelfRecallRequest,
    p: Principal = Depends(require_self_or_owner_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    # HARD DOMAIN GUARD: zone="self" can NEVER bypass caller_domain isolation.
    effective_all = bool(body.include_all_domains and p.zone in {"owner", "admin"})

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
        svc.self_store.recall,
        query=body.query,
        caller_domain=body.caller_domain,
        include_all_domains=effective_all,
        categories=body.categories,
        sources=body.sources,
        limit=body.limit,
        query_vector=qvec,
        include_superseded=body.include_superseded,
        now=body.now,
    )
    return {"items": items}


@router.get("/facts")
async def list_self_facts(
    request: Request,
    p: Principal = Depends(require_self_or_owner_zone),
    caller_domain: str = Query(default="", max_length=128),
    include_all_domains: bool = Query(default=False),
    visibility_tier: str | None = Query(default=None, max_length=32),
    domain_scope: str | None = Query(default=None, max_length=128),
    source: str | None = Query(default=None, max_length=64),
    category: str | None = Query(default=None, max_length=32),
    include_superseded: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    effective_all = bool(include_all_domains and p.zone in {"owner", "admin"})
    return await asyncio.to_thread(
        _svc(request).self_store.list_facts,
        caller_domain=caller_domain,
        include_all_domains=effective_all,
        visibility_tier=visibility_tier,
        domain_scope=domain_scope,
        source=source,
        category=category,
        include_superseded=include_superseded,
        limit=limit,
        offset=offset,
    )


@router.get("/status")
async def self_status(
    request: Request,
    _p: Principal = Depends(require_self_or_owner_zone),
) -> dict[str, Any]:
    stats = await asyncio.to_thread(_svc(request).self_store.stats)
    return {"status": "ok", "zone": "self", **stats}
