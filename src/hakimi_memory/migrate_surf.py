"""Lossless READ-ONLY importer for DX4600 hakimi-surf SQLite databases (Zone 2, Zone 0, Zone 1)."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .storage.owner_store import OwnerStore
from .storage.session_store import SessionStoreManager
from .storage.world_store import WorldStore
from .vault import (
    Vault,
    hash_vector_192,
    is_semantic_blob,
    seal_vector_blob,
    try_open_vector_blob,
)


@dataclass
class SessionManifest:
    profiles: set[tuple[str, str]]
    chronicles: dict[str, bytes | None]
    slices: set[str]


@dataclass
class SurfManifest:
    """Keep source identities and vector digests in memory, outside the public report."""

    facts: dict[str, bytes | None] = field(default_factory=dict)
    sessions: dict[str, SessionManifest] = field(default_factory=dict)
    unreadable_semantic: int = 0


def _semantic_digest(raw: bytes | None) -> bytes | None:
    # Include the E1 header (encoding and dimension) as well as the vector values.
    return hashlib.sha256(raw).digest() if raw and is_semantic_blob(raw) else None


def verify_surf_manifest(
    manifest: SurfManifest, owner_store: OwnerStore, session_store: SessionStoreManager
) -> dict[str, int]:
    """Read back the exact source IDs, under the target key and per-record contexts."""
    facts = owner_vectors = sessions = session_vectors = 0
    with closing(owner_store._connect(readonly=True)) as conn:
        for fid, expected in manifest.facts.items():
            row = conn.execute(
                "SELECT vector_blob, vector_kind FROM semantic_facts WHERE id=?", (fid,)
            ).fetchone()
            if row is None:
                continue
            facts += 1
            if expected is not None and row["vector_kind"] == "semantic":
                raw = try_open_vector_blob(
                    owner_store.vault, f"owner-memory:v:{fid}", row["vector_blob"]
                )
                owner_vectors += int(_semantic_digest(raw) == expected)

    for scope, source in manifest.sessions.items():
        opened = session_store._open_or_init(scope, create=False, readonly=True)
        if opened is None:
            continue
        conn, _, shash = opened
        with closing(conn):
            if not conn.execute("SELECT 1 FROM session_meta WHERE singleton=1").fetchone():
                continue
            profiles = {
                (str(r[0]), str(r[1]))
                for r in conn.execute("SELECT member_id, slot FROM member_profiles")
            }
            slices = {str(r[0]) for r in conn.execute("SELECT id FROM cold_history_slices")}
            chronicles = set()
            for cid, token in conn.execute("SELECT id, vector FROM chronicle_events"):
                chronicles.add(str(cid))
                expected = source.chronicles.get(str(cid))
                if expected is not None:
                    raw = try_open_vector_blob(
                        session_store.vault, session_store._ctx(shash, f"v:{cid}"), token
                    )
                    session_vectors += int(_semantic_digest(raw) == expected)
            if (
                source.profiles <= profiles
                and source.slices <= slices
                and source.chronicles.keys() <= chronicles
            ):
                sessions += 1

    return {
        "facts": facts,
        "sessions": sessions,
        "owner_vectors": owner_vectors,
        "session_vectors": session_vectors,
    }


def _open_ro(path: Path) -> sqlite3.Connection:
    uri = f"{path.absolute().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        conn.close()
        conn = sqlite3.connect(f"{uri}&immutable=1", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def import_surf_owner_memory(
    src_db: Path,
    *,
    src_vault: Vault,
    owner_store: OwnerStore,
    manifest: SurfManifest | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import owner_memory.sqlite3 preserving IDs, bi-temporal state, graph, and E1 vectors."""
    if not src_db.is_file():
        return {
            "present": False,
            "entries": 0,
            "semantic_vectors_preserved": 0,
            "entities": 0,
            "links": 0,
        }
    conn = _open_ro(src_db)
    try:
        if not _table_exists(conn, "owner_memory_entries"):
            return {
                "present": True,
                "entries": 0,
                "semantic_vectors_preserved": 0,
                "entities": 0,
                "links": 0,
            }
        rows = conn.execute("SELECT * FROM owner_memory_entries ORDER BY created_at ASC").fetchall()
        ent_rows = (
            conn.execute("SELECT * FROM owner_memory_entities").fetchall()
            if _table_exists(conn, "owner_memory_entities")
            else []
        )
        link_rows = (
            conn.execute("SELECT * FROM owner_memory_links").fetchall()
            if _table_exists(conn, "owner_memory_links")
            else []
        )

        links_by_src: dict[str, list[dict[str, Any]]] = {}
        for lr in link_rows:
            links_by_src.setdefault(str(lr["src_id"]), []).append(
                {
                    "dst_id": str(lr["dst_id"]),
                    "relation": str(lr["relation"]),
                    "weight": float(lr["weight"]),
                }
            )

        imported = 0
        sem_preserved = 0
        for row in rows:
            eid = str(row["id"])
            data = src_vault.open(f"owner-memory:e:{eid}", row["payload_blob"])
            raw_vec = try_open_vector_blob(src_vault, f"owner-memory:v:{eid}", row["vector_blob"])
            is_sem = is_semantic_blob(raw_vec)
            if manifest is not None:
                manifest.facts[eid] = _semantic_digest(raw_vec)
                if not is_sem and "vector_kind" in row.keys() and row["vector_kind"] == "semantic":
                    manifest.unreadable_semantic += 1
            if is_sem:
                sem_preserved += 1
            if not dry_run:
                owner_store.record_fact(
                    fact_id=eid,
                    source=str(row["source"]),
                    topic=str(data.get("topic") or "migrated"),
                    text=str(data.get("text") or ""),
                    category=str(row["category"]),
                    tags=list(data.get("tags") or []),
                    entities=list(data.get("entities") or []),
                    links=links_by_src.get(eid, []),
                    dedupe_key_digest_override=row["dedupe_key"],
                    valid_from=float(row["valid_from"]),
                    valid_until=float(row["valid_until"])
                    if row["valid_until"] is not None
                    else None,
                    embedding=raw_vec if is_sem else None,
                    now=float(row["updated_at"]),
                    heat_override=int(row["heat"]),
                    created_at_override=float(row["created_at"]),
                    superseded_by_override=(
                        str(row["superseded_by"]) if row["superseded_by"] is not None else None
                    ),
                )
            imported += 1

        return {
            "present": True,
            "entries": imported,
            "semantic_vectors_preserved": sem_preserved,
            "entities": len(ent_rows),
            "links": len(link_rows),
        }
    finally:
        conn.close()


