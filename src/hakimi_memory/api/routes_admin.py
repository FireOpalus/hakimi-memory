"""Health, Auth, Zone-Scoped Status, and Admin Operations REST routes."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request

from .. import __version__
from ..auth import ApiError, Principal, authenticate_request, require_admin_zone
from .schemas import BackfillRequest

router = APIRouter(prefix="/v1", tags=["system-admin"])


def _svc(request: Request) -> Any:
    return request.app.state.service


def _iso_utc(ts: float | None = None) -> str:
    val = time.time() if ts is None else ts
    return datetime.fromtimestamp(val, UTC).isoformat().replace("+00:00", "Z")


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, Any]:
    """Unauthenticated fast liveness probe (<20ms) for 4-tier routing, Docker, and Nginx."""
    started = float(getattr(request.app.state, "started_at", time.time()))
    return {
        "status": "ok",
        "service": "hakimi-memory",
        "version": __version__,
        "uptime_seconds": round(max(0.0, time.time() - started), 2),
    }


@router.get("/auth/whoami")
async def auth_whoami(p: Principal = Depends(authenticate_request)) -> dict[str, Any]:
    return {
        "principal": p.principal,
        "zone": p.zone,
        "allowed_scopes": sorted(p.allowed_scopes) if p.allowed_scopes is not None else None,
    }


@router.get("/status")
async def status(
    request: Request,
    p: Principal = Depends(authenticate_request),
) -> dict[str, Any]:
    """Zone-scoped status: world/session tokens NEVER receive Zone 2 counts or activity."""
    svc = _svc(request)
    now = time.time()
    base: dict[str, Any] = {
        "status": "ok",
        "principal": p.principal,
        "zone": p.zone,
        "server_time_utc": _iso_utc(now),
    }
    if p.zone == "session":
        return base
    if p.zone == "self":
        base["self"] = svc.self_store.stats(now=now)
        return base
    if p.zone == "world":
        base["world"] = svc.world.stats(now=now)
        return base
    if p.zone not in {"owner", "admin"}:
        raise ApiError(
            403,
            "zone_forbidden",
            f"Token zone '{p.zone}' is not permitted on this endpoint.",
        )
    # owner or admin
    wstat = svc.workers.status(iso_dates=True)
    llm_stat = svc.llm_router.status()
    return {
        **base,
        "timezone": svc.s.memory_timezone,
        "owner": svc.owner.stats(now=now),
        "client_activity": svc.owner.client_activity(),
        "pipeline": {
            **wstat,
            "summarizer_backend": llm_stat["summarizer_backend"],
            "zone1_backend": llm_stat["zone1_backend"],
            "fallback_backend": llm_stat["fallback_backend"],
            "zone1_fallback_backend": llm_stat["zone1_fallback_backend"],
            "agy_cli": llm_stat["agy_cli"],
            "hermes_healthy": llm_stat["hermes_healthy"],
            "zone1_isolated_healthy": llm_stat["zone1_isolated_healthy"],
        },
    }


@router.get("/admin/stats")
async def admin_stats(
    request: Request,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    now = time.time()
    sessions = svc.sessions.list_sessions()
    return {
        "service": "hakimi-memory",
        "version": __version__,
        "server_time_utc": _iso_utc(now),
        "owner": svc.owner.stats(now=now),
        "self": svc.self_store.stats(now=now),
        "client_activity": svc.owner.client_activity(),
        "world": svc.world.stats(now=now),
        "sessions": {
            "count": len(sessions),
            "total_dual_entries": sum(s["dual_entries_count"] for s in sessions),
            "total_failed_slices": sum(s["archive_failed_slices"] for s in sessions),
            "total_unconfirmed_slices": sum(s["archive_unconfirmed_slices"] for s in sessions),
        },
        "pipeline": {
            **svc.workers.status(),
            "llm_router": svc.llm_router.status(),
        },
    }


@router.get("/admin/sessions")
async def admin_sessions(
    request: Request,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    return {"sessions": _svc(request).sessions.list_sessions()}


@router.post("/admin/backfill")
async def admin_backfill(
    request: Request,
    body: BackfillRequest | None = None,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    opts = body or BackfillRequest()
    svc = _svc(request)
    updated = 0
    if opts.zone in {"owner", "all"}:
        updated += await svc.workers.run_backfill_pass(limit=opts.limit)
    if opts.zone in {"sessions", "all"}:
        updated += await svc.workers.run_session_backfill_pass(limit=opts.limit)
    if opts.zone in {"workspaces", "all"} and hasattr(svc.workers, "run_workspace_backfill_pass"):
        updated += await svc.workers.run_workspace_backfill_pass(limit=opts.limit)
    if opts.zone in {"knowledge", "all"} and hasattr(svc.workers, "run_knowledge_backfill_pass"):
        updated += await svc.workers.run_knowledge_backfill_pass(limit=opts.limit)
    if opts.zone in {"self", "all"} and hasattr(svc.workers, "run_self_backfill_pass"):
        updated += await svc.workers.run_self_backfill_pass(limit=opts.limit)
    if opts.zone in {"world", "all"} and hasattr(svc.workers, "run_world_backfill_pass"):
        updated += await svc.workers.run_world_backfill_pass(limit=opts.limit)
    return {"zone": opts.zone, "updated": updated}


@router.post("/admin/export")
async def admin_export(
    request: Request,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    return await svc.workers.run_export()


@router.post("/admin/backup")
async def admin_backup(
    request: Request,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    return await svc.workers.run_backup()
