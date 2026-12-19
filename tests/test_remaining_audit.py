"""The new blind review never repurposes the original sample or sends permanent IDs."""

import copy
import json

import pytest

from hakimi_memory.vault import Vault, VaultError
from scripts.agy_raw_audit import AGY
from scripts.audit_remaining_facts import (
    DOMAIN,
    batches_for,
    collect,
    evaluate,
    exchange,
    make_queue,
)
from scripts.neon_exchange import filename


def cases():
    return {
        f"internal_key_{i}": dict(
            claim=f"选择方案{i}",
            names=["展厅"],
            evidence=[dict(date="2026-12-16", user="展厅" + ("方案" * n), assistant="收到")],
        )
        for i, n in enumerate([1, 1, 2, 3, 4, 10, 24, 26, 101])
    }


def receipt(job):
    return dict(
        backend="agy-cli",
        model=AGY,
        level="XHIGH",
        result=dict(
            results=[
                dict(case=case["case"], ground="full", voice="ok", labels="all", value="lasting")
                for case in json.loads(job["prompt"])["cases"]
            ]
        ),
        usage=dict(
            input_tokens=1, output_tokens=2, thinking_tokens=1, cache_read_tokens=0, total_tokens=3
        ),
    )


def test_deterministic_budget_and_disjoint_aliases():
    data = cases()
    batches = batches_for(data, budget=290)
    assert batches_for(dict(reversed(data.items())), budget=290) == batches
    assert all(len(batch) <= 4 for batch in batches)
    seen = set()
    for batch in batches:
        assert not seen.intersection(batch)
        for n, (fid, c) in enumerate(batch.items(), 1):
            assert c == dict(data[fid], case=f"C{n}")
        if len(batch) > 1:
            assert sum(len(json.dumps(data[k], ensure_ascii=False)) for k in batch) <= 290
        seen.update(batch)
    assert seen == data.keys()
    assert "internal_key_" not in json.dumps(make_queue(data, "snapshot", [])["tasks"])


def test_aggregate_uses_only_exact_complete_and_authenticated_grades(
    tmp_path, settings, monkeypatch
):
    from scripts import audit_remaining_facts as review

    v = Vault(settings.effective_encryption_key)
    h = type("H", (), {"s": settings, "vault": v})()
    data = cases()
    facts = {k: dict(entities=c["names"], category="decision") for k, c in data.items()}
    facts["internal_key_1"]["entities"] = ["展厅", "本机别名"]
    monkeypatch.setattr(review, "remaining", lambda *a: (data, facts))
    dest = tmp_path / "output"
    d = dest / "reviews/agy"
    d.mkdir(parents=True)
    args = tmp_path, dest, h, "digest"
    start = evaluate(*args, "prepare")
    assert start["proposed"] == 9 and start["partial_label_visibility"] == 1
    assert start == evaluate(*args, "prepare")
    queue = make_queue(data, "digest", [])
    assert b"internal_key_" not in (dest / "queue.enc").read_bytes()
    with pytest.raises(ValueError, match="incomplete_receipts"):
        evaluate(*args, "collect")
    batch = exchange(dest, v, [], dict(action="pending", take=12, skip=[]))
    assert batch["missing"] == 3
    assert "internal_key_" not in json.dumps(batch, ensure_ascii=False)
    for i, item in enumerate(batch["items"]):
        msg = dict(action="store", batch=i, binding=item["binding"], receipt=receipt(item["task"]))
        with pytest.raises(ValueError, match="unbound"):
            exchange(dest, v, [], dict(msg, binding="changed"))
        assert exchange(dest, v, [], msg) == exchange(dest, v, [], msg) == dict(saved=i)
        msg["receipt"]["usage"]["input_tokens"] = 42
        with pytest.raises(ValueError, match="conflicting_receipt"):
            exchange(dest, v, [], msg)
    assert not exchange(dest, v, [], dict(action="pending", take=12, skip=[]))["items"]
    result = evaluate(*args, "collect")
    assert evaluate(*args, "verify") == result
    assert result["usage"]["total_tokens"] == 9
    assert result["groups"]["decision"]["supported_named"] == 9
    assert v.open(DOMAIN + ":grades:digest", (dest / "grades.enc").read_bytes())["hidden"] == [
        "internal_key_1"
    ]
    wrong = copy.deepcopy(queue)
    wrong["ids"][0].reverse()
    with pytest.raises(ValueError, match="differs"):
        collect(dest, v, wrong, data, [])
    (d / filename(queue["tasks"][0])).write_bytes((d / filename(queue["tasks"][1])).read_bytes())
    with pytest.raises(VaultError):
        evaluate(*args, "verify")


