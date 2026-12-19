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
