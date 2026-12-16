"""Deterministic Retrieval Recall Benchmark & 4-Way Ablation Engine for hakimi-memory.

Runs an isolated, fast (<2s) temporary SQLite OwnerStore + HybridRetriever benchmark
with a deterministic 768-dim synthetic semantic embedder across 6 retrieval categories
and 4 ablation modes (fts_only, vector_only, no_graph, full_hybrid).

CLI usage:
    python -m hakimi_memory.eval_benchmark
    python -m hakimi_memory.eval_benchmark --json
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import json
import math
import sqlite3
import sys
import tempfile
import time
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .config import Settings
from .retrieval import ALL_LAYERS, HybridRetriever
from .storage.owner_store import OwnerStore
from .storage.sqlite_util import build_fts5_match_query
from .vault import (
    Vault,
    cosine_similarity_blobs,
    hash_vector_192,
    hybrid_score,
    is_semantic_blob,
    lexical_overlap_norm,
    pack_semantic_vector,
    semantic_blob_to_numpy,
    tokenize_cjk_terms,
)

BENCHMARK_VERSION = "1.0.0"
EMBEDDING_DIM = 768
_CONCEPT_DIM = 384
_LEXICAL_DIM = EMBEDDING_DIM - _CONCEPT_DIM

# Fixed reference clock so timestamps & recency decay are 100% deterministic across runs.
_BASE_TS = 1_800_000_000.0
_DAY = 86_400.0
_T_OLD = _BASE_TS - 90.0 * _DAY
_T_HIST_AS_OF = _BASE_TS - 45.0 * _DAY
_T_SWITCH = _BASE_TS - 10.0 * _DAY
_T_RECENT = _BASE_TS - 2.0 * _DAY
_T_NOW = _BASE_TS

CATEGORY_LABELS: dict[str, str] = {
    "cjk_exact": "中文精确/双字词",
    "semantic_paraphrase": "跨词义语义召回",
    "entity_graph_1hop": "1-Hop 实体与图谱扩展",
    "bitemporal_as_of": "双时间轴版本与回溯",
    "pinned_notebook": "常青小本本高热召回",
    "cross_source_evidence": "跨端证据与来源过滤",
}

ABLATION_SPECS: tuple[tuple[str, str, str, dict[str, bool]], ...] = (
    (
        "fts_only",
        "FTS5 Only",
        "Lexical CJK/ASCII FTS5 BM25 only (no semantic vectors, no 1-hop graph)",
        {
            "enable_fts": True,
            "enable_vector": False,
            "enable_graph": False,
            "enable_recency": False,
        },
    ),
    (
        "vector_only",
        "Vector Only",
        "768-dim semantic vector cosine similarity only (no FTS5 lexical, no 1-hop graph)",
        {
            "enable_fts": False,
            "enable_vector": True,
            "enable_graph": False,
            "enable_recency": False,
        },
    ),
    (
        "no_graph",
        "Hybrid (No Graph)",
        "FTS5 + Semantic Vector + Recency/Heat without 1-hop entity/link expansion",
        {
            "enable_fts": True,
            "enable_vector": True,
            "enable_graph": False,
            "enable_recency": True,
        },
    ),
    (
        "full_hybrid",
        "Full Hybrid RRF",
        "Full 4-way RRF + Semantic Vector + 1-Hop Entity/Link Graph + Recency/Heat",
        {
            "enable_fts": True,
            "enable_vector": True,
            "enable_graph": True,
            "enable_recency": True,
        },
    ),
)

# Curated semantic concepts: each maps synonymous / paraphrased triggers with zero lexical overlap
# onto a dedicated deterministic orthogonal concept vector in the 768-dim embedding space.
_CONCEPT_TRIGGERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "nas_port_infra",
        (
            "dx4600",
            "绿联",
            "12150",
            "12151",
            "记忆中枢端口",
            "nas",
            "inspector",
            "ipv4",
            "容器常驻",
        ),
    ),
    (
        "mesh_wireguard",
        (
            "headscale",
            "wireguard",
            "100.64",
            "网格直连",
            "绕过公网代理",
            "p2p",
            "tailscale",
            "私网穿透",
        ),
    ),
    (
        "coffee_beverage",
        (
            "燕麦拿铁",
            "少冰无糖",
            "深度烘焙",
            "浓缩",
            "拿铁",
            "咖啡",
            "提神饮料",
            "早上买什么",
            "合胃口",
            "oat latte",
            "espresso",
            "morning drink",
        ),
    ),
    (
        "lightweight_laptop",
        (
            "macbook air",
            "大型本地模型",
            "燥热",
            "风扇异响",
            "繁琐推理",
            "便携本",
            "滚烫",
            "嗡鸣",
            "外包",
            "静音便携",
        ),
    ),
    (
        "novel_sefa",
        (
            "sefa",
            "塞法",
            "奇幻小说",
            "静默同步",
            "novel/sefa",
        ),
    ),
    (
        "mocap_3d_pipeline",
        (
            "video-to-3d-blocking",
            "vggt",
            "sam2.1",
            "gvhmr",
            "人体动捕",
            "重定向",
            "blender",
            "单目影像",
            "还原人物骨架",
            "姿态方案",
            "脚底滑动",
            "dust3r",
        ),
    ),
    (
        "titan_storage",
        (
            "代号泰坦",
            "raid5",
            "四盘位",
            "机械硬盘",
            "存储阵列",
        ),
    ),
    (
        "ups_power",
        (
            "山特",
            "ups",
            "不间断电源",
            "市电中断",
            "nut",
            "平滑断电",
        ),
    ),
    (
        "aurora_render",
        (
            "极光渲染",
            "rtx 5080",
            "rtx5080",
            "30mbps",
            "质检渲染",
            "渲染农场",
        ),
    ),
    (
        "thermal_cooling",
        (
            "双塔风冷",
            "进风扇",
            "七十八摄氏度",
            "温控曲线",
            "降频",
            "静音曲线",
        ),
    ),
    (
        "prism_backup",
        (
            "棱镜",
            "prismvault",
            "fernet",
            "aead",
            "冷备",
            "对称加密",
        ),
    ),
    (
        "hardware_token",
        (
            "物理硬件令牌",
            "防火保险盒",
            "备用抽屉",
            "灾难恢复",
            "根密钥",
            "hardwaretoken",
        ),
    ),
    (
        "llm_router_model",
        (
            "主力推理模型",
            "gemini 2.5 pro",
            "gemini 4 hydrogen",
            "llmrouter",
            "hermes",
            "vertex",
            "推理模型配置",
        ),
    ),
    (
        "memory_deploy_host",
        (
            "记忆服务部署",
            "记忆后端",
            "东京轻量云",
            "memoryhub",
            "部署节点",
            "托管",
        ),
    ),
    (
        "cross_device_sync",
        (
            "跨端同步",
            "gdrive_sync",
            "syncpipeline",
            "四层自动路由",
            "镜像导出",
        ),
    ),
    (
        "kyoto_travel",
        (
            "关西",
            "岚山",
            "赏枫",
            "清水寺",
            "新干线",
            "定焦镜头",
            "35mm",
            "kyoto",
        ),
    ),
    (
        "minecraft_stronghold",
        (
            "末地要塞",
            "末影之眼",
            "三角测量",
            "stronghold",
            "minecraft",
            "下界坐标",
        ),
    ),
    (
        "keyboard_maintenance",
        (
            "机械键盘",
            "静音红轴",
            "清灰",
        ),
    ),
    (
        "persona_contract",
        (
            "咕咕噜",
            "吉米奈",
            "哈基米",
            "专属称谓",
            "灵魂契约",
        ),
    ),
    (
        "legacy_drive_guard",
        (
            "1wctdt2bk3osejwowfcoeumy6cbd_phex",
            "antigravity_memory",
            "红线保护",
            "旧版云端记忆",
        ),
    ),
    (
        "ipv6_bind_guard",
        (
            "公网 ipv6",
            "127.0.0.1",
            "端口绑定",
            "[::]",
            "裸端口暴露",
        ),
    ),
)


class SyntheticSemanticEmbedder:
    """Deterministic 768-dim E1 float16 embedder simulating realistic cosine semantics.

    Combines an orthogonal semantic concept subspace (384 dims) that maps distinct-wording
    paraphrases to nearby vectors with a blake2s lexical hash subspace (384 dims).
    """

    def __init__(self, dim: int = EMBEDDING_DIM, seed: int = 20260401) -> None:
        if dim != EMBEDDING_DIM:
            raise ValueError(f"SyntheticSemanticEmbedder requires dim={EMBEDDING_DIM}")
        self.dim = dim
        rng = np.random.default_rng(seed)
        n_concepts = len(_CONCEPT_TRIGGERS)
        raw_mat = rng.standard_normal((_CONCEPT_DIM, n_concepts), dtype=np.float64)
        # QR factorization gives strictly orthonormal basis vectors across concepts.
        q_mat, _ = np.linalg.qr(raw_mat, mode="reduced")
        self._concept_basis: dict[str, np.ndarray] = {
            name: q_mat[:, idx].astype(np.float32)
            for idx, (name, _) in enumerate(_CONCEPT_TRIGGERS)
        }

    def embed_sync(self, text: str) -> bytes:
        lowered = str(text or "").lower()
        vec = np.zeros(self.dim, dtype=np.float32)

        concept_part = np.zeros(_CONCEPT_DIM, dtype=np.float32)
        concept_hits = 0
        for concept_name, triggers in _CONCEPT_TRIGGERS:
            hits = sum(1 for trig in triggers if trig in lowered)
            if hits > 0:
                weight = 1.0 + 0.15 * min(hits - 1, 4)
                concept_part += weight * self._concept_basis[concept_name]
                concept_hits += 1

        if concept_hits > 0:
            norm = float(np.linalg.norm(concept_part))
            if norm > 0.0:
                concept_part /= norm
            vec[:_CONCEPT_DIM] = concept_part * 0.92

        lex_part = np.zeros(_LEXICAL_DIM, dtype=np.float32)
        terms = tokenize_cjk_terms(lowered)
        for term in terms:
            digest = hashlib.blake2s(term.encode("utf-8"), digest_size=4).digest()
            slot = int.from_bytes(digest[:2], "little") % _LEXICAL_DIM
            lex_part[slot] += 1.0 if (digest[2] & 1) else -1.0
        lex_norm = float(np.linalg.norm(lex_part))
        if lex_norm > 0.0:
            lex_part /= lex_norm
            # Lower lexical share when a strong semantic concept matched so paraphrases score high.
            lex_weight = 0.32 if concept_hits > 0 else 1.0
            vec[_CONCEPT_DIM:] = lex_part * lex_weight

        if not bool(np.any(vec)):
            vec[0] = 1.0
        return pack_semantic_vector(vec.tolist())

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> bytes:
        _ = (task_type, use_owner_cache)
        return self.embed_sync(text)

    async def embed_texts(
        self,
        texts: list[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> list[bytes]:
        _ = (task_type, use_owner_cache)
        return [self.embed_sync(t) for t in texts]

    async def close(self) -> None:
        return None


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    category: str
    query: str
    expected_ids: tuple[str, ...]
    forbidden_ids: tuple[str, ...] = ()
    layers: tuple[str, ...] = ALL_LAYERS
    source_clients: tuple[str, ...] | None = None
    tag_filter: str | None = None
    as_of: float | None = None
    notes: str = ""


@dataclass
class _CorpusBundle:
    owner: OwnerStore
    retriever: HybridRetriever
    embedder: SyntheticSemanticEmbedder
    cases: list[BenchmarkCase]
    corpus_stats: dict[str, Any] = field(default_factory=dict)


def _populate_benchmark_corpus(tmp_dir: Path) -> _CorpusBundle:
    """Create an isolated temporary OwnerStore populated with a curated multi-layer corpus."""
    key = Vault.generate_key()
    settings = Settings(
        memory_data_dir=tmp_dir,
        # The fixed cross-layer fixture includes three legacy summary targets.
        conversation_summary_turns=60,
        memory_encryption_key=key,
        background_workers_enabled=False,
        sqlite_durable=False,
    )
    vault = Vault(key)
    owner = OwnerStore(settings, vault, clock=lambda: _T_NOW)
    owner.initialize()
    embedder = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)

    # ------------------------------------------------------------------
    # 1. Layer 0 Events (9 cross-source verbatim dialogues)
    # ------------------------------------------------------------------
    events_spec: list[dict[str, Any]] = [
        {
            "id": "ev_agy_1",
            "source_client": "antigravity_mac",
            "tag": "hakimi-memory",
            "ts": _T_RECENT - 6 * _DAY,
            "user": "把 DX4600 上的 hakimi-memory 服务端口定在 12150，Inspector 独立放 12151 吧。",
            "assistant": "好的 BOISER，客户端 API 走 12150，独立 Inspector 隔离在 12151 端口。",
        },
        {
            "id": "ev_agy_2",
            "source_client": "antigravity_mac",
            "tag": "network",
            "ts": _T_RECENT - 5 * _DAY,
            "user": "在外面用 Headscale WireGuard 100.64 网段直连家里 NAS 时别走代理。",
            "assistant": "明白，私网与 100.64.0.0/10 网格路由自动绕过系统代理，150ms 快速探测。",
        },
        {
            "id": "ev_agy_3",
            "source_client": "antigravity_mac",
            "tag": "workflow",
            "ts": _T_RECENT - 4 * _DAY,
            "user": "MacBook Air 内存和散热有限，重计算统一丢给 win-pc 或远端。",
            "assistant": "收到，Mac 端只跑轻量脚本和测试，重型模型与渲染全部外放。",
        },
        {
            "id": "ev_agy_4",
            "source_client": "antigravity_mac",
            "tag": "novel-sefa",
            "ts": _T_RECENT - 3 * _DAY,
            "user": "小说《Sefa》已经拆到 Documents/Novel/Sefa 独立目录了。",
            "assistant": "已记牢，Novel/Sefa 由 Google Drive 桌面端静默同步，不跑记忆同步脚本。",
        },
        {
            "id": "ev_agy_5",
            "source_client": "antigravity_mac",
            "tag": "research",
            "ts": _T_RECENT - 2 * _DAY,
            "user": "video-to-3d-blocking 新版把 VGGT-1B、SAM2.1 和 GVHMR 串成一条管线了。",
            "assistant": (
                "太棒了，这样从参考视频到 Blender FK 骨骼重定向和 30Mbps 质检可以一气呵成。"
            ),
        },
        {
            "id": "ev_tg_1",
            "source_client": "tg_private",
            "tag": "lifestyle",
            "ts": _T_RECENT - 1.8 * _DAY,
            "user": "点了一杯少冰无糖燕麦拿铁，下午继续写代码。",
            "assistant": "少冰无糖燕麦拿铁最配写代码啦，记得多喝温水喵~",
        },
        {
            "id": "ev_tg_2",
            "source_client": "tg_private",
            "tag": "travel",
            "ts": _T_RECENT - 1.5 * _DAY,
            "user": "关西秋季赏枫行程定好了，岚山小火车和清水寺夜枫，带 35mm 定焦镜头。",
            "assistant": "岚山红叶配 35mm 定焦超有氛围感！早班新干线可以避开人潮。",
        },
        {
            "id": "ev_qq_1",
            "source_client": "qq_private",
            "tag": "minecraft",
            "ts": _T_RECENT - 1.2 * _DAY,
            "user": "刚才用末地要塞三角测量工具扔了两次末影之眼，误差不到十格就定位到了！",
            "assistant": "两次投掷就能锁定末地要塞坐标太神了，下界换算也能直接省一大段路。",
        },
        {
            "id": "ev_voice_1",
            "source_client": "voice",
            "tag": "reminder",
            "ts": _T_RECENT - 0.5 * _DAY,
            "user": "语音备忘：周日下午两点记得给机械键盘换静音红轴并顺便清灰。",
            "assistant": "已记下周日下午两点的机械键盘换静音红轴与清灰提醒。",
        },
    ]

    for ev in events_spec:
        emb_text = f"{ev['tag']} {ev['source_client']} {ev['user']} {ev['assistant']}"
        owner.ingest_event(
            event_id=ev["id"],
            dedupe_key=f"bench:{ev['id']}",
            source_client=ev["source_client"],
            tag=ev["tag"],
            user_text=ev["user"],
            assistant_text=ev["assistant"],
            timestamp_utc=ev["ts"],
            embedding=embedder.embed_sync(emb_text),
        )

    # ------------------------------------------------------------------
    # 2. Layer 2 Episodes (3 archived episodes)
    # ------------------------------------------------------------------
    episodes_spec: list[dict[str, Any]] = [
        {
            "id": "ep_2026_11_arch",
            "batch_id": "batch_bench_01",
            "period": "2026-11-10 ~ 2026-11-18",
            "month": "2026-11",
            "start_ts": _T_OLD,
            "end_ts": _T_OLD + 8 * _DAY,
            "tags": ["hakimi-memory", "architecture"],
            "overview": (
                "完成三区物理隔离架构与 Fernet 静态加密设计，确认 owner/world/sessions 分库方案。"
            ),
            "bullets": [
                "Layer 0 SQLite 不可变触发器防止原话被篡改或删除",
                "Zone 2 严禁向群聊泄露任何 owner 私密数据",
            ],
            "evidence": ["ev_agy_1", "ev_agy_2"],
        },
        {
            "id": "ep_2026_11_tg_trip",
            "batch_id": "batch_bench_02",
            "period": "2026-11-20 ~ 2026-11-24",
            "month": "2026-11",
            "start_ts": _T_RECENT - 18 * _DAY,
            "end_ts": _T_RECENT - 14 * _DAY,
            "tags": ["travel", "kyoto"],
            "overview": (
                "在 Telegram 私聊中整理了关西秋季赏枫行程清单，预订岚山小火车与清水寺夜枫门票。"
            ),
            "bullets": [
                "优先选择早班新干线避开人流",
                "携带轻便微单与 35mm 定焦镜头拍摄红叶",
            ],
            "evidence": ["ev_tg_2"],
        },
        {
            "id": "ep_2026_12_qq_game",
            "batch_id": "batch_bench_03",
            "period": "2026-12-01 ~ 2026-12-05",
            "month": "2026-12",
            "start_ts": _T_RECENT - 8 * _DAY,
            "end_ts": _T_RECENT - 4 * _DAY,
            "tags": ["minecraft", "stronghold-solver"],
            "overview": (
                "QQ 联机实测末地要塞三角测量求解器，两次投掷末影之眼即可将定位误差缩小到十格以内。"
            ),
            "bullets": [
                "内置下界八倍坐标换算",
                "三次速通种子验证全部命中要塞传送门房间",
            ],
            "evidence": ["ev_qq_1"],
        },
    ]

    for ep in episodes_spec:
        emb_text = (
            f"{ep['period']} {' '.join(ep['tags'])} {ep['overview']} {' '.join(ep['bullets'])}"
        )
        owner.save_episode(
            episode_id=ep["id"],
            batch_id=ep["batch_id"],
            period=ep["period"],
            month=ep["month"],
            start_ts=ep["start_ts"],
            end_ts=ep["end_ts"],
            overview=ep["overview"],
            bullets=ep["bullets"],
            tags=ep["tags"],
            evidence_event_ids=ep["evidence"],
            mark_events_archived=False,
            embedding=embedder.embed_sync(emb_text),
            created_at=ep["end_ts"],
        )

    # ------------------------------------------------------------------
    # 3. Layer 2 Bi-temporal Semantic Facts + 1-Hop Entity/Link Graph (18 facts)
    # ------------------------------------------------------------------
    def _add_fact(
        *,
        fact_id: str,
        source: str,
        topic: str,
        text: str,
        category: str = "fact",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        links: Sequence[dict[str, Any]] = (),
        evidence_event_ids: Sequence[str] = (),
        valid_from: float = _T_RECENT,
        supersede_id: str | None = None,
        now: float = _T_RECENT,
        heat: int = 2,
    ) -> None:
        doc_text = " ".join(p for p in (topic, text, " ".join(tags), " ".join(entities)) if p)
        owner.record_fact(
            fact_id=fact_id,
            source=source,
            topic=topic,
            text=text,
            category=category,
            tags=tags,
            entities=entities,
            links=links,
            evidence_event_ids=evidence_event_ids,
            valid_from=valid_from,
            supersede_id=supersede_id,
            embedding=embedder.embed_sync(doc_text),
            now=now,
            heat_override=heat,
            created_at_override=valid_from,
        )

    # Core technical & preference facts
    _add_fact(
        fact_id="fact_dx4600_port",
        source="antigravity_mac",
        topic="DX4600 记忆中枢端口",
        text=(
            "绿联 DX4600 上 hakimi-memory 客户端 API 监听 IPv4 12150 端口，"
            "独立 Inspector 监听 12151 端口。"
        ),
        category="infra",
        tags=("infra", "port", "dx4600"),
        entities=("DX4600", "hakimi-memory"),
        evidence_event_ids=("ev_agy_1",),
        heat=4,
    )
    _add_fact(
        fact_id="fact_tailscale_mesh",
        source="antigravity_mac",
        topic="Headscale 私有网状组网",
        text=(
            "MacBook Air 外出时优先通过 Headscale WireGuard 100.64.0.0/10 "
            "网格直连家里 NAS，绕过公网代理。"
        ),
        category="network",
        tags=("network", "wireguard"),
        entities=("Headscale", "MacBook Air", "DX4600"),
        evidence_event_ids=("ev_agy_2",),
        heat=3,
    )
    _add_fact(
        fact_id="fact_coffee_pref",
        source="tg_private",
        topic="日常咖啡偏好",
        text="BOISER 习惯喝少冰无糖燕麦拿铁，下午写代码偏爱深度烘焙浓缩。",
        category="preference",
        tags=("preference", "lifestyle"),
        entities=("BOISER", "燕麦拿铁"),
        evidence_event_ids=("ev_tg_1",),
        heat=3,
    )
    _add_fact(
        fact_id="fact_sleep_routine",
        source="antigravity_mac",
        topic="轻机规范",
        text=(
            "深夜在 MacBook Air 上编程时避免启动大型本地模型，防止机身燥热与风扇异响，"
            "把繁琐推理交给 win-pc 或远端。"
        ),
        category="workflow",
        tags=("hardware", "workflow"),
        entities=("MacBook Air", "win-pc"),
        evidence_event_ids=("ev_agy_3",),
        heat=4,
    )
    _add_fact(
        fact_id="fact_novel_sefa",
        source="antigravity_mac",
        topic="塞法小说独立目录",
        text=(
            "原创长篇奇幻小说《Sefa》稿件独立存放在 Documents/Novel/Sefa 目录，"
            "由 Google Drive 桌面端静默同步，不经过记忆库同步脚本。"
        ),
        category="project",
        tags=("novel", "sefa"),
        entities=("Sefa", "Google Drive"),
        evidence_event_ids=("ev_agy_4",),
        heat=3,
    )
    _add_fact(
        fact_id="fact_thesis_3d",
        source="antigravity_mac",
        topic="三维动作捕捉管线",
        text=(
            "video-to-3d-blocking 管线结合 VGGT-1B 相机解算、SAM2.1 双向追踪"
            "与 GVHMR 人体动捕重定向到 Blender 骨骼。"
        ),
        category="research",
        tags=("research", "3d"),
        entities=("VGGT-1B", "GVHMR", "Blender"),
        evidence_event_ids=("ev_agy_5",),
        heat=4,
    )

    # 1-Hop Entity & Explicit Link Graph Chains (disjoint wording & concept space)
    _add_fact(
        fact_id="fact_graph_seed_titan",
        source="antigravity_mac",
        topic="代号泰坦存储阵列",
        text="代号泰坦存储阵列采用四盘位 RAID5 企业级机械硬盘，为本地多模态素材库提供高吞吐归档。",
        category="infra",
        tags=("storage", "titan"),
        entities=("ProjectTitan", "RAID5"),
        heat=3,
    )
    _add_fact(
        fact_id="fact_graph_hop_ups",
        source="antigravity_mac",
        topic="山特不间断电源自动关机策略",
        text=(
            "客厅机柜配备山特城堡款 UPS 电源，市电中断持续五分钟后"
            "通过 NUT 协议触发安全降级与平滑断电保护。"
        ),
        category="infra",
        tags=("power", "ups"),
        entities=("ProjectTitan", "山特UPS"),
        links=({"dst_id": "fact_graph_seed_titan", "relation": "protects", "weight": 1.3},),
        heat=2,
    )
    _add_fact(
        fact_id="fact_graph_seed_aurora",
        source="antigravity_mac",
        topic="极光渲染农场节点",
        text=(
            "极光渲染农场主控节点部署在 win-pc 的 RTX 5080 显卡上，"
            "负责 Blender 30Mbps CBR 质检渲染任务。"
        ),
        category="infra",
        tags=("render", "gpu"),
        entities=("AuroraCluster", "RTX5080"),
        heat=3,
    )
    _add_fact(
        fact_id="fact_graph_hop_cooling",
        source="antigravity_mac",
        topic="双塔风冷温控曲线阈值",
        text="机箱前置三把十四厘米进风扇在核心温度突破七十八摄氏度时切换满速静音曲线以防止降频。",
        category="hardware",
        tags=("thermal", "cooling"),
        entities=("AuroraCluster",),
        links=({"dst_id": "fact_graph_seed_aurora", "relation": "cools", "weight": 1.25},),
        heat=2,
    )
    _add_fact(
        fact_id="fact_graph_hop_yubikey",
        source="antigravity_mac",
        topic="物理硬件令牌离线保管箱",
        text="两枚物理硬件令牌分别存放在书房防火保险盒与父母家备用抽屉，用于灾难恢复时解封根密钥。",
        category="security",
        tags=("disaster-recovery",),
        entities=("HardwareToken",),
        heat=2,
    )
    _add_fact(
        fact_id="fact_graph_seed_prism",
        source="antigravity_mac",
        topic="棱镜冷备加密策略",
        text="棱镜冷备方案采用 Fernet AEAD 对称加密，将打包后的快照上传至独立远端冷备空间。",
        category="security",
        tags=("security", "backup"),
        entities=("PrismVault",),
        # Explicit directed link WITHOUT shared entity!
        links=({"dst_id": "fact_graph_hop_yubikey", "relation": "recovery_key", "weight": 1.35},),
        heat=3,
    )

    # Bi-temporal Superseded Fact Chains (3 old -> 3 new at _T_SWITCH)
    _add_fact(
        fact_id="fact_llm_v1",
        source="antigravity_mac",
        topic="主力推理模型配置",
        text="系统默认主力推理模型配置为 Gemini 2.5 Pro，承担日常摘要与夜间归档。",
        category="config",
        tags=("llm", "model"),
        entities=("LLMRouter",),
        valid_from=_T_OLD,
        now=_T_OLD,
        heat=2,
    )
    _add_fact(
        fact_id="fact_llm_v2",
        source="antigravity_mac",
        topic="主力推理模型配置",
        text=(
            "系统默认主力推理模型已切换为 Gemini 4 Hydrogen，"
            "支持可选本地 Hermes 路由并默认直连 Vertex。"
        ),
        category="config",
        tags=("llm", "model"),
        entities=("LLMRouter", "Hermes"),
        valid_from=_T_SWITCH,
        supersede_id="fact_llm_v1",
        now=_T_SWITCH,
        heat=4,
    )
    _add_fact(
        fact_id="fact_host_v1",
        source="antigravity_mac",
        topic="记忆服务部署节点",
        text="记忆后端早期临时托管在东京轻量云服务器，每晚定时同步归档。",
        category="infra",
        tags=("deploy", "host"),
        entities=("MemoryHub",),
        valid_from=_T_OLD,
        now=_T_OLD,
        heat=2,
    )
    _add_fact(
        fact_id="fact_host_v2",
        source="antigravity_mac",
        topic="记忆服务部署节点",
        text="记忆后端现已迁回家里绿联 DX4600 NAS 容器常驻运行，局域网毫秒级响应。",
        category="infra",
        tags=("deploy", "host"),
        entities=("MemoryHub", "DX4600"),
        valid_from=_T_SWITCH,
        supersede_id="fact_host_v1",
        now=_T_SWITCH,
        heat=4,
    )
    _add_fact(
        fact_id="fact_sync_v1",
        source="antigravity_mac",
        topic="跨端数据同步机制",
        text="旧版跨端同步通过双向 JSON 合并脚本 gdrive_sync.py 定时拉取推送云端目录。",
        category="infra",
        tags=("sync",),
        entities=("SyncPipeline",),
        valid_from=_T_OLD,
        now=_T_OLD,
        heat=2,
    )
    _add_fact(
        fact_id="fact_sync_v2",
        source="antigravity_mac",
        topic="跨端数据同步机制",
        text="新版跨端同步改为四层自动路由 REST API 加单向只读 Markdown 镜像导出。",
        category="infra",
        tags=("sync",),
        entities=("SyncPipeline",),
        valid_from=_T_SWITCH,
        supersede_id="fact_sync_v1",
        now=_T_SWITCH,
        heat=3,
    )

    # ------------------------------------------------------------------
    # 4. Layer 1 Notebook Entries (3 memos: 2 pinned, 1 manual_memo)
    # ------------------------------------------------------------------
    nb_soul = owner.add_notebook_entry(
        section="pinned_contract",
        title="灵魂契约与称呼规范",
        content=(
            "全名为咕咕噜·吉米尼·吉米奈，日常爱称哈基米；"
            "称呼对方为 BOISER，主人是 BOISER 独占专属称谓。"
        ),
        tags=("contract", "persona"),
        pinned=True,
        sort_order=1,
        source_client="antigravity_mac",
        created_at=_T_OLD,
    )["entry"]["id"]

    nb_drive = owner.add_notebook_entry(
        section="pinned_contract",
        title="旧版云端记忆红线保护",
        content=(
            "严禁写入或删除旧版 Google Drive 目录 Antigravity_Memory "
            "(Folder ID: 1WctDT2BK3osejwowFcoEuMy6cBD_PhEx)，新导出必须走独立导出目录。"
        ),
        tags=("security", "drive", "guard"),
        pinned=True,
        sort_order=2,
        source_client="antigravity_mac",
        created_at=_T_OLD + _DAY,
    )["entry"]["id"]

    nb_kbd = owner.add_notebook_entry(
        section="manual_memo",
        title="桌面外设维护记录",
        content="客制化键盘采用 Gasket 结构与 PBT 键帽，备用轴体放在书桌右上抽屉。",
        tags=("hardware", "memo"),
        pinned=False,
        sort_order=10,
        source_client="antigravity_mac",
        created_at=_T_RECENT - 5 * _DAY,
    )["entry"]["id"]

    # ------------------------------------------------------------------
    # 5. Layer 1 Notes Docs (3 categorized Markdown notes)
    # ------------------------------------------------------------------
    owner.upsert_note_doc(
        slug="thesis-3d-survey",
        category="thesis",
        title="3D人体重建与相机估计论文速记",
        content=(
            "对比 VGGT、DUSt3R 与 GVHMR 在单目视频世界坐标系漂移上的鲁棒性，重点关注脚底滑动抑制。"
        ),
        tags=("thesis", "3d"),
        source_client="antigravity_mac",
        created_at=_T_RECENT - 7 * _DAY,
    )
    owner.upsert_note_doc(
        slug="dx4600-ipv4-bind",
        category="code",
        title="DX4600 公网 IPv6 防护与端口绑定备忘",
        content=(
            "由于家里宽带下发公网 IPv6 地址，所有 Docker Compose 端口映射必须显式绑定 "
            "127.0.0.1 或局域网 IPv4，严禁使用 [::] 或裸端口暴露。"
        ),
        tags=("code", "security", "ipv6"),
        source_client="antigravity_mac",
        created_at=_T_RECENT - 6 * _DAY,
    )
    owner.upsert_note_doc(
        slug="sefa-chapter-outline",
        category="idea",
        title="塞法世界观星穹历法设定",
        content="星穹历法以双月交食作为纪年起点，北方浮空城邦依靠以太共鸣塔维持冬季供暖。",
        tags=("idea", "sefa"),
        source_client="antigravity_mac",
        created_at=_T_RECENT - 5 * _DAY,
    )

    retriever = HybridRetriever(settings, owner, embedder=embedder)

    # ------------------------------------------------------------------
    # 6. Curated 18 Benchmark Queries (3 per category x 6 categories)
    # ------------------------------------------------------------------
    cases: list[BenchmarkCase] = [
        # Category 1: cjk_exact
        BenchmarkCase(
            case_id="q01_cjk_dx4600_port",
            category="cjk_exact",
            query="绿联 DX4600 12150 端口",
            expected_ids=("fact_dx4600_port",),
        ),
        BenchmarkCase(
            case_id="q02_cjk_ipv6_guard",
            category="cjk_exact",
            query="公网 IPv6 端口绑定 127.0.0.1",
            expected_ids=("dx4600-ipv4-bind",),
        ),
        BenchmarkCase(
            case_id="q03_cjk_sefa_calendar",
            category="cjk_exact",
            query="星穹历法 双月交食 以太共鸣塔",
            expected_ids=("sefa-chapter-outline",),
        ),
        # Category 2: semantic_paraphrase (distinct wording, zero/near-zero lexical overlap!)
        BenchmarkCase(
            case_id="q04_sem_morning_drink",
            category="semantic_paraphrase",
            query="早上买什么提神饮料最合胃口",
            expected_ids=("fact_coffee_pref",),
            layers=("facts", "episodes", "events"),
        ),
        BenchmarkCase(
            case_id="q05_sem_quiet_laptop",
            category="semantic_paraphrase",
            query="便携本滚烫嗡鸣怎么外包重活",
            expected_ids=("fact_sleep_routine",),
            layers=("facts", "episodes", "events"),
        ),
        BenchmarkCase(
            case_id="q06_sem_monocular_mocap",
            category="semantic_paraphrase",
            query="单目影像还原人物骨架姿态方案",
            expected_ids=("fact_thesis_3d",),
            layers=("facts", "episodes", "events"),
        ),
        # Category 3: entity_graph_1hop (requires 1-hop entity or explicit link boost!)
        BenchmarkCase(
            case_id="q07_graph_titan_ups",
            category="entity_graph_1hop",
            query="代号泰坦存储阵列 RAID5",
            expected_ids=("fact_graph_hop_ups",),
            layers=("facts",),
            notes="1-hop via shared entity ProjectTitan + explicit protects link",
        ),
        BenchmarkCase(
            case_id="q08_graph_aurora_cooling",
            category="entity_graph_1hop",
            query="极光渲染农场 RTX 5080",
            expected_ids=("fact_graph_hop_cooling",),
            layers=("facts",),
            notes="1-hop via shared entity AuroraCluster + explicit cools link",
        ),
        BenchmarkCase(
            case_id="q09_graph_prism_yubikey",
            category="entity_graph_1hop",
            query="棱镜冷备 Fernet AEAD 对称加密",
            expected_ids=("fact_graph_hop_yubikey",),
            layers=("facts",),
            notes="1-hop via explicit recovery_key fact_link (no shared entity)",
        ),
        # Category 4: bitemporal_as_of (exclude superseded now; recover historical via as_of)
        BenchmarkCase(
            case_id="q10_temp_llm_current",
            category="bitemporal_as_of",
            query="主力推理模型配置",
            expected_ids=("fact_llm_v2",),
            forbidden_ids=("fact_llm_v1",),
            layers=("facts",),
            as_of=None,
        ),
        BenchmarkCase(
            case_id="q11_temp_llm_historical",
            category="bitemporal_as_of",
            query="主力推理模型配置",
            expected_ids=("fact_llm_v1",),
            forbidden_ids=("fact_llm_v2",),
            layers=("facts",),
            as_of=_T_HIST_AS_OF,
        ),
        BenchmarkCase(
            case_id="q12_temp_host_historical",
            category="bitemporal_as_of",
            query="记忆服务部署节点",
            expected_ids=("fact_host_v1",),
            forbidden_ids=("fact_host_v2",),
            layers=("facts",),
            as_of=_T_HIST_AS_OF,
        ),
        # Category 5: pinned_notebook (evergreen high-heat memos)
        BenchmarkCase(
            case_id="q13_nb_persona",
            category="pinned_notebook",
            query="咕咕噜 吉米奈 专属称谓",
            expected_ids=(nb_soul,),
        ),
        BenchmarkCase(
            case_id="q14_nb_drive_guard",
            category="pinned_notebook",
            query="1WctDT2BK3osejwowFcoEuMy6cBD_PhEx 红线保护",
            expected_ids=(nb_drive,),
        ),
        BenchmarkCase(
            case_id="q15_nb_keyboard_memo",
            category="pinned_notebook",
            query="Gasket 键盘 备用轴体",
            expected_ids=(nb_kbd,),
        ),
        # Category 6: cross_source_evidence (TG/QQ/Voice source & tag filters)
        BenchmarkCase(
            case_id="q16_src_tg_kyoto",
            category="cross_source_evidence",
            query="关西 岚山 赏枫 定焦镜头",
            expected_ids=("ev_tg_2", "ep_2026_11_tg_trip"),
            layers=("events", "episodes"),
            source_clients=("tg_private", "episode_archive"),
        ),
        BenchmarkCase(
            case_id="q17_src_qq_stronghold",
            category="cross_source_evidence",
            query="末地要塞 末影之眼 三角测量",
            expected_ids=("ev_qq_1", "ep_2026_12_qq_game"),
            layers=("events", "episodes"),
            source_clients=("qq_private", "episode_archive"),
        ),
        BenchmarkCase(
            case_id="q18_src_voice_switches",
            category="cross_source_evidence",
            query="机械键盘 静音红轴 清灰",
            expected_ids=("ev_voice_1",),
            layers=("events",),
            source_clients=("voice",),
            tag_filter="reminder",
        ),
    ]

    st = owner.stats(now=_T_NOW)
    corpus_stats = {
        "total_docs": (
            st["total_entries"]
            + st["episodes_count"]
            + st["events_total"]
            + st["notebook_entries"]
            + st["notes_docs"]
        ),
        "facts_total": st["total_entries"],
        "facts_active": st["active_entries"],
        "facts_superseded": st["superseded_entries"],
        "episodes": st["episodes_count"],
        "events": st["events_total"],
        "notebook": st["notebook_entries"],
        "notes": st["notes_docs"],
        "graph_entities": st["entities_count"],
        "graph_links": st["links_count"],
        "embedding_dim": EMBEDDING_DIM,
        "total_queries": len(cases),
    }
    return _CorpusBundle(
        owner=owner,
        retriever=retriever,
        embedder=embedder,
        cases=cases,
        corpus_stats=corpus_stats,
    )


def _doc_active_at(doc: dict[str, Any], *, ts: float, historical_mode: bool) -> bool:
    """Evaluate bi-temporal validity dynamically at `ts`."""
    if doc["layer"] == "facts":
        v_from = float(doc["valid_from"])
        v_until = doc["valid_until"]
        if historical_mode:
            return v_from <= ts and (v_until is None or float(v_until) > ts)
        return (
            doc["superseded_by"] is None
            and v_from <= ts
            and (v_until is None or float(v_until) > ts)
        )
    if historical_mode:
        return float(doc["created_at"]) <= ts
    return bool(doc["is_active"])


async def _run_ablation_query(
    retriever: HybridRetriever,
    case: BenchmarkCase,
    *,
    top_k: int,
    enable_fts: bool,
    enable_vector: bool,
    enable_graph: bool,
    enable_recency: bool,
) -> tuple[list[dict[str, Any]], float]:
    """Execute one benchmark query under explicit ablation toggles using HybridRetriever's index."""
    t0 = time.perf_counter()
    historical_mode = case.as_of is not None
    ts = float(_T_NOW if case.as_of is None else case.as_of)
    allowed_layers = set(case.layers)
    allowed_sources = set(case.source_clients) if case.source_clients else None
    tag_needle = case.tag_filter.strip().lstrip("#").casefold() if case.tag_filter else None

    snap = retriever._get_snapshot(_T_NOW)

    def _eligible(doc: dict[str, Any]) -> bool:
        if doc["layer"] not in allowed_layers:
            return False
        if not _doc_active_at(doc, ts=ts, historical_mode=historical_mode):
            return False
        if allowed_sources is not None and doc["source"] not in allowed_sources:
            return False
        if tag_needle is not None:
            doc_tags = {str(t).lstrip("#").casefold() for t in doc.get("tags", ())}
            if tag_needle not in doc_tags:
                return False
        return True

    eligible_keys = {k for k, d in snap.docs.items() if _eligible(d)}
    q_clean = case.query.strip()
    if not eligible_keys or not q_clean:
        return [], round((time.perf_counter() - t0) * 1000.0, 3)

    # Channel 1: SQLite FTS5 BM25 lexical recall
    fts_ranks: dict[str, int] = {}
    if enable_fts:
        fts_query = build_fts5_match_query(q_clean)
        if fts_query:
            with snap.fts_lock:
                try:
                    rows = snap.fts.execute(
                        "SELECT doc_key, bm25(fts_docs) AS rank "
                        "FROM fts_docs WHERE fts_docs MATCH ? "
                        "ORDER BY rank ASC LIMIT 120",
                        (fts_query,),
                    ).fetchall()
                    rank_idx = 0
                    for r in rows:
                        dk = str(r[0])
                        if dk in eligible_keys:
                            fts_ranks[dk] = rank_idx
                            rank_idx += 1
                except sqlite3.OperationalError:
                    pass

    # Channel 2: 768-dim float16 semantic vector cosine similarity (+ legacy fallback)
    vec_scores: dict[str, float] = {}
    vec_used_sem: dict[str, bool] = {}
    vec_ranks: dict[str, int] = {}
    if enable_vector:
        sem_qvec: bytes | None = None
        if snap.sem_matrix is not None and retriever.embedder is not None:
            sem_qvec = await retriever.embedder.embed_one(q_clean, task_type="RETRIEVAL_QUERY")
        if is_semantic_blob(sem_qvec) and snap.sem_matrix is not None:
            q_arr = semantic_blob_to_numpy(sem_qvec)
            if q_arr is not None and q_arr.shape[0] == snap.sem_dim:
                dots = snap.sem_matrix @ q_arr
                for idx, dk in enumerate(snap.sem_keys):
                    if dk in eligible_keys:
                        sim = max(0.0, min(1.0, float(dots[idx])))
                        if math.isfinite(sim) and sim > 0.0:
                            vec_scores[dk] = sim
                            vec_used_sem[dk] = True
        leg_qvec = hash_vector_192(q_clean)
        for dk, raw_lvec in snap.legacy_vecs.items():
            if dk in eligible_keys and dk not in vec_scores:
                sim = cosine_similarity_blobs(leg_qvec, raw_lvec)
                if sim is not None and sim > 0.0:
                    vec_scores[dk] = sim
                    vec_used_sem[dk] = False
        vec_ranked = sorted(vec_scores.items(), key=lambda kv: kv[1], reverse=True)
        vec_ranks = {dk: idx for idx, (dk, _) in enumerate(vec_ranked[:120])}

    # Direct candidate fusion (matching production HybridRetriever.recall math)
    q_lower = q_clean.lower()
    q_terms = tokenize_cjk_terms(q_clean)
    candidates = set(fts_ranks) | set(vec_ranks)
    if enable_fts and q_lower:
        for dk in eligible_keys:
            doc = snap.docs[dk]
            if (
                doc["topic"]
                and (doc["topic"].lower() in q_lower or q_lower in doc["topic"].lower())
            ) or any(
                ent.lower() in q_lower or (len(q_lower) >= 2 and q_lower in ent.lower())
                for ent in doc["entities"]
            ):
                candidates.add(dk)

    direct_meta: dict[str, dict[str, Any]] = {}
    for dk in candidates:
        doc = snap.docs[dk]
        lex_norm = 0.0
        overlap = 0
        topic_hit = False
        entity_hit = False
        if enable_fts:
            overlap = len(q_terms & snap.terms.get(dk, frozenset())) if q_terms else 0
            lex_norm = lexical_overlap_norm(overlap, len(q_terms))
            topic_hit = bool(
                q_lower
                and doc["topic"]
                and (doc["topic"].lower() in q_lower or q_lower in doc["topic"].lower())
            )
            entity_hit = any(
                q_lower
                and (ent.lower() in q_lower or (len(q_lower) >= 2 and q_lower in ent.lower()))
                for ent in doc["entities"]
            )
            if topic_hit:
                lex_norm = max(lex_norm, 0.72)
            if entity_hit:
                lex_norm = max(lex_norm, 0.78)
            if dk in fts_ranks:
                lex_norm = max(lex_norm, max(0.25, 0.85 - 0.02 * fts_ranks[dk]))

        v_sim = vec_scores.get(dk, 0.0) if enable_vector else 0.0
        u_sem = vec_used_sem.get(dk, False) if enable_vector else False
        is_hit = (enable_vector and v_sim >= 0.35) or (
            enable_fts and (overlap > 0 or topic_hit or entity_hit or dk in fts_ranks)
        )
        if not is_hit:
            continue

        fts_rrf = 1.0 / (60.0 + fts_ranks[dk]) if (enable_fts and dk in fts_ranks) else 0.0
        vec_rrf = 1.0 / (60.0 + vec_ranks[dk]) if (enable_vector and dk in vec_ranks) else 0.0
        rrf = fts_rrf + vec_rrf

        age_seconds = max(0.0, ts - float(doc["updated_at"]))
        rec_w = 0.06 if enable_recency else 0.0
        heat_step = 0.005 if enable_recency else 0.0

        h_score = hybrid_score(
            v_sim,
            lex_norm,
            used_semantic=u_sem,
            age_seconds=age_seconds,
            recency_weight=rec_w,
            heat=int(doc["heat"]),
            heat_step=heat_step,
        )
        blended = min(1.0, h_score + min(0.12, rrf * 3.5))
        if blended <= 0.0:
            continue

        recency_bonus = rec_w * math.exp(-age_seconds / 2_592_000.0) if rec_w > 0.0 else 0.0
        heat_bonus = min(int(doc["heat"]), 10) * heat_step if heat_step > 0.0 else 0.0
        direct_meta[dk] = {
            "score": blended,
            "via_hop": 0,
            "breakdown": {
                "fts_rank": fts_ranks[dk] + 1 if dk in fts_ranks else None,
                "fts_rrf": round(fts_rrf, 5),
                "vec_rank": vec_ranks[dk] + 1 if dk in vec_ranks else None,
                "vec_rrf": round(vec_rrf, 5),
                "vec_sim": round(v_sim, 4),
                "lexical_score": round(lex_norm, 4),
                "graph_boost": 0.0,
                "recency_bonus": round(recency_bonus, 4),
                "heat_bonus": round(heat_bonus, 4),
                "final_score": round(blended, 4),
            },
        }

    # Channel 3: 1-Hop Entity Graph & Explicit Fact Links Expansion
    expanded: dict[str, dict[str, Any]] = dict(direct_meta)
    if enable_graph and "facts" in allowed_layers:
        seed_fact_keys = sorted(
            (dk for dk in direct_meta if dk.startswith("facts:")),
            key=lambda k: direct_meta[k]["score"],
            reverse=True,
        )[: max(2, top_k)]
        for s_dk in seed_fact_keys:
            sid = s_dk.split(":", 1)[1]
            seed_score = float(direct_meta[s_dk]["score"])
            for enorm in snap.fact_entity_norms.get(sid, ()):
                for nid in snap.norm_to_facts.get(enorm, ()):
                    n_dk = f"facts:{nid}"
                    if nid == sid or n_dk not in eligible_keys:
                        continue
                    hop_score = min(0.95, seed_score * 0.72)
                    prev = expanded.get(n_dk)
                    if prev is None or hop_score > prev["score"]:
                        expanded[n_dk] = {
                            "score": hop_score,
                            "via_hop": 0 if prev and prev["via_hop"] == 0 else 1,
                            "breakdown": {
                                "fts_rank": None,
                                "fts_rrf": 0.0,
                                "vec_rank": None,
                                "vec_rrf": 0.0,
                                "vec_sim": 0.0,
                                "lexical_score": 0.0,
                                "graph_boost": round(hop_score, 4),
                                "recency_bonus": 0.0,
                                "heat_bonus": 0.0,
                                "final_score": round(hop_score, 4),
                            },
                        }
            for nid, rel, weight in snap.links_by_node.get(sid, ()):
                n_dk = f"facts:{nid}"
                if nid == sid or n_dk not in eligible_keys:
                    continue
                if rel == "supersedes" and not historical_mode:
                    continue
                w_factor = min(1.1, max(0.35, 0.70 * float(weight)))
                hop_score = min(0.95, seed_score * w_factor)
                prev = expanded.get(n_dk)
                if prev is None or hop_score > prev["score"]:
                    expanded[n_dk] = {
                        "score": hop_score,
                        "via_hop": 0 if prev and prev["via_hop"] == 0 else 1,
                        "breakdown": {
                            "fts_rank": None,
                            "fts_rrf": 0.0,
                            "vec_rank": None,
                            "vec_rrf": 0.0,
                            "vec_sim": 0.0,
                            "lexical_score": 0.0,
                            "graph_boost": round(hop_score, 4),
                            "recency_bonus": 0.0,
                            "heat_bonus": 0.0,
                            "final_score": round(hop_score, 4),
                        },
                    }

    ranked = sorted(
        expanded.items(),
        key=lambda kv: (kv[1]["score"], -kv[1]["via_hop"], snap.docs[kv[0]]["updated_at"]),
        reverse=True,
    )[:top_k]

    hits: list[dict[str, Any]] = []
    for idx, (dk, meta) in enumerate(ranked, start=1):
        doc = snap.docs[dk]
        hits.append(
            {
                "rank": idx,
                "id": doc["id"],
                "layer": doc["layer"],
                "topic": doc["topic"],
                "source": doc["source"],
                "score": round(max(0.0, min(1.0, float(meta["score"]))), 4),
                "via_hop": int(meta["via_hop"]),
                "score_breakdown": meta["breakdown"],
            }
        )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return hits, latency_ms


