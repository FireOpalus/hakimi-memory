"""Tests for encrypted conversation_titles, zero-extra-call extraction, and title synthesis."""

from __future__ import annotations

from contextlib import closing
from typing import Any

import pytest

from hakimi_memory.diagnostics import MemoryDiagnostics, synthesize_conversation_title
from hakimi_memory.pipeline.fact_extractor import FactExtractor
from hakimi_memory.pipeline.llm_router import LLMResponse
from hakimi_memory.storage.archive_plan import commit_raw_batch, plan_archive

from .test_episode_threads import add


class _StubLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    async def generate_json(self, **_kwargs: Any) -> tuple[dict[str, Any], LLMResponse]:
        return self.payload, LLMResponse(text="{}", provider="stub", model="stub")


def test_encrypted_conversation_title_storage_and_security_check(service):
    owner = service.owner
    owner.initialize()
    convo_key = "a1b2c3d4e5f60718293a4b5c"
    saved = owner.set_conversation_title(convo_key, "双黑洞星图与 Zone K 上线")
    assert saved == "双黑洞星图与 Zone K 上线"
    assert owner.list_conversation_titles() == {convo_key: "双黑洞星图与 Zone K 上线"}

    # Ciphertext must be Fernet-encrypted (gAAAAA prefix), never plaintext on disk.
    with closing(owner._connect(readonly=True)) as db:
        raw_blob = bytes(
            db.execute(
                "SELECT payload_blob FROM conversation_titles WHERE conversation_key=?",
                (convo_key,),
            ).fetchone()[0]
        )
    assert raw_blob.startswith(b"gAAAAA")
    assert "双黑洞星图".encode() not in raw_blob

    # Secrets must be rejected and never persisted.
    secret = service.s.configured_secrets()[0]
    assert owner.set_conversation_title("deadbeef0000000000000001", f"泄漏 {secret}") is None
    assert "deadbeef0000000000000001" not in owner.list_conversation_titles()

    # storage_security checkup must verify conversation_titles cleanly.
    checkup = MemoryDiagnostics(service).run_checkup()
    sec = next(c for c in checkup["checks"] if c["id"] == "storage_security")
    assert sec["status"] == "ok"


@pytest.mark.asyncio
async def test_raw_fact_extractor_captures_optional_conversation_title_and_keeps_compat(service):
    owner = service.owner
    add(owner, "t1", 100, step=0, user="/swarm 先测一下 gemini-embedding-2")
    add(owner, "t2", 110, step=4, previous=0, user="可以，正式启动迁移")

    plan = plan_archive(owner, threshold=2, size=10, force=True, raw=True)
    assert len(plan.events) == 2

    # 1. Backward compatibility: mock returning only {"facts": [...]} (no conversation_title).
    legacy_ext = FactExtractor(
        owner,
        _StubLLM(
            {
                "facts": [
                    {
                        "topic": "启动 gemini-embedding-2 向量迁移",
                        "text": "完成向 gemini-embedding-2 768d 的迁移。",
                        "category": "milestone",
                        "tags": ["hakimi-memory"],
                        "entities": ["hakimi-memory"],
                        "supersedes_topic": None,
                        "evidence_event_ids": ["T1", "T2"],
                    }
                ]
            }
        ),
    )
    proposals_legacy = await legacy_ext.prepare_from_events("raw_legacy", plan.events)
    assert len(proposals_legacy) == 1
    assert legacy_ext.pop_batch_conversation_title("raw_legacy") is None

    # 2. Optional conversation_title captured and persisted atomically on commit_raw_batch.
    titled_ext = FactExtractor(
        owner,
        _StubLLM(
            {
                "conversation_title": "gemini-embedding-2 迁移与实测",
                "facts": [
                    {
                        "topic": "完成 gemini-embedding-2 向量迁移",
                        "text": "DX4600 全部记忆库切换至 gemini-embedding-2 768d。",
                        "category": "milestone",
                        "tags": ["hakimi-memory"],
                        "entities": ["hakimi-memory"],
                        "supersedes_topic": None,
                        "evidence_event_ids": ["T1", "T2"],
                    }
                ],
            }
        ),
    )
    proposals = await titled_ext.prepare_from_events("raw_titled", plan.events)
    title = titled_ext.pop_batch_conversation_title("raw_titled")
    assert title == "gemini-embedding-2 迁移与实测"
    assert titled_ext.pop_batch_conversation_title("raw_titled") is None

    ids = commit_raw_batch(owner, plan, "raw_titled", proposals, conversation_title=title)
    assert ids is not None and len(ids) == 1

    graph = MemoryDiagnostics(service).build_constellation_graph(compact_events=True)
    convo_nodes = [n for n in graph["nodes"] if n["kind"] == "conversation"]
    assert len(convo_nodes) == 1
    assert convo_nodes[0]["label"] == "gemini-embedding-2 迁移与实测"
    assert convo_nodes[0]["meta"]["title_origin"] == "llm"
    assert graph["conversations"][0]["title"] == "gemini-embedding-2 迁移与实测"


