"""4-tier auto-routing HTTP transport for hakimi-memory.

Tier 1: LAN (e.g. http://192.168.50.116:12150) — 150ms fast probe, bypass proxy
Tier 2: P2P Mesh (Headscale WireGuard IP:12150) — 150ms fast probe, bypass proxy
Tier 3: KR HTTPS (https://memory.boiser-tech.cloud) — TLS 1.3 fallback
Tier 4: Offline (local SQLite hot cache + outbox)

Pure Python 3.9+ standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CLIENT_VERSION, ClientConfig, atomic_write_private

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class HttpError(RuntimeError):
    """Sanitized HTTP/network error that never exposes credentials."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        code: str = "",
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never forward Bearer tokens across HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def is_private_or_local_url(url: str) -> bool:
    """Return True if URL targets loopback, LAN, RFC6598 mesh, or container host."""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in ("localhost", "hakimi-memory") or host.endswith((".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip in _CGNAT_NET)
    except ValueError:
        return False


def build_http_opener(url: str) -> urllib.request.OpenerDirector:
    """Build urllib opener that never follows auth redirects and bypasses proxy on LAN/Mesh."""
    handlers: list[Any] = [_NoRedirectHandler()]
    if is_private_or_local_url(url):
        handlers.append(urllib.request.ProxyHandler({}))
    if url.lower().startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*handlers)


@dataclass(frozen=True)
class RouteResult:
    """Selected tier from 4-tier auto-routing."""

    tier: int
    name: str
    url: str
    latency_ms: float
    from_cache: bool = False
    checked_at: float = 0.0

    @property
    def is_online(self) -> bool:
        return self.tier in (1, 2, 3) and bool(self.url)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "name": self.name,
            "url": self.url,
            "latency_ms": round(self.latency_ms, 2),
            "from_cache": self.from_cache,
            "online": self.is_online,
            "checked_at": self.checked_at,
        }