def test_separate_output_and_oversized_cases(tmp_path):
    dest = tmp_path / "new"
    (dest / "reviews/agy").mkdir(parents=True)
    (dest / "vertex").mkdir()
    with pytest.raises(ValueError, match="mixed_backend"):
        exchange(dest, Vault(Vault.generate_key()), [], dict(action="pending", take=0, skip=[]))
    with pytest.raises(ValueError, match="oversized"):
        batches_for({"large": dict(claim="x" * 100001)})


def test_review_gate_reasons_are_disjoint_and_include_hidden_names():
    from scripts.prepare_reviewed_facts import PASS
    from scripts.screen_remaining_facts import select

    rows = dict(
        usable=PASS,
        conflict=PASS,
        local_alias=PASS,
        unknown=dict(PASS, ground="partial", voice="wrong"),
        wrong_person=dict(PASS, voice="wrong", labels="review"),
        incomplete=dict(PASS, labels="review"),
        progress=dict(PASS, value="temporary"),
    )
    chosen, counts = select(rows, {"local_alias"}, {"conflict", "another_review"})
    assert chosen == {"usable"}
    assert counts == {
        "reviewed": 7,
        "supported": 2,
        "conflicting": 1,
        "review_held": dict(unsupported=1, attribution=1, unverified_names=2, short_lived=1),
    }
    with pytest.raises(ValueError, match="unbound_labels"):
        select(rows, {"not_in_sample"}, set())
    with pytest.raises(ValueError, match="incomplete_grade"):
        select({"missing": {"ground": "full"}}, set(), set())


def test_requires_a_frozen_snapshot_with_no_journal(tmp_path, settings):
    from scripts.screen_remaining_facts import frozen

    current = tmp_path / "current.sqlite3"
    current.touch()
    with pytest.raises(ValueError, match="use_frozen_snapshot"):
        frozen(current, settings)
    current.chmod(0o400)
    frozen(current, settings)
    alias = tmp_path / "link"
    alias.symlink_to(current)
    with pytest.raises(ValueError, match="use_frozen_snapshot"):
        frozen(alias, settings)
    for ext in ("-wal", "-journal"):
        marker = tmp_path / (current.name + ext)
        marker.touch()
        with pytest.raises(ValueError, match="use_frozen_snapshot"):
            frozen(current, settings)
        marker.unlink()


