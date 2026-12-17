"""Offline recovery keeps logical AGY sessions distinct from their physical backup segments."""

import copy
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tarfile
from contextlib import closing

import pytest

from hakimi_memory.storage.agy_index import AgyIndex
from hakimi_memory.storage.conversations import read_conversation, read_turn_window
from hakimi_memory.vault import VaultError
from scripts.recover_agy_origins import PLAN, change, prepare, source_key, summary
from scripts.scan_agy_backups import scan, transcript
from tests.test_raw_conversations import graph

ROOT = "01234567-89ab-4567-1234-000000000001"
SEG = "01234567-89ab-4567-1234-000000000002"
REF = "01234567-89ab-4567-1234-000000000003"


def old(owner, cid, step, ts, *, user=None, answer=None):
    key = source_key(cid, step)
    eid = "mem_" + key[:32]
    owner.ingest_event(
        event_id=eid,
        dedupe_key=key,
        conversation_id="legacy_antigravity",
        source_client="antigravity_mac",
        timestamp_utc=ts,
        user_text=user or f"问题 {ts}",
        assistant_text=answer or f"回答 {ts}",
    )
    return owner.get_event(eid)


def position(ev, step, previous, segment=False):
    return dict(
        conversation_id=ROOT,
        timestamp=int(ev["timestamp_epoch"]),
        verbatim_sha256=ev["verbatim_sha256"],
        user_step=step,
        assistant_step=step + 1,
        previous_user_step=previous,
        earlier_reply=False,
        **({"backup_segment": SEG} if segment else {}),
    )


def inventory(*rows):
    return dict(archives=["f" * 64], present=[ROOT, SEG], references=[REF], rows=rows)


def test_insert_only_segment_and_source_keys_are_independent_of_overlapping_parent_steps(service):
    owner = service.owner
    a = old(owner, ROOT, 0, 100)
    b = old(owner, ROOT, 8, 104, user="继续吧")
    c = old(owner, SEG, 0, 101)
    d = old(owner, SEG, 8, 105, user="继续吧")
    e = old(owner, REF, 0, 110)
    f = old(owner, REF, 4, 114)
    source = inventory(
        position(a, 0, -1), position(b, 8, 0), position(c, 0, -1, True), position(d, 8, 0, True)
    )
    plan = prepare(owner, source, step_limit=12)
    assert summary(plan)["proof"] == {"transcript": 2, "segment": 2, "source_key": 2}
    cipher = owner.vault.seal(PLAN, plan)
    assert ROOT.encode() not in cipher and SEG.encode() not in cipher
    assert "问题" not in json.dumps(plan, ensure_ascii=False)
    assert change(owner, plan, "verify")["pending"] == 6
    assert change(owner, owner.vault.open(PLAN, cipher), "apply")["changed"] == 6
    assert change(owner, plan, "apply")["changed"] == 0
    assert not prepare(owner, source, step_limit=12)["entries"]
    chain, latest = read_conversation(owner, a["id"])
    assert [x["id"] for x in latest] == [x["id"] for x in (a, b, c, d)]
    assert chain.linked == [False, True, False, True]
    assert [x["id"] for x in read_turn_window(owner, d["id"])["items"]] == [c["id"], d["id"]]
    data = graph(service)
    assert ROOT not in json.dumps(data) and SEG not in json.dumps(data)
    path = next(p for p in data["conversations"] if p["id"] == chain.id)
    assert path["turns"][2]["segment_start"] and not path["turns"][2]["linked"]
    assert not any(t.get("archive_only") for t in path["turns"])
    stored = next(p for p in data["conversations"] if p["id"] != chain.id)
    assert all(t["archive_only"] for t in stored["turns"])
    assert read_turn_window(owner, f["id"])["archive_only"]
    edge = next(k for k in data["edges"] if k["target"] == "event:" + f["id"])
    assert edge["meta"]["archived"] and edge["relation"] == "后续存档"
    view = AgyIndex(owner).refresh()
    assert view.turns[b["id"]].context.event_ids == (a["id"],)
    assert view.turns[d["id"]].context.event_ids == (c["id"],)
    assert view.turns[f["id"]].position.reply is None
    assert view.turns[e["id"]].position.previous == -1
    assert change(owner, plan, "undo")["changed"] == 6
    assert change(owner, plan, "undo")["changed"] == 0
    assert owner.get_event(a["id"]) == a and read_conversation(owner, a["id"]) is None


def test_skips_duplicate_text_mismatched_segments_and_ambiguous_manifests(service):
    o = service.owner
    a = old(o, ROOT, 0, 100)
    b = old(o, SEG, 0, 100)
    c = old(o, SEG, 2, 110)
    d = old(o, ROOT, 6, 101)
    e = old(o, REF, 5, 103)
    packet = inventory(
        position(a, 0, -1),
        position(b, 0, -1, True),
        position(c, 4, -1, True),
        position(d, 6, -1),
        position(d, 7, -1),
    )
    assert not prepare(o, packet, step_limit=12)["entries"]
    assert read_conversation(o, e["id"]) is None


