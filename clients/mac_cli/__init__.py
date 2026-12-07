"""Zero-dependency Python 3.9+ thin client for hakimi-memory (Mac CLI & hooks)."""

from __future__ import annotations

from .client import HakimiMemoryClient
from .config import (
    CLIENT_VERSION,
    DEFAULT_HTTPS_URL,
    DEFAULT_LAN_URL,
    SOURCE_BADGES,
    ClientConfig,
    default_event_id,
    resolve_mode,
    source_badge_for,
    source_digest,
)
from .local_store import HotCacheStore, OutboxStore, render_session_context
from .router import EndpointRouter, HttpError, RouteResult

__all__ = [
    "CLIENT_VERSION",
    "ClientConfig",
    "DEFAULT_HTTPS_URL",
    "DEFAULT_LAN_URL",
    "EndpointRouter",
    "HakimiMemoryClient",
    "HotCacheStore",
    "HttpError",
    "OutboxStore",
    "RouteResult",
    "SOURCE_BADGES",
    "default_event_id",
    "render_session_context",
    "resolve_mode",
    "source_badge_for",
    "source_digest",
]
