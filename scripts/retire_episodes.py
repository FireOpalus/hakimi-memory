"""Reversibly retire saved Zone 2 summaries after checking every original reference.

Make a sealed plan from a frozen copy. Supply that file on stdin to check,
apply or undo. The only edits are episode rows, their memberships, the source
label of proven legacy facts (including its encrypted copy), and the cursor.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from hakimi_memory.config import Settings
from hakimi_memory.storage.owner_events import _bump_cursor
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault

CONTEXT = "owner:retire-episodes:v1"
COLUMNS = "id,batch_id,period,month,start_ts,end_ts,payload_blob,vector_blob,vector_kind,created_at"
SOURCES = "source GLOB 'episode:*' OR source GLOB 'events:legacy_*'"
JSON = dict[str, Any]


def pack(row) -> list:
    return [
        {"b64": base64.b64encode(v).decode("ascii")} if isinstance(v, bytes) else v for v in row
    ]


def unpack(row) -> tuple:
    return tuple(
        base64.b64decode(v["b64"], validate=True) if isinstance(v, dict) else v for v in row
    )


def state(db: sqlite3.Connection) -> JSON:
    if db.execute("SELECT 1 FROM meta_state WHERE key='pending_episode_extraction'").fetchone():
        raise ValueError("unfinished_legacy_extraction")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("broken_foreign_keys")
    return {
        "episodes": [pack(r) for r in db.execute(f"SELECT {COLUMNS} FROM episodes ORDER BY id")],
        "members": [
            list(r)
            for r in db.execute("SELECT episode_id,event_id FROM episode_evidence ORDER BY 1,2")
        ],
        "facts": [
            pack(r)
            for r in db.execute(
                f"SELECT id,source,payload_blob FROM semantic_facts WHERE {SOURCES} ORDER BY id"
            )
        ],
    }


def check_evidence(db: sqlite3.Connection, v: Vault, before: JSON) -> tuple[str, list]:
    memberships = defaultdict(set)
    for ep, turn in before["members"]:
        memberships[ep].add(turn)
    if not memberships or memberships.keys() != {r[0] for r in before["episodes"]}:
        raise ValueError("episode_without_originals")
    turns = sorted(set().union(*memberships.values()))
    h = hashlib.sha256()
    for turn in turns:
        r = db.execute(
            "SELECT payload_blob,verbatim_sha256 FROM events "
            "WHERE id=? AND archive_state='archived'",
            (turn,),
        ).fetchone()
        if r is None:
            raise ValueError("missing_processed_turn")
        original = v.open("owner:event:" + turn, r[0])["verbatim"]
        if hashlib.sha256(original.encode()).hexdigest() != r[1]:
            raise ValueError("damaged_original")
        h.update(hashlib.sha256(r[0]).digest())

    sources = []
    for fid, source, _ in before["facts"]:
        refs = [
            r[0]
            for r in db.execute(
                "SELECT event_id FROM fact_evidence WHERE fact_id=? ORDER BY event_id", (fid,)
            )
        ]
        if (
            not source.startswith("episode:")
            or not refs
            or not set(refs) <= memberships.get(source.removeprefix("episode:"), set())
        ):
            raise ValueError("unverified_fact_evidence")
        # Preserve the distinction between legacy inferences and direct raw extraction.
        sources.append("events:legacy_" + v.digest(CONTEXT, refs)[:24])
    return h.hexdigest(), sources


def prepare(db: sqlite3.Connection, v: Vault) -> bytes:
    if not db.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError("use_readonly_copy")
    before = state(db)
    for row in before["episodes"]:
        v.open("owner:episode:" + row[0], unpack(row)[6])
    turns, sources = check_evidence(db, v, before)
    patches = []
    for row, label in zip(before["facts"], sources, strict=True):
        fid, source, token = unpack(row)
        context = "owner-memory:e:" + fid
        data = v.open(context, token)
        if data["source"] != source:
            raise ValueError("inconsistent_encrypted_source")
        patches.append(pack((fid, label, v.seal(context, {**data, "source": label}))))
    return v.seal(CONTEXT, dict(before=before, turns=turns, patches=patches))


def inspect_plan(db: sqlite3.Connection, v: Vault, plan: JSON) -> tuple[JSON, JSON, bool]:
    old = plan["before"]
    new = {"episodes": [], "members": [], "facts": plan["patches"]}
    current = state(db)
    if current != old and current != new:
        raise ValueError("target_rows_changed")
    turns, sources = check_evidence(db, v, old)
    if turns != plan["turns"]:
        raise ValueError("originals_changed")
    for a, b, label in zip(old["facts"], new["facts"], sources, strict=True):
        fid, source, prior = unpack(a)
        changed, updated, token = unpack(b)
        context = "owner-memory:e:" + fid
        data = v.open(context, prior)
        if (
            changed != fid
            or label != updated
            or data["source"] != source
            or v.open(context, token) != {**data, "source": label}
        ):
            raise ValueError("invalid_source_patch")
    return old, new, current == new


def run(owner: OwnerStore, payload: bytes, expected: str, action: str) -> JSON:
    if action not in {"check", "apply", "undo"} or not owner.db_path.is_file():
        raise ValueError("invalid_request")
    if hashlib.sha256(payload).hexdigest() != expected:
        raise ValueError("unexpected_plan_hash")
    plan = owner.vault.open(CONTEXT, payload)
    if action == "apply" and owner.s.episodes_enabled:
        raise ValueError("disable_episode_generation_first")
    readonly = action == "check"
    with closing(owner._connect(readonly=readonly)) as db, db:
        db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
        old, new, retired = inspect_plan(db, owner.vault, plan)
        change = not readonly and (action == "apply") != retired
        if change:
            target = new if action == "apply" else old
            if action == "undo":
                db.executemany(
                    f"INSERT INTO episodes({COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    map(unpack, old["episodes"]),
                )
                db.executemany(
                    "INSERT INTO episode_evidence(episode_id,event_id) VALUES (?,?)",
                    old["members"],
                )
            for row in target["facts"]:
                fid, source, token = unpack(row)
                if (
                    db.execute(
                        "UPDATE semantic_facts SET source=?,payload_blob=? WHERE id=?",
                        (source, token, fid),
                    ).rowcount
                    != 1
                ):
                    raise ValueError("missing_target_fact")
            if action == "apply":
                # The exact two tables were matched inside this write transaction.
                db.executemany(
                    "DELETE FROM episode_evidence WHERE episode_id=? AND event_id=?",
                    old["members"],
                )
                db.executemany(
                    "DELETE FROM episodes WHERE id=?", [(r[0],) for r in old["episodes"]]
                )
            if state(db) != target:
                raise ValueError("write_verification_failed")
            _bump_cursor(db)
            retired = action == "apply"
        return dict(
            retired=retired,
            changed=change,
            episodes=len(old["episodes"]),
            references=len(old["members"]),
            facts=len(old["facts"]),
            cursor=int(db.execute("SELECT value FROM meta_state WHERE key='cursor'").fetchone()[0]),
        )


def main() -> None:
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    planner = sub.add_parser("prepare")
    planner.add_argument("snapshot", type=Path)
    planner.add_argument("output", type=Path)
    for mode in ("check", "apply", "undo"):
        sub.add_parser(mode).add_argument("--sha256", required=True)
    args = p.parse_args()
    s = Settings()
    vault = Vault(s.effective_encryption_key)
    if args.action == "prepare":
        path = args.snapshot
        if (
            path.is_symlink()
            or path.stat().st_mode & 0o222
            or path.resolve() == s.owner_db_path.resolve()
            or any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal"))
        ):
            raise ValueError("use_frozen_snapshot")
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("damaged_snapshot")
            data = prepare(db, vault)
        with args.output.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        print(json.dumps(dict(sha256=hashlib.sha256(data).hexdigest())))
    else:
        print(
            json.dumps(run(OwnerStore(s, vault), sys.stdin.buffer.read(), args.sha256, args.action))
        )


if __name__ == "__main__":
    main()
