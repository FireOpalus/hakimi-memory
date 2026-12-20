"""Tests for Bi-Temporal Contradiction Detector & Inspector V2 (Workspaces, Timeline, Triage)."""

from __future__ import annotations

import hashlib
import re
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.auth import ApiError
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.vault import is_semantic_blob

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

INSPECTOR_TOKEN = "test-inspector-v2-token-abcdef987654"
BASE_TS = 1_750_000_000.0
DAY = 86_400.0


def _make_service(
    tmp_path: Path,
    vault_key: str,
    *,
    embedder: Any | None = None,
    episodes_enabled: bool = False,
    inspector_token: str = INSPECTOR_TOKEN,
) -> MemoryService:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN if inspector_token else "",
        inspector_enabled=True,
        inspector_token=inspector_token,
        episodes_enabled=episodes_enabled,
        background_workers_enabled=False,
        sqlite_durable=False,
        archive_threshold=40,
        archive_batch_size=10,
        local_export_dir=tmp_path / "exports",
        local_backup_dir=tmp_path / "backups",
    )
    emb = embedder if embedder is not None else FakeEmbedder()
    router = LLMRouter(
        s,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(s, embedder=emb, llm_router=router)
    svc.initialize()
    return svc


def _ensure_triage_methods(svc: MemoryService) -> None:
    """Attach a contract-faithful Triage shim ONLY if storage-triage isn't merged yet."""
    if hasattr(svc.owner, "list_fact_candidates"):
        return

    store: dict[str, dict[str, Any]] = {}
    dedupe_idx: dict[str, str] = {}
    cat_rank = {"preference": 0, "milestone": 1, "decision": 2, "fact": 3, "event": 4}

    def import_fact_candidates(
        items: Sequence[Mapping[str, Any]],
        *,
        batch_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = BASE_TS if now is None else float(now)
        bid = (batch_id or f"triage_{uuid.uuid4().hex[:10]}").strip()
        imported = 0
        duplicates = 0
        skipped = 0
        ids: list[str] = []
        for raw in items:
            topic = str(raw.get("topic") or "").strip()
            text = str(raw.get("text") or "").strip()
            if not topic or not text:
                skipped += 1
                continue
            dk = (
                str(raw.get("dedupe_key") or "").strip()
                or hashlib.sha256(f"{topic.casefold()}\0{text.casefold()}".encode()).hexdigest()
            )
            if dk in dedupe_idx:
                duplicates += 1
                ids.append(dedupe_idx[dk])
                continue
            cid = str(raw.get("id") or f"fc_{uuid.uuid4().hex[:16]}")
            emb = raw.get("embedding")
            has_sem = is_semantic_blob(emb)
            rec = {
                "id": cid,
                "batch_id": bid,
                "dedupe_key": dk,
                "source": str(raw.get("source") or "triage_inbox"),
                "category": str(raw.get("category") or "fact"),
                "status": "pending",
                "topic": topic,
                "text": text,
                "tags": list(raw.get("tags") or []),
                "entities": list(raw.get("entities") or []),
                "entity_origins": dict(raw.get("entity_origins") or {}),
                "evidence_event_ids": [str(e) for e in (raw.get("evidence_event_ids") or [])],
                "valid_from": float(raw.get("valid_from") or ts),
                "embedding": bytes(emb) if has_sem else None,
                "vector_kind": "semantic" if has_sem else "none",
                "has_semantic_vector": has_sem,
                "promoted_fact_id": None,
                "created_at": ts,
                "updated_at": ts,
                "decided_at": None,
            }
            store[cid] = rec
            dedupe_idx[dk] = cid
            imported += 1
            ids.append(cid)
        return {
            "batch_id": bid,
            "imported": imported,
            "duplicates": duplicates,
            "skipped": skipped,
            "ids": ids,
        }

    def get_fact_candidate(candidate_id: str) -> dict[str, Any] | None:
        item = store.get(candidate_id)
        return dict(item) if item is not None else None

    def list_fact_candidates(
        *,
        status: str = "pending",
        category: str | None = None,
        batch_id: str | None = None,
        q: str | None = None,
        include_evidence: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        counts_by_status = {"pending": 0, "approved": 0, "skipped": 0}
        counts_by_category: dict[str, int] = {}
        active_facts = svc.owner.list_facts(include_superseded=False, limit=200)["items"]
        active_by_key = {
            f"{f['topic'].strip().casefold()}\0{f['text'].strip().casefold()}": f["id"]
            for f in active_facts
        }

        filtered: list[dict[str, Any]] = []
        for rec in store.values():
            st_val = rec["status"]
            counts_by_status[st_val] = counts_by_status.get(st_val, 0) + 1
            if status == "all" or st_val == status:
                counts_by_category[rec["category"]] = counts_by_category.get(rec["category"], 0) + 1
            if status != "all" and st_val != status:
                continue
            if category and rec["category"] != category:
                continue
            if batch_id and rec["batch_id"] != batch_id:
                continue
            if q and q.strip():
                needle = q.strip().casefold()
                hay = f"{rec['topic']} {rec['text']} {' '.join(rec['entities'])}".casefold()
                if needle not in hay:
                    continue

            annotated = {k: v for k, v in rec.items() if k != "embedding"}
            annotated["duplicate_fact_id"] = active_by_key.get(
                f"{rec['topic'].strip().casefold()}\0{rec['text'].strip().casefold()}"
            )
            ev_warnings: list[str] = []
            ev_events: list[dict[str, Any]] = []
            for eid in rec["evidence_event_ids"]:
                ev = svc.owner.get_event(eid)
                if ev is None:
                    ev_warnings.append(f"missing_event:{eid}")
                else:
                    if include_evidence:
                        ev_events.append(ev)
                    for am in ev.get("amendments") or ():
                        if am.get("kind") in {"correction", "retraction_note"}:
                            ev_warnings.append(f"amendment:{am['kind']}:{eid}")
            annotated["evidence_warnings"] = ev_warnings
            if include_evidence:
                annotated["evidence_events"] = ev_events
            filtered.append(annotated)

        filtered.sort(
            key=lambda x: (cat_rank.get(x["category"], 99), -float(x["created_at"]), x["id"])
        )
        return {
            "items": filtered[offset : offset + limit],
            "total": len(filtered),
            "counts_by_status": counts_by_status,
            "counts_by_category": counts_by_category,
        }

    def decide_fact_candidate(
        candidate_id: str,
        *,
        action: str,
        embedding: bytes | None = None,
        supersede_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        rec = store.get(candidate_id)
        if rec is None:
            raise ApiError(404, "candidate_not_found", f"Candidate '{candidate_id}' not found.")
        if action not in {"approve", "skip", "reset"}:
            raise ApiError(422, "validation_error", f"Unsupported triage action '{action}'.")
        ts = BASE_TS if now is None else float(now)
        if action == "approve":
            if rec["status"] == "approved" and rec["promoted_fact_id"]:
                existing = svc.owner.get_fact(rec["promoted_fact_id"])
                if existing is not None:
                    return {
                        "id": candidate_id,
                        "status": "approved",
                        "promoted_fact_id": rec["promoted_fact_id"],
                        "fact": existing,
                    }
            eff_emb = embedding if is_semantic_blob(embedding) else rec.get("embedding")
            f_res = svc.owner.record_fact(
                source=rec["source"],
                topic=rec["topic"],
                text=rec["text"],
                category=rec["category"],
                tags=rec["tags"],
                entities=rec["entities"],
                entity_origins=rec["entity_origins"] or None,
                evidence_event_ids=rec["evidence_event_ids"],
                valid_from=rec["valid_from"],
                supersede_id=supersede_id,
                embedding=eff_emb,
                now=ts,
            )
            if is_semantic_blob(eff_emb):
                rec["embedding"] = bytes(eff_emb)  # type: ignore[arg-type]
                rec["vector_kind"] = "semantic"
                rec["has_semantic_vector"] = True
            rec["status"] = "approved"
            rec["promoted_fact_id"] = f_res["id"]
            rec["decided_at"] = ts
            rec["updated_at"] = ts
            return {
                "id": candidate_id,
                "status": "approved",
                "promoted_fact_id": f_res["id"],
                "vector_kind": f_res["vector_kind"],
            }
        if action == "skip":
            rec["status"] = "skipped"
            rec["decided_at"] = ts
            rec["updated_at"] = ts
            return {"id": candidate_id, "status": "skipped", "promoted_fact_id": None}
        rec["status"] = "pending"
        rec["decided_at"] = None
        rec["updated_at"] = ts
        return {
            "id": candidate_id,
            "status": "pending",
            "promoted_fact_id": rec["promoted_fact_id"],
        }

    def batch_decide_fact_candidates(
        candidate_ids: Sequence[str],
        *,
        action: str,
        embeddings_by_id: Mapping[str, bytes] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        results = []
        approved = 0
        skipped = 0
        reset = 0
        for cid in candidate_ids:
            emb = embeddings_by_id.get(cid) if embeddings_by_id else None
            res = decide_fact_candidate(cid, action=action, embedding=emb, now=now)
            results.append(res)
            if res["status"] == "approved":
                approved += 1
            elif res["status"] == "skipped":
                skipped += 1
            else:
                reset += 1
        return {
            "updated": len(results),
            "approved": approved,
            "skipped": skipped,
            "reset": reset,
            "results": results,
        }

    svc.owner.import_fact_candidates = import_fact_candidates  # type: ignore[attr-defined]
    svc.owner.get_fact_candidate = get_fact_candidate  # type: ignore[attr-defined]
    svc.owner.list_fact_candidates = list_fact_candidates  # type: ignore[attr-defined]
    svc.owner.decide_fact_candidate = decide_fact_candidate  # type: ignore[attr-defined]
    svc.owner.batch_decide_fact_candidates = batch_decide_fact_candidates  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 1. Bi-Temporal Fact Contradiction Detector: True Positives & Zero False Positives
# ---------------------------------------------------------------------------


def test_contradiction_detector_catches_polarity_and_exclusive_value_and_resolves_via_supersede(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev1 = svc.owner.ingest_event(
        event_id="ev_c1",
        dedupe_key="ev-c1",
        user_text="确认早期配置参数。",
        assistant_text="已记录。",
        timestamp_utc=BASE_TS - 10 * DAY,
        embedding=emb.embed_sync("早期配置参数"),
    )
    ev2 = svc.owner.ingest_event(
        event_id="ev_c2",
        dedupe_key="ev-c2",
        user_text="更新最新生产配置参数。",
        assistant_text="已更新。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("最新生产配置参数"),
    )

    # Pair 1: Polarity contradiction across distinct topics sharing entity Hermes
    svc.owner.record_fact(
        fact_id="fact_hermes_old",
        source="antigravity_mac",
        topic="Hermes 主路由开关",
        text="记忆中枢默认开启 Hermes 主路由用于私人区归档摘要。",
        category="infra",
        entities=("Hermes", "DX4600"),
        evidence_event_ids=(ev1["id"],),
        valid_from=BASE_TS - 10 * DAY,
        embedding=emb.embed_sync("Hermes 主路由 默认开启 归档摘要"),
        now=BASE_TS - 10 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_hermes_new",
        source="antigravity_mac",
        topic="Hermes 主路由状态",
        text="记忆中枢已停用 Hermes 主路由并全面关闭远程调用。",
        category="infra",
        entities=("Hermes", "DX4600"),
        evidence_event_ids=(ev2["id"],),
        valid_from=BASE_TS - DAY,
        embedding=emb.embed_sync("Hermes 主路由 已停用 关闭远程调用"),
        now=BASE_TS - DAY,
    )

    # Pair 2: Mutually exclusive single-valued assignment (high lexical overlap >= 0.78 -> must NOT
    # be misclassified as duplicate_facts!)
    svc.owner.record_fact(
        fact_id="fact_ramdisk_old",
        source="antigravity_mac",
        topic="RamDisk 缓存参数",
        text="Antigravity 本地 RamDisk 默认大小 = 512MB",
        category="config",
        entities=("AGY",),
        evidence_event_ids=(ev1["id"],),
        valid_from=BASE_TS - 8 * DAY,
        embedding=emb.embed_sync("Antigravity RamDisk 默认大小 512MB"),
        now=BASE_TS - 8 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_ramdisk_new",
        source="antigravity_mac",
        topic="RamDisk 缓存参数",
        text="Antigravity 本地 RamDisk 默认大小 = 2048MB",
        category="config",
        entities=("Antigravity",),  # Tests alias resolution AGY <-> Antigravity!
        evidence_event_ids=(ev2["id"],),
        valid_from=BASE_TS - 2 * DAY,
        embedding=emb.embed_sync("Antigravity RamDisk 默认大小 2048MB"),
        now=BASE_TS - 2 * DAY,
    )

    diag = MemoryDiagnostics(svc)
    contradictions = diag.detect_fact_contradictions(limit=30, now=BASE_TS)
    assert len(contradictions) == 2

    by_newer = {c["newer_fact"]["id"]: c for c in contradictions}
    assert set(by_newer) == {"fact_hermes_new", "fact_ramdisk_new"}

    c_pol = by_newer["fact_hermes_new"]
    assert c_pol["older_fact"]["id"] == "fact_hermes_old"
    assert c_pol["canonical_fact"]["id"] == "fact_hermes_new"
    assert c_pol["duplicate_fact"]["id"] == "fact_hermes_old"
    assert c_pol["conflict_kind"] == "polarity"
    assert "Hermes" in c_pol["shared_entities"]
    assert isinstance(c_pol["conflict_detail"], str) and c_pol["conflict_detail"]
    assert 0.0 < float(c_pol["similarity"]) <= 1.0

    c_val = by_newer["fact_ramdisk_new"]
    assert c_val["older_fact"]["id"] == "fact_ramdisk_old"
    assert c_val["canonical_fact"]["id"] == "fact_ramdisk_new"
    assert c_val["duplicate_fact"]["id"] == "fact_ramdisk_old"
    assert c_val["conflict_kind"] == "exclusive_value"
    assert "Antigravity" in c_val["shared_entities"]
    assert "512MB" in c_val["conflict_detail"] and "2048MB" in c_val["conflict_detail"]

    # Verify run_checkup() exposes contradictions + metrics and does NOT put them in duplicate_facts
    report = diag.run_checkup(now=BASE_TS)
    assert len(report["checks"]) == 8
    assert len(report["contradictions"]) == 2
    assert report["metrics"]["contradiction_candidates"] == 2
    dup_chk = next(c for c in report["checks"] if c["id"] == "duplicate_facts")
    assert dup_chk["count"] == 0
    assert dup_chk["metrics"]["contradiction_candidates"] == 2
    bt_chk = next(c for c in report["checks"] if c["id"] == "bitemporal_hygiene")
    assert bt_chk["metrics"]["contradiction_candidates"] == 2

    # Superseding older facts resolves all contradictions back to 100/100 healthy!
    for c_item in contradictions:
        diag.supersede_fact(
            duplicate_fact_id=c_item["older_fact"]["id"],
            canonical_fact_id=c_item["newer_fact"]["id"],
            dry_run=False,
            now=BASE_TS,
        )

    after = diag.run_checkup(now=BASE_TS)
    assert after["contradictions"] == []
    assert after["metrics"]["contradiction_candidates"] == 0
    assert after["health_score"] == 100
    assert after["status"] == "healthy"


def test_contradiction_detector_zero_false_positives_on_healthy_complementary_and_multitier_facts(
    tmp_path: Path, vault_key: str
) -> None:
    emb = FakeEmbedder(dim=64)
    svc = _make_service(tmp_path, vault_key, embedder=emb)

    ev = svc.owner.ingest_event(
        event_id="ev_healthy_fp",
        dedupe_key="ev-h-fp",
        user_text="架构与日常偏好汇总。",
        assistant_text="已确认。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb._vec("architecture overview event"),
    )

    healthy_facts = [
        # 1. Multi-tier routing + fallback qualifiers (Tier 1 vs Tier 2 + 备用/回退/离线时)
        (
            "fp_tier1",
            "DX4600 路由梯队一",
            "Tier 1 局域网直连已启用，客户端默认端口 = 12150。",
            ("DX4600",),
            "dx4600 tier1 lan direct enabled port 12150",
        ),
        (
            "fp_tier2",
            "DX4600 路由梯队二",
            "Tier 2 Headscale Mesh 备用回退链路已启用，离线时关闭远程探测。",
            ("DX4600",),
            "dx4600 tier2 headscale mesh fallback offline",
        ),
        # 2. Distinct subcomponents (Client API 12150 vs Inspector 12151)
        (
            "fp_port_client",
            "DX4600 客户端服务",
            "DX4600 客户端 API 监听端口 = 12150，面向多端写入与检索。",
            ("DX4600",),
            "client api service write recall 12150",
        ),
        (
            "fp_port_inspector",
            "DX4600 控制台服务",
            "DX4600 独立 Inspector 体检控制台监听端口 = 12151，采用签名 Cookie。",
            ("DX4600",),
            "standalone inspector console signed cookie 12151",
        ),
        # 3. Distinct features under similar topic on same entity
        (
            "fp_feat_a",
            "hakimi-memory 索引特性",
            "hakimi-memory 内存 FTS5 CJK 双字分词检索默认开启。",
            ("hakimi-memory",),
            "fts5 cjk bigram indexing search enabled",
        ),
        (
            "fp_feat_b",
            "hakimi-memory 归档特性",
            "hakimi-memory 旧版 Episodes 情景归档生成默认关闭。",
            ("hakimi-memory",),
            "legacy episodes archive generation disabled",
        ),
        # 4. Ultra-generic hub (BOISER) with low topic overlap (< 0.50)
        (
            "fp_boiser_coffee",
            "日常饮品习惯",
            "BOISER 早晨工作时默认开启冰美式咖啡提神模式。",
            ("BOISER",),
            "morning coffee preference iced americano",
        ),
        (
            "fp_boiser_notif",
            "夜间免打扰策略",
            "BOISER 凌晨休息时段默认关闭非紧急群聊推送提醒。",
            ("BOISER",),
            "night quiet hours group notification mute",
        ),
    ]

    for idx, (fid, topic, text, ents, vec_seed) in enumerate(healthy_facts):
        svc.owner.record_fact(
            fact_id=fid,
            source="antigravity_mac",
            topic=topic,
            text=text,
            category="infra",
            entities=ents,
            evidence_event_ids=(ev["id"],),
            valid_from=BASE_TS - (len(healthy_facts) - idx) * 3600,
            embedding=emb._vec(vec_seed),
            now=BASE_TS - (len(healthy_facts) - idx) * 3600,
        )

    diag = MemoryDiagnostics(svc)
    assert diag.detect_fact_contradictions(now=BASE_TS) == []
    report = diag.run_checkup(now=BASE_TS)
    assert report["contradictions"] == []
    assert report["health_score"] == 100
    assert report["status"] == "healthy"

    # 5. Equivalent unit representation (2GB == 2048MB) must NEVER be flagged as a contradiction
    svc.owner.record_fact(
        fact_id="fp_unit_gb",
        source="antigravity_mac",
        topic="Codex 缓存盘容量",
        text="Codex 协同缓存区容量上限 = 2GB，防止占用过多内存。",
        category="config",
        entities=("Codex",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 1200,
        embedding=emb._vec("codex cache capacity limit 2gb"),
        now=BASE_TS - 1200,
    )
    svc.owner.record_fact(
        fact_id="fp_unit_mb",
        source="antigravity_mac",
        topic="Codex 缓存盘容量",
        text="Codex 协同缓存区容量上限 = 2048MB，采用 LRU 淘汰。",
        category="config",
        entities=("Codex",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 600,
        embedding=emb._vec("codex cache capacity limit 2048mb lru"),
        now=BASE_TS - 600,
    )
    assert diag.detect_fact_contradictions(now=BASE_TS) == []


def test_exclusive_assignments_ignores_docker_tags_and_milestone_guard_preserves_real_configs(
    tmp_path: Path, vault_key: str
) -> None:
    # 1. Direct unit checks on _extract_exclusive_assignments
    for non_config_text in (
        "2026-12-18 上线镜像 hakimi-memory:goal-v22-20261218 到 DX4600。",
        "2026-12-19 上线镜像 hakimi-memory:zonek-observatory-20261219 到 DX4600。",
        "记录来源 events:raw_20261218_batch1 与跨区 self:sf_abc123456。",
        "会话作用域 home:telegram:bot1:private:998877 同步完成。",
        "健康检查访问 https://example.com:8443/v1/health?mode=ro&timeout=5 正常。",
        "本地服务 http://127.0.0.1:12150/healthz 返回 200。",
        "部署容器 hakimi-memory = running，分支 main: ok，提交 sha = deadbeef。",
        "构建 image hakimi-memory: v2.4.0，tag release: v20261219，commit rev: abc1234。",
    ):
        extracted = MemoryDiagnostics._extract_exclusive_assignments("部署记录", non_config_text)
        assert extracted == {}, f"Unexpected assignment extracted from: {non_config_text}"

    assert "端口" in MemoryDiagnostics._extract_exclusive_assignments("服务", "监听 port: 8080")
    assert MemoryDiagnostics._extract_exclusive_assignments("服务", "监听 port: 8080")["port"] == (
        "8080",
        "8080",
    )
    assert MemoryDiagnostics._extract_exclusive_assignments("推理", "默认配置 model: gemini-2.5")[
        "model"
    ] == ("gemini-2.5", "gemini-2.5")
    assert MemoryDiagnostics._extract_exclusive_assignments("推理", "参数 model=foo")["model"] == (
        "foo",
        "foo",
    )
    assert MemoryDiagnostics._extract_exclusive_assignments("缓存", "缓存策略：strict")[
        "缓存策略"
    ] == ("strict", "strict")
    assert MemoryDiagnostics._extract_exclusive_assignments("同步", "同步模式设为 incremental")[
        "同步模式"
    ] == ("incremental", "incremental")
    assert MemoryDiagnostics._extract_exclusive_assignments("重试", "重试策略配置为 exponential")[
        "重试策略"
    ] == ("exponential", "exponential")
    assert MemoryDiagnostics._extract_exclusive_assignments("日志", "日志级别定为 info")[
        "日志级别"
    ] == ("info", "info")

    # 2. End-to-end checkup: Docker image tag milestones & distinct-topic milestones -> 0 conflicts
    import numpy as np

    from hakimi_memory.vault import pack_semantic_vector

    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    ev = svc.owner.ingest_event(
        event_id="ev_ms_calib",
        dedupe_key="ms-calib",
        user_text="记录两次 DX4600 镜像发布里程碑与配置项。",
        assistant_text="已记录。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb.embed_sync("DX4600 镜像发布 里程碑"),
    )

    def _ms_blob(angle_deg: float) -> bytes:
        rad = np.deg2rad(angle_deg)
        v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        v[0] = float(np.cos(rad))
        v[1] = float(np.sin(rad))
        return pack_semantic_vector(v.tolist())

    svc.owner.record_fact(
        fact_id="ms_img_1",
        source="antigravity_mac",
        topic="Goal V22 发布里程碑",
        text="2026-12-18 在 DX4600 部署镜像 hakimi-memory:goal-v22-20261218，并发度 = 4。",
        category="milestone",
        entities=("hakimi-memory", "DX4600"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 3 * DAY,
        embedding=_ms_blob(0.0),
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="ms_img_2",
        source="antigravity_mac",
        topic="Zone K 观测台上线里程碑",
        text=(
            "2026-12-19 在 DX4600 部署镜像 hakimi-memory:zonek-observatory-20261219，并发度 = 16。"
        ),
        category="milestone",
        entities=("hakimi-memory", "DX4600"),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - DAY,
        embedding=_ms_blob(23.0),  # cos(23 deg) ~= 0.9205
        now=BASE_TS - DAY,
    )

    diag = MemoryDiagnostics(svc)
    assert diag.detect_fact_contradictions(now=BASE_TS) == []
    rep_clean = diag.run_checkup(now=BASE_TS)
    assert rep_clean["contradictions"] == []
    assert rep_clean["health_score"] == 100
    assert rep_clean["status"] == "healthy"

    # 3. Positive regressions: real spaced `: ` and `=` config contradictions + same-topic milestone
    svc.owner.record_fact(
        fact_id="cfg_port_old",
        source="antigravity_mac",
        topic="网关监听参数",
        text="服务网关 port: 8080 用于内网转发。",
        category="config",
        entities=("Gateway",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 4 * DAY,
        embedding=emb.embed_sync("服务网关 port 8080 内网转发"),
        now=BASE_TS - 4 * DAY,
    )
    svc.owner.record_fact(
        fact_id="cfg_port_new",
        source="antigravity_mac",
        topic="网关监听配置",
        text="服务网关 port: 9090 用于内网转发。",
        category="config",
        entities=("Gateway",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - DAY,
        embedding=emb.embed_sync("服务网关 port 9090 内网转发"),
        now=BASE_TS - DAY,
    )
    svc.owner.record_fact(
        fact_id="cfg_model_old",
        source="antigravity_mac",
        topic="本地摘要模型",
        text="摘要流水线 model=foo 负责日常提炼。",
        category="config",
        entities=("Summarizer",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 4 * DAY,
        embedding=emb.embed_sync("摘要流水线 model foo 日常提炼"),
        now=BASE_TS - 4 * DAY,
    )
    svc.owner.record_fact(
        fact_id="cfg_model_new",
        source="antigravity_mac",
        topic="本地摘要模型配置",
        text="摘要流水线 model: gemini-2.5 负责日常提炼。",
        category="config",
        entities=("Summarizer",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - DAY,
        embedding=emb.embed_sync("摘要流水线 model gemini-2.5 日常提炼"),
        now=BASE_TS - DAY,
    )
    svc.owner.record_fact(
        fact_id="ms_same_topic_old",
        source="antigravity_mac",
        topic="压测基线里程碑",
        text="压测基线达成并发度 = 4。",
        category="milestone",
        entities=("BenchRunner",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - 5 * DAY,
        embedding=emb.embed_sync("压测基线 并发度 4"),
        now=BASE_TS - 5 * DAY,
    )
    svc.owner.record_fact(
        fact_id="ms_same_topic_new",
        source="antigravity_mac",
        topic="压测基线里程碑",
        text="压测基线达成并发度 = 32。",
        category="milestone",
        entities=("BenchRunner",),
        evidence_event_ids=(ev["id"],),
        valid_from=BASE_TS - DAY,
        embedding=emb.embed_sync("压测基线 并发度 32"),
        now=BASE_TS - DAY,
    )

    contradictions = diag.detect_fact_contradictions(now=BASE_TS)
    by_newer = {c["newer_fact"]["id"]: c for c in contradictions}
    assert set(by_newer) == {"cfg_port_new", "cfg_model_new", "ms_same_topic_new"}
    assert all(c["conflict_kind"] == "exclusive_value" for c in by_newer.values())


# ---------------------------------------------------------------------------
# 2. Inspector Workspaces Explorer, Entity Timeline, Triage Inbox & Multi-Zone Backfill
# ---------------------------------------------------------------------------


def test_inspector_workspaces_timeline_triage_and_multizone_backfill(
    tmp_path: Path, vault_key: str
) -> None:
    emb = FakeEmbedder(dim=32)
    svc = _make_service(tmp_path, vault_key, embedder=emb, episodes_enabled=False)
    _ensure_triage_methods(svc)

    # Seed Layer 0 event + amendment
    ev1 = svc.owner.ingest_event(
        event_id="mem_ev_timeline_1",
        dedupe_key="tl-1",
        user_text="早期在 AGY 中配置本地直连。",
        assistant_text="已记录早期方案。",
        timestamp_utc=BASE_TS - 5 * DAY,
        embedding=None,  # Leave unembedded so backfill updates it!
    )
    ev2 = svc.owner.ingest_event(
        event_id="mem_ev_timeline_2",
        dedupe_key="tl-2",
        user_text="升级 Antigravity 为单次 RTT SessionStart 与 RamDisk 双轨缓存。",
        assistant_text="已完成架构升级。",
        timestamp_utc=BASE_TS - DAY,
        embedding=emb._vec("Antigravity RamDisk"),
    )
    svc.owner.add_amendment(
        ev1["id"],
        kind="correction",
        content="早期直连方案已由四层智能路由替代。",
        author="antigravity_mac",
    )

    # Seed 3-step evolution lineage (v1 omits entity tag, v2 uses AGY, v3 uses Antigravity)
    svc.owner.record_fact(
        fact_id="fact_tl_v1",
        source="antigravity_mac",
        topic="SessionStart 启动模式",
        text="v1 启动阶段串行请求两次接口拉取上下文。",
        category="architecture",
        entities=(),  # Deliberately empty to test backward lineage traversal!
        evidence_event_ids=(ev1["id"],),
        valid_from=BASE_TS - 6 * DAY,
        embedding=emb._vec("v1 串行请求"),
        now=BASE_TS - 6 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_tl_v2",
        source="antigravity_mac",
        topic="SessionStart 启动模式",
        text="v2 AGY 启动阶段支持本地 HotCache 回退。",
        category="architecture",
        entities=("AGY",),
        evidence_event_ids=(ev1["id"],),
        valid_from=BASE_TS - 3 * DAY,
        supersede_id="fact_tl_v1",
        embedding=emb._vec("v2 HotCache"),
        now=BASE_TS - 3 * DAY,
    )
    svc.owner.record_fact(
        fact_id="fact_tl_v3",
        source="antigravity_mac",
        topic="SessionStart 启动模式",
        text="v3 Antigravity 启动升级为单次 RTT + RamDisk 结果快照。",
        category="architecture",
        entities=("Antigravity",),
        evidence_event_ids=(ev2["id"],),
        valid_from=BASE_TS - DAY,
        supersede_id="fact_tl_v2",
        embedding=emb._vec("v3 单次 RTT RamDisk"),
        now=BASE_TS - DAY,
    )

    # Seed Workspace V2 cards across 2 harnesses & kinds (1 superseded, 2 active)
    ws_id = "github.com/fireopalus/hakimi-memory"
    old_ws = svc.workspaces.record_entry(
        ws_id,
        kind="decision",
        harness="codex",
        summary="Early workspace polling design",
        body="Initial polling interval draft.",
        files=["src/hakimi_memory/inspector_app.py"],
        commit_sha="1111111aaaaaaa",
        tags=["v1", "draft"],
        now=BASE_TS - 2 * DAY,
    )["entry"]
    cur_ws = svc.workspaces.record_entry(
        ws_id,
        kind="decision",
        harness="antigravity",
        summary="Adopt physically isolated Workspace V2 Explorer",
        body="Expose read-only workspace explorer in Inspector.",
        files=["src/hakimi_memory/diagnostics.py", "src/hakimi_memory/inspector_app.py"],
        commit_sha="abcdef1234567890",
        tags=["v2", "security"],
        embedding=emb._vec("Workspace V2 Explorer"),
        now=BASE_TS - DAY,
    )["entry"]
    svc.workspaces.supersede_entry(
        ws_id,
        old_ws["id"],
        superseded_by=cur_ws["id"],
        harness="antigravity",
        now=BASE_TS - 12 * 3600,
    )
    svc.workspaces.record_entry(
        ws_id,
        kind="pitfall",
        harness="codex",
        summary="Never leak Zone V2 embeddings into owner cache",
        body="Always pass use_owner_cache=False during workspace backfill.",
        files=["src/hakimi_memory/pipeline/workers.py"],
        tags=["isolation"],
        now=BASE_TS - 3600,
    )

    app = create_inspector_app(svc.s, service=svc)
    hdrs = auth_header(INSPECTOR_TOKEN)

    with TestClient(app) as client:
        # Unauthenticated requests to all new endpoints MUST fail closed with 401
        for method, path in (
            ("GET", "/api/explore/workspaces"),
            ("GET", "/api/explore/entities/timeline?entity=Antigravity"),
            ("GET", "/api/triage/candidates"),
            ("POST", "/api/triage/candidates/import"),
            ("POST", "/api/triage/candidates/fc_1/decide"),
            ("POST", "/api/triage/candidates/batch-decide"),
        ):
            r_unauth = client.request(method, path)
            assert r_unauth.status_code == 401

        # 1. Workspaces Explorer API
        r_ws = client.get("/api/explore/workspaces", headers=hdrs)
        assert r_ws.status_code == 200
        ws_payload = r_ws.json()
        assert len(ws_payload["workspaces"]) == 1
        ws_meta = ws_payload["workspaces"][0]
        assert ws_meta["workspace_id"] == ws_id
        assert ws_meta["active_count"] == 2
        assert ws_meta["entries_count"] == 3
        assert ws_meta["semantic_vector_count"] == 1
        assert ws_meta["db_bytes"] > 0
        assert ws_payload["total_entries"] == 2  # excludes superseded by default

        r_ws_all = client.get(
            "/api/explore/workspaces",
            headers=hdrs,
            params={"workspace_id": ws_id, "kind": "decision", "include_superseded": "true"},
        )
        assert r_ws_all.status_code == 200
        assert r_ws_all.json()["total_entries"] == 2

        r_ws_q = client.get(
            "/api/explore/workspaces",
            headers=hdrs,
            params={"harness": "codex", "q": "use_owner_cache"},
        )
        assert r_ws_q.status_code == 200
        assert r_ws_q.json()["total_entries"] == 1
        assert r_ws_q.json()["entries"][0]["kind"] == "pitfall"

        # 2. Entity Evolution Timeline API (query by alias "AGY" -> resolves full 3-step chain!)
        r_tl = client.get(
            "/api/explore/entities/timeline",
            headers=hdrs,
            params={"entity": "AGY", "include_evidence": "true"},
        )
        assert r_tl.status_code == 200
        tl = r_tl.json()
        assert tl["entity"] == "Antigravity"
        assert [it["id"] for it in tl["items"]] == ["fact_tl_v1", "fact_tl_v2", "fact_tl_v3"]
        assert tl["active_count"] == 1
        assert tl["historical_count"] == 2
        assert len(tl["chains"]) == 1
        assert tl["chains"][0]["step_count"] == 3
        assert tl["chains"][0]["head_fact_id"] == "fact_tl_v3"
        assert tl["chains"][0]["is_active"] is True
        assert tl["items"][2]["supersedes_ids"] == ["fact_tl_v2"]
        assert tl["items"][2]["evidence_events"][0]["id"] == "mem_ev_timeline_2"

        # 3. Fact Triage Inbox Import + List + Single Decide (on-the-fly embed) + Batch Decide
        r_imp = client.post(
            "/api/triage/candidates/import",
            headers=hdrs,
            json={
                "batch_id": "batch_v2_test",
                "items": [
                    {
                        "topic": "终端字体偏好",
                        "text": "BOISER 终端等宽字体偏好 JetBrains Mono 14pt。",
                        "category": "preference",
                        "entities": ["BOISER"],
                        "evidence_event_ids": ["mem_ev_timeline_1"],
                    },
                    {
                        "topic": "SessionStart 启动模式",
                        "text": "v3 Antigravity 启动升级为单次 RTT + RamDisk 结果快照。",
                        "category": "decision",
                        "entities": ["Antigravity"],
                        "evidence_event_ids": ["mem_ev_missing_999"],
                    },
                    {
                        "topic": "星图节点规模里程碑",
                        "text": "记忆星图顺利完成千级节点 60FPS 压测验收。",
                        "category": "milestone",
                        "entities": ["hakimi-memory"],
                        "evidence_event_ids": ["mem_ev_timeline_2"],
                    },
                ],
            },
        )
        assert r_imp.status_code == 200
        imp_data = r_imp.json()
        assert imp_data["imported"] == 3
        cids = imp_data["ids"]

        r_list = client.get("/api/triage/candidates", headers=hdrs, params={"status": "pending"})
        assert r_list.status_code == 200
        list_data = r_list.json()
        assert list_data["total"] == 3
        assert list_data["counts_by_category"]["preference"] == 1
        # Verify priority ordering (preference -> milestone -> decision) & live warning annotations
        ordered_cats = [it["category"] for it in list_data["items"]]
        assert ordered_cats == ["preference", "milestone", "decision"]
        pref_item = list_data["items"][0]
        dec_item = list_data["items"][2]
        assert pref_item["evidence_warnings"]  # ev1 has a 'correction' amendment!
        assert dec_item["duplicate_fact_id"] == "fact_tl_v3"

        # Approve candidate 0 -> must trigger svc.embedder.embed_one & promote to active fact!
        emb_calls_before = len(emb.calls)
        r_approve = client.post(
            f"/api/triage/candidates/{cids[0]}/decide",
            headers=hdrs,
            json={"action": "approve"},
        )
        assert r_approve.status_code == 200
        app_data = r_approve.json()
        assert app_data["status"] == "approved"
        assert app_data["promoted_fact_id"]
        assert len(emb.calls) == emb_calls_before + 1
        promoted = svc.owner.get_fact(app_data["promoted_fact_id"])
        assert promoted is not None and promoted["is_active"] is True
        assert promoted["vector_kind"] == "semantic"

        # Skip candidate 1, then reset it back to pending, then batch-approve remaining 2
        r_skip = client.post(
            f"/api/triage/candidates/{cids[1]}/decide",
            headers=hdrs,
            json={"action": "skip"},
        )
        assert r_skip.status_code == 200 and r_skip.json()["status"] == "skipped"

        r_reset = client.post(
            f"/api/triage/candidates/{cids[1]}/decide",
            headers=hdrs,
            json={"action": "reset"},
        )
        assert r_reset.status_code == 200 and r_reset.json()["status"] == "pending"

        r_batch = client.post(
            "/api/triage/candidates/batch-decide",
            headers=hdrs,
            json={"candidate_ids": [cids[1], cids[2]], "action": "approve"},
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["approved"] == 2

        # 4. Multi-Zone Backfill Action (owner + optional session + optional workspace passes)
        ws_bf_called = 0

        async def _fake_ws_backfill(*, limit: int = 32) -> int:
            nonlocal ws_bf_called
            ws_bf_called += limit
            return 2

        svc.workers.run_workspace_backfill_pass = _fake_ws_backfill  # type: ignore[attr-defined]
        r_bf = client.post("/api/actions/backfill", headers=hdrs, json={"limit": 16})
        assert r_bf.status_code == 200
        bf = r_bf.json()
        assert ws_bf_called == 16
        assert bf["by_zone"]["owner"] >= 1
        assert bf["by_zone"]["workspaces"] == 2
        assert bf["updated"] == (
            bf["by_zone"]["owner"] + bf["by_zone"]["sessions"] + bf["by_zone"]["workspaces"]
        )


# ---------------------------------------------------------------------------
# 3. Inspector UI Shell, Episodes Auto-Hide, CSP & Zero-XSS Static Audit
# ---------------------------------------------------------------------------


def test_inspector_ui_shell_episodes_hide_and_zero_xss_audit(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key, episodes_enabled=False)
    app = create_inspector_app(svc.s, service=svc)

    with TestClient(app) as client:
        shell = client.get("/")
        assert shell.status_code == 200
        assert 'data-episodes="off"' in shell.text
        assert 'data-subtab="workspaces"' in shell.text
        assert 'data-subtab="timeline"' in shell.text
        assert 'data-subtab="triage"' in shell.text
        assert "script-src 'self'" in shell.headers["Content-Security-Policy"]

        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert '[data-subtab="episodes"]' in css.text

        checkup_js = client.get("/static/views_overview_checkup.js")
        assert checkup_js.status_code == 200
        assert "双时态冲突裁决" in checkup_js.text
        assert "预览裁决 / Supersede 旧事实" in checkup_js.text

        explorer_js = client.get("/static/views_explorer.js")
        assert explorer_js.status_code == 200
        for marker in (
            "/api/explore/workspaces",
            "/api/explore/entities/timeline",
            "/api/triage/candidates",
            "查看时间线",
            "批量采纳本页",
            "✓ 采纳",
            "✕ 跳过",
            "↺ 重置",
        ):
            assert marker in explorer_js.text

    # Strict XSS safety check across owned Inspector UI JS modules
    ui_dir = Path(__file__).resolve().parent.parent / "src" / "hakimi_memory" / "inspector_ui"
    forbidden_dom_sinks = re.compile(
        r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\s*=|"
        r"\binsertAdjacentHTML\s*\(|\bdocument\.write\s*\(|\beval\s*\("
    )
    for js_name in ("app.js", "router.js", "views_overview_checkup.js", "views_explorer.js"):
        src = (ui_dir / js_name).read_text(encoding="utf-8")
        assert not forbidden_dom_sinks.search(src), f"Unsafe HTML/eval sink found in {js_name}!"


def test_router_js_hash_and_evidence_drawer_roundtrip_for_v2_subtabs() -> None:
    router_url = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "hakimi_memory"
        / "inspector_ui"
        / "router.js"
    ).as_uri()
    script = f"""
import assert from "node:assert/strict";

const listeners = new Map();
globalThis.window = {{
  location: {{ hash: "#/explorer/triage?ev=mem_ev_42" }},
  history: {{
    replaceState(_state, _title, url) {{
      globalThis.window.location.hash = url;
    }},
  }},
  addEventListener(type, fn) {{
    listeners.set(type, fn);
  }},
  removeEventListener(type) {{
    listeners.delete(type);
  }},
}};
globalThis.document = {{ documentElement: {{ dataset: {{ episodes: "off" }} }} }};

const mod = await import({router_url!r});
const {{ EXPLORER_SUBTABS, parseHash, serializeRoute, createRouter }} = mod;

assert.equal(EXPLORER_SUBTABS.includes("episodes"), false);
for (const subtab of ["workspaces", "timeline", "triage"]) {{
  assert.equal(EXPLORER_SUBTABS.includes(subtab), true);
  const plainHash = `#/explorer/${{subtab}}`;
  assert.deepEqual(parseHash(plainHash), {{ view: "explorer", subtab }});
  assert.equal(serializeRoute({{ view: "explorer", subtab }}), plainHash);

  const evHash = `#/explorer/${{subtab}}?ev=mem_ev_99`;
  assert.deepEqual(parseHash(evHash), {{ view: "explorer", subtab, ev: "mem_ev_99" }});
  assert.equal(serializeRoute({{ view: "explorer", subtab, ev: "mem_ev_99" }}), evHash);
}}

// Legacy episodes hash falls back safely when episodes are off
assert.deepEqual(parseHash("#/explorer/episodes"), {{ view: "graph" }});

// Router lifecycle: deep-link -> close evidence drawer -> stays on triage/timeline/workspaces
const seenRoutes = [];
const router = createRouter({{
  onRoute: (r) => seenRoutes.push(r),
}});
const initial = router.start();
assert.deepEqual(initial, {{ view: "explorer", subtab: "triage", ev: "mem_ev_42" }});

// Closing Evidence Drawer replaces route without ev, keeping subtab === "triage"
const afterDrawerClose = router.replace({{ view: "explorer", subtab: "triage" }});
assert.equal(afterDrawerClose, "#/explorer/triage");
assert.deepEqual(router.current(), {{ view: "explorer", subtab: "triage" }});

// Navigating to timeline + opening Evidence Drawer + closing Evidence Drawer
router.push({{ view: "explorer", subtab: "timeline" }});
assert.equal(globalThis.window.location.hash, "#/explorer/timeline");
listeners.get("hashchange")?.();
router.replace({{ view: "explorer", subtab: "timeline", ev: "mem_ev_77" }});
assert.equal(globalThis.window.location.hash, "#/explorer/timeline?ev=mem_ev_77");
router.replace({{ view: "explorer", subtab: "timeline" }});
assert.equal(globalThis.window.location.hash, "#/explorer/timeline");
assert.deepEqual(router.current(), {{ view: "explorer", subtab: "timeline" }});

// Navigating via external hashchange to workspaces
globalThis.window.location.hash = "#/explorer/workspaces?ev=mem_ev_88";
listeners.get("hashchange")?.();
assert.deepEqual(seenRoutes.at(-1), {{ view: "explorer", subtab: "workspaces", ev: "mem_ev_88" }});
router.stop();
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node router test failed:\\n{proc.stderr}\\n{proc.stdout}"


def test_diagnostics_delegation_contracts_and_fail_closed_503(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key, inspector_token="")
    diag = MemoryDiagnostics(svc)

    # Verify delegation to WorkspaceStoreManager.explore_workspaces when available
    ws_called_kwargs: dict[str, Any] = {}

    def _custom_ws_explore(**kwargs: Any) -> dict[str, Any]:
        ws_called_kwargs.update(kwargs)
        return {"workspaces": [{"workspace_id": "delegated"}], "entries": [], "total_entries": 0}

    svc.workspaces.explore_workspaces = _custom_ws_explore  # type: ignore[attr-defined]
    ws_res = diag.explore_workspaces(workspace_id="delegated", kind="decision", limit=15)
    assert ws_res["workspaces"][0]["workspace_id"] == "delegated"
    assert ws_called_kwargs["kind"] == "decision"
    assert ws_called_kwargs["limit"] == 15

    # Verify delegation to OwnerKnowledgeMixin.get_entity_timeline when available
    tl_called: dict[str, Any] = {}

    def _custom_timeline(
        entity: str, *, include_evidence: bool = False, limit: int = 100
    ) -> dict[str, Any]:
        tl_called.update(entity=entity, include_evidence=include_evidence, limit=limit)
        return {
            "entity": entity,
            "matched_aliases": [entity],
            "active_count": 1,
            "historical_count": 0,
            "total": 1,
            "chains": [],
            "items": [],
        }

    svc.owner.get_entity_timeline = _custom_timeline  # type: ignore[attr-defined]
    tl_res = diag.explore_entity_timeline("DX4600", include_evidence=True, limit=42)
    assert tl_res["entity"] == "DX4600"
    assert tl_called == {"entity": "DX4600", "include_evidence": True, "limit": 42}

    # Verify fail-closed 503 when neither inspector_token nor admin_token is configured
    app = create_inspector_app(svc.s, service=svc)
    with TestClient(app) as client:
        for path in (
            "/api/explore/workspaces",
            "/api/explore/entities/timeline?entity=DX4600",
            "/api/triage/candidates",
        ):
            resp = client.get(path, headers=auth_header("any-token"))
            assert resp.status_code == 503
