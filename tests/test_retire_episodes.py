"""The normal service can retire legacy episodes without rewriting the dialogue graph."""

import hashlib
import sqlite3
import time
from contextlib import closing

import pytest

from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.vault import VaultError
from scripts.retire_episodes import CONTEXT, prepare, run

from .conftest import OWNER_TOKEN, auth_header
from .test_episode_threads import add, save


def seed(owner):
    now = time.time()
    for i in range(3):
        add(owner, f"e{i}", now - 10 + i, step=i * 3)
    save(owner, "old", ["e0", "e1"])
    save(owner, "other", ["e2"])
    for i in range(2):
        owner.record_fact(
            source="episode:old",
            topic="设备",
            text="计划采用 DX4600",
            fact_id=f"f{i}",
            evidence_event_ids=[f"e{i}"],
            entities=["DX4600"],
            supersede_id="f0" if i else None,
        )
    owner.record_fact(source="manual", topic="另一条", text="手记", fact_id="manual")


def plan(owner):
    with closing(owner._connect(readonly=True)) as db:
        db.execute("PRAGMA query_only=ON")
        data = prepare(db, owner.vault)
        return data, hashlib.sha256(data).hexdigest()


def rows(owner, table):
    with closing(owner._connect(readonly=True)) as db:
        return [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]


def test_disposable_rebuild_keeps_migrated_facts_in_the_generated_group(service):
    from scripts.assess_entity_rebuild import _keep_direct_facts, read_facts, rescan_prior

    owner = service.owner
    seed(owner)
    packet, sha = plan(owner)
    run(owner, packet, sha, "apply")
    with closing(owner._connect(readonly=True)) as db:
        previous = read_facts(db, owner.vault)
        assert rescan_prior(db, owner, previous)["direct_checked"] == 1
    _keep_direct_facts(owner)
    with closing(owner._connect(readonly=True)) as db:
        assert [f["id"] for f in read_facts(db, owner.vault)] == ["manual"]
        assert {r[0] for r in db.execute("SELECT id FROM trial_prior_facts")} == {"f0", "f1"}


def test_provenance_patch_and_undo_only_touch_sealed_rows(service):
    o = service.owner
    seed(o)
    frozen = {
        t: rows(o, t)
        for t in (
            "semantic_facts",
            "episodes",
            "episode_evidence",
            "events",
            "fact_entities",
            "fact_links",
            "fact_evidence",
        )
    }
    packet, sha = plan(o)
    assert b"DX4600" not in packet
    assert not run(o, packet, sha, "check")["retired"]
    add(o, "incoming", time.time())
    updated_events = rows(o, "events")
    cursor = o.cursor()
    applied = run(o, packet, sha, "apply")
    assert applied == dict(
        changed=True, retired=True, facts=2, references=3, episodes=2, cursor=cursor + 1
    )
    assert run(o, packet, sha, "apply")["changed"] is False
    assert o.cursor() == cursor + 1
    assert not rows(o, "episodes") and not rows(o, "episode_evidence")
    for t in ("fact_links", "fact_evidence", "fact_entities"):
        assert frozen[t] == rows(o, t)
    for a, b in zip(frozen["semantic_facts"], rows(o, "semantic_facts"), strict=True):
        if a[0] == "manual":
            assert a == b
        else:
            assert b[2].startswith("events:legacy_")
            assert a[:2] + a[3:5] + a[6:] == b[:2] + b[3:5] + b[6:]
            ctx = "owner-memory:e:" + a[0]
            assert o.vault.open(ctx, b[5]) == {**o.vault.open(ctx, a[5]), "source": b[2]}
    assert run(o, packet, sha, "undo")["changed"]
    assert not run(o, packet, sha, "undo")["changed"]
    assert o.cursor() == cursor + 2
    assert updated_events == rows(o, "events")
    for t in frozen.keys() - {"events"}:
        assert rows(o, t) == frozen[t]


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM fact_evidence WHERE fact_id='f0'",
        "UPDATE fact_evidence SET event_id='e2' WHERE fact_id='f0'",
        "DELETE FROM episode_evidence WHERE episode_id='other'",
        "UPDATE semantic_facts SET source='episode:absent' WHERE id='f1'",
        "INSERT INTO meta_state VALUES ('pending_episode_extraction','pending')",
    ],
)
def test_incomplete_or_moved_evidence_never_commits(service, mutation):
    o = service.owner
    seed(o)
    data, sha = plan(o)
    with closing(o._connect()) as db:
        db.execute(mutation)
    cur = o.cursor()
    with pytest.raises(ValueError):
        plan(o)
    with pytest.raises(ValueError):
        run(o, data, sha, "apply")
    assert len(rows(o, "episodes")) == 2 and o.cursor() == cur