async def test_screen_only_rechecks_new_verified_rows_on_a_readonly_copy(
    service, tmp_path, monkeypatch
):
    import hashlib
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from scripts import screen_remaining_facts as audit
    from scripts.prepare_reviewed_facts import PASS

    current = tmp_path / "frozen.sqlite3"
    with (
        closing(service.owner._connect(readonly=True)) as db,
        closing(sqlite3.connect(current)) as dst,
    ):
        db.backup(dst)
    current.chmod(0o400)
    before = hashlib.sha256(current.read_bytes()).digest()
    h = SimpleNamespace(vault=service.vault)
    monkeypatch.setattr(audit, "open_history", lambda *_: (h, "digest"))
    facts = {k: {} for k in ("old", "good", "local", "conflict")}
    prior = dict(reviewed=1, supplement=4)
    monkeypatch.setattr(audit, "reviewed", lambda *_: (facts, {"old"}, {"conflict"}, prior))

    def verify(*args):
        assert args[-1] == "verify"
        return {"count": 3}

    monkeypatch.setattr(audit, "evaluate", verify)
    grade = dict(
        verdicts={"good": PASS, "local": PASS, "conflict": PASS},
        hidden=["local"],
        report={"count": 3},
    )
    target = tmp_path / "grades.enc"
    target.write_bytes(h.vault.seal(DOMAIN + ":grades:digest", grade))

    async def inspect(root, history, digest, db, rows, good, veto, counts):
        assert good == {"good"} and veto == {"conflict"} and history is h
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM events")
        return [], {}, dict(counts, held={"check_number": 1}, eligible=0)

    monkeypatch.setattr(audit, "screen_approved", inspect)
    trial_settings = service.s.model_copy(update={"embedding_model": audit.MODEL})
    result = await audit.assess(tmp_path, tmp_path, current, trial_settings)
    assert result["reviewed"] == 3 and result["held"] == {"check_number": 1}
    assert result["supported"] == 2 and result["conflicting"] == 1
    assert "good" not in json.dumps(result)
    assert hashlib.sha256(current.read_bytes()).digest() == before
    prior["supplement"] += 1
    with pytest.raises(ValueError, match="review_scope_changed"):
        await audit.assess(tmp_path, tmp_path, current, trial_settings)


async def test_parallel_cli_uses_one_queue_and_bounds_concurrent_receipts(monkeypatch):
    import threading
    import time

    from scripts import agy_raw_audit as cli

    workers = 20
    group = threading.Barrier(workers, timeout=10)
    lock = threading.Lock()
    dispatched, saved = [], []
    writing = peak = 0

    def run(job):
        with lock:
            dispatched.append(job["batch"])
        if job["batch"] < workers:
            group.wait()
        return dict(result={"results": [1]}, usage={})

    def transport(message):
        nonlocal peak, writing
        if message["action"] == "pending":
            return dict(
                items=[dict(task=dict(batch=i), binding=str(i)) for i in range(43)],
                missing=43,
            )
        index = message["batch"]
        assert message["binding"] == str(index)
        with lock:
            writing += 1
            peak = max(peak, writing)
        time.sleep(0.005)
        with lock:
            saved.append(index)
            writing -= 1
        return dict(saved=index)

    monkeypatch.setattr(cli, "START_INTERVAL", 0)
    monkeypatch.setattr(cli, "run_cli", run)
    monkeypatch.setattr(cli, "remote", transport)
    await cli.mac(43, workers, [])
    assert sorted(dispatched) == sorted(saved) == list(range(43))
    assert 1 <= peak <= 2
    with pytest.raises(ValueError, match="invalid_worker_count"):
        await cli.mac(43, workers + 1, [])


async def test_pause_saves_inflight_response_and_resume_skips_it(tmp_path, settings, monkeypatch):
    from scripts import agy_raw_audit as cli
    from scripts import audit_remaining_facts as review

    v = Vault(settings.effective_encryption_key)
    h = type("H", (), {"s": settings, "vault": v})()
    data = cases()
    facts = {k: dict(entities=c["names"], category="decision") for k, c in data.items()}
    monkeypatch.setattr(review, "remaining", lambda *a: (data, facts))
    dest = tmp_path / "output"
    (dest / "reviews/agy").mkdir(parents=True)
    evaluate(tmp_path, dest, h, "digest", "prepare")
    pause = dest / "pause"
    submitted = []

    def run(job):
        if not submitted:
            pause.touch()
        submitted.append(job["batch"])
        return receipt(job)

    monkeypatch.setattr(cli, "run_cli", run)
    monkeypatch.setattr(cli, "remote", lambda msg: exchange(dest, v, [], msg))
    await cli.mac(3, 1, [])
    assert submitted == [0]
    with pytest.raises(ValueError, match="queue_paused"):
        await cli.mac(3, 1, [])
    pause.unlink()
    await cli.mac(3, 1, [])
    assert submitted == [0, 1, 2]
    assert evaluate(tmp_path, dest, h, "digest", "collect")["distinct"] == len(data)


