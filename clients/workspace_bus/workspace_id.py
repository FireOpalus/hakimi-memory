"""Canonical workspace ID resolution and strict validation (stdlib only).

Note: git `origin` supplies a default workspace ID suggestion only, never an
authorization grant.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

ENV_WORKSPACE_ID = "HAKIMI_WORKSPACE_ID"
MIN_WORKSPACE_ID_LEN = 2
MAX_WORKSPACE_ID_LEN = 160

# Hosts whose repository paths are canonically case-insensitive by platform.
# All other git hosts (e.g. self-hosted GitLab/Gitea/custom SSH) preserve exact
# path case so distinct repos are never collapsed into one permission domain.
CASE_INSENSITIVE_GIT_HOSTS = frozenset({"github.com", "bitbucket.org"})

# Matches canonical IDs like `github.com/fireopalus/hakimi-memory`,
# `gitlab.example.com/Team/Repo`, or `local:Hakimi-Memory:a1b2c3d4e5f6`
# (compatible with V2 WorkspaceStoreManager).
_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")

# SCP-like git remote: `[user@]host:owner/repo[.git]` (excludes 1-char Windows drive letters).
_SCP_REMOTE_RE = re.compile(
    r"^(?:(?P<user>[^@/\s:]+)@)?(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]):(?P<path>[^?\s#]+)$"
)

_DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
    "ssh": 22,
    "git": 9418,
}


def validate_workspace_id(workspace_id: str) -> str:
    """Strictly validate an explicit or derived workspace ID (V2-compatible).

    Enforces length 2..160, allowed chars `[A-Za-z0-9._:/-]` starting with alphanumeric,
    and rejects control chars, whitespace, `..`, `.` path segments, `//`, `::`,
    leading/trailing `/` or `:`, and backslashes.
    """
    if not isinstance(workspace_id, str):
        raise ValueError("workspace_id must be a string")
    if not (MIN_WORKSPACE_ID_LEN <= len(workspace_id) <= MAX_WORKSPACE_ID_LEN):
        raise ValueError(
            f"workspace_id length must be between {MIN_WORKSPACE_ID_LEN} and {MAX_WORKSPACE_ID_LEN}"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in workspace_id):
        raise ValueError("workspace_id must not contain control characters")
    if ".." in workspace_id or workspace_id == ".":
        raise ValueError("workspace_id must not contain '..'")
    if "\\" in workspace_id or "//" in workspace_id or "::" in workspace_id:
        raise ValueError("workspace_id contains forbidden separators")
    if workspace_id.startswith(("/", ":")) or workspace_id.endswith(("/", ":")):
        raise ValueError("workspace_id must not start or end with '/' or ':'")
    if not _WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise ValueError(
            "workspace_id must start with alphanumeric and contain only [A-Za-z0-9._:/-]"
        )
    if any(seg in ("", ".", "..") for seg in workspace_id.split("/")):
        raise ValueError("workspace_id contains forbidden path segments")
    if "/" in workspace_id and not workspace_id.lower().startswith("local:"):
        host_part, path_part = workspace_id.split("/", 1)
        host_lower = host_part.lower()
        bare_host = host_lower.split(":", 1)[0]
        if bare_host in CASE_INSENSITIVE_GIT_HOSTS:
            return f"{host_lower}/{path_part.lower()}"
        return f"{host_lower}/{path_part}"
    return workspace_id


def _strip_dot_git(path: str) -> str:
    cleaned = path.strip().strip("/")
    while cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned


def normalize_git_remote(remote_url: str) -> str | None:
    """Normalize an SSH/HTTPS/git remote URL to canonical `host/owner/repo`.

    - Always lowercases the git host (stripping credentials, query/fragment,
      default ports, and trailing `.git`).
    - Lowercases the repository path ONLY for canonically case-insensitive hosts
      (`github.com`, `bitbucket.org`); preserves exact path case for all other hosts.
    - Returns None for local paths (`file://`, filesystem paths) or unparseable remotes.
    """
    raw = str(remote_url or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None

    hostname = ""
    host = ""
    path = ""

    if "://" in raw:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https", "ssh", "git", "git+https", "git+http", "git+ssh"):
            return None
        base_scheme = scheme.split("+")[-1]
        hostname = (parsed.hostname or "").strip().lower()
        if not hostname:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        if port is not None and _DEFAULT_PORTS.get(base_scheme) != port:
            host = f"{hostname}:{port}"
        else:
            host = hostname
        path = _strip_dot_git(parsed.path)
    else:
        match = _SCP_REMOTE_RE.match(raw)
        if not match:
            return None
        hostname = match.group("host").lower()
        host = hostname
        if "/" in host or "\\" in raw:
            return None
        path = _strip_dot_git(match.group("path"))

    if not host or not path:
        return None
    segments = [seg for seg in path.split("/") if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        return None

    normalized_path = "/".join(segments)
    if hostname in CASE_INSENSITIVE_GIT_HOSTS:
        normalized_path = normalized_path.lower()

    candidate = f"{host}/{normalized_path}"
    try:
        return validate_workspace_id(candidate)
    except ValueError:
        return None


def _safe_basename(realpath_str: str) -> str:
    base = Path(realpath_str).name or "workspace"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", base)
    cleaned = re.sub(r"\.{2,}", "-", cleaned)
    cleaned = cleaned.strip("._-")
    if not cleaned:
        cleaned = "workspace"
    return cleaned[:48]


def build_local_workspace_id(path: str | Path) -> str:
    """Build deterministic fallback ID `local:<safe-basename>:<sha256(realpath)[:12]>`.

    Preserves exact basename case so distinct local paths are not collapsed.
    """
    realpath_str = os.path.realpath(str(path))
    digest = hashlib.sha256(realpath_str.encode("utf-8")).hexdigest()[:12]
    safe = _safe_basename(realpath_str)
    return validate_workspace_id(f"local:{safe}:{digest}")


def _run_git(args: list[str], cwd: Path, timeout: float = 2.0) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out or None


def resolve_workspace_id(
    cwd: str | Path | None = None,
    *,
    workspace_id: str | None = None,
) -> str:
    """Resolve canonical workspace ID for the given working directory.

    Precedence:
    1. Explicit `workspace_id` argument (strictly validated).
    2. `HAKIMI_WORKSPACE_ID` environment variable (strictly validated).
    3. Git `origin` remote normalized to platform-aware `host/owner/repo`
       (default suggestion only, never an authorization grant).
    4. Local fallback `local:<safe-basename>:<sha256(realpath)[:12]>`.
    """
    if workspace_id is not None:
        return validate_workspace_id(workspace_id)

    env_ws = os.environ.get(ENV_WORKSPACE_ID)
    if env_ws is not None and env_ws != "":
        return validate_workspace_id(env_ws)

    target = Path(cwd) if cwd is not None else Path.cwd()
    if target.exists() and target.is_file():
        target = target.parent

    git_root = _run_git(["rev-parse", "--show-toplevel"], target) if target.exists() else None
    if git_root:
        root_path = Path(git_root)
        remote_url = _run_git(["remote", "get-url", "origin"], root_path)
        if remote_url:
            normalized = normalize_git_remote(remote_url)
            if normalized:
                return normalized
        return build_local_workspace_id(root_path)

    return build_local_workspace_id(target)