def test_synthesize_conversation_title_from_facts_and_multiturn_prompts():
    # Strategy A: Cited fact topic condensation (strips date/boilerplate & long tail).
    nodes_map = {
        "event:e1": {"id": "event:e1", "label": "/swarm 先测一下", "text": "/swarm 先测一下"},
        "event:e2": {"id": "event:e2", "label": "继续吧", "text": "继续吧"},
        "fact:f1": {
            "id": "fact:f1",
            "label": "2026年12月19日，应用户要求完成 DX4600 向量迁移与全库重嵌，并通过基准验证",
            "category": "milestone",
            "heat": 6,
            "is_active": True,
            "superseded_by": None,
            "entities": ["DX4600", "hakimi-memory"],
            "created_at": 100.0,
        },
    }
    members = [{"id": "e1", "created_at": 100.0}, {"id": "e2", "created_at": 120.0}]
    title_a = synthesize_conversation_title(
        members,
        nodes_map,
        {"e1": [nodes_map["fact:f1"]]},
        fallback_label="/swarm 先测一下",
    )
    assert "2026年" not in title_a
    assert "应用户要求" not in title_a
    assert "DX4600" in title_a
    assert len(title_a) <= 22

    # Strategy B: Unarchived multi-turn conversation skips /swarm & bare confirmations.
    nodes_b = {
        "event:u1": {
            "id": "event:u1",
            "label": "/swarm 先测一下",
            "text": "/swarm 先测一下",
            "tags": ["hakimi-memory"],
        },
        "event:u2": {
            "id": "event:u2",
            "label": "我才看到有gemini-embedding-2…",
            "text": "我才看到有gemini-embedding-2，你说我们换成这个会不会效果更好？",
            "tags": ["hakimi-memory"],
        },
        "event:u3": {
            "id": "event:u3",
            "label": "可以，推送上线吧",
            "text": "可以，推送上线吧",
            "tags": ["hakimi-memory"],
        },
    }
    members_b = [
        {"id": "u1", "created_at": 100.0},
        {"id": "u2", "created_at": 110.0},
        {"id": "u3", "created_at": 120.0},
    ]
    title_b = synthesize_conversation_title(
        members_b, nodes_b, {}, fallback_label="/swarm 先测一下"
    )
    assert "/swarm" not in title_b
    assert "gemini-embedding-2" in title_b
    assert len(title_b) <= 22


@pytest.mark.asyncio
async def test_multibatch_conversation_title_non_clobbering_and_prepare_batch_return(service):
    owner = service.owner
    owner.initialize()
    add(owner, "m1", 100, step=0, user="设计双黑洞星图与 Zone K 架构")
    add(owner, "m2", 110, step=4, previous=0, user="确认采用物理隔离 SQLite")
    add(owner, "m3", 120, step=8, previous=4, user="好的，推送上线吧")
    add(owner, "m4", 130, step=12, previous=8, user="辛苦了，晚安")

    # Direct overwrite=False behavior: keeps existing title and returns the kept title cleanly.
    ckey = "0123456789abcdef01234567"
    assert (
        owner.set_conversation_title(ckey, "首个核心议题标题", overwrite=False)
        == "首个核心议题标题"
    )
    assert owner.set_conversation_title(ckey, "尾批寒暄标题", overwrite=False) == "首个核心议题标题"
    assert owner.list_conversation_titles()[ckey] == "首个核心议题标题"
    # Explicit overwrite=True still updates the stored title.
    assert owner.set_conversation_title(ckey, "手工修正标题", overwrite=True) == "手工修正标题"
    assert owner.list_conversation_titles()[ckey] == "手工修正标题"

    # Batch 1 commits the opening conversation title via prepare_batch_from_events.
    plan1 = plan_archive(owner, threshold=2, size=2, force=True, raw=True)
    assert len(plan1.events) == 2
    ext1 = FactExtractor(
        owner,
        _StubLLM(
            {
                "conversation_title": "双黑洞星图与 Zone K 隔离架构",
                "facts": [
                    {
                        "topic": "Zone K 物理隔离",
                        "text": "Zone K 使用独立加密 knowledge.sqlite3 隔离存储。",
                        "category": "architecture",
                        "tags": ["zone-k"],
                        "entities": ["Zone K"],
                        "supersedes_topic": None,
                        "evidence_event_ids": ["T1", "T2"],
                    }
                ],
            }
        ),
    )
    proposals1, title1 = await ext1.prepare_batch_from_events("raw_batch_1", plan1.events)
    assert title1 == "双黑洞星图与 Zone K 隔离架构"
    assert ext1.pop_batch_conversation_title("raw_batch_1") is None
    ids1 = commit_raw_batch(owner, plan1, "raw_batch_1", proposals1, conversation_title=title1)
    assert ids1 is not None and len(ids1) == 1

    # Batch 2 (tail wrap-up of the SAME conversation) must NOT clobber Batch 1's opening title!
    plan2 = plan_archive(owner, threshold=2, size=2, force=True, raw=True)
    assert len(plan2.events) == 2
    ext2 = FactExtractor(
        owner,
        _StubLLM(
            {
                "conversation_title": "收尾推送与晚安道别",
                "facts": [],
            }
        ),
    )
    proposals2, title2 = await ext2.prepare_batch_from_events(
        "raw_batch_2", plan2.events, plan2.previous_turns
    )
    assert title2 == "收尾推送与晚安道别"
    ids2 = commit_raw_batch(owner, plan2, "raw_batch_2", proposals2, conversation_title=title2)
    assert ids2 is not None

    graph = MemoryDiagnostics(service).build_constellation_graph(compact_events=True)
    convo_nodes = [n for n in graph["nodes"] if n["kind"] == "conversation"]
    assert len(convo_nodes) == 1
    assert convo_nodes[0]["label"] == "双黑洞星图与 Zone K 隔离架构"
    assert convo_nodes[0]["meta"]["title_origin"] == "llm"