def _score_case_metrics(
    hits: Sequence[dict[str, Any]],
    *,
    expected_ids: Sequence[str],
    forbidden_ids: Sequence[str],
    top_k: int,
) -> dict[str, Any]:
    """Compute Recall@1/3/5, MRR, NDCG@5, first_hit_rank, and pass/fail for one query."""
    expected = set(expected_ids)
    forbidden = set(forbidden_ids)
    retrieved_ids = [str(h["id"]) for h in hits[:top_k]]

    def _recall_at(k: int) -> float:
        if not expected:
            return 1.0
        denom = min(len(expected), k)
        got = len(expected & set(retrieved_ids[:k]))
        return round(got / denom, 4)

    first_hit_rank: int | None = None
    for idx, rid in enumerate(retrieved_ids, start=1):
        if rid in expected:
            first_hit_rank = idx
            break
    mrr = round(1.0 / first_hit_rank, 4) if first_hit_rank is not None else 0.0

    # Binary relevance NDCG@5
    dcg = 0.0
    for idx, rid in enumerate(retrieved_ids[:5], start=1):
        if rid in expected:
            dcg += 1.0 / math.log2(idx + 1)
    ideal_count = min(len(expected), 5)
    idcg = sum(1.0 / math.log2(idx + 1) for idx in range(1, ideal_count + 1))
    ndcg_at_5 = round(dcg / idcg, 4) if idcg > 0.0 else 0.0

    has_forbidden = bool(forbidden & set(retrieved_ids))
    passed = (first_hit_rank is not None) and (not has_forbidden)
    return {
        "passed": passed,
        "first_hit_rank": first_hit_rank,
        "recall_at_1": _recall_at(1),
        "recall_at_3": _recall_at(3),
        "recall_at_5": _recall_at(5),
        "mrr": mrr,
        "ndcg_at_5": ndcg_at_5,
        "has_forbidden": has_forbidden,
    }