def test_reject_changed_plan_new_summary_and_rollback_after_fact_edit(service):
    o = service.owner
    seed(o)
    data, sha = plan(o)
    with pytest.raises(ValueError, match="plan_hash"):
        run(o, data, "0" * 64, "apply")
    altered = data[:-30] + b"!"
    with pytest.raises(VaultError):
        run(o, altered, hashlib.sha256(altered).hexdigest(), "apply")
    tampered = o.vault.open(CONTEXT, data)
    tampered["patches"][1][2] = tampered["before"]["facts"][1][2]
    altered = o.vault.seal(CONTEXT, tampered)
    with pytest.raises(ValueError, match="source_patch"):
        run(o, altered, hashlib.sha256(altered).hexdigest(), "apply")
    service.s.conversation_summary_turns = 60
    with pytest.raises(ValueError, match="disable_episode"):
        run(o, data, sha, "apply")
    service.s.conversation_summary_turns = 0
    add(o, "e4", time.time())
    save(o, "another", ["e4"])
    with pytest.raises(ValueError, match="target_rows_changed"):
        run(o, data, sha, "apply")
    data, sha = plan(o)
    run(o, data, sha, "apply")
    o.record_fact(source="manual", topic="设备", text="更正", fact_id="f1")
    with pytest.raises(ValueError, match="target_rows_changed"):
        run(o, data, sha, "undo")
    assert not rows(o, "episodes")


def test_injected_failure_rolls_back_every_edit(service):
    o = service.owner
    seed(o)
    data, sha = plan(o)
    with closing(o._connect()) as db:
        db.execute("""CREATE TRIGGER fail BEFORE DELETE ON episodes BEGIN
        SELECT RAISE(ABORT,'simulated failure'); END""")
    prior = {
        t: rows(o, t) for t in ("meta_state", "episodes", "episode_evidence", "semantic_facts")
    }

    with pytest.raises(sqlite3.IntegrityError, match="simulated"):
        run(o, data, sha, "apply")
    assert prior == {t: rows(o, t) for t in prior}


async def test_default_excludes_legacy_data_before_indexing_and_window_selection(service):
    o = service.owner
    seed(o)
    assert not service.s.episodes_enabled
    r = service.retriever
    assert not any(key.startswith("episodes:") for key in r._get_snapshot(time.time()).docs)
    assert not (await r.recall("", layers=["episodes"]))["items"]
    assert not (await r.debug_search("混合批次", layers=["episodes"]))["results"]
    assert not any(job.layer == "episodes" for job in o.select_backfill_jobs(limit=100))
    g = MemoryDiagnostics(service).build_constellation_graph()
    assert "episode" not in g["counts"]["by_kind"] and not g["episode_threads"]
    assert sum(e["kind"] == "next_turn" for e in g["edges"]) == 2
    assert len(g["conversations"]) == 1
    assert o.get_episode("old") is not None
    assert "混合批次" not in o.render_notebook_markdown(include_index=True)
    assert not any(k.startswith("long_term/") for k in service.exporter.render_export_files())


def test_retirement_invalidates_hot_cache(service, client):
    o = service.owner
    seed(o)
    cur = o.cursor()
    data, sha = plan(o)
    run(o, data, sha, "apply")
    result = (
        client.get(
            "/v1/sync/hot-cache", headers=auth_header(OWNER_TOKEN), params={"since_cursor": cur}
        )
        .raise_for_status()
        .json()
    )
    assert result["full_snapshot"] and result["cursor"] == cur + 1
    assert result["recent_episodes"] == [] and result["server_stats"]["episodes_count"] == 0
    assert any(f["source"].startswith("events:legacy_") for f in result["recent_facts"])
