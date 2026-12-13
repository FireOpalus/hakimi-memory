"""4-tier auto-routing HTTP transport for hakimi-memory.

Tier 1: LAN (e.g. http://192.168.50.116:12150) — 150ms fast probe, bypass proxy
Tier 2: P2P Mesh (Headscale WireGuard IP:12150) — 150ms fast probe, bypass proxy
Tier 3: KR HTTPS (https://memory.boiser-tech.cloud) — TLS 1.3 fallback
Tier 4: Offline (local SQLite hot cache + outbox)

Pure Python 3.9+ standard library only.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CLIENT_VERSION, ClientConfig, atomic_write_private

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_POOL_IDLE_TTL_SECONDS = 55.0
_POOL_MAX_PER_KEY = 4

_SSL_CONTEXT_LOCK = threading.Lock()
_SHARED_SSL_CONTEXT: ssl.SSLContext | None = None


def _get_ssl_context() -> ssl.SSLContext:
    """Return a shared verified SSLContext to avoid repeated CA bundle loads."""
    global _SHARED_SSL_CONTEXT
    ctx = _SHARED_SSL_CONTEXT
    if ctx is not None:
        return ctx
    with _SSL_CONTEXT_LOCK:
        if _SHARED_SSL_CONTEXT is None:
            _SHARED_SSL_CONTEXT = ssl.create_default_context()
        return _SHARED_SSL_CONTEXT


def _decompress_if_gzip(
    raw: bytes,
    content_encoding: str | None,
    *,
    max_bytes: int = _MAX_RESPONSE_BYTES,
) -> bytes:
    """Safely decompress gzip payloads while enforcing max_bytes."""
    if not raw or not content_encoding:
        return raw
    if "gzip" not in content_encoding.lower():
        return raw
    limit = max(1, int(max_bytes))
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decompressor.decompress(raw, limit + 1)
        if len(out) > limit or decompressor.unconsumed_tail:
            raise HttpError("response_too_large", status=502, code="oversized", retryable=False)
        tail = decompressor.flush(limit + 1 - len(out))
        out += tail
    except zlib.error as exc:
        raise HttpError("corrupt_gzip", status=502, code="bad_gzip", retryable=True) from exc
    if len(out) > limit:
        raise HttpError("response_too_large", status=502, code="oversized", retryable=False)
    if not decompressor.eof:
        raise HttpError("corrupt_gzip", status=502, code="bad_gzip", retryable=True)
    return out


def _enable_tcp_nodelay(conn: http.client.HTTPConnection) -> None:
    sock = getattr(conn, "sock", None)
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def _has_explicit_proxy_for(url: str) -> bool:
    """Return True if an explicit HTTP/HTTPS proxy applies to this URL."""
    if is_private_or_local_url(url):
        return False
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname or ""
    if not scheme or not host:
        return False
    if urllib.request.proxy_bypass(host):
        return False
    proxies = urllib.request.getproxies()
    return bool(proxies.get(scheme) or proxies.get("all"))


class _KeepAliveConnectionPool:
    """Thread-safe HTTP/HTTPS 1.1 Keep-Alive connection pool using only stdlib."""

    def __init__(
        self,
        *,
        idle_ttl: float = _POOL_IDLE_TTL_SECONDS,
        max_per_key: int = _POOL_MAX_PER_KEY,
    ) -> None:
        self._idle_ttl = idle_ttl
        self._max_per_key = max_per_key
        self._lock = threading.Lock()
        self._pool: dict[tuple[str, str, int], list[tuple[http.client.HTTPConnection, float]]] = {}

    def _checkout(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port)
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._pool.get(key)
            while bucket:
                conn, last_used = bucket.pop()
                if (now - last_used) <= self._idle_ttl and conn.sock is not None:
                    chosen = conn
                    break
                stale.append(conn)
            if bucket is not None and not bucket:
                self._pool.pop(key, None)
        for conn in stale:
            try:
                conn.close()
            except Exception:
                pass
        if chosen is not None:
            chosen.timeout = timeout
            try:
                if chosen.sock is not None:
                    chosen.sock.settimeout(timeout)
            except OSError:
                try:
                    chosen.close()
                except Exception:
                    pass
                chosen = None
        if chosen is not None:
            return chosen, True
        if scheme == "https":
            conn = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=_get_ssl_context()
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, False

    def _checkin(
        self,
        scheme: str,
        host: str,
        port: int,
        conn: http.client.HTTPConnection,
        *,
        will_close: bool,
    ) -> None:
        if will_close or getattr(conn, "sock", None) is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        key = (scheme, host, port)
        evicted: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._pool.setdefault(key, [])
            if len(bucket) >= self._max_per_key:
                evicted, _ = bucket.pop(0)
            bucket.append((conn, time.monotonic()))
        if evicted is not None:
            try:
                evicted.close()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._pool.values())
            self._pool.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                try:
                    conn.close()
                except Exception:
                    pass

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, bytes, dict[str, str]]:
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname
        if not host:
            raise ValueError("missing_host")
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")
        req_headers.setdefault("Accept-Encoding", "gzip")
        if body is not None:
            req_headers.setdefault("Content-Length", str(len(body)))

        for attempt in range(2):
            conn, reused = self._checkout(scheme, host, port, timeout)
            try:
                if not reused and conn.sock is None:
                    conn.connect()
                    _enable_tcp_nodelay(conn)
                conn.request(method, target, body=body, headers=req_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise HttpError(
                        "response_too_large", status=502, code="oversized", retryable=False
                    )
                self._checkin(scheme, host, port, conn, will_close=bool(resp.will_close))
                raw = _decompress_if_gzip(
                    raw, resp_headers.get("content-encoding"), max_bytes=max_bytes
                )
                return status, raw, resp_headers
            except HttpError:
                raise
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                ConnectionResetError,
                BrokenPipeError,
            ):
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
        raise OSError("keepalive_retry_exhausted")


_SHARED_POOL = _KeepAliveConnectionPool()


def _parse_error_payload(status: int, err_raw: bytes) -> tuple[str, str]:
    err_code = ""
    err_msg = f"http_{status}"
    try:
        err_obj = json.loads(err_raw[:16384].decode("utf-8", errors="replace"))
        if isinstance(err_obj, dict) and isinstance(err_obj.get("error"), dict):
            err_code = str(err_obj["error"].get("code") or "")
            err_msg = str(err_obj["error"].get("message") or err_msg)
    except Exception:
        pass
    return err_code, err_msg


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
        handlers.append(urllib.request.HTTPSHandler(context=_get_ssl_context()))
    return urllib.request.build_opener(*handlers)


def _perform_http_request(
    method: str,
    url: str,
    *,
    body: bytes | None,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
    pool: _KeepAliveConnectionPool = _SHARED_POOL,
) -> tuple[int, bytes, dict[str, str]]:
    """Execute HTTP request with Keep-Alive pool (or urllib fallback when proxy is set)."""
    effective_timeout = max(0.03, timeout)
    if not _has_explicit_proxy_for(url):
        return pool.request(
            method,
            url,
            body=body,
            headers=headers,
            timeout=effective_timeout,
            max_bytes=max_bytes,
        )

    req_headers = dict(headers)
    req_headers.setdefault("Accept-Encoding", "gzip")
    req = urllib.request.Request(url, data=body, method=method, headers=req_headers)
    opener = build_http_opener(url)
    try:
        with opener.open(req, timeout=effective_timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            raw = exc.read(min(max_bytes, 16384))
        except Exception:
            raw = b""
    if len(raw) > max_bytes:
        raise HttpError("response_too_large", status=502, code="oversized", retryable=False)
    raw = _decompress_if_gzip(raw, resp_headers.get("content-encoding"), max_bytes=max_bytes)
    return status, raw, resp_headers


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
        self._pool: _KeepAliveConnectionPool = _SHARED_POOL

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
        """Probe one tier's unauthenticated GET /v1/healthz (warms Keep-Alive pool on hit)."""
        started = time.monotonic()
        url = base_url.rstrip("/") + "/v1/healthz"
        headers = {
            "Accept": "application/json",
            "User-Agent": f"hakimi-memory-client/{CLIENT_VERSION}",
        }
        try:
            status, raw, _ = _perform_http_request(
                "GET",
                url,
                body=None,
                headers=headers,
                timeout=timeout_s,
                max_bytes=8192,
                pool=self._pool,
            )
            if status != 200:
                return None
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
        except (
            HttpError,
            http.client.HTTPException,
            urllib.error.URLError,
            OSError,
            ValueError,
            TimeoutError,
        ):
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

            started = time.monotonic()
            try:
                status, raw, _ = _perform_http_request(
                    method.upper(),
                    url,
                    body=encoded_body,
                    headers=headers,
                    timeout=effective_timeout,
                    max_bytes=_MAX_RESPONSE_BYTES,
                    pool=self._pool,
                )
                if status >= 300:
                    err_code, err_msg = _parse_error_payload(status, raw)
                    retryable = status in (429, 500, 502, 503, 504)
                    last_err = HttpError(err_msg, status=status, code=err_code, retryable=retryable)
                    if not retryable:
                        # Auth/validation/3xx/403/404/405 are authoritative; do not fail over.
                        raise last_err from None
                    self.invalidate_cache()
                    continue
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
                return parsed, active_route
            except HttpError as exc:
                last_err = exc
                if not exc.retryable:
                    raise
                self.invalidate_cache()
            except (
                http.client.HTTPException,
                urllib.error.URLError,
                OSError,
                TimeoutError,
                ValueError,
            ) as exc:
                last_err = HttpError(
                    type(exc).__name__,
                    status=0,
                    code="network_error",
                    retryable=True,
                )
                self.invalidate_cache()

        assert last_err is not None
        raise last_err
