"""Zone 2 entity precision, supported recall, historical replay and isolation."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.api.mcp_server import _dispatch_tool
from hakimi_memory.app import MemoryService
from hakimi_memory.auth import Principal
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.entities import EntityResolver, embedding_labels
from hakimi_memory.entity_backfill import backfill_entities
from hakimi_memory.pipeline.fact_extractor import FactExtractor
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault

from .conftest import OWNER_TOKEN, SESSION_TOKEN, WORLD_TOKEN, FakeLLMProvider, auth_header


def test_client_override_casefold_limits_and_explicit_aliases(settings: Settings) -> None:
    settings.owner_entity_aliases = {"Orchid Lab": ["OrchidLab", "兰花工坊"]}
    resolver = EntityResolver(settings)
    names, origins = resolver.direct(
        "ＡＧＹ 项目", "ＢＯＩＳＥＲ在兰花工坊用OrchidLab和Gemini开发。", ["原标签", "agy", "AGY"]
    )
    assert names == ["原标签", "agy", "BOISER", "Gemini", "Orchid Lab"]
    assert embedding_labels(names, origins) == ["原标签", "agy"]
    assert origins["Orchid Lab"] == {"kind": "mention", "evidence_event_ids": []}
    assert resolver.direct("测试", "BOISER", [f"手工{i}" for i in range(16)])[1] == {}
    assert resolver.direct("无", "AGY与Gemini", [OWNER_TOKEN])[0] == ["Antigravity", "Gemini"]
    settings.owner_entity_aliases = {"新项目": ["AGY"]}
    with pytest.raises(ValueError, match="Conflicting"):
        EntityResolver(settings)
    settings.owner_entity_aliases = {"BOISER": ["用户"]}
    with pytest.raises(ValueError, match="Invalid"):
        EntityResolver(settings)


@pytest.mark.parametrize(
    "text",
    [
        "我喜欢乌龙茶。用户决定继续。主人让我帮忙。",
        "前缀notboiser、BOISER_1、boiser-task、@boiser 和 boiser@example.org",
        "/Users/boiser/Projects/hakimi-memory/main.py 以及 C:\\Users\\boiser\\file",
        "BOISER.txt https://boiser.example.net https://example.org/?name=boiser",
        "前" * 600 + "BOISER",
        "路径 .boiser 或 /home/boiser、目录 /tmp/哈基米/a、MXDX4600B",
    ],
)
def test_avoid_promoting_identifiers_or_pronouns(settings: Settings, text: str) -> None:
    assert EntityResolver(settings).direct("回顾", text, []) == ([], {})


@pytest.mark.parametrize(
    ("source", "user", "assistant", "expected"),
    [
        ("antigravity_mac", "我喜欢乌龙茶。", "嗯", True),
        ("antigravity_cloud", "我更喜欢乌龙茶", "嗯", True),
        ("qq_group", "我喜欢乌龙茶。", "", False),
        ("tg_private", "我喜欢乌龙茶。", "", False),
        ("antigravity_mac", "继续吧", "我喜欢乌龙茶。", False),
        ("antigravity_mac", "她说“我喜欢乌龙茶”。", "", False),
        ("antigravity_mac", "我喜欢乌龙茶吗？", "", False),
        ("antigravity_mac", "我不喜欢乌龙茶。", "", False),
        ("antigravity_mac", "我喜欢桂花茶。", "", False),
        ("antigravity_mac", "我喜欢乌龙茶，但这是别人的台词。", "", False),
    ],
)
def test_first_person_requires_matching_agy_source_and_statement(
    settings: Settings, source: str, user: str, assistant: str, expected: bool
) -> None:
    resolver = EntityResolver(settings)
    evidence = {"e": resolver.evidence(source, user, assistant)}
    found = resolver.additions(
        "饮品", "用户喜欢乌龙茶。", proposals=["用户", "我", "BOISER"], evidence=evidence
    )
    assert ("BOISER" in found) is expected
    if expected:
        assert found["BOISER"] == {"kind": "owner_statement", "evidence_event_ids": ["e"]}
    else:
        assert not found


def test_repository_path_is_not_a_person(settings: Settings) -> None:
    resolver = EntityResolver(settings)
    ev = resolver.evidence("antigravity_mac", "检查 /Users/boiser/hakimi-surf/run.py", "")
    found = resolver.additions(
        "BOISER", "更新了 Hakimi Surf", proposals=["BOISER"], evidence={"e": ev}
    )
    assert list(found) == ["hakimi-surf"]
    assert not resolver.additions("BOISER", "更新了 Hakimi Surf", evidence={})


async def test_per_fact_grounding_no_other_turn_wrapper_or_extra_llm_input(
    service: MemoryService, settings: Settings
) -> None:
    owner = service.owner
    primary_id = owner.ingest_event(
        user_text="林岚用ＡＧＹ更新了青鹭计划。私有原文标记。", assistant_text="好的"
    )["id"]
    other_id = owner.ingest_event(user_text="许秋在云杉谷工作。", assistant_text="好的")["id"]
    user_id = owner.ingest_event(user_text="我喜欢乌龙茶。", assistant_text="嗯")["id"]
    episode = {
        "id": "test",
        "period": "today",
        "overview": "工作与饮品",
        "overview_evidence_ids": [primary_id],
        "evidence_event_ids": [primary_id, other_id, user_id, "missing"],
        "structured_bullets": [{"text": "林岚更新青鹭计划", "evidence_ids": [primary_id]}],
        "bullets": ["legacy"],
    }
    facts = [
        {
            "topic": "青鹭计划",
            "text": "林岚用Antigravity维护青鹭计划。",
            "entities": [
                "林岚",
                "林岚",
                "青鹭计划",
                "许秋",
                "BOISER",
                "哈基米",
                "项目",
                "mem_invalid",
                "不存在的人",
                None,
                {"name": "林岚"},
                OWNER_TOKEN,
            ],
            "evidence_event_ids": [primary_id, primary_id, "missing", "out_of_episode"],
        },
        {
            "topic": "饮品",
            "text": "用户喜欢乌龙茶。",
            "entities": "误传字符串",
            "evidence_event_ids": [user_id, other_id],
        },
        {"topic": "缺少证据", "text": "虚构", "evidence_event_ids": ["missing"]},
        {"topic": "证据格式错误", "text": "虚构", "evidence_event_ids": primary_id},
        {"topic": "秘密", "text": OWNER_TOKEN, "evidence_event_ids": [primary_id]},
    ]
    model = FakeLLMProvider("hermes", responses=[json.dumps({"facts": facts})])
    router = LLMRouter(settings, primary=model, fallback=FakeLLMProvider("vertex"))
    extractor = FactExtractor(owner, router, service.embedder)
    fids = await extractor.extract_from_episode(episode)
    assert len(fids) == 2
    one, two = [owner.get_fact(fid) for fid in fids]
    assert one["entities"] == ["Antigravity", "林岚", "青鹭计划"]
    assert one["evidence_event_ids"] == [primary_id]
    assert one["entity_origins"]["林岚"] == {"kind": "model", "evidence_event_ids": [primary_id]}
    assert two["entities"] == ["BOISER"]
    assert two["entity_origins"]["BOISER"]["evidence_event_ids"] == [user_id]
    assert len(model.calls) == 1
    prompt = json.loads(model.calls[0]["user_prompt"])
    assert prompt["bullets"] == episode["structured_bullets"]
    assert prompt["valid_event_ids"] == [primary_id, other_id, user_id]
    assert "私有原文标记" not in model.calls[0]["user_prompt"]
    assert len(service.embedder.calls) == 2
    assert not any("BOISER" in t or OWNER_TOKEN in t for t in service.embedder.calls)


def test_rest_recap_visible_in_graph_and_scoped(client: TestClient, service: MemoryService) -> None:
    body = {
        "source": "chat:telegram:test",
        "category": "turn_recap",
        "topic": "回顾",
        "text": "BOISER 在 DX4600 上更新了 hakimi-memory。",
    }
    for token in (SESSION_TOKEN, WORLD_TOKEN):
        assert client.post("/v1/facts", headers=auth_header(token), json=body).status_code == 403
    hdr = auth_header(OWNER_TOKEN)
    result = client.post("/v1/facts", headers=hdr, json=body)
    assert result.status_code == 200
    fid = result.json()["id"]
    fact = client.get("/v1/facts?entity=boiser", headers=hdr).json()["items"][0]
    assert fact["id"] == fid
    assert set(fact["entities"]) == {"BOISER", "DX4600", "hakimi-memory"}
    assert fact["entity_origins"]["BOISER"] == {"kind": "mention", "evidence_event_ids": []}
    graph = MemoryDiagnostics(service).build_constellation_graph()
    hub = next(n for n in graph["nodes"] if n["label"] == "@BOISER")
    assert hub["meta"]["fact_ids"] == [fid]
    assert any(e["source"] == f"fact:{fid}" and e["target"] == hub["id"] for e in graph["edges"])


async def test_mcp_direct_is_owner_only(service: MemoryService) -> None:
    p = Principal("test", "owner")
    arguments = {"topic": "偏好", "summary": "BOISER 喜欢红茶", "entities": ["茶"]}
    result = await _dispatch_tool(service, p, "memory_record_experience", arguments)
    fact = service.owner.get_fact(result["id"])
    assert fact["entities"] == ["茶", "BOISER"]
    assert "茶" not in fact["entity_origins"]
    await _dispatch_tool(
        service, p, "memory_record_experience", dict(arguments, visibility="public")
    )
    assert service.world.list_world_events()[0]["entities"] == ["茶"]


def _fact_rows(owner: OwnerStore) -> list[dict]:
    with closing(owner._connect(readonly=True)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM semantic_facts ORDER BY id")]


def test_historical_backfill_immutable_fields_snapshot_and_replay(service: MemoryService) -> None:
    owner = service.owner
    # Low-level import preserves the original payload until the independent maintenance pass.
    owner.record_fact(
        source="chat:onebot",
        topic="历史回顾",
        category="turn_recap",
        text="BOISER 提到 AGY",
        dedupe_key="same",
        heat_override=7,
        fact_id="one",
        links=[{"dst_id": "two", "relation": "related"}],
        entities=["手工"],
        evidence_event_ids=["old"],
        embedding=service.embedder._vec("历史回顾"),
    )
    owner.record_fact(
        source="chat:onebot",
        topic="另一次",
        category="turn_recap",
        text="boiser 作出决定。",
        fact_id="two",
    )
    owner.record_fact(
        source="episode:old", topic="缺失原话", text="BOISER 继续了", fact_id="no-proof"
    )
    owner.record_fact(source="chat:onebot", topic="过期", text="BOISER", valid_until=1)
    owner.record_fact(source="chat:onebot", topic="将来", text="BOISER", valid_from=4e9)
    owner.record_fact(
        source="chat:onebot", topic="过时", text="BOISER", superseded_by_override="one"
    )
    before = _fact_rows(owner)
    snapshot = service.retriever.snapshot_stats()
    cursor = owner.cursor()
    result = backfill_entities(owner, category="turn_recap", entity="boiser")
    plan = result["plan_sha256"]
    assert len(plan) == 64
    assert result == {
        "plan_sha256": plan,
        "dry_run": True,
        "scanned_active_facts": 2,
        "affected_facts": 2,
        "previously_unlabeled": 1,
        "additional_links": 2,
        "by_origin": {"mention": 2},
    }
    assert _fact_rows(owner) == before and owner.cursor() == cursor
    assert backfill_entities(
        owner, apply=True, category="turn_recap", entity="BOISER", expect_links=2, expect_plan=plan
    ) == {
        **result,
        "dry_run": False,
    }
    assert owner.cursor() == cursor + 1
    assert service.retriever.snapshot_stats()["graph_entities"] == snapshot["graph_entities"] + 1
    assert owner.get_fact("one")["entities"] == ["手工", "BOISER"]
    assert owner.get_fact("one")["links"][0]["dst_id"] == "two"
    assert owner.get_fact("one")["evidence_event_ids"] == ["old"]
    assert owner.get_fact("two")["entities"] == ["BOISER"]
    assert backfill_entities(owner, apply=True, entity="BOISER")["affected_facts"] == 0
    assert owner.cursor() == cursor + 1
    assert backfill_entities(owner, apply=True)["additional_links"] == 1
    assert backfill_entities(owner, apply=True)["additional_links"] == 0
    assert owner.get_fact("one")["entities"] == ["手工", "BOISER", "Antigravity"]
    assert owner.get_fact("no-proof")["entities"] == []
    for old, new in zip(before, _fact_rows(owner), strict=True):
        assert b"BOISER" not in new["payload_blob"]
        assert {k: v for k, v in old.items() if k != "payload_blob"} == {
            k: v for k, v in new.items() if k != "payload_blob"
        }
    graph = MemoryDiagnostics(service).build_constellation_graph()
    hub = next(n for n in graph["nodes"] if n["label"] == "@BOISER")
    assert hub["meta"]["fact_ids"] == ["one", "two"]


def test_historical_episode_uses_cited_original_and_embedding_retry(service: MemoryService) -> None:
    owner = service.owner
    eid = owner.ingest_event(user_text="我喜欢乌龙茶。", assistant_text="好的")["id"]
    owner.record_fact(
        source="episode:old",
        topic="偏好",
        text="用户喜欢乌龙茶。",
        fact_id="pref",
        evidence_event_ids=[eid],
    )
    owner.record_fact(
        source="episode:old",
        topic="BOISER",
        text="更换了Gemini模型",
        fact_id="unrelated",
        evidence_event_ids=[eid],
    )
    assert backfill_entities(owner, apply=True)["by_origin"] == {"owner_statement": 1}
    assert owner.get_fact("pref")["entity_origins"] == {
        "BOISER": {"kind": "owner_statement", "evidence_event_ids": [eid]}
    }
    assert owner.get_fact("unrelated")["entities"] == []
    job = next(j for j in owner.select_backfill_jobs(limit=20) if j.item_id == "pref")
    assert "BOISER" not in job.text


def test_backfill_rollback_on_second_failure(
    service: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = service.owner
    for fid in ("one", "two"):
        owner.record_fact(source="chat", topic="回顾", text="BOISER 的决定", fact_id=fid)
    original = owner._index_fact_entities

    def fail_second(conn, fid, names):
        if fid == "two":
            raise RuntimeError("injected test failure")
        return original(conn, fid, names)

    monkeypatch.setattr(owner, "_index_fact_entities", fail_second)
    before = _fact_rows(owner)
    cursor = owner.cursor()
    with pytest.raises(RuntimeError, match="injected"):
        backfill_entities(owner, apply=True)
    assert _fact_rows(owner) == before and owner.cursor() == cursor
    assert owner.stats()["entities_count"] == 0


def test_preview_missing_database_never_creates_one(settings: Settings) -> None:
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    with pytest.raises(FileNotFoundError):
        backfill_entities(owner)
    assert not settings.owner_db_path.exists()


def test_backfill_rejects_wrong_count_or_changed_candidate(service: MemoryService) -> None:
    owner = service.owner
    fields = dict(source="chat", topic="回顾", dedupe_key="recap")
    owner.record_fact(**fields, text="BOISER 选择方案一")
    preview = backfill_entities(owner)
    owner.record_fact(**fields, text="BOISER 选择方案二")
    before = _fact_rows(owner)
    cursor = owner.cursor()
    with pytest.raises(ValueError, match="count"):
        backfill_entities(owner, apply=True, expect_links=2)
    with pytest.raises(ValueError, match="plan changed"):
        backfill_entities(owner, apply=True, expect_links=1, expect_plan=preview["plan_sha256"])
    assert _fact_rows(owner) == before and owner.cursor() == cursor
    assert owner.stats()["entities_count"] == 0


def test_direct_secret_rejected_before_embedding(
    client: TestClient, service: MemoryService
) -> None:
    body = {"source": "chat", "topic": "回顾", "text": "BOISER 输入 token=abcdefghi"}
    response = client.post("/v1/facts", headers=auth_header(OWNER_TOKEN), json=body)
    assert response.status_code == 422
    assert not service.embedder.calls
