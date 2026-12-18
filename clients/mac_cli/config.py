"""Configuration, safe file permissions, and legacy/unified mode resolution.

Pure Python 3.9+ standard library only.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLIENT_VERSION = "2.0.0"
DEFAULT_LAN_URL = "http://192.168.50.116:12150"
DEFAULT_MESH_URL = "http://100.64.0.1:12150"
DEFAULT_HTTPS_URL = "https://memory.boiser-tech.cloud"
DEFAULT_SSH_REMOTE_HOST = "DX4600-remote"
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_IGNORE_EXACT = ("test", "测试", "ping", "test connection")
RAMDISK_MNT_REL = Path(".gemini/antigravity/.ramdisk_mnt")
RAMDISK_SUBDIR_NAME = "hakimi_memory"

SOURCE_BADGES: dict[str, str] = {
    "antigravity_mac": "[AGY]",
    "antigravity_cloud": "[AGY-Cloud]",
    "qq_private": "[QQ]",
    "tg_private": "[TG]",
    "voice": "[Voice]",
    "hermes": "[Hermes]",
    "hakimi_surf": "[Surf]",
}


def source_badge_for(source_client: str | None) -> str:
    """Return canonical cross-client badge such as [AGY], [QQ], [Hermes]."""
    key = (source_client or "").strip().lower()
    if key in SOURCE_BADGES:
        return SOURCE_BADGES[key]
    if key.startswith("antigravity_cloud"):
        return "[AGY-Cloud]"
    if key.startswith("antigravity"):
        return "[AGY]"
    if key.startswith("qq"):
        return "[QQ]"
    if key.startswith("tg") or key.startswith("telegram"):
        return "[TG]"
    if key.startswith("voice"):
        return "[Voice]"
    if key.startswith("hermes"):
        return "[Hermes]"
    if key.startswith("openclaw"):
        return "[OpenClaw]"
    return "[Surf]"


def source_digest(source: str) -> str:
    """Compute SHA-256 hex digest matching legacy memory_manager.source_digest()."""
    return hashlib.sha256(str(source).encode("utf-8")).hexdigest()


def default_event_id(dedupe_key: str) -> str:
    """Compute deterministic mem_<32-hex> ID compatible with legacy and v1 API."""
    clean = str(dedupe_key).strip()
    if len(clean) == 64 and all(c in "0123456789abcdefABCDEF" for c in clean):
        return "mem_" + clean.lower()[:32]
    return "mem_" + hashlib.sha256(clean.encode("utf-8")).hexdigest()[:32]


def ensure_private_dir(path: Path) -> Path:
    """Create directory with 0700 permissions on POSIX."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        try:
            os.chmod(str(path), 0o700)
        except OSError:
            pass
    return path


def enforce_private_file(path: Path) -> None:
    """Ensure file permissions are 0600 on POSIX."""
    if os.name == "posix" and path.exists():
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass


