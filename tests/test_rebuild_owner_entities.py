"""Tests for the out-of-process Zone 2 replay, with no model or production DB access."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hakimi_memory.config import Settings
from hakimi_memory.storage.agy_index import _position_ctx
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, VaultError, pack_semantic_vector, seal_vector_blob
from scripts.assess_entity_rebuild import (
    ContextIndex,
    DuplicateIndex,
    Proposed,
    _fingerprint,
    choose,
    conversations,
    matching_pairs,
    quality,
    read_facts,
    review_reason,
    run,
)
from scripts.embed_trial_facts import CONTEXT, DIM, document, key, load_vectors
from scripts.rebuild_owner_entities import (
    Batch,
    Checkpoints,
    Worker,
    archive_input,
    batches,
    fact_input,
    read_snapshot,
    resolve,
    scrub,
    snapshot,
    split_group,
    validate_facts,
)
from scripts.review_entity_trial import grades, partition, review

from .conftest import FakeLLMProvider


def test_scrub_protects_source_and_preserves_project_names() -> None:
    text = (
        "BOISER 说 /Users/boiser/Projects/very_long_project_directory/hakimi-memory/x.py\n"
        "mem_not_a_real_turn password=secret_value\n"
        "token-value-without-prefix\n"
        '"private_key": "some-private-key"\n'
        "-----BEGIN PRIVATE KEY-----\nvery_secret\n-----END PRIVATE KEY-----\n"
        "文档结尾"
    )
    result = scrub(text, ["token-value-without-prefix"])
    assert "BOISER" in result and "hakimi-memory" in result and "文档结尾" in result
    for private in (
        "not_a_real_turn",
        "secret_value",
        "very_secret",
        "some-private-key",
        "without-prefix",
        "/Users/boiser",
    ):
        assert private not in result


def test_balanced_segments_preserve_turns_and_order() -> None:
    items = [
        {"index": i, "user": "我", "assistant": "x" * j} for i, j in enumerate([1, 2, 33, 5, 1, 25])
    ]
    split = split_group(items, limit=36)
    assert len(split) > 1 and [row for g in split for row in g] == items
    assert all(sum(len(t["user"]) + len(t["assistant"]) for t in g) <= 36 for g in split)
    with pytest.raises(ValueError, match="exceeds"):
        split_group(items, limit=5)


def test_snapshot_is_read_only_and_all_turns_counted_once(
    settings: Settings, tmp_path: Path
) -> None:
    vault = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, vault)
    owner.initialize()
    ids = [
        owner.ingest_event(
            user_text="我喜欢乌龙茶。", assistant_text="好的" + str(i), timestamp_utc=1700000000 + i
        )["id"]
        for i in range(41)
    ]
    owner.save_episode(
        episode_id="arch_a",
        batch_id="batch_a",
        period="p",
        month="2023-11",
        start_ts=1700000000,
        end_ts=1700000019,
        overview="旧",
        bullets=["旧条目"],
        tags=["demo"],
        evidence_event_ids=ids[:20],
        mode="harness",
        mark_events_archived=True,
    )
    root = tmp_path / "shadow"
    target = root / "baseline/owner.sqlite3"
    target.parent.mkdir(parents=True)
    with closing(owner._connect(readonly=True)) as c, closing(sqlite3.connect(target)) as dst:
        c.backup(dst)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    (root / "baseline.sha256").write_text(digest)
    with pytest.raises(ValueError):
        snapshot(root)
    target.chmod(0o400)
    assert snapshot(root) == (target, digest)
    with closing(read_snapshot(target)) as c:
        with pytest.raises(sqlite3.OperationalError):
            c.execute("UPDATE events SET archive_state='active'")
        groups = batches(c, vault, settings)
    assert [g.mode for g in groups] == ["harness", "active", "active"]
    assert [k for g in groups for k in g.mapping.values()] == ids
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    (root / "baseline.sha256").write_text("wrong")
    with pytest.raises(ValueError):
        snapshot(root)


async def test_historical_worker_encrypted_resume_and_true_witnesses(
    tmp_path: Path, settings: Settings
) -> None:
    vault = Vault(settings.effective_encryption_key)
    settings.hermes_base_url = "http://hermes-agent:8642/p/memory-isolated"
    state = Checkpoints(tmp_path, "hash", vault)
    state.folder.mkdir()
    b = Batch(
        7,
        "episode-id",
        "harness",
        [
            {
                "id": "mem_private_1",
                "source_client": "antigravity_mac",
                "timestamp": "2026-01-10",
                "user": "我喜欢乌龙茶。",
                "assistant": "好",
            },
            {
                "id": "mem_private_2",
                "source_client": "antigravity_mac",
                "timestamp": "2026-01-10",
                "user": "这是另一轮。",
                "assistant": "文字" * 1900 + "林岚在白榆会馆工作。",
            },
        ],
    )
    summary = {
        "overview": "工作和饮品",
        "overview_evidence_ids": ["mem_01", "mem_02"],
        "bullets": [
            {"text": "用户喜欢乌龙茶。", "evidence_ids": ["mem_01"]},
            {"text": "林岚在白榆会馆工作。", "evidence_ids": ["mem_02"]},
        ],
        "tags": ["偏好"],
    }
    raw = {
        "facts": [
            {
                "topic": "饮品",
                "text": "用户喜欢乌龙茶。",
                "evidence_event_ids": ["mem_01"],
                "entities": ["林岚"],
            },
            {
                "topic": "工作",
                "text": "林岚在白榆会馆工作。",
                "evidence_event_ids": ["mem_02"],
                "entities": ["林岚", "白榆会馆", "BOISER"],
            },
        ]
    }
    fake = FakeLLMProvider("hermes", responses=[json.dumps(summary), json.dumps(raw)])
    worker = Worker(settings, state)
    worker.provider = fake
    await worker.process(b)
    await worker.process(b)
    assert len(fake.calls) == 2
    assert "mem_private" not in fake.calls[0]["user_prompt"]
    assert "白榆会馆" in fake.calls[0]["user_prompt"]
    assert all("白榆会馆".encode() not in p.read_bytes() for p in state.folder.iterdir())
    stored = state.load(b, "summary", archive_input(b))
    assert stored
    model = state.load(b, "facts", fact_input(b, stored))
    records = await resolve(b, stored, validate_facts(model, b), settings)
    assert records[0]["entities"] == ["BOISER"]
    assert records[1]["entities"] == ["林岚", "白榆会馆"]
    assert records[1]["entity_origins"]["林岚"]["evidence_event_ids"] == ["mem_private_2"]
    with pytest.raises(VaultError):
        state.load(b, "summary", {"other": "request"})
    raw["facts"][0]["evidence_event_ids"].append("mem_99")
    with pytest.raises(ValueError):
        validate_facts(raw, b)
    settings.hermes_base_url = "http://hermes-agent:8642"
    with pytest.raises(ValueError, match="isolated_hermes"):
        Worker(settings, state)


def _basis(i: int) -> bytes:
    return pack_semantic_vector([float(i == j) for j in range(DIM)])


def test_semantic_dedup_is_topic_sensitive_and_ignores_filtered_candidates() -> None:
    items = [
        {"topic": "BOAT", "text": "湖中有一条木船。", "evidence_event_ids": ["x"]},
        {"topic": "boat", "text": "江上的新船靠岸。", "evidence_event_ids": ["y"]},
        {"topic": "木屋", "text": "屋子由木料建成。", "evidence_event_ids": ["z"]},
    ]
    near = pack_semantic_vector([0.88, 0.475] + [0.0] * (DIM - 2))
    scores = matching_pairs(items, [_basis(0), near, near])
    assert scores == {1: {0}, 2: {1}}
    with pytest.raises(ValueError, match="missing_semantic"):
        matching_pairs(items, [_basis(0), near, b""])
    group = Batch(1, "old", "harness", [])
    chosen, held = choose(
        [dict(items[0], source="client")],
        [Proposed(group, row, j) for j, row in enumerate(items[1:])],
        scores,
        ContextIndex({"y": 0, "z": 1}, {}, {}),
        conservative=False,
    )
    assert [r.item for r in chosen] == [items[2]]
    assert held == {"trial_0001_00": "semantic_overlap"}
    index = DuplicateIndex()
    index.add(items[0])
    assert index.match(dict(items[0], text=" 湖中有一条木船！")) == "exact_repeat"
    assert index.match(dict(items[0], text="正好有两条船")) == "same_topic_and_source"


def test_conservative_mode_checks_owner_side_and_session_boundaries() -> None:
    p = Proposed(
        Batch(
            0,
            "arch",
            "server_llm",
            [
                {"id": "a", "user": "继续", "assistant": "好的 BOISER"},
                {"id": "b", "user": "做个实验", "assistant": "好的"},
            ],
        ),
        {
            "topic": "实验",
            "text": "BOISER 在做实验。",
            "evidence_event_ids": ["a", "b"],
            "entities": ["BOISER"],
            "supersedes_topic": None,
            "entity_origins": {"BOISER": {"kind": "mention", "evidence_event_ids": ["a"]}},
        },
        0,
    )
    contexts = ContextIndex({"a": 0, "b": 1}, {"a": None}, {})
    assert review_reason(p, set(), contexts) == "mixed_conversations"
    assert quality([p], contexts)["cross_conversation"] == 1
    contexts.unresolved.add("a")
    assert review_reason(p, set(), contexts) == "unresolved_group"
    assert quality([p], contexts)["cross_conversation"] == 0
    assert quality([p], contexts)["unresolved_group"] == 1
    contexts.unresolved.clear()
    contexts.groups["b"] = 0
    assert review_reason(p, set(), contexts) == "short_without_task"
    contexts.followups["a"] = "b"
    assert review_reason(p, set(), contexts) == "assistant_only_owner"
    assert quality([p], contexts)["owner_assistant_only"] == 1
    p.batch.events[0]["user"] = "BOISER 是谁？"
    assert review_reason(p, set(), contexts) == "owner_mention_needs_review"
    p.item["entity_origins"]["BOISER"]["kind"] = "owner_statement"
    assert review_reason(p, set(), contexts) is None
    assert review_reason(p, {"a"}, contexts) == "no_direct_new_witness"
    assert review_reason(p, {"a", "b"}, contexts) == "evidence_already_covered"
    p.batch.mode = "active"
    assert review_reason(p, set(), contexts) == "not_archived"


def test_legacy_bucket_uses_authenticated_origin_or_stays_single(settings: Settings) -> None:
    v = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, v)
    owner.initialize()
    ids = [
        owner.ingest_event(
            user_text=user,
            assistant_text=str(i),
            conversation_id="legacy_antigravity",
            timestamp_utc=1700000000 + i,
        )["id"]
        for i, user in enumerate(("查看配置", "继续吧", "关于茶叶", "未知一", "未知二"))
    ]
    with closing(owner._connect(readonly=False)) as db, db:
        for eid, conversation, step in zip(
            ids[:3], ("repo", "repo", "tea"), (0, 2, 0), strict=True
        ):
            row = db.execute("select * from events where id=?", (eid,)).fetchone()
            ev = owner._decode_event_row(db, row, include_amendments=False)
            position = {
                "conversation_id": conversation,
                "user_step": step,
                "assistant_step": step + 1,
            }
            blob = v.seal(_position_ctx(owner, ev), position)
            db.execute("insert into agy_origins(event_id,position_blob) values(?,?)", (eid, blob))
        info = conversations(db, settings, v)
        assert not info.mixed(set(ids[:2])) and info.mixed(set(ids[:3]))
        assert info.mixed(set(ids[3:])) and info.stats["unresolved_legacy"] == 2
        assert not info.confirmed_cross(set(ids[3:]))
        assert info.confirmed_cross(set(ids[:3]))
        assert info.followups == {ids[1]: ids[0]}
        assert info.missing_task({ids[1]}) and not info.missing_task(set(ids[:2]))
        assert info.stats["corrected_conversations"] == 3


def test_integrity_check_includes_earlier_cells_and_storage_types() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("create table events (body, vector, stamp)")
        db.execute("insert into events values (1, X'02', 42)")
        initial = _fingerprint(db, "events")
        db.execute("update events set body = X'31'")
        changed = _fingerprint(db, "events")
        assert initial != changed
        db.execute("update events set vector = X'03'")
        assert changed != _fingerprint(db, "events")


def _test_snapshot(tmp_path: Path, s: Settings, vault: Vault) -> tuple[Path, str, list[str]]:
    owner = OwnerStore(s, vault)
    owner.initialize()
    ids = [
        owner.ingest_event(
            user_text=user,
            assistant_text=reply,
            timestamp_utc=1700000000 + i,
            conversation_id="test",
            metadata={"user_step": 2 * i, "assistant_step": 2 * i + 1},
            embedding=_basis(i),
        )["id"]
        for i, (user, reply) in enumerate(
            [
                ("我喜欢乌龙茶。", "好的。"),
                ("继续吧", "林岚在白榆会馆工作。"),
                ("那天气呢？", "今天有小雨。"),
            ]
        )
    ]
    owner.save_episode(
        episode_id="ep",
        batch_id="old",
        period="p",
        month="2023-11",
        mode="harness",
        start_ts=1700000000,
        end_ts=1700000002,
        overview="旧",
        bullets=["事例"],
        evidence_event_ids=ids,
        tags=["旧"],
    )
    owner.record_fact(
        fact_id="direct",
        topic="设备",
        text="我的主机叫 DX4600。",
        source="client",
        embedding=_basis(4),
    )
    owner.record_fact(
        fact_id="legacy",
        topic="天气",
        text="旧天气记录。",
        source="episode:ep",
        entities=["天气预报"],
        evidence_event_ids=[ids[2]],
        embedding=_basis(5),
        links=[{"dst_id": "direct", "relation": "related"}],
    )
    root = tmp_path / "experiment"
    dest = root / "baseline/owner.sqlite3"
    dest.parent.mkdir(parents=True)
    with closing(owner._connect(readonly=True)) as conn, closing(sqlite3.connect(dest)) as dst:
        conn.backup(dst)
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    dest.chmod(0o400)
    (root / "baseline.sha256").write_text(digest)
    (root / "checkpoints").mkdir()
    return root, digest, ids


async def test_complete_trial_keeps_originals_and_checks_provenance(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = Vault(settings.effective_encryption_key)
    root, digest, ids = _test_snapshot(tmp_path, settings, v)
    path = snapshot(root)[0]
    with closing(read_snapshot(path)) as db:
        (group,) = batches(db, v, settings)
    with pytest.raises(ValueError, match="invalid_run_name"):
        await run(root, settings, partial=False, target="../data")
    with pytest.raises(ValueError, match="missing_checkpoint"):
        await run(root, settings, partial=False, target="end")
    summary = {
        "overview": "个人习惯与工作",
        "overview_evidence_ids": list(group.mapping),
        "structured_bullets": [{"text": "个人习惯", "evidence_ids": ["mem_01"]}],
    }
    raw = {
        "facts": [
            {"topic": topic, "text": text, "entities": names, "evidence_event_ids": [eid]}
            for (topic, text, names), eid in zip(
                [
                    ("饮品", "用户喜欢乌龙茶。", []),
                    ("工作", "林岚在白榆会馆工作。", ["林岚", "白榆会馆"]),
                    ("天气", "今天有小雨。", []),
                ],
                group.mapping,
                strict=True,
            )
        ]
    }
    raw["facts"][1]["evidence_event_ids"].insert(0, "mem_01")
    cp = Checkpoints(root, digest, v)
    cp.save(group, "summary", archive_input(group), summary)
    cp.save(group, "facts", fact_input(group, summary), raw)
    with pytest.raises(ValueError, match="missing_vectors"):
        await run(root, settings, partial=False, target="end")
    records = await resolve(group, summary, raw, settings)
    assert "BOISER" not in document(records[0])
    with (root / "vectors.enc").open("wb") as f:
        for i, item in enumerate(records):
            k = key(v, document(item))
            encrypted = seal_vector_blob(v, CONTEXT + ":" + k, _basis(i))
            f.write(k.encode() + b" " + encrypted + b"\n")
    assert len(load_vectors(root / "vectors.enc", v)) == 3
    report = await run(root, settings, partial=False, target="end")
    initial, fresh, supplement = report["variants"].values()
    assert initial["facts"] == 2 and initial["entity_edges"] == 1
    assert fresh["facts"] == 4 and fresh["new_facts"] == 3
    assert fresh["cited_events"] == 3 and fresh["provenance_events"] == 2
    assert fresh["short_witnesses"] == fresh["short_turns"] == 1
    assert fresh["short_with_task"] == 1
    assert fresh["new_quality"]["owner_self"] == 1
    assert fresh["inspector"]["new_facts"] == 3
    assert fresh["inspector"]["owner_links"] == 1
    assert supplement["old_links_added"] == 1 and supplement["new_facts"] == 2
    assert supplement["held"] == {"same_topic_and_source": 1}
    assert supplement["prior_entities_retained"] == 1
    assert supplement["selected_entities"]["DX4600"] == 1
    assert supplement["imported_coverage"] == [3]
    assert supplement["imported_witnesses"] == [2]
    assert "林岚" not in json.dumps(report, ensure_ascii=False)
    assert not any(e in json.dumps(report) for e in ids)
    assert snapshot(root)[1] == digest
    with closing(read_snapshot(path)) as original:
        assert len(read_facts(original, v)) == 2
    out = root / "results/end"
    with closing(read_snapshot(out / "rebuilt/owner.sqlite3")) as rebuilt:
        assert rebuilt.execute("select id from trial_prior_facts").fetchone()[0] == "legacy"
        assert rebuilt.execute("select count(*) from trial_prior_fact_links").fetchone()[0] == 1
        assert rebuilt.execute("select count(*) from fact_links").fetchone()[0] == 0
    with pytest.raises(ValueError, match="result_exists"):
        await run(root, settings, partial=False, target="end")

    # Both variants use some of the same evidence. Review each sampled case once.
    async def respond(**kwargs):
        content = kwargs["user_prompt"]
        for value in [*ids, "trial_", "BOISER", "supplement", "rebuilt"]:
            assert value not in content
        cases = json.loads(content)["cases"]
        return SimpleNamespace(
            text=json.dumps(
                {
                    "results": [
                        {
                            "case": c["case"],
                            "claim_grade": "full",
                            "label_grade": "all" if c["labels"] else "empty",
                        }
                        for c in cases
                    ]
                }
            )
        )

    fake = SimpleNamespace(generate_json=AsyncMock(side_effect=respond), close=AsyncMock())
    monkeypatch.setattr(
        "scripts.review_entity_trial.Worker", lambda *_: SimpleNamespace(provider=fake)
    )
    await review(root, "end", settings, False)
    assert not fake.generate_json.called
    await review(root, "end", settings, True, jobs=2)
    await review(root, "end", settings, True)
    assert fake.generate_json.await_count == 1
    audit = json.loads((out / "audit.json").read_bytes())
    assert audit["unique"] == 3
    assert audit["groups"]["supplement"]["full"] == 2
    assert audit["groups"]["rebuilt"]["empty"] == 2
    assert "林岚".encode() not in (out / "audit/000.enc").read_bytes()


def test_evidence_reviewer_requires_matching_cases_and_grades() -> None:
    rows = {
        str(i): {"labels": ["林岚"], "claim": "工作", "evidence": ["甲" * 24000]} for i in range(5)
    }
    parts = partition(rows)
    assert [len(b) for b in parts] == [2, 2, 1]
    assert [len(b) for b in partition(rows, small=True)] == [1, 1, 1, 1, 1]
    assert [len(b) for b in partition({str(i): {} for i in range(7)}, small=True)] == [3, 3, 1]
    row = {"claim_grade": "partial", "label_grade": "review", "case": "c1"}
    with pytest.raises(ValueError, match="incomplete"):
        grades({"results": [row]}, parts[0])
    with pytest.raises(ValueError, match="mismatched_case"):
        grades({"results": [row, row]}, parts[0])
    with pytest.raises(ValueError, match="mismatched_case"):
        grades({"results": [dict(row, label_grade="empty")]}, parts[2])
    with pytest.raises(ValueError, match="invalid_grade"):
        grades({"results": [dict(row, claim_grade="guess")]}, parts[2])
    assert list(grades({"results": [row]}, parts[2])) == list(parts[2])
