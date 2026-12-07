"""Safe SQLite helpers: symlink checks, 0o600 creation, WAL durability, and CJK FTS5 helpers."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from pathlib import Path

from ..config import LEGACY_FROZEN_DRIVE_FOLDER_NAME

_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff]")
_FTS_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]")
_HAN_RUN_RE = re.compile(r"[\u3400-\u9fff]{2,}")


def check_not_symlink(path: Path, *, root: Path | None = None) -> None:
    """Refuse symlinks on DB file/dir/root and forbid legacy Antigravity_Memory paths."""
    targets = [path, path.parent]
    if root is not None:
        targets.append(root)
    for cand in targets:
        if cand.is_symlink():
            raise ValueError(f"symlink_forbidden:{cand}")
    resolved = path.resolve()
    for part in resolved.parts:
        if part == LEGACY_FROZEN_DRIVE_FOLDER_NAME:
            raise ValueError("legacy_antigravity_memory_forbidden")


def ensure_private_db_file(path: Path, *, root: Path | None = None) -> None:
    check_not_symlink(path, root=root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def open_sqlite(
    path: Path,
    *,
    readonly: bool = False,
    durable: bool = True,
    root: Path | None = None,
) -> sqlite3.Connection:
    check_not_symlink(path, root=root)
    if readonly:
        uri = f"{path.absolute().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    if durable:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA secure_delete=ON")
    else:
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def db_fingerprint(path: Path) -> tuple[int, ...] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError("symlink_forbidden")
    if not stat.S_ISREG(st.st_mode):
        return None
    wal_ino, wal_size, wal_mtime = -1, -1, -1
    try:
        wst = os.lstat(f"{path}-wal")
        wal_ino, wal_size, wal_mtime = wst.st_ino, wst.st_size, wst.st_mtime_ns
    except OSError:
        pass
    return (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
        wal_ino,
        wal_size,
        wal_mtime,
    )


def cjk_fts_text(text: str) -> str:
    """Convert mixed CJK/ASCII text into space-separated tokens (ASCII + CJK unigrams/bigrams).

    Lets SQLite FTS5 unicode61 perform exact identifier matching and CJK substring recall.
    """
    raw = str(text or "")
    if not raw:
        return ""
    tokens: list[str] = []
    lower = raw.lower()
    tokens.extend(_FTS_TOKEN_RE.findall(lower))
    for run in _HAN_RUN_RE.findall(raw):
        for idx in range(len(run) - 1):
            tokens.append(run[idx : idx + 2])
    return " ".join(tokens)


def build_fts5_match_query(query: str, *, max_terms: int = 24) -> str:
    """Build a safe SQLite FTS5 OR query from arbitrary user text (never throws syntax errors)."""
    raw = str(query or "").strip()
    if not raw:
        return ""
    terms: list[str] = []
    seen: set[str] = set()
    # Prioritize ASCII identifiers & CJK bigrams, falling back to CJK unigrams if short.
    for run in _HAN_RUN_RE.findall(raw):
        for idx in range(len(run) - 1):
            bi = run[idx : idx + 2]
            if bi not in seen:
                seen.add(bi)
                terms.append(bi)
    for tok in _FTS_TOKEN_RE.findall(raw.lower()):
        if len(tok) >= 2 and tok not in seen:
            seen.add(tok)
            terms.append(tok)
    if not terms:
        for ch in _CJK_CHAR_RE.findall(raw):
            if ch not in seen:
                seen.add(ch)
                terms.append(ch)
    if not terms:
        return ""
    quoted = ['"' + t.replace('"', "") + '"' for t in terms[:max_terms] if t.replace('"', "")]
    return " OR ".join(quoted)
