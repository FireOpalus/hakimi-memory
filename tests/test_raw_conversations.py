"""Cross-layer checks for raw conversation identity, selection and atomic extraction."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing

import pytest

from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.pipeline.llm_router import LLMProviderError, LLMResponse
from hakimi_memory.pipeline.raw_dialogue import dialogue_parts
from hakimi_memory.storage.archive_plan import plan_archive
from hakimi_memory.storage.conversations import read_conversation, read_turn_window

from .conftest import OWNER_TOKEN, SESSION_TOKEN, WORLD_TOKEN, auth_header
from .test_episode_threads import CLOUD, add, save


def graph(service, **params):
    return MemoryDiagnostics(service).build_constellation_graph(compact_events=True, **params)


def rows(owner):
    with closing(owner._connect(readonly=True)) as db:
        return list(db.iterdump())


def test_hubs_are_private_and_span_archived_and_live_without_reassigning_evidence(service):
    service.s.conversation_summary_turns = 60
    owner = service.owner
    add(owner, "second", 120, step=4, previous=0)
    add(owner, "first", 110, step=0)
    add(owner, "third", 130, step=8, previous=4)
    add(owner, "break", 140, step=12, previous=-1)
    add(owner, "cloud", 125, source=CLOUD, step=8)
    add(owner, "unassigned", 130, cid="legacy_short_term")
    add(owner, "missing", 130, cid="")
    save(owner, "old", ["first", "cloud", "unassigned"])
    before = rows(owner)
    data = graph(service)
    assert data["counts"]["by_kind"]["conversation"] == 2
    assert "private-token-for-thread" not in json.dumps(data)
    groups = data["conversations"]
    assert {x["id"] for x in groups} == {x["id"] for x in data["episode_threads"]}
    assert {e["source"]: e["target"] for e in data["edges"] if e["kind"] == "next_turn"} == {
        "event:first": "event:second",
        "event:second": "event:third",
    }
    anchors = [e for e in data["edges"] if e["kind"] == "conversation_start"]
    assert {x["target"] for x in anchors} == {"event:break", "event:first", "event:cloud"}
    assert all(n["zone"] == 2 for n in data["nodes"] if n["kind"] == "conversation")
    assert rows(owner) == before
    earlier = graph(service, now=121)
    assert [t["id"] for c in earlier["conversations"] for t in c["turns"]] == ["first", "second"]
    assert not any(
        e["target"] == "event:third" for e in earlier["edges"] if e["kind"] == "next_turn"
    )


def test_render_window_does_not_make_shortcuts(service):
    service.s.conversation_summary_turns = 60
    owner = service.owner
    for i in range(3):
        add(owner, str(i), 100 + i, step=i * 3)
    save(owner, "old", ["0", "2"])
    data = graph(service, max_events=2)
    assert {t["id"] for c in data["conversations"] for t in c["turns"]} == {"0", "2"}
    assert not any(e["kind"] == "next_turn" for e in data["edges"])


@pytest.mark.asyncio
async def test_windows_are_query_local_and_do_not_expand_evidence_or_bypass_filters(service):
    owner = service.owner
    for i in range(7):
        add(
            owner,
            f"r{i}",
            100 + i,
            step=4 * i,
            tag="hidden" if i == 2 else "main",
            user="nebulaprobe" if i == 3 else f"topic {i} {OWNER_TOKEN}",
        )
    add(owner, "foreign", 102.5, step=10, source=CLOUD)
    save(owner, "history", ["r1", "r2", "r3"])
    owner.record_fact(
        topic="项目",
        text="nebulaprobe",
        source="facts",
        entities=["Horizon"],
        evidence_event_ids=["r3"],
        now=103,
    )
    r = service.retriever

    def check(hit, before, after):
        assert hit["id"] == "r3"
        context = hit["conversation_context"]
        assert context["order"] == "steps"
        assert [a["id"] for a in context["before"]] == before
        assert [a["id"] for a in context["after"]] == after
        assert hit["evidence_event_ids"] == ["r3"]
        assert OWNER_TOKEN not in json.dumps(context)

    rec = await r.recall("nebulaprobe", include_raw_evidence=True)
    event = next(x for x in rec["items"] if x["id"] == "r3")
    check(event, ["r1", "r2"], ["r4", "r5"])
    assert event["related_facts"][0]["entities"] == ["Horizon"]
    assert [e["id"] for e in event["evidence_events"]] == ["r3"]
    assert event["conversation_context"]["id"] == next(
        c["id"] for c in graph(service)["conversations"] if len(c["turns"]) > 1
    )
    time_query, tag_query, empty = await asyncio.gather(
        r.recall("nebulaprobe", layers=["events"], time_start=102, time_end=104),
        r.debug_search("nebulaprobe", layers=["events"], tag_filter=["main"], as_of=104),
        r.recall("", layers=["events"], time_start=103, time_end=103, include_superseded=True),
    )
    check(time_query["items"][0], ["r2"], ["r4"])
    assert "related_facts" not in time_query["items"][0]
    check(tag_query["results"][0], [], ["r4"])
    check(empty["items"][0], [], [])
    event["conversation_context"]["before"][0]["user"] = "tamper"
    again = (await r.recall("nebulaprobe", layers=["events"]))["items"][0]
    assert "tamper" not in json.dumps(again)
    startup = await r.build_session_context(query="nebulaprobe", recent_limit=0)
    assert startup["recalled_events"][0]["id"] == "r3"
    assert "r2" in startup["rendered_context"] and "r4" in startup["rendered_context"]


@pytest.mark.parametrize("step,previous", [(0, None), (4, -1), (6, 2), (None, None), (1, None)])
@pytest.mark.asyncio
async def test_unknown_or_branch_never_supplies_context(service, step, previous):
    owner = service.owner
    add(owner, "a", 10, step=0)
    add(owner, "b", 11, step=step, previous=previous)
    result = await service.retriever.recall("", layers=["events"])
    assert not any(
        e["conversation_context"][side] for e in result["items"] for side in ("before", "after")
    )
    plan = plan_archive(owner, threshold=4, size=2, force=True, raw=True)
    assert [e["id"] for e in plan.events] == ["a"] and not plan.previous_turns
    assert not any(e["kind"] == "next_turn" for e in graph(service)["edges"])


@pytest.mark.asyncio
async def test_time_only_ties_and_unknown_buckets_are_not_joined(service):
    owner = service.owner
    for i, ts in enumerate([50, 60, 60, 70, 80]):
        add(owner, str(i), ts, source="hermes")
    for i in (5, 6):
        add(owner, str(i), i + 90, cid="")
    result = await service.retriever.recall("", layers=["events"])
    hits = {x["id"]: x for x in result["items"]}
    assert all("conversation_context" not in hits[x] for x in ("5", "6"))
    assert hits["4"]["conversation_context"]["before"][0]["id"] == "3"
    assert hits["3"]["conversation_context"]["before"] == []
    assert len(plan_archive(owner, threshold=4, size=2, force=True, raw=True).events) == 1


def test_version_ambiguity_is_local_to_the_repeated_step(service):
    for i, step in enumerate((0, 3, 6, 6, 9, 12)):
        add(service.owner, str(i), 100 + i, step=step)
    data = graph(service)
    assert {(e["source"], e["target"]) for e in data["edges"] if e["kind"] == "next_turn"} == {
        ("event:0", "event:1"),
        ("event:4", "event:5"),
    }
    plan = plan_archive(service.owner, threshold=4, size=20, force=True, raw=True)
    assert [e["id"] for e in plan.events] == ["0", "1"]


async def test_later_answer_to_same_user_step_retracts_only_the_ambiguous_link(service):
    owner = service.owner
    add(owner, "start", 100, step=0)
    add(owner, "prior", 105, step=4, previous=0)

    def answer(eid, reply_step):
        owner.ingest_event(
            event_id=eid,
            user_text="按第二个方案继续吧",
            assistant_text="回答 " + eid,
            source_client="antigravity_mac",
            timestamp_utc=110,
            conversation_id="private-token-for-thread",
            metadata={"user_step": 8, "assistant_step": reply_step, "previous_user_step": 4},
        )

    async def neighbors():
        hits = await service.retriever.recall("", layers=["events"])
        return {hit["id"]: hit["conversation_context"] for hit in hits["items"]}

    answer("first-answer", 9)
    prior_context = (await neighbors())["prior"]
    assert [item["id"] for item in prior_context["after"]] == ["first-answer"]
    assert sum(e["kind"] == "next_turn" for e in graph(service)["edges"]) == 2

    # A later import carries a different answer to the exact same user turn.
    answer("second-answer", 11)
    current = await neighbors()
    assert current["prior"]["id"] == prior_context["id"]
    assert [item["id"] for item in current["prior"]["before"]] == ["start"]
    assert current["prior"]["after"] == []
    assert all(
        not current[e][side]
        for e in ("first-answer", "second-answer")
        for side in ("before", "after")
    )
    projection = graph(service)
    assert projection["counts"]["by_kind"]["event"] == 4
    assert [e["kind"] for e in projection["edges"]].count("next_turn") == 1
    assert [t["linked"] for t in projection["conversations"][0]["turns"]] == [
        False,
        True,
        False,
        False,
    ]
    plan = plan_archive(owner, threshold=4, size=20, force=True, raw=True)
    assert [e["id"] for e in plan.events] == ["start", "prior"]


class RawModel:
    def __init__(self):
        self.inputs = []
        self.fail = None
        self.fact_builder = None
        self.hook = None

    async def generate_json(self, **kwargs):
        data = json.loads(kwargs["user_prompt"])
        assert "owner" == kwargs["zone"]
        facts = "valid_event_ids" in data
        self.inputs.append(data)
        if self.hook:
            self.hook()
        if (facts and self.fail == "facts") or (not facts and self.fail == "review"):
            raise LLMProviderError("test_failure")
        if facts:
            result = {"facts": self.fact_builder(data) if self.fact_builder else []}
        else:
            items = data.get("events") or data["sections"]
            result = {
                "overview": "本次讨论的色温",
                "overview_evidence_ids": [items[0]["id"]],
                "bullets": [{"text": "选择方案", "evidence_ids": [items[-1]["id"]]}],
                "tags": ["灯光"],
            }
        return result, LLMResponse("", "test", "test-model")


@pytest.fixture
def model(service):
    raw = RawModel()
    service.archiver.llm = service.fact_extractor.llm = raw
    return raw


def fact(refs, topic="工作设备", text="用户决定采用 DX4600"):
    return {
        "topic": topic,
        "text": text,
        "tags": ["项目"],
        "entities": ["DX4600", "编造的人名"],
        "evidence_event_ids": refs,
        "category": "decision",
        "supersedes_topic": None,
    }


def run(service, **kw):
    return service.archiver.process_once(extractor=service.fact_extractor, **kw)


def _reply(owner, eid, step, reply, old=None, *, text=None, previous=None, ts=None):
    meta = {"user_step": step, "assistant_step": reply}
    if old is not None:
        meta["previous_event_id"] = old
    if previous is not None:
        meta["previous_user_step"] = previous
    owner.ingest_event(
        event_id=eid,
        user_text=text or f"用户请求 {step}",
        assistant_text=f"消息 {eid}",
        source_client="antigravity_mac",
        conversation_id="private-token-for-thread",
        timestamp_utc=ts or 100 + step,
        metadata=meta,
    )


async def test_stop_replies_share_one_turn_and_preserve_evidence_everywhere(service, model):
    owner = service.owner
    starts = (0, 198, 218, 320)
    for i, answers in enumerate(
        ((156, 172, 176, 182, 193, 197), (215, 217), (242, 246, 252, 280, 286, 315, 319), (327,))
    ):
        # Late arrivals must not select a winner by insertion order.
        for j in reversed(range(len(answers))):
            _reply(
                owner,
                str(answers[j]),
                starts[i],
                answers[j],
                str(answers[j - 1]) if j else None,
                previous=starts[i - 1] if i else -1,
            )
    owner.record_fact(
        topic="既有证据", text="只引用过程回复", source="facts", evidence_event_ids=["172"], now=500
    )
    before = rows(owner)
    view = graph(service)
    turns = view["conversations"][0]["turns"]
    assert [t["id"] for t in turns] == ["197", "217", "319", "327"]
    assert [t["linked"] for t in turns] == [False, True, True, True]
    assert [len(t.get("earlier_replies", [])) for t in turns] == [5, 1, 6, 0]
    assert [t["id"] for t in turns[0]["earlier_replies"]] == ["156", "172", "176", "182", "193"]
    assert view["counts"]["by_kind"]["event"] == 16
    edges = view["edges"]
    assert sum(e["kind"] == "next_turn" for e in edges) == 3
    assert sum(e["kind"] == "conversation_start" for e in edges) == 1
    assert sum(e["kind"] == "reply_version" for e in edges) == 12
    assert [e["target"] for e in edges if e["kind"] == "evidence"] == ["event:172"]
    assert "private-token-for-thread" not in json.dumps(view)
    win = read_turn_window(owner, "215")
    assert [e["id"] for e in win["items"]] == ["197", "215", "319", "327"]
    assert win["latest_reply_id"] == "217" and win["earlier_reply_ids"] == ["215"]
    _, originals = read_conversation(owner, "156")
    assert [x["id"] for x in originals] == ["197", "217", "319", "327"]
    assert rows(owner) == before
    hits = await service.retriever.recall("", layers=["events"], limit=20)
    ctx = next(h["conversation_context"] for h in hits["items"] if h["id"] == "215")
    assert ctx["latest_reply_id"] == "217"
    assert [x["id"] for x in ctx["before"]] == ["197"]
    assert [x["id"] for x in ctx["after"]] == ["319", "327"]
    assert (await service.archiver.review("172"))["turn_count"] == 4
    model.inputs.clear()
    results = [await run(service, force=True) for _ in range(2)]
    assert sum(r["event_count"] for r in results) == 16
    assert sum(r["earlier_reply_count"] for r in results) == 12
    assert [e["assistant"] for p in model.inputs for e in p["events"]] == [
        "消息 197",
        "消息 217",
        "消息 319",
        "消息 327",
    ]
    assert [e["assistant"] for e in model.inputs[1]["previous_context"]] == ["消息 197", "消息 217"]
    assert owner.stats()["events_active"] == 0
    assert owner.get_event("172")["dialogue"]["assistant"] == "消息 172"


@pytest.mark.parametrize("case", ["fork", "cycle", "missing", "question", "reverse", "foreign"])
def test_unproven_reply_chain_never_hides_or_links_steps(service, case):
    o = service.owner
    _reply(o, "start", 0, 1)
    _reply(o, "v1", 4, 5, "v2" if case == "cycle" else None)
    _reply(
        o,
        "v2",
        4,
        7,
        {"foreign": "start", "missing": "unknown"}.get(case, "v1"),
        text="另一个问题" if case == "question" else None,
        ts=102 if case == "reverse" else 104,
    )
    if case == "fork":
        _reply(o, "v3", 4, 8, "v1")
    _reply(o, "end", 10, 11)
    data = graph(service)
    assert len(data["conversations"][0]["turns"]) == (5 if case == "fork" else 4)
    assert not any(e["kind"] in {"next_turn", "reply_version"} for e in data["edges"])
    assert len(read_turn_window(o, "v2")["items"]) == 1


async def test_protected_current_reply_and_delayed_arrival_do_not_stall_queue(service, model):
    o = service.owner
    for i in range(4):
        _reply(o, f"v{i}", 0, 1 + i, f"v{i - 1}" if i else None)
    result = await run(service)
    assert not result["archived"] and result["reason"] == "below_threshold"
    assert not model.inputs and o.get_event("v3")["archive_state"] == "active"
    model.hook = lambda: _reply(o, "v4", 0, 5, "v3")
    assert (await run(service, force=True))["reason"] == "batch_changed"
    assert o.get_event("v3")["archive_state"] == "active"
    model.hook = None
    retry = await run(service, force=True)
    assert retry["event_count"] == 5 and retry["earlier_reply_count"] == 4
    assert o.stats()["events_active"] == 0


async def test_preserve_recent_turns_and_retire_a_late_predecessor_without_extraction(
    service, model
):
    owner = service.owner
    for i in range(3):
        _reply(owner, str(i), i * 3, 1 + i * 3)
    _reply(owner, "latest", 9, 12, "pending")
    _reply(owner, "pending", 9, 11, "old")
    _reply(owner, "old", 9, 10)
    assert (await run(service))["event_count"] == 2
    assert [e["assistant"] for e in model.inputs[0]["events"]] == ["消息 0", "消息 1"]
    assert owner.stats()["events_active"] == 4
    assert not (await run(service))["archived"]
    assert (await run(service, force=True))["earlier_reply_count"] == 2
    _reply(owner, "current", 13, 16, "not-yet-imported")
    assert (await run(service, force=True))["event_count"] == 1
    count = len(model.inputs)
    _reply(owner, "not-yet-imported", 13, 14)
    result = await run(service, force=True)
    assert result["earlier_reply_count"] == 1 and len(model.inputs) == count
    assert owner.stats()["events_active"] == 0


def test_hub_birth_includes_earlier_versions_of_the_first_visible_turn(service):
    _reply(service.owner, "early", 0, 1, ts=100)
    _reply(service.owner, "current", 0, 2, "early", ts=120)
    data = graph(service)
    hub = next(n for n in data["nodes"] if n["kind"] == "conversation")
    assert hub["created_at"] == hub["valid_from"] == 100
    assert hub["updated_at"] == 120
    assert data["conversations"][0]["turns"][0]["id"] == "current"
    # An event-count cap must not reveal the hidden version's existence.
    capped = graph(service, max_events=1)
    visible = next(n for n in capped["nodes"] if n["kind"] == "conversation")
    assert visible["created_at"] == visible["valid_from"] == 120


@pytest.mark.parametrize("other_turns", [0, 4])
async def test_late_intermediate_version_retires_without_reprompting(service, model, other_turns):
    o = service.owner
    _reply(o, "first", 0, 1, ts=100)
    _reply(o, "last", 0, 3, "middle", ts=120)
    for _ in range(2):
        assert (await run(service, force=True))["event_count"] == 1
    _reply(o, "middle", 0, 2, "first", ts=110)
    for i in range(other_turns):
        _reply(o, f"next{i}", i * 5 + 10, i * 5 + 11, ts=140 + i)
    calls = len(model.inputs)
    result = await run(service)
    assert result["archived"] and result["earlier_reply_count"] == result["event_count"] == 1
    assert o.get_event("middle")["archive_state"] == "archived"
    assert len(model.inputs) == calls and o.stats()["events_active"] == other_turns
    if other_turns:
        assert (await run(service))["event_count"] == 2
        assert o.get_event("next3")["archive_state"] == "active"


async def test_late_reply_must_still_belong_to_archived_successor_at_commit(service, model):
    from hakimi_memory.storage.archive_plan import commit_raw_batch

    o = service.owner
    _reply(o, "finished", 0, 3, "late", ts=120)
    await run(service, force=True)
    _reply(o, "late", 0, 1, ts=100)
    plan = plan_archive(o, threshold=4, size=2, force=False, raw=True)
    assert plan.earlier_reply_ids == ("late",) and not plan.events
    _reply(o, "fork", 0, 2, "late", ts=110)
    assert commit_raw_batch(o, plan, "raw_race", []) is None
    assert not (await run(service))["archived"]
    assert o.get_event("late")["archive_state"] == "active"


def test_hidden_latest_reply_cannot_create_shortcut_or_leak_later_version(service):
    o = service.owner
    _reply(o, "a", 0, 1, ts=100)
    _reply(o, "old", 3, 4, ts=110)
    _reply(o, "new", 3, 5, "old", ts=115)
    _reply(o, "b", 6, 7, ts=120)
    win = read_turn_window(o, "old", time_end=111)
    assert "latest_reply_id" not in win
    assert [e["id"] for e in win["items"]] == ["old"]
    early = graph(service, now=111)
    assert [t["id"] for t in early["conversations"][0]["turns"]] == ["a", "old"]
    assert not any(e["kind"] == "reply_version" for e in early["edges"])
    service.s.conversation_summary_turns = 60
    save(o, "arch", ["old", "b"])
    data = graph(service, max_events=2)
    assert not any(e["kind"] == "next_turn" for e in data["edges"])
    assert data["conversations"][0]["turns"][0]["partial"]


@pytest.mark.asyncio
async def test_ordinary_raw_extraction_uses_original_turns_not_summaries(service, model):
    o = service.owner
    add(o, "start", 100, step=0, user="我决定采用 DX4600。" + OWNER_TOKEN)
    add(o, "next", 101, step=5, user="继续吧")
    add(o, "other", 102, cid="different")
    add(o, "recent", 103, cid="different")
    original = o.get_event("start")
    model.fact_builder = lambda v: [fact([v["events"][0]["id"]])]
    first, other = await asyncio.gather(run(service), run(service))
    assert first["facts_extracted"] == 1 and first["archived"]
    assert not first["summary_created"] and not other["archived"]
    assert len(model.inputs) == 1
    data = model.inputs[0]
    assert "overview" not in data and OWNER_TOKEN not in json.dumps(data)
    assert "DX4600" in data["events"][0]["user"] and data["events"][1]["user"] == "继续吧"
    assert all("private-token" not in json.dumps(e) for e in data["events"])
    assert all(o.get_event(e)["archive_state"] == "active" for e in ("other", "recent"))
    assert o.get_event("start")["verbatim"] == original["verbatim"]
    assert o.get_event("start")["batch_id"].startswith("raw_")
    f = o.list_facts()["items"][0]
    assert f["evidence_event_ids"] == ["start"] and f["source"].startswith("events:raw_")
    assert "DX4600" in f["entities"] and "编造的人名" not in f["entities"]
    assert o.load_all_episode_vectors() == []
    assert o.pending_extraction() is None
    assert graph(service)["counts"]["by_kind"]["event"] == 4


@pytest.mark.asyncio
async def test_short_reply_can_cite_previous_original_but_never_mixed_summary(service, model):
    o = service.owner
    add(o, "old", 100, step=0, user="第二个是 DX4600，选哪个")
    add(o, "foreign", 100, cid="elsewhere", user="绝对不能带入的前文")
    save(o, "oldsummary", ["old", "foreign"])
    add(o, "choice", 101, step=3, user="第二个")
    model.fact_builder = lambda d: [fact(d["valid_event_ids"])]
    result = await run(service, force=True)
    assert result["facts_extracted"] == 1 and len(model.inputs) == 1
    p = model.inputs[0]
    assert "DX4600" in p["previous_context"][0]["user"]
    assert "不能带入" not in str(p) and "混合批次" not in str(p)
    assert set(o.list_facts()["items"][0]["evidence_event_ids"]) == {"old", "choice"}
    assert len(o.load_all_episode_vectors()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["previous", "unknown", "mixed", "secret", "failure"])
async def test_model_error_or_invalid_reference_leaves_entire_batch_retryable(service, model, case):
    o = service.owner
    add(o, "a", 20, step=0)
    save(o, "ep", ["a"])
    add(o, "b", 30, step=5)
    initial = rows(o)
    if case == "failure":
        model.fail = "facts"
    else:
        refs = {"previous": ["T1"], "unknown": ["fake"], "mixed": ["T2", "fake"], "secret": ["T2"]}[
            case
        ]
        model.fact_builder = lambda d: [
            fact(refs, text=OWNER_TOKEN if case == "secret" else "候选错误")
        ]
    result = await run(service, force=True)
    assert result["reason"] == "raw_extraction_failed" and not result["archived"]
    assert initial == rows(o)
    model.fail = None
    model.fact_builder = None
    assert (await run(service, force=True))["archived"]
    assert not o.list_facts()["items"]


@pytest.mark.asyncio
async def test_failure_mid_commit_never_changes_existing_fact_or_loses_queue(
    service, model, monkeypatch
):
    o = service.owner
    add(o, "one", 100, step=0)
    add(o, "two", 101, step=3)
    o.record_fact(source="history", topic="工作设备", text="原方案")
    first = {**fact(["T1"]), "supersedes_topic": "工作设备"}
    model.fact_builder = lambda d: [first, fact(["T2"], topic="另一条")]
    original = o.record_fact
    before = rows(o)

    def crash(**kw):
        if kw["topic"] == "另一条":
            raise RuntimeError("simulated crash")
        return original(**kw)

    monkeypatch.setattr(o, "record_fact", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await run(service, force=True)
    assert rows(o) == before
    monkeypatch.setattr(o, "record_fact", original)
    assert (await run(service, force=True))["facts_extracted"] == 2
    assert (await run(service, force=True))["reason"] == "no_active_events"
    assert len(o.load_fact_graph_snapshot()[0]) == 3


@pytest.mark.asyncio
async def test_late_intervening_turn_invalidates_inflight_model_result(service, model):
    o = service.owner
    add(o, "first", 100, step=0)
    add(o, "last", 110, step=8)
    model.hook = lambda: add(o, "late", 104, step=4)
    model.fact_builder = lambda d: [fact(["T1", "T2"])]
    assert (await run(service, force=True))["reason"] == "batch_changed"
    assert o.stats()["events_active"] == 3
    assert not o.list_facts()["items"]


@pytest.mark.asyncio
async def test_long_summary_retry_is_independent_and_keeps_raw_membership(service, model):
    o = service.owner
    service.s.conversation_summary_turns = 4
    for i in range(6):
        add(o, f"turn{i}", 100 + i, step=i * 4)
    assert not (await run(service))["summary_created"]
    model.fail = "review"
    result = await run(service)
    assert result["archived"] and result["summary_error"] == "summary_failed"
    assert o.stats()["events_active"] == 2 and not o.load_all_episode_vectors()
    model.fail = None
    retried = await run(service)
    assert retried["summary_created"] and not retried["archived"]
    assert set(retried["episode"]["evidence_event_ids"]) == {f"turn{i}" for i in range(4)}
    assert retried["episode"]["mode"] == "long_conversation"
    assert all(o.get_event(f"turn{i}")["batch_id"].startswith("raw_") for i in range(4))
    assert sum("valid_event_ids" in p for p in model.inputs) == 2
    assert not (await run(service))["summary_created"]
    assert len(o.load_all_episode_vectors()) == 1


@pytest.mark.asyncio
async def test_automatic_summary_does_not_fill_across_breaks_or_historical_episodes(service, model):
    o = service.owner
    service.s.conversation_summary_turns = 3
    for i in range(6):
        add(o, str(i), i + 10, step=i * 3, previous=-1 if i % 2 == 0 else (i - 1) * 3)
    save(o, "old", ["0", "1"])
    for _ in range(2):
        result = await run(service, force=True)
        assert result["archived"] and not result["summary_created"]
    assert all(not p["previous_context"] for p in model.inputs)
    assert len(o.load_all_episode_vectors()) == 1


def test_large_original_text_is_fully_covered_and_masked_before_splitting():
    dialogue = {
        "user": "A" * 26 + OWNER_TOKEN + "这是中间文字",
        "assistant": "答复" * 79 + "最后一句",
    }
    items = [{"id": "private-id", "timestamp_utc": "now", "dialogue": dialogue}]
    parts = list(dialogue_parts(items, [OWNER_TOKEN], max_chars=29))
    assert len(parts) > 5
    assert "".join(p.events[0]["user"] for p in parts) == dialogue["user"].replace(
        OWNER_TOKEN, "*" * len(OWNER_TOKEN)
    )
    assert "".join(p.events[0]["assistant"] for p in parts) == dialogue["assistant"]
    assert all(p.resolve(["T1"]) == ["private-id"] for p in parts)
    assert [p.events[0]["part"] for p in parts] == list(range(1, len(parts) + 1))


def test_explicit_review_reads_every_turn_resolves_citations_and_never_persists(
    service, model, client
):
    o = service.owner
    for i in range(85):
        add(o, f"x{i}", i + 50, step=i * 3, user=f"内容{i}", previous=-1 if i == 3 else None)
    add(o, "foreign", 51, cid="elsewhere", user="不属于这个会话")
    add(o, "blank", 71, cid="")
    save(o, "mixed", ["x0", "x2", "foreign"])
    original = rows(o)
    url = "/v1/events/x42/conversation-review"
    assert client.post(url).status_code == 401
    for key in (SESSION_TOKEN, WORLD_TOKEN):
        assert client.post(url, headers=auth_header(key)).status_code == 403
    headers = auth_header(OWNER_TOKEN)
    assert client.post("/v1/events/blank/conversation-review", headers=headers).status_code == 404
    assert not model.inputs
    result = client.post(url, headers=headers).raise_for_status().json()
    assert not result["persisted"] and result["turn_count"] == 85 and result["model_calls"] == 7
    assert result["overview_evidence_ids"] == ["x0"]
    assert result["structured_bullets"][0]["evidence_ids"] == ["x84"]
    assert result["break_count"] == 1 and model.inputs[0]["events"][3]["break_before"]
    assert [e["user"] for p in model.inputs for e in p.get("events", [])] == [
        f"内容{i}" for i in range(85)
    ]
    assert "不属于" not in str(model.inputs)
    rpc = (
        client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_review_conversation", "arguments": {"event_id": "x5"}},
            },
        )
        .raise_for_status()
        .json()["result"]
    )
    assert not rpc["isError"] and json.loads(rpc["content"][0]["text"]) == result
    assert rows(o) == original


def test_manual_archive_uses_direct_fact_extraction_with_independent_summary(
    service, model, client
):
    service.s.conversation_summary_turns = 60
    add(service.owner, "manual", 101, user="我决定采用 DX4600。")
    model.fact_builder = lambda v: [fact([v["events"][0]["id"]])]
    result = (
        client.post(
            "/v1/episodes/archive-now", headers=auth_header(OWNER_TOKEN), json={"force": True}
        )
        .raise_for_status()
        .json()
    )
    assert result["facts_extracted"] == 1 and result["summary_created"]
    assert result["episode"]["mode"] == "manual"
    assert len(model.inputs) == 2 and "valid_event_ids" in model.inputs[0]
    assert service.owner.list_facts()["items"][0]["source"].startswith("events:")


@pytest.mark.asyncio
async def test_worker_processes_raw_by_default_without_summary(service, model, monkeypatch):
    for i in range(4):
        add(service.owner, str(i), i + 100, step=i * 4)
    worker = service.workers

    async def wait(*args, **kw):
        args[0].close()
        worker._stop.set()

    monkeypatch.setattr(asyncio, "wait_for", wait)
    await worker._archive_loop()
    assert len(model.inputs) == 1 and "valid_event_ids" in model.inputs[0]
    assert service.owner.stats()["events_active"] == 2
    assert not service.owner.load_all_episode_vectors()


def test_original_window_can_page_without_model_calls_or_crossing_breaks(service, model, client):
    o = service.owner
    for i in range(9):
        add(
            o,
            f"id{i}",
            i + 10,
            step=i * 4,
            previous=-1 if i == 8 else None,
            user="原始  字符\n" + str(i),
        )
    add(o, "sibling", 11, step=0, source=CLOUD)
    add(o, "blank", 10, cid="")
    save(o, "old", ["id0", "id1", "id2", "sibling"])
    url = "/v1/events/id2/conversation"
    headers = auth_header(OWNER_TOKEN)
    before = rows(o)
    assert client.get(url).status_code == 401
    for key in (SESSION_TOKEN, WORLD_TOKEN):
        assert client.get(url, headers=auth_header(key)).status_code == 403
    window = client.get(url, headers=headers).raise_for_status().json()
    assert window["anchor_index"] == 2 and window["next_event_id"] == "id5"
    assert window["previous_event_id"] is None
    assert window["items"] == [o.get_event(f"id{i}") for i in range(5)]
    result = (
        client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_read_conversation",
                    "arguments": {"event_id": window["next_event_id"], "before": 0, "after": 10},
                },
            },
        )
        .raise_for_status()
        .json()["result"]
    )
    following = json.loads(result["content"][0]["text"])
    assert [e["id"] for e in following["items"]] == ["id5", "id6", "id7"]
    assert following["previous_event_id"] == "id4" and following["next_event_id"] is None
    assert window["conversation_key"] == following["conversation_key"]
    restrict = client.get(url + "?time_start=11&time_end=13", headers=headers).json()
    assert restrict["previous_event_id"] is restrict["next_event_id"] is None
    assert [e["id"] for e in restrict["items"]] == ["id1", "id2", "id3"]
    assert client.get(url + "?time_end=11", headers=headers).status_code == 404
    assert client.get(url + "?before=11", headers=headers).status_code == 422
    alone = client.get("/v1/events/blank/conversation", headers=headers).json()
    assert alone["conversation_key"] is None and len(alone["items"]) == 1
    assert not model.inputs and before == rows(o)


@pytest.mark.asyncio
async def test_slow_review_returns_progress_reuses_model_task_and_releases_cache(service, model):
    add(service.owner, "a", 101, step=0)
    arch = service.archiver
    busy = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    original = model.generate_json

    async def slow(**kw):
        nonlocal calls
        calls += 1
        busy.set()
        await release.wait()
        return await original(**kw)

    model.generate_json = slow
    first = await arch.request_review("a", wait=0.01)
    assert first["status"] == "processing"
    await asyncio.wait_for(busy.wait(), timeout=2)
    assert await arch.request_review("a", wait=0) == first
    assert calls == 1
    release.set()
    ready = await arch.request_review("a", wait=1)
    assert ready["status"] == "ready" and ready["overview_evidence_ids"] == ["a"]
    assert not arch._reviews and not arch._expiry and calls == 1
    release.clear()
    await arch.request_review("a", wait=0)
    await arch.close_reviews()
    assert not arch._reviews and not arch._expiry


def test_force_process_only_extracts_facts_by_default(service, model, client):
    add(service.owner, "manual", 101, user="我决定采用 DX4600。")
    model.fact_builder = lambda v: [fact([v["events"][0]["id"]])]
    result = (
        client.post(
            "/v1/episodes/archive-now", headers=auth_header(OWNER_TOKEN), json={"force": True}
        )
        .raise_for_status()
        .json()
    )
    assert result["facts_extracted"] == 1 and result["archived"]
    assert result["summary_created"] is False and "episode" not in result
    assert len(model.inputs) == 1 and "valid_event_ids" in model.inputs[0]
    assert service.owner.stats()["episodes_count"] == 0
    assert service.owner.list_facts()["items"][0]["evidence_event_ids"] == ["manual"]
