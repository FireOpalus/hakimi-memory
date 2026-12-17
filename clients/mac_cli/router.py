"""4-tier auto-routing HTTP transport for hakimi-memory.

Tier 1: LAN (e.g. http://192.168.50.116:12150) — 150ms fast probe, bypass proxy
Tier 2: P2P Mesh (Headscale WireGuard IP:12150) — 150ms fast probe, bypass proxy
Tier 3: KR HTTPS (https://memory.boiser-tech.cloud) — TLS 1.3 fallback
Tier 4: Offline (local SQLite hot cache + outbox)

Pure Python 3.9+ standard library only.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CLIENT_VERSION, ClientConfig, atomic_write_private, ensure_private_dir

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RFC1918_192_168_NET = ipaddress.ip_network("192.168.0.0/16")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}\Z")
LAN_NEGATIVE_CACHE_TTL_SECONDS = 300.0
SSH_MIN_DEADLINE_SECONDS = 0.9
_SYSTEM_SYMLINK_PARENTS = frozenset({"/tmp", "/var", "/private/tmp", "/private/var"})

_LAN_NEG_CACHE_LOCK = threading.Lock()
_LAN_NEG_CACHE: dict[tuple[str, str], float] = {}

_SSH_RELAY_SCRIPT = (
    "import base64,json,sys,urllib.error,urllib.request\n"
    'p=json.loads(sys.stdin.buffer.read().decode("utf-8"))\n'
    'b=p.get("body_b64")\n'
    "d=base64.b64decode(b) if isinstance(b,str) and b else "
    '(p["body"].encode("utf-8") if isinstance(p.get("body"),str) else None)\n'
    'u=str(p.get("base_url") or "http://127.0.0.1:12150").rstrip("/")+str(p["path"])\n'
    'h=dict(p.get("headers") or {})\n'
    'r=urllib.request.Request(u,data=d,headers=h,method=str(p["method"]))\n'
    "o=urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    't=float(p.get("timeout") or 4.0)\n'
    'm=int(p.get("max_bytes") or 8388608)\n'
    "try:\n"
    " with o.open(r,timeout=t) as resp:\n"
    "  raw=resp.read(m+1)\n"
    '  st=int(getattr(resp,"status",200))\n'
    '  ce=str(resp.headers.get("Content-Encoding") or "")\n'
    "except urllib.error.HTTPError as e:\n"
    " st=int(e.code)\n"
    " raw=e.read(min(m,16384))\n"
    ' ce=str(e.headers.get("Content-Encoding") or "") if e.headers else ""\n'
    'out={"status":st,"content_encoding":ce,"oversized":len(raw)>m,'
    '"body_b64":base64.b64encode(raw[:m]).decode("ascii")}\n'
    'sys.stdout.buffer.write(json.dumps(out).encode("utf-8"))\n'
)


def resolve_writable_ramdisk_dir(ramdisk_dir: Path | None) -> Path | None:
    """Return initialized 0700 RamDisk directory if mounted and writable, else None."""
    if ramdisk_dir is None:
        return None
    try:
        candidate = Path(ramdisk_dir).expanduser()
        if candidate.is_symlink():
            return None
        parent = candidate.parent
        if str(parent) not in _SYSTEM_SYMLINK_PARENTS and parent.is_symlink():
            return None
        # Never create a fake .ramdisk_mnt folder on SSD if the RAM disk is unmounted.
        for anc in (candidate, *candidate.parents):
            if anc.name == ".ramdisk_mnt":
                if not anc.exists() or not anc.is_dir() or anc.is_symlink():
                    return None
                break
        ensure_private_dir(candidate)
        if not os.access(str(candidate), os.W_OK):
            return None
        return candidate
    except OSError:
        return None


def detect_udp_route_local_ip(host: str, port: int) -> str:
    """Determine local outbound interface IPv4 via zero-packet UDP connect (<0.1ms)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, max(1, int(port))))
            return str(sock.getsockname()[0] or "").strip()
    except OSError:
        return ""


