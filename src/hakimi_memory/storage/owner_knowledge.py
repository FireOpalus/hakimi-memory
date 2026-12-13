"""Layer 1 Notebook/Notes, Layer 2 Bi-temporal Facts, and Zone 2 Private Ledger/Shares."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..auth import SAFE_SLUG_RE, ApiError, sanitize_text
from ..vault import Vault, hash_vector_192, is_semantic_blob, seal_vector_blob, try_open_vector_blob
from .owner_events import _bump_cursor

VALID_NOTEBOOK_SECTIONS = frozenset(
    {"pinned_contract", "manual_memo", "preference", "legacy_index"}
)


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

    def update_notebook_vector(self, entry_id: str, raw_vec: bytes) -> bool:
        if not is_semantic_blob(raw_vec):
            return False
        eid = str(entry_id or "").strip()
        if not eid:
            return False
        self._ensure_initialized()
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                vblob = seal_vector_blob(self.vault, f"owner:notebook_vec:{eid}", raw_vec)
                cur = conn.execute(
                    "UPDATE notebook_entries SET vector_blob=?, vector_kind='semantic' WHERE id=?",
                    (vblob, eid),
                )
                ok = int(cur.rowcount or 0) > 0
                if ok:
                    _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if ok:
            self._on_mutation("notebook", eid)
        return ok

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

        if include_index:
            lines.extend(
                [
                    "## 📑 长期记忆索引目录 (Long-term Index)",
                    "| 归档日期区间 | 主题标签 | 核心摘要 | 存储位置 |",
                    "| :--- | :--- | :--- | :--- |",
                ]
            )
            legacy_rows = [e for e in entries if e["section"] == "legacy_index"]
            for lr in legacy_rows:
                lines.append(lr["content"].strip())
            episodes: list[dict[str, Any]] = []
            offset = 0
            while True:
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

    def update_note_vector(self, doc_id_or_slug: str, raw_vec: bytes) -> bool:
        if not is_semantic_blob(raw_vec):
            return False
        target = str(doc_id_or_slug or "").strip()
        if not target:
            return False
        self._ensure_initialized()
        resolved_id: str | None = None
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT id FROM notes_docs WHERE id=? OR slug=?",
                    (target, target),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return False
                resolved_id = str(row["id"])
                vblob = seal_vector_blob(self.vault, f"owner:note_vec:{resolved_id}", raw_vec)
                cur = conn.execute(
                    "UPDATE notes_docs SET vector_blob=?, vector_kind='semantic' WHERE id=?",
                    (vblob, resolved_id),
                )
                ok = int(cur.rowcount or 0) > 0
                if ok:
                    _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if ok and resolved_id is not None:
            self._on_mutation("notes", resolved_id)
        return ok

    # ------------------------------------------------------------------
    # Layer 2: Bi-temporal Semantic Facts + 1-Hop Entity Graph
    # ------------------------------------------------------------------

    def record_fact(
        self,
        *,
        source: str,
        topic: str,
        text: str,
        category: str = "event",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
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

        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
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

                for ent_label in clean_entities:
                    enorm = self.vault.digest("owner-memory-entity", ent_label.lower().strip())
                    esealed = self.vault.seal(f"owner-memory:ent:{eid}:{enorm}", ent_label)
                    conn.execute(
                        "INSERT OR REPLACE INTO fact_entities(fact_id, entity_norm, entity_label) "
                        "VALUES (?,?,?)",
                        (eid, enorm, esealed),
                    )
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
                _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self._on_mutation("facts", eid)
        return {
            "id": eid,
            "superseded_ids": superseded_ids,
            "created": created,
            "heat": eff_heat,
            "vector_kind": vkind,
        }

    def _decode_fact_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        ts: float,
    ) -> tuple[dict[str, Any], bytes | None]:
        fid = str(row["id"])
        data = self.vault.open(f"owner-memory:e:{fid}", row["payload_blob"])
        raw_vec = try_open_vector_blob(self.vault, f"owner-memory:v:{fid}", row["vector_blob"])
        ev_rows = conn.execute(
            "SELECT event_id FROM fact_evidence WHERE fact_id=?", (fid,)
        ).fetchall()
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
            "vector_kind": "semantic" if is_semantic_blob(raw_vec) else "legacy_hash",
            "heat": int(row["heat"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "valid_from": v_from,
            "valid_until": v_until,
            "superseded_by": sup,
            "is_active": is_active,
            "evidence_event_ids": [str(r["event_id"]) for r in ev_rows],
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
            items: list[dict[str, Any]] = []
            for r in rows:
                fact, _ = self._decode_fact_row(conn, r, ts=ts)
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

    def update_fact_vector(self, fact_id: str, raw_vec: bytes) -> bool:
        if not is_semantic_blob(raw_vec):
            return False
        self._ensure_initialized()
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                vblob = seal_vector_blob(self.vault, f"owner-memory:v:{fact_id}", raw_vec)
                cur = conn.execute(
                    "UPDATE semantic_facts SET vector_blob=?, vector_kind='semantic' WHERE id=?",
                    (vblob, fact_id),
                )
                conn.execute("COMMIT")
                ok = int(cur.rowcount or 0) > 0
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if ok:
            self._on_mutation("facts", fact_id)
        return ok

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
                item, vec = self._decode_fact_row(conn, fr, ts=now)
                facts[item["id"]] = (item, vec, frozenset(fact_ents.get(item["id"], ())))
            return (
                facts,
                {k: frozenset(v) for k, v in norm_to_facts.items()},
                {k: tuple(v) for k, v in links_by_node.items()},
            )
        finally:
            conn.close()
