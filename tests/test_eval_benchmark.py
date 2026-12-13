"""Unit & integration tests for hakimi_memory.eval_benchmark."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

import pytest

from hakimi_memory.eval_benchmark import (
    _T_NOW,
    CATEGORY_LABELS,
    EMBEDDING_DIM,
    SyntheticSemanticEmbedder,
    _populate_benchmark_corpus,
    format_pretty_report,
    main,
    run_builtin_benchmark,
    run_builtin_benchmark_async,
)
from hakimi_memory.vault import cosine_similarity_blobs, is_semantic_blob


def test_synthetic_embedder_semantic_paraphrase_similarity() -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    v_doc = emb.embed_sync("BOISER 习惯喝少冰无糖燕麦拿铁，下午写代码偏爱深度烘焙浓缩。")
    v_paraphrase = emb.embed_sync("早上买什么提神饮料最合胃口")
    v_unrelated = emb.embed_sync(
        "机箱前置三把十四厘米进风扇在核心温度突破七十八摄氏度时切换满速静音曲线"
    )

    assert is_semantic_blob(v_doc)
    assert is_semantic_blob(v_paraphrase)
    assert v_doc == emb.embed_sync("BOISER 习惯喝少冰无糖燕麦拿铁，下午写代码偏爱深度烘焙浓缩。")

    sim_same_concept = cosine_similarity_blobs(v_doc, v_paraphrase)
    sim_unrelated = cosine_similarity_blobs(v_doc, v_unrelated)
    assert sim_same_concept is not None and sim_same_concept > 0.70
    assert sim_unrelated is not None and sim_unrelated < 0.20


def test_builtin_benchmark_schema_speed_and_ablation_ordering() -> None:
    t0 = time.perf_counter()
    report = run_builtin_benchmark()
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"Benchmark took too long: {elapsed:.3f}s"

    # Must be cleanly JSON-serializable
    encoded = json.dumps(report, ensure_ascii=False)
    decoded = json.loads(encoded)
    assert decoded["generated_at"].endswith("Z")
    assert decoded["top_k"] == 5

    # Corpus stats coverage across all 5 layers
    cs = decoded["corpus_stats"]
    assert 25 <= cs["total_docs"] <= 50
    assert cs["facts_total"] >= 15
    assert cs["facts_superseded"] >= 2
    assert cs["episodes"] >= 2
    assert cs["events"] >= 6
    assert cs["notebook"] >= 2
    assert cs["notes"] >= 2
    assert cs["embedding_dim"] == EMBEDDING_DIM
    assert 16 <= cs["total_queries"] <= 24

    # All 6 required categories present
    assert set(decoded["by_category"].keys()) == set(CATEGORY_LABELS.keys())

    # 4-mode ablation comparison
    ablations = {a["mode"]: a for a in decoded["ablations"]}
    assert list(ablations.keys()) == ["fts_only", "vector_only", "no_graph", "full_hybrid"]

    fts = ablations["fts_only"]
    vec = ablations["vector_only"]
    no_graph = ablations["no_graph"]
    full = ablations["full_hybrid"]

    # Summary matches full_hybrid
    sm = decoded["summary_metrics"]
    for key in ("recall_at_1", "recall_at_3", "recall_at_5", "mrr", "ndcg_at_5", "passed_cases"):
        assert sm[key] == full[key]

    # Full Hybrid strictly dominates all single-channel & no-graph baselines
    assert full["recall_at_5"] == 1.0
    assert full["passed_cases"] == full["total_cases"]
    assert full["mrr"] > no_graph["mrr"] > vec["mrr"] > fts["mrr"]
    assert full["ndcg_at_5"] > no_graph["ndcg_at_5"] > vec["ndcg_at_5"] > fts["ndcg_at_5"]
    assert full["recall_at_5"] > no_graph["recall_at_5"]
    assert vec["recall_at_5"] > fts["recall_at_5"]


def test_builtin_benchmark_category_behaviors_and_determinism() -> None:
    r1 = run_builtin_benchmark()
    r2 = run_builtin_benchmark()

    # Exact deterministic metric reproducibility
    assert r1["summary_metrics"]["recall_at_1"] == r2["summary_metrics"]["recall_at_1"]
    assert r1["summary_metrics"]["mrr"] == r2["summary_metrics"]["mrr"]
    assert r1["summary_metrics"]["ndcg_at_5"] == r2["summary_metrics"]["ndcg_at_5"]
    assert [c["ablation_ranks"] for c in r1["cases"]] == [c["ablation_ranks"] for c in r2["cases"]]

    cases_by_cat: dict[str, list[dict]] = {}
    saw_fts_rank_1 = False
    saw_vec_rank_1 = False
    for c in r1["cases"]:
        cases_by_cat.setdefault(c["category"], []).append(c)
        for h in c["top_hits"]:
            bd = h["score_breakdown"]
            if bd["fts_rank"] is not None:
                assert bd["fts_rank"] >= 1, "fts_rank must be 1-based (matching debug_search)"
                if bd["fts_rank"] == 1:
                    saw_fts_rank_1 = True
            if bd["vec_rank"] is not None:
                assert bd["vec_rank"] >= 1, "vec_rank must be 1-based (matching debug_search)"
                if bd["vec_rank"] == 1:
                    saw_vec_rank_1 = True
    assert saw_fts_rank_1 and saw_vec_rank_1

    # Semantic paraphrase: FTS fails, Vector & Full Hybrid succeed
    for c in cases_by_cat["semantic_paraphrase"]:
        assert c["ablation_ranks"]["fts_only"] is None
        assert c["ablation_ranks"]["vector_only"] is not None
        assert c["ablation_ranks"]["full_hybrid"] == 1
        assert c["passed"] is True

    # 1-hop graph: no_graph misses connected fact, full_hybrid surfaces it with via_hop=1
    for c in cases_by_cat["entity_graph_1hop"]:
        assert c["ablation_ranks"]["fts_only"] is None
        assert c["ablation_ranks"]["vector_only"] is None
        assert c["ablation_ranks"]["no_graph"] is None
        assert c["ablation_ranks"]["full_hybrid"] is not None
        expected_hits = [h for h in c["top_hits"] if h["expected"]]
        assert expected_hits and expected_hits[0]["via_hop"] == 1
        assert expected_hits[0]["score_breakdown"]["graph_boost"] > 0.0

    # Bi-temporal as_of: forbidden superseded/future facts never appear in top_hits
    for c in cases_by_cat["bitemporal_as_of"]:
        assert c["passed"] is True
        assert c["ablation_ranks"]["full_hybrid"] == 1
        assert not any(h["forbidden"] for h in c["top_hits"])


@pytest.mark.asyncio
async def test_benchmark_parity_with_production_retriever_recall() -> None:
    """Verify full_hybrid top hits align with HybridRetriever.recall() on standard queries."""
    with tempfile.TemporaryDirectory(prefix="hakimi-bench-parity-") as tmp:
        bundle = _populate_benchmark_corpus(Path(tmp))
        standard_cases = [c for c in bundle.cases if c.as_of is None and c.tag_filter is None]
        assert len(standard_cases) >= 12
        for case in standard_cases:
            rec = await bundle.retriever.recall(
                case.query,
                limit=5,
                layers=case.layers,
                source_clients=case.source_clients,
                include_superseded=False,
                expand_hops=1,
                now=_T_NOW,
            )
            hit_ids = [it["id"] for it in rec["items"]]
            assert any(eid in hit_ids for eid in case.expected_ids), (
                f"Production HybridRetriever.recall missed expected {case.expected_ids} "
                f"for {case.case_id}; got {hit_ids}"
            )
            for fid in case.forbidden_ids:
                assert fid not in hit_ids
        bundle.retriever.invalidate()


@pytest.mark.asyncio
async def test_run_builtin_benchmark_safe_inside_running_event_loop() -> None:
    # Both async and sync entrypoints must work cleanly inside an active asyncio loop.
    async_res = await run_builtin_benchmark_async(top_k=5)
    sync_res = run_builtin_benchmark(top_k=5)
    assert async_res["summary_metrics"]["mrr"] == sync_res["summary_metrics"]["mrr"]
    assert sync_res["summary_metrics"]["passed_cases"] == sync_res["summary_metrics"]["total_cases"]


def test_cli_pretty_and_json_modes(capsys: pytest.CaptureFixture[str]) -> None:
    rc_pretty = main([])
    assert rc_pretty == 0
    out_pretty = capsys.readouterr().out
    assert "Full Hybrid RRF" in out_pretty
    assert "FTS5 Only" in out_pretty
    assert "18/18 passed" in out_pretty

    rc_json = main(["--json", "--top-k", "5"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary_metrics"]["recall_at_5"] == 1.0
    assert len(payload["ablations"]) == 4
    assert "Full Hybrid RRF" in format_pretty_report(payload)
