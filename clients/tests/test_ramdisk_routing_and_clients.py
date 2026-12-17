"""Comprehensive tests for RamDisk routing, SSH relay, Workspace Bus V2 failover,
single-RTT SessionStart, 11-tool MCP bridge, Cloud Sandbox parity, and Hermes facts.

100% pure Python 3.9+ standard library (`unittest`) — zero third-party pip imports.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
CLIENTS_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(CLIENTS_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from antigravity_cloud.cloud_boot import (  # noqa: E402
    CONTEXT_SAFETY_HEADER as CLOUD_SAFETY_HEADER,
)
from antigravity_cloud.cloud_boot import (  # noqa: E402
    CloudMemoryClient,
    render_cloud_context,
)
from antigravity_cloud.hooks import cloud_session_start  # noqa: E402
from hermes.evergreen_projector import project_once, render_evergreen_digest  # noqa: E402
from mac_cli.client import HakimiMemoryClient  # noqa: E402
from mac_cli.config import (  # noqa: E402
    DEFAULT_MESH_URL,
    DEFAULT_SSH_REMOTE_HOST,
    ClientConfig,
)
from mac_cli.local_store import (  # noqa: E402
    CONTEXT_SAFETY_HEADER,
    render_session_context,
)
from mac_cli.mcp_stdio_bridge import OFFLINE_TOOL_DEFINITIONS, McpStdioBridge  # noqa: E402
from mac_cli.router import (  # noqa: E402
    _SHARED_POOL,
    EndpointRouter,
    HttpError,
    check_lan_fast_skip,
    clear_lan_negative_cache,
)
from workspace_bus.cli import run_cli as run_bus_cli  # noqa: E402
from workspace_bus.store import WorkspaceBus, db_filename_for_workspace  # noqa: E402
from workspace_bus.v2_bridge import (  # noqa: E402
    WORKSPACE_HEADER,
    V2BridgeConfig,
    V2WorkspaceBridge,
    clear_v2_lan_negative_cache,
    workspace_brief_cache_filename,
)


def _decode_ctx(rendered: str, header: str = CONTEXT_SAFETY_HEADER) -> dict[str, Any]:
    assert rendered.startswith(header)
    raw = rendered[len(header) :]
    assert "<" not in raw and ">" not in raw
    return json.loads(raw)


class _MiniServer:
    """Lightweight ephemeral localhost HTTP server for routing & API contract tests."""

    def __init__(self, handler_fn) -> None:  # noqa: ANN001
        self._handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed = urlsplit(self.path)
                req_info = {
                    "method": method,
                    "path": parsed.path,
                    "query": parse_qs(parsed.query),
                    "headers": {k: v for k, v in self.headers.items()},
                    "body": json.loads(raw_body.decode("utf-8")) if raw_body else None,
                }
                with parent._lock:
                    parent.requests.append(req_info)
                code, resp_obj = parent._handler_fn(req_info)
                encoded = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestConfigAndRamDiskResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hk-cfg-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_direct_constructor_stays_isolated(self) -> None:
        cfg = ClientConfig(
            lan_url="http://127.0.0.1:9",
            mesh_url="",
            https_url="",
            cache_dir=self.root / "iso_cache",
        )
        self.assertEqual(cfg.mesh_url, "")
        self.assertEqual(cfg.ssh_remote_host, "")
        self.assertIsNone(cfg.ramdisk_dir)

        v2_cfg = V2BridgeConfig(base_url="", token="")
        self.assertFalse(v2_cfg.enabled)
        self.assertEqual(v2_cfg.candidate_urls, ())
        self.assertEqual(v2_cfg.ssh_remote_host, "")

    def test_load_unified_defaults_mesh_ttl_ssh_and_ramdisk(self) -> None:
        fake_home = self.root / "fake_home"
        ramdisk_mnt = fake_home / ".gemini" / "antigravity" / ".ramdisk_mnt"
        ramdisk_mnt.mkdir(parents=True)
        hm_dir = fake_home / ".hakimi-memory"
        hm_dir.mkdir(parents=True)
        (hm_dir / "config.json").write_text(
            json.dumps(
                {
                    "mode": "unified",
                    "endpoints": {
                        "lan": "http://192.168.50.116:12150",
                        "https": "https://memory.boiser-tech.cloud",
                        "ssh_remote": DEFAULT_SSH_REMOTE_HOST,
                    },
                }
            ),
            encoding="utf-8",
        )

        cfg = ClientConfig.load(env={"HOME": str(fake_home)})
        self.assertEqual(cfg.mode, "unified")
        self.assertEqual(cfg.mesh_url, DEFAULT_MESH_URL)
        self.assertEqual(cfg.ssh_remote_host, "DX4600-remote")
        self.assertEqual(cfg.route_cache_ttl_seconds, 300.0)
        self.assertEqual(cfg.ramdisk_dir, (ramdisk_mnt / "hakimi_memory").resolve())
        safe = cfg.to_safe_dict()
        self.assertEqual(safe["endpoints"]["ssh_remote"], "DX4600-remote")
        self.assertEqual(safe["ramdisk_dir"], str((ramdisk_mnt / "hakimi_memory").resolve()))

        # Explicit isolated cache_dir or explicit empty mesh must NOT inject live RamDisk or mesh.
        iso_cfg_path = self.root / "isolated" / "config.json"
        iso_cfg_path.parent.mkdir(parents=True)
        iso_cfg_path.write_text(
            json.dumps(
                {
                    "mode": "unified",
                    "endpoints": {"lan": "http://127.0.0.1:9", "mesh": "", "https": ""},
                }
            ),
            encoding="utf-8",
        )
        iso_cfg = ClientConfig.load(iso_cfg_path, env={"HOME": str(fake_home)})
        self.assertEqual(iso_cfg.mesh_url, "")
        self.assertEqual(iso_cfg.ssh_remote_host, "")
        self.assertIsNone(iso_cfg.ramdisk_dir)


class TestRoutingSubnetSkipAndSshRelay(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hk-route-")
        self.root = Path(self._tmp.name)
        self.servers: list[_MiniServer] = []
        _SHARED_POOL.close_all()
        clear_lan_negative_cache()

    def tearDown(self) -> None:
        _SHARED_POOL.close_all()
        clear_lan_negative_cache()
        for srv in self.servers:
            srv.close()
        self._tmp.cleanup()

    def _spawn(self, fn) -> _MiniServer:  # noqa: ANN001
        srv = _MiniServer(fn)
        self.servers.append(srv)
        return srv

    def test_cross_subnet_skip_and_same_subnet_negative_cache(self) -> None:
        mesh_srv = self._spawn(lambda r: (200, {"status": "ok"}))
        ramdisk = self.root / ".ramdisk_mnt" / "hakimi_memory"
        (self.root / ".ramdisk_mnt").mkdir(parents=True)

        cfg = ClientConfig(
            mode="unified",
            lan_url="http://192.168.50.116:12150",
            mesh_url=mesh_srv.url,
            https_url="",
            token="tok-secret-1",
            cache_dir=self.root / "cache",
            ramdisk_dir=ramdisk,
            probe_timeout_ms=150,
            route_cache_ttl_seconds=300.0,
        )
        router = EndpointRouter(cfg)

        # 1) Different /24 (home Wi-Fi 192.168.31.48 vs lab 192.168.50.116) -> instant skip, 0 TCP!
        with patch("mac_cli.router.detect_udp_route_local_ip", return_value="192.168.31.48"):
            skip, reason, lip = check_lan_fast_skip(cfg.lan_url)
            self.assertTrue(skip)
            self.assertEqual(reason, "subnet_mismatch")
            self.assertEqual(lip, "192.168.31.48")

            route = router.select_route(force_probe=True)
            self.assertEqual((route.tier, route.name), (2, "mesh"))

        # Verify route_cache.json was written into RamDisk with 0600 permissions inside 0700 dir.
        rc_file = ramdisk / "route_cache.json"
        self.assertTrue(rc_file.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(ramdisk.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(rc_file.stat().st_mode), 0o600)

        # 2) Same /24 (192.168.50.25) failing LAN -> negative-caches for 300s keyed by local_ip!
        http_calls: list[str] = []

        def fake_http(method: str, url: str, **kwargs: Any) -> tuple[int, bytes, dict[str, str]]:
            http_calls.append(url)
            if "192.168.50.116" in url:
                raise OSError("timed out")
            return 200, b'{"status":"ok"}', {}

        clear_lan_negative_cache(ramdisk / "lan_neg_cache.json")
        with patch("mac_cli.router.detect_udp_route_local_ip", return_value="192.168.50.25"):
            with patch("mac_cli.router._perform_http_request", side_effect=fake_http):
                r_first = router.probe_single(1, "lan", cfg.lan_url, 0.05)
                self.assertIsNone(r_first)
                self.assertEqual(len(http_calls), 1)

                # Second probe under same local_ip 192.168.50.25 skips immediately (0 HTTP calls)
                r_second = router.probe_single(1, "lan", cfg.lan_url, 0.05)
                self.assertIsNone(r_second)
                self.assertEqual(len(http_calls), 1)

        # Switching to a different same-/24 local IP (192.168.50.88) probes fresh!
        with patch("mac_cli.router.detect_udp_route_local_ip", return_value="192.168.50.88"):
            with patch("mac_cli.router._perform_http_request", side_effect=fake_http):
                router.probe_single(1, "lan", cfg.lan_url, 0.05)
                self.assertEqual(len(http_calls), 2)

        # Loopback 127.0.0.1 is NEVER skipped even when UDP local IP is 192.168.31.48.
        with patch("mac_cli.router.detect_udp_route_local_ip", return_value="192.168.31.48"):
            self.assertFalse(check_lan_fast_skip("http://127.0.0.1:12150")[0])

    def test_ssh_relay_tier_passes_token_only_on_stdin_and_respects_deadline(self) -> None:
        dead_srv = self._spawn(lambda r: (503, {"error": {"code": "down", "message": "down"}}))
        secret_token = "tok_SUPER_SECRET_NEVER_IN_ARGV_999"
        cfg = ClientConfig(
            mode="unified",
            lan_url=dead_srv.url,
            mesh_url="",
            https_url="",
            ssh_remote_host="DX4600-remote",
            token=secret_token,
            cache_dir=self.root / "cache",
            probe_timeout_ms=80,
        )
        router = EndpointRouter(cfg)
        seen_ssh: list[tuple[list[str], dict[str, Any]]] = []

        def fake_subproc_run(cmd: list[str], **kwargs: Any) -> Any:
            for arg in cmd:
                self.assertNotIn(secret_token, str(arg))
                self.assertNotIn("Bearer", str(arg))
            stdin_data = json.loads(kwargs["input"].decode("utf-8"))
            seen_ssh.append((list(cmd), stdin_data))
            reply_body = json.dumps({"status": "ok", "via": "dx4600_ssh"}).encode("utf-8")
            envelope = {
                "status": 200,
                "content_encoding": "",
                "oversized": False,
                "body_b64": base64.b64encode(reply_body).decode("ascii"),
            }
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(envelope).encode("utf-8"),
                stderr=b"",
            )

        with patch("mac_cli.router.subprocess.run", side_effect=fake_subproc_run):
            data, route = router.request_json("GET", "/v1/status", query={"full": "1"})

        self.assertEqual(data["via"], "dx4600_ssh")
        self.assertEqual(route.name, "ssh_remote")
        self.assertEqual(len(seen_ssh), 1)
        ssh_cmd, ssh_stdin = seen_ssh[0]
        self.assertEqual(
            ssh_cmd[:6], ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3"]
        )
        self.assertEqual(ssh_cmd[6], "DX4600-remote")
        self.assertEqual(ssh_stdin["headers"]["Authorization"], f"Bearer {secret_token}")
        self.assertEqual(ssh_stdin["path"], "/v1/status?full=1")

        # Tight deadline (<0.9s remaining) must skip SSH tier cleanly!
        tight_deadline = time.monotonic() + 0.35
        with patch("mac_cli.router.subprocess.run", side_effect=fake_subproc_run) as mocked_ssh:
            with self.assertRaises(HttpError):
                router.request_json("GET", "/v1/status", deadline=tight_deadline)
            self.assertEqual(mocked_ssh.call_count, 0)

        # Option-injection ssh_remote_host (leading '-') is rejected!
        bad_cfg = ClientConfig(
            mode="unified",
            lan_url="",
            mesh_url="",
            https_url="",
            ssh_remote_host="-oProxyCommand=evil",
            token=secret_token,
            cache_dir=self.root / "cache2",
        )
        with self.assertRaises(HttpError):
            EndpointRouter(bad_cfg).request_json("GET", "/v1/status")


class TestWorkspaceBusBridgeAndAutoPromote(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hk-wsbus-")
        self.root = Path(self._tmp.name)
        self.servers: list[_MiniServer] = []
        clear_v2_lan_negative_cache()

    def tearDown(self) -> None:
        clear_v2_lan_negative_cache()
        for srv in self.servers:
            srv.close()
        self._tmp.cleanup()

    def _spawn(self, fn) -> _MiniServer:  # noqa: ANN001
        srv = _MiniServer(fn)
        self.servers.append(srv)
        return srv

    def test_v2_bridge_autodiscovery_failover_ssh_and_auto_promote(self) -> None:
        ws_id = "github.com/fireopalus/hakimi-memory"
        ws_token = "wstok_SECRET_V2_777"
        fake_home = self.root / "home"
        hm_dir = fake_home / ".hakimi-memory"
        hm_dir.mkdir(parents=True)

        v2_srv = self._spawn(
            lambda req: (
                200,
                {"recorded": True, "duplicate": False}
                if req["path"] == "/v1/workspaces/entries" and req["method"] == "POST"
                else {
                    "workspace_id": req["headers"].get(WORKSPACE_HEADER),
                    "active_decisions": [
                        {
                            "id": "wse_remote_1",
                            "kind": "architecture",
                            "harness": "codex",
                            "summary": "Remote V2 architecture card",
                        }
                    ],
                },
            )
        )
        dead_srv = self._spawn(lambda req: (503, {"error": {"code": "busy", "message": "busy"}}))

        (hm_dir / "workspace_token").write_text(ws_token + "\n", encoding="utf-8")
        (hm_dir / "config.json").write_text(
            json.dumps(
                {
                    "mode": "unified",
                    "endpoints": {
                        "lan": "http://192.168.50.116:12150",
                        "mesh": dead_srv.url,
                        "https": v2_srv.url,
                        "ssh_remote": "DX4600-remote",
                    },
                }
            ),
            encoding="utf-8",
        )

        cfg = V2BridgeConfig.from_env(env={"HOME": str(fake_home)}, home_dir=fake_home)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.ssh_remote_host, "DX4600-remote")
        self.assertIn("http://192.168.50.116:12150", cfg.candidate_urls)
        self.assertIn(v2_srv.url, cfg.candidate_urls)

        # Legacy SQLite table migration: pre-create messages table WITHOUT architecture/pitfall
        bus_dir = self.root / "bus"
        bus_dir.mkdir(parents=True, mode=0o700)
        db_path = bus_dir / db_filename_for_workspace(ws_id)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL,
                    dedupe_key TEXT UNIQUE,
                    harness TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN (
                        'status', 'handoff', 'review', 'decision', 'question', 'dialogue', 'note'
                    )),
                    summary TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    files_json TEXT NOT NULL DEFAULT '[]',
                    commit_sha TEXT NOT NULL DEFAULT '',
                    refs_json TEXT NOT NULL DEFAULT '[]',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    promoted_at REAL
                )
                """
            )
            conn.execute(
                "INSERT INTO messages (seq, id, dedupe_key, harness, kind, summary, created_at) "
                "VALUES (5, 'msg_old5', 'dk_old5', 'codex', 'decision', 'Legacy decision', 100.0)"
            )
            conn.commit()
        finally:
            conn.close()
        os.chmod(db_path, 0o600)

        # Opening WorkspaceBus upgrades CHECK seamlessly while keeping seq=5 intact!
        bus = WorkspaceBus(workspace_id=ws_id, bus_dir=bus_dir)
        r_arch = bus.post(
            "antigravity",
            "architecture",
            "Single-RTT SessionStart with sk-1234567890abcdefSECRET",
            files=["clients/mac_cli/client.py"],
            dedupe_key="arch-1",
        )
        r_pit = bus.post(
            "codex",
            "pitfall",
            "Skip cross-/24 LAN UDP probe",
            dedupe_key="pit-1",
        )
        bus.post("codex", "note", "Low-signal scratch note should not auto-promote")
        self.assertEqual(r_arch["message"]["seq"], 6)
        self.assertEqual(r_pit["message"]["seq"], 7)

        # Run CLI auto-promote with cross-/24 LAN skipped -> dead_srv 503 -> v2_srv 200!
        out_buf = io.StringIO()
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("HAKIMI_WORKSPACE_URL", "HAKIMI_WORKSPACE_TOKEN")
        }
        clean_env["HOME"] = str(fake_home)
        with patch.dict(os.environ, clean_env, clear=True):
            with patch(
                "workspace_bus.v2_bridge._detect_v2_udp_local_ip", return_value="192.168.31.48"
            ):
                rc = run_bus_cli(
                    [
                        "auto-promote",
                        "--bus-dir",
                        str(bus_dir),
                        "--workspace-id",
                        ws_id,
                        "--json",
                    ],
                    stdout=out_buf,
                )
        self.assertEqual(rc, 0)
        res = json.loads(out_buf.getvalue())
        self.assertFalse(res["offline"])
        self.assertEqual(res["candidate_count"], 3)
        self.assertEqual(res["promoted_count"], 3)
        self.assertTrue(res["brief_cached"])

        # Verify secrets were redacted in V2 POST payloads and cached brief JSON exists (0600).
        for req in v2_srv.requests:
            self.assertNotIn("sk-1234567890abcdefSECRET", json.dumps(req))
            self.assertEqual(req["headers"].get(WORKSPACE_HEADER), ws_id)

        brief_path = Path(res["brief_cache_path"])
        self.assertEqual(brief_path.name, workspace_brief_cache_filename(ws_id))
        self.assertTrue(brief_path.is_file())
        cached_brief = json.loads(brief_path.read_text(encoding="utf-8"))
        summaries = [c["summary"] for c in cached_brief["cards"]]
        self.assertIn("Remote V2 architecture card", summaries)
        self.assertIn("Skip cross-/24 LAN UDP probe", summaries)

        # Second auto-promote when completely offline must still exit 0 and preserve remote_brief!
        v2_srv.close()
        self.servers.remove(v2_srv)
        bus.post("antigravity", "decision", "Offline local decision", dedupe_key="dec-off")
        out_off = io.StringIO()
        off_env = dict(clean_env, HAKIMI_WORKSPACE_SSH_REMOTE="")
        with patch.dict(os.environ, off_env, clear=True):
            with patch(
                "workspace_bus.v2_bridge._detect_v2_udp_local_ip", return_value="192.168.31.48"
            ):
                rc_off = run_bus_cli(
                    [
                        "auto-promote",
                        "--bus-dir",
                        str(bus_dir),
                        "--workspace-id",
                        ws_id,
                        "--json",
                    ],
                    stdout=out_off,
                )
        self.assertEqual(rc_off, 0)
        off_res = json.loads(out_off.getvalue())
        self.assertTrue(off_res["offline"])
        self.assertTrue(off_res["brief_cached"])
        cached_after = json.loads(brief_path.read_text(encoding="utf-8"))
        after_summaries = [c["summary"] for c in cached_after["cards"]]
        self.assertIn("Offline local decision", after_summaries)
        self.assertIn("Remote V2 architecture card", after_summaries)

        # Test V2WorkspaceBridge SSH fallback never leaks token in argv.
        ssh_cfg = V2BridgeConfig(
            base_url="",
            token=ws_token,
            candidate_urls=(),
            ssh_remote_host="DX4600-remote",
        )
        ssh_bridge = V2WorkspaceBridge(ssh_cfg)

        def fake_v2_ssh(cmd: list[str], **kwargs: Any) -> Any:
            for arg in cmd:
                self.assertNotIn(ws_token, str(arg))
            in_obj = json.loads(kwargs["input"].decode("utf-8"))
            self.assertEqual(in_obj["headers"]["Authorization"], f"Bearer {ws_token}")
            self.assertEqual(in_obj["headers"][WORKSPACE_HEADER], ws_id)
            raw = json.dumps({"workspace_id": ws_id, "active_decisions": []}).encode("utf-8")
            env_out = {
                "status": 200,
                "oversized": False,
                "body_b64": base64.b64encode(raw).decode("ascii"),
            }
            return SimpleNamespace(
                returncode=0, stdout=json.dumps(env_out).encode("utf-8"), stderr=b""
            )

        with patch("workspace_bus.v2_bridge.subprocess.run", side_effect=fake_v2_ssh):
            b_resp = ssh_bridge.brief(ws_id)
        self.assertEqual(b_resp["workspace_id"], ws_id)


class TestSingleRttRamDiskAndMcpBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hk-ramdisk-")
        self.root = Path(self._tmp.name)
        self.ramdisk_mnt = self.root / ".ramdisk_mnt"
        self.ramdisk_dir = self.ramdisk_mnt / "hakimi_memory"
        self.bus_dir = self.ramdisk_mnt / "workspace_bus"
        self.ramdisk_mnt.mkdir(parents=True)
        self.servers: list[_MiniServer] = []

    def tearDown(self) -> None:
        _SHARED_POOL.close_all()
        for srv in self.servers:
            srv.close()
        self._tmp.cleanup()

    def _spawn(self, fn) -> _MiniServer:  # noqa: ANN001
        srv = _MiniServer(fn)
        self.servers.append(srv)
        return srv

    def test_single_rtt_session_start_workspace_brief_ramdisk_lru_and_tier4(self) -> None:
        ws_id = "github.com/fireopalus/hakimi-memory"
        bus = WorkspaceBus(workspace_id=ws_id, bus_dir=self.bus_dir)
        bus.post(
            "antigravity",
            "decision",
            "Use RamDisk <dual-track> cache for SessionStart",
            files=["clients/mac_cli/client.py"],
            dedupe_key="dec-ram-1",
        )
        bus.post(
            "codex",
            "pitfall",
            "Never put Bearer token in ssh argv",
            dedupe_key="pit-ssh-1",
        )

        cursor_box = {"val": 50}
        recall_hits = {"n": 0}

        def handler(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if req["path"] == "/v1/healthz":
                return 200, {"status": "ok"}
            if req["path"] == "/v1/session-context":
                return 200, {
                    "storage": "hakimi-memory",
                    "cursor": cursor_box["val"],
                    "recall_mode": "hybrid_semantic",
                    "notebook": "# 常青小本本\n称呼 BOISER。",
                    "notebook_truncated": False,
                    "thread_focus": [
                        {
                            "thread_id": "antigravity_mac:conv-other",
                            "conversation_id": "conv-other",
                            "source_client": "antigravity_mac",
                            "source_badge": "[AGY]",
                            "tag": "前端检视器",
                            "turn_count_in_window": 3,
                            "updated_at": "2026-12-17 22:00:00",
                            "latest_event_id": "mem_tf_1",
                            "tail_turns": [
                                {
                                    "id": "mem_tf_1",
                                    "timestamp": "2026-12-17 22:00:00",
                                    "user": "检查 <Timeline> 视图",
                                    "assistant": "已完成双时态时间线",
                                }
                            ],
                        }
                    ],
                    "recalled_facts": [
                        {
                            "id": "om_fact_1",
                            "topic": "路由策略",
                            "text": "优先 LAN -> Headscale Mesh -> HTTPS -> SSH",
                            "score": 0.94,
                        }
                    ],
                    "recalled_events": [
                        {
                            "id": "mem_ev_9",
                            "text": "BOISER: 确认 DX4600-remote\n哈基米: 已配置 Tier 3.5",
                        }
                    ],
                    "recent": [
                        {
                            "id": "mem_arch_1",
                            "archive_state": "archived",
                            "source_client": "antigravity_mac",
                            "timestamp": "2026-12-17 20:00:00",
                            "tag": "架构",
                            "dialogue": {"user": "早期问题", "assistant": "早期答复"},
                        },
                        {
                            "id": "mem_act_2",
                            "archive_state": "active",
                            "source_client": "qq_private",
                            "timestamp": "2026-12-17 21:00:00",
                            "tag": "闲聊",
                            "dialogue": {"user": "晚上好", "assistant": "晚上好喵~"},
                        },
                    ],
                    "total_active": 1,
                }
            if req["path"] == "/v1/events" and req["method"] == "GET":
                raise AssertionError("Single-RTT must NOT call GET /v1/events on v2.1 server!")
            if req["path"] == "/v1/recall":
                recall_hits["n"] += 1
                return 200, {
                    "query": req["body"]["query"],
                    "used_semantic_vector": True,
                    "items": [{"id": "om_fact_1", "layer": "facts", "text": "Mesh 100.64.0.1"}],
                }
            if req["path"] == "/v1/events" and req["method"] == "POST":
                cursor_box["val"] += 1
                return 200, {
                    "recorded": True,
                    "duplicate": False,
                    "id": req["body"]["id"],
                    "dedupe_key": req["body"]["dedupe_key"],
                    "cursor": cursor_box["val"],
                }
            return 404, {"error": {"code": "not_found", "message": req["path"]}}

        srv = self._spawn(handler)
        cfg = ClientConfig(
            mode="unified",
            lan_url=srv.url,
            mesh_url="",
            https_url="",
            token="tok-rd",
            cache_dir=self.root / "cache",
            ramdisk_dir=self.ramdisk_dir,
            compact_history=True,
            inject_recent=20,
        )
        client = HakimiMemoryClient(cfg)

        rendered, meta = client.session_start_context(
            context_hint="FireOpalus/hakimi-memory 路由优化",
            conversation_id="conv-alpha-1",
        )
        self.assertFalse(meta["offline"])
        self.assertEqual(meta["recall_mode"], "hybrid_semantic")
        # Verify single-RTT: exactly 1 /v1/session-context GET with recent_archive_state=all!
        ctx_reqs = [r for r in srv.requests if r["path"] == "/v1/session-context"]
        self.assertEqual(len(ctx_reqs), 1)
        self.assertEqual(ctx_reqs[0]["query"].get("recent_archive_state"), ["all"])
        self.assertEqual([r for r in srv.requests if r["path"] == "/v1/events"], [])

        payload = _decode_ctx(rendered)
        self.assertEqual(payload["recall_mode"], "hybrid_semantic")
        self.assertIn("ramdisk_snapshot", payload)
        self.assertEqual(payload["workspace_brief"]["workspace_id"], ws_id)
        self.assertEqual(len(payload["workspace_brief"]["cards"]), 2)
        self.assertEqual(payload["thread_focus"][0]["conversation_id"], "conv-other")
        self.assertEqual(payload["recalled_facts"][0]["id"], "om_fact_1")
        self.assertEqual(payload["recalled_events"][0]["id"], "mem_ev_9")

        # Verify untruncated RamDisk session file & latest_context.json (0600)
        sess_file = self.ramdisk_dir / "sessions" / "conv-alpha-1.json"
        latest_ctx_file = self.ramdisk_dir / "latest_context.json"
        self.assertTrue(sess_file.is_file())
        self.assertTrue(latest_ctx_file.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(sess_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(latest_ctx_file.stat().st_mode), 0o600)

        # Verify bounded LRU pruning (writing 38 sessions caps sessions/ at <= 32 files).
        rd_cache = client.ramdisk
        for i in range(38):
            rd_cache.write_session_snapshot({"cursor": i, "recent": []}, conversation_id=f"c-{i}")
        self.assertLessEqual(len(list((self.ramdisk_dir / "sessions").glob("*.json"))), 32)

        # Verify RamDisk query cache hit + cursor/write invalidation + latest_recall.json!
        r1 = client.recall("Headscale Mesh")
        self.assertFalse(r1.get("from_ramdisk_cache", False))
        self.assertEqual(recall_hits["n"], 1)
        self.assertTrue((self.ramdisk_dir / "latest_recall.json").is_file())

        r2 = client.recall("Headscale Mesh")
        self.assertTrue(r2.get("from_ramdisk_cache"))
        self.assertEqual(recall_hits["n"], 1)  # 0 extra HTTP requests!

        # Recording a turn bumps write generation -> invalidates RamDisk query cache!
        client.record_turn("新问题", "新回答", source="turn:invalidate:1")
        r3 = client.recall("Headscale Mesh")
        self.assertFalse(r3.get("from_ramdisk_cache", False))
        self.assertEqual(recall_hits["n"], 2)

        # Take server offline and test Tier-4 fallback using freshest RamDisk latest_context.json!
        rd_cache.write_session_snapshot(
            {
                "cursor": 999,
                "notebook": "# RamDisk 最新快照\n断网也能读到最新线程焦点。",
                "thread_focus": payload["thread_focus"],
                "workspace_brief": payload["workspace_brief"],
                "recent": payload["recent"],
            },
            conversation_id="conv-fresh",
        )
        srv.close()
        self.servers.remove(srv)
        client.router.invalidate_cache()
        off_rendered, off_meta = client.session_start_context(
            context_hint="FireOpalus/hakimi-memory",
            timeout_seconds=0.3,
        )
        self.assertTrue(off_meta["offline"])
        off_payload = _decode_ctx(off_rendered)
        self.assertIn("RamDisk 最新快照", off_payload["notebook"])
        self.assertEqual(off_payload["thread_focus"][0]["conversation_id"], "conv-other")
        self.assertEqual(off_payload["workspace_brief"]["workspace_id"], ws_id)

    def test_budget_trims_recent_before_workspace_brief_and_recalled_facts(self) -> None:
        data = {
            "notebook": "核心契约",
            "workspace_brief": {
                "workspace_id": "github.com/fireopalus/hakimi-memory",
                "cards": [{"kind": "decision", "summary": "保留工作区关键决策 <card>"}],
            },
            "thread_focus": [
                {
                    "thread_id": "t1",
                    "source_client": "hermes",
                    "tag": "调研",
                    "tail_turns": [
                        {"id": "m1", "timestamp": "12:00", "user": "u", "assistant": "a"}
                    ],
                }
            ],
            "recalled_facts": [
                {"id": "f_keep", "topic": "事实", "text": "保留召回事实", "score": 0.9}
            ],
            "recent": [
                {
                    "id": f"mem_{i}",
                    "source_client": "antigravity_mac",
                    "dialogue": {"user": "旧对话" * 120, "assistant": "旧回复" * 150},
                }
                for i in range(6)
            ],
            "total_active": 6,
        }
        rendered = render_session_context(data, max_chars=2400)
        self.assertLessEqual(len(rendered), 2400)
        parsed = _decode_ctx(rendered)
        self.assertEqual(parsed["workspace_brief"]["cards"][0]["kind"], "decision")
        self.assertEqual(parsed["recalled_facts"][0]["id"], "f_keep")
        self.assertLess(len(parsed["recent"]), 6)

    def test_mcp_stdio_bridge_11_tools_ramdisk_cache_and_offline_focus_timeline(self) -> None:
        self.assertEqual(len(OFFLINE_TOOL_DEFINITIONS), 11)
        mcp_calls = {"n": 0}

        def handler(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if req["path"] == "/v1/healthz":
                return 200, {"status": "ok"}
            if req["path"] == "/mcp":
                body = req["body"]
                if body["method"] == "tools/list":
                    return 200, {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"tools": OFFLINE_TOOL_DEFINITIONS},
                    }
                if body["method"] == "tools/call":
                    mcp_calls["n"] += 1
                    tname = body["params"]["name"]
                    payload = {"tool": tname, "ok": True, "call_seq": mcp_calls["n"]}
                    return 200, {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(payload)}],
                            "isError": False,
                        },
                    }
            return 404, {"error": {"code": "not_found", "message": req["path"]}}

        srv = self._spawn(handler)
        cfg = ClientConfig(
            mode="unified",
            lan_url=srv.url,
            mesh_url="",
            https_url="",
            token="tok-mcp",
            cache_dir=self.root / "mcp_cache",
            ramdisk_dir=self.ramdisk_dir,
        )
        client = HakimiMemoryClient(cfg)
        client.cache.apply_hot_cache_payload(
            {
                "cursor": 10,
                "full_snapshot": True,
                "recent_facts": [
                    {
                        "id": "om_ent_1",
                        "source": "antigravity_mac",
                        "category": "decision",
                        "topic": "Headscale Mesh",
                        "text": "DX4600 Mesh IP 固定为 100.64.0.1:12150",
                        "entities": ["DX4600", "Headscale"],
                        "heat": 5,
                        "updated_at": 1700000500.0,
                    }
                ],
                "recent_events": [
                    {
                        "id": "mem_f1",
                        "dedupe_key": "dk_f1",
                        "source_client": "hermes",
                        "conversation_id": "hermes-daily",
                        "timestamp_utc": "2026-12-17T09:00:00Z",
                        "tag": "简报",
                        "dialogue": {"user": "生成日报", "assistant": "已投影常青摘要"},
                    }
                ],
            }
        )
        bridge = McpStdioBridge(client)

        listed = bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 11)

        for idx, (tool_name, tool_args) in enumerate(
            [
                ("memory_recall", {"query": "DX4600"}),
                ("memory_latest_focus", {"limit_threads": 3}),
                ("memory_entity_timeline", {"entity": "DX4600"}),
            ],
            start=10,
        ):
            first = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": tool_args},
                }
            )
            second = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": idx + 100,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": tool_args},
                }
            )
            p1 = json.loads(first["result"]["content"][0]["text"])
            p2 = json.loads(second["result"]["content"][0]["text"])
            self.assertEqual(p1["call_seq"], p2["call_seq"])
            self.assertTrue(p2["from_ramdisk_cache"])

        self.assertEqual(mcp_calls["n"], 3)
        self.assertEqual(len(list((self.ramdisk_dir / "queries").glob("*.json"))), 3)

        # Offline fallback for memory_latest_focus & memory_entity_timeline
        srv.close()
        self.servers.remove(srv)
        client.router.invalidate_cache()
        off_focus = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 90,
                "method": "tools/call",
                "params": {"name": "memory_latest_focus", "arguments": {"limit_threads": 2}},
            }
        )
        self.assertFalse(off_focus["result"]["isError"])
        focus_obj = json.loads(off_focus["result"]["content"][0]["text"])
        self.assertTrue(focus_obj["offline"])
        self.assertEqual(focus_obj["threads"][0]["source_client"], "hermes")

        off_tl = bridge.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 91,
                "method": "tools/call",
                "params": {"name": "memory_entity_timeline", "arguments": {"entity": "Headscale"}},
            }
        )
        self.assertFalse(off_tl["result"]["isError"])
        tl_obj = json.loads(off_tl["result"]["content"][0]["text"])
        self.assertTrue(tl_obj["offline"])
        self.assertEqual(tl_obj["items"][0]["id"], "om_ent_1")


