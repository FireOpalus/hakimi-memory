"""Layer 1 Notebook/Notes, Layer 2 Bi-temporal Facts, and Zone 2 Private Ledger/Shares."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import datetime
from typing import Any

from ..auth import SAFE_SLUG_RE, ApiError, sanitize_text
from ..entities import EntityOrigin, embedding_labels
from ..vault import (
    Vault,
    decode_b64_vector,
    hash_vector_192,
    is_semantic_blob,
    seal_vector_blob,
    try_open_vector_blob,
)
from .owner_events import _bump_cursor

VALID_NOTEBOOK_SECTIONS = frozenset(
    {"pinned_contract", "manual_memo", "preference", "legacy_index"}
)
VALID_CANDIDATE_STATUSES = frozenset({"pending", "approved", "skipped"})
VALID_CANDIDATE_ACTIONS = frozenset({"approve", "skip", "reset"})
CANDIDATE_CATEGORY_PRIORITY: dict[str, int] = {
    "preference": 0,
    "milestone": 1,
    "decision": 2,
    "fact": 3,
    "event": 4,
    "other": 5,
}


class OwnerKnowledgeMixin:
    """Layer 1 notebook & notes + Layer 2 semantic facts + Zone 2 owner ledger & shares."""

    vault: Vault

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection: ...
    def _ensure_initialized(self) -> None: ...
    def _tz(self) -> Any: ...
    def _now(self) -> float: ...
    def _secrets(self) -> list[str]: ...
    def _on_mutation(self, layer: str, item_id: str) -> None: ...

    # ------------------------------------------------------------------
    # Layer 1: Evergreen Notebook & Revisions
    # ------------------------------------------------------------------

    def _decode_notebook_row(self, row: sqlite3.Row) -> dict[str, Any]:
        nid = str(row["id"])
        data = self.vault.open(f"owner:notebook:{nid}", row["payload_blob"])
        vkind = (
            str(row["vector_kind"])
            if "vector_kind" in row.keys() and row["vector_kind"]
            else "none"
        )
        return {
            "id": nid,
            "dedupe_key": row["dedupe_key"],
            "section": str(row["section"]),
            "pinned": bool(row["pinned"]),
            "sort_order": int(row["sort_order"]),
            "title": str(data.get("title") or ""),
            "content": str(data.get("content") or ""),
            "tags": list(data.get("tags") or []),
            "source_client": str(data.get("source_client") or ""),
            "original_heading": str(data.get("original_heading") or ""),
            "content_sha256": str(row["content_sha256"]),
            "vector_kind": vkind,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def add_notebook_entry(
        self,
        *,
        section: str,
        content: str,
        title: str = "",
        tags: Sequence[str] = (),
        pinned: bool = True,
        sort_order: int = 1000,
        dedupe_key: str | None = None,
        source_client: str = "",
        original_heading: str = "",
        embedding: bytes | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        if section not in VALID_NOTEBOOK_SECTIONS:
            raise ApiError(422, "validation_error", f"Invalid notebook section '{section}'.")
        if not content or not content.strip():
            raise ApiError(422, "validation_error", "Notebook content cannot be empty.")
        now = float(self._now() if created_at is None else created_at)
        raw_content = content  # Preserve exact UTF-8 bytes for anchor memories!
        sha = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()
        clean_tags = list(dict.fromkeys(str(t).strip().lstrip("#") for t in tags if str(t).strip()))
        dk = (dedupe_key or "").strip() or None

        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if dk:
                    existing = conn.execute(
                        "SELECT * FROM notebook_entries WHERE dedupe_key=?", (dk,)
                    ).fetchone()
                    if existing is not None:
                        entry = self._decode_notebook_row(existing)
                        conn.execute("COMMIT")
                        return {"entry": entry, "revision_id": None, "created": False}

                nid = f"nb_{uuid.uuid4().hex[:20]}"
                rev_id = f"nrev_{uuid.uuid4().hex[:20]}"
                payload = {
                    "title": title.strip(),
                    "content": raw_content,
                    "tags": clean_tags,
                    "source_client": source_client.strip(),
                    "original_heading": original_heading.strip(),
                }
                blob = self.vault.seal(f"owner:notebook:{nid}", payload)
                rev_blob = self.vault.seal(
                    f"owner:notebook_rev:{rev_id}",
                    {**payload, "section": section, "reason": "created"},
                )
                if is_semantic_blob(embedding):
                    vblob: bytes | None = seal_vector_blob(
                        self.vault,
                        f"owner:notebook_vec:{nid}",
                        bytes(embedding),  # type: ignore[arg-type]
                    )
                    vkind = "semantic"
                else:
                    vblob = None
                    vkind = "none"
                conn.execute(
                    "INSERT INTO notebook_entries("
                    "id, dedupe_key, section, pinned, sort_order, "
                    "payload_blob, content_sha256, vector_blob, vector_kind, "
                    "created_at, updated_at"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        nid,
                        dk,
                        section,
                        int(bool(pinned)),
                        int(sort_order),
                        blob,
                        sha,
                        vblob,
                        vkind,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO notebook_revisions(id, entry_id, payload_blob, created_at) "
                    "VALUES (?,?,?,?)",
                    (rev_id, nid, rev_blob, now),
                )
                _bump_cursor(conn)
                row = conn.execute("SELECT * FROM notebook_entries WHERE id=?", (nid,)).fetchone()
                entry = self._decode_notebook_row(row)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self._on_mutation("notebook", nid)
        return {"entry": entry, "revision_id": rev_id, "created": True}

    def update_notebook_entry(
        self,
        entry_id: str,
        *,
        title: str | None = None,
        content: str | None = None,
        section: str | None = None,
        tags: Sequence[str] | None = None,
        pinned: bool | None = None,
        reason: str = "updated",
        embedding: bytes | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        if section is not None and section not in VALID_NOTEBOOK_SECTIONS:
            raise ApiError(422, "validation_error", f"Invalid notebook section '{section}'.")
        now = self._now()
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM notebook_entries WHERE id=?", (entry_id,)
                ).fetchone()
                if row is None:
                    raise ApiError(
                        404, "notebook_not_found", f"Notebook entry '{entry_id}' not found."
                    )
                cur = self._decode_notebook_row(row)
                new_section = section if section is not None else cur["section"]
                new_pinned = cur["pinned"] if pinned is None else bool(pinned)
                new_title = cur["title"] if title is None else title.strip()
                new_content = cur["content"] if content is None else content
                new_tags = (
                    cur["tags"]
                    if tags is None
                    else list(
                        dict.fromkeys(str(t).strip().lstrip("#") for t in tags if str(t).strip())
                    )
                )
                sha = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
                text_changed = (
                    sha != str(row["content_sha256"])
                    or new_title != cur["title"]
                    or new_tags != cur["tags"]
                )
                payload = {
                    "title": new_title,
                    "content": new_content,
                    "tags": new_tags,
                    "source_client": cur["source_client"],
                    "original_heading": cur["original_heading"],
                }
                rev_id = f"nrev_{uuid.uuid4().hex[:20]}"
                rev_blob = self.vault.seal(
                    f"owner:notebook_rev:{rev_id}",
                    {
                        "title": cur["title"],
                        "content": cur["content"],
                        "tags": cur["tags"],
                        "section": cur["section"],
                        "reason": reason,
                    },
                )
                conn.execute(
                    "INSERT INTO notebook_revisions(id, entry_id, payload_blob, created_at) "
                    "VALUES (?,?,?,?)",
                    (rev_id, entry_id, rev_blob, now),
                )
                blob = self.vault.seal(f"owner:notebook:{entry_id}", payload)
                if is_semantic_blob(embedding):
                    vblob = seal_vector_blob(
                        self.vault,
                        f"owner:notebook_vec:{entry_id}",
                        bytes(embedding),  # type: ignore[arg-type]
                    )
                    conn.execute(
                        "UPDATE notebook_entries SET section=?, pinned=?, "
                        "payload_blob=?, content_sha256=?, vector_blob=?, "
                        "vector_kind='semantic', updated_at=? WHERE id=?",
                        (new_section, int(new_pinned), blob, sha, vblob, now, entry_id),
                    )
                elif text_changed:
                    conn.execute(
                        "UPDATE notebook_entries SET section=?, pinned=?, "
                        "payload_blob=?, content_sha256=?, vector_blob=NULL, "
                        "vector_kind='none', updated_at=? WHERE id=?",
                        (new_section, int(new_pinned), blob, sha, now, entry_id),
                    )
                else:
                    conn.execute(
                        "UPDATE notebook_entries SET section=?, pinned=?, "
                        "payload_blob=?, content_sha256=?, updated_at=? "
                        "WHERE id=?",
                        (new_section, int(new_pinned), blob, sha, now, entry_id),
                    )
                _bump_cursor(conn)
                updated_row = conn.execute(
                    "SELECT * FROM notebook_entries WHERE id=?", (entry_id,)
                ).fetchone()
                entry = self._decode_notebook_row(updated_row)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self._on_mutation("notebook", entry_id)
        return {"entry": entry, "revision_id": rev_id}

    def list_notebook_revisions(self, entry_id: str) -> list[dict[str, Any]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT id, payload_blob, created_at FROM notebook_revisions "
                "WHERE entry_id=? ORDER BY created_at DESC",
                (entry_id,),
            ).fetchall()
            out = []
            for r in rows:
                data = self.vault.open(f"owner:notebook_rev:{r['id']}", r["payload_blob"])
                out.append(
                    {
                        "id": str(r["id"]),
                        "entry_id": entry_id,
                        "title": str(data.get("title") or ""),
                        "content": str(data.get("content") or ""),
                        "section": str(data.get("section") or ""),
                        "tags": list(data.get("tags") or []),
                        "reason": str(data.get("reason") or ""),
                        "created_at": float(r["created_at"]),
                    }
                )
            return out
        finally:
            conn.close()

    def rollback_notebook_entry(self, entry_id: str, revision_id: str) -> dict[str, Any]:
        revs = self.list_notebook_revisions(entry_id)
        target = next((r for r in revs if r["id"] == revision_id), None)
        if target is None:
            raise ApiError(
                404, "not_found", f"Revision '{revision_id}' not found for '{entry_id}'."
            )
        return self.update_notebook_entry(
            entry_id,
            title=target["title"],
            content=target["content"],
            section=target["section"] or None,
            tags=target["tags"],
            reason=f"rollback:{revision_id}",
        )

    def list_notebook_entries(
        self,
        *,
        section: str | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            if section:
                rows = conn.execute(
                    "SELECT * FROM notebook_entries WHERE section=? "
                    "ORDER BY sort_order ASC, created_at ASC",
                    (section,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM notebook_entries ORDER BY sort_order ASC, created_at ASC"
                ).fetchall()
            items = [self._decode_notebook_row(r) for r in rows]
        finally:
            conn.close()
        if tag:
            needle = tag.lstrip("#").casefold()
            items = [e for e in items if any(needle == t.casefold() for t in e["tags"])]
        return items

    def load_all_notebook_vectors(self) -> list[tuple[dict[str, Any], bytes | None]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT * FROM notebook_entries ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
            out: list[tuple[dict[str, Any], bytes | None]] = []
            for r in rows:
                entry = self._decode_notebook_row(r)
                vec = try_open_vector_blob(
                    self.vault, f"owner:notebook_vec:{entry['id']}", r["vector_blob"]
                )
                out.append((entry, vec))
            return out
        finally:
            conn.close()

    def render_notebook_markdown(self, *, include_index: bool = False) -> str:
        entries = self.list_notebook_entries()
        lines = [
            "# 📓 哈基米的小本本 (Notebook & Index) 🐾",
            "",
            (
                "这里是哈基米随身携带的小本本喵！记录着 BOISER 的关键偏好、"
                "重要契约、速记备忘，以及长期记忆的目录索引表。"
            ),
            "",
            "---",
            "",
        ]
        pinned = [e for e in entries if e["section"] in {"pinned_contract", "preference"}]
        if pinned:
            lines.append("## 🌟 常青备忘与重要契约 (Pinned Memos)")
            for e in pinned:
                body = e["content"].rstrip()
                if body.startswith("- ") or body.startswith("* "):
                    lines.append(body)
                elif e["title"]:
                    lines.append(f"- **【{e['title']}】**：{body}")
                else:
                    lines.append(f"- {body}")
            lines.extend(["", "---", ""])

        memos = [e for e in entries if e["section"] == "manual_memo"]
        for e in memos:
            heading = e["original_heading"] or (
                f"## 手工备忘 · {e['title']}"
                if e["title"]
                else (
                    "## 手工备忘 · "
                    + datetime.fromtimestamp(e["created_at"], self._tz()).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                )
            )
            lines.extend([heading, "", e["content"].rstrip(), ""])

        legacy_rows = [e for e in entries if e["section"] == "legacy_index"]
        if include_index and (self.s.episodes_enabled or legacy_rows):
            lines.extend(
                [
                    "## 📑 长期记忆索引目录 (Long-term Index)",
                    "| 归档日期区间 | 主题标签 | 核心摘要 | 存储位置 |",
                    "| :--- | :--- | :--- | :--- |",
                ]
            )
            for lr in legacy_rows:
                lines.append(lr["content"].strip())
            episodes: list[dict[str, Any]] = []
            offset = 0
            while self.s.episodes_enabled:
                page = self.list_episodes(limit=200, offset=offset)  # type: ignore[attr-defined]
                batch = page["items"]
                if not batch:
                    break
                episodes.extend(batch)
                offset += len(batch)
                if offset >= page["total"]:
                    break
            for ep in reversed(episodes):
                tag_str = " ".join(f"#{t}" for t in ep["tags"])
                ov = ep["overview"].replace("|", "\\|").replace("\n", " ")
                link = f"[{ep['month']}.md](long_term/{ep['month']}.md#{ep['id']})"
                lines.append(f"| {ep['period']} | {tag_str} | {ov} | {link} |")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    # ------------------------------------------------------------------
    # Layer 1: Categorized /notes Docs
    # ------------------------------------------------------------------

    def _decode_note_row(self, row: sqlite3.Row) -> dict[str, Any]:
        did = str(row["id"])
        data = self.vault.open(f"owner:note:{did}", row["payload_blob"])
        vkind = (
            str(row["vector_kind"])
            if "vector_kind" in row.keys() and row["vector_kind"]
            else "none"
        )
        return {
            "id": did,
            "slug": str(row["slug"]),
            "category": str(row["category"]),
            "title": str(data.get("title") or row["slug"]),
            "content": str(data.get("content") or ""),
            "tags": list(data.get("tags") or []),
            "source_client": str(data.get("source_client") or ""),
            "content_sha256": str(row["content_sha256"]),
            "vector_kind": vkind,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def upsert_note_doc(
        self,
        *,
        slug: str,
        content: str,
        title: str = "",
        category: str = "general",
        tags: Sequence[str] = (),
        mode: str = "append",
        source_client: str = "",
        embedding: bytes | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        clean_slug = slug.strip()
        if not clean_slug or ".." in clean_slug or not SAFE_SLUG_RE.fullmatch(clean_slug):
            raise ApiError(422, "validation_error", "Invalid note slug.")
        if not content:
            raise ApiError(422, "validation_error", "Note content cannot be empty.")
        now = float(self._now() if created_at is None else created_at)
        clean_tags = list(dict.fromkeys(str(t).strip().lstrip("#") for t in tags if str(t).strip()))

        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM notes_docs WHERE slug=?", (clean_slug,)
                ).fetchone()
                rev_id = f"docrev_{uuid.uuid4().hex[:20]}"
                if existing is not None:
                    cur = self._decode_note_row(existing)
                    did = cur["id"]
                    new_content = (
                        content
                        if mode == "replace"
                        else (cur["content"].rstrip() + "\n\n" + content.lstrip())
                    )
                    new_title = title.strip() or cur["title"]
                    new_category = category or cur["category"]
                    merged_tags = list(dict.fromkeys([*cur["tags"], *clean_tags]))
                    sha = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
                    text_changed = (
                        sha != str(existing["content_sha256"])
                        or new_title != cur["title"]
                        or new_category != cur["category"]
                        or merged_tags != cur["tags"]
                    )
                    rev_blob = self.vault.seal(
                        f"owner:note_rev:{rev_id}",
                        {"title": cur["title"], "content": cur["content"], "tags": cur["tags"]},
                    )
                    conn.execute(
                        "INSERT INTO notes_revisions(id, doc_id, payload_blob, created_at) "
                        "VALUES (?,?,?,?)",
                        (rev_id, did, rev_blob, now),
                    )
                    payload = {
                        "title": new_title,
                        "content": new_content,
                        "tags": merged_tags,
                        "source_client": source_client or cur["source_client"],
                    }
                    blob = self.vault.seal(f"owner:note:{did}", payload)
                    if is_semantic_blob(embedding):
                        vblob = seal_vector_blob(
                            self.vault,
                            f"owner:note_vec:{did}",
                            bytes(embedding),  # type: ignore[arg-type]
                        )
                        conn.execute(
                            "UPDATE notes_docs SET category=?, payload_blob=?, "
                            "content_sha256=?, vector_blob=?, vector_kind='semantic', "
                            "updated_at=? WHERE id=?",
                            (new_category, blob, sha, vblob, now, did),
                        )
                    elif text_changed:
                        conn.execute(
                            "UPDATE notes_docs SET category=?, payload_blob=?, "
                            "content_sha256=?, vector_blob=NULL, vector_kind='none', "
                            "updated_at=? WHERE id=?",
                            (new_category, blob, sha, now, did),
                        )
                    else:
                        conn.execute(
                            "UPDATE notes_docs SET category=?, payload_blob=?, "
                            "content_sha256=?, updated_at=? WHERE id=?",
                            (new_category, blob, sha, now, did),
                        )
                    created = False
                else:
                    did = f"doc_{uuid.uuid4().hex[:20]}"
                    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    payload = {
                        "title": title.strip() or clean_slug,
                        "content": content,
                        "tags": clean_tags,
                        "source_client": source_client,
                    }
                    blob = self.vault.seal(f"owner:note:{did}", payload)
                    rev_blob = self.vault.seal(f"owner:note_rev:{rev_id}", payload)
                    if is_semantic_blob(embedding):
                        vblob_ins: bytes | None = seal_vector_blob(
                            self.vault,
                            f"owner:note_vec:{did}",
                            bytes(embedding),  # type: ignore[arg-type]
                        )
                        vkind_ins = "semantic"
                    else:
                        vblob_ins = None
                        vkind_ins = "none"
                    conn.execute(
                        "INSERT INTO notes_docs(id, slug, category, payload_blob, "
                        "content_sha256, vector_blob, vector_kind, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            did,
                            clean_slug,
                            category or "general",
                            blob,
                            sha,
                            vblob_ins,
                            vkind_ins,
                            now,
                            now,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO notes_revisions(id, doc_id, payload_blob, created_at) "
                        "VALUES (?,?,?,?)",
                        (rev_id, did, rev_blob, now),
                    )
                    created = True
                _bump_cursor(conn)
                row = conn.execute("SELECT * FROM notes_docs WHERE id=?", (did,)).fetchone()
                doc = self._decode_note_row(row)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self._on_mutation("notes", did)
        return {"doc": doc, "revision_id": rev_id, "created": created}

    def list_note_docs(
        self, *, category: str | None = None, tag: str | None = None
    ) -> list[dict[str, Any]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            if category:
                rows = conn.execute(
                    "SELECT * FROM notes_docs WHERE category=? ORDER BY updated_at DESC",
                    (category,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM notes_docs ORDER BY updated_at DESC").fetchall()
            docs = [self._decode_note_row(r) for r in rows]
        finally:
            conn.close()
        if tag:
            needle = tag.lstrip("#").casefold()
            docs = [d for d in docs if any(needle == t.casefold() for t in d["tags"])]
        return docs

    def get_note_doc(self, slug: str) -> dict[str, Any] | None:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM notes_docs WHERE slug=?", (slug,)).fetchone()
            return self._decode_note_row(row) if row is not None else None
        finally:
            conn.close()

    def load_all_notes_vectors(self) -> list[tuple[dict[str, Any], bytes | None]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM notes_docs ORDER BY updated_at DESC").fetchall()
            out: list[tuple[dict[str, Any], bytes | None]] = []
            for r in rows:
                doc = self._decode_note_row(r)
                vec = try_open_vector_blob(
                    self.vault, f"owner:note_vec:{doc['id']}", r["vector_blob"]
                )
                out.append((doc, vec))
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Layer 2: Bi-temporal Semantic Facts + 1-Hop Entity Graph
    # ------------------------------------------------------------------

    def _index_fact_entities(
        self, conn: sqlite3.Connection, fact_id: str, labels: Sequence[str]
    ) -> None:
        for label in labels:
            norm = self.vault.digest("owner-memory-entity", label.lower().strip())
            sealed = self.vault.seal(f"owner-memory:ent:{fact_id}:{norm}", label)
            conn.execute(
                "INSERT OR REPLACE INTO fact_entities(fact_id, entity_norm, entity_label) "
                "VALUES (?,?,?)",
                (fact_id, norm, sealed),
            )

    @contextmanager
    def _fact_transaction(self, current: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        if current is not None:
            if not current.in_transaction:
                raise ValueError("missing_fact_transaction")
            yield current
        else:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                _bump_cursor(conn)

    def record_fact(
        self,
        *,
        source: str,
        topic: str,
        text: str,
        category: str = "event",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        entity_origins: dict[str, EntityOrigin] | None = None,
        links: Sequence[dict[str, Any]] = (),
        evidence_event_ids: Sequence[str] = (),
        valid_from: float | None = None,
        valid_until: float | None = None,
        supersedes_topic: str | None = None,
        supersede_id: str | None = None,
        dedupe_key: str | None = None,
        dedupe_key_digest_override: str | None = None,
        fact_id: str | None = None,
        embedding: bytes | None = None,
        now: float | None = None,
        heat_override: int | None = None,
        created_at_override: float | None = None,
        superseded_by_override: str | None = None,
        _transaction: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """OwnerMemoryStore.record() parity with bi-temporal history, 1-hop graph & evidence."""
        self._ensure_initialized()
        secrets = self._secrets()
        ts = float(self._now() if now is None else now)
        clean_source = sanitize_text(source, secrets, max_chars=64, reject_on_secret=True)
        clean_topic = sanitize_text(topic, secrets, max_chars=80, reject_on_secret=True)
        clean_body = sanitize_text(text, secrets, max_chars=600, reject_on_secret=True)
        if not clean_source or not clean_topic or not clean_body:
            raise ApiError(422, "validation_error", "Fact source, topic, and text are required.")
        clean_cat = sanitize_text(category or "event", secrets, max_chars=32) or "event"
        clean_tags = list(
            dict.fromkeys(
                t for raw in tags[:8] if (t := sanitize_text(str(raw), secrets, max_chars=32))
            )
        )
        clean_entities: list[str] = []
        seen_ent: set[str] = set()
        for raw in entities[:16]:
            ent = sanitize_text(str(raw), secrets, max_chars=48)
            k = ent.lower().strip()
            if ent and k and k not in seen_ent:
                seen_ent.add(k)
                clean_entities.append(ent)

        clean_links: list[tuple[str, str, float]] = []
        for item in links[:16]:
            dst = str(item.get("dst_id") or item.get("target_id") or "").strip()[:64]
            rel = (
                sanitize_text(str(item.get("relation") or "related"), secrets, max_chars=32)
                or "related"
            )
            w = float(item.get("weight", 1.0))
            if not math.isfinite(w):
                w = 1.0
            w = max(0.05, min(5.0, w))
            if dst:
                clean_links.append((dst, rel, w))

        v_from = ts if valid_from is None else float(valid_from)
        v_until = None if valid_until is None else float(valid_until)
        doc_text = " ".join(
            p
            for p in (clean_topic, clean_body, " ".join(clean_tags), " ".join(clean_entities))
            if p
        )
        if is_semantic_blob(embedding):
            raw_vec = bytes(embedding)  # type: ignore[arg-type]
            vkind = "semantic"
        else:
            raw_vec = hash_vector_192(doc_text)
            vkind = "legacy_hash"

        topic_digest = self.vault.digest("owner-memory-topic", clean_topic.lower())
        sup_topic_digest = (
            self.vault.digest("owner-memory-topic", supersedes_topic.strip().lower())
            if isinstance(supersedes_topic, str) and supersedes_topic.strip()
            else None
        )
        if isinstance(dedupe_key_digest_override, str) and dedupe_key_digest_override.strip():
            dk_digest: str | None = dedupe_key_digest_override.strip()[:128]
        elif isinstance(dedupe_key, str) and dedupe_key.strip():
            dk_digest = self.vault.digest("owner-memory-dedupe", dedupe_key.strip()[:128])
        else:
            dk_digest = None
        superseding = bool(sup_topic_digest or (supersede_id and supersede_id.strip()))

        with self._fact_transaction(_transaction) as conn:
            existing_id: str | None = None
            existing_heat = 1
            if dk_digest is not None:
                row = conn.execute(
                    "SELECT id, heat FROM semantic_facts WHERE dedupe_key=?", (dk_digest,)
                ).fetchone()
                if row is not None:
                    if superseding:
                        conn.execute(
                            "UPDATE semantic_facts SET dedupe_key=NULL WHERE id=?", (row["id"],)
                        )
                    else:
                        existing_id = str(row["id"])
                        existing_heat = min(100, int(row["heat"]) + 1)

            eid = existing_id or (fact_id.strip() if fact_id else f"om_{uuid.uuid4().hex[:20]}")
            eff_heat = int(heat_override) if heat_override is not None else existing_heat
            eff_created = float(created_at_override) if created_at_override is not None else ts
            payload_obj = {
                "source": clean_source,
                "category": clean_cat,
                "topic": clean_topic,
                "text": clean_body,
                "tags": clean_tags,
                "entities": clean_entities,
            }
            if entity_origins:
                payload_obj["entity_origins"] = {
                    name: entity_origins[name] for name in clean_entities if name in entity_origins
                }
            payload_blob = self.vault.seal(f"owner-memory:e:{eid}", payload_obj)
            vector_blob = seal_vector_blob(self.vault, f"owner-memory:v:{eid}", raw_vec)

            if existing_id is not None:
                conn.execute(
                    "UPDATE semantic_facts SET source=?, category=?, "
                    "topic_digest=?, payload_blob=?, vector_blob=?, vector_kind=?, "
                    "heat=?, updated_at=?, valid_from=?, valid_until=?, "
                    "superseded_by=NULL WHERE id=?",
                    (
                        clean_source,
                        clean_cat,
                        topic_digest,
                        payload_blob,
                        vector_blob,
                        vkind,
                        eff_heat,
                        ts,
                        v_from,
                        v_until,
                        eid,
                    ),
                )
                conn.execute("DELETE FROM fact_entities WHERE fact_id=?", (eid,))
                created = False
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO semantic_facts("
                    "id, dedupe_key, source, category, topic_digest, payload_blob, "
                    "vector_blob, vector_kind, heat, created_at, updated_at, "
                    "valid_from, valid_until, superseded_by"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        eid,
                        dk_digest,
                        clean_source,
                        clean_cat,
                        topic_digest,
                        payload_blob,
                        vector_blob,
                        vkind,
                        eff_heat,
                        eff_created,
                        ts,
                        v_from,
                        v_until,
                        superseded_by_override,
                    ),
                )
                created = True

            superseded_ids: list[str] = []
            if sup_topic_digest is not None:
                old_rows = conn.execute(
                    "SELECT id FROM semantic_facts "
                    "WHERE topic_digest=? AND id!=? AND superseded_by IS NULL",
                    (sup_topic_digest, eid),
                ).fetchall()
                for old_r in old_rows:
                    oid = str(old_r["id"])
                    superseded_ids.append(oid)
                    conn.execute(
                        "UPDATE semantic_facts SET superseded_by=?, "
                        "valid_until=CASE WHEN valid_until IS NULL OR valid_until>? "
                        "THEN ? ELSE valid_until END, "
                        "updated_at=? WHERE id=?",
                        (eid, ts, ts, ts, oid),
                    )
            if supersede_id and supersede_id.strip() and supersede_id.strip() != eid:
                sid = supersede_id.strip()[:64]
                cur = conn.execute(
                    "UPDATE semantic_facts SET superseded_by=?, "
                    "valid_until=CASE WHEN valid_until IS NULL OR valid_until>? "
                    "THEN ? ELSE valid_until END, "
                    "updated_at=? WHERE id=? AND superseded_by IS NULL",
                    (eid, ts, ts, ts, sid),
                )
                if cur.rowcount:
                    superseded_ids.append(sid)

            self._index_fact_entities(conn, eid, clean_entities)
            for dst, rel, w in clean_links:
                if dst != eid:
                    conn.execute(
                        "INSERT OR REPLACE INTO fact_links("
                        "src_id, dst_id, relation, weight, created_at) "
                        "VALUES (?,?,?,?,?)",
                        (eid, dst, rel, w, ts),
                    )
            for oid in superseded_ids:
                conn.execute(
                    "INSERT OR REPLACE INTO fact_links("
                    "src_id, dst_id, relation, weight, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (eid, oid, "supersedes", 1.0, ts),
                )
            for ev_id in dict.fromkeys(evidence_event_ids):
                if str(ev_id).strip():
                    conn.execute(
                        "INSERT OR IGNORE INTO fact_evidence(fact_id, event_id) VALUES (?,?)",
                        (eid, str(ev_id).strip()),
                    )
        if _transaction is None:
            self._on_mutation("facts", eid)
        return {
            "id": eid,
            "superseded_ids": superseded_ids,
            "created": created,
            "heat": eff_heat,
            "vector_kind": vkind,
        }

    @staticmethod
    def _preload_fact_evidence(conn: sqlite3.Connection) -> dict[str, list[str]]:
        ev_map: dict[str, list[str]] = {}
        for r in conn.execute("SELECT fact_id, event_id FROM fact_evidence").fetchall():
            ev_map.setdefault(str(r["fact_id"]), []).append(str(r["event_id"]))
        return ev_map

    def _decode_fact_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        ts: float,
        preloaded_evidence: dict[str, list[str]] | None = None,
    ) -> tuple[dict[str, Any], bytes | None]:
        fid = str(row["id"])
        data = self.vault.open(f"owner-memory:e:{fid}", row["payload_blob"])
        raw_vec = try_open_vector_blob(self.vault, f"owner-memory:v:{fid}", row["vector_blob"])
        if preloaded_evidence is not None:
            ev_ids = list(preloaded_evidence.get(fid, ()))
        else:
            ev_rows = conn.execute(
                "SELECT event_id FROM fact_evidence WHERE fact_id=?", (fid,)
            ).fetchall()
            ev_ids = [str(r["event_id"]) for r in ev_rows]
        v_from = float(row["valid_from"])
        v_until = float(row["valid_until"]) if row["valid_until"] is not None else None
        sup = str(row["superseded_by"]) if row["superseded_by"] is not None else None
        is_active = sup is None and v_from <= ts and (v_until is None or v_until > ts)
        item = {
            "id": fid,
            "source": str(row["source"]),
            "category": str(row["category"]),
            "topic": str(data.get("topic") or ""),
            "text": str(data.get("text") or ""),
            "tags": list(data.get("tags") or []),
            "entities": list(data.get("entities") or []),
            "entity_origins": dict(data.get("entity_origins") or {}),
            "vector_kind": "semantic" if is_semantic_blob(raw_vec) else "legacy_hash",
            "heat": int(row["heat"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "valid_from": v_from,
            "valid_until": v_until,
            "superseded_by": sup,
            "is_active": is_active,
            "evidence_event_ids": ev_ids,
        }
        return item, raw_vec

    def get_fact(self, fact_id: str) -> dict[str, Any] | None:
        self._ensure_initialized()
        ts = self._now()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM semantic_facts WHERE id=?", (fact_id,)).fetchone()
            if row is None:
                return None
            item, _ = self._decode_fact_row(conn, row, ts=ts)
            lrows = conn.execute(
                "SELECT src_id, dst_id, relation, weight FROM fact_links "
                "WHERE src_id=? OR dst_id=?",
                (fact_id, fact_id),
            ).fetchall()
            item["links"] = [
                {
                    "src_id": str(r["src_id"]),
                    "dst_id": str(r["dst_id"]),
                    "relation": str(r["relation"]),
                    "weight": float(r["weight"]),
                }
                for r in lrows
            ]
            return item
        finally:
            conn.close()

    def list_facts(
        self,
        *,
        include_superseded: bool = False,
        category: str | None = None,
        entity: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        ts = self._now()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM semantic_facts ORDER BY updated_at DESC").fetchall()
            preloaded_ev = self._preload_fact_evidence(conn)
            items: list[dict[str, Any]] = []
            for r in rows:
                fact, _ = self._decode_fact_row(conn, r, ts=ts, preloaded_evidence=preloaded_ev)
                if not include_superseded and not fact["is_active"]:
                    continue
                if category and fact["category"] != category:
                    continue
                if entity and not any(entity.casefold() in e.casefold() for e in fact["entities"]):
                    continue
                items.append(fact)
        finally:
            conn.close()
        total = len(items)
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        return {"items": items[off : off + bounded], "total": total}

    def load_fact_graph_snapshot(
        self, *, ts: float | None = None
    ) -> tuple[
        dict[str, tuple[dict[str, Any], bytes | None, frozenset[str]]],
        dict[str, frozenset[str]],
        dict[str, tuple[tuple[str, str, float], ...]],
    ]:
        self._ensure_initialized()
        now = float(self._now() if ts is None else ts)
        conn = self._connect(readonly=True)
        try:
            frows = conn.execute("SELECT * FROM semantic_facts ORDER BY updated_at DESC").fetchall()
            erows = conn.execute("SELECT fact_id, entity_norm FROM fact_entities").fetchall()
            lrows = conn.execute(
                "SELECT src_id, dst_id, relation, weight FROM fact_links"
            ).fetchall()
            preloaded_ev = self._preload_fact_evidence(conn)

            fact_ents: dict[str, set[str]] = {}
            norm_to_facts: dict[str, set[str]] = {}
            for er in erows:
                fid = str(er["fact_id"])
                enorm = str(er["entity_norm"])
                fact_ents.setdefault(fid, set()).add(enorm)
                norm_to_facts.setdefault(enorm, set()).add(fid)

            links_by_node: dict[str, list[tuple[str, str, float]]] = {}
            for lr in lrows:
                s, d, rel, w = (
                    str(lr["src_id"]),
                    str(lr["dst_id"]),
                    str(lr["relation"]),
                    float(lr["weight"]),
                )
                links_by_node.setdefault(s, []).append((d, rel, w))
                links_by_node.setdefault(d, []).append((s, rel, w))

            facts: dict[str, tuple[dict[str, Any], bytes | None, frozenset[str]]] = {}
            for fr in frows:
                item, vec = self._decode_fact_row(conn, fr, ts=now, preloaded_evidence=preloaded_ev)
                facts[item["id"]] = (item, vec, frozenset(fact_ents.get(item["id"], ())))
            return (
                facts,
                {k: frozenset(v) for k, v in norm_to_facts.items()},
                {k: tuple(v) for k, v in links_by_node.items()},
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Layer 2: Entity Bi-Temporal Evolution Timeline
    # ------------------------------------------------------------------

    def _resolve_entity_query(self, raw_entity: str) -> tuple[str, list[str], bool]:
        needle_cf = raw_entity.casefold()
        resolver = getattr(self, "entity_resolver", None)
        names_map = getattr(resolver, "_names", None)
        spellings_map = getattr(resolver, "_spellings", None)
        if isinstance(names_map, dict) and needle_cf in names_map:
            canonical = str(names_map[needle_cf])
            spellings = (
                list(spellings_map.get(canonical, [canonical]))
                if isinstance(spellings_map, dict)
                else [canonical]
            )
            return canonical, spellings, True

        cfg_aliases = getattr(getattr(self, "s", None), "owner_entity_aliases", None)
        if isinstance(cfg_aliases, Mapping):
            for can_raw, aliases_raw in cfg_aliases.items():
                can = str(can_raw or "").strip()
                if not can:
                    continue
                alias_list = [str(a).strip() for a in (aliases_raw or ()) if str(a).strip()]
                all_forms = [can, *alias_list]
                if any(needle_cf == form.casefold() for form in all_forms):
                    return can, all_forms, True

        return raw_entity, [raw_entity], False

    def get_entity_timeline(
        self,
        entity: str,
        *,
        include_evidence: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Build chronological bi-temporal evolution lineages for an entity and its aliases."""
        self._ensure_initialized()
        raw_entity = str(entity or "").strip()
        if not raw_entity:
            raise ApiError(422, "validation_error", "Entity name is required.")

        bounded_limit = max(1, min(int(limit), 300))
        ts = self._now()
        canonical, known_spellings, is_configured_alias = self._resolve_entity_query(raw_entity)

        candidate_forms: list[str] = []
        for form in (canonical, raw_entity, *known_spellings):
            cleaned_form = str(form or "").strip()
            if cleaned_form and cleaned_form not in candidate_forms:
                candidate_forms.append(cleaned_form)

        target_cf_set = {f.casefold() for f in candidate_forms}
        target_norms: set[str] = set()
        for form in candidate_forms:
            target_norms.add(self.vault.digest("owner-memory-entity", form.lower().strip()))
            target_norms.add(self.vault.digest("owner-memory-entity", form.casefold().strip()))

        conn = self._connect(readonly=True)
        try:
            frows = conn.execute("SELECT * FROM semantic_facts").fetchall()
            if not frows:
                return {
                    "entity": canonical,
                    "matched_aliases": list(known_spellings) if is_configured_alias else [],
                    "active_count": 0,
                    "historical_count": 0,
                    "total": 0,
                    "chains": [],
                    "items": [],
                }

            row_by_id: dict[str, sqlite3.Row] = {str(r["id"]): r for r in frows}
            seed_ids: set[str] = set()
            observed_spellings: list[str] = []

            def _record_spelling(label: str) -> None:
                clean_lbl = label.strip()
                if clean_lbl and clean_lbl not in observed_spellings:
                    observed_spellings.append(clean_lbl)

            if target_norms:
                ph = ",".join("?" for _ in target_norms)
                erows = conn.execute(
                    f"SELECT fact_id, entity_norm, entity_label FROM fact_entities "
                    f"WHERE entity_norm IN ({ph})",
                    tuple(target_norms),
                ).fetchall()
                for er in erows:
                    fid = str(er["fact_id"])
                    if fid not in row_by_id:
                        continue
                    seed_ids.add(fid)
                    enorm = str(er["entity_norm"])
                    try:
                        lbl = str(
                            self.vault.open(f"owner-memory:ent:{fid}:{enorm}", er["entity_label"])
                        )
                        if lbl.strip().casefold() in target_cf_set:
                            _record_spelling(lbl)
                    except Exception:
                        pass

            for fid, r in row_by_id.items():
                data = self.vault.open(f"owner-memory:e:{fid}", r["payload_blob"])
                if not isinstance(data, Mapping):
                    continue
                for ent_raw in data.get("entities") or ():
                    ent_str = str(ent_raw or "").strip()
                    if ent_str and ent_str.casefold() in target_cf_set:
                        seed_ids.add(fid)
                        _record_spelling(ent_str)

            if not is_configured_alias and observed_spellings:
                canonical = observed_spellings[0]

            if not seed_ids:
                return {
                    "entity": canonical,
                    "matched_aliases": list(known_spellings) if is_configured_alias else [],
                    "active_count": 0,
                    "historical_count": 0,
                    "total": 0,
                    "chains": [],
                    "items": [],
                }

            predecessors: dict[str, set[str]] = {}
            successors: dict[str, set[str]] = {}
            for fid, r in row_by_id.items():
                if r["superseded_by"] is not None:
                    sup_id = str(r["superseded_by"]).strip()
                    if sup_id and sup_id != fid:
                        predecessors.setdefault(sup_id, set()).add(fid)
                        successors.setdefault(fid, set()).add(sup_id)

            lrows = conn.execute(
                "SELECT src_id, dst_id FROM fact_links WHERE relation = 'supersedes'"
            ).fetchall()
            for lr in lrows:
                new_id = str(lr["src_id"]).strip()
                old_id = str(lr["dst_id"]).strip()
                if new_id and old_id and new_id != old_id:
                    predecessors.setdefault(new_id, set()).add(old_id)
                    successors.setdefault(old_id, set()).add(new_id)

            lineage_ids: set[str] = set(seed_ids)
            queue: list[str] = list(seed_ids)
            while queue:
                curr = queue.pop()
                for nxt in predecessors.get(curr, set()) | successors.get(curr, set()):
                    if nxt in row_by_id and nxt not in lineage_ids:
                        lineage_ids.add(nxt)
                        queue.append(nxt)

            preloaded_ev = self._preload_fact_evidence(conn)
            all_items: list[dict[str, Any]] = []
            for fid in lineage_ids:
                fact_item, _ = self._decode_fact_row(
                    conn, row_by_id[fid], ts=ts, preloaded_evidence=preloaded_ev
                )
                all_items.append(fact_item)

            all_items.sort(
                key=lambda it: (
                    float(it["valid_from"]),
                    float(it["created_at"]),
                    str(it["id"]),
                )
            )
            all_by_id = {it["id"]: it for it in all_items}

            total = len(all_items)
            active_count = sum(1 for it in all_items if it["is_active"])
            historical_count = total - active_count
            items = (
                all_items[-bounded_limit:] if len(all_items) > bounded_limit else list(all_items)
            )
        finally:
            conn.close()

        ev_cache: dict[str, dict[str, Any] | None] = {}
        for it in items:
            fid = it["id"]
            preds = predecessors.get(fid, set())
            it["supersedes_ids"] = sorted(
                preds,
                key=lambda pid: (
                    float(all_by_id[pid]["valid_from"]) if pid in all_by_id else float("inf"),
                    float(all_by_id[pid]["created_at"]) if pid in all_by_id else float("inf"),
                    pid,
                ),
            )
            if include_evidence:
                ev_list: list[dict[str, Any]] = []
                for ev_id in it["evidence_event_ids"]:
                    if ev_id not in ev_cache:
                        ev_cache[ev_id] = self.get_event(ev_id)  # type: ignore[attr-defined]
                    ev_obj = ev_cache[ev_id]
                    if ev_obj is not None:
                        ev_list.append(ev_obj)
                it["evidence_events"] = ev_list
            else:
                it["evidence_events"] = []

        item_ids = {it["id"] for it in items}
        visited: set[str] = set()
        chains: list[dict[str, Any]] = []
        item_order = {it["id"]: idx for idx, it in enumerate(items)}
        item_by_id = {it["id"]: it for it in items}

        for it in items:
            start_id = it["id"]
            if start_id in visited:
                continue
            comp_ids: set[str] = {start_id}
            bfs = [start_id]
            while bfs:
                curr = bfs.pop()
                neighbors = (predecessors.get(curr, set()) | successors.get(curr, set())) & item_ids
                for nxt in neighbors:
                    if nxt not in comp_ids:
                        comp_ids.add(nxt)
                        bfs.append(nxt)
            visited |= comp_ids
            comp_sorted_ids = sorted(comp_ids, key=lambda cid: item_order[cid])
            comp_items = [item_by_id[cid] for cid in comp_sorted_ids]
            sinks = [
                c for c in comp_items if not (successors.get(c["id"], set()) & comp_ids)
            ] or comp_items
            head_item = max(
                sinks,
                key=lambda c: (
                    int(bool(c["is_active"])),
                    float(c["valid_from"]),
                    float(c["created_at"]),
                    str(c["id"]),
                ),
            )
            head_fact_id = str(head_item["id"])
            chain_id = f"chain_{head_fact_id}"
            for c in comp_items:
                c["chain_id"] = chain_id
            chains.append(
                {
                    "chain_id": chain_id,
                    "head_fact_id": head_fact_id,
                    "is_active": any(bool(c["is_active"]) for c in comp_items),
                    "step_count": len(comp_sorted_ids),
                    "fact_ids": comp_sorted_ids,
                }
            )

        matched_aliases: list[str] = []
        base_aliases = (
            [*known_spellings, *observed_spellings]
            if is_configured_alias
            else [
                canonical,
                *observed_spellings,
            ]
        )
        for form in base_aliases:
            clean_f = str(form or "").strip()
            if clean_f and clean_f not in matched_aliases:
                matched_aliases.append(clean_f)

        return {
            "entity": canonical,
            "matched_aliases": matched_aliases,
            "active_count": active_count,
            "historical_count": historical_count,
            "total": total,
            "chains": chains,
            "items": items,
        }

    # ------------------------------------------------------------------
    # Layer 2 Staging: Fact Triage Inbox Storage & Promotion
    # ------------------------------------------------------------------

    def _decode_fact_candidate_row(
        self,
        row: sqlite3.Row,
    ) -> tuple[dict[str, Any], dict[str, Any], bytes | None]:
        cid = str(row["id"])
        raw_payload = self.vault.open(f"owner:fact_cand:{cid}", row["payload_blob"])
        payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        raw_vec = try_open_vector_blob(self.vault, f"owner:fact_cand_vec:{cid}", row["vector_blob"])
        has_sem = is_semantic_blob(raw_vec)
        vkind = "semantic" if has_sem else str(row["vector_kind"] or "none")
        entities = list(payload.get("entities") or [])
        entity_origins = dict(payload.get("entity_origins") or {})
        tags = list(payload.get("tags") or [])
        topic = str(payload.get("topic") or "")
        text = str(payload.get("text") or "")
        explicit_labels = embedding_labels(entities, entity_origins)
        embed_text = " ".join(
            p for p in (topic, text, " ".join(tags), " ".join(explicit_labels)) if p
        ).strip()

        item: dict[str, Any] = {
            "id": cid,
            "batch_id": str(row["batch_id"]),
            "dedupe_key": (
                str(payload["raw_dedupe_key"])
                if payload.get("raw_dedupe_key")
                else (str(row["dedupe_key"]) if row["dedupe_key"] is not None else None)
            ),
            "source": str(payload.get("source") or f"triage:{row['batch_id']}"),
            "category": str(row["category"]),
            "status": str(row["status"]),
            "topic": topic,
            "text": text,
            "tags": tags,
            "entities": entities,
            "entity_origins": entity_origins,
            "links": list(payload.get("links") or []),
            "evidence_event_ids": list(payload.get("evidence_event_ids") or []),
            "valid_from": (
                float(payload["valid_from"]) if payload.get("valid_from") is not None else None
            ),
            "valid_until": (
                float(payload["valid_until"]) if payload.get("valid_until") is not None else None
            ),
            "supersedes_topic": (
                str(payload["supersedes_topic"]) if payload.get("supersedes_topic") else None
            ),
            "supersede_id": (str(payload["supersede_id"]) if payload.get("supersede_id") else None),
            "vector_kind": vkind,
            "has_semantic_vector": has_sem,
            "embed_text": embed_text,
            "promoted_fact_id": (
                str(row["promoted_fact_id"]) if row["promoted_fact_id"] is not None else None
            ),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "decided_at": float(row["decided_at"]) if row["decided_at"] is not None else None,
        }
        return item, payload, raw_vec if has_sem else None

    def get_fact_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        """Return decrypted candidate fields + ``has_semantic_vector`` for on-the-fly embed."""
        self._ensure_initialized()
        cid = str(candidate_id or "").strip()
        if not cid:
            return None
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM fact_candidates WHERE id = ?", (cid,)).fetchone()
            if row is None:
                return None
            item, _, _ = self._decode_fact_candidate_row(row)
            return item
        finally:
            conn.close()

    def get_fact_candidate_raw_for_embed(self, candidate_id: str) -> dict[str, Any] | None:
        """Alias of ``get_fact_candidate`` exposing ``embed_text`` & ``has_semantic_vector``."""
        return self.get_fact_candidate(candidate_id)

    def import_fact_candidates(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        batch_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Redact secrets, seal payloads/vectors, and stage candidate facts into triage inbox."""
        self._ensure_initialized()
        secrets = self._secrets()
        ts = float(self._now() if now is None else now)
        raw_batch = sanitize_text(str(batch_id or "").strip(), secrets, max_chars=80)
        eff_batch_id = raw_batch or f"triage_{uuid.uuid4().hex[:16]}"

        prepared: list[dict[str, Any]] = []
        skipped = 0

        for raw_entry in items:
            if hasattr(raw_entry, "model_dump"):
                raw_item: Mapping[str, Any] = raw_entry.model_dump()  # type: ignore[union-attr]
            elif isinstance(raw_entry, Mapping):
                raw_item = raw_entry
            else:
                skipped += 1
                continue

            clean_topic = sanitize_text(
                raw_item.get("topic") or "", secrets, max_chars=80, reject_on_secret=False
            )
            clean_text = sanitize_text(
                raw_item.get("text") or "", secrets, max_chars=600, reject_on_secret=False
            )
            if not clean_topic or not clean_text:
                skipped += 1
                continue

            item_batch = (
                sanitize_text(str(raw_item.get("batch_id") or "").strip(), secrets, max_chars=80)
                or eff_batch_id
            )
            clean_source = (
                sanitize_text(
                    raw_item.get("source") or f"triage:{item_batch}",
                    secrets,
                    max_chars=64,
                    reject_on_secret=False,
                )
                or f"triage:{item_batch}"[:64]
            )
            clean_cat = (
                sanitize_text(
                    raw_item.get("category") or "fact",
                    secrets,
                    max_chars=32,
                    reject_on_secret=False,
                )
                or "fact"
            ).lower()

            raw_tags = raw_item.get("tags") or ()
            if isinstance(raw_tags, str):
                raw_tags = [raw_tags]
            clean_tags = list(
                dict.fromkeys(
                    t
                    for raw_t in list(raw_tags)[:8]
                    if (t := sanitize_text(str(raw_t), secrets, max_chars=32))
                )
            )

            raw_entities = raw_item.get("entities") or ()
            if isinstance(raw_entities, str):
                raw_entities = [raw_entities]
            clean_entities: list[str] = []
            seen_ent: set[str] = set()
            for raw_e in list(raw_entities)[:16]:
                ent = sanitize_text(str(raw_e), secrets, max_chars=48)
                ent_k = ent.lower().strip()
                if ent and ent_k and ent_k not in seen_ent:
                    seen_ent.add(ent_k)
                    clean_entities.append(ent)

            clean_origins: dict[str, EntityOrigin] = {}
            raw_origins = raw_item.get("entity_origins")
            if isinstance(raw_origins, Mapping):
                for ent_name in clean_entities:
                    orig = raw_origins.get(ent_name)
                    if isinstance(orig, Mapping):
                        orig_ev = [
                            s
                            for ev_x in list(orig.get("evidence_event_ids") or ())[:64]
                            if (s := sanitize_text(str(ev_x), secrets, max_chars=128))
                        ]
                        clean_origins[ent_name] = {
                            "kind": sanitize_text(
                                str(orig.get("kind") or "mention"), secrets, max_chars=32
                            )
                            or "mention",
                            "evidence_event_ids": orig_ev,
                        }

            raw_links = raw_item.get("links") or ()
            clean_links: list[dict[str, Any]] = []
            if isinstance(raw_links, Sequence) and not isinstance(raw_links, str | bytes):
                for lk in list(raw_links)[:16]:
                    lk_map = lk.model_dump() if hasattr(lk, "model_dump") else lk
                    if not isinstance(lk_map, Mapping):
                        continue
                    dst = sanitize_text(
                        str(lk_map.get("dst_id") or lk_map.get("target_id") or ""),
                        secrets,
                        max_chars=64,
                    )
                    if not dst:
                        continue
                    rel = (
                        sanitize_text(
                            str(lk_map.get("relation") or "related"), secrets, max_chars=32
                        )
                        or "related"
                    )
                    try:
                        w = float(lk_map.get("weight", 1.0))
                    except (TypeError, ValueError):
                        w = 1.0
                    if not math.isfinite(w):
                        w = 1.0
                    clean_links.append(
                        {"dst_id": dst, "relation": rel, "weight": max(0.05, min(5.0, w))}
                    )

            raw_ev_ids = raw_item.get("evidence_event_ids") or ()
            if isinstance(raw_ev_ids, str):
                raw_ev_ids = [raw_ev_ids]
            clean_ev_ids = list(
                dict.fromkeys(
                    ev_s
                    for ev_raw in list(raw_ev_ids)[:64]
                    if (ev_s := sanitize_text(str(ev_raw), secrets, max_chars=128))
                )
            )

            v_from: float | None = None
            if raw_item.get("valid_from") is not None:
                v_from = float(raw_item["valid_from"])
                if not math.isfinite(v_from):
                    raise ApiError(422, "validation_error", "valid_from must be finite.")
            v_until: float | None = None
            if raw_item.get("valid_until") is not None:
                v_until = float(raw_item["valid_until"])
                if not math.isfinite(v_until):
                    raise ApiError(422, "validation_error", "valid_until must be finite.")

            sup_topic = (
                sanitize_text(str(raw_item["supersedes_topic"]), secrets, max_chars=80)
                if raw_item.get("supersedes_topic")
                else None
            ) or None
            sup_id = (
                sanitize_text(str(raw_item["supersede_id"]), secrets, max_chars=64)
                if raw_item.get("supersede_id")
                else None
            ) or None

            dk_is_digest = bool(raw_item.get("dedupe_key_is_digest"))
            provided_dk = str(raw_item.get("dedupe_key") or "").strip()
            if dk_is_digest and provided_dk:
                dk_digest = provided_dk[:128]
                raw_dk: str | None = None
            else:
                if provided_dk:
                    raw_dk = sanitize_text(provided_dk, secrets, max_chars=128)
                else:
                    basis = f"{clean_topic.casefold()}\n{clean_text.casefold()}"
                    raw_dk = f"cand:{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:40]}"
                dk_digest = self.vault.digest("owner-memory-dedupe", raw_dk[:128])

            raw_emb = raw_item.get("embedding")
            sem_vec: bytes | None = None
            if isinstance(raw_emb, bytes | bytearray | memoryview) and is_semantic_blob(
                bytes(raw_emb)
            ):
                sem_vec = bytes(raw_emb)
            elif isinstance(raw_item.get("embedding_b64"), str):
                decoded = decode_b64_vector(raw_item.get("embedding_b64"))
                if is_semantic_blob(decoded):
                    sem_vec = decoded

            payload_obj: dict[str, Any] = {
                "source": clean_source,
                "category": clean_cat,
                "topic": clean_topic,
                "text": clean_text,
                "tags": clean_tags,
                "entities": clean_entities,
                "entity_origins": clean_origins,
                "links": clean_links,
                "evidence_event_ids": clean_ev_ids,
                "valid_from": v_from,
                "valid_until": v_until,
                "supersedes_topic": sup_topic,
                "supersede_id": sup_id,
                "raw_dedupe_key": raw_dk,
            }
            raw_req_id = str(raw_item.get("id") or raw_item.get("candidate_id") or "").strip()
            requested_id = (
                raw_req_id
                if raw_req_id and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", raw_req_id)
                else None
            )
            prepared.append(
                {
                    "requested_id": requested_id,
                    "batch_id": item_batch,
                    "dedupe_key": dk_digest,
                    "category": clean_cat,
                    "payload": payload_obj,
                    "sem_vec": sem_vec,
                }
            )

        imported = 0
        duplicates = 0
        imported_ids: list[str] = []

        if prepared:
            with self._lock:  # type: ignore[attr-defined]
                conn = self._connect(readonly=False)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for entry in prepared:
                        req_cid = entry["requested_id"]
                        if req_cid:
                            existing = conn.execute(
                                "SELECT id FROM fact_candidates WHERE dedupe_key = ? OR id = ?",
                                (entry["dedupe_key"], req_cid),
                            ).fetchone()
                        else:
                            existing = conn.execute(
                                "SELECT id FROM fact_candidates WHERE dedupe_key = ?",
                                (entry["dedupe_key"],),
                            ).fetchone()
                        if existing is not None:
                            duplicates += 1
                            continue
                        cid = req_cid or f"fc_{uuid.uuid4().hex[:20]}"
                        pblob = self.vault.seal(f"owner:fact_cand:{cid}", entry["payload"])
                        if entry["sem_vec"] is not None:
                            vblob: bytes | None = seal_vector_blob(
                                self.vault, f"owner:fact_cand_vec:{cid}", entry["sem_vec"]
                            )
                            vkind = "semantic"
                        else:
                            vblob = None
                            vkind = "none"
                        conn.execute(
                            "INSERT INTO fact_candidates("
                            "id, batch_id, dedupe_key, category, status, payload_blob, "
                            "vector_blob, vector_kind, promoted_fact_id, created_at, updated_at, "
                            "decided_at"
                            ") VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, NULL, ?, ?, NULL)",
                            (
                                cid,
                                entry["batch_id"],
                                entry["dedupe_key"],
                                entry["category"],
                                pblob,
                                vblob,
                                vkind,
                                ts,
                                ts,
                            ),
                        )
                        imported += 1
                        imported_ids.append(cid)
                    if imported > 0:
                        _bump_cursor(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()
            if imported > 0:
                self._on_mutation("fact_candidates", eff_batch_id)

        return {
            "batch_id": eff_batch_id,
            "imported": imported,
            "duplicates": duplicates,
            "skipped": skipped,
            "ids": imported_ids,
        }

    def list_fact_candidates(
        self,
        *,
        status: str = "pending",
        category: str | None = None,
        batch_id: str | None = None,
        q: str | None = None,
        include_evidence: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List staged candidate facts with priority sort, duplicate & evidence warnings."""
        self._ensure_initialized()
        clean_status = str(status or "").strip().lower()
        if clean_status and clean_status != "all" and clean_status not in VALID_CANDIDATE_STATUSES:
            raise ApiError(422, "validation_error", f"Invalid fact candidate status: {status!r}.")

        clean_cat = str(category or "").strip().lower()
        if clean_cat == "all":
            clean_cat = ""
        clean_batch = str(batch_id or "").strip()
        q_clean = str(q or "").strip().casefold()
        q_terms = [part for part in q_clean.split() if part] if q_clean else []
        bounded_limit = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        ts = self._now()

        conn = self._connect(readonly=True)
        try:
            counts_by_status: dict[str, int] = {"pending": 0, "approved": 0, "skipped": 0}
            for sr in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM fact_candidates GROUP BY status"
            ).fetchall():
                st = str(sr["status"])
                counts_by_status[st] = int(sr["cnt"] or 0)

            clauses: list[str] = []
            params: list[Any] = []
            if clean_status and clean_status != "all":
                clauses.append("status = ?")
                params.append(clean_status)
            if clean_batch:
                clauses.append("batch_id = ?")
                params.append(clean_batch)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            crows = conn.execute(
                f"SELECT * FROM fact_candidates {where} ORDER BY created_at DESC", params
            ).fetchall()

            active_by_dk: dict[str, str] = {}
            active_by_topic_text: dict[tuple[str, str], str] = {}
            for fr in conn.execute(
                "SELECT id, dedupe_key, payload_blob, valid_from, valid_until "
                "FROM semantic_facts WHERE superseded_by IS NULL"
            ).fetchall():
                v_from = float(fr["valid_from"])
                v_until = float(fr["valid_until"]) if fr["valid_until"] is not None else None
                if not (v_from <= ts and (v_until is None or v_until > ts)):
                    continue
                fid = str(fr["id"])
                if fr["dedupe_key"] is not None:
                    active_by_dk.setdefault(str(fr["dedupe_key"]), fid)
                fdata = self.vault.open(f"owner-memory:e:{fid}", fr["payload_blob"])
                if isinstance(fdata, Mapping):
                    ftopic = str(fdata.get("topic") or "").strip().casefold()
                    ftext = str(fdata.get("text") or "").strip().casefold()
                    if ftopic and ftext:
                        active_by_topic_text.setdefault((ftopic, ftext), fid)

            decoded_rows: list[tuple[dict[str, Any], str | None]] = []
            all_ev_ids: set[str] = set()
            for cr in crows:
                item, _, _ = self._decode_fact_candidate_row(cr)
                row_dk_digest = str(cr["dedupe_key"]) if cr["dedupe_key"] is not None else None
                if q_terms:
                    haystack = " ".join(
                        (
                            item["id"],
                            item["batch_id"],
                            item["category"],
                            item["source"],
                            item["topic"],
                            item["text"],
                            " ".join(item["tags"]),
                            " ".join(item["entities"]),
                        )
                    ).casefold()
                    if not all(term in haystack for term in q_terms):
                        continue
                decoded_rows.append((item, row_dk_digest))
                all_ev_ids.update(item["evidence_event_ids"])

            counts_by_category: dict[str, int] = {}
            filtered: list[tuple[dict[str, Any], str | None]] = []
            for item, row_dk_digest in decoded_rows:
                cat_key = item["category"].lower()
                counts_by_category[cat_key] = counts_by_category.get(cat_key, 0) + 1
                if clean_cat and cat_key != clean_cat:
                    continue
                filtered.append((item, row_dk_digest))

            existing_events: set[str] = set()
            amendment_kinds_by_ev: dict[str, list[str]] = {}
            if all_ev_ids:
                ev_list = list(all_ev_ids)
                for start in range(0, len(ev_list), 200):
                    chunk = ev_list[start : start + 200]
                    ph = ",".join("?" for _ in chunk)
                    for er in conn.execute(
                        f"SELECT id FROM events WHERE id IN ({ph})", chunk
                    ).fetchall():
                        existing_events.add(str(er["id"]))
                    for ar in conn.execute(
                        f"SELECT event_id, kind FROM event_amendments "
                        f"WHERE event_id IN ({ph}) AND kind IN ('correction', 'retraction_note') "
                        f"ORDER BY created_at ASC",
                        chunk,
                    ).fetchall():
                        ev_id = str(ar["event_id"])
                        akind = str(ar["kind"])
                        kinds_for_ev = amendment_kinds_by_ev.setdefault(ev_id, [])
                        if akind not in kinds_for_ev:
                            kinds_for_ev.append(akind)

            annotated: list[dict[str, Any]] = []
            for item, row_dk_digest in filtered:
                dup_id: str | None = None
                if row_dk_digest and row_dk_digest in active_by_dk:
                    cand_dup = active_by_dk[row_dk_digest]
                    if cand_dup != item["promoted_fact_id"]:
                        dup_id = cand_dup
                if dup_id is None and item["dedupe_key"]:
                    alt_digest = self.vault.digest(
                        "owner-memory-dedupe", str(item["dedupe_key"])[:128]
                    )
                    if (
                        alt_digest in active_by_dk
                        and active_by_dk[alt_digest] != item["promoted_fact_id"]
                    ):
                        dup_id = active_by_dk[alt_digest]
                if dup_id is None:
                    tt_key = (item["topic"].strip().casefold(), item["text"].strip().casefold())
                    cand_dup = active_by_topic_text.get(tt_key)
                    if cand_dup is not None and cand_dup != item["promoted_fact_id"]:
                        dup_id = cand_dup

                warnings: list[str] = []
                for ev_id in item["evidence_event_ids"]:
                    if ev_id not in existing_events:
                        warnings.append(f"missing_event:{ev_id}")
                    else:
                        for akind in amendment_kinds_by_ev.get(ev_id, ()):
                            warnings.append(f"amendment:{akind}:{ev_id}")

                item["duplicate_fact_id"] = dup_id
                item["evidence_warnings"] = warnings
                annotated.append(item)
        finally:
            conn.close()

        annotated.sort(
            key=lambda it: (
                CANDIDATE_CATEGORY_PRIORITY.get(it["category"].lower(), 5),
                -float(it["created_at"]),
                it["id"],
            )
        )
        total = len(annotated)
        paged = annotated[off : off + bounded_limit]

        ev_obj_cache: dict[str, dict[str, Any] | None] = {}
        for item in paged:
            if include_evidence:
                evs: list[dict[str, Any]] = []
                for ev_id in item["evidence_event_ids"]:
                    if ev_id not in existing_events:
                        continue
                    if ev_id not in ev_obj_cache:
                        ev_obj_cache[ev_id] = self.get_event(ev_id)  # type: ignore[attr-defined]
                    ev_data = ev_obj_cache[ev_id]
                    if ev_data is not None:
                        evs.append(ev_data)
                item["evidence_events"] = evs
            else:
                item["evidence_events"] = []

        return {
            "items": paged,
            "total": total,
            "counts_by_status": counts_by_status,
            "counts_by_category": counts_by_category,
        }

    def decide_fact_candidate(
        self,
        candidate_id: str,
        *,
        action: str,
        embedding: bytes | None = None,
        supersede_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Approve (promote to ``semantic_facts``), skip, or reset a triage candidate."""
        self._ensure_initialized()
        clean_action = str(action or "").strip().lower()
        if clean_action not in VALID_CANDIDATE_ACTIONS:
            raise ApiError(
                422,
                "validation_error",
                f"Unsupported candidate action: {action!r}. Must be approve, skip, or reset.",
            )
        cid = str(candidate_id or "").strip()
        if not cid:
            raise ApiError(404, "candidate_not_found", "Fact candidate not found.")

        ts = float(self._now() if now is None else now)
        promoted_mutation_id: str | None = None

        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM fact_candidates WHERE id = ?", (cid,)).fetchone()
                if row is None:
                    raise ApiError(404, "candidate_not_found", f"Fact candidate '{cid}' not found.")

                item, payload, stored_sem_vec = self._decode_fact_candidate_row(row)
                prev_status = item["status"]

                if clean_action == "approve":
                    existing_fid = item["promoted_fact_id"]
                    if prev_status == "approved" and existing_fid:
                        frow = conn.execute(
                            "SELECT * FROM semantic_facts WHERE id = ?", (existing_fid,)
                        ).fetchone()
                        if frow is not None:
                            existing_fact, _ = self._decode_fact_row(conn, frow, ts=ts)
                            conn.execute("COMMIT")
                            return {
                                "candidate": item,
                                "action": "approve",
                                "status": "approved",
                                "promoted_fact_id": existing_fid,
                                "fact": existing_fact,
                                "superseded_ids": [],
                                "idempotent": True,
                            }

                    eff_vec: bytes | None = None
                    sealed_cand_vec: bytes | None = None
                    if is_semantic_blob(embedding):
                        eff_vec = bytes(embedding)  # type: ignore[arg-type]
                        sealed_cand_vec = seal_vector_blob(
                            self.vault, f"owner:fact_cand_vec:{cid}", eff_vec
                        )
                    elif stored_sem_vec is not None:
                        eff_vec = stored_sem_vec

                    eff_sup_id = (
                        (supersede_id or "").strip()
                        or str(payload.get("supersede_id") or "").strip()
                        or None
                    )
                    raw_dk = payload.get("raw_dedupe_key")
                    dk_override = (
                        str(row["dedupe_key"])
                        if (not raw_dk and row["dedupe_key"] is not None)
                        else None
                    )
                    fact_res = self.record_fact(
                        source=item["source"],
                        topic=item["topic"],
                        text=item["text"],
                        category=item["category"],
                        tags=item["tags"],
                        entities=item["entities"],
                        entity_origins=item["entity_origins"] or None,
                        links=item["links"],
                        evidence_event_ids=item["evidence_event_ids"],
                        valid_from=item["valid_from"],
                        valid_until=item["valid_until"],
                        supersedes_topic=item["supersedes_topic"],
                        supersede_id=eff_sup_id,
                        dedupe_key=str(raw_dk) if raw_dk else None,
                        dedupe_key_digest_override=dk_override,
                        embedding=eff_vec,
                        now=ts,
                        _transaction=conn,
                    )
                    promoted_fid = str(fact_res["id"])
                    if sealed_cand_vec is not None:
                        conn.execute(
                            "UPDATE fact_candidates "
                            "SET status = 'approved', promoted_fact_id = ?, vector_blob = ?, "
                            "vector_kind = 'semantic', updated_at = ?, decided_at = ? "
                            "WHERE id = ?",
                            (promoted_fid, sealed_cand_vec, ts, ts, cid),
                        )
                    else:
                        conn.execute(
                            "UPDATE fact_candidates "
                            "SET status = 'approved', promoted_fact_id = ?, "
                            "updated_at = ?, decided_at = ? "
                            "WHERE id = ?",
                            (promoted_fid, ts, ts, cid),
                        )
                    _bump_cursor(conn)
                    updated_row = conn.execute(
                        "SELECT * FROM fact_candidates WHERE id = ?", (cid,)
                    ).fetchone()
                    assert updated_row is not None
                    updated_item, _, _ = self._decode_fact_candidate_row(updated_row)
                    frow = conn.execute(
                        "SELECT * FROM semantic_facts WHERE id = ?", (promoted_fid,)
                    ).fetchone()
                    promoted_fact = (
                        self._decode_fact_row(conn, frow, ts=ts)[0] if frow is not None else None
                    )
                    conn.execute("COMMIT")
                    promoted_mutation_id = promoted_fid
                    result = {
                        "candidate": updated_item,
                        "action": "approve",
                        "status": "approved",
                        "promoted_fact_id": promoted_fid,
                        "fact": promoted_fact,
                        "superseded_ids": list(fact_res["superseded_ids"]),
                        "idempotent": False,
                    }
                elif clean_action == "skip":
                    conn.execute(
                        "UPDATE fact_candidates "
                        "SET status = 'skipped', updated_at = ?, decided_at = ? "
                        "WHERE id = ?",
                        (ts, ts, cid),
                    )
                    _bump_cursor(conn)
                    updated_row = conn.execute(
                        "SELECT * FROM fact_candidates WHERE id = ?", (cid,)
                    ).fetchone()
                    assert updated_row is not None
                    updated_item, _, _ = self._decode_fact_candidate_row(updated_row)
                    conn.execute("COMMIT")
                    result = {
                        "candidate": updated_item,
                        "action": "skip",
                        "status": "skipped",
                        "promoted_fact_id": updated_item["promoted_fact_id"],
                        "idempotent": prev_status == "skipped",
                    }
                else:  # reset
                    conn.execute(
                        "UPDATE fact_candidates "
                        "SET status = 'pending', promoted_fact_id = NULL, "
                        "updated_at = ?, decided_at = NULL "
                        "WHERE id = ?",
                        (ts, cid),
                    )
                    _bump_cursor(conn)
                    updated_row = conn.execute(
                        "SELECT * FROM fact_candidates WHERE id = ?", (cid,)
                    ).fetchone()
                    assert updated_row is not None
                    updated_item, _, _ = self._decode_fact_candidate_row(updated_row)
                    conn.execute("COMMIT")
                    result = {
                        "candidate": updated_item,
                        "action": "reset",
                        "status": "pending",
                        "promoted_fact_id": None,
                        "idempotent": prev_status == "pending",
                    }
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        if promoted_mutation_id is not None:
            self._on_mutation("facts", promoted_mutation_id)
        else:
            self._on_mutation("fact_candidates", cid)
        return result

    def batch_decide_fact_candidates(
        self,
        candidate_ids: Sequence[str],
        *,
        action: str,
        embeddings_by_id: Mapping[str, bytes] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Batch-apply approve, skip, or reset across a list of candidate IDs."""
        self._ensure_initialized()
        clean_action = str(action or "").strip().lower()
        if clean_action not in VALID_CANDIDATE_ACTIONS:
            raise ApiError(
                422,
                "validation_error",
                f"Unsupported candidate action: {action!r}. Must be approve, skip, or reset.",
            )
        clean_ids = list(
            dict.fromkeys(cid for raw in candidate_ids if (cid := str(raw or "").strip()))
        )
        if not clean_ids:
            return {"updated": 0, "approved": 0, "skipped": 0, "reset": 0, "results": []}

        conn = self._connect(readonly=True)
        try:
            ph = ",".join("?" for _ in clean_ids)
            found = {
                str(r["id"])
                for r in conn.execute(
                    f"SELECT id FROM fact_candidates WHERE id IN ({ph})", clean_ids
                ).fetchall()
            }
        finally:
            conn.close()

        missing = [cid for cid in clean_ids if cid not in found]
        if missing:
            raise ApiError(
                404,
                "candidate_not_found",
                f"Fact candidate '{missing[0]}' not found.",
            )

        ts = float(self._now() if now is None else now)
        results: list[dict[str, Any]] = []
        approved = 0
        skipped = 0
        reset = 0
        for cid in clean_ids:
            emb = embeddings_by_id.get(cid) if embeddings_by_id is not None else None
            res = self.decide_fact_candidate(cid, action=clean_action, embedding=emb, now=ts)
            results.append(res)
            if res["status"] == "approved":
                approved += 1
            elif res["status"] == "skipped":
                skipped += 1
            elif res["status"] == "pending":
                reset += 1

        return {
            "updated": len(results),
            "approved": approved,
            "skipped": skipped,
            "reset": reset,
            "results": results,
        }