async def test_refuses_duplicate_work_before_starting_cli(monkeypatch):
    from scripts import agy_raw_audit as cli

    entry = dict(task=dict(batch=7), binding="duplicate")
    monkeypatch.setattr(cli, "remote", lambda msg: dict(items=[entry, entry], missing=2))
    monkeypatch.setattr(cli, "run_cli", lambda *_: pytest.fail("Unexpected CLI request"))
    with pytest.raises(ValueError, match="duplicate_assignment"):
        await cli.mac(2, 2, [])


async def test_limited_cli_stops_new_batches_but_saves_inflight_results(monkeypatch):
    import threading

    from scripts import agy_raw_audit as cli

    group = threading.Barrier(3, timeout=10)
    stopped = threading.Event()
    stored, assigned = [], []

    def run(job):
        index = job["batch"]
        assigned.append(index)
        group.wait()
        if index == 0:
            raise RuntimeError("cli_limit")
        assert stopped.wait(10)
        return dict(result={"results": [1]}, usage={})

    def transport(message):
        if message["action"] == "pending":
            return dict(
                items=[dict(task=dict(batch=i), binding=str(i)) for i in range(25)],
                missing=25,
            )
        stored.append(message["batch"])
        return dict(saved=message["batch"])

    def event(**data):
        if data["event"] == "failed":
            assert data["code"] == "cli_limit"
            stopped.set()

    monkeypatch.setattr(cli, "remote", transport)
    monkeypatch.setattr(cli, "run_cli", run)
    monkeypatch.setattr(cli, "emit", event)
    with pytest.raises(SystemExit) as outcome:
        await cli.mac(25, 20, [])
    assert outcome.value.code == 2
    assert stopped.is_set()
    assert sorted(assigned) == [0, 1, 2]
    assert sorted(stored) == [1, 2]


def test_retry_notices_never_approve_a_receipt_or_hide_tools():
    from scripts.agy_raw_audit import parse_cli

    def stream(*steps):
        return "\n".join(
            map(
                json.dumps,
                [
                    dict(event="init", init=dict(model=AGY, permission_mode="strict")),
                    *(dict(event="step_update", step_update=step) for step in steps),
                    dict(event="result", result=dict(status="SUCCESS")),
                ],
            )
        )

    retry = dict(step_type="error", message="503 unavailable")
    with pytest.raises(ValueError, match="cli_retried"):
        parse_cli({}, stream(retry))
    with pytest.raises(RuntimeError, match="cli_limit"):
        parse_cli({}, stream(dict(step_type="error", message="429 rate limit")))
    with pytest.raises(ValueError, match="unexpected_cli_tool"):
        parse_cli({}, stream(retry, dict(step_type="tool_call")))


async def test_rejected_case_does_not_drop_remaining_independent_reviews(monkeypatch):
    from scripts import agy_raw_audit as cli

    saved = []

    def run(job):
        if job["batch"] == 1:
            raise ValueError("cli_retried")
        return dict(result={"results": [1]}, usage={})

    def transport(msg):
        if msg["action"] == "pending":
            return dict(
                items=[dict(task=dict(batch=i), binding=str(i)) for i in range(4)], missing=4
            )
        saved.append(msg["batch"])
        return dict(saved=msg["batch"])

    monkeypatch.setattr(cli, "remote", transport)
    monkeypatch.setattr(cli, "run_cli", run)
    with pytest.raises(SystemExit) as outcome:
        await cli.mac(4, 1, [])
    assert outcome.value.code == 2
    assert saved == [0, 2, 3]
