"""Fault-injection test suite for clients/mac_cli (router.py, client.py, local_store.py).

Uses lightweight local ephemeral-port servers (127.0.0.1:0) and raw TCP sockets
for fast, deterministic fault injection on MacBook Air.

Runs cleanly on both Python 3.12 (`uv run pytest clients/tests`) and
macOS system Python 3.9 (`python3.9 -m unittest`).
"""

from __future__ import annotations

import gzip
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CLIENTS_ROOT = Path(__file__).resolve().parents[1]
if str(CLIENTS_ROOT) not in sys.path:
    sys.path.insert(0, str(CLIENTS_ROOT))

from mac_cli.client import HakimiMemoryClient  # noqa: E402
from mac_cli.config import ClientConfig  # noqa: E402
from mac_cli.router import (  # noqa: E402
    _MAX_RESPONSE_BYTES,
    _SHARED_POOL,
    EndpointRouter,
    HttpError,
    _KeepAliveConnectionPool,
)


def _unused_local_port() -> int:
    """Allocate and immediately release an ephemeral localhost TCP port (guaranteed refused)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FaultHTTPServer:
    """Configurable HTTP/1.1 fault-injection server bound to 127.0.0.1:0."""

    def __init__(
        self,
        *,
        token: str = "tok-fault-secret",
        healthz_status: int = 200,
        healthz_delay: float = 0.0,
        api_status: int = 200,
        api_error_code: str = "",
        api_delay: float = 0.0,
        gzip_response: bool = False,
        raw_override: tuple[int, dict[str, str], bytes] | None = None,
        redirect_to: str = "",
        reject_user_substring: str = "",
        fail_first_n_api: int = 0,
        fail_status: int = 503,
    ) -> None:
        self.token = token
        self.healthz_status = healthz_status
        self.healthz_delay = healthz_delay
        self.api_status = api_status
        self.api_error_code = api_error_code
        self.api_delay = api_delay
        self.gzip_response = gzip_response
        self.raw_override = raw_override
        self.redirect_to = redirect_to
        self.reject_user_substring = reject_user_substring
        self.fail_first_n_api = fail_first_n_api
        self.fail_status = fail_status

        self.lock = threading.Lock()
        self.api_hits = 0
        self.healthz_hits = 0
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.connection_seqs: list[int] = []
        self._conn_counter = 0
        self.ingested_events: list[dict[str, Any]] = []
        self.seen_dedupe_keys: dict[str, str] = {}

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _make_handler(self):  # noqa: ANN202
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                with parent.lock:
                    parent._conn_counter += 1
                    self._conn_seq = parent._conn_counter

            def log_message(self, format, *args):  # noqa: A002, ANN001, ANN201
                return

            def _send_payload(
                self,
                status: int,
                body: bytes,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                headers = {"Content-Type": "application/json; charset=utf-8"}
                payload = body
                if parent.gzip_response and status < 300:
                    payload = gzip.compress(body)
                    headers["Content-Encoding"] = "gzip"
                if extra_headers:
                    headers.update(extra_headers)
                headers["Content-Length"] = str(len(payload))
                try:
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def _send_json(self, status: int, obj: Any) -> None:
                self._send_payload(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(length) if length > 0 else b""

            def _handle_request(self, method: str) -> None:
                parts = urlsplit(self.path)
                path = parts.path
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                body_bytes = self._read_body() if method in ("POST", "PUT", "PATCH") else b""

                with parent.lock:
                    parent.requests.append((method, path, hdrs))
                    parent.connection_seqs.append(self._conn_seq)

                if path == "/v1/healthz":
                    if parent.healthz_delay > 0:
                        time.sleep(parent.healthz_delay)
                    with parent.lock:
                        parent.healthz_hits += 1
                    if parent.healthz_status != 200:
                        self._send_json(
                            parent.healthz_status,
                            {"error": {"code": "unhealthy", "message": "healthz_fail"}},
                        )
                        return
                    self._send_json(200, {"status": "ok", "version": "1.0.0"})
                    return

                if parent.api_delay > 0:
                    time.sleep(parent.api_delay)

                with parent.lock:
                    parent.api_hits += 1
                    hit_num = parent.api_hits

                if parent.redirect_to:
                    self._send_payload(
                        302,
                        b"",
                        extra_headers={"Location": parent.redirect_to},
                    )
                    return

                if parent.raw_override is not None:
                    code, extra_hdrs, raw_bytes = parent.raw_override
                    hdr_copy = dict(extra_hdrs)
                    hdr_copy.setdefault("Content-Length", str(len(raw_bytes)))
                    try:
                        self.send_response(code)
                        for k, v in hdr_copy.items():
                            self.send_header(k, v)
                        self.end_headers()
                        self.wfile.write(raw_bytes)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    return

                if parent.fail_first_n_api > 0 and hit_num <= parent.fail_first_n_api:
                    self._send_json(
                        parent.fail_status,
                        {"error": {"code": "transient_fault", "message": "injected failure"}},
                    )
                    return

                if parent.api_status != 200:
                    code = parent.api_error_code or f"err_{parent.api_status}"
                    self._send_json(
                        parent.api_status,
                        {"error": {"code": code, "message": f"status_{parent.api_status}"}},
                    )
                    return

                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {parent.token}":
                    self._send_json(
                        401,
                        {"error": {"code": "invalid_token", "message": "Unauthorized"}},
                    )
                    return

                if path == "/v1/status":
                    self._send_json(200, {"status": "ok", "cursor": len(parent.ingested_events)})
                    return

                if path == "/v1/session-context":
                    self._send_json(
                        200,
                        {
                            "storage": "hakimi-memory",
                            "cursor": len(parent.ingested_events),
                            "notebook": "常青小本本内容",
                            "recent": list(parent.ingested_events[-10:]),
                            "total_active": len(parent.ingested_events),
                        },
                    )
                    return

                if path == "/v1/events" and method == "POST":
                    ev = json.loads(body_bytes.decode("utf-8"))
                    u_txt = str((ev.get("dialogue") or {}).get("user") or "")
                    if parent.reject_user_substring and parent.reject_user_substring in u_txt:
                        self._send_json(
                            422,
                            {"error": {"code": "validation_error", "message": "bad payload"}},
                        )
                        return
                    res = parent._record_event(ev)
                    self._send_json(200, res)
                    return

                if path == "/v1/events/batch" and method == "POST":
                    data = json.loads(body_bytes.decode("utf-8"))
                    evs = list(data.get("events") or [])
                    if parent.reject_user_substring:
                        for ev in evs:
                            u_txt = str((ev.get("dialogue") or {}).get("user") or "")
                            if parent.reject_user_substring in u_txt:
                                self._send_json(
                                    422,
                                    {
                                        "error": {
                                            "code": "validation_error",
                                            "message": "batch contains invalid item",
                                        }
                                    },
                                )
                                return
                    results = [parent._record_event(ev) for ev in evs]
                    self._send_json(200, {"results": results})
                    return

                self._send_json(404, {"error": {"code": "not_found", "message": "unknown path"}})

            def do_GET(self) -> None:  # noqa: N802
                self._handle_request("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle_request("POST")

        return Handler

    def _record_event(self, ev: dict[str, Any]) -> dict[str, Any]:
        dkey = str(ev["dedupe_key"])
        with self.lock:
            if dkey in self.seen_dedupe_keys:
                return {
                    "recorded": False,
                    "duplicate": True,
                    "id": self.seen_dedupe_keys[dkey],
                    "dedupe_key": dkey,
                }
            ev_id = str(ev.get("id") or f"mem_{len(self.ingested_events) + 1}")
            self.seen_dedupe_keys[dkey] = ev_id
            self.ingested_events.append(ev)
            return {
                "recorded": True,
                "duplicate": False,
                "id": ev_id,
                "dedupe_key": dkey,
            }


class _RawDropAfterFirstKeepAliveServer:
    """Raw TCP HTTP/1.1 server that promises keep-alive, then drops the socket cleanly.

    Connection #1 serves one 200 JSON response with `Connection: keep-alive` and
    immediately closes the socket (sending TCP FIN / EOF).
    Connection #2+ serves 200 JSON responses normally.
    """

    def __init__(self, *, mode: str = "eof") -> None:
        self.mode = mode  # "eof" (FIN) or "rst" (SO_LINGER hard reset)
        self.accept_count = 0
        self.request_count = 0
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self.port = int(self.sock.getsockname()[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:  # noqa: UP041
                continue
            except OSError:
                break
            with self._lock:
                self.accept_count += 1
                conn_no = self.accept_count
            th = threading.Thread(target=self._handle_conn, args=(conn, conn_no), daemon=True)
            th.start()

    def _handle_conn(self, conn: socket.socket, conn_no: int) -> None:
        conn.settimeout(1.0)
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            with self._lock:
                self.request_count += 1
                req_no = self.request_count
            body = json.dumps({"ok": True, "conn": conn_no, "req": req_no}).encode("utf-8")
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Connection: keep-alive\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            conn.sendall(resp)
            if conn_no == 1 and self.mode == "rst":
                import struct

                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            # Close right after serving req #1 so client holds a dead socket in its pool!
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=1.0)


class _SilentTarpitServer:
    """TCP server that accepts connections and never sends a byte (forces read timeout)."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self.port = int(self.sock.getsockname()[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
                self._conns.append(conn)
            except socket.timeout:  # noqa: UP041
                continue
            except OSError:
                break

    def close(self) -> None:
        self._stop.set()
        for c in self._conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=1.0)


class FaultInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hakimi-fault-")
        self.cache_dir = Path(self._tmp.name)
        self._servers: list[Any] = []
        _SHARED_POOL.close_all()

    def tearDown(self) -> None:
        _SHARED_POOL.close_all()
        for srv in reversed(self._servers):
            srv.close()
        self._tmp.cleanup()

    def _track(self, srv: Any) -> Any:
        self._servers.append(srv)
        return srv

    def _make_config(
        self,
        *,
        lan_url: str = "",
        mesh_url: str = "",
        https_url: str = "",
        token: str = "tok-fault-secret",
        probe_timeout_ms: int = 120,
        https_probe_timeout_ms: int = 400,
        request_timeout_seconds: float = 1.0,
        session_start_timeout_seconds: float = 0.5,
    ) -> ClientConfig:
        return ClientConfig(
            mode="unified",
            client_name="antigravity_mac",
            lan_url=lan_url,
            mesh_url=mesh_url,
            https_url=https_url,
            token=token,
            token_env="HAKIMI_NONEXISTENT_TEST_TOKEN_ENV",
            cache_dir=self.cache_dir,
            probe_timeout_ms=probe_timeout_ms,
            https_probe_timeout_ms=https_probe_timeout_ms,
            request_timeout_seconds=request_timeout_seconds,
            session_start_timeout_seconds=session_start_timeout_seconds,
        )

    # ------------------------------------------------------------------
    # 1. 4-Tier Failover Chain & Route Cache Update
    # ------------------------------------------------------------------
    def test_4tier_failover_lan_refused_mesh_503_https_200_updates_cache(self) -> None:
        dead_lan_url = f"http://127.0.0.1:{_unused_local_port()}"
        # Mesh passes healthz initially (so router tries mesh first), then returns 503 on API!
        mesh_srv = self._track(_FaultHTTPServer(healthz_status=200, api_status=503))
        https_srv = self._track(_FaultHTTPServer(healthz_status=200, api_status=200))

        cfg = self._make_config(
            lan_url=dead_lan_url,
            mesh_url=mesh_srv.url,
            https_url=https_srv.url,
        )
        router = EndpointRouter(cfg)

        data, route = router.request_json("GET", "/v1/status")
        self.assertEqual(data["status"], "ok")
        self.assertEqual(route.tier, 3)
        self.assertEqual(route.name, "https")
        self.assertGreaterEqual(mesh_srv.api_hits, 1)
        self.assertEqual(https_srv.api_hits, 1)

        # Route cache must now persist Tier 3 (https) so the next request hits https directly.
        cache_file = self.cache_dir / "route_cache.json"
        self.assertTrue(cache_file.is_file())
        cached_json = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(cached_json["tier"], 3)
        self.assertEqual(cached_json["name"], "https")
        self.assertEqual(cached_json["url"], https_srv.url)

        prev_mesh_hits = mesh_srv.api_hits
        data2, route2 = router.request_json("GET", "/v1/status")
        self.assertEqual(data2["status"], "ok")
        self.assertEqual(route2.tier, 3)
        self.assertTrue(route2.from_cache)
        self.assertEqual(mesh_srv.api_hits, prev_mesh_hits)

    def test_4tier_failover_lan_tarpit_timeout_falls_through_to_https(self) -> None:
        tarpit = self._track(_SilentTarpitServer())
        mesh_503 = self._track(_FaultHTTPServer(healthz_status=503, api_status=503))
        https_ok = self._track(_FaultHTTPServer(healthz_status=200, api_status=200))

        cfg = self._make_config(
            lan_url=tarpit.url,
            mesh_url=mesh_503.url,
            https_url=https_ok.url,
            probe_timeout_ms=80,
            https_probe_timeout_ms=400,
        )
        router = EndpointRouter(cfg)
        t0 = time.monotonic()
        data, route = router.request_json("GET", "/v1/status")
        elapsed = time.monotonic() - t0

        self.assertEqual(data["status"], "ok")
        self.assertEqual(route.tier, 3)
        self.assertEqual(route.name, "https")
        self.assertLess(elapsed, 1.5)

    # ------------------------------------------------------------------
    # 2. Keep-Alive Connection Pool Reuse, Stale EOF/RST Recovery & Eviction
    # ------------------------------------------------------------------
    def test_keepalive_pool_reuses_socket_and_recovers_from_eof_drop(self) -> None:
        # Part A: Verify genuine HTTP/1.1 Keep-Alive socket reuse on healthy server
        healthy = self._track(_FaultHTTPServer())
        cfg_ok = self._make_config(lan_url=healthy.url)
        router_ok = EndpointRouter(cfg_ok)
        router_ok.request_json("GET", "/v1/status")
        router_ok.request_json("GET", "/v1/status")
        self.assertGreaterEqual(len(healthy.connection_seqs), 2)
        # Last two API calls should reuse the exact same underlying TCP connection.
        self.assertEqual(healthy.connection_seqs[-1], healthy.connection_seqs[-2])

        # Part B: Server closes keep-alive socket after 1st request (clean EOF) -> transparent retry
        drop_eof = self._track(_RawDropAfterFirstKeepAliveServer(mode="eof"))
        pool = _KeepAliveConnectionPool()
        try:
            status1, raw1, _ = pool.request(
                "GET",
                f"{drop_eof.url}/v1/status",
                body=None,
                headers={"Accept": "application/json"},
                timeout=1.0,
                max_bytes=65536,
            )
            self.assertEqual(status1, 200)
            self.assertEqual(json.loads(raw1)["conn"], 1)
            # Wait briefly so server FIN arrives in OS socket buffer while conn sits in pool
            time.sleep(0.03)

            status2, raw2, _ = pool.request(
                "GET",
                f"{drop_eof.url}/v1/status",
                body=None,
                headers={"Accept": "application/json"},
                timeout=1.0,
                max_bytes=65536,
            )
            self.assertEqual(status2, 200)
            self.assertEqual(json.loads(raw2)["conn"], 2)
            self.assertEqual(drop_eof.accept_count, 2)
        finally:
            pool.close_all()

    def test_keepalive_pool_recovers_from_tcp_reset(self) -> None:
        drop_rst = self._track(_RawDropAfterFirstKeepAliveServer(mode="rst"))
        pool = _KeepAliveConnectionPool()
        try:
            st1, raw1, _ = pool.request(
                "GET",
                f"{drop_rst.url}/v1/status",
                body=None,
                headers={"Accept": "application/json"},
                timeout=1.0,
                max_bytes=65536,
            )
            self.assertEqual(st1, 200)
            self.assertEqual(json.loads(raw1)["conn"], 1)
            time.sleep(0.03)

            st2, raw2, _ = pool.request(
                "GET",
                f"{drop_rst.url}/v1/status",
                body=None,
                headers={"Accept": "application/json"},
                timeout=1.0,
                max_bytes=65536,
            )
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(raw2)["conn"], 2)
        finally:
            pool.close_all()

    def test_keepalive_pool_idle_ttl_and_max_per_key_eviction(self) -> None:
        srv = self._track(_FaultHTTPServer())
        pool = _KeepAliveConnectionPool(idle_ttl=0.05, max_per_key=1)
        try:
            st1, _, _ = pool.request(
                "GET",
                f"{srv.url}/v1/healthz",
                body=None,
                headers={},
                timeout=1.0,
                max_bytes=8192,
            )
            self.assertEqual(st1, 200)
            first_conn_seq = srv.connection_seqs[-1]
            # Wait past idle_ttl so pool discards stale connection and dials a fresh one
            time.sleep(0.08)
            st2, _, _ = pool.request(
                "GET",
                f"{srv.url}/v1/healthz",
                body=None,
                headers={},
                timeout=1.0,
                max_bytes=8192,
            )
            self.assertEqual(st2, 200)
            self.assertGreater(srv.connection_seqs[-1], first_conn_seq)

            # Exercise max_per_key=1 eviction with two concurrent checkouts
            c1, _ = pool._checkout("http", "127.0.0.1", srv.port, 1.0)
            if c1.sock is None:
                c1.connect()
            c2, _ = pool._checkout("http", "127.0.0.1", srv.port, 1.0)
            if c2.sock is None:
                c2.connect()
            pool._checkin("http", "127.0.0.1", srv.port, c1, will_close=False)
            pool._checkin("http", "127.0.0.1", srv.port, c2, will_close=False)
            bucket = pool._pool.get(("http", "127.0.0.1", srv.port), [])
            self.assertEqual(len(bucket), 1)
            self.assertIsNone(c1.sock)  # Evicted connection was cleanly closed
        finally:
            pool.close_all()

    # ------------------------------------------------------------------
    # 3. Authoritative Non-Retryable vs Retryable HTTP Status Failover
    # ------------------------------------------------------------------
    def test_authoritative_non_retryable_statuses_stop_immediately_without_failover(self) -> None:
        for status_code in (401, 403, 422):
            with self.subTest(status=status_code):
                _SHARED_POOL.close_all()
                lan_srv = self._track(
                    _FaultHTTPServer(
                        healthz_status=200,
                        api_status=status_code,
                        api_error_code=f"auth_or_val_{status_code}",
                    )
                )
                https_srv = self._track(_FaultHTTPServer(healthz_status=200, api_status=200))
                cfg = self._make_config(lan_url=lan_srv.url, https_url=https_srv.url)
                router = EndpointRouter(cfg)
                router.invalidate_cache()

                with self.assertRaises(HttpError) as ctx:
                    router.request_json("GET", "/v1/status")
                self.assertEqual(ctx.exception.status, status_code)
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(lan_srv.api_hits, 1)
                # Crucially, Tier 3 MUST NOT be contacted on authoritative 401/403/422!
                self.assertEqual(https_srv.api_hits, 0)

    def test_302_redirect_never_follows_or_leaks_bearer_token(self) -> None:
        trap = self._track(_FaultHTTPServer(healthz_status=200, api_status=200))
        redirector = self._track(
            _FaultHTTPServer(healthz_status=200, redirect_to=f"{trap.url}/v1/status")
        )
        cfg = self._make_config(lan_url=redirector.url, https_url=trap.url)
        router = EndpointRouter(cfg)

        with self.assertRaises(HttpError) as ctx:
            router.request_json("GET", "/v1/status")
        self.assertEqual(ctx.exception.status, 302)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(trap.api_hits, 0)

    def test_retryable_statuses_429_500_502_503_504_failover_cleanly(self) -> None:
        for status_code in (429, 500, 502, 503, 504):
            with self.subTest(status=status_code):
                _SHARED_POOL.close_all()
                lan_srv = self._track(_FaultHTTPServer(healthz_status=200, api_status=status_code))
                https_srv = self._track(_FaultHTTPServer(healthz_status=200, api_status=200))
                cfg = self._make_config(lan_url=lan_srv.url, https_url=https_srv.url)
                router = EndpointRouter(cfg)
                router.invalidate_cache()

                data, route = router.request_json("GET", "/v1/status")
                self.assertEqual(data["status"], "ok")
                self.assertEqual(lan_srv.api_hits, 1)
                self.assertEqual(https_srv.api_hits, 1)
                self.assertEqual(route.tier, 3)

    # ------------------------------------------------------------------
    # 4. Gzip Decompression Success + Gzip Bomb & Oversized Protection
    # ------------------------------------------------------------------
    def test_gzip_response_decompressed_transparently(self) -> None:
        gz_srv = self._track(_FaultHTTPServer(gzip_response=True))
        cfg = self._make_config(lan_url=gz_srv.url)
        router = EndpointRouter(cfg)

        data, route = router.request_json("GET", "/v1/status")
        self.assertEqual(data["status"], "ok")
        self.assertEqual(route.tier, 1)
        # Client must advertise Accept-Encoding: gzip
        api_reqs = [hdrs for m, p, hdrs in gz_srv.requests if p == "/v1/status"]
        self.assertTrue(api_reqs)
        self.assertIn("gzip", api_reqs[-1].get("accept-encoding", "").lower())

    def test_gzip_bomb_rejected_as_non_retryable_oversized_without_failover(self) -> None:
        # 9 MiB of zeroes compresses to ~9 KiB of gzip (classic gzip bomb > 8 MiB limit!)
        bomb_plain = b"\x00" * (_MAX_RESPONSE_BYTES + 1024 * 1024)
        bomb_gz = gzip.compress(bomb_plain, compresslevel=9)
        self.assertLess(len(bomb_gz), 32 * 1024)

        bomb_srv = self._track(
            _FaultHTTPServer(
                raw_override=(
                    200,
                    {"Content-Type": "application/json", "Content-Encoding": "gzip"},
                    bomb_gz,
                )
            )
        )
        fallback_srv = self._track(_FaultHTTPServer())
        cfg = self._make_config(lan_url=bomb_srv.url, https_url=fallback_srv.url)
        router = EndpointRouter(cfg)

        with self.assertRaises(HttpError) as ctx:
            router.request_json("GET", "/v1/status")
        self.assertEqual(ctx.exception.code, "oversized")
        self.assertEqual(ctx.exception.status, 502)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(fallback_srv.api_hits, 0)

    def test_raw_oversized_response_rejected_with_oversized_error(self) -> None:
        # Directly test pool max_bytes enforcement with a tiny cap (avoids allocating >8 MiB)
        srv = self._track(
            _FaultHTTPServer(
                raw_override=(200, {"Content-Type": "application/json"}, b"{" + b"a" * 4096 + b"}")
            )
        )
        pool = _KeepAliveConnectionPool()
        try:
            with self.assertRaises(HttpError) as ctx:
                pool.request(
                    "GET",
                    f"{srv.url}/v1/status",
                    body=None,
                    headers={},
                    timeout=1.0,
                    max_bytes=512,
                )
            self.assertEqual(ctx.exception.code, "oversized")
            self.assertEqual(ctx.exception.status, 502)
            self.assertFalse(ctx.exception.retryable)
        finally:
            pool.close_all()

    def test_corrupt_and_truncated_gzip_fails_over_cleanly_to_next_tier(self) -> None:
        valid_gz = gzip.compress(json.dumps({"status": "ok", "pad": "x" * 200}).encode("utf-8"))
        truncated_gz = valid_gz[: max(4, len(valid_gz) // 2)]

        for label, bad_payload in (
            ("corrupt_header", b"not-valid-gzip-bytes"),
            ("truncated_stream", truncated_gz),
        ):
            with self.subTest(case=label):
                _SHARED_POOL.close_all()
                tier1_bad = self._track(
                    _FaultHTTPServer(
                        healthz_status=200,
                        raw_override=(
                            200,
                            {"Content-Type": "application/json", "Content-Encoding": "gzip"},
                            bad_payload,
                        ),
                    )
                )
                tier2_ok = self._track(_FaultHTTPServer(healthz_status=200, api_status=200))
                cfg = self._make_config(lan_url=tier1_bad.url, mesh_url=tier2_ok.url)
                router = EndpointRouter(cfg)
                router.invalidate_cache()

                data, route = router.request_json("GET", "/v1/status")
                self.assertEqual(data["status"], "ok")
                self.assertEqual(tier1_bad.api_hits, 1)
                self.assertEqual(tier2_ok.api_hits, 1)
                self.assertEqual(route.tier, 2)
                self.assertEqual(route.name, "mesh")

        # Also verify per-call max_bytes cap is enforced during gzip decompression (e.g. 8192)
        small_bomb_gz = gzip.compress(b"a" * 20000)
        srv = self._track(
            _FaultHTTPServer(
                raw_override=(
                    200,
                    {"Content-Type": "application/json", "Content-Encoding": "gzip"},
                    small_bomb_gz,
                )
            )
        )
        pool = _KeepAliveConnectionPool()
        try:
            with self.assertRaises(HttpError) as ctx:
                pool.request(
                    "GET",
                    f"{srv.url}/v1/status",
                    body=None,
                    headers={},
                    timeout=1.0,
                    max_bytes=8192,
                )
            self.assertEqual(ctx.exception.code, "oversized")
            self.assertFalse(ctx.exception.retryable)
        finally:
            pool.close_all()

    # ------------------------------------------------------------------
    # 5. Full Offline Degradation -> Outbox Spool -> Recovery Replay
    # ------------------------------------------------------------------
    def test_full_offline_spool_and_idempotent_ordered_replay_on_recovery(self) -> None:
        # Start with all tiers dead (connection refused)
        dead_port = _unused_local_port()
        cfg = self._make_config(
            lan_url=f"http://127.0.0.1:{dead_port}",
            mesh_url=f"http://127.0.0.1:{_unused_local_port()}",
            https_url=f"http://127.0.0.1:{_unused_local_port()}",
        )
        client = HakimiMemoryClient(cfg)

        # Spool 4 ordered turns while completely offline
        recorded_keys: list[str] = []
        for idx in range(1, 5):
            res = client.record_turn(
                f"离线消息 #{idx}",
                f"哈基米离线回复 #{idx}",
                source=f"offline-turn-{idx}",
                tag="offline-test",
            )
            self.assertTrue(res["queued_offline"])
            self.assertEqual(res["tier"], "offline")
            recorded_keys.append(res["dedupe_key"])
            time.sleep(0.005)  # Ensure strictly monotonic outbox created_at ordering

        self.assertEqual(client.outbox.counts()["pending"], 4)

        # SessionStart & recall must degrade cleanly to Tier 4 cache + pending outbox
        rendered, meta = client.session_start_context(timeout_seconds=0.3)
        self.assertTrue(meta["offline"])
        self.assertEqual(meta["tier"], "offline")
        self.assertEqual(meta["pending_outbox"], 4)
        self.assertIn("离线消息 #4", rendered)

        rec = client.recall("离线消息")
        self.assertTrue(rec["offline"])
        self.assertGreaterEqual(len(rec["items"]), 1)

        # Now bring a server online and point the same cache_dir at it!
        recovered_srv = self._track(_FaultHTTPServer())
        recovered_cfg = self._make_config(lan_url=recovered_srv.url)
        recovered_client = HakimiMemoryClient(recovered_cfg)

        flush_res = recovered_client.flush_outbox(batch_size=2)
        self.assertEqual(flush_res["flushed"], 4)
        self.assertEqual(flush_res["recorded"], 4)
        self.assertEqual(flush_res["duplicates"], 0)
        self.assertEqual(flush_res["remaining"], 0)
        self.assertEqual(recovered_client.outbox.counts()["pending"], 0)
        self.assertEqual(recovered_client.outbox.counts()["sent"], 4)

        # Verify exact FIFO order preserved on server
        server_users = [ev["dialogue"]["user"] for ev in recovered_srv.ingested_events]
        self.assertEqual(server_users, [f"离线消息 #{i}" for i in range(1, 5)])

        # Replaying an already-sent dedupe_key locally is a zero-duplicate no-op
        dup_local = recovered_client.record_turn(
            "离线消息 #1",
            "哈基米离线回复 #1",
            source="offline-turn-1",
            tag="offline-test",
        )
        self.assertTrue(dup_local["duplicate"])
        self.assertFalse(dup_local["recorded"])
        self.assertEqual(len(recovered_srv.ingested_events), 4)

        # Even if a fresh client (empty local outbox) replays the same dedupe_key, server dedupes
        fresh_dir = Path(self._tmp.name) / "fresh_client"
        fresh_cfg = ClientConfig(
            mode="unified",
            lan_url=recovered_srv.url,
            https_url="",
            token="tok-fault-secret",
            token_env="HAKIMI_NONEXISTENT_TEST_TOKEN_ENV",
            cache_dir=fresh_dir,
        )
        fresh_client = HakimiMemoryClient(fresh_cfg)
        dup_remote = fresh_client.record_turn(
            "离线消息 #1",
            "哈基米离线回复 #1",
            source="offline-turn-1",
            tag="offline-test",
        )
        self.assertTrue(dup_remote["duplicate"])
        self.assertEqual(len(recovered_srv.ingested_events), 4)

    def test_outbox_422_batch_isolates_malformed_item_and_flushes_valid_items(self) -> None:
        srv = self._track(_FaultHTTPServer(reject_user_substring="POISON_ITEM"))
        cfg = self._make_config(lan_url=srv.url)
        client = HakimiMemoryClient(cfg)

        # Enqueue 3 items without immediate flush: #2 is malformed
        client.record_turn("正常消息 A", "回复 A", source="iso-1", flush_pending=False)
        client.record_turn("POISON_ITEM 畸形", "回复 B", source="iso-2", flush_pending=False)
        client.record_turn("正常消息 C", "回复 C", source="iso-3", flush_pending=False)
        self.assertEqual(client.outbox.counts()["pending"], 3)

        flush_res = client.flush_outbox(batch_size=10)
        self.assertEqual(flush_res["flushed"], 2)
        self.assertEqual(client.outbox.counts()["sent"], 2)
        self.assertEqual(client.outbox.counts()["failed_permanent"], 1)
        self.assertEqual(client.outbox.counts()["pending"], 0)
        self.assertEqual(
            [ev["dialogue"]["user"] for ev in srv.ingested_events],
            ["正常消息 A", "正常消息 C"],
        )

    # ------------------------------------------------------------------
    # 6. Corrupted Route Cache Recovery
    # ------------------------------------------------------------------
    def test_corrupted_route_cache_json_recovers_gracefully(self) -> None:
        srv = self._track(_FaultHTTPServer())
        cfg = self._make_config(lan_url=srv.url)
        router = EndpointRouter(cfg)
        cache_path = self.cache_dir / "route_cache.json"

        corrupt_payloads = [
            "{not valid json!!!",
            "",
            json.dumps(["not", "a", "dict"]),
            json.dumps(
                {
                    "endpoints_fingerprint": cfg.endpoints_fingerprint(),
                    "tier": 99,
                    "name": "bogus",
                    "url": srv.url,
                    "expires_at": time.time() + 300,
                }
            ),
            json.dumps(
                {
                    "endpoints_fingerprint": "wrong-fingerprint",
                    "tier": 1,
                    "name": "lan",
                    "url": "http://127.0.0.1:1",
                    "expires_at": time.time() + 300,
                }
            ),
            json.dumps(
                {
                    "endpoints_fingerprint": cfg.endpoints_fingerprint(),
                    "tier": 1,
                    "name": "lan",
                    "url": "http://127.0.0.1:1",
                    "expires_at": time.time() - 10,  # expired
                }
            ),
        ]

        for idx, raw in enumerate(corrupt_payloads):
            with self.subTest(case=idx):
                cache_path.write_text(raw, encoding="utf-8")
                data, route = router.request_json("GET", "/v1/status")
                self.assertEqual(data["status"], "ok")
                self.assertEqual(route.tier, 1)
                self.assertFalse(route.from_cache)
                # Cache file must be healed with valid JSON
                repaired = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(repaired["tier"], 1)
                self.assertEqual(repaired["endpoints_fingerprint"], cfg.endpoints_fingerprint())


if __name__ == "__main__":
    unittest.main()