class TestCloudAndHermesParity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hk-cloud-hermes-")
        self.root = Path(self._tmp.name)
        self.servers: list[_MiniServer] = []

    def tearDown(self) -> None:
        for srv in self.servers:
            srv.close()
        self._tmp.cleanup()

    def _spawn(self, fn) -> _MiniServer:  # noqa: ANN001
        srv = _MiniServer(fn)
        self.servers.append(srv)
        return srv

    def test_cloud_session_start_hint_single_rtt_and_warm_cache_parity(self) -> None:
        repo = self.root / "cloud-repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = https://tok@github.com/FireOpalus/hakimi-cloud.git\n',
            encoding="utf-8",
        )
        hook_payload = {
            "modelName": "gemini-4-hydrogen",
            "conversationId": "cloud-conv-1",
            "workspacePaths": [str(repo)],
            "lastUserInput": "<USER_REQUEST>  同步最新云端笔记与时间线  </USER_REQUEST>",
        }
        hint = cloud_session_start.build_session_context_hint(hook_payload)
        self.assertEqual(hint, "FireOpalus/hakimi-cloud 同步最新云端笔记与时间线")

        seen_queries: list[dict[str, Any]] = []

        def handler(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if req["path"] == "/v1/session-context":
                seen_queries.append(req["query"])
                return 200, {
                    "storage": "hakimi-memory",
                    "cursor": 77,
                    "recall_mode": "lexical_fast_fallback",
                    "notebook": "# 云端小本本\n保持跨端一致。",
                    "workspace_brief": {
                        "workspace_id": "github.com/fireopalus/hakimi-cloud",
                        "cards": [{"kind": "decision", "summary": "云端直连 HTTPS 单次 RTT"}],
                    },
                    "thread_focus": [
                        {
                            "thread_id": "qq:1",
                            "source_client": "qq_private",
                            "tag": "日常",
                            "tail_turns": [
                                {"id": "m1", "user": "在干嘛", "assistant": "在跑测试喵~"}
                            ],
                        }
                    ],
                    "pending_ledger": [{"id": "pl_1", "title": "待审阅事实 <cand>"}],
                    "recalled_facts": [
                        {
                            "id": "om_c1",
                            "topic": "云端同步",
                            "text": "无需 gdrive_sync",
                            "score": 0.92,
                        }
                    ],
                    "recalled_events": [
                        {"id": "mem_c1", "text": "BOISER: 检查 <cloud>\n哈基米: 一切正常"}
                    ],
                    "recent": [
                        {
                            "id": "mem_r1",
                            "source_client": "antigravity_cloud",
                            "timestamp": "2026-12-17 18:00:00",
                            "dialogue": {"user": "你好", "assistant": "收到"},
                        }
                    ],
                    "total_active": 1,
                }
            return 404, {"error": {"code": "not_found", "message": req["path"]}}

        srv = self._spawn(handler)
        cloud = CloudMemoryClient(
            base_url=srv.url,
            token="tok-cloud",
            cache_dir=self.root / "cloud_cache",
        )
        ctx, meta = cloud.cloud_boot(context_hint=hint)
        self.assertFalse(meta["offline"])
        self.assertEqual(seen_queries[0].get("recent_archive_state"), ["all"])
        self.assertEqual(seen_queries[0].get("query"), [hint])

        decoded = _decode_ctx(ctx, header=CLOUD_SAFETY_HEADER)
        self.assertEqual(decoded["recall_mode"], "lexical_fast_fallback")
        self.assertEqual(decoded["workspace_brief"]["cards"][0]["kind"], "decision")
        self.assertEqual(decoded["thread_focus"][0]["source_badge"], "[QQ]")
        self.assertEqual(decoded["pending_ledger"][0]["id"], "pl_1")
        self.assertEqual(decoded["recalled_facts"][0]["id"], "om_c1")
        self.assertEqual(decoded["recalled_events"][0]["id"], "mem_c1")

        # Offline warm_cache fallback preserves all rich fields & budget-trims cleanly.
        srv.close()
        self.servers.remove(srv)
        off_ctx, off_meta = cloud.cloud_boot(context_hint=hint, max_chars=2200, timeout_s=0.3)
        self.assertTrue(off_meta["offline"])
        self.assertLessEqual(len(off_ctx), 2200)
        off_decoded = _decode_ctx(off_ctx, header=CLOUD_SAFETY_HEADER)
        self.assertTrue(off_decoded["offline"])
        self.assertEqual(off_decoded["workspace_brief"]["cards"][0]["kind"], "decision")
        self.assertEqual(off_decoded["recalled_facts"][0]["id"], "om_c1")

        # Tight 1024-char ceiling never overflows or leaves raw '<'/'>'.
        tiny_ctx = render_cloud_context(off_decoded, max_chars=1024, offline=True)
        self.assertLessEqual(len(tiny_ctx), 1024)
        _decode_ctx(tiny_ctx, header=CLOUD_SAFETY_HEADER)

    def test_hermes_evergreen_projector_bitemporal_facts_filtering_ordering_and_hash(self) -> None:
        facts_box: list[dict[str, Any]] = [
            # Excluded by tags
            {
                "id": "om_secret",
                "category": "decision",
                "topic": "私密密钥",
                "text": "TOP_SECRET_NEVER_PROJECT",
                "tags": ["secret"],
                "heat": 99,
                "updated_at": 2000.0,
            },
            {
                "id": "om_no_hermes",
                "category": "preference",
                "topic": "仅本地",
                "text": "NO_HERMES_TEXT",
                "tags": ["no_hermes"],
                "heat": 50,
                "updated_at": 2000.0,
            },
            # Excluded by category (not preference/decision)
            {
                "id": "om_event_cat",
                "category": "event",
                "topic": "普通事件",
                "text": "EVENT_CATEGORY_EXCLUDED",
                "tags": [],
                "heat": 40,
                "updated_at": 2000.0,
            },
            # Valid items ( up to 18 items to test deterministic sort + top-15 cap )
            *[
                {
                    "id": f"om_valid_{i:02d}",
                    "category": "preference" if i % 2 == 0 else "decision",
                    "topic": f"事实主题 {i:02d}",
                    "text": f"核心双时态内容第 {i:02d} 条",
                    "tags": ["workflow"],
                    "heat": 10 if i in (2, 5) else 3,
                    "updated_at": 1500.0 + i,
                }
                for i in range(18)
            ],
        ]

        def handler(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if req["path"] == "/v1/notebook":
                return 200, {
                    "entries": [
                        {
                            "id": "nb_1",
                            "section": "pinned_contract",
                            "title": "契约",
                            "content": "称呼 BOISER。",
                            "tags": [],
                            "sort_order": 1,
                        }
                    ]
                }
            if req["path"] == "/v1/facts":
                self.assertEqual(req["query"].get("status"), ["active"])
                self.assertEqual(req["query"].get("limit"), ["60"])
                return 200, {"items": list(facts_box)}
            if req["path"] == "/v1/session-context":
                return 200, {"recent": []}
            return 404, {"error": {"code": "not_found", "message": req["path"]}}

        srv = self._spawn(handler)
        out_md = self.root / "hermes" / "HAKIMI_EVERGREEN_DIGEST.md"
        res1 = project_once(
            api_url=srv.url,
            token="tok-hermes",
            output_path=out_md,
            include_facts=True,
            readonly=True,
        )
        self.assertTrue(res1["changed"])
        self.assertTrue(res1["written"])
        content = out_md.read_text(encoding="utf-8")
        self.assertIn("## 活跃偏好与关键决策（双时态事实）", content)
        self.assertNotIn("TOP_SECRET_NEVER_PROJECT", content)
        self.assertNotIn("NO_HERMES_TEXT", content)
        self.assertNotIn("EVENT_CATEGORY_EXCLUDED", content)

        # Deterministic sort: heat=10 items come first, with higher updated_at (05 before 02)
        pos_05 = content.index("事实主题 05")
        pos_02 = content.index("事实主题 02")
        pos_17 = content.index("事实主题 17")
        self.assertLess(pos_05, pos_02)
        self.assertLess(pos_02, pos_17)
        # Capped at 15 items -> lowest 3 (00, 01, 03) are excluded!
        self.assertNotIn("事实主题 00", content)
        self.assertNotIn("事实主题 01", content)
        self.assertNotIn("事实主题 03", content)

        # Unchanged facts + notebook -> content_hash identical -> 0 disk writes!
        res2 = project_once(
            api_url=srv.url,
            token="tok-hermes",
            output_path=out_md,
            include_facts=True,
            readonly=True,
        )
        self.assertFalse(res2["changed"])
        self.assertFalse(res2["written"])

        # Updating a fact changes content_hash and triggers atomic rewrite!
        facts_box.append(
            {
                "id": "om_top_new",
                "category": "decision",
                "topic": "新增最高热决策",
                "text": "Hermes 自动投影双时态偏好与决策",
                "tags": [],
                "heat": 100,
                "updated_at": 9999.0,
            }
        )
        res3 = project_once(
            api_url=srv.url,
            token="tok-hermes",
            output_path=out_md,
            include_facts=True,
            readonly=True,
        )
        self.assertTrue(res3["changed"])
        self.assertTrue(res3["written"])
        self.assertIn("新增最高热决策", out_md.read_text(encoding="utf-8"))

        # Verify render_evergreen_digest gracefully handles unavailable / None facts_payload
        md_no_facts, _ = render_evergreen_digest({"entries": []}, facts_payload=None)
        self.assertNotIn("活跃偏好与关键决策", md_no_facts)


if __name__ == "__main__":
    unittest.main()