def test_constellation_now_retains_conversation_titles_up_to_now(service):
    owner = service.owner
    owner.initialize()
    add(owner, "n1", 500, step=0, user="排查 DX4600 同步延迟")
    add(owner, "n2", 520, step=4, previous=0, user="已定位到 WAL 锁竞争")

    diag = MemoryDiagnostics(service)
    initial = diag.build_constellation_graph(compact_events=True)
    convo_id = initial["conversations"][0]["id"]

    # Persist title at t=600.0
    owner.set_conversation_title(convo_id, "DX4600 WAL 锁竞争排查", now=600.0)

    # At now=700.0 (>= 600.0): stored LLM title MUST be retained instead of returning {}.
    graph_after = diag.build_constellation_graph(compact_events=True, now=700.0)
    node_after = next(n for n in graph_after["nodes"] if n["kind"] == "conversation")
    assert node_after["label"] == "DX4600 WAL 锁竞争排查"
    assert node_after["meta"]["title_origin"] == "llm"

    # At now=550.0 (< 600.0): title created in the future must not leak backwards.
    graph_before = diag.build_constellation_graph(compact_events=True, now=550.0)
    node_before = next(n for n in graph_before["nodes"] if n["kind"] == "conversation")
    assert node_before["meta"]["title_origin"] == "synthesized"
    assert node_before["label"] != "DX4600 WAL 锁竞争排查"


def test_synthesize_conversation_title_penalizes_high_fanout_global_facts():
    global_pref = {
        "id": "fact:global_pref",
        "label": "BOISER 喜欢猫耳少女哈基米",
        "category": "preference",
        "heat": 25,
        "is_active": True,
        "superseded_by": None,
        "entities": ["BOISER", "哈基米"],
        "evidence_event_ids": ["e_a1", "e_b1", "e_c1", "e_d1"],
        "created_at": 50.0,
    }
    local_fact = {
        "id": "fact:local_only",
        "label": "修复 SQLite 并发锁竞争问题",
        "category": "fact",
        "heat": 1,
        "is_active": True,
        "superseded_by": None,
        "entities": ["SQLite"],
        "evidence_event_ids": ["e_a1"],
        "created_at": 100.0,
    }
    nodes_map = {
        "event:e_a1": {"id": "event:e_a1", "label": "修锁", "text": "排查 SQLite 锁竞争"},
        "event:e_b1": {
            "id": "event:e_b1",
            "label": "论文",
            "text": "帮我检查 InSituAVE 第四章公式推导",
        },
        "fact:global_pref": global_pref,
        "fact:local_only": local_fact,
    }
    fanout = {"fact:global_pref": 4, "fact:local_only": 1}

    # Conversation A has both the high-heat global preference and a local fact -> local fact wins.
    title_a = synthesize_conversation_title(
        [{"id": "e_a1", "created_at": 100.0}],
        nodes_map,
        {"e_a1": [global_pref, local_fact]},
        fact_convo_fanout=fanout,
    )
    assert "SQLite" in title_a
    assert "猫耳少女" not in title_a

    # Conversation B cites ONLY the global high-fanout preference -> falls back to its own prompt.
    title_b = synthesize_conversation_title(
        [{"id": "e_b1", "created_at": 200.0}],
        nodes_map,
        {"e_b1": [global_pref]},
        fact_convo_fanout=fanout,
    )
    assert "InSituAVE" in title_b
    assert "猫耳少女" not in title_b
