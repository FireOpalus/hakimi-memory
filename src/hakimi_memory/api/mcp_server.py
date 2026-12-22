"""Native Stateless Streamable HTTP MCP Server (`/mcp`, JSON-RPC 2.0, Zone 2 owner|admin only)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from .. import __version__
from ..auth import Principal, require_owner_zone
from ..entities import embedding_labels
from ..pipeline.embedder import build_titled_doc_text
from ..storage.conversations import read_turn_window

router = APIRouter(tags=["mcp"])

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_recall",
        "description": (
            "4-way hybrid semantic + lexical (FTS5 CJK) + 1-hop entity graph "
            "+ recency recall across Zone 2 Owner memory. For original words use layers "
            '["events"]. conversation_context contains neighboring excerpts, not citations. '
            "Fetch exact turns by ID with memory_get_evidence."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language or keyword search query",
                },
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                "time_range": {
                    "type": "object",
                    "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
                },
                "source_clients": {"type": "array", "items": {"type": "string"}},
                "layers": {"type": "array", "items": {"type": "string"}},
                "include_evidence": {"type": "boolean", "default": False},
                "expand_hops": {"type": "integer", "minimum": 0, "maximum": 1, "default": 1},
                "adaptive_events_fallback": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "memory_read_conversation",
        "description": (
            "Read full, unmodified owner turns around a recalled event, in order. Stops "
            "at ambiguous links. No model call. To continue forward, pass next_event_id as "
            "event_id with before=0 and preserve any time_range used in recall."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["event_id"],
            "properties": {
                "event_id": {"type": "string", "minLength": 1},
                "before": {"type": "integer", "minimum": 0, "maximum": 10, "default": 2},
                "after": {"type": "integer", "minimum": 0, "maximum": 10, "default": 2},
                "time_range": {
                    "type": "object",
                    "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
                },
            },
        },
    },
    {
        "name": "memory_review_conversation",
        "description": (
            "Only on explicit request for a whole conversation review, generate a cited "
            "summary from all turns sharing the given event's private session. Calls the "
            "configured owner model. Does not save a summary or change facts. If status is "
            "processing, retry with the same event_id after poll_after_seconds."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["event_id"],
            "properties": {"event_id": {"type": "string", "minLength": 1}},
        },
    },
    {
        "name": "memory_get_evidence",
        "description": (
            "Fetch immutable original dialogue turns using their evidence IDs. "
            "Legacy archive_* IDs resolve only if the old summary still exists."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["ids"],
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 32,
                },
                "include_amendments": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "memory_add_note",
        "description": (
            "Add an evergreen memo to notebook (pinned_contract|manual_memo|preference) "
            "or a categorized /notes document (note_doc)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["section", "content"],
            "properties": {
                "section": {
                    "type": "string",
                    "enum": ["pinned_contract", "manual_memo", "preference", "note_doc"],
                },
                "content": {"type": "string"},
                "title": {"type": "string", "default": ""},
                "tags": {"type": "array", "items": {"type": "string"}},
                "slug": {"type": "string", "description": "Required when section='note_doc'"},
            },
        },
    },
    {
        "name": "memory_record_experience",
        "description": (
            "Record a cross-client milestone, research finding, or experience into "
            "Zone 2 semantic facts (owner_private) or Zone 0 world events (public)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["summary"],
            "properties": {
                "summary": {"type": "string"},
                "topic": {"type": "string", "default": ""},
                "entities": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "source": {"type": "string", "default": "hermes"},
                "visibility": {
                    "type": "string",
                    "enum": ["owner_private", "public"],
                    "default": "owner_private",
                },
                "dedupe_key": {"type": "string"},
                "evidence_event_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 64,
                    "description": (
                        "Optional Layer 0 event IDs supporting this experience "
                        "(used when visibility='owner_private')."
                    ),
                },
            },
        },
    },
    {
        "name": "memory_list_recent",
        "description": (
            "List chronological cross-client recent dialogue events with source badges "
            "([AGY]/[AGY-Cloud]/[QQ]/[TG]/[Voice]/[Hermes])."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "source_filter": {"type": "string"},
                "archive_state": {
                    "type": "string",
                    "enum": ["active", "summarized", "archived", "all"],
                    "default": "active",
                },
            },
        },
    },
    {
        "name": "memory_status",
        "description": (
            "Return unified memory hub health, counts, vector coverage, "
            "fact extraction progress, and per-client last activity."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_amend_event",
        "description": (
            "Attach a non-destructive annotation to an immutable Layer 0 event "
            "without modifying its original text."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["event_id", "content"],
            "properties": {
                "event_id": {"type": "string"},
                "content": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["note", "correction", "tag_override", "retraction_note"],
                    "default": "note",
                },
            },
        },
    },
    {
        "name": "memory_latest_focus",
        "description": (
            "Return distinct active conversation threads across clients ordered by "
            "latest turn timestamp, preventing a single noisy session from drowning "
            "out other recent threads."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit_threads": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 4,
                },
                "turns_per_thread": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 2,
                },
                "source_clients": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
        },
    },
    {
        "name": "memory_entity_timeline",
        "description": (
            "Trace the chronological bi-temporal evolution timeline and supersession "
            "chains of semantic facts for an entity or alias."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["entity"],
            "properties": {
                "entity": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Entity name or alias to inspect",
                },
                "include_evidence": {"type": "boolean", "default": False},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 300,
                    "default": 50,
                },
            },
        },
    },
    {
        "name": "memory_search_knowledge",
        "description": (
            "Hybrid CJK FTS5 + 768d multimodal semantic RRF search across Zone K isolated "
            "Knowledge Vault (auto-distilled cards, academic PDFs, LaTeX/BibTeX, figures, notes)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language, formula, or keyword search query",
                },
                "top_k": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
                "origin": {
                    "type": "string",
                    "enum": ["auto_distilled", "imported_file", "manual_note"],
                },
                "category": {
                    "type": "string",
                    "enum": [
                        "thesis",
                        "research",
                        "engineering_pitfall",
                        "architecture",
                        "concept",
                        "idea",
                    ],
                },
                "modality": {
                    "type": "string",
                    "enum": ["markdown", "pdf", "latex", "image", "code"],
                },
                "tag": {"type": "string"},
            },
        },
    },
    {
        "name": "memory_save_knowledge",
        "description": (
            "Save a curated durable knowledge card (Markdown, LaTeX, or code) into the isolated "
            "Zone K Knowledge Vault (`knowledge.sqlite3`). Never pollutes SessionStart context."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["title", "content"],
            "properties": {
                "title": {"type": "string", "minLength": 1},
                "content": {"type": "string", "minLength": 1},
                "summary": {"type": "string", "default": ""},
                "category": {
                    "type": "string",
                    "enum": [
                        "thesis",
                        "research",
                        "engineering_pitfall",
                        "architecture",
                        "concept",
                        "idea",
                    ],
                    "default": "concept",
                },
                "modality": {
                    "type": "string",
                    "enum": ["markdown", "latex", "code"],
                    "default": "markdown",
                },
                "tags": {"type": "array", "items": {"type": "string"}},
                "entities": {"type": "array", "items": {"type": "string"}},
                "source_uri": {"type": "string", "default": ""},
                "formula_latex": {"type": "string", "default": ""},
                "pinned": {"type": "boolean", "default": False},
            },
        },
    },
]


def _rpc_ok(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"jsonrpc": "2.0", "id": req_id, "result": result},
        media_type="application/json",
    )


def _rpc_err(req_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        media_type="application/json",
    )


async def _dispatch_tool(
    svc: Any, principal: Principal, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    if name == "memory_recall":
        query = str(args.get("query") or "")
        tr = args.get("time_range") if isinstance(args.get("time_range"), dict) else {}
        raw_fb = args.get("adaptive_events_fallback")
        return await svc.retriever.recall(
            query,
            limit=int(args.get("top_k", 8)),
            layers=args.get("layers"),
            source_clients=args.get("source_clients"),
            time_start=tr.get("start"),
            time_end=tr.get("end"),
            include_raw_evidence=bool(args.get("include_evidence", False)),
            expand_hops=int(args.get("expand_hops", 1)),
            adaptive_events_fallback=True if raw_fb is None else bool(raw_fb),
        )

    if name == "memory_read_conversation":
        tr = args.get("time_range") if isinstance(args.get("time_range"), dict) else {}
        return await asyncio.to_thread(
            read_turn_window,
            svc.owner,
            str(args.get("event_id") or "").strip(),
            before=args.get("before", 2),
            after=args.get("after", 2),
            time_start=tr.get("start"),
            time_end=tr.get("end"),
        )
    if name == "memory_review_conversation":
        return await svc.archiver.request_review(str(args.get("event_id") or "").strip())

    if name == "memory_get_evidence":
        ids = args.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids must be a non-empty list")
        include_amd = bool(args.get("include_amendments", True))

        def _fetch_evidence() -> dict[str, Any]:
            found: list[dict[str, Any]] = []
            missing: list[str] = []
            for raw_id in ids[:32]:
                ident = str(raw_id).strip()
                ev = svc.owner.get_event(ident)
                if ev is not None:
                    if svc.agy is not None:
                        ev = svc.agy.view.annotate(ev)
                    if not include_amd:
                        ev = {k: v for k, v in ev.items() if k != "amendments"}
                    found.append({"kind": "event", **ev})
                    continue
                ep = svc.owner.get_episode(ident, include_events=False)
                if ep is not None:
                    found.append({"kind": "episode", **ep})
                    continue
                missing.append(ident)
            return {"items": found, "missing": missing}

        return await asyncio.to_thread(_fetch_evidence)

    if name == "memory_add_note":
        section = str(args.get("section") or "manual_memo")
        content = str(args.get("content") or "")
        title = str(args.get("title") or "")
        tags = list(args.get("tags") or [])
        if section == "note_doc":
            slug = str(args.get("slug") or title or "general_notes").strip()
            return await asyncio.to_thread(
                svc.owner.upsert_note_doc,
                slug=slug,
                title=title or slug,
                category=tags[0] if tags else "general",
                tags=tags,
                content=content,
                mode="append",
                source_client=principal.principal,
            )
        return await asyncio.to_thread(
            svc.owner.add_notebook_entry,
            section=section,
            title=title,
            content=content,
            tags=tags,
            source_client=principal.principal,
        )

    if name == "memory_record_experience":
        summary = str(args.get("summary") or "").strip()
        if not summary:
            raise ValueError("summary is required")
        source = str(args.get("source") or principal.principal).strip()
        topic = str(args.get("topic") or f"{source}_experience").strip()
        supplied = args.get("entities")
        entities = [e for e in supplied if isinstance(e, str)] if isinstance(supplied, list) else []
        tags = list(args.get("tags") or [])
        visibility = str(args.get("visibility") or "owner_private")
        dedupe_key = args.get("dedupe_key")
        raw_ev = args.get("evidence_event_ids")
        if raw_ev is not None and not isinstance(raw_ev, list):
            raise ValueError("evidence_event_ids must be a list of strings")
        evidence_event_ids = (
            list(
                dict.fromkeys(
                    ev.strip()[:128] for ev in raw_ev if isinstance(ev, str) and ev.strip()
                )
            )[:64]
            if isinstance(raw_ev, list)
            else []
        )
        if visibility == "public":
            return await asyncio.to_thread(
                svc.world.record_world_event,
                source=source,
                event_type="experience",
                topic=topic,
                summary=summary,
                tags=tags,
                entities=entities,
                dedupe_key=dedupe_key,
            )
        entities, origins = await asyncio.to_thread(
            svc.owner.entity_resolver.direct, topic, summary, entities
        )
        emb = None
        if svc.embedder is not None:
            explicit = embedding_labels(entities, origins)
            body_text = " ".join(
                p for p in (summary, " ".join(str(t) for t in tags), " ".join(explicit)) if p
            )
            doc_text = build_titled_doc_text(
                svc.s.embedding_model, topic, body_text, max_chars=12000
            )
            if doc_text:
                emb = await svc.embedder.embed_one(
                    doc_text,
                    task_type="RETRIEVAL_DOCUMENT",
                )
        return await asyncio.to_thread(
            svc.owner.record_fact,
            source=source,
            topic=topic,
            text=summary,
            category="experience",
            tags=tags,
            entities=entities,
            entity_origins=origins,
            evidence_event_ids=evidence_event_ids,
            dedupe_key=dedupe_key,
            embedding=emb,
        )

    if name == "memory_list_recent":

        def _list_recent() -> dict[str, Any]:
            result = svc.owner.list_events(
                archive_state=str(args.get("archive_state") or "active"),
                source_client=args.get("source_filter"),
                limit=int(args.get("limit", 20)),
                order="desc",
            )
            if svc.agy is not None:
                result["items"] = [svc.agy.view.annotate(ev) for ev in result["items"]]
            return result

        return await asyncio.to_thread(_list_recent)

    if name == "memory_status":
        now = time.time()
        owner_stats, client_act = await asyncio.to_thread(
            lambda: (svc.owner.stats(now=now), svc.owner.client_activity())
        )
        return {
            "status": "ok",
            "principal": principal.principal,
            "owner": owner_stats,
            "client_activity": client_act,
            "pipeline": {
                **svc.workers.status(),
                "llm_router": svc.llm_router.status(),
            },
        }

    if name == "memory_amend_event":
        return await asyncio.to_thread(
            svc.owner.add_amendment,
            str(args.get("event_id") or ""),
            kind=str(args.get("kind") or "note"),
            content=str(args.get("content") or ""),
            author=principal.principal,
        )

    if name == "memory_latest_focus":
        raw_sc = args.get("source_clients")
        sc_list = (
            [str(s) for s in raw_sc if isinstance(s, str) and s.strip()]
            if isinstance(raw_sc, list)
            else None
        )
        limit_threads = max(1, min(10, int(args.get("limit_threads", 4))))
        turns_per_thread = max(1, min(10, int(args.get("turns_per_thread", 2))))
        return await svc.retriever.latest_focus(
            limit_threads=limit_threads,
            turns_per_thread=turns_per_thread,
            source_clients=sc_list,
        )

    if name == "memory_entity_timeline":
        entity = str(args.get("entity") or "").strip()
        if not entity:
            raise ValueError("entity is required")
        include_ev = bool(args.get("include_evidence", False))
        limit_val = max(1, min(300, int(args.get("limit", 50))))
        return await asyncio.to_thread(
            svc.owner.get_entity_timeline,
            entity,
            include_evidence=include_ev,
            limit=limit_val,
        )

    if name == "memory_search_knowledge":
        if not svc.s.knowledge_enabled:
            raise ValueError("Zone K Knowledge Vault is disabled")
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        started = time.monotonic()
        top_k = max(1, min(30, int(args.get("top_k", 8))))
        q_vec = None
        if svc.embedder is not None:
            try:
                q_vec = await svc.embedder.embed_one(
                    query,
                    task_type="RETRIEVAL_QUERY",
                    use_owner_cache=False,
                )
            except Exception:
                q_vec = None
        hits = await asyncio.to_thread(
            svc.knowledge.search,
            query,
            query_vec=q_vec,
            top_k=top_k,
            origin=str(args.get("origin") or "").strip() or None,
            category=str(args.get("category") or "").strip() or None,
            modality=str(args.get("modality") or "").strip() or None,
            tag=str(args.get("tag") or "").strip() or None,
        )
        return {
            "query": query,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
            "hits": hits,
        }

    if name == "memory_save_knowledge":
        if not svc.s.knowledge_enabled:
            raise ValueError("Zone K Knowledge Vault is disabled")
        title = str(args.get("title") or "").strip()
        content = str(args.get("content") or "").strip()
        if not title or not content:
            raise ValueError("title and content are required")
        raw_tags = args.get("tags")
        tags = (
            [str(t) for t in raw_tags if isinstance(t, str)] if isinstance(raw_tags, list) else []
        )
        raw_ents = args.get("entities")
        entities = (
            [str(e) for e in raw_ents if isinstance(e, str)] if isinstance(raw_ents, list) else []
        )
        return await svc.knowledge_ingestor.ingest_text(
            title=title,
            content=content,
            summary=str(args.get("summary") or ""),
            origin="manual_note",
            category=str(args.get("category") or "concept"),
            modality=str(args.get("modality") or "markdown"),
            tags=tags,
            entities=entities,
            source_uri=str(args.get("source_uri") or ""),
            formula_latex=str(args.get("formula_latex") or ""),
            pinned=bool(args.get("pinned", False)),
        )

    raise KeyError(f"Unknown MCP tool: {name}")


@router.post("/mcp")
@router.post("/mcp/", include_in_schema=False)
async def mcp_endpoint(
    request: Request,
    p: Principal = Depends(require_owner_zone),
) -> Response:
    """Stateless Streamable HTTP MCP JSON-RPC 2.0 endpoint (Zone 2 owner|admin ONLY)."""
    try:
        body = await request.json()
    except Exception:
        return _rpc_err(None, -32700, "Parse error")

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _rpc_err(
            body.get("id") if isinstance(body, dict) else None, -32600, "Invalid Request"
        )

    method = str(body.get("method") or "")
    req_id = body.get("id")
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    # Notifications (no id) -> 202 Accepted
    if method == "notifications/initialized" or (
        req_id is None and method.startswith("notifications/")
    ):
        return Response(status_code=202)

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        ver = client_ver if client_ver in {"2025-03-26", "2024-11-05"} else MCP_PROTOCOL_VERSION
        return _rpc_ok(
            req_id,
            {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hakimi-memory", "version": __version__},
            },
        )

    if method == "ping":
        return _rpc_ok(req_id, {})

    if method == "tools/list":
        return _rpc_ok(req_id, {"tools": MCP_TOOLS})

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        svc = request.app.state.service
        try:
            result_obj = await _dispatch_tool(svc, p, tool_name, tool_args)
            return _rpc_ok(
                req_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(result_obj, ensure_ascii=False)}
                    ],
                    "isError": False,
                },
            )
        except KeyError as exc:
            return _rpc_err(req_id, -32601, str(exc))
        except Exception as exc:
            return _rpc_ok(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "error": getattr(exc, "code", type(exc).__name__),
                                    "message": str(exc),
                                },
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            )

    return _rpc_err(req_id, -32601, f"Method not found: {method}")