def import_surf_main_db(
    src_db: Path,
    *,
    src_vault: Vault,
    owner_store: OwnerStore,
    world_store: WorldStore,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import hakimi.sqlite3 splitting public -> Zone 0 and owner_private/is_owner=1 -> Zone 2."""
    stats = {
        "present": False,
        "ledger_public": 0,
        "ledger_owner_private": 0,
        "public_session_epochs": 0,
        "public_interactions": 0,
        "pending_shares_group": 0,
        "pending_shares_owner": 0,
        "skipped": [],
        "engagement_group": 0,
        "engagement_owner": 0,
    }
    if not src_db.is_file():
        return stats
    stats["present"] = True
    conn = _open_ro(src_db)
    try:
        if _table_exists(conn, "event_ledger"):
            for r in conn.execute("SELECT * FROM event_ledger ORDER BY created_at ASC").fetchall():
                vis = str(r["visibility"])
                if str(r["status"]) != "pending":
                    continue
                body = src_vault.open(f"event-ledger:{r['id']}", r["body_blob"])
                if not isinstance(body, dict) or vis not in {"public", "owner_private"}:
                    stats["skipped"].append("event_ledger:invalid_record")
                    continue
                ttl = max(
                    300.0, float(r["expires_at"]) - max(float(r["created_at"]), float(r["due_at"]))
                )
                if vis == "owner_private":
                    stats["ledger_owner_private"] += 1
                    if not dry_run:
                        owner_store.post_owner_ledger(
                            source_module=str(r["source_module"]),
                            target_module=str(r["target_module"]),
                            event_type=str(r["event_type"]),
                            summary=str(body.get("summary") or ""),
                            payload=body.get("payload")
                            if isinstance(body.get("payload"), dict)
                            else {},
                            dedupe_key=r["dedupe_key"],
                            due_at=float(r["due_at"]),
                            ttl_seconds=ttl,
                            now=float(r["updated_at"]),
                        )
                else:
                    stats["ledger_public"] += 1
                    if not dry_run:
                        world_store.post_ledger(
                            source_module=str(r["source_module"]),
                            target_module=str(r["target_module"]),
                            event_type=str(r["event_type"]),
                            summary=str(body.get("summary") or ""),
                            payload=body.get("payload")
                            if isinstance(body.get("payload"), dict)
                            else {},
                            dedupe_key=r["dedupe_key"],
                            due_at=float(r["due_at"]),
                            ttl_seconds=ttl,
                            now=float(r["updated_at"]),
                        )

        epochs: dict[str, int] = {}
        if _table_exists(conn, "public_session_epochs"):
            for r in conn.execute("SELECT scope, epoch FROM public_session_epochs").fetchall():
                sc = str(r["scope"])
                ep = int(r["epoch"])
                epochs[sc] = ep
                stats["public_session_epochs"] += 1
                if not dry_run:
                    world_store.set_public_session_epoch(sc, ep)

        if _table_exists(conn, "public_interactions"):
            for r in conn.execute(
                "SELECT * FROM public_interactions ORDER BY created ASC"
            ).fetchall():
                try:
                    data = src_vault.open(f"public-interaction:{r['id']}", r["payload"])
                except Exception:
                    stats["skipped"].append("public_interactions:decrypt_failed")
                    continue
                scope = str(r["scope"])
                epoch = int(data.get("session_epoch", epochs.get(scope, 0)))
                msg = data.get("message") or {}
                stats["public_interactions"] += 1
                if not dry_run:
                    world_store.record_public_interaction(
                        reply_id=str(r["id"]),
                        scope=scope,
                        expected_epoch=epoch,
                        group_name=str(data.get("group_name") or ""),
                        platform=str(msg.get("platform") or "onebot"),
                        bot_id=str(msg.get("bot_id") or "0"),
                        speakers=list(data.get("speakers") or []),
                        bot_reply=str(data.get("bot_reply") or ""),
                        message=msg if isinstance(msg, dict) else {},
                        created_at=float(r["created"]),
                    )

        owner_share_scopes: set[str] = set()
        if _table_exists(conn, "pending_shares"):
            for r in conn.execute("SELECT * FROM pending_shares WHERE status='pending'").fetchall():
                sid = str(r["id"])
                scope = str(r["target_scope"])
                try:
                    payload = src_vault.open(f"share-resonance:{scope}:{sid}", r["payload_blob"])
                except Exception:
                    stats["skipped"].append("pending_shares:decrypt_failed")
                    continue
                is_owner = bool(r["is_owner"])
                if is_owner:
                    owner_share_scopes.add(scope)
                    stats["pending_shares_owner"] += 1
                    if not dry_run:
                        owner_store.upsert_owner_share(
                            share_id=sid,
                            dedupe_key=r["dedupe_key"],
                            target_scope=scope,
                            score=float(r["score"]),
                            novelty=float(r["novelty"]),
                            expires_at=float(r["expires_at"]),
                            topic_key=str(r["topic_key"]),
                            source_event_id=str(r["source_event_id"]),
                            payload=payload if isinstance(payload, dict) else {},
                            created_at=float(r["created_at"]),
                        )
                else:
                    stats["pending_shares_group"] += 1
                    if not dry_run:
                        world_store.upsert_group_share(
                            share_id=sid,
                            dedupe_key=r["dedupe_key"],
                            target_scope=scope,
                            score=float(r["score"]),
                            novelty=float(r["novelty"]),
                            expires_at=float(r["expires_at"]),
                            topic_key=str(r["topic_key"]),
                            source_event_id=str(r["source_event_id"]),
                            payload=payload if isinstance(payload, dict) else {},
                            created_at=float(r["created_at"]),
                        )

        if _table_exists(conn, "share_engagement"):
            for r in conn.execute("SELECT * FROM share_engagement").fetchall():
                scope = str(r["target_scope"])
                is_owner_scope = (
                    scope.startswith(("owner:", "boundowner:"))
                    or ":private:" in scope
                    or scope in owner_share_scopes
                )
                row_kwargs = {
                    "target_scope": scope,
                    "last_shared_at": float(r["last_shared_at"]),
                    "last_engaged_at": float(r["last_engaged_at"]),
                    "streak": int(r["streak"]),
                    "ignore_streak": int(r["ignore_streak"]),
                    "boost": float(r["boost"]),
                    "updated_at": float(r["updated_at"]),
                }
                if is_owner_scope:
                    stats["engagement_owner"] += 1
                    if not dry_run:
                        owner_store.import_owner_engagement_row(**row_kwargs)
                else:
                    stats["engagement_group"] += 1
                    if not dry_run:
                        world_store.import_group_engagement_row(**row_kwargs)
        return stats
    finally:
        conn.close()


def import_surf_sessions(
    src_sessions_dir: Path,
    *,
    src_vault: Vault,
    session_store: SessionStoreManager,
    manifest: SurfManifest | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import legacy hakimi-surf sessions/{group,private}/*.sqlite3 into canonical Zone 1 DBs."""
    summary = {
        "present": False,
        "sessions_found": 0,
        "sessions_imported": 0,
        "profiles_imported": 0,
        "chronicles_imported": 0,
        "semantic_vectors_preserved": 0,
        "cold_slices_imported": 0,
        "skipped": [],
    }
    if not src_sessions_dir.is_dir():
        return summary
    summary["present"] = True
    db_files = sorted(src_sessions_dir.rglob("*.sqlite3"))
    summary["sessions_found"] = len(db_files)

    for db_path in db_files:
        old_key = db_path.stem
        conn = _open_ro(db_path)
        try:
            if not _table_exists(conn, "session_meta"):
                summary["skipped"].append(f"{db_path.name}:no_session_meta")
                continue
            meta = conn.execute(
                "SELECT identity, enabled FROM session_meta WHERE singleton=1"
            ).fetchone()
            if meta is None:
                summary["skipped"].append(f"{db_path.name}:empty_session_meta")
                continue
            try:
                parts = src_vault.open(old_key, meta["identity"])
            except Exception:
                summary["skipped"].append(f"{db_path.name}:decrypt_failed")
                continue
            if not isinstance(parts, list) or len(parts) != 5:
                summary["skipped"].append(f"{db_path.name}:invalid_session_parts")
                continue
            scope = ":".join(str(p) for p in parts)

            rrow = (
                conn.execute(
                    "SELECT summary, expires, epoch, version FROM rolling_state WHERE singleton=1"
                ).fetchone()
                if _table_exists(conn, "rolling_state")
                else None
            )
            profiles = (
                conn.execute("SELECT * FROM member_profiles").fetchall()
                if _table_exists(conn, "member_profiles")
                else []
            )
            chronicles = (
                conn.execute("SELECT * FROM chronicle_events").fetchall()
                if _table_exists(conn, "chronicle_events")
                else []
            )
            slices = (
                conn.execute("SELECT * FROM cold_history_slices").fetchall()
                if _table_exists(conn, "cold_history_slices")
                else []
            )
            jobs = (
                {
                    str(j["id"]): dict(j)
                    for j in conn.execute("SELECT * FROM memory_slice_jobs").fetchall()
                }
                if _table_exists(conn, "memory_slice_jobs")
                else {}
            )
            covered = (
                [int(r["seq"]) for r in conn.execute("SELECT seq FROM memory_covered").fetchall()]
                if _table_exists(conn, "memory_covered")
                else []
            )
            ctrl = (
                conn.execute(
                    "SELECT ready, mirror_enabled, mirror_payload, last_nightly "
                    "FROM memory_control WHERE singleton=1"
                ).fetchone()
                if _table_exists(conn, "memory_control")
                else None
            )

            sem_in_session = 0
            decoded_profiles = []
            for p in profiles:
                ident = f"p:{p['member_id']}:{p['slot']}"
                pdata = src_vault.open(f"{old_key}:{ident}", p["payload"])
                decoded_profiles.append((p, ident, pdata))

            decoded_chronicles = []
            for c in chronicles:
                cid = str(c["id"])
                cdata = src_vault.open(f"{old_key}:e:{cid}", c["payload"])
                cvec = try_open_vector_blob(src_vault, f"{old_key}:v:{cid}", c["vector"])
                if is_semantic_blob(cvec):
                    sem_in_session += 1
                decoded_chronicles.append((c, cid, cdata, cvec))

            decoded_slices = []
            for sl in slices:
                sid = str(sl["id"])
                sdata = src_vault.open(f"{old_key}:cold:{sid}", sl["payload"])
                decoded_slices.append((sl, sid, sdata))

            summary_plain = (
                src_vault.open(old_key, rrow["summary"])
                if rrow is not None and rrow["summary"] is not None
                else None
            )
            mirror_plain = (
                src_vault.open(f"{old_key}:mirror", ctrl["mirror_payload"])
                if ctrl is not None and ctrl["mirror_payload"] is not None
                else None
            )

            if manifest is not None:
                manifest.sessions[scope] = SessionManifest(
                    profiles={(str(p["member_id"]), str(p["slot"])) for p in profiles},
                    chronicles={
                        cid: _semantic_digest(vec) for _, cid, _, vec in decoded_chronicles
                    },
                    slices={sid for _, sid, _ in decoded_slices},
                )

            if not dry_run:
                clean, shash, _ = session_store.db_path(scope)
                opened = session_store._open_or_init(clean, create=True, readonly=False)
                assert opened is not None
                tconn, _, _ = opened
                try:
                    tconn.execute("BEGIN IMMEDIATE")
                    tconn.execute(
                        "UPDATE session_meta SET enabled=?, migrated=1 WHERE singleton=1",
                        (int(meta["enabled"]),),
                    )
                    if rrow is not None:
                        sealed_sum = (
                            session_store.vault.seal(
                                session_store._ctx(shash, "summary"), summary_plain
                            )
                            if summary_plain is not None
                            else None
                        )
                        tconn.execute(
                            "UPDATE rolling_state SET summary=?, expires=?, epoch=?, version=? "
                            "WHERE singleton=1",
                            (
                                sealed_sum,
                                float(rrow["expires"]),
                                int(rrow["epoch"]),
                                int(rrow["version"]),
                            ),
                        )
                    for p, ident, pdata in decoded_profiles:
                        tconn.execute(
                            "INSERT OR REPLACE INTO member_profiles("
                            "member_id, slot, payload, expires, locked, deleted, updated, source_id"
                            ") VALUES (?,?,?,?,?,?,?,?)",
                            (
                                str(p["member_id"]),
                                str(p["slot"]),
                                session_store.vault.seal(session_store._ctx(shash, ident), pdata),
                                float(p["expires"]),
                                int(p["locked"]),
                                int(p["deleted"]),
                                float(p["updated"]),
                                str(p["source_id"]),
                            ),
                        )
                    chronicles_inserted = 0
                    for c, cid, cdata, cvec in decoded_chronicles:
                        eff_vec = (
                            cvec
                            if cvec is not None
                            else hash_vector_192(
                                f"{cdata.get('text', '')} {' '.join(cdata.get('tags') or [])}"
                            )
                        )
                        tconn.execute(
                            "INSERT OR REPLACE INTO chronicle_events("
                            "id, payload, vector, heat, created, updated, "
                            "locked, deleted, source_id"
                            ") VALUES (?,?,?,?,?,?,?,?,?)",
                            (
                                cid,
                                session_store.vault.seal(
                                    session_store._ctx(shash, f"e:{cid}"), cdata
                                ),
                                seal_vector_blob(
                                    session_store.vault,
                                    session_store._ctx(shash, f"v:{cid}"),
                                    eff_vec,
                                ),
                                int(c["heat"]),
                                float(c["created"]),
                                float(c["updated"]),
                                int(c["locked"]),
                                int(c["deleted"]),
                                str(c["source_id"]),
                            ),
                        )
                        chronicles_inserted += 1
                    for sl, sid, sdata in decoded_slices:
                        tconn.execute(
                            "INSERT OR IGNORE INTO cold_history_slices VALUES (?,?,?,?,?,?,?)",
                            (
                                sid,
                                session_store.vault.seal(
                                    session_store._ctx(shash, f"cold:{sid}"), sdata
                                ),
                                int(sl["epoch"]),
                                int(sl["first_seq"]),
                                int(sl["last_seq"]),
                                str(sl["kind"]),
                                float(sl["created"]),
                            ),
                        )
                        j = jobs.get(sid)
                        if j is not None:
                            tconn.execute(
                                "INSERT OR REPLACE INTO memory_slice_jobs "
                                "VALUES (?,?,?,?,?,?,?,?,?)",
                                (
                                    sid,
                                    str(j["status"]),
                                    j.get("attempt"),
                                    j.get("batch_id"),
                                    j.get("attempted_at"),
                                    j.get("error"),
                                    int(j.get("flex_failures") or 0),
                                    int(j.get("retry_at") or 0),
                                    int(j.get("screened") or 0),
                                ),
                            )
                    session_store._ensure_coverage_epoch(
                        tconn,
                        shash,
                        int(rrow["epoch"]) if rrow is not None else 0,
                        imported=covered,
                    )
                    if ctrl is not None:
                        sealed_mir = (
                            session_store.vault.seal(
                                session_store._ctx(shash, "mirror"), mirror_plain
                            )
                            if mirror_plain is not None
                            else None
                        )
                        tconn.execute(
                            "UPDATE memory_control SET ready=?, mirror_enabled=?, "
                            "mirror_payload=?, last_nightly=? WHERE singleton=1",
                            (
                                int(ctrl["ready"]),
                                ctrl["mirror_enabled"],
                                sealed_mir,
                                ctrl["last_nightly"],
                            ),
                        )
                    tconn.execute("COMMIT")
                except BaseException:
                    tconn.execute("ROLLBACK")
                    raise
                finally:
                    tconn.close()

            summary["sessions_imported"] += 1
            summary["profiles_imported"] += len(decoded_profiles)
            summary["chronicles_imported"] += (
                len(decoded_chronicles) if dry_run else chronicles_inserted
            )
            summary["semantic_vectors_preserved"] += sem_in_session
            summary["cold_slices_imported"] += len(decoded_slices)
        finally:
            conn.close()

    return summary
