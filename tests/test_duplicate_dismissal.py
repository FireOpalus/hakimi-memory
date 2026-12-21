"""Tests for persistent duplicate-fact dismissal ("Keep Both") end-to-end."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.auth import ApiError
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics, _load_dismissed_duplicate_pairs
from hakimi_memory.eval_benchmark import EMBEDDING_DIM, SyntheticSemanticEmbedder
from hakimi_memory.inspector_app import SESSION_COOKIE_NAME, create_inspector_app
from hakimi_memory.pipeline.llm_router import LLMRouter

from .conftest import ADMIN_TOKEN, OWNER_TOKEN, FakeEmbedder, FakeLLMProvider, auth_header

INSPECTOR_TOKEN = "test-dismiss-inspector-token-99887766"
BASE_TS = 1_800_000_000.0
DAY = 86_400.0


def _make_service(
    tmp_path: Path,
    vault_key: str,
    *,
    embedder: Any | None = None,
) -> MemoryService:
    s = Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_admin=ADMIN_TOKEN,
        inspector_enabled=True,
        inspector_token=INSPECTOR_TOKEN,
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


def _seed_duplicate_pair(
    svc: MemoryService,
    emb: SyntheticSemanticEmbedder,
    *,
    fact_a: str = "om_dup_alpha",
    fact_b: str = "om_dup_zeta",
    base_ts: float = BASE_TS,
) -> tuple[str, str, str]:
    ev = svc.owner.ingest_event(
        event_id="ev_keep_both_1",
        dedupe_key="keep-both-1",
        source_client="antigravity_mac",
        tag="infra",
        user_text="确认绿联 DX4600 私有部署端口和内网访问策略。",
        assistant_text="已记下。",
        timestamp_utc=base_ts - 2 * DAY,
        embedding=emb.embed_sync("DX4600 私有部署 端口 策略"),
    )
    dup_vec = emb.embed_sync("绿联 DX4600 记忆服务监听端口 12150")
    svc.owner.record_fact(
        fact_id=fact_a,
        source="antigravity_mac",
        topic="DX4600 监听端口",
        text="绿联 DX4600 记忆中枢客户端监听 IPv4 12150 端口！",
        category="infra",
        entities=("DX4600",),
        evidence_event_ids=(ev["id"],),
        embedding=dup_vec,
        heat_override=4,
        now=base_ts - 2 * DAY,
    )
    svc.owner.record_fact(
        fact_id=fact_b,
        source="tg_private",
        topic="DX4600 监听端口",
        text="绿联 DX4600 记忆中枢客户端监听 IPv4 12150 端口",
        category="infra",
        entities=("DX4600",),
        evidence_event_ids=(ev["id"],),
        embedding=dup_vec,
        heat_override=2,
        now=base_ts - DAY,
    )
    return ev["id"], fact_a, fact_b


def _snapshot_protected_tables(svc: MemoryService) -> dict[str, list[tuple[Any, ...]]]:
    conn = svc.owner._connect(readonly=True)
    try:
        return {
            "events": [
                tuple(r) for r in conn.execute("SELECT * FROM events ORDER BY id").fetchall()
            ],
            "semantic_facts": [
                tuple(r)
                for r in conn.execute("SELECT * FROM semantic_facts ORDER BY id").fetchall()
            ],
            "fact_links": [
                tuple(r)
                for r in conn.execute(
                    "SELECT * FROM fact_links ORDER BY src_id, dst_id, relation"
                ).fetchall()
            ],
            "fact_entities": [
                tuple(r)
                for r in conn.execute(
                    "SELECT * FROM fact_entities ORDER BY fact_id, entity_norm"
                ).fetchall()
            ],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Schema Constraints & Legacy DB Graceful Fallback
# ---------------------------------------------------------------------------


def test_duplicate_dismissals_schema_constraint_and_legacy_fallback(
    tmp_path: Path, vault_key: str
) -> None:
    svc = _make_service(tmp_path, vault_key)
    # Re-initialize must be idempotent
    svc.owner.initialize()

    conn = svc.owner._connect(readonly=False)
    try:
        # CHECK(fact_a < fact_b) rejects equal or inverted pairs
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO duplicate_dismissals(fact_a, fact_b, reason, created_at) "
                "VALUES (?,?,?,?)",
                ("om_z", "om_a", "bad order", BASE_TS),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO duplicate_dismissals(fact_a, fact_b, reason, created_at) "
                "VALUES (?,?,?,?)",
                ("om_a", "om_a", "same id", BASE_TS),
            )
    finally:
        conn.close()

    # Legacy DB without duplicate_dismissals table must degrade cleanly
    legacy_conn = sqlite3.connect(":memory:")
    try:
        assert _load_dismissed_duplicate_pairs(legacy_conn) == set()
    finally:
        legacy_conn.close()

    # Drop the table on disk to simulate an unmigrated read-only legacy DB
    drop_conn = svc.owner._connect(readonly=False)
    try:
        drop_conn.execute("DROP TABLE duplicate_dismissals")
        drop_conn.commit()
    finally:
        drop_conn.close()

    diag = MemoryDiagnostics(svc)
    assert diag.list_dismissed_duplicates(limit=50) == []
    assert diag._load_dismissed_pairs_readonly() == set()


# ---------------------------------------------------------------------------
# 2. Diagnostics Engine: Dismiss, Idempotency, Validation, Checkup & Graph
# ---------------------------------------------------------------------------


def test_dismiss_and_undismiss_duplicate_pair_end_to_end(tmp_path: Path, vault_key: str) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    _, fa, fb = _seed_duplicate_pair(svc, emb, fact_a="om_dup_alpha", fact_b="om_dup_zeta")

    diag = MemoryDiagnostics(svc)
    before_tables = _snapshot_protected_tables(svc)

    # Pre-dismissal checkup & constellation detect the duplicate
    rep_before = diag.run_checkup(now=BASE_TS)
    dup_before = next(c for c in rep_before["checks"] if c["id"] == "duplicate_facts")
    assert dup_before["status"] == "warn"
    assert dup_before["count"] == 1
    assert dup_before["score_penalty"] == 3
    assert dup_before["metrics"]["dismissed_pairs"] == 0
    assert dup_before["metrics"]["dismissed_pairs_skipped"] == 0
    assert dup_before["dismissed_items"] == []

    graph_before = diag.build_constellation_graph(now=BASE_TS)
    assert any(e["kind"] == "duplicate" for e in graph_before["edges"])
    assert any(
        any(iss.get("check") == "duplicate_facts" for iss in (n.get("issues") or ()))
        for n in graph_before["nodes"]
        if n["kind"] == "fact"
    )

    cursor_before = svc.owner.cursor()

    # Dismiss with REVERSED order + long noisy reason -> canonicalizes & truncates to 200 chars
    long_reason = "  两条事实描述不同部署维度  " + ("x" * 240)
    res = diag.dismiss_duplicate_pair(
        fact_id_a=fb,
        fact_id_b=fa,
        reason=long_reason,
        now=BASE_TS + 10.0,
    )
    assert res["dismissed"] is True
    assert res["already_dismissed"] is False
    assert res["fact_a_id"] == fa
    assert res["fact_b_id"] == fb
    assert len(res["reason"]) == 200
    assert res["reason"].startswith("两条事实描述不同部署维度")
    assert res["created_at"] == pytest.approx(BASE_TS + 10.0)
    assert res["layer0_untouched"] is True
    assert res["both_facts_active"] is True

    cursor_after_dismiss = svc.owner.cursor()
    assert cursor_after_dismiss == cursor_before + 1
    # Layer 0 events, semantic_facts, fact_links, fact_entities MUST be untouched
    assert _snapshot_protected_tables(svc) == before_tables

    # Idempotent repeat dismissal (same or reversed) does NOT bump cursor or overwrite reason
    res_again = diag.dismiss_duplicate_pair(
        fact_id_a=fa,
        fact_id_b=fb,
        reason="new reason should be ignored",
        now=BASE_TS + 500.0,
    )
    assert res_again["dismissed"] is True
    assert res_again["already_dismissed"] is True
    assert res_again["fact_a_id"] == fa
    assert res_again["fact_b_id"] == fb
    assert res_again["reason"] == res["reason"]
    assert res_again["created_at"] == pytest.approx(BASE_TS + 10.0)
    assert svc.owner.cursor() == cursor_after_dismiss

    # list_dismissed_duplicates returns enriched metadata
    listed = diag.list_dismissed_duplicates(limit=50, now=BASE_TS + 20.0)
    assert len(listed) == 1
    assert listed[0]["fact_a_id"] == fa
    assert listed[0]["fact_b_id"] == fb
    assert listed[0]["fact_a_topic"] == "DX4600 监听端口"
    assert listed[0]["fact_b_topic"] == "DX4600 监听端口"
    assert listed[0]["fact_a_active"] is True
    assert listed[0]["fact_b_active"] is True
    assert listed[0]["reason"] == res["reason"]
    assert listed[0]["created_at"] == pytest.approx(BASE_TS + 10.0)

    # Checkup now ignores the pair across exact + semantic + lexical passes (counted once)
    rep_after = diag.run_checkup(now=BASE_TS + 20.0)
    assert rep_after["health_score"] == 100
    assert rep_after["status"] == "healthy"
    dup_after = next(c for c in rep_after["checks"] if c["id"] == "duplicate_facts")
    assert dup_after["status"] == "ok"
    assert dup_after["count"] == 0
    assert dup_after["score_penalty"] == 0
    assert dup_after["can_autofix"] is False
    assert dup_after["items"] == []
    assert dup_after["metrics"]["dismissed_pairs"] == 1
    assert dup_after["metrics"]["dismissed_pairs_skipped"] == 1
    assert len(dup_after["dismissed_items"]) == 1
    assert "已忽略 1 对人工确认双有效的事实" in dup_after["summary"]

    # Direct call to _check_duplicate_facts_with_pairs(active_facts) also respects persisted rows
    conn = svc.owner._connect(readonly=True)
    try:
        pre_ev = svc.owner._preload_fact_evidence(conn)
        active_facts = [
            (
                *svc.owner._decode_fact_row(conn, r, ts=BASE_TS + 20.0, preloaded_evidence=pre_ev),
                str(r["topic_digest"]),
            )
            for r in conn.execute("SELECT * FROM semantic_facts").fetchall()
        ]
    finally:
        conn.close()
    direct_chk, direct_pairs = diag._check_duplicate_facts_with_pairs(active_facts)
    assert direct_chk["count"] == 0
    assert direct_chk["metrics"]["dismissed_pairs_skipped"] == 1
    assert direct_pairs == set()

    # Constellation graph automatically drops duplicate X-Ray arcs & duplicate_facts node issues
    graph_after = diag.build_constellation_graph(now=BASE_TS + 20.0)
    assert not any(e["kind"] == "duplicate" for e in graph_after["edges"])
    assert not any(
        any(iss.get("check") == "duplicate_facts" for iss in (n.get("issues") or ()))
        for n in graph_after["nodes"]
    )
    fact_nodes = {n["id"]: n for n in graph_after["nodes"] if n["kind"] == "fact"}
    assert fact_nodes[f"fact:{fa}"]["is_active"] is True
    assert fact_nodes[f"fact:{fb}"]["is_active"] is True

    # Undismiss with reversed order restores detection and bumps cursor
    undis = diag.undismiss_duplicate_pair(fact_id_a=fb, fact_id_b=fa)
    assert undis == {
        "undismissed": True,
        "was_dismissed": True,
        "fact_a_id": fa,
        "fact_b_id": fb,
        "layer0_untouched": True,
    }
    cursor_after_undismiss = svc.owner.cursor()
    assert cursor_after_undismiss == cursor_after_dismiss + 1
    assert _snapshot_protected_tables(svc) == before_tables

    # Idempotent repeat undismiss does NOT bump cursor
    undis_again = diag.undismiss_duplicate_pair(fact_id_a=fa, fact_id_b=fb)
    assert undis_again["was_dismissed"] is False
    assert svc.owner.cursor() == cursor_after_undismiss

    # Checkup and constellation detect the duplicate pair again
    rep_restored = diag.run_checkup(now=BASE_TS + 30.0)
    dup_restored = next(c for c in rep_restored["checks"] if c["id"] == "duplicate_facts")
    assert dup_restored["count"] == 1
    assert dup_restored["metrics"]["dismissed_pairs"] == 0
    assert dup_restored["metrics"]["dismissed_pairs_skipped"] == 0
    assert dup_restored["dismissed_items"] == []

    graph_restored = diag.build_constellation_graph(now=BASE_TS + 30.0)
    assert any(e["kind"] == "duplicate" for e in graph_restored["edges"])


def test_dismiss_validation_not_found_superseded_and_missing_enrichment(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    _, fa, fb = _seed_duplicate_pair(svc, emb, fact_a="om_val_a", fact_b="om_val_b")

    # Add a third fact superseded by fa
    svc.owner.record_fact(
        fact_id="om_val_old",
        source="antigravity_mac",
        topic="旧端口",
        text="历史旧端口配置，已被新事实取代。",
        category="infra",
        valid_from=BASE_TS - 10 * DAY,
        valid_until=BASE_TS - 2 * DAY,
        superseded_by_override=fa,
        embedding=emb.embed_sync("旧端口配置"),
        now=BASE_TS - 10 * DAY,
    )

    diag = MemoryDiagnostics(svc)

    # 422 validation errors
    for bad_a, bad_b in (("", fb), (fa, "   "), (fa, fa)):
        with pytest.raises(ApiError) as exc_info:
            diag.dismiss_duplicate_pair(fact_id_a=bad_a, fact_id_b=bad_b)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "validation_error"

        with pytest.raises(ApiError) as u_exc:
            diag.undismiss_duplicate_pair(fact_id_a=bad_a, fact_id_b=bad_b)
        assert u_exc.value.status_code == 422
        assert u_exc.value.code == "validation_error"

    # 404 fact_not_found
    for missing_pair in (("om_ghost_1", fb), (fa, "om_ghost_2")):
        with pytest.raises(ApiError) as nf_exc:
            diag.dismiss_duplicate_pair(fact_id_a=missing_pair[0], fact_id_b=missing_pair[1])
        assert nf_exc.value.status_code == 404
        assert nf_exc.value.code == "fact_not_found"

    # 409 fact_not_active when either fact is superseded
    for sup_pair in (("om_val_old", fb), (fa, "om_val_old")):
        with pytest.raises(ApiError) as sup_exc:
            diag.dismiss_duplicate_pair(fact_id_a=sup_pair[0], fact_id_b=sup_pair[1])
        assert sup_exc.value.status_code == 409
        assert sup_exc.value.code == "fact_not_active"

    # Enriched listing tolerates missing fact rows & superseded facts gracefully
    diag.dismiss_duplicate_pair(fact_id_a=fa, fact_id_b=fb, reason="keep both", now=BASE_TS + 1.0)
    conn = svc.owner._connect(readonly=False)
    try:
        conn.execute(
            "INSERT INTO duplicate_dismissals(fact_a, fact_b, reason, created_at) VALUES (?,?,?,?)",
            ("om_deleted_ghost", "om_val_old", "orphan row", BASE_TS + 5.0),
        )
        conn.commit()
    finally:
        conn.close()

    items = diag.list_dismissed_duplicates(limit=10, now=BASE_TS + 10.0)
    assert len(items) == 2
    # Ordered by created_at DESC
    assert items[0]["fact_a_id"] == "om_deleted_ghost"
    assert items[0]["fact_a_topic"] == ""
    assert items[0]["fact_a_active"] is False
    assert items[0]["fact_b_id"] == "om_val_old"
    assert items[0]["fact_b_topic"] == "旧端口"
    assert items[0]["fact_b_active"] is False
    assert items[1]["fact_a_id"] == fa
    assert items[1]["fact_b_id"] == fb
    assert items[1]["fact_a_active"] is True
    assert items[1]["fact_b_active"] is True

    # limit parameter works
    assert len(diag.list_dismissed_duplicates(limit=1, now=BASE_TS + 10.0)) == 1


# ---------------------------------------------------------------------------
# 3. Inspector HTTP API Routes, Auth, CSRF, Validation & Graph Cache Invalidation
# ---------------------------------------------------------------------------


def test_inspector_api_duplicate_dismissal_routes_and_security(
    tmp_path: Path, vault_key: str
) -> None:
    emb = SyntheticSemanticEmbedder(dim=EMBEDDING_DIM)
    svc = _make_service(tmp_path, vault_key, embedder=emb)
    _, fa, fb = _seed_duplicate_pair(
        svc, emb, fact_a="om_api_a", fact_b="om_api_b", base_ts=time.time()
    )

    app = create_inspector_app(svc.s, service=svc, manage_service_lifecycle=False)
    headers = auth_header(INSPECTOR_TOKEN)

    with TestClient(app) as client:
        # Unauthenticated requests rejected with 401
        assert client.get("/api/checkup/dismissed-duplicates").status_code == 401
        assert (
            client.post(
                "/api/checkup/dismiss-duplicate",
                json={"fact_id_a": fa, "fact_id_b": fb},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/checkup/undismiss-duplicate",
                json={"fact_id_a": fa, "fact_id_b": fb},
            ).status_code
            == 401
        )

        # extra="forbid" & query/field validation -> 422
        assert (
            client.post(
                "/api/checkup/dismiss-duplicate",
                headers=headers,
                json={"fact_id_a": fa, "fact_id_b": fb, "unexpected": 1},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/checkup/undismiss-duplicate",
                headers=headers,
                json={"fact_id_a": fa, "fact_id_b": fb, "reason": "nope"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/checkup/dismiss-duplicate",
                headers=headers,
                json={"fact_id_a": fa, "fact_id_b": fb, "reason": "r" * 201},
            ).status_code
            == 422
        )
        assert (
            client.get("/api/checkup/dismissed-duplicates?limit=201", headers=headers).status_code
            == 422
        )

        # Prime constellation cache + ETag before dismissal
        g0 = client.get("/api/graph/constellation", headers=headers)
        assert g0.status_code == 200
        etag0 = g0.headers["etag"]
        assert any(e["kind"] == "duplicate" for e in g0.json()["edges"])

        # Dismiss duplicate via HTTP API
        r_dis = client.post(
            "/api/checkup/dismiss-duplicate",
            headers=headers,
            json={"fact_id_a": fb, "fact_id_b": fa, "reason": "不同场景各自有效"},
        )
        assert r_dis.status_code == 200
        body = r_dis.json()
        assert body["dismissed"] is True
        assert body["already_dismissed"] is False
        assert body["fact_a_id"] == fa
        assert body["fact_b_id"] == fb
        assert body["reason"] == "不同场景各自有效"
        assert body["layer0_untouched"] is True
        assert body["both_facts_active"] is True

        # GET /api/checkup/dismissed-duplicates
        r_list = client.get("/api/checkup/dismissed-duplicates", headers=headers)
        assert r_list.status_code == 200
        ldata = r_list.json()
        assert ldata["total"] == 1
        assert len(ldata["items"]) == 1
        assert ldata["items"][0]["fact_a_id"] == fa
        assert ldata["items"][0]["fact_b_id"] == fb
        assert ldata["items"][0]["fact_a_active"] is True
        assert ldata["items"][0]["fact_b_active"] is True

        # GET /api/checkup reflects dismissal
        r_chk = client.get("/api/checkup", headers=headers)
        assert r_chk.status_code == 200
        dup_chk = next(c for c in r_chk.json()["checks"] if c["id"] == "duplicate_facts")
        assert dup_chk["count"] == 0
        assert dup_chk["status"] == "ok"
        assert dup_chk["metrics"]["dismissed_pairs"] == 1
        assert dup_chk["metrics"]["dismissed_pairs_skipped"] == 1
        assert len(dup_chk["dismissed_items"]) == 1

        # GET /api/graph/constellation invalidates cache and drops duplicate X-Ray edge
        g1 = client.get(
            "/api/graph/constellation",
            headers={**headers, "If-None-Match": etag0},
        )
        assert g1.status_code == 200
        assert g1.headers["etag"] != etag0
        assert not any(e["kind"] == "duplicate" for e in g1.json()["edges"])

        # Cookie auth CSRF guard still protects POST dismiss/undismiss
        login_res = client.post("/api/auth/login", json={"token": INSPECTOR_TOKEN})
        assert login_res.status_code == 200
        assert client.cookies.get(SESSION_COOKIE_NAME)
        csrf_res = client.post(
            "/api/checkup/undismiss-duplicate",
            headers={"Origin": "http://evil.example:9999"},
            json={"fact_id_a": fa, "fact_id_b": fb},
        )
        assert csrf_res.status_code == 403
        assert csrf_res.json()["error"]["code"] == "csrf_rejected"
        client.cookies.clear()

        # Undismiss via Bearer token
        r_undis = client.post(
            "/api/checkup/undismiss-duplicate",
            headers=headers,
            json={"fact_id_a": fa, "fact_id_b": fb},
        )
        assert r_undis.status_code == 200
        assert r_undis.json()["was_dismissed"] is True

        r_list2 = client.get("/api/checkup/dismissed-duplicates", headers=headers)
        assert r_list2.status_code == 200
        assert r_list2.json() == {"items": [], "total": 0}

        g2 = client.get("/api/graph/constellation", headers=headers)
        assert g2.status_code == 200
        assert any(e["kind"] == "duplicate" for e in g2.json()["edges"])

        # Error codes surfaced cleanly via HTTP envelope
        nf_res = client.post(
            "/api/checkup/dismiss-duplicate",
            headers=headers,
            json={"fact_id_a": fa, "fact_id_b": "om_missing"},
        )
        assert nf_res.status_code == 404
        assert nf_res.json()["error"]["code"] == "fact_not_found"

        same_res = client.post(
            "/api/checkup/dismiss-duplicate",
            headers=headers,
            json={"fact_id_a": fa, "fact_id_b": fa},
        )
        assert same_res.status_code == 422
        assert same_res.json()["error"]["code"] == "validation_error"

        # Supersede-fact parity: encoded_graph_cache stays intact on dry_run and clears on apply
        assert len(app.state.encoded_graph_cache) >= 1
        r_dry = client.post(
            "/api/checkup/supersede-fact",
            headers=headers,
            json={"duplicate_fact_id": fb, "canonical_fact_id": fa, "dry_run": True},
        )
        assert r_dry.status_code == 200
        assert r_dry.json()["applied"] is False
        assert len(app.state.encoded_graph_cache) >= 1

        r_apply = client.post(
            "/api/checkup/supersede-fact",
            headers=headers,
            json={"duplicate_fact_id": fb, "canonical_fact_id": fa, "dry_run": False},
        )
        assert r_apply.status_code == 200
        assert r_apply.json()["applied"] is True
        assert len(app.state.encoded_graph_cache) == 0
