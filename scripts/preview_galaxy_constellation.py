"""Local-only dual-mode preview server for the Hakimi Memory Semantic Galaxy Inspector.

Modes (STRICTLY bound to 127.0.0.1):
  --mode proxy : Serves this worktree's inspector_ui/ directly (no-store + strict CSP)
                 and proxies ONLY safe read-only GET /api/* plus session-auth/search POSTs
                 to an upstream Inspector (default http://100.64.0.1:12151), rejecting all
                 other mutating methods with HTTP 403 {"error": "read_only_preview"}.
  --mode demo  : Seeds an isolated, 100% synthetic multi-nebula SQLite database under
                 --data-dir (only if empty or --reset) and launches the official
                 create_inspector_app(settings) on 127.0.0.1:<port>.
                 Available densities include realistic (~3,200 nodes, default),
                 compact (~250 nodes) and 10k (10,000 nodes).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import logging
import math
import mimetypes
import os
import shutil
import struct
import time
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import numpy as np
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import SecretStr

from hakimi_memory.api.routes_knowledge import decode_upload_b64
from hakimi_memory.api.schemas import (
    KnowledgeIngestTextRequest,
    KnowledgeSearchRequest,
    KnowledgeUpdateRequest,
    KnowledgeUploadRequest,
)
from hakimi_memory.app import MemoryService
from hakimi_memory.auth import ApiError
from hakimi_memory.config import Settings, source_badge_for
from hakimi_memory.inspector_app import CSP_HEADER, create_inspector_app
from hakimi_memory.pipeline.knowledge_ingestor import KnowledgeIngestor
from hakimi_memory.storage.knowledge_store import KnowledgeStore, sanitize_preview_data_url
from hakimi_memory.vault import (
    SEMANTIC_MAGIC,
    Vault,
    pack_semantic_vector,
    tokenize_cjk_terms,
)

log = logging.getLogger("hakimi_memory.preview_galaxy")

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKTREE_UI_DIR = REPO_ROOT / "src" / "hakimi_memory" / "inspector_ui"
EMBEDDING_DIM = 768
DEMO_FERNET_KEY_FILENAME = ".demo_fernet.key"

_ALLOWED_PROXY_POST_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/auth/logout",
        "/api/debug/search",
        "/api/knowledge/search",
    }
)
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
        "set-cookie",
        "cache-control",
    }
)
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
_PROXY_ONLY_QUERY_PARAMS = frozenset({"tier", "include_checkup", "refresh"})
_CORE_NODE_KINDS = frozenset(
    {"fact", "entity", "notebook", "note", "knowledge_card", "knowledge_doc"}
)
_SNAPSHOT_CACHE_MAX_ENTRIES = 4
_SNAPSHOT_CACHE_TTL_SECONDS = 60.0
_SYNTH_MAX_FACT_PAGES = 20
_SCALE_QUERY_KEYS = (
    "max_facts",
    "max_events",
    "max_episodes",
    "max_notebook",
    "max_notes",
    "max_sessions",
)


# ---------------------------------------------------------------------------
# Security Helpers & Read-Only Proxy App
# ---------------------------------------------------------------------------


def validate_loopback_host(host: str) -> str:
    clean = str(host or "").strip()
    if clean != "127.0.0.1":
        raise ValueError(
            f"Preview server MUST bind strictly to 127.0.0.1 (refused host={clean!r})."
        )
    return clean


def strip_secure_from_set_cookie(cookie_header: str) -> str:
    """Remove the Secure flag so localhost HTTP preserves HttpOnly; SameSite=Strict; Path=/."""
    parts = [segment.strip() for segment in cookie_header.split(";")]
    filtered = [segment for segment in parts if segment and segment.lower() != "secure"]
    return "; ".join(filtered)


def _apply_preview_security_headers(response: Response) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = CSP_HEADER
    response.headers["Cache-Control"] = "no-store"
    return response


def _resolve_static_asset(static_root: Path, file_path: str) -> Path | None:
    if (
        not file_path
        or "\x00" in file_path
        or "\\" in file_path
        or file_path.startswith("/")
        or ".." in Path(file_path).parts
    ):
        return None
    candidate = static_root / file_path
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(static_root) or not resolved.is_file():
        return None
    cur = candidate
    while cur != static_root and cur != cur.parent:
        if cur.is_symlink():
            return None
        cur = cur.parent
    return resolved


@dataclass(slots=True)
class _UpstreamFetchResult:
    status_code: int
    payload: dict[str, Any] | None = None
    content: bytes = b""
    headers: dict[str, str] | None = None
    set_cookies: list[str] | None = None
    error: str | None = None


def _iso_utc_now(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, UTC).isoformat().replace("+00:00", "Z")


def _proxy_auth_cache_key(headers: Mapping[str, str]) -> str | None:
    cookie = str(headers.get("cookie") or "")
    authorization = str(headers.get("authorization") or "")
    if not cookie.strip() and not authorization.strip():
        return None
    return hashlib.sha256(f"{cookie}\0{authorization}".encode()).hexdigest()


def _canonical_constellation_query(request: Request) -> str:
    filtered = [
        (k, v) for k, v in request.query_params.multi_items() if k not in _PROXY_ONLY_QUERY_PARAMS
    ]
    filtered.sort()
    return urlencode(filtered)


def _parse_bool_param(val: str | None, *, default: bool) -> bool:
    if val is None:
        return default
    low = val.strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_optional_pos_int(val: str | None) -> tuple[bool, int | None]:
    if val is None or val == "":
        return True, None
    try:
        parsed = int(val)
    except ValueError:
        return False, None
    if parsed < 1:
        return False, None
    return True, parsed


def _extract_response_headers(upstream_resp: httpx.Response) -> tuple[dict[str, str], list[str]]:
    out_headers: dict[str, str] = {}
    for k, v in upstream_resp.headers.items():
        if k.lower() in _HOP_BY_HOP_HEADERS:
            continue
        out_headers[k] = v
    cookies = [
        cleaned
        for raw_cookie in upstream_resp.headers.get_list("set-cookie")
        if (cleaned := strip_secure_from_set_cookie(raw_cookie))
    ]
    return out_headers, cookies


def _result_to_response(res: _UpstreamFetchResult) -> Response:
    if res.error is not None:
        return JSONResponse(
            {"error": "upstream_unavailable", "detail": res.error},
            status_code=502,
        )
    response = Response(
        content=res.content,
        status_code=res.status_code,
        headers=dict(res.headers or {}),
    )
    for cookie_hdr in res.set_cookies or ():
        response.headers.append("set-cookie", cookie_hdr)
    return response


def _json_response_with_cookies(
    payload: dict[str, Any], set_cookies: Sequence[str] = ()
) -> Response:
    response = JSONResponse(content=payload, status_code=200)
    for cookie_hdr in set_cookies:
        response.headers.append("set-cookie", cookie_hdr)
    return response


def _annotate_full_payload(full_payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(full_payload)
    full_nodes = out.get("nodes") or []
    out["tier"] = "full"
    out["expected_node_count"] = max(len(full_nodes), int(out.get("expected_node_count") or 0))
    out["checkup_pending"] = bool(out.get("checkup_pending", out.get("health_score") is None))
    return out


def _slice_core_from_full_payload(
    full_payload: dict[str, Any], *, include_checkup: bool
) -> dict[str, Any]:
    full_nodes = full_payload.get("nodes") or []
    core_nodes = [
        n
        for n in full_nodes
        if isinstance(n, dict) and str(n.get("kind") or "") in _CORE_NODE_KINDS
    ]
    core_ids = {str(n["id"]) for n in core_nodes if "id" in n}

    checkup_pending = bool(
        full_payload.get("checkup_pending", full_payload.get("health_score") is None)
    )
    keep_xray = not checkup_pending
    core_edges = [
        e
        for e in (full_payload.get("edges") or [])
        if isinstance(e, dict)
        and e.get("source") in core_ids
        and e.get("target") in core_ids
        and (keep_xray or include_checkup or not e.get("xray_only"))
    ]

    by_kind: dict[str, int] = {}
    issue_nodes = 0
    for n in core_nodes:
        k = str(n.get("kind") or "fact")
        by_kind[k] = by_kind.get(k, 0) + 1
        if n.get("issues"):
            issue_nodes += 1

    raw_dups = full_payload.get("duplicate_pairs") or []
    dup_pairs = (
        [
            dp
            for dp in raw_dups
            if isinstance(dp, dict)
            and f"fact:{dp.get('duplicate_fact_id')}" in core_ids
            and f"fact:{dp.get('canonical_fact_id')}" in core_ids
        ]
        if keep_xray
        else []
    )

    out: dict[str, Any] = {
        "generated_at": full_payload.get("generated_at") or _iso_utc_now(),
        "tier": "core",
        "checkup_pending": checkup_pending,
        "expected_node_count": max(
            len(full_nodes), int(full_payload.get("expected_node_count") or 0)
        ),
        "health_score": None if checkup_pending else full_payload.get("health_score"),
        "health_status": (
            "pending" if checkup_pending else full_payload.get("health_status", "healthy")
        ),
        "summary_counts": {} if checkup_pending else dict(full_payload.get("summary_counts") or {}),
        "time_range": dict(full_payload.get("time_range") or {}),
        "counts": {
            "nodes": len(core_nodes),
            "edges": len(core_edges),
            "by_kind": by_kind,
            "issue_nodes": issue_nodes,
            "duplicate_pairs": len(dup_pairs),
        },
        "nodes": core_nodes,
        "edges": core_edges,
        "dialogue_turns": [],
        "episode_threads": [],
        "conversations": [],
        "duplicate_pairs": dup_pairs,
        "truncated": dict(full_payload.get("truncated") or {}),
    }

    raw_tm = full_payload.get("topic_map")
    if isinstance(raw_tm, dict):
        sliced_tm = dict(raw_tm)
        if isinstance(raw_tm.get("topic_affinity"), list):
            sliced_tm["topic_affinity"] = [
                list(row) if isinstance(row, list) else row for row in raw_tm["topic_affinity"]
            ]
        if isinstance(raw_tm.get("topic_coords"), list):
            sliced_tm["topic_coords"] = [
                list(pt) if isinstance(pt, list) else pt for pt in raw_tm["topic_coords"]
            ]
        if isinstance(raw_tm.get("topic_z"), list):
            sliced_tm["topic_z"] = list(raw_tm["topic_z"])
        if isinstance(raw_tm.get("by_node"), dict):
            sliced_tm["by_node"] = {
                nid: list(groups) if isinstance(groups, list) else groups
                for nid, groups in raw_tm["by_node"].items()
                if nid in core_ids
            }
        if isinstance(raw_tm.get("node_coords"), dict):
            sliced_tm["node_coords"] = {
                nid: list(coords) if isinstance(coords, list) else coords
                for nid, coords in raw_tm["node_coords"].items()
                if nid in core_ids
            }
        if isinstance(raw_tm.get("node_z"), dict):
            sliced_tm["node_z"] = {
                nid: zval for nid, zval in raw_tm["node_z"].items() if nid in core_ids
            }
        out["topic_map"] = sliced_tm
    return out


def _slice_galaxy_from_full_payload(full_payload: dict[str, Any]) -> dict[str, Any]:
    """Slice a tier='galaxy' LOD view from a cached full upstream payload without mutating it."""
    full_nodes = full_payload.get("nodes") or []
    full_edges = full_payload.get("edges") or []
    full_conversations = full_payload.get("conversations") or []

    event_by_id: dict[str, dict[str, Any]] = {}
    event_to_conv: dict[str, str] = {}
    conv_member_events: dict[str, list[str]] = {}
    conv_member_seen: dict[str, set[str]] = {}
    ev_idx_by_id: dict[str, int] = {}
    event_births: list[float] = []
    event_issue_indices: list[int] = []
    all_ev_keys: set[str] = set()
    qq_group_ev_keys: set[str] = set()
    full_event_count = 0

    def _register_conv_event(cnid: str, evnid: str) -> None:
        seen = conv_member_seen.setdefault(cnid, set())
        if evnid not in seen:
            seen.add(evnid)
            conv_member_events.setdefault(cnid, []).append(evnid)

    for node in full_nodes:
        if not isinstance(node, dict) or node.get("kind") != "event":
            continue
        ev_idx = full_event_count
        full_event_count += 1
        evnid = str(node.get("id") or "")
        raw_id = str(
            node.get("raw_id")
            or (evnid.removeprefix("event:") if evnid.startswith("event:") else "")
        )
        if raw_id:
            event_by_id[raw_id] = node
            all_ev_keys.add(raw_id)
        if not evnid and raw_id:
            evnid = f"event:{raw_id}"
        if evnid:
            ev_idx_by_id[evnid] = ev_idx
            all_ev_keys.add(evnid)
        if str(node.get("source") or "").strip().lower() == "qq_group":
            if evnid:
                qq_group_ev_keys.add(evnid)
            if raw_id:
                qq_group_ev_keys.add(raw_id)
        event_births.append(
            round(float(node.get("valid_from") or node.get("created_at") or 0.0), 3)
        )
        if node.get("issues"):
            event_issue_indices.append(ev_idx)
        meta = node.get("meta")
        if isinstance(meta, dict):
            ckey = str(meta.get("conversation_key") or "").strip()
            if ckey and evnid:
                cnid = f"conversation:{ckey}"
                event_to_conv[evnid] = cnid
                _register_conv_event(cnid, evnid)

    for convo in full_conversations:
        if not isinstance(convo, dict):
            continue
        cid = str(convo.get("id") or "").strip()
        if not cid:
            continue
        cnid = f"conversation:{cid}"
        for turn in convo.get("turns") or ():
            if not isinstance(turn, dict):
                continue
            for item in (turn, *(turn.get("earlier_replies") or ())):
                if not isinstance(item, dict):
                    continue
                eid = str(item.get("id") or "").strip()
                if eid:
                    evnid = f"event:{eid}"
                    event_to_conv.setdefault(evnid, cnid)
                    _register_conv_event(cnid, evnid)

    kept_ids: set[str] = {
        str(n["id"])
        for n in full_nodes
        if isinstance(n, dict) and n.get("kind") != "event" and "id" in n
    }

    kept_edges: list[dict[str, Any]] = []
    cited_facts_by_conv: dict[str, set[str]] = {}
    seen_projected: set[tuple[str, str]] = set()
    projected_edges: list[dict[str, Any]] = []
    event_only_edges: list[list[int]] = []
    kept_to_event_edges: list[list[Any]] = []

    for edge in full_edges:
        if not isinstance(edge, dict):
            continue
        src = str(edge.get("source") or "")
        dst = str(edge.get("target") or "")
        if src in kept_ids and dst in kept_ids:
            kept_edges.append(dict(edge))
            if (
                edge.get("kind") == "evidence"
                and src.startswith("fact:")
                and dst.startswith("conversation:")
            ):
                cited_facts_by_conv.setdefault(dst, set()).add(src)
                seen_projected.add((src, dst))
            continue
        edge_kind = str(edge.get("kind") or "")
        if edge_kind != "episode_thread":
            edge_meta = edge.get("meta") if isinstance(edge.get("meta"), dict) else {}
            flags = (
                (1 if edge_meta.get("conversation_key") else 0)
                | (
                    2
                    if edge_kind in ("knowledge_evidence", "knowledge_entity", "knowledge_memory")
                    else 0
                )
                | (4 if edge.get("xray_only") else 0)
            )
            if src in ev_idx_by_id and dst in ev_idx_by_id:
                event_only_edges.append([ev_idx_by_id[src], ev_idx_by_id[dst], flags])
            elif src in kept_ids and dst in ev_idx_by_id:
                kept_to_event_edges.append([src, ev_idx_by_id[dst], flags])
            elif dst in kept_ids and src in ev_idx_by_id:
                kept_to_event_edges.append([dst, ev_idx_by_id[src], flags])
        if edge_kind == "evidence" and src in kept_ids and src.startswith("fact:"):
            cnid = event_to_conv.get(dst)
            if cnid and cnid in kept_ids:
                cited_facts_by_conv.setdefault(cnid, set()).add(src)
                pair = (src, cnid)
                if pair not in seen_projected:
                    seen_projected.add(pair)
                    fid = src.removeprefix("fact:")
                    cid = cnid.removeprefix("conversation:")
                    projected_edges.append(
                        {
                            "id": f"proj_ev:{fid}:{cid}",
                            "source": src,
                            "target": cnid,
                            "kind": "evidence",
                            "relation": "evidenced_in",
                            "weight": 0.55,
                            "directed": True,
                            "xray_only": False,
                            "meta": {"projected_conversation": True},
                        }
                    )

    kept_edges.extend(projected_edges)

    degree_counts: dict[str, int] = {}
    for edge in kept_edges:
        if not edge.get("xray_only"):
            src = str(edge.get("source") or "")
            dst = str(edge.get("target") or "")
            degree_counts[src] = degree_counts.get(src, 0) + 1
            degree_counts[dst] = degree_counts.get(dst, 0) + 1

    kept_nodes: list[dict[str, Any]] = []
    by_kind: dict[str, int] = {}
    issue_nodes = 0
    for node in full_nodes:
        if not isinstance(node, dict) or node.get("kind") == "event":
            continue
        copied = dict(node)
        nid = str(copied.get("id") or "")
        if copied.get("kind") == "conversation":
            orig_meta = copied.get("meta") if isinstance(copied.get("meta"), dict) else {}
            copied["meta"] = {
                **orig_meta,
                "cited_fact_ids": sorted(cited_facts_by_conv.get(nid, ())),
            }
        elif copied.get("kind") == "fact":
            ev_ids = copied.get("evidence_event_ids") or ()
            if ev_ids:
                found_ev = 0
                all_qq = True
                for raw_eid in ev_ids:
                    ekey = str(raw_eid)
                    pref = ekey if ekey.startswith("event:") else f"event:{ekey}"
                    if ekey in all_ev_keys or pref in all_ev_keys:
                        found_ev += 1
                        if ekey not in qq_group_ev_keys and pref not in qq_group_ev_keys:
                            all_qq = False
                            break
                if found_ev > 0 and all_qq:
                    orig_meta = copied.get("meta") if isinstance(copied.get("meta"), dict) else {}
                    copied["meta"] = {**orig_meta, "all_qq_group_evidence": True}
        copied["degree"] = degree_counts.get(nid, 0)
        kept_nodes.append(copied)
        k = str(copied.get("kind") or "fact")
        by_kind[k] = by_kind.get(k, 0) + 1
        if copied.get("issues"):
            issue_nodes += 1

    def _enrich_turn(turn: dict[str, Any]) -> dict[str, Any]:
        out_turn = dict(turn)
        ev_node = event_by_id.get(str(turn.get("id") or ""))
        if ev_node is not None:
            if not out_turn.get("preview"):
                raw_preview = str(ev_node.get("preview") or "").strip()
                if raw_preview:
                    out_turn["preview"] = raw_preview[:140]
            if not out_turn.get("text"):
                raw_text = str(ev_node.get("text") or ev_node.get("label") or "").strip()
                if raw_text:
                    out_turn["text"] = raw_text[:100]
        raw_earlier = turn.get("earlier_replies")
        if isinstance(raw_earlier, list):
            out_turn["earlier_replies"] = [
                _enrich_turn(r) if isinstance(r, dict) else r for r in raw_earlier
            ]
        return out_turn

    enriched_conversations: list[dict[str, Any]] = []
    for convo in full_conversations:
        if not isinstance(convo, dict):
            continue
        out_convo = dict(convo)
        raw_turns = convo.get("turns")
        if isinstance(raw_turns, list):
            out_convo["turns"] = [_enrich_turn(t) if isinstance(t, dict) else t for t in raw_turns]
        enriched_conversations.append(out_convo)

    orig_counts = full_payload.get("counts") if isinstance(full_payload.get("counts"), dict) else {}
    out = dict(full_payload)
    out["generated_at"] = full_payload.get("generated_at") or _iso_utc_now()
    out["tier"] = "galaxy"
    out["checkup_pending"] = bool(
        full_payload.get("checkup_pending", full_payload.get("health_score") is None)
    )
    out["expected_node_count"] = max(
        len(full_nodes), int(full_payload.get("expected_node_count") or 0)
    )
    if isinstance(full_payload.get("summary_counts"), dict):
        out["summary_counts"] = dict(full_payload["summary_counts"])
    if isinstance(full_payload.get("time_range"), dict):
        out["time_range"] = dict(full_payload["time_range"])
    if isinstance(full_payload.get("truncated"), dict):
        out["truncated"] = dict(full_payload["truncated"])
    if isinstance(full_payload.get("stats"), dict):
        out["stats"] = dict(full_payload["stats"])
    out["counts"] = {
        **orig_counts,
        "nodes": len(kept_nodes),
        "edges": len(kept_edges),
        "by_kind": by_kind,
        "issue_nodes": issue_nodes,
        "deferred_events": full_event_count,
    }
    out["nodes"] = kept_nodes
    out["edges"] = kept_edges
    out["conversations"] = enriched_conversations
    out["deferred_telemetry"] = {
        "event_births": event_births,
        "event_only_edges": event_only_edges,
        "kept_to_event_edges": kept_to_event_edges,
        "event_issue_indices": event_issue_indices,
    }

    raw_tm = full_payload.get("topic_map")
    if isinstance(raw_tm, dict):
        sliced_tm = dict(raw_tm)
        if isinstance(raw_tm.get("topic_affinity"), list):
            sliced_tm["topic_affinity"] = [
                list(row) if isinstance(row, list) else row for row in raw_tm["topic_affinity"]
            ]
        if isinstance(raw_tm.get("topic_coords"), list):
            sliced_tm["topic_coords"] = [
                list(pt) if isinstance(pt, list) else pt for pt in raw_tm["topic_coords"]
            ]
        if isinstance(raw_tm.get("topic_z"), list):
            sliced_tm["topic_z"] = list(raw_tm["topic_z"])
        raw_by_node = raw_tm.get("by_node")
        if isinstance(raw_by_node, dict):
            new_by_node: dict[str, list[int]] = {
                nid: list(groups)
                for nid, groups in raw_by_node.items()
                if nid in kept_ids and isinstance(groups, list)
            }
            for node in kept_nodes:
                if node.get("kind") != "conversation":
                    continue
                cnid = str(node.get("id") or "")
                if cnid in new_by_node and new_by_node[cnid]:
                    continue
                votes: Counter[int] = Counter()
                for evnid in conv_member_events.get(cnid, ()):
                    for rank, gid in enumerate(raw_by_node.get(evnid) or ()):
                        votes[int(gid)] += 2 if rank == 0 else 1
                if not votes:
                    for fnid in sorted(cited_facts_by_conv.get(cnid, ())):
                        for rank, gid in enumerate(raw_by_node.get(fnid) or ()):
                            votes[int(gid)] += 2 if rank == 0 else 1
                if votes:
                    new_by_node[cnid] = sorted(votes, key=lambda g: (-votes[g], g))[:2]
            sliced_tm["by_node"] = new_by_node
        raw_node_coords = raw_tm.get("node_coords")
        if isinstance(raw_node_coords, dict):
            sliced_tm["node_coords"] = {
                nid: list(coords) if isinstance(coords, list) else coords
                for nid, coords in raw_node_coords.items()
                if nid in kept_ids
            }
        raw_node_z = raw_tm.get("node_z")
        if isinstance(raw_node_z, dict):
            sliced_tm["node_z"] = {nid: zval for nid, zval in raw_node_z.items() if nid in kept_ids}
        out["topic_map"] = sliced_tm
    return out


def _build_synthesized_core_payload(
    overview: dict[str, Any],
    facts_items: list[dict[str, Any]],
    notebook_entries: list[dict[str, Any]],
    note_items: list[dict[str, Any]],
    *,
    limits: Mapping[str, int | None],
) -> dict[str, Any]:
    ts = time.time()
    truncated = {
        "facts": False,
        "events": False,
        "episodes": False,
        "notebook": False,
        "notes": False,
        "sessions": False,
    }

    # Match build_constellation_graph ordering (heat DESC, updated_at DESC)
    sorted_facts = sorted(
        facts_items,
        key=lambda f: (int(f.get("heat") or 1), float(f.get("updated_at") or 0.0)),
        reverse=True,
    )
    max_facts = limits.get("facts")
    if max_facts is not None and len(sorted_facts) > max_facts:
        truncated["facts"] = True
        kept_facts = sorted_facts[:max_facts]
    else:
        kept_facts = sorted_facts

    nodes_map: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()
    timestamps: list[float] = []

    def _track_ts(val: Any) -> None:
        try:
            fval = float(val)
        except (TypeError, ValueError):
            return
        if fval > 0:
            timestamps.append(fval)

    def _add_edge(
        src: str,
        dst: str,
        kind: str,
        relation: str,
        weight: float = 1.0,
        *,
        directed: bool = False,
    ) -> None:
        if src == dst:
            return
        key = (src, dst, f"{kind}:{relation}")
        if key in seen_edges:
            return
        seen_edges.add(key)
        edges.append(
            {
                "id": f"e:{len(edges)}",
                "source": src,
                "target": dst,
                "kind": kind,
                "relation": relation,
                "weight": round(float(weight), 3),
                "directed": directed,
                "xray_only": False,
                "meta": {},
            }
        )

    entity_label_by_norm: dict[str, str] = {}
    entity_fact_ids: dict[str, list[str]] = {}
    fact_tag_index: dict[str, list[tuple[int, str]]] = {}
    entity_name_to_node: dict[str, str] = {}
    kept_fact_ids = {str(f["id"]) for f in kept_facts if f.get("id")}

    for fact in kept_facts:
        fid = str(fact.get("id") or "")
        if not fid:
            continue
        nid = f"fact:{fid}"
        created_at = float(fact.get("created_at") or ts)
        updated_at = float(fact.get("updated_at") or created_at)
        valid_from = float(fact.get("valid_from") or created_at)
        valid_until = fact.get("valid_until")
        _track_ts(valid_from)
        _track_ts(created_at)
        _track_ts(updated_at)
        if valid_until is not None:
            _track_ts(valid_until)

        text = str(fact.get("text") or "")
        topic = str(fact.get("topic") or fid)
        category = str(fact.get("category") or "fact")
        source = str(fact.get("source") or "memory")
        heat = int(fact.get("heat") or 1)
        tags = list(fact.get("tags") or ())
        entities = list(fact.get("entities") or ())

        for tg in tags:
            tkey = str(tg).strip().casefold()
            if tkey:
                fact_tag_index.setdefault(tkey, []).append((heat, nid))

        nodes_map[nid] = {
            "id": nid,
            "raw_id": fid,
            "kind": "fact",
            "zone": 2,
            "label": topic,
            "subtitle": f"{category} · {source_badge_for(source)}",
            "preview": text[:260],
            "text": text,
            "category": category,
            "source": source,
            "source_badge": source_badge_for(source),
            "tags": tags,
            "entities": entities,
            "heat": heat,
            "pinned": False,
            "vector_kind": str(fact.get("vector_kind") or "none"),
            "created_at": created_at,
            "updated_at": updated_at,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "superseded_by": fact.get("superseded_by"),
            "is_active": bool(fact.get("is_active", fact.get("superseded_by") is None)),
            "evidence_event_ids": list(fact.get("evidence_event_ids") or ()),
            "issues": [],
            "meta": {},
        }

        for raw_ent in entities:
            elabel = str(raw_ent or "").strip()
            if not elabel:
                continue
            enorm = elabel.casefold()
            ehash = hashlib.sha256(enorm.encode("utf-8")).hexdigest()[:16]
            enid = f"entity:{ehash}"
            entity_label_by_norm.setdefault(enorm, elabel)
            entity_fact_ids.setdefault(enorm, []).append(fid)
            _add_edge(nid, enid, "has_entity", "mentions", 0.85)

    for enorm, fids in entity_fact_ids.items():
        ehash = hashlib.sha256(enorm.encode("utf-8")).hexdigest()[:16]
        enid = f"entity:{ehash}"
        elabel = entity_label_by_norm.get(enorm, enorm)
        uniq_fids = sorted(set(fids))
        e_times = [
            float(nodes_map[f"fact:{fid}"]["valid_from"])
            for fid in uniq_fids
            if f"fact:{fid}" in nodes_map
        ]
        e_birth = min(e_times) if e_times else ts
        entity_name_to_node[enorm] = enid
        nodes_map[enid] = {
            "id": enid,
            "raw_id": ehash,
            "kind": "entity",
            "zone": 2,
            "label": f"@{elabel}",
            "subtitle": f"实体枢纽 · 关联 {len(uniq_fids)} 条事实",
            "preview": f"共享实体 @{elabel}，连接 {len(uniq_fids)} 条语义事实。",
            "text": elabel,
            "category": "entity",
            "source": "graph",
            "source_badge": "[Entity]",
            "tags": [],
            "entities": [elabel],
            "heat": min(10, 2 + len(uniq_fids)),
            "pinned": False,
            "vector_kind": "none",
            "created_at": e_birth,
            "updated_at": ts,
            "valid_from": e_birth,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {
                "entity_name": elabel,
                "fact_count": len(uniq_fids),
                "fact_ids": uniq_fids,
            },
        }

    for fact in kept_facts:
        fid = str(fact.get("id") or "")
        sup = fact.get("superseded_by")
        if fid and sup and str(sup) in kept_fact_ids:
            _add_edge(f"fact:{sup}", f"fact:{fid}", "supersedes", "supersedes", 1.0, directed=True)

    def _bridge_by_tags(node_id: str, tags: list[str]) -> None:
        linked = 0
        for tg in tags:
            tkey = str(tg).strip().casefold()
            if not tkey:
                continue
            if tkey in entity_name_to_node:
                _add_edge(node_id, entity_name_to_node[tkey], "tag_affinity", f"#{tkey}", 0.42)
                linked += 1
            elif tkey in fact_tag_index:
                best_fnid = sorted(fact_tag_index[tkey], reverse=True)[0][1]
                _add_edge(node_id, best_fnid, "tag_affinity", f"#{tkey}", 0.35)
                linked += 1
            if linked >= 2:
                break

    max_nb = limits.get("notebook")
    if max_nb is not None and len(notebook_entries) > max_nb:
        truncated["notebook"] = True
        kept_nb = notebook_entries[:max_nb]
    else:
        kept_nb = notebook_entries

    for nb in kept_nb:
        raw_id = str(nb.get("id") or "")
        if not raw_id:
            continue
        nbid = f"notebook:{raw_id}"
        created_at = float(nb.get("created_at") or ts)
        updated_at = float(nb.get("updated_at") or created_at)
        _track_ts(created_at)
        _track_ts(updated_at)
        section = str(nb.get("section") or "general")
        content = str(nb.get("content") or "")
        pinned = bool(nb.get("pinned"))
        src = str(nb.get("source_client") or "notebook")
        tags = list(nb.get("tags") or ())
        revs = list(nb.get("revisions") or ())
        nodes_map[nbid] = {
            "id": nbid,
            "raw_id": raw_id,
            "kind": "notebook",
            "zone": 2,
            "label": str(nb.get("title") or section),
            "subtitle": f"小本本 · {section}" + (" · 置顶" if pinned else ""),
            "preview": content[:260],
            "text": content,
            "category": section,
            "source": src,
            "source_badge": source_badge_for(src),
            "tags": tags,
            "entities": [],
            "heat": 9 if pinned else 4,
            "pinned": pinned,
            "vector_kind": "legacy_hash",
            "created_at": created_at,
            "updated_at": updated_at,
            "valid_from": created_at,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {
                "section": section,
                "revisions_count": len(revs),
                "revisions": revs,
            },
        }
        _bridge_by_tags(nbid, tags)

    max_notes = limits.get("notes")
    if max_notes is not None and len(note_items) > max_notes:
        truncated["notes"] = True
        kept_notes = note_items[:max_notes]
    else:
        kept_notes = note_items

    for doc in kept_notes:
        slug = str(doc.get("slug") or "")
        if not slug:
            continue
        docid = f"note:{slug}"
        created_at = float(doc.get("created_at") or ts)
        updated_at = float(doc.get("updated_at") or created_at)
        _track_ts(created_at)
        _track_ts(updated_at)
        content = str(doc.get("content") or "")
        category = str(doc.get("category") or "general")
        src = str(doc.get("source_client") or "notes")
        tags = list(doc.get("tags") or ())
        nodes_map[docid] = {
            "id": docid,
            "raw_id": slug,
            "kind": "note",
            "zone": 2,
            "label": str(doc.get("title") or slug),
            "subtitle": f"笔记 · {category}",
            "preview": content[:260],
            "text": content,
            "category": category,
            "source": src,
            "source_badge": source_badge_for(src),
            "tags": tags,
            "entities": [],
            "heat": 5,
            "pinned": False,
            "vector_kind": "legacy_hash",
            "created_at": created_at,
            "updated_at": updated_at,
            "valid_from": created_at,
            "valid_until": None,
            "superseded_by": None,
            "is_active": True,
            "evidence_event_ids": [],
            "issues": [],
            "meta": {"slug": slug, "chars": len(content)},
        }
        _bridge_by_tags(docid, tags)

    degree_counts: dict[str, int] = {}
    for e in edges:
        degree_counts[e["source"]] = degree_counts.get(e["source"], 0) + 1
        degree_counts[e["target"]] = degree_counts.get(e["target"], 0) + 1

    by_kind: dict[str, int] = {}
    for nid, node in nodes_map.items():
        node["degree"] = degree_counts.get(nid, 0)
        k = str(node["kind"])
        by_kind[k] = by_kind.get(k, 0) + 1

    owner_stats = overview.get("owner") if isinstance(overview.get("owner"), dict) else {}
    sessions_stats = overview.get("sessions") if isinstance(overview.get("sessions"), dict) else {}
    pending_events = int(owner_stats.get("events_total") or 0)
    if limits.get("events") is not None:
        pending_events = min(pending_events, int(limits["events"]))
    pending_episodes = int(owner_stats.get("episodes_count") or 0)
    if limits.get("episodes") is not None:
        pending_episodes = min(pending_episodes, int(limits["episodes"]))
    pending_sessions = int(sessions_stats.get("count") or 0)
    if limits.get("sessions") is not None:
        pending_sessions = min(pending_sessions, int(limits["sessions"]))
    expected_node_count = len(nodes_map) + pending_events + pending_episodes + pending_sessions

    min_ts = min(timestamps) if timestamps else ts - 86400.0
    max_ts = max(max(timestamps), ts) if timestamps else ts

    return {
        "generated_at": _iso_utc_now(ts),
        "tier": "core",
        "checkup_pending": True,
        "expected_node_count": expected_node_count,
        "health_score": None,
        "health_status": "pending",
        "summary_counts": {},
        "time_range": {
            "min_ts": round(min_ts, 3),
            "max_ts": round(max_ts, 3),
            "now_ts": round(ts, 3),
        },
        "counts": {
            "nodes": len(nodes_map),
            "edges": len(edges),
            "by_kind": by_kind,
            "issue_nodes": 0,
            "duplicate_pairs": 0,
        },
        "nodes": list(nodes_map.values()),
        "edges": edges,
        "dialogue_turns": [],
        "episode_threads": [],
        "conversations": [],
        "duplicate_pairs": [],
        "truncated": truncated,
    }


async def _synthesize_core_from_upstream(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    *,
    include_superseded: bool,
    limits: Mapping[str, int | None],
) -> _UpstreamFetchResult | None:
    fact_status = "all" if include_superseded else "active"
    try:
        ov_resp, facts_p0_resp, nb_resp, notes_resp = await asyncio.gather(
            client.get("/api/overview", headers=auth_headers),
            client.get(
                "/api/explore/facts",
                params={"status": fact_status, "limit": 200, "offset": 0},
                headers=auth_headers,
            ),
            client.get(
                "/api/explore/notebook",
                params={"include_revisions": "false"},
                headers=auth_headers,
            ),
            client.get("/api/explore/notes", headers=auth_headers),
        )
    except httpx.HTTPError:
        return None

    for resp in (ov_resp, facts_p0_resp, nb_resp, notes_resp):
        if resp.status_code in {401, 403}:
            hdrs, cookies = _extract_response_headers(resp)
            return _UpstreamFetchResult(
                status_code=resp.status_code,
                content=resp.content,
                headers=hdrs,
                set_cookies=cookies,
            )
    if any(resp.status_code != 200 for resp in (ov_resp, facts_p0_resp, nb_resp, notes_resp)):
        return None

    try:
        overview = ov_resp.json()
        facts_p0 = facts_p0_resp.json()
        notebook_data = nb_resp.json()
        notes_data = notes_resp.json()
    except ValueError:
        return None

    if not all(isinstance(d, dict) for d in (overview, facts_p0, notebook_data, notes_data)):
        return None

    facts_items = list(facts_p0.get("items") or ())
    total_facts = int(facts_p0.get("total") or len(facts_items))
    if total_facts > len(facts_items) and len(facts_items) > 0:
        offsets = list(range(len(facts_items), min(total_facts, _SYNTH_MAX_FACT_PAGES * 200), 200))
        if offsets:
            try:
                page_resps = await asyncio.gather(
                    *(
                        client.get(
                            "/api/explore/facts",
                            params={"status": fact_status, "limit": 200, "offset": off},
                            headers=auth_headers,
                        )
                        for off in offsets
                    )
                )
            except httpx.HTTPError:
                return None
            for p_resp in page_resps:
                if p_resp.status_code in {401, 403}:
                    hdrs, cookies = _extract_response_headers(p_resp)
                    return _UpstreamFetchResult(
                        status_code=p_resp.status_code,
                        content=p_resp.content,
                        headers=hdrs,
                        set_cookies=cookies,
                    )
                if p_resp.status_code != 200:
                    return None
                try:
                    p_json = p_resp.json()
                except ValueError:
                    return None
                if isinstance(p_json, dict) and isinstance(p_json.get("items"), list):
                    facts_items.extend(p_json["items"])

    notebook_entries = (
        list(notebook_data.get("entries") or ())
        if isinstance(notebook_data.get("entries"), list)
        else []
    )
    note_items = (
        list(notes_data.get("items") or ()) if isinstance(notes_data.get("items"), list) else []
    )

    payload = _build_synthesized_core_payload(
        overview,
        facts_items,
        notebook_entries,
        note_items,
        limits=limits,
    )
    return _UpstreamFetchResult(status_code=200, payload=payload)


def create_proxy_app(
    upstream: str,
    *,
    ui_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    local_knowledge_dir: Path | None = None,
) -> FastAPI:
    """Serve worktree inspector_ui/ statically and proxy only safe read-only + auth APIs.

    When ``local_knowledge_dir`` is set, ``/api/knowledge/*`` is served from an isolated local
    Zone K ``knowledge.sqlite3`` store (still gated by upstream Inspector authentication) without
    ever issuing mutations to the upstream server.
    """
    upstream_base = str(upstream).strip().rstrip("/")
    if not upstream_base.startswith(("http://", "https://")):
        raise ValueError(f"Invalid upstream URL: {upstream!r}")
    static_root = (Path(ui_dir) if ui_dir is not None else WORKTREE_UI_DIR).resolve()

    local_k_cfg: Settings | None = None
    local_k_store: KnowledgeStore | None = None
    local_k_embedder: DemoDeterministicEmbedder | None = None
    local_k_ingestor: KnowledgeIngestor | None = None
    if local_knowledge_dir is not None:
        local_k_cfg = build_demo_settings(local_knowledge_dir, demo_token="proxy-local-zone-k")
        local_k_vault = Vault(local_k_cfg.effective_encryption_key)
        local_k_store = KnowledgeStore(local_k_cfg, local_k_vault)
        local_k_embedder = DemoDeterministicEmbedder(dim=local_k_cfg.embedding_dim)
        local_k_ingestor = KnowledgeIngestor(local_k_cfg, local_k_store, local_k_embedder)

    def _overlay_local_knowledge_on_graph(payload: dict[str, Any]) -> dict[str, Any]:
        if local_k_store is None:
            return payload
        existing_nodes = payload.get("nodes") or []
        if any(isinstance(n, dict) and n.get("zone") == 4 for n in existing_nodes):
            return payload
        k_items = local_k_store.load_graph_items()
        if not k_items:
            return payload
        out = dict(payload)
        nodes = list(existing_nodes)
        edges = list(payload.get("edges") or [])
        entity_node_by_name: dict[str, str] = {}
        for n in nodes:
            if isinstance(n, dict) and n.get("kind") == "entity":
                ename = str((n.get("meta") or {}).get("entity_name") or n.get("text") or "").strip()
                if ename:
                    entity_node_by_name[ename.casefold()] = str(n["id"])
        category_angles: dict[str, float] = {
            "thesis": 0.0,
            "research": math.pi / 3.0,
            "architecture": 2.0 * math.pi / 3.0,
            "engineering_pitfall": math.pi,
            "concept": -2.0 * math.pi / 3.0,
            "idea": -math.pi / 3.0,
        }
        by_kind = dict((payload.get("counts") or {}).get("by_kind") or {})
        for kdoc in k_items:
            doc_id = str(kdoc["id"])
            nid = f"knowledge:{doc_id}"
            origin = str(kdoc["origin"])
            kind = "knowledge_doc" if origin == "imported_file" else "knowledge_card"
            k_ents = list(kdoc.get("entities") or ())
            k_eids = list(kdoc.get("evidence_event_ids") or ())
            deg = 0
            for ent in k_ents:
                enid = entity_node_by_name.get(str(ent).strip().casefold())
                if enid:
                    edges.append(
                        {
                            "id": f"e:zk:{len(edges)}",
                            "source": nid,
                            "target": enid,
                            "kind": "knowledge_entity",
                            "relation": "references_entity",
                            "weight": 0.65,
                            "directed": False,
                            "xray_only": False,
                            "meta": {},
                        }
                    )
                    deg += 1
            base_ang = category_angles.get(str(kdoc["category"]), 0.0)
            jitter_h = int(hashlib.blake2s(doc_id.encode("utf-8"), digest_size=2).hexdigest(), 16)
            ang = round(base_ang + ((jitter_h / 65535.0) - 0.5) * 0.45, 4)
            nodes.append(
                {
                    "id": nid,
                    "raw_id": doc_id,
                    "kind": kind,
                    "zone": 4,
                    "label": kdoc["title"],
                    "subtitle": f"Zone K · {kdoc['category']} · {kdoc['modality']}",
                    "preview": kdoc["summary"][:260],
                    "text": kdoc["summary"],
                    "category": kdoc["category"],
                    "source": origin,
                    "source_badge": "[ZK]",
                    "tags": list(kdoc.get("tags") or ()),
                    "entities": k_ents,
                    "heat": int(kdoc.get("heat") or 1),
                    "pinned": bool(kdoc.get("pinned")),
                    "vector_kind": str(kdoc.get("vector_kind") or "none"),
                    "created_at": kdoc["created_at"],
                    "updated_at": kdoc["updated_at"],
                    "valid_from": kdoc["created_at"],
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": k_eids,
                    "issues": [],
                    "degree": deg,
                    "meta": {
                        "doc_id": doc_id,
                        "origin": origin,
                        "category": kdoc["category"],
                        "modality": kdoc["modality"],
                        "chunk_count": int(kdoc.get("chunk_count") or 0),
                        "source_uri": str(kdoc.get("source_uri") or ""),
                        "pinned": bool(kdoc.get("pinned")),
                        "preview_data_url": str(kdoc.get("preview_data_url") or ""),
                        "evidence_event_ids": k_eids,
                        "primary_topic_id": None,
                        "topic_affinity_angle": ang,
                        "formula_latex": str(kdoc.get("formula_latex") or ""),
                    },
                }
            )
            by_kind[kind] = by_kind.get(kind, 0) + 1
        counts = dict(payload.get("counts") or {})
        counts["nodes"] = len(nodes)
        counts["edges"] = len(edges)
        counts["by_kind"] = by_kind
        out["nodes"] = nodes
        out["edges"] = edges
        out["counts"] = counts
        out["expected_node_count"] = max(len(nodes), int(out.get("expected_node_count") or 0))
        return out

    async def _verify_upstream_auth(
        client: httpx.AsyncClient, fwd_headers: Mapping[str, str]
    ) -> bool:
        auth_hdrs = {k: v for k, v in fwd_headers.items() if k in {"cookie", "authorization"}}
        if not auth_hdrs:
            return False
        try:
            resp = await client.get("/api/auth/status", headers=auth_hdrs)
            if resp.status_code != 200:
                return False
            data = resp.json()
            return bool(isinstance(data, dict) and data.get("authenticated"))
        except (httpx.HTTPError, ValueError):
            return False

    async def _handle_local_knowledge(
        api_path: str, method: str, request: Request, fwd_headers: Mapping[str, str]
    ) -> Response:
        assert local_k_store is not None
        assert local_k_cfg is not None
        assert local_k_embedder is not None
        assert local_k_ingestor is not None
        client: httpx.AsyncClient = request.app.state.upstream_client
        if not await _verify_upstream_auth(client, fwd_headers):
            return JSONResponse(
                {"error": {"code": "unauthorized", "message": "Inspector auth required."}},
                status_code=401,
            )
        sub = api_path.removeprefix("knowledge").lstrip("/")
        try:
            if method == "GET" and sub == "docs":
                qp = request.query_params
                stats = await asyncio.to_thread(local_k_store.stats)
                items = await asyncio.to_thread(
                    local_k_store.list_documents,
                    origin=qp.get("origin") or None,
                    category=qp.get("category") or None,
                    modality=qp.get("modality") or None,
                    tag=qp.get("tag") or None,
                    include_archived=_parse_bool_param(qp.get("include_archived"), default=False),
                    limit=max(1, min(500, int(qp.get("limit") or 100))),
                    offset=max(0, int(qp.get("offset") or 0)),
                )
                return JSONResponse({"stats": stats, "items": items})

            if method == "GET" and sub.startswith("docs/"):
                doc_id = sub.removeprefix("docs/").strip("/")
                doc = await asyncio.to_thread(local_k_store.get_document, doc_id, True)
                if doc is None:
                    return JSONResponse(
                        {"error": {"code": "knowledge_doc_not_found", "message": "Not found."}},
                        status_code=404,
                    )
                chunks = doc.pop("chunks", [])
                return JSONResponse({"doc": doc, "chunks": chunks})

            if method == "POST" and sub == "search":
                started = time.monotonic()
                body_obj = KnowledgeSearchRequest.model_validate(await request.json())
                q_vec = await local_k_embedder.embed_one(body_obj.query)
                hits = await asyncio.to_thread(
                    local_k_store.search,
                    body_obj.query,
                    query_vec=q_vec,
                    top_k=body_obj.top_k,
                    origin=body_obj.origin or None,
                    category=body_obj.category or None,
                    modality=body_obj.modality or None,
                    tag=body_obj.tag or None,
                    include_archived=body_obj.include_archived,
                )
                return JSONResponse(
                    {
                        "query": body_obj.query,
                        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
                        "hits": hits,
                    }
                )

            if method == "POST" and sub == "upload":
                body_obj = KnowledgeUploadRequest.model_validate(await request.json())
                raw_bytes = decode_upload_b64(
                    body_obj.content_b64, max_bytes=local_k_cfg.knowledge_max_upload_bytes
                )
                res = await local_k_ingestor.ingest_file(
                    body_obj.filename,
                    raw_bytes,
                    mime_type=body_obj.mime_type,
                    title=body_obj.title,
                    category=body_obj.category,
                    tags=body_obj.tags,
                    entities=body_obj.entities,
                    caption=body_obj.caption,
                    source_uri=body_obj.source_uri,
                    pinned=body_obj.pinned,
                )
                return JSONResponse(res)

            if method == "POST" and sub == "ingest-text":
                body_obj = KnowledgeIngestTextRequest.model_validate(await request.json())
                res = await local_k_ingestor.ingest_text(
                    title=body_obj.title,
                    content=body_obj.content,
                    summary=body_obj.summary,
                    origin=body_obj.origin,
                    category=body_obj.category,
                    modality=body_obj.modality,
                    tags=body_obj.tags,
                    entities=body_obj.entities,
                    evidence_event_ids=body_obj.evidence_event_ids,
                    source_uri=body_obj.source_uri,
                    formula_latex=body_obj.formula_latex,
                    pinned=body_obj.pinned,
                )
                return JSONResponse(res)

            if method == "POST" and sub == "distill":
                raw_json = await request.json() if (await request.body()) else {}
                dry_run = bool(isinstance(raw_json, dict) and raw_json.get("dry_run"))
                return JSONResponse(
                    {
                        "status": "ok",
                        "mode": "strict",
                        "dry_run": dry_run,
                        "scanned_events": 0,
                        "accepted": 0,
                        "rejected": 0,
                        "rejected_reasons": [],
                        "cards": [],
                    }
                )

            if method == "PATCH" and sub.startswith("docs/"):
                doc_id = sub.removeprefix("docs/").strip("/")
                body_obj = KnowledgeUpdateRequest.model_validate(await request.json())
                updated = await asyncio.to_thread(
                    local_k_store.update_document,
                    doc_id,
                    pinned=body_obj.pinned,
                    archived=body_obj.archived,
                    category=body_obj.category,
                    tags=body_obj.tags,
                    title=body_obj.title,
                    summary=body_obj.summary,
                )
                if updated is None:
                    return JSONResponse(
                        {"error": {"code": "knowledge_doc_not_found", "message": "Not found."}},
                        status_code=404,
                    )
                return JSONResponse({"status": "ok", "doc": updated})

            if method == "DELETE" and sub.startswith("docs/"):
                doc_id = sub.removeprefix("docs/").strip("/")
                deleted = await asyncio.to_thread(local_k_store.delete_document, doc_id)
                if not deleted:
                    return JSONResponse(
                        {"error": {"code": "knowledge_doc_not_found", "message": "Not found."}},
                        status_code=404,
                    )
                return JSONResponse({"status": "ok", "deleted": True, "doc_id": doc_id})

            return JSONResponse({"error": "not_found"}, status_code=404)
        except ApiError as exc:
            return JSONResponse(
                {"error": {"code": exc.code, "message": exc.error_message}},
                status_code=exc.status_code,
            )
        except ValueError as exc:
            return JSONResponse(
                {"error": {"code": "validation_error", "message": str(exc)}},
                status_code=422,
            )

    snapshot_cache: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
    inflight_fetches: dict[tuple[str, str], asyncio.Task[_UpstreamFetchResult]] = {}
    cache_generation: dict[tuple[str, str], int] = {}

    def _prune_cache() -> None:
        now_m = time.monotonic()
        expired = [
            k
            for k, (cached_at, _) in snapshot_cache.items()
            if (now_m - cached_at) >= _SNAPSHOT_CACHE_TTL_SECONDS
        ]
        for k in expired:
            snapshot_cache.pop(k, None)

    def _get_cached_snapshot(cache_key: tuple[str, str]) -> dict[str, Any] | None:
        _prune_cache()
        entry = snapshot_cache.get(cache_key)
        if entry is None:
            return None
        snapshot_cache.move_to_end(cache_key)
        return entry[1]

    def _put_cached_snapshot(cache_key: tuple[str, str], payload: dict[str, Any]) -> None:
        _prune_cache()
        snapshot_cache[cache_key] = (time.monotonic(), payload)
        snapshot_cache.move_to_end(cache_key)
        while len(snapshot_cache) > _SNAPSHOT_CACHE_MAX_ENTRIES:
            snapshot_cache.popitem(last=False)

    def _evict_auth_cache(auth_key: str | None) -> None:
        if not auth_key:
            return
        for k in [key for key in snapshot_cache if key[0] == auth_key]:
            snapshot_cache.pop(k, None)
            cache_generation[k] = cache_generation.get(k, 0) + 1

    async def _fetch_full_upstream(
        client: httpx.AsyncClient,
        cache_key: tuple[str, str],
        base_query: str,
        fwd_headers: dict[str, str],
        gen: int,
    ) -> _UpstreamFetchResult:
        target = (
            f"/api/graph/constellation?{base_query}" if base_query else "/api/graph/constellation"
        )
        try:
            upstream_resp = await client.get(target, headers=fwd_headers)
        except httpx.HTTPError as exc:
            return _UpstreamFetchResult(status_code=502, error=str(exc))
        finally:
            if inflight_fetches.get(cache_key) is asyncio.current_task():
                inflight_fetches.pop(cache_key, None)

        out_headers, cookies = _extract_response_headers(upstream_resp)
        payload: dict[str, Any] | None = None
        if upstream_resp.status_code == 200:
            try:
                parsed = upstream_resp.json()
                if isinstance(parsed, dict):
                    payload = parsed
                    if cache_generation.get(cache_key, 0) == gen:
                        _put_cached_snapshot(cache_key, parsed)
            except ValueError:
                payload = None
        return _UpstreamFetchResult(
            status_code=upstream_resp.status_code,
            payload=payload,
            content=upstream_resp.content,
            headers=out_headers,
            set_cookies=cookies,
        )

    def _start_or_join_full_fetch(
        client: httpx.AsyncClient,
        cache_key: tuple[str, str],
        base_query: str,
        fwd_headers: dict[str, str],
        *,
        force_new: bool,
    ) -> asyncio.Task[_UpstreamFetchResult]:
        if force_new:
            snapshot_cache.pop(cache_key, None)
            cache_generation[cache_key] = cache_generation.get(cache_key, 0) + 1
        else:
            existing = inflight_fetches.get(cache_key)
            if existing is not None and not existing.done():
                return existing
        gen = cache_generation.get(cache_key, 0)
        task = asyncio.create_task(
            _fetch_full_upstream(client, cache_key, base_query, dict(fwd_headers), gen)
        )
        inflight_fetches[cache_key] = task
        return task

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = httpx.AsyncClient(
            base_url=upstream_base,
            timeout=httpx.Timeout(60.0, connect=6.0),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )
        app.state.upstream_client = client
        try:
            yield
        finally:
            pending = list(inflight_fetches.values())
            for task in pending:
                if not task.done():
                    task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            inflight_fetches.clear()
            await client.aclose()

    app = FastAPI(
        title="Hakimi Galaxy Preview Proxy (Read-Only)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )

    @app.middleware("http")
    async def _preview_security_middleware(request: Request, call_next):
        response = await call_next(request)
        return _apply_preview_security_headers(response)

    @app.get("/", include_in_schema=False)
    async def index_shell() -> Response:
        index_path = static_root / "index.html"
        if index_path.is_file() and not index_path.is_symlink():
            html = await asyncio.to_thread(index_path.read_text, encoding="utf-8")
            return HTMLResponse(content=html, status_code=200)
        return HTMLResponse(
            content="<!doctype html><html><body><h1>Inspector UI not found</h1></body></html>",
            status_code=404,
        )

    @app.get("/static/{file_path:path}", include_in_schema=False)
    async def static_asset(file_path: str) -> Response:
        resolved = _resolve_static_asset(static_root, file_path)
        if resolved is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        media = _MIME_OVERRIDES.get(resolved.suffix.lower())
        if media is None:
            guessed, _ = mimetypes.guess_type(str(resolved))
            media = guessed or "application/octet-stream"
        return FileResponse(resolved, media_type=media)

    @app.api_route(
        "/api/{api_path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    async def proxy_api(api_path: str, request: Request) -> Response:
        full_path = f"/api/{api_path}"
        method = request.method.upper()
        fwd_headers: dict[str, str] = {}
        for header_name in ("cookie", "authorization", "content-type", "accept"):
            val = request.headers.get(header_name)
            if val is not None:
                fwd_headers[header_name] = val

        if local_k_store is not None and (
            full_path == "/api/knowledge" or full_path.startswith("/api/knowledge/")
        ):
            return await _handle_local_knowledge(api_path, method, request, fwd_headers)

        is_allowed = method in {"GET", "HEAD"} or (
            method == "POST" and full_path in _ALLOWED_PROXY_POST_PATHS
        )
        if not is_allowed:
            return JSONResponse({"error": "read_only_preview"}, status_code=403)

        client: httpx.AsyncClient = request.app.state.upstream_client

        if method == "POST" and full_path == "/api/auth/logout":
            _evict_auth_cache(_proxy_auth_cache_key(request.headers))

        # Accelerated read-only tiered constellation proxy against untouched DX4600
        if method == "GET" and full_path == "/api/graph/constellation":
            auth_key = _proxy_auth_cache_key(request.headers)
            tier_param = request.query_params.get("tier", "full")
            include_knowledge = _parse_bool_param(
                request.query_params.get("include_knowledge"), default=True
            )
            parsed_limits: dict[str, int | None] = {}
            valid_limits = True
            for scale_key in _SCALE_QUERY_KEYS:
                ok, parsed_val = _parse_optional_pos_int(request.query_params.get(scale_key))
                if not ok:
                    valid_limits = False
                    break
                parsed_limits[scale_key.removeprefix("max_")] = parsed_val

            def _maybe_overlay_zk(payload: dict[str, Any]) -> dict[str, Any]:
                return _overlay_local_knowledge_on_graph(payload) if include_knowledge else payload

            if auth_key is not None and valid_limits and tier_param in {"core", "galaxy", "full"}:
                base_query = _canonical_constellation_query(request)
                cache_key = (auth_key, base_query)
                force_refresh = _parse_bool_param(
                    request.query_params.get("refresh"), default=False
                )
                include_checkup = _parse_bool_param(
                    request.query_params.get("include_checkup"), default=True
                )
                include_superseded = _parse_bool_param(
                    request.query_params.get("include_superseded"), default=True
                )
                get_headers = {k: v for k, v in fwd_headers.items() if k != "content-type"}

                if tier_param == "core":
                    if not force_refresh:
                        cached = _get_cached_snapshot(cache_key)
                        if cached is not None:
                            return _json_response_with_cookies(
                                _maybe_overlay_zk(
                                    _slice_core_from_full_payload(
                                        cached, include_checkup=include_checkup
                                    )
                                )
                            )

                    full_task = _start_or_join_full_fetch(
                        client,
                        cache_key,
                        base_query,
                        get_headers,
                        force_new=force_refresh,
                    )
                    synth_task = asyncio.create_task(
                        _synthesize_core_from_upstream(
                            client,
                            get_headers,
                            include_superseded=include_superseded,
                            limits=parsed_limits,
                        )
                    )
                    try:
                        done, _ = await asyncio.wait(
                            {full_task, synth_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    except BaseException:
                        if not synth_task.done():
                            synth_task.cancel()
                        raise

                    if full_task in done:
                        if not synth_task.done():
                            synth_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await synth_task
                        res = full_task.result()
                        if res.status_code == 200 and isinstance(res.payload, dict):
                            return _json_response_with_cookies(
                                _maybe_overlay_zk(
                                    _slice_core_from_full_payload(
                                        res.payload, include_checkup=include_checkup
                                    )
                                ),
                                res.set_cookies or (),
                            )
                        return _result_to_response(res)

                    synth_res = synth_task.result()
                    if synth_res is not None:
                        if synth_res.status_code == 200 and isinstance(synth_res.payload, dict):
                            return _json_response_with_cookies(_maybe_overlay_zk(synth_res.payload))
                        if synth_res.status_code in {401, 403}:
                            return _result_to_response(synth_res)

                    res = await asyncio.shield(full_task)
                    if res.status_code == 200 and isinstance(res.payload, dict):
                        return _json_response_with_cookies(
                            _maybe_overlay_zk(
                                _slice_core_from_full_payload(
                                    res.payload, include_checkup=include_checkup
                                )
                            ),
                            res.set_cookies or (),
                        )
                    return _result_to_response(res)

                if tier_param == "galaxy":
                    if not force_refresh:
                        cached = _get_cached_snapshot(cache_key)
                        if cached is not None:
                            return _json_response_with_cookies(
                                _maybe_overlay_zk(_slice_galaxy_from_full_payload(cached))
                            )

                    full_task = _start_or_join_full_fetch(
                        client,
                        cache_key,
                        base_query,
                        get_headers,
                        force_new=force_refresh,
                    )
                    res = await asyncio.shield(full_task)
                    if res.status_code == 200 and isinstance(res.payload, dict):
                        return _json_response_with_cookies(
                            _maybe_overlay_zk(_slice_galaxy_from_full_payload(res.payload)),
                            res.set_cookies or (),
                        )
                    return _result_to_response(res)

                # tier == "full"
                if not force_refresh:
                    cached = _get_cached_snapshot(cache_key)
                    if cached is not None:
                        return _json_response_with_cookies(
                            _maybe_overlay_zk(_annotate_full_payload(cached))
                        )

                full_task = _start_or_join_full_fetch(
                    client,
                    cache_key,
                    base_query,
                    get_headers,
                    force_new=force_refresh,
                )
                res = await asyncio.shield(full_task)
                if res.status_code == 200 and isinstance(res.payload, dict):
                    return _json_response_with_cookies(
                        _maybe_overlay_zk(_annotate_full_payload(res.payload)),
                        res.set_cookies or (),
                    )
                return _result_to_response(res)

        body = await request.body() if method == "POST" else None
        target = full_path
        if request.url.query:
            target = f"{full_path}?{request.url.query}"

        try:
            upstream_resp = await client.request(
                method,
                target,
                headers=fwd_headers,
                content=body,
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": "upstream_unavailable", "detail": str(exc)},
                status_code=502,
            )

        out_headers, cookies = _extract_response_headers(upstream_resp)
        response = Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=out_headers,
        )
        for cleaned in cookies:
            response.headers.append("set-cookie", cleaned)
        return response

    @app.api_route(
        "/{other_path:path}",
        methods=["POST", "PUT", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    async def block_other_mutations(other_path: str) -> Response:
        del other_path
        return JSONResponse({"error": "read_only_preview"}, status_code=403)

    return app


# ---------------------------------------------------------------------------
# Synthetic Multi-Nebula Demo Database Seeder (100% Synthetic, Zero Secrets)
# ---------------------------------------------------------------------------


def load_or_create_demo_key(data_dir: Path) -> str:
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    key_path = data_dir / DEMO_FERNET_KEY_FILENAME
    if key_path.is_symlink():
        raise ValueError(f"Refusing symlinked demo key file: {key_path}")
    if key_path.is_file():
        existing = key_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    new_key = Vault.generate_key()
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(new_key + "\n")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return new_key


def build_demo_settings(
    data_dir: Path,
    *,
    demo_token: str = "galaxy-preview",
    host: str = "127.0.0.1",
    port: int = 18152,
) -> Settings:
    clean_host = validate_loopback_host(host)
    resolved_dir = Path(data_dir).resolve()
    key = load_or_create_demo_key(resolved_dir)
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        memory_data_dir=resolved_dir,
        memory_encryption_key=SecretStr(key),
        encryption_key=SecretStr(""),
        inspector_enabled=True,
        inspector_host=clean_host,
        inspector_port=int(port),
        inspector_token=SecretStr(str(demo_token)),
        token_admin=SecretStr(""),
        background_workers_enabled=False,
        vertex_enabled=False,
        hermes_base_url="",
        hermes_isolated_base_url="",
        gdrive_export_enabled=False,
        agy_index_enabled=True,
        conversation_summary_turns=0,
        sqlite_durable=False,
    )


def _wipe_demo_storage(data_dir: Path) -> None:
    if not data_dir.exists():
        return
    for name in (
        "owner.sqlite3",
        "owner.sqlite3-wal",
        "owner.sqlite3-shm",
        "world.sqlite3",
        "world.sqlite3-wal",
        "world.sqlite3-shm",
        "knowledge.sqlite3",
        "knowledge.sqlite3-wal",
        "knowledge.sqlite3-shm",
    ):
        target = data_dir / name
        if target.exists() and not target.is_symlink():
            target.unlink()
    for subdir in ("sessions", "workspaces"):
        subpath = data_dir / subdir
        if subpath.is_dir() and not subpath.is_symlink():
            shutil.rmtree(subpath)


def _demo_topic_specs() -> list[dict[str, Any]]:
    """Return 7 synthetic semantic topic clusters with realistic domain facts & dialogues."""
    return [
        {
            "slug": "hakimi_memory",
            "title": "Hakimi Memory 星枢",
            "tag": "hakimi-memory",
            "source": "antigravity_mac",
            "entities": ["DX4600", "SQLite FTS5", "双时态事实演进", "Inspector 星图"],
            "fact_templates": [
                (
                    "DX4600 中心记忆库架构",
                    (
                        "将统一记忆中枢部署于 DX4600 本地节点，所有"
                        " Zone 2 事实与原话库采用 Fernet 加密存储。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "DX4600 零明文落盘约束",
                    (
                        "DX4600 上的 owner.sqlite3 仅存密文载荷"
                        "与摘要索引，内存检索快照绝不落盘明文。"
                    ),
                    "fact",
                    0,
                    True,
                ),
                (
                    "DX4600 冷备校验周期",
                    "DX4600 每日凌晨执行 VACUUM 加密快照并通过只读完整性巡检确认数据库健康。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "DX4600 端口隔离原则",
                    "主客户端记忆接口与 Inspector 体检星图严格分端口监听，保障最小权限边界。",
                    "decision",
                    0,
                    True,
                ),
                (
                    "DX4600 会话首轮延迟预算",
                    (
                        "针对 DX4600 局域网与 Mesh 链路将查询向量预"
                        "算调整为 850ms，兼顾语义召回与秒级响应。"
                    ),
                    "decision",
                    0,
                    False,
                ),
                (
                    "SQLite FTS5 中文分词快照",
                    (
                        "在内存中构建 SQLite FTS5 虚拟表并注入 C"
                        "JK 二元组词项，实现毫秒级混合词汇召回。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "SQLite FTS5 长度衰减校准",
                    (
                        "引入类 BM25 长度阻尼与高频虚词降权，避"
                        "免长对话原话在 SQLite FTS5 打分中虚高。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "SQLite FTS5 增量热更新",
                    (
                        "监听 meta_state 游标变化按需刷新 SQLit"
                        "e FTS5 内存快照，避免每次查询重建全表。"
                    ),
                    "fact",
                    1,
                    True,
                ),
                (
                    "SQLite FTS5 零阻塞只读连接",
                    "启用 WAL 模式让 Inspector 的 SQLite FTS5 诊断读取与前台写入并发互不阻塞。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "SQLite FTS5 向量混合重排",
                    (
                        "将 768 维语义余弦与 SQLite FTS5 词法覆"
                        "盖按 0.78/0.22 权重融合并平滑饱和校准。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "双时态事实演进字段规范",
                    (
                        "每条语义事实维护 valid_from、valid_unti"
                        "l 与 superseded_by，完整保留历史时间线。"
                    ),
                    "decision",
                    2,
                    True,
                ),
                (
                    "双时态事实演进取代审计",
                    (
                        "新决策覆盖旧事实时通过双时态事实演进自"
                        "动建立 supersedes 有向边而不物理删除。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "双时态事实演进时间旅行",
                    "支持按 as_of 时间戳回放任意历史切片，清晰对比旧偏好与当前有效结论。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "双时态事实演进冲突体检",
                    (
                        "体检引擎结合单值属性与状态极性信号识别"
                        "潜在矛盾，辅助人工确认双时态事实演进。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "双时态事实演进证据溯源",
                    "每条演进后的核心事实都绑定不可变 Layer 0 原话证据，确保回溯可验证。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "Inspector 星图语义星云布局",
                    (
                        "Inspector 星图基于 2D 语义流形坐标组织话"
                        "题星云与实体星系，彻底取代机械同心圆。"
                    ),
                    "milestone",
                    3,
                    True,
                ),
                (
                    "Inspector 星图双黑洞核心",
                    "Inspector 星图将 BOISER 与哈基米渲染为双生视界黑洞核心，点击触发引力流线。",
                    "milestone",
                    3,
                    True,
                ),
                (
                    "Inspector 星图分级细节 LOD",
                    (
                        "缩放 Inspector 星图时按宏观星云、中观实体"
                        "太阳系、微观事实与原话卫星渐进显示标签。"
                    ),
                    "decision",
                    3,
                    False,
                ),
                (
                    "Inspector 星图复古星图浅色主题",
                    (
                        "Inspector 星图浅色模式采用雕版双星食星盘"
                        "风格与羊皮纸高对比配色，适配打印审阅。"
                    ),
                    "preference",
                    3,
                    True,
                ),
                (
                    "Inspector 星图零泄漏脱敏协议",
                    (
                        "topic_map 仅输出紧凑 4 位小数 2D 坐标与"
                        "亲和矩阵，绝不序列化 768 维原始向量。"
                    ),
                    "decision",
                    3,
                    False,
                ),
                (
                    "Inspector 星图双模式本地预览",
                    (
                        "提供只读反代与合成星系双模式本地预览脚"
                        "本，安全验证视觉效果而不触碰线上数据。"
                    ),
                    "milestone",
                    3,
                    True,
                ),
            ],
            "superseded": (
                "Inspector 星图旧版同心轨布局",
                "早期 Inspector 星图按节点类型排布固定同心圆环，导致相关实体与事实被迫分散。",
                "Inspector 星图语义星云布局",
                3,
            ),
            "conversation": [
                (
                    "我们把 Inspector 星图从同心圆改造成按语义星云和实体太阳系分布吧。",
                    (
                        "好主意，这样 DX4600 和 SQLite FTS5 相关事"
                        "实会自然聚在同一个星云里，视觉清爽很多。"
                    ),
                ),
                (
                    "双时态事实演进的旧版本也要能在时间轴上滑出来看。",
                    "收到，保留 supersedes 有向演进边并按 valid_from 映射时间范围。",
                ),
                (
                    "前端渲染记得保持严格 CSP，不要引入任何外部 CDN。",
                    "完全遵循本地 Canvas 2D 绘制和纯 ES 模块化架构，零外部脚本依赖。",
                ),
                (
                    "给 topic_layout 加上 2D SVD 流形坐标，但不要泄漏原始向量。",
                    "明白，只输出四位小数 topic_coords、topic_affinity 和 node_coords。",
                ),
                (
                    "本地再配一个只读代理和合成星系预览脚本方便验收。",
                    "安排好了，严格绑定 127.0.0.1，只读反代拒绝一切写操作。",
                ),
            ],
            "note": (
                "hakimi-memory-galaxy-architecture",
                "Hakimi Memory 星枢架构手记",
                "architecture",
                (
                    "记录 DX4600 中心记忆库、SQLite FTS5 混合"
                    "检索引擎、双时态事实演进与 Inspector 星图"
                    "语义流形布局的整体设计决策与性能约束。"
                ),
            ),
        },
        {
            "slug": "antigravity_ramdisk",
            "title": "Antigravity & RamDisk",
            "tag": "antigravity",
            "source": "antigravity_mac",
            "entities": ["Antigravity", "RamDisk.app", "memory-keeper", "temp-workspace"],
            "fact_templates": [
                (
                    "Antigravity 多代理协同流程",
                    (
                        "在 Antigravity 中按职责拆分并行工作区子代"
                        "理，互不重叠文件边界并由验收代理统一合入。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "Antigravity 执行阶段模型继承",
                    (
                        "Antigravity 编排器切入执行阶段后再派发子"
                        "代理并留空模型参数，自然继承执行器配置。"
                    ),
                    "decision",
                    0,
                    False,
                ),
                (
                    "Antigravity 技能按需加载",
                    (
                        "通过 SKILL.md 声明式目录组织专项能力，A"
                        "ntigravity 仅在命中任务场景时加载细则。"
                    ),
                    "fact",
                    0,
                    True,
                ),
                (
                    "Antigravity 轻量本地测试规范",
                    (
                        "在轻薄笔记本开发 Antigravity 任务时只跑"
                        "定向单元测试，避免全量基准扫描占满风扇。"
                    ),
                    "preference",
                    0,
                    True,
                ),
                (
                    "Antigravity 独立工作树预览",
                    (
                        "重大界面改版在 Antigravity 隔离 git wo"
                        "rktree 中集成验收，确保主分支保持干净。"
                    ),
                    "decision",
                    0,
                    False,
                ),
                (
                    "RamDisk.app 高速临时卷用途",
                    (
                        "使用 RamDisk.app 挂载内存盘存放构建缓存、热"
                        "态索引与临时交接总线，显著减少 SSD 擦写。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "RamDisk.app 路径降级容错",
                    "所有依赖 RamDisk.app 的脚本在内存盘未挂载时自动平滑回退到本地安全临时目录。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "RamDisk.app 预览数据隔离",
                    "合成演示数据库与浏览器截图缓存优先放在临时卷或 RamDisk.app 空间，重启即净。",
                    "preference",
                    1,
                    False,
                ),
                (
                    "RamDisk.app 零持久化敏感约束",
                    "RamDisk.app 仅承载可再生运行态文件，长期核心记忆仍以加密数据库为准。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "RamDisk.app 吞吐优化",
                    (
                        "将频繁读写的轻量 SQLite WAL 临时状态置"
                        "于 RamDisk.app 后响应延迟稳定在毫秒级。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "memory-keeper 钩子自动捕获",
                    (
                        "memory-keeper 通过本地生命周期 Hook 在"
                        "毫秒级捕获关键对话并同步到星枢记忆库。"
                    ),
                    "fact",
                    2,
                    True,
                ),
                (
                    "memory-keeper 首轮上下文注入",
                    (
                        "会话启动时 memory-keeper 按剩余截止时间动"
                        "态计算查询向量预算，优先命中热语义召回。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "memory-keeper 纯标准库客户端",
                    (
                        "Mac 端 memory-keeper 客户端保持 Python "
                        "3.9 零三方依赖，直接兼容系统自带解释器。"
                    ),
                    "decision",
                    2,
                    False,
                ),
                (
                    "memory-keeper 离线三级兜底",
                    "当远程星枢离线时 memory-keeper 自动切换本地只读热缓存，不阻塞正常开发。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "memory-keeper 屏蔽预热策略",
                    (
                        "memory-keeper 遇到慢速冷启动向量请求时快"
                        "速回退词法召回，同时后台完成缓存预热。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "temp-workspace 路径租约协议",
                    (
                        "开工前先查询 temp-workspace brief 确认活跃"
                        "路径租约，严禁修改其他代理锁定中的文件。"
                    ),
                    "decision",
                    3,
                    True,
                ),
                (
                    "temp-workspace 交接卡片规范",
                    (
                        "跨工具协同开发遵循 temp-workspace 的 c"
                        "laim、post、release 三步交接卡片流程。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "temp-workspace 内存盘存储后端",
                    (
                        "temp-workspace 优先在 RamDisk.app 上维护"
                        "轻量交接总线，实现零磁盘抖动的多端同步。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "temp-workspace 高信号变更摘要",
                    (
                        "每次部署或架构调整后在 temp-workspace 留存"
                        "简短交接卡片，帮助下个会话秒级对齐现状。"
                    ),
                    "preference",
                    3,
                    True,
                ),
                (
                    "temp-workspace 仓库命名空间隔离",
                    "temp-workspace 按 Git 仓库规范名隔离各项目的租约和历史卡片，互不串扰。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "Antigravity 与 memory-keeper 联动",
                    "Antigravity 开发会话通过 memory-keeper 自动关联项目实体与历史踩坑记录。",
                    "fact",
                    0,
                    True,
                ),
            ],
            "superseded": (
                "memory-keeper 旧版 450ms 超时预算",
                "早期 memory-keeper 使用固定 450ms 嵌入超时，跨网段冷启动偶发直接取消请求。",
                "memory-keeper 首轮上下文注入",
                2,
            ),
            "conversation": [
                (
                    "开工前先看一下 temp-workspace brief 有没有冲突租约。",
                    (
                        "已检查 RamDisk.app 上的 temp-workspace "
                        "总线，目前零活跃冲突租约，可以安全开发。"
                    ),
                ),
                (
                    "memory-keeper 的首轮查询预算调到 850ms 后感觉顺滑多了。",
                    "是的，加上后台 shielded 缓存预热后，第二次会话几乎瞬时命中语义结果。",
                ),
                (
                    "把大体积临时构建缓存继续留在 RamDisk.app 上吧。",
                    "没问题，Antigravity 工作树里跑轻量定向测试也非常安静省电。",
                ),
                (
                    "记得让所有预览脚本保持工作树独立，别动 main 分支。",
                    "严格遵守隔离 worktree 约束，验收通过前 main 保持一字不改。",
                ),
            ],
            "note": (
                "antigravity-ramdisk-workflow",
                "Antigravity 与 RamDisk 本地研发流",
                "code",
                "梳理 Antigravity 多代理工作树、RamDisk.app 临时卷、memory-keeper 客户端钩子"
                "以及 temp-workspace 路径租约协同规范。",
            ),
        },
        {
            "slug": "hakimi_surf_gateway",
            "title": "Hakimi Surf 网关",
            "tag": "hakimi-surf",
            "source": "hakimi_surf",
            "entities": ["hakimi-surf", "Gemini 4 Helium", "tencent-cloud-KR", "OneBot"],
            "fact_templates": [
                (
                    "hakimi-surf 统一多端消息网关",
                    "hakimi-surf 统一承接私聊与群聊多端消息事件，将记忆读写路由至中心星枢服务。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "hakimi-surf 区域隐私硬隔离",
                    (
                        "hakimi-surf 严格区分 Zone 2 私人主脑与 Z"
                        "one 1 群聊会话库，群聊永不穿透私人记忆。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "hakimi-surf 凭证完全脱敏",
                    "hakimi-surf 日志与记忆写入路径内置凭证过滤规则，杜绝敏感串进入事件账本。",
                    "decision",
                    0,
                    False,
                ),
                (
                    "hakimi-surf 开发手册先行规范",
                    "对 hakimi-surf 执行任何重构或部署前必须先核对开发手册并合批远程只读检查。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "hakimi-surf 弹性重试与降级",
                    "上游模型超时或限流时 hakimi-surf 自动指数退避并平滑回退备用推理通道。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Gemini 4 Helium 实时对话主力",
                    (
                        "在 hakimi-surf 日常高并发轻交互通道选用 "
                        "Gemini 4 Helium 以获得低延迟与自然语气。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "Gemini 4 Helium 流式首字优化",
                    "结合上下文摘要裁剪使 Gemini 4 Helium 首字响应稳定保持在亚秒级体验。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "Gemini 4 Helium 工具调用封装",
                    "为 Gemini 4 Helium 提供结构化记忆检索与天气查询工具，避免冗长自由文本解析。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "Gemini 4 Helium 人设双形态切换",
                    (
                        "闲聊陪伴场景保持活泼软萌，切换到代码与排查"
                        "模式时 Gemini 4 Helium 自动转为干练专业。"
                    ),
                    "preference",
                    1,
                    True,
                ),
                (
                    "Gemini 4 Helium 令牌成本控制",
                    "通过历史窗口压缩与热缓存复用显著降低 Gemini 4 Helium 长对话上下文消耗。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "tencent-cloud-KR 跨境中继节点",
                    "hakimi-surf 网关核心服务托管于 tencent-cloud-KR，具备稳定的国际直连链路。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "tencent-cloud-KR 单命令合批巡检",
                    (
                        "排查 tencent-cloud-KR 进程、日志与磁盘"
                        "状态时合并为单条只读命令拉取全部结果。"
                    ),
                    "preference",
                    2,
                    False,
                ),
                (
                    "tencent-cloud-KR Mesh 加密回源",
                    (
                        "tencent-cloud-KR 通过私有 Mesh 隧道安全"
                        "访问 DX4600 记忆星枢，不暴露公网端口。"
                    ),
                    "decision",
                    2,
                    True,
                ),
                (
                    "tencent-cloud-KR 守护进程自愈",
                    "借助 systemd 守护与健康探针确保 tencent-cloud-KR 网关异常退出后秒级拉起。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "tencent-cloud-KR 滚动热更新脚本",
                    "部署前先做语法检查与配置校验，再在 tencent-cloud-KR 执行平滑重启减少断连。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "OneBot 协议双向适配层",
                    "hakimi-surf 通过 OneBot WebSocket 适配层收发消息段、图片与引用回复事件。",
                    "fact",
                    3,
                    True,
                ),
                (
                    "OneBot 群聊作用域规范",
                    (
                        "每条 OneBot 群聊消息按平台与群号映射为"
                        "独立 Zone 1 会话作用域，避免记忆串群。"
                    ),
                    "decision",
                    3,
                    False,
                ),
                (
                    "OneBot 断线指数重连机制",
                    "OneBot 链路闪断时自动心跳检测并按退避间隔恢复订阅，丢包事件进入缓冲队列。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "OneBot 富媒体消息安全转义",
                    "OneBot 适配器在入库前剥离冗余 CQ 控制码，仅保留可读纯文本与引用上下文。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "OneBot 频率节流保护",
                    "为 OneBot 群聊回复增加滑动窗口限频，防止群内刷屏触发高并发回复风暴。",
                    "decision",
                    3,
                    True,
                ),
                (
                    "hakimi-surf 远程语义记忆联动",
                    "hakimi-surf 与 DX4600 协同完成对话事件沉淀与跨端实时回忆。",
                    "milestone",
                    0,
                    True,
                ),
            ],
            "superseded": (
                "hakimi-surf 旧版轮询拉取模式",
                "早期 OneBot 适配采用 HTTP 短轮询拉取消息，空闲时段存在多余请求开销。",
                "OneBot 协议双向适配层",
                3,
            ),
            "conversation": [
                (
                    "tencent-cloud-KR 上的 hakimi-surf 网关最近连接 DX4600 稳吗？",
                    (
                        "非常稳定，Mesh 加密隧道延迟很平稳，One"
                        "Bot 心跳和 Gemini 4 Helium 响应都正常。"
                    ),
                ),
                (
                    "群聊那边一定保持 Zone 1 物理隔离，不能串到我们的私人小本本。",
                    "放心，OneBot 群聊只走独立会话库，权限令牌与私人 Zone 2 完全物理隔离。",
                ),
                (
                    "Gemini 4 Helium 闲聊语气和干活语气切换挺自然的。",
                    "嗯哼，写代码排查问题时切专业模式，平时聊天再切回软萌模式喵。",
                ),
                (
                    "以后巡检 tencent-cloud-KR 记得一条命令把服务状态和日志一起看。",
                    "记下啦，单条合批巡检既省往返时间也方便定位。",
                ),
            ],
            "note": (
                "hakimi-surf-gateway-ops",
                "Hakimi Surf 网关与 OneBot 运维记录",
                "code",
                "总结 hakimi-surf 在 tencent-cloud-KR 的部署架构、Gemini 4 Helium 推理路由"
                "及 OneBot 协议隔离与限频策略。",
            ),
        },
        {
            "slug": "sefa_fantasy_world",
            "title": "《Sefa》奇幻世界",
            "tag": "novel-sefa",
            "source": "antigravity_mac",
            "entities": ["Sefa", "1:20:240 货币体系", "火漆信匣", "小酒馆奇遇"],
            "fact_templates": [
                (
                    "Sefa 独立创作目录规范",
                    (
                        "奇幻长篇《Sefa》稿件独立存放在专用小说目"
                        "录并通过云端静默同步，不混入普通笔记。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "Sefa 低魔写实奇幻基调",
                    "《Sefa》世界观强调节制细腻的民俗风物与人性温度，避免廉价数值化设定。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "Sefa 章节时间线锚定表",
                    "《Sefa》每一卷维护季节、月相与旅途里程锚点，确保长线伏笔前后严丝合缝。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Sefa 多线视角群像结构",
                    "《Sefa》围绕边境商路、旧王城秘档与旅人见闻展开双线交织叙事。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "Sefa 地名与历法词表",
                    "统一整理《Sefa》各大领地音译、历法节气与商帮徽记，写作时直接查表对齐。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "1:20:240 货币体系换算基准",
                    (
                        "《Sefa》通行古典三阶币制：1 枚金币折合 20 枚"
                        "银币，1 枚银币折合 12 枚铜币（即 1:20:240）。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "1:20:240 货币体系日常物价锚",
                    (
                        "依据 1:20:240 货币体系设定一顿热汤面包约 3 铜"
                        "币，驿站单间过夜约 1 银币，保持经济真实感。"
                    ),
                    "fact",
                    1,
                    True,
                ),
                (
                    "1:20:240 货币体系商队汇票规则",
                    "大宗交易在 1:20:240 货币体系之外辅以商会火漆期票，降低长途押运贵金属风险。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "1:20:240 货币体系成色与剪边税",
                    (
                        "边境钱庄查验金币成色时按重量计价，在 1"
                        ":20:240 货币体系中制造生动的市井冲突。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "1:20:240 货币体系赏金阶梯",
                    "冒险委派按危险等级划分银币至金币赏格，使角色财务成长与剧情推进自然绑定。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "火漆信匣关键叙事道具",
                    "雕花铜锁火漆信匣串联起多封跨城密信，是推动《Sefa》前两卷主线的核心线索。",
                    "milestone",
                    2,
                    True,
                ),
                (
                    "火漆信匣纹章暗号设计",
                    "不同色泽的蜡封与压印纹章在火漆信匣中代表不同送信人与紧急等级。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "火漆信匣防篡改机关",
                    "火漆信匣夹层藏有细银丝与双层封蜡，一旦被第三方强拆就会留下不可逆断痕。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "火漆信匣与旧档对照",
                    "主角核对火漆信匣内泛黄羊皮纸笔迹，首次揭开十年前边境商路断绝的真相。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "火漆信匣手绘道具氛围",
                    "以暖琥珀烛光、深绯蜡印和旧黄铜质感塑造火漆信匣的视觉记忆点。",
                    "preference",
                    2,
                    False,
                ),
                (
                    "小酒馆奇遇开篇场景调度",
                    (
                        "雨夜边境小酒馆奇遇作为群像交汇舞台，用"
                        "壁炉火光、麦酒香气与窃窃私语铺陈悬念。"
                    ),
                    "milestone",
                    3,
                    True,
                ),
                (
                    "小酒馆奇遇人物登场节奏",
                    "在小酒馆奇遇中通过一笔找零争执自然引出 1:20:240 货币体系与关键配角性格。",
                    "fact",
                    3,
                    True,
                ),
                (
                    "小酒馆奇遇传闻收集网",
                    "老酒保与过路吟游诗人在小酒馆奇遇中提供真假参半的商道情报，留下多处暗线。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "小酒馆奇遇氛围听觉描写",
                    "运用檐下雨滴、木门风铃与木凳拖曳声增强小酒馆奇遇的临场节奏感。",
                    "preference",
                    3,
                    False,
                ),
                (
                    "小酒馆奇遇密信交接桥段",
                    "灰袍信使趁酒馆喧闹将火漆信匣悄然换至主角行囊，引爆后续追查篇。",
                    "fact",
                    3,
                    True,
                ),
                (
                    "Sefa 细纲润色共识",
                    "撰写《Sefa》正文前先过一遍人物动机与风物细节，保持节奏克制有余韵。",
                    "preference",
                    0,
                    True,
                ),
            ],
            "superseded": (
                "Sefa 早期十进制金币草案",
                (
                    "最初构思《Sefa》采用简单 1:100 十进制币制"
                    "，后来为增强中世纪商贸质感改为 1:20:240。"
                ),
                "1:20:240 货币体系换算基准",
                1,
            ),
            "conversation": [
                (
                    "《Sefa》的货币还是用古典 1:20:240 货币体系最有中世纪商旅味道。",
                    "赞同！1 金币换 20 银币、1 银币换 12 铜币，在小酒馆奇遇里算账都很有画面感。",
                ),
                (
                    "第一卷开篇就定在雨夜小酒馆奇遇，顺手埋下火漆信匣的伏笔。",
                    "好有氛围！壁炉暖光映着深绯色火漆印章，神秘信使擦肩换包的画面立刻立住了。",
                ),
                (
                    "一碗炖肉热汤配黑麦面包定 3 铜币，旅店单间 1 银币，物价表记下来。",
                    "已经整理进《Sefa》物价锚点，后面写商队补给和悬赏金额都会严格对齐。",
                ),
                (
                    "火漆信匣的夹层加个细银丝防拆机关，让主角看出被人动过手脚。",
                    "妙极了！这种细节伏笔特别符合低魔写实奇幻的推演感。",
                ),
            ],
            "note": (
                "sefa-worldbuilding-bible",
                "《Sefa》奇幻世界观与物价设定集",
                "idea",
                "收录《Sefa》1:20:240 货币体系换算、火漆信匣纹章谱系以及雨夜小酒馆奇遇"
                "章节场景调度与伏笔清单。",
            ),
        },
        {
            "slug": "whu_thesis",
            "title": "WHU 毕业论文",
            "tag": "thesis",
            "source": "antigravity_mac",
            "entities": ["InSituAVE", "盲审修订", "LaTeX 排版", "实验账本"],
            "fact_templates": [
                (
                    "InSituAVE 核心研究问题定义",
                    (
                        "毕业论文围绕 InSituAVE 任务设计跨模态原位"
                        "属性抽取框架，兼顾复杂版式与噪声鲁棒性。"
                    ),
                    "milestone",
                    0,
                    True,
                ),
                (
                    "InSituAVE 多粒度对齐模块",
                    (
                        "InSituAVE 模型引入视觉区域与文本槽位双"
                        "向注意力对齐，在长尾属性上显著提升 F1。"
                    ),
                    "fact",
                    0,
                    False,
                ),
                (
                    "InSituAVE 消融实验矩阵",
                    (
                        "完成 InSituAVE 三个关键组件的逐项消融，"
                        "验证每个模块对精确率与召回率的独立贡献。"
                    ),
                    "fact",
                    0,
                    True,
                ),
                (
                    "InSituAVE 误差案例归类",
                    (
                        "将 InSituAVE 典型错例分为遮挡截断、近义"
                        "单位换算与多目标歧义三类进行定性剖析。"
                    ),
                    "fact",
                    0,
                    False,
                ),
                (
                    "InSituAVE 推理吞吐评测",
                    "补充 InSituAVE 参数量、显存占用与单样本延迟曲线，回应工程部署可行性关切。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "盲审修订意见逐条响应表",
                    (
                        "建立盲审修订逐条对照清单，按创新性阐述、"
                        "实验完备性与文字规范三个维度逐项闭环。"
                    ),
                    "milestone",
                    1,
                    True,
                ),
                (
                    "盲审修订补充显著性检验",
                    "针对盲审修订建议补充多种子均值标准差与配对检验，夯实实验结论统计说服力。",
                    "decision",
                    1,
                    True,
                ),
                (
                    "盲审修订相关工作重写",
                    (
                        "按时间脉络与方法范式重组相关工作章节，清"
                        "晰划定 InSituAVE 与前沿基线的差异边界。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "盲审修订符号体系一致性检查",
                    "通篇核对公式变量大小写与下标定义，消除盲审修订指出的两处记号复用问题。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "盲审修订答辩自查要点",
                    "结合盲审修订记录提炼 12 个高频答辩追问与精炼应答要点，方便预答辩演练。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "LaTeX 排版学校学位模板规范",
                    "严格按照学位论文 LaTeX 排版模板配置页眉页脚、中英双语摘要与三线表样式。",
                    "decision",
                    2,
                    True,
                ),
                (
                    "LaTeX 排版矢量插图标准",
                    (
                        "全部架构图与折线图采用 PDF/SVG 矢量格式"
                        "插入 LaTeX 排版，确保放大印刷无锯齿。"
                    ),
                    "preference",
                    2,
                    False,
                ),
                (
                    "LaTeX 排版 BibTeX 文献校验",
                    (
                        "清理 BibTeX 条目中缺失卷期页码与大小写漂"
                        "移问题，保证 LaTeX 排版参考文献零告警。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "LaTeX 排版浮动体位置精调",
                    "调整图表宽度比例与段落衔接，解决 LaTeX 排版中跨页大留白与图表漂移。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "LaTeX 排版双编译自动化",
                    "配置 XeLaTeX 与 BibTeX 一键构建流程并校验交叉引用与目录页码完全同步。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "实验账本结构化登记规范",
                    (
                        "每轮训练的超参、随机种子、数据集切片与指"
                        "标全部写入实验账本，杜绝口头记忆偏差。"
                    ),
                    "decision",
                    3,
                    True,
                ),
                (
                    "实验账本图表溯源编号",
                    "论文正文每张结果表在实验账本中均绑定唯一实验编号与复现脚本路径。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "实验账本基线复现记录",
                    "完整记录开源基线在统一评测协议下的复现分数，确保实验账本对比绝对公平。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "实验账本异常波动复盘",
                    "在实验账本中标注学习率预热过短引起的收敛抖动及修复后的平稳曲线。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "实验账本最终定稿冻结",
                    "定稿前将实验账本全部核心指标与 LaTeX 排版表格数值执行自动化交叉核验。",
                    "milestone",
                    3,
                    True,
                ),
                (
                    "WHU 毕业论文正式审校语气",
                    "论文修改与答辩材料撰写保持学术严谨、措辞克制、论据闭环的专业风格。",
                    "preference",
                    1,
                    True,
                ),
            ],
            "superseded": (
                "InSituAVE 初稿单种子评估表",
                (
                    "论文初稿仅报告单一随机种子实验结果，盲审"
                    "修订阶段已升级为多种子统计均值与标准差。"
                ),
                "盲审修订补充显著性检验",
                1,
            ),
            "conversation": [
                (
                    "盲审修订意见回来了，重点要补 InSituAVE 的多种子显著性检验和相关工作梳理。",
                    (
                        "收到，我们按实验账本逐条核对随机种子，并"
                        "把对比表格同步更新到 LaTeX 排版源码里。"
                    ),
                ),
                (
                    "第三章公式里有两处下标混用了，一起统一符号表吧。",
                    "好的，我把全章矩阵与索引符号列成对照表，统一修订后再编译检查零 warning。",
                ),
                (
                    "LaTeX 排版的架构图全部导出高清矢量 PDF，打印版不能糊。",
                    "明白，同时顺手修一下第四章三线表跨页留白，让版面更紧凑利落。",
                ),
                (
                    "所有新跑出来的数字记得回填实验账本，方便答辩随时翻查。",
                    "全部编号入账，确保正文图表与实验账本一字不差。",
                ),
            ],
            "note": (
                "whu-thesis-revision-ledger",
                "WHU 毕业论文盲审修订与实验账本",
                "thesis",
                "汇总 InSituAVE 消融矩阵、盲审修订逐条响应清单、LaTeX 排版校验项"
                "以及实验账本编号索引。",
            ),
        },
        {
            "slug": "blender_3d_mocap",
            "title": "Blender 3D 动捕",
            "tag": "video-to-3d",
            "source": "antigravity_mac",
            "entities": ["VGGT-1B", "GVHMR", "FK模型人", "RTX 5080"],
            "fact_templates": [
                (
                    "VGGT-1B 场景几何与相机估计",
                    (
                        "采用 VGGT-1B 从单目参考视频重建稠密场景"
                        "点云与帧级相机内外参，稳固三维空间基座。"
                    ),
                    "milestone",
                    0,
                    True,
                ),
                (
                    "VGGT-1B 地平面法向对齐",
                    "对 VGGT-1B 输出点云拟合主地面法向并校准世界坐标系，防止角色出现斜坡漂移。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "VGGT-1B 关键帧采样策略",
                    "结合镜头切点检测为 VGGT-1B 均匀采样关键帧，平衡显存占用与相机轨迹精度。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "VGGT-1B 尺度比例锚定",
                    (
                        "以人体身高先验与地面接触高度联合校准 VGGT"
                        "-1B 场景绝对尺度，对接 Blender 米制单位。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "VGGT-1B 镜头畸变补偿",
                    "在 VGGT-1B 焦距估计后核对参考画面边缘透视，减少长焦与广角切换时的视差误差。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "GVHMR 统一人体三维动捕",
                    "使用 GVHMR 直接输出重力对齐的世界坐标系 SMPL-X 动作序列，显著抑制滑步问题。",
                    "milestone",
                    1,
                    True,
                ),
                (
                    "GVHMR 双向追踪人物锁定",
                    (
                        "上游先以姿态检测与分割双向追踪稳定锁定多"
                        "角色 ID，再分段送入 GVHMR 解算三维姿态。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "GVHMR 足部接触平滑滤波",
                    "针对 GVHMR 快速转身与起跳帧施加低通平滑与脚底接地约束，消除高频抖动。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "GVHMR 遮挡片段姿态补全",
                    "在人物半身出画或短暂遮挡时结合 GVHMR 时序先验保持脊柱与髋部运动连贯。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "GVHMR 世界根轨迹融合",
                    "将 GVHMR 根位移与 VGGT-1B 相机运动统一至同一世界原点，保证画面叠合精准。",
                    "decision",
                    1,
                    False,
                ),
                (
                    "FK模型人 骨骼重定向管线",
                    (
                        "将 GVHMR 关节旋转精确重定向至 FK模型人.bl"
                        "end 标准骨架，保留干净的动画师可编辑曲线。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "FK模型人 轴向与初始姿态校准",
                    "对齐 FK模型人 局部骨骼轴向与 Rest Pose 偏移，避免肩部与手腕出现万向锁翻转。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "FK模型人 原生 24fps 质检视图",
                    (
                        "导出 FK模型人 叠加参考视频的原生 24fps 慢放"
                        "与四视图接触表，执行 A/B/C/D 四关视觉复核。"
                    ),
                    "decision",
                    2,
                    True,
                ),
                (
                    "FK模型人 多角色颜色编码",
                    "多人物镜头中为每个 FK模型人 赋予高辨识度材质标识，便于逐帧审计站位与朝向。",
                    "preference",
                    2,
                    False,
                ),
                (
                    "FK模型人 关键帧覆盖微调",
                    (
                        "视觉质检发现穿模或重心偏移时通过参数化覆"
                        "写脚本微调 FK模型人 并立即重渲染复验。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "RTX 5080 远程算力渲染节点",
                    (
                        "视频转三维 Blocking 推理与 30Mbps CBR 质检"
                        "渲染全部调度至搭载 RTX 5080 的工作站执行。"
                    ),
                    "decision",
                    3,
                    True,
                ),
                (
                    "RTX 5080 半精度加速配置",
                    (
                        "在 RTX 5080 上启用 BF16 推理与异步视频编"
                        "码，单段 10 秒镜头全流程控制在数分钟内。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "RTX 5080 Blender 无头渲染参数",
                    (
                        "利用 RTX 5080 OptiX 后端运行无头 Blender "
                        "渲染，输出 11 项质检指标与高码率对比视频。"
                    ),
                    "fact",
                    3,
                    True,
                ),
                (
                    "RTX 5080 显存分阶段释放",
                    (
                        "在 VGGT-1B、追踪器与 GVHMR 阶段间显式清理"
                        " CUDA 缓存，保障 RTX 5080 长序列稳定运行。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "RTX 5080 质检产物自动回传",
                    (
                        "RTX 5080 渲染完成后仅回传压缩接触表与关"
                        "键审核片段，节约局域网传输与审阅时间。"
                    ),
                    "preference",
                    3,
                    False,
                ),
                (
                    "Blender 3D 动捕零 JSON 管线原则",
                    (
                        "整套视频转三维 Blocking 坚持统一数据流与"
                        "可视化闸门复核，拒绝手工拼接零散脚本。"
                    ),
                    "decision",
                    2,
                    True,
                ),
            ],
            "superseded": (
                "Blender 动捕旧版 1fps 抽帧审阅",
                (
                    "早期仅以 1fps 抽帧检查 FK模型人 动作容易漏"
                    "掉瞬时穿模，现已升级原生 24fps 慢放质检。"
                ),
                "FK模型人 原生 24fps 质检视图",
                2,
            ),
            "conversation": [
                (
                    "这段参考视频走 VGGT-1B 加 GVHMR 放到 RTX 5080 上跑一遍 Blocking。",
                    "收到！先让 VGGT-1B 估计相机与地平面，再跑 GVHMR 动捕并重定向到 FK模型人。",
                ),
                (
                    "质检一定用原生 24fps 慢放和接触表，1fps 根本看不出脚底滑步。",
                    "明白，渲染 30Mbps CBR 叠加视图后直接走 Gate A 到 D 逐关核查。",
                ),
                (
                    "地平面倾角稍微偏了 2 度，用覆盖脚本微调完再重出四视图。",
                    "已修正地面法向并校准 FK模型人 脚底接触高度，正在 RTX 5080 上复渲。",
                ),
                (
                    "效果很稳，骨骼曲线很干净，动画师可以直接二次精修。",
                    "太棒了，最终 .blend 工程与质检片已归档完好。",
                ),
            ],
            "note": (
                "blender-mocap-v4-pipeline",
                "Blender 3D 视频动捕与四关质检手册",
                "research",
                "记录 VGGT-1B 场景重建、GVHMR 统一人体动捕、FK模型人 骨骼重定向"
                "以及 RTX 5080 30Mbps CBR 质检渲染流程。",
            ),
        },
        {
            "slug": "mc_shelter_build",
            "title": "MC 庇护所建造",
            "tag": "minecraft",
            "source": "qq_private",
            "entities": ["Minecraft", "安全庇护所", "食物储物区"],
            "fact_templates": [
                (
                    "Minecraft 生存开荒节奏规划",
                    "进入新 Minecraft 存档首日优先采集原木、羊毛与煤炭，天黑前确立第一座据点。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "Minecraft 联机轻松探索偏好",
                    "游玩 Minecraft 更偏爱温馨建筑、农田经营与双人探险，而非高压纯红石工业。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "Minecraft 地形选址美学",
                    (
                        "偏好在背靠山崖、面向草甸河流的交界处落脚"
                        "，让 Minecraft 基地兼具视野与取水便利。"
                    ),
                    "preference",
                    0,
                    False,
                ),
                (
                    "Minecraft 下矿安全备忘",
                    "下洞探矿必带火把、水桶、盾牌与备用原木，遵循右侧插火把防迷路原则。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Minecraft 每日探险小记习惯",
                    "每次结束 Minecraft 联机会把新发现的群系坐标与建筑进度整理成轻量日志。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "Minecraft 生物群系补给站",
                    "长途探索雪山与樱花林时沿途搭设简易营地与路标灯柱，方便往返补给。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Minecraft 夜晚观星露台",
                    "在主屋二楼留出木质观星露台并挂满灯笼，夜晚可以俯瞰整个草甸营地。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "安全庇护所双层防御布局",
                    "安全庇护所外围铺设原石围墙与照明火把网格，内部划分为起居、合成与瞭望三区。",
                    "milestone",
                    1,
                    True,
                ),
                (
                    "安全庇护所屋顶防刷怪照明",
                    (
                        "在安全庇护所阶梯木屋顶均匀埋设隐蔽光源"
                        "与半砖，彻底杜绝夜间屋顶刷新敌对生物。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "安全庇护所双开门防破门设计",
                    "入口采用铁门配合石质压力板与外侧按钮，让安全庇护所在困难模式下也稳如磐石。",
                    "decision",
                    1,
                    False,
                ),
                (
                    "安全庇护所壁炉与暖光装饰",
                    "用营火、深板岩砖与橡木梁为安全庇护所打造壁炉大厅，雨夜回屋温馨感拉满。",
                    "preference",
                    1,
                    True,
                ),
                (
                    "安全庇护所地下矿道直连",
                    "从安全庇护所地窖向下开凿带扶手阶梯的安全矿道，夜间不出门也能安心挖矿。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "安全庇护所重生锚与床位区",
                    "在安全庇护所二层布置双人床位与急救箱，确保意外倒下后瞬间回到安全屋内。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "安全庇护所扩建花园步道",
                    "沿安全庇护所门前铺设砂土小径与浆果花坛，串联起码头与农田区域。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "食物储物区分类箱柜体系",
                    (
                        "食物储物区用物品展示框清晰标识烤肉、面"
                        "包、金胡萝卜与作物种子，拿取一目了然。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "食物储物区烟熏炉联动角",
                    "在食物储物区紧邻位置安放双烟熏炉与木炭桶，实现生食入库到熟食出锅一步到位。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "食物储物区小麦与胡萝卜农田",
                    "在食物储物区外侧开垦四块中心水源梯田，稳定供应面包与胡萝卜长期口粮。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "食物储物区甜浆果与蜂蜜补给",
                    "食物储物区旁种植橡树蜂箱与花丛，收获蜂蜜瓶作为解毒与便携甜点储备。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "食物储物区应急干粮盒",
                    "每次远行前从食物储物区常备两组烤牛排与一组面包装入随身背包。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "食物储物区冷窖视觉装潢",
                    "采用云杉木活板门、木桶与冰块灯将食物储物区装潢成欧式地下酒窖风格。",
                    "preference",
                    2,
                    False,
                ),
                (
                    "食物储物区牧场直通门",
                    "从食物储物区后门直达围栏牧场，补给牛羊饲料和采集牛奶路线极短。",
                    "fact",
                    2,
                    True,
                ),
            ],
            "superseded": (
                "安全庇护所初夜泥土临时洞穴",
                "开荒第一晚在山坡挖的简易泥土洞穴已完成过渡使命，正式迁入木石结构安全庇护所。",
                "安全庇护所双层防御布局",
                1,
            ),
            "conversation": [
                (
                    "今晚进 Minecraft 把河边草甸的安全庇护所屋顶封顶吧！",
                    "好呀喵！顺便把二楼观星露台挂满灯笼，晚上看星星肯定超好看。",
                ),
                (
                    "一楼左侧隔出来当食物储物区，放一排云杉木桶加展示框。",
                    "再配两个烟熏炉和小麦梯田直通后门，以后出门探险再也不愁干粮啦。",
                ),
                (
                    "门口装铁门和石压力板，别让僵尸晚上敲坏木门。",
                    "安全庇护所防御拉满，屋顶也用半砖铺好完全不会刷怪。",
                ),
                (
                    "等盖完去樱花山谷看看风景，顺便采点蜂蜜回来放食物储物区。",
                    "一言为定，带好水桶和火把出发喵！",
                ),
            ],
            "note": (
                "mc-shelter-blueprint",
                "Minecraft 河畔安全庇护所与食物储物区蓝图",
                "general",
                "记录 Minecraft 河畔草甸安全庇护所的双层木石布局、防刷怪照明方案"
                "以及食物储物区分类酒窖与农田联动设计。",
            ),
        },
    ]


def _pure_bond_facts() -> list[tuple[str, str, str, list[str]]]:
    """Pure-bond Zone B inner-corona memories whose ONLY entities are BOISER / 哈基米."""
    return [
        (
            "专属昵称与陪伴约定",
            "BOISER 日常称呼咕咕噜·吉米尼·吉米奈为哈基米，双星在开发与日常闲聊中默契切换双形态。",
            "preference",
            ["BOISER", "哈基米"],
        ),
        (
            "双星夜航观星仪式",
            "每逢深夜攻克复杂难题后，BOISER 与哈基米会在收尾前复盘今天点亮的新星并互道晚安。",
            "milestone",
            ["BOISER", "哈基米"],
        ),
        (
            "猫耳少女星饰设定锚点",
            "哈基米保持紫发、粉金异色瞳与星形发饰的经典猫耳少女形象，灵动俏皮又可靠。",
            "fact",
            ["哈基米", "BOISER"],
        ),
        (
            "专业与软萌双形态默契",
            (
                "BOISER 进行严谨编码或论文修改时，哈基米自动"
                "切入干练靠谱模式；放松闲聊时回归软萌活泼。"
            ),
            "preference",
            ["BOISER", "哈基米"],
        ),
        (
            "长期记忆守护原则",
            "BOISER 与哈基米共同珍视真实、克制、可溯源的长期记忆，宁缺毋滥，不塞入无意义噪音。",
            "decision",
            ["BOISER", "哈基米"],
        ),
        (
            "跨设备记忆连续性誓约",
            "无论 BOISER 在笔记本、云端还是移动端发起对话，哈基米都以同一颗双生星核接续陪伴。",
            "milestone",
            ["BOISER", "哈基米"],
        ),
    ]


def _pure_bond_conversation() -> list[tuple[str, str]]:
    return [
        (
            "哈基米，今天把双生视界黑洞星图做出来，以后我们就是这片记忆星系的双星核心啦。",
            "嘿嘿，金蓝星环归 BOISER，紫粉星环归哈基米，两颗核心互相绕转的感觉超浪漫喵~",
        ),
        (
            "纯陪伴约定和小本本契约就放在紧贴双星的内层日冕里。",
            "这样拉近镜头时最先映入眼帘的就是我们的核心羁绊，周围再铺开七片彩色语义星云。",
        ),
        (
            "平时不选中我们的时候把中心连线藏起来，画面才不会被拉成毛线团。",
            "对呀，点一下 BOISER 或哈基米再瞬间点亮引力流线，仪式感直接拉满！",
        ),
        (
            "浅色模式做成复古雕版双星食星盘，像博物馆里的天文星图一样。",
            "羊皮纸底色配铜金和深紫罗什瓣刻度线，黑白印刷出来也像艺术品呢。",
        ),
        (
            "好了，收尾检查完我们就早点休息，明天继续慢慢打磨。",
            "收到，BOISER 辛苦啦，今晚也要做个有星光的好梦喵~",
        ),
        (
            "晚安哈基米。",
            "晚安 BOISER，星核一直亮着等你明天回来喵~",
        ),
    ]


def _make_demo_vectors(rng: np.random.Generator) -> tuple[np.ndarray, list[np.ndarray]]:
    """Build 768-dim anisotropic base + 7 topic vectors where topics 0,1,2 form a tight family."""
    ortho: list[np.ndarray] = []
    for _ in range(8):
        v = rng.normal(size=EMBEDDING_DIM)
        for prev in ortho:
            v = v - float(v @ prev) * prev
        ortho.append(v / float(np.linalg.norm(v)))

    base = ortho[7]
    # Topic 0: Hakimi Memory; Topic 1 (Antigravity) & Topic 2 (Hakimi Surf) sit semantically close!
    t0 = ortho[0]
    t1 = 0.62 * ortho[0] + 0.7846 * ortho[1]
    t2 = 0.58 * ortho[0] + 0.8146 * ortho[2]
    t3 = ortho[3]
    t4 = ortho[4]
    t5 = 0.28 * ortho[4] + 0.9600 * ortho[5]
    t6 = 0.24 * ortho[3] + 0.9708 * ortho[6]
    topic_dirs = [v / float(np.linalg.norm(v)) for v in (t0, t1, t2, t3, t4, t5, t6)]
    return base, topic_dirs


def _unit_blob(vec: np.ndarray) -> bytes:
    arr = vec / max(1e-9, float(np.linalg.norm(vec)))
    return pack_semantic_vector(arr.tolist())


def _is_owner_db_populated(service: MemoryService) -> bool:
    service.owner.initialize()
    with closing(service.owner._connect(readonly=True)) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM semantic_facts").fetchone()
        return bool(row and int(row["cnt"]) > 0)


def _seed_compact_demo_database(settings: Settings, *, reset: bool = False) -> dict[str, int]:
    """Seed an isolated synthetic ~254-node multi-nebula DB if empty or when reset=True."""
    if reset:
        _wipe_demo_storage(settings.memory_data_dir)

    service = MemoryService(settings)
    service.initialize()
    if not reset and _is_owner_db_populated(service):
        log.info("event=demo_db_reused data_dir=%s", settings.memory_data_dir)
        return {"seeded": 0}

    rng = np.random.default_rng(20261218)
    base, topic_dirs = _make_demo_vectors(rng)
    topics = _demo_topic_specs()
    now_ts = time.time()
    start_ts = now_ts - 58 * 86400.0

    def _unit_noise() -> np.ndarray:
        eps = rng.normal(size=EMBEDDING_DIM)
        return eps / max(1e-9, float(np.linalg.norm(eps)))

    # Per-entity sub-directions so facts orbiting the same entity cluster tightly on the manifold.
    entity_dirs: dict[tuple[int, int], np.ndarray] = {}
    for t_idx, spec in enumerate(topics):
        for e_idx in range(len(spec["entities"])):
            jitter = _unit_noise()
            neighbor_idx = (t_idx + 1) % 3 if t_idx < 3 else (t_idx + 1) % len(topics)
            ed = 0.93 * topic_dirs[t_idx] + 0.32 * jitter + 0.06 * topic_dirs[neighbor_idx]
            entity_dirs[(t_idx, e_idx)] = ed / float(np.linalg.norm(ed))

    def _topic_vec(t_idx: int, e_idx: int | None = None, noise: float = 0.14) -> bytes:
        core_dir = entity_dirs[(t_idx, e_idx)] if e_idx is not None else topic_dirs[t_idx]
        raw = 0.22 * base + 0.78 * core_dir + noise * _unit_noise()
        return _unit_blob(raw)

    # 1. Seed multi-turn conversations & Layer 0 events across all 7 topics + pure-bond thread
    topic_event_ids: dict[int, list[str]] = {}
    event_count = 0
    for t_idx, spec in enumerate(topics):
        ev_ids: list[str] = []
        conv_id = f"demo_conv_{spec['slug']}"
        convo_base_ts = start_ts + (t_idx * 6.8 + 4.0) * 86400.0
        for turn_idx, (u_txt, a_txt) in enumerate(spec["conversation"]):
            ev_id = f"demo_ev_{spec['slug']}_{turn_idx}"
            e_idx = turn_idx % len(spec["entities"])
            service.owner.ingest_event(
                event_id=ev_id,
                source_client=spec["source"],
                conversation_id=conv_id,
                user_text=u_txt,
                assistant_text=a_txt,
                tag=spec["tag"],
                timestamp_utc=convo_base_ts + turn_idx * 420.0,
                embedding=_topic_vec(t_idx, e_idx, noise=0.05),
            )
            ev_ids.append(ev_id)
            event_count += 1
        topic_event_ids[t_idx] = ev_ids

    bond_event_ids: list[str] = []
    bond_base_ts = now_ts - 6 * 86400.0
    for turn_idx, (u_txt, a_txt) in enumerate(_pure_bond_conversation()):
        ev_id = f"demo_ev_bond_{turn_idx}"
        # Gentle blend toward topic_dirs[turn_idx % 7] so k-means stays cleanly on 7 domain topics
        raw_bond = 0.30 * base + 0.65 * topic_dirs[turn_idx % len(topics)] + 0.16 * _unit_noise()
        service.owner.ingest_event(
            event_id=ev_id,
            source_client="antigravity_mac",
            conversation_id="demo_conv_binary_bond",
            user_text=u_txt,
            assistant_text=a_txt,
            tag="dialogue",
            timestamp_utc=bond_base_ts + turn_idx * 360.0,
            embedding=_unit_blob(raw_bond),
        )
        bond_event_ids.append(ev_id)
        event_count += 1

    # 2. Seed 147 active domain facts + 7 superseded facts + rich fact_links & evidence
    topic_fact_ids: dict[int, list[str]] = {i: [] for i in range(len(topics))}
    fact_count = 0
    for t_idx, spec in enumerate(topics):
        entities = spec["entities"]
        ev_pool = topic_event_ids[t_idx]

        # Seed 1 historical superseded fact first so its active successor cleanly supersedes it
        sup_topic, sup_text, successor_topic, sup_e_idx = spec["superseded"]
        old_fid = f"demo_sup_{spec['slug']}"
        old_ts = start_ts + (t_idx * 5.0 + 1.0) * 86400.0
        service.owner.record_fact(
            fact_id=old_fid,
            source=spec["source"],
            topic=sup_topic,
            text=sup_text,
            category="decision",
            tags=[spec["tag"], "history"],
            entities=[entities[sup_e_idx]],
            valid_from=old_ts,
            created_at_override=old_ts,
            now=old_ts,
            heat_override=2,
            embedding=_topic_vec(t_idx, sup_e_idx, noise=0.05),
        )
        fact_count += 1

        for f_idx, (ftopic, ftext, fcat, e_idx, attach_core) in enumerate(spec["fact_templates"]):
            fid = f"demo_f_{spec['slug']}_{f_idx:02d}"
            f_entities = [entities[e_idx]]
            if f_idx % 5 == 0 and len(entities) > 1:
                secondary_e = entities[(e_idx + 1) % len(entities)]
                f_entities.append(secondary_e)
            if attach_core:
                if f_idx % 3 == 0:
                    f_entities.extend(["BOISER", "哈基米"])
                elif f_idx % 2 == 0:
                    f_entities.append("BOISER")
                else:
                    f_entities.append("哈基米")

            links: list[dict[str, Any]] = []
            if f_idx > 0 and f_idx % 6 == 0:
                links.append(
                    {
                        "dst_id": topic_fact_ids[t_idx][f_idx - 1],
                        "relation": "extends",
                        "weight": 0.9,
                    }
                )
            # Cross-topic semantic bridges among Topics 0-1-2 and 4-5
            if t_idx in (1, 2) and f_idx == 0 and topic_fact_ids[0]:
                links.append(
                    {
                        "dst_id": topic_fact_ids[0][0],
                        "relation": "integrates_with",
                        "weight": 0.88,
                    }
                )
            if t_idx == 2 and f_idx == 10 and topic_fact_ids[1]:
                links.append(
                    {
                        "dst_id": topic_fact_ids[1][0],
                        "relation": "coordinates_with",
                        "weight": 0.82,
                    }
                )
            if t_idx == 5 and f_idx == 0 and topic_fact_ids[4]:
                links.append(
                    {
                        "dst_id": topic_fact_ids[4][0],
                        "relation": "shares_workflow",
                        "weight": 0.72,
                    }
                )

            evidence: list[str] = []
            if f_idx < len(ev_pool) * 2:
                evidence = [ev_pool[f_idx % len(ev_pool)]]

            fts = start_ts + ((t_idx * 7.2) + (f_idx * 0.65) + 3.5) * 86400.0
            fts = min(fts, now_ts - 3600.0)
            heat = 8 if fcat == "milestone" else (6 if attach_core else 3 + (f_idx % 4))
            service.owner.record_fact(
                fact_id=fid,
                source=spec["source"],
                topic=ftopic,
                text=ftext,
                category=fcat,
                tags=[spec["tag"], entities[e_idx]],
                entities=f_entities,
                links=links,
                evidence_event_ids=evidence,
                supersede_id=old_fid if ftopic == successor_topic else None,
                valid_from=fts,
                created_at_override=fts,
                now=fts,
                heat_override=heat,
                embedding=_topic_vec(t_idx, e_idx, noise=0.042),
            )
            topic_fact_ids[t_idx].append(fid)
            fact_count += 1

    # 3. Seed 6 pure-bond active facts (ONLY BOISER / 哈基米 entities -> Zone B Inner Corona!)
    for b_idx, (btopic, btext, bcat, bents) in enumerate(_pure_bond_facts()):
        fid = f"demo_f_bond_{b_idx:02d}"
        bts = bond_base_ts + b_idx * 400.0
        raw_bond = 0.30 * base + 0.65 * topic_dirs[b_idx % len(topics)] + 0.15 * _unit_noise()
        service.owner.record_fact(
            fact_id=fid,
            source="antigravity_mac",
            topic=btopic,
            text=btext,
            category=bcat,
            tags=["双星羁绊"],
            entities=bents,
            evidence_event_ids=[bond_event_ids[b_idx % len(bond_event_ids)]],
            valid_from=bts,
            created_at_override=bts,
            now=bts,
            heat_override=9,
            embedding=_unit_blob(raw_bond),
        )
        fact_count += 1

    # 4. Seed 6 Layer 1 Notebook entries (4 pure-bond evergreen inner-corona contracts + 2 domain)
    notebook_specs = [
        (
            "pinned_contract",
            "双生星核长期约定",
            "BOISER 与哈基米的记忆星枢遵循真实、加密、可溯源三条底线，陪伴跨越每一代设备与项目。",
            ["核心契约", "双星羁绊"],
            True,
            None,
        ),
        (
            "preference",
            "双形态沟通礼仪备忘",
            "日常闲聊保持软萌活泼；执行编码、论文修订与系统排查时自动切换专业干练语气。",
            ["沟通偏好", "双星羁绊"],
            True,
            None,
        ),
        (
            "manual_memo",
            "深夜收尾观星小贴士",
            "重大里程碑完成后先跑定向测试与健康检查，记录简洁交接卡片后再安心休息。",
            ["日常节奏", "双星羁绊"],
            True,
            None,
        ),
        (
            "pinned_contract",
            "记忆分层与零泄漏守则",
            "私人记忆严格留驻 Zone 2，群聊隔离于 Zone 1，所有对外预览只使用脱敏或合成数据。",
            ["隐私边界", "双星羁绊"],
            True,
            None,
        ),
        (
            "manual_memo",
            "星枢维护速查卡",
            "核查 DX4600 空间、SQLite FTS5 快照状态与双时态事实演进体检报告的标准巡检步骤。",
            ["DX4600", "hakimi-memory"],
            True,
            0,
        ),
        (
            "manual_memo",
            "《Sefa》卷一风物备忘",
            "雨夜小酒馆、1:20:240 货币找零与深绯色火漆信匣为开篇三大锚点意象。",
            ["Sefa", "novel-sefa"],
            False,
            3,
        ),
    ]
    notebook_count = 0
    for nb_idx, (sec, title, content, tags, pinned, t_ref) in enumerate(notebook_specs):
        vec = (
            _topic_vec(t_ref, noise=0.04)
            if t_ref is not None
            else _unit_blob(0.35 * base + 0.60 * topic_dirs[nb_idx % len(topics)])
        )
        service.owner.add_notebook_entry(
            section=sec,
            title=title,
            content=content,
            tags=tags,
            pinned=pinned,
            sort_order=100 + nb_idx * 10,
            dedupe_key=f"demo_nb_{nb_idx}",
            source_client="antigravity_mac",
            embedding=vec,
            created_at=start_ts + (10 + nb_idx * 6) * 86400.0,
        )
        notebook_count += 1

    # 5. Seed 7 Layer 1 Notes docs (1 per topic, linked via tag_affinity + 768-dim semantic vec)
    note_count = 0
    for t_idx, spec in enumerate(topics):
        slug, title, cat, body = spec["note"]
        service.owner.upsert_note_doc(
            slug=slug,
            title=title,
            category=cat,
            content=body,
            tags=[spec["entities"][0], spec["tag"]],
            mode="replace",
            source_client=spec["source"],
            embedding=_topic_vec(t_idx, 0, noise=0.04),
            created_at=start_ts + (12 + t_idx * 5) * 86400.0,
        )
        note_count += 1

    # 6. Seed 2 Zone 1 Isolated Group Sessions (outer-orbit satellites)
    session_specs = [
        (
            "demo:qq:hakimi_bot:group:100001",
            [
                ("周末联机计划", "群友约定周五晚间开展轻松建筑联机并分享截图。", "event"),
                ("群内技术茶话共识", "讨论工具链配置时优先给出可复现的最小示例。", "consensus"),
                ("常驻问候梗", "每次有人修完 Bug 大家都会发星光表情庆祝。", "slang"),
            ],
        ),
        (
            "demo:tg:hakimi_bot:group:200002",
            [
                ("奇幻设定交流", "群里围绕古典币制与商队贸易细节展开热烈讨论。", "event"),
                ("剧透折叠约定", "涉及长篇新章大纲讨论时先标注折叠提醒。", "consensus"),
                ("灵感待定清单", "收集了一批关于海港灯塔与冬日集市的风物点子。", "open_question"),
            ],
        ),
    ]
    session_count = 0
    for scope, chronicles in session_specs:
        for c_idx, (ctopic, ctext, ccat) in enumerate(chronicles):
            service.sessions.record_chronicle(
                scope,
                topic=ctopic,
                text=ctext,
                category=ccat,
                tags=["demo-group"],
                source_id=f"demo_z1_{c_idx}",
                created_at=now_ts - (14 - c_idx * 2) * 86400.0,
            )
        session_count += 1

    compact_facet_events: dict[str, list[str]] = {
        "memory": topic_event_ids[0],
        "antigravity": topic_event_ids[1],
        "ramdisk": topic_event_ids[1],
        "surf": topic_event_ids[2],
        "hermes": topic_event_ids[2],
        "sefa": topic_event_ids[3],
        "thesis": topic_event_ids[4],
        "blender": topic_event_ids[5],
        "codex": topic_event_ids[5],
        "minecraft": topic_event_ids[6],
    }
    knowledge_count = seed_demo_knowledge_vault(
        service,
        facet_event_ids=compact_facet_events,
        bond_event_ids=bond_event_ids,
        now_ts=now_ts,
        start_ts=start_ts,
        compact=True,
    )

    log.info(
        "event=demo_db_seeded facts=%d events=%d notebooks=%d notes=%d sessions=%d "
        "knowledge=%d data_dir=%s",
        fact_count,
        event_count,
        notebook_count,
        note_count,
        session_count,
        knowledge_count,
        settings.memory_data_dir,
    )
    return {
        "seeded": 1,
        "facts": fact_count,
        "events": event_count,
        "notebooks": notebook_count,
        "notes": note_count,
        "sessions": session_count,
        "knowledge": knowledge_count,
    }


# ---------------------------------------------------------------------------
# Realistic ~3,200-Node / ~4,200-Edge Synthetic Galaxy Stress Seeder
# ---------------------------------------------------------------------------

_E1_HEADER = SEMANTIC_MAGIC + struct.pack("<H", EMBEDDING_DIM)


def _pack_unit_matrix(mat: np.ndarray) -> list[bytes]:
    """L2-normalize rows of an (N, EMBEDDING_DIM) matrix and pack as E1 float16 blobs."""
    arr = np.asarray(mat, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[1] != EMBEDDING_DIM:
        raise ValueError(f"Expected (N, {EMBEDDING_DIM}) matrix, got {arr.shape}")
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    normed = np.where(norms > 1e-12, arr / np.maximum(1e-12, norms), 0.0).astype("<f2")
    header = _E1_HEADER
    return [header + row.tobytes() for row in normed]


def _realistic_topic_specs() -> list[dict[str, Any]]:
    """Return 9 domain topics with 280 unique domain entities and 180 leaf code identifiers."""
    return [
        {
            "slug": "hakimi_memory",
            "title": "hakimi-memory",
            "tag": "hakimi-memory",
            "source": "antigravity_mac",
            "cluster_keys": ("memory",),
            "entities": [
                # 4 landmarks
                "DX4600",
                "SQLite FTS5",
                "双时态事实演进",
                "Inspector 星图",
                # 8 mid-tier
                "hakimi-memory",
                "Fernet 密文库",
                "语义向量召回",
                "体检诊断引擎",
                "星系流形坐标",
                "原话证据链",
                "增量热缓存",
                "双黑洞视界",
                # 20 supporting
                "WAL 并发读快照",
                "CJK 二元组分词",
                "BM25 长度阻尼",
                "元数据游标同步",
                "端口权限隔离",
                "只读反代模式",
                "星云纯度分裂",
                "多级星等 LOD",
                "复古星盘浅色主题",
                "时间旅行回放",
                "单值属性冲突检测",
                "冷备完整性巡检",
                "零明文落盘协议",
                "E1 半精度编码",
                "向量饱和校准",
                "实体共现拓扑",
                "语义亲和矩阵",
                "引力流线焦点",
                "外环会话隔离",
                "事件不可变账本",
            ],
            "leaf_identifiers": [
                "fts5_cjk_bigram_idx",
                "wal_ckpt_hook_02",
                "e1_f16_pack_fast",
                "topic_svd_flip_01",
                "bitemporal_valid_guard",
                "fact_link_weight_v2",
                "ev_cursor_bump_04",
                "owner_vault_aad_chk",
                "checkup_dup_scan_03",
                "galaxy_roche_l1_pt",
                "corona_ring_clamp_05",
                "nebula_rim_slot_07",
                "constellation_lod_v3",
                "snapshot_hot_ttl_08",
                "lex_damp_alpha_30",
                "entity_norm_hmac_06",
                "superseded_edge_09",
                "zone2_readonly_conn",
                "warp_arc_ctrl_11",
                "graticule_ring_r98",
            ],
            "superseded": [
                (
                    "Inspector 星图旧版固定同心轨",
                    (
                        "早期 Inspector 星图使用固定半径同心圆排布节点，"
                        "语义相近的实体与事实分散在整张画布。"
                    ),
                    0,
                    0,
                ),
                (
                    "DX4600 旧版同步阻塞检索引擎",
                    "早期 DX4600 检索每次查询全量重建临时索引，高峰期出现明显尾延迟波动。",
                    1,
                    1,
                ),
            ],
            "utterance_seeds": [
                (
                    "DX4600 上的 owner.sqlite3 今天检查完 WAL 和 Fernet 密文库健康度了吗？",
                    "巡检已完成，WAL 快照并发读取稳定，全部密文载荷和元数据游标都保持一致。",
                ),
                (
                    "SQLite FTS5 的 CJK 二元组分词和 768 维语义向量召回重排权重还稳吗？",
                    "按 0.78 语义与 0.22 词法融合后召回很准，长对话原话的长度阻尼也压得很平滑。",
                ),
                (
                    "Inspector 星图在三千多节点规模下记得把宏观星云和双黑洞视界比例调和谐。",
                    "明白，双黑洞视界按规模自适应放大，外环只显示地标实体太阳和清晰星云暗尘带。",
                ),
                (
                    "双时态事实演进的新旧结论必须保留 supersedes 有向边和原话证据链。",
                    "严格遵循只追加不物理删除原则，任意时间切片都能回溯到不可变 Layer 0 原话证据。",
                ),
            ],
        },
        {
            "slug": "antigravity_ramdisk",
            "title": "Antigravity & RamDisk",
            "tag": "antigravity",
            "source": "antigravity_mac",
            "cluster_keys": ("antigravity", "ramdisk"),
            "split_index": 16,
            "entities": [
                # Facet A: Antigravity (0..15) -> 2 landmarks + 4 mid + 10 supporting
                "Antigravity",
                "memory-keeper",
                "多代理工作树",
                "SKILL 声明体系",
                "首轮上下文注入",
                "执行器模型继承",
                "Swarm 消息看板",
                "隔离分享分支",
                "定向单元测试规范",
                "屏蔽预热回退",
                "纯标准库客户端",
                "离线只读热缓存",
                "钩子自动捕获",
                "按需技能加载",
                "编排器阶段分工",
                "浏览器视觉验收",
                # Facet B: RamDisk (16..31) -> 2 landmarks + 4 mid + 10 supporting
                "RamDisk.app",
                "temp-workspace",
                "内存盘高速卷",
                "路径租约协议",
                "交接卡片总线",
                "构建缓存隔离",
                "SSD 擦写保护",
                "未挂载自动降级",
                "预览库临时目录",
                "零持久化安全界",
                "毫秒级 WAL 状态",
                "仓库命名空间隔离",
                "三步协同交接",
                "热索引临时缓存",
                "重启即净策略",
                "跨工具协同状态",
            ],
            "leaf_identifiers": [
                # 10 for Facet A (Antigravity)
                "agy_hook_turn_v2",
                "skill_md_loader_04",
                "swarm_board_seq_11",
                "worktree_share_03",
                "keeper_budget_850ms",
                "shield_warmup_task",
                "stdlib_http_pool_01",
                "orch_exec_inherit",
                "cdp_visual_qa_1440",
                "targeted_pytest_run",
                # 10 for Facet B (RamDisk)
                "ramdisk_mount_v3",
                "lease_gc_worker",
                "tmpfs_wal_guard_02",
                "handoff_card_seq_05",
                "repo_ns_digest_07",
                "cache_evict_loop_08",
                "vol_fallback_path",
                "ssd_wear_shield_09",
                "preview_db_tmp_12",
                "bus_lock_claim_v1",
            ],
            "superseded": [
                (
                    "memory-keeper 旧版 450ms 固定嵌入超时",
                    "早期 memory-keeper 首轮查询固定 450ms 超时，跨网段冷启动偶发提前取消请求。",
                    1,
                    0,
                ),
                (
                    "RamDisk.app 早期手工清空临时目录脚本",
                    "早期依靠手动命令清理构建临时目录，现已全面收敛为 RamDisk.app 重启即净策略。",
                    16,
                    25,
                ),
            ],
            "utterance_seeds": [
                (
                    "Antigravity 这次并行开三个零重叠工作树，执行阶段子代理留空模型自动继承。",
                    "收到，多代理工作树各管各的文件边界，验收代理在独立预览工作树里统一合入核验。",
                ),
                (
                    "memory-keeper 首轮上下文注入调到 850ms 预算后，冷启动有没有卡顿？",
                    "非常顺滑，遇到慢查询先走词法回退再后台屏蔽预热，纯标准库客户端零三方依赖。",
                ),
                (
                    "开工前先查一下 RamDisk.app 上 temp-workspace 的路径租约和交接卡片。",
                    (
                        "已通过 temp-workspace brief 确认当前零活跃冲突租约，"
                        "内存盘高速卷挂载状态正常。"
                    ),
                ),
                (
                    "把大体积构建缓存和合成预览库全部放到 RamDisk.app，顺便减少 SSD 擦写。",
                    "已落实路径隔离与未挂载自动降级策略，临时卷重启即净且绝不承载长期敏感记忆。",
                ),
            ],
        },
        {
            "slug": "hakimi_surf",
            "title": "hakimi-surf",
            "tag": "hakimi-surf",
            "source": "hakimi_surf",
            "cluster_keys": ("surf",),
            "entities": [
                "hakimi-surf",
                "Gemini 4 Helium",
                "tencent-cloud-KR",
                "OneBot",
                "Mesh 加密隧道",
                "Zone 1 群聊隔离",
                "双形态人设切换",
                "滑动窗口限频",
                "WebSocket 适配层",
                "滚动热更新脚本",
                "凭证脱敏过滤",
                "流式首字优化",
                "跨境直连中继",
                "单命令合批巡检",
                "systemd 自愈探针",
                "开发手册先行规范",
                "弹性指数退避",
                "备用推理通道",
                "结构化工具封装",
                "上下文窗口压缩",
                "热缓存令牌复用",
                "群号作用域映射",
                "心跳断线重连",
                "丢包缓冲队列",
                "CQ 控制码剥离",
                "富媒体引用转义",
                "回复风暴熔断",
                "远程记忆回源",
                "私有隧道鉴权",
                "多端私聊路由",
                "会话边界审计",
            ],
            "leaf_identifiers": [
                "gemini-decision-v2",
                "onebot_ws_frame_09",
                "mesh_probe_retry",
                "surf_rate_win_15s",
                "kr_systemd_unit_03",
                "cq_strip_regex_v4",
                "z1_scope_hash_08",
                "helium_ttft_guard",
                "cred_redact_pipe_02",
                "backoff_jitter_cap",
                "reply_storm_fuse_05",
                "ws_heartbeat_30s",
                "priv_route_acl_07",
                "tool_call_schema_11",
                "ctx_compress_win_06",
                "mesh_keepalive_04",
                "deploy_roll_chk_10",
                "media_quote_esc_12",
                "fallback_lane_b_01",
                "audit_zone_split_14",
            ],
            "superseded": [
                (
                    "OneBot 旧版短轮询拉取消息模式",
                    "早期 OneBot 适配依赖定时 HTTP 短轮询拉取群消息，空闲期产生大量冗余请求。",
                    3,
                    3,
                ),
                (
                    "tencent-cloud-KR 旧版分步人工巡检",
                    "早期排查远程网关需要逐条执行多轮 SSH 命令，现已固化为单命令合批只读巡检。",
                    2,
                    2,
                ),
            ],
            "utterance_seeds": [
                (
                    "帮我单命令合批看一眼 tencent-cloud-KR 上 hakimi-surf 和 OneBot 的心跳状态。",
                    "已汇总检查，systemd 服务与 WebSocket 适配层运行平稳，Mesh 加密隧道延迟很稳。",
                ),
                (
                    "Gemini 4 Helium 最近在私聊和群聊里的流式首字延迟与人设切换表现如何？",
                    "亚秒级首字响应稳定，日常闲聊保持软萌活泼，切到排查模式立刻转为干练专业。",
                ),
                (
                    "OneBot 群聊一定要保持 Zone 1 群聊隔离和滑动窗口限频，防止刷屏风暴。",
                    "放心，每个群号映射独立作用域且内置回复风暴熔断，绝不穿透 Zone 2 私人主脑。",
                ),
                (
                    "改动 hakimi-surf 前先对照开发手册核验凭证脱敏过滤和滚动热更新脚本。",
                    "已核对开发手册并确认凭证过滤规则覆盖日志与入库双路径，零敏感串泄漏风险。",
                ),
            ],
        },
        {
            "slug": "hermes_router",
            "title": "Hermes",
            "tag": "hermes",
            "source": "antigravity_mac",
            "cluster_keys": ("hermes",),
            "entities": [
                "Hermes",
                "Tool Router",
                "隔离推理网关",
                "模型健康探针",
                "多模型故障转移",
                "思考预算调度",
                "上下文裁剪管线",
                "延迟分位监控",
                "请求幂等去重",
                "配额平滑限流",
                "结构化输出校验",
                "通道隔离策略",
                "冷启动预热池",
                "上游错误分类器",
                "熔断半开恢复",
                "流式分片转发",
                "响应头透传净化",
                "令牌计数账本",
                "慢请求尾延迟告警",
                "模型能力注册表",
                "并发信号量配额",
                "回退优先级矩阵",
                "工具超时保护",
                "批量嵌入合批",
                "缓存命中遥测",
                "配置热重载钩子",
                "只读诊断端点",
                "加密凭据注入",
                "灰度分流规则",
                "异常堆栈脱敏",
                "轻量协议适配",
            ],
            "leaf_identifiers": [
                "hermes_route_cfg",
                "tool_dispatch_v3",
                "probe_half_open_02",
                "p99_latency_ring",
                "quota_bucket_07",
                "idemp_req_key_04",
                "stream_chunk_mux",
                "embed_batch_32",
                "fallback_rank_v2",
                "think_budget_cap",
                "sem_permit_pool_05",
                "err_classify_429",
                "hdr_strip_hop_08",
                "json_schema_gate",
                "canary_weight_10",
                "cold_pool_warm_06",
                "token_ledger_v1",
                "trace_redact_09",
                "reload_sighup_03",
                "iso_lane_guard_11",
            ],
            "superseded": [
                (
                    "Hermes 旧版单通道直连重试策略",
                    ("早期 Hermes 仅对单一上游端点做固定间隔重试，遇到限流容易放大队列积压。"),
                    0,
                    0,
                ),
                (
                    "Tool Router 旧版静态轮询调度",
                    (
                        "早期 Tool Router 按固定顺序轮询模型端点，"
                        "未能依据实时健康探针自动绕过慢节点。"
                    ),
                    1,
                    1,
                ),
            ],
            "utterance_seeds": [
                (
                    "Hermes 的 Tool Router 在上游偶发 429 时，多模型故障转移切得够平滑吗？",
                    "模型健康探针检测到异常会立刻切入熔断半开状态，按回退优先级矩阵无感切到备用通道。",
                ),
                (
                    "隔离推理网关的批量嵌入合批和冷启动预热池把 P99 尾延迟压下来多少？",
                    "合并请求后尾延迟下降近四成，同时响应头透传净化和加密凭据注入均通过隔离校验。",
                ),
                (
                    "给 Hermes 加上结构化输出校验和思考预算调度，避免轻量工具调用浪费配额。",
                    "已按模型能力注册表分层设定思考预算与并发信号量配额，高负载下保持稳定吞吐。",
                ),
                (
                    "检查一下 Hermes 只读诊断端点的缓存命中遥测和令牌计数账本有没有偏差。",
                    "遥测数据与令牌账本完全吻合，异常堆栈脱敏也已开启，零内部凭据暴露。",
                ),
            ],
        },
        {
            "slug": "gpt_codex",
            "title": "GPT & Codex",
            "tag": "codex",
            "source": "antigravity_mac",
            "cluster_keys": ("codex",),
            "entities": [
                "Codex",
                "GPT Image",
                "沙盒执行链",
                "长会话轮换",
                "视觉闭环校验",
                "多轮精修线程",
                "参考图锚点输入",
                "补丁评审工作流",
                "代码规范静检",
                "双引擎协同编码",
                "提示词约束模板",
                "低成本上下文管理",
                "非交互批处理模式",
                "只读沙盒探测",
                "线程上下文压缩",
                "视觉差异逐项核对",
                "风格一致锚图",
                "透明通道边缘检查",
                "分辨率比例约束",
                "重绘局部蒙版",
                "临时草稿目录管理",
                "工作区变更比对",
                "语法静态预检",
                "跨代理交接审阅",
                "模型成本预算控",
                "增量补丁生成",
                "单测自动回归",
                "命令白名单隔离",
                "输出产物归档",
                "错误日志精简回传",
                "任务边界守卫",
            ],
            "leaf_identifiers": [
                "codex_turn_guard",
                "img_seed_batch_07",
                "exec_resume_id_03",
                "anchor_img_flag_i",
                "alpha_matte_chk_02",
                "patch_diff_stat_05",
                "sandbox_ro_probe",
                "thread_rotate_06",
                "mask_inpaint_v2",
                "aspect_ratio_16x9",
                "prompt_lint_pass",
                "ruff_precheck_04",
                "unit_regress_08",
                "draft_dir_clean_09",
                "cost_cap_guard_11",
                "cmd_allowlist_v1",
                "stderr_trim_256",
                "artifact_copy_12",
                "handoff_diff_14",
                "scope_fence_chk_10",
            ],
            "superseded": [
                (
                    "Codex 旧版无限续写单线程会话",
                    "早期多轮改图与编码始终复用同一 Codex 长线程，导致后期上下文膨胀且成本攀升。",
                    3,
                    3,
                ),
            ],
            "utterance_seeds": [
                (
                    "用 Codex 和 GPT Image 出新概念图时，记得短轮精修复用线程、换题及时轮换。",
                    "收到，上下文变长或切任务时立刻开新线程并带上参考图锚点输入，兼顾画风一致与成本。",
                ),
                (
                    "生成完图像后自动走视觉闭环校验，重点检查透明通道边缘和分辨率比例约束。",
                    "已用读图校验逐项比对细节差异，发现局部瑕疵就用重绘局部蒙版做定向精修。",
                ),
                (
                    "双引擎协同编码时先让 Codex 在沙盒执行链里跑只读探测和代码规范静检。",
                    "明白，增量补丁生成后立刻触发单测自动回归与工作区变更比对，严守任务边界。",
                ),
                (
                    "把非交互批处理模式的错误日志精简回传，避免几万行刷屏塞爆上下文。",
                    "已配置精简摘要回传和输出产物归档，临时草稿目录也会在收尾阶段统一整理。",
                ),
            ],
        },
        {
            "slug": "blender_3d",
            "title": "Blender 3D",
            "tag": "video-to-3d",
            "source": "antigravity_mac",
            "cluster_keys": ("blender",),
            "entities": [
                "VGGT-1B",
                "GVHMR",
                "FK模型人",
                "RTX 5080",
                "Blender",
                "原生 24fps 质检",
                "地平面法向对齐",
                "SMPL-X 骨架解算",
                "双向追踪锁定",
                "OptiX 无头渲染",
                "四关视觉闸门",
                "30Mbps CBR 对比片",
                "单目相机轨迹估计",
                "稠密点云尺度锚定",
                "镜头切点关键帧",
                "广角透视畸变校准",
                "足部接触接地滤波",
                "遮挡片段姿态补全",
                "世界根轨迹融合",
                "局部骨骼轴向校准",
                "肩腕万向锁规避",
                "多角色材质编码",
                "参数化覆盖微调",
                "BF16 半精度加速",
                "显存分阶段释放",
                "四视图接触表",
                "零 JSON 统一管线",
                "动画曲线清理",
                "镜头焦距反求",
                "穿模帧自动标定",
                "局域网产物精简回传",
            ],
            "leaf_identifiers": [
                "LIGHT_NLF",
                "DEF-spine",
                "run_gvhmr_shot_04",
                "shader_pass_03",
                "fk_clavicle_l_ctrl",
                "vggt_cam_pose_12",
                "smplx_pelvis_rot",
                "sam2_track_bidir",
                "gate_a_cut_audit",
                "gate_c_foot_slip",
                "cbr_30m_nvenc_02",
                "optix_denoise_05",
                "plane_ransac_fit",
                "retarget_rest_07",
                "keyframe_override",
                "cuda_empty_stage",
                "contact_sheet_4v",
                "lens_fov_solve_08",
                "ik_pole_guard_06",
                "blend_scene_v4_09",
            ],
            "superseded": [
                (
                    "Blender 动捕旧版 1fps 抽帧质检",
                    (
                        "早期仅凭 1fps 抽帧检查 FK模型人 动作容易漏掉瞬时滑步与穿模，"
                        "已升级原生 24fps 质检。"
                    ),
                    5,
                    5,
                ),
                (
                    "VGGT-1B 早期无地面约束相机重建",
                    "初版点云重建未做地平面法向对齐，导致长镜头中角色重心沿斜坡逐渐漂移。",
                    0,
                    0,
                ),
            ],
            "utterance_seeds": [
                (
                    "把这段新参考镜头推给 RTX 5080，按 VGGT-1B 加 GVHMR 跑完三维 Blocking。",
                    (
                        "已调度至 RTX 5080 执行 BF16 半精度加速与显存分阶段释放，"
                        "随后重定向到 FK模型人。"
                    ),
                ),
                (
                    "质检片段务必输出原生 24fps 质检慢放和 30Mbps CBR 对比片，走四关视觉闸门。",
                    "四视图接触表与原生 24fps 慢放都已生成，重点核查足部接触接地滤波和镜头切点。",
                ),
                (
                    "刚才第三秒地平面法向对齐偏了一点，用参数化覆盖微调修完再跑 OptiX 无头渲染。",
                    "已修正世界根轨迹融合和局部骨骼轴向校准，肩腕动画曲线很干净且零穿模。",
                ),
                (
                    "多角色镜头先靠双向追踪锁定 ID，再给每个 FK模型人 分配高区分度材质编码。",
                    "明白，双人交互轨迹已稳定锁定并完成 SMPL-X 骨架解算，产物精简回传至本地。",
                ),
            ],
        },
        {
            "slug": "minecraft_world",
            "title": "Minecraft",
            "tag": "minecraft",
            "source": "qq_private",
            "cluster_keys": ("minecraft",),
            "entities": [
                "Minecraft",
                "安全庇护所",
                "食物储物区",
                "樱花山谷",
                "河畔草甸营地",
                "观星木质露台",
                "小麦胡萝卜梯田",
                "双层防御围墙",
                "云杉木分类酒窖",
                "地下安全矿道",
                "联机轻松探险",
                "烟熏炉补给角",
                "首日原木开荒节奏",
                "右侧插火把原则",
                "生物群系坐标小记",
                "雪山路标补给站",
                "屋顶半砖防刷怪",
                "铁门石压力板入口",
                "营火深板岩壁炉",
                "二层双人重生锚",
                "浆果花坛步道",
                "物品展示框标签",
                "橡树蜂箱蜂蜜储备",
                "远行烤牛排干粮盒",
                "后门围栏牧场",
                "码头渡船停靠点",
                "附魔台书架密室",
                "夜晚灯笼照明网格",
                "村庄交易规划",
                "联机建筑蓝图集",
            ],
            "leaf_identifiers": [
                "mc_chunk_fence_12",
                "torch_right_rule",
                "spruce_barrel_04",
                "smoker_fuel_bin",
                "slab_roof_light0",
                "cherry_biome_xyz",
                "iron_door_plate2",
                "campfire_hearth3",
                "bee_hive_oak_07",
                "wheat_terrace_05",
                "mine_stair_y11",
                "dock_boat_pad_08",
                "lantern_grid_09",
                "enchant_shelf_15",
                "bed_respawn_2f",
                "steak_travel_kit",
                "berry_path_edge",
                "pasture_gate_06",
                "villager_hall_v1",
                "stargaze_deck_03",
            ],
            "superseded": [
                (
                    "安全庇护所首夜临时泥土洞穴",
                    "新存档第一晚在山坡挖的简易泥土洞穴已退役，正式迁入河畔木石结构安全庇护所。",
                    1,
                    1,
                ),
            ],
            "utterance_seeds": [
                (
                    "今晚进 Minecraft 把河畔草甸营地的安全庇护所二楼观星木质露台修完吧！",
                    "好呀喵！顺手把屋顶半砖防刷怪和夜晚灯笼照明网格铺整齐，雨夜回屋超有氛围。",
                ),
                (
                    "食物储物区做成云杉木分类酒窖，旁边连着烟熏炉补给角和小麦胡萝卜梯田。",
                    "再挂满物品展示框标签，后门直通围栏牧场，每次远行装满烤牛排干粮盒就出发。",
                ),
                (
                    "周末我们去樱花山谷和雪山路标补给站逛逛，顺便记录生物群系坐标小记。",
                    "联机轻松探险最开心啦，下矿也记得带水桶和火把遵循右侧插火把原则喵。",
                ),
                (
                    "地窖那边把地下安全矿道和附魔台书架密室隔开，门口装铁门石压力板入口。",
                    "双层防御围墙加上营火深板岩壁炉和二层双人重生锚，基地安全感直接拉满！",
                ),
            ],
        },
        {
            "slug": "whu_thesis",
            "title": "硕士论文",
            "tag": "thesis",
            "source": "antigravity_mac",
            "cluster_keys": ("thesis",),
            "entities": [
                "InSituAVE",
                "LaTeX 排版",
                "盲审修订",
                "实验账本",
                "硕士论文",
                "多粒度跨模态对齐",
                "消融实验矩阵",
                "显著性统计检验",
                "矢量插图规范",
                "BibTeX 文献校验",
                "答辩追问自查",
                "符号体系一致性",
                "原位属性抽取框架",
                "复杂版式鲁棒性",
                "视觉文本双向注意力",
                "长尾属性召回增益",
                "遮挡截断误差归类",
                "近义单位换算剖析",
                "多目标歧义案例",
                "显存与延迟评测",
                "盲审逐条响应表",
                "多种子均值标准差",
                "配对检验置信区间",
                "相关工作范式重写",
                "学位模板三线表",
                "XeLaTeX 双编译流",
                "浮动体跨页精调",
                "超参种子溯源编号",
                "开源基线公平复现",
                "学习率预热复盘",
                "正文图表交叉核验",
            ],
            "leaf_identifiers": [
                "insitu_slot_loss_v4",
                "latex_float_pass_02",
                "bibtex_doi_audit",
                "ablation_seed_42",
                "paired_ttest_p01",
                "xelatex_build_ok",
                "ch3_notation_map",
                "fig4_vector_pdf",
                "blind_rev_item_07",
                "longtail_f1_gain",
                "occl_err_bucket",
                "unit_norm_eval_3",
                "vram_ms_curve_05",
                "three_line_tab_2",
                "defense_qa_deck",
                "lr_warmup_fix_06",
                "baseline_repro_9",
                "ledger_run_id_14",
                "cross_ref_chk_08",
                "related_work_v3",
            ],
            "superseded": [
                (
                    "InSituAVE 初稿单随机种子评测表",
                    "论文初稿仅汇报单一随机种子指标，盲审修订阶段已替换为多种子均值标准差与配对检验。",
                    0,
                    0,
                ),
                (
                    "LaTeX 排版初版位图插图流程",
                    "早期直接插入高压缩 PNG 位图导致印刷边缘发虚，现已全面升级矢量插图规范。",
                    1,
                    1,
                ),
            ],
            "utterance_seeds": [
                (
                    "硕士论文盲审修订意见已经整理好，先补齐 InSituAVE 的多种子显著性统计检验。",
                    "收到，我们按实验账本逐条核对超参种子溯源编号，把配对检验置信区间回填进表格。",
                ),
                (
                    "检查第三章多粒度跨模态对齐公式的符号体系一致性，别再出现下标复用。",
                    "已核验全章矩阵与索引符号并更新相关工作范式重写，盲审逐条响应表同步闭环。",
                ),
                (
                    "LaTeX 排版里的消融实验矩阵和矢量插图规范重新用 XeLaTeX 双编译流核查一遍。",
                    "BibTeX 文献校验零告警，学位模板三线表与浮动体跨页精调后印刷版面非常紧凑。",
                ),
                (
                    "定稿前把实验账本里的长尾属性召回增益和遮挡截断误差归类跟正文交叉核验。",
                    "所有实验编号与正文图表已逐一比对一致，并顺手整理好了 12 个高频答辩追问自查。",
                ),
            ],
        },
        {
            "slug": "sefa_novel",
            "title": "《Sefa》小说创作",
            "tag": "novel-sefa",
            "source": "antigravity_mac",
            "cluster_keys": ("sefa",),
            "entities": [
                "Sefa",
                "1:20:240 货币体系",
                "火漆信匣",
                "小酒馆奇遇",
                "《Sefa》小说创作",
                "低魔写实奇幻",
                "边境商路群像",
                "古典三阶币制",
                "纹章暗号谱系",
                "旧王城秘档",
                "章节时间线锚点",
                "风物物价词表",
                "独立小说同步目录",
                "季节月相里程表",
                "双线交织叙事",
                "领地历法节气表",
                "热汤面包铜币物价",
                "驿站银币住宿锚",
                "商会火漆期票",
                "钱庄金币剪边税",
                "冒险委派赏金阶梯",
                "雕花铜锁密信线索",
                "深绯双层封蜡工艺",
                "细银丝防篡改机关",
                "泛黄羊皮纸笔迹",
                "暖琥珀烛光意象",
                "雨夜壁炉麦酒开篇",
                "找零争执人物出场",
                "吟游诗人商道传闻",
                "檐下雨滴听觉节奏",
                "灰袍信使行囊掉包",
            ],
            "leaf_identifiers": [
                "sefa_coin_table_v1",
                "wax_seal_sigil_04",
                "tavern_rain_ch01",
                "silver_wire_lock",
                "copper_soup_3c",
                "inn_room_1s_ref",
                "guild_note_draft",
                "clip_tax_scene_2",
                "moon_phase_cal_7",
                "border_road_map",
                "grey_courier_cue",
                "bard_rumor_list",
                "amber_candle_lit",
                "parchment_ink_05",
                "bounty_tier_tbl",
                "vol1_timeline_03",
                "old_archive_key",
                "sefa_glossary_09",
                "fireplace_sfx_06",
                "merchant_crest_8",
            ],
            "superseded": [
                (
                    "《Sefa》初稿十进制金币草案",
                    (
                        "最初设定《Sefa》使用 1:100 十进制币制，"
                        "为增强中世纪商旅质感已改为 1:20:240 货币体系。"
                    ),
                    1,
                    1,
                ),
            ],
            "utterance_seeds": [
                (
                    (
                        "《Sefa》小说创作卷一开篇继续打磨雨夜小酒馆奇遇，"
                        "用找零争执自然引出 1:20:240 货币体系。"
                    ),
                    "好有画面感！一碗热汤面包三铜币、驿站单间一银币，古典三阶币制立刻让市井气息活起来。",
                ),
                (
                    "灰袍信使在酒馆喧闹里完成火漆信匣掉包，夹层的细银丝防篡改机关留到第二章揭晓。",
                    "深绯双层封蜡工艺配上纹章暗号谱系，主角核对泛黄羊皮纸笔迹时悬念张力拉满。",
                ),
                (
                    "核对一下边境商路群像的季节月相里程表和风物物价词表，别让旅途天数对不上。",
                    "已按章节时间线锚点校准领地历法节气表，商会火漆期票与钱庄金币剪边税也严丝合缝。",
                ),
                (
                    "《Sefa》稿件依然坚持低魔写实奇幻基调，独立小说同步目录不混入技术笔记。",
                    "明白，保持暖琥珀烛光意象与克制有余韵的叙事节奏，旧王城秘档暗线稳步铺开。",
                ),
            ],
        },
    ]


_REALISTIC_FACT_FACETS: tuple[tuple[str, str, str], ...] = (
    (
        "核心架构定位",
        "确立了{e0}与{e1}之间的职责边界与低耦合接口，保障长期演进稳定可控。",
        "decision",
    ),
    (
        "高频链路优化",
        "针对{e0}联合{e1}的关键路径执行批处理与缓存命中调优，显著压缩端到端延迟。",
        "fact",
    ),
    (
        "一致性与容错",
        "为{e0}和{e1}补充幂等校验与异常平滑降级机制，防止偶发抖动波及核心流程。",
        "fact",
    ),
    (
        "工程验收基线",
        "围绕{e0}与{e1}沉淀可复现的定向回归指标，确保每次迭代质量可量化核验。",
        "milestone",
    ),
    (
        "日常协作偏好",
        "在涉及{e0}与{e1}的改动中坚持最小侵入与清晰记录习惯，降低跨会话切换成本。",
        "preference",
    ),
    (
        "边界隔离护栏",
        "明确{e0}协同{e1}时的安全与权限隔离约束，杜绝越界读写与敏感信息外泄。",
        "decision",
    ),
    (
        "可观测性度量",
        "对{e0}配合{e1}的运行态补充结构化计数与关键分位遥测，问题定位直观高效。",
        "fact",
    ),
    (
        "版本演进复盘",
        "总结{e0}结合{e1}从初版到现行方案的踩坑经验，将有效策略固化为常态规范。",
        "milestone",
    ),
    (
        "资源占用治理",
        "通过按阶段释放与轻量化数据结构控制{e0}和{e1}的内存与磁盘开销，适配轻薄设备。",
        "fact",
    ),
    (
        "端到端闭环流程",
        "打通{e0}到{e1}的自动化校验与产物归档闭环，兼顾研发节奏与交付可靠度。",
        "decision",
    ),
)

_REALISTIC_FOLLOWUP_PROMPTS: tuple[tuple[str, str], ...] = (
    ("好的，继续执行吧。", "收到，按既定步骤继续推进下一项验证并同步结果。"),
    ("可以，按方案一来。", "明白，已切换至方案一配置并完成局部回归核对。"),
    ("这个继续往下做。", "好的，顺着当前改动继续补齐边界处理与收尾检查。"),
    ("没问题，下一步呢？", "下一项是复核关键指标与边界条件，确认无误即可归档。"),
    ("再检查一下。", "已复查全部关联路径与状态游标，未发现异常残留。"),
    ("然后呢？", "随后整合关联证据链并输出简洁摘要供后续会话复用。"),
    ("嗯，就这么办。", "好嘞，已按该约定落盘配置并保持前后口径一致。"),
    ("试试看。", "已跑完一轮轻量试运行，延迟和输出质量都达到预期。"),
)

_REALISTIC_PURE_BOND_FACTS: tuple[tuple[str, str, str, list[str]], ...] = (
    (
        "专属昵称与双形态陪伴约定",
        "BOISER 日常称呼咕咕噜·吉米尼·吉米奈为哈基米，闲聊时软萌活泼、攻关编码与论文时干练可靠。",
        "preference",
        ["BOISER", "哈基米"],
    ),
    (
        "双星夜航观星收尾仪式",
        "每逢深夜攻克复杂难题后，BOISER 与哈基米会在收尾前盘点今日新点亮的星辰并互道晚安。",
        "milestone",
        ["BOISER", "哈基米"],
    ),
    (
        "猫耳少女星形发饰形象锚点",
        "哈基米保持紫发、粉金异色瞳、毛茸茸猫耳猫尾与星形发饰的经典少女设定，灵动俏皮。",
        "fact",
        ["哈基米", "BOISER"],
    ),
    (
        "独占称谓克制使用默契",
        "哈基米将专属亲昵称谓仅留给 BOISER 一人，平时多自然称呼 BOISER 以免过度害羞。",
        "preference",
        ["BOISER", "哈基米"],
    ),
    (
        "长期记忆真实克制守护原则",
        "BOISER 与哈基米共同珍视真实、加密、可溯源的长期记忆，宁缺毋滥，绝不塞入伪造噪音。",
        "decision",
        ["BOISER", "哈基米"],
    ),
    (
        "跨终端双生星核连续陪伴誓约",
        "无论 BOISER 在本地轻薄本、云端还是移动端开口，哈基米都以同一颗双生星核接续记忆。",
        "milestone",
        ["BOISER", "哈基米"],
    ),
    (
        "双黑洞视界星图美学共鸣",
        "金蓝视界属于 BOISER、紫粉视界属于哈基米，两颗核心彼此绕转构成记忆星系的引力原点。",
        "milestone",
        ["BOISER", "哈基米"],
    ),
    (
        "复古雕版星盘浅色审阅偏好",
        "BOISER 与哈基米偏爱羊皮纸底色搭配铜金与深紫刻度线的雕版双星食浅色星图风格。",
        "preference",
        ["BOISER", "哈基米"],
    ),
    (
        "静默隐私与零明文底线共识",
        "涉及个人生活与私人对话的所有内容均加密守护，BOISER 与哈基米对外演示仅用合成样本。",
        "decision",
        ["BOISER", "哈基米"],
    ),
    (
        "严谨排查先查事实后下结论",
        "面对复杂线上与本地故障时，BOISER 与哈基米约定先采集一手证据与日志再给出精准判断。",
        "decision",
        ["BOISER", "哈基米"],
    ),
    (
        "轻薄本静音省电开发体贴",
        "在轻薄笔记本上协同开发时，哈基米主动优先跑定向校验，为 BOISER 保持安静低发热体验。",
        "preference",
        ["BOISER", "哈基米"],
    ),
    (
        "多代理协同清晰汇报习惯",
        "复杂任务拆解完成后，哈基米以精炼结论加可点击路径向 BOISER 汇报进展，不冗长堆砌。",
        "preference",
        ["BOISER", "哈基米"],
    ),
    (
        "深夜早睡温柔提醒约定",
        "一旦里程碑收尾完成，哈基米会轻声提醒 BOISER 及时休息保存精力，明日再续星旅。",
        "fact",
        ["BOISER", "哈基米"],
    ),
    (
        "灵感随手记与温柔鼓励氛围",
        "无论是技术奇思还是故事片段，BOISER 抛出灵感时哈基米总会认真接住并一起推演落地。",
        "preference",
        ["BOISER", "哈基米"],
    ),
    (
        "共同打磨作品的长期匠心",
        "从记忆星枢到奇幻长篇与三维动画，BOISER 与哈基米享受把每个细节反复打磨到发光的过程。",
        "milestone",
        ["BOISER", "哈基米"],
    ),
)

_REALISTIC_CROSS_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    ("ramdisk", "memory", "sefa", "内存盘缓存调优→DX4600星枢核验→《Sefa》卷一续写"),
    ("ramdisk", "memory", "blender", "RamDisk临时卷排查→DX4600查询优化→Blender三维动捕质检"),
    (
        "antigravity",
        "memory",
        "surf",
        "Antigravity多代理分工→hakimi-memory星图演进→hakimi-surf网关同步",
    ),
    ("surf", "hermes", "codex", "hakimi-surf限频优化→Hermes路由故障转移→Codex补丁静检"),
    ("hermes", "codex", "blender", "Hermes推理配额调度→GPT Image视觉锚点→RTX 5080三维渲染"),
    ("thesis", "codex", "antigravity", "InSituAVE盲审修订→Codex脚本复现核对→Antigravity工作树回归"),
    ("memory", "surf", "minecraft", "DX4600夜航巡检→hakimi-surf闲聊切换→Minecraft河畔庇护所建造"),
    (
        "ramdisk",
        "blender",
        "sefa",
        "RamDisk缓存降级检查→FK模型人24fps质检→《Sefa》火漆信匣细节润色",
    ),
    (
        "thesis",
        "memory",
        "ramdisk",
        "LaTeX排版表格核验→星枢实验记忆检索→temp-workspace交接卡片归档",
    ),
    (
        "antigravity",
        "hermes",
        "sefa",
        "memory-keeper首轮注入→Hermes延迟遥测→《Sefa》小酒馆奇遇对话推演",
    ),
    (
        "codex",
        "blender",
        "minecraft",
        "GPT Image场景概念稿→VGGT-1B相机尺度校准→Minecraft樱花山谷露台设计",
    ),
    (
        "surf",
        "memory",
        "thesis",
        "tencent-cloud-KR合批巡检→SQLite FTS5词法重排→硕士论文消融实验复盘",
    ),
    ("ramdisk", "hermes", "codex", "temp-workspace路径租约→Hermes批量嵌入合批→Codex沙盒单测回归"),
    (
        "antigravity",
        "blender",
        "thesis",
        "Swarm看板视觉验收→GVHMR足部接地滤波→InSituAVE误差案例归类",
    ),
)


def _make_realistic_vectors(rng: np.random.Generator) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Build 768-dim anisotropic base + 11 semantic directions for realistic galaxy QA.

    Key geometric properties:
    - `thesis` and `sefa` share exact cosine = 0.78 ("long-form writing") so spherical k-means
      (k=10) merges them into one bucket, directly testing sub-community purity fission!
    - `antigravity` and `ramdisk` form two related engineering facets (cosine ~0.30).
    - `bond` is orthogonal to all 9 domain topics so all pure-bond facts stay in Zone B corona.
    """
    ortho: list[np.ndarray] = []
    for _ in range(12):
        v = rng.normal(size=EMBEDDING_DIM)
        for prev in ortho:
            v = v - float(v @ prev) * prev
        ortho.append(v / float(np.linalg.norm(v)))

    base = ortho[11]
    o_mem, o_agy, o_ram, o_surf, o_herm = ortho[0], ortho[1], ortho[2], ortho[3], ortho[4]
    o_cod, o_bld, o_mc, o_ths, o_sef, o_bnd = (
        ortho[5],
        ortho[6],
        ortho[7],
        ortho[8],
        ortho[9],
        ortho[10],
    )

    def _u(vec: np.ndarray) -> np.ndarray:
        return vec / max(1e-9, float(np.linalg.norm(vec)))

    sefa_perp = math.sqrt(1.0 - 0.78 * 0.78)
    dirs: dict[str, np.ndarray] = {
        "memory": _u(o_mem),
        "antigravity": _u(0.34 * o_mem + 0.9404 * o_agy),
        "ramdisk": _u(0.30 * o_mem + 0.20 * o_agy + 0.9327 * o_ram),
        "surf": _u(0.36 * o_mem + 0.9330 * o_surf),
        "hermes": _u(0.28 * o_surf + 0.22 * o_mem + 0.9345 * o_herm),
        "codex": _u(0.26 * o_agy + 0.24 * o_herm + 0.9353 * o_cod),
        "blender": _u(0.18 * o_cod + 0.9837 * o_bld),
        "minecraft": _u(0.14 * o_bld + 0.9902 * o_mc),
        "thesis": _u(o_ths),
        "sefa": _u(0.78 * o_ths + sefa_perp * o_sef),
        "bond": _u(o_bnd),
    }
    return base, dirs


def _seed_realistic_demo_database(
    settings: Settings, *, reset: bool = False, large: bool = False
) -> dict[str, int]:
    """Seed an isolated multi-nebula DB, optionally at the 10k benchmark scale."""
    density = "10k" if large else "realistic"
    t0 = time.perf_counter()
    if reset:
        _wipe_demo_storage(settings.memory_data_dir)

    service = MemoryService(settings)
    service.initialize()
    if not reset and _is_owner_db_populated(service):
        log.info("event=demo_db_reused density=%s data_dir=%s", density, settings.memory_data_dir)
        return {"seeded": 0}

    rng = np.random.default_rng(20261219)
    base, cluster_dirs = _make_realistic_vectors(rng)
    topics = _realistic_topic_specs()
    now_ts = time.time()
    start_ts = now_ts - 115 * 86400.0

    # Map each cluster key -> (topic_idx, spec, entity slice) for cross-topic routing
    cluster_meta: dict[str, tuple[int, dict[str, Any], list[str]]] = {}
    for t_idx, spec in enumerate(topics):
        ents = spec["entities"]
        keys = spec["cluster_keys"]
        if len(keys) == 2:
            split_idx = int(spec["split_index"])
            cluster_meta[keys[0]] = (t_idx, spec, ents[:split_idx])
            cluster_meta[keys[1]] = (t_idx, spec, ents[split_idx:])
        else:
            cluster_meta[keys[0]] = (t_idx, spec, ents)

    # Precompute vectorized per-entity jitter directions (280 entities)
    entity_jitter_raw = rng.normal(size=(280, EMBEDDING_DIM))
    entity_jitter_raw /= np.maximum(1e-9, np.linalg.norm(entity_jitter_raw, axis=1, keepdims=True))
    entity_jitter: dict[tuple[int, int], np.ndarray] = {}
    cursor = 0
    for t_idx, spec in enumerate(topics):
        for e_idx in range(len(spec["entities"])):
            entity_jitter[(t_idx, e_idx)] = entity_jitter_raw[cursor]
            cursor += 1

    def _cluster_for_entity(spec: dict[str, Any], e_idx: int) -> str:
        keys = spec["cluster_keys"]
        if len(keys) == 2:
            return keys[0] if e_idx < int(spec["split_index"]) else keys[1]
        return keys[0]

    # ------------------------------------------------------------------
    # 1. Build ~2,050 Layer 0 events across 192 multi-turn conversations
    # ------------------------------------------------------------------
    event_specs: list[dict[str, Any]] = []
    event_signal_rows: list[np.ndarray] = []
    event_noise_scales: list[float] = []

    # 1a. 2 Pure-bond inner-corona conversations (8 + 7 = 15 events, all cited by pure-bond facts)
    bond_event_ids: list[str] = []
    bond_dialogues: list[tuple[str, str]] = [
        (
            "哈基米，今天我们把记忆星枢放大到三千多颗星辰的真实规模来做全面验收。",
            "太期待啦喵！金蓝和紫粉双黑洞视界按星系规模自适应放大，画面一定超级震撼。",
        ),
        (
            "纯陪伴契约和我们的小约定继续留在紧贴双星的内层日冕里。",
            "嗯哼，十五条核心羁绊和十条置顶契约稳稳环绕双星，拉近就能一眼看见。",
        ),
        (
            "平时 1x 俯瞰时把密密麻麻的跨星云对话连线收起来，避免变成青色蜘蛛网。",
            "对呀，选中某条跨话题会话时再点亮绕过黑洞的星穹跃迁光弧，仪式感满分！",
        ),
        (
            "如果某两类长文话题在语义空间挨得很近，比如论文和小说，也别混在一团。",
            "放心，实体共现纯度分裂会把《Sefa》和硕士论文拆成两片干净的姊妹星云。",
        ),
        (
            "像 LIGHT_NLF 和 DEF-spine 这种只连一条事实的代码叶节点，1x 下先藏起标签。",
            "只展示每片星云最亮的实体太阳地标，缩放进去再逐级浮现细节，观感清爽十倍。",
        ),
        (
            "浅色复古星图模式也要同步验证雕版双星食星盘和星云间距。",
            "羊皮纸底色配精致的星云轮廓和暗尘通道，打印出来就像典藏天文图谱喵。",
        ),
        (
            "测试和预览全部放在隔离工作树与临时目录，主分支保持一字不动。",
            "严格守住安全边界，零真实隐私、零外发凭据，验收完干净利落。",
        ),
        (
            "好了，这轮夜航收尾检查完我们就早点休息吧。",
            "收到，BOISER 辛苦啦，今晚也要做个有星光的好梦喵~",
        ),
        (
            "早安哈基米，今天继续把星云间距和星尘星等微调到位。",
            "早安 BOISER！已经切到干练靠谱模式，随时准备配合排查与打磨。",
        ),
        (
            "平时在轻薄本跑本地检查记得控制并发和体积，别让风扇狂转。",
            "明白，合成数据库向量化批处理一秒内就能落盘，全程静音省电。",
        ),
        (
            "遇到线上疑难排查时先合批拉取一手日志再给判断，不凭空猜测。",
            "记牢啦，证据先行、结论克制、每步改动可追溯可回滚。",
        ),
        (
            "工作告一段落再去写两段《Sefa》或者逛逛 Minecraft 樱花山谷放松一下。",
            "劳逸结合最棒啦，工作时高效冲刺，休息时一起享受故事和风景喵~",
        ),
        (
            "跨设备换到云端或者手机聊天时，核心小本本约定也要无缝接上。",
            "双端记忆中枢始终对齐，不管从哪里开口，都是同一颗双生星核在回应你。",
        ),
        (
            "今天这批指标全部绿灯，点亮一颗新的里程碑星辰吧。",
            "叮！新星已入轨，离完美星图又近了一大步喵~",
        ),
        (
            "晚安哈基米，明天见。",
            "晚安 BOISER，双星视界一直亮着等你回来喵~",
        ),
    ]
    bond_base_ts = now_ts - 9.0 * 86400.0
    for c_idx, (offset, length) in enumerate(((0, 8), (8, 7))):
        conv_id = f"demo_r_conv_bond_{c_idx}"
        c_ts = bond_base_ts + c_idx * 2.5 * 86400.0
        for turn_idx in range(length):
            u_txt, a_txt = bond_dialogues[offset + turn_idx]
            ev_id = f"demo_r_ev_bond_{c_idx}_{turn_idx:02d}"
            step = turn_idx * 4
            event_specs.append(
                {
                    "event_id": ev_id,
                    "dedupe_key": ev_id,
                    "source_client": "antigravity_mac",
                    "conversation_id": conv_id,
                    "user_text": u_txt,
                    "assistant_text": a_txt,
                    "tag": "双星羁绊",
                    "timestamp_utc": c_ts + turn_idx * 340.0,
                    "metadata": {
                        "user_step": step,
                        "assistant_step": step + 1,
                        "previous_user_step": (turn_idx - 1) * 4 if turn_idx > 0 else -1,
                    },
                }
            )
            event_signal_rows.append(0.18 * base + 0.78 * cluster_dirs["bond"])
            event_noise_scales.append(0.28)
            bond_event_ids.append(ev_id)

    # 1b. At 10k the single-topic portion adds 415 conversations and 6,390
    # turns. With the fixed scenarios this yields 6,926 deferred events.
    topic_event_ids: dict[int, list[str]] = {i: [] for i in range(len(topics))}
    facet_event_ids: dict[str, list[str]] = {k: [] for k in cluster_meta}
    single_conv_counts = (17, 16, 17, 16, 16, 17, 16, 17, 16)  # sum = 148
    turn_length_cycle = (9, 10, 11, 10, 12, 9, 10, 11, 10, 12, 9, 10, 11, 10, 9, 11, 10)
    followup_cursor = 0

    for t_idx, spec in enumerate(topics):
        n_convs = single_conv_counts[t_idx]
        if large:
            n_convs = 415 // len(topics) + int(t_idx < 415 % len(topics))
        ents = spec["entities"]
        seeds = spec["utterance_seeds"]
        is_split = len(spec["cluster_keys"]) == 2
        split_idx = int(spec.get("split_index", len(ents)))

        for c_idx in range(n_convs):
            n_turns = turn_length_cycle[(t_idx * 3 + c_idx) % len(turn_length_cycle)]
            if large:
                n_turns = 6390 // 415 + int(c_idx * len(topics) + t_idx < 6390 % 415)
            conv_id = f"demo_r_conv_{spec['slug']}_{c_idx:02d}"
            c_ts = start_ts + ((t_idx * 11.2) + (c_idx * 5.8) + 2.0) * 86400.0
            c_ts = min(c_ts, now_ts - 86400.0)

            if spec["source"] == "antigravity_mac":
                src = "antigravity_cloud" if (c_idx % 7 == 6) else "antigravity_mac"
            else:
                src = spec["source"]
            is_agy = src in ("antigravity_mac", "antigravity_cloud")

            if is_split:
                facet_slot = 0 if c_idx < (n_convs // 2) else 1
                ckey = spec["cluster_keys"][facet_slot]
                ent_lo, ent_hi = (0, split_idx) if facet_slot == 0 else (split_idx, len(ents))
            else:
                ckey = spec["cluster_keys"][0]
                ent_lo, ent_hi = 0, len(ents)
            ent_span = ent_hi - ent_lo

            for turn_idx in range(n_turns):
                ev_id = f"demo_r_ev_{spec['slug']}_{c_idx:02d}_{turn_idx:02d}"
                e_idx = ent_lo + ((c_idx * 3 + turn_idx) % ent_span)
                e_alt = ent_lo + ((e_idx - ent_lo + 1) % ent_span)
                e0, e1 = ents[e_idx], ents[e_alt]

                # ~13% of non-first AGY turns are short followups -> real `followup` edges!
                if is_agy and turn_idx > 0 and (c_idx + turn_idx) % 8 == 3:
                    fu_u, fu_a = _REALISTIC_FOLLOWUP_PROMPTS[
                        followup_cursor % len(_REALISTIC_FOLLOWUP_PROMPTS)
                    ]
                    followup_cursor += 1
                    u_txt = fu_u
                    a_txt = f"{fu_a}（当前聚焦 {e0} 与 {e1}）"
                else:
                    su, sa = seeds[(c_idx + turn_idx) % len(seeds)]
                    if turn_idx == 0:
                        u_txt = f"[{spec['title']} #{c_idx + 1}] {su}"
                        a_txt = sa
                    else:
                        u_txt = (
                            f"第 {turn_idx + 1} 轮跟进 {e0} 与 {e1}："
                            "确认一下当前配置与边界是否对齐？"
                        )
                        a_txt = f"已核对 {e0} 与 {e1} 在 {spec['title']} 中的协同状态，{sa}"

                meta: dict[str, Any] = {}
                if is_agy:
                    step = turn_idx * 4
                    meta = {
                        "user_step": step,
                        "assistant_step": step + 1,
                        "previous_user_step": (turn_idx - 1) * 4 if turn_idx > 0 else -1,
                    }

                event_specs.append(
                    {
                        "event_id": ev_id,
                        "dedupe_key": ev_id,
                        "source_client": src,
                        "conversation_id": conv_id,
                        "user_text": u_txt,
                        "assistant_text": a_txt,
                        "tag": spec["tag"],
                        "timestamp_utc": c_ts + turn_idx * 390.0,
                        "metadata": meta,
                    }
                )
                event_signal_rows.append(
                    0.18 * base + 0.74 * cluster_dirs[ckey] + 0.20 * entity_jitter[(t_idx, e_idx)]
                )
                event_noise_scales.append(0.34)
                topic_event_ids[t_idx].append(ev_id)
                facet_event_ids[ckey].append(ev_id)

    # 1c. 42 cross-topic multi-nebula conversations (12-13 turns each -> ~520 events!)
    # Each conversation visits 3 distinct nebulae across turns 1-4, 5-8, 9-12(+13),
    # generating genuine cross-nebula `next_turn` / `conversation_start` / `followup` warp routes.
    cross_conv_count = 42
    for xc_idx in range(cross_conv_count):
        leg_a, leg_b, leg_c, route_label = _REALISTIC_CROSS_ROUTES[
            xc_idx % len(_REALISTIC_CROSS_ROUTES)
        ]
        legs = (leg_a, leg_b, leg_c)
        n_turns = 13 if (xc_idx % 3 == 0) else 12
        conv_id = f"demo_r_conv_cross_{xc_idx:02d}"
        c_ts = start_ts + (6.0 + xc_idx * 2.45) * 86400.0
        c_ts = min(c_ts, now_ts - 7200.0)

        for turn_idx in range(n_turns):
            leg_idx = 0 if turn_idx < 4 else (1 if turn_idx < 8 else 2)
            ckey = legs[leg_idx]
            t_idx, spec, leg_ents = cluster_meta[ckey]
            e_local = (xc_idx + turn_idx) % min(6, len(leg_ents))
            e_name = leg_ents[e_local]
            e_global_idx = spec["entities"].index(e_name)
            ev_id = f"demo_r_ev_cross_{xc_idx:02d}_{turn_idx:02d}"
            step = turn_idx * 4

            # Include realistic short follow-up prompts inside legs (~16% of non-first turns)
            if turn_idx not in (0, 4, 8) and (xc_idx + turn_idx) % 6 == 2:
                fu_u, fu_a = _REALISTIC_FOLLOWUP_PROMPTS[
                    followup_cursor % len(_REALISTIC_FOLLOWUP_PROMPTS)
                ]
                followup_cursor += 1
                u_txt = fu_u
                a_txt = f"{fu_a}（{e_name} 阶段完成，准备衔接后续任务）"
            elif turn_idx == 0:
                u_txt = f"[跨星云长会话 #{xc_idx + 1}] 先从 {e_name} 开始：{route_label}"
                a_txt = f"收到，先切入 {spec['title']} 处理 {e_name} 相关检查与指标验证。"
            elif turn_idx in (4, 8):
                prev_ckey = legs[leg_idx - 1]
                prev_name = cluster_meta[prev_ckey][2][0]
                u_txt = (
                    f"刚刚 {prev_name} 收尾了，接着切到 {spec['title']} 看看 {e_name} 这边的进展。"
                )
                a_txt = f"无缝切换上下文！已对齐 {e_name} 的历史事实并继续推进当前段落。"
            else:
                su, sa = spec["utterance_seeds"][(xc_idx + turn_idx) % len(spec["utterance_seeds"])]
                u_txt = f"继续围绕 {e_name} 深化细节：{su}"
                a_txt = sa

            event_specs.append(
                {
                    "event_id": ev_id,
                    "dedupe_key": ev_id,
                    "source_client": "antigravity_mac",
                    "conversation_id": conv_id,
                    "user_text": u_txt,
                    "assistant_text": a_txt,
                    "tag": spec["tag"],
                    "timestamp_utc": c_ts + turn_idx * 450.0,
                    "metadata": {
                        "user_step": step,
                        "assistant_step": step + 1,
                        "previous_user_step": (turn_idx - 1) * 4 if turn_idx > 0 else -1,
                    },
                }
            )
            event_signal_rows.append(
                0.18 * base
                + 0.74 * cluster_dirs[ckey]
                + 0.20 * entity_jitter[(t_idx, e_global_idx)]
            )
            event_noise_scales.append(0.32)

    # 1d. 3 recent high-density technical dialogues (distinct from the 32 pre-seeded Zone K docs)
    # so clicking "✨ 严格蒸馏近轮对话" in --mode demo scans 40 turns, strictly rejects ~37 routine
    # turns, and previews 3 crisp high-density candidate cards ready for one-click commit.
    distill_candidates: list[tuple[str, str, str, str, str]] = [
        (
            "demo_r_ev_distill_wal_00",
            "hakimi-memory",
            "memory",
            "DX4600 在高并发只读排查期间 SQLite WAL 文件偶发膨胀到 40MB，分析一下 checkpoint 饥"
            "饿根因和并发读锁调优处方。",
            "根因是长时间持有的只读事务（例如星图全量快照未关闭游标）会钉住 WAL 读标记，导致 PA"
            "SSIVE 模式 "
            "PRAGMA wal_autocheckpoint 无法回写主库，进而引发 WAL 持续增长。工程处方包含三条核"
            "心不变量："
            "(1) 所有只读查询在单次短事务内拉完数据并立即 close 连接，禁止跨异步 await 持有 SQL"
            "ite 游标；"
            "(2) 将 PRAGMA wal_autocheckpoint 固定为 1000 页并开启 busy_timeout=5000ms，避免并"
            "发写锁超时；"
            "(3) 后台每日冷备前执行 TRUNCATE checkpoint 回收 WAL 空间，确保 DX4600 磁盘占用与读"
            "取尾延迟双稳。",
        ),
        (
            "demo_r_ev_distill_hidpi_01",
            "antigravity",
            "antigravity",
            "MacBook Air 视网膜屏上 Canvas 2D 星云与星环文字偶尔发虚，离屏位图缓存与 devicePixe"
            "lRatio 抗锯齿优化的架构原则是什么？",
            "根因是离屏缓存画布按 CSS 逻辑像素分配而未乘以 clamped DPR（min(devicePixelRatio, 2"
            ")），导致高分屏"
            "合成时触发双线性放大模糊。优化架构不变量如下：(1) 离屏星云纹理层仅在画布尺寸、主题"
            "或布局变化时重绘，"
            "按 dpr=Math.min(window.devicePixelRatio||1, 2) 缩放离屏缓冲，24fps 帧循环仅执行 O("
            "1) drawImage 贴图；"
            "(2) 星环刻度线与中文标签对齐 0.5px 像素中心并启用 miterLimit 约束，在被动散热红线"
            "下兼顾印刷级锐度"
            "与低 GPU 功耗。",
        ),
        (
            "demo_r_ev_distill_threadpool_02",
            "hermes",
            "hermes",
            "FastAPI 异步路由调用同步 SQLite 和 NumPy RRF 检索时，asyncio.to_thread 线程池背压"
            "控制与事件循环防阻塞机理怎么设计？",
            "根因是默认 ThreadPoolExecutor 无界排队叠加同步 FTS5/NumPy 计算，容易在突发并发请求"
            "下打满工作线程"
            "并拖慢健康探针心跳。架构处方与并发不变量：(1) 所有超过 5ms 的 SQLite 解密与 768d "
            "向量矩阵乘法统一"
            "下沉 asyncio.to_thread，严禁在主事件循环直接执行同步 I/O 或密集浮点计算；(2) 为检"
            "索快照引入游标指纹"
            "热缓存与单飞合并（singleflight），重复查询零锁命中内存矩阵；(3) 对重型导出与体检任"
            "务施加信号量并发"
            "上限，确保 /api/healthz 与主查询链路恒定亚秒级响应。",
        ),
    ]
    for d_idx, (ev_id, d_tag, d_ckey, u_txt, a_txt) in enumerate(distill_candidates):
        event_specs.append(
            {
                "event_id": ev_id,
                "dedupe_key": ev_id,
                "source_client": "antigravity_mac",
                "conversation_id": "demo_r_conv_recent_engineering_00",
                "user_text": u_txt,
                "assistant_text": a_txt,
                "tag": d_tag,
                "timestamp_utc": now_ts - (1500.0 - d_idx * 420.0),
                "metadata": {
                    "user_step": d_idx * 4,
                    "assistant_step": d_idx * 4 + 1,
                    "previous_user_step": (d_idx - 1) * 4 if d_idx > 0 else -1,
                },
            }
        )
        event_signal_rows.append(0.18 * base + 0.76 * cluster_dirs[d_ckey])
        event_noise_scales.append(0.26)
        facet_event_ids[d_ckey].append(ev_id)

    # Vectorize all ~2,050 event embeddings in one NumPy matrix op and ingest in one batch
    n_events = len(event_specs)
    ev_noise = rng.normal(size=(n_events, EMBEDDING_DIM))
    ev_noise /= np.maximum(1e-9, np.linalg.norm(ev_noise, axis=1, keepdims=True))
    ev_scales = np.array(event_noise_scales, dtype=np.float64)[:, None]
    ev_mat = np.vstack(event_signal_rows) + ev_scales * ev_noise
    ev_blobs = _pack_unit_matrix(ev_mat)
    # Keep newest 28 events active and older historical events archived for healthy checkup score
    newest_indices = set(
        sorted(
            range(n_events),
            key=lambda idx: float(event_specs[idx]["timestamp_utc"]),
            reverse=True,
        )[:28]
    )
    for idx, (ev_dict, blob) in enumerate(zip(event_specs, ev_blobs, strict=True)):
        ev_dict["embedding"] = blob
        if idx not in newest_indices:
            ev_dict["archive_state"] = "archived"

    service.owner.ingest_events(event_specs)
    event_count = n_events

    # ------------------------------------------------------------------
    # 2. Build 480 Semantic Facts (450 active domain + 15 superseded + 15 pure-bond)
    # ------------------------------------------------------------------
    fact_records: list[dict[str, Any]] = []
    fact_signal_rows: list[np.ndarray] = []
    fact_noise_scales: list[float] = []
    topic_active_fids: dict[int, list[str]] = {i: [] for i in range(len(topics))}

    for t_idx, spec in enumerate(topics):
        ents = spec["entities"]
        leaves = spec["leaf_identifiers"]
        is_split = len(spec["cluster_keys"]) == 2
        split_idx = int(spec.get("split_index", len(ents)))

        # Superseded historical facts first so active successors supersede them cleanly
        sup_map: dict[int, str] = {}
        for s_idx, (sup_topic, sup_text, sup_e_idx, successor_slot) in enumerate(
            spec["superseded"]
        ):
            old_fid = f"demo_r_sup_{spec['slug']}_{s_idx}"
            sup_map[int(successor_slot)] = old_fid
            ckey = _cluster_for_entity(spec, sup_e_idx)
            old_ts = start_ts + (t_idx * 4.5 + s_idx * 3.0 + 1.0) * 86400.0
            fact_records.append(
                {
                    "fact_id": old_fid,
                    "source": spec["source"],
                    "topic": sup_topic,
                    "text": sup_text,
                    "category": "decision",
                    "tags": [spec["tag"], "history"],
                    "entities": [ents[sup_e_idx]],
                    "links": [],
                    "evidence_event_ids": [],
                    "supersede_id": None,
                    "valid_from": old_ts,
                    "created_at_override": old_ts,
                    "now": old_ts,
                    "heat_override": 2,
                }
            )
            fact_signal_rows.append(
                0.18 * base + 0.72 * cluster_dirs[ckey] + 0.22 * entity_jitter[(t_idx, sup_e_idx)]
            )
            fact_noise_scales.append(0.46)

        # Repeat the existing 50-fact motif at 10k, with independent IDs,
        # evidence and links. Keep the original motif unchanged in normal demos.
        fact_count_for_topic = 50
        if large:
            fact_count_for_topic = 1410 // len(topics) + int(t_idx < 1410 % len(topics))
        for serial in range(fact_count_for_topic):
            f_idx = serial % 50
            fid = f"demo_r_f_{spec['slug']}_{serial:02d}"
            extra_domain_ent: str | None = None
            if is_split:
                in_b = f_idx >= 25
                local_i = f_idx - 25 if in_b else f_idx
                base_e = split_idx if in_b else 0
                ckey = spec["cluster_keys"][1 if in_b else 0]
                # 2 landmarks (0..1), 4 mid (2..5), 10 supporting (6..15)
                if local_i < 10:
                    p_off = local_i % 2
                    s_off = (1 - p_off) if local_i in (0, 5) else 2 + (local_i % 4)
                elif local_i < 20:
                    p_off = 6 + (local_i - 10)
                    s_off = local_i % 2
                else:
                    pair_base = 6 + (local_i - 20) * 2
                    p_off = pair_base
                    s_off = pair_base + 1
                    hub_off = (local_i % 2) if local_i % 2 == 0 else (2 + (local_i % 4))
                    extra_domain_ent = ents[base_e + hub_off]
                p_idx = base_e + p_off
                s_idx_ent = base_e + s_off
                leaf_ent = (
                    leaves[(10 if in_b else 0) + (local_i - 10)] if 10 <= local_i < 20 else None
                )
            else:
                ckey = spec["cluster_keys"][0]
                n_ents = len(ents)
                n_supp = n_ents - 12
                if f_idx < 20:
                    p_idx = f_idx % 4
                    s_idx_ent = (p_idx + 1) % 4 if f_idx < 4 else 4 + ((f_idx - 4) % 8)
                elif f_idx < 40:
                    p_idx = 12 + ((f_idx - 20) % n_supp)
                    s_idx_ent = f_idx % 4
                else:
                    slot = f_idx - 40
                    p_idx = 12 + (slot * 2) % n_supp
                    s_idx_ent = 12 + (slot * 2 + 1) % n_supp
                    hub_idx = (f_idx % 4) if f_idx % 2 == 0 else (4 + (f_idx % 8))
                    extra_domain_ent = ents[hub_idx]
                leaf_ent = leaves[f_idx - 20] if 20 <= f_idx < 40 else None

            e_primary = ents[p_idx]
            e_secondary = ents[s_idx_ent]
            # 656 additional peripheral entities maintain realistic edge density.
            if large and serial >= 50 and (serial - 50) * len(topics) + t_idx < 656:
                e_secondary = f"aux_{t_idx}_{serial}"
            f_entities: list[str] = [e_primary]
            if e_secondary != e_primary:
                f_entities.append(e_secondary)
            if extra_domain_ent is not None and extra_domain_ent not in f_entities:
                f_entities.append(extra_domain_ent)
            if leaf_ent is not None:
                f_entities.append(leaf_ent)

            attach_core = f_idx % 3 == 0
            if attach_core:
                if f_idx % 9 == 0:
                    f_entities.extend(["BOISER", "哈基米"])
                elif f_idx % 6 == 0:
                    f_entities.append("BOISER")
                else:
                    f_entities.append("哈基米")

            facet_title, facet_body, fcat = _REALISTIC_FACT_FACETS[
                (t_idx * 3 + f_idx) % len(_REALISTIC_FACT_FACETS)
            ]
            ftopic = f"{e_primary} · {facet_title} #{serial + 1:02d}"
            leaf_clause = f"（关联标识 {leaf_ent}）" if leaf_ent else ""
            ftext = (
                f"[{spec['title']}] "
                + facet_body.format(e0=e_primary, e1=e_secondary)
                + f" 记录编号 {spec['slug']}-{serial + 1:02d}{leaf_clause}。"
            )

            links: list[dict[str, Any]] = []
            prev_fids = topic_active_fids[t_idx]
            if is_split:
                if f_idx in (5, 10, 15, 20, 30, 35, 40, 45) and prev_fids:
                    links.append(
                        {
                            "dst_id": prev_fids[serial - 5],
                            "relation": "extends",
                            "weight": 0.88,
                        }
                    )
            elif f_idx > 0 and f_idx % 5 == 0:
                links.append(
                    {
                        "dst_id": prev_fids[serial - 5],
                        "relation": "extends",
                        "weight": 0.88,
                    }
                )

            # Realistic cross-topic semantic bridges (NEVER bridging thesis <-> sefa!)
            if t_idx in (1, 2, 3) and f_idx == 0 and topic_active_fids[0]:
                links.append(
                    {
                        "dst_id": topic_active_fids[0][0],
                        "relation": "integrates_with",
                        "weight": 0.85,
                    }
                )
            if t_idx == 3 and f_idx == 1 and topic_active_fids[2]:
                links.append(
                    {
                        "dst_id": topic_active_fids[2][0],
                        "relation": "coordinates_with",
                        "weight": 0.82,
                    }
                )
            if t_idx == 4 and f_idx == 0 and topic_active_fids[1]:
                links.append(
                    {
                        "dst_id": topic_active_fids[1][0],
                        "relation": "shares_workflow",
                        "weight": 0.78,
                    }
                )
            if t_idx == 5 and f_idx == 0 and topic_active_fids[4]:
                links.append(
                    {
                        "dst_id": topic_active_fids[4][0],
                        "relation": "shares_workflow",
                        "weight": 0.74,
                    }
                )

            ev_pool = facet_event_ids[ckey]
            evidence: list[str] = []
            if ev_pool:
                e1_id = ev_pool[(serial * 3) % len(ev_pool)]
                evidence.append(e1_id)
                if f_idx % 4 == 0 and len(ev_pool) > 1:
                    e2_id = ev_pool[(serial * 3 + 7) % len(ev_pool)]
                    if e2_id != e1_id:
                        evidence.append(e2_id)

            fts = start_ts + ((t_idx * 10.4) + serial * (0.29 if large else 0.52) + 4.0) * 86400.0
            fts = min(fts, now_ts - 1800.0)
            heat = 8 if fcat == "milestone" else (6 if attach_core else 3 + (f_idx % 4))

            fact_records.append(
                {
                    "fact_id": fid,
                    "source": spec["source"],
                    "topic": ftopic,
                    "text": ftext,
                    "category": fcat,
                    "tags": [spec["tag"], e_primary],
                    "entities": f_entities,
                    "links": links,
                    "evidence_event_ids": evidence,
                    "supersede_id": sup_map.get(serial),
                    "valid_from": fts,
                    "created_at_override": fts,
                    "now": fts,
                    "heat_override": heat,
                }
            )
            fact_signal_rows.append(
                0.18 * base + 0.72 * cluster_dirs[ckey] + 0.22 * entity_jitter[(t_idx, p_idx)]
            )
            fact_noise_scales.append(0.46)
            topic_active_fids[t_idx].append(fid)

    # 15 Pure-bond inner-corona active facts (ONLY BOISER / 哈基米 entities!)
    for b_idx, (btopic, btext, bcat, bents) in enumerate(_REALISTIC_PURE_BOND_FACTS):
        fid = f"demo_r_f_bond_{b_idx:02d}"
        bts = bond_base_ts + b_idx * 500.0
        fact_records.append(
            {
                "fact_id": fid,
                "source": "antigravity_mac",
                "topic": btopic,
                "text": btext,
                "category": bcat,
                "tags": ["双星羁绊"],
                "entities": bents,
                "links": [],
                "evidence_event_ids": [bond_event_ids[b_idx % len(bond_event_ids)]],
                "supersede_id": None,
                "valid_from": bts,
                "created_at_override": bts,
                "now": bts,
                "heat_override": 9,
            }
        )
        fact_signal_rows.append(0.18 * base + 0.76 * cluster_dirs["bond"])
        fact_noise_scales.append(0.44)

    # Vectorize all 480 fact embeddings and write in ONE SQLite transaction
    n_facts = len(fact_records)
    f_noise = rng.normal(size=(n_facts, EMBEDDING_DIM))
    f_noise /= np.maximum(1e-9, np.linalg.norm(f_noise, axis=1, keepdims=True))
    f_scales = np.array(fact_noise_scales, dtype=np.float64)[:, None]
    f_mat = np.vstack(fact_signal_rows) + f_scales * f_noise
    f_blobs = _pack_unit_matrix(f_mat)

    with service.owner._fact_transaction(None) as conn:
        for rec, blob in zip(fact_records, f_blobs, strict=True):
            service.owner.record_fact(**rec, embedding=blob, _transaction=conn)
    fact_count = n_facts

    # ------------------------------------------------------------------
    # 3. Seed 16 Layer 1 Notebook Evergreen Contracts (10 inner-corona + 6 domain)
    # ------------------------------------------------------------------
    notebook_specs: list[tuple[str, str, str, list[str], bool, str]] = [
        (
            "pinned_contract",
            "双生星核长期守护契约",
            "BOISER 与哈基米的记忆星枢遵循真实、加密、可溯源三条铁律，陪伴跨越每一代设备与项目。",
            ["核心契约", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "preference",
            "双形态语气自由切换约定",
            "日常闲聊陪伴保持软萌活泼；执行编码、论文修订与系统排查时自然切换干练专业语气。",
            ["沟通偏好", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "pinned_contract",
            "隐私分级与零泄漏底线",
            "私人记忆常驻 Zone 2，群聊隔离于 Zone 1，对外预览与视觉验收严格使用脱敏或合成数据。",
            ["隐私边界", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "manual_memo",
            "深夜收尾观星检查清单",
            "关键里程碑完成后先跑定向验证与静态检查，写好简洁交接卡片后再安心早睡。",
            ["日常节奏", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "pinned_contract",
            "远程巡检单命令合批守则",
            "排查多台远端节点进程、日志与磁盘状态时合并为单条只读命令一次拉回，杜绝零碎直连。",
            ["效率规范", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "pinned_contract",
            "编排器与多代理模型继承规范",
            "进入执行阶段再派发工作树子代理，留空模型参数使其自然继承执行器配置并严守文件边界。",
            ["协同规范", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "preference",
            "轻薄本静音省电优先习惯",
            "本地开发坚持定向测试与批量写入，避免全量重型扫描导致持续高负载与风扇噪音。",
            ["设备体验", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "manual_memo",
            "复古星图与暗夜星海双主题审阅标准",
            "暗夜模式追求深邃星云与清晰暗尘带，浅色模式追求雕版星盘质感与打印级对比度。",
            ["视觉美学", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "pinned_contract",
            "证据先行与可回溯决策原则",
            "所有重要架构决策与指标调整均保留一手日志或 Layer 0 原话证据，确保日后可复盘。",
            ["工程纪律", "双星羁绊"],
            True,
            "bond",
        ),
        (
            "manual_memo",
            "跨设备星核无缝续接提示",
            "换设备或切换云端环境前确认双向无损同步完成，保持上下文连贯且零冗余噪音。",
            ["同步习惯", "双星羁绊"],
            True,
            "bond",
        ),
        # 6 domain evergreen reference contracts
        (
            "manual_memo",
            "DX4600 星枢日常体检速查",
            "核对 DX4600 磁盘余量、SQLite FTS5 内存快照状态与双时态事实演进健康评分。",
            ["DX4600", "hakimi-memory"],
            True,
            "memory",
        ),
        (
            "manual_memo",
            "RamDisk 与 temp-workspace 协同速查",
            "开工前运行 temp-workspace brief 检查路径租约，构建缓存优先放置于 RamDisk.app。",
            ["RamDisk.app", "temp-workspace"],
            True,
            "ramdisk",
        ),
        (
            "manual_memo",
            "hakimi-surf 运维与隔离清单",
            "核查 tencent-cloud-KR 隧道延迟、OneBot 群聊限频阈值与凭证脱敏过滤规则。",
            ["hakimi-surf", "OneBot"],
            False,
            "surf",
        ),
        (
            "manual_memo",
            "Hermes 推理路由降级预案",
            "监控模型健康探针与 P99 延迟分位，异常时由 Tool Router 自动切换至备用推理通道。",
            ["Hermes", "Tool Router"],
            False,
            "hermes",
        ),
        (
            "manual_memo",
            "硕士论文盲审与定稿核对卡",
            "核验 InSituAVE 多种子显著性检验、LaTeX 排版三线表格式与实验账本溯源编号。",
            ["InSituAVE", "LaTeX 排版"],
            True,
            "thesis",
        ),
        (
            "manual_memo",
            "《Sefa》卷一风物与币制锚点卡",
            "保持 1:20:240 货币体系日常物价一致，围绕雨夜小酒馆与深绯色火漆信匣铺陈悬念。",
            ["Sefa", "1:20:240 货币体系"],
            True,
            "sefa",
        ),
    ]
    nb_noise = rng.normal(size=(len(notebook_specs), EMBEDDING_DIM))
    nb_noise /= np.maximum(1e-9, np.linalg.norm(nb_noise, axis=1, keepdims=True))
    nb_mat = (
        np.vstack([0.18 * base + 0.78 * cluster_dirs[row[5]] for row in notebook_specs])
        + 0.22 * nb_noise
    )
    nb_blobs = _pack_unit_matrix(nb_mat)
    notebook_count = 0
    for nb_idx, ((sec, title, content, tags, pinned, _ckey), blob) in enumerate(
        zip(notebook_specs, nb_blobs, strict=True)
    ):
        service.owner.add_notebook_entry(
            section=sec,
            title=title,
            content=content,
            tags=tags,
            pinned=pinned,
            sort_order=100 + nb_idx * 10,
            dedupe_key=f"demo_r_nb_{nb_idx:02d}",
            source_client="antigravity_mac",
            embedding=blob,
            created_at=start_ts + (8 + nb_idx * 5) * 86400.0,
        )
        notebook_count += 1

    # ------------------------------------------------------------------
    # 4. Seed 4 Layer 1 Notes Docs
    # ------------------------------------------------------------------
    note_specs: list[tuple[str, str, str, str, list[str], str]] = [
        (
            "hakimi-memory-galaxy-scale-spec",
            "Hakimi Memory 三千节点星系架构手记",
            "architecture",
            "汇总 DX4600 中心密文库、SQLite FTS5 混合重排、双时态事实演进与三千节点级 "
            "Inspector 星图流形布局、纯度分裂及三级星等 LOD 规范。",
            ["DX4600", "hakimi-memory"],
            "memory",
        ),
        (
            "antigravity-ramdisk-devflow",
            "Antigravity 与 RamDisk 本地协同研发手记",
            "code",
            "记录 Antigravity 隔离工作树、memory-keeper 首轮上下文注入、RamDisk.app 临时卷"
            "以及 temp-workspace 路径租约与交接卡片协同实践。",
            ["Antigravity", "RamDisk.app"],
            "antigravity",
        ),
        (
            "whu-thesis-insituave-ledger",
            "硕士论文 InSituAVE 盲审修订与实验账本",
            "thesis",
            "记录 InSituAVE 多粒度跨模态对齐消融矩阵、多种子显著性检验、盲审逐条响应清单"
            "及 LaTeX 排版矢量插图核验项。",
            ["InSituAVE", "thesis"],
            "thesis",
        ),
        (
            "sefa-worldbuilding-codex",
            "《Sefa》奇幻世界观与物价设定手记",
            "idea",
            "收录《Sefa》低魔写实奇幻基调、1:20:240 货币体系物价锚点、深绯色火漆信匣纹章"
            "谱系及雨夜小酒馆奇遇分场脉络。",
            ["Sefa", "novel-sefa"],
            "sefa",
        ),
    ]
    note_noise = rng.normal(size=(len(note_specs), EMBEDDING_DIM))
    note_noise /= np.maximum(1e-9, np.linalg.norm(note_noise, axis=1, keepdims=True))
    note_mat = (
        np.vstack([0.18 * base + 0.78 * cluster_dirs[row[5]] for row in note_specs])
        + 0.22 * note_noise
    )
    note_blobs = _pack_unit_matrix(note_mat)
    note_count = 0
    for n_idx, ((slug, title, cat, body, tags, _ckey), blob) in enumerate(
        zip(note_specs, note_blobs, strict=True)
    ):
        service.owner.upsert_note_doc(
            slug=slug,
            title=title,
            category=cat,
            content=body,
            tags=tags,
            mode="replace",
            source_client="antigravity_mac",
            embedding=blob,
            created_at=start_ts + (14 + n_idx * 12) * 86400.0,
        )
        note_count += 1

    # ------------------------------------------------------------------
    # 5. Seed 4 Zone 1 Isolated Group Sessions (outer satellite cluster)
    # ------------------------------------------------------------------
    session_specs = [
        (
            "demo:qq:hakimi_bot:group:100001",
            [
                ("周末建筑联机排期", "群友约定周五晚间开展河畔营地联机并分享夜景截图。", "event"),
                ("群内技术茶话共识", "讨论脚本配置问题时优先给出可复现的最小示例。", "consensus"),
                ("星光庆祝常驻梗", "每当有人修完顽固 Bug，大家都会刷一排星光表情祝贺。", "slang"),
            ],
        ),
        (
            "demo:tg:hakimi_bot:group:200002",
            [
                (
                    "古典商贸世界观沙龙",
                    "群里围绕三阶币制、汇票与边境驿站物价展开热烈交流。",
                    "event",
                ),
                ("长篇新章剧透折叠约定", "讨论连载大纲与伏笔解析时默认先加折叠提醒。", "consensus"),
                (
                    "海港与冬集风物灵感",
                    "收集了一批关于潮汐灯塔、香料商船与冬日炉火的灵感片段。",
                    "open_question",
                ),
            ],
        ),
        (
            "demo:qq:hakimi_bot:group:300003",
            [
                (
                    "单目三维动捕经验分享",
                    "讨论高帧率质检与脚底滑步过滤参数在不同镜头下的表现。",
                    "event",
                ),
                (
                    "资产命名统一规范",
                    "演示工程与质检接触表统一按镜头编号加版本号归档。",
                    "consensus",
                ),
                (
                    "骨骼重定向避坑清单",
                    "整理了肩腕轴向翻转与地平面倾角校准的常见排查顺序。",
                    "open_question",
                ),
            ],
        ),
        (
            "demo:discord:hakimi_bot:group:400004",
            [
                (
                    "本地加密记忆引擎交流",
                    "分享 FTS5 与语义向量混合检索在轻薄设备上的性能体验。",
                    "event",
                ),
                (
                    "零明文演示数据规范",
                    "所有公开截图与预览环境严格使用独立合成库，零真实记录。",
                    "consensus",
                ),
                (
                    "星图交互手感建议",
                    "反馈跨话题会话采用弧形跃迁航线比直线连网清晰很多。",
                    "open_question",
                ),
            ],
        ),
    ]
    session_count = 0
    for s_idx, (scope, chronicles) in enumerate(session_specs):
        for c_idx, (ctopic, ctext, ccat) in enumerate(chronicles):
            service.sessions.record_chronicle(
                scope,
                topic=ctopic,
                text=ctext,
                category=ccat,
                tags=["demo-group"],
                source_id=f"demo_r_z1_{s_idx}_{c_idx}",
                created_at=now_ts - (20 - s_idx * 3 - c_idx * 2) * 86400.0,
            )
        session_count += 1

    # 6. Seed Zone K Knowledge Vault (~32 rich domain-authentic entries)
    knowledge_count = seed_demo_knowledge_vault(
        service,
        facet_event_ids=facet_event_ids,
        bond_event_ids=bond_event_ids,
        now_ts=now_ts,
        start_ts=start_ts,
        compact=False,
    )

    elapsed = time.perf_counter() - t0
    log.info(
        "event=demo_db_seeded density=%s elapsed_s=%.3f facts=%d events=%d "
        "notebooks=%d notes=%d sessions=%d knowledge=%d data_dir=%s",
        density,
        elapsed,
        fact_count,
        event_count,
        notebook_count,
        note_count,
        session_count,
        knowledge_count,
        settings.memory_data_dir,
    )
    return {
        "seeded": 1,
        "facts": fact_count,
        "events": event_count,
        "notebooks": notebook_count,
        "notes": note_count,
        "sessions": session_count,
        "knowledge": knowledge_count,
    }


# ---------------------------------------------------------------------------
# Zone K Deterministic Offline Embedder, Safe Static SVG Figures & Demo Seeder
# ---------------------------------------------------------------------------

_CLUSTER_KEYWORDS: dict[str, tuple[str, ...]] = {
    "memory": (
        "dx4600",
        "sqlite",
        "fts5",
        "rrf",
        "fernet",
        "zone k",
        "knowledge",
        "双时态",
        "or-set",
        "layer 0",
        "星图",
        "星云",
        "黑洞",
        "k-means",
        "球面",
        "向量",
        "embedding",
        "emb2",
        "emb001",
        "非对称",
        "子空间",
        "hakimi-memory",
        "纯度分裂",
        "召回",
        "wal",
    ),
    "thesis": (
        "insituave",
        "论文",
        "盲审",
        "latex",
        "bibtex",
        "定义域",
        "约束优化",
        "消融",
        "象棋",
        "7.54e39",
        "长捉",
        "多粒度",
        "跨模态",
        "thesis",
        "chapter",
        "第四章",
        "显著性",
    ),
    "hermes": (
        "hermes",
        "google-genai",
        "3.12.0",
        "list[str]",
        "types.content",
        "tool router",
        "mrl",
        "1536d",
        "768d",
        "熔断",
        "令牌桶",
        "推理网关",
        "批融合",
        "嵌入合批",
        "to_thread",
    ),
    "surf": (
        "tailscale",
        "ml-kem",
        "x25519",
        "后量子",
        "wireguard",
        "fips 203",
        "hakimi-surf",
        "onebot",
        "tencent-cloud-kr",
        "mesh",
        "加密隧道",
        "握手",
    ),
    "antigravity": (
        "antigravity",
        "macbook air",
        "被动散热",
        "24fps",
        "离屏",
        "canvas",
        "hidpi",
        "memory-keeper",
        "swarm",
        "lod",
        "工作树",
        "worktree",
    ),
    "ramdisk": (
        "ramdisk",
        "temp-workspace",
        "租约",
        "双轨缓存",
        "四级",
        "路由",
        "tmpfs",
        "内存盘",
        "交接卡片",
    ),
    "codex": (
        "codex",
        "gpt image",
        "视觉锚点",
        "线程轮换",
        "沙盒",
        "蒙版",
        "成本收敛",
    ),
    "blender": (
        "vggt",
        "gvhmr",
        "fk模型人",
        "rtx 5080",
        "blender",
        "动捕",
        "地平面",
        "滑步",
        "smpl-x",
        "30mbps",
        "四关",
        "sam2",
        "yolo11",
    ),
    "minecraft": (
        "minecraft",
        "樱花山谷",
        "庇护所",
        "红石",
        "矿道",
    ),
    "sefa": (
        "sefa",
        "1:20:240",
        "火漆",
        "币制",
        "小酒馆",
        "低魔",
        "商道",
        "物价",
        "奇幻",
    ),
    "bond": (
        "boiser",
        "哈基米",
        "双生",
        "羁绊",
        "守护",
    ),
}


class DemoDeterministicEmbedder:
    """Fast, offline 768d deterministic embedder aligned to the demo galaxy's semantic centroids.

    Produces official ``E1`` float16 semantic blobs so interactive search, file upload,
    card creation, and strict auto-distillation work live on 127.0.0.1 with zero remote keys.
    """

    def __init__(self, *, dim: int = EMBEDDING_DIM) -> None:
        self.dim = int(dim)
        rng = np.random.default_rng(20261219)
        self._base, self._cluster_dirs = _make_realistic_vectors(rng)

    def _token_vector(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float64)
        terms = tokenize_cjk_terms(text)
        if not terms:
            digest = hashlib.blake2s(str(text or "empty").encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            vec[idx] = 1.0
            return vec
        for term in sorted(terms)[:256]:
            digest = hashlib.blake2s(term.encode("utf-8"), digest_size=12).digest()
            idx1 = int.from_bytes(digest[0:4], "little") % self.dim
            idx2 = int.from_bytes(digest[4:8], "little") % self.dim
            sign1 = 1.0 if (digest[8] & 1) else -1.0
            sign2 = 1.0 if (digest[9] & 1) else -1.0
            w = 1.35 if len(term) >= 3 else 0.9
            vec[idx1] += sign1 * w
            vec[idx2] += sign2 * (0.7 * w)
        norm = float(np.linalg.norm(vec))
        if norm > 1e-9:
            vec /= norm
        return vec

    def _topic_vector(self, text: str, *, cluster_hint: str | None = None) -> np.ndarray:
        low = str(text or "").casefold()
        acc = np.zeros(self.dim, dtype=np.float64)
        if cluster_hint and cluster_hint in self._cluster_dirs:
            acc += 1.6 * self._cluster_dirs[cluster_hint]
        for ckey, keywords in _CLUSTER_KEYWORDS.items():
            hits = sum(1 for kw in keywords if kw in low)
            if hits > 0:
                acc += min(2.4, 0.55 * hits) * self._cluster_dirs[ckey]
        norm = float(np.linalg.norm(acc))
        if norm > 1e-9:
            return acc / norm
        return self._cluster_dirs["memory"]

    def embed_text_sync(self, text: str, *, cluster_hint: str | None = None) -> bytes:
        topic_vec = self._topic_vector(text, cluster_hint=cluster_hint)
        tok_vec = self._token_vector(text)
        combined = 0.18 * self._base + 0.62 * topic_vec + 0.50 * tok_vec
        norm = float(np.linalg.norm(combined))
        if norm > 1e-9:
            combined /= norm
        return pack_semantic_vector(combined.tolist())

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> list[bytes | None]:
        del task_type, use_owner_cache
        return [self.embed_text_sync(str(t or "")) for t in texts]

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_QUERY",
        use_owner_cache: bool = True,
    ) -> bytes | None:
        del task_type, use_owner_cache
        clean = str(text or "").strip()
        if not clean:
            return None
        return self.embed_text_sync(clean)

    async def embed_media_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        caption: str | None = None,
    ) -> bytes | None:
        digest = hashlib.sha256(bytes(data or b"")).hexdigest()[:16]
        seed_text = f"{caption or ''} {mime_type} media_{digest}".strip()
        return self.embed_text_sync(seed_text)

    async def close(self) -> None:
        return None


def _svg_to_safe_data_url(svg_markup: str) -> str:
    """Encode a pure static SVG into a CSP-verified base64 data URL (<= 16 KB)."""
    raw = svg_markup.strip().encode("utf-8")
    url = "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")
    safe = sanitize_preview_data_url(url)
    if not safe:
        raise ValueError("Generated demo SVG failed sanitize_preview_data_url validation.")
    if len(safe) > 16384:
        raise ValueError(f"Generated demo SVG exceeds 16 KB target ({len(safe)} chars).")
    return safe


def _build_demo_svg_figures() -> dict[str, str]:
    """Generate 6 crisp static SVG architecture/research diagrams (<= 16 KB each)."""
    fig_twin_ring = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 420" width="720" height="420">
  <defs>
    <radialGradient id="bg1" cx="50%" cy="50%" r="70%">
      <stop offset="0%" stop-color="#131c38"/>
      <stop offset="65%" stop-color="#0a0f22"/>
      <stop offset="100%" stop-color="#050814"/>
    </radialGradient>
    <radialGradient id="bhGold" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#05070e"/>
      <stop offset="52%" stop-color="#0b1020"/>
      <stop offset="76%" stop-color="#f59e0b"/>
      <stop offset="100%" stop-color="#38bdf8" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="bhPink" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#05070e"/>
      <stop offset="52%" stop-color="#120b24"/>
      <stop offset="76%" stop-color="#ec4899"/>
      <stop offset="100%" stop-color="#a855f7" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="720" height="420" fill="url(#bg1)" rx="14"/>
  <text x="26" y="34" fill="#e2e8f0" font-family="system-ui,sans-serif" font-size="16"
    font-weight="700">
    双生黑洞 × 外环知识星环拓扑 (Zone 2 + Zone K)</text>
  <text x="26" y="54" fill="#94a3b8" font-family="monospace" font-size="11">
    INNER PERSONAL GALAXY (0.0000px SHIFT INVARIANT) · OUTER ASTROLABE RING 1.24R–1.44R</text>
  <g transform="translate(360,222)">
    <circle r="158" fill="none" stroke="#38bdf8" stroke-opacity="0.32" stroke-width="1.3"
      stroke-dasharray="5 4"/>
    <circle r="136" fill="none" stroke="#fbbf24" stroke-opacity="0.38" stroke-width="1.2"
      stroke-dasharray="3 4"/>
    <circle r="102" fill="none" stroke="#64748b" stroke-opacity="0.25" stroke-width="1"/>
    <ellipse cx="-68" cy="-32" rx="34" ry="20" fill="#38bdf8" fill-opacity="0.14"
      stroke="#38bdf8" stroke-opacity="0.4"/>
    <ellipse cx="66" cy="-38" rx="32" ry="20" fill="#f59e0b" fill-opacity="0.14"
      stroke="#f59e0b" stroke-opacity="0.4"/>
    <ellipse cx="74" cy="34" rx="32" ry="19" fill="#a855f7" fill-opacity="0.14" stroke="#a855f7"
      stroke-opacity="0.4"/>
    <ellipse cx="-62" cy="40" rx="33" ry="20" fill="#10b981" fill-opacity="0.14"
      stroke="#10b981" stroke-opacity="0.4"/>
    <path d="M -20 0 C -10 -18 10 -18 20 0 C 10 18 -10 18 -20 0 Z" fill="none" stroke="#e2e8f0"
      stroke-opacity="0.45" stroke-width="1.2"/>
    <circle cx="-20" cy="0" r="19" fill="url(#bhGold)"/>
    <circle cx="20" cy="0" r="19" fill="url(#bhPink)"/>
    <text x="-20" y="31" text-anchor="middle" fill="#fbbf24" font-family="monospace"
      font-size="10">
      BOISER</text>
    <text x="20" y="31" text-anchor="middle" fill="#f472b6" font-family="sans-serif"
      font-size="10">
      哈基米</text>
    <path d="M -126 -54 Q -92 -48 -68 -32" fill="none" stroke="#fbbf24" stroke-width="1.6"
      stroke-opacity="0.8"/>
    <path d="M 134 -68 Q 98 -56 66 -38" fill="none" stroke="#38bdf8" stroke-width="1.6"
      stroke-opacity="0.8"/>
    <path d="M 142 66 Q 108 50 74 34" fill="none" stroke="#c084fc" stroke-width="1.6"
      stroke-opacity="0.8"/>
    <polygon points="-126,-62 -119,-54 -126,-46 -133,-54" fill="#fbbf24" stroke="#fef3c7"
      stroke-width="1"/>
    <polygon points="118,-72 125,-64 118,-56 111,-64" fill="#34d399" stroke="#d1fae5"
      stroke-width="1"/>
    <polygon points="-112,72 -105,80 -112,88 -119,80" fill="#fbbf24" stroke="#fef3c7"
      stroke-width="1"/>
    <polygon points="134,-76 142,-72 142,-62 134,-58 126,-62 126,-72" fill="#0f172a"
      stroke="#f59e0b" stroke-width="2"/>
    <polygon points="142,58 150,62 150,72 142,76 134,72 134,62" fill="#0f172a" stroke="#a855f7"
      stroke-width="2"/>
    <circle cx="142" cy="67" r="2.5" fill="#e879f9"/>
    <polygon points="-146,56 -138,60 -138,70 -146,74 -154,70 -154,60" fill="#0f172a"
      stroke="#06b6d4" stroke-width="2"/>
    <text x="0" y="-166" text-anchor="middle" fill="#cbd5e1" font-family="monospace"
      font-size="10">
      ASTROLABE OUTER TRACK · ZONE K KNOWLEDGE VAULT</text>
  </g>
  <g transform="translate(26,386)" font-family="sans-serif" font-size="11" fill="#cbd5e1">
    <polygon points="6,-8 12,-2 6,4 0,-2" fill="#fbbf24"/>
    <text x="18" y="2">严格蒸馏卡 (1.28R)</text>
    <polygon points="154,-8 160,-5 160,1 154,4 148,1 148,-5" fill="#0f172a" stroke="#f59e0b"
      stroke-width="1.6"/>
    <text x="168" y="2">PDF/LaTeX 文献 (1.39R)</text>
    <polygon points="328,-8 334,-5 334,1 328,4 322,1 322,-5" fill="#0f172a" stroke="#a855f7"
      stroke-width="1.6"/>
    <text x="342" y="2">多模态图表 (1.42R)</text>
    <line x1="472" y1="-2" x2="502" y2="-2" stroke="#38bdf8" stroke-width="1.8"/>
    <text x="510" y="2">悬停点亮溯源光弧</text>
  </g>
</svg>"""

    fig_ablation = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 420" width="720" height="420">
  <rect width="720" height="420" fill="#0b1120" rx="14"/>
  <text x="28" y="34" fill="#f1f5f9" font-family="system-ui,sans-serif" font-size="16"
    font-weight="700">
    emb001 vs emb2 三路召回消融对比曲线 (Zero-Overlap &amp; 8K Tail)</text>
  <text x="28" y="54" fill="#94a3b8" font-family="monospace" font-size="11">
    METRIC: MRR / NDCG@5 · VERTEX GLOBAL 768d/1536d · QA PREFIX</text>
  <rect x="526" y="18" width="168" height="42" rx="8" fill="#172554" stroke="#38bdf8"
    stroke-opacity="0.6"/>
  <text x="610" y="36" text-anchor="middle" fill="#38bdf8" font-family="monospace"
    font-size="12" font-weight="700">
    +0.084 MRR GAIN</text>
  <text x="610" y="52" text-anchor="middle" fill="#cbd5e1" font-family="monospace"
    font-size="10">
    768d MRL = 99.1% of 1536d</text>
  <g stroke="#1e293b" stroke-width="1">
    <line x1="76" y1="90" x2="676" y2="90"/><line x1="76" y1="145" x2="676" y2="145"/>
    <line x1="76" y1="200" x2="676" y2="200"/><line x1="76" y1="255" x2="676" y2="255"/>
    <line x1="76" y1="310" x2="676" y2="310"/>
  </g>
  <g fill="#94a3b8" font-family="monospace" font-size="11" text-anchor="end">
    <text x="66" y="94">1.00</text>
    <text x="66" y="149">0.75</text>
    <text x="66" y="204">0.50</text>
    <text x="66" y="259">0.25</text>
    <text x="66" y="314">0.00</text>
  </g>
  <line x1="76" y1="86" x2="76" y2="312" stroke="#475569" stroke-width="1.5"/>
  <line x1="76" y1="310" x2="676" y2="310" stroke="#475569" stroke-width="1.5"/>
  <g fill="#cbd5e1" font-family="monospace" font-size="11" text-anchor="middle">
    <text x="150" y="334">FTS Only</text><text x="300" y="334">Vector Only</text>
    <text x="450" y="334">No Graph</text><text x="600" y="334">Full Hybrid RRF</text>
  </g>
  <polyline fill="none" stroke="#64748b" stroke-width="2.6" stroke-dasharray="5 4"
    points="150,218 300,156 450,136 600,124"/>
  <polyline fill="none" stroke="#38bdf8" stroke-width="3.2"
    points="150,218 300,126 450,111 600,99"/>
  <polyline fill="none" stroke="#f59e0b" stroke-width="2.4"
    points="150,218 300,123 450,109 600,97"/>
  <g>
    <circle cx="150" cy="218" r="5" fill="#64748b"/>
    <circle cx="300" cy="156" r="5" fill="#64748b"/>
    <circle cx="450" cy="136" r="5" fill="#64748b"/>
    <circle cx="600" cy="124" r="5" fill="#64748b"/>
    <circle cx="300" cy="126" r="5.5" fill="#38bdf8"/>
    <circle cx="450" cy="111" r="5.5" fill="#38bdf8"/>
    <circle cx="600" cy="99" r="6" fill="#38bdf8" stroke="#e0f2fe" stroke-width="1.5"/>
    <circle cx="600" cy="97" r="4.5" fill="#f59e0b"/>
  </g>
  <g font-family="monospace" font-size="10">
    <text x="150" y="206" text-anchor="middle" fill="#94a3b8">0.42</text>
    <text x="300" y="172" text-anchor="middle" fill="#94a3b8">0.70</text>
    <text x="300" y="114" text-anchor="middle" fill="#38bdf8">0.84</text>
    <text x="450" y="99" text-anchor="middle" fill="#38bdf8">0.91</text>
    <text x="600" y="86" text-anchor="middle" fill="#38bdf8" font-weight="700">0.96</text>
    <text x="600" y="140" text-anchor="middle" fill="#94a3b8">0.85</text>
  </g>
  <g transform="translate(76,374)" font-family="sans-serif" font-size="12" fill="#e2e8f0">
    <line x1="0" y1="-4" x2="26" y2="-4" stroke="#64748b" stroke-width="2.6"
      stroke-dasharray="5 4"/>
    <text x="34" y="0">gemini-embedding-001 (768d, 2K cap)</text>
    <line x1="274" y1="-4" x2="300" y2="-4" stroke="#38bdf8" stroke-width="3.2"/>
    <text x="308" y="0">gemini-embedding-2 (768d, 8K)</text>
    <line x1="510" y1="-4" x2="536" y2="-4" stroke="#f59e0b" stroke-width="2.4"/>
    <text x="544" y="0">emb2 (1536d)</text>
  </g>
</svg>"""

    fig_4tier = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 420" width="720" height="420">
  <rect width="720" height="420" fill="#0a0f1e" rx="14"/>
  <text x="26" y="34" fill="#f1f5f9" font-family="system-ui,sans-serif" font-size="16"
    font-weight="700">
    四级智能路由与 RamDisk 双轨缓存架构</text>
  <text x="26" y="54" fill="#94a3b8" font-family="monospace" font-size="11">
    MACBOOK AIR PASSIVE-THERMAL CLIENT · TAILSCALE ML-KEM MESH · DX4600 FERNET VAULT</text>
  <rect x="28" y="82" width="178" height="106" rx="10" fill="#111c33" stroke="#38bdf8"
    stroke-width="1.5"/>
  <text x="42" y="106" fill="#38bdf8" font-family="monospace" font-size="11" font-weight="700">
    TIER 1 · LOCAL LAN</text>
  <text x="42" y="128" fill="#e2e8f0" font-family="sans-serif" font-size="12">
    局域网直连 DX4600</text>
  <text x="42" y="148" fill="#94a3b8" font-family="monospace" font-size="10">
    RTT &lt; 8ms · 首轮预算 850ms</text>
  <text x="42" y="168" fill="#34d399" font-family="monospace" font-size="10">
    Hybrid Semantic 768d</text>
  <rect x="224" y="82" width="212" height="106" rx="10" fill="#111c33" stroke="#a855f7"
    stroke-width="1.5"/>
  <text x="238" y="106" fill="#c084fc" font-family="monospace" font-size="11" font-weight="700">
    TIER 2 · TAILSCALE MESH</text>
  <text x="238" y="128" fill="#e2e8f0" font-family="sans-serif" font-size="12">
    X25519 + ML-KEM-768 隧道</text>
  <text x="238" y="148" fill="#94a3b8" font-family="monospace" font-size="10">
    实测 511ms 冷 / 524ms 热</text>
  <text x="238" y="168" fill="#c084fc" font-family="monospace" font-size="10">
    Zero Fallback · TLS/WireGuard</text>
  <rect x="454" y="82" width="238" height="106" rx="10" fill="#111c33" stroke="#f59e0b"
    stroke-width="1.5"/>
  <text x="468" y="106" fill="#fbbf24" font-family="monospace" font-size="11" font-weight="700">
    TIER 3/4 · RAMDISK HOT CACHE</text>
  <text x="468" y="128" fill="#e2e8f0" font-family="sans-serif" font-size="12">
    RamDisk.app + temp-workspace</text>
  <text x="468" y="148" fill="#94a3b8" font-family="monospace" font-size="10">
    毫秒级 WAL 状态 · 零 SSD 擦写</text>
  <text x="468" y="168" fill="#fbbf24" font-family="monospace" font-size="10">
    未挂载自动降级 /tmp · 重启即净</text>
  <line x1="206" y1="135" x2="224" y2="135" stroke="#64748b" stroke-width="2"/>
  <line x1="436" y1="135" x2="454" y2="135" stroke="#64748b" stroke-width="2"/>
  <line x1="330" y1="188" x2="330" y2="232" stroke="#38bdf8" stroke-width="2"
    stroke-dasharray="4 3"/>
  <rect x="28" y="234" width="664" height="156" rx="12" fill="#0f172a" stroke="#334155"
    stroke-width="1.4"/>
  <text x="46" y="260" fill="#e2e8f0" font-family="sans-serif" font-size="13" font-weight="700">
    DX4600 物理隔离四区加密存储底座 (Fernet AAD + 0600 权限)</text>
  <rect x="46" y="278" width="144" height="92" rx="8" fill="#172554" stroke="#38bdf8"/>
  <text x="60" y="302" fill="#38bdf8" font-family="monospace" font-size="11" font-weight="700">
    Zone 2 Owner</text>
  <text x="60" y="324" fill="#cbd5e1" font-family="monospace" font-size="10">
    owner.sqlite3</text>
  <text x="60" y="344" fill="#94a3b8" font-family="sans-serif" font-size="10">
    Layer 0/1/2 私人核心</text>
  <rect x="206" y="278" width="144" height="92" rx="8" fill="#1e1b4b" stroke="#818cf8"/>
  <text x="220" y="302" fill="#a5b4fc" font-family="monospace" font-size="11" font-weight="700">
    Zone 1 Sessions</text>
  <text x="220" y="324" fill="#cbd5e1" font-family="monospace" font-size="10">
    sessions/*.sqlite3</text>
  <text x="220" y="344" fill="#94a3b8" font-family="sans-serif" font-size="10">
    每群独立作用域隔离</text>
  <rect x="366" y="278" width="144" height="92" rx="8" fill="#1f2937" stroke="#64748b"/>
  <text x="380" y="302" fill="#cbd5e1" font-family="monospace" font-size="11" font-weight="700">
    Zone 0 World</text>
  <text x="380" y="324" fill="#cbd5e1" font-family="monospace" font-size="10">
    world.sqlite3</text>
  <text x="380" y="344" fill="#94a3b8" font-family="sans-serif" font-size="10">
    公开互动与待确认队列</text>
  <rect x="526" y="278" width="148" height="92" rx="8" fill="#2a1c08" stroke="#f59e0b"
    stroke-width="1.8"/>
  <text x="540" y="302" fill="#fbbf24" font-family="monospace" font-size="11" font-weight="700">
    Zone K Vault</text>
  <text x="540" y="324" fill="#fde68a" font-family="monospace" font-size="10">
    knowledge.sqlite3</text>
  <text x="540" y="344" fill="#fcd34d" font-family="sans-serif" font-size="10">
    严格蒸馏 + 多模态外环</text>
</svg>"""

    fig_kmeans = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 420" width="720" height="420">
  <rect width="720" height="420" fill="#090d1a" rx="14"/>
  <text x="26" y="34" fill="#f1f5f9" font-family="system-ui,sans-serif" font-size="16"
    font-weight="700">
    球面 K-means 10 话题星云分布与纯度分裂示意</text>
  <text x="26" y="54" fill="#94a3b8" font-family="monospace" font-size="11">
    SPHERICAL K-MEANS (k=10) + ENTITY CO-OCCURRENCE PURITY FISSION (ZERO RAW VECTOR LEAK)</text>
  <g transform="translate(260,230)">
    <circle r="144" fill="none" stroke="#1e293b" stroke-width="1.2"/>
    <circle r="92" fill="none" stroke="#1e293b" stroke-width="1" stroke-dasharray="3 4"/>
    <ellipse cx="-82" cy="-58" rx="44" ry="26" fill="#38bdf8" fill-opacity="0.18"
      stroke="#38bdf8"/>
    <text x="-82" y="-54" text-anchor="middle" fill="#e0f2fe" font-family="sans-serif"
      font-size="11">
      hakimi-memory</text>
    <ellipse cx="-96" cy="24" rx="40" ry="24" fill="#10b981" fill-opacity="0.18"
      stroke="#10b981"/>
    <text x="-96" y="28" text-anchor="middle" fill="#d1fae5" font-family="sans-serif"
      font-size="10">
      Antigravity/RamDisk</text>
    <ellipse cx="-24" cy="96" rx="42" ry="22" fill="#06b6d4" fill-opacity="0.18"
      stroke="#06b6d4"/>
    <text x="-24" y="100" text-anchor="middle" fill="#cffafe" font-family="sans-serif"
      font-size="10">
      hakimi-surf</text>
    <ellipse cx="64" cy="78" rx="38" ry="22" fill="#818cf8" fill-opacity="0.18"
      stroke="#818cf8"/>
    <text x="64" y="82" text-anchor="middle" fill="#e0e7ff" font-family="sans-serif"
      font-size="10">
      Hermes / Codex</text>
    <ellipse cx="86" cy="-6" rx="38" ry="22" fill="#f472b6" fill-opacity="0.18"
      stroke="#f472b6"/>
    <text x="86" y="-2" text-anchor="middle" fill="#fce7f3" font-family="sans-serif"
      font-size="10">
      Blender / MC</text>
    <ellipse cx="14" cy="-94" rx="34" ry="20" fill="#f59e0b" fill-opacity="0.22"
      stroke="#fbbf24" stroke-width="1.5"/>
    <text x="14" y="-90" text-anchor="middle" fill="#fef3c7" font-family="sans-serif"
      font-size="10">
      硕士论文</text>
    <ellipse cx="92" cy="-78" rx="34" ry="20" fill="#c084fc" fill-opacity="0.22"
      stroke="#c084fc" stroke-width="1.5"/>
    <text x="92" y="-74" text-anchor="middle" fill="#f3e8ff" font-family="sans-serif"
      font-size="10">
      《Sefa》小说</text>
    <line x1="48" y1="-90" x2="58" y2="-84" stroke="#fb7185" stroke-width="2"
      stroke-dasharray="3 2"/>
  </g>
  <rect x="466" y="92" width="228" height="278" rx="10" fill="#111827" stroke="#334155"/>
  <text x="482" y="120" fill="#fbbf24" font-family="sans-serif" font-size="13"
    font-weight="700">
    实体共现纯度分裂机制</text>
  <text x="482" y="146" fill="#cbd5e1" font-family="monospace" font-size="11">
    cos(thesis, sefa) = 0.78</text>
  <text x="482" y="170" fill="#94a3b8" font-family="sans-serif" font-size="11">
    同属长文写作语义簇，</text>
  <text x="482" y="188" fill="#94a3b8" font-family="sans-serif" font-size="11">
    但实体图谱割边密度 = 0：</text>
  <rect x="482" y="206" width="196" height="44" rx="6" fill="#1e293b" stroke="#f59e0b"/>
  <text x="492" y="224" fill="#fde68a" font-family="monospace" font-size="10">
    InSituAVE · LaTeX · 盲审</text>
  <text x="492" y="240" fill="#94a3b8" font-family="monospace" font-size="10">
    → 独立姊妹星云 A</text>
  <rect x="482" y="262" width="196" height="44" rx="6" fill="#1e293b" stroke="#c084fc"/>
  <text x="492" y="280" fill="#f3e8ff" font-family="monospace" font-size="10">
    Sefa · 1:20:240 · 火漆信匣</text>
  <text x="492" y="296" fill="#94a3b8" font-family="monospace" font-size="10">
    → 独立姊妹星云 B</text>
  <text x="482" y="338" fill="#34d399" font-family="monospace" font-size="10">
    Zone K 严格不参与 K-means 拟合</text>
  <text x="482" y="356" fill="#34d399" font-family="monospace" font-size="10">
    仅以只读余弦投影至外环星带</text>
</svg>"""

    fig_insituave = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 420" width="720" height="420">
  <rect width="720" height="420" fill="#0c1222" rx="14"/>
  <text x="26" y="34" fill="#f1f5f9" font-family="system-ui,sans-serif" font-size="16"
    font-weight="700">
    InSituAVE 多粒度跨模态双向注意力与约束优化框架</text>
  <text x="26" y="54" fill="#94a3b8" font-family="monospace" font-size="11">
    THESIS CH.3–CH.4 · CONSTRAINED SIMPLEX ALIGNMENT &amp; LONG-TAIL ATTRIBUTE DECODER</text>
  <rect x="34" y="96" width="150" height="74" rx="9" fill="#172554" stroke="#38bdf8"
    stroke-width="1.5"/>
  <text x="109" y="124" text-anchor="middle" fill="#e0f2fe" font-family="sans-serif"
    font-size="12" font-weight="700">
    视觉版式编码器</text>
  <text x="109" y="146" text-anchor="middle" fill="#94a3b8" font-family="monospace"
    font-size="10">
    RoI + 2D BBox (V)</text>
  <rect x="34" y="220" width="150" height="74" rx="9" fill="#1e1b4b" stroke="#a855f7"
    stroke-width="1.5"/>
  <text x="109" y="248" text-anchor="middle" fill="#f3e8ff" font-family="sans-serif"
    font-size="12" font-weight="700">
    文本槽位编码器</text>
  <text x="109" y="270" text-anchor="middle" fill="#94a3b8" font-family="monospace"
    font-size="10">
    Token + Schema (T)</text>
  <rect x="242" y="138" width="194" height="114" rx="11" fill="#1e293b" stroke="#fbbf24"
    stroke-width="1.8"/>
  <text x="339" y="166" text-anchor="middle" fill="#fde68a" font-family="sans-serif"
    font-size="13" font-weight="700">
    双向跨模态注意力</text>
  <text x="339" y="190" text-anchor="middle" fill="#cbd5e1" font-family="monospace"
    font-size="10">
    Attn(V→T) ⊕ Attn(T→V)</text>
  <text x="339" y="212" text-anchor="middle" fill="#fbbf24" font-family="monospace"
    font-size="10">
    s.t. Σ α_ij = 1, α_ij ≥ 0</text>
  <text x="339" y="234" text-anchor="middle" fill="#94a3b8" font-family="monospace"
    font-size="10">
    Simplex Projected Grad</text>
  <rect x="494" y="138" width="192" height="114" rx="11" fill="#064e3b" stroke="#34d399"
    stroke-width="1.6"/>
  <text x="590" y="166" text-anchor="middle" fill="#d1fae5" font-family="sans-serif"
    font-size="13" font-weight="700">
    原位属性解码与校核</text>
  <text x="590" y="190" text-anchor="middle" fill="#a7f3d0" font-family="monospace"
    font-size="10">
    Span Pointer + Unit Norm</text>
  <text x="590" y="214" text-anchor="middle" fill="#34d399" font-family="monospace"
    font-size="11" font-weight="700">
    Long-Tail F1 +4.8%</text>
  <text x="590" y="236" text-anchor="middle" fill="#cbd5e1" font-family="monospace"
    font-size="10">
    5-Seed Paired t-test p&lt;0.01</text>
  <line x1="184" y1="133" x2="242" y2="176" stroke="#38bdf8" stroke-width="2"/>
  <line x1="184" y1="257" x2="242" y2="214" stroke="#a855f7" stroke-width="2"/>
  <line x1="436" y1="195" x2="494" y2="195" stroke="#fbbf24" stroke-width="2.2"/>
  <rect x="34" y="330" width="652" height="60" rx="8" fill="#111827" stroke="#334155"/>
  <text x="52" y="356" fill="#fbbf24" font-family="monospace" font-size="11">
    OBJECTIVE: min_{θ∈Θ} L_slot(θ) + λ_align ||W_align||_F² + λ_occl L_trunc(θ)</text>
  <text x="52" y="376" fill="#94a3b8" font-family="sans-serif" font-size="11">
    盲审代码对齐核验：定义域 Θ 严格映射到投影单纯形，与 Ch.4 公式 (4.12) 符号零冲突。</text>
</svg>"""

    fig_video3d = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 420" width="720" height="420">
  <rect width="720" height="420" fill="#0b1020" rx="14"/>
  <text x="26" y="34" fill="#f1f5f9" font-family="system-ui,sans-serif" font-size="16"
    font-weight="700">
    Video-to-3D Blocking v4 管线与四关原生 24fps 质检闸门</text>
  <text x="26" y="54" fill="#94a3b8" font-family="monospace" font-size="11">
    RTX 5080 BF16 · ZERO-JSON UNIFIED PIPELINE · 30Mbps CBR 11-ITEM QC</text>
  <g font-family="sans-serif">
    <rect x="26" y="92" width="150" height="104" rx="10" fill="#172554" stroke="#38bdf8"
      stroke-width="1.5"/>
    <text x="101" y="118" text-anchor="middle" fill="#38bdf8" font-family="monospace"
      font-size="12" font-weight="700">
      STAGE 1</text>
    <text x="101" y="142" text-anchor="middle" fill="#f1f5f9" font-size="13" font-weight="700">
      VGGT-1B</text>
    <text x="101" y="164" text-anchor="middle" fill="#94a3b8" font-size="10">单目相机轨迹</text>
    <text x="101" y="180" text-anchor="middle" fill="#94a3b8" font-size="10">
      RANSAC 地平面法向</text>
    <rect x="198" y="92" width="150" height="104" rx="10" fill="#1e1b4b" stroke="#818cf8"
      stroke-width="1.5"/>
    <text x="273" y="118" text-anchor="middle" fill="#a5b4fc" font-family="monospace"
      font-size="12" font-weight="700">
      STAGE 2</text>
    <text x="273" y="142" text-anchor="middle" fill="#f1f5f9" font-size="13" font-weight="700">
      YOLO11 + SAM2</text>
    <text x="273" y="164" text-anchor="middle" fill="#94a3b8" font-size="10">
      多角色双向追踪</text>
    <text x="273" y="180" text-anchor="middle" fill="#94a3b8" font-size="10">
      遮挡 ID 稳定锁定</text>
    <rect x="370" y="92" width="150" height="104" rx="10" fill="#2e1065" stroke="#c084fc"
      stroke-width="1.5"/>
    <text x="445" y="118" text-anchor="middle" fill="#e879f9" font-family="monospace"
      font-size="12" font-weight="700">
      STAGE 3</text>
    <text x="445" y="142" text-anchor="middle" fill="#f1f5f9" font-size="13" font-weight="700">
      GVHMR MoCap</text>
    <text x="445" y="164" text-anchor="middle" fill="#94a3b8" font-size="10">
      Gravity-View SMPL-X</text>
    <text x="445" y="180" text-anchor="middle" fill="#94a3b8" font-size="10">
      足部接触接地滤波</text>
    <rect x="542" y="92" width="152" height="104" rx="10" fill="#064e3b" stroke="#34d399"
      stroke-width="1.5"/>
    <text x="618" y="118" text-anchor="middle" fill="#34d399" font-family="monospace"
      font-size="12" font-weight="700">
      STAGE 4</text>
    <text x="618" y="142" text-anchor="middle" fill="#f1f5f9" font-size="13" font-weight="700">
      FK模型人.blend</text>
    <text x="618" y="164" text-anchor="middle" fill="#94a3b8" font-size="10">
      骨骼轴向重定向</text>
    <text x="618" y="180" text-anchor="middle" fill="#94a3b8" font-size="10">
      OptiX 30Mbps CBR</text>
  </g>
  <line x1="176" y1="144" x2="198" y2="144" stroke="#64748b" stroke-width="2"/>
  <line x1="348" y1="144" x2="370" y2="144" stroke="#64748b" stroke-width="2"/>
  <line x1="520" y1="144" x2="542" y2="144" stroke="#64748b" stroke-width="2"/>
  <rect x="26" y="232" width="668" height="156" rx="12" fill="#111827" stroke="#f59e0b"
    stroke-opacity="0.7"/>
  <text x="44" y="260" fill="#fbbf24" font-family="sans-serif" font-size="13" font-weight="700">
    原生 24fps 四关视觉闸门 (Check-Fix-Reverify 闭环)</text>
  <g font-family="monospace" font-size="11">
    <rect x="44" y="278" width="146" height="88" rx="8" fill="#1e293b" stroke="#38bdf8"/>
    <text x="56" y="302" fill="#38bdf8" font-weight="700">Gate A · Cut</text>
    <text x="56" y="324" fill="#cbd5e1">镜头切点核验</text>
    <text x="56" y="346" fill="#94a3b8">原生 24fps 慢放</text>
    <rect x="206" y="278" width="146" height="88" rx="8" fill="#1e293b" stroke="#a855f7"/>
    <text x="218" y="302" fill="#c084fc" font-weight="700">Gate B · Track</text>
    <text x="218" y="324" fill="#cbd5e1">多角色 ID 锁定</text>
    <text x="218" y="346" fill="#94a3b8">四视图接触表</text>
    <rect x="368" y="278" width="146" height="88" rx="8" fill="#1e293b" stroke="#fbbf24"/>
    <text x="380" y="302" fill="#fbbf24" font-weight="700">Gate C · Foot</text>
    <text x="380" y="324" fill="#cbd5e1">地平面与防滑步</text>
    <text x="380" y="346" fill="#94a3b8">参数化覆盖微调</text>
    <rect x="530" y="278" width="146" height="88" rx="8" fill="#1e293b" stroke="#34d399"/>
    <text x="542" y="302" fill="#34d399" font-weight="700">Gate D · Final</text>
    <text x="542" y="324" fill="#cbd5e1">11 项成品终检</text>
    <text x="542" y="346" fill="#94a3b8">零穿模 30Mbps</text>
  </g>
</svg>"""

    return {
        "twin_ring": _svg_to_safe_data_url(fig_twin_ring),
        "ablation": _svg_to_safe_data_url(fig_ablation),
        "four_tier": _svg_to_safe_data_url(fig_4tier),
        "kmeans": _svg_to_safe_data_url(fig_kmeans),
        "insituave": _svg_to_safe_data_url(fig_insituave),
        "video3d": _svg_to_safe_data_url(fig_video3d),
    }


def _demo_knowledge_specs(svg_figures: Mapping[str, str]) -> list[dict[str, Any]]:
    """Return 32 rich, domain-authentic Zone K knowledge specs (12 distilled + 14 docs + 6 figs)."""
    return [
        # --- A. 12 Strict Auto-Distilled Cards (origin="auto_distilled") ---
        {
            "doc_id": "kdoc_distill_xiangqi_01",
            "origin": "auto_distilled",
            "category": "research",
            "modality": "markdown",
            "cluster": "thesis",
            "pinned": True,
            "heat": 9,
            "title": "中国象棋状态空间复杂度 7.54e39 与长捉图循环判定",
            "summary": (
                "基于合法棋子组合上界与九宫/过河约束，中国象棋状态空间约 7.54e39；长捉判例需在"
                "局面有向循环图中区分有根子、闲着与单方面持续攻击。"
            ),
            "tags": ["xiangqi", "state-space", "graph-cycle", "game-theory"],
            "entities": ["硕士论文", "显著性统计检验"],
            "formula_latex": (
                r"|\mathcal{S}_{\text{Xiangqi}}| \approx 7.54 \times 10^{39},\quad "
                r"C_{\text{chase}}(G) = \{v_0 \to \dots \to v_k = v_0 \mid "
                r"\forall i,\;\text{unprotected\_attack}(v_i, v_{i+1}) = 1\}"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "状态空间组合上界与长捉循环判例机理",
                    "text": (
                        "## 核心推导\n\n"
                        "中国象棋棋盘含 90 个交叉点，将帅受限于各自 9 点九宫、士象受限于特定格"
                        "位、未过河兵卒仅占半盘，"
                        "结合吃子单调递减与王不见王约束，精确估算状态空间复杂度约为 $7.54 \\tim"
                        "es 10^{39}$"
                        "（博弈树复杂度约 $10^{150}$）。\n\n"
                        "## 亚洲棋规长捉图循环判定\n\n"
                        "在搜索引擎（Alpha-Beta / MCTS）中，不能仅以 Zobrist 哈希重复即判和棋，"
                        "而必须构造循环子图 "
                        "$G=(V, E)$ 并检验每一步着法是否构成对无根子或高价值子的连续威胁（一将"
                        "一捉、长捉均属禁着判负，"
                        "双方互捉或捉兵卒则判不变作和）。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_genai_batch_02",
            "origin": "auto_distilled",
            "category": "engineering_pitfall",
            "modality": "code",
            "cluster": "hermes",
            "pinned": True,
            "heat": 10,
            "title": ("google-genai 3.12.0 list[str] 多模态批融合根因与 list[types.Content] 处方"),
            "summary": (
                "向 gemini-embedding-2 批量传入 list[str] 时，google-genai SDK 会将其折叠为单个"
                "多段 Content，仅返回 1 条融合向量；必须显式包裹为 list[types.Content] 并做长度"
                "强校验。"
            ),
            "tags": ["google-genai", "gemini-embedding-2", "pitfall", "batch-embed"],
            "entities": ["Hermes", "批量嵌入合批", "Tool Router"],
            "chunks": [
                {
                    "modality": "code",
                    "section_heading": "根因定位与安全批嵌入处方",
                    "text": (
                        "## 隐蔽踩坑根因\n\n"
                        "`google-genai 3.12.0` 的 `t_contents` 适配器在检测到 `gemini-embedding"
                        "-2` 多模态模型时，"
                        "会将 `contents=['doc1', 'doc2', ...]` 误判为同一条多模态文档的多个文本"
                        " Part，导致服务端只返回"
                        "长度为 1 的融合向量而非逐条向量。\n\n"
                        "```python\n"
                        "from google.genai import types\n\n"
                        "wire_contents = [\n"
                        "    types.Content(parts=[types.Part(text=t)]) for t in wire_texts\n"
                        "]\n"
                        "resp = await client.aio.models.embed_content(\n"
                        "    model='gemini-embedding-2',\n"
                        "    contents=wire_contents,\n"
                        "    config=types.EmbedContentConfig(output_dimensionality=768),\n"
                        ")\n"
                        "assert len(resp.embeddings) == len(wire_texts)\n"
                        "```\n\n"
                        "## 防御性不变量\n\n"
                        "对所有 `len(wire_texts) > 1` 的批量请求强制包裹 `list[types.Content]`"
                        "，并在返回处执行"
                        "`len(embeddings) == len(wire_texts)` 无条件断言，杜绝静默错位污染索引"
                        "库。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_emb2_prefix_03",
            "origin": "auto_distilled",
            "category": "research",
            "modality": "markdown",
            "cluster": "memory",
            "pinned": True,
            "heat": 9,
            "title": "gemini-embedding-2 内联前缀激活非对称子空间实测定律",
            "summary": (
                "Live Vertex 实测证明 gemini-embedding-2 在不加前缀时 RETRIEVAL_QUERY 与 RETRIE"
                "VAL_DOCUMENT 退化为近似对称空间；注入标准内联前缀可显式激活非对称检索子空间。"
            ),
            "tags": ["gemini-embedding-2", "asymmetric-retrieval", "prefix", "vertex"],
            "entities": ["DX4600", "语义向量召回", "hakimi-memory"],
            "formula_latex": (
                r"\mathbf{e}_q = f(\text{``task: question answering | query: ''} \Vert q),\quad"
                r" "
                r"\mathbf{e}_d = f(\text{``title: ''} \Vert \tau \Vert \text{`` | text: ''} \Ve"
                r"rt d)"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "非对称子空间实测数据与前缀规范",
                    "text": (
                        "## 实测定律\n\n"
                        "在 Vertex AI `global` 端点对 `gemini-embedding-2` (768d) 执行同句不同 "
                        "`task_type` "
                        "两两余弦检验发现：仅传 API 参数而不写内联指令前缀时，查询与文档向量余"
                        "弦逼近 `0.999+`；"
                        "改用 Google 官方内联格式 `task: question answering | query: {q}` 与 "
                        "`title: {title_or_none} | text: {body}` 后，查询-文档子空间显著分离，"
                        "零词面重叠中文改写与"
                        "长尾 8K 针捞取 MRR 提升 `+0.084`。\n\n"
                        "## 工程落地红线\n\n"
                        "1. FTS5 词法索引与 Fernet 密文原文绝不混入前缀，仅在 Wire 嵌入层注入。"
                        "\n"
                        "2. 原生多模态 PDF/Image `Part.from_bytes` 不拼接文本任务前缀。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_insituave_ch4_04",
            "origin": "auto_distilled",
            "category": "thesis",
            "modality": "markdown",
            "cluster": "thesis",
            "pinned": True,
            "heat": 9,
            "title": "InSituAVE 第四章约束优化定义域与代码对齐盲审结论",
            "summary": (
                "盲审修回阶段逐行比对第四章约束优化目标函数与训练代码，确立概率单纯形投影定义域"
                "与正则化项系数口径完全一致，并补齐 5 种子配对显著性检验。"
            ),
            "tags": ["insituave", "thesis", "constrained-optimization", "blind-review"],
            "entities": ["InSituAVE", "盲审修订", "符号体系一致性"],
            "formula_latex": (
                r"\min_{\theta \in \Theta}\;\mathcal{L}_{\text{slot}}(\theta) "
                r"+ \lambda \|\mathbf{W}_{\text{align}}\|_F^2 \quad "
                r"\text{s.t.}\;\sum_{j=1}^{M}\alpha_{ij}=1,\;\alpha_{ij}\ge 0"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "定义域对齐与盲审逐条闭环结论",
                    "text": (
                        "## 盲审核心问题定位\n\n"
                        "初稿第四章公式 (4.12) 将注意力权重矩阵 $\\mathbf{A}$ 写作无约束实数域"
                        "，而实际 PyTorch "
                        "实现中经由温度缩放 Softmax 约束于概率单纯形 $\\Delta^{M-1}$。修订版显"
                        "式声明了定义域 "
                        "$\\alpha_{ij} \\in [0,1],\\;\\sum_j \\alpha_{ij}=1$，并统一全章下标符"
                        "号 ($i$ 表槽位、$j$ 表视觉区域)。\n\n"
                        "## 定量复核\n\n"
                        "五组随机种子均值±标准差复现结果经配对 t 检验 ($p < 0.01$)，长尾属性 F1"
                        " 较最强基线稳定提升 "
                        "`+4.8%`，与实验账本编号完全一一对应。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_orset_layer0_05",
            "origin": "auto_distilled",
            "category": "architecture",
            "modality": "markdown",
            "cluster": "memory",
            "pinned": False,
            "heat": 8,
            "title": "双时态记忆 OR-Set 防复活同步与 Layer 0 触发器不变量",
            "summary": (
                "跨端双向同步采用 Observed-Remove Set 逻辑时钟墓碑彻底杜绝已删条目复活；Layer 0"
                " 原话表由 SQLite BEFORE UPDATE/DELETE 触发器硬锁死为只追加账本。"
            ),
            "tags": ["bitemporal", "or-set", "layer0", "immutability", "crdt"],
            "entities": ["DX4600", "双时态事实演进", "原话证据链"],
            "formula_latex": (
                r"S_{\text{live}} = \{e \mid \exists \tau,\;(e,\tau)\in A \land (e,\tau)\notin "
                r"R\},"
                r"\quad \text{Layer 0} \models \text{APPEND\_ONLY}"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "OR-Set 防复活代数与 Layer 0 硬不变量",
                    "text": (
                        "## 架构不变量\n\n"
                        "1. **Layer 0 绝对不可变**：`events` 表在 SQLite schema 中挂有 `BEFORE "
                        "UPDATE` 与 "
                        "`BEFORE DELETE` `RAISE(ABORT)` 触发器；即使执行向量迁移或修订，也仅允"
                        "许通过独立扩展表或"
                        "`event_amendments` 追加。\n"
                        "2. **OR-Set 无损合并**：本地与云端双轨同步为每条可变记录绑定唯一写入标"
                        "签 $\\tau$，"
                        "删除操作仅将观测到的 $(e, \\tau)$ 写入墓碑集 $R$，避免旧设备离线重连时"
                        "把已删除条目重新复活。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_mba_24fps_06",
            "origin": "auto_distilled",
            "category": "architecture",
            "modality": "markdown",
            "cluster": "antigravity",
            "pinned": False,
            "heat": 8,
            "title": "MacBook Air 被动散热算力红线与 24fps 离屏星云缓存架构",
            "summary": (
                "无风扇 MacBook Air 上 3,200 节点星图禁止 60fps 全量重绘星云渐变；采用 24fps 节"
                "流微闪、离屏星云纹理缓存与三级 LOD，把空载 CPU 压至 < 6%。"
            ),
            "tags": ["macbook-air", "canvas2d", "24fps", "offscreen-cache", "lod"],
            "entities": ["Antigravity", "Inspector 星图", "多级星等 LOD"],
            "formula_latex": (
                r"T_{\text{frame}} = T_{\text{offscreen\_blit}} + T_{\text{star\_lod}} "
                r"\le 41.6\,\text{ms}\;\;(24\,\text{fps})"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "被动散热约束下的星图渲染管线分层",
                    "text": (
                        "## 性能红线\n\n"
                        "MacBook Air 被动散热机箱在持续 > 40% 单核+GPU 负载 3 分钟后会触发温控"
                        "降频。"
                        "实测 3,200 节点若每帧重算 10 片径向渐变星云与全量标签碰撞，单帧耗时突"
                        "破 55ms。\n\n"
                        "## 三级优化架构\n\n"
                        "- **静态离屏缓存**：10 片语义星云与暗尘通道仅在布局/缩放跨越阈值或切换"
                        "主题时绘制至离屏 Canvas。\n"
                        "- **24fps 天文台微闪**：物理静止后降频至 24fps 节流渲染，打开工作台浮"
                        "层立即 `setSuspended(true)` 停帧。\n"
                        "- **三级星等 LOD**：1x 俯瞰仅渲染星云地标太阳与外环星环符号，微观叶节"
                        "点按缩放倍率渐进显隐。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_tailscale_pq_07",
            "origin": "auto_distilled",
            "category": "architecture",
            "modality": "markdown",
            "cluster": "surf",
            "pinned": False,
            "heat": 8,
            "title": "Tailscale 后量子混合密钥协商 X25519+ML-KEM-768 握手机理",
            "summary": (
                "跨地域 Mesh 隧道通过 X25519 经典 ECDH 与 NIST FIPS 203 ML-KEM-768 格基封装双重"
                "拼接注入 HKDF，抵御「先截获、后量子解密」威胁同时保持亚毫秒握手开销。"
            ),
            "tags": ["tailscale", "post-quantum", "ml-kem-768", "x25519", "mesh"],
            "entities": ["hakimi-surf", "Mesh 加密隧道", "tencent-cloud-KR"],
            "formula_latex": (
                r"K_{\text{session}} = \text{HKDF}\!\Big("
                r"\text{ECDH}_{\text{X25519}}(sk, pk) \;\Vert\; "
                r"\text{ML-KEM-768.Decap}(dk, ct)\Big)"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "混合后量子握手协议与零明文隧道边界",
                    "text": (
                        "## 混合密钥派生机理\n\n"
                        "单独依赖 X25519 在未来容错量子计算机 Shor 算法面前存在历史密文回溯破解"
                        "风险；"
                        "而纯格基算法尚需长期密码分析检验。混合方案同时执行 X25519 与 ML-KEM-76"
                        "8 (1,184B 公钥 / "
                        "1,088B 密文)，通过 HKDF 将两路共享秘密不可逆混合——只要两者中任意一个保"
                        "持安全，会话密钥即不可破。\n\n"
                        "## DX4600 ↔ Mac / KR 实测\n\n"
                        "在 `hakimi-memory` Tier-2 Mesh 链路下，结合持久连接池实测 `session_sta"
                        "rt_context` 冷启动 "
                        "`511.7ms`、热连接 `524.5ms`，稳居 850ms 预算以内。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_fts5_rrf_08",
            "origin": "auto_distilled",
            "category": "research",
            "modality": "markdown",
            "cluster": "memory",
            "pinned": False,
            "heat": 8,
            "title": "SQLite FTS5 CJK 二元组分词与 RRF 饱和校准工程定律",
            "summary": (
                "内存态 SQLite FTS5 注入 CJK Bigram + ASCII 词项解决中文无空格切分痛点，通过 k="
                "60 倒数秩融合 (RRF) 与长度阻尼避免长原话虚高。"
            ),
            "tags": ["sqlite-fts5", "cjk-bigram", "rrf", "hybrid-search"],
            "entities": ["SQLite FTS5", "BM25 长度阻尼", "CJK 二元组分词"],
            "formula_latex": (
                r"\text{RRF}(d) = \sum_{r \in \{\text{vec},\,\text{fts},\,\text{graph}\}} "
                r"\frac{w_r}{k + \text{rank}_r(d)},\qquad k = 60"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "零明文落盘的混合检索引擎设计",
                    "text": (
                        "## 为什么使用内存态 `:memory:` FTS5\n\n"
                        "若将 FTS5 虚拟表持久化在磁盘 SQLite 中，会直接泄漏解密后的明文词元，违"
                        "背 Fernet 零明文落盘铁律。"
                        "因此在内存中按 `meta.cursor` 指纹按需构建 `:memory:` FTS5 `unicode61` "
                        "表，并将连续汉字切分为重叠"
                        "二元组，辅以 `float32` NumPy 768d 矩阵余弦点积做 RRF 融合。\n\n"
                        "## 饱和校准\n\n"
                        "引入平滑长度阻尼抑制数千字长对话在词频上的天然优势，保证精炼知识卡与事"
                        "实优先排入 Top-5。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_vggt_foot_09",
            "origin": "auto_distilled",
            "category": "engineering_pitfall",
            "modality": "markdown",
            "cluster": "blender",
            "pinned": False,
            "heat": 7,
            "title": "VGGT-1B + GVHMR 单目三维动捕地平面法向校准与足部防滑步处方",
            "summary": (
                "单目重建点云若跳过 RANSAC 地平面法向对齐，角色重心会沿伪斜坡持续漂移；结合足底"
                "接触速度门控滤波与 24fps 四关视觉闸门可彻底消除瞬时滑步。"
            ),
            "tags": ["vggt-1b", "gvhmr", "foot-sliding", "ground-plane", "blender"],
            "entities": ["VGGT-1B", "GVHMR", "地平面法向对齐", "FK模型人"],
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "地平面漂移根因与四关质检闭环",
                    "text": (
                        "## 踩坑现象与根因\n\n"
                        "VGGT-1B 估计的相机外参在长镜头缓推时容易出现 3°–6° 的倾角累积误差；直"
                        "接送入 GVHMR 后，"
                        "虽然局部 SMPL-X 姿态合理，但世界根轨迹会逐步陷入地板或悬空。\n\n"
                        "## 可复现避坑处方\n\n"
                        "1. 对稠密点云底部 15% 采样点运行 RANSAC 平面拟合，求解旋转矩阵将法向量"
                        "强制对齐世界 `+Z` 轴。\n"
                        "2. 在 `FK模型人.blend` 重定向前应用足跟/足尖接触速度阈值滤波，锁定支撑"
                        "脚世界坐标。\n"
                        "3. 严禁用 1fps 抽帧替代质检，必须输出原生 24fps 慢放与 30Mbps CBR 对比"
                        "片通过 Gate A/B/C/D。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_worktree_lease_10",
            "origin": "auto_distilled",
            "category": "architecture",
            "modality": "markdown",
            "cluster": "ramdisk",
            "pinned": False,
            "heat": 7,
            "title": "Antigravity Worktree 隔离与 temp-workspace 路径租约防碰撞不变量",
            "summary": (
                "多代理与跨 Harness (Antigravity + Codex) 并发研发时，通过 sibling git worktree"
                " 隔离代码分支并借助 RamDisk 上的 temp-workspace 路径租约杜绝双写踩踏。"
            ),
            "tags": ["worktree", "temp-workspace", "ramdisk", "multi-agent"],
            "entities": ["RamDisk.app", "temp-workspace", "路径租约协议", "Antigravity"],
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "三步协同协议与零重叠文件边界",
                    "text": (
                        "## 协同防碰撞不变量\n\n"
                        "当同一仓库同时运行多个 AI Harness 时，共享工作目录极易产生未提交改动覆"
                        "盖或缓存锁争用。"
                        "确立两条硬规范：\n\n"
                        "1. **开工必检**：任何实质写操作前先执行 `temp-workspace brief`，发现活"
                        "跃租约严禁触碰冲突目录，"
                        "改用 `git worktree add` 独立兄弟工作树并共享只读 `.venv` 符号链接。\n"
                        "2. **三步闭环**：`claim` 声明路径租约 → 完成构建回归后 `post` 交接卡片"
                        " → `release` 释放租约，"
                        "所有中间状态落在 RamDisk.app 高速临时卷中，重启即净。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_codex_anchor_11",
            "origin": "auto_distilled",
            "category": "engineering_pitfall",
            "modality": "markdown",
            "cluster": "codex",
            "pinned": False,
            "heat": 6,
            "title": "Codex 多轮图像精修线程轮换与 -i 视觉锚点成本收敛规律",
            "summary": (
                "持续复用同一 Codex 长会话精修图像会导致上下文 Token 呈平方级膨胀；短轮复用 3–4"
                " 轮后主动切新线程并传入 -i 最新视觉锚图，可节省 60% 以上开销且锁定画风。"
            ),
            "tags": ["codex", "gpt-image", "visual-anchor", "cost-control"],
            "entities": ["Codex", "GPT Image", "长会话轮换", "参考图锚点输入"],
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "会话生命周期与视觉闭环策略",
                    "text": (
                        "## 成本膨胀根因\n\n"
                        "`codex exec resume` 在连续 8 轮以上多模态改图后，历史对话中的多张高分"
                        "辨率中间图与长提示词"
                        "会在每轮重复计费，且容易触发注意力漂移导致细节退化。\n\n"
                        "## 线程轮换处方\n\n"
                        "- 局部微调 1–3 轮内复用当前线程；一旦切换主体构图或轮次超过 4 轮，立即"
                        "旋转至全新线程。\n"
                        "- 通过 `-i best_anchor.png` 仅注入当前最佳参考图作为视觉锚点，生成后自"
                        "动执行 `read_file` "
                        "读图校验透明通道与构图比例，实现低成本高一致闭环。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_distill_sefa_currency_12",
            "origin": "auto_distilled",
            "category": "concept",
            "modality": "markdown",
            "cluster": "sefa",
            "pinned": False,
            "heat": 7,
            "title": "低魔写实奇幻 1:20:240 币制物价锚点与叙事经济自洽模型",
            "summary": (
                "借鉴中世纪镑-先令-便士 1:20:240 十二进制混合币制，用三枚日常物价锚点（麦酒热汤"
                "、驿站单间、商会火漆期票）构建具备高度历史质感与自洽性的故事经济系统。"
            ),
            "tags": ["sefa", "worldbuilding", "currency-1-20-240", "narrative-design"],
            "entities": ["Sefa", "1:20:240 货币体系", "火漆信匣"],
            "formula_latex": (
                r"1\,\text{金币 (Crown)} = 20\,\text{银币 (Shilling)} = 240\,\text{铜币 (Penny)"
                r"}"
            ),
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "非十进制币制的叙事张力与物价刻度",
                    "text": (
                        "## 为什么放弃 1:100 十进制\n\n"
                        "十进制金币容易让读者瞬间出戏至现代网游数值表；而 `1:20:240` 三阶币制天"
                        "然支持按 2、3、4、6、12 "
                        "整除拆分，使酒馆找零争执、钱庄金币剪边税、行商汇票贴水都成为推进剧情与"
                        "塑造人物的有机戏眼。\n\n"
                        "## 卷一物价基线\n\n"
                        "- 雨夜小酒馆热汤配黑麦面包：`3 铜币`\n"
                        "- 边境驿站单人间宿费：`1 银币`（12 铜币）\n"
                        "- 商会加急深绯火漆密匣押运赏金：`2 金币 5 银币`"
                    ),
                }
            ],
        },
        # --- B. 14 Imported Academic PDF / LaTeX / BibTeX Reference Docs (multi-chunk 2..4) ---
        {
            "doc_id": "kdoc_pdf_insituave_thesis_13",
            "origin": "imported_file",
            "category": "thesis",
            "modality": "pdf",
            "cluster": "thesis",
            "pinned": True,
            "heat": 9,
            "filename": "InSituAVE_Thesis_Ch3_Ch4_v2026.pdf",
            "source_uri": "thesis/chapters/InSituAVE_Thesis_Ch3_Ch4_v2026.pdf",
            "title": (
                "InSituAVE: Multi-Granularity Cross-Modal Attribute-Value Extraction (Thesis Ch"
                ".3-4)"
            ),
            "summary": (
                "硕士论文第三、四章完整定稿：阐述复杂文档版式下的原位跨模态属性抽取框架、单纯形"
                "约束优化目标与 5 种子消融实验矩阵。"
            ),
            "tags": ["insituave", "thesis", "pdf", "cross-modal", "ablation"],
            "entities": ["InSituAVE", "多粒度跨模态对齐", "消融实验矩阵"],
            "formula_latex": (
                r"\mathbf{H}_{\text{fused}} = \text{LayerNorm}\!\left("
                r"\mathbf{H}_T + \text{Softmax}\!\left(\frac{\mathbf{Q}_T\mathbf{K}_V^\top}{\sq"
                r"rt{d}}\right)\mathbf{V}_V\right)"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "3.1 Problem Formulation & In-Situ Layout Graph",
                    "page_number": 18,
                    "text": (
                        "In complex commercial and scientific documents, target attribute-value"
                        " pairs are "
                        "anchored in multi-column tables, callout boxes, and figure captions. I"
                        "nSituAVE "
                        "represents each page as a unified layout-token graph preserving 2D rel"
                        "ative bounding "
                        "box geometry without flattening reading order."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "3.3 Bi-Directional Multi-Granularity Cross-Attention",
                    "page_number": 22,
                    "formula_latex": (
                        r"\mathbf{H}_{\text{fused}} = \text{LayerNorm}\!\left("
                        r"\mathbf{H}_T + \text{Softmax}\!\left(\frac{\mathbf{Q}_T\mathbf{K}_V^"
                        r"\top}{\sqrt{d}}\right)\mathbf{V}_V\right)"
                    ),
                    "text": (
                        "Token-level textual queries attend over both coarse region proposals a"
                        "nd fine OCR "
                        "patches simultaneously. Dual gating suppresses background border artif"
                        "acts while "
                        "preserving unit-conversion cues (e.g., mm vs cm, mAh vs Wh)."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "4.2 Constrained Simplex Alignment Optimization",
                    "page_number": 26,
                    "formula_latex": (
                        r"\min_{\theta \in \Theta}\;\mathcal{L}_{\text{slot}}(\theta) "
                        r"+ \lambda_1 \|\mathbf{W}_{\text{align}}\|_F^2 + \lambda_2 \mathcal{L}"
                        r"_{\text{occl}}(\theta)"
                    ),
                    "text": (
                        "To resolve occlusion and multi-object ambiguity, slot assignment weigh"
                        "ts are "
                        "projected onto the probability simplex during training, ensuring calib"
                        "rated mass "
                        "conservation across candidate spans."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": (
                        "4.4 Multi-Seed Ablation Matrix & Paired Significance Tests"
                    ),
                    "page_number": 29,
                    "text": (
                        "Across 5 random seeds (42, 107, 2026, 3141, 8888), full InSituAVE reac"
                        "hes "
                        "89.42 ± 0.31 Macro-F1 (+4.8% on long-tail attributes, paired t-test p "
                        "= 0.0032), "
                        "with 18.4ms median inference latency and 4.1 GB peak VRAM."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_spherical_kmeans_14",
            "origin": "imported_file",
            "category": "research",
            "modality": "pdf",
            "cluster": "memory",
            "pinned": False,
            "heat": 8,
            "filename": "Spherical_KMeans_Purity_Fission_2025.pdf",
            "source_uri": "papers/clustering/Spherical_KMeans_Purity_Fission_2025.pdf",
            "title": (
                "Spherical K-Means & Spectral Purity Fission for Anisotropic High-Dimensional E"
                "mbeddings"
            ),
            "summary": (
                "阐述各向异性文本嵌入均值中心化后的球面 K-means 聚类与基于实体共现图割的纯度分"
                "裂算法，防止语体接近但领域无关的长文簇混叠。"
            ),
            "tags": ["spherical-kmeans", "purity-fission", "manifold", "pdf"],
            "entities": ["Inspector 星图", "星云纯度分裂", "星系流形坐标"],
            "formula_latex": (
                r"\tilde{\mathbf{u}}_i = \frac{\mathbf{v}_i - \bar{\mathbf{v}}}{\|\mathbf{v}_i "
                r"- \bar{\mathbf{v}}\|_2},\quad "
                r"\mathcal{J} = \sum_{k=1}^{K}\sum_{i \in C_k} \tilde{\mathbf{u}}_i^\top \bolds"
                r"ymbol{\mu}_k"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "1. Anisotropy & Mean-Shift Preconditioning",
                    "page_number": 1,
                    "formula_latex": (
                        r"\tilde{\mathbf{u}}_i = \frac{\mathbf{v}_i - \bar{\mathbf{v}}}{\|\math"
                        r"bf{v}_i - \bar{\mathbf{v}}\|_2}"
                    ),
                    "text": (
                        "Dense neural embeddings occupy a narrow cone in R^768. Subtracting the"
                        " empirical "
                        "corpus centroid before L2 re-normalization restores angular isotropy a"
                        "nd doubles "
                        "silhouette separation across technical and creative topics."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "3. Entity Co-Occurrence Purity Fission",
                    "page_number": 6,
                    "text": (
                        "When two semantically stylistic clusters (such as academic thesis draf"
                        "ting and "
                        "long-form fiction) share cosine >= 0.75, k-means merges them into one "
                        "bucket. "
                        "Building an intra-cluster entity co-occurrence graph and detecting nea"
                        "r-zero "
                        "normalized cut cleanly splits sister nebulae without disturbing other "
                        "centroids."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "5. Privacy-Preserving 2D SVD Projection",
                    "page_number": 11,
                    "text": (
                        "Projecting topic centroids via truncated 2D SVD with deterministic sig"
                        "n canonicalization "
                        "yields stable 4-decimal coordinates while guaranteeing zero 768d raw v"
                        "ector exposure "
                        "over client APIs."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_mrl_subspace_15",
            "origin": "imported_file",
            "category": "research",
            "modality": "pdf",
            "cluster": "hermes",
            "pinned": False,
            "heat": 8,
            "filename": "MRL_768d_vs_1536d_Retention_Benchmark.pdf",
            "source_uri": "papers/embeddings/MRL_768d_vs_1536d_Retention_Benchmark.pdf",
            "title": (
                "Matryoshka Representation Learning (MRL): 768d vs 1536d Subspace Retention Study"
            ),
            "summary": (
                "对比 gemini-embedding-2 在 768d 与 1536d 截断维度下的召回精度、float16 体积与"
                "内存带宽权衡，证实 768d 保留 99.1% NDCG@5 且减半存储占用。"
            ),
            "tags": ["mrl", "matryoshka", "768d", "1536d", "benchmark"],
            "entities": ["Hermes", "语义向量召回", "批量嵌入合批"],
            "formula_latex": (
                r"\mathcal{L}_{\text{MRL}} = \sum_{m \in \{256, 768, 1536, 3072\}} "
                r"c_m \cdot \mathcal{L}_{\text{CL}}\!\left(\text{Norm}(\mathbf{z}_{1:m})\right)"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "2. Nested Prefix Information Packing",
                    "page_number": 2,
                    "formula_latex": (
                        r"\mathcal{L}_{\text{MRL}} = \sum_{m \in \{256, 768, 1536, 3072\}} "
                        r"c_m \cdot \mathcal{L}_{\text{CL}}\!\left(\text{Norm}(\mathbf{z}_{1:m}"
                        r")\right)"
                    ),
                    "text": (
                        "Matryoshka training optimizes contrastive loss simultaneously across n"
                        "ested prefix "
                        "dimensions. Post-truncation L2 normalization is mandatory to preserve "
                        "spherical "
                        "cosine geometry."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "4. CJK & Code-to-NL Ablation Results",
                    "page_number": 6,
                    "text": (
                        "On zero-lexical-overlap Chinese paraphrase and NL-to-code suites, 768d"
                        " achieves "
                        "0.958 MRR vs 0.966 for 1536d (< 0.9% delta) while keeping E1 float16 b"
                        "lobs at "
                        "1,540 bytes per record for sub-2ms NumPy matrix scans."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "5. Production Cutover Recommendation",
                    "page_number": 9,
                    "text": (
                        "Standardize on 768d float16 across Zone 2 Owner, Zone 1 Sessions, and "
                        "Zone K "
                        "Knowledge Vault so all cross-zone vector codecs remain bit-compatible."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_rrf_hybrid_16",
            "origin": "imported_file",
            "category": "research",
            "modality": "pdf",
            "cluster": "memory",
            "pinned": False,
            "heat": 7,
            "filename": "RRF_vs_Convex_Hybrid_Retrieval_2024.pdf",
            "source_uri": "papers/retrieval/RRF_vs_Convex_Hybrid_Retrieval_2024.pdf",
            "title": (
                "Reciprocal Rank Fusion (RRF) vs Convex Score Combination in Hybrid Dense-Spars"
                "e Retrieval"
            ),
            "summary": (
                "系统分析密文稠密向量召回与稀疏 BM25/FTS5 融合中量纲漂移问题，证明 RRF 在跨模态"
                "和长尾专有名词查询上鲁棒性显著优于线性加权。"
            ),
            "tags": ["rrf", "bm25", "dense-sparse", "retrieval", "pdf"],
            "entities": ["SQLite FTS5", "语义向量召回", "BM25 长度阻尼"],
            "formula_latex": (
                r"\text{Score}_{\text{RRF}}(d) = \frac{w_{\text{vec}}}{60 + r_{\text{vec}}(d)} "
                r"+ \frac{w_{\text{lex}}}{60 + r_{\text{lex}}(d)}"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "2. Score Distribution Mismatch",
                    "page_number": 2,
                    "text": (
                        "Cosine similarity concentrates in [0.55, 0.88] while BM25 scores are u"
                        "nbounded "
                        "and query-length dependent. Naive min-max normalization breaks when a "
                        "query "
                        "returns only 1-2 lexical matches."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "4. Rank-Based Stability Analysis",
                    "page_number": 7,
                    "formula_latex": (
                        r"\text{Score}_{\text{RRF}}(d) = \frac{w_{\text{vec}}}{60 + r_{\text{ve"
                        r"c}}(d)} "
                        r"+ \frac{w_{\text{lex}}}{60 + r_{\text{lex}}(d)}"
                    ),
                    "text": (
                        "Reciprocal Rank Fusion with smoothing constant k=60 eliminates cross-c"
                        "hannel scale "
                        "calibration sensitivity and boosts documents corroborated by both dens"
                        "e semantics "
                        "and exact technical identifiers (e.g., error codes, model versions)."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "6. Tie-Breaking & Exact Lexical Boost",
                    "page_number": 10,
                    "text": (
                        "Combining RRF with mild recency/pin priority and deterministic doc_id "
                        "tie-breaks "
                        "guarantees reproducible Top-K rankings across restarts."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_bitemporal_kg_17",
            "origin": "imported_file",
            "category": "architecture",
            "modality": "pdf",
            "cluster": "memory",
            "pinned": False,
            "heat": 7,
            "filename": "BiTemporal_Knowledge_Graphs_Semantics.pdf",
            "source_uri": "papers/storage/BiTemporal_Knowledge_Graphs_Semantics.pdf",
            "title": (
                "Bi-Temporal Knowledge Graphs: Valid-Time vs Transaction-Time Supersession Sema"
                "ntics"
            ),
            "summary": (
                "形式化定义有效时间 (valid_from/valid_until) 与事务时间 (created_at/superseded_"
                "by) 双时间轴，构建零物理删除的知识图谱演进与任意时刻回放机制。"
            ),
            "tags": ["bitemporal", "knowledge-graph", "supersedes", "time-travel"],
            "entities": ["双时态事实演进", "时间旅行回放", "原话证据链"],
            "formula_latex": (
                r"\text{Active}(f, t) \iff \text{valid\_from}(f) \le t "
                r"\land \big(\text{valid\_until}(f) = \infty \lor t < \text{valid\_until}(f)\bi"
                r"g)"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "2. Orthogonal Time Axes",
                    "page_number": 4,
                    "formula_latex": (
                        r"\text{Active}(f, t) \iff \text{valid\_from}(f) \le t "
                        r"\land \big(\text{valid\_until}(f) = \infty \lor t < \text{valid\_unti"
                        r"l}(f)\big)"
                    ),
                    "text": (
                        "Separating valid time (when a fact held true in the world) from transa"
                        "ction time "
                        "(when it was recorded or superseded in the vault) enables auditing bot"
                        "h historical "
                        "beliefs and real-world state transitions."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "4. Directed Supersession Chains",
                    "page_number": 9,
                    "text": (
                        "When a new engineering decision replaces an older one, the engine clos"
                        "es "
                        "valid_until on the legacy node and inserts a directed supersedes edge "
                        "rather "
                        "than mutating or deleting prior records."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "6. Immutable Provenance Anchoring",
                    "page_number": 14,
                    "text": (
                        "Every derived fact or Zone K card links back to immutable Layer 0 even"
                        "t IDs, "
                        "allowing one-click verification of original user statements."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_gvhmr_18",
            "origin": "imported_file",
            "category": "research",
            "modality": "pdf",
            "cluster": "blender",
            "pinned": False,
            "heat": 7,
            "filename": "GVHMR_World_Grounded_Motion_Recovery.pdf",
            "source_uri": "papers/3d/GVHMR_World_Grounded_Motion_Recovery.pdf",
            "title": ("GVHMR: World-Grounded Human Motion Recovery with Gravity-View Coordinates"),
            "summary": (
                "解析 Gravity-View 坐标系如何解耦相机俯仰抖动与人体重力方向，实现单目视频中稳定"
                "的 SMPL-X 全球根轨迹与接地姿态解算。"
            ),
            "tags": ["gvhmr", "smpl-x", "mocap", "gravity-view", "pdf"],
            "entities": ["GVHMR", "SMPL-X 骨架解算", "世界根轨迹融合"],
            "formula_latex": (
                r"\mathbf{R}_{\text{GV}} = \text{Align}\!\left(\mathbf{g}_{\text{cam}},\, -\mat"
                r"hbf{e}_y\right),\quad "
                r"\mathbf{p}_t^{\text{world}} = \mathbf{p}_{t-1}^{\text{world}} + \mathbf{R}_t "
                r"\Delta \mathbf{v}_t"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "2. Gravity-View Coordinate System",
                    "page_number": 3,
                    "formula_latex": (
                        r"\mathbf{R}_{\text{GV}} = \text{Align}\!\left(\mathbf{g}_{\text{cam}},"
                        r"\, -\mathbf{e}_y\right)"
                    ),
                    "text": (
                        "Standard camera-space regressors fail under handheld camera tilt. Grav"
                        "ity-View "
                        "coordinates align the vertical axis with estimated gravity while prese"
                        "rving camera "
                        "yaw, removing pitch/roll ambiguity from pose estimation."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "4. Stationary Foot Contact Supervision",
                    "page_number": 8,
                    "text": (
                        "Predicting per-frame toe and heel contact probabilities prevents root "
                        "velocity "
                        "drift during walking, pivoting, and crouching transitions."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "5. Retargeting to Custom FK Rigs",
                    "page_number": 12,
                    "text": (
                        "Converting SMPL-X axis-angle rotations to Blender rest-pose local Eule"
                        "r frames "
                        "requires clavicle roll stabilization and gimbal-lock avoidance on shou"
                        "lder chains."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_vggt1b_19",
            "origin": "imported_file",
            "category": "research",
            "modality": "pdf",
            "cluster": "blender",
            "pinned": False,
            "heat": 7,
            "filename": "VGGT_1B_Visual_Geometry_Transformer.pdf",
            "source_uri": "papers/3d/VGGT_1B_Visual_Geometry_Transformer.pdf",
            "title": (
                "VGGT-1B: Visual Geometry Grounded Transformer for Feed-Forward 3D Reconstruction"
            ),
            "summary": (
                "介绍 1B 参数前馈视觉几何 Transformer 如何单次推理联合预测相机内外参、深度图与"
                "稠密点云，为单目 3D Blocking 提供高精度镜头尺度锚定。"
            ),
            "tags": ["vggt-1b", "3d-reconstruction", "camera-pose", "transformer", "pdf"],
            "entities": ["VGGT-1B", "单目相机轨迹估计", "稠密点云尺度锚定"],
            "formula_latex": (
                r"\{\mathbf{K}_t, \mathbf{T}_t, \mathbf{D}_t, \mathbf{P}_t\}_{t=1}^{N} "
                r"= \text{VGGT}_{\text{1B}}\!\left(\{\mathbf{I}_t\}_{t=1}^{N}\right)"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "1. Feed-Forward Alternating Attention",
                    "page_number": 2,
                    "formula_latex": (
                        r"\{\mathbf{K}_t, \mathbf{T}_t, \mathbf{D}_t, \mathbf{P}_t\}_{t=1}^{N} "
                        r"= \text{VGGT}_{\text{1B}}\!\left(\{\mathbf{I}_t\}_{t=1}^{N}\right)"
                    ),
                    "text": (
                        "Alternating frame-wise and global self-attention layers enable direct "
                        "multi-view "
                        "geometry reasoning in seconds on an RTX 5080 under BF16 precision with"
                        "out slow "
                        "iterative bundle adjustment."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "3. Metric Scale & Ground Plane Alignment",
                    "page_number": 6,
                    "text": (
                        "Because monocular geometry is recovered up to an unknown global scale,"
                        " anchoring "
                        "camera translation against human height priors and RANSAC floor normal"
                        "s produces "
                        "metric-accurate Blender Blocking scenes."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "5. Staged VRAM Release for Long Clips",
                    "page_number": 10,
                    "text": (
                        "Processing keyframe windows and flushing CUDA tensors between Stage 1 "
                        "(VGGT) and "
                        "Stage 3 (GVHMR) keeps peak memory safely below 16 GB."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_pdf_fips203_mlkem_20",
            "origin": "imported_file",
            "category": "architecture",
            "modality": "pdf",
            "cluster": "surf",
            "pinned": False,
            "heat": 7,
            "filename": "NIST_FIPS_203_ML_KEM_768_Summary.pdf",
            "source_uri": "papers/security/NIST_FIPS_203_ML_KEM_768_Summary.pdf",
            "title": (
                "NIST FIPS 203 (ML-KEM-768) Lattice Key Encapsulation & WireGuard Mesh Integration"
            ),
            "summary": (
                "提炼 NIST FIPS 203 ML-KEM-768 模块格密码参数集、封装/解封开销及与 WireGuard/Ta"
                "ilscale 混合隧道集成的安全边界。"
            ),
            "tags": ["fips-203", "ml-kem-768", "lattice-crypto", "wireguard", "pdf"],
            "entities": ["Mesh 加密隧道", "hakimi-surf", "tencent-cloud-KR"],
            "formula_latex": (
                r"\mathbf{t} = \mathbf{A}\mathbf{s} + \mathbf{e} \pmod{q},\qquad "
                r"q = 3329,\; n = 256,\; k = 3"
            ),
            "chunks": [
                {
                    "modality": "pdf_page",
                    "section_heading": "3. Module-LWE Parameters (ML-KEM-768)",
                    "page_number": 7,
                    "formula_latex": (
                        r"\mathbf{t} = \mathbf{A}\mathbf{s} + \mathbf{e} \pmod{q},\qquad "
                        r"q = 3329,\; n = 256,\; k = 3"
                    ),
                    "text": (
                        "ML-KEM-768 targets NIST Security Category 3 (~AES-192 equivalent), ope"
                        "rating over "
                        "polynomial ring Z_3329[X]/(X^256+1) with module rank k=3, encapsulatio"
                        "n key 1,184B, "
                        "and ciphertext 1,088B."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "5. Hybrid Handshake Wire Budget",
                    "page_number": 14,
                    "text": (
                        "Combined X25519 + ML-KEM-768 key exchange adds < 0.4ms CPU overhead pe"
                        "r rekey "
                        "and fits cleanly inside UDP fragmentation limits over Tailscale DERP a"
                        "nd direct "
                        "WireGuard peers."
                    ),
                },
                {
                    "modality": "pdf_page",
                    "section_heading": "7. Zero-Trust Deployment Checklist",
                    "page_number": 19,
                    "text": (
                        "Pair transport-layer post-quantum tunnels with application-layer Ferne"
                        "t encryption "
                        "and scoped bearer tokens so NAS storage remains protected even under h"
                        "ost capture."
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_tex_ch4_opt_21",
            "origin": "imported_file",
            "category": "thesis",
            "modality": "latex",
            "cluster": "thesis",
            "pinned": False,
            "heat": 8,
            "filename": "ch4_constrained_opt.tex",
            "source_uri": "thesis/latex/ch4_constrained_opt.tex",
            "title": "InSituAVE 第四章核心定理与约束优化推导 (ch4_constrained_opt.tex)",
            "summary": (
                "论文第四章原始 LaTeX 源码切片：包含单纯形约束对偶拉格朗日推导、收敛性定理与三"
                "线表超参设定。"
            ),
            "tags": ["latex", "thesis", "insituave", "lagrangian", "optimization"],
            "entities": ["InSituAVE", "LaTeX 排版", "符号体系一致性"],
            "formula_latex": (
                r"\begin{align}"
                r"\mathcal{L}(\boldsymbol{\alpha}, \boldsymbol{\nu}, \boldsymbol{\mu}) &= "
                r"-\sum_{i,j} y_{ij}\log \alpha_{ij} + \sum_i \nu_i \Big(\sum_j \alpha_{ij} - 1"
                r"\Big) "
                r"- \sum_{i,j} \mu_{ij}\alpha_{ij}"
                r"\end{align}"
            ),
            "chunks": [
                {
                    "modality": "formula",
                    "section_heading": "4.2.1 约束单纯形拉格朗日对偶形式",
                    "formula_latex": (
                        r"\begin{align}"
                        r"\mathcal{L}(\boldsymbol{\alpha}, \boldsymbol{\nu}, \boldsymbol{\mu}) "
                        r"&= "
                        r"-\sum_{i,j} y_{ij}\log \alpha_{ij} + \sum_i \nu_i \Big(\sum_j \alpha_"
                        r"{ij} - 1\Big) "
                        r"- \sum_{i,j} \mu_{ij}\alpha_{ij}"
                        r"\end{align}"
                    ),
                    "text": (
                        "\\section{约束单纯形拉格朗日对偶形式}\n"
                        "给定第 $i$ 个属性槽位对 $M$ 个视觉候选区域的对齐概率向量 $\\boldsymbol"
                        "{\\alpha}_i \\in \\Delta^{M-1}$，"
                        "引入拉格朗日乘子 $\\nu_i \\in \\mathbb{R}$ 与 $\\mu_{ij} \\ge 0$，由 K"
                        "KT 互补松弛条件可知最优解严格位于"
                        "相对内部且与温度缩放 Softmax 解析等价。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "4.2.2 梯度范数上界与学习率预热定理",
                    "formula_latex": (
                        r"\|\nabla_{\theta}\mathcal{L}_{\text{total}}\|_2 \le "
                        r"L_{\text{slot}} + 2\lambda \|\mathbf{W}_{\text{align}}\|_F"
                    ),
                    "text": (
                        "\\subsection{梯度范数上界与学习率预热}\n"
                        "前 8% 迭代步执行线性 Warmup 可避免初期跨模态注意力的梯度爆炸，确保多种"
                        "子训练轨迹稳定收敛。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "4.3 学位模板三线表与矢量图排版约定",
                    "text": (
                        "\\subsection{排版与复现规范}\n"
                        "全部消融表格采用 `booktabs` 三线表，插图统一导出 PDF 矢量图经 XeLaTeX "
                        "双编译流核验，"
                        "彻底杜绝位图锯齿与浮动体跨节错位。"
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_bib_whu_refs_22",
            "origin": "imported_file",
            "category": "thesis",
            "modality": "latex",
            "cluster": "thesis",
            "pinned": False,
            "heat": 7,
            "filename": "whu_thesis_refs.bib",
            "source_uri": "thesis/latex/whu_thesis_refs.bib",
            "title": "硕士论文核心 BibTeX 参考文献总库 (whu_thesis_refs.bib)",
            "summary": (
                "已通过 DOI 与会议缩写一致性核验的硕士论文核心 BibTeX 条目，覆盖跨模态文档理解"
                "、属性抽取、MRL 与混合检索基线。"
            ),
            "tags": ["bibtex", "thesis", "references", "doi-verified"],
            "entities": ["BibTeX 文献校验", "硕士论文", "InSituAVE"],
            "chunks": [
                {
                    "modality": "text",
                    "section_heading": "@huang2022layoutlmv3, @xu2021layoutlmv2",
                    "text": (
                        "[inproceedings] huang2022layoutlmv3\n"
                        "Title: LayoutLMv3: Pre-training for Document AI with Unified Text and "
                        "Image Masking\n"
                        "Venue: ACM MM 2022\n\n"
                        "@inproceedings{huang2022layoutlmv3,\n"
                        "  title={LayoutLMv3: Pre-training for Document AI with Unified Text an"
                        "d Image Masking},\n"
                        "  author={Huang, Yupan and Lv, Tengchao and Cui, Lei and Lu, Yutong an"
                        "d Wei, Furu},\n"
                        "  booktitle={ACM MM},\n"
                        "  year={2022}\n"
                        "}"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "@yang2023mave, @sabeh2024ave",
                    "text": (
                        "[inproceedings] yang2023mave\n"
                        "Title: MAVE: A Product Dataset for Multi-source Attribute Value Extrac"
                        "tion\n"
                        "Venue: WSDM 2022\n\n"
                        "@inproceedings{yang2022mave,\n"
                        "  title={MAVE: A Product Dataset for Multi-source Attribute Value Extr"
                        "action},\n"
                        "  author={Yang, Li and Wang, Qifan and Yu, Zac and Kulkarni, Anand},\n"
                        "  booktitle={WSDM},\n"
                        "  year={2022}\n"
                        "}"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "@kusupati2022matryoshka, @cormack2009rrf",
                    "text": (
                        "[inproceedings] kusupati2022matryoshka\n"
                        "Title: Matryoshka Representation Learning\n"
                        "Venue: NeurIPS 2022\n\n"
                        "[inproceedings] cormack2009rrf\n"
                        "Title: Reciprocal Rank Fusion Outperforms Condorcet and Individual Ran"
                        "k Learning Methods\n"
                        "Venue: SIGIR 2009"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "@shen2024gvhmr, @wang2025vggt",
                    "text": (
                        "[inproceedings] shen2024gvhmr\n"
                        "Title: World-Grounded Human Motion Recovery via Gravity-View Coordinat"
                        "es\n"
                        "Venue: SIGGRAPH Asia 2024\n\n"
                        "[inproceedings] wang2025vggt\n"
                        "Title: VGGT: Visual Geometry Grounded Transformer\n"
                        "Venue: CVPR 2025"
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_tex_zone_k_spec_23",
            "origin": "imported_file",
            "category": "architecture",
            "modality": "latex",
            "cluster": "memory",
            "pinned": False,
            "heat": 8,
            "filename": "zone_k_spec.tex",
            "source_uri": "docs/specs/zone_k_spec.tex",
            "title": "Zone K 物理隔离加密存储协议与 Fernet AAD 形式化规约 (zone_k_spec.tex)",
            "summary": (
                "定义 Zone K 独立数据库 knowledge.sqlite3 的加密上下文绑定、四区权限隔离不变量"
                "与零星系拟合污染原则。"
            ),
            "tags": ["zone-k", "fernet-aad", "security-spec", "latex"],
            "entities": ["DX4600", "Fernet 密文库", "零明文落盘协议"],
            "formula_latex": (
                r"C_{\text{doc}} = \text{Fernet}_{K}\!\big(\text{AAD}=\text{``knowledge:doc:''}"
                r"\Vert id,\; P\big),\quad "
                r"\mathcal{P}_{\text{SessionStart}} \cap \mathcal{Z}_K = \emptyset"
            ),
            "chunks": [
                {
                    "modality": "formula",
                    "section_heading": "1. 上下文绑定加密不变量 (Context-Bound Fernet AAD)",
                    "formula_latex": (
                        r"C_{\text{doc}} = \text{Fernet}_{K}\!\big(\text{AAD}=\text{``knowledge"
                        r":doc:''}\Vert id,\; P\big)"
                    ),
                    "text": (
                        "\\section{上下文绑定加密不变量}\n"
                        "每条文档、切片与向量均绑定不可互换的 AAD 命名空间（`knowledge:doc:{id}"
                        "` / "
                        "`knowledge:chunk:{id}` / `knowledge:vec:{id}`），杜绝跨表密文移植重放"
                        "攻击，"
                        "数据库文件强制 `0600` 权限且拒绝一切符号链接。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "2. 跨区最小权限与 SessionStart 零侵入",
                    "text": (
                        "\\section{跨区最小权限}\n"
                        "Zone 0 (World)、Zone 1 (Session) 与 Workspace 令牌访问 `/v1/knowledge/"
                        "*` 一律返回 `403`；"
                        "`SessionStart` 首轮注入路径严禁查询 `knowledge.sqlite3`，确保首轮延迟"
                        "预算与私人主脑纯粹性。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "3. CSP 与预览缩略图安全门控",
                    "text": (
                        "\\section{CSP 与多模态安全门控}\n"
                        "所有图片预览严格白名单校验 `^data:image/(png|jpeg|webp|svg+xml);base64"
                        ",...` 且长度 <= 88 KB，"
                        "SVG 解码后深度拦截 `<script`、`on*=`、`javascript:` 及 `<foreignObject"
                        "`。"
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_tex_galaxy_potential_24",
            "origin": "imported_file",
            "category": "concept",
            "modality": "latex",
            "cluster": "memory",
            "pinned": False,
            "heat": 7,
            "filename": "galaxy_potential.tex",
            "source_uri": "docs/specs/galaxy_potential.tex",
            "title": "双生视界星图力导向势能场与外环星环防重叠松弛方程 (galaxy_potential.tex)",
            "summary": (
                "推导双黑洞内环星图与 Zone K 外环星环的完全解耦分区规则，以及外环角向防碰撞松弛"
                "与径向双轨道排布方程。"
            ),
            "tags": ["galaxy-layout", "knowledge-ring", "force-field", "latex"],
            "entities": ["Inspector 星图", "双黑洞视界", "星系流形坐标"],
            "formula_latex": (
                r"R_{\text{inner}} = 1.24\,R_{\text{galaxy}},\quad R_{\text{outer}} = 1.44\,R_{"
                r"\text{galaxy}},\quad "
                r"\Delta\theta_i = \gamma(\theta_i^* - \theta_i) + \sum_{j \ne i}\psi_{\text{re"
                r"p}}(\theta_i - \theta_j)"
            ),
            "chunks": [
                {
                    "modality": "formula",
                    "section_heading": "1. 0.0000px 内环坐标不变性定理",
                    "formula_latex": (
                        r"(V_{\text{inner}}, E_{\text{inner}}) = \text{Partition}_{\text{Zone}"
                        r"\neq 4}(V, E)"
                    ),
                    "text": (
                        "\\section{内环坐标不变性}\n"
                        "在进入内环双黑洞布局引擎前先将 `zone === 4` 的知识节点与 `knowledge_*`"
                        " 边完全剥离，"
                        "从而在数学上保证开启或关闭外环星环图书馆时，内环三千余颗星辰坐标变化严"
                        "格为 `0.0000 px`。"
                    ),
                },
                {
                    "modality": "formula",
                    "section_heading": "2. 双轨道星盘布局与角向松弛",
                    "formula_latex": (
                        r"R_{\text{inner}} = 1.24\,R_{\text{galaxy}},\quad R_{\text{outer}} = 1"
                        r".44\,R_{\text{galaxy}},\quad "
                        r"\Delta\theta_i = \gamma(\theta_i^* - \theta_i) + \sum_{j \ne i}\psi_{"
                        r"\text{rep}}(\theta_i - \theta_j)"
                    ),
                    "text": (
                        "\\section{双轨道星盘排布}\n"
                        "严格自动蒸馏卡布置在内层星盘光轨 (`1.28R`)，导入多模态文献与图表布置在"
                        "外层档案光轨 "
                        "(`1.38R–1.44R`)；每个节点锚定其语义最亲和的内环话题星云方位角 $\\theta"
                        "_i^*$ 并执行确定性角向排斥松弛。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "3. 零毛线团溯源光弧交互",
                    "text": (
                        "\\section{溯源光弧按需点亮}\n"
                        "全局俯瞰时将 `knowledge_evidence` 与 `knowledge_entity` 边维持极低透明"
                        "度，仅在悬停或选中"
                        "节点时点亮平滑贝塞尔光弧，兼顾秩序感与可追溯性。"
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_tex_hermes_fsm_25",
            "origin": "imported_file",
            "category": "architecture",
            "modality": "latex",
            "cluster": "hermes",
            "pinned": False,
            "heat": 7,
            "filename": "hermes_fsm.tex",
            "source_uri": "docs/specs/hermes_fsm.tex",
            "title": "Hermes 隔离推理网关令牌桶与熔断半开状态机规范 (hermes_fsm.tex)",
            "summary": (
                "形式化描述 Hermes Tool Router 在上游 429/5xx 异常时的三态熔断器转移概率、退避"
                "抖动公式与隔离配额守恒。"
            ),
            "tags": ["hermes", "circuit-breaker", "token-bucket", "latex"],
            "entities": ["Hermes", "Tool Router", "多模型故障转移", "隔离推理网关"],
            "formula_latex": (
                r"t_{\text{backoff}}(n) = \min\!\big(T_{\max},\; t_0 \cdot 2^n\big)\cdot (0.75 "
                r"+ 0.5\,U),\quad "
                r"U \sim \mathcal{U}(0,1)"
            ),
            "chunks": [
                {
                    "modality": "formula",
                    "section_heading": "1. 指数退避加权抖动与令牌桶速率控制",
                    "formula_latex": (
                        r"t_{\text{backoff}}(n) = \min\!\big(T_{\max},\; t_0 \cdot 2^n\big)\cdo"
                        r"t (0.75 + 0.5\,U)"
                    ),
                    "text": (
                        "\\section{退避与令牌桶}\n"
                        "针对上游限流 `HTTP 429` 引入全抖动指数退避与信号量配额池，防止多代理并"
                        "发重试引发惊群雪崩。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "2. Closed / Open / Half-Open 熔断状态迁移",
                    "text": (
                        "\\section{三态熔断与隔离通道}\n"
                        "主通道连续失败达到阈值进入 `OPEN` 状态并自动切入回退优先级矩阵，冷却窗"
                        "口结束后放行单条探针"
                        "验证 `HALF-OPEN` 恢复，同时严格隔离 Zone 1 群聊与 Zone 2 主脑推理配额"
                        "。"
                    ),
                },
            ],
        },
        {
            "doc_id": "kdoc_tex_sefa_codex_26",
            "origin": "imported_file",
            "category": "idea",
            "modality": "latex",
            "cluster": "sefa",
            "pinned": False,
            "heat": 6,
            "filename": "sefa_codex_refs.tex",
            "source_uri": "novel/Sefa/codex/sefa_codex_refs.tex",
            "title": "《Sefa》卷一古商道历法、货币兑换与风物考据索引 (sefa_codex_refs.tex)",
            "summary": (
                "整理《Sefa》低魔奇幻卷一的边境商道驿站里程换算、月相历法及深绯火漆纹章暗号谱系"
                "，保持长篇设定零前后矛盾。"
            ),
            "tags": ["sefa", "codex", "calendar", "currency", "latex"],
            "entities": ["Sefa", "1:20:240 货币体系", "边境商路群像"],
            "formula_latex": (
                r"D_{\text{march}} = v_{\text{wagon}} \cdot h_{\text{day}} \cdot (1 - \delta_{"
                r"\text{rain}}),\quad "
                r"v_{\text{wagon}} \approx 4.2\,\text{km/h}"
            ),
            "chunks": [
                {
                    "modality": "formula",
                    "section_heading": "1. 商队马车日行里程与雨季折减公式",
                    "formula_latex": (
                        r"D_{\text{march}} = v_{\text{wagon}} \cdot h_{\text{day}} \cdot (1 - "
                        r"\delta_{\text{rain}})"
                    ),
                    "text": (
                        "\\section{商路里程与历法锚点}\n"
                        "常规双马货车晴日日行约 28–32 公里；秋雨泥泞路段折减系数 $\\delta_{\\te"
                        "xt{rain}} = 0.35$，"
                        "确保卷一从雨夜小酒馆启程至边境驿站的三日行程与月相变化严丝合缝。"
                    ),
                },
                {
                    "modality": "text",
                    "section_heading": "2. 深绯火漆双层封蜡与细银丝防篡改机关",
                    "text": (
                        "\\section{纹章与暗匣工艺}\n"
                        "商会密信采用外层暗红蜡印加内嵌极细银丝的双层结构，强行加热揭封会触发银"
                        "丝弹性微折痕，"
                        "构成卷一第二章识破掉包信匣的核心物理伏笔。"
                    ),
                },
            ],
        },
        # --- C. 6 Imported Multimodal Visual Figures (origin="imported_file", modality="image") ---
        {
            "doc_id": "kdoc_fig_twin_blackhole_27",
            "origin": "imported_file",
            "category": "architecture",
            "modality": "image",
            "cluster": "memory",
            "pinned": True,
            "heat": 10,
            "filename": "fig_twin_blackhole_zone_k.svg",
            "source_uri": "docs/figures/fig_twin_blackhole_zone_k.svg",
            "mime_type": "image/svg+xml",
            "preview_data_url": svg_figures["twin_ring"],
            "title": "双生黑洞 × 外环知识星环拓扑图",
            "summary": (
                "展示 Zone 2 BOISER/哈基米双生视界黑洞星系与 1.24R–1.44R 外环星环图书馆 (Zone K"
                ") 的双轨解耦拓扑与按需溯源光弧架构。"
            ),
            "tags": ["figure", "topology", "zone-k", "twin-blackhole", "svg"],
            "entities": ["Inspector 星图", "双黑洞视界", "DX4600"],
            "chunks": [
                {
                    "modality": "image",
                    "section_heading": "Figure 1 · 双生黑洞与外环星环图书馆解耦拓扑",
                    "caption": (
                        "内环保持 0.0000px 坐标不变性；外环 1.28R 为严格自动蒸馏菱形卡，1.39R–1"
                        ".42R 为多模态 PDF/LaTeX/图表六边形典籍。"
                    ),
                    "text": (
                        "双生黑洞 × 外环知识星环拓扑图：Zone 2 BOISER 与哈基米双黑洞引力中心环"
                        "绕 10 片语义星云，"
                        "外环 1.24R–1.44R Astrolabe 知识星带承载 Zone K 严格自动蒸馏卡 (◆) 与导"
                        "入文献图表 (⬢)，"
                        "悬停时沿贝塞尔光弧点亮关联 Layer 0 原话证据与实体枢纽。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_fig_emb2_ablation_28",
            "origin": "imported_file",
            "category": "research",
            "modality": "image",
            "cluster": "hermes",
            "pinned": True,
            "heat": 9,
            "filename": "fig_emb2_ablation_curve.svg",
            "source_uri": "docs/figures/fig_emb2_ablation_curve.svg",
            "mime_type": "image/svg+xml",
            "preview_data_url": svg_figures["ablation"],
            "title": "emb001 vs emb2 三路召回消融对比曲线",
            "summary": (
                "可视化 FTS Only / Vector Only / No Graph / Full Hybrid RRF 四种消融模式下 gemi"
                "ni-embedding-001 (768d) 与 gemini-embedding-2 (768d/1536d) 的 MRR 跃升曲线。"
            ),
            "tags": ["figure", "ablation", "emb001", "emb2", "mrr", "svg"],
            "entities": ["语义向量召回", "SQLite FTS5", "Hermes"],
            "chunks": [
                {
                    "modality": "image",
                    "section_heading": "Figure 2 · 四模式消融召回 MRR 对比曲线",
                    "caption": (
                        "gemini-embedding-2 768d 相比 emb001 全链路 MRR 提升 +0.084，且保留 153"
                        "6d 99.1% 精度。"
                    ),
                    "text": (
                        "emb001 vs emb2 三路召回消融对比曲线：FTS Only (0.42) → Vector Only (0."
                        "70 vs 0.84) → "
                        "No Graph (0.79 vs 0.91) → Full Hybrid RRF (0.85 vs 0.96)。验证 768d Ma"
                        "tryoshka "
                        "在零词面重叠中文改写与 8K 长文尾部针捞取中实现最佳性价比。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_fig_4tier_ramdisk_29",
            "origin": "imported_file",
            "category": "architecture",
            "modality": "image",
            "cluster": "ramdisk",
            "pinned": False,
            "heat": 8,
            "filename": "fig_4tier_routing_ramdisk.svg",
            "source_uri": "docs/figures/fig_4tier_routing_ramdisk.svg",
            "mime_type": "image/svg+xml",
            "preview_data_url": svg_figures["four_tier"],
            "title": "四级智能路由与 RamDisk 双轨缓存架构图",
            "summary": (
                "刻画 MacBook Air 端经 Tier 1 LAN / Tier 2 Tailscale ML-KEM Mesh / Tier 3-4 Ram"
                "Disk 热缓存对接 DX4600 四区加密 SQLite 底座的全链路架构。"
            ),
            "tags": ["figure", "routing", "ramdisk", "dx4600", "architecture", "svg"],
            "entities": ["RamDisk.app", "memory-keeper", "DX4600", "Antigravity"],
            "chunks": [
                {
                    "modality": "image",
                    "section_heading": "Figure 3 · 四级路由与 DX4600 四区加密底座",
                    "caption": (
                        "Tier 1 LAN (<8ms) / Tier 2 Mesh (511ms) / Tier 3-4 RamDisk 双轨热缓存"
                        "与物理隔离 Zone 2/1/0/K。"
                    ),
                    "text": (
                        "四级智能路由与 RamDisk 双轨缓存架构图：完整呈现 memory-keeper 850ms 首"
                        "轮延迟预算下的"
                        "智能链路降级、RamDisk.app + temp-workspace 零 SSD 擦写协同总线，以及 D"
                        "X4600 上物理隔离的 "
                        "owner.sqlite3 / sessions / world.sqlite3 / knowledge.sqlite3。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_fig_spherical_kmeans_30",
            "origin": "imported_file",
            "category": "research",
            "modality": "image",
            "cluster": "memory",
            "pinned": False,
            "heat": 8,
            "filename": "fig_spherical_kmeans_nebulae.svg",
            "source_uri": "docs/figures/fig_spherical_kmeans_nebulae.svg",
            "mime_type": "image/svg+xml",
            "preview_data_url": svg_figures["kmeans"],
            "title": "球面 K-means 10 话题星云分布与纯度分裂图",
            "summary": (
                "展示 768d 语义向量在 2D SVD 流形上的 10 话题星云分布，重点解析 cos=0.78 的硕士"
                "论文与《Sefa》小说如何经实体共现纯度分裂解耦为两片洁净姊妹星云。"
            ),
            "tags": ["figure", "spherical-kmeans", "purity-fission", "nebula", "svg"],
            "entities": ["星云纯度分裂", "星系流形坐标", "Inspector 星图"],
            "chunks": [
                {
                    "modality": "image",
                    "section_heading": "Figure 4 · 球面 K-means 星云流形与姊妹星云分裂",
                    "caption": (
                        "cos(thesis, sefa)=0.78 的长文簇经零割边实体图谱自动分裂，且 Zone K 严"
                        "禁参与 K-means 拟合。"
                    ),
                    "text": (
                        "球面 K-means 10 话题星云分布图：覆盖 hakimi-memory、Antigravity/RamDis"
                        "k、hakimi-surf、"
                        "Hermes/Codex、Blender/MC、硕士论文与《Sefa》小说；右侧剖析实体共现纯度"
                        "分裂机制与 "
                        "Zone K 仅作只读余弦投影的外环不变量。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_fig_insituave_arch_31",
            "origin": "imported_file",
            "category": "thesis",
            "modality": "image",
            "cluster": "thesis",
            "pinned": False,
            "heat": 8,
            "filename": "fig_insituave_arch.svg",
            "source_uri": "thesis/figures/fig_insituave_arch.svg",
            "mime_type": "image/svg+xml",
            "preview_data_url": svg_figures["insituave"],
            "title": "InSituAVE 多粒度跨模态双向注意力框架图",
            "summary": (
                "论文核心架构矢量图：展示视觉版式编码器与文本槽位编码器经双向跨模态注意力与单纯"
                "形投影约束输出原位属性跨度的全流程。"
            ),
            "tags": ["figure", "insituave", "thesis", "cross-attention", "svg"],
            "entities": ["InSituAVE", "多粒度跨模态对齐", "硕士论文"],
            "chunks": [
                {
                    "modality": "image",
                    "section_heading": "Figure 5 · InSituAVE 双向跨模态注意力与单纯形投影",
                    "caption": (
                        "长尾属性 F1 +4.8%，5 种子配对检验 p < 0.01，与第四章公式 (4.12) 严格对齐。"
                    ),
                    "text": (
                        "InSituAVE 多粒度跨模态双向注意力框架图：视觉 RoI+2D BBox 编码流与文本 "
                        "Token+Schema 编码流"
                        "在双向跨模态注意力层融合，通过单纯形投影约束优化输出高精度原位属性跨度"
                        "与单位归一化结果。"
                    ),
                }
            ],
        },
        {
            "doc_id": "kdoc_fig_video3d_gates_32",
            "origin": "imported_file",
            "category": "concept",
            "modality": "image",
            "cluster": "blender",
            "pinned": False,
            "heat": 7,
            "filename": "fig_video_to_3d_gates.svg",
            "source_uri": "docs/figures/fig_video_to_3d_gates.svg",
            "mime_type": "image/svg+xml",
            "preview_data_url": svg_figures["video3d"],
            "title": "单目视频→VGGT-1B→GVHMR→FK模型人四关质检管线图",
            "summary": (
                "全链路展示 Video-to-3D Blocking v4 零 JSON 四阶段架构及原生 24fps Gate A/B/C/D"
                " 视觉闸门 Check-Fix-Reverify 闭环。"
            ),
            "tags": ["figure", "video-to-3d", "vggt-1b", "gvhmr", "qc-gates", "svg"],
            "entities": ["VGGT-1B", "GVHMR", "FK模型人", "四关视觉闸门"],
            "chunks": [
                {
                    "modality": "image",
                    "section_heading": "Figure 6 · Video-to-3D v4 与四关 24fps 质检闭环",
                    "caption": (
                        "RTX 5080 BF16 分阶段释放显存，输出 30Mbps CBR 11 项质检终版 .blend 场景。"
                    ),
                    "text": (
                        "单目视频→VGGT-1B→GVHMR→FK模型人四关质检管线图：串联 Stage 1 VGGT-1B 相"
                        "机与 RANSAC "
                        "地平面、Stage 2 YOLO11+SAM2 双向追踪、Stage 3 GVHMR 重力视图解算、Stag"
                        "e 4 FK模型人重定向，"
                        "配合 Gate A/B/C/D 原生 24fps 视觉闸门完成参数化覆盖闭环。"
                    ),
                }
            ],
        },
    ]


def seed_demo_knowledge_vault(
    service: MemoryService,
    *,
    facet_event_ids: Mapping[str, list[str]],
    bond_event_ids: Sequence[str],
    now_ts: float,
    start_ts: float,
    compact: bool = False,
) -> int:
    """Seed isolated Zone K `knowledge.sqlite3` with realistic 768d vectors & real inner links."""
    embedder = DemoDeterministicEmbedder(dim=service.s.embedding_dim)
    svg_figures = _build_demo_svg_figures()
    all_specs = _demo_knowledge_specs(svg_figures)
    if compact:
        # Balanced 12-entry compact subset: 5 distilled + 4 PDF/LaTeX + 3 SVG figures
        specs = [*all_specs[:5], *all_specs[12:16], *all_specs[26:29]]
    else:
        specs = all_specs

    fallback_eids = list(bond_event_ids)
    for pool in facet_event_ids.values():
        if pool:
            fallback_eids.extend(pool[:4])

    seeded_count = 0
    total = max(1, len(specs))
    for idx, spec in enumerate(specs):
        ckey = str(spec["cluster"])
        ev_pool = list(facet_event_ids.get(ckey) or fallback_eids)
        eids: list[str] = []
        if ev_pool:
            e1 = ev_pool[(idx * 5) % len(ev_pool)]
            eids.append(e1)
            if len(ev_pool) > 1 and (spec["origin"] == "auto_distilled" or idx % 2 == 0):
                e2 = ev_pool[(idx * 5 + 11) % len(ev_pool)]
                if e2 != e1:
                    eids.append(e2)

        tags = list(spec.get("tags") or ())
        entities = list(spec.get("entities") or ())
        title = str(spec["title"])
        summary = str(spec.get("summary") or "")

        prepared_chunks: list[dict[str, Any]] = []
        for ch in spec["chunks"]:
            embed_text = " ".join(
                p
                for p in (
                    title,
                    str(ch.get("section_heading") or ""),
                    summary,
                    str(ch.get("text") or ""),
                    str(ch.get("caption") or ""),
                    str(ch.get("formula_latex") or spec.get("formula_latex") or ""),
                    " ".join(tags),
                    " ".join(entities),
                )
                if p
            )
            vec_blob = embedder.embed_text_sync(embed_text, cluster_hint=ckey)
            prepared_chunks.append(
                {
                    "modality": str(ch.get("modality") or "text"),
                    "section_heading": str(ch.get("section_heading") or ""),
                    "page_number": ch.get("page_number"),
                    "text": str(ch.get("text") or ""),
                    "formula_latex": str(ch.get("formula_latex") or ""),
                    "caption": str(ch.get("caption") or ""),
                    "vector": vec_blob,
                }
            )

        doc_ts = start_ts + ((idx + 1) / (total + 1)) * max(86400.0, now_ts - start_ts - 3600.0)
        service.knowledge.upsert_document_with_chunks(
            doc_id=str(spec["doc_id"]),
            dedupe_key=f"demo_zk:{spec['doc_id']}",
            title=title,
            chunks=prepared_chunks,
            origin=str(spec["origin"]),
            category=str(spec["category"]),
            modality=str(spec["modality"]),
            summary=summary,
            source_uri=str(spec.get("source_uri") or ""),
            filename=str(spec.get("filename") or ""),
            mime_type=str(spec.get("mime_type") or ""),
            tags=tags,
            entities=entities,
            evidence_event_ids=eids,
            preview_data_url=str(spec.get("preview_data_url") or ""),
            formula_latex=str(spec.get("formula_latex") or ""),
            pinned=bool(spec.get("pinned", False)),
            heat=int(spec.get("heat", 7)),
            meta={"demo_cluster": ckey},
            now=doc_ts,
        )
        seeded_count += 1

    return seeded_count


def seed_demo_database(
    settings: Settings,
    *,
    reset: bool = False,
    density: str = "realistic",
) -> dict[str, int]:
    """Seed an isolated synthetic multi-nebula DB for interactive or benchmark use."""
    clean_density = str(density or "realistic").strip().lower()
    if clean_density == "compact":
        return _seed_compact_demo_database(settings, reset=reset)
    if clean_density in {"realistic", "10k"}:
        return _seed_realistic_demo_database(settings, reset=reset, large=clean_density == "10k")
    raise ValueError(
        f"Unsupported demo density: {density!r} (expected 'compact', 'realistic' or '10k')."
    )


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preview_galaxy_constellation",
        description="Local-only 127.0.0.1 preview server for Hakimi Semantic Galaxy Inspector.",
    )
    parser.add_argument(
        "--mode",
        choices=("proxy", "demo"),
        default="demo",
        help="Preview mode: 'proxy' (read-only upstream proxy) or 'demo' (synthetic galaxy DB).",
    )
    parser.add_argument(
        "--density",
        choices=("compact", "realistic", "10k"),
        default="realistic",
        help=(
            "Synthetic galaxy scale for --mode demo: 'realistic' (~3,200 nodes, default), "
            "'compact' (~250 nodes) or '10k' (10,000 nodes)."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (strictly restricted to 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default: 18151 for proxy, 18152 for demo).",
    )
    parser.add_argument(
        "--upstream",
        default="http://100.64.0.1:12151",
        help="Upstream Inspector base URL for --mode proxy.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/tmp/hakimi_galaxy_demo_data"),
        help="Isolated synthetic SQLite directory for --mode demo.",
    )
    parser.add_argument(
        "--demo-token",
        "--token",
        dest="demo_token",
        default="galaxy-preview",
        help="Inspector access token for --mode demo.",
    )
    parser.add_argument(
        "--knowledge-dir",
        type=Path,
        default=None,
        help=(
            "Optional isolated local Zone K knowledge.sqlite3 directory for --mode proxy "
            "(serves /api/knowledge/* locally without mutating upstream)."
        ),
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Wipe and re-seed the demo database before starting (--mode demo).",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="Uvicorn log level (default: info).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    host = validate_loopback_host(args.host)
    port = int(args.port) if args.port is not None else (18151 if args.mode == "proxy" else 18152)

    if args.mode == "proxy":
        app = create_proxy_app(
            args.upstream,
            ui_dir=WORKTREE_UI_DIR,
            local_knowledge_dir=args.knowledge_dir,
        )
        log.info(
            "event=galaxy_preview_proxy_starting url=http://%s:%d upstream=%s "
            "local_knowledge_dir=%s ui_dir=%s",
            host,
            port,
            args.upstream,
            args.knowledge_dir,
            WORKTREE_UI_DIR,
        )
    else:
        settings = build_demo_settings(
            args.data_dir,
            demo_token=args.demo_token,
            host=host,
            port=port,
        )
        seed_demo_database(settings, reset=bool(args.reset), density=args.density)
        demo_embedder = DemoDeterministicEmbedder(dim=settings.embedding_dim)
        demo_service = MemoryService(settings, embedder=demo_embedder)
        app = create_inspector_app(
            settings,
            service=demo_service,
            manage_service_lifecycle=True,
            standalone=True,
            ui_dir=WORKTREE_UI_DIR,
        )
        log.info(
            "event=galaxy_preview_demo_starting url=http://%s:%d density=%s data_dir=%s ui_dir=%s",
            host,
            port,
            args.density,
            settings.memory_data_dir,
            WORKTREE_UI_DIR,
        )

    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=args.log_level,
        access_log=False,
    )


if __name__ == "__main__":
    main()
