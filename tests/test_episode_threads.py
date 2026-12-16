"""Session paths are derived from evidence. They must never reassign historical turns."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.pipeline.archiver import EpisodeArchiver
from hakimi_memory.pipeline.fact_extractor import FactExtractor
from hakimi_memory.storage.agy_index import import_origins
from hakimi_memory.storage.archive_plan import plan_archive

from .test_inspector_and_diagnostics import INSPECTOR_TOKEN, _make_service, _make_settings

MAC = "antigravity_mac"
CLOUD = "antigravity_cloud"


@pytest.fixture
def service(tmp_path, vault_key):
    settings = _make_settings(tmp_path, vault_key).model_copy(update={"agy_index_enabled": False})
    return _make_service(settings)


def add(
    owner,
    eid,
    ts,
    cid="private-token-for-thread",
    step=None,
    source=MAC,
    previous=None,
    user=None,
    **kw,
):
    meta = {} if step is None else {"user_step": step, "assistant_step": step + 1}
    if previous is not None:
        meta["previous_user_step"] = previous
    owner.ingest_event(
        event_id=eid,
        user_text=user or "提问 " + eid,
        assistant_text="回答 " + eid,
        source_client=source,
        timestamp_utc=ts,
        conversation_id=cid,
        metadata=meta,
        **kw,
    )


def save(owner, name, ids, end=None):
    times = [owner.get_event(eid)["timestamp_epoch"] for eid in ids]
    owner.save_episode(
        episode_id=name,
        batch_id="batch-" + name,
        start_ts=min(times),
        end_ts=end or max(times),
        period="2026",
        month="2026-01",
        overview="混合批次的总览不应用于续段",
        bullets=["原始摘要"],
        evidence_event_ids=ids,
    )


def paths(service, **limits):
    service.s.conversation_summary_turns = 60
    g = MemoryDiagnostics(service).build_constellation_graph(compact_events=True, **limits)
    return g["episode_threads"], [e for e in g["edges"] if e["kind"] == "episode_thread"]


def ids(thread):
    return [[t["id"] for t in s["turns"]] for s in thread["segments"]]


def test_mixed_episodes_use_only_shared_evidence_no_cliques_or_plain_session_ids(service):
    owner = service.owner
    for i in range(4):
        add(owner, f"a{i}", 100 + i, step=i * 3)
    for i in range(2):
        add(owner, f"b{i}", 100 + i, source=CLOUD, step=i * 4)
        add(owner, f"c{i}", 100 + i, source="hermes", cid="another-secret")
    add(owner, "legacy", 105, cid="legacy_antigravity")
    add(owner, "legacy2", 107, cid="legacy_antigravity")
    add(owner, "unknown", 109, cid=" ")
    save(owner, "A", ["a0", "a1", "b0", "legacy", "unknown"])
    save(owner, "B", ["a2", "b1", "c0", "legacy2"])
    save(owner, "C", ["a3", "c1"])
    with closing(owner._connect(readonly=True)) as db:
        original = list(db.iterdump())
    threads, edges = paths(service)
    assert len(threads) == 3
    assert "private-token-for-thread" not in json.dumps(threads + edges)
    assert "another-secret" not in json.dumps(threads + edges)
    assert "提问" not in json.dumps(threads + edges)
    assert {t["source_badge"]: ids(t) for t in threads} == {
        "[AGY]": [["a0", "a1"], ["a2"], ["a3"]],
        "[AGY-Cloud]": [["b0"], ["b1"]],
        "[Hermes]": [["c0"], ["c1"]],
    }
    assert len(edges) == 3
    strong = [e for e in edges if e["directed"]]
    assert {(e["source"], e["target"]) for e in strong} == {
        ("episode:A", "episode:B"),
        ("episode:B", "episode:C"),
    }
    assert len(next(e for e in strong if e["source"] == "episode:A")["meta"]["threads"]) == 2
    assert all(e["relation"] == "同一会话" for e in edges if not e["directed"])
    # Limiting evidence has no effect on episode membership. No AGY semantic index needed.
    smaller, small_edges = paths(service, max_events=1)
    assert {t["id"] for t in smaller} == {t["id"] for t in threads}
    assert len(small_edges) == len(edges)
    with closing(owner._connect(readonly=True)) as db:
        assert original == list(db.iterdump())


def test_archive_window_never_bridges_a_missing_middle_or_exposes_future_turns(service):
    for i, end in enumerate([125, 110, 130]):
        add(service.owner, str(i), 100 + i * 10, step=i * 4)
        save(service.owner, chr(65 + i), [str(i)], end=end)
    hist, edges = paths(service, now=115)
    assert ids(hist[0]) == [["0"], ["1"]]
    assert len(edges) == 1 and list(edges[0]["meta"]["threads"].values()) == [110]
    threads, edges = paths(service, max_episodes=2)
    assert ids(threads[0]) == [["0"], ["2"]]
    assert threads[0]["segments"][1]["relation"] == "outside"
    assert not edges


@pytest.mark.parametrize(
    "steps,previous,split",
    [
        ([0, 0], None, False),
        ([0, 4], -1, False),
        ([0, 6], 3, False),
        ([0, 3, 6], None, True),
        ([0, None], None, False),
        ([0, 1], None, False),
    ],
)
def test_uncertain_order_is_never_drawn_as_a_confirmed_transition(service, steps, previous, split):
    o = service.owner
    for i, step in enumerate(steps):
        add(o, str(i), 100 + i, step=step, previous=previous if i == 1 else None)
    save(o, "A", ["0", "2"] if split else ["0"])
    save(o, "B", ["1"])
    threads, edges = paths(service)
    assert len(edges) == 1 and edges[0]["directed"] is False
    assert len(threads[0]["segments"]) == len(steps)


def test_legacy_origin_requires_authenticated_identity_and_no_cross_zone_graph(service):
    owner = service.owner
    bindings = []
    for eid, step, prev in [("one", 0, -1), ("two", 4, 0), ("three", 8, 4)]:
        identity = json.dumps(
            ["antigravity", "hidden-session", f"step:{step}"], separators=(",", ":")
        )
        add(
            owner,
            eid,
            100 + step,
            cid="legacy_short_term",
            dedupe_key=hashlib.sha256(identity.encode()).hexdigest(),
        )
        ev = owner.get_event(eid)
        bindings.append(
            dict(
                source_client=MAC,
                conversation_id="hidden-session",
                user_step=step,
                archive_only=True,
                previous_user_step=prev,
                timestamp=int(ev["timestamp_epoch"]),
                verbatim_sha256=ev["verbatim_sha256"],
            )
        )
    save(owner, "ep1", ["one"])
    save(owner, "ep2", ["two"])
    assert paths(service) == ([], [])
    assert import_origins(owner, bindings)["recovered"] == 3
    threads, edges = paths(service)
    assert ids(threads[0]) == [["one"], ["two"]] and edges[0]["directed"]
    plan = plan_archive(owner, threshold=4, size=2, force=True)
    assert plan.previous_episode == "ep2" and [e["id"] for e in plan.previous_turns] == ["two"]
    with TestClient(create_inspector_app(service.s, service=service)) as c:
        url = "/api/graph/constellation?compact_events=true"
        assert c.get(url).status_code == 401
        data = c.get(url, headers={"Authorization": f"Bearer {INSPECTOR_TOKEN}"}).json()
        assert data["episode_threads"] == threads
        assert "hidden-session" not in json.dumps(data["episode_threads"])


class Router:
    """Validate the actual prompt structure and never contact a provider."""

    def __init__(self):
        self.calls = []
        self.hallucinate = None
        self.stop_on = None

    async def generate_json(self, **kw):
        job = kw["job_id"]
        value = json.loads(kw["user_prompt"])
        self.calls.append((kw["system_prompt"], value))
        if self.stop_on and job.startswith(self.stop_on):
            raise asyncio.CancelledError()
        if "events" in value:
            ids = [event["id"] for event in value["events"]]
            if len(ids) < 3:
                assert "1..5 objects" in kw["system_prompt"]
            data = {
                "overview": "本段摘要",
                "overview_evidence_ids": self.hallucinate or ids,
                "bullets": [{"text": "新要点", "evidence_ids": ids} for _ in range(3)],
                "tags": ["测试"],
            }
        else:
            data = {
                "facts": [
                    {
                        "topic": "新主题" + str(i),
                        "text": "本段的合成事实" + str(i),
                        "evidence_event_ids": [value["valid_event_ids"][0]],
                    }
                    for i in range(2)
                ]
            }
        return data, SimpleNamespace(provider="local", model="test", used_fallback=False)


async def test_session_first_batches_protect_recent_turns_and_inherit_only_this_segment(service):
    o = service.owner
    for i, cid in enumerate(["a", "b", "a", "a", "a", "a", "a"]):
        add(o, "e" + str(i), 100 + i, cid=cid, step=i * 3)
    # Only the first two matching turns, no filler from the other conversation.
    llm = Router()
    archive = EpisodeArchiver(service.s, o, llm)
    first = await archive.archive_once()
    assert first["episode"]["evidence_event_ids"] == ["e0", "e2"]
    second = await archive.archive_once()
    assert second["episode"]["evidence_event_ids"] == ["e1"]
    assert "previous_context" not in llm.calls[1][1]
    llm.hallucinate = ["e2"]
    assert (await archive.archive_once())["archived"] is False
    assert o.stats()["events_active"] == 4
    llm.hallucinate = None
    third = await archive.archive_once(extractor=FactExtractor(o, llm))
    assert third["episode"]["evidence_event_ids"] == ["e3", "e4"]
    assert third["episode"]["model_meta"]["previous_episode_id"] == first["episode"]["id"]
    assert third["facts_extracted"] == 2
    assert llm.calls[-2][1]["previous_context"] == [
        {"user": "提问 e0", "assistant": "回答 e0"},
        {"user": "提问 e2", "assistant": "回答 e2"},
    ]
    assert llm.calls[-1][1]["valid_event_ids"] == ["e3", "e4"]
    assert "previous_context" not in llm.calls[-1][1]
    assert (await archive.archive_once())["reason"] == "below_threshold"
    assert [e["id"] for e in plan_archive(o, threshold=4, size=2, force=True).events] == [
        "e5",
        "e6",
    ]
    assert o.pending_extraction() is None


def test_automatic_tail_cannot_be_borrowed_to_finish_a_session(service):
    o = service.owner
    for i, src in enumerate([MAC, CLOUD, MAC, CLOUD]):
        add(o, "e" + str(i), 100 + i, source=src, step=i * 4)
    assert [e["id"] for e in plan_archive(o, threshold=4, size=2, force=False).events] == ["e0"]
    assert [e["id"] for e in plan_archive(o, threshold=4, size=2, force=True).events] == [
        "e0",
        "e2",
    ]


async def test_mixed_summary_and_foreign_context_never_get_sent_to_model(service):
    o = service.owner
    add(o, "same", 100, step=0, user="记录一个新计划")
    add(o, "other", 101, cid="other", step=0, user="另外一个会话的内容")
    save(o, "mixed", ["same", "other"])
    add(o, "next", 102, step=4, previous=0, user="继续吧")
    llm = Router()
    res = await EpisodeArchiver(service.s, o, llm).archive_once(force=True)
    assert res["episode"]["evidence_event_ids"] == ["next"]
    assert res["episode"]["model_meta"]["context_turns"] == 1
    prompt = json.dumps(llm.calls[0], ensure_ascii=False)
    assert "记录一个新计划" in prompt
    assert "另外一个会话的内容" not in prompt
    assert "混合批次的总览" not in prompt


@pytest.mark.parametrize("previous", [-1, 3])
def test_skip_previous_segment_when_raw_steps_disagree(service, previous):
    o = service.owner
    add(o, "before", 100, step=0)
    save(o, "old", ["before"])
    add(o, "after", 105, step=5, previous=previous)
    assert not plan_archive(o, threshold=4, size=2, force=True).previous_turns


async def test_cancelled_summary_retries_and_cancelled_extraction_resumes_without_backfill(service):
    o = service.owner
    add(o, "old", 100, cid="independent")
    save(o, "imported", ["old"])
    add(o, "new", 101, step=0)
    llm = Router()
    llm.stop_on = "batch_"

    async def run(force):
        return await EpisodeArchiver(service.s, o, llm).archive_once(
            force=force, extractor=FactExtractor(o, llm)
        )

    with pytest.raises(asyncio.CancelledError):
        await run(True)
    assert o.pending_extraction() is None and o.get_event("new")["archive_state"] == "active"
    llm.stop_on = "facts-"
    with pytest.raises(asyncio.CancelledError):
        await run(True)
    pending = o.pending_extraction()
    assert pending and pending["episode_id"] != "imported" and pending["facts"] is None
    llm.stop_on = None
    assert not (await run(False))["archived"]
    assert o.pending_extraction() is None
    assert llm.calls[-1][1]["valid_event_ids"] == ["new"]
    n = len(llm.calls)
    await run(False)
    assert len(llm.calls) == n


async def test_recover_mid_fact_uses_exact_encrypted_proposals_and_never_reheats(service):
    o = service.owner
    add(o, "new", 100, step=0)
    llm = Router()

    class StopSecond:
        n = 0

        async def embed_one(self, *args, **kwargs):
            self.n += 1
            if self.n == 2:
                raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await EpisodeArchiver(service.s, o, llm).archive_once(
            force=True, extractor=FactExtractor(o, llm, StopSecond())
        )
    assert len(o.pending_extraction()["facts"]) == 2
    with closing(o._connect(readonly=True)) as db:
        first = tuple(db.execute("SELECT id,heat,payload_blob FROM semantic_facts").fetchone())
        saved = db.execute(
            "SELECT value FROM meta_state WHERE key='pending_episode_extraction'"
        ).fetchone()
        assert "合成事实" not in saved[0] and "episode_id" not in saved[0]
    await EpisodeArchiver(service.s, o, llm).archive_once(extractor=FactExtractor(o, llm))
    assert o.pending_extraction() is None
    assert len(llm.calls) == 2
    with closing(o._connect(readonly=True)) as db:
        rows = [tuple(r) for r in db.execute("SELECT id,heat,payload_blob FROM semantic_facts")]
        assert len(rows) == 2 and first in rows


async def test_time_only_clients_keep_only_matching_context_and_do_not_claim_step_order(service):
    o = service.owner
    add(o, "x", 100, source="hermes")
    add(o, "y", 101, source="hermes")
    save(o, "before", ["x", "y"])
    add(o, "z", 102, source="hermes")
    llm = Router()
    res = await EpisodeArchiver(service.s, o, llm).archive_once(force=True)
    assert res["episode"]["model_meta"]["grouping"] == "time"
    assert [v["user"] for v in llm.calls[0][1]["previous_context"]] == ["提问 x", "提问 y"]
    t, e = paths(service)
    assert len(t) == 1 and len(e) == 1 and not e[0]["directed"]


def test_blank_and_legacy_identifiers_do_not_become_sessions(service):
    o = service.owner
    for i, cid in enumerate(["", "", "legacy_antigravity", "legacy_antigravity", ""]):
        add(o, str(i), 100 + i, cid=cid)
    anonymous = plan_archive(o, threshold=4, size=20, force=True)
    assert anonymous.grouping == "unassigned"
    assert [e["id"] for e in anonymous.events] == ["0", "1"]
    save(o, "blank", ["0", "1"])
    legacy = plan_archive(o, threshold=4, size=20, force=True)
    assert not legacy.previous_turns and [v["id"] for v in legacy.events] == ["2"]
    save(o, "old", ["2", "3"])
    assert paths(service) == ([], [])


async def test_slow_model_cannot_commit_stale_overlap_or_enqueue_extraction(service):
    o = service.owner
    add(o, "first", 100, step=0)
    add(o, "second", 110, step=3)

    class Race(Router):
        async def generate_json(self, **kw):
            save(o, "won", ["first"])
            return await super().generate_json(**kw)

    fake = Race()
    r = await EpisodeArchiver(service.s, o, fake).archive_once(
        force=True, extractor=FactExtractor(o, fake)
    )
    assert not r["archived"] and r["reason"] == "batch_changed"
    assert o.pending_extraction() is None
    assert o.get_event("second")["archive_state"] == "active"
    assert len(fake.calls) == 1


async def test_concurrent_manual_and_worker_requests_run_one_summary_and_one_extraction(service):
    o = service.owner
    for i in range(4):
        add(o, str(i), 100 + i, step=i * 3)
    llm = Router()
    archiver = EpisodeArchiver(service.s, o, llm)
    extractor = FactExtractor(o, llm)
    results = await asyncio.gather(*(archiver.archive_once(extractor=extractor) for _ in range(2)))
    assert sum(r["archived"] for r in results) == 1
    assert len(llm.calls) == 2
    assert o.pending_extraction() is None
    assert o.stats()["events_active"] == 2


async def test_chronological_order_is_stable_when_id_and_ingestion_order_disagree(service):
    o = service.owner
    add(o, "alpha", 103, step=9, previous=6)
    add(o, "beta", 102, step=6, previous=3)
    add(o, "zeta", 100, step=0, previous=-1)
    add(o, "last", 101, step=3, previous=0)
    llm = Router()
    archiver = EpisodeArchiver(service.s, o, llm)
    assert (await archiver.archive_once())["archived"]
    assert (await archiver.archive_once(force=True))["archived"]
    assert [e["id"] for e in llm.calls[0][1]["events"]] == ["zeta", "last"]
    assert [e["id"] for e in llm.calls[1][1]["events"]] == ["beta", "alpha"]
    t, e = paths(service)
    assert ids(t[0]) == [["zeta", "last"], ["beta", "alpha"]] and e[0]["directed"]


async def test_archiver_does_not_attach_revision_or_unsafe_prior_turn(service):
    o = service.owner
    add(o, "old", 100, step=0)
    add(o, "new", 101, step=0)
    save(o, "history", ["old", "new"])
    add(o, "latest", 102, step=3, previous=0)
    llm = Router()
    assert (await EpisodeArchiver(service.s, o, llm).archive_once(force=True))["archived"]
    assert "previous_context" not in llm.calls[0][1]
