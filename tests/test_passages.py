"""AGY passage trial regression and privacy tests. No external network requests."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hakimi_memory.eval_passages import audit, compare, run, synthetic_events, trial_owner
from hakimi_memory.passages import (
    AGY_SOURCES,
    PASSAGE_BYTES,
    PassageIndex,
    event_body,
    split_passages,
)
from hakimi_memory.pipeline.embedder import EmbeddingService
from hakimi_memory.retrieval import HybridRetriever
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, pack_semantic_vector


def _vec(i, dim=768):
    v = [0] * dim
    v[i] = 1
    return pack_semantic_vector(v)


@pytest.mark.parametrize("limit", [32, 181, PASSAGE_BYTES])
@pytest.mark.parametrize(
    "body",
    [
        "",
        "短",
        "🌱" * 2600,
        "a" * 10001,
        "松鼠在枝头。" * 1200,
        "  heading\r\n\n## Markdown\n\x60\x60\x60python\nprint('🍀')\n\x60\x60\x60\n" * 190 + "  ",
    ],
)
def test_lossless_overlapping_spans(limit, body):
    spans = split_passages(body, byte_limit=limit)
    previous = 0
    parts = []
    for span in spans:
        assert 0 <= span.start <= previous < span.end <= len(body)
        if previous:
            assert span.start < previous
        assert len(span.extract(body).encode()) <= limit
        parts.append(span.extract(body)[previous - span.start :])
        previous = span.end
    assert "".join(parts) == body


def test_split_boundaries_and_budget():
    body = "a" * 74 + "\n\n" + "b" * 60 + "。" + "c" * 95
    spans = split_passages(body, byte_limit=100)
    assert spans[0].end == 76
    assert spans[1].end == 137
    with pytest.raises(ValueError):
        split_passages(body, byte_limit=1)


async def test_full_fts_both_roles_raw_legacy_and_scope(settings):
    store = OwnerStore(settings, Vault(settings.effective_encryption_key))
    middle = "前言" * 550 + " 雨燕逆风实验 quartzglass " + "结束" * 340
    for i, source in enumerate((*AGY_SOURCES, "qq_private")):
        store.ingest_event(
            user_text=middle if i != 1 else "整理",
            assistant_text=middle if i == 1 else "好",
            event_id=f"item{i}",
            tag="memo",
            embedding=_vec(i),
            source_client=source,
            verbatim="旧格式里的独有细节 lavenderquilt",
        )
    old = HybridRetriever(settings, store)
    index = PassageIndex(settings.embedding_model, settings.embedding_dim)
    new = HybridRetriever(settings, store, passages=index)
    assert not (await old.recall("quartzglass"))["items"]
    for phrase in ("quartzglass", "雨燕逆风实验", "lavenderquilt"):
        hits = (await new.recall(phrase, include_raw_evidence=True))["items"]
        assert {hit["id"] for hit in hits} == {"item0", "item1"}
        for hit in hits:
            assert phrase in hit["text"]
            assert hit["evidence_event_ids"] == [hit["id"]]
            assert hit["evidence_events"][0]["id"] == hit["id"]
    assert not (await new.recall("quartzglass", layers=["facts"]))["items"]
    assert not (await new.recall("quartzglass", time_end=1))["items"]
    assert not (await new.recall("quartzglass", source_clients=["qq_private"]))["items"]
    nearby = await new.debug_search(
        "前几天的雨燕实验是怎么做的？", enable_vector=False, source_filter=AGY_SOURCES
    )
    assert "quartzglass" in nearby["results"][0]["text"]
    assert nearby["results"][0]["score_breakdown"]["passage"]["channel"] == "keywords"
    assert all("quartzglass" not in h["text"] for h in (await new.recall(""))["items"])
    assert "passage_vectors" not in old.snapshot_stats()


async def test_best_child_before_top_k_parent_retained_and_filtered(settings):
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    text = ("笔记" * 230 + "中段藏有重要事项\n") * 160
    owner.ingest_event(user_text="记录", assistant_text=text, event_id="long", embedding=_vec(0))
    owner.ingest_event(
        user_text="其他", assistant_text="次要事项", event_id="short", embedding=_vec(2)
    )
    owner.ingest_event(
        user_text="另一个来源",
        assistant_text="禁止发送",
        event_id="other",
        source_client="tg_private",
        embedding=_vec(3),
    )
    before = owner.cursor()
    events = [ev for ev, _ in owner.load_all_event_vectors()]

    async def encode(chunk):
        assert "禁止发送" not in chunk
        return _vec(1) if "重要事项" in chunk else pack_semantic_vector([1, 1] + [0] * 766)

    index = await PassageIndex.build(
        events, model=settings.embedding_model, dim=768, embed=encode, max_inputs=300
    )
    retriever = HybridRetriever(settings, owner, passages=index)
    assert retriever.snapshot_stats()["passage_vectors"] > 120
    assert retriever.snapshot_stats()["by_layer"]["events"] == 3
    assert not index.rows("long", "different contents")
    assert not index.rows("other", event_body(events[0]))
    result = await retriever.debug_search(
        "别的说法", query_vector=_vec(1), enable_fts=False, source_filter=AGY_SOURCES, top_k=2
    )
    first, second = result["results"]
    assert (first["id"], second["id"]) == ("long", "short")
    assert first["score_breakdown"]["passage"]["channel"] == "semantic"
    assert "重要事项" in first["text"]
    assert first["score_breakdown"]["vec_sim"] == 1.0
    assert result["query_analysis"]["candidate_counts"]["vector_hits"] == 2
    assert (await retriever.recall("", query_vector=_vec(0)))["items"][0]["id"] == "long"
    assert not (
        await retriever.debug_search("别的说法", query_vector=_vec(1), enable_vector=False)
    )["results"]
    assert owner.cursor() == before
    assert owner.get_event("long")["dialogue"]["assistant"] == text


async def test_preflight_dedup_validation_and_stale_rows(settings):
    first = synthetic_events()[0]
    duplicate = {**first, "id": "copy"}
    calls = AsyncMock(return_value=_vec(1))
    opts = dict(model=settings.embedding_model, dim=settings.embedding_dim, embed=calls)
    with pytest.raises(ValueError, match="budget"):
        await PassageIndex.build([first], max_inputs=1, **opts)
    calls.assert_not_called()
    index = await PassageIndex.build([first, duplicate], max_inputs=10, **opts)
    assert calls.await_count == len(split_passages(event_body(first)))
    assert index.rows(first["id"], event_body(first))
    assert not index.rows(first["id"], "stale")
    with pytest.raises(ValueError, match="mismatch"):
        HybridRetriever(settings, None, passages=PassageIndex("wrong-model", 768))
    for invalid in (None, _vec(0, 64), pack_semantic_vector([0] * 768), b"bad"):
        calls.return_value = invalid
        with pytest.raises(ValueError, match="invalid"):
            await PassageIndex.build([first], max_inputs=10, **opts)


async def test_vertex_strict_never_truncates_or_falls_back(settings):
    values = [1.0] + [0.0] * 767
    embedding = SimpleNamespace(values=values, statistics=SimpleNamespace(truncated=False))
    call = AsyncMock(return_value=SimpleNamespace(embeddings=[embedding]))
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(embed_content=call)))
    fallback = AsyncMock()
    service = EmbeddingService(settings, vertex_client=client, developer_client=fallback)
    text = "  a" * 3000 + "\n"
    assert await service.embed_strict(text) == _vec(0)
    assert call.call_args.kwargs["contents"] == [f"title: none | text: {text.strip()}"]
    assert call.call_args.kwargs["config"].auto_truncate is False
    embedding.statistics.truncated = True
    with pytest.raises(ValueError, match="truncated"):
        await service.embed_strict(text)
    call.return_value = SimpleNamespace(embeddings=[])
    with pytest.raises(ValueError, match="count"):
        await service.embed_strict(text)
    call.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await service.embed_strict(text)
    fallback.aio.models.embed_content.assert_not_awaited()
    await service.close()


async def test_read_only_trial_no_raw_outputs_or_network(settings, monkeypatch):
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    private = "privatemarker"
    owner.ingest_event(
        user_text="开头",
        assistant_text="a" * 1000 + f" {private} " + "b" * 500,
        event_id="sensitiveid",
    )
    digest = hashlib.sha256(owner.db_path.read_bytes()).hexdigest()
    network = AsyncMock(side_effect=AssertionError("unexpected network"))
    monkeypatch.setattr(EmbeddingService, "embed_strict", network)
    with trial_owner(settings, owner.db_path) as trial:
        assert trial.db_path != owner.db_path
        counts, probes = audit([ev for ev, _ in trial.load_all_event_vectors()])
        index = PassageIndex(settings.embedding_model, settings.embedding_dim)
        report = await compare(trial, index, probes)
        assert counts["reconstructed_events"] == 1
        assert counts["omitted_chars"] == len(private) + 2
        assert report["current"]["middle"]["top5"] == 0
        assert report["trial"]["middle"]["visible_top5"] == 1
        assert private not in json.dumps(report) and "sensitiveid" not in json.dumps(report)
        trial.ingest_event(user_text="隔离", assistant_text="测试")
        assert trial.cursor() == owner.cursor() + 1
    assert not trial.db_path.exists()
    assert hashlib.sha256(owner.db_path.read_bytes()).hexdigest() == digest
    network.assert_not_called()


async def test_cli_vertex_path_uses_only_fixtures_and_keeps_original(settings, monkeypatch):
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    secret = "unpublishedword"
    owner.ingest_event(
        user_text=secret, assistant_text=secret * 200, event_id="private", embedding=_vec(0)
    )
    before = owner.cursor()
    calls = []

    async def stub(self, text, *, task_type):
        assert self.owner is None and secret not in text
        calls.append(task_type)
        return _vec(1)

    monkeypatch.setattr(EmbeddingService, "embed_strict", stub)
    monkeypatch.setenv("HAKIMI_MEMORY_ENCRYPTION_KEY", settings.effective_encryption_key)
    report = await run(owner.db_path, synthetic_vertex=True, limit=1)
    assert owner.cursor() == before and owner.get_event("passage_demo_0") is None
    assert report["coverage"]["events"] == 1
    assert calls.count("RETRIEVAL_QUERY") == len(synthetic_events())
    assert report["synthetic_vertex"]["trial"]["child_vectors"] > len(synthetic_events())
    assert len(calls) == report["synthetic_vertex"]["inputs"]
    assert secret not in json.dumps(report)
