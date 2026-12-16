"""Offline rehearsal, rollback and fail-closed checks for approved Zone 2 additions."""

import hashlib
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, VaultError, pack_semantic_vector
from scripts.apply_reviewed_facts import CONTEXT, guard, ids_of, run
from scripts.assess_entity_rebuild import Proposed
from scripts.prepare_reviewed_facts import check_paths, materialize, screen
from scripts.rebuild_owner_entities import Batch


def seal(owner, plan):
    payload = owner.vault.seal(CONTEXT, plan)
    return payload, hashlib.sha256(payload).hexdigest()


@pytest.fixture
def rollout(settings, tmp_path):
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    owner.initialize()
    owner.record_fact(fact_id="direct", source="manual", topic="Original", text="keep me")
    safe = {}
    proposals = []
    vectors = {}
    for i in range(7):
        eid = f"e{i}"
        when = 1_755_001_300.0 + i
        owner.ingest_event(
            event_id=eid,
            dedupe_key=f"ev-{i}",
            source_client="antigravity_mac",
            conversation_id="private",
            user_text=f"AsterLab uses option {i}.",
            assistant_text="ok",
            timestamp_utc=when,
            archive_state="archived",
        )
        safe[eid] = {
            "timestamp_epoch": when,
            "timestamp_utc": "2025-08-12T10:00:00Z",
            "archive_state": "archived",
            "dialogue": {"user": f"AsterLab uses option {i}.", "assistant": "ok"},
        }
        row = dict(
            source="events:raw_" + "a" * 24,
            category="decision",
            topic=f"Choice {i}",
            text=f"AsterLab uses option {i}.",
            evidence_event_ids=[eid],
            tags=["design"],
            entities=["AsterLab"],
            entity_origins={"AsterLab": {"kind": "mention", "evidence_event_ids": [eid]}},
            dedupe_key=f"approved-{i}",
            supersedes_topic=None,
        )
        p = Proposed(Batch(i, "demo", "archived", []), row, 0)
        proposals.append(p)
        vectors[p.key] = pack_semantic_vector(
            [0.0] * i + [1.0] + [0.0] * (settings.embedding_dim - i - 1)
        )
    h = SimpleNamespace(
        safe=safe, s=settings, sessions={e: "private" for e in safe}, runs={e: 0 for e in safe}
    )
    clone = OwnerStore(
        settings.model_copy(update={"memory_data_dir": tmp_path / "isolated"}), owner.vault
    )
    clone.initialize()
    with closing(owner._connect(readonly=True)) as src, closing(clone._connect()) as dst:
        before = guard(src, set())
        src.backup(dst)
    plan = materialize(clone, h, proposals, vectors, before)
    assert [len(ids_of(batch)) for batch in plan["batches"]] == [5, 2]
    payload, sha = seal(owner, plan)
    return owner, plan, payload, sha, h, proposals


def test_batches_are_exact_idempotent_and_surgically_reversible(rollout):
    owner, plan, payload, sha, h, _ = rollout
    start = owner.cursor()
    assert b"AsterLab" not in payload
    assert run(owner, payload, sha, "check", 1)["facts"] == 1
    with pytest.raises(ValueError, match="out_of_order"):
        run(owner, payload, sha, "apply", 2)
    r = run(owner, payload, sha, "apply", 1)
    assert (r["changed"], r["covered"], r["facts"], r["edges"], r["cursor"]) == (
        5,
        5,
        6,
        5,
        start + 1,
    )
    assert run(owner, payload, sha, "apply", 1)["changed"] == 0 and owner.cursor() == start + 1
    # An unrelated conversation arriving between batches must survive apply and undo.
    owner.ingest_event(
        event_id="new", dedupe_key="new", user_text="a new message", assistant_text="ok"
    )
    assert run(owner, payload, sha, "apply", 2)["facts"] == 8
    for b in plan["batches"]:
        for fid in ids_of(b):
            f = owner.get_fact(fid)
            assert f["vector_kind"] == "semantic" and f["entities"] == ["AsterLab"]
            eid = f["evidence_event_ids"][0]
            assert (
                f["created_at"]
                == f["updated_at"]
                == f["valid_from"]
                == h.safe[eid]["timestamp_epoch"]
            )
    with pytest.raises(ValueError, match="reverse_batch_order"):
        run(owner, payload, sha, "undo", 1)
    assert run(owner, payload, sha, "undo", 2)["changed"] == -2
    assert run(owner, payload, sha, "undo", 2)["changed"] == 0
    assert run(owner, payload, sha, "undo", 1)["facts"] == 1
    with closing(owner._connect(readonly=True)) as db:
        assert guard(db, set()) == plan["guard"]
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 8
    assert owner.get_fact("direct")["text"] == "keep me"


