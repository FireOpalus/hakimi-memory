"""Lightweight stdlib HTTP bridge from V1 local Workspace Bus to V2 Workspace Memory.

Aligned with the fixed V2 REST contract:
- POST /v1/workspaces/entries
- GET  /v1/workspaces/entries
- GET  /v1/workspaces/brief
- POST /v1/workspaces/recall
- POST /v1/workspaces/entries/{entry_id}/supersede

Workspace identity is sent strictly in the `X-Hakimi-Workspace` header (never in URL
or query params) and authentication in `Authorization: Bearer <token>`.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .redact import redact_text
from .store import HIGH_SIGNAL_KINDS, WorkspaceBus
from .workspace_id import validate_workspace_id

ENV_WORKSPACE_URL = "HAKIMI_WORKSPACE_URL"
ENV_WORKSPACE_TOKEN = "HAKIMI_WORKSPACE_TOKEN"
ENV_WORKSPACE_TIMEOUT = "HAKIMI_WORKSPACE_TIMEOUT"
ENV_WORKSPACE_SSH_REMOTE = "HAKIMI_WORKSPACE_SSH_REMOTE"

DEFAULT_V2_LAN_URL = "http://192.168.50.116:12150"
DEFAULT_V2_MESH_URL = "http://100.64.0.1:12150"
DEFAULT_V2_HTTPS_URL = "https://memory.boiser-tech.cloud"
DEFAULT_V2_SSH_REMOTE = "DX4600-remote"
AUTO_PROMOTE_KINDS: tuple[str, ...] = ("decision", "architecture", "pitfall")

WORKSPACE_HEADER = "X-Hakimi-Workspace"
DEFAULT_V2_ROUTE_PREFIX = "/v1/workspaces"
_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\Z")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}\Z")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RFC1918_192_168_NET = ipaddress.ip_network("192.168.0.0/16")
_V2_LAN_NEG_LOCK = threading.Lock()
_V2_LAN_NEG_CACHE: dict[tuple[str, str], float] = {}
_V2_LAN_NEG_TTL_S = 300.0

_V2_SSH_RELAY_SCRIPT = (
    "import base64,json,sys,urllib.error,urllib.request\n"
    'p=json.loads(sys.stdin.buffer.read().decode("utf-8"))\n'
    'b=p.get("body_b64")\n'
    "d=base64.b64decode(b) if isinstance(b,str) and b else None\n"
    'u=str(p.get("base_url") or "http://127.0.0.1:12150").rstrip("/")+str(p["path"])\n'
    'h=dict(p.get("headers") or {})\n'
    'r=urllib.request.Request(u,data=d,headers=h,method=str(p["method"]))\n'
    "o=urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    't=float(p.get("timeout") or 5.0)\n'
    'm=int(p.get("max_bytes") or 4194304)\n'
    "try:\n"
    " with o.open(r,timeout=t) as resp:\n"
    "  raw=resp.read(m+1)\n"
    '  st=int(getattr(resp,"status",200))\n'
    "except urllib.error.HTTPError as e:\n"
    " st=int(e.code)\n"
    " raw=e.read(min(m,16384))\n"
    'out={"status":st,"oversized":len(raw)>m,'
    '"body_b64":base64.b64encode(raw[:m]).decode("ascii")}\n'
    'sys.stdout.buffer.write(json.dumps(out).encode("utf-8"))\n'
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow HTTP redirects carrying Authorization or X-Hakimi-Workspace headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def _is_private_or_local_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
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


def _is_non_loopback_private_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
        ip = ipaddress.ip_address(host)
        return bool((ip.is_private or ip in _CGNAT_NET) and not ip.is_loopback)
    except ValueError:
        return False


def _detect_v2_udp_local_ip(host: str, port: int) -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, max(1, int(port))))
            return str(sock.getsockname()[0] or "").strip()
    except OSError:
        return ""


def _should_skip_v2_lan_url(base_url: str, *, now: float | None = None) -> tuple[bool, str]:
    """Return (should_skip, local_ip) for cross-/24 or negative-cached 192.168.x.x LAN URLs."""
    if os.environ.get("HAKIMI_FORCE_LAN_PROBE", "").strip() == "1":
        return False, ""
    clean = base_url.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(clean)
        host = (parsed.hostname or "").strip()
        port = parsed.port or (443 if (parsed.scheme or "").lower() == "https" else 80)
        target_ip = ipaddress.ip_address(host)
    except ValueError:
        return False, ""
    if not isinstance(target_ip, ipaddress.IPv4Address) or target_ip.is_loopback:
        return False, ""
    if not target_ip.is_private:
        return False, ""

    local_ip_str = _detect_v2_udp_local_ip(str(target_ip), port)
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
        return True, local_ip_str

    if local_ip_str:
        now_ts = time.time() if now is None else float(now)
        with _V2_LAN_NEG_LOCK:
            exp = _V2_LAN_NEG_CACHE.get((clean, local_ip_str), 0.0)
            if exp > now_ts:
                return True, local_ip_str
            _V2_LAN_NEG_CACHE.pop((clean, local_ip_str), None)
    return False, local_ip_str


def _record_v2_lan_failure(base_url: str, local_ip: str, *, now: float | None = None) -> None:
    if not local_ip or os.environ.get("HAKIMI_FORCE_LAN_PROBE", "").strip() == "1":
        return
    clean = base_url.strip().rstrip("/")
    try:
        ip = ipaddress.ip_address((urllib.parse.urlsplit(clean).hostname or "").strip())
    except ValueError:
        return
    if not isinstance(ip, ipaddress.IPv4Address) or ip.is_loopback or not ip.is_private:
        return
    now_ts = time.time() if now is None else float(now)
    with _V2_LAN_NEG_LOCK:
        _V2_LAN_NEG_CACHE[(clean, local_ip)] = now_ts + _V2_LAN_NEG_TTL_S


def clear_v2_lan_negative_cache() -> None:
    with _V2_LAN_NEG_LOCK:
        _V2_LAN_NEG_CACHE.clear()


def _validate_http_url(raw_url: str) -> str:
    clean = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise V2BridgeError(
            0,
            "invalid_base_url",
            "HAKIMI_WORKSPACE_URL must be an http:// or https:// URL",
        )
    return clean


class V2BridgeError(RuntimeError):
    """Structured HTTP / config error from the V2 Workspace Bridge (never leaks token)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"[{self.status}:{self.code}] {self.message}")