def atomic_write_private(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with 0600 permissions inside a 0700 parent."""
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".hk-", suffix=".tmp", dir=str(path.parent))
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
        enforce_private_file(path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _normalize_mode(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if norm in ("unified", "legacy"):
        return norm
    return None


def _resolve_home_dir(env: Mapping[str, str] | None = None) -> Path:
    if env is not None:
        raw_home = (env.get("HOME") or "").strip()
        if raw_home:
            return Path(raw_home).expanduser().resolve()
    return Path.home().expanduser().resolve()


def default_cache_dir(env: Mapping[str, str] | None = None) -> Path:
    active_env = os.environ if env is None else env
    raw = (active_env.get("HAKIMI_MEMORY_CACHE_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (_resolve_home_dir(env) / ".hakimi-memory").resolve()


def default_unified_config_path(env: Mapping[str, str] | None = None) -> Path:
    active_env = os.environ if env is None else env
    raw = (active_env.get("HAKIMI_MEMORY_CONFIG") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return default_cache_dir(active_env) / "config.json"


def resolve_mode(
    *,
    legacy_config_path: str | Path | None = None,
    unified_config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve active memory-keeper mode ('legacy' or 'unified').

    Defaults strictly to 'legacy' unless explicitly opted into 'unified', and
    keeps isolated test invocations (setting MEMORY_KEEPER_HOME/CONFIG) from
    accidentally picking up the live ~/.hakimi-memory/config.json.
    """
    active_env = os.environ if env is None else env

    env_mode = _normalize_mode(active_env.get("MEMORY_KEEPER_MODE"))
    if env_mode is not None:
        return env_mode

    if unified_config_path is not None:
        u_mode = _normalize_mode(
            _read_json_dict(Path(unified_config_path).expanduser()).get("mode")
        )
        if u_mode is not None:
            return u_mode

    explicit_unified = (active_env.get("HAKIMI_MEMORY_CONFIG") or "").strip()
    if explicit_unified:
        u_mode = _normalize_mode(_read_json_dict(Path(explicit_unified).expanduser()).get("mode"))
        if u_mode is not None:
            return u_mode

    explicit_legacy_cfg = (
        str(legacy_config_path).strip()
        if legacy_config_path is not None
        else (active_env.get("MEMORY_KEEPER_CONFIG") or "").strip()
    )
    if explicit_legacy_cfg:
        l_mode = _normalize_mode(
            _read_json_dict(Path(explicit_legacy_cfg).expanduser()).get("mode")
        )
        return l_mode or "legacy"

    explicit_legacy_home = (active_env.get("MEMORY_KEEPER_HOME") or "").strip()
    default_legacy_home = (Path.home() / "Documents" / "Antigravity").expanduser().resolve()
    if explicit_legacy_home:
        home_path = Path(explicit_legacy_home).expanduser().resolve()
        if home_path != default_legacy_home:
            l_mode = _normalize_mode(_read_json_dict(home_path / "config.json").get("mode"))
            return l_mode or "legacy"

    # Standard live Mac invocation: inspect ~/.hakimi-memory/config.json first.
    live_unified = default_unified_config_path(active_env)
    if live_unified.is_file():
        u_mode = _normalize_mode(_read_json_dict(live_unified).get("mode"))
        if u_mode is not None:
            return u_mode

    live_legacy = default_legacy_home / "config.json"
    if live_legacy.is_file():
        l_mode = _normalize_mode(_read_json_dict(live_legacy).get("mode"))
        if l_mode is not None:
            return l_mode

    return "legacy"


def _as_float(value: Any, default: float, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, float(value)))


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