@pytest.mark.parametrize("drift", ["amendment", "new_fact", "archived"])
def test_recheck_live_graph_and_corrections_each_batch(rollout, drift):
    owner, _, payload, sha, _, _ = rollout
    run(owner, payload, sha, "apply", 1)
    if drift == "amendment":
        owner.add_amendment("e5", kind="correction", content="Correction to the statement")
    elif drift == "new_fact":
        owner.record_fact(fact_id="after", source="manual", topic="AsterLab", text="Newer decision")
    else:
        owner.ingest_event(
            event_id="new", user_text="Another", assistant_text="yes", archive_state="archived"
        )
    before = owner.cursor()
    with pytest.raises(ValueError, match="history_changed"):
        run(owner, payload, sha, "apply", 2)
    assert owner.cursor() == before
    assert run(owner, payload, sha, "undo", 1)["changed"] == -5
    if drift == "new_fact":
        assert owner.get_fact("after")["text"] == "Newer decision"


def test_reject_tamper_wrong_model_and_preexisting_id(rollout):
    owner, plan, payload, sha, _, _ = rollout
    with pytest.raises(ValueError, match="wrong_plan_digest"):
        run(owner, payload, "0" * 64, "apply", 1)
    bogus = b"bad"
    with pytest.raises(VaultError):
        run(owner, bogus, hashlib.sha256(bogus).hexdigest(), "apply", 1)
    plan["embedding"][1] += 1
    with pytest.raises(ValueError, match="embedding_config"):
        run(owner, *seal(owner, plan), "apply", 1)
    plan["embedding"][1] -= 1
    fid = ids_of(plan["batches"][0])[0]
    owner.record_fact(source="manual", fact_id=fid, topic="Keep", text="untouched")
    with pytest.raises(ValueError, match="partial_or_changed"):
        run(owner, payload, sha, "apply", 1)
    assert owner.get_fact(fid)["text"] == "untouched"


def test_fail_in_middle_does_not_increment_cursor_or_partially_insert(rollout):
    owner, plan, payload, sha, _, _ = rollout
    first = ids_of(plan["batches"][0])
    with closing(owner._connect()) as db:
        db.execute(
            "CREATE TRIGGER fail_edges BEFORE INSERT ON fact_entities "
            "BEGIN SELECT RAISE(ABORT,'fail_insert'); END"
        )
    cursor = owner.cursor()
    with pytest.raises(sqlite3.IntegrityError, match="fail_insert"):
        run(owner, payload, sha, "apply", 1)
    assert owner.cursor() == cursor
    assert all(owner.get_fact(k) is None for k in first)
    assert run(owner, payload, sha, "check", 1)["completed"] == 0


@pytest.mark.parametrize("change", ["new_link", "updated", "evidence"])
def test_undo_cannot_remove_subsequently_used_or_edited_facts(rollout, change):
    owner, plan, payload, sha, _, _ = rollout
    run(owner, payload, sha, "apply", 1)
    fid = ids_of(plan["batches"][0])[0]
    with closing(owner._connect()) as db:
        if change == "new_link":
            db.execute("INSERT INTO fact_links VALUES ('direct',?,'related',1,42)", (fid,))
        elif change == "updated":
            db.execute("UPDATE semantic_facts SET heat=9 WHERE id=?", (fid,))
        else:
            db.execute("DELETE FROM fact_evidence WHERE fact_id=?", (fid,))
    with pytest.raises(ValueError, match="referenced|partial_or_changed"):
        run(owner, payload, sha, "undo", 1)
    assert owner.get_fact(fid) is not None


