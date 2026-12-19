"""Comprehensive tests for Zone K Isolated Knowledge Vault, multimodal embedder, strict
auto-distiller, REST/MCP/Inspector APIs, backup/restore, and constellation zone=4 projection.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import zlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.exporter import MemoryExporter
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.pipeline.embedder import EmbeddingService
from hakimi_memory.pipeline.knowledge_distiller import (
    KnowledgeDistiller,
    _passes_strict_gate,
)
from hakimi_memory.pipeline.knowledge_ingestor import (
    KnowledgeIngestor,
    chunk_bibtex,
    chunk_latex,
    chunk_markdown,
    extract_pdf_pages,
)
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.knowledge_store import (
    KnowledgeStore,
    sanitize_preview_data_url,
)
from hakimi_memory.vault import Vault, is_semantic_blob, pack_semantic_vector

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SESSION_TOKEN,
    SESSION_TOKEN,
    WORLD_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

INSPECTOR_TOKEN = "zone-k-test-inspector-token-999"

# Valid 1x1 transparent PNG bytes
TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

CLEAN_SVG_BYTES = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 60">'
    b"<title>Zone K Astrolabe Ring</title>"
    b'<rect width="120" height="60" fill="#0f172a"/>'
    b'<text x="12" y="34" fill="#fbbf24">Outer Ring Topology</text>'
    b"</svg>"
)


def _build_minimal_pdf(text_lines: list[str], *, compress: bool = True) -> bytes:
    """Construct a valid minimal PDF with optional FlateDecode content stream."""
    ops = ["BT", "/F1 12 Tf", "72 720 Td"]
    for idx, line in enumerate(text_lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            ops.append("T*")
        ops.append(f"({escaped}) Tj")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")
    if compress:
        payload = zlib.compress(stream)
        header = f"<< /Length {len(payload)} /Filter /FlateDecode >>".encode("ascii")
    else:
        payload = stream
        header = f"<< /Length {len(payload)} >>".encode("ascii")
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n"
        b"4 0 obj\n" + header + b"\nstream\n" + payload + b"\nendstream\nendobj\n%%EOF\n"
    )


class FakeMultimodalEmbedder(FakeEmbedder):
    """Deterministic FakeEmbedder supporting native embed_media_bytes for Zone K tests."""

    def __init__(self, dim: int = 32) -> None:
        super().__init__(dim=dim)
        self.media_calls: list[dict[str, Any]] = []
        self.owner_cache_flags: list[bool] = []

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> bytes:
        self.owner_cache_flags.append(bool(use_owner_cache))
        return await super().embed_one(text, task_type=task_type, use_owner_cache=use_owner_cache)

    async def embed_media_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        caption: str | None = None,
    ) -> bytes | None:
        self.media_calls.append({"mime_type": mime_type, "size": len(data), "caption": caption})
        if mime_type == "image/svg+xml":
            return None
        seed_text = f"{mime_type} {caption or ''} {hashlib.sha256(data).hexdigest()[:8]}"
        return self._vec(seed_text)


# ---------------------------------------------------------------------------
# 1. Config, Encryption-at-Rest, CRUD, & Strict Preview URL Sanitization
# ---------------------------------------------------------------------------


def test_knowledge_store_encryption_perms_crud_and_sanitization(
    settings: Settings, vault_key: str
) -> None:
    assert settings.knowledge_enabled is True
    assert settings.knowledge_auto_distill_enabled is True
    assert settings.knowledge_max_upload_bytes == 15 * 1024 * 1024
    assert settings.knowledge_db_path == settings.memory_data_dir / "knowledge.sqlite3"

    vault = Vault(vault_key)
    store = KnowledgeStore(settings, vault)
    store.initialize()

    assert store.db_path.is_file()
    if os.name == "posix":
        assert (stat.S_IMODE(store.db_path.lstat().st_mode) & 0o777) == 0o600

    secret_phrase = "绝密核心公式推导_ZONE_K_CRYPTO_SENTINEL_771"
    vec_a = pack_semantic_vector([1.0, 0.0, 0.0, 0.0])
    svg_b64 = base64.b64encode(CLEAN_SVG_BYTES).decode("ascii")
    good_svg_url = f"data:image/svg+xml;base64,{svg_b64}"

    created = store.upsert_document_with_chunks(
        title="双时态知识舱加密验证",
        summary=f"摘要包含 {secret_phrase}",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        tags=["zone-k", "fernet"],
        entities=["KnowledgeStore", "Fernet"],
        evidence_event_ids=["ev_1001"],
        preview_data_url=good_svg_url,
        formula_latex=r"\mathcal{L}(\theta) = \sum_i \|x_i - \mu_k\|^2",
        dedupe_key="unit-doc-1",
        chunks=[
            {
                "modality": "text",
                "section_heading": "1. 加密不变量",
                "text": f"正文包含 {secret_phrase} 与完整推导。",
                "formula_latex": r"\cos(\theta) = \frac{a \cdot b}{\|a\|\|b\|}",
                "vector": vec_a,
            }
        ],
    )
    doc = created["doc"]
    assert created["chunks_created"] == 1
    assert created["deduplicated"] is False
    assert doc["node_id"] == f"knowledge:{doc['id']}"
    assert doc["preview_data_url"] == good_svg_url

    # ZERO plaintext on disk in knowledge.sqlite3!
    raw_disk = store.db_path.read_bytes()
    assert secret_phrase.encode("utf-8") not in raw_disk
    assert "双时态知识舱加密验证".encode() not in raw_disk

    # Verify exact Fernet AADs in SQLite
    conn = store._connect(readonly=True)
    try:
        drow = conn.execute("SELECT id, payload_blob FROM knowledge_docs").fetchone()
        crow = conn.execute("SELECT id, payload_blob, vector_blob FROM knowledge_chunks").fetchone()
        assert (
            vault.open(f"knowledge:doc:{drow['id']}", drow["payload_blob"])["title"]
            == "双时态知识舱加密验证"
        )
        assert (
            secret_phrase
            in vault.open(f"knowledge:chunk:{crow['id']}", crow["payload_blob"])["text"]
        )
        assert vault.open(f"knowledge:vec:{crow['id']}", crow["vector_blob"])
    finally:
        conn.close()

    # Dedupe upsert increments heat and preserves doc ID
    again = store.upsert_document_with_chunks(
        title="双时态知识舱加密验证（更新）",
        origin="manual_note",
        category="architecture",
        modality="markdown",
        dedupe_key="unit-doc-1",
        chunks=[{"modality": "text", "text": "更新后的正文内容。", "vector": vec_a}],
    )
    assert again["deduplicated"] is True
    assert again["doc"]["id"] == doc["id"]
    assert again["doc"]["heat"] >= 2

    # List / Get / Update / Delete
    listed = store.list_documents(category="architecture", origin="manual_note")
    assert len(listed) == 1
    fetched = store.get_document(doc["id"], include_chunks=True)
    assert fetched is not None and len(fetched["chunks"]) == 1

    patched = store.update_document(doc["id"], pinned=True, tags=["pinned-tag"])
    assert patched is not None and patched["pinned"] is True and patched["tags"] == ["pinned-tag"]

    st = store.stats()
    assert st["total_docs"] == 1
    assert st["total_chunks"] == 1
    assert st["vector_coverage"] == 1.0

    assert store.delete_document(doc["id"]) is True
    assert store.get_document(doc["id"]) is None
    assert store.stats()["total_docs"] == 0


def test_preview_data_url_strict_sanitization() -> None:
    png_url = "data:image/png;base64," + base64.b64encode(TINY_PNG_BYTES).decode("ascii")
    svg_url = "data:image/svg+xml;base64," + base64.b64encode(CLEAN_SVG_BYTES).decode("ascii")
    assert sanitize_preview_data_url(png_url) == png_url
    assert sanitize_preview_data_url(svg_url) == svg_url

    # Malicious SVG with <script>, onload=, entity-encoded event handler, or foreignObject
    bad_svgs = [
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><image href="x" onerror="fetch(1)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><a xlink:href="javascript:alert(1)">x</a></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div>x</div></foreignObject></svg>',
    ]
    for raw in bad_svgs:
        url = "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")
        assert sanitize_preview_data_url(url) == "", f"Failed to block unsafe SVG: {raw!r}"

    # Non-image schemes, bad magic bytes, and oversized URLs
    assert sanitize_preview_data_url("javascript:alert(1)") == ""
    assert sanitize_preview_data_url("https://example.com/a.png") == ""
    assert sanitize_preview_data_url("data:text/html;base64,PHNjcmlwdD4=") == ""
    assert (
        sanitize_preview_data_url(
            "data:image/png;base64," + base64.b64encode(b"not-a-png").decode()
        )
        == ""
    )
    huge_svg = b"<svg>" + b"A" * 70000 + b"</svg>"
    huge_url = "data:image/svg+xml;base64," + base64.b64encode(huge_svg).decode("ascii")
    assert len(huge_url) > 88000
    assert sanitize_preview_data_url(huge_url) == ""


# ---------------------------------------------------------------------------
# 2. Multimodal EmbeddingService.embed_media_bytes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embed_media_bytes_native_multimodal_and_non_emb2_guard(
    settings: Settings, vault_key: str
) -> None:
    captured: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, dim: int) -> None:
            self.embeddings = [type("E", (), {"values": [0.25] * dim})()]

    class _FakeModels:
        async def embed_content(self, *, model: str, contents: Any, config: Any) -> _FakeResp:
            captured.append({"model": model, "contents": contents, "config": config})
            return _FakeResp(settings.embedding_dim)

    fake_client = type("C", (), {"aio": type("A", (), {"models": _FakeModels()})()})()
    emb = EmbeddingService(settings, owner_store=None, vertex_client=fake_client)

    blob = await emb.embed_media_bytes(
        TINY_PNG_BYTES,
        mime_type="image/png",
        caption="双生黑洞与外环星环拓扑图",
    )
    assert is_semantic_blob(blob)
    assert len(captured) == 1
    parts = captured[0]["contents"].parts
    assert len(parts) == 2
    assert parts[0].inline_data.mime_type == "image/png"
    assert parts[0].inline_data.data == TINY_PNG_BYTES
    # Per Google docs: NEVER prepend text task/title prefixes to multimodal parts
    assert parts[1].text == "双生黑洞与外环星环拓扑图"
    assert not parts[1].text.startswith("title:")
    assert not parts[1].text.startswith("task:")
    assert captured[0]["config"].output_dimensionality == settings.embedding_dim
    assert captured[0]["config"].task_type is None

    # Second identical call hits in-memory cache
    blob2 = await emb.embed_media_bytes(
        TINY_PNG_BYTES, mime_type="image/png", caption="双生黑洞与外环星环拓扑图"
    )
    assert blob2 == blob
    assert len(captured) == 1

    # SVG is cleanly bypassed (None)
    assert await emb.embed_media_bytes(CLEAN_SVG_BYTES, mime_type="image/svg+xml") is None

    # Non-emb2 model is cleanly guarded
    old_settings = settings.model_copy(update={"embedding_model": "gemini-embedding-001"})
    old_emb = EmbeddingService(old_settings, owner_store=None, vertex_client=fake_client)
    assert await old_emb.embed_media_bytes(TINY_PNG_BYTES, mime_type="image/png") is None


# ---------------------------------------------------------------------------
# 3. Multi-Format Ingestor & Hybrid CJK FTS5 + Vector RRF Search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiformat_ingestor_and_hybrid_rrf_search(
    settings: Settings, vault_key: str
) -> None:
    vault = Vault(vault_key)
    store = KnowledgeStore(settings, vault)
    emb = FakeMultimodalEmbedder(dim=32)
    ingestor = KnowledgeIngestor(settings, store, emb)

    # 1. Markdown preserving fenced code & $$ math
    md_text = (
        "# InSituAVE 约束定义域\n\n"
        "讨论目标函数的约束边界与数值稳定性。\n\n"
        "$$\n\\min_{x \\in \\Omega} \\|Ax - b\\|_2^2 + \\lambda \\|x\\|_1\n$$\n\n"
        "## 代码对齐处方\n\n"
        "```python\ndef project_domain(x):\n    return max(0.0, min(1.0, x))\n```\n"
    )
    md_chunks = chunk_markdown(md_text)
    assert len(md_chunks) == 2
    assert "\\min_{x \\in \\Omega}" in md_chunks[0]["formula_latex"]
    assert "def project_domain" in md_chunks[1]["text"]

    r_md = await ingestor.ingest_file(
        "insituave_notes.md",
        md_text.encode("utf-8"),
        category="thesis",
        tags=["InSituAVE", "约束优化"],
    )
    assert r_md["status"] == "ok"
    assert r_md["chunks_created"] == 2
    assert r_md["doc"]["modality"] == "markdown"

    # 2. LaTeX (.tex) + BibTeX (.bib)
    tex_src = (
        r"\section{Spherical K-Means Objective}"
        "\nWe maximize cosine cohesion on the unit hypersphere.\n"
        r"\begin{equation}"
        "\nJ(C) = \\sum_{i=1}^{n} \\max_{k} \\langle u_i, c_k \\rangle\n"
        r"\end{equation}"
        "\n"
        r"\subsection{Convergence Analysis}"
        "\nFinite convergence holds under normalized updates.\n"
    )
    tex_chunks = chunk_latex(tex_src)
    assert len(tex_chunks) == 2
    assert "J(C)" in tex_chunks[0]["formula_latex"]
    r_tex = await ingestor.ingest_file(
        "spherical_kmeans.tex", tex_src.encode("utf-8"), category="research", tags=["kmeans"]
    )
    assert r_tex["doc"]["modality"] == "latex"

    bib_src = (
        "@article{banerjee2005clustering,\n"
        "  title={Clustering on the Unit Hypersphere using von Mises-Fisher Distributions},\n"
        "  author={Banerjee, Arindam and Dhillon, Inderjit S},\n"
        "  journal={JMLR},\n"
        "  year={2005}\n"
        "}\n"
    )
    bib_chunks = chunk_bibtex(bib_src)
    assert len(bib_chunks) == 1
    assert "@banerjee2005clustering (2005)" in bib_chunks[0]["section_heading"]
    r_bib = await ingestor.ingest_file("refs.bib", bib_src.encode("utf-8"), category="thesis")
    assert r_bib["doc"]["modality"] == "latex"

    # 3. PDF (FlateDecode compressed + native multimodal embed_media_bytes!)
    pdf_bytes = _build_minimal_pdf(
        ["InSituAVE Chapter 4 Proof", "Domain feasibility theorem verified against code."],
        compress=True,
    )
    pages = extract_pdf_pages(pdf_bytes)
    assert len(pages) == 1
    assert "InSituAVE Chapter 4 Proof" in pages[0]
    r_pdf = await ingestor.ingest_file(
        "chapter4_blind_review.pdf",
        pdf_bytes,
        category="thesis",
        tags=["盲审"],
        caption="第四章盲审修回证明",
    )
    assert r_pdf["doc"]["modality"] == "pdf"
    assert r_pdf["doc"]["meta"]["multimodal_embedded"] is True
    assert any(c["mime_type"] == "application/pdf" for c in emb.media_calls)

    # Invalid PDF rejected
    with pytest.raises(Exception) as exc_pdf:
        await ingestor.ingest_file("fake.pdf", b"not-a-pdf-header")
    assert getattr(exc_pdf.value, "status_code", 0) == 422

    # 4. PNG image + clean SVG + malicious SVG rejection
    r_png = await ingestor.ingest_file(
        "ablation_curve.png",
        TINY_PNG_BYTES,
        category="research",
        caption="emb001 vs emb2 三路召回消融对比曲线",
        tags=["消融", "emb2"],
    )
    assert r_png["doc"]["modality"] == "image"
    assert r_png["doc"]["preview_data_url"].startswith("data:image/png;base64,")
    assert any(c["mime_type"] == "image/png" for c in emb.media_calls)

    r_svg = await ingestor.ingest_file(
        "ring_topology.svg",
        CLEAN_SVG_BYTES,
        category="architecture",
        caption="外环星环图书馆拓扑示意图",
        tags=["astrolabe"],
    )
    assert r_svg["doc"]["modality"] == "image"
    assert r_svg["doc"]["preview_data_url"].startswith("data:image/svg+xml;base64,")

    bad_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert("xss")</script></svg>'
    with pytest.raises(Exception) as exc_svg:
        await ingestor.ingest_file("evil.svg", bad_svg)
    assert getattr(exc_svg.value, "status_code", 0) == 422
    assert getattr(exc_svg.value, "code", "") == "unsafe_svg"

    # Verify ZERO Zone K embeddings ever used owner cache!
    assert all(flag is False for flag in emb.owner_cache_flags)

    # 5. Hybrid CJK FTS5 + Vector RRF Search (including across fresh KnowledgeStore instance)
    fresh_store = KnowledgeStore(settings, vault)
    q_vec = await emb.embed_one(
        "消融对比曲线 emb2", task_type="RETRIEVAL_QUERY", use_owner_cache=False
    )
    hits = fresh_store.search("消融对比曲线 emb2", query_vec=q_vec, top_k=5)
    assert hits
    top = hits[0]
    assert top["doc_id"] == r_png["doc"]["id"]
    assert top["node_id"] == f"knowledge:{r_png['doc']['id']}"
    assert top["rrf_score"] > 0.0
    assert top["vector_cos"] > 0.0
    assert top["lexical_score"] > 0.0
    assert top["preview_data_url"].startswith("data:image/png;base64,")

    # Faceted search filter
    tex_hits = fresh_store.search("Spherical K-Means", modality="latex", category="research")
    assert len(tex_hits) == 1
    assert tex_hits[0]["doc_id"] == r_tex["doc"]["id"]
    assert "J(C)" in tex_hits[0]["formula_latex"]


# ---------------------------------------------------------------------------
# 4. Strict Auto-Distiller Gate, Dedup, Heuristic Fallback & Archiver Safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_strict_knowledge_distiller_gates_and_archiver_safety(
    settings: Settings, vault_key: str
) -> None:
    valid_eids = {"ev_1", "ev_2"}
    good_body = (
        "## 根因定位\n\n"
        "在 google-genai 3.12.0 中，当批量调用 `embed_content(contents=list[str])` 配合 "
        "`gemini-embedding-2` 时，SDK 会将裸字符串列表拼接为单个多模态 Content 的多个 Part，"
        "导致返回单一融合向量而非逐条向量。\n\n"
        "## 可复现处方\n\n"
        "多条文本批量嵌入时必须显式包装为 "
        "`[types.Content(parts=[types.Part(text=t)]) for t in texts]`，"
        "确保每条文档独立生成 768d 语义向量，且单测覆盖 `len(resp.embeddings) == len(texts)`。"
    )
    good_card = {
        "title": "google-genai 3.12.0 批量嵌入 list[str] 融合踩坑与处方",
        "category": "engineering_pitfall",
        "summary": (
            "向 gemini-embedding-2 传入裸 list[str] 会触发多模态 Part 融合，"
            "必须显式包装为 list[types.Content]。"
        ),
        "body_markdown": good_body,
        "tags": ["google-genai", "embedding"],
        "entities": ["google-genai", "gemini-embedding-2"],
        "formula_latex": "",
        "evidence_event_ids": ["ev_1"],
    }
    assert _passes_strict_gate(good_card, valid_eids, []) == (True, "ok")

    # Reject short body (< 140 chars)
    assert (
        _passes_strict_gate({**good_card, "body_markdown": "太短了不达标"}, valid_eids, [])[0]
        is False
    )
    # Reject hallucinated evidence ID
    assert (
        _passes_strict_gate({**good_card, "evidence_event_ids": ["ev_fake"]}, valid_eids, [])[0]
        is False
    )
    # Reject credential leak
    assert (
        _passes_strict_gate(
            {**good_card, "body_markdown": good_body + "\napi_key: sk-1234567890abcdefghij"},
            valid_eids,
            [],
        )[0]
        is False
    )

    # Full distill_events with mock LLM returning [good_card, short_card, duplicate_card]
    dup_card = {
        **good_card,
        "title": "google-genai 3.12.0 批量嵌入重复卡片",
    }
    short_card = {**good_card, "title": "普通小修复", "body_markdown": "修了一个拼写错误。"}
    llm_resp = json.dumps({"cards": [good_card, short_card, dup_card]}, ensure_ascii=False)

    vault = Vault(vault_key)
    store = KnowledgeStore(settings, vault)
    emb = FakeMultimodalEmbedder(dim=32)
    llm = LLMRouter(
        settings,
        primary=FakeLLMProvider("hermes", responses=[llm_resp, llm_resp]),
        fallback=FakeLLMProvider("vertex"),
    )
    distiller = KnowledgeDistiller(settings, store, llm, emb)

    events = [
        {
            "id": "ev_1",
            "timestamp": "2026-12-19 10:00:00",
            "tag": "debug",
            "dialogue": {
                "user": "排查 google-genai 3.12.0 批量嵌入为何只返回 1 个向量？",
                "assistant": good_body,
            },
        },
        {
            "id": "ev_2",
            "timestamp": "2026-12-19 10:05:00",
            "tag": "chat",
            "dialogue": {"user": "早安哈基米", "assistant": "早安喵~"},
        },
    ]

    # Dry run does NOT write to knowledge.sqlite3
    dry = await distiller.distill_events(events, dry_run=True)
    assert dry["accepted"] == 1
    assert dry["rejected"] == 2
    assert store.stats()["total_docs"] == 0

    # Live commit writes 1 card and rejects short + intra-batch semantic duplicate
    live = await distiller.distill_events(events, dry_run=False)
    assert live["accepted"] == 1
    assert live["rejected"] == 2
    assert store.stats()["total_docs"] == 1
    assert store.list_documents()[0]["origin"] == "auto_distilled"

    # Heuristic offline fallback (when LLM providers fail in demo mode)
    offline_llm = LLMRouter(
        settings,
        primary=FakeLLMProvider("hermes", fail_code="offline"),
        fallback=FakeLLMProvider("vertex", fail_code="offline"),
    )
    offline_distiller = KnowledgeDistiller(settings, store, offline_llm, emb)
    ev_new = [
        {
            "id": "ev_3",
            "timestamp": "2026-12-19 11:00:00",
            "tag": "architecture",
            "dialogue": {
                "user": "分析双生黑洞架构下 RamDisk 缓存与 SQLite WAL 的并发不变量和隔离设计？",
                "assistant": (
                    "核心架构不变量在于将热读路径与加密持久化彻底解耦：Zone 2 owner.sqlite3 "
                    "使用 WAL + Fernet 加密与严格 0o600 权限隔离，RamDisk 仅缓存 cursor 校验的 "
                    "只读快照，同时 Zone K 知识舱采用物理独立的 knowledge.sqlite3，绝不进入 "
                    "SessionStart 上下文或 Spherical K-means 聚类拟合。"
                ),
            },
        },
        {
            "id": "ev_4",
            "timestamp": "2026-12-19 11:02:00",
            "tag": "chat",
            "dialogue": {"user": "午饭吃什么", "assistant": "吃拉面吧喵"},
        },
    ]
    h_res = await offline_distiller.distill_events(ev_new, dry_run=True)
    assert h_res["accepted"] == 1
    assert h_res["rejected"] >= 1
    assert h_res["cards"][0]["evidence_event_ids"] == ["ev_3"]

    # CRITICAL INVARIANT: Failing knowledge_distiller NEVER blocks/rolls back Layer 0 -> Layer 2!
    fact_json = json.dumps(
        {
            "facts": [
                {
                    "topic": "DX4600 隔离架构",
                    "text": "Zone K 使用独立 knowledge.sqlite3 并且不污染主链路",
                    "category": "decision",
                    "tags": ["arch"],
                    "entities": ["DX4600"],
                    "supersedes_topic": None,
                    "evidence_event_ids": ["T1"],
                }
            ]
        },
        ensure_ascii=False,
    )
    svc = MemoryService(
        settings,
        embedder=emb,
        llm_router=LLMRouter(
            settings,
            primary=FakeLLMProvider("hermes", responses=[fact_json]),
            fallback=FakeLLMProvider("vertex"),
        ),
    )
    svc.initialize()
    for i in range(4):
        svc.owner.ingest_event(
            event_id=f"ev_arch_{i}",
            dedupe_key=f"arch-k-{i}",
            user_text=f"讨论 DX4600 隔离架构与加密细节第 {i} 轮，确认不变量。",
            assistant_text=f"已记录 DX4600 第 {i} 轮隔离架构确认细节。",
            timestamp_utc=1800000000.0 + i * 60,
        )

    class _ExplodingDistiller:
        async def distill_events(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("boom_in_zone_k")

    svc.archiver.knowledge_distiller = _ExplodingDistiller()
    arch_res = await svc.archiver.process_once(extractor=svc.fact_extractor, force=True)
    assert arch_res["archived"] is True
    assert arch_res["facts_extracted"] == 1
    assert svc.owner.list_facts(include_superseded=False)["total"] == 1


# ---------------------------------------------------------------------------
# 5. Backfill, Exporter Backup/Restore, Security Isolation, REST & MCP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backfill_exporter_and_security_isolation(
    settings: Settings, client: TestClient, service: MemoryService, tmp_path: Path
) -> None:
    # 1. Zone 0 / Zone 1 tokens MUST receive 403 on ALL /v1/knowledge/* endpoints
    probes = [
        ("GET", "/v1/knowledge/stats", None),
        ("GET", "/v1/knowledge/docs", None),
        ("POST", "/v1/knowledge/search", {"query": "test"}),
        ("POST", "/v1/knowledge/ingest-text", {"title": "t", "content": "c"}),
        (
            "POST",
            "/v1/knowledge/upload",
            {"filename": "a.md", "content_b64": base64.b64encode(b"# hi").decode()},
        ),
        ("POST", "/v1/knowledge/distill", {"dry_run": True}),
    ]
    for tok in (WORLD_TOKEN, SESSION_TOKEN, PINNED_SESSION_TOKEN):
        for method, path, payload in probes:
            res = client.request(method, path, headers=auth_header(tok), json=payload)
            assert res.status_code == 403, (
                f"Zone K leak: {tok} {method} {path} -> {res.status_code}"
            )
            assert res.json()["error"]["code"] == "zone_forbidden"

    # 2. Owner REST ingest, search, update, and SessionStart NON-CONTAMINATION invariant
    unique_zone_k_marker = "ZONE_K_ISOLATED_KNOWLEDGE_NEVER_IN_SESSION_START_9918"
    r_ing = client.post(
        "/v1/knowledge/ingest-text",
        headers=auth_header(OWNER_TOKEN),
        json={
            "title": "隔离测试知识卡",
            "content": f"# 核心不变量\n\n{unique_zone_k_marker}\n\n严格隔离于知识舱。",
            "category": "architecture",
            "tags": ["isolation"],
        },
    )
    assert r_ing.status_code == 200
    doc_id = r_ing.json()["doc"]["id"]

    # SessionStart /v1/session-context MUST NEVER include Zone K content!
    ctx_res = client.get(
        "/v1/session-context",
        headers=auth_header(OWNER_TOKEN),
        params={"query": unique_zone_k_marker},
    )
    assert ctx_res.status_code == 200
    assert unique_zone_k_marker not in json.dumps(ctx_res.json(), ensure_ascii=False)

    # Search finds it via /v1/knowledge/search
    s_res = client.post(
        "/v1/knowledge/search",
        headers=auth_header(OWNER_TOKEN),
        json={"query": unique_zone_k_marker, "top_k": 5},
    )
    assert s_res.status_code == 200
    assert any(h["doc_id"] == doc_id for h in s_res.json()["hits"])

    # MCP tools: memory_save_knowledge & memory_search_knowledge
    tools_resp = client.post(
        "/mcp",
        headers=auth_header(OWNER_TOKEN),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    tool_names = {t["name"] for t in tools_resp.json()["result"]["tools"]}
    assert "memory_search_knowledge" in tool_names
    assert "memory_save_knowledge" in tool_names

    mcp_save = client.post(
        "/mcp",
        headers=auth_header(OWNER_TOKEN),
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "memory_save_knowledge",
                "arguments": {
                    "title": "Tailscale X25519+ML-KEM-768 握手",
                    "content": "后量子混合密钥协商结合 X25519 与 ML-KEM-768 防护先截获后解密攻击。",
                    "category": "architecture",
                    "tags": ["tailscale", "pqc"],
                },
            },
        },
    )
    assert mcp_save.json()["result"]["isError"] is False
    saved_mcp_doc = json.loads(mcp_save.json()["result"]["content"][0]["text"])["doc"]

    mcp_search = client.post(
        "/mcp",
        headers=auth_header(OWNER_TOKEN),
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "memory_search_knowledge",
                "arguments": {"query": "ML-KEM-768 握手", "top_k": 5},
            },
        },
    )
    assert mcp_search.json()["result"]["isError"] is False
    mcp_hits = json.loads(mcp_search.json()["result"]["content"][0]["text"])["hits"]
    assert any(h["doc_id"] == saved_mcp_doc["id"] for h in mcp_hits)

    # 3. Background backfill upgrades unembedded Zone K chunks without touching owner cache
    unembedded = service.knowledge.upsert_document_with_chunks(
        title="待补齐向量的知识切片",
        origin="manual_note",
        category="concept",
        modality="markdown",
        chunks=[{"modality": "text", "text": "尚无语义向量的原始切片内容。"}],
    )
    assert service.knowledge.list_backfill_chunks(limit=10)
    updated_cnt = await service.workers.run_knowledge_backfill_pass(limit=10)
    assert updated_cnt == 1
    assert service.knowledge.list_backfill_chunks(limit=10) == []
    refetched = service.knowledge.get_document(unembedded["doc"]["id"])
    assert refetched is not None and refetched["chunks"][0]["vector_kind"] == "semantic"

    # Admin backfill accepts zone='knowledge'
    r_adm = client.post(
        "/v1/admin/backfill",
        headers=auth_header(ADMIN_TOKEN),
        json={"zone": "knowledge", "limit": 10},
    )
    assert r_adm.status_code == 200 and r_adm.json()["zone"] == "knowledge"

    # 4. Exporter encrypted backup & restore includes knowledge.sqlite3
    exporter = MemoryExporter(settings, service.vault, service.owner, service.world)
    bak = await exporter.run_encrypted_backup(local_dir=tmp_path / "backups")
    assert bak["verified"] is True
    verify = MemoryExporter.verify_encrypted_backup(Path(bak["backup_file"]), service.vault)
    assert "knowledge.sqlite3" in verify["databases"]

    restored_dir = tmp_path / "restored_data"
    rest = MemoryExporter.restore_encrypted_backup(
        Path(bak["backup_file"]), service.vault, restored_dir
    )
    assert "knowledge.sqlite3" in rest["databases"]
    restored_k = restored_dir / "knowledge.sqlite3"
    assert restored_k.is_file()
    if os.name == "posix":
        assert (stat.S_IMODE(restored_k.lstat().st_mode) & 0o777) == 0o600


# ---------------------------------------------------------------------------
# 6. Constellation zone=4 Projection, Topic-Invariance & Inspector REST Contract
# ---------------------------------------------------------------------------


def test_constellation_zone4_projection_topic_invariance_and_inspector_api(
    tmp_path: Path, vault_key: str
) -> None:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        inspector_enabled=True,
        inspector_token=INSPECTOR_TOKEN,
        background_workers_enabled=False,
        sqlite_durable=False,
        archive_threshold=10,
    )
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = MemoryService(
        s,
        embedder=emb,
        llm_router=LLMRouter(
            s,
            primary=FakeLLMProvider("hermes", fail_code="offline"),
            fallback=FakeLLMProvider("vertex", fail_code="offline"),
        ),
    )
    svc.initialize()

    # Seed inner galaxy with 2 clearly distinct semantic topics (so Spherical K-means fits k>=2)
    base_ts = 1_800_000_000.0
    ev1 = svc.owner.ingest_event(
        event_id="ev_topic_a",
        dedupe_key="ta-1",
        user_text="排查 DX4600 端口隔离与 Fernet 密文架构，确认 12150 与 12151 边界。",
        assistant_text="已完成 DX4600 双端口安全隔离架构核验，包含 SQLite WAL 持久性与密文校验。",
        timestamp_utc=base_ts - 3600,
        embedding=emb.embed_sync("DX4600 端口隔离 Fernet SQLite 架构"),
    )

    # Orthogonal topic bases with intra-topic angular spread (avoids synthetic duplicate_facts)
    def _topic_vec(base_idx: int, sub_idx: int) -> bytes:
        vals = [0.0] * EMBEDDING_DIM
        vals[base_idx] = 0.72
        vals[base_idx + 1 + sub_idx] = 0.69
        return pack_semantic_vector(vals)

    fact_specs_a = (
        (
            "DX4600 客户端端口",
            "DX4600 记忆中枢客户端服务监听 12150 端口并实施作用域隔离鉴权。",
            _topic_vec(0, 0),
        ),
        (
            "DX4600 Fernet 密文",
            "DX4600 持久化库使用 Fernet 上下文绑定 AAD 加密所有文本载荷。",
            _topic_vec(0, 1),
        ),
        (
            "DX4600 冷备校验",
            "DX4600 每日通过 VACUUM INTO 生成密文归档并执行 integrity_check。",
            _topic_vec(0, 2),
        ),
    )
    for idx, (topic, text, vec_blob) in enumerate(fact_specs_a):
        svc.owner.record_fact(
            fact_id=f"fact_a_{idx}",
            source="antigravity_mac",
            topic=topic,
            text=text,
            category="architecture",
            tags=("infra", "dx4600"),
            entities=("DX4600",),
            evidence_event_ids=(ev1["id"],),
            embedding=vec_blob,
            now=base_ts - 3000 + idx * 10,
        )
    fact_specs_b = (
        (
            "InSituAVE 约束定义域",
            "InSituAVE 论文第四章修正可行域边界以对齐数值仿真源码实现。",
            _topic_vec(10, 0),
        ),
        (
            "InSituAVE 盲审修回",
            "InSituAVE 盲审意见要求补充消融实验与收敛性定理完整证明。",
            _topic_vec(10, 1),
        ),
        (
            "InSituAVE 参考文献",
            "InSituAVE 引文库采用 BibTeX 统一管理声学与优化核心文献。",
            _topic_vec(10, 2),
        ),
    )
    for idx, (topic, text, vec_blob) in enumerate(fact_specs_b):
        svc.owner.record_fact(
            fact_id=f"fact_b_{idx}",
            source="antigravity_mac",
            topic=topic,
            text=text,
            category="thesis",
            tags=("thesis", "insituave"),
            entities=("InSituAVE",),
            evidence_event_ids=(ev1["id"],),
            embedding=vec_blob,
            now=base_ts - 2000 + idx * 10,
        )

    # Seed 2 Zone K entries (1 auto_distilled card + 1 imported PDF doc)
    svg_url = "data:image/svg+xml;base64," + base64.b64encode(CLEAN_SVG_BYTES).decode("ascii")
    k_card = svc.knowledge.upsert_document_with_chunks(
        title="DX4600 加密隔离与端口红线总结",
        summary="总结 DX4600 双端口隔离与 Fernet AAD 约束。",
        origin="auto_distilled",
        category="architecture",
        modality="markdown",
        tags=["dx4600", "security"],
        entities=["DX4600"],
        evidence_event_ids=[ev1["id"]],
        chunks=[
            {
                "modality": "text",
                "section_heading": "核心隔离原则",
                "text": "DX4600 SQLite Fernet 双端口隔离原则。",
                "vector": _topic_vec(0, 3),
            }
        ],
    )["doc"]
    k_doc = svc.knowledge.upsert_document_with_chunks(
        title="InSituAVE 第四章公式证明.pdf",
        summary="论文第四章约束优化与定义域证明全文切片。",
        origin="imported_file",
        category="thesis",
        modality="pdf",
        source_uri="chapter4.pdf",
        tags=["thesis", "insituave"],
        entities=["InSituAVE"],
        preview_data_url=svg_url,
        chunks=[
            {
                "modality": "pdf_page",
                "section_heading": "Page 1",
                "page_number": 1,
                "text": "InSituAVE 论文第四章 约束优化 盲审证明。",
                "vector": _topic_vec(10, 3),
            }
        ],
    )["doc"]

    diag = MemoryDiagnostics(svc)

    # 1. Checkup keeps all 8 check IDs intact and verifies knowledge.sqlite3 cleanly
    report = diag.run_checkup(now=base_ts)
    assert report["summary_counts"]["total_checks"] == 8
    assert report["health_score"] == 100
    sec = next(c for c in report["checks"] if c["id"] == "storage_security")
    assert sec["metrics"]["sqlite_checks"]["knowledge"]["ok"] is True
    ecov = next(c for c in report["checks"] if c["id"] == "embedding_coverage")
    assert ecov["metrics"]["knowledge_chunks_total"] == 2
    assert ecov["metrics"]["knowledge_coverage"] == 1.0

    # 2. Constellation topic_map MUST BE BIT-FOR-BIT IDENTICAL with vs without Zone K!
    g_without = diag.build_constellation_graph(
        include_topics=True, include_knowledge=False, now=base_ts
    )
    g_with = diag.build_constellation_graph(
        include_topics=True, include_knowledge=True, now=base_ts
    )
    assert g_without["topic_map"] == g_with["topic_map"]
    assert not any(n["zone"] == 4 for n in g_without["nodes"])

    k_nodes = {n["id"]: n for n in g_with["nodes"] if n["zone"] == 4}
    assert set(k_nodes.keys()) == {f"knowledge:{k_card['id']}", f"knowledge:{k_doc['id']}"}

    card_node = k_nodes[f"knowledge:{k_card['id']}"]
    doc_node = k_nodes[f"knowledge:{k_doc['id']}"]
    assert card_node["kind"] == "knowledge_card"
    assert doc_node["kind"] == "knowledge_doc"
    assert doc_node["meta"]["preview_data_url"] == svg_url
    assert card_node["meta"]["doc_id"] == k_card["id"]
    assert card_node["meta"]["primary_topic_id"] is not None
    assert doc_node["meta"]["primary_topic_id"] is not None
    assert card_node["meta"]["primary_topic_id"] != doc_node["meta"]["primary_topic_id"]
    assert isinstance(card_node["meta"]["topic_affinity_angle"], float)

    # Verify knowledge_evidence and knowledge_entity edges
    k_ev_edges = [e for e in g_with["edges"] if e["kind"] == "knowledge_evidence"]
    k_ent_edges = [e for e in g_with["edges"] if e["kind"] == "knowledge_entity"]
    assert any(
        e["source"] == f"knowledge:{k_card['id']}" and e["target"] == f"event:{ev1['id']}"
        for e in k_ev_edges
    )
    assert len(k_ent_edges) >= 2

    # 3. Inspector REST API contract end-to-end
    insp_app = create_inspector_app(s, service=svc, manage_service_lifecycle=False)
    with TestClient(insp_app) as ic:
        hdr = auth_header(INSPECTOR_TOKEN)

        r_docs = ic.get("/api/knowledge/docs", headers=hdr)
        assert r_docs.status_code == 200
        body_docs = r_docs.json()
        assert body_docs["stats"]["total_docs"] == 2
        assert len(body_docs["items"]) == 2

        r_one = ic.get(f"/api/knowledge/docs/{k_doc['id']}", headers=hdr)
        assert r_one.status_code == 200
        assert r_one.json()["doc"]["id"] == k_doc["id"]
        assert len(r_one.json()["chunks"]) == 1

        r_search = ic.post(
            "/api/knowledge/search",
            headers=hdr,
            json={"query": "InSituAVE 第四章", "top_k": 5},
        )
        assert r_search.status_code == 200
        assert r_search.json()["hits"][0]["doc_id"] == k_doc["id"]

        r_up = ic.post(
            "/api/knowledge/upload",
            headers=hdr,
            json={
                "filename": "architecture_diagram.svg",
                "content_b64": base64.b64encode(CLEAN_SVG_BYTES).decode("ascii"),
                "category": "architecture",
                "tags": ["ring"],
                "caption": "星环架构图",
            },
        )
        assert r_up.status_code == 200
        up_id = r_up.json()["doc"]["id"]

        r_txt = ic.post(
            "/api/knowledge/ingest-text",
            headers=hdr,
            json={
                "title": "手动笔记测试",
                "content": "# 标题\n\n测试正文内容。",
                "category": "idea",
                "modality": "markdown",
                "tags": ["manual"],
            },
        )
        assert r_txt.status_code == 200
        txt_id = r_txt.json()["doc"]["id"]

        r_patch = ic.patch(
            f"/api/knowledge/docs/{txt_id}",
            headers=hdr,
            json={"pinned": True, "category": "concept"},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["doc"]["pinned"] is True
        assert r_patch.json()["doc"]["category"] == "concept"

        r_distill = ic.post(
            "/api/knowledge/distill",
            headers=hdr,
            json={"limit": 10, "dry_run": True},
        )
        assert r_distill.status_code == 200
        assert r_distill.json()["mode"] == "strict"
        assert r_distill.json()["scanned_events"] >= 1

        r_graph_on = ic.get(
            "/api/graph/constellation",
            headers=hdr,
            params={"include_knowledge": "true", "include_topics": "true"},
        )
        assert r_graph_on.status_code == 200
        assert any(n["id"] == f"knowledge:{up_id}" for n in r_graph_on.json()["nodes"])

        r_graph_off = ic.get(
            "/api/graph/constellation",
            headers=hdr,
            params={"include_knowledge": "false"},
        )
        assert r_graph_off.status_code == 200
        assert not any(n["zone"] == 4 for n in r_graph_off.json()["nodes"])

        r_del = ic.delete(f"/api/knowledge/docs/{txt_id}", headers=hdr)
        assert r_del.status_code == 200 and r_del.json()["deleted"] is True


def test_mac_cli_knowledge_subcommands_parse() -> None:
    import sys

    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from clients.mac_cli.cli import build_parser

    parser = build_parser()
    a1 = parser.parse_args(
        ["knowledge", "search", "InSituAVE", "--top-k", "5", "--modality", "pdf"]
    )
    assert a1.command == "knowledge" and a1.k_action == "search" and a1.top_k == 5
    a2 = parser.parse_args(["knowledge", "import", "paper.pdf", "--category", "thesis"])
    assert a2.k_action == "import" and a2.file == "paper.pdf"
    a3 = parser.parse_args(["knowledge", "distill", "--dry-run", "--limit", "20"])
    assert a3.k_action == "distill" and a3.dry_run is True
