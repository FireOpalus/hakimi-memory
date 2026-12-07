"""Health, Auth, Zone-Scoped Status, and Admin Operations REST routes."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request

from .. import __version__
from ..auth import Principal, authenticate_request, require_admin_zone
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
    if p.zone == "world":
        base["world"] = svc.world.stats(now=now)
        return base
    # owner or admin
    wstat = svc.workers.status()
    llm_stat = svc.llm_router.status()
    return {
        **base,
        "timezone": svc.s.memory_timezone,
        "owner": svc.owner.stats(now=now),
        "client_activity": svc.owner.client_activity(),
        "pipeline": {
            "embed_queue_depth": wstat["embed_queue_depth"],
            "archive_queue_depth": wstat["archive_queue_depth"],
            "summarizer_backend": llm_stat["summarizer_backend"],
            "fallback_backend": llm_stat["fallback_backend"],
            "openclaw_healthy": llm_stat["openclaw_healthy"],
            "last_export_at": _iso_utc(wstat["last_export_at"])
            if wstat["last_export_at"]
            else None,
            "last_backup_at": _iso_utc(wstat["last_backup_at"])
            if wstat["last_backup_at"]
            else None,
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
    updated = 0
    if opts.zone in {"owner", "all"}:
        updated += await _svc(request).workers.run_backfill_pass(limit=opts.limit)
    return {"zone": opts.zone, "updated": updated}


@router.post("/admin/export")
async def admin_export(
    request: Request,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    res = await svc.exporter.run_markdown_export()
    svc.workers.last_export_at = time.time()
    return res


@router.post("/admin/backup")
async def admin_backup(
    request: Request,
    _p: Principal = Depends(require_admin_zone),
) -> dict[str, Any]:
    svc = _svc(request)
    res = await svc.exporter.run_encrypted_backup()
    svc.workers.last_backup_at = time.time()
    return res