class EndpointRouter:
    """Concurrent fast-probing 4-tier endpoint router with 60s persistent cache."""

    def __init__(self, config: ClientConfig) -> None:
        self.config = config
        self._cache_path: Path = config.cache_dir / "route_cache.json"

    def configured_online_tiers(self) -> list[tuple[int, str, str]]:
        tiers: list[tuple[int, str, str]] = []
        if self.config.lan_url:
            tiers.append((1, "lan", self.config.lan_url.rstrip("/")))
        if self.config.mesh_url:
            tiers.append((2, "mesh", self.config.mesh_url.rstrip("/")))
        if self.config.https_url:
            tiers.append((3, "https", self.config.https_url.rstrip("/")))
        return tiers

    def _read_cached_route(self, now: float | None = None) -> RouteResult | None:
        now_ts = time.time() if now is None else now
        try:
            raw = self._cache_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("endpoints_fingerprint") != self.config.endpoints_fingerprint():
            return None
        expires_at = data.get("expires_at")
        if not isinstance(expires_at, (int, float)) or now_ts >= float(expires_at):
            return None
        tier = data.get("tier")
        name = data.get("name")
        url = data.get("url", "")
        if not isinstance(tier, int) or tier not in (1, 2, 3, 4) or not isinstance(name, str):
            return None
        return RouteResult(
            tier=tier,
            name=name,
            url=str(url),
            latency_ms=float(data.get("latency_ms") or 0.0),
            from_cache=True,
            checked_at=float(data.get("checked_at") or now_ts),
        )

    def _write_cached_route(self, route: RouteResult) -> None:
        ttl = (
            self.config.route_cache_ttl_seconds
            if route.is_online
            else self.config.offline_cache_ttl_seconds
        )
        now_ts = route.checked_at or time.time()
        payload = {
            "version": 1,
            "endpoints_fingerprint": self.config.endpoints_fingerprint(),
            "tier": route.tier,
            "name": route.name,
            "url": route.url,
            "latency_ms": round(route.latency_ms, 2),
            "checked_at": now_ts,
            "expires_at": now_ts + ttl,
        }
        try:
            atomic_write_private(self._cache_path, json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def invalidate_cache(self) -> None:
        try:
            if self._cache_path.exists():
                self._cache_path.unlink()
        except OSError:
            pass

    def probe_single(
        self, tier: int, name: str, base_url: str, timeout_s: float
    ) -> RouteResult | None:
        """Probe one tier's unauthenticated GET /v1/healthz."""
        started = time.monotonic()
        url = base_url.rstrip("/") + "/v1/healthz"
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Accept": "application/json",
                "User-Agent": f"hakimi-memory-client/{CLIENT_VERSION}",
            },
        )
        try:
            opener = build_http_opener(url)
            with opener.open(req, timeout=max(0.03, timeout_s)) as resp:
                status = int(getattr(resp, "status", 200))
                if status != 200:
                    return None
                raw = resp.read(8192)
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, dict) or data.get("status") != "ok":
                return None
            elapsed_ms = (time.monotonic() - started) * 1000.0
            return RouteResult(
                tier=tier,
                name=name,
                url=base_url.rstrip("/"),
                latency_ms=elapsed_ms,
                from_cache=False,
                checked_at=time.time(),
            )
        except (urllib.error.URLError, OSError, ValueError, TimeoutError):
            return None

    def probe_all(self, *, deadline: float | None = None) -> list[dict[str, Any]]:
        """Probe all configured tiers in parallel and return full diagnostics."""
        tiers = self.configured_online_tiers()
        results: dict[str, dict[str, Any]] = {}
        threads: list[threading.Thread] = []
        lock = threading.Lock()

        def worker(tier: int, name: str, url: str, timeout_s: float) -> None:
            started = time.monotonic()
            hit = self.probe_single(tier, name, url, timeout_s)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            with lock:
                results[name] = {
                    "tier": tier,
                    "name": name,
                    "url": url,
                    "ok": hit is not None,
                    "latency_ms": round(hit.latency_ms if hit else elapsed_ms, 2),
                }

        for tier, name, url in tiers:
            t_ms = self.config.https_probe_timeout_ms if tier == 3 else self.config.probe_timeout_ms
            timeout_s = t_ms / 1000.0
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0.02:
                    break
                timeout_s = min(timeout_s, rem)
            th = threading.Thread(target=worker, args=(tier, name, url, timeout_s), daemon=True)
            th.start()
            threads.append(th)

        for th in threads:
            join_timeout = 0.05 if deadline is None else max(0.01, deadline - time.monotonic())
            if deadline is None:
                th.join(
                    timeout=max(self.config.https_probe_timeout_ms, self.config.probe_timeout_ms)
                    / 1000.0
                    + 0.15
                )
            else:
                th.join(timeout=join_timeout)

        ordered: list[dict[str, Any]] = []
        for tier, name, url in tiers:
            with lock:
                item = results.get(name)
            if item is None:
                item = {"tier": tier, "name": name, "url": url, "ok": False, "latency_ms": None}
            ordered.append(item)
        ordered.append(
            {
                "tier": 4,
                "name": "offline",
                "url": str(self.config.cache_dir),
                "ok": True,
                "latency_ms": 0.0,
            }
        )
        return ordered

    def select_route(
        self,
        *,
        force_probe: bool = False,
        deadline: float | None = None,
    ) -> RouteResult:
        """Select fastest reachable tier (1 -> 2 -> 3 -> 4) with 60s cache.

        Uses daemon threads + Condition so a fast Tier 1 hit returns immediately
        without blocking on slower tiers, and a hung DNS lookup never blows past
        the caller's deadline.
        """
        if not force_probe:
            cached = self._read_cached_route()
            if cached is not None:
                return cached

        tiers = self.configured_online_tiers()
        if not tiers:
            offline = RouteResult(
                tier=4, name="offline", url="", latency_ms=0.0, checked_at=time.time()
            )
            self._write_cached_route(offline)
            return offline

        cond = threading.Condition()
        outcomes: dict[int, RouteResult | None] = {}
        done_tiers: set[int] = set()
        tier_nums = [t[0] for t in tiers]

        def worker(tier: int, name: str, url: str, timeout_s: float) -> None:
            res = self.probe_single(tier, name, url, timeout_s)
            with cond:
                outcomes[tier] = res
                done_tiers.add(tier)
                cond.notify_all()

        now_mono = time.monotonic()
        max_probe_s = max(
            self.config.probe_timeout_ms / 1000.0,
            self.config.https_probe_timeout_ms / 1000.0,
        )
        hard_deadline = (
            min(deadline, now_mono + max_probe_s + 0.1)
            if deadline is not None
            else now_mono + max_probe_s + 0.1
        )

        for tier, name, url in tiers:
            tier_timeout = (
                self.config.https_probe_timeout_ms / 1000.0
                if tier == 3
                else self.config.probe_timeout_ms / 1000.0
            )
            rem = hard_deadline - time.monotonic()
            if rem <= 0.02:
                done_tiers.add(tier)
                outcomes[tier] = None
                continue
            th = threading.Thread(
                target=worker,
                args=(tier, name, url, min(tier_timeout, rem)),
                daemon=True,
            )
            th.start()

        # Priority-aware early exit: pick highest-priority tier once all higher tiers resolved.
        chosen: RouteResult | None = None
        fast_cutoff = now_mono + (self.config.probe_timeout_ms / 1000.0) + 0.03

        with cond:
            while True:
                # Walk tiers in priority order (1, 2, 3).
                resolved_all_higher = True
                for t in tier_nums:
                    if t in done_tiers:
                        if outcomes.get(t) is not None and resolved_all_higher:
                            chosen = outcomes[t]
                            break
                        continue
                    # Tier t is still running: wait if within its budget.
                    if t in (1, 2) and time.monotonic() < fast_cutoff:
                        resolved_all_higher = False
                        break
                    if t == 3 and time.monotonic() < hard_deadline:
                        resolved_all_higher = False
                        break
                if chosen is not None:
                    break
                if len(done_tiers) == len(tier_nums):
                    # All finished; take best online hit if any.
                    for t in tier_nums:
                        if outcomes.get(t) is not None:
                            chosen = outcomes[t]
                            break
                    break
                now_loop = time.monotonic()
                if now_loop >= hard_deadline:
                    for t in tier_nums:
                        if outcomes.get(t) is not None:
                            chosen = outcomes[t]
                            break
                    break
                # Wait until either fast_cutoff or hard_deadline.
                next_wake = fast_cutoff if now_loop < fast_cutoff else hard_deadline
                cond.wait(timeout=max(0.005, min(0.05, next_wake - now_loop)))

        if chosen is None:
            chosen = RouteResult(
                tier=4,
                name="offline",
                url="",
                latency_ms=0.0,
                from_cache=False,
                checked_at=time.time(),
            )
        self._write_cached_route(chosen)
        return chosen

    def failover_routes(
        self,
        *,
        exclude_names: set[str] | None = None,
        deadline: float | None = None,
    ) -> list[RouteResult]:
        """Return ordered candidate online routes starting with cached/selected tier."""
        excluded = set(exclude_names or ())
        routes: list[RouteResult] = []
        primary = self.select_route(deadline=deadline)
        if primary.is_online and primary.name not in excluded:
            routes.append(primary)
            excluded.add(primary.name)
        for tier, name, url in self.configured_online_tiers():
            if name in excluded:
                continue
            routes.append(
                RouteResult(
                    tier=tier,
                    name=name,
                    url=url,
                    latency_ms=0.0,
                    from_cache=False,
                    checked_at=time.time(),
                )
            )
        return routes

    def request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        deadline: float | None = None,
        extra_headers: dict[str, str] | None = None,
        allow_failover: bool = True,
    ) -> tuple[dict[str, Any], RouteResult]:
        """Execute authenticated JSON request with automatic tier failover."""
        token = self.config.resolve_token()
        if not token:
            raise HttpError("missing_token", status=401, code="missing_auth", retryable=False)

        req_timeout = (
            float(timeout_s) if timeout_s is not None else self.config.request_timeout_seconds
        )
        encoded_body = (
            json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        )

        qs = ""
        if query:
            filtered = {k: v for k, v in query.items() if v is not None and v != ""}
            if filtered:
                qs = "?" + urllib.parse.urlencode(filtered, doseq=True)

        candidates = self.failover_routes(deadline=deadline)
        if not candidates:
            raise HttpError("all_tiers_offline", status=0, code="offline", retryable=True)

        last_err: HttpError | None = None
        for idx, route in enumerate(candidates):
            if idx > 0 and not allow_failover:
                break
            effective_timeout = req_timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.03:
                    raise HttpError("deadline_exceeded", status=0, code="timeout", retryable=True)
                effective_timeout = min(effective_timeout, remaining)

            url = route.url.rstrip("/") + path + qs
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": f"hakimi-memory-client/{CLIENT_VERSION}",
            }
            if encoded_body is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            if extra_headers:
                headers.update(extra_headers)

            req = urllib.request.Request(
                url, data=encoded_body, method=method.upper(), headers=headers
            )
            started = time.monotonic()
            try:
                opener = build_http_opener(url)
                with opener.open(req, timeout=max(0.03, effective_timeout)) as resp:
                    status = int(getattr(resp, "status", 200))
                    raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise HttpError(
                        "response_too_large", status=502, code="oversized", retryable=False
                    )
                if not raw:
                    parsed: dict[str, Any] = {}
                else:
                    decoded = json.loads(raw.decode("utf-8"))
                    parsed = decoded if isinstance(decoded, dict) else {"data": decoded}
                elapsed_ms = (time.monotonic() - started) * 1000.0
                active_route = RouteResult(
                    tier=route.tier,
                    name=route.name,
                    url=route.url,
                    latency_ms=elapsed_ms,
                    from_cache=route.from_cache and idx == 0,
                    checked_at=time.time(),
                )
                if idx > 0 or not route.from_cache:
                    self._write_cached_route(active_route)
                if status >= 400:
                    raise HttpError(f"http_{status}", status=status, retryable=status >= 500)
                return parsed, active_route
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                err_code = ""
                err_msg = f"http_{status}"
                try:
                    err_raw = exc.read(16384)
                    err_obj = json.loads(err_raw.decode("utf-8", errors="replace"))
                    if isinstance(err_obj, dict) and isinstance(err_obj.get("error"), dict):
                        err_code = str(err_obj["error"].get("code") or "")
                        err_msg = str(err_obj["error"].get("message") or err_msg)
                except Exception:
                    pass
                retryable = status in (429, 500, 502, 503, 504)
                last_err = HttpError(err_msg, status=status, code=err_code, retryable=retryable)
                if not retryable:
                    # Auth/validation/403/404/405 are authoritative; do not fail over.
                    raise last_err from None
                self.invalidate_cache()
            except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
                last_err = HttpError(
                    type(exc).__name__,
                    status=0,
                    code="network_error",
                    retryable=True,
                )
                self.invalidate_cache()

        assert last_err is not None
        raise last_err