def load_token_from_file(path: str | Path) -> str:
    """Read a Bearer token from a local file without passing credentials via CLI argv."""
    token_path = Path(path).expanduser()
    if token_path.is_symlink():
        raise V2BridgeError(0, "invalid_token_file", "Token file must not be a symlink")
    try:
        raw = token_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise V2BridgeError(0, "invalid_token_file", f"Unable to read token file: {exc}") from None
    token = raw.strip()
    if not token:
        raise V2BridgeError(0, "missing_token", "Token file is empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise V2BridgeError(0, "invalid_token_file", "Token file contains control characters")
    return token


def _validate_entry_id(entry_id: str) -> str:
    if not isinstance(entry_id, str) or ".." in entry_id or not _ENTRY_ID_RE.fullmatch(entry_id):
        raise ValueError("entry_id must match ^[A-Za-z0-9._-]{1,128}$ without '..'")
    return entry_id


@dataclass(frozen=True)
class V2BridgeConfig:
    """Configuration for the optional V2 remote Workspace Memory bridge."""

    base_url: str = ""
    token: str = field(default="", repr=False)
    timeout: float = 10.0
    route_prefix: str = DEFAULT_V2_ROUTE_PREFIX
    candidate_urls: tuple[str, ...] = ()
    ssh_remote_host: str = ""

    @property
    def enabled(self) -> bool:
        has_endpoint = bool(
            self.base_url.strip() or self.candidate_urls or self.ssh_remote_host.strip()
        )
        return bool(has_endpoint and self.token.strip())

    def normalized_base_url(self) -> str:
        raw = self.base_url.strip().rstrip("/")
        if raw:
            return _validate_http_url(raw)
        for cand in self.candidate_urls:
            if cand.strip():
                return _validate_http_url(cand)
        raise V2BridgeError(0, "bridge_unconfigured", f"{ENV_WORKSPACE_URL} is not configured")

    def normalized_candidate_urls(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        sources: Sequence[str] = (
            self.candidate_urls
            if self.candidate_urls
            else ((self.base_url,) if self.base_url.strip() else ())
        )
        for item in sources:
            if not item or not item.strip():
                continue
            norm = _validate_http_url(item)
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
        return out

    @classmethod
    def from_env(
        cls,
        *,
        base_url: str | None = None,
        token_file: str | Path | None = None,
        route_prefix: str = DEFAULT_V2_ROUTE_PREFIX,
        use_owner_token: bool = False,
        env: Mapping[str, str] | None = None,
        home_dir: str | Path | None = None,
    ) -> V2BridgeConfig:
        active_env = os.environ if env is None else env
        if home_dir is not None:
            home = Path(home_dir).expanduser().resolve()
        elif (active_env.get("HOME") or "").strip():
            home = Path(active_env["HOME"]).expanduser().resolve()
        else:
            home = Path.home().expanduser().resolve()

        hm_dir = (
            Path(active_env["HAKIMI_MEMORY_CACHE_DIR"]).expanduser().resolve()
            if (active_env.get("HAKIMI_MEMORY_CACHE_DIR") or "").strip()
            else (home / ".hakimi-memory")
        )

        explicit_url = (
            base_url.strip()
            if base_url is not None and base_url.strip()
            else (active_env.get(ENV_WORKSPACE_URL) or "").strip()
        )

        if token_file is not None and str(token_file).strip():
            resolved_token = load_token_from_file(token_file)
        elif not use_owner_token and (active_env.get(ENV_WORKSPACE_TOKEN) or "").strip():
            resolved_token = (active_env.get(ENV_WORKSPACE_TOKEN) or "").strip()
        elif use_owner_token and (active_env.get("HAKIMI_MEMORY_TOKEN") or "").strip():
            resolved_token = (active_env.get("HAKIMI_MEMORY_TOKEN") or "").strip()
        else:
            resolved_token = ""
            tok_name = "token" if use_owner_token else "workspace_token"
            auto_tok_path = hm_dir / tok_name
            if (
                auto_tok_path.exists()
                and auto_tok_path.is_file()
                and not auto_tok_path.is_symlink()
            ):
                try:
                    resolved_token = load_token_from_file(auto_tok_path)
                except V2BridgeError:
                    resolved_token = ""

        candidates: list[str] = []
        ssh_remote = ""

        if explicit_url:
            clean_explicit = explicit_url.rstrip("/")
            candidates = [clean_explicit]
            resolved_url = clean_explicit
            if ENV_WORKSPACE_SSH_REMOTE in active_env:
                ssh_remote = (active_env.get(ENV_WORKSPACE_SSH_REMOTE) or "").strip()
        else:
            single_mem_url = (active_env.get("HAKIMI_MEMORY_URL") or "").strip().rstrip("/")
            if single_mem_url.startswith(("http://", "https://")):
                candidates = [single_mem_url]
                if ENV_WORKSPACE_SSH_REMOTE in active_env:
                    ssh_remote = (active_env.get(ENV_WORKSPACE_SSH_REMOTE) or "").strip()
            else:
                raw_cfg: dict[str, Any] = {}
                cfg_path = (
                    Path(active_env["HAKIMI_MEMORY_CONFIG"]).expanduser()
                    if (active_env.get("HAKIMI_MEMORY_CONFIG") or "").strip()
                    else (hm_dir / "config.json")
                )
                if cfg_path.exists() and cfg_path.is_file() and not cfg_path.is_symlink():
                    try:
                        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            raw_cfg = loaded
                    except (OSError, ValueError, UnicodeError):
                        raw_cfg = {}
                endpoints = (
                    raw_cfg.get("endpoints") if isinstance(raw_cfg.get("endpoints"), dict) else {}
                )

                def _add_cand(raw_val: Any) -> None:
                    val = str(raw_val or "").strip().rstrip("/")
                    if val.startswith(("http://", "https://")) and val not in candidates:
                        candidates.append(val)

                # Prefer warm valid route_cache URL first when present.
                now_ts = time.time()
                for rc_path in (
                    home / ".gemini/antigravity/.ramdisk_mnt/hakimi_memory/route_cache.json",
                    hm_dir / "route_cache.json",
                ):
                    if rc_path.exists() and rc_path.is_file() and not rc_path.is_symlink():
                        try:
                            rc_obj = json.loads(rc_path.read_text(encoding="utf-8"))
                            exp = rc_obj.get("expires_at")
                            rc_url = str(rc_obj.get("url") or rc_obj.get("base_url") or "").strip()
                            if (
                                exp is None
                                or (isinstance(exp, (int, float)) and float(exp) > now_ts)
                            ) and rc_url.startswith(("http://", "https://")):
                                _add_cand(rc_url)
                                break
                        except (OSError, ValueError, UnicodeError, AttributeError):
                            continue

                # Configured endpoints from env / ~/.hakimi-memory/config.json + DX4600 defaults.
                for env_k, ep_k, top_k, default_u in (
                    ("HAKIMI_MEMORY_LAN_URL", "lan", "lan_url", DEFAULT_V2_LAN_URL),
                    ("HAKIMI_MEMORY_MESH_URL", "mesh", "mesh_url", DEFAULT_V2_MESH_URL),
                    ("HAKIMI_MEMORY_HTTPS_URL", "https", "https_url", DEFAULT_V2_HTTPS_URL),
                ):
                    if env_k in active_env:
                        _add_cand(active_env.get(env_k))
                    elif ep_k in endpoints and str(endpoints.get(ep_k) or "").strip():
                        _add_cand(endpoints.get(ep_k))
                    elif top_k in raw_cfg and str(raw_cfg.get(top_k) or "").strip():
                        _add_cand(raw_cfg.get(top_k))
                    elif ep_k in endpoints and endpoints.get(ep_k) == "" and ep_k != "mesh":
                        # Respect explicit empty lan/https disable; still allow mesh default.
                        continue
                    else:
                        _add_cand(default_u)

                if "public" in endpoints:
                    _add_cand(endpoints.get("public"))

                if ENV_WORKSPACE_SSH_REMOTE in active_env:
                    ssh_remote = str(active_env.get(ENV_WORKSPACE_SSH_REMOTE) or "").strip()
                elif "HAKIMI_MEMORY_SSH_REMOTE" in active_env:
                    ssh_remote = str(active_env.get("HAKIMI_MEMORY_SSH_REMOTE") or "").strip()
                elif "ssh_remote" in endpoints:
                    ssh_remote = str(endpoints.get("ssh_remote") or "").strip()
                elif "ssh_remote_host" in raw_cfg:
                    ssh_remote = str(raw_cfg.get("ssh_remote_host") or "").strip()
                else:
                    ssh_remote = DEFAULT_V2_SSH_REMOTE

            resolved_url = candidates[0] if candidates else ""

        raw_timeout = (active_env.get(ENV_WORKSPACE_TIMEOUT) or "").strip()
        timeout = 10.0
        if raw_timeout:
            try:
                parsed = float(raw_timeout)
                if math.isfinite(parsed) and parsed > 0:
                    timeout = min(parsed, 120.0)
            except ValueError:
                pass
        return cls(
            base_url=resolved_url,
            token=resolved_token,
            timeout=timeout,
            route_prefix=route_prefix,
            candidate_urls=tuple(candidates),
            ssh_remote_host=ssh_remote,
        )


class V2WorkspaceBridge:
    """Stdlib-only JSON HTTP client for promoting/pulling V2 Workspace Memory."""

    def __init__(self, config: V2BridgeConfig | None = None) -> None:
        self.config = config if config is not None else V2BridgeConfig.from_env()

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def endpoint_url(self, suffix: str) -> str:
        """Build fixed V2 endpoint URL (never embeds workspace_id in URL path)."""
        base = self.config.normalized_base_url()
        prefix = "/" + self.config.route_prefix.strip("/")
        clean_suffix = "/" + suffix.lstrip("/") if suffix else ""
        return f"{base}{prefix}{clean_suffix}"

    def _build_url(self, base: str, suffix: str, query: dict[str, Any] | None = None) -> str:
        prefix = "/" + self.config.route_prefix.strip("/")
        clean_suffix = "/" + suffix.lstrip("/") if suffix else ""
        full_url = f"{base.rstrip('/')}{prefix}{clean_suffix}"
        if query:
            filtered = {k: v for k, v in query.items() if v is not None and v != ""}
            if filtered:
                full_url = f"{full_url}?{urllib.parse.urlencode(filtered)}"
        return full_url

    def _build_opener(self, url: str) -> urllib.request.OpenerDirector:
        handlers: list[Any] = [_NoRedirectHandler()]
        if _is_private_or_local_url(url):
            handlers.append(urllib.request.ProxyHandler({}))
        if url.lower().startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        return urllib.request.build_opener(*handlers)

    def _fast_probe_private_tier(self, base_url: str, *, local_ip: str) -> bool:
        probe_url = base_url.rstrip("/") + "/v1/healthz"
        req = urllib.request.Request(
            probe_url,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": "hakimi-workspace-bus/0.2.0"},
        )
        opener = self._build_opener(probe_url)
        try:
            with opener.open(req, timeout=min(self.config.timeout, 0.25)) as resp:
                raw = resp.read(4096)
                if int(getattr(resp, "status", 200)) != 200:
                    _record_v2_lan_failure(base_url, local_ip)
                    return False
                obj = json.loads(raw.decode("utf-8", errors="replace"))
                ok = isinstance(obj, dict) and obj.get("status") == "ok"
                if not ok:
                    _record_v2_lan_failure(base_url, local_ip)
                return ok
        except Exception:
            _record_v2_lan_failure(base_url, local_ip)
            return False

    def _parse_http_error(self, status_code: int, err_body: str) -> V2BridgeError:
        code = "http_error"
        msg = f"HTTP {status_code}"
        try:
            err_json = json.loads(err_body)
            if isinstance(err_json, dict):
                err_obj = err_json.get("error")
                if isinstance(err_obj, dict):
                    code = str(err_obj.get("code") or code)
                    msg = str(err_obj.get("message") or msg)
                elif err_json.get("detail"):
                    msg = str(err_json["detail"])
        except ValueError:
            if err_body:
                msg = redact_text(err_body)
        return V2BridgeError(status_code, code, redact_text(msg))

    def _request_via_ssh(
        self,
        ssh_host: str,
        method: str,
        path_with_query: str,
        *,
        headers: dict[str, str],
        data: bytes | None,
    ) -> dict[str, Any]:
        clean_host = ssh_host.strip()
        if not clean_host or not _SSH_HOST_RE.fullmatch(clean_host):
            raise V2BridgeError(0, "invalid_ssh_host", "Invalid SSH remote host alias")
        stdin_payload: dict[str, Any] = {
            "base_url": "http://127.0.0.1:12150",
            "method": method.upper(),
            "path": path_with_query,
            "headers": dict(headers),
            "timeout": round(max(0.5, float(self.config.timeout)), 3),
            "max_bytes": 4 * 1024 * 1024,
        }
        if data is not None:
            stdin_payload["body_b64"] = base64.b64encode(data).decode("ascii")
        cmd = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=3",
            clean_host,
            f"python3 -c '{_V2_SSH_RELAY_SCRIPT}'",
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=json.dumps(stdin_payload, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                timeout=max(1.0, float(self.config.timeout)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise V2BridgeError(0, "ssh_timeout", "SSH relay timed out") from None
        except OSError as exc:
            raise V2BridgeError(0, "ssh_error", redact_text(str(exc))) from None

        if proc.returncode != 0:
            raise V2BridgeError(0, "ssh_error", f"SSH relay exited with code {proc.returncode}")
        try:
            env_obj = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        except ValueError:
            raise V2BridgeError(502, "ssh_bad_response", "Invalid JSON from SSH relay") from None
        if not isinstance(env_obj, dict) or not isinstance(env_obj.get("status"), int):
            raise V2BridgeError(502, "ssh_bad_response", "Malformed SSH relay envelope")
        if env_obj.get("oversized"):
            raise V2BridgeError(502, "oversized", "Response exceeded maximum size")
        status = int(env_obj["status"])
        if isinstance(env_obj.get("body_b64"), str):
            raw_text = base64.b64decode(env_obj["body_b64"]).decode("utf-8", errors="replace")
        elif isinstance(env_obj.get("body"), str):
            raw_text = env_obj["body"]
        elif isinstance(env_obj.get("body"), dict):
            raw_text = json.dumps(env_obj["body"], ensure_ascii=False)
        else:
            raw_text = ""
        if status >= 300:
            raise self._parse_http_error(status, raw_text[:512])
        if not raw_text.strip():
            return {}
        parsed = json.loads(raw_text)
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def _request_json(
        self,
        method: str,
        suffix: str,
        *,
        workspace_id: str,
        payload: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_ws = validate_workspace_id(workspace_id)
        token = self.config.token.strip()
        if not token:
            raise V2BridgeError(0, "missing_token", f"{ENV_WORKSPACE_TOKEN} is not configured")

        candidates = self.config.normalized_candidate_urls()
        ssh_host = self.config.ssh_remote_host.strip()
        if not candidates and not ssh_host:
            raise V2BridgeError(0, "bridge_unconfigured", f"{ENV_WORKSPACE_URL} is not configured")

        data: bytes | None = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            WORKSPACE_HEADER: clean_ws,
            "User-Agent": "hakimi-workspace-bus/0.2.0",
        }
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        multi_tier = len(candidates) > 1 or bool(ssh_host)
        last_err: V2BridgeError | None = None

        for base in candidates:
            skip_lan, local_ip = _should_skip_v2_lan_url(base)
            if skip_lan:
                last_err = V2BridgeError(0, "lan_subnet_skipped", f"Skipped unreachable LAN {base}")
                continue
            if multi_tier and _is_non_loopback_private_url(base):
                if not self._fast_probe_private_tier(base, local_ip=local_ip):
                    last_err = V2BridgeError(
                        0, "private_tier_unreachable", f"Fast probe failed for {base}"
                    )
                    continue

            full_url = self._build_url(base, suffix, query=query)
            req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
            opener = self._build_opener(full_url)
            try:
                with opener.open(req, timeout=self.config.timeout) as resp:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    if not raw_body.strip():
                        return {}
                    parsed = json.loads(raw_body)
                    return parsed if isinstance(parsed, dict) else {"data": parsed}
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:512]
                except OSError:
                    pass
                http_err = self._parse_http_error(int(exc.code), err_body)
                if int(exc.code) not in (429, 500, 502, 503, 504):
                    raise http_err from None
                last_err = http_err
            except urllib.error.URLError as exc:
                if local_ip:
                    _record_v2_lan_failure(base, local_ip)
                last_err = V2BridgeError(0, "network_error", redact_text(str(exc.reason)))
            except (OSError, ValueError) as exc:
                if local_ip:
                    _record_v2_lan_failure(base, local_ip)
                last_err = V2BridgeError(0, "client_error", redact_text(str(exc)))

        if ssh_host:
            path_with_query = self._build_url("", suffix, query=query)
            try:
                return self._request_via_ssh(
                    ssh_host,
                    method,
                    path_with_query,
                    headers=headers,
                    data=data,
                )
            except V2BridgeError as exc:
                last_err = exc
                if exc.status and exc.status not in (429, 500, 502, 503, 504):
                    raise

        if last_err is not None:
            raise last_err
        raise V2BridgeError(0, "network_error", "All V2 Workspace Memory endpoints unreachable")

    def record_entry(self, workspace_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/workspaces/entries with `X-Hakimi-Workspace` header."""
        return self._request_json("POST", "entries", workspace_id=workspace_id, payload=entry)

    def list_entries(
        self,
        workspace_id: str,
        *,
        after_seq: int = 0,
        kind: str | None = None,
        harness: str | None = None,
        include_superseded: bool = False,
        limit: int = 30,
    ) -> dict[str, Any]:
        """GET /v1/workspaces/entries with `X-Hakimi-Workspace` header."""
        query: dict[str, Any] = {
            "after_seq": after_seq,
            "kind": kind,
            "harness": harness,
            "limit": limit,
        }
        if include_superseded:
            query["include_superseded"] = "true"
        return self._request_json("GET", "entries", workspace_id=workspace_id, query=query)

    def recall(
        self,
        workspace_id: str,
        *,
        query: str,
        kinds: Sequence[str] | None = None,
        harness: str | None = None,
        include_superseded: bool = False,
        limit: int = 10,
    ) -> dict[str, Any]:
        """POST /v1/workspaces/recall with `X-Hakimi-Workspace` header."""
        body: dict[str, Any] = {"query": query, "limit": limit}
        if kinds is not None:
            if isinstance(kinds, (str, bytes)):
                raise ValueError("kinds must be a sequence of strings, not a bare string")
            if kinds:
                body["kinds"] = list(kinds)
        if harness:
            body["harness"] = harness
        if include_superseded:
            body["include_superseded"] = True
        return self._request_json("POST", "recall", workspace_id=workspace_id, payload=body)

    def brief(
        self,
        workspace_id: str,
        *,
        limit_decisions: int | None = None,
        limit_recent: int | None = None,
    ) -> dict[str, Any]:
        """GET /v1/workspaces/brief with `X-Hakimi-Workspace` header."""
        query: dict[str, Any] = {}
        if limit_decisions is not None:
            query["limit_decisions"] = limit_decisions
        if limit_recent is not None:
            query["limit_recent"] = limit_recent
        return self._request_json("GET", "brief", workspace_id=workspace_id, query=query or None)

    def supersede_entry(
        self,
        workspace_id: str,
        entry_id: str,
        *,
        superseded_by: str,
        harness: str = "",
    ) -> dict[str, Any]:
        """POST /v1/workspaces/entries/{entry_id}/supersede with `X-Hakimi-Workspace` header."""
        clean_entry_id = _validate_entry_id(entry_id)
        body: dict[str, Any] = {"superseded_by": superseded_by}
        if harness:
            body["harness"] = harness
        return self._request_json(
            "POST",
            f"entries/{clean_entry_id}/supersede",
            workspace_id=workspace_id,
            payload=body,
        )

    def promote_bus_messages(
        self,
        bus: WorkspaceBus,
        *,
        kinds: Sequence[str] = HIGH_SIGNAL_KINDS,
        limit: int = 50,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Promote unpromoted V1 bus messages to V2 and mark succeeded ones promoted."""
        if isinstance(kinds, (str, bytes)):
            raise ValueError("kinds must be a sequence of strings, not a bare string")
        allowed_kinds = set(kinds)
        batch = bus.read(since=0, limit=limit, unpromoted_only=True)

        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for msg in batch["messages"]:
            if allowed_kinds and msg["kind"] not in allowed_kinds:
                continue
            payload = {
                "kind": msg["kind"],
                "harness": msg["harness"],
                "summary": redact_text(msg["summary"]),
                "body": redact_text(msg["body"]),
                "files": msg["files"],
                "commit_sha": msg["commit_sha"],
                "tags": [redact_text(str(t)) for t in (msg.get("tags") or [])],
                "conversation_id": msg["conversation_id"],
                "refs": [redact_text(str(r)) for r in (msg.get("refs") or [])],
                "dedupe_key": msg["dedupe_key"] or f"bus:{msg['id']}",
            }
            candidates.append((msg, payload))

        if dry_run:
            return {
                "workspace_id": bus.workspace_id,
                "dry_run": True,
                "candidate_count": len(candidates),
                "candidates": [
                    {
                        "id": msg["id"],
                        "seq": msg["seq"],
                        "kind": msg["kind"],
                        "harness": msg["harness"],
                        "summary": payload["summary"],
                        "dedupe_key": payload["dedupe_key"],
                    }
                    for msg, payload in candidates
                ],
                "promoted_count": 0,
                "promoted_ids": [],
                "failed": [],
            }

        if not self.enabled:
            raise V2BridgeError(
                0,
                "bridge_unconfigured",
                f"Set {ENV_WORKSPACE_URL} and {ENV_WORKSPACE_TOKEN} (or --token-file) to promote",
            )

        promoted_ids: list[str] = []
        failed: list[dict[str, Any]] = []
        for msg, payload in candidates:
            try:
                self.record_entry(bus.workspace_id, payload)
                promoted_ids.append(msg["id"])
            except V2BridgeError as exc:
                failed.append(
                    {
                        "id": msg["id"],
                        "status": exc.status,
                        "code": exc.code,
                        "message": exc.message,
                    }
                )

        if promoted_ids:
            bus.mark_promoted(promoted_ids)

        return {
            "workspace_id": bus.workspace_id,
            "dry_run": False,
            "candidate_count": len(candidates),
            "promoted_count": len(promoted_ids),
            "promoted_ids": promoted_ids,
            "failed": failed,
        }


def workspace_brief_cache_filename(workspace_id: str) -> str:
    clean_ws = validate_workspace_id(workspace_id)
    ws_hash = hashlib.sha256(clean_ws.encode("utf-8")).hexdigest()
    return f"workspace_brief_{ws_hash[:12]}.json"


def _atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    parent = path.parent
    if parent.is_symlink():
        raise ValueError(f"symlink_forbidden:{parent}")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        try:
            os.chmod(str(parent), 0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=".wsbrief-", suffix=".tmp", dir=str(parent))
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
        if os.name == "posix":
            try:
                os.chmod(str(path), 0o600)
            except OSError:
                pass
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _extract_cards_from_v2_brief(remote_brief: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(remote_brief, dict):
        return []
    cards: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for list_key in ("active_decisions", "decisions", "cards", "recent_entries", "items"):
        raw_list = remote_brief.get(list_key)
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "decision").strip()
            if kind not in AUTO_PROMOTE_KINDS:
                continue
            summary = redact_text(str(item.get("summary") or "").strip())
            if not summary:
                continue
            dkey = str(item.get("dedupe_key") or item.get("id") or f"{kind}:{summary}")
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            cards.append(
                {
                    "id": str(item.get("id") or ""),
                    "kind": kind,
                    "harness": str(item.get("harness") or ""),
                    "summary": summary[:300],
                    "body": redact_text(str(item.get("body") or "").strip())[:400],
                    "files": [str(f) for f in (item.get("files") or [])[:6] if str(f).strip()],
                    "tags": [
                        redact_text(str(t)) for t in (item.get("tags") or [])[:6] if str(t).strip()
                    ],
                    "dedupe_key": dkey,
                    "updated_at": float(item.get("updated_at") or item.get("created_at") or 0.0),
                    "source": "v2",
                }
            )
    return cards


def resolve_default_brief_cache_dir(
    bus: WorkspaceBus, *, cache_dir: str | Path | None = None
) -> Path | None:
    if cache_dir is not None and str(cache_dir).strip():
        return Path(cache_dir).expanduser().resolve()
    if bus.storage_mode == "ramdisk" and bus.ramdisk_available:
        ramdisk_mnt = bus.bus_dir.parent
        if ramdisk_mnt.exists() and ramdisk_mnt.is_dir() and not ramdisk_mnt.is_symlink():
            return (ramdisk_mnt / "hakimi_memory" / "workspaces").resolve()
    if bus.writable:
        return (bus.bus_dir / "workspaces").resolve()
    return None


def auto_promote_workspace(
    bus: WorkspaceBus,
    bridge: V2WorkspaceBridge,
    *,
    kinds: Sequence[str] = AUTO_PROMOTE_KINDS,
    limit: int = 50,
    dry_run: bool = False,
    brief_cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently promote high-signal cards to V2, cache brief in RamDisk, never fail offline."""
    ws_id = validate_workspace_id(bus.workspace_id)
    ws_hash = hashlib.sha256(ws_id.encode("utf-8")).hexdigest()
    cache_folder = resolve_default_brief_cache_dir(bus, cache_dir=brief_cache_dir)
    cache_path = (cache_folder / workspace_brief_cache_filename(ws_id)) if cache_folder else None

    dry_res = bridge.promote_bus_messages(bus, kinds=kinds, limit=limit, dry_run=True)
    if dry_run:
        return {
            **dry_res,
            "offline": not bridge.enabled,
            "brief_cached": False,
            "brief_cache_path": str(cache_path) if cache_path else None,
        }

    offline = False
    error_code = ""
    error_message = ""
    promoted_count = 0
    promoted_ids: list[str] = []
    failed: list[dict[str, Any]] = []

    if bridge.enabled:
        if dry_res["candidate_count"] > 0:
            try:
                prom = bridge.promote_bus_messages(bus, kinds=kinds, limit=limit, dry_run=False)
                promoted_count = int(prom.get("promoted_count", 0))
                promoted_ids = list(prom.get("promoted_ids") or [])
                failed = list(prom.get("failed") or [])
                if failed and promoted_count == 0:
                    offline = True
                    error_code = str(failed[0].get("code") or "promote_failed")
                    error_message = str(failed[0].get("message") or "")
            except V2BridgeError as exc:
                offline = True
                error_code = exc.code
                error_message = exc.message
    else:
        offline = True
        error_code = "bridge_unconfigured"

    remote_brief: dict[str, Any] | None = None
    if bridge.enabled and not offline:
        try:
            remote_brief = bridge.brief(ws_id, limit_decisions=8, limit_recent=8)
        except V2BridgeError as exc:
            offline = True
            error_code = error_code or exc.code
            error_message = error_message or exc.message

    # Preserve previously cached remote_brief when offline so decisions survive network drops.
    if (
        remote_brief is None
        and cache_path is not None
        and cache_path.is_file()
        and not cache_path.is_symlink()
    ):
        try:
            prev_cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(prev_cached, dict) and isinstance(prev_cached.get("remote_brief"), dict):
                remote_brief = prev_cached["remote_brief"]
        except (OSError, ValueError, UnicodeError):
            remote_brief = None

    merged_cards: list[dict[str, Any]] = []
    seen_card_keys: set[str] = set()

    local_batch = bus.read(since=0, limit=max(limit, 50), tail=True)
    for msg in reversed(local_batch.get("messages") or []):
        if msg.get("kind") not in set(kinds):
            continue
        summary = redact_text(str(msg.get("summary") or "").strip())
        if not summary:
            continue
        dkey = str(msg.get("dedupe_key") or f"bus:{msg.get('id')}")
        sig = f"{msg.get('kind')}:{summary}"
        if dkey in seen_card_keys or sig in seen_card_keys:
            continue
        seen_card_keys.add(dkey)
        seen_card_keys.add(sig)
        merged_cards.append(
            {
                "id": str(msg.get("id") or ""),
                "kind": str(msg.get("kind") or "decision"),
                "harness": str(msg.get("harness") or ""),
                "summary": summary[:300],
                "body": redact_text(str(msg.get("body") or "").strip())[:400],
                "files": [str(f) for f in (msg.get("files") or [])[:6] if str(f).strip()],
                "tags": [
                    redact_text(str(t)) for t in (msg.get("tags") or [])[:6] if str(t).strip()
                ],
                "dedupe_key": dkey,
                "updated_at": float(msg.get("created_at") or 0.0),
                "source": "local_bus",
            }
        )

    for v2_card in _extract_cards_from_v2_brief(remote_brief):
        dkey = str(v2_card.get("dedupe_key") or "")
        sig = f"{v2_card.get('kind')}:{v2_card.get('summary')}"
        if (dkey and dkey in seen_card_keys) or sig in seen_card_keys:
            continue
        if dkey:
            seen_card_keys.add(dkey)
        seen_card_keys.add(sig)
        merged_cards.append(v2_card)

    brief_cached = False
    if cache_path is not None:
        cache_obj = {
            "workspace_id": ws_id,
            "workspace_hash": ws_hash,
            "updated_at": time.time(),
            "online": not offline,
            "local_cursor": int(local_batch.get("cursor") or 0),
            "cards": merged_cards[:12],
            "remote_brief": remote_brief,
        }
        try:
            _atomic_write_private_json(cache_path, cache_obj)
            brief_cached = True
        except (OSError, ValueError):
            brief_cached = False

    result: dict[str, Any] = {
        "workspace_id": ws_id,
        "workspace_hash_short": ws_hash[:12],
        "dry_run": False,
        "offline": offline,
        "candidate_count": int(dry_res["candidate_count"]),
        "promoted_count": promoted_count,
        "promoted_ids": promoted_ids,
        "failed": failed,
        "brief_cached": brief_cached,
        "brief_cache_path": str(cache_path) if cache_path and brief_cached else None,
        "cached_cards_count": len(merged_cards[:12]),
    }
    if error_code:
        result["fallback_reason"] = error_code
    if error_message:
        result["fallback_detail"] = error_message
    return result