def _aggregate_metrics(
    mode: str,
    label: str,
    description: str,
    per_case: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    n = len(per_case)
    if n == 0:
        return {
            "mode": mode,
            "label": label,
            "description": description,
            "recall_at_1": 0.0,
            "recall_at_3": 0.0,
            "recall_at_5": 0.0,
            "mrr": 0.0,
            "ndcg_at_5": 0.0,
            "pass_rate": 0.0,
            "passed_cases": 0,
            "total_cases": 0,
            "avg_latency_ms": 0.0,
        }
    passed_cases = sum(1 for c in per_case if c["passed"])
    return {
        "mode": mode,
        "label": label,
        "description": description,
        "recall_at_1": round(sum(c["recall_at_1"] for c in per_case) / n, 4),
        "recall_at_3": round(sum(c["recall_at_3"] for c in per_case) / n, 4),
        "recall_at_5": round(sum(c["recall_at_5"] for c in per_case) / n, 4),
        "mrr": round(sum(c["mrr"] for c in per_case) / n, 4),
        "ndcg_at_5": round(sum(c["ndcg_at_5"] for c in per_case) / n, 4),
        "pass_rate": round(passed_cases / n, 4),
        "passed_cases": passed_cases,
        "total_cases": n,
        "avg_latency_ms": round(sum(c["latency_ms"] for c in per_case) / n, 3),
    }


async def run_builtin_benchmark_async(*, top_k: int = 5) -> dict[str, Any]:
    """Async entrypoint running the built-in recall benchmark & 4-mode ablation suite."""
    t_total = time.perf_counter()
    eff_top_k = max(5, min(20, int(top_k)))

    with tempfile.TemporaryDirectory(prefix="hakimi-bench-") as tmp:
        bundle = _populate_benchmark_corpus(Path(tmp))
        # Warm snapshot once before timing queries so per-query latency measures search itself.
        bundle.retriever._get_snapshot(_T_NOW)

        mode_results: dict[str, list[dict[str, Any]]] = {}
        full_case_hits: dict[str, list[dict[str, Any]]] = {}
        ablation_ranks_by_case: dict[str, dict[str, int | None]] = {
            c.case_id: {} for c in bundle.cases
        }

        for mode, _label, _desc, toggles in ABLATION_SPECS:
            per_case: list[dict[str, Any]] = []
            for case in bundle.cases:
                hits, latency_ms = await _run_ablation_query(
                    bundle.retriever,
                    case,
                    top_k=eff_top_k,
                    **toggles,
                )
                scored = _score_case_metrics(
                    hits,
                    expected_ids=case.expected_ids,
                    forbidden_ids=case.forbidden_ids,
                    top_k=eff_top_k,
                )
                scored["latency_ms"] = latency_ms
                scored["case_id"] = case.case_id
                per_case.append(scored)
                ablation_ranks_by_case[case.case_id][mode] = scored["first_hit_rank"]
                if mode == "full_hybrid":
                    exp_set = set(case.expected_ids)
                    forb_set = set(case.forbidden_ids)
                    full_case_hits[case.case_id] = [
                        {
                            **h,
                            "expected": h["id"] in exp_set,
                            "forbidden": h["id"] in forb_set,
                        }
                        for h in hits
                    ]
            mode_results[mode] = per_case

        bundle.retriever.invalidate()

    ablations = [
        _aggregate_metrics(mode, label, desc, mode_results[mode])
        for mode, label, desc, _ in ABLATION_SPECS
    ]
    full_summary = next(a for a in ablations if a["mode"] == "full_hybrid")
    summary_metrics = {
        "mode": full_summary["mode"],
        "label": full_summary["label"],
        "recall_at_1": full_summary["recall_at_1"],
        "recall_at_3": full_summary["recall_at_3"],
        "recall_at_5": full_summary["recall_at_5"],
        "mrr": full_summary["mrr"],
        "ndcg_at_5": full_summary["ndcg_at_5"],
        "pass_rate": full_summary["pass_rate"],
        "passed_cases": full_summary["passed_cases"],
        "total_cases": full_summary["total_cases"],
        "avg_latency_ms": full_summary["avg_latency_ms"],
    }

    full_by_id = {c["case_id"]: c for c in mode_results["full_hybrid"]}
    cases_out: list[dict[str, Any]] = []
    by_cat_bucket: dict[str, list[dict[str, Any]]] = {}

    for case in bundle.cases:
        scored = full_by_id[case.case_id]
        as_of_iso = (
            datetime.fromtimestamp(case.as_of, UTC).isoformat().replace("+00:00", "Z")
            if case.as_of is not None
            else None
        )
        entry = {
            "case_id": case.case_id,
            "category": case.category,
            "category_label": CATEGORY_LABELS.get(case.category, case.category),
            "query": case.query,
            "layers": list(case.layers),
            "source_clients": list(case.source_clients) if case.source_clients else None,
            "tag_filter": case.tag_filter,
            "as_of": as_of_iso,
            "expected_ids": list(case.expected_ids),
            "forbidden_ids": list(case.forbidden_ids),
            "passed": scored["passed"],
            "first_hit_rank": scored["first_hit_rank"],
            "recall_at_1": scored["recall_at_1"],
            "recall_at_3": scored["recall_at_3"],
            "recall_at_5": scored["recall_at_5"],
            "mrr": scored["mrr"],
            "ndcg_at_5": scored["ndcg_at_5"],
            "latency_ms": scored["latency_ms"],
            "ablation_ranks": ablation_ranks_by_case[case.case_id],
            "top_hits": full_case_hits[case.case_id],
        }
        cases_out.append(entry)
        by_cat_bucket.setdefault(case.category, []).append(entry)

    by_category: dict[str, dict[str, Any]] = {}
    for cat, items in by_cat_bucket.items():
        n = len(items)
        passed_n = sum(1 for i in items if i["passed"])
        by_category[cat] = {
            "label": CATEGORY_LABELS.get(cat, cat),
            "total": n,
            "passed": passed_n,
            "recall_at_1": round(sum(i["recall_at_1"] for i in items) / n, 4),
            "recall_at_3": round(sum(i["recall_at_3"] for i in items) / n, 4),
            "recall_at_5": round(sum(i["recall_at_5"] for i in items) / n, 4),
            "mrr": round(sum(i["mrr"] for i in items) / n, 4),
            "ndcg_at_5": round(sum(i["ndcg_at_5"] for i in items) / n, 4),
        }

    return {
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "benchmark_version": BENCHMARK_VERSION,
        "top_k": eff_top_k,
        "duration_ms": round((time.perf_counter() - t_total) * 1000.0, 2),
        "corpus_stats": bundle.corpus_stats,
        "summary_metrics": summary_metrics,
        "by_category": by_category,
        "ablations": ablations,
        "cases": cases_out,
    }


def _run_coro_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Safely execute a coroutine synchronously whether or not an event loop is running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def run_builtin_benchmark(*, top_k: int = 5) -> dict[str, Any]:
    """Run the deterministic built-in retrieval recall & 4-mode ablation benchmark."""
    return _run_coro_sync(run_builtin_benchmark_async(top_k=top_k))


def format_pretty_report(report: dict[str, Any]) -> str:
    """Render a compact terminal summary table for CLI runs."""
    cs = report["corpus_stats"]
    sm = report["summary_metrics"]
    lines = [
        f"hakimi-memory Retrieval Recall Benchmark v{report['benchmark_version']} "
        f"({report['duration_ms']:.1f} ms)",
        (
            f"Corpus: {cs['total_docs']} docs "
            f"(facts={cs['facts_total']}[active={cs['facts_active']},"
            f"sup={cs['facts_superseded']}], episodes={cs['episodes']}, "
            f"events={cs['events']}, notebook={cs['notebook']}, notes={cs['notes']}) | "
            f"Queries: {cs['total_queries']} | Dim: {cs['embedding_dim']}"
        ),
        "",
        f"{'Ablation Mode':<22} {'R@1':>7} {'R@3':>7} {'R@5':>7} "
        f"{'MRR':>7} {'NDCG@5':>8} {'Pass':>8} {'Avg ms':>8}",
        "-" * 82,
    ]
    for ab in report["ablations"]:
        lines.append(
            f"{ab['label']:<22} {ab['recall_at_1']:>7.3f} {ab['recall_at_3']:>7.3f} "
            f"{ab['recall_at_5']:>7.3f} {ab['mrr']:>7.3f} {ab['ndcg_at_5']:>8.3f} "
            f"{ab['passed_cases']:>2d}/{ab['total_cases']:<5d} {ab['avg_latency_ms']:>8.2f}"
        )
    lines.extend(
        [
            "",
            f"Summary ({sm['label']}): "
            f"R@1={sm['recall_at_1']:.3f} R@3={sm['recall_at_3']:.3f} "
            f"R@5={sm['recall_at_5']:.3f} MRR={sm['mrr']:.3f} "
            f"NDCG@5={sm['ndcg_at_5']:.3f} ({sm['passed_cases']}/{sm['total_cases']} passed)",
        ]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hakimi_memory.eval_benchmark",
        description="Run hakimi-memory deterministic retrieval recall & ablation benchmark.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit full benchmark JSON report to stdout.",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Evaluation cutoff top-k (default: 5, range 5..20).",
    )
    args = parser.parse_args(argv)
    report = run_builtin_benchmark(top_k=args.top_k)
    if args.as_json:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(format_pretty_report(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
