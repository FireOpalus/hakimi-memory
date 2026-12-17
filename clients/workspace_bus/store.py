"""Zero-dependency RAM-disk SQLite Workspace Bus store (Python 3.9+ stdlib only)."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import hmac
import json
import math
import os
import posixpath
import secrets
import socket
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .redact import redact_text
from .workspace_id import resolve_workspace_id, validate_workspace_id

DEFAULT_RAMDISK_MNT = Path("/Users/boiser/.gemini/antigravity/.ramdisk_mnt")
RAMDISK_SUBDIR_NAME = "workspace_bus"
FALLBACK_BUS_DIR = Path("/tmp/hakimi_workspace_bus")
ENV_BUS_DIR = "HAKIMI_BUS_DIR"
ENV_ALLOW_DISK_FALLBACK = "HAKIMI_BUS_ALLOW_DISK_FALLBACK"

VALID_KINDS: tuple[str, ...] = (
    "status",
    "handoff",
    "review",
    "decision",
    "architecture",
    "pitfall",
    "question",
    "dialogue",
    "note",
)
HIGH_SIGNAL_KINDS: tuple[str, ...] = (
    "decision",
    "architecture",
    "pitfall",
    "handoff",
    "review",
    "status",
)

# Payload bounds to prevent unbounded RAM-disk growth.
MAX_HARNESS_LEN = 64
MAX_INSTANCE_ID_LEN = 128
MAX_HOST_ID_LEN = 128
MAX_SUMMARY_LEN = 500
MAX_BODY_LEN = 65536
MAX_INTENT_LEN = 500
MAX_DEDUPE_KEY_LEN = 160
MAX_COMMIT_SHA_LEN = 64
MAX_CONVERSATION_ID_LEN = 128
MAX_WORKTREE_LEN = 512
MAX_BRANCH_LEN = 256
MAX_FILES = 100
MAX_REFS = 64
MAX_TAGS = 32
MAX_LEASE_PATHS = 64
MAX_PATH_ITEM_LEN = 512
MAX_REF_ITEM_LEN = 256
MAX_TAG_ITEM_LEN = 64
MAX_TTL_SECONDS = 86400.0
MAX_READ_LIMIT = 500
MAX_BRIEF_LIMIT = 100

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT UNIQUE NOT NULL,
        dedupe_key TEXT UNIQUE,
        harness TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN (
            'status', 'handoff', 'review', 'decision',
            'architecture', 'pitfall', 'question', 'dialogue', 'note'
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_messages_kind_seq ON messages(kind, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_harness_seq ON messages(harness, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_promoted_seq ON messages(promoted_at, seq ASC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at)",
    """
    CREATE TABLE IF NOT EXISTS leases (
        lease_id TEXT PRIMARY KEY,
        harness TEXT NOT NULL,
        instance_id TEXT NOT NULL DEFAULT '',
        owner_pid INTEGER,
        host_id TEXT NOT NULL DEFAULT '',
        token_hash TEXT NOT NULL DEFAULT '',
        scope_paths_json TEXT NOT NULL,
        worktree_path TEXT NOT NULL DEFAULT '',
        branch TEXT NOT NULL DEFAULT '',
        intent TEXT NOT NULL DEFAULT '',
        claimed_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        released_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_leases_active ON leases(released_at, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_leases_harness ON leases(harness, released_at)",
)

_LEASE_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("instance_id", "TEXT NOT NULL DEFAULT ''"),
    ("owner_pid", "INTEGER"),
    ("host_id", "TEXT NOT NULL DEFAULT ''"),
    ("token_hash", "TEXT NOT NULL DEFAULT ''"),
)


class RamdiskUnavailableError(OSError):
    """Raised when the default RAM disk is unavailable and disk fallback is not opted in."""

    code = "ramdisk_unavailable"


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def is_ramdisk_available() -> bool:
    """Return True iff the default RAM-disk mount exists as a real non-symlink directory."""
    return (
        DEFAULT_RAMDISK_MNT.exists()
        and DEFAULT_RAMDISK_MNT.is_dir()
        and not DEFAULT_RAMDISK_MNT.is_symlink()
    )


def default_host_id() -> str:
    """Return a bounded host identifier for same-host PID crash recovery."""
    raw = (socket.gethostname() or "localhost").strip()
    return raw[:MAX_HOST_ID_LEN] or "localhost"


def resolve_bus_storage(
    bus_dir: str | Path | None = None,
    *,
    allow_disk_fallback: bool | None = None,
) -> tuple[Path, str, bool]:
    """Resolve `(bus_dir, storage_mode, ramdisk_available)`.

    `storage_mode` is one of `"ramdisk"`, `"disk_fallback"`, or `"explicit_dir"`.
    When `storage_mode == "ramdisk"` and `ramdisk_available` is False, writes fail
    closed with `RamdiskUnavailableError`.
    """
    ramdisk_ok = is_ramdisk_available()
    if bus_dir is not None:
        if isinstance(bus_dir, str) and not bus_dir.strip():
            raise ValueError("bus_dir must not be empty")
        return Path(bus_dir).expanduser(), "explicit_dir", ramdisk_ok
    env_dir = os.environ.get(ENV_BUS_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser(), "explicit_dir", ramdisk_ok
    if ramdisk_ok:
        return DEFAULT_RAMDISK_MNT / RAMDISK_SUBDIR_NAME, "ramdisk", True

    allow_fallback = (
        _env_truthy(ENV_ALLOW_DISK_FALLBACK)
        if allow_disk_fallback is None
        else bool(allow_disk_fallback)
    )
    if allow_fallback:
        return FALLBACK_BUS_DIR, "disk_fallback", False
    return DEFAULT_RAMDISK_MNT / RAMDISK_SUBDIR_NAME, "ramdisk", False


def resolve_bus_dir(
    bus_dir: str | Path | None = None,
    *,
    allow_disk_fallback: bool | None = None,
) -> Path:
    """Resolve writable Workspace Bus base directory; fail closed when RAM disk is unavailable."""
    resolved, storage_mode, ramdisk_ok = resolve_bus_storage(
        bus_dir, allow_disk_fallback=allow_disk_fallback
    )
    if storage_mode == "ramdisk" and not ramdisk_ok:
        raise RamdiskUnavailableError(
            f"RAM disk mount {DEFAULT_RAMDISK_MNT} is unavailable; "
            f"pass allow_disk_fallback=True / --allow-disk-fallback / "
            f"{ENV_ALLOW_DISK_FALLBACK}=1 or set {ENV_BUS_DIR} explicitly."
        )
    return resolved


def db_filename_for_workspace(workspace_id: str) -> str:
    """Return `<full_64_hex_sha256(workspace_id)>.sqlite3` matching V2."""
    validated = validate_workspace_id(workspace_id)
    digest = hashlib.sha256(validated.encode("utf-8")).hexdigest()
    return f"{digest}.sqlite3"


_SYSTEM_SYMLINK_PARENTS = frozenset({"/tmp", "/var"})


def _check_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"symlink_forbidden:{path}")