def test_rejects_changed_plan_and_new_ambiguity_in_one_transaction(service):
    o = service.owner
    a, b = old(o, ROOT, 0, 101), old(o, ROOT, 2, 103)
    packet = inventory(position(a, 0, -1), position(b, 2, 0))
    plan = prepare(o, packet, step_limit=3)
    tampered = copy.deepcopy(plan)
    tampered["entries"][1]["blob"] = plan["entries"][0]["blob"]
    with pytest.raises(VaultError):
        change(o, tampered, "apply")
    old(o, SEG, 2, 103)
    with pytest.raises(ValueError, match="ambiguity"):
        change(o, plan, "apply")
    with closing(o._connect(readonly=True)) as db:
        assert not db.execute("SELECT event_id FROM agy_origins").fetchall()


def test_undo_cannot_delete_another_binding(service):
    o = service.owner
    ev = old(o, ROOT, 0, 101)
    packet = inventory(position(ev, 0, -1))
    first = prepare(o, packet)
    second = prepare(o, packet)
    assert change(o, second, "apply")["changed"] == 1
    with pytest.raises(ValueError, match="conflicting"):
        change(o, first, "undo")
    assert change(o, second, "verify")["pending"] == 0


def log(*events):
    return b"".join(
        (
            json.dumps(
                dict(
                    type=kind,
                    step_index=i,
                    status="DONE",
                    created_at=f"2026-12-01T14:00:{i:02d}Z",
                    content=text,
                    **extras,
                )
            )
            + "\n"
        ).encode()
        for i, (kind, text, extras) in enumerate(events)
    )


def test_earlier_replies_tools_and_cancellations_do_not_supply_predecessors():
    data = log(
        ("USER_INPUT", "<USER_REQUEST>任务</USER_REQUEST>", {}),
        ("PLANNER_RESPONSE", "第一条", {}),
        ("PLANNER_RESPONSE", "工具调用", {"tool_calls": [{}]}),
        ("PLANNER_RESPONSE", "最终", {}),
        ("USER_INPUT", "下一条", {}),
        ("PLANNER_RESPONSE", "撤销", {}),
        ("CANCELED", "", {}),
        ("USER_INPUT", "重新开始", {}),
        ("PLANNER_RESPONSE", "已完成", {}),
    )
    rows = transcript(io.BytesIO(data), set())
    assert [r["assistant_step"] for r in rows] == [1, 3, 5, 8]
    assert [r["earlier_reply"] for r in rows] == [True, False, True, False]
    assert [r["previous_user_step"] for r in rows] == [-1, -1, 0, -1]
    assert "任务" not in json.dumps(rows, ensure_ascii=False)


@pytest.mark.skipif(not shutil.which("zstd"), reason="requires the NAS zstd program")
def test_streaming_archive_requires_pair_of_manifest_and_sqlite_parent_proofs(tmp_path):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for cid, kind in [(ROOT, 4), (SEG, 22), (REF, 4)]:
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("CREATE TABLE trajectory_meta(cascade_id,trajectory_type)")
                db.execute("CREATE TABLE parent_references(data)")
                db.execute("INSERT INTO trajectory_meta VALUES(?,?)", (cid, kind))
                if cid != ROOT:
                    db.execute("INSERT INTO parent_references VALUES(?)", (ROOT.encode(),))
                db.commit()
                payload = db.serialize()
            transcript_bytes = log(("USER_INPUT", "唯一提问", {}), ("PLANNER_RESPONSE", cid, {}))
            for name, data in [
                (f"conversations/{cid}.db", payload),
                (f"brain/{cid}/.system_generated/logs/transcript_full.jsonl", transcript_bytes),
                ("../forbidden", "不得解压".encode()),
            ]:
                file = tarfile.TarInfo(name)
                file.size = len(data)
                tf.addfile(file, io.BytesIO(data))
    path = tmp_path / "antigravity_conversations_example.tar.zst"
    path.write_bytes(subprocess.check_output(["zstd", "-c"], input=raw.getvalue()))
    checksum = path.with_name(path.name + ".sha256")
    checksum.write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    manifest = tmp_path / "archive_manifest_example.json"
    manifest.write_text(
        json.dumps({"archiveFamilies": [{"rootId": ROOT, "memberIds": [ROOT, SEG, REF]}]})
    )
    data = scan(tmp_path)
    assert [r.get("backup_segment") for r in data["rows"]] == [None, SEG]
    assert not (tmp_path.parent / "forbidden").exists()
    assert "唯一提问" not in json.dumps(data, ensure_ascii=False)
    checksum.write_text("0" * 64)
    with pytest.raises(ValueError, match="checksum"):
        scan(tmp_path)
