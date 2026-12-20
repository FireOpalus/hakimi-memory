"""Zone K physically isolated encrypted multimodal knowledge vault (`knowledge.sqlite3`).

Physical isolation invariants:
- Dedicated encrypted SQLite database `<memory_data_dir>/knowledge.sqlite3` (`0o600`, no symlinks).
- Context-bound Fernet AADs:
    * `knowledge:doc:{doc_id}`
    * `knowledge:chunk:{chunk_id}`
    * `knowledge:vec:{chunk_id}`
    * `knowledge:asset:{doc_id}` (prefix-bound binary blob)
- NEVER opened by Zone 0 (world) or Zone 1 (session) endpoints/tokens.
- NEVER enters `SessionStart` `/v1/session-context` or `topic_layout.py` Spherical K-means fitting.
- In-memory `:memory:` CJK FTS5 (`unicode61`) + `float32` NumPy hybrid RRF search rebuilt lazily on
  DB fingerprint/cursor change (zero plaintext persisted to disk).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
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

import numpy as np

from ..auth import ApiError, clean_text, redact_secrets
from ..config import Settings
from ..pipeline.embedder import build_titled_doc_text
from ..vault import (
    Vault,
    VaultError,
    is_semantic_blob,
    seal_vector_blob,
    semantic_blob_to_numpy,
    tokenize_cjk_terms,
    try_open_vector_blob,
    weighted_lexical_overlap_norm,
)
from .sqlite_util import (
    build_fts5_match_query,
    check_not_symlink,
    cjk_fts_text,
    db_fingerprint,
    ensure_private_db_file,
    open_sqlite,
)

VALID_ORIGINS: frozenset[str] = frozenset({"auto_distilled", "imported_file", "manual_note"})
VALID_CATEGORIES: frozenset[str] = frozenset(
    {"thesis", "research", "engineering_pitfall", "architecture", "concept", "idea"}
)
VALID_DOC_MODALITIES: frozenset[str] = frozenset({"markdown", "pdf", "latex", "image", "code"})
VALID_CHUNK_MODALITIES: frozenset[str] = frozenset({"text", "image", "pdf_page", "formula", "code"})
VALID_VECTOR_KINDS: frozenset[str] = frozenset({"none", "semantic", "legacy_hash"})
VALID_RELATED_MEMORY_PREFIXES: tuple[str, ...] = (
    "notebook:",
    "note:",
    "fact:",
    "self:",
    "entity:",
)

MAX_PREVIEW_DATA_URL_LEN = 88000
PREVIEW_DATA_URL_RE = re.compile(r"^data:image/(png|jpeg|webp|svg\+xml);base64,([A-Za-z0-9+/=]+)\Z")
_SVG_DANGEROUS_RE = re.compile(
    r"(?:"
    r"<\s*script\b"
    r"|(?<![A-Za-z0-9_-])on[a-z]{2,32}\s*="
    r"|javascript\s*:"
    r"|vbscript\s*:"
    r"|data\s*:\s*text/html"
    r"|data\s*:\s*image/svg\+xml"
    r"|<\s*foreignobject\b"
    r"|<\s*iframe\b"
    r"|<\s*object\b"
    r"|<\s*embed\b"
    r"|<\s*(?:set|animate|animatemotion|animatetransform)\b"
    r")",
    re.IGNORECASE,
)
_TITLE_NORM_RE = re.compile(r"[\s\W_]+", re.UNICODE)

KNOWLEDGE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS knowledge_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        cursor INTEGER NOT NULL DEFAULT 0,
        embedding_spec TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_docs (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        origin TEXT NOT NULL CHECK(origin IN ('auto_distilled','imported_file','manual_note')),
        category TEXT NOT NULL CHECK(
            category IN (
                'thesis','research','engineering_pitfall','architecture','concept','idea'
            )
        ),
        modality TEXT NOT NULL CHECK(modality IN ('markdown','pdf','latex','image','code')),
        payload_blob BLOB NOT NULL,
        chunk_count INTEGER NOT NULL DEFAULT 0,
        heat INTEGER NOT NULL DEFAULT 1,
        pinned INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_chunks (
        id TEXT PRIMARY KEY,
        doc_id TEXT NOT NULL REFERENCES knowledge_docs(id) ON DELETE CASCADE,
        chunk_index INTEGER NOT NULL,
        modality TEXT NOT NULL CHECK(modality IN ('text','image','pdf_page','formula','code')),
        section_heading TEXT NOT NULL DEFAULT '',
        page_number INTEGER,
        payload_blob BLOB NOT NULL,
        vector_blob BLOB,
        vector_kind TEXT NOT NULL DEFAULT 'none'
            CHECK(vector_kind IN ('none','semantic','legacy_hash')),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_assets (
        doc_id TEXT PRIMARY KEY REFERENCES knowledge_docs(id) ON DELETE CASCADE,
        mime_type TEXT NOT NULL,
        filename TEXT NOT NULL DEFAULT '',
        byte_size INTEGER NOT NULL,
        asset_blob BLOB NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_knowledge_docs_list "
    "ON knowledge_docs(archived, pinned DESC, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_knowledge_docs_facets "
    "ON knowledge_docs(origin, category, modality)",
    "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_doc_idx "
    "ON knowledge_chunks(doc_id, chunk_index)",
    "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_vkind "
    "ON knowledge_chunks(vector_kind, updated_at DESC)",
)


def is_safe_svg_text(svg_text: str) -> bool:
    """Return True iff SVG markup contains an <svg root and zero active script/event vectors."""
    if not isinstance(svg_text, str) or "<svg" not in svg_text.lower():
        return False
    # Check both raw markup and HTML-unescaped text (catches entity-obfuscated event handlers).
    unescaped = html.unescape(svg_text)
    if _SVG_DANGEROUS_RE.search(svg_text) or _SVG_DANGEROUS_RE.search(unescaped):
        return False
    return True


def _matches_raster_magic(subtype: str, raw: bytes) -> bool:
    if subtype == "png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if subtype == "jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if subtype == "webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def sanitize_preview_data_url(url: str | None) -> str:
    """Strictly validate a preview image data URL; returns ``""`` for any unsafe or invalid input.

    Allows ONLY ``^data:image/(png|jpeg|webp|svg\\+xml);base64,[A-Za-z0-9+/=]+$`` with
    length ``<= 88000``. Decodes the payload to verify image magic bytes and strictly reject
    any ``<script``, ``on[a-z]+=``, ``javascript:``, or active HTML elements inside SVG.
    """
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_PREVIEW_DATA_URL_LEN:
        return ""
    m = PREVIEW_DATA_URL_RE.fullmatch(cleaned)
    if m is None:
        return ""
    subtype = m.group(1)
    b64_body = m.group(2)
    try:
        decoded = base64.b64decode(b64_body.encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        return ""
    if not decoded:
        return ""
    if subtype == "svg+xml":
        try:
            svg_text = decoded.decode("utf-8")
        except UnicodeDecodeError:
            return ""
        if not is_safe_svg_text(svg_text):
            return ""
        return cleaned
    if not _matches_raster_magic(subtype, decoded):
        return ""
    return cleaned


def _norm_title_key(title: str) -> str:
    norm = unicodedata.normalize("NFKC", str(title or "")).casefold()
    return _TITLE_NORM_RE.sub("", norm)


def _clean_tags(tags: Sequence[str], secrets: Sequence[str], *, limit: int = 16) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        s = clean_text(redact_secrets(str(raw or ""), list(secrets))).lstrip("#")[:48]
        if not s:
            continue
        low = s.casefold()
        if low not in seen:
            seen.add(low)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _clean_entities(
    entities: Sequence[str], secrets: Sequence[str], *, limit: int = 32
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in entities:
        s = clean_text(redact_secrets(str(raw or ""), list(secrets)))[:64]
        if not s:
            continue
        low = s.casefold()
        if low not in seen:
            seen.add(low)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _clean_evidence_ids(ids: Sequence[str], *, limit: int = 64) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        s = str(raw or "").strip()[:128]
        if s and s not in seen:
            seen.add(s)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _clean_related_memory_ids(
    ids: Sequence[str], secrets: Sequence[str], *, limit: int = 32
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    secret_list = list(secrets)
    for raw in ids:
        s = clean_text(redact_secrets(str(raw or ""), secret_list)).strip()[:160]
        if not s or ":" not in s:
            continue
        raw_prefix, raw_suffix = s.split(":", 1)
        norm_prefix = f"{raw_prefix.strip().lower()}:"
        clean_suffix = raw_suffix.strip()
        if norm_prefix not in VALID_RELATED_MEMORY_PREFIXES or not clean_suffix:
            continue
        normalized = f"{norm_prefix}{clean_suffix}"
        if normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
            if len(out) >= limit:
                break
    return out


def _build_snippet(text: str, query: str, *, max_chars: int = 280) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    if len(raw) <= max_chars:
        return raw
    terms = sorted(tokenize_cjk_terms(query), key=len, reverse=True)
    low = raw.lower()
    hit_pos = -1
    for t in terms:
        pos = low.find(t)
        if pos != -1:
            hit_pos = pos
            break
    if hit_pos <= 40:
        return raw[:max_chars].rstrip() + "…"
    start = max(0, hit_pos - 60)
    end = min(len(raw), start + max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(raw) else ""
    return prefix + raw[start:end].strip() + suffix


class KnowledgeStore:
    """Physically isolated encrypted SQLite store + in-memory hybrid FTS5/NumPy search index."""

    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        *,
        db_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.vault = vault
        self.db_path = Path(db_path) if db_path is not None else settings.knowledge_db_path
        self._clock = clock
        self._lock = threading.RLock()
        self._initialized = False

        # Ephemeral in-memory hybrid search index (rebuilt automatically on DB change).
        self._index_fp: tuple[int, ...] | None = None
        self._index_cursor: int = -1
        self._fts_conn: sqlite3.Connection | None = None
        self._doc_map: dict[str, dict[str, Any]] = {}
        self._chunks: list[dict[str, Any]] = []
        self._chunk_by_id: dict[str, int] = {}
        self._sem_matrices: dict[int, tuple[np.ndarray, list[int]]] = {}

    def _now(self) -> float:
        return float(self._clock())

    def _embedding_spec(self) -> str:
        return f"{self.s.embedding_model}:{self.s.embedding_dim}"

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        return open_sqlite(
            self.db_path,
            readonly=readonly,
            durable=self.s.sqlite_durable,
            root=self.s.memory_data_dir,
        )

    def initialize(self) -> None:
        with self._lock:
            check_not_symlink(self.db_path, root=self.s.memory_data_dir)
            if self._initialized and self.db_path.exists():
                return
            ensure_private_db_file(self.db_path, root=self.s.memory_data_dir)
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for stmt in KNOWLEDGE_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                now = self._now()
                conn.execute(
                    "INSERT OR IGNORE INTO knowledge_meta("
                    "singleton, cursor, embedding_spec, updated_at"
                    ") VALUES(1, 0, ?, ?)",
                    (self._embedding_spec(), now),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._initialized = True

    def invalidate_index(self) -> None:
        with self._lock:
            self._index_fp = None
            self._index_cursor = -1

    def _bump_cursor(self, conn: sqlite3.Connection, now: float) -> int:
        conn.execute(
            "INSERT INTO knowledge_meta(singleton, cursor, embedding_spec, updated_at) "
            "VALUES(1, 1, ?, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET "
            "cursor = cursor + 1, embedding_spec = excluded.embedding_spec, "
            "updated_at = excluded.updated_at",
            (self._embedding_spec(), now),
        )
        row = conn.execute("SELECT cursor FROM knowledge_meta WHERE singleton=1").fetchone()
        return int(row[0]) if row else 1

    def _seal_asset_bytes(self, doc_id: str, raw_bytes: bytes) -> bytes:
        prefix = f"knowledge:asset:{doc_id}\0".encode()
        return self.vault.encrypt_bytes(prefix + raw_bytes)

    def _open_asset_bytes(self, doc_id: str, token: bytes | memoryview) -> bytes | None:
        prefix = f"knowledge:asset:{doc_id}\0".encode()
        try:
            plain = self.vault.decrypt_bytes(bytes(token))
        except (VaultError, TypeError, ValueError):
            return None
        if len(plain) < len(prefix) or not hmac.compare_digest(plain[: len(prefix)], prefix):
            return None
        return plain[len(prefix) :]

    def _decode_doc_row(self, row: sqlite3.Row) -> dict[str, Any]:
        doc_id = str(row["id"])
        opened = self.vault.open(f"knowledge:doc:{doc_id}", row["payload_blob"])
        if not isinstance(opened, dict):
            opened = {}
        preview_url = sanitize_preview_data_url(opened.get("preview_data_url"))
        meta = dict(opened.get("meta") or {}) if isinstance(opened.get("meta"), dict) else {}
        has_asset = bool(meta.get("has_asset", False))
        meta["has_asset"] = has_asset
        return {
            "id": doc_id,
            "node_id": f"knowledge:{doc_id}",
            "dedupe_key": row["dedupe_key"],
            "origin": str(row["origin"]),
            "category": str(row["category"]),
            "modality": str(row["modality"]),
            "title": str(opened.get("title") or doc_id),
            "summary": str(opened.get("summary") or ""),
            "source_uri": str(opened.get("source_uri") or ""),
            "filename": str(opened.get("filename") or ""),
            "mime_type": str(opened.get("mime_type") or ""),
            "tags": list(opened.get("tags") or []),
            "entities": list(opened.get("entities") or []),
            "evidence_event_ids": list(opened.get("evidence_event_ids") or []),
            "related_memory_ids": list(opened.get("related_memory_ids") or []),
            "preview_data_url": preview_url,
            "has_asset": has_asset,
            "formula_latex": str(opened.get("formula_latex") or ""),
            "chunk_count": int(row["chunk_count"] or 0),
            "heat": int(row["heat"] or 1),
            "pinned": bool(row["pinned"]),
            "archived": bool(row["archived"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "meta": meta,
        }

    def _decode_chunk_row(
        self, row: sqlite3.Row, *, include_vector: bool = False
    ) -> tuple[dict[str, Any], bytes | None]:
        chunk_id = str(row["id"])
        opened = self.vault.open(f"knowledge:chunk:{chunk_id}", row["payload_blob"])
        if not isinstance(opened, dict):
            opened = {}
        vec_raw: bytes | None = None
        if include_vector and row["vector_blob"] is not None:
            vec_raw = try_open_vector_blob(
                self.vault, f"knowledge:vec:{chunk_id}", row["vector_blob"]
            )
        chunk = {
            "id": chunk_id,
            "doc_id": str(row["doc_id"]),
            "chunk_index": int(row["chunk_index"]),
            "modality": str(row["modality"]),
            "section_heading": str(row["section_heading"] or ""),
            "page_number": int(row["page_number"]) if row["page_number"] is not None else None,
            "text": str(opened.get("text") or ""),
            "formula_latex": str(opened.get("formula_latex") or ""),
            "caption": str(opened.get("caption") or ""),
            "vector_kind": str(row["vector_kind"] or "none"),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "meta": dict(opened.get("meta") or {}) if isinstance(opened.get("meta"), dict) else {},
        }
        return chunk, vec_raw

    # ------------------------------------------------------------------
    # CRUD & Stats
    # ------------------------------------------------------------------

    def _has_db(self) -> bool:
        check_not_symlink(self.db_path, root=self.s.memory_data_dir)
        return self.db_path.exists()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            if not self._has_db():
                return {
                    "total_docs": 0,
                    "archived_docs": 0,
                    "all_docs": 0,
                    "total_chunks": 0,
                    "semantic_chunks": 0,
                    "legacy_hash_chunks": 0,
                    "pending_vector_chunks": 0,
                    "vector_coverage": 1.0,
                    "by_origin": {k: 0 for k in sorted(VALID_ORIGINS)},
                    "by_category": {k: 0 for k in sorted(VALID_CATEGORIES)},
                    "by_modality": {k: 0 for k in sorted(VALID_DOC_MODALITIES)},
                    "cursor": 0,
                    "embedding_spec": self._embedding_spec(),
                }
            self.initialize()
            conn = self._connect(readonly=True)
            try:
                cur_row = conn.execute(
                    "SELECT cursor, embedding_spec, updated_at "
                    "FROM knowledge_meta WHERE singleton=1"
                ).fetchone()
                cursor = int(cur_row["cursor"]) if cur_row else 0
                emb_spec = str(cur_row["embedding_spec"]) if cur_row else self._embedding_spec()

                by_origin: dict[str, int] = {k: 0 for k in sorted(VALID_ORIGINS)}
                by_category: dict[str, int] = {k: 0 for k in sorted(VALID_CATEGORIES)}
                by_modality: dict[str, int] = {k: 0 for k in sorted(VALID_DOC_MODALITIES)}

                active_docs = 0
                archived_docs = 0
                for r in conn.execute(
                    "SELECT origin, category, modality, archived FROM knowledge_docs"
                ).fetchall():
                    if int(r["archived"] or 0):
                        archived_docs += 1
                        continue
                    active_docs += 1
                    o = str(r["origin"])
                    c = str(r["category"])
                    m = str(r["modality"])
                    by_origin[o] = by_origin.get(o, 0) + 1
                    by_category[c] = by_category.get(c, 0) + 1
                    by_modality[m] = by_modality.get(m, 0) + 1

                chunk_counts = {"semantic": 0, "legacy_hash": 0, "none": 0}
                for cr in conn.execute(
                    "SELECT c.vector_kind, COUNT(*) AS cnt "
                    "FROM knowledge_chunks c "
                    "JOIN knowledge_docs d ON d.id = c.doc_id "
                    "WHERE d.archived = 0 "
                    "GROUP BY c.vector_kind"
                ).fetchall():
                    vk = str(cr["vector_kind"] or "none")
                    cnt = int(cr["cnt"] or 0)
                    if vk in chunk_counts:
                        chunk_counts[vk] += cnt
                    else:
                        chunk_counts["none"] += cnt

                total_chunks = sum(chunk_counts.values())
                sem_chunks = chunk_counts["semantic"]
                coverage = round(sem_chunks / total_chunks, 4) if total_chunks else 1.0
                return {
                    "total_docs": active_docs,
                    "archived_docs": archived_docs,
                    "all_docs": active_docs + archived_docs,
                    "total_chunks": total_chunks,
                    "semantic_chunks": sem_chunks,
                    "legacy_hash_chunks": chunk_counts["legacy_hash"],
                    "pending_vector_chunks": total_chunks - sem_chunks,
                    "vector_coverage": coverage,
                    "by_origin": by_origin,
                    "by_category": by_category,
                    "by_modality": by_modality,
                    "cursor": cursor,
                    "embedding_spec": emb_spec,
                }
            finally:
                conn.close()

    def upsert_document_with_chunks(
        self,
        *,
        title: str,
        chunks: Sequence[dict[str, Any]],
        origin: str = "manual_note",
        category: str = "concept",
        modality: str = "markdown",
        summary: str = "",
        source_uri: str = "",
        filename: str = "",
        mime_type: str = "",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        evidence_event_ids: Sequence[str] = (),
        related_memory_ids: Sequence[str] = (),
        preview_data_url: str = "",
        formula_latex: str = "",
        dedupe_key: str | None = None,
        doc_id: str | None = None,
        pinned: bool = False,
        heat: int = 1,
        meta: dict[str, Any] | None = None,
        asset_bytes: bytes | None = None,
        asset_mime: str = "",
        asset_filename: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        self.initialize()
        if origin not in VALID_ORIGINS:
            raise ApiError(422, "invalid_origin", f"Unsupported knowledge origin: {origin!r}")
        if category not in VALID_CATEGORIES:
            raise ApiError(422, "invalid_category", f"Unsupported knowledge category: {category!r}")
        if modality not in VALID_DOC_MODALITIES:
            raise ApiError(422, "invalid_modality", f"Unsupported knowledge modality: {modality!r}")
        if not chunks:
            raise ApiError(422, "empty_chunks", "Knowledge document must contain at least 1 chunk.")

        secrets = self.s.configured_secrets()
        clean_title = clean_text(redact_secrets(title, secrets))[:200]
        if not clean_title:
            raise ApiError(422, "empty_title", "Knowledge document title is required.")

        clean_summary = clean_text(redact_secrets(summary, secrets))[:800]
        clean_source_uri = clean_text(redact_secrets(source_uri, secrets))[:500]
        clean_filename = clean_text(redact_secrets(filename, secrets))[:255]
        clean_mime = clean_text(mime_type)[:128]
        clean_tags = _clean_tags(tags, secrets)
        clean_entities = _clean_entities(entities, secrets)
        clean_eids = _clean_evidence_ids(evidence_event_ids)
        clean_related_mids = _clean_related_memory_ids(related_memory_ids, secrets)
        clean_formula = redact_secrets(str(formula_latex or "").strip(), secrets)[:4000]
        safe_preview = sanitize_preview_data_url(preview_data_url)
        clean_dkey = (
            str(dedupe_key).strip()[:256]
            if dedupe_key is not None and str(dedupe_key).strip()
            else None
        )
        ts = self._now() if now is None else float(now)

        prepared_chunks: list[dict[str, Any]] = []
        for idx, ch in enumerate(chunks):
            ch_mod = str(ch.get("modality") or "text").strip()
            if ch_mod not in VALID_CHUNK_MODALITIES:
                ch_mod = "text"
            ch_text = redact_secrets(str(ch.get("text") or ""), secrets).strip()[:24000]
            ch_formula = redact_secrets(str(ch.get("formula_latex") or ""), secrets).strip()[:4000]
            ch_caption = redact_secrets(str(ch.get("caption") or ""), secrets).strip()[:2000]
            ch_heading = clean_text(redact_secrets(str(ch.get("section_heading") or ""), secrets))[
                :200
            ]
            raw_page = ch.get("page_number")
            page_num = (
                int(raw_page)
                if isinstance(raw_page, int) and not isinstance(raw_page, bool) and raw_page >= 1
                else None
            )
            vec = ch.get("vector")
            vec_kind = "none"
            vec_bytes: bytes | None = None
            if is_semantic_blob(vec):
                vec_bytes = bytes(vec)
                vec_kind = "semantic"
            elif isinstance(vec, bytes | bytearray | memoryview) and len(vec) > 0:
                explicit_vk = str(ch.get("vector_kind") or "legacy_hash")
                if explicit_vk in VALID_VECTOR_KINDS and explicit_vk != "none":
                    vec_bytes = bytes(vec)
                    vec_kind = explicit_vk
            ch_meta = ch.get("meta") if isinstance(ch.get("meta"), dict) else {}
            prepared_chunks.append(
                {
                    "chunk_index": idx,
                    "modality": ch_mod,
                    "section_heading": ch_heading,
                    "page_number": page_num,
                    "text": ch_text,
                    "formula_latex": ch_formula,
                    "caption": ch_caption,
                    "vector_bytes": vec_bytes,
                    "vector_kind": vec_kind,
                    "meta": ch_meta,
                }
            )

        if not clean_summary:
            first_txt = prepared_chunks[0]["text"] or prepared_chunks[0]["caption"] or clean_title
            clean_summary = " ".join(first_txt.split())[:260]
        if not clean_formula:
            for ch in prepared_chunks:
                if ch["formula_latex"]:
                    clean_formula = ch["formula_latex"]
                    break

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing_row: sqlite3.Row | None = None
                if clean_dkey is not None:
                    existing_row = conn.execute(
                        "SELECT id, created_at, heat, pinned "
                        "FROM knowledge_docs WHERE dedupe_key=?",
                        (clean_dkey,),
                    ).fetchone()
                if existing_row is None and doc_id:
                    existing_row = conn.execute(
                        "SELECT id, created_at, heat, pinned FROM knowledge_docs WHERE id=?",
                        (str(doc_id).strip(),),
                    ).fetchone()

                deduplicated = existing_row is not None
                if existing_row is not None:
                    eff_doc_id = str(existing_row["id"])
                    created_at = float(existing_row["created_at"])
                    eff_heat = max(int(existing_row["heat"] or 1) + 1, int(heat))
                    eff_pinned = bool(existing_row["pinned"]) or bool(pinned)
                else:
                    eff_doc_id = (
                        str(doc_id).strip()
                        if doc_id and str(doc_id).strip()
                        else f"kdoc_{uuid.uuid4().hex[:16]}"
                    )
                    created_at = ts
                    eff_heat = max(1, int(heat))
                    eff_pinned = bool(pinned)

                has_asset_param = asset_bytes is not None
                raw_asset = bytes(asset_bytes) if has_asset_param else b""
                if has_asset_param:
                    has_asset = len(raw_asset) > 0
                elif deduplicated:
                    has_asset = (
                        conn.execute(
                            "SELECT 1 FROM knowledge_assets WHERE doc_id=?",
                            (eff_doc_id,),
                        ).fetchone()
                        is not None
                    )
                else:
                    has_asset = False

                doc_meta = dict(meta or {})
                doc_meta["has_asset"] = has_asset
                doc_payload = {
                    "title": clean_title,
                    "summary": clean_summary,
                    "source_uri": clean_source_uri,
                    "filename": clean_filename,
                    "mime_type": clean_mime,
                    "tags": clean_tags,
                    "entities": clean_entities,
                    "evidence_event_ids": clean_eids,
                    "related_memory_ids": clean_related_mids,
                    "preview_data_url": safe_preview,
                    "formula_latex": clean_formula,
                    "meta": doc_meta,
                }
                doc_blob = self.vault.seal(f"knowledge:doc:{eff_doc_id}", doc_payload)

                if deduplicated:
                    conn.execute(
                        "UPDATE knowledge_docs SET origin=?, category=?, modality=?, "
                        "payload_blob=?, chunk_count=?, heat=?, pinned=?, archived=0, updated_at=? "
                        "WHERE id=?",
                        (
                            origin,
                            category,
                            modality,
                            doc_blob,
                            len(prepared_chunks),
                            eff_heat,
                            1 if eff_pinned else 0,
                            ts,
                            eff_doc_id,
                        ),
                    )
                    conn.execute("DELETE FROM knowledge_chunks WHERE doc_id=?", (eff_doc_id,))
                else:
                    conn.execute(
                        "INSERT INTO knowledge_docs("
                        "id, dedupe_key, origin, category, modality, payload_blob, "
                        "chunk_count, heat, pinned, archived, created_at, updated_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            eff_doc_id,
                            clean_dkey,
                            origin,
                            category,
                            modality,
                            doc_blob,
                            len(prepared_chunks),
                            eff_heat,
                            1 if eff_pinned else 0,
                            0,
                            created_at,
                            ts,
                        ),
                    )

                if has_asset_param:
                    if raw_asset:
                        eff_asset_mime = (
                            clean_text(asset_mime or clean_mime)[:128] or "application/octet-stream"
                        )
                        eff_asset_filename = clean_text(
                            redact_secrets(asset_filename or clean_filename, secrets)
                        )[:255]
                        asset_blob = self._seal_asset_bytes(eff_doc_id, raw_asset)
                        conn.execute(
                            "INSERT INTO knowledge_assets("
                            "doc_id, mime_type, filename, byte_size, asset_blob, updated_at"
                            ") VALUES(?,?,?,?,?,?) "
                            "ON CONFLICT(doc_id) DO UPDATE SET "
                            "mime_type=excluded.mime_type, filename=excluded.filename, "
                            "byte_size=excluded.byte_size, asset_blob=excluded.asset_blob, "
                            "updated_at=excluded.updated_at",
                            (
                                eff_doc_id,
                                eff_asset_mime,
                                eff_asset_filename,
                                len(raw_asset),
                                asset_blob,
                                ts,
                            ),
                        )
                    else:
                        conn.execute("DELETE FROM knowledge_assets WHERE doc_id=?", (eff_doc_id,))

                for ch in prepared_chunks:
                    chunk_id = (
                        f"kchk_{eff_doc_id[-8:]}_{ch['chunk_index']:04d}_{uuid.uuid4().hex[:6]}"
                    )
                    ch_blob = self.vault.seal(
                        f"knowledge:chunk:{chunk_id}",
                        {
                            "text": ch["text"],
                            "formula_latex": ch["formula_latex"],
                            "caption": ch["caption"],
                            "meta": ch["meta"],
                        },
                    )
                    sealed_vec = (
                        seal_vector_blob(
                            self.vault, f"knowledge:vec:{chunk_id}", ch["vector_bytes"]
                        )
                        if ch["vector_bytes"] is not None
                        else None
                    )
                    conn.execute(
                        "INSERT INTO knowledge_chunks("
                        "id, doc_id, chunk_index, modality, section_heading, page_number, "
                        "payload_blob, vector_blob, vector_kind, created_at, updated_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            chunk_id,
                            eff_doc_id,
                            ch["chunk_index"],
                            ch["modality"],
                            ch["section_heading"],
                            ch["page_number"],
                            ch_blob,
                            sealed_vec,
                            ch["vector_kind"],
                            created_at,
                            ts,
                        ),
                    )

                self._bump_cursor(conn, ts)
                row = conn.execute(
                    "SELECT * FROM knowledge_docs WHERE id=?", (eff_doc_id,)
                ).fetchone()
                conn.execute("COMMIT")
                doc_out = self._decode_doc_row(row)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

            self._index_fp = None
            return {
                "doc": doc_out,
                "chunks_created": len(prepared_chunks),
                "deduplicated": deduplicated,
            }

    def list_documents(
        self,
        *,
        origin: str | None = None,
        category: str | None = None,
        modality: str | None = None,
        tag: str | None = None,
        include_archived: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not self._has_db():
            return []
        self.initialize()
        eff_limit = max(1, min(500, int(limit)))
        eff_offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("archived = 0")
        if origin and origin.strip():
            clauses.append("origin = ?")
            params.append(origin.strip())
        if category and category.strip():
            clauses.append("category = ?")
            params.append(category.strip())
        if modality and modality.strip():
            clauses.append("modality = ?")
            params.append(modality.strip())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        tag_filter = str(tag or "").strip().lstrip("#").casefold()

        with self._lock:
            conn = self._connect(readonly=True)
            try:
                rows = conn.execute(
                    f"SELECT * FROM knowledge_docs {where_sql} "
                    "ORDER BY pinned DESC, updated_at DESC, id ASC",
                    params,
                ).fetchall()
                items: list[dict[str, Any]] = []
                for r in rows:
                    doc = self._decode_doc_row(r)
                    if tag_filter:
                        doc_tags = {t.lstrip("#").casefold() for t in doc["tags"]}
                        if tag_filter not in doc_tags:
                            continue
                    items.append(doc)
                return items[eff_offset : eff_offset + eff_limit]
            finally:
                conn.close()

    def get_document(self, doc_id: str, *, include_chunks: bool = True) -> dict[str, Any] | None:
        if not self._has_db():
            return None
        self.initialize()
        clean_id = str(doc_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            conn = self._connect(readonly=True)
            try:
                row = conn.execute(
                    "SELECT * FROM knowledge_docs WHERE id=?", (clean_id,)
                ).fetchone()
                if row is None:
                    return None
                doc = self._decode_doc_row(row)
                if include_chunks:
                    ch_rows = conn.execute(
                        "SELECT * FROM knowledge_chunks WHERE doc_id=? ORDER BY chunk_index ASC",
                        (clean_id,),
                    ).fetchall()
                    doc["chunks"] = [
                        self._decode_chunk_row(cr, include_vector=False)[0] for cr in ch_rows
                    ]
                return doc
            finally:
                conn.close()

    def get_document_asset(self, doc_id: str) -> dict[str, Any] | None:
        if not self._has_db():
            return None
        self.initialize()
        clean_id = str(doc_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            conn = self._connect(readonly=True)
            try:
                row = conn.execute(
                    "SELECT doc_id, mime_type, filename, byte_size, asset_blob "
                    "FROM knowledge_assets WHERE doc_id=?",
                    (clean_id,),
                ).fetchone()
                if row is None:
                    return None
                raw = self._open_asset_bytes(clean_id, row["asset_blob"])
                if raw is None:
                    return None
                return {
                    "doc_id": clean_id,
                    "mime_type": str(row["mime_type"] or "application/octet-stream"),
                    "filename": str(row["filename"] or ""),
                    "byte_size": len(raw),
                    "data": raw,
                }
            finally:
                conn.close()

    def update_document(
        self,
        doc_id: str,
        *,
        pinned: bool | None = None,
        archived: bool | None = None,
        category: str | None = None,
        tags: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        related_memory_ids: Sequence[str] | None = None,
        title: str | None = None,
        summary: str | None = None,
        heat: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not self._has_db():
            return None
        self.initialize()
        clean_id = str(doc_id or "").strip()
        if not clean_id:
            return None
        if category is not None and category not in VALID_CATEGORIES:
            raise ApiError(422, "invalid_category", f"Unsupported knowledge category: {category!r}")

        secrets = self.s.configured_secrets()
        ts = self._now() if now is None else float(now)

        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM knowledge_docs WHERE id=?", (clean_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return None
                opened = self.vault.open(f"knowledge:doc:{clean_id}", row["payload_blob"])
                if not isinstance(opened, dict):
                    opened = {}
                payload_changed = False
                if tags is not None:
                    opened["tags"] = _clean_tags(tags, secrets)
                    payload_changed = True
                if entities is not None:
                    opened["entities"] = _clean_entities(entities, secrets)
                    payload_changed = True
                if related_memory_ids is not None:
                    opened["related_memory_ids"] = _clean_related_memory_ids(
                        related_memory_ids, secrets
                    )
                    payload_changed = True
                if title is not None:
                    new_title = clean_text(redact_secrets(title, secrets))[:200]
                    if not new_title:
                        raise ApiError(422, "empty_title", "Title cannot be empty.")
                    opened["title"] = new_title
                    payload_changed = True
                if summary is not None:
                    opened["summary"] = clean_text(redact_secrets(summary, secrets))[:800]
                    payload_changed = True

                new_blob = (
                    self.vault.seal(f"knowledge:doc:{clean_id}", opened)
                    if payload_changed
                    else row["payload_blob"]
                )
                new_cat = category if category is not None else str(row["category"])
                new_pinned = (1 if pinned else 0) if pinned is not None else int(row["pinned"] or 0)
                new_archived = (
                    (1 if archived else 0) if archived is not None else int(row["archived"] or 0)
                )
                new_heat = max(1, int(heat)) if heat is not None else int(row["heat"] or 1)

                conn.execute(
                    "UPDATE knowledge_docs SET category=?, payload_blob=?, heat=?, "
                    "pinned=?, archived=?, updated_at=? WHERE id=?",
                    (new_cat, new_blob, new_heat, new_pinned, new_archived, ts, clean_id),
                )
                self._bump_cursor(conn, ts)
                updated_row = conn.execute(
                    "SELECT * FROM knowledge_docs WHERE id=?", (clean_id,)
                ).fetchone()
                conn.execute("COMMIT")
                out = self._decode_doc_row(updated_row)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

            self._index_fp = None
            return out

    def delete_document(self, doc_id: str) -> bool:
        if not self._has_db():
            return False
        self.initialize()
        clean_id = str(doc_id or "").strip()
        if not clean_id:
            return False
        ts = self._now()
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM knowledge_docs WHERE id=?", (clean_id,))
                deleted = cur.rowcount > 0
                if deleted:
                    self._bump_cursor(conn, ts)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if deleted:
                self._index_fp = None
            return deleted

    # ------------------------------------------------------------------
    # Vector Backfill & Graph Export Helpers
    # ------------------------------------------------------------------

    def list_backfill_chunks(self, *, limit: int = 32) -> list[dict[str, Any]]:
        if not self._has_db():
            return []
        self.initialize()
        eff_limit = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._connect(readonly=True)
            try:
                rows = conn.execute(
                    "SELECT c.*, d.payload_blob AS doc_payload_blob "
                    "FROM knowledge_chunks c "
                    "JOIN knowledge_docs d ON d.id = c.doc_id "
                    "WHERE d.archived = 0 AND c.vector_kind != 'semantic' "
                    "ORDER BY c.updated_at DESC, c.id ASC LIMIT ?",
                    (eff_limit,),
                ).fetchall()
                jobs: list[dict[str, Any]] = []
                for r in rows:
                    doc_id = str(r["doc_id"])
                    doc_open = self.vault.open(f"knowledge:doc:{doc_id}", r["doc_payload_blob"])
                    doc_title = (
                        str(doc_open.get("title") or doc_id)
                        if isinstance(doc_open, dict)
                        else doc_id
                    )
                    doc_tags = (
                        list(doc_open.get("tags") or []) if isinstance(doc_open, dict) else []
                    )
                    chunk, _ = self._decode_chunk_row(r, include_vector=False)
                    heading = chunk["section_heading"]
                    full_title = f"{doc_title} — {heading}" if heading else doc_title
                    body = " ".join(
                        p
                        for p in (
                            chunk["text"],
                            chunk["caption"],
                            chunk["formula_latex"],
                            " ".join(str(t) for t in doc_tags),
                        )
                        if p
                    ).strip()
                    embed_text = build_titled_doc_text(
                        self.s.embedding_model, full_title, body or full_title, max_chars=12000
                    )
                    if not embed_text:
                        continue
                    jobs.append(
                        {
                            "chunk_id": chunk["id"],
                            "doc_id": doc_id,
                            "title": doc_title,
                            "section_heading": heading,
                            "modality": chunk["modality"],
                            "text": body,
                            "embed_text": embed_text,
                        }
                    )
                return jobs
            finally:
                conn.close()

    def apply_backfill_chunks(self, updates: Sequence[tuple[str, bytes | None]]) -> int:
        self.initialize()
        valid = [
            (str(cid).strip(), bytes(vec))
            for cid, vec in updates
            if cid and is_semantic_blob(vec) and vec is not None
        ]
        if not valid:
            return 0
        ts = self._now()
        updated = 0
        with self._lock:
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for cid, vec in valid:
                    sealed = seal_vector_blob(self.vault, f"knowledge:vec:{cid}", vec)
                    cur = conn.execute(
                        "UPDATE knowledge_chunks SET vector_blob=?, vector_kind='semantic', "
                        "updated_at=? WHERE id=?",
                        (sealed, ts, cid),
                    )
                    if cur.rowcount > 0:
                        updated += 1
                if updated > 0:
                    self._bump_cursor(conn, ts)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            if updated > 0:
                self._index_fp = None
            return updated

    def load_graph_items(self) -> list[dict[str, Any]]:
        """Return all active docs with representative unit-mean semantic vector across chunks."""
        if not self._has_db():
            return []
        self.initialize()
        with self._lock:
            conn = self._connect(readonly=True)
            try:
                doc_rows = conn.execute(
                    "SELECT * FROM knowledge_docs WHERE archived = 0 "
                    "ORDER BY pinned DESC, updated_at DESC, id ASC"
                ).fetchall()
                docs_by_id: dict[str, dict[str, Any]] = {}
                ordered_ids: list[str] = []
                for dr in doc_rows:
                    doc = self._decode_doc_row(dr)
                    docs_by_id[doc["id"]] = doc
                    ordered_ids.append(doc["id"])

                vecs_by_doc: dict[str, list[np.ndarray]] = {}
                if docs_by_id:
                    ch_rows = conn.execute(
                        "SELECT id, doc_id, vector_blob, vector_kind "
                        "FROM knowledge_chunks "
                        "WHERE vector_kind = 'semantic' AND vector_blob IS NOT NULL"
                    ).fetchall()
                    for cr in ch_rows:
                        did = str(cr["doc_id"])
                        if did not in docs_by_id:
                            continue
                        raw_vec = try_open_vector_blob(
                            self.vault, f"knowledge:vec:{cr['id']}", cr["vector_blob"]
                        )
                        arr = semantic_blob_to_numpy(raw_vec)
                        if arr is not None and bool(np.any(arr)):
                            vecs_by_doc.setdefault(did, []).append(arr)

                out: list[dict[str, Any]] = []
                for did in ordered_ids:
                    doc = docs_by_id[did]
                    arrs = vecs_by_doc.get(did) or []
                    rep_vec: np.ndarray | None = None
                    if arrs:
                        # Group by most frequent dimension (typically 768) and average.
                        dim0 = len(arrs[0])
                        aligned = [a for a in arrs if len(a) == dim0]
                        if aligned:
                            mean_v = np.mean(np.stack(aligned, axis=0), axis=0).astype(np.float32)
                            nrm = float(np.linalg.norm(mean_v))
                            if math.isfinite(nrm) and nrm > 1e-8:
                                rep_vec = mean_v / nrm
                    out.append(
                        {
                            **doc,
                            "related_memory_ids": list(doc["related_memory_ids"]),
                            "vector_np": rep_vec,
                            "vector_kind": "semantic" if rep_vec is not None else "none",
                        }
                    )
                return out
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Ephemeral :memory: CJK FTS5 + float32 NumPy Hybrid RRF Search
    # ------------------------------------------------------------------

    def _ensure_index_locked(self) -> None:
        if not self._has_db():
            if self._fts_conn is not None:
                try:
                    self._fts_conn.close()
                except Exception:
                    pass
                self._fts_conn = None
            self._doc_map = {}
            self._chunks = []
            self._chunk_by_id = {}
            self._sem_matrices = {}
            self._index_fp = None
            self._index_cursor = -1
            return
        self.initialize()
        fp = db_fingerprint(self.db_path)
        conn = self._connect(readonly=True)
        try:
            cur_row = conn.execute("SELECT cursor FROM knowledge_meta WHERE singleton=1").fetchone()
            db_cursor = int(cur_row[0]) if cur_row else 0
            if (
                self._fts_conn is not None
                and self._index_fp == fp
                and self._index_cursor == db_cursor
            ):
                return

            if self._fts_conn is not None:
                try:
                    self._fts_conn.close()
                except Exception:
                    pass
                self._fts_conn = None

            mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            mem_conn.execute(
                "CREATE VIRTUAL TABLE k_fts USING fts5("
                "chunk_id UNINDEXED, doc_id UNINDEXED, tokens, tokenize='unicode61')"
            )

            doc_map: dict[str, dict[str, Any]] = {}
            for dr in conn.execute("SELECT * FROM knowledge_docs").fetchall():
                doc = self._decode_doc_row(dr)
                doc_map[doc["id"]] = doc

            chunks_list: list[dict[str, Any]] = []
            chunk_by_id: dict[str, int] = {}
            vecs_by_dim: dict[int, tuple[list[np.ndarray], list[int]]] = {}
            fts_rows: list[tuple[str, str, str]] = []

            for cr in conn.execute(
                "SELECT * FROM knowledge_chunks ORDER BY doc_id ASC, chunk_index ASC"
            ).fetchall():
                ch, vec_raw = self._decode_chunk_row(cr, include_vector=True)
                doc = doc_map.get(ch["doc_id"])
                if doc is None:
                    continue
                idx = len(chunks_list)
                raw_search_text = " ".join(
                    p
                    for p in (
                        doc["title"],
                        doc["summary"],
                        " ".join(doc["tags"]),
                        " ".join(doc["entities"]),
                        ch["section_heading"],
                        ch["text"],
                        ch["caption"],
                        ch["formula_latex"],
                    )
                    if p
                )
                ch["search_terms"] = tokenize_cjk_terms(raw_search_text)
                chunks_list.append(ch)
                chunk_by_id[ch["id"]] = idx
                fts_rows.append((ch["id"], ch["doc_id"], cjk_fts_text(raw_search_text)))

                if vec_raw is not None and ch["vector_kind"] == "semantic":
                    arr = semantic_blob_to_numpy(vec_raw)
                    if arr is not None:
                        nrm = float(np.linalg.norm(arr))
                        if math.isfinite(nrm) and nrm > 1e-8:
                            unit_arr = (arr / nrm).astype(np.float32)
                            dim = int(unit_arr.shape[0])
                            bucket = vecs_by_dim.setdefault(dim, ([], []))
                            bucket[0].append(unit_arr)
                            bucket[1].append(idx)

            if fts_rows:
                mem_conn.executemany(
                    "INSERT INTO k_fts(chunk_id, doc_id, tokens) VALUES(?, ?, ?)", fts_rows
                )
                mem_conn.commit()

            sem_matrices: dict[int, tuple[np.ndarray, list[int]]] = {}
            for dim, (arr_list, idxs) in vecs_by_dim.items():
                if arr_list:
                    sem_matrices[dim] = (np.stack(arr_list, axis=0).astype(np.float32), idxs)

            self._fts_conn = mem_conn
            self._doc_map = doc_map
            self._chunks = chunks_list
            self._chunk_by_id = chunk_by_id
            self._sem_matrices = sem_matrices
            self._index_fp = fp
            self._index_cursor = db_cursor
        finally:
            conn.close()

    def max_semantic_similarity(self, vec_blob: bytes | None) -> tuple[float, str | None]:
        """Return ``(max_cosine, matched_doc_id)`` across active docs for strict dedup gating."""
        if not is_semantic_blob(vec_blob):
            return (0.0, None)
        q_arr = semantic_blob_to_numpy(vec_blob)
        if q_arr is None:
            return (0.0, None)
        qn = float(np.linalg.norm(q_arr))
        if not math.isfinite(qn) or qn <= 1e-8:
            return (0.0, None)
        q_unit = (q_arr / qn).astype(np.float32)
        dim = int(q_unit.shape[0])

        with self._lock:
            self._ensure_index_locked()
            entry = self._sem_matrices.get(dim)
            if entry is None:
                return (0.0, None)
            mat, idxs = entry
            sims = mat @ q_unit
            best_sim = 0.0
            best_doc: str | None = None
            for row_i, sim_val in enumerate(sims):
                sf = float(sim_val)
                if sf <= best_sim:
                    continue
                ch = self._chunks[idxs[row_i]]
                doc = self._doc_map.get(ch["doc_id"])
                if doc is None or doc["archived"]:
                    continue
                best_sim = sf
                best_doc = doc["id"]
            return (max(0.0, min(1.0, best_sim)), best_doc)

    def has_similar_title(self, title: str) -> bool:
        target = _norm_title_key(title)
        if not target:
            return False
        with self._lock:
            self._ensure_index_locked()
            for doc in self._doc_map.values():
                if doc["archived"]:
                    continue
                if _norm_title_key(doc["title"]) == target:
                    return True
            return False

    def search(
        self,
        query: str,
        *,
        query_vec: bytes | None = None,
        top_k: int = 10,
        origin: str | None = None,
        category: str | None = None,
        modality: str | None = None,
        tag: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        """Hybrid in-memory CJK FTS5 + float32 NumPy 768d cosine search fused via RRF."""
        clean_query = str(query or "").strip()
        eff_k = max(1, min(50, int(top_k)))
        origin_f = str(origin or "").strip()
        category_f = str(category or "").strip()
        modality_f = str(modality or "").strip()
        tag_f = str(tag or "").strip().lstrip("#").casefold()

        with self._lock:
            self._ensure_index_locked()
            if not self._chunks:
                return []

            eligible_doc_ids: set[str] = set()
            for did, doc in self._doc_map.items():
                if not include_archived and doc["archived"]:
                    continue
                if origin_f and doc["origin"] != origin_f:
                    continue
                if category_f and doc["category"] != category_f:
                    continue
                if modality_f and doc["modality"] != modality_f:
                    continue
                if tag_f:
                    dtags = {t.lstrip("#").casefold() for t in doc["tags"]}
                    if tag_f not in dtags:
                        continue
                eligible_doc_ids.add(did)

            if not eligible_doc_ids:
                return []

            # Empty query with no vector: return top recent/pinned eligible docs cleanly.
            if not clean_query and not is_semantic_blob(query_vec):
                ordered_docs = sorted(
                    (self._doc_map[did] for did in eligible_doc_ids),
                    key=lambda d: (1 if d["pinned"] else 0, d["updated_at"], d["id"]),
                    reverse=True,
                )[:eff_k]
                first_chunk_by_doc: dict[str, dict[str, Any]] = {}
                for ch in self._chunks:
                    if ch["doc_id"] in eligible_doc_ids and ch["doc_id"] not in first_chunk_by_doc:
                        first_chunk_by_doc[ch["doc_id"]] = ch
                hits: list[dict[str, Any]] = []
                for doc in ordered_docs:
                    ch = first_chunk_by_doc.get(doc["id"])
                    if ch is None:
                        continue
                    hits.append(self._format_hit(doc, ch, "", 0.0, 0.0, 0.0))
                return hits

            # 1. Lexical FTS5 leg
            lex_ranks: dict[int, int] = {}
            lex_scores: dict[int, float] = {}
            q_terms = tokenize_cjk_terms(clean_query)
            fts_q = build_fts5_match_query(clean_query)
            if fts_q and self._fts_conn is not None:
                try:
                    fts_rows = self._fts_conn.execute(
                        "SELECT chunk_id, bm25(k_fts) AS rank "
                        "FROM k_fts WHERE k_fts MATCH ? ORDER BY rank ASC LIMIT ?",
                        (fts_q, max(60, eff_k * 8)),
                    ).fetchall()
                except sqlite3.OperationalError:
                    fts_rows = []
                rank_pos = 0
                for cid, bm25_val in fts_rows:
                    cidx = self._chunk_by_id.get(str(cid))
                    if cidx is None:
                        continue
                    ch = self._chunks[cidx]
                    if ch["doc_id"] not in eligible_doc_ids:
                        continue
                    rank_pos += 1
                    lex_ranks[cidx] = rank_pos
                    raw_bm25 = max(0.0, -float(bm25_val))
                    bm25_norm = raw_bm25 / (1.0 + raw_bm25)
                    overlap = weighted_lexical_overlap_norm(q_terms, ch["search_terms"])
                    lex_scores[cidx] = round(max(bm25_norm, overlap), 4)

            # Fallback lexical overlap if FTS5 yielded 0 matches for a non-empty query
            if clean_query and not lex_ranks and q_terms:
                scored_fb: list[tuple[float, int]] = []
                for cidx, ch in enumerate(self._chunks):
                    if ch["doc_id"] not in eligible_doc_ids:
                        continue
                    ov = weighted_lexical_overlap_norm(q_terms, ch["search_terms"])
                    if ov > 0.0:
                        scored_fb.append((ov, cidx))
                scored_fb.sort(key=lambda x: (-x[0], x[1]))
                for rpos, (ov, cidx) in enumerate(scored_fb[: max(60, eff_k * 8)], start=1):
                    lex_ranks[cidx] = rpos
                    lex_scores[cidx] = round(ov, 4)

            # 2. Semantic vector leg (float32 NumPy cosine similarity)
            vec_ranks: dict[int, int] = {}
            vec_scores: dict[int, float] = {}
            if is_semantic_blob(query_vec):
                q_arr = semantic_blob_to_numpy(query_vec)
                if q_arr is not None:
                    qn = float(np.linalg.norm(q_arr))
                    if math.isfinite(qn) and qn > 1e-8:
                        q_unit = (q_arr / qn).astype(np.float32)
                        entry = self._sem_matrices.get(int(q_unit.shape[0]))
                        if entry is not None:
                            mat, idxs = entry
                            sims = mat @ q_unit
                            scored_vec: list[tuple[float, int]] = []
                            for row_i, sim_val in enumerate(sims):
                                cidx = idxs[row_i]
                                if self._chunks[cidx]["doc_id"] not in eligible_doc_ids:
                                    continue
                                sf = float(sim_val)
                                if math.isfinite(sf) and sf > 0.0:
                                    scored_vec.append((min(1.0, sf), cidx))
                            scored_vec.sort(key=lambda x: (-x[0], x[1]))
                            for rpos, (sf, cidx) in enumerate(
                                scored_vec[: max(80, eff_k * 10)], start=1
                            ):
                                vec_ranks[cidx] = rpos
                                vec_scores[cidx] = round(sf, 4)

            # 3. Reciprocal Rank Fusion (RRF) -> deduplicate to best chunk per doc_id
            rrf_k = 60.0
            candidate_idxs = set(lex_ranks.keys()) | set(vec_ranks.keys())
            best_by_doc: dict[str, tuple[float, float, float, int]] = {}
            for cidx in candidate_idxs:
                vr = vec_ranks.get(cidx)
                lr = lex_ranks.get(cidx)
                vcos = vec_scores.get(cidx, 0.0)
                lsc = lex_scores.get(cidx, 0.0)
                rrf = 0.0
                if vr is not None:
                    rrf += 1.0 / (rrf_k + vr)
                if lr is not None:
                    rrf += 1.0 / (rrf_k + lr)
                # Gentle tie-break using raw cosine + lexical quality without skewing RRF rank order
                rrf_tie = rrf + 1e-4 * (0.65 * vcos + 0.35 * lsc)
                ch = self._chunks[cidx]
                did = ch["doc_id"]
                prev = best_by_doc.get(did)
                if prev is None or rrf_tie > prev[0]:
                    best_by_doc[did] = (rrf_tie, round(rrf, 6), vcos, cidx)

            ranked = sorted(
                best_by_doc.values(),
                key=lambda item: (-item[0], -item[2], self._chunks[item[3]]["id"]),
            )[:eff_k]

            out_hits: list[dict[str, Any]] = []
            for _tie, rrf_val, vcos, cidx in ranked:
                ch = self._chunks[cidx]
                doc = self._doc_map[ch["doc_id"]]
                lsc = lex_scores.get(cidx, 0.0)
                out_hits.append(self._format_hit(doc, ch, clean_query, rrf_val, vcos, lsc))
            return out_hits

    @staticmethod
    def _format_hit(
        doc: dict[str, Any],
        chunk: dict[str, Any],
        query: str,
        rrf_score: float,
        vector_cos: float,
        lexical_score: float,
    ) -> dict[str, Any]:
        snippet_src = chunk["text"] or chunk["caption"] or doc["summary"] or doc["title"]
        return {
            "doc_id": doc["id"],
            "chunk_id": chunk["id"],
            "node_id": f"knowledge:{doc['id']}",
            "title": doc["title"],
            "summary": doc["summary"],
            "snippet": _build_snippet(snippet_src, query),
            "section_heading": chunk["section_heading"],
            "page_number": chunk["page_number"],
            "formula_latex": chunk["formula_latex"] or doc["formula_latex"],
            "origin": doc["origin"],
            "category": doc["category"],
            "modality": doc["modality"],
            "tags": list(doc["tags"]),
            "entities": list(doc["entities"]),
            "evidence_event_ids": list(doc["evidence_event_ids"]),
            "related_memory_ids": list(doc.get("related_memory_ids") or []),
            "preview_data_url": doc["preview_data_url"],
            "has_asset": bool(doc.get("has_asset", False)),
            "rrf_score": round(float(rrf_score), 6),
            "vector_cos": round(float(vector_cos), 4),
            "lexical_score": round(float(lexical_score), 4),
        }


def make_content_dedupe_key(prefix: str, raw: bytes | str) -> str:
    data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    return f"{prefix}:{hashlib.sha256(data).hexdigest()[:24]}"