def _check_parent_not_symlink(bus_dir: Path) -> None:
    parent = bus_dir.parent
    if str(parent) not in _SYSTEM_SYMLINK_PARENTS and parent.is_symlink():
        raise ValueError(f"symlink_forbidden:{parent}")


def _check_sidecars_not_symlink(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.is_symlink():
            raise ValueError(f"symlink_forbidden:{sidecar}")


def _ensure_private_dir(bus_dir: Path) -> None:
    _check_parent_not_symlink(bus_dir)
    _check_not_symlink(bus_dir)
    if bus_dir.exists():
        st = os.lstat(bus_dir)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink_forbidden:{bus_dir}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"not_a_directory:{bus_dir}")
        if st.st_uid != os.getuid():
            raise PermissionError(f"bus_dir_wrong_owner:{bus_dir}")
    else:
        bus_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(bus_dir)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"symlink_forbidden:{bus_dir}")
    os.chmod(bus_dir, 0o700)


def _ensure_private_db_file(db_path: Path) -> None:
    _check_not_symlink(db_path.parent)
    _check_not_symlink(db_path)
    _check_sidecars_not_symlink(db_path)

    if db_path.exists():
        st = os.lstat(db_path)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink_forbidden:{db_path}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not_a_regular_file:{db_path}")
        if st.st_uid != os.getuid():
            raise PermissionError(f"db_file_wrong_owner:{db_path}")
    else:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(db_path, flags, 0o600)
        os.close(fd)
    os.chmod(db_path, 0o600)


def _chmod_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        try:
            st = os.lstat(sidecar)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink_forbidden:{sidecar}")
        if stat.S_ISREG(st.st_mode):
            try:
                os.chmod(sidecar, 0o600)
            except OSError:
                pass


