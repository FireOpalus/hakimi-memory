"""Network-free tests of the isolated raw history trial."""

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from hakimi_memory.pipeline.raw_dialogue import dialogue_parts
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, VaultError
from scripts.rebuild_owner_entities import read_snapshot, snapshot
from scripts.replay_raw_history import (
    Journal,
    MissingPart,
    decode_reply,
    isolated,
    open_history,
    shield,
    validate,
)

from .conftest import FakeLLMProvider
from .test_episode_threads import CLOUD, add, save


def test_nonretryable_quota_stops_without_echoing_the_response(capsys):
    text = "You've reached your monthly Google AI Ultra allowance. secret-suffix"
    with pytest.raises(RuntimeError, match="^monthly_allowance$"):
        decode_reply(text)
    out = capsys.readouterr()
    assert "monthly_allowance" in out.out
    assert "secret-suffix" not in out.out + out.err
    with pytest.raises(json.JSONDecodeError):
        decode_reply("not valid json")
    value = {"facts": [{"text": text}]}
    assert decode_reply(json.dumps(value)) == value


def freeze(root, owner):
    path = root / "baseline" / "owner.sqlite3"
    path.parent.mkdir(parents=True)
    (root / "checkpoints").mkdir()
    with closing(owner._connect(readonly=True)) as src, closing(sqlite3.connect(path)) as dst:
        src.backup(dst)
    path.chmod(0o400)
    (root / "baseline.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    return open_history(root, owner.s)


def fake(*answers):
    return FakeLLMProvider(
        "hermes", responses=[json.dumps({"facts": rows}, ensure_ascii=False) for rows in answers]
    )


def fact(*refs):
    return dict(
        topic="灯光",
        text="星砂展厅决定使用冷白光",
        category="decision",
        tags=[],
        entities=["星砂展厅", "虚构名称"],
        evidence_event_ids=refs,
    )


@pytest.fixture
def actual(settings):
    settings.archive_batch_size = 2
    return OwnerStore(settings, Vault(settings.effective_encryption_key))


def test_assignment_uses_origin_order_runs_and_respects_gaps(tmp_path, actual):
    for i, prev in enumerate((None, 0, 4, -1, 12)):
        add(actual, str(i), 100 + i, step=i * 4, previous=prev)
    add(actual, "other", 102.5, step=8, source=CLOUD)
    add(actual, "x", 110, cid="")
    add(actual, "y", 111, cid="")
    save(actual, "old", ["0", "1", "other"])
    h, digest = freeze(tmp_path, actual)
    assert [(b.ids, b.context) for b in h.segments] == [
        (("0", "1"), ()),
        (("2",), ("0", "1")),
        (("other",), ()),
        (("3", "4"), ()),
        (("x",), ()),
        (("y",), ()),
    ]
    assert h.stats["turns"] == 8 and h.stats["conversations"] == 2
    assert h.sessions["0"] == h.sessions["3"] != h.sessions["other"]
    assert h.runs["0"] != h.runs["3"] and h.runs["x"] != h.runs["y"]
    assert snapshot(tmp_path)[1] == digest
    with closing(read_snapshot(snapshot(tmp_path)[0])) as db:
        assert (
            db.execute("select count(*) from events where archive_state='archived'").fetchone()[0]
            == 3
        )


async def test_real_parser_resolves_pronoun_once_and_verifies_cached_inputs(tmp_path, actual):
    add(actual, "a", 101, step=0)
    add(actual, "b", 102, step=4, user="星砂展厅第二个方案是冷白光。")
    add(actual, "c", 103, step=8, user="就按第二个方案继续吧。")
    h, digest = freeze(tmp_path, actual)
    b = h.segments[1]
    with pytest.raises(MissingPart):
        await Journal(tmp_path, digest, h).extract(b)
    result = await Journal(tmp_path, digest, h, fake([fact("T2", "T3")])).extract(b)
    assert result[0]["evidence_event_ids"] == ["b", "c"]
    assert result[0]["entities"] == ["星砂展厅"]
    assert result[0]["entity_origins"]["星砂展厅"]["evidence_event_ids"] == ["b"]
    assert result[0]["source"].startswith("events:raw_")
    offline = Journal(tmp_path, digest, h)
    assert "星砂展厅".encode() not in offline.path(b, 0).read_bytes()
    assert await offline.extract(b) == result and offline.stats["reused"] == 1
    assert snapshot(tmp_path)[1] == digest
    with pytest.raises(VaultError):
        await Journal(tmp_path, "another_snapshot", h).extract(b)
    b.plan.events[0]["dialogue"]["user"] = "changed"
    with pytest.raises(VaultError):
        await offline.extract(b)


async def test_long_event_segmentation_and_incomplete_cache(tmp_path, actual):
    add(actual, "long", 110, step=0, user="月亮。" * 22000)
    h, digest = freeze(tmp_path, actual)
    b = h.segments[0]
    dry = Journal(tmp_path, digest, h, plan_only=True)
    assert await dry.extract(b) == [] and dry.stats["calls"] == 3
    j = Journal(tmp_path, digest, h, fake([], [], []))
    assert not await j.extract(b)
    assert j.stats["saved"] == 3
    j.path(b, 1).unlink()
    with pytest.raises(MissingPart):
        await Journal(tmp_path, digest, h).extract(b)
    resumed = Journal(tmp_path, digest, h, fake([]))
    assert not await resumed.extract(b)
    assert resumed.stats["reused"] == 2 and resumed.stats["saved"] == 1


def test_credentials_masked_before_chunking_and_unknown_citations_rejected():
    secret = "sensitive-secret-0000"
    text = (
        "起。" * 15997
        + secret
        + " /Users/private_name/hakimi-memory mem_identifier password=test123"
    )
    safe = shield(text, [secret])
    assert all(value not in safe for value in [secret, "private_name", "mem_identifier", "test123"])
    assert "hakimi-memory" in safe
    event = {"id": "now", "dialogue": {"user": safe}, "timestamp_utc": "now"}
    part = next(
        dialogue_parts([event], [], previous=({"id": "prior", "dialogue": {"user": "旧"}},))
    )
    assert "sensi" not in part.events[0]["user"]
    for row in [fact("T1"), fact("T2", "T4"), dict(fact("T2"), text=secret)]:
        with pytest.raises(ValueError):
            validate({"facts": [row]}, part, [secret])


def test_trial_disallows_owner_default_agent(settings):
    settings.hermes_base_url = "http://hermes-agent:8642"
    with pytest.raises(ValueError, match="isolated"):
        isolated(settings)


async def test_compare_clones_preserve_manual_rows_and_non_fact_data(actual, tmp_path):
    from hakimi_memory.vault import pack_semantic_vector, seal_vector_blob
    from scripts.compare_raw_history import VARIANTS, build, collect, queue, target_dir
    from scripts.embed_trial_facts import CONTEXT

    def vec(index):
        return pack_semantic_vector([int(i == index) for i in range(768)])

    actual.s.embedding_dim = 768
    add(actual, "a", 101, step=0, user="星砂展厅这次决定使用冷白光。")
    add(actual, "b", 102, step=4, user="下一次确定五月九日开幕。")
    save(actual, "old", ["a", "b"])
    actual.record_fact(
        fact_id="direct",
        source="manual",
        topic="一本书",
        text="今天读完这本书。",
        embedding=vec(0),
        entities=["小村"],
    )
    actual.record_fact(
        fact_id="old-auto",
        source="episode:old",
        topic="开幕",
        text="五月开幕。",
        embedding=vec(1),
        evidence_event_ids=["b"],
    )
    actual.record_fact(
        fact_id="old-raw",
        source="events:raw_first",
        topic="日期",
        text="五月九号",
        embedding=vec(2),
        evidence_event_ids=["b"],
    )
    h, digest = freeze(tmp_path, actual)
    (tmp_path / "embeddings").mkdir()
    (tmp_path / "results").mkdir()
    with pytest.raises(ValueError, match="incomplete"):
        await collect(h, tmp_path, digest)
    await Journal(tmp_path, digest, h, fake([fact("T1")])).extract(h.segments[0])
    proposed, stats = await collect(h, tmp_path, digest)
    assert queue(tmp_path, proposed, h, None)["pending"] == 1
    request = (tmp_path / "embeddings/requests.enc").read_bytes()
    assert "星砂展厅".encode() not in request
    (k,) = h.vault.open(CONTEXT, request)
    (tmp_path / "embeddings/vectors.enc").write_bytes(
        k.encode() + b" " + seal_vector_blob(h.vault, CONTEXT + ":" + k, vec(3)) + b"\n"
    )
    assert queue(tmp_path, proposed, h, None)["pending"] == 0
    with pytest.raises(ValueError):
        target_dir(tmp_path, "../escape")
    build(tmp_path, "final", h, proposed, stats)
    folder = target_dir(tmp_path, "final")
    report = json.loads((folder / "metrics.json").read_text())
    assert report["direct"] == 1
    assert [report["variants"][name]["facts"] for name in VARIANTS] == [3, 2, 2, 4]
    assert snapshot(tmp_path)[1] == digest
    with closing(read_snapshot(snapshot(tmp_path)[0])) as src:
        direct = tuple(src.execute("SELECT * FROM semantic_facts WHERE id='direct'").fetchone())
        for name in VARIANTS:
            with closing(read_snapshot(folder / name / "owner.sqlite3")) as clone:
                assert direct == tuple(
                    clone.execute("SELECT * FROM semantic_facts WHERE id='direct'").fetchone()
                )
                assert len(clone.execute("select * from events").fetchall()) == 2
    with pytest.raises(FileExistsError):
        build(tmp_path, "final", h, proposed, stats)


def test_query_plan_is_independent_of_facts_and_uses_real_followup_targets(tmp_path, actual):
    from scripts.benchmark_raw_history import (
        anchor_plan,
        check_question,
        prepare_vectors,
        seal_plan,
    )
    from scripts.embed_trial_facts import QUERY, QUERY_CONTEXT, key

    for i in range(5):
        actual.ingest_event(
            event_id=str(i),
            source_client="antigravity_mac",
            conversation_id="X" if i != 3 else "",
            user_text=("继续吧" if i == 2 else f"怎样挑选适合周末观测流星的地点{i}呢"),
            assistant_text="远离路灯，提前看好月相，检查光污染地图，另外需要确认云层厚度。",
            timestamp_utc=100 + i,
            metadata={"user_step": 4 * i, "assistant_step": 4 * i + 1},
        )
    save(actual, "old", ["0", "1", "2", "3"])
    h, digest = freeze(tmp_path, actual)
    tests = anchor_plan(h, {"0"}, {"2": "1"})
    assert len(tests) == 5
    linked = next(t for t in tests if t["kind"] == "followup")
    assert linked["query"] == h.safe["1"]["dialogue"]["user"] and linked["target"] == "2"
    assert len({t["group"] for t in tests}) == 5
    seal_plan(tmp_path, h, digest, tests)
    with pytest.raises(ValueError, match="query_change"):
        seal_plan(tmp_path, h, digest, tests[::-1])
    assert prepare_vectors(tmp_path, tests, h.vault)["pending"] == 4
    encrypted = (tmp_path / "requests.enc").read_bytes()
    assert "观测流星".encode() not in encrypted
    q = h.vault.open(QUERY_CONTEXT, encrypted)
    assert key(h.vault, linked["query"], QUERY) in q and key(h.vault, linked["query"]) not in q
    assert (
        check_question({"question": "原样", "answer": "a"}, {"user": "原样"}, secrets=[])[
            "question"
        ]
        == ""
    )
    assert (
        check_question({"question": "密码=secret123", "answer": "a"}, {"user": "x"}, secrets=[])[
            "question"
        ]
        == ""
    )


def test_no_recall_credit_for_whole_episode_or_adjacent_hits_without_text():
    from scripts.benchmark_raw_history import MEASURES, find, measure

    items = [
        dict(layer="episodes", id="ep", evidence_event_ids=["a", "b", "c"]),
        dict(
            layer="events",
            id="b",
            evidence_event_ids=["a", "b"],
            conversation_context=dict(after=[dict(id="c", user="继续")]),
        ),
        dict(layer="facts", id="f", evidence_event_ids=["a"]),
        dict(layer="events", id="a"),
    ]
    assert find(items[:2], "a") == {}
    assert find(items, "a") == dict(event=4, visible=4, cited=3, traceable=3)
    assert find(items, "c") == dict(visible=2, traceable=2)
    empty = {k: {} for k, _ in MEASURES}
    empty["events_order"] = []
    full = {**empty, "mixed": find(items, "c")}
    summary = measure(
        {"baseline": [empty, full], "rebuilt": [full, empty]},
        [dict(kind="question", group="imported")] * 2,
    )
    assert summary["question"]["rebuilt"]["mixed_visible"] == dict(
        r1=0, r3=1, r5=1, mrr5=0.25, gained=1, lost=1
    )


async def test_blind_review_is_bound_to_request_and_hidden_labels(tmp_path, settings, monkeypatch):
    from functools import partial

    from scripts.benchmark_raw_history import check_question
    from scripts.raw_trial_checks import evaluate, pack, schema

    provider = FakeLLMProvider(
        "hermes",
        responses=[
            json.dumps(
                {"results": [dict(case="C1", question="当初选了哪种方案？", answer="第二种。")]}
            )
        ],
    )
    from unittest.mock import AsyncMock

    provider.close = AsyncMock()
    monkeypatch.setattr("scripts.raw_trial_checks.isolated", lambda _: provider)
    prompts = pack({"hidden": {"user": "这个怎么定？", "assistant": "第二种。"}})
    args = [
        tmp_path,
        settings,
        "abc",
        "probe",
        "check",
        schema({}),
        partial(check_question, secrets=[]),
    ]
    result = await evaluate(prompts, *args, run=True)
    assert result == await evaluate(prompts, *args)
    assert result["hidden"]["question"] == "当初选了哪种方案？"
    file = next(tmp_path.glob("*.enc"))
    assert b"hidden" not in file.read_bytes() and "第二种".encode() not in file.read_bytes()
    prompts[0]["hidden"]["assistant"] = "第一种"
    with pytest.raises(VaultError):
        await evaluate(prompts, *args)


def test_facts_audit_excludes_client_entries_and_hides_unstated_identity(actual, tmp_path):
    from scripts.audit_raw_history import check_fact, fact_cases, make_claim, quality_report

    add(actual, "mem_original", 101, step=0, user="我喜欢桂花茶。")
    h, digest = freeze(tmp_path, actual)
    row = dict(
        source="events:raw_batch",
        text="用户喜欢桂花茶",
        topic="饮品偏好",
        entities=["BOISER", "桂花茶"],
        category="preference",
        evidence_event_ids=["mem_original"],
    )
    with pytest.raises(ValueError, match="manual"):
        make_claim(dict(row, source="client"), h)
    cases, ids, stats = fact_cases({"t": row}, {"rebuilt": {"t"}, "baseline": set()}, h)
    item = cases["t"]
    assert item["names"] == ["桂花茶"]
    assert all(s not in json.dumps(item) for s in ["BOISER", "raw_batch", "original", digest])
    assert stats["rebuilt"]["partial_label_visibility"] == 1
    reply = dict(ground="full", voice="wrong", labels="all", value="lasting")
    result = quality_report(ids, stats, {"t": check_fact(reply, item)})
    assert not result["groups"]["rebuilt"]["fully_supported_and_attributed"]
    with pytest.raises(ValueError, match="mismatched"):
        check_fact(dict(reply, labels="empty"), item)


def test_answer_judge_never_sees_variant_or_automatic_record_ids(actual, tmp_path):
    from scripts.audit_raw_history import answer_cases, answer_report, check_answers
    from scripts.compare_raw_history import VARIANTS

    add(actual, "mem_anchor", 100, step=0, user="星砂展厅决定使用冷白光。")
    h, _ = freeze(tmp_path, actual)
    data = {
        "cases": [
            dict(kind="rewrite", target="mem_anchor", query="展厅用什么灯？", answer="冷白光")
        ],
        "results": {
            v: [dict(candidates=["private_id"] if v != "baseline" else [])] for v in VARIANTS
        },
    }
    facts = {
        "private_id": dict(source="events:raw_abc", text="星砂展厅决定使用冷白光", topic="照明")
    }
    cases, versions, _ = answer_cases(data, facts, h)
    encoded = json.dumps(cases)
    assert all(
        term not in encoded for term in ("rebuilt", "anchor", "private_id", "raw_abc", "baseline")
    )
    grade = dict(valid=True, full=["F1"], conflict=[])
    report = answer_report(versions, {"0": check_answers(grade, cases["0"])})
    assert report["variants"]["rebuilt"]["gained"] == 1
    assert report["variants"]["baseline"]["no_automatic_candidate"] == 1
    for invalid in [
        dict(grade, valid=False),
        dict(grade, full=["F4"]),
        dict(grade, conflict=["F1"]),
    ]:
        with pytest.raises(ValueError):
            check_answers(invalid, cases["0"])


def test_star_projection_is_anonymous_and_reuses_shared_evidence(actual, tmp_path):
    from scripts.inspect_raw_graph import local_graph

    add(actual, "sensitive-eid", 100, step=0, user="BOISER 的任务")
    h, _ = freeze(tmp_path, actual)
    nodes = [
        dict(
            id="F1",
            kind="fact",
            source="episode:ep",
            raw_id="private-fact",
            evidence_event_ids=["sensitive-eid"],
            text="private-text",
        ),
        dict(
            id="F2",
            kind="fact",
            source="events:raw_a",
            raw_id="other",
            evidence_event_ids=["sensitive-eid"],
        ),
        dict(
            id="E",
            kind="entity",
            meta={"entity_name": "BOISER", "fact_ids": ["private-fact", "other"]},
        ),
        dict(id="Z", kind="entity", meta={"entity_name": "private-label", "fact_ids": ["other"]}),
        dict(id="U", kind="event", raw_id="sensitive-eid"),
    ]
    edges = [
        dict(source=f, target=t, kind="has_entity")
        for f, t in (("F1", "E"), ("F2", "E"), ("F2", "Z"))
    ]
    edges.extend(dict(source=f, target="U", kind="evidence") for f in ["F1", "F2"])
    graph = {"nodes": nodes, "edges": edges, "truncated": {"events": False}}
    out = local_graph(graph, h)
    assert out["views"]["BOISER"] == [[1, [0]], [2, [0]]]
    assert out["owner"] == {"user_mention": 2}
    assert not any(part in json.dumps(out) for part in ("private", "sensitive-eid", "other"))
    edges.pop()
    with pytest.raises(ValueError, match="missing_graph_evidence"):
        local_graph(graph, h)


def test_mention_denominator_is_independent_of_graph_and_owner():
    from types import SimpleNamespace

    from hakimi_memory.entities import EntityEvidence
    from scripts.inspect_raw_graph import literal_mentions, local_graph

    h = SimpleNamespace(
        evidence={
            "secret-a": EntityEvidence("app", "AGY 和 Antigravity", "AGY"),
            "secret-b": EntityEvidence("app", "BOISER", "Antigravity"),
            "secret-c": EntityEvidence("app", "none", "AGY.js /tmp/AGY/t"),
        }
    )
    pool = literal_mentions(h)
    assert "BOISER" not in pool
    assert pool["Antigravity"] == ({"secret-a"}, {"secret-a", "secret-b"})
    data = {
        "nodes": [
            dict(id="E", kind="entity", meta=dict(entity_name="Antigravity", fact_ids=["a", "b"])),
            dict(id="Z", kind="event", raw_id="secret-a"),
            *[
                dict(
                    id=f, raw_id=f, kind="fact", source="episode:1", evidence_event_ids=["secret-a"]
                )
                for f in ("a", "b")
            ],
        ],
        "edges": [
            dict(kind=k, source=f, target=t)
            for f in ("a", "b")
            for k, t in [("has_entity", "E"), ("evidence", "Z")]
        ],
        "truncated": {},
    }
    out = local_graph(data, h, pool)
    assert out["mentions"]["Antigravity"] == dict(
        user=1, either=2, reached_user=1, reached_either=1
    )
    assert "secret-" not in json.dumps(out)


def test_rewrite_recall_and_answer_scores_share_validated_cases():
    from scripts.audit_raw_history import paired_report
    from scripts.compare_raw_history import VARIANTS

    cases = [
        dict(kind="question", group="imported"),
        dict(kind="rewrite", group="imported"),
        dict(kind="rewrite", group="active"),
    ]
    items = [
        dict(mixed={"visible": 2}, events={}, facts={}, events_order=[]),
        dict(mixed={}, events={}, facts={}, events_order=[]),
        dict(mixed={"visible": 1}, events={}, facts={}, events_order=[]),
    ]
    data = {"cases": cases, "results": {v: items for v in VARIANTS}}
    versions = {k: {v: ["F1"] for v in VARIANTS} for k in ("1", "2")}
    rows = {
        "1": dict(valid=True, full=["F1"], conflict=[]),
        "2": dict(valid=False, full=[], conflict=[]),
    }
    report = paired_report(versions, rows, data)
    assert report["groups"]["active"]["valid"] == 0
    assert report["groups"]["imported"]["variants"]["baseline"]["sufficient"] == 1
    assert report["valid_retrieval"]["rewrite"]["count"] == report["valid"] == 1
    assert report["valid_retrieval"]["rewrite"]["rebuilt"]["mixed_visible"]["r5"] == 0
    with pytest.raises(ValueError, match="unmatched_verdicts"):
        paired_report(versions, {"1": rows["1"]}, data)
    with pytest.raises(ValueError, match="wrong_test_population"):
        paired_report(versions, rows, {**data, "cases": cases[:-1]})


def test_database_checkpoints_cannot_be_replayed_on_live_source(actual, tmp_path):
    from scripts.compare_raw_history import target_dir

    add(actual, "example", 100)
    freeze(tmp_path, actual)
    unsafe = actual.s.model_copy(update=dict(memory_data_dir=tmp_path / "baseline"))
    with pytest.raises(ValueError, match="service_database"):
        open_history(tmp_path, unsafe)
    (tmp_path / "results").symlink_to(actual.s.memory_data_dir)
    with pytest.raises(ValueError, match="unsafe_result_root"):
        target_dir(tmp_path, "final")


def test_screen_only_counts_active_automatic_claims_and_their_cited_numbers():
    from types import SimpleNamespace

    from scripts.score_raw_coverage import evidence_screen, quantities

    assert quantities("3 项，ＤＸ４６００ 1.25 份，版本 v1.20.0，日期 ２０２６") == {"1.25", "2026"}
    h = SimpleNamespace(
        safe={
            "a": {
                "timestamp_utc": "2026-07-06",
                "dialogue": {"user": "收集 １２０ 条", "assistant": "用时 15 分钟，ID155"},
            },
            "b": {"timestamp_utc": "2026-07-08", "dialogue": {"user": "130 条", "assistant": ""}},
        }
    )
    row = dict(
        source="events:raw_x",
        text="120 条，用时 15 分钟",
        superseded=False,
        evidence_event_ids=["a"],
    )
    rows = [
        row,
        dict(row, text="130 条"),
        dict(row, source="client"),
        dict(row, superseded=True),
        dict(row, evidence_event_ids=["a", "b"], text="已遮蔽 ****"),
    ]
    screened = evidence_screen(rows, h, {"a"})
    assert screened["auto"] == screened["any_ref_replayed"] == 3
    assert screened["all_refs_replayed"] == screened["covered_with_numbers"] == 2
    assert screened["unmatched_number"] == screened["masked_text"] == 1
    assert screened["number_to_review"] == 1
    other = evidence_screen([dict(row, text="2026 年"), dict(row, text="155 个")], h, {"a"})
    assert other["date_possible"] == other["substring_only"] == 1
    with pytest.raises(ValueError, match="missing_source"):
        evidence_screen([dict(row, evidence_event_ids=["z"])], h, {"a"})


def test_interim_recall_uses_the_same_subset_for_every_variant():
    from scripts.compare_raw_history import VARIANTS
    from scripts.score_raw_coverage import split_recall

    items = [
        dict(mixed={"visible": 2}, events={}, facts={}, events_order=[]),
        dict(mixed={}, events={}, facts={}, events_order=[]),
    ]
    cases = [dict(kind="question", group="recent", target=e) for e in ("a", "b")]
    results = {v: items for v in VARIANTS}
    data = {"cases": cases, "results": results}
    out = split_recall(data, {"b"}, {"a", "b"})
    assert out["pending"]["question"]["baseline"]["mixed_visible"]["r5"] == 1
    assert out["replayed"]["question"]["dedup"]["mixed_visible"]["r5"] == 0
    with pytest.raises(ValueError, match="invalid_coverage"):
        split_recall(data, {"a"}, {"a"})


def test_reserving_originals_keeps_the_highest_mixed_hits_and_accounts_for_losses():
    from collections import Counter

    from scripts.probe_raw_slots import count_hits, merge

    raw = [dict(id=i, layer="events") for i in ["shared", "source", "a", "b", "c"]]
    mixed = [
        dict(id="shared", layer="facts"),
        raw[0],
        dict(id="ep", layer="episodes"),
        dict(id="n", layer="notes"),
        dict(id="claim", layer="facts", evidence_event_ids=["source"]),
    ]
    assert merge(mixed, raw, 0) == merge(mixed, raw, 1) == mixed
    assert merge(mixed, raw, 2) == mixed[:4] + [raw[1]]
    assert merge(mixed, raw, 5) == raw
    c = Counter()
    count_hits(c, mixed, merge(mixed, raw, 2), "source")
    assert c["dropped_facts"] == c["gained_visible"] == c["lost_cited"] == 1
    assert c["traceable"] == 1 and c["lost_traceable"] == 0
    with pytest.raises(ValueError, match="invalid_reservation"):
        merge(mixed, mixed, 2)


def test_reserving_turns_can_gain_a_source_and_lose_an_answer():
    from collections import Counter

    from scripts.probe_raw_slots import merge
    from scripts.score_raw_routes import count_answers

    raw = [{"layer": "events", "id": "known"}, {"layer": "events", "id": "target"}]
    mixed = [dict(layer="facts", id=str(i), evidence_event_ids=["target"]) for i in range(4)]
    mixed.append(dict(layer="facts", id="known", evidence_event_ids=["other"]))
    counts = Counter()
    count_answers(counts, mixed, merge(mixed, raw, 2), "target", {"known"})
    assert counts["gained_visible"] == counts["cited"] == counts["lost_full"] == 1
    assert counts["full_available"] == 1 and counts["full_kept"] == 0
    count_answers(counts, mixed, merge(mixed, raw, 2), "target", {"1"})
    assert counts["visible_and_full"] == counts["full_kept"] == 1
    count_answers(counts, mixed, mixed, "target", set())
    assert counts["full_available"] == 2 and counts["cases"] == 3


def test_split_by_original_batch_excludes_cross_stage_context(tmp_path):
    from types import SimpleNamespace

    from scripts.score_raw_routes import stage_maps

    first = tmp_path / "checkpoints"
    last = tmp_path / "vertex/replay/out"
    first.mkdir()
    last.mkdir(parents=True)
    h = SimpleNamespace(
        safe={"a": {}, "b": {}},
        segments=[
            SimpleNamespace(number=0, batch_id="raw_1", ids=["a"], context=[]),
            SimpleNamespace(number=1, batch_id="raw_2", ids=["b"], context=["a"]),
        ],
    )
    (first / "00000.000.enc").touch()
    with pytest.raises(ValueError, match="stage_mismatch"):
        stage_maps(tmp_path, h)
    (last / "00001.000.enc").touch()
    (last / "00001.001.enc").touch()
    events, sources = stage_maps(tmp_path, h)
    assert events == {"a": "hermes", "b": "vertex"}
    assert sources == {"events:raw_1": "hermes", "events:raw_2": "vertex"}
    (last / "00000.001.enc").touch()
    with pytest.raises(ValueError, match="mixed_stage_batch"):
        stage_maps(tmp_path, h)


async def test_vertex_queue_keeps_hermes_results_and_rebinds_missing_requests(tmp_path, actual):
    from scripts.neon_exchange import ROUTE, filename, read_reply, save_reply, write_tasks
    from scripts.vertex_raw_history import canonical, inputs

    add(actual, "untouched", 100, step=0)
    add(actual, "other", 101, step=4)
    actual.ingest_event(
        event_id="sensitive-id",
        user_text="星砂展厅确定了灯光。",
        assistant_text="已确认。",
        source_client="antigravity_mac",
        timestamp_utc=102,
        conversation_id="private-token-for-thread",
        metadata={"user_step": 8, "assistant_step": 9},
    )
    h, digest = freeze(tmp_path, actual)
    prior = Journal(tmp_path, digest, h, fake([fact("T1")]))
    old = await prior.extract(h.segments[0])
    root = tmp_path / "vertex" / "replay"
    out = root / "out"
    out.mkdir(parents=True)
    j = Journal(tmp_path, digest, h, prepare_vertex=True)
    assert await j.extract(h.segments[0]) == old
    assert await j.extract(h.segments[1]) == []
    assert j.stats["reused"] == 1
    (item,) = j.queue
    assert item["batch"] == 1 and "sensitive-id" not in item["prompt"]
    write_tasks(tmp_path, h.vault, digest, "replay", j.queue, [])
    raw = (root / "requests.enc").read_bytes()
    assert "星砂展厅".encode() not in raw
    assert h.vault.open(ROUTE + ":queue:replay", raw)["tasks"] == j.queue
    with pytest.raises(ValueError, match="changed_vertex_queue"):
        write_tasks(tmp_path, h.vault, digest, "replay", [dict(item, prompt="x")], [])
    with pytest.raises(ValueError, match="no_hermes"):
        Journal(tmp_path, digest, h, fake([]))
    uses = inputs(item, [])
    with pytest.raises(ValueError, match="context_only"):
        canonical("replay", uses, dict(facts=[dict(fact(), evidence_event_ids=["T2"])]), [])
    response = canonical("replay", uses, dict(facts=[dict(fact(), evidence_event_ids=["T3"])]), [])
    save_reply(out, h.vault, digest, item, response, {})
    with pytest.raises(FileExistsError):
        save_reply(out, h.vault, digest, item, response, {})
    with pytest.raises(VaultError):
        read_reply(out, h.vault, digest, dict(item, system="different"))
    with pytest.raises(VaultError):
        read_reply(out, h.vault, "wrong_snapshot", item)
    offline = Journal(tmp_path, digest, h)
    assert (await offline.extract(h.segments[1]))[0]["evidence_event_ids"] == ["sensitive-id"]
    assert offline.stats["vertex_verified"] == 1
    (out / filename(dict(item, batch=0))).write_bytes(b"duplicate")
    with pytest.raises(ValueError, match="duplicate_source"):
        await offline.extract(h.segments[0])


async def test_vertex_audit_separates_prompt_and_grades_without_revealing_ids(tmp_path, actual):
    from scripts.audit_raw_history import FACT_SPEC, FACTS, check_fact
    from scripts.neon_exchange import ROUTE, save_reply
    from scripts.raw_trial_checks import evaluate, pack
    from scripts.vertex_raw_history import canonical, inputs

    stage = "final-facts"
    dest = tmp_path / "reviews"
    dest.mkdir()
    out = tmp_path / "vertex" / stage / "out"
    out.mkdir(parents=True)
    cases = pack(
        {
            "private-identifier": {
                "claim": "星砂展厅确定了灯光",
                "names": ["星砂展厅"],
                "evidence": [],
            }
        }
    )
    args = (cases, dest, actual.s, "snapshot", stage, FACTS, FACT_SPEC, check_fact)
    assert await evaluate(*args, prepare_vertex=True) == {}
    v = Vault(actual.s.effective_encryption_key)
    data = v.open(ROUTE + ":queue:" + stage, (out.parent / "requests.enc").read_bytes())
    (item,) = data["tasks"]
    assert "private-identifier" not in item["prompt"]
    with pytest.raises(ValueError, match="missing_vertex_verdict"):
        await evaluate(*args)
    with pytest.raises(ValueError, match="incompatible_evaluation_route"):
        await evaluate(*args, run=True)
    result = dict(ground="full", voice="ok", labels="all", value="lasting")
    inputs_for_grade = inputs(item, [])
    with pytest.raises(ValueError, match="incomplete_verdicts"):
        canonical(stage, inputs_for_grade, {"results": []}, [])
    verdict = canonical(
        stage, inputs_for_grade, {"results": [dict(result, case="C1", details="unused")]}, []
    )
    assert "unused" not in str(verdict)
    save_reply(out, v, "snapshot", item, verdict, {})
    assert await evaluate(*args) == {"private-identifier": result}


@pytest.mark.parametrize("stage", ["final-answers", "final-facts"])
def test_single_case_retry_binds_grades_and_all_receipts_to_the_parent(actual, tmp_path, stage):
    from scripts.audit_raw_history import ANSWER_SPEC, ANSWERS, FACT_SPEC, FACTS
    from scripts.neon_exchange import ROUTE, filename, read_reply, save_reply, task
    from scripts.retry_raw_audit import recover, split

    v = Vault(actual.s.effective_encryption_key)
    out = tmp_path / "vertex" / stage / "out"
    sub = tmp_path / "review-parts" / "00011" / "vertex" / stage / "out"
    for folder in (out, sub):
        folder.mkdir(parents=True)
    if stage == "final-answers":
        system, spec = ANSWERS, ANSWER_SPEC
        cases = [dict(case=f"C{i}", candidates=[{"id": f"F{i}"}]) for i in (1, 2)]
        rows = [dict(case="C1", valid=True, full=[f"F{i}"], conflict=[]) for i in (1, 2)]
    else:
        system, spec = FACTS, FACT_SPEC
        cases = [dict(case=f"C{i}", names=[], claim="测试" + str(i)) for i in (1, 2)]
        rows = [
            dict(case="C1", ground=g, voice="ok", labels="empty", value="lasting")
            for g in ("none", "full")
        ]
    parent = task(stage, 11, 0, system, json.dumps({"cases": cases}), spec)
    args = (tmp_path, v, "snapshot", parent, [])
    assert recover(*args, "prepare") == 2
    children = split(parent, [])
    for i, job in enumerate(children):
        assert json.loads(job["prompt"]) == {"cases": [dict(cases[i], case="C1")]}
        assert job["part"] == i + 1 and job["batch"] == 11
        with pytest.raises(ValueError, match="only_audit_batches"):
            split(job, [])
    with pytest.raises(ValueError, match="only_audit_batches"):
        split(dict(parent, stage="replay"), [])
    usage = dict(prompt=22, cached=2, output=12, thoughts=80, total=114)
    save_reply(sub, v, "snapshot", children[1], dict(results=[rows[1]]), usage)
    with pytest.raises(ValueError, match="incomplete_split"):
        recover(*args, "collect")
    assert not (out / filename(parent)).exists()
    save_reply(sub, v, "snapshot", children[0], dict(results=[rows[0]]), usage)
    assert recover(*args, "collect") == recover(*args, "verify") == 2
    assert read_reply(out, v, "snapshot", parent) == {
        "results": [rows[0], dict(rows[1], case="C2")]
    }
    checkpoint = v.open(v.digest(ROUTE, "snapshot", parent), (out / filename(parent)).read_bytes())
    assert checkpoint["usage"] == {k: 2 * n for k, n in usage.items()}
    assert set(checkpoint["assembled_from"]) == {filename(c) for c in children}
    with pytest.raises(FileExistsError, match="already_complete"):
        recover(*args, "prepare")
    # An independently encrypted replacement must invalidate the attested origin.
    (sub / filename(children[0])).unlink()
    save_reply(sub, v, "snapshot", children[0], dict(results=[rows[0]]), usage)
    with pytest.raises(ValueError, match="different_parent"):
        recover(*args, "verify")


def test_agy_cli_fact_audit_is_strict_and_preserves_vertex_receipts(tmp_path, actual):
    from scripts.agy_raw_audit import AGY, OPTIONS, STAGE, bridge, parse_cli, review_input
    from scripts.audit_raw_history import FACT_SPEC, FACTS
    from scripts.neon_exchange import filename, save_reply, task

    assert OPTIONS["useG1Credits"] is False
    v = Vault(actual.s.effective_encryption_key)
    prior = tmp_path / "vertex" / STAGE / "out"
    dest = tmp_path / "reviews" / "agy"
    prior.mkdir(parents=True)
    dest.mkdir(parents=True)
    ev = dict(date="2026-12-16", user="今天用冷白光", assistant="已经确认")
    case = dict(case="C1", names=[], claim="用冷白光", evidence=[ev])
    prompt = json.dumps({"cases": [case]})
    jobs = [task(STAGE, n, 0, FACTS, prompt, FACT_SPEC) for n in range(3)]
    grade = dict(case="C1", ground="full", voice="ok", labels="empty", value="lasting")
    answer = {"results": [grade]}
    save_reply(prior, v, "snap", jobs[0], answer, {})
    args = (tmp_path, v, "snap", jobs, [])
    data = bridge(*args, dict(action="pending", take=2, skip=[2]))
    assert data["missing"] == 1 and data["items"][0]["task"] == jobs[1]
    trace = [
        dict(event="init", init={"model": AGY, "permission_mode": "strict"}),
        dict(event="step_update", step_update={"step_type": "agent_response"}),
        dict(
            event="result",
            result=dict(
                status="SUCCESS",
                response=json.dumps(answer),
                structured_output=answer,
                usage=dict(
                    input_tokens=42,
                    output_tokens=25,
                    thinking_tokens=9,
                    cache_read_tokens=0,
                    total_tokens=67,
                ),
            ),
        ),
    ]
    stream = "\n".join(map(json.dumps, trace))
    receipt = parse_cli(jobs[1], stream)
    assert receipt["result"] == answer and receipt["backend"] == "agy-cli"
    for part, reason in [
        (stream.replace(AGY, "other-model"), "unexpected_cli_config"),
        (stream.replace("strict", "auto"), "unexpected_cli_config"),
        (stream.replace("agent_response", "tool_call"), "unexpected_cli_tool"),
    ]:
        with pytest.raises(ValueError, match=reason):
            parse_cli(jobs[1], part)
    msg = dict(action="store", batch=1, receipt=receipt, binding=data["items"][0]["binding"])
    with pytest.raises(ValueError, match="duplicate_or_unbound"):
        bridge(*args, dict(msg, batch=0))
    with pytest.raises(ValueError, match="duplicate_or_unbound"):
        bridge(*args, dict(msg, batch=2))
    with pytest.raises(ValueError, match="wrong_agent"):
        bridge(*args, dict(msg, receipt=dict(receipt, model="unspecified")))
    assert bridge(*args, msg) == bridge(*args, msg) == {"saved": 1}
    assert bridge(*args, dict(action="pending", take=5, skip=[]))["missing"] == 1
    assert not (dest / filename(jobs[0])).exists() and not (prior / filename(jobs[1])).exists()
    assert b"lasting" not in (dest / filename(jobs[1])).read_bytes()
    with pytest.raises(ValueError, match="invalid_claim"):
        review_input(dict(jobs[1], prompt=json.dumps({"cases": [dict(case, id="private")]})), [])


def test_combined_review_requires_exactly_one_source_per_case(tmp_path, actual, monkeypatch):
    from scripts import audit_raw_history, replay_raw_history
    from scripts.agy_raw_audit import AGY, STAGE, bridge, collect, read_queue
    from scripts.audit_raw_history import FACT_SPEC, FACTS
    from scripts.neon_exchange import save_reply, task, write_tasks

    v = Vault(actual.s.effective_encryption_key)
    folder = tmp_path / "results" / "final"
    folder.mkdir(parents=True)
    (folder / "metrics.json").write_text(
        json.dumps({"snapshot_sha256": "snap", "extraction": {"partial": False}})
    )
    primary = tmp_path / "vertex" / STAGE / "out"
    other = tmp_path / "reviews" / "agy"
    primary.mkdir(parents=True)
    other.mkdir(parents=True)
    ev = dict(date="2026-12-16", user="保留原话", assistant="已确认")
    cases = {f"f{i}": dict(names=[], claim=f"计划{i}", evidence=[ev]) for i in range(5)}
    groups = {"rebuilt": list(cases), "dedup": ["f0", "f4"]}
    monkeypatch.setattr(replay_raw_history, "open_history", lambda *a: (object(), "snap"))
    monkeypatch.setattr(audit_raw_history, "load_auto", lambda *a: ({}, {}))
    monkeypatch.setattr(
        audit_raw_history, "fact_cases", lambda *a: (cases, groups, {k: {} for k in groups})
    )
    items, answers = [], []
    for n, batch in enumerate(audit_raw_history.pack(cases)):
        payload = json.dumps({"cases": list(batch.values())})
        items.append(task(STAGE, n, 0, FACTS, payload, FACT_SPEC))
        answers.append(
            {
                "results": [
                    dict(case=r["case"], ground="full", voice="ok", labels="empty", value="lasting")
                    for r in batch.values()
                ]
            }
        )
    write_tasks(tmp_path, v, "snap", STAGE, items, [])
    assert read_queue(tmp_path, v, "snap") == items
    save_reply(primary, v, "snap", items[0], answers[0], {})
    args = (tmp_path, actual.s, v, "snap", items)
    with pytest.raises(ValueError, match="duplicate_or_missing_source"):
        collect(*args, False)
    pending = bridge(tmp_path, v, "snap", items, [], dict(action="pending", take=1, skip=[]))
    grade = dict(
        backend="agy-cli",
        model=AGY,
        level="XHIGH",
        result=answers[1],
        usage=dict(
            input_tokens=10,
            cache_read_tokens=0,
            output_tokens=14,
            thinking_tokens=4,
            total_tokens=24,
        ),
    )
    msg = dict(action="store", batch=1, binding=pending["items"][0]["binding"], receipt=grade)
    bridge(tmp_path, v, "snap", items, [], msg)
    collect(*args, False)
    collect(*args, True)
    report = json.loads((other.parent / "final-graders.json").read_bytes())
    assert report["origins"] == {"vertex": 4, "agy-cli": 1}
    assert report["groups"]["dedup"]["supported_lasting"] == 2
    assert report["by_grader"]["agy-cli"]["dedup"]["sampled"] == 1
    save_reply(primary, v, "snap", items[1], answers[1], {})
    with pytest.raises(ValueError, match="duplicate_or_missing_source"):
        collect(*args, True)


def test_vertex_rejects_other_models_thinking_levels_or_tools():
    from scripts.vertex_raw_history import enforce_request

    host = "aiplatform.googleapis.com"
    path = "/v1/projects/p/locations/global/publishers/google/models/gemini-4-neon:generateContent"
    cfg = dict(
        thinkingConfig={"thinking_level": "XHIGH"},
        maxOutputTokens=65536,
        responseMimeType="application/json",
        responseJsonSchema={"type": "object"},
    )
    payload = {"generationConfig": cfg}
    enforce_request(host, path, payload)
    enforce_request(
        host, path, dict(generationConfig=dict(cfg, thinkingConfig={"thinkingLevel": "XHIGH"}))
    )
    for args in [
        ("elsewhere", path, payload),
        (host, path.replace("neon", "hydrogen"), payload),
        (host, path, dict(generationConfig=dict(cfg, thinkingConfig={"thinking_level": "HIGH"}))),
        (host, path, dict(payload, tools=[{"search": {}}])),
        (host, path, dict(payload, cachedContent="context")),
    ]:
        with pytest.raises(RuntimeError, match="unexpected_wire_config"):
            enforce_request(*args)


@pytest.mark.parametrize("fail", ["incomplete", "fatal"])
async def test_vertex_worker_drains_in_flight_jobs_and_resumes_only_missing(
    actual, tmp_path, monkeypatch, fail
):
    import asyncio
    import sys
    from types import SimpleNamespace

    from scripts import vertex_raw_history as network
    from scripts.audit_raw_history import FACT_SPEC, FACTS
    from scripts.neon_exchange import read_reply, task, write_tasks

    stage = "final-facts"
    exchange = tmp_path / "vertex" / stage
    out = exchange / "out"
    out.mkdir(parents=True)
    v = Vault(actual.s.effective_encryption_key)
    question = json.dumps({"cases": [{"case": "C1", "names": []}]})
    requests = [task(stage, i, 0, FACTS, question, FACT_SPEC) for i in range(3)]
    write_tasks(tmp_path, v, "snapshot", stage, requests, [])
    grade = dict(case="C1", ground="full", voice="ok", labels="empty", value="lasting")
    started = asyncio.Event()
    seen = []

    class Offline:
        def __init__(self, settings):
            self.sent = 0
            self.provider = SimpleNamespace(close=self.close)

        async def close(self):
            pass

        async def answer(self, item):
            self.sent += 1
            seen.append(item["batch"])
            if item["batch"] == 0 and seen.count(0) == 1:
                await started.wait()
                if fail == "incomplete":
                    raise network.IncompleteReply()
                raise RuntimeError("unconfirmed_vertex_model")
            started.set()
            await asyncio.sleep(0.01)
            return json.dumps({"results": [grade]}), {}

    monkeypatch.setattr(network, "Neon", Offline)
    monkeypatch.setattr(network, "Settings", lambda: actual.s)
    monkeypatch.setattr(
        network, "Path", lambda p: exchange if p == "/exchange" else tmp_path / "no_db"
    )
    monkeypatch.setattr(sys, "argv", ["worker", stage, "--run", "--jobs", "2"])
    with pytest.raises(SystemExit) as exc:
        await network.main()
    assert exc.value.code == 2
    assert read_reply(out, v, "snapshot", requests[1]) == {"results": [grade]}
    assert read_reply(out, v, "snapshot", requests[0]) is None
    assert (2 in seen) == (fail == "incomplete")
    await network.main()
    assert sorted(seen) == [0, 0, 1, 2]
    assert all(read_reply(out, v, "snapshot", j) for j in requests)
