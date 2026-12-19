"""Zone V2 physically isolated encrypted workspace store (`workspaces/<sha256>.sqlite3`).

Physical isolation invariants:
- One encrypted SQLite file per canonical workspace ID (`<workspaces_dir>/<sha256(id)>.sqlite3`).
- NEVER opens `owner.sqlite3`, `world.sqlite3`, or `sessions/*.sqlite3`.
- NEVER accesses `owner.sqlite3` embedding cache; callers supplying semantic vectors MUST invoke
  embedders with `use_owner_cache=False`.
- Enforces `0o700` directory, `0o600` DB file, symlink rejection, per-workspace `RLock`, and
  `BEGIN IMMEDIATE` transactions.
- Redacts credentials in entry fields BEFORE computing `content_sha256`, fallback vectors, or
  Vault-encrypting `payload_blob`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..auth import ApiError, redact_secrets, scope_hash, validate_workspace_id, workspace_hash
from ..config import Settings
from ..pipeline.embedder import build_titled_doc_text
from ..vault import (
    Vault,
    hash_vector_192,
    hybrid_score,
    is_semantic_blob,
    lexical_overlap_norm,
    open_vector_blob,
    resolve_vector_similarity,
    seal_vector_blob,
    tokenize_cjk_terms,
    try_open_vector_blob,
)
from .sqlite_util import check_not_symlink, ensure_private_db_file, open_sqlite

VALID_KINDS: frozenset[str] = frozenset(
    {
        "dialogue",
        "decision",
        "handoff",
        "review",
        "architecture",
        "pitfall",
        "status",
        "note",
    }
)

REDACTED_PLACEHOLDER = "[REDACTED]"

MAX_SUMMARY_CHARS = 4000
MAX_BODY_CHARS = 65536
MAX_LIST_LIMIT = 200
MAX_RECALL_LIMIT = 50
MAX_RECALL_SCAN = 2000

_HARNESS_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,64}\Z")
_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}\Z")
_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}\Z")

# Multi-line PEM blocks MUST be stripped before CREDENTIAL_RE so key bodies never survive.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 _-]*PRIVATE KEY-----"
)
_PEM_UNCLOSED_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----(?:[ \t]*\r?\n[A-Za-z0-9+/= \t:-]+)*"
)
_URL_CREDS_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_COMMON_TOKEN_RE = re.compile(
    r"(?:"
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\b(?:AKIA|ASIA|AIDA|AROA)[0-9A-Z]{16}\b"
    r"|\bxox[a-z](?:\.xox[a-z])?-[A-Za-z0-9-]{10,}\b"
    r"|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"
    r"|\bAIza[0-9A-Za-z_-]{20,}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|(?i:\bBasic\s+[A-Za-z0-9+/=]{12,}\b)"
    r"|(?i:(?:aws_secret_access_key|private[_ -]?key|encryption[_ -]?key|client[_ -]?secret"
    r"|access[_ -]?token|refresh[_ -]?token)\s*[:=：]\s*\S{6,})"
    r")"
)

WORKSPACE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS workspace_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        workspace_id_blob BLOB NOT NULL,
        cursor INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workspace_entries (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL UNIQUE,
        dedupe_key TEXT UNIQUE,
        kind TEXT NOT NULL CHECK(
            kind IN (
                'dialogue',
                'decision',
                'handoff',
                'review',
                'architecture',
                'pitfall',
                'status',
                'note'
            )
        ),
        harness TEXT NOT NULL,
        payload_blob BLOB NOT NULL,
        content_sha256 TEXT NOT NULL,
        vector_blob BLOB NOT NULL,
        vector_kind TEXT NOT NULL DEFAULT 'legacy_hash'
            CHECK(vector_kind IN ('semantic', 'legacy_hash')),
        superseded_by TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workspace_entries_seq ON workspace_entries(seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_workspace_entries_kind_sup_seq "
    "ON workspace_entries(kind, superseded_by, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_workspace_entries_harness_seq "
    "ON workspace_entries(harness, seq DESC)",
)


__all__ = [
    "REDACTED_PLACEHOLDER",
    "VALID_KINDS",
    "WORKSPACE_SCHEMA_STATEMENTS",
    "WorkspaceStoreManager",
    "build_workspace_embed_text",
    "redact_workspace_text",
    "validate_workspace_id",
    "workspace_hash",
]


def build_workspace_embed_text(
    model: str,
    *,
    summary: str,
    body: str,
    files: str,
    tags: str,
    kind: str,
    harness: str,
    max_chars: int = 12000,
) -> str:
    """Build workspace document embedding text matching ``build_titled_doc_text``."""
    rest = " ".join(part for part in (body, files, tags, kind, harness) if part).strip()
    clean_summary = " ".join(str(summary or "").replace("|", " ").split()).strip()
    if len(clean_summary) > 200:
        title = clean_summary[:200]
        body_text = " ".join(part for part in (str(summary or "").strip(), rest) if part).strip()
    else:
        title = clean_summary
        body_text = rest
    return build_titled_doc_text(model, title, body_text, max_chars=max_chars)


def _strip_control_chars(text: str) -> str:
    return "".join(
        ch for ch in text if ch in "\n\t" or not unicodedata.category(ch).startswith("C")
    )


def redact_workspace_text(
    text: Any,
    configured_secrets: Sequence[str] = (),
) -> str:
    """Strip control characters and redact PEM keys, tokens, URL creds, and CREDENTIAL_RE hits."""
    raw = _strip_control_chars(str(text or "")).strip()
    if not raw:
        return ""
    cleaned = _PEM_BLOCK_RE.sub(REDACTED_PLACEHOLDER, raw)
    cleaned = _PEM_UNCLOSED_RE.sub(REDACTED_PLACEHOLDER, cleaned)
    cleaned = _URL_CREDS_RE.sub(rf"\1{REDACTED_PLACEHOLDER}@", cleaned)
    cleaned = _COMMON_TOKEN_RE.sub(REDACTED_PLACEHOLDER, cleaned)
    cleaned = redact_secrets(
        cleaned,
        list(configured_secrets),
        replacement=REDACTED_PLACEHOLDER,
        neutralize_role_tags=True,
    )
    return cleaned


def _redact_json_value(
    value: Any,
    configured_secrets: Sequence[str],
    *,
    depth: int = 0,
) -> Any:
    if depth > 6:
        raise ApiError(422, "validation_error", "meta nesting depth exceeds limit.")
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ApiError(422, "validation_error", "meta must not contain NaN or Inf floats.")
        return value
    if isinstance(value, str):
        return redact_workspace_text(value, configured_secrets)[:2000]
    if isinstance(value, list | tuple):
        return [
            _redact_json_value(item, configured_secrets, depth=depth + 1)
            for item in list(value)[:64]
        ]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:64]:
            ck = redact_workspace_text(str(k), configured_secrets)[:128]
            if not ck:
                continue
            out[ck] = _redact_json_value(v, configured_secrets, depth=depth + 1)
        return out
    raise ApiError(422, "validation_error", "meta must contain only JSON-serializable values.")


def _clean_str_seq(
    items: Sequence[str],
    configured_secrets: Sequence[str],
    *,
    field_name: str,
    max_items: int,
    max_item_chars: int,
) -> list[str]:
    if isinstance(items, str | bytes | bytearray | dict) or not isinstance(
        items, Sequence | set | frozenset
    ):
        raise ApiError(
            422,
            "validation_error",
            f"{field_name} must be a sequence of strings, not a bare string.",
        )
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        cleaned = redact_workspace_text(raw, configured_secrets)[:max_item_chars]
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) >= max_items:
                break
    return out


class WorkspaceStoreManager:
    """Manages Zone V2 physically isolated encrypted SQLite workspace databases."""

    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        *,
        workspaces_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.vault = vault
        if workspaces_dir is not None:
            self.workspaces_dir = Path(workspaces_dir)
        else:
            default_dir = getattr(settings, "workspaces_dir", None)
            self.workspaces_dir = (
                Path(default_dir)
                if default_dir is not None
                else settings.memory_data_dir / "workspaces"
            )
        self._clock = clock
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _now(self) -> float:
        return float(self._clock())

    def _resolve_timestamp(self, now: float | None) -> float:
        if now is None:
            ts = self._now()
        else:
            if isinstance(now, bool):
                raise ApiError(422, "validation_error", "now must be a finite numeric timestamp.")
            try:
                ts = float(now)
            except (TypeError, ValueError) as exc:
                raise ApiError(
                    422, "validation_error", "now must be a finite numeric timestamp."
                ) from exc
        if not math.isfinite(ts):
            raise ApiError(422, "validation_error", "now must be a finite numeric timestamp.")
        return ts

    def _workspace_lock(self, whash: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(whash)
            if lock is None:
                lock = threading.RLock()
                self._locks[whash] = lock
            return lock

    def _meta_aad(self, whash: str) -> str:
        return f"workspace:{whash}:workspace_meta:singleton"

    def _payload_aad(self, whash: str, entry_id: str) -> str:
        return f"workspace:{whash}:workspace_entries:payload:{entry_id}"

    def _vector_aad(self, whash: str, entry_id: str) -> str:
        return f"workspace:{whash}:workspace_entries:vector:{entry_id}"

    def db_path(self, workspace_id: str) -> tuple[str, str, Path]:
        clean = validate_workspace_id(workspace_id)
        whash = scope_hash(clean)
        path = self.workspaces_dir / f"{whash}.sqlite3"
        check_not_symlink(path, root=self.s.memory_data_dir)
        return clean, whash, path

    def _init_schema_and_verify(
        self,
        conn: sqlite3.Connection,
        clean: str,
        whash: str,
        *,
        now: float | None = None,
    ) -> None:
        ts = self._resolve_timestamp(now)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in WORKSPACE_SCHEMA_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT OR IGNORE INTO workspace_meta"
                "(singleton, workspace_id_blob, cursor, created_at, updated_at) "
                "VALUES (1, ?, 0, ?, ?)",
                (self.vault.seal(self._meta_aad(whash), clean), ts, ts),
            )
            row = conn.execute(
                "SELECT workspace_id_blob FROM workspace_meta WHERE singleton=1"
            ).fetchone()
            if row is None:
                raise ApiError(
                    500, "workspace_init_failed", "Failed to initialize workspace metadata."
                )
            stored_ws = str(self.vault.open(self._meta_aad(whash), row["workspace_id_blob"]))
            if stored_ws != clean:
                raise ApiError(403, "workspace_mismatch", "Workspace DB identity mismatch.")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _verify_existing_identity(
        self,
        conn: sqlite3.Connection,
        clean: str,
        whash: str,
    ) -> None:
        row = conn.execute(
            "SELECT workspace_id_blob FROM workspace_meta WHERE singleton=1"
        ).fetchone()
        if row is None:
            raise ApiError(403, "workspace_mismatch", "Workspace DB metadata missing.")
        stored_ws = str(self.vault.open(self._meta_aad(whash), row["workspace_id_blob"]))
        if stored_ws != clean:
            raise ApiError(403, "workspace_mismatch", "Workspace DB identity mismatch.")

    def _open_or_init(
        self,
        workspace_id: str,
        *,
        create: bool = True,
        readonly: bool = False,
        now: float | None = None,
    ) -> tuple[sqlite3.Connection, str, str] | None:
        clean, whash, path = self.db_path(workspace_id)
        if not path.exists():
            if not create or readonly:
                return None
            ensure_private_db_file(path, root=self.s.memory_data_dir)
            conn = open_sqlite(
                path,
                readonly=False,
                durable=self.s.sqlite_durable,
                root=self.s.memory_data_dir,
            )
            try:
                self._init_schema_and_verify(conn, clean, whash, now=now)
            except BaseException:
                conn.close()
                raise
            return conn, clean, whash

        conn = open_sqlite(
            path,
            readonly=readonly,
            durable=self.s.sqlite_durable,
            root=self.s.memory_data_dir,
        )
        try:
            has_meta = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_meta'"
                ).fetchone()
                is not None
            )
            if not has_meta:
                if create and not readonly:
                    self._init_schema_and_verify(conn, clean, whash, now=now)
                else:
                    raise ApiError(403, "workspace_mismatch", "Workspace DB metadata missing.")
            else:
                self._verify_existing_identity(conn, clean, whash)
        except BaseException:
            conn.close()
            raise
        return conn, clean, whash

    def _decode_row(
        self,
        workspace_id: str,
        whash: str,
        row: sqlite3.Row,
    ) -> dict[str, Any]:
        entry_id = str(row["id"])
        payload = self.vault.open(self._payload_aad(whash, entry_id), row["payload_blob"])
        if not isinstance(payload, dict):
            payload = {}
        return {
            "id": entry_id,
            "workspace_id": workspace_id,
            "seq": int(row["seq"]),
            "dedupe_key": str(row["dedupe_key"]) if row["dedupe_key"] is not None else None,
            "kind": str(row["kind"]),
            "harness": str(row["harness"]),
            "summary": str(payload.get("summary") or ""),
            "body": str(payload.get("body") or ""),
            "files": list(payload.get("files") or []),
            "commit_sha": str(payload.get("commit_sha") or ""),
            "tags": list(payload.get("tags") or []),
            "conversation_id": str(payload.get("conversation_id") or ""),
            "refs": list(payload.get("refs") or []),
            "meta": dict(payload.get("meta") or {}),
            "content_sha256": str(row["content_sha256"]),
            "vector_kind": str(row["vector_kind"]),
            "superseded_by": (
                str(row["superseded_by"]) if row["superseded_by"] is not None else None
            ),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def _read_cursor(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT cursor FROM workspace_meta WHERE singleton=1").fetchone()
        return int(row["cursor"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Write Operations
    # ------------------------------------------------------------------

    def record_entry(
        self,
        workspace_id: str,
        *,
        kind: str,
        harness: str,
        summary: str,
        body: str = "",
        files: Sequence[str] = (),
        commit_sha: str = "",
        tags: Sequence[str] = (),
        conversation_id: str = "",
        refs: Sequence[str] = (),
        dedupe_key: str | None = None,
        embedding: bytes | None = None,
        now: float | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an encrypted workspace entry; idempotent when ``dedupe_key`` matches."""
        clean_ws, whash, _ = self.db_path(workspace_id)

        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_KINDS:
            raise ApiError(422, "validation_error", f"Unsupported workspace entry kind: {kind!r}.")

        clean_harness = str(harness or "").strip()
        if not clean_harness or not _HARNESS_RE.fullmatch(clean_harness):
            raise ApiError(422, "validation_error", "Invalid harness identifier.")

        clean_dedupe: str | None = None
        if dedupe_key is not None:
            raw_dk = str(dedupe_key).strip()
            if raw_dk:
                if len(raw_dk) > 256 or any(
                    unicodedata.category(ch).startswith("C") for ch in raw_dk
                ):
                    raise ApiError(422, "validation_error", "Invalid dedupe_key.")
                clean_dedupe = raw_dk

        secrets = self.s.configured_secrets()
        clean_summary = redact_workspace_text(summary, secrets)
        if not clean_summary:
            raise ApiError(422, "validation_error", "summary must be non-empty.")
        if len(clean_summary) > MAX_SUMMARY_CHARS:
            raise ApiError(
                422,
                "validation_error",
                f"summary exceeds maximum length of {MAX_SUMMARY_CHARS} characters.",
            )

        clean_body = redact_workspace_text(body, secrets)
        if len(clean_body) > MAX_BODY_CHARS:
            raise ApiError(
                422,
                "validation_error",
                f"body exceeds maximum length of {MAX_BODY_CHARS} characters.",
            )

        clean_files = _clean_str_seq(
            files, secrets, field_name="files", max_items=128, max_item_chars=512
        )
        clean_commit_sha = redact_workspace_text(commit_sha, secrets)[:64]
        clean_tags = _clean_str_seq(
            tags, secrets, field_name="tags", max_items=32, max_item_chars=64
        )
        clean_conversation_id = redact_workspace_text(conversation_id, secrets)[:128]
        clean_refs = _clean_str_seq(
            refs, secrets, field_name="refs", max_items=64, max_item_chars=256
        )

        if meta is None:
            clean_meta: dict[str, Any] = {}
        elif isinstance(meta, dict):
            clean_meta = _redact_json_value(meta, secrets)
        else:
            raise ApiError(422, "validation_error", "meta must be a JSON object.")

        payload_dict: dict[str, Any] = {
            "summary": clean_summary,
            "body": clean_body,
            "files": clean_files,
            "commit_sha": clean_commit_sha,
            "tags": clean_tags,
            "conversation_id": clean_conversation_id,
            "refs": clean_refs,
            "meta": clean_meta,
        }

        content_canonical = json.dumps(
            {
                "kind": clean_kind,
                "harness": clean_harness,
                **payload_dict,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        content_sha256 = hashlib.sha256(content_canonical).hexdigest()

        search_text = " ".join(
            part
            for part in (
                clean_summary,
                clean_body,
                " ".join(clean_files),
                " ".join(clean_tags),
                clean_kind,
                clean_harness,
            )
            if part
        )
        if is_semantic_blob(embedding):
            raw_vec = bytes(embedding)  # type: ignore[arg-type]
            vector_kind = "semantic"
        else:
            raw_vec = hash_vector_192(search_text)
            vector_kind = "legacy_hash"

        ts = self._resolve_timestamp(now)

        with self._workspace_lock(whash):
            opened = self._open_or_init(clean_ws, create=True, readonly=False, now=ts)
            assert opened is not None
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                if clean_dedupe is not None:
                    existing = conn.execute(
                        "SELECT * FROM workspace_entries WHERE dedupe_key = ?",
                        (clean_dedupe,),
                    ).fetchone()
                    if existing is not None:
                        conn.execute("COMMIT")
                        return {
                            "recorded": False,
                            "duplicate": True,
                            "entry": self._decode_row(clean_ws, whash, existing),
                        }

                meta_row = conn.execute(
                    "SELECT cursor FROM workspace_meta WHERE singleton = 1"
                ).fetchone()
                next_seq = (int(meta_row["cursor"]) if meta_row is not None else 0) + 1
                entry_id = f"wse_{uuid.uuid4().hex[:24]}"
                payload_blob = self.vault.seal(self._payload_aad(whash, entry_id), payload_dict)
                vector_blob = seal_vector_blob(
                    self.vault, self._vector_aad(whash, entry_id), raw_vec
                )
                conn.execute(
                    "INSERT INTO workspace_entries ("
                    "id, seq, dedupe_key, kind, harness, payload_blob, content_sha256, "
                    "vector_blob, vector_kind, superseded_by, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                    (
                        entry_id,
                        next_seq,
                        clean_dedupe,
                        clean_kind,
                        clean_harness,
                        payload_blob,
                        content_sha256,
                        vector_blob,
                        vector_kind,
                        ts,
                        ts,
                    ),
                )
                conn.execute(
                    "UPDATE workspace_meta "
                    "SET cursor = ?, updated_at = MAX(updated_at, ?) "
                    "WHERE singleton = 1",
                    (next_seq, ts),
                )
                conn.execute("COMMIT")
                entry = {
                    "id": entry_id,
                    "workspace_id": clean_ws,
                    "seq": next_seq,
                    "dedupe_key": clean_dedupe,
                    "kind": clean_kind,
                    "harness": clean_harness,
                    **payload_dict,
                    "content_sha256": content_sha256,
                    "vector_kind": vector_kind,
                    "superseded_by": None,
                    "created_at": ts,
                    "updated_at": ts,
                }
                return {"recorded": True, "duplicate": False, "entry": entry}
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def supersede_entry(
        self,
        workspace_id: str,
        entry_id: str,
        *,
        superseded_by: str,
        harness: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Mark an existing workspace entry as superseded (404 missing, 409 conflict)."""
        clean_ws, whash, _ = self.db_path(workspace_id)
        eid = str(entry_id or "").strip()
        target = str(superseded_by or "").strip()
        if not target or not _TARGET_ID_RE.fullmatch(target):
            raise ApiError(
                422,
                "validation_error",
                "superseded_by must be a valid non-empty entry identifier.",
            )
        if not eid:
            raise ApiError(404, "entry_not_found", "Workspace entry not found.")
        if target == eid:
            raise ApiError(422, "validation_error", "Workspace entry cannot supersede itself.")

        clean_harness = str(harness or "").strip()
        if clean_harness and not _HARNESS_RE.fullmatch(clean_harness):
            raise ApiError(422, "validation_error", "Invalid harness identifier.")

        ts = self._resolve_timestamp(now)

        with self._workspace_lock(whash):
            opened = self._open_or_init(clean_ws, create=False, readonly=False)
            if opened is None:
                raise ApiError(404, "entry_not_found", f"Workspace entry '{eid}' not found.")
            conn, _, _ = opened
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM workspace_entries WHERE id = ?", (eid,)
                ).fetchone()
                if row is None:
                    raise ApiError(404, "entry_not_found", f"Workspace entry '{eid}' not found.")

                existing_target = row["superseded_by"]
                if existing_target is not None:
                    if str(existing_target) != target:
                        raise ApiError(
                            409,
                            "already_superseded",
                            f"Workspace entry '{eid}' is already superseded by "
                            f"'{existing_target}'.",
                        )
                    conn.execute("COMMIT")
                    return {
                        "superseded": True,
                        "already_superseded": True,
                        "entry": self._decode_row(clean_ws, whash, row),
                    }

                payload_blob = row["payload_blob"]
                if clean_harness:
                    payload = self.vault.open(self._payload_aad(whash, eid), row["payload_blob"])
                    if not isinstance(payload, dict):
                        payload = {}
                    meta_obj = dict(payload.get("meta") or {})
                    meta_obj["superseded_by_harness"] = clean_harness
                    payload["meta"] = meta_obj
                    payload_blob = self.vault.seal(self._payload_aad(whash, eid), payload)

                conn.execute(
                    "UPDATE workspace_entries "
                    "SET superseded_by = ?, payload_blob = ?, updated_at = ? "
                    "WHERE id = ?",
                    (target, payload_blob, ts, eid),
                )
                conn.execute(
                    "UPDATE workspace_meta SET updated_at = MAX(updated_at, ?) WHERE singleton = 1",
                    (ts,),
                )
                updated_row = conn.execute(
                    "SELECT * FROM workspace_entries WHERE id = ?", (eid,)
                ).fetchone()
                assert updated_row is not None
                conn.execute("COMMIT")
                return {
                    "superseded": True,
                    "already_superseded": False,
                    "entry": self._decode_row(clean_ws, whash, updated_row),
                }
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Read, Recall, Brief & Admin Overview
    # ------------------------------------------------------------------

    def get_entry(self, workspace_id: str, entry_id: str) -> dict[str, Any] | None:
        """Fetch a single workspace entry by ID, or None without creating a DB."""
        clean_ws, _, _ = self.db_path(workspace_id)
        eid = str(entry_id or "").strip()
        if not eid:
            return None
        opened = self._open_or_init(clean_ws, create=False, readonly=True)
        if opened is None:
            return None
        conn, _, whash = opened
        try:
            row = conn.execute("SELECT * FROM workspace_entries WHERE id = ?", (eid,)).fetchone()
            if row is None:
                return None
            return self._decode_row(clean_ws, whash, row)
        finally:
            conn.close()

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
        """List workspace entries (newest-first when ``after_seq==0``, ascending when polling)."""
        clean_ws, _, _ = self.db_path(workspace_id)
        seq_floor = max(0, int(after_seq))
        clean_kind = str(kind).strip().lower() if kind is not None else ""
        if clean_kind and clean_kind not in VALID_KINDS:
            raise ApiError(422, "validation_error", f"Unsupported workspace entry kind: {kind!r}.")
        clean_harness = str(harness).strip() if harness is not None else ""
        bounded_limit = max(1, min(int(limit), MAX_LIST_LIMIT))

        opened = self._open_or_init(clean_ws, create=False, readonly=True)
        if opened is None:
            return {"workspace_id": clean_ws, "cursor": 0, "items": []}
        conn, _, whash = opened
        try:
            conn.execute("BEGIN")
            cursor = self._read_cursor(conn)
            clauses: list[str] = []
            params: list[Any] = []
            if seq_floor > 0:
                clauses.append("seq > ?")
                params.append(seq_floor)
            if clean_kind:
                clauses.append("kind = ?")
                params.append(clean_kind)
            if clean_harness:
                clauses.append("harness = ?")
                params.append(clean_harness)
            if not include_superseded:
                clauses.append("superseded_by IS NULL")

            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            order_dir = "ASC" if seq_floor > 0 else "DESC"
            rows = conn.execute(
                f"SELECT * FROM workspace_entries {where} ORDER BY seq {order_dir} LIMIT ?",
                (*params, bounded_limit),
            ).fetchall()
            items = [self._decode_row(clean_ws, whash, r) for r in rows]
            return {"workspace_id": clean_ws, "cursor": cursor, "items": items}
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()

    def recall(
        self,
        workspace_id: str,
        *,
        query: str,
        query_vector: bytes | None = None,
        kinds: Sequence[str] | None = None,
        harness: str | None = None,
        include_superseded: bool = False,
        limit: int = 10,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Hybrid vector + lexical + recency recall strictly within a single workspace DB."""
        clean_ws, _, _ = self.db_path(workspace_id)
        clean_kinds: list[str] = []
        if kinds is not None:
            if isinstance(kinds, str | bytes | bytearray | dict) or not isinstance(
                kinds, Sequence | set | frozenset
            ):
                raise ApiError(
                    422,
                    "validation_error",
                    "kinds must be a sequence of kind names, not a bare string.",
                )
            for item in kinds:
                k = str(item or "").strip().lower()
                if not k:
                    continue
                if k not in VALID_KINDS:
                    raise ApiError(
                        422, "validation_error", f"Unsupported workspace entry kind: {item!r}."
                    )
                if k not in clean_kinds:
                    clean_kinds.append(k)
        clean_harness = str(harness).strip() if harness is not None else ""
        bounded_limit = max(1, min(int(limit), MAX_RECALL_LIMIT))
        ts = self._resolve_timestamp(now)

        opened = self._open_or_init(clean_ws, create=False, readonly=True)
        if opened is None:
            return {"workspace_id": clean_ws, "cursor": 0, "items": []}
        conn, _, whash = opened
        try:
            conn.execute("BEGIN")
            cursor = self._read_cursor(conn)
            q_clean = str(query or "").strip()
            sem_qvec = bytes(query_vector) if is_semantic_blob(query_vector) else None
            if not q_clean and sem_qvec is None:
                return {"workspace_id": clean_ws, "cursor": cursor, "items": []}

            clauses: list[str] = []
            params: list[Any] = []
            if not include_superseded:
                clauses.append("superseded_by IS NULL")
            if clean_kinds:
                ph = ",".join("?" for _ in clean_kinds)
                clauses.append(f"kind IN ({ph})")
                params.extend(clean_kinds)
            if clean_harness:
                clauses.append("harness = ?")
                params.append(clean_harness)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM workspace_entries {where} ORDER BY seq DESC LIMIT ?",
                (*params, MAX_RECALL_SCAN),
            ).fetchall()

            q_terms = tokenize_cjk_terms(q_clean) if q_clean else set()
            leg_qvec = hash_vector_192(q_clean, tokens=q_terms) if q_clean else None

            hits: list[tuple[float, float, int, dict[str, Any]]] = []
            for r in rows:
                entry = self._decode_row(clean_ws, whash, r)
                vec = open_vector_blob(
                    self.vault, self._vector_aad(whash, entry["id"]), r["vector_blob"]
                )
                doc_text = " ".join(
                    part
                    for part in (
                        entry["summary"],
                        entry["body"],
                        " ".join(entry["files"]),
                        " ".join(entry["tags"]),
                        entry["kind"],
                        entry["harness"],
                    )
                    if part
                )
                doc_terms = tokenize_cjk_terms(doc_text)
                overlap = len(q_terms & doc_terms) if q_terms else 0
                lex_norm = lexical_overlap_norm(
                    overlap, len(q_terms), doc_term_count=len(doc_terms)
                )
                vec_sim, used_sem = resolve_vector_similarity(
                    vec, semantic_query_vec=sem_qvec, legacy_query_vec=leg_qvec
                )
                if used_sem:
                    if vec_sim < 0.32 and overlap == 0:
                        continue
                elif overlap == 0 and vec_sim < 0.35:
                    continue

                score = hybrid_score(
                    vec_sim,
                    lex_norm,
                    used_semantic=used_sem,
                    age_seconds=max(0.0, ts - float(entry["updated_at"])),
                    recency_weight=0.06,
                )
                if score <= 0.0:
                    continue
                scored_entry = {**entry, "score": round(score, 4)}
                hits.append((score, float(entry["updated_at"]), int(entry["seq"]), scored_entry))

            hits.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            return {
                "workspace_id": clean_ws,
                "cursor": cursor,
                "items": [item[3] for item in hits[:bounded_limit]],
            }
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()

    def brief(
        self,
        workspace_id: str,
        *,
        limit_decisions: int = 8,
        limit_recent: int = 8,
    ) -> dict[str, Any]:
        """Build a compact session-start workspace brief without creating missing DBs."""
        clean_ws, _, _ = self.db_path(workspace_id)
        lim_dec = max(0, min(int(limit_decisions), MAX_RECALL_LIMIT))
        lim_rec = max(0, min(int(limit_recent), MAX_RECALL_LIMIT))

        opened = self._open_or_init(clean_ws, create=False, readonly=True)
        if opened is None:
            return {
                "workspace_id": clean_ws,
                "cursor": 0,
                "stats": {
                    "total_entries": 0,
                    "active_entries": 0,
                    "superseded_entries": 0,
                    "by_kind": {},
                    "by_harness": {},
                },
                "active_decisions": [],
                "recent_handoffs": [],
                "recent_entries": [],
            }
        conn, _, whash = opened
        try:
            conn.execute("BEGIN")
            cursor = self._read_cursor(conn)
            counts = conn.execute(
                "SELECT "
                "COUNT(*) AS total, "
                "SUM(CASE WHEN superseded_by IS NULL THEN 1 ELSE 0 END) AS active, "
                "SUM(CASE WHEN superseded_by IS NOT NULL THEN 1 ELSE 0 END) AS superseded "
                "FROM workspace_entries"
            ).fetchone()
            by_kind = {
                str(r["kind"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT kind, COUNT(*) AS cnt FROM workspace_entries "
                    "WHERE superseded_by IS NULL GROUP BY kind"
                ).fetchall()
            }
            by_harness = {
                str(r["harness"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT harness, COUNT(*) AS cnt FROM workspace_entries "
                    "WHERE superseded_by IS NULL GROUP BY harness"
                ).fetchall()
            }

            decision_rows = (
                conn.execute(
                    "SELECT * FROM workspace_entries "
                    "WHERE kind = 'decision' AND superseded_by IS NULL "
                    "ORDER BY seq DESC LIMIT ?",
                    (lim_dec,),
                ).fetchall()
                if lim_dec > 0
                else []
            )
            handoff_rows = (
                conn.execute(
                    "SELECT * FROM workspace_entries "
                    "WHERE kind = 'handoff' AND superseded_by IS NULL "
                    "ORDER BY seq DESC LIMIT ?",
                    (lim_rec,),
                ).fetchall()
                if lim_rec > 0
                else []
            )
            recent_rows = (
                conn.execute(
                    "SELECT * FROM workspace_entries "
                    "WHERE superseded_by IS NULL "
                    "ORDER BY seq DESC LIMIT ?",
                    (lim_rec,),
                ).fetchall()
                if lim_rec > 0
                else []
            )
            return {
                "workspace_id": clean_ws,
                "cursor": cursor,
                "stats": {
                    "total_entries": int(counts["total"] or 0),
                    "active_entries": int(counts["active"] or 0),
                    "superseded_entries": int(counts["superseded"] or 0),
                    "by_kind": by_kind,
                    "by_harness": by_harness,
                },
                "active_decisions": [self._decode_row(clean_ws, whash, r) for r in decision_rows],
                "recent_handoffs": [self._decode_row(clean_ws, whash, r) for r in handoff_rows],
                "recent_entries": [self._decode_row(clean_ws, whash, r) for r in recent_rows],
            }
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()

    def list_workspaces(self) -> list[dict[str, Any]]:
        """List metadata for all existing encrypted workspace DBs (admin/owner overview)."""
        check_not_symlink(self.workspaces_dir, root=self.s.memory_data_dir)
        if not self.workspaces_dir.exists():
            return []

        out: list[dict[str, Any]] = []
        for path in sorted(self.workspaces_dir.glob("*.sqlite3")):
            whash = path.stem
            if not _SHA256_HEX_RE.fullmatch(whash):
                continue
            try:
                conn = open_sqlite(
                    path,
                    readonly=True,
                    durable=self.s.sqlite_durable,
                    root=self.s.memory_data_dir,
                )
                try:
                    conn.execute("BEGIN")
                    meta = conn.execute(
                        "SELECT workspace_id_blob, cursor, created_at, updated_at "
                        "FROM workspace_meta WHERE singleton = 1"
                    ).fetchone()
                    if meta is None:
                        continue
                    ws_id = str(self.vault.open(self._meta_aad(whash), meta["workspace_id_blob"]))
                    if scope_hash(ws_id) != whash:
                        continue
                    counts = conn.execute(
                        "SELECT "
                        "COUNT(*) AS total, "
                        "SUM(CASE WHEN superseded_by IS NULL THEN 1 ELSE 0 END) AS active "
                        "FROM workspace_entries"
                    ).fetchone()
                    out.append(
                        {
                            "workspace_id": ws_id,
                            "workspace_hash": whash,
                            "cursor": int(meta["cursor"]),
                            "entry_count": int(counts["total"] or 0),
                            "active_entry_count": int(counts["active"] or 0),
                            "created_at": float(meta["created_at"]),
                            "updated_at": float(meta["updated_at"]),
                        }
                    )
                finally:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    conn.close()
            except Exception:
                continue
        out.sort(key=lambda item: (-item["updated_at"], item["workspace_id"]))
        return out

    def _workspace_db_bytes(self, path: Path) -> int:
        total = 0
        for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            try:
                if not candidate.is_symlink() and candidate.is_file():
                    total += int(candidate.stat().st_size)
            except OSError:
                continue
        return total

    def list_backfill_entries(self, *, limit: int = 32) -> list[dict[str, Any]]:
        """Select active Zone V2 workspace entries needing E1 semantic vector backfill."""
        check_not_symlink(self.workspaces_dir, root=self.s.memory_data_dir)
        if not self.workspaces_dir.exists() or limit <= 0:
            return []

        cap = max(1, int(limit))
        secrets = self.s.configured_secrets()
        jobs: list[dict[str, Any]] = []
        for path in sorted(self.workspaces_dir.glob("*.sqlite3")):
            if path.is_symlink():
                continue
            whash = path.stem
            if not _SHA256_HEX_RE.fullmatch(whash):
                continue
            try:
                conn = open_sqlite(
                    path,
                    readonly=True,
                    durable=self.s.sqlite_durable,
                    root=self.s.memory_data_dir,
                )
                try:
                    conn.execute("BEGIN")
                    meta = conn.execute(
                        "SELECT workspace_id_blob FROM workspace_meta WHERE singleton = 1"
                    ).fetchone()
                    if meta is None:
                        continue
                    ws_id = str(self.vault.open(self._meta_aad(whash), meta["workspace_id_blob"]))
                    if scope_hash(ws_id) != whash:
                        continue
                    rows = conn.execute(
                        "SELECT id, kind, harness, payload_blob, vector_blob, vector_kind "
                        "FROM workspace_entries "
                        "WHERE superseded_by IS NULL "
                        "ORDER BY updated_at DESC, seq DESC"
                    ).fetchall()
                    for row in rows:
                        eid = str(row["id"])
                        vkind = str(row["vector_kind"] or "")
                        vec = try_open_vector_blob(
                            self.vault, self._vector_aad(whash, eid), row["vector_blob"]
                        )
                        if vkind == "semantic" and is_semantic_blob(vec):
                            continue
                        payload = self.vault.open(
                            self._payload_aad(whash, eid), row["payload_blob"]
                        )
                        if not isinstance(payload, dict):
                            continue
                        redacted_summary = redact_workspace_text(
                            payload.get("summary") or "", secrets
                        )
                        if not redacted_summary:
                            continue
                        redacted_body = redact_workspace_text(payload.get("body") or "", secrets)
                        raw_files = list(payload.get("files") or [])[:32]
                        raw_tags = list(payload.get("tags") or [])[:32]
                        redacted_files = " ".join(
                            fc for f in raw_files if (fc := redact_workspace_text(f, secrets))
                        )
                        redacted_tags = " ".join(
                            tc for t in raw_tags if (tc := redact_workspace_text(t, secrets))
                        )
                        doc_text = build_workspace_embed_text(
                            self.s.embedding_model,
                            summary=redacted_summary,
                            body=redacted_body,
                            files=redacted_files,
                            tags=redacted_tags,
                            kind=str(row["kind"] or ""),
                            harness=str(row["harness"] or ""),
                            max_chars=12000,
                        )
                        if not doc_text:
                            continue
                        jobs.append({"workspace_id": ws_id, "entry_id": eid, "text": doc_text})
                        if len(jobs) >= cap:
                            return jobs
                finally:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    conn.close()
            except Exception:
                continue
        return jobs

    def apply_backfill_entries(
        self,
        updates: Sequence[tuple[str, str, bytes | None]],
    ) -> int:
        """Persist freshly embedded E1 semantic vectors into isolated workspace DBs."""
        by_ws: dict[str, list[tuple[str, bytes]]] = {}
        for ws_id, entry_id, semantic_blob in updates:
            clean_eid = str(entry_id or "").strip()
            if not ws_id or not clean_eid or not is_semantic_blob(semantic_blob):
                continue
            by_ws.setdefault(str(ws_id), []).append((clean_eid, bytes(semantic_blob)))  # type: ignore[arg-type]

        updated_total = 0
        for raw_ws, items in by_ws.items():
            try:
                clean_ws, whash, _ = self.db_path(raw_ws)
            except ApiError:
                continue
            with self._workspace_lock(whash):
                opened = self._open_or_init(clean_ws, create=False, readonly=False)
                if opened is None:
                    continue
                conn, _, _ = opened
                try:
                    ts = self._now()
                    conn.execute("BEGIN IMMEDIATE")
                    changed = 0
                    for eid, blob in items:
                        # Seal using _vector_aad(whash, eid) to match record_entry() & recall().
                        sealed = seal_vector_blob(self.vault, self._vector_aad(whash, eid), blob)
                        cur = conn.execute(
                            "UPDATE workspace_entries "
                            "SET vector_blob = ?, vector_kind = 'semantic', updated_at = ? "
                            "WHERE id = ?",
                            (sealed, ts, eid),
                        )
                        changed += max(0, int(cur.rowcount or 0))
                    if changed > 0:
                        conn.execute(
                            "UPDATE workspace_meta "
                            "SET cursor = cursor + ?, updated_at = MAX(updated_at, ?) "
                            "WHERE singleton = 1",
                            (changed, ts),
                        )
                    conn.execute("COMMIT")
                    updated_total += changed
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()
        return updated_total

    def explore_workspaces(
        self,
        *,
        workspace_id: str | None = None,
        kind: str | None = None,
        harness: str | None = None,
        q: str | None = None,
        include_superseded: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Owner/Inspector overview & cross-workspace entry explorer (read-only)."""
        check_not_symlink(self.workspaces_dir, root=self.s.memory_data_dir)
        target_ws: str | None = None
        if workspace_id is not None and str(workspace_id).strip():
            target_ws = validate_workspace_id(str(workspace_id).strip())

        clean_kind = str(kind).strip().lower() if kind is not None else ""
        if clean_kind == "all":
            clean_kind = ""
        if clean_kind and clean_kind not in VALID_KINDS:
            raise ApiError(422, "validation_error", f"Unsupported workspace entry kind: {kind!r}.")

        clean_harness = str(harness).strip() if harness is not None else ""
        if clean_harness.lower() == "all":
            clean_harness = ""
        harness_cf = clean_harness.casefold()

        q_clean = str(q or "").strip().casefold()
        q_terms = [part for part in q_clean.split() if part] if q_clean else []

        bounded_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        off = max(0, int(offset))

        if not self.workspaces_dir.exists():
            return {"workspaces": [], "entries": [], "total_entries": 0}

        workspaces: list[dict[str, Any]] = []
        matched_entries: list[dict[str, Any]] = []

        for path in sorted(self.workspaces_dir.glob("*.sqlite3")):
            if path.is_symlink():
                continue
            whash = path.stem
            if not _SHA256_HEX_RE.fullmatch(whash):
                continue
            try:
                conn = open_sqlite(
                    path,
                    readonly=True,
                    durable=self.s.sqlite_durable,
                    root=self.s.memory_data_dir,
                )
                try:
                    conn.execute("BEGIN")
                    meta = conn.execute(
                        "SELECT workspace_id_blob, cursor, created_at, updated_at "
                        "FROM workspace_meta WHERE singleton = 1"
                    ).fetchone()
                    if meta is None:
                        continue
                    ws_id = str(self.vault.open(self._meta_aad(whash), meta["workspace_id_blob"]))
                    if scope_hash(ws_id) != whash:
                        continue

                    counts = conn.execute(
                        "SELECT "
                        "COUNT(*) AS total, "
                        "SUM(CASE WHEN superseded_by IS NULL THEN 1 ELSE 0 END) AS active, "
                        "SUM(CASE WHEN superseded_by IS NULL AND vector_kind = 'semantic' "
                        "THEN 1 ELSE 0 END) AS sem_active "
                        "FROM workspace_entries"
                    ).fetchone()
                    kinds_breakdown = {
                        str(r["kind"]): int(r["cnt"])
                        for r in conn.execute(
                            "SELECT kind, COUNT(*) AS cnt FROM workspace_entries "
                            "WHERE superseded_by IS NULL GROUP BY kind"
                        ).fetchall()
                    }
                    workspaces.append(
                        {
                            "workspace_id": ws_id,
                            "workspace_hash": whash,
                            "entries_count": int(counts["total"] or 0),
                            "active_count": int(counts["active"] or 0),
                            "semantic_vector_count": int(counts["sem_active"] or 0),
                            "cursor": int(meta["cursor"]),
                            "updated_at": float(meta["updated_at"]),
                            "db_bytes": self._workspace_db_bytes(path),
                            "kinds_breakdown": kinds_breakdown,
                        }
                    )

                    if target_ws is not None and ws_id != target_ws:
                        continue

                    clauses: list[str] = []
                    params: list[Any] = []
                    if not include_superseded:
                        clauses.append("superseded_by IS NULL")
                    if clean_kind:
                        clauses.append("kind = ?")
                        params.append(clean_kind)
                    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                    rows = conn.execute(
                        f"SELECT * FROM workspace_entries {where} "
                        "ORDER BY updated_at DESC, seq DESC",
                        params,
                    ).fetchall()
                    for r in rows:
                        if harness_cf and str(r["harness"]).casefold() != harness_cf:
                            continue
                        entry = self._decode_row(ws_id, whash, r)
                        if q_terms:
                            haystack = " ".join(
                                (
                                    entry["workspace_id"],
                                    entry["summary"],
                                    entry["body"],
                                    " ".join(entry["files"]),
                                    " ".join(entry["tags"]),
                                )
                            ).casefold()
                            if not all(term in haystack for term in q_terms):
                                continue
                        matched_entries.append(entry)
                finally:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    conn.close()
            except Exception:
                continue

        workspaces.sort(key=lambda item: (-item["updated_at"], item["workspace_id"]))
        matched_entries.sort(
            key=lambda item: (-float(item["updated_at"]), -int(item["seq"]), item["id"])
        )
        total_entries = len(matched_entries)
        return {
            "workspaces": workspaces,
            "entries": matched_entries[off : off + bounded_limit],
            "total_entries": total_entries,
        }
