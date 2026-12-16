"""Apply one authenticated batch of already rehearsed, encrypted Zone 2 rows.

Read the sealed plan on stdin. No network, schema changes, replacements or raw
content on stdout. Only a byte-identical, unreferenced batch can be undone.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from typing import Any

from hakimi_memory.config import Settings
from hakimi_memory.storage.owner_events import _bump_cursor
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, open_vector_blob, unpack_semantic_vector

CONTEXT = "owner:reviewed-raw-supplement:v1"
# No table or column names come from the plan.
TABLES = {
    "semantic_facts": (
        "id,dedupe_key,source,category,topic_digest,payload_blob,vector_blob,vector_kind,"
        "heat,created_at,updated_at,valid_from,valid_until,superseded_by"
    ),
    "fact_entities": "fact_id,entity_norm,entity_label",
    "fact_evidence": "fact_id,event_id",
}
JSON = dict[str, Any]


def packed(row) -> list:
    return [
        {"blob": base64.b64encode(x).decode("ascii")} if isinstance(x, bytes) else x for x in row
    ]


def unpacked(row) -> tuple:
    return tuple(
        base64.b64decode(x["blob"], validate=True) if isinstance(x, dict) else x for x in row
    )


def selected(db: sqlite3.Connection, ids: list[str]) -> JSON:
    marks = ",".join("?" for _ in ids)
    out = {}
    for table, cols in TABLES.items():
        first = cols.split(",")[0]
        query = f"SELECT {cols} FROM {table} WHERE {first} IN ({marks}) ORDER BY 1,2"
        out[table] = [packed(row) for row in db.execute(query, ids)]
    return out


def guard(db: sqlite3.Connection, ignore: set[str]) -> str:
    """Bind the plan to the existing graph, corrections and archived turn positions.

    Ordinary new active turns are allowed. New facts or changed archive context
    require another rehearsal. Existing planned rows are checked separately.
    """
    digest = hashlib.sha256()
    queries = [
        (f"SELECT {cols} FROM {name} ORDER BY 1,2", True) for name, cols in TABLES.items()
    ] + [
        ("SELECT * FROM fact_links ORDER BY src_id,dst_id,relation", False),
        ("SELECT * FROM event_amendments ORDER BY id", False),
        (
            "SELECT e.id,e.seq,e.verbatim_sha256,e.source_client,e.conversation_id,e.timestamp_utc,"
            "e.batch_id,a.position_blob FROM events e LEFT JOIN agy_origins a ON a.event_id=e.id "
            "WHERE e.archive_state='archived' ORDER BY e.id",
            False,
        ),
    ]
    for sql, filter_ids in queries:
        digest.update(sql.encode())
        for row in db.execute(sql):
            if filter_ids and row[0] in ignore:
                continue
            digest.update(json.dumps(packed(row), separators=(",", ":")).encode())
            digest.update(b"\n")
    return digest.hexdigest()


def ids_of(batch: JSON) -> list[str]:
    return [row[0] for row in batch["semantic_facts"]]


def checked_plan(owner: OwnerStore, payload: bytes, expected: str) -> JSON:
    if hashlib.sha256(payload).hexdigest() != expected:
        raise ValueError("wrong_plan_digest")
    plan = owner.vault.open(CONTEXT, payload)
    if plan["embedding"] != [owner.s.embedding_model, owner.s.embedding_dim]:
        raise ValueError("embedding_config_changed")
    seen = set()
    if not plan["batches"] or not re.fullmatch(r"[0-9a-f]{64}", plan["guard"]):
        raise ValueError("invalid_plan")
    for batch in plan["batches"]:
        ids = ids_of(batch)
        if (
            batch.keys() != TABLES.keys()
            or not 1 <= len(ids) <= 25
            or len(set(ids)) != len(ids)
            or seen.intersection(ids)
            or any(not re.fullmatch(r"om_[0-9a-f]{20}", fid) for fid in ids)
        ):
            raise ValueError("invalid_batch")
        seen.update(ids)
        for name in ("fact_entities", "fact_evidence"):
            if {row[0] for row in batch[name]} != set(ids):
                raise ValueError("missing_or_extra_edges")
        for row in batch["semantic_facts"]:
            (
                fid,
                key,
                source,
                category,
                topic_hash,
                body,
                enc_vector,
                kind,
                heat,
                created,
                updated,
                start,
                end,
                superseded,
            ) = unpacked(row)
            doc = owner.vault.open("owner-memory:e:" + fid, body)
            vector = unpack_semantic_vector(
                open_vector_blob(owner.vault, "owner-memory:v:" + fid, enc_vector)
            )
            if (
                not re.fullmatch(r"events:raw_[0-9a-f]{24}", source)
                or not key
                or source != doc["source"]
                or category != doc["category"]
                or topic_hash != owner.vault.digest("owner-memory-topic", doc["topic"].lower())
                or heat != 1
                or created != updated
                or start != created
                or end is not None
                or superseded is not None
                or kind != "semantic"
                or not vector
                or vector[0] != "semantic"
                or len(vector[1]) != owner.s.embedding_dim
            ):
                raise ValueError("unsafe_proposed_fact")
    return plan


def progress(db: sqlite3.Connection, plan: JSON) -> int:
    done = 0
    for i, batch in enumerate(plan["batches"]):
        rows = selected(db, ids_of(batch))
        if any(rows.values()):
            if batch != rows or done != i:
                raise ValueError("partial_or_changed_batch")
            done += 1
    return done


def change(db: sqlite3.Connection, plan: JSON, action: str, number: int) -> JSON:
    if not db.in_transaction or action not in {"check", "apply", "undo"}:
        raise ValueError("bad_operation")
    batches = plan["batches"]
    if not 1 <= number <= len(batches):
        raise ValueError("invalid_batch_number")
    before = progress(db, plan)
    all_ids = {fid for b in batches for fid in ids_of(b)}
    if action != "undo" and guard(db, all_ids) != plan["guard"]:
        raise ValueError("history_changed_rehearse_again")
    batch = batches[number - 1]
    ids = ids_of(batch)
    marks = ",".join("?" for _ in ids)
    delta = 0
    if action == "apply" and number > before:
        if number != before + 1:
            raise ValueError("batch_out_of_order")
        for table, cols in TABLES.items():
            values = ",".join("?" for _ in cols.split(","))
            db.executemany(
                f"INSERT INTO {table}({cols}) VALUES ({values})",
                [unpacked(r) for r in batch[table]],
            )
        delta = 1
    if action == "undo" and number <= before:
        if number != before:
            raise ValueError("reverse_batch_order_required")
        if db.execute(
            f"SELECT 1 FROM fact_links WHERE src_id IN ({marks}) OR dst_id IN ({marks}) "
            f"UNION ALL SELECT 1 FROM semantic_facts WHERE superseded_by IN ({marks}) LIMIT 1",
            ids * 3,
        ).fetchone():
            raise ValueError("batch_now_referenced")
        for table, cols in reversed(TABLES.items()):
            cur = db.execute(f"DELETE FROM {table} WHERE {cols.split(',')[0]} IN ({marks})", ids)
            if cur.rowcount != len(batch[table]):
                raise ValueError("unsafe_undo")
        delta = -1
    done = progress(db, plan)
    if done != before + delta:
        raise ValueError("write_verification_failed")
    if delta:
        _bump_cursor(db)
    total, active = db.execute(
        "SELECT COUNT(*),COUNT(*) FILTER (WHERE superseded_by IS NULL) FROM semantic_facts"
    ).fetchone()
    return dict(
        operation=action,
        batch=number,
        batches=len(batches),
        completed=done,
        changed=len(ids) * delta,
        facts=total,
        unsuperseded=active,
        covered=db.execute("SELECT COUNT(DISTINCT event_id) FROM fact_evidence").fetchone()[0],
        edges=db.execute("SELECT COUNT(*) FROM fact_entities").fetchone()[0],
        cursor=int(db.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()[0]),
    )


def run(owner: OwnerStore, payload: bytes, expected: str, action: str, number: int) -> JSON:
    plan = checked_plan(owner, payload, expected)
    if not owner.db_path.is_file():
        raise ValueError("missing_existing_owner_store")
    with closing(owner._connect(readonly=action == "check")) as db, db:
        db.execute("BEGIN" if action == "check" else "BEGIN IMMEDIATE")
        return change(db, plan, action, number)


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "undo"))
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--batch", type=int, required=True)
    args = parser.parse_args()
    s = Settings()
    owner = OwnerStore(s, Vault(s.effective_encryption_key))
    print(json.dumps(run(owner, sys.stdin.buffer.read(), args.sha256, args.action, args.batch)))


if __name__ == "__main__":
    main()
