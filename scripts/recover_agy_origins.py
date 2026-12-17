"""Prepare, verify, apply or undo an insert-only set of owner AGY positions.

The plan and the inventory are authenticated with different contexts. No model,
network, schema changes, event writes, or implicit service initialization.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from hakimi_memory.agy_context import LEGACY_CONVERSATIONS, Position
from hakimi_memory.config import Settings
from hakimi_memory.storage.agy_index import _position_ctx, _stored_position
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault

INVENTORY = "owner:agy-inventory:v1"
PLAN = "owner:agy-origin-repair:v1"
MAC = "antigravity_mac"
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def source_key(cid: str, step: int) -> str:
    return digest(json.dumps(["antigravity", cid, f"step:{step}"], separators=(",", ":")))


def valid_legacy(ev: dict) -> bool:
    """Confirm that the old key, ID, dialogue and verbatim still agree."""
    key = ev["dedupe_key"]
    user, answer = ev["dialogue"]["user"], ev["dialogue"]["assistant"]
    return (
        ev["source_client"] == MAC
        and ev["conversation_id"] in LEGACY_CONVERSATIONS
        and bool(re.fullmatch("[a-f0-9]{64}", key))
        and ev["id"] == "mem_" + key[:32]
        and bool(user and answer)
        and ev["verbatim"] == f'BOISER: "{user}"\n哈基米: "{answer}"'
        and digest(ev["verbatim"]) == ev["verbatim_sha256"]
    )


def archive_matches(keys: set[str], ids: set[str], step_limit: int) -> dict:
    """Source identity alone never establishes a reply step or uninterrupted adjacency."""
    if not keys:
        return {}
    matches = defaultdict(list)
    suffixes = [f',"step:{step}"]'.encode() for step in range(step_limit)]
    for cid in sorted(ids):
        if not UUID.fullmatch(cid):
            raise ValueError("invalid AGY reference")
        prefix = f'["antigravity","{cid}"'.encode()
        group = []
        for step, tail in enumerate(suffixes):
            key = hashlib.sha256(prefix + tail).hexdigest()
            if key in keys:
                group.append((key, step))
        # An incidental mention of an ID cannot by itself introduce a new thread.
        # Require independently matching archive records from that same source.
        if len(group) < 2:
            continue
        previous = -1
        for key, step in group:
            matches[key].append(
                {
                    "conversation_id": cid,
                    "user_step": step,
                    "assistant_step": None,
                    "previous_user_step": previous,
                    "archive_only": True,
                }
            )
            previous = step
    return {k: hits[0] for k, hits in matches.items() if len(hits) == 1}


def signature(ev):
    return int(ev["timestamp_epoch"]), ev["verbatim_sha256"]


def prepare(owner: OwnerStore, inventory: dict, *, step_limit: int = 8192) -> dict:
    if not inventory["archives"] or not 0 < step_limit <= 65536:
        raise ValueError("invalid AGY inventory or limit")
    candidates = defaultdict(dict)
    observed_keys = set()
    present = set(inventory["present"])
    for row in inventory["rows"]:
        cid = row["conversation_id"]
        segment = row.get("backup_segment")
        if (
            cid not in present
            or not UUID.fullmatch(cid)
            or (
                segment is not None
                and (segment not in present or segment == cid or not UUID.fullmatch(segment))
            )
            or not Position.parse(cid, row)
        ):
            raise ValueError("invalid backup position")
        data = {
            k: row[k]
            for k in (
                "conversation_id",
                "user_step",
                "assistant_step",
                "previous_user_step",
                "earlier_reply",
            )
        }
        if segment:
            data["backup_segment"] = segment
        observed_keys.add(source_key(segment or cid, data["user_step"]))
        sig = row["timestamp"], row["verbatim_sha256"]
        candidates[sig][json.dumps(data, sort_keys=True)] = data

    events = []
    with closing(owner._connect(readonly=True)) as db:
        db.execute("BEGIN")
        counts = Counter(
            (int(r[0]), r[1])
            for r in db.execute(
                "SELECT timestamp_utc,verbatim_sha256 FROM events WHERE source_client=?", (MAC,)
            )
        )
        for row in db.execute(
            "SELECT e.* FROM events e LEFT JOIN agy_origins a ON e.id=a.event_id "
            "WHERE a.event_id IS NULL AND e.source_client=? AND e.conversation_id IN (?,?) "
            "ORDER BY e.seq",
            (MAC, *sorted(LEGACY_CONVERSATIONS)),
        ):
            events.append(owner._decode_event_row(db, row, include_amendments=False))

    eligible = [ev for ev in events if valid_legacy(ev) and counts[signature(ev)] == 1]
    fallback = archive_matches(
        {ev["dedupe_key"] for ev in eligible if signature(ev) not in candidates} - observed_keys,
        set(inventory["references"]) - present,
        step_limit,
    )
    entries = []
    for ev in eligible:
        key = ev["dedupe_key"]
        hits = candidates.get(signature(ev))
        if hits:
            if len(hits) != 1:
                continue
            data = next(iter(hits.values()))
            cid = data.get("backup_segment", data["conversation_id"])
            if (data.get("backup_segment") or key in observed_keys) and source_key(
                cid, data["user_step"]
            ) != key:
                continue
            proof = "segment" if "backup_segment" in data else "transcript"
        elif key in fallback:
            data, proof = fallback[key], "source_key"
        else:
            continue
        ctx = _position_ctx(owner, ev)
        entries.append(
            {
                "id": ev["id"],
                "context": ctx,
                "key": key,
                "proof": proof,
                "blob": owner.vault.seal(ctx, data).decode("ascii"),
            }
        )
    return {"archives": inventory["archives"], "unassigned": len(events), "entries": entries}


def summary(plan: dict) -> dict:
    return {
        "before": plan["unassigned"],
        "planned": len(plan["entries"]),
        "remaining": plan["unassigned"] - len(plan["entries"]),
        "proof": dict(Counter(e["proof"] for e in plan["entries"])),
    }


def change(owner: OwnerStore, plan: dict, mode: str) -> dict:
    """One transaction. Roll back only the exact encrypted records inserted by this plan."""
    if mode not in {"verify", "apply", "undo"}:
        raise ValueError("invalid mode")
    seen = set()
    writes = []
    with closing(owner._connect(readonly=mode == "verify")) as db, db:
        db.execute("BEGIN" if mode == "verify" else "BEGIN IMMEDIATE")
        for entry in plan["entries"]:
            eid = entry["id"]
            row = db.execute(
                "SELECT e.*,a.position_blob FROM events e LEFT JOIN agy_origins a "
                "ON a.event_id=e.id WHERE e.id=?",
                (eid,),
            ).fetchone()
            if row is None or eid in seen:
                raise ValueError("missing or repeated event")
            seen.add(eid)
            ev = owner._decode_event_row(db, row, include_amendments=False)
            blob = entry["blob"].encode("ascii")
            if (
                not valid_legacy(ev)
                or ev["dedupe_key"] != entry["key"]
                or _position_ctx(owner, ev) != entry["context"]
                or not _stored_position(owner, ev, blob)
            ):
                raise ValueError("event binding changed")
            prior = row["position_blob"]
            if prior is not None and prior != blob:
                raise ValueError("conflicting AGY position, no changes made")
            if mode != "undo" and prior is None:
                unique = db.execute(
                    "SELECT COUNT(*) FROM events WHERE source_client=? AND "
                    "CAST(timestamp_utc AS INTEGER)=? AND verbatim_sha256=?",
                    (MAC, *signature(ev)),
                ).fetchone()[0]
                if unique != 1:
                    raise ValueError("new evidence ambiguity")
                writes.append((eid, blob))
            elif mode == "undo" and prior is not None:
                writes.append((eid, blob))
        if mode == "apply":
            db.executemany("INSERT INTO agy_origins(event_id,position_blob) VALUES(?,?)", writes)
        if mode == "undo":
            db.executemany("DELETE FROM agy_origins WHERE event_id=? AND position_blob=?", writes)
    return {
        "mode": mode,
        "checked": len(seen),
        "pending" if mode == "verify" else "changed": len(writes),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("seal", "prepare", "verify", "apply", "undo"))
    parser.add_argument("--input", type=Path, help="encrypted file (defaults to stdin)")
    args = parser.parse_args()
    settings = Settings()
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    if args.mode in ("seal", "prepare") and sys.stdout.isatty():
        parser.error("pipe the encrypted output into a private file")
    if args.mode == "seal":
        sys.stdout.buffer.write(owner.vault.seal(INVENTORY, json.load(sys.stdin)))
        return
    if not owner.db_path.is_file():
        parser.error("existing database required")
    data = args.input.read_bytes() if args.input else sys.stdin.buffer.read()
    if args.mode == "prepare":
        plan = prepare(owner, owner.vault.open(INVENTORY, data))
        print(json.dumps(summary(plan)), file=sys.stderr)
        sys.stdout.buffer.write(owner.vault.seal(PLAN, plan))
        return
    print(json.dumps(change(owner, owner.vault.open(PLAN, data), args.mode)))


if __name__ == "__main__":
    main()
