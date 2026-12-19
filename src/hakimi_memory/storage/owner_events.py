"""Layer 0 immutable events, amendments, and Layer 2 episodes operations for OwnerStore."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from ..auth import ApiError, clean_text, contains_secret
from ..config import source_badge_for
from ..entities import OWNER_LABEL
from ..vault import Vault, hash_vector_192, is_semantic_blob, seal_vector_blob, try_open_vector_blob


def _parse_ts(raw: float | int | str | None, fallback: float) -> float:
    if raw is None:
        return fallback
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return fallback
    try:
        return float(s)
    except ValueError:
        pass
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _bump_cursor(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()
    cur = int(row["value"]) + 1 if row else 1
    conn.execute(
        "INSERT INTO meta_state(key, value) VALUES ('cursor', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(cur),),
    )
    return cur


def _format_verbatim(user_text: str, assistant_text: str) -> str:
    return f'{OWNER_LABEL}: "{user_text}"\n哈基米: "{assistant_text}"'


def infer_tag(user_text: str, assistant_text: str) -> str:
    sample = f"{user_text}\n{assistant_text}".lower()
    for kw, tag in (
        ("stronghold", "stronghold-solver"),
        ("卫戍协议", "卫戍协议"),
        ("hakimi-memory", "hakimi-memory"),
        ("hakimi-surf", "hakimi-surf"),
        ("minecraft", "minecraft"),
        ("sefa", "novel-sefa"),
        ("塞法", "novel-sefa"),
        ("论文", "thesis"),
        ("hermes", "hermes"),
        ("headscale", "network"),
        ("bilibili", "bilibili"),
    ):
        if kw in sample:
            return tag
    return "dialogue"


class OwnerEventsMixin:
    """Layer 0 immutable event ledger + amendments + Layer 2 episodes on owner.sqlite3."""

    vault: Vault

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection: ...
    def _ensure_initialized(self) -> None: ...
    def _tz(self) -> Any: ...
    def _now(self) -> float: ...
    def _on_mutation(self, layer: str, item_id: str) -> None: ...

    def _decode_event_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        include_amendments: bool = True,
    ) -> dict[str, Any]:
        eid = str(row["id"])
        data = self.vault.open(f"owner:event:{eid}", row["payload_blob"])
        ts_utc = float(row["timestamp_utc"])
        dt_local = datetime.fromtimestamp(ts_utc, self._tz())
        dt_utc = datetime.fromtimestamp(ts_utc, UTC)
        amendments: list[dict[str, Any]] = []
        if include_amendments:
            arows = conn.execute(
                "SELECT id, kind, author, content_blob, created_at FROM event_amendments "
                "WHERE event_id=? ORDER BY created_at ASC",
                (eid,),
            ).fetchall()
            for ar in arows:
                content = self.vault.open(f"owner:amendment:{ar['id']}", ar["content_blob"])
                amendments.append(
                    {
                        "id": str(ar["id"]),
                        "event_id": eid,
                        "kind": str(ar["kind"]),
                        "author": str(ar["author"]),
                        "content": str(content),
                        "created_at": float(ar["created_at"]),
                    }
                )
        return {
            "id": eid,
            "seq": int(row["seq"]),
            "dedupe_key": str(row["dedupe_key"]),
            "source_client": str(row["source_client"]),
            "source_badge": source_badge_for(str(row["source_client"])),
            "conversation_id": str(row["conversation_id"]),
            "timestamp_utc": dt_utc.isoformat().replace("+00:00", "Z"),
            "timestamp_epoch": ts_utc,
            "timestamp": str(data.get("timestamp") or dt_local.strftime("%Y-%m-%d %H:%M:%S")),
            "local_date": str(row["local_date"]),
            "tag": str(data.get("tag") or "dialogue"),
            "dialogue": dict(data.get("dialogue") or {"user": "", "assistant": ""}),
            "verbatim": str(data.get("verbatim") or ""),
            "verbatim_sha256": str(row["verbatim_sha256"]),
            "metadata": dict(data.get("metadata") or {}),
            "archive_state": str(row["archive_state"]),
            "batch_id": row["batch_id"],
            "vector_kind": str(row["vector_kind"]),
            "amendments": amendments,
        }

    def ingest_event(
        self, *, user_text: str, assistant_text: str, **options: Any
    ) -> dict[str, Any]:
        return self.ingest_events(
            [{"user_text": user_text, "assistant_text": assistant_text, **options}]
        )[0]

    def _prepare_event(
        self,
        *,
        user_text: str,
        assistant_text: str,
        source_client: str = "antigravity_mac",
        conversation_id: str = "",
        dedupe_key: str | None = None,
        event_id: str | None = None,
        timestamp_utc: float | int | str | None = None,
        local_date: str | None = None,
        local_timestamp_str: str | None = None,
        tag: str | None = None,
        verbatim: str | None = None,
        metadata: dict[str, Any] | None = None,
        archive_state: str = "active",
        batch_id: str | None = None,
        embedding: bytes | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        try:
            ts_epoch = _parse_ts(timestamp_utc, now)
            dt_local = datetime.fromtimestamp(ts_epoch, self._tz())
        except (ValueError, OverflowError, OSError) as exc:
            raise ApiError(422, "validation_error", "Invalid event timestamp.") from exc
        eff_date = (local_date or dt_local.strftime("%Y-%m-%d")).strip()
        eff_ts_str = (local_timestamp_str or dt_local.strftime("%Y-%m-%d %H:%M:%S")).strip()
        eff_tag = (tag or "").strip() or infer_tag(user_text, assistant_text)
        eff_verbatim = (
            verbatim if verbatim is not None else _format_verbatim(user_text, assistant_text)
        )
        verbatim_sha = hashlib.sha256(eff_verbatim.encode("utf-8")).hexdigest()

        raw_dk = (dedupe_key or "").strip()
        if not raw_dk:
            raw_dk = hashlib.sha256(
                f"{source_client}:{conversation_id}:{ts_epoch}:{uuid.uuid4().hex}".encode()
            ).hexdigest()
        eff_id = (
            event_id or ""
        ).strip() or f"mem_{hashlib.sha256(raw_dk.encode('utf-8')).hexdigest()[:32]}"

        if is_semantic_blob(embedding):
            raw_vec = bytes(embedding)  # type: ignore[arg-type]
            vkind = "semantic"
        else:
            raw_vec = hash_vector_192(f"{eff_tag} {user_text[:1200]} {assistant_text[:1200]}")
            vkind = "legacy_hash"

        payload = {
            "dialogue": {"user": user_text, "assistant": assistant_text},
            "verbatim": eff_verbatim,
            "tag": eff_tag,
            "timestamp": eff_ts_str,
            "metadata": dict(metadata or {}),
        }

        return {
            "id": eff_id,
            "dedupe_key": raw_dk,
            "source_client": source_client,
            "conversation_id": conversation_id,
            "timestamp_utc": ts_epoch,
            "local_date": eff_date,
            "tag_digest": self.vault.digest("owner:event_tag", eff_tag.lower()),
            "payload_blob": self.vault.seal(f"owner:event:{eff_id}", payload),
            "verbatim_sha256": verbatim_sha,
            "archive_state": archive_state,
            "batch_id": batch_id,
            "vector_blob": seal_vector_blob(self.vault, f"owner:event_vec:{eff_id}", raw_vec),
            "vector_kind": vkind,
            "created_at": now,
        }

    def ingest_events(self, events: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate the whole batch, then append and advance the cursor atomically."""
        self._ensure_initialized()
        rows = [self._prepare_event(**event) for event in events]
        results = []
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for row in rows:
                    existing = conn.execute(
                        "SELECT id, archive_state FROM events WHERE dedupe_key=? OR id=?",
                        (row["dedupe_key"], row["id"]),
                    ).fetchone()
                    if existing is None:
                        row["seq"] = _bump_cursor(conn)
                        conn.execute(
                            "INSERT INTO events("
                            "id, seq, dedupe_key, source_client, conversation_id, timestamp_utc, "
                            "local_date, tag_digest, payload_blob, verbatim_sha256, archive_state, "
                            "batch_id, vector_blob, vector_kind, created_at"
                            ") VALUES (:id, :seq, :dedupe_key, :source_client, :conversation_id, "
                            ":timestamp_utc, :local_date, :tag_digest, :payload_blob, "
                            ":verbatim_sha256, :archive_state, :batch_id, :vector_blob, "
                            ":vector_kind, :created_at)",
                            row,
                        )
                    stored = row if existing is None else existing
                    results.append(
                        {
                            "recorded": existing is None,
                            "duplicate": existing is not None,
                            "id": stored["id"],
                            "dedupe_key": row["dedupe_key"],
                            "archive_state": stored["archive_state"],
                        }
                    )
                active_count = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE archive_state='active'"
                ).fetchone()[0]
                cursor = int(
                    conn.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()[0]
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()
        for result in results:
            result.update(active_event_count=active_count, cursor=cursor)
            if result["recorded"]:
                self._on_mutation("events", result["id"])
        return results

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None:
                return None
            return self._decode_event_row(conn, row, include_amendments=True)
        finally:
            conn.close()

    def list_events(
        self,
        *,
        archive_state: str = "active",
        source_client: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 50,
        offset: int = 0,
        order: str = "desc",
        include_amendments: bool = True,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        clauses: list[str] = []
        params: list[Any] = []
        if archive_state and archive_state != "all":
            clauses.append("archive_state=?")
            params.append(archive_state)
        if source_client:
            clauses.append("source_client=?")
            params.append(source_client)
        if since is not None:
            clauses.append("timestamp_utc>=?")
            params.append(float(since))
        if until is not None:
            clauses.append("timestamp_utc<=?")
            params.append(float(until))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        direction = "ASC" if order.lower() == "asc" else "DESC"
        bounded = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        conn = self._connect(readonly=True)
        try:
            total = int(conn.execute(f"SELECT COUNT(*) FROM events {where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM events {where} "
                f"ORDER BY timestamp_utc {direction}, seq {direction} LIMIT ? OFFSET ?",
                (*params, bounded, off),
            ).fetchall()
            cursor = int(
                conn.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()["value"]
            )
            items = [
                self._decode_event_row(conn, r, include_amendments=include_amendments) for r in rows
            ]
        finally:
            conn.close()
        return {"items": items, "total": total, "cursor": cursor}

    def add_amendment(
        self,
        event_id: str,
        *,
        kind: str = "note",
        content: str,
        author: str = "",
    ) -> dict[str, Any]:
        self._ensure_initialized()
        if kind not in {"note", "correction", "tag_override", "retraction_note"}:
            raise ApiError(422, "validation_error", "Invalid amendment kind.")
        if not content.strip():
            raise ApiError(422, "validation_error", "Amendment content cannot be empty.")
        now = self._now()
        amd_id = f"amd_{uuid.uuid4().hex[:20]}"
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                exists = conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone()
                if exists is None:
                    raise ApiError(404, "event_not_found", f"Event '{event_id}' not found.")
                blob = self.vault.seal(f"owner:amendment:{amd_id}", content.strip())
                conn.execute(
                    "INSERT INTO event_amendments("
                    "id, event_id, kind, author, content_blob, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (amd_id, event_id, kind, author.strip()[:64], blob, now),
                )
                _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self._on_mutation("events", event_id)
        return {
            "id": amd_id,
            "event_id": event_id,
            "kind": kind,
            "content": content.strip(),
            "author": author.strip()[:64],
            "created_at": now,
        }

    def client_activity(self) -> dict[str, dict[str, Any]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT e.source_client, e.id, e.timestamp_utc, e.payload_blob "
                "FROM events e "
                "JOIN (SELECT source_client, MAX(timestamp_utc) AS max_ts "
                "FROM events GROUP BY source_client) m "
                "ON e.source_client = m.source_client AND e.timestamp_utc = m.max_ts "
                "ORDER BY e.seq DESC"
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                client = str(r["source_client"])
                if client in out:
                    continue
                ts = float(r["timestamp_utc"])
                tag = "dialogue"
                try:
                    data = self.vault.open(f"owner:event:{r['id']}", r["payload_blob"])
                    tag = str(data.get("tag") or "dialogue")
                except Exception:
                    pass
                out[client] = {
                    "latest_timestamp": ts,
                    "latest_iso": datetime.fromtimestamp(ts, self._tz()).isoformat(),
                    "latest_tag": tag,
                }
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Layer 2: Episodes (40->20 Archive Batches)
    # ------------------------------------------------------------------

    def _decode_episode_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        include_events: bool = False,
    ) -> dict[str, Any]:
        ep_id = str(row["id"])
        data = self.vault.open(f"owner:episode:{ep_id}", row["payload_blob"])
        ev_rows = conn.execute(
            "SELECT event_id FROM episode_evidence WHERE episode_id=? ORDER BY event_id",
            (ep_id,),
        ).fetchall()
        ev_ids = [str(r["event_id"]) for r in ev_rows]
        res: dict[str, Any] = {
            "id": ep_id,
            "batch_id": str(row["batch_id"]),
            "period": str(row["period"]),
            "month": str(row["month"]),
            "start_ts": float(row["start_ts"]),
            "end_ts": float(row["end_ts"]),
            "tags": list(data.get("tags") or []),
            "overview": str(data.get("overview") or ""),
            "bullets": list(data.get("bullets") or []),
            "structured_bullets": list(data.get("structured_bullets") or []),
            "overview_evidence_ids": list(data.get("overview_evidence_ids") or []),
            "mode": str(data.get("mode") or "llm"),
            "model_meta": dict(data.get("model_meta") or {}),
            "vector_kind": str(row["vector_kind"]),
            "created_at": float(row["created_at"]),
            "evidence_event_ids": ev_ids,
        }
        if include_events and ev_ids:
            placeholders = ",".join("?" for _ in ev_ids)
            raw_rows = conn.execute(
                f"SELECT * FROM events WHERE id IN ({placeholders}) "
                "ORDER BY timestamp_utc ASC, seq ASC",
                ev_ids,
            ).fetchall()
            res["evidence_events"] = [self._decode_event_row(conn, r) for r in raw_rows]
        return res

    def save_episode(
        self,
        *,
        episode_id: str,
        batch_id: str,
        period: str,
        month: str,
        start_ts: float,
        end_ts: float,
        overview: str,
        bullets: Sequence[str],
        structured_bullets: Sequence[dict[str, Any]] = (),
        tags: Sequence[str] = (),
        evidence_event_ids: Sequence[str] = (),
        overview_evidence_ids: Sequence[str] = (),
        mode: str = "llm",
        model_meta: dict[str, Any] | None = None,
        snapshot_hash: str = "",
        mark_events_archived: bool = True,
        require_active: bool = False,
        require_uncovered: bool = False,
        queue_extraction: bool = False,
        embedding: bytes | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Persist an archive episode and optionally transition its backing events to 'archived'."""
        self._ensure_initialized()
        now = float(self._now() if created_at is None else created_at)
        doc_text = f"{period} {' '.join(tags)} {overview} {' '.join(bullets)}"
        if is_semantic_blob(embedding):
            raw_vec = bytes(embedding)  # type: ignore[arg-type]
            vkind = "semantic"
        else:
            raw_vec = hash_vector_192(doc_text)
            vkind = "legacy_hash"

        payload = {
            "overview": overview,
            "bullets": list(bullets),
            "structured_bullets": list(structured_bullets),
            "tags": list(tags),
            "overview_evidence_ids": list(overview_evidence_ids),
            "mode": mode,
            "model_meta": dict(model_meta or {}),
            "snapshot_hash": snapshot_hash,
        }
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT id FROM episodes WHERE id=? OR batch_id=?",
                    (episode_id, batch_id),
                ).fetchone()
                if existing is not None:
                    ep = self._decode_episode_row(
                        conn,
                        conn.execute(
                            "SELECT * FROM episodes WHERE id=?", (existing["id"],)
                        ).fetchone(),
                    )
                    conn.execute("COMMIT")
                    return {"created": False, "episode": ep}

                if require_active:
                    # The model ran outside the transaction. A concurrent manual or
                    # automatic pass may already have taken part of the selected segment.
                    active = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE archive_state='active' "
                        f"AND id IN ({','.join('?' for _ in evidence_event_ids)})",
                        tuple(evidence_event_ids),
                    ).fetchone()[0]
                    if active != len(evidence_event_ids):
                        conn.execute("ROLLBACK")
                        return {"created": False, "episode": None}
                if require_uncovered and any(
                    not conn.execute(
                        "SELECT 1 FROM events e WHERE e.id=? AND e.archive_state='archived' "
                        "AND e.batch_id GLOB 'raw_*' AND NOT EXISTS "
                        "(SELECT 1 FROM episode_evidence x WHERE x.event_id=e.id)",
                        (eid,),
                    ).fetchone()
                    for eid in evidence_event_ids
                ):
                    conn.execute("ROLLBACK")
                    return {"created": False, "episode": None}
                if queue_extraction:
                    # One serialized extraction at a time. Never infer unfinished jobs
                    # from historical episodes that happen to have emitted no facts.
                    pending = self.vault.seal(
                        "owner:pending-extraction", {"episode_id": episode_id, "facts": None}
                    )
                    if not conn.execute(
                        "INSERT OR IGNORE INTO meta_state(key,value) "
                        "VALUES ('pending_episode_extraction', ?)",
                        (pending.decode("ascii"),),
                    ).rowcount:
                        conn.execute("ROLLBACK")
                        return {"created": False, "episode": None}

                blob = self.vault.seal(f"owner:episode:{episode_id}", payload)
                vblob = seal_vector_blob(self.vault, f"owner:episode_vec:{episode_id}", raw_vec)
                conn.execute(
                    "INSERT INTO episodes("
                    "id, batch_id, period, month, start_ts, end_ts, payload_blob, "
                    "vector_blob, vector_kind, created_at"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        episode_id,
                        batch_id,
                        period,
                        month,
                        start_ts,
                        end_ts,
                        blob,
                        vblob,
                        vkind,
                        now,
                    ),
                )
                for ev_id in dict.fromkeys(evidence_event_ids):
                    conn.execute(
                        "INSERT OR IGNORE INTO episode_evidence(episode_id, event_id) VALUES (?,?)",
                        (episode_id, str(ev_id)),
                    )
                if mark_events_archived and evidence_event_ids:
                    conn.executemany(
                        "UPDATE events SET archive_state='archived', batch_id=? "
                        "WHERE id=? AND archive_state!='archived'",
                        [(batch_id, str(ev_id)) for ev_id in evidence_event_ids],
                    )
                _bump_cursor(conn)
                row = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
                ep = self._decode_episode_row(conn, row)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        self._on_mutation("episodes", episode_id)
        return {"created": True, "episode": ep}

    def pending_extraction(self) -> dict[str, Any] | None:
        self._ensure_initialized()
        with closing(self._connect(readonly=True)) as db:
            row = db.execute(
                "SELECT value FROM meta_state WHERE key='pending_episode_extraction'"
            ).fetchone()
            if not row:
                return None
            return self.vault.open("owner:pending-extraction", row[0].encode("ascii"))

    def checkpoint_extraction(self, episode_id: str, facts: list | None) -> None:
        """Save the exact proposals until processing completes, or clear on completion."""
        self._ensure_initialized()
        with self._lock, closing(self._connect()) as db, db:  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT value FROM meta_state WHERE key='pending_episode_extraction'"
            ).fetchone()
            if (
                not row
                or self.vault.open("owner:pending-extraction", row[0].encode("ascii"))["episode_id"]
                != episode_id
            ):
                raise ValueError("extraction_checkpoint_changed")
            if facts is None:
                db.execute("DELETE FROM meta_state WHERE key='pending_episode_extraction'")
            else:
                blob = self.vault.seal(
                    "owner:pending-extraction", {"episode_id": episode_id, "facts": facts}
                )
                db.execute(
                    "UPDATE meta_state SET value=? WHERE key='pending_episode_extraction'",
                    (blob.decode("ascii"),),
                )

    def get_episode(
        self, episode_id: str, *, include_events: bool = False
    ) -> dict[str, Any] | None:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT * FROM episodes WHERE id=? OR batch_id=?", (episode_id, episode_id)
            ).fetchone()
            if row is None:
                return None
            return self._decode_episode_row(conn, row, include_events=include_events)
        finally:
            conn.close()

    def list_episodes(
        self,
        *,
        month: str | None = None,
        tag: str | None = None,
        since_ts: float | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        clauses: list[str] = []
        params: list[Any] = []
        if month:
            clauses.append("month=?")
            params.append(month)
        if since_ts is not None:
            clauses.append("end_ts>=?")
            params.append(float(since_ts))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                f"SELECT * FROM episodes {where} ORDER BY end_ts DESC, created_at DESC",
                params,
            ).fetchall()
            decoded = [self._decode_episode_row(conn, r) for r in rows]
        finally:
            conn.close()
        if tag:
            needle = tag.lstrip("#").casefold()
            decoded = [ep for ep in decoded if any(needle in t.casefold() for t in ep["tags"])]
        total = len(decoded)
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        return {"items": decoded[off : off + bounded], "total": total}

    def load_all_event_vectors(self) -> list[tuple[dict[str, Any], bytes | None]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM events ORDER BY seq DESC").fetchall()
            out: list[tuple[dict[str, Any], bytes | None]] = []
            for r in rows:
                ev = self._decode_event_row(conn, r, include_amendments=False)
                vec = try_open_vector_blob(
                    self.vault, f"owner:event_vec:{ev['id']}", r["vector_blob"]
                )
                out.append((ev, vec))
            return out
        finally:
            conn.close()

    def load_all_episode_vectors(self) -> list[tuple[dict[str, Any], bytes | None]]:
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM episodes ORDER BY end_ts DESC").fetchall()
            out: list[tuple[dict[str, Any], bytes | None]] = []
            for r in rows:
                ep = self._decode_episode_row(conn, r, include_events=False)
                vec = try_open_vector_blob(
                    self.vault, f"owner:episode_vec:{ep['id']}", r["vector_blob"]
                )
                out.append((ep, vec))
            return out
        finally:
            conn.close()

    def _read_conversation_title_row(
        self, conn: sqlite3.Connection, conversation_key: str
    ) -> str | None:
        row = conn.execute(
            "SELECT payload_blob FROM conversation_titles WHERE conversation_key=?",
            (conversation_key,),
        ).fetchone()
        if row is None:
            return None
        try:
            data = self.vault.open(
                f"owner:conversation_title:{conversation_key}", row["payload_blob"]
            )
        except Exception:
            return None
        if isinstance(data, dict):
            title = clean_text(str(data.get("title") or ""))[:36]
            return title or None
        return None

    def set_conversation_title(
        self,
        conversation_key: str,
        title: str,
        *,
        source: str = "llm",
        overwrite: bool = True,
        now: float | None = None,
        _transaction: sqlite3.Connection | None = None,
    ) -> str | None:
        """Persist an encrypted whole-conversation title keyed by 24-hex Conversation.id."""
        ckey = str(conversation_key or "").strip()[:64]
        raw_clean = clean_text(str(title or ""))
        if not ckey or len(raw_clean) < 2:
            return None
        if contains_secret(raw_clean, self.s.configured_secrets()):
            return None
        cleaned = raw_clean[:36].strip()
        if len(cleaned) < 2:
            return None
        ts = float(self._now() if now is None else now)
        src = str(source or "llm").strip()[:24] or "llm"
        blob = self.vault.seal(
            f"owner:conversation_title:{ckey}",
            {"title": cleaned, "source": src},
        )
        if overwrite:
            sql = (
                "INSERT INTO conversation_titles(conversation_key, payload_blob, updated_at) "
                "VALUES (?,?,?) "
                "ON CONFLICT(conversation_key) DO UPDATE SET "
                "payload_blob=excluded.payload_blob, updated_at=excluded.updated_at"
            )
        else:
            sql = (
                "INSERT INTO conversation_titles(conversation_key, payload_blob, updated_at) "
                "VALUES (?,?,?) "
                "ON CONFLICT(conversation_key) DO NOTHING"
            )
        if _transaction is not None:
            cur = _transaction.execute(sql, (ckey, blob, ts))
            if not overwrite and cur.rowcount == 0:
                return self._read_conversation_title_row(_transaction, ckey)
            return cleaned
        self._ensure_initialized()
        mutated = False
        result_title: str | None = cleaned
        with self._lock:  # type: ignore[attr-defined]
            conn = self._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(sql, (ckey, blob, ts))
                if not overwrite and cur.rowcount == 0:
                    result_title = self._read_conversation_title_row(conn, ckey)
                else:
                    _bump_cursor(conn)
                    mutated = True
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if mutated:
            self._on_mutation("conversation_titles", ckey)
        return result_title

    def list_conversation_titles(self) -> dict[str, str]:
        """Read all encrypted conversation titles without mutating the SQLite file."""
        self._ensure_initialized()
        conn = self._connect(readonly=True)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_titles'"
            ).fetchone()
            if exists is None:
                return {}
            rows = conn.execute(
                "SELECT conversation_key, payload_blob FROM conversation_titles"
            ).fetchall()
            out: dict[str, str] = {}
            for r in rows:
                ckey = str(r["conversation_key"] or "").strip()
                if not ckey:
                    continue
                try:
                    data = self.vault.open(f"owner:conversation_title:{ckey}", r["payload_blob"])
                except Exception:
                    continue
                if isinstance(data, dict):
                    t = clean_text(str(data.get("title") or ""))[:36]
                    if t:
                        out[ckey] = t
            return out
        finally:
            conn.close()