@dataclass
class ClientConfig:
    """Thin-client runtime configuration for 4-tier routing and local cache."""

    mode: str = "legacy"
    client_name: str = "antigravity_mac"
    lan_url: str = DEFAULT_LAN_URL
    mesh_url: str = ""
    https_url: str = DEFAULT_HTTPS_URL
    ssh_remote_host: str = ""
    token: str = ""
    token_env: str = "HAKIMI_MEMORY_TOKEN"
    token_file: str = ""
    cache_dir: Path = field(default_factory=default_cache_dir)
    ramdisk_dir: Path | None = None
    probe_timeout_ms: int = 150
    https_probe_timeout_ms: int = 2000
    route_cache_ttl_seconds: float = 60.0
    offline_cache_ttl_seconds: float = 15.0
    session_start_timeout_seconds: float = 1.5
    query_embed_timeout_ms: int = 850
    request_timeout_seconds: float = 4.0
    hot_cache_sync_interval_seconds: float = 300.0
    max_context_chars: int = 32000
    max_notebook_chars: int = 6000
    inject_recent: int = 20
    agy_capture_from: str = ""
    agy_capture_all_models: bool = False
    compact_history: bool = False
    timezone: str = DEFAULT_TIMEZONE
    ignore_exact_user_messages: list[str] = field(
        default_factory=lambda: list(DEFAULT_IGNORE_EXACT)
    )

    def resolve_token(self, env: Mapping[str, str] | None = None) -> str:
        """Resolve Bearer token without ever raising on missing secrets."""
        active_env = os.environ if env is None else env
        if self.token_env:
            from_env = (active_env.get(self.token_env) or "").strip()
            if from_env:
                return from_env
        if self.token.strip():
            return self.token.strip()
        candidates: list[Path] = []
        if self.token_file.strip():
            candidates.append(Path(self.token_file).expanduser())
        candidates.append(self.cache_dir / "token")
        for cand in candidates:
            try:
                if cand.is_file():
                    tok = cand.read_text(encoding="utf-8").strip()
                    if tok:
                        return tok
            except OSError:
                continue
        return ""

    def endpoints_fingerprint(self) -> str:
        raw = f"{self.lan_url.rstrip('/')}|{self.mesh_url.rstrip('/')}|{self.https_url.rstrip('/')}"
        if self.ssh_remote_host.strip():
            raw = f"{raw}|{self.ssh_remote_host.strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def to_safe_dict(self) -> dict[str, Any]:
        """Return diagnostic config dictionary with secret token redacted."""
        return {
            "mode": self.mode,
            "client_name": self.client_name,
            "endpoints": {
                "lan": self.lan_url,
                "mesh": self.mesh_url,
                "https": self.https_url,
                "ssh_remote": self.ssh_remote_host,
            },
            "token_configured": bool(self.resolve_token()),
            "cache_dir": str(self.cache_dir),
            "ramdisk_dir": str(self.ramdisk_dir) if self.ramdisk_dir is not None else None,
            "probe_timeout_ms": self.probe_timeout_ms,
            "https_probe_timeout_ms": self.https_probe_timeout_ms,
            "route_cache_ttl_seconds": self.route_cache_ttl_seconds,
            "session_start_timeout_seconds": self.session_start_timeout_seconds,
            "query_embed_timeout_ms": self.query_embed_timeout_ms,
            "request_timeout_seconds": self.request_timeout_seconds,
            "max_context_chars": self.max_context_chars,
            "max_notebook_chars": self.max_notebook_chars,
            "inject_recent": self.inject_recent,
            "timezone": self.timezone,
        }

    @classmethod
    def load(
        cls,
        config_path: str | Path | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> ClientConfig:
        active_env = os.environ if env is None else env
        home_dir = _resolve_home_dir(env)
        live_default_cache_dir = (home_dir / ".hakimi-memory").resolve()
        path = (
            Path(config_path).expanduser().resolve()
            if config_path is not None
            else default_unified_config_path(active_env)
        )
        data = _read_json_dict(path) if path.is_file() else {}
        endpoints = data.get("endpoints") if isinstance(data.get("endpoints"), dict) else {}

        cache_dir_raw = (active_env.get("HAKIMI_MEMORY_CACHE_DIR") or "").strip() or str(
            data.get("cache_dir") or ""
        ).strip()
        cache_dir = (
            Path(cache_dir_raw).expanduser().resolve()
            if cache_dir_raw
            else (path.parent if config_path is not None else default_cache_dir(active_env))
        )

        mode = (
            _normalize_mode(active_env.get("MEMORY_KEEPER_MODE"))
            or _normalize_mode(data.get("mode"))
            or "legacy"
        )

        is_default_live_config = (
            config_path is None
            and not (active_env.get("HAKIMI_MEMORY_CONFIG") or "").strip()
            and cache_dir == live_default_cache_dir
        )

        # Single-URL override (e.g. cloud sandbox or test mock server).
        single_url = (active_env.get("HAKIMI_MEMORY_URL") or "").strip()
        if single_url:
            lan_url = ""
            mesh_url = ""
            https_url = single_url.rstrip("/")
            ssh_remote_host = (
                str(active_env.get("HAKIMI_MEMORY_SSH_REMOTE") or "").strip()
                if "HAKIMI_MEMORY_SSH_REMOTE" in active_env
                else ""
            )
        else:
            lan_url = (
                (
                    active_env.get("HAKIMI_MEMORY_LAN_URL")
                    if "HAKIMI_MEMORY_LAN_URL" in active_env
                    else str(endpoints.get("lan", data.get("lan_url", DEFAULT_LAN_URL)))
                )
                .strip()
                .rstrip("/")
            )
            if "HAKIMI_MEMORY_MESH_URL" in active_env:
                mesh_url = str(active_env.get("HAKIMI_MEMORY_MESH_URL") or "").strip().rstrip("/")
            elif "mesh" in endpoints or "mesh_url" in data:
                raw_mesh = endpoints.get("mesh") if "mesh" in endpoints else data.get("mesh_url")
                if raw_mesh is None:
                    mesh_url = (
                        DEFAULT_MESH_URL if (mode == "unified" or is_default_live_config) else ""
                    )
                else:
                    mesh_url = str(raw_mesh).strip().rstrip("/")
            elif mode == "unified":
                mesh_url = DEFAULT_MESH_URL
            else:
                mesh_url = ""

            https_url = (
                (
                    active_env.get("HAKIMI_MEMORY_HTTPS_URL")
                    if "HAKIMI_MEMORY_HTTPS_URL" in active_env
                    else str(endpoints.get("https", data.get("https_url", DEFAULT_HTTPS_URL)))
                )
                .strip()
                .rstrip("/")
            )
            if "HAKIMI_MEMORY_SSH_REMOTE" in active_env:
                ssh_remote_host = str(active_env.get("HAKIMI_MEMORY_SSH_REMOTE") or "").strip()
            else:
                ssh_remote_host = str(
                    endpoints.get("ssh_remote", data.get("ssh_remote_host", "")) or ""
                ).strip()

        ramdisk_dir: Path | None = None
        if "HAKIMI_RAMDISK_DIR" in active_env:
            raw_rd = str(active_env.get("HAKIMI_RAMDISK_DIR") or "").strip()
            if raw_rd:
                ramdisk_dir = Path(raw_rd).expanduser().resolve()
        elif "ramdisk_dir" in data and data.get("ramdisk_dir") is not None:
            raw_rd = str(data.get("ramdisk_dir") or "").strip()
            if raw_rd:
                ramdisk_dir = Path(raw_rd).expanduser().resolve()
        elif (
            cache_dir == live_default_cache_dir
            and not (active_env.get("HAKIMI_MEMORY_CACHE_DIR") or "").strip()
        ):
            ramdisk_mnt = home_dir / RAMDISK_MNT_REL
            if ramdisk_mnt.exists() and ramdisk_mnt.is_dir() and not ramdisk_mnt.is_symlink():
                ramdisk_dir = (ramdisk_mnt / RAMDISK_SUBDIR_NAME).resolve()

        probe_ms = _as_int(data.get("probe_timeout_ms"), 150, 20, 5000)
        if active_env.get("HAKIMI_MEMORY_PROBE_TIMEOUT_MS"):
            try:
                probe_ms = _as_int(int(active_env["HAKIMI_MEMORY_PROBE_TIMEOUT_MS"]), 150, 20, 5000)
            except ValueError:
                pass

        https_probe_ms = _as_int(data.get("https_probe_timeout_ms"), max(probe_ms, 2000), 20, 5000)
        if active_env.get("HAKIMI_MEMORY_HTTPS_PROBE_TIMEOUT_MS"):
            try:
                https_probe_ms = _as_int(
                    int(active_env["HAKIMI_MEMORY_HTTPS_PROBE_TIMEOUT_MS"]),
                    https_probe_ms,
                    20,
                    5000,
                )
            except ValueError:
                pass

        session_timeout = _as_float(data.get("session_start_timeout_seconds"), 1.5, 0.1, 10.0)
        if active_env.get("HAKIMI_MEMORY_SESSION_TIMEOUT_S"):
            try:
                session_timeout = _as_float(
                    float(active_env["HAKIMI_MEMORY_SESSION_TIMEOUT_S"]), 1.5, 0.1, 10.0
                )
            except ValueError:
                pass

        query_embed_timeout_ms = _as_int(data.get("query_embed_timeout_ms"), 850, 50, 5000)

        ignored = data.get("ignore_exact_user_messages")
        ignore_list = (
            [str(x) for x in ignored if isinstance(x, str)]
            if isinstance(ignored, list)
            else list(DEFAULT_IGNORE_EXACT)
        )

        client_name = (
            (active_env.get("HAKIMI_MEMORY_CLIENT") or "").strip()
            or str(data.get("client_name") or "antigravity_mac").strip()
            or "antigravity_mac"
        )

        token_env = str(data.get("token_env") or "HAKIMI_MEMORY_TOKEN").strip()
        token_raw = str(data.get("token") or "").strip()
        token_file = str(data.get("token_file") or "").strip()

        return cls(
            mode=mode,
            client_name=client_name,
            lan_url=lan_url,
            mesh_url=mesh_url,
            https_url=https_url,
            ssh_remote_host=ssh_remote_host,
            token=token_raw,
            token_env=token_env,
            token_file=token_file,
            cache_dir=cache_dir,
            ramdisk_dir=ramdisk_dir,
            probe_timeout_ms=probe_ms,
            https_probe_timeout_ms=https_probe_ms,
            route_cache_ttl_seconds=_as_float(
                data.get("route_cache_ttl_seconds"), 300.0, 1.0, 3600.0
            ),
            offline_cache_ttl_seconds=_as_float(
                data.get("offline_cache_ttl_seconds"), 15.0, 1.0, 600.0
            ),
            session_start_timeout_seconds=session_timeout,
            query_embed_timeout_ms=query_embed_timeout_ms,
            request_timeout_seconds=_as_float(data.get("request_timeout_seconds"), 4.0, 0.2, 30.0),
            hot_cache_sync_interval_seconds=_as_float(
                data.get("hot_cache_sync_interval_seconds"), 300.0, 10.0, 86400.0
            ),
            max_context_chars=_as_int(data.get("max_context_chars"), 32000, 2048, 200000),
            max_notebook_chars=_as_int(data.get("max_notebook_chars"), 6000, 256, 50000),
            inject_recent=_as_int(data.get("inject_recent"), 20, 1, 50),
            agy_capture_from=str(data.get("agy_capture_from") or "").strip(),
            agy_capture_all_models=data.get("agy_capture_all_models") is True,
            compact_history=data.get("compact_history") is True,
            timezone=str(data.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE,
            ignore_exact_user_messages=copy.deepcopy(ignore_list),
        )
