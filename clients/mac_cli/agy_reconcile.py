"""Compare local Antigravity main transcripts with encrypted owner events via the owner API."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .agy import dialogue_hash, parse_time, read_turns
from .config import ClientConfig, source_digest
from .router import EndpointRouter


def inventory(router: EndpointRouter) -> dict:
    rows = {}
    for source in ("antigravity_mac", "antigravity_cloud"):
        offset = 0
        total = None
        while total is None or offset < total:
            data, _ = router.request_json(
                "GET",
                "/v1/events",
                query={
                    "archive_state": "all",
                    "source_client": source,
                    "offset": offset,
                    "limit": 100,
                    "order": "asc",
                },
            )
            total = data["total"]
            if not data["items"] and offset < total:
                raise RuntimeError("Incomplete owner inventory")
            for r in data["items"]:
                key = r["dedupe_key"]
                if key in rows or r["source_client"] != source:
                    raise RuntimeError("Owner inventory changed during pagination, retry")
                if source_digest(r["verbatim"]) != r["verbatim_sha256"]:
                    raise RuntimeError("Owner verbatim integrity failure")
                rows[key] = (r["id"], int(r["timestamp_epoch"]), r["verbatim_sha256"])
                offset += 1
    return rows


def _main_conversations(root: Path):
    summaries = root / "conversation_summaries.db"
    conn = sqlite3.connect(summaries.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        mains = conn.execute(
            "SELECT conversation_id FROM conversation_summaries "
            "WHERE parent_conversation_id='' AND nesting_depth=0 AND agent_name='' "
            "AND step_count>0 ORDER BY conversation_id"
        ).fetchall()
    finally:
        conn.close()
    for (cid,) in mains:
        if not cid or Path(cid).name != cid or cid in (".", ".."):
            raise ValueError("Invalid conversation ID")
        yield cid


def collect(root: Path, ignored: list[str]):
    for cid in _main_conversations(root):
        path = root / "brain" / cid / ".system_generated/logs/transcript_full.jsonl"
        if not path.is_file():
            path = path.with_name("transcript.jsonl")
        if not path.is_file():
            continue
        for turn in read_turns(path, cid, ignored):
            if turn.user and turn.assistant and turn.stamp:
                yield turn


def origin_manifest(profiles: list, ignored: list[str]) -> list[dict]:
    """Send only match keys and ordering information to the private offline importer."""
    return [
        {
            "source_client": client,
            "timestamp": int(parse_time(t.stamp).timestamp()),
            "verbatim_sha256": t.digest,
            "conversation_id": t.conversation,
            "user_step": t.step,
            "assistant_step": t.reply_step,
            "previous_user_step": t.previous_user_step,
        }
        for root, client in profiles
        for t in collect(root, ignored)
    ]


def _seconds_bytes(seconds: int) -> bytes:
    """Unsigned timestamp encoding in the local step metadata."""
    encoded = bytearray()
    while seconds >= 128:
        encoded.append(128 | (seconds & 127))
        seconds >>= 7
    return bytes([*encoded, seconds])


def _archive_entries(archive: Path) -> dict:
    entries = {}
    conflicts = set()
    files = [*(archive / "long_term" / "raw").glob("*.json"), archive / "short_term_memory.json"]
    for path in files:
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data if isinstance(data, list) else data.get("entries", []):
            key = item.get("source_key")
            if key and item.get("verbatim"):
                if key in entries and entries[key] != item:
                    conflicts.add(key)
                entries[key] = item
    return {k: v for k, v in entries.items() if k not in conflicts}


def _earlier_replies(profiles: list, entries: dict, tz: ZoneInfo, manifest: list):
    """Recover older archived versions, solely for provenance, never as anchor turns."""
    known = {(r["timestamp"], r["verbatim_sha256"]) for r in manifest}

    for root, client in profiles:
        if client != "antigravity_mac":
            continue
        for cid in _main_conversations(root):
            db = root / "conversations" / (cid + ".db")
            if not db.is_file():
                continue
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                if conn.execute("SELECT cascade_id FROM trajectory_meta").fetchall() != [(cid,)]:
                    continue
                # Only check the existing archived visible strings. Do not decode tool output.
                steps = conn.execute(
                    "SELECT idx FROM steps WHERE step_type=14 ORDER BY idx"
                ).fetchall()
                for i, (idx,) in enumerate(steps):
                    raw = json.dumps(["antigravity", cid, f"step:{idx}"], separators=(",", ":"))
                    item = entries.get(source_digest(raw))
                    if not item:
                        continue
                    stamp = datetime.fromisoformat(item["timestamp"])
                    epoch = int((stamp if stamp.tzinfo else stamp.replace(tzinfo=tz)).timestamp())
                    digest = source_digest(item["verbatim"])
                    if (epoch, digest) in known:
                        continue
                    dialog = item["dialogue"]
                    user, answer = dialog["user"], dialog["assistant"]
                    if not user or not answer or dialogue_hash(user, answer) != digest:
                        continue
                    meta, payload = conn.execute(
                        "SELECT metadata,step_payload FROM steps WHERE idx=?", (idx,)
                    ).fetchone()
                    if _seconds_bytes(epoch) not in (meta or b"") or user.encode() not in (
                        payload or b""
                    ):
                        continue
                    end = steps[i + 1][0] if i + 1 < len(steps) else 2**63 - 1
                    replies = conn.execute(
                        "SELECT idx,step_payload FROM steps WHERE step_type=15 "
                        "AND idx>? AND idx<? ORDER BY idx",
                        (idx, end),
                    ).fetchall()
                    found = [step for step, body in replies if answer.encode() in (body or b"")]
                    if len(found) == 1 and found[0] < replies[-1][0]:
                        yield {
                            "source_client": client,
                            "conversation_id": cid,
                            "timestamp": epoch,
                            "verbatim_sha256": digest,
                            "user_step": idx,
                            "assistant_step": found[0],
                            "previous_user_step": -1,
                            "earlier_reply": True,
                        }


def _archive_conversations(profiles: list) -> set[str]:
    """Include non-internal Mac sessions without transcripts. Explicit exclusions win."""
    candidates, excluded = set(), set()
    for root, client in profiles:
        if client != "antigravity_mac":
            continue
        mains = set(_main_conversations(root))
        candidates.update(mains)
        uri = (root / "conversation_summaries.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            excluded.update(
                cid
                for (cid,) in db.execute("SELECT conversation_id FROM conversation_summaries")
                if cid not in mains
            )
        # An available transcript is authoritative, including canceled and incomplete turns.
        for log in (root / "brain").glob("*/.system_generated/logs/transcript*.jsonl"):
            excluded.add(log.parents[2].name)
        cache = root / "cache" / "conversation_metadata.json"
        if cache.is_file():
            records = json.loads(cache.read_text(encoding="utf-8")).get("conversations", {})
            for cid, record in records.items():
                if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", cid):
                    if record.get("is_internal") is False:
                        candidates.add(cid)
                    else:
                        excluded.add(cid)
    return candidates - excluded


def archive_origins(
    profiles: list, archive: Path, tz: ZoneInfo, manifest: list, *, step_limit: int = 8192
):
    """Join legacy source keys to known session IDs and user steps. No invented reply steps."""
    entries = _archive_entries(archive)
    earlier = list(_earlier_replies(profiles, entries, tz, manifest))
    yield from earlier
    known = {(r["timestamp"], r["verbatim_sha256"]) for r in [*manifest, *earlier]}
    if not entries:
        return
    for cid in sorted(_archive_conversations(profiles)):
        previous = -1
        prefix = json.dumps(["antigravity", cid], ensure_ascii=False, separators=(",", ":"))[:-1]
        # The old hook stored SHA-256(["antigravity", conversation_id, "step:N"]).
        # Summary step counts can be stale. Bound the lookup and leave misses untouched.
        for step in range(step_limit):
            key = source_digest(f'{prefix},"step:{step}"]')
            item = entries.get(key)
            if not item:
                continue
            prior, previous = previous, step
            if item.get("id") != "mem_" + key[:32]:
                continue
            stamp = datetime.fromisoformat(item["timestamp"])
            epoch = int((stamp if stamp.tzinfo else stamp.replace(tzinfo=tz)).timestamp())
            digest = source_digest(item["verbatim"])
            dialog = item["dialogue"]
            if (
                (epoch, digest) in known
                or not dialog["user"]
                or not dialog["assistant"]
                or dialogue_hash(dialog["user"], dialog["assistant"]) != digest
            ):
                continue
            yield {
                "source_client": "antigravity_mac",
                "timestamp": epoch,
                "verbatim_sha256": digest,
                "conversation_id": cid,
                "user_step": step,
                "archive_only": True,
                "previous_user_step": prior,
            }


def plan(profiles: list, config: ClientConfig, rows: dict):
    known = {(t, h) for _, t, h in rows.values()}
    ids = {v[0] for v in rows.values()}
    events = []
    counts = Counter()
    tz = ZoneInfo(config.timezone)
    for root, client in profiles:
        for turn in collect(root, config.ignore_exact_user_messages):
            counts[client + "_eligible"] += 1
            signature = (int(parse_time(turn.stamp).timestamp()), turn.digest)
            if signature in known:
                counts["exact_matches"] += 1
                continue
            old = rows.get(turn.key)
            event = turn.event(
                client, tz, previous=old[0] if old else "", origin="antigravity_transcript"
            )
            if event["id"] in ids or event["dedupe_key"] in rows:
                raise ValueError("Conflicting event ID or deduplication key")
            events.append(event)
            counts[client + "_missing"] += 1
            if old:
                counts["linked_replies"] += 1
            known.add(signature)
            ids.add(event["id"])
    events.sort(key=lambda ev: parse_time(ev["timestamp_utc"]))
    return events, dict(counts)


def append_verified(router: EndpointRouter, events: list[dict]) -> dict:
    if not events:
        return {"recorded": 0, "verified": 0}
    batches = []
    current = []
    size = 0
    for ev in events:
        length = len(json.dumps(ev, ensure_ascii=False).encode()) + 2
        if length > 4_000_000:
            raise ValueError("Single event exceeds safe upload limit")
        if len(current) == 100 or size + length > 4_000_000:
            batches.append(current)
            current, size = [], 0
        current.append(ev)
        size += length
    batches.append(current)
    recorded = 0
    for batch in batches:
        result, _ = router.request_json(
            "POST", "/v1/events/batch", body={"events": batch}, timeout_s=25
        )
        if [r["id"] for r in result["results"]] != [ev["id"] for ev in batch]:
            raise RuntimeError("Unexpected batch acknowledgement")
        recorded += result["recorded_count"]
    after = inventory(router)
    for ev in events:
        expected = (
            ev["id"],
            int(parse_time(ev["timestamp_utc"]).timestamp()),
            dialogue_hash(**ev["dialogue"]),
        )
        if after.get(ev["dedupe_key"]) != expected:
            raise RuntimeError("Owner event failed read-back verification")
    return {"recorded": recorded, "verified": len(events)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mac", type=Path, action="append", default=[])
    parser.add_argument("--cloud", type=Path, action="append", default=[])
    parser.add_argument("--apply", action="store_true", help="Append and verify missing turns")
    parser.add_argument("--lan-only", action="store_true")
    parser.add_argument("--origins-only", action="store_true", help="pipe metadata to AGY importer")
    parser.add_argument("--archive-root", type=Path, help="check legacy AGY reply versions")
    args = parser.parse_args()
    profiles = [(p.expanduser(), "antigravity_mac") for p in args.mac]
    profiles.extend((p.expanduser(), "antigravity_cloud") for p in args.cloud)
    if not profiles:
        parser.error("Specify at least one --mac or --cloud profile")
    cfg = ClientConfig.load()
    if args.origins_only:
        if args.apply or sys.stdout.isatty():
            parser.error("Use --origins-only with a pipe and without --apply")
        manifest = origin_manifest(profiles, cfg.ignore_exact_user_messages)
        if args.archive_root:
            manifest.extend(
                archive_origins(
                    profiles, args.archive_root.expanduser(), ZoneInfo(cfg.timezone), manifest
                )
            )
        json.dump(manifest, sys.stdout)
        return
    if args.lan_only:
        cfg.mesh_url = cfg.https_url = ""
    router = EndpointRouter(cfg)
    rows = inventory(router)
    events, report = plan(profiles, cfg, rows)
    report.update(dry_run=not args.apply, existing=len(rows), missing=len(events))
    if args.apply:
        report.update(append_verified(router, events))
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