def _read_persisted_lan_neg(
    neg_cache_path: Path | None, now_ts: float
) -> dict[tuple[str, str], float]:
    if neg_cache_path is None or not neg_cache_path.is_file():
        return {}
    try:
        raw = json.loads(neg_cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return {}
    loaded: dict[tuple[str, str], float] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip().rstrip("/")
        lip = str(item.get("local_ip") or "").strip()
        exp = item.get("expires_at")
        if u and lip and isinstance(exp, (int, float)) and float(exp) > now_ts:
            loaded[(u, lip)] = float(exp)
    return loaded


def _persist_lan_neg(
    neg_cache_path: Path | None, snapshot: dict[tuple[str, str], float], now_ts: float
) -> None:
    if neg_cache_path is None:
        return
    active = [
        {"url": u, "local_ip": lip, "expires_at": round(exp, 3)}
        for (u, lip), exp in sorted(snapshot.items(), key=lambda kv: kv[1], reverse=True)
        if exp > now_ts
    ][:16]
    try:
        atomic_write_private(
            neg_cache_path,
            json.dumps({"version": 1, "entries": active}, ensure_ascii=False) + "\n",
        )
    except OSError:
        pass


def check_lan_fast_skip(
    base_url: str,
    *,
    neg_cache_path: Path | None = None,
    now: float | None = None,
) -> tuple[bool, str, str]:
    """Return (should_skip, reason, local_ip) for RFC1918 LAN endpoints.

    Preserves 127.0.0.0/8 loopback servers in tests while skipping unreachable
    cross-/24 192.168.x.x LAN probes in <0.1ms and negative-caching failed
    private LAN probes for 300s keyed by local_ip.
    """
    if os.environ.get("HAKIMI_FORCE_LAN_PROBE", "").strip() == "1":
        return False, "", ""
    clean_url = base_url.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(clean_url)
        host = (parsed.hostname or "").strip()
        scheme = (parsed.scheme or "http").lower()
        port = parsed.port or (443 if scheme == "https" else 80)
        target_ip = ipaddress.ip_address(host)
    except ValueError:
        return False, "", ""

    if not isinstance(target_ip, ipaddress.IPv4Address) or target_ip.is_loopback:
        return False, "", ""
    if not target_ip.is_private:
        return False, "", ""

    local_ip_str = detect_udp_route_local_ip(str(target_ip), port)
    local_ip: ipaddress.IPv4Address | None = None
    if local_ip_str:
        try:
            cand = ipaddress.ip_address(local_ip_str)
            if isinstance(cand, ipaddress.IPv4Address):
                local_ip = cand
        except ValueError:
            local_ip = None

    if (
        target_ip in _RFC1918_192_168_NET
        and local_ip is not None
        and local_ip in _RFC1918_192_168_NET
        and target_ip.packed[:3] != local_ip.packed[:3]
    ):
        return True, "subnet_mismatch", local_ip_str

    if local_ip_str:
        now_ts = time.time() if now is None else float(now)
        key = (clean_url, local_ip_str)
        with _LAN_NEG_CACHE_LOCK:
            exp = _LAN_NEG_CACHE.get(key, 0.0)
            if exp <= now_ts and neg_cache_path is not None:
                loaded = _read_persisted_lan_neg(neg_cache_path, now_ts)
                _LAN_NEG_CACHE.update(loaded)
                exp = _LAN_NEG_CACHE.get(key, 0.0)
            if exp > now_ts:
                return True, "lan_negative_cache", local_ip_str
            _LAN_NEG_CACHE.pop(key, None)

    return False, "", local_ip_str


def record_lan_probe_failure(
    base_url: str,
    local_ip: str,
    *,
    neg_cache_path: Path | None = None,
    ttl_s: float = LAN_NEGATIVE_CACHE_TTL_SECONDS,
    now: float | None = None,
) -> None:
    """Negative-cache a failed private non-loopback LAN probe for 300s keyed by local_ip."""
    if not local_ip or os.environ.get("HAKIMI_FORCE_LAN_PROBE", "").strip() == "1":
        return
    clean_url = base_url.strip().rstrip("/")
    try:
        host = (urllib.parse.urlsplit(clean_url).hostname or "").strip()
        target_ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if (
        not isinstance(target_ip, ipaddress.IPv4Address)
        or target_ip.is_loopback
        or not target_ip.is_private
    ):
        return
    now_ts = time.time() if now is None else float(now)
    with _LAN_NEG_CACHE_LOCK:
        if neg_cache_path is not None:
            _LAN_NEG_CACHE.update(_read_persisted_lan_neg(neg_cache_path, now_ts))
        _LAN_NEG_CACHE[(clean_url, local_ip)] = now_ts + max(1.0, float(ttl_s))
        stale_keys = [k for k, v in _LAN_NEG_CACHE.items() if v <= now_ts]
        for k in stale_keys:
            _LAN_NEG_CACHE.pop(k, None)
        snapshot = dict(_LAN_NEG_CACHE)
    _persist_lan_neg(neg_cache_path, snapshot, now_ts)


def clear_lan_probe_failure(
    base_url: str,
    local_ip: str,
    *,
    neg_cache_path: Path | None = None,
) -> None:
    if not local_ip:
        return
    clean_url = base_url.strip().rstrip("/")
    now_ts = time.time()
    with _LAN_NEG_CACHE_LOCK:
        if (clean_url, local_ip) not in _LAN_NEG_CACHE:
            return
        _LAN_NEG_CACHE.pop((clean_url, local_ip), None)
        snapshot = dict(_LAN_NEG_CACHE)
    _persist_lan_neg(neg_cache_path, snapshot, now_ts)


def clear_lan_negative_cache(neg_cache_path: Path | None = None) -> None:
    """Clear all in-memory (and optional persisted) LAN negative cache entries."""
    with _LAN_NEG_CACHE_LOCK:
        _LAN_NEG_CACHE.clear()
    if neg_cache_path is not None:
        try:
            if neg_cache_path.exists():
                neg_cache_path.unlink()
        except OSError:
            pass


def validate_ssh_remote_host(ssh_host: str) -> str:
    """Validate SSH host alias/user@host, rejecting option injection (leading '-')."""
    clean = str(ssh_host or "").strip()
    if not clean or not _SSH_HOST_RE.fullmatch(clean):
        return ""
    return clean


def execute_ssh_http_relay(
    ssh_host: str,
    method: str,
    path_with_query: str,
    *,
    headers: dict[str, str],
    body: bytes | None,
    timeout_s: float,
    max_bytes: int = 8 * 1024 * 1024,
    remote_base_url: str = "http://127.0.0.1:12150",
) -> tuple[int, bytes, str]:
    """Execute HTTP request on remote host loopback via SSH, passing headers/token ONLY on stdin."""
    clean_host = validate_ssh_remote_host(ssh_host)
    if not clean_host:
        raise HttpError("invalid_ssh_host", status=0, code="ssh_invalid_host", retryable=False)

    relay_headers = {
        k: v for k, v in headers.items() if k.lower() not in ("accept-encoding", "connection")
    }
    remote_timeout = max(0.3, min(float(timeout_s) - 0.15, float(timeout_s)))
    stdin_obj: dict[str, Any] = {
        "base_url": remote_base_url,
        "method": method.upper(),
        "path": path_with_query,
        "headers": relay_headers,
        "timeout": round(remote_timeout, 3),
        "max_bytes": int(max_bytes),
    }
    if body is not None:
        stdin_obj["body_b64"] = base64.b64encode(body).decode("ascii")

    stdin_bytes = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8")
    cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=3",
        clean_host,
        f"python3 -c '{_SSH_RELAY_SCRIPT}'",
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=max(0.5, float(timeout_s)),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HttpError("ssh_relay_timeout", status=0, code="timeout", retryable=True) from exc
    except OSError as exc:
        raise HttpError(type(exc).__name__, status=0, code="ssh_error", retryable=True) from exc

    if proc.returncode != 0:
        raise HttpError(
            f"ssh_exit_{proc.returncode}",
            status=0,
            code="ssh_error",
            retryable=True,
        )

    try:
        envelope = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise HttpError(
            "ssh_bad_json", status=502, code="ssh_bad_response", retryable=True
        ) from exc

    if not isinstance(envelope, dict) or not isinstance(envelope.get("status"), int):
        raise HttpError("ssh_bad_envelope", status=502, code="ssh_bad_response", retryable=True)

    if envelope.get("oversized"):
        raise HttpError("response_too_large", status=502, code="oversized", retryable=False)

    status = int(envelope["status"])
    content_encoding = str(envelope.get("content_encoding") or "")
    if isinstance(envelope.get("body_b64"), str):
        try:
            raw = base64.b64decode(envelope["body_b64"])
        except ValueError as exc:
            raise HttpError(
                "ssh_bad_b64", status=502, code="ssh_bad_response", retryable=True
            ) from exc
    elif isinstance(envelope.get("body"), str):
        raw = envelope["body"].encode("utf-8")
    elif isinstance(envelope.get("body"), dict):
        raw = json.dumps(envelope["body"], ensure_ascii=False).encode("utf-8")
    else:
        raw = b""

    if len(raw) > max_bytes:
        raise HttpError("response_too_large", status=502, code="oversized", retryable=False)
    raw = _decompress_if_gzip(raw, content_encoding, max_bytes=max_bytes)
    return status, raw, content_encoding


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
    """Concurrent fast-probing 4-tier endpoint router with persistent/RamDisk cache."""

    def __init__(self, config: ClientConfig) -> None:
        self.config = config
        self._ramdisk_dir: Path | None = resolve_writable_ramdisk_dir(config.ramdisk_dir)
        cache_base = self._ramdisk_dir if self._ramdisk_dir is not None else config.cache_dir
        self._cache_path: Path = cache_base / "route_cache.json"
        self._lan_neg_cache_path: Path = cache_base / "lan_neg_cache.json"
        self._pool: _KeepAliveConnectionPool = _SHARED_POOL

    @property
    def route_cache_path(self) -> Path:
        return self._cache_path

    def _ssh_relay_host(self) -> str:
        return validate_ssh_remote_host(self.config.ssh_remote_host)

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
        if tier == 1 and url:
            skip, _, _ = check_lan_fast_skip(
                str(url), neg_cache_path=self._lan_neg_cache_path, now=now_ts
            )
            if skip:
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
        local_ip = ""
        if tier == 1 or name == "lan":
            skip, _reason, local_ip = check_lan_fast_skip(
                base_url, neg_cache_path=self._lan_neg_cache_path
            )
            if skip:
                return None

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
                if (tier == 1 or name == "lan") and local_ip:
                    record_lan_probe_failure(
                        base_url, local_ip, neg_cache_path=self._lan_neg_cache_path
                    )
                return None
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, dict) or data.get("status") != "ok":
                if (tier == 1 or name == "lan") and local_ip:
                    record_lan_probe_failure(
                        base_url, local_ip, neg_cache_path=self._lan_neg_cache_path
                    )
                return None
            if (tier == 1 or name == "lan") and local_ip:
                clear_lan_probe_failure(base_url, local_ip, neg_cache_path=self._lan_neg_cache_path)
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
            if (tier == 1 or name == "lan") and local_ip:
                record_lan_probe_failure(
                    base_url, local_ip, neg_cache_path=self._lan_neg_cache_path
                )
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
            if tier == 1 and check_lan_fast_skip(url, neg_cache_path=self._lan_neg_cache_path)[0]:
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

        ssh_host = self._ssh_relay_host()
        candidates = self.failover_routes(deadline=deadline)
        if not candidates and not ssh_host:
            raise HttpError("all_tiers_offline", status=0, code="offline", retryable=True)

        base_headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": f"hakimi-memory-client/{CLIENT_VERSION}",
        }
        if encoded_body is not None:
            base_headers["Content-Type"] = "application/json; charset=utf-8"
        if extra_headers:
            base_headers.update(extra_headers)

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
            headers = dict(base_headers)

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

        # Tier 3.5: SSH Relay fallback against remote host loopback (e.g. DX4600-remote).
        if ssh_host and (allow_failover or not candidates):
            can_try_ssh = True
            ssh_timeout = max(req_timeout, 4.0)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < SSH_MIN_DEADLINE_SECONDS:
                    can_try_ssh = False
                else:
                    ssh_timeout = min(max(req_timeout, 3.5), remaining)
            if can_try_ssh:
                started = time.monotonic()
                try:
                    status, raw, _ = execute_ssh_http_relay(
                        ssh_host,
                        method.upper(),
                        path + qs,
                        headers=base_headers,
                        body=encoded_body,
                        timeout_s=ssh_timeout,
                        max_bytes=_MAX_RESPONSE_BYTES,
                    )
                    if status >= 300:
                        err_code, err_msg = _parse_error_payload(status, raw)
                        retryable = status in (429, 500, 502, 503, 504)
                        raise HttpError(err_msg, status=status, code=err_code, retryable=retryable)
                    if not raw:
                        parsed_ssh: dict[str, Any] = {}
                    else:
                        decoded_ssh = json.loads(raw.decode("utf-8"))
                        parsed_ssh = (
                            decoded_ssh if isinstance(decoded_ssh, dict) else {"data": decoded_ssh}
                        )
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    ssh_route = RouteResult(
                        tier=3,
                        name="ssh_remote",
                        url=f"ssh://{ssh_host}",
                        latency_ms=elapsed_ms,
                        from_cache=False,
                        checked_at=time.time(),
                    )
                    return parsed_ssh, ssh_route
                except HttpError as exc:
                    last_err = exc
                    if not exc.retryable:
                        raise
                except ValueError as exc:
                    last_err = HttpError(
                        type(exc).__name__,
                        status=0,
                        code="ssh_bad_response",
                        retryable=True,
                    )
            elif last_err is None:
                last_err = HttpError("deadline_exceeded", status=0, code="timeout", retryable=True)

        assert last_err is not None
        raise last_err
