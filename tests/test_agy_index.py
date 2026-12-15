"""Production AGY provenance, ranking, persistence, concurrency and zone boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.agy_context import is_follow_up, masked
from hakimi_memory.app import MemoryService, create_app
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.passages import PASSAGE_BYTES
from hakimi_memory.retrieval import HybridRetriever
from hakimi_memory.storage.agy_index import AgyIndex, import_origins
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, pack_semantic_vector
from tests.conftest import OWNER_TOKEN, SESSION_TOKEN, WORLD_TOKEN

MAC = "antigravity_mac"
CLOUD = "antigravity_cloud"


def vec(i):
    return pack_semantic_vector([int(n == i) for n in range(768)])


@pytest.fixture
def owner(settings):
    store = OwnerStore(settings, Vault(settings.effective_encryption_key))
    store.initialize()
    return store


def add(
    owner,
    key,
    question,
    answer="已经完成。",
    *,
    step=0,
    cid="a",
    source=MAC,
    stamp=None,
    metadata=None,
    **kwargs,
):
    owner.ingest_event(
        event_id=key,
        user_text=question,
        assistant_text=answer,
        embedding=vec(0),
        timestamp_utc=stamp or 100 + step,
        conversation_id=cid,
        source_client=source,
        metadata={"user_step": step, "assistant_step": step + 1, **(metadata or {})},
        **kwargs,
    )
    return owner.get_event(key)


@pytest.mark.parametrize(
    "prompt",
    [
        "继续吧",
        "可以，我觉得就按你说的做就行",
        "按第二个方案",
        "好，继续",
        "这个怎么样？",
        "继续做上次的任务",
        "你觉得呢？",
        "OK",
        "keep going!",
        "那就按这个来",
    ],
)
def test_short_contextual_followup(prompt):
    assert is_follow_up(prompt)


@pytest.mark.parametrize(
    "prompt",
    [
        "",
        "你是谁",
        "明天会下雨吗",
        "继续吧，换个话题",
        "可以生成一个新项目吗",
        "修改首页",
        "继续教育学院怎么报名",
        "这一步不做了，另外看下相机",
        "Python",
        "那就" * 20,
    ],
)
def test_self_contained_turn(prompt):
    assert not is_follow_up(prompt)


def signature(ev, *, cid="real-scope", step=0, **other):
    return {
        "source_client": ev["source_client"],
        "timestamp": int(ev["timestamp_epoch"]),
        "verbatim_sha256": ev["verbatim_sha256"],
        "conversation_id": cid,
        "user_step": step,
        "assistant_step": step + 1,
        **other,
    }


def test_one_to_one_only_no_mutations_and_no_plaintext(owner):
    legacy = "legacy_antigravity"
    ev = add(owner, "a", "恢复会话", cid=legacy)
    duplicate = add(owner, "b", "重复", cid=legacy, step=2)
    add(owner, "c", "重复", cid=legacy, step=2)
    ambiguous = add(owner, "d", "两个来源", cid=legacy, step=4)
    follow = add(owner, "e", "继续吧", cid=legacy, step=6)
    other = add(owner, "f", "好的", cid=legacy, step=8)
    manifest = [
        signature(ev),
        signature(duplicate),
        signature(ambiguous),
        signature(ambiguous, cid="unknown"),
        signature(follow, step=6, previous_user_step=0),
    ]
    before = owner.cursor()
    result = import_origins(owner, manifest)
    assert result == {"matched": 2, "recovered": 2, "unmatched_or_ambiguous": 2, "added": 2}
    assert import_origins(owner, manifest)["added"] == 0
    with pytest.raises(ValueError, match="conflicting"):
        import_origins(owner, [signature(ev, cid="other")])
    assert owner.cursor() == before
    assert owner.get_event("a") == ev
    view = AgyIndex(owner).refresh()
    assert view.turns["e"].context.event_ids == ("a",)
    assert view.annotate(follow)["event_context"]["conversation_id"] == "real-scope"
    assert not view.turns[other["id"]].position
    assert not view.turns["b"].context and not view.turns["d"].context
    with owner._connect(readonly=True) as db:
        blobs = db.execute("SELECT position_blob FROM agy_origins").fetchall()
        assert len(blobs) == 2
        assert all(b"real-scope" not in r[0] and bytes(r[0]).startswith(b"gAAAA") for r in blobs)


def test_superseded_or_ambiguous_answers_cannot_become_anchors(owner):
    add(owner, "v1", "原始任务", "旧建议", step=2)
    add(owner, "v2", "原始任务", "新建议", step=2, metadata={"previous_event_id": "v1"})
    add(owner, "ok", "可以", step=6)
    add(owner, "branch1", "其他任务", step=8)
    add(owner, "branch2", "其他分支", step=8)
    add(owner, "blocked", "继续吧", step=10)
    identity = json.dumps(["antigravity", "a", "step:11"], separators=(",", ":"))
    earlier = add(
        owner,
        "earlier",
        "旧任务",
        step=11,
        cid="legacy_short_term",
        dedupe_key=hashlib.sha256(identity.encode()).hexdigest(),
    )
    import_origins(owner, [signature(earlier, cid="a", step=11, earlier_reply=True)])
    add(owner, "later", "接着做", step=13)
    view = AgyIndex(owner).refresh()
    assert view.turns["ok"].context.event_ids == ("v2",)
    assert "新建议" in view.turns["ok"].context.excerpt
    assert not view.turns["blocked"].context and not view.turns["later"].context
    assert view.annotate(earlier)["event_context"]["earlier_reply"]


async def test_archive_steps_require_identity_and_label_the_previous_archive(owner):
    def archive(key, user, step, prior, *, forged=False, source=MAC):
        identity = json.dumps(["antigravity", "mac-history", f"step:{step}"], separators=(",", ":"))
        event = add(
            owner,
            key,
            user,
            cid="legacy_antigravity",
            step=step,
            source=source,
            dedupe_key="wrong" if forged else hashlib.sha256(identity.encode()).hexdigest(),
        )
        return signature(
            event,
            cid="mac-history",
            step=step,
            previous_user_step=prior,
            assistant_step=None,
            archive_only=True,
        )

    manifest = [
        archive("root", "播放青瓷展厅样片", 0, -1),
        archive("child", "继续吧", 9, 0),
        archive("missing", "可以", 11, 9, forged=True),
        archive("after-gap", "继续", 13, 11),
        archive("cloud", "继续", 21, 13, source=CLOUD),
        archive("invented", "继续", 25, 13) | {"assistant_step": 26},
    ]
    assert import_origins(owner, manifest)["added"] == 3
    assert import_origins(owner, manifest)["added"] == 0
    index = AgyIndex(owner)
    view = index.refresh()
    assert view.stats()["archive_positions"] == 3
    assert view.stats()["archive_contexts"] == 1
    child = view.annotate(owner.get_event("child"))["event_context"]
    assert child["assistant_step"] is None and child["archive_only"]
    assert child["relation"] == "previous_archived_turn"
    assert "前次存档" in child["excerpt"] and child["previous_event_ids"] == ["root"]
    assert view.turns["missing"].position is None
    assert view.turns["after-gap"].context is None
    assert view.turns["cloud"].position is None
    assert view.turns["invented"].position is None
    r = HybridRetriever(owner.s, owner, agy=index)
    hits = await r.recall("青瓷展厅样片", include_raw_evidence=True)
    found = {item["id"]: item for item in hits["items"]}
    assert found["child"]["event_context"]["relation"] == "previous_archived_turn"
    assert "后续存档" in found["root"]["event_context"]["followups"][0]["excerpt"]
    assert not (await r.recall("青瓷展厅样片", time_start=105))["items"]
    archived = {x["id"]: x for x in index.graph_turns(200)}
    assert set(archived) == {"root", "child"}
    assert archived["child"]["archived"] and archived["child"]["previous_id"] == "root"
    assert index.graph_turns(105) == []
    owner.s.agy_index_enabled = True
    graph = MemoryDiagnostics(MemoryService(owner.s)).build_constellation_graph(now=200)
    paths = [edge for edge in graph["edges"] if edge["kind"] == "followup"]
    assert len(paths) == 1 and paths[0]["meta"]["archived"] is True
    assert (paths[0]["source"], paths[0]["target"]) == ("event:root", "event:child")


def test_links_stop_at_boundaries_and_preserve_chains(owner):
    add(owner, "root", "青瓷展厅布光", "1. 冷光\n2. 暖光\n3. 彩色", step=2)
    add(owner, "reply", "按第二个方案", step=4)
    add(owner, "more", "继续吧", step=6)
    add(owner, "cloud", "继续", source=CLOUD, step=8)
    add(owner, "elsewhere", "继续", cid="elsewhere", step=10)
    add(owner, "changed", "明天会下雨吗", step=12)
    add(owner, "new", "好的", step=14)
    add(owner, "canceled", "继续吧", step=18, metadata={"previous_user_step": 16})
    add(owner, "qq", "继续吧", step=20, source="qq_private")
    add(owner, "newQ", "绘画", step=22)
    add(owner, "earlier", "继续吧", step=24, stamp=103)
    view = AgyIndex(owner).refresh()
    assert "暖光" in view.turns["reply"].context.excerpt
    assert view.turns["more"].context.event_ids == ("root", "reply")
    assert view.turns["new"].context.event_ids == ("changed",)
    assert "qq" not in view.turns
    for key in ("cloud", "elsewhere", "canceled", "earlier", "changed"):
        assert view.turns[key].context is None


async def test_incremental_rank_filters_and_evidence(owner):
    add(owner, "reply", "继续吧", "新结果", step=6, tag="delta")
    index = AgyIndex(owner)
    r = HybridRetriever(owner.s, owner, agy=index)
    assert r.snapshot_stats()["context_links"] == 0
    old = r._snap
    add(owner, "root", "维护 vermilionpool 这个项目", "观察效果", step=2, tag="original")
    add(owner, "cloud", "其他任务", step=3, source=CLOUD)

    async def encode(text):
        return vec(1 if "本轮用户" in text else 2)

    await index.backfill(SimpleNamespace(embed_strict=encode))
    result = await r.debug_search("别的说法", query_vector=vec(1), enable_fts=False)
    assert r._snap.terms["events:reply"] is old.terms["events:reply"]
    assert old.fts.execute("SELECT count(*) FROM fts_docs").fetchone()[0] == 1
    assert r._snap.fts.execute("SELECT count(*) FROM fts_docs").fetchone()[0] == 3
    assert len(result["results"]) == 1
    first = result["results"][0]
    assert first["id"] == "reply" and first["score_breakdown"]["context_vector_won"]
    assert "vermilionpool" in first["event_context"]["excerpt"]
    normal = await r.recall("", query_vector=vec(1), include_raw_evidence=True)
    assert [ev["id"] for ev in normal["items"][0]["evidence_events"]] == ["reply", "root"]
    for filters in (
        {"time_start": 105},
        {"time_end": 104},
        {"source_clients": [CLOUD]},
        {"layers": ["facts"]},
    ):
        assert not (await r.recall("", query_vector=vec(1), **filters))["items"]
    assert not (await r.debug_search("", query_vector=vec(1), tag_filter=["delta"]))["results"]
    historical = await r.debug_search("vermilionpool", enable_vector=False, as_of=104)
    assert "event_context" not in historical["results"][0]
    lexical = await r.debug_search("vermilionpool", enable_vector=False)
    found = {item["id"]: item for item in lexical["results"]}
    assert set(found) == {"root", "reply"}
    assert found["root"]["event_context"]["followup_event_ids"] == ["reply"]
    assert "新结果" in found["root"]["event_context"]["followups"][0]["excerpt"]
    assert found["root"]["evidence_event_ids"] == ["root", "reply"]
    assert found["reply"]["event_context"]["previous_event_ids"] == ["root"]
    assert not (await r.recall("vermilionpool", time_start=105))["items"]


async def test_encrypted_cache_failure_restart_and_masking(owner):
    secret = "sensitivevalue" * 120
    raw = "a" * 1650 + " password=" + secret + " 结束"
    assert len(masked(raw, [])) == len(raw)
    add(owner, "root", "处理文档", raw, step=2)
    add(owner, "child", "继续吧", "检查结果", step=4)
    add(owner, "skip", "不能发送", source="tg_private")
    index = AgyIndex(owner)
    pending = index.refresh().stats()["pending"]
    calls = []

    async def encode(text):
        calls.append(text)
        assert len(text.encode()) <= PASSAGE_BYTES
        assert "sensitivevalue" not in text and "不能发送" not in text
        if len(calls) == 1:
            raise TimeoutError
        return vec(1)

    client = SimpleNamespace(embed_strict=encode)
    assert await index.backfill(client) == pending - 1
    assert index.view.stats()["pending"] == 1 and index.failures == 1
    after_restart = AgyIndex(owner)
    assert await after_restart.backfill(client) == 1
    assert after_restart.view.stats()["pending"] == 0
    assert await after_restart.backfill(client) == 0
    assert len(calls) == pending + 1
    assert owner.get_event("root")["dialogue"]["assistant"] == raw
    with owner._connect(readonly=True) as conn:
        rows = conn.execute("SELECT content_hash,vector_blob FROM embedding_cache").fetchall()
        assert len(rows) == pending
        assert all(r[0].startswith("agy-v1:") and r[1].startswith(b"gAAAA") for r in rows)
    changed = OwnerStore(owner.s.model_copy(update={"embedding_model": "new-model"}), owner.vault)
    assert AgyIndex(changed).refresh().stats()["pending"] == pending


async def test_concurrent_passes_store_once(owner):
    add(owner, "one", "重复的文档")
    add(owner, "two", "重复的文档", cid="b")
    index = AgyIndex(owner)
    client = SimpleNamespace(embed_strict=AsyncMock(return_value=vec(1)))
    assert sum(await asyncio.gather(index.backfill(client), index.backfill(client))) == 1
    assert client.embed_strict.await_count == 1
    assert index.view.stats()["passage_vectors"] == 2


def test_live_service_wiring_and_zone_isolation(settings):
    settings.agy_index_enabled = True
    svc = MemoryService(settings)
    add(svc.owner, "root", "海边灯塔", step=1)
    add(svc.owner, "child", "继续", step=4)
    with TestClient(create_app(settings, service=svc)) as api:
        owner_headers = {"Authorization": f"Bearer {OWNER_TOKEN}"}
        info = api.get("/v1/status", headers=owner_headers).json()
        assert info["pipeline"]["agy_index"]["contexts"] == 1
        for tok in (SESSION_TOKEN, WORLD_TOKEN):
            headers = {"Authorization": f"Bearer {tok}"}
            assert "agy_index" not in api.get("/v1/status", headers=headers).text
            assert api.get("/v1/events/child", headers=headers).status_code == 403
        event = api.get("/v1/events/child", headers=owner_headers).json()
        assert event["event_context"]["previous_event_ids"] == ["root"]
        assert "海边灯塔" in event["event_context"]["excerpt"]
        assert event["dialogue"]["user"] == "继续"
        result = api.get("/v1/events", params={"since": 103}, headers=owner_headers).json()
        assert "event_context" not in result["items"][0]
        ctx = api.get("/v1/session-context", headers=owner_headers).json()
        assert ctx["recent"][-1]["event_context"]["previous_event_ids"] == ["root"]


def test_constellation_private_dialogues_cross_the_event_window(settings):
    settings.agy_index_enabled = True
    svc = MemoryService(settings)
    svc.initialize()
    root = add(svc.owner, "task", "控制蓝色灯光", "1. 海蓝\n2. 孔雀蓝\n3. 其他", step=0)
    add(svc.owner, "next", "按第二个方案", "password=private_demo_credential", step=2)
    for step in range(4, 14, 2):
        add(svc.owner, f"follow{step}", "继续吧", step=step)
    # Independent turns, other sources and skipped steps are not part of the projected path.
    add(svc.owner, "new", "记录一条笔记", step=14)
    add(svc.owner, "cloud", "继续", step=16, source=CLOUD)
    add(svc.owner, "gap", "继续", step=18, metadata={"previous_user_step": 16})
    before = svc.owner.cursor()
    diag = MemoryDiagnostics(svc)
    graph = diag.build_constellation_graph(now=111)
    turns = {x["id"]: x for x in graph["dialogue_turns"]}
    assert set(turns) == {"task", "next", "follow4", "follow6", "follow8", "follow10"}
    assert turns["next"]["previous_id"] == "task"
    assert "孔雀蓝" in turns["next"]["proposal"] and "其他" not in turns["next"]["proposal"]
    assert "private_demo_credential" not in json.dumps(turns)
    edges = [e for e in graph["edges"] if e["kind"] == "followup"]
    assert len(edges) == 5 and all(e["directed"] for e in edges)
    assert all(e["meta"]["archived"] is False for e in edges)
    assert not any(e["source"] == "event:task" and e["target"] == "event:follow4" for e in edges)
    assert svc.owner.cursor() == before and svc.owner.get_event("task") == root

    for step in range(20, 42, 2):
        add(svc.owner, f"extra{step}", "新的独立问题", step=step)
    # Standalone inspector can rebuild from disk on first access.
    with TestClient(create_inspector_app(settings)) as api:
        endpoint = "/api/graph/constellation?max_events=10"
        for token in [None, SESSION_TOKEN, WORLD_TOKEN, OWNER_TOKEN]:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            denied = api.get(endpoint, headers=headers)
            assert denied.status_code in (401, 403)
            assert "dialogue_turns" not in denied.text
        auth = (
            settings.inspector_token.get_secret_value() or settings.token_admin.get_secret_value()
        )
        res = api.get(endpoint, headers={"Authorization": f"Bearer {auth}"})
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        current = res.json()
        assert len(current["dialogue_turns"]) == 7
        assert current["time_range"]["min_ts"] == root["timestamp_epoch"]
        assert current["counts"]["by_kind"]["event"] == 10
        assert not any(e["kind"] == "followup" for e in current["edges"])
        assert "private_demo_credential" not in res.text
        assert not any(x["raw_id"] == "task" for x in current["nodes"])
    settings.agy_index_enabled = False
    assert not MemoryDiagnostics(MemoryService(settings)).build_constellation_graph()[
        "dialogue_turns"
    ]