def _validate_harness(harness: str) -> str:
    if not isinstance(harness, str):
        raise ValueError("harness must be a string")
    val = harness.strip()
    if not val:
        raise ValueError("harness must not be empty")
    if len(val) > MAX_HARNESS_LEN:
        raise ValueError(f"harness exceeds max length {MAX_HARNESS_LEN}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise ValueError("harness must not contain control characters")
    return val


def _validate_instance_id(instance_id: str) -> str:
    if not isinstance(instance_id, str):
        raise ValueError("instance_id must be a string")
    val = instance_id.strip()
    if not val:
        raise ValueError("instance_id must not be empty")
    if len(val) > MAX_INSTANCE_ID_LEN:
        raise ValueError(f"instance_id exceeds max length {MAX_INSTANCE_ID_LEN}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise ValueError("instance_id must not contain control characters")
    return val


def _validate_owner_pid(owner_pid: int | None) -> int | None:
    if owner_pid is None:
        return None
    if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0:
        raise ValueError("owner_pid must be a positive integer")
    return owner_pid


def _validate_kind(kind: str) -> str:
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        raise ValueError(f"invalid kind {kind!r}; expected one of {', '.join(VALID_KINDS)}")
    return kind


def _validate_bounded_str(
    value: str,
    *,
    field: str,
    max_len: int,
    required: bool = False,
    allow_newlines: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if len(value) > max_len:
        raise ValueError(f"{field} exceeds max length {max_len}")
    for ch in value:
        code = ord(ch)
        if code == 127 or (code < 32 and (not allow_newlines or ch not in ("\n", "\r", "\t"))):
            raise ValueError(f"{field} contains forbidden control characters")
    if required and not value.strip():
        raise ValueError(f"{field} must not be empty")
    return value


def _validate_str_list(
    items: Sequence[str],
    *,
    field: str,
    max_items: int,
    max_item_len: int,
    redact: bool = False,
) -> list[str]:
    if isinstance(items, (str, bytes)):
        raise ValueError(f"{field} must be a sequence of strings, not a bare string")
    out: list[str] = []
    for raw in items:
        if not isinstance(raw, str):
            raise ValueError(f"{field} items must be strings")
        val = raw.strip()
        if not val:
            continue
        if len(val) > max_item_len:
            raise ValueError(f"{field} item exceeds max length {max_item_len}")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
            raise ValueError(f"{field} item contains control characters")
        if redact:
            val = redact_text(val)
        out.append(val)
        if len(out) > max_items:
            raise ValueError(f"{field} exceeds max count {max_items}")
    return out


def normalize_scope_path(raw: str) -> str:
    """Normalize a workspace-relative POSIX scope path for lease overlap checks.

    - Converts backslashes to `/` and collapses redundant slashes / `.` segments.
    - Rejects empty strings, control chars, root `/`, and `..` path traversal.
    - Maps `.`, `./`, `*`, `**`, `**/*` to canonical root wildcards (`.` or `*`).
    - Strips trailing slashes (`src/` -> `src`).
    """
    if not isinstance(raw, str):
        raise ValueError("scope path must be a string")
    val = raw.strip()
    if not val:
        raise ValueError("scope path must not be empty")
    if len(val) > MAX_PATH_ITEM_LEN:
        raise ValueError(f"scope path exceeds max length {MAX_PATH_ITEM_LEN}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise ValueError("scope path must not contain control characters")

    val = val.replace("\\", "/")
    if val == "/" or all(ch == "/" for ch in val):
        raise ValueError("bare root '/' is not a valid repo-relative scope path; use '.' or '*'")

    stripped = val.lstrip("/")
    if not stripped:
        raise ValueError("scope path must not be empty")
    if ".." in stripped.split("/"):
        raise ValueError(f"path traversal forbidden in scope path: {raw!r}")

    norm = posixpath.normpath(stripped)
    if norm == ".." or norm.startswith("../"):
        raise ValueError(f"path traversal forbidden in scope path: {raw!r}")

    if norm in ("*", "**", "**/*"):
        return "*"
    if norm == ".":
        return "."
    return norm


def _strip_trailing_glob(path: str) -> str:
    cur = path
    while cur.endswith("/**") or cur.endswith("/*"):
        if cur.endswith("/**"):
            cur = cur[:-3]
        elif cur.endswith("/*"):
            cur = cur[:-2]
        if not cur:
            return "*"
    return cur


def _has_glob(path: str) -> bool:
    return any(ch in path for ch in ("*", "?", "["))


def paths_overlap(path_a: str, path_b: str) -> bool:
    """Return True if two normalized scope paths conflict/overlap.

    - `.` or `*` conflicts with everything.
    - `src` (from `src/`) conflicts with `src/a.py` and vice versa.
    - `src` does NOT conflict with `src2` or `src2/a.py`.
    - `src/a.py` does NOT conflict with `src/b.py` or `src/a.py.bak`.
    """
    a = normalize_scope_path(path_a)
    b = normalize_scope_path(path_b)

    if a in (".", "*") or b in (".", "*"):
        return True

    base_a = _strip_trailing_glob(a)
    base_b = _strip_trailing_glob(b)

    if base_a in (".", "*") or base_b in (".", "*"):
        return True
    if base_a == base_b:
        return True
    if base_b.startswith(base_a + "/") or base_a.startswith(base_b + "/"):
        return True

    if _has_glob(base_a) or _has_glob(base_b):
        if fnmatch.fnmatchcase(b, a) or fnmatch.fnmatchcase(a, b):
            return True
        if fnmatch.fnmatchcase(base_b, base_a) or fnmatch.fnmatchcase(base_a, base_b):
            return True
    return False


def _validate_ttl(ttl: float) -> float:
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
        raise ValueError("ttl must be a positive number")
    val = float(ttl)
    if not math.isfinite(val) or val <= 0 or val > MAX_TTL_SECONDS:
        raise ValueError(f"ttl must be a finite number > 0 and <= {int(MAX_TTL_SECONDS)}")
    return val


def _resolve_ts(value: float | None, *, field: str = "now") -> float:
    if value is None:
        return time.time()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{field} must be a finite number")
    return val


def _hash_lease_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _verify_lease_token(token: str | None, expected_hash: str) -> bool:
    if not isinstance(token, str) or not token or not expected_hash:
        return False
    return hmac.compare_digest(_hash_lease_token(token), expected_hash)


def _is_pid_dead(pid: int) -> bool:
    """Return True ONLY when `pid` is provably dead (ESRCH). Never True on EPERM."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH
    return False


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": int(row["seq"]),
        "id": str(row["id"]),
        "dedupe_key": row["dedupe_key"],
        "harness": str(row["harness"]),
        "kind": str(row["kind"]),
        "summary": str(row["summary"]),
        "body": str(row["body"]),
        "files": json.loads(row["files_json"]),
        "commit_sha": str(row["commit_sha"]),
        "refs": json.loads(row["refs_json"]),
        "conversation_id": str(row["conversation_id"]),
        "tags": json.loads(row["tags_json"]),
        "created_at": float(row["created_at"]),
        "promoted_at": None if row["promoted_at"] is None else float(row["promoted_at"]),
    }


def _row_to_lease(row: sqlite3.Row, *, now: float) -> dict[str, Any]:
    """Serialize a lease row for callers — NEVER exposes `lease_token` or `token_hash`."""
    expires_at = float(row["expires_at"])
    released_at = None if row["released_at"] is None else float(row["released_at"])
    active = released_at is None and expires_at > now
    expired = expires_at <= now and (released_at is None or released_at >= expires_at)
    owner_pid = None if row["owner_pid"] is None else int(row["owner_pid"])
    return {
        "lease_id": str(row["lease_id"]),
        "harness": str(row["harness"]),
        "instance_id": str(row["instance_id"]),
        "owner_pid": owner_pid,
        "host_id": str(row["host_id"]),
        "paths": json.loads(row["scope_paths_json"]),
        "worktree_path": str(row["worktree_path"]),
        "branch": str(row["branch"]),
        "intent": str(row["intent"]),
        "claimed_at": float(row["claimed_at"]),
        "expires_at": expires_at,
        "released_at": released_at,
        "active": active,
        "expired": expired,
    }


class WorkspaceBus:
    """Single-workspace RAM-disk SQLite bus for multi-harness coordination."""

    def __init__(
        self,
        *,
        workspace_id: str | None = None,
        cwd: str | Path | None = None,
        bus_dir: str | Path | None = None,
        allow_disk_fallback: bool | None = None,
        host_id: str | None = None,
    ) -> None:
        self.workspace_id: str = resolve_workspace_id(cwd=cwd, workspace_id=workspace_id)
        resolved_dir, storage_mode, _ramdisk_ok = resolve_bus_storage(
            bus_dir, allow_disk_fallback=allow_disk_fallback
        )
        self.bus_dir: Path = resolved_dir
        self.storage_mode: str = storage_mode
        self.db_path: Path = self.bus_dir / db_filename_for_workspace(self.workspace_id)
        self.host_id: str = (
            _validate_bounded_str(
                host_id, field="host_id", max_len=MAX_HOST_ID_LEN, required=True
            ).strip()
            if host_id is not None
            else default_host_id()
        )
        self._lock = threading.RLock()
        self._schema_ready = False
        if self.writable:
            self._ensure_initialized()

    @property
    def ramdisk_available(self) -> bool:
        return is_ramdisk_available()

    @property
    def writable(self) -> bool:
        if self.storage_mode == "ramdisk":
            return self.ramdisk_available
        return True

    def _assert_writable(self) -> None:
        if not self.writable:
            raise RamdiskUnavailableError(
                f"RAM disk mount {DEFAULT_RAMDISK_MNT} is unavailable; writes failed closed. "
                f"Pass allow_disk_fallback=True / --allow-disk-fallback / "
                f"{ENV_ALLOW_DISK_FALLBACK}=1 or set {ENV_BUS_DIR} explicitly."
            )

    def _open_conn(self) -> sqlite3.Connection:
        self._assert_writable()
        _ensure_private_dir(self.bus_dir)
        _ensure_private_db_file(self.db_path)
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        _chmod_sidecars(self.db_path)
        return conn

    @contextmanager
    def _write_tx(self, *, _init: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if not _init and not self._schema_ready:
                self._ensure_initialized()
            conn = self._open_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                try:
                    _chmod_sidecars(self.db_path)
                finally:
                    conn.close()

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if not self._schema_ready:
                self._ensure_initialized()
            conn = self._open_conn()
            try:
                conn.execute("BEGIN")
                yield conn
            finally:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                conn.close()

    def _ensure_initialized(self) -> None:
        with self._write_tx(_init=True) as conn:
            msg_tbl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
            ).fetchone()
            needs_kind_mig = False
            if msg_tbl is not None:
                ddl = str(msg_tbl["sql"] or "")
                if "'architecture'" not in ddl or "'pitfall'" not in ddl:
                    needs_kind_mig = True

            legacy_seq_val = 0
            if needs_kind_mig:
                seq_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
                ).fetchone()
                if seq_tbl is not None:
                    seq_row = conn.execute(
                        "SELECT seq FROM sqlite_sequence WHERE name='messages'"
                    ).fetchone()
                    if seq_row is not None and seq_row["seq"] is not None:
                        legacy_seq_val = int(seq_row["seq"])
                for idx_name in (
                    "idx_messages_kind_seq",
                    "idx_messages_harness_seq",
                    "idx_messages_promoted_seq",
                    "idx_messages_created_at",
                ):
                    conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
                conn.execute("ALTER TABLE messages RENAME TO _messages_legacy_kind_mig")

            for sql in _SCHEMA_STATEMENTS:
                conn.execute(sql.strip())

            if needs_kind_mig:
                conn.execute(
                    """
                    INSERT INTO messages (
                        seq, id, dedupe_key, harness, kind, summary, body,
                        files_json, commit_sha, refs_json, conversation_id,
                        tags_json, created_at, promoted_at
                    )
                    SELECT
                        seq, id, dedupe_key, harness, kind, summary, body,
                        files_json, commit_sha, refs_json, conversation_id,
                        tags_json, created_at, promoted_at
                    FROM _messages_legacy_kind_mig
                    ORDER BY seq ASC
                    """
                )
                conn.execute("DROP TABLE _messages_legacy_kind_mig")
                if legacy_seq_val > 0:
                    cur_row = conn.execute(
                        "SELECT seq FROM sqlite_sequence WHERE name='messages'"
                    ).fetchone()
                    if cur_row is None:
                        conn.execute(
                            "INSERT INTO sqlite_sequence(name, seq) VALUES ('messages', ?)",
                            (legacy_seq_val,),
                        )
                    elif int(cur_row["seq"] or 0) < legacy_seq_val:
                        conn.execute(
                            "UPDATE sqlite_sequence SET seq = ? WHERE name='messages'",
                            (legacy_seq_val,),
                        )

            existing_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(leases)").fetchall()
            }
            for col_name, col_def in _LEASE_MIGRATION_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE leases ADD COLUMN {col_name} {col_def}")
            conn.execute(
                "UPDATE leases SET instance_id = lease_id "
                "WHERE instance_id IS NULL OR instance_id = ''"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_leases_instance ON leases(instance_id, released_at)"
            )
            self._schema_ready = True

    def status(self) -> dict[str, Any]:
        """Return storage mode, RAM-disk availability, and DB path status (read-only)."""
        ramdisk_ok = self.ramdisk_available
        writable = ramdisk_ok if self.storage_mode == "ramdisk" else True
        db_exists = writable and self.db_path.exists() and not self.db_path.is_symlink()
        return {
            "workspace_id": self.workspace_id,
            "bus_dir": str(self.bus_dir),
            "db_path": str(self.db_path),
            "storage_mode": self.storage_mode,
            "ramdisk_available": ramdisk_ok,
            "writable": writable,
            "db_exists": db_exists,
            "host_id": self.host_id,
        }

    def post(
        self,
        harness: str,
        kind: str,
        summary: str,
        *,
        body: str = "",
        files: Sequence[str] = (),
        commit_sha: str = "",
        refs: Sequence[str] = (),
        conversation_id: str = "",
        tags: Sequence[str] = (),
        dedupe_key: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Post a message card to the bus (idempotent on `dedupe_key`, credential-redacted)."""
        self._assert_writable()
        clean_harness = _validate_harness(harness)
        clean_kind = _validate_kind(kind)
        raw_summary = _validate_bounded_str(
            summary, field="summary", max_len=MAX_SUMMARY_LEN, required=True, allow_newlines=True
        ).strip()
        raw_body = _validate_bounded_str(
            body, field="body", max_len=MAX_BODY_LEN, required=False, allow_newlines=True
        )
        clean_summary = redact_text(raw_summary)
        clean_body = redact_text(raw_body)
        clean_files = _validate_str_list(
            files, field="files", max_items=MAX_FILES, max_item_len=MAX_PATH_ITEM_LEN
        )
        clean_refs = _validate_str_list(
            refs, field="refs", max_items=MAX_REFS, max_item_len=MAX_REF_ITEM_LEN, redact=True
        )
        clean_tags = _validate_str_list(
            tags, field="tags", max_items=MAX_TAGS, max_item_len=MAX_TAG_ITEM_LEN, redact=True
        )
        clean_commit = _validate_bounded_str(
            commit_sha, field="commit_sha", max_len=MAX_COMMIT_SHA_LEN
        ).strip()
        clean_conv = _validate_bounded_str(
            conversation_id, field="conversation_id", max_len=MAX_CONVERSATION_ID_LEN
        ).strip()

        clean_dedupe: str | None = None
        if dedupe_key is not None:
            dk = _validate_bounded_str(
                dedupe_key, field="dedupe_key", max_len=MAX_DEDUPE_KEY_LEN
            ).strip()
            clean_dedupe = dk if dk else None

        ts = _resolve_ts(now)

        with self._write_tx() as conn:
            if clean_dedupe is not None:
                existing = conn.execute(
                    "SELECT * FROM messages WHERE dedupe_key = ?", (clean_dedupe,)
                ).fetchone()
                if existing is not None:
                    return {
                        "posted": False,
                        "duplicate": True,
                        "workspace_id": self.workspace_id,
                        "message": _row_to_message(existing),
                    }

            msg_id = f"msg_{uuid.uuid4().hex[:16]}"
            try:
                cur = conn.execute(
                    """
                    INSERT INTO messages (
                        id, dedupe_key, harness, kind, summary, body,
                        files_json, commit_sha, refs_json, conversation_id,
                        tags_json, created_at, promoted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        msg_id,
                        clean_dedupe,
                        clean_harness,
                        clean_kind,
                        clean_summary,
                        clean_body,
                        json.dumps(clean_files, ensure_ascii=False),
                        clean_commit,
                        json.dumps(clean_refs, ensure_ascii=False),
                        clean_conv,
                        json.dumps(clean_tags, ensure_ascii=False),
                        ts,
                    ),
                )
            except sqlite3.IntegrityError:
                if clean_dedupe is not None:
                    existing = conn.execute(
                        "SELECT * FROM messages WHERE dedupe_key = ?", (clean_dedupe,)
                    ).fetchone()
                    if existing is not None:
                        return {
                            "posted": False,
                            "duplicate": True,
                            "workspace_id": self.workspace_id,
                            "message": _row_to_message(existing),
                        }
                raise

            row = conn.execute("SELECT * FROM messages WHERE seq = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            return {
                "posted": True,
                "duplicate": False,
                "workspace_id": self.workspace_id,
                "message": _row_to_message(row),
            }

    def read(
        self,
        since: int = 0,
        limit: int = 30,
        kind: str | None = None,
        harness: str | None = None,
        unpromoted_only: bool = False,
        tail: bool = False,
    ) -> dict[str, Any]:
        """Read messages chronologically after `since` cursor with optional filters."""
        if isinstance(since, bool) or not isinstance(since, int) or since < 0:
            raise ValueError("since must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        bounded_limit = min(limit, MAX_READ_LIMIT)

        clauses = ["seq > ?"]
        params: list[Any] = [since]
        if kind is not None and kind != "":
            clauses.append("kind = ?")
            params.append(_validate_kind(kind))
        if harness is not None and harness != "":
            clauses.append("harness = ?")
            params.append(_validate_harness(harness))
        if unpromoted_only:
            clauses.append("promoted_at IS NULL")

        if not self.writable:
            return {
                "workspace_id": self.workspace_id,
                "cursor": 0,
                "since": since,
                "messages": [],
                "count": 0,
                "has_more": False,
                "storage_mode": self.storage_mode,
                "ramdisk_available": self.ramdisk_available,
            }

        where_sql = " AND ".join(clauses)
        params.append(bounded_limit + 1)

        order_dir = "DESC" if tail else "ASC"
        with self._read_conn() as conn:
            cursor_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS c FROM messages").fetchone()
            cursor = int(cursor_row["c"]) if cursor_row else 0
            rows = conn.execute(
                f"SELECT * FROM messages WHERE {where_sql} ORDER BY seq {order_dir} LIMIT ?",
                params,
            ).fetchall()

        has_more = len(rows) > bounded_limit
        selected = rows[:bounded_limit]
        if tail:
            selected = list(reversed(selected))
        messages = [_row_to_message(r) for r in selected]
        return {
            "workspace_id": self.workspace_id,
            "cursor": cursor,
            "since": since,
            "messages": messages,
            "count": len(messages),
            "has_more": has_more,
        }

    def _reclaim_stale_leases(self, conn: sqlite3.Connection, now: float) -> int:
        """Reclaim expired leases and provably dead same-host PID leases inside a write tx."""
        cur = conn.execute(
            "UPDATE leases SET released_at = expires_at "
            "WHERE released_at IS NULL AND expires_at <= ?",
            (now,),
        )
        reclaimed = int(cur.rowcount)

        pid_rows = conn.execute(
            "SELECT lease_id, owner_pid FROM leases "
            "WHERE released_at IS NULL AND expires_at > ? "
            "AND host_id = ? AND owner_pid IS NOT NULL AND owner_pid > 0",
            (now, self.host_id),
        ).fetchall()
        dead_ids = [str(r["lease_id"]) for r in pid_rows if _is_pid_dead(int(r["owner_pid"]))]
        if dead_ids:
            placeholders = ",".join("?" for _ in dead_ids)
            dcur = conn.execute(
                f"UPDATE leases SET released_at = ? "
                f"WHERE released_at IS NULL AND lease_id IN ({placeholders})",
                [now, *dead_ids],
            )
            reclaimed += int(dcur.rowcount)
        return reclaimed

    def _reclaim_stale_if_needed(self, now: float) -> None:
        """Lazily persist stale-lease reclamation before read-only snapshots when needed."""
        if not self.writable:
            return
        needs_reclaim = False
        with self._read_conn() as conn:
            exp_row = conn.execute(
                "SELECT 1 FROM leases WHERE released_at IS NULL AND expires_at <= ? LIMIT 1",
                (now,),
            ).fetchone()
            if exp_row is not None:
                needs_reclaim = True
            else:
                pid_rows = conn.execute(
                    "SELECT owner_pid FROM leases "
                    "WHERE released_at IS NULL AND expires_at > ? "
                    "AND host_id = ? AND owner_pid IS NOT NULL AND owner_pid > 0",
                    (now, self.host_id),
                ).fetchall()
                if any(_is_pid_dead(int(r["owner_pid"])) for r in pid_rows):
                    needs_reclaim = True
        if needs_reclaim:
            with self._write_tx() as conn:
                self._reclaim_stale_leases(conn, now)

    def claim(
        self,
        harness: str,
        paths: Sequence[str],
        ttl: float = 1800,
        worktree: str = "",
        branch: str = "",
        intent: str = "",
        force: bool = False,
        *,
        instance_id: str | None = None,
        owner_pid: int | None = None,
        lease_token: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Claim an exclusive path-prefix lease for a harness instance.

        - Reclaims expired leases and provably dead same-host PID leases first.
        - Checks path-prefix overlaps against all active leases where
          `instance_id != caller_instance_id` (so two instances of the same harness conflict).
        - Generates an opaque `lease_token`, stores only `sha256(lease_token)` in `token_hash`,
          and returns `lease_token` ONLY in the `claim` response.
        """
        self._assert_writable()
        clean_harness = _validate_harness(harness)
        clean_instance = (
            _validate_instance_id(instance_id)
            if instance_id is not None and instance_id != ""
            else f"{clean_harness}:{uuid.uuid4().hex[:12]}"
        )
        clean_pid = _validate_owner_pid(owner_pid)
        if isinstance(paths, (str, bytes)):
            raise ValueError("paths must be a non-empty sequence of path strings")
        normalized_paths: list[str] = []
        seen_paths: set[str] = set()
        for raw_path in paths:
            norm = normalize_scope_path(raw_path)
            if norm not in seen_paths:
                seen_paths.add(norm)
                normalized_paths.append(norm)
            if len(normalized_paths) > MAX_LEASE_PATHS:
                raise ValueError(f"paths exceeds max count {MAX_LEASE_PATHS}")
        if not normalized_paths:
            raise ValueError("paths must contain at least one path")

        clean_ttl = _validate_ttl(ttl)
        clean_worktree = _validate_bounded_str(
            worktree, field="worktree", max_len=MAX_WORKTREE_LEN
        ).strip()
        clean_branch = _validate_bounded_str(branch, field="branch", max_len=MAX_BRANCH_LEN).strip()
        clean_intent = redact_text(
            _validate_bounded_str(
                intent, field="intent", max_len=MAX_INTENT_LEN, allow_newlines=True
            ).strip()
        )
        ts = _resolve_ts(now)
        expires_at = ts + clean_ttl

        with self._write_tx() as conn:
            self._reclaim_stale_leases(conn, ts)

            active_rows = conn.execute(
                "SELECT * FROM leases WHERE released_at IS NULL AND expires_at > ? "
                "ORDER BY claimed_at ASC",
                (ts,),
            ).fetchall()

            conflicts: list[dict[str, Any]] = []
            same_exact_row: sqlite3.Row | None = None
            target_path_set = set(normalized_paths)

            for row in active_rows:
                row_paths: list[str] = json.loads(row["scope_paths_json"])
                row_instance = str(row["instance_id"])
                if row_instance == clean_instance:
                    if set(row_paths) == target_path_set and row["worktree_path"] == clean_worktree:
                        same_exact_row = row
                    continue
                for req_p in normalized_paths:
                    for active_p in row_paths:
                        if paths_overlap(req_p, active_p):
                            conflicts.append(
                                {
                                    "lease_id": str(row["lease_id"]),
                                    "harness": str(row["harness"]),
                                    "instance_id": row_instance,
                                    "requested_path": req_p,
                                    "conflicting_path": active_p,
                                    "worktree_path": str(row["worktree_path"]),
                                    "branch": str(row["branch"]),
                                    "intent": str(row["intent"]),
                                    "expires_at": float(row["expires_at"]),
                                }
                            )

            if conflicts and not force:
                return {
                    "claimed": False,
                    "forced": False,
                    "workspace_id": self.workspace_id,
                    "lease": None,
                    "lease_token": None,
                    "conflicts": conflicts,
                }

            returned_token: str
            token_ok = False
            if same_exact_row is not None:
                expected_hash = str(same_exact_row["token_hash"])
                token_ok = _verify_lease_token(lease_token, expected_hash)
                if not token_ok and not force:
                    return {
                        "claimed": False,
                        "forced": False,
                        "error": "invalid_lease_token",
                        "workspace_id": self.workspace_id,
                        "lease": None,
                        "lease_token": None,
                        "conflicts": conflicts,
                    }
                lease_id = str(same_exact_row["lease_id"])
                if token_ok and lease_token is not None:
                    returned_token = lease_token
                    new_token_hash = expected_hash
                else:
                    returned_token = f"lt_{secrets.token_urlsafe(32)}"
                    new_token_hash = _hash_lease_token(returned_token)

                conn.execute(
                    """
                    UPDATE leases
                    SET harness = ?, owner_pid = ?, host_id = ?, token_hash = ?,
                        scope_paths_json = ?, worktree_path = ?, branch = ?,
                        intent = ?, claimed_at = ?, expires_at = ?
                    WHERE lease_id = ?
                    """,
                    (
                        clean_harness,
                        clean_pid,
                        self.host_id,
                        new_token_hash,
                        json.dumps(normalized_paths, ensure_ascii=False),
                        clean_worktree,
                        clean_branch,
                        clean_intent,
                        ts,
                        expires_at,
                        lease_id,
                    ),
                )
            else:
                lease_id = f"lease_{uuid.uuid4().hex[:16]}"
                returned_token = f"lt_{secrets.token_urlsafe(32)}"
                new_token_hash = _hash_lease_token(returned_token)
                conn.execute(
                    """
                    INSERT INTO leases (
                        lease_id, harness, instance_id, owner_pid, host_id, token_hash,
                        scope_paths_json, worktree_path, branch, intent,
                        claimed_at, expires_at, released_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        lease_id,
                        clean_harness,
                        clean_instance,
                        clean_pid,
                        self.host_id,
                        new_token_hash,
                        json.dumps(normalized_paths, ensure_ascii=False),
                        clean_worktree,
                        clean_branch,
                        clean_intent,
                        ts,
                        expires_at,
                    ),
                )

            lease_row = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            assert lease_row is not None
            return {
                "claimed": True,
                "forced": bool(
                    force and (conflicts or (same_exact_row is not None and not token_ok))
                ),
                "workspace_id": self.workspace_id,
                "lease": _row_to_lease(lease_row, now=ts),
                "lease_token": returned_token,
                "conflicts": conflicts,
            }

    def renew(
        self,
        lease_id: str,
        ttl: float = 1800,
        *,
        lease_token: str | None = None,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Extend an active lease's expiration timestamp (verifies `lease_token` unless `force`)."""
        self._assert_writable()
        clean_id = _validate_bounded_str(
            lease_id, field="lease_id", max_len=128, required=True
        ).strip()
        clean_ttl = _validate_ttl(ttl)
        ts = _resolve_ts(now)

        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (clean_id,)).fetchone()
            if row is None:
                return {
                    "renewed": False,
                    "error": "lease_not_found",
                    "workspace_id": self.workspace_id,
                    "lease": None,
                }
            if row["released_at"] is not None:
                err_code = (
                    "lease_expired"
                    if float(row["released_at"]) >= float(row["expires_at"])
                    else "lease_released"
                )
                return {
                    "renewed": False,
                    "error": err_code,
                    "workspace_id": self.workspace_id,
                    "lease": _row_to_lease(row, now=ts),
                }
            if float(row["expires_at"]) <= ts:
                self._reclaim_stale_leases(conn, ts)
                updated = conn.execute(
                    "SELECT * FROM leases WHERE lease_id = ?", (clean_id,)
                ).fetchone()
                return {
                    "renewed": False,
                    "error": "lease_expired",
                    "workspace_id": self.workspace_id,
                    "lease": _row_to_lease(updated, now=ts) if updated else None,
                }
            if (
                row["host_id"] == self.host_id
                and row["owner_pid"] is not None
                and _is_pid_dead(int(row["owner_pid"]))
            ):
                self._reclaim_stale_leases(conn, ts)
                updated = conn.execute(
                    "SELECT * FROM leases WHERE lease_id = ?", (clean_id,)
                ).fetchone()
                return {
                    "renewed": False,
                    "error": "lease_owner_dead",
                    "workspace_id": self.workspace_id,
                    "lease": _row_to_lease(updated, now=ts) if updated else None,
                }
            if not force and not _verify_lease_token(lease_token, str(row["token_hash"])):
                return {
                    "renewed": False,
                    "error": "invalid_lease_token",
                    "workspace_id": self.workspace_id,
                    "lease": None,
                }

            new_expires = ts + clean_ttl
            conn.execute(
                "UPDATE leases SET expires_at = ? WHERE lease_id = ?",
                (new_expires, clean_id),
            )
            updated = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (clean_id,)
            ).fetchone()
            assert updated is not None
            return {
                "renewed": True,
                "workspace_id": self.workspace_id,
                "lease": _row_to_lease(updated, now=ts),
            }

    def release(
        self,
        lease_id: str | None = None,
        harness: str | None = None,
        *,
        lease_token: str | None = None,
        instance_id: str | None = None,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Release active lease(s) matching filters (verifies `lease_token` unless `force`)."""
        self._assert_writable()
        clean_id = (
            _validate_bounded_str(lease_id, field="lease_id", max_len=128).strip()
            if lease_id is not None
            else ""
        )
        clean_harness = _validate_harness(harness) if harness is not None and harness != "" else ""
        clean_instance = (
            _validate_instance_id(instance_id)
            if instance_id is not None and instance_id != ""
            else ""
        )
        if not clean_id and not clean_harness and not clean_instance:
            raise ValueError("release requires at least one of lease_id, instance_id, or harness")

        ts = _resolve_ts(now)

        clauses = ["released_at IS NULL", "expires_at > ?"]
        params: list[Any] = [ts]
        if clean_id:
            clauses.append("lease_id = ?")
            params.append(clean_id)
        if clean_harness:
            clauses.append("harness = ?")
            params.append(clean_harness)
        if clean_instance:
            clauses.append("instance_id = ?")
            params.append(clean_instance)
        where_sql = " AND ".join(clauses)

        with self._write_tx() as conn:
            self._reclaim_stale_leases(conn, ts)
            matching = conn.execute(
                f"SELECT lease_id, token_hash FROM leases WHERE {where_sql}", params
            ).fetchall()
            if not matching:
                return {
                    "released": 0,
                    "lease_ids": [],
                    "workspace_id": self.workspace_id,
                }

            if force:
                lease_ids = [str(r["lease_id"]) for r in matching]
            else:
                lease_ids = [
                    str(r["lease_id"])
                    for r in matching
                    if _verify_lease_token(lease_token, str(r["token_hash"]))
                ]
                if not lease_ids:
                    return {
                        "released": 0,
                        "lease_ids": [],
                        "error": "invalid_lease_token",
                        "workspace_id": self.workspace_id,
                    }

            placeholders = ",".join("?" for _ in lease_ids)
            conn.execute(
                f"UPDATE leases SET released_at = ? WHERE lease_id IN ({placeholders})",
                [ts, *lease_ids],
            )
        return {
            "released": len(lease_ids),
            "lease_ids": lease_ids,
            "workspace_id": self.workspace_id,
        }

    def leases(
        self,
        include_expired: bool = False,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """List active leases (or all leases when `include_expired=True`), reclaiming stale ones."""
        ts = _resolve_ts(now)
        if not self.writable:
            return []
        self._reclaim_stale_if_needed(ts)
        with self._read_conn() as conn:
            if include_expired:
                rows = conn.execute("SELECT * FROM leases ORDER BY claimed_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM leases WHERE released_at IS NULL AND expires_at > ? "
                    "ORDER BY claimed_at ASC",
                    (ts,),
                ).fetchall()
        return [_row_to_lease(r, now=ts) for r in rows]

    def brief(self, limit: int = 12, *, now: float | None = None) -> dict[str, Any]:
        """Return compact session-start briefing: active leases, high-signal cards, and counts."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        bounded_limit = min(limit, MAX_BRIEF_LIMIT)
        ts = _resolve_ts(now)
        ramdisk_ok = self.ramdisk_available
        writable = self.writable

        if not writable:
            return {
                "workspace_id": self.workspace_id,
                "db_path": str(self.db_path),
                "storage_mode": self.storage_mode,
                "ramdisk_available": ramdisk_ok,
                "writable": False,
                "cursor": 0,
                "active_leases": [],
                "cards": [],
                "unpromoted_count": 0,
                "counts": {
                    "total_messages": 0,
                    "unpromoted": 0,
                    "active_leases": 0,
                    "by_kind": {},
                    "by_harness": {},
                },
            }

        self._reclaim_stale_if_needed(ts)
        kind_placeholders = ",".join("?" for _ in HIGH_SIGNAL_KINDS)

        with self._read_conn() as conn:
            lease_rows = conn.execute(
                "SELECT * FROM leases WHERE released_at IS NULL AND expires_at > ? "
                "ORDER BY claimed_at ASC",
                (ts,),
            ).fetchall()
            card_rows = conn.execute(
                f"SELECT * FROM messages WHERE kind IN ({kind_placeholders}) "
                "ORDER BY seq DESC LIMIT ?",
                [*HIGH_SIGNAL_KINDS, bounded_limit],
            ).fetchall()
            stats_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_messages,
                    COALESCE(MAX(seq), 0) AS cursor,
                    SUM(CASE WHEN promoted_at IS NULL THEN 1 ELSE 0 END) AS unpromoted_count
                FROM messages
                """
            ).fetchone()
            kind_rows = conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM messages GROUP BY kind"
            ).fetchall()
            harness_rows = conn.execute(
                "SELECT harness, COUNT(*) AS cnt FROM messages GROUP BY harness"
            ).fetchall()

        active_leases = [_row_to_lease(r, now=ts) for r in lease_rows]
        cards = [_row_to_message(r) for r in card_rows]
        total_messages = int(stats_row["total_messages"]) if stats_row else 0
        cursor = int(stats_row["cursor"]) if stats_row else 0
        unpromoted_count = int(stats_row["unpromoted_count"] or 0) if stats_row else 0
        by_kind = {str(r["kind"]): int(r["cnt"]) for r in kind_rows}
        by_harness = {str(r["harness"]): int(r["cnt"]) for r in harness_rows}

        return {
            "workspace_id": self.workspace_id,
            "db_path": str(self.db_path),
            "storage_mode": self.storage_mode,
            "ramdisk_available": ramdisk_ok,
            "writable": True,
            "cursor": cursor,
            "active_leases": active_leases,
            "cards": cards,
            "unpromoted_count": unpromoted_count,
            "counts": {
                "total_messages": total_messages,
                "unpromoted": unpromoted_count,
                "active_leases": len(active_leases),
                "by_kind": by_kind,
                "by_harness": by_harness,
            },
        }

    def mark_promoted(
        self,
        message_ids: Sequence[str],
        promoted_at: float | None = None,
    ) -> dict[str, Any]:
        """Mark messages as promoted to V2 long-term workspace memory (idempotent)."""
        self._assert_writable()
        if isinstance(message_ids, (str, bytes)):
            raise ValueError("message_ids must be a sequence of message ID strings")
        unique_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in message_ids:
            if not isinstance(raw_id, str):
                raise ValueError("message_ids items must be strings")
            mid = raw_id.strip()
            if mid and mid not in seen:
                seen.add(mid)
                unique_ids.append(mid)

        ts = _resolve_ts(promoted_at, field="promoted_at")
        if not unique_ids:
            return {
                "updated": 0,
                "promoted_at": ts,
                "message_ids": [],
                "workspace_id": self.workspace_id,
            }

        updated = 0
        with self._write_tx() as conn:
            chunk_size = 200
            for idx in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    "UPDATE messages SET promoted_at = ? "
                    f"WHERE promoted_at IS NULL AND id IN ({placeholders})",
                    [ts, *chunk],
                )
                updated += int(cur.rowcount)

        return {
            "updated": updated,
            "promoted_at": ts,
            "message_ids": unique_ids,
            "workspace_id": self.workspace_id,
        }

    def prune(
        self,
        max_messages: int = 500,
        max_age_days: float = 7,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Safely prune old messages and inactive leases while keeping recent context."""
        self._assert_writable()
        if isinstance(max_messages, bool) or not isinstance(max_messages, int) or max_messages < 0:
            raise ValueError("max_messages must be a non-negative integer")
        if (
            isinstance(max_age_days, bool)
            or not isinstance(max_age_days, (int, float))
            or not math.isfinite(float(max_age_days))
            or float(max_age_days) < 0
        ):
            raise ValueError("max_age_days must be a finite non-negative number")

        ts = _resolve_ts(now)
        cutoff = ts - (float(max_age_days) * 86400.0)

        with self._write_tx() as conn:
            self._reclaim_stale_leases(conn, ts)

            del_leases_cur = conn.execute(
                """
                DELETE FROM leases
                WHERE released_at IS NOT NULL
                  AND COALESCE(released_at, expires_at) < ?
                """,
                (cutoff,),
            )
            deleted_leases = int(del_leases_cur.rowcount)

            del_age_cur = conn.execute(
                "DELETE FROM messages WHERE created_at < ?",
                (cutoff,),
            )
            deleted_messages = int(del_age_cur.rowcount)

            if max_messages == 0:
                del_cap_cur = conn.execute("DELETE FROM messages")
                deleted_messages += int(del_cap_cur.rowcount)
            else:
                del_cap_cur = conn.execute(
                    """
                    DELETE FROM messages
                    WHERE seq NOT IN (
                        SELECT seq FROM messages ORDER BY seq DESC LIMIT ?
                    )
                    """,
                    (max_messages,),
                )
                deleted_messages += int(del_cap_cur.rowcount)

            rem_msg_row = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()
            rem_lease_row = conn.execute("SELECT COUNT(*) AS c FROM leases").fetchone()

        return {
            "workspace_id": self.workspace_id,
            "deleted_messages": deleted_messages,
            "deleted_leases": deleted_leases,
            "remaining_messages": int(rem_msg_row["c"]) if rem_msg_row else 0,
            "remaining_leases": int(rem_lease_row["c"]) if rem_lease_row else 0,
        }
