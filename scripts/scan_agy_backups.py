"""Read AGY tar.zst backups in place and pipe a private, text-free inventory.

Run on the backup host with Python 3.11+ and zstd. Only the authenticated owner
importer may bind this inventory to existing events. Never extract a workspace.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path

from clients.mac_cli.agy import _ARCHIVE, _done, _is_worker_input, _text, dialogue_hash, parse_time

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
UUID_BYTES = re.compile(UUID.encode())
LOG = re.compile(rf"brain/({UUID})/\.system_generated/logs/transcript_full\.jsonl")
DB = re.compile(rf"conversations/({UUID})\.db")


def transcript(stream, references: set[str]) -> list[dict]:
    """Stage completed visible answers, preserving interruptions and reply versions."""
    rows = []
    user, step, previous, stamp, final = "", None, -1, None, None
    for line in stream:
        if not line.strip():
            continue
        # IDs found in references are only candidates for a full source-key comparison.
        # Never use text in an arbitrary tool result as dialogue or as a parent link.
        if b"conversation" in line or b"Conversation" in line or b"brain/" in line:
            references.update(x.decode() for x in UUID_BYTES.findall(line))
        event = json.loads(line)
        kind = event.get("type")
        index = event.get("step_index")
        if kind == "USER_INPUT":
            previous = step if final is not None else -1
            step, final = index, None
            user = _text(event.get("content")).strip()
            if not rows and _is_worker_input(user):
                return []
            request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", user, re.S)
            if request:
                user = request[1].strip()
            if not rows and _is_worker_input(user):
                return []
            if (
                not _done(event)
                or not any(ch.isalnum() for ch in user)
                or type(step) is not int
                or step < 0
                or not event.get("created_at")
            ):
                user = ""
                continue
            if previous >= step:
                previous = -1
            stamp = int(parse_time(event["created_at"]).timestamp())
        elif user and kind in ("PLANNER_RESPONSE", "ERROR_MESSAGE", "CANCELED", "ABORTED"):
            if final is not None:
                final["earlier_reply"] = True
                final = None
            answer = _text(event.get("content"))
            if (
                kind != "PLANNER_RESPONSE"
                or not _done(event)
                or event.get("tool_calls")
                or event.get("toolCalls")
                or not any(ch.isalnum() for ch in answer)
                or _ARCHIVE.fullmatch(answer)
                or type(index) is not int
                or index <= step
            ):
                continue
            final = {
                "timestamp": stamp,
                "verbatim_sha256": dialogue_hash(user, answer),
                "user_step": step,
                "assistant_step": index,
                "previous_user_step": previous,
                "earlier_reply": False,
            }
            rows.append(final)
    return rows


def trajectory(stream, cid: str) -> tuple[int, set[str]] | None:
    """Read committed identity metadata only. Never mutate a source database or its WAL."""
    header = stream.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\0"):
        return None
    with closing(sqlite3.connect(":memory:")) as db:
        # SQLite deserialize cannot open a WAL. Restrict the in-memory copy to
        # the checkpointed pages. Missing/mismatched metadata excludes a branch.
        db.deserialize(header[:18] + b"\x01\x01" + header[20:] + stream.read())
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("SELECT cascade_id,trajectory_type FROM trajectory_meta").fetchall()
        if len(rows) != 1 or rows[0][0] != cid:
            return None
        parents = {
            match.decode()
            for (blob,) in db.execute("SELECT data FROM parent_references")
            for match in UUID_BYTES.findall(blob or b"")
        }
        return rows[0][1], parents


def families(manifest: dict) -> tuple[set[str], dict[str, str]]:
    roots = {r["id"] for r in manifest.get("deleteTop", []) if not r.get("parentConversationId")}
    parents = {r["id"]: r["parentId"] for r in manifest.get("extraBackupSegments", [])}
    for family in manifest.get("archiveFamilies", []):
        root = family["rootId"]
        roots.add(root)
        for cid in family["memberIds"]:
            if cid != root and parents.setdefault(cid, root) != root:
                raise ValueError("conflicting backup parents")
    if roots.intersection(parents) or not roots:
        raise ValueError("invalid backup family manifest")
    return roots, parents


def scan(folder: Path) -> dict:
    records, references, present, checksums = [], set(), set(), []
    for path in sorted(folder.glob("antigravity_conversations_*.tar.zst")):
        manifest = path.name.replace("antigravity_conversations_", "archive_manifest_")
        source = path.with_name(manifest.removesuffix(".tar.zst") + ".json")
        roots, parents = families(json.loads(source.read_bytes()))
        expected = path.with_name(path.name + ".sha256").read_text().split()[0]
        logs, meta = {}, {}
        with path.open("rb") as raw:
            if hashlib.file_digest(raw, "sha256").hexdigest() != expected:
                raise ValueError("backup checksum mismatch")
            checksums.append(expected)
            raw.seek(0)
            with subprocess.Popen(["zstd", "-dc"], stdin=raw, stdout=subprocess.PIPE) as proc:
                try:
                    with tarfile.open(fileobj=proc.stdout, mode="r|", bufsize=1024 * 1024) as tar:
                        for entry in tar:
                            name = entry.name.removeprefix("./")
                            match = LOG.fullmatch(name) or DB.fullmatch(name)
                            if not match or not entry.isfile():
                                continue
                            cid = match[1]
                            present.add(cid)
                            if entry.size > 512 * 1024**2:
                                raise ValueError("oversized backup member")
                            with tar.extractfile(entry) as stream:
                                if name.endswith(".db"):
                                    if cid in meta:
                                        raise ValueError("duplicate database")
                                    meta[cid] = trajectory(stream, cid)
                                else:
                                    if cid in logs:
                                        raise ValueError("duplicate transcript")
                                    logs[cid] = transcript(stream, references)
                    # Drain trailing tar padding and check the decompressor result.
                    while proc.stdout.read(1024 * 1024):
                        pass
                    if proc.wait():
                        raise ValueError("invalid compressed backup")
                finally:
                    if proc.poll() is None:
                        proc.kill()
        for cid, entries in logs.items():
            root = parents.get(cid, cid)
            kind, refs = meta.get(cid) or (None, set())
            if root not in roots or not meta.get(root) or meta[root][0] != 4:
                continue
            if cid != root and (kind != 22 or root not in refs):
                continue  # AGY backup segment, never an ordinary child agent.
            for row in entries:
                row["conversation_id"] = root
                if cid != root:
                    row["backup_segment"] = cid
                records.append(row)
    if not checksums or not records:
        raise ValueError("no verified AGY backups")
    return {
        "archives": checksums,
        "rows": records,
        "present": sorted(present),
        "references": sorted(references - present),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--pipe", action="store_true", help="send private hashes to importer")
    args = parser.parse_args()
    if args.pipe and sys.stdout.isatty():
        parser.error("redirect to the owner importer, never to the terminal")
    inventory = scan(args.folder)
    if args.pipe:
        json.dump(inventory, sys.stdout, separators=(",", ":"))
    else:
        print(json.dumps({k: len(v) for k, v in inventory.items()}))


if __name__ == "__main__":
    main()