def test_number_verification_and_evidence_requirements(rollout):
    _, _, _, _, h, ps = rollout
    p = ps[0]
    assert screen(p, h, h, set(), set(), set()) is None
    assert screen(p, h, h, {"e0"}, set(), set()) == "covered_or_amended"
    assert screen(p, h, h, set(), set(), {"e0"}) == "covered_or_amended"
    assert screen(p, h, h, set(), {"choice0"}, set()) == "existing_topic_or_change"
    p.item["text"] = "AsterLab on 2025-08-12."
    assert screen(p, h, h, set(), set(), set()) is None
    p.item["text"] = "AsterLab on 2025-08-12 selected 92 colors."
    assert screen(p, h, h, set(), set(), set()) == "check_number"
    p.item["entity_origins"]["AsterLab"]["evidence_event_ids"] = ["e3"]
    assert screen(p, h, h, set(), set(), set()) == "unsupported_label"


def test_preparation_requires_a_readonly_standalone_copy(tmp_path, settings):
    live = settings.owner_db_path
    live.parent.mkdir(parents=True, exist_ok=True)
    live.touch(mode=0o400)
    dest = tmp_path / "new.enc"
    with pytest.raises(ValueError, match="frozen_copy"):
        check_paths(live, dest, settings)
    frozen = tmp_path / "frozen"
    frozen.touch(mode=0o600)
    with pytest.raises(ValueError, match="frozen_copy"):
        check_paths(frozen, dest, settings)
    frozen.chmod(0o400)
    check_paths(frozen, dest, settings)
    dest.touch()
    with pytest.raises(ValueError, match="frozen_copy"):
        check_paths(frozen, dest, settings)


def test_review_binding_vetoes_conflicts_from_any_variant(rollout, tmp_path, monkeypatch):
    import json

    from scripts import prepare_reviewed_facts as prep
    from scripts.compare_raw_history import VARIANTS

    owner, _, _, _, h, ps = rollout
    h.vault = owner.vault
    root = tmp_path / "audit"
    for name in ("results/final", "reviews", "benchmark"):
        (root / name).mkdir(parents=True)
    folder = root / "results/final"
    digest = "a" * 64
    (folder / "metrics.json").write_text(
        json.dumps({"snapshot_sha256": digest, "extraction": {"partial": False}})
    )
    ids = [p.key for p in ps]
    pool = set(ids[:-1])
    facts = {p.key: p.item for p in ps}
    scopes = dict(baseline=set(), rebuilt=set(ids), dedup=pool, supplement=pool)
    monkeypatch.setattr(prep, "load_auto", lambda *_: (facts, scopes))
    (folder / "selection.enc").write_bytes(
        h.vault.seal("raw-selection:" + digest, {"accepted": {"supplement": sorted(pool)}})
    )
    cases, samples, stats = prep.fact_cases(facts, scopes, h)
    grades = {k: dict(prep.PASS) for k in cases}
    grades[ids[2]]["ground"] = "partial"
    grades[ids[3]]["voice"] = "unsure"
    grades[ids[4]]["value"] = "temporary"
    grades[ids[5]]["labels"] = "review"
    # The conflicting claim appears only in the full replay's top three.
    data = {
        "cases": [
            dict(kind="rewrite", group="recent", target="e0", query="Which option?", answer="0")
        ],
        "results": {
            n: [
                dict(
                    candidates=([ids[1]] if n == "rebuilt" else []),
                    events_order=[],
                    mixed={},
                    events={},
                    facts={},
                )
            ]
            for n in VARIANTS
        },
    }
    (root / "benchmark/final.enc").write_bytes(h.vault.seal("retrieval-runs:" + digest, data))
    _, groups, _ = prep.answer_cases(data, facts, h)
    answers = {"0": {"full": [], "conflict": groups["0"]["rebuilt"], "valid": True}}
    for name, labels, verdicts, report in (
        ("facts", samples, grades, prep.quality_report(samples, stats, grades)),
        ("answers", groups, answers, prep.paired_report(groups, answers, data)),
    ):
        path = root / "reviews" / ("final-" + name)
        path.with_suffix(".enc").write_bytes(
            h.vault.seal(path.name + ":" + digest, {"groups": labels, "verdicts": verdicts})
        )
        path.with_suffix(".json").write_text(json.dumps(report))
    _, chosen, blocked, report = prep.reviewed(root, h, digest)
    assert chosen == {ids[0]} and blocked == {ids[1]}
    assert report == dict(supplement=6, reviewed=6, supported=2, conflicting=1)
    (root / "reviews/final-answers.json").write_text("{}")
    with pytest.raises(ValueError, match="changed_review"):
        prep.reviewed(root, h, digest)
