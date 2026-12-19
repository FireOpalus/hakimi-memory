"""End-to-end REST, deny-by-default auth, escalation, isolation, and backup tests for Zone V2."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService, create_app
from hakimi_memory.auth import TokenRegistry
from hakimi_memory.config import Settings
from hakimi_memory.exporter import MemoryExporter
from hakimi_memory.inspector_app import create_inspector_app
from hakimi_memory.pipeline.embedder import EmbeddingService
from hakimi_memory.pipeline.llm_router import LLMRouter
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.storage.workspace_store import WorkspaceStoreManager, workspace_hash
from hakimi_memory.vault import Vault

from .conftest import (
    ADMIN_TOKEN,
    OWNER_TOKEN,
    PINNED_SCOPE,
    PINNED_SESSION_TOKEN,
    SESSION_TOKEN,
    WORLD_TOKEN,
    FakeEmbedder,
    FakeLLMProvider,
    auth_header,
)

WS_ALPHA = "github.com/fireopalus/hakimi-memory"
WS_BETA = "local:hakimi-memory:a1b2c3d4e5f6"
WS_CASE_SENSITIVE_A = "gitlab.internal/Team/RepoA"
WS_CASE_SENSITIVE_B = "gitlab.internal/Team/repoa"

WORKSPACE_ALPHA_TOKEN = "test-workspace-alpha-token-123456"
WORKSPACE_ENV_TOKEN = "test-workspace-env-token-123456"


def _ws_headers(token: str, workspace_id: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Hakimi-Workspace": workspace_id,
    }


@pytest.fixture()
def ws_settings(tmp_path: Path, vault_key: str) -> Settings:
    tokens = json.dumps(
        [
            {
                "token": PINNED_SESSION_TOKEN,
                "principal": "pinned_group_88888",
                "zone": "session",
                "allowed_scopes": [PINNED_SCOPE],
            },
            {
                "token": WORKSPACE_ALPHA_TOKEN,
                "principal": "ws_alpha_agent",
                "zone": "workspace",
                "allowed_scopes": ["GitHub.com/FireOpalus/Hakimi-Memory"],
            },
        ]
    )
    return Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_surf_world=WORLD_TOKEN,
        token_surf_session=SESSION_TOKEN,
        token_admin=ADMIN_TOKEN,
        token_workspace=WORKSPACE_ENV_TOKEN,
        workspace_allowed_ids=WS_CASE_SENSITIVE_A,
        memory_tokens_json=tokens,
        background_workers_enabled=False,
        sqlite_durable=False,
    )


@pytest.fixture()
def ws_service(ws_settings: Settings) -> MemoryService:
    embedder = FakeEmbedder()
    router = LLMRouter(
        ws_settings,
        primary=FakeLLMProvider("hermes", model="hermes-agent"),
        fallback=FakeLLMProvider("vertex", model="gemini-4-hydrogen"),
    )
    svc = MemoryService(ws_settings, embedder=embedder, llm_router=router)
    svc.initialize()
    return svc


@pytest.fixture()
def ws_client(ws_settings: Settings, ws_service: MemoryService) -> TestClient:
    app = create_app(ws_settings, service=ws_service)
    with TestClient(app) as c:
        yield c


def test_workspace_rest_end_to_end_lifecycle(ws_client: TestClient) -> None:
    # Case-insensitive GitHub header matches canonical allowed scope
    hdr = _ws_headers(WORKSPACE_ALPHA_TOKEN, "GitHub.COM/FireOpalus/Hakimi-Memory")

    # 1. Record entry + idempotent dedupe + credential redaction
    r1 = ws_client.post(
        "/v1/workspaces/entries",
        headers=hdr,
        json={
            "kind": "decision",
            "harness": "antigravity",
            "summary": "Adopt fixed /v1/workspaces/* REST contract",
            "body": "Secret rotated: ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            "files": ["src/hakimi_memory/api/routes_workspaces.py"],
            "tags": ["v2", "contract"],
            "dedupe_key": "bus:msg_100",
            "now": 1000.0,
        },
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["recorded"] is True
    assert body1["duplicate"] is False
    e1 = body1["entry"]
    assert e1["workspace_id"] == WS_ALPHA
    assert e1["seq"] == 1
    assert e1["vector_kind"] == "semantic"
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234567890" not in e1["body"]

    # Duplicate dedupe_key is idempotent
    r1_dup = ws_client.post(
        "/v1/workspaces/entries",
        headers=hdr,
        json={
            "kind": "decision",
            "harness": "antigravity",
            "summary": "Ignored duplicate",
            "dedupe_key": "bus:msg_100",
            "now": 1005.0,
        },
    )
    assert r1_dup.status_code == 200
    assert r1_dup.json()["recorded"] is False
    assert r1_dup.json()["duplicate"] is True
    assert r1_dup.json()["entry"]["id"] == e1["id"]

    # Record second & third entries
    r2 = ws_client.post(
        "/v1/workspaces/entries",
        headers=hdr,
        json={
            "kind": "handoff",
            "harness": "codex",
            "summary": "Fixed REST routes verified and ready",
            "now": 1010.0,
        },
    )
    assert r2.status_code == 200
    e2 = r2.json()["entry"]
    assert e2["seq"] == 2

    # 2. List entries (newest-first & incremental after_seq polling)
    listed = ws_client.get("/v1/workspaces/entries", headers=hdr)
    assert listed.status_code == 200
    assert listed.json()["cursor"] == 2
    assert [it["seq"] for it in listed.json()["items"]] == [2, 1]

    polled = ws_client.get("/v1/workspaces/entries?after_seq=1&limit=10", headers=hdr)
    assert polled.status_code == 200
    assert [it["seq"] for it in polled.json()["items"]] == [2]

    # 3. Brief
    brief = ws_client.get("/v1/workspaces/brief?limit_decisions=5&limit_recent=5", headers=hdr)
    assert brief.status_code == 200
    bdata = brief.json()
    assert bdata["workspace_id"] == WS_ALPHA
    assert bdata["cursor"] == 2
    assert bdata["stats"]["active_entries"] == 2
    assert [d["id"] for d in bdata["active_decisions"]] == [e1["id"]]
    assert [h["id"] for h in bdata["recent_handoffs"]] == [e2["id"]]

    # 4. Recall
    rec = ws_client.post(
        "/v1/workspaces/recall",
        headers=hdr,
        json={"query": "fixed REST contract", "limit": 5, "now": 1020.0},
    )
    assert rec.status_code == 200
    assert rec.json()["workspace_id"] == WS_ALPHA
    assert rec.json()["items"][0]["id"] == e1["id"]

    # 5. Supersede lifecycle (200, idempotent 200, 409 conflict, 404 missing, 422 bad id)
    sup = ws_client.post(
        f"/v1/workspaces/entries/{e1['id']}/supersede",
        headers=hdr,
        json={"superseded_by": e2["id"], "harness": "codex", "now": 1030.0},
    )
    assert sup.status_code == 200
    assert sup.json()["superseded"] is True
    assert sup.json()["already_superseded"] is False
    assert sup.json()["entry"]["superseded_by"] == e2["id"]

    sup_same = ws_client.post(
        f"/v1/workspaces/entries/{e1['id']}/supersede",
        headers=hdr,
        json={"superseded_by": e2["id"], "now": 1031.0},
    )
    assert sup_same.status_code == 200
    assert sup_same.json()["already_superseded"] is True

    sup_conflict = ws_client.post(
        f"/v1/workspaces/entries/{e1['id']}/supersede",
        headers=hdr,
        json={"superseded_by": "wse_other_target"},
    )
    assert sup_conflict.status_code == 409
    assert sup_conflict.json()["error"]["code"] == "already_superseded"

    sup_missing = ws_client.post(
        "/v1/workspaces/entries/wse_nonexistent/supersede",
        headers=hdr,
        json={"superseded_by": e2["id"]},
    )
    assert sup_missing.status_code == 404

    sup_bad_id = ws_client.post(
        "/v1/workspaces/entries/bad..id/supersede",
        headers=hdr,
        json={"superseded_by": e2["id"]},
    )
    assert sup_bad_id.status_code == 422
    assert sup_bad_id.json()["error"]["code"] == "invalid_entry_id"

    # 6. GET /v1/workspaces/list -> 200 for owner/admin, 403 for workspace token
    assert (
        ws_client.get("/v1/workspaces/list", headers=auth_header(WORKSPACE_ALPHA_TOKEN)).status_code
        == 403
    )

    owner_list = ws_client.get("/v1/workspaces/list", headers=auth_header(OWNER_TOKEN))
    assert owner_list.status_code == 200
    assert [w["workspace_id"] for w in owner_list.json()["workspaces"]] == [WS_ALPHA]

    admin_list = ws_client.get("/v1/workspaces/list", headers=auth_header(ADMIN_TOKEN))
    assert admin_list.status_code == 200
    assert [w["workspace_id"] for w in admin_list.json()["workspaces"]] == [WS_ALPHA]


def test_reverse_privilege_escalation_security_matrix(
    ws_client: TestClient, ws_settings: Settings, ws_service: MemoryService
) -> None:
    # Seed owner data to verify nothing leaks
    ws_client.post(
        "/v1/events",
        headers=auth_header(OWNER_TOKEN),
        json={"user": "主人私密对话", "assistant": "私密回复", "dedupe_key": "ws-sec-1"},
    )

    ws_hdr = auth_header(WORKSPACE_ALPHA_TOKEN)
    forbidden_probes: list[tuple[str, str, dict[str, Any] | None]] = [
        # Zone 2 Owner endpoints
        ("GET", "/v1/events", None),
        ("POST", "/v1/events", {"user": "x", "assistant": "y"}),
        ("POST", "/v1/events/batch", {"events": [{"user": "x", "assistant": "y"}]}),
        ("GET", "/v1/notebook", None),
        ("POST", "/v1/notebook", {"section": "manual_memo", "content": "x"}),
        ("GET", "/v1/notes", None),
        ("POST", "/v1/notes", {"slug": "s", "content": "x"}),
        ("GET", "/v1/episodes", None),
        ("GET", "/v1/facts", None),
        ("POST", "/v1/facts", {"source": "s", "topic": "t", "text": "x"}),
        ("POST", "/v1/recall", {"query": "私密"}),
        ("POST", "/v1/resonance/probe", {"query_text": "私密"}),
        ("GET", "/v1/session-context", None),
        ("GET", "/v1/sync/hot-cache", None),
        # Global /v1/status MUST reject workspace token (no implicit else=owner!)
        ("GET", "/v1/status", None),
        # Zone 0 World endpoints
        ("GET", "/v1/world/ledger", None),
        (
            "POST",
            "/v1/world/ledger",
            {"source_module": "x", "event_type": "todo", "summary": "x"},
        ),
        ("GET", "/v1/world/public-interactions", None),
        ("GET", "/v1/world/pending-shares", None),
        ("GET", "/v1/world/events", None),
        ("POST", "/v1/world/events", {"source": "x", "event_type": "note", "summary": "x"}),
        # Zone 1 Session endpoints
        ("GET", f"/v1/sessions/{PINNED_SCOPE}/stats", None),
        ("POST", f"/v1/sessions/{PINNED_SCOPE}/prefetch", {"user_id": "1", "query": "hi"}),
        (
            "POST",
            f"/v1/sessions/{PINNED_SCOPE}/chronicles",
            {"topic": "t", "text": "x", "category": "event"},
        ),
        # Admin & Backup/Export endpoints
        ("GET", "/v1/admin/stats", None),
        ("GET", "/v1/admin/sessions", None),
        ("POST", "/v1/admin/backfill", {"zone": "owner", "limit": 5}),
        ("POST", "/v1/admin/export", None),
        ("POST", "/v1/admin/backup", None),
        # MCP endpoint
        ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        # Global workspace overview
        ("GET", "/v1/workspaces/list", None),
    ]
    for method, url, payload in forbidden_probes:
        res = ws_client.request(method, url, headers=ws_hdr, json=payload)
        assert res.status_code == 403, f"Leak! workspace token {method} {url} -> {res.status_code}"
        assert res.json()["error"]["code"] == "zone_forbidden", f"Bad code on {method} {url}"

    # Inspector app MUST reject workspace token with 401
    insp_app = create_inspector_app(ws_settings, service=ws_service, manage_service_lifecycle=False)
    with TestClient(insp_app) as ic:
        assert ic.get("/api/overview", headers=ws_hdr).status_code == 401
        assert ic.post("/api/actions/backup", headers=ws_hdr).status_code == 401
        assert ic.post("/api/auth/login", json={"token": WORKSPACE_ALPHA_TOKEN}).status_code == 401

    # Session and World tokens MUST get 403 on ALL /v1/workspaces/* endpoints
    ws_endpoints: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/v1/workspaces/entries", {"kind": "note", "harness": "codex", "summary": "x"}),
        ("GET", "/v1/workspaces/entries", None),
        ("GET", "/v1/workspaces/brief", None),
        ("POST", "/v1/workspaces/recall", {"query": "x"}),
        ("POST", "/v1/workspaces/entries/wse_1/supersede", {"superseded_by": "wse_2"}),
        ("GET", "/v1/workspaces/list", None),
    ]
    for tok in (SESSION_TOKEN, PINNED_SESSION_TOKEN, WORLD_TOKEN):
        for method, url, payload in ws_endpoints:
            res = ws_client.request(method, url, headers=_ws_headers(tok, WS_ALPHA), json=payload)
            assert res.status_code == 403, f"Leak! {tok} {method} {url} -> {res.status_code}"
            assert res.json()["error"]["code"] == "zone_forbidden"

    # Missing, invalid, and query-string tokens -> 401
    for method, url, payload in ws_endpoints:
        assert (
            ws_client.request(
                method, url, headers={"X-Hakimi-Workspace": WS_ALPHA}, json=payload
            ).status_code
            == 401
        )
        assert (
            ws_client.request(
                method,
                url,
                headers=_ws_headers("invalid-bogus-token", WS_ALPHA),
                json=payload,
            ).status_code
            == 401
        )
        sep = "&" if "?" in url else "?"
        assert (
            ws_client.request(
                method,
                f"{url}{sep}token={WORKSPACE_ALPHA_TOKEN}",
                headers={"X-Hakimi-Workspace": WS_ALPHA},
                json=payload,
            ).status_code
            == 401
        )


def test_deny_by_default_token_config_and_wildcard_rejection(
    tmp_path: Path, vault_key: str, ws_client: TestClient
) -> None:
    bad_json_cases = [
        [{"token": "t1", "principal": "p1", "zone": "workspace"}],
        [{"token": "t1", "principal": "p1", "zone": "workspace", "allowed_scopes": []}],
        [{"token": "t1", "principal": "p1", "zone": "workspace", "allowed_scopes": ["*"]}],
        [
            {
                "token": "t1",
                "principal": "p1",
                "zone": "workspace",
                "allowed_scopes": [WS_ALPHA, "*"],
            }
        ],
        [{"token": "t1", "principal": "p1", "zone": "workspace", "allowed_scopes": ["../bad"]}],
        [{"token": "t1", "principal": "p1", "zone": "workspace", "allowed_scopes": [123]}],
    ]
    for bad in bad_json_cases:
        cfg = Settings(
            memory_data_dir=tmp_path / "d1",
            memory_encryption_key=vault_key,
            memory_tokens_json=json.dumps(bad),
            background_workers_enabled=False,
        )
        with pytest.raises(ValueError):
            TokenRegistry.from_settings(cfg)

    # Wildcard '*' in HAKIMI_WORKSPACE_ALLOWED_IDS rejected
    for bad_allowed in ("*", f"{WS_ALPHA},*", f"{WS_ALPHA}, * "):
        cfg_wild = Settings(
            memory_data_dir=tmp_path / "d2",
            memory_encryption_key=vault_key,
            token_workspace="tok-ws-wild",
            workspace_allowed_ids=bad_allowed,
            background_workers_enabled=False,
        )
        with pytest.raises(ValueError):
            TokenRegistry.from_settings(cfg_wild)

    # token_workspace with EMPTY workspace_allowed_ids denies ALL workspaces (deny-by-default)
    cfg_deny_all = Settings(
        memory_data_dir=tmp_path / "d3",
        memory_encryption_key=vault_key,
        token_workspace="tok-ws-empty",
        workspace_allowed_ids="",
        background_workers_enabled=False,
        sqlite_durable=False,
    )
    reg = TokenRegistry.from_settings(cfg_deny_all)
    principal = reg.authenticate("tok-ws-empty")
    assert principal is not None
    assert principal.zone == "workspace"
    assert principal.allowed_scopes == frozenset()
    assert principal.can_access_workspace(WS_ALPHA) is False
    assert principal.can_access_workspace(WS_BETA) is False

    # Case-sensitive non-GitHub host isolation: WORKSPACE_ENV_TOKEN allows RepoA, denies repoa
    ok = ws_client.get(
        "/v1/workspaces/entries",
        headers=_ws_headers(WORKSPACE_ENV_TOKEN, WS_CASE_SENSITIVE_A),
    )
    assert ok.status_code == 200
    denied = ws_client.get(
        "/v1/workspaces/entries",
        headers=_ws_headers(WORKSPACE_ENV_TOKEN, WS_CASE_SENSITIVE_B),
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "workspace_forbidden"


def test_unauthorized_workspace_denied_before_db_or_embedder(
    ws_client: TestClient, ws_service: MemoryService
) -> None:
    hdr_unauth = _ws_headers(WORKSPACE_ALPHA_TOKEN, WS_BETA)
    unauth_db = ws_service.workspaces.workspaces_dir / f"{workspace_hash(WS_BETA)}.sqlite3"
    assert not unauth_db.exists()
    calls_before = len(ws_service.embedder.calls)  # type: ignore[attr-defined]

    probes: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/v1/workspaces/entries", {"kind": "note", "harness": "codex", "summary": "hi"}),
        ("GET", "/v1/workspaces/entries", None),
        ("GET", "/v1/workspaces/brief", None),
        ("POST", "/v1/workspaces/recall", {"query": "hi"}),
        ("POST", "/v1/workspaces/entries/wse_1/supersede", {"superseded_by": "wse_2"}),
    ]
    for method, url, payload in probes:
        res = ws_client.request(method, url, headers=hdr_unauth, json=payload)
        assert res.status_code == 403, f"Expected 403 on {method} {url}, got {res.status_code}"
        assert res.json()["error"]["code"] == "workspace_forbidden"

    assert not unauth_db.exists(), "403 unauthorized workspace MUST NOT create any DB file!"
    assert len(ws_service.embedder.calls) == calls_before  # type: ignore[attr-defined]


def test_header_missing_duplicate_query_and_body_conflicts(ws_client: TestClient) -> None:
    # 1. Missing X-Hakimi-Workspace header -> 422 invalid_workspace_id
    r_missing = ws_client.get("/v1/workspaces/entries", headers=auth_header(WORKSPACE_ALPHA_TOKEN))
    assert r_missing.status_code == 422
    assert r_missing.json()["error"]["code"] == "invalid_workspace_id"

    # 2. Duplicate X-Hakimi-Workspace headers (both multi-header list and comma-joined) -> 422
    r_dup_multi = ws_client.get(
        "/v1/workspaces/entries",
        headers=[
            ("Authorization", f"Bearer {WORKSPACE_ALPHA_TOKEN}"),
            ("X-Hakimi-Workspace", WS_ALPHA),
            ("X-Hakimi-Workspace", WS_BETA),
        ],
    )
    assert r_dup_multi.status_code == 422
    assert r_dup_multi.json()["error"]["code"] == "invalid_workspace_id"

    r_dup_comma = ws_client.get(
        "/v1/workspaces/entries",
        headers=_ws_headers(WORKSPACE_ALPHA_TOKEN, f"{WS_ALPHA}, {WS_BETA}"),
    )
    assert r_dup_comma.status_code == 422
    assert r_dup_comma.json()["error"]["code"] == "invalid_workspace_id"

    # 3. Traversal / malformed header -> 422 invalid_workspace_id
    r_bad_ws = ws_client.get(
        "/v1/workspaces/entries",
        headers=_ws_headers(WORKSPACE_ALPHA_TOKEN, "../etc/passwd"),
    )
    assert r_bad_ws.status_code == 422
    assert r_bad_ws.json()["error"]["code"] == "invalid_workspace_id"

    # 4. Conflicting query params workspace_id / workspace -> 422 workspace_conflict
    hdr = _ws_headers(WORKSPACE_ALPHA_TOKEN, WS_ALPHA)
    for qs in (f"workspace_id={WS_ALPHA}", f"workspace={WS_BETA}"):
        res = ws_client.get(f"/v1/workspaces/entries?{qs}", headers=hdr)
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "workspace_conflict"

    # 5. Conflicting workspace_id / workspace in JSON body -> 422 validation_error (extra="forbid")
    r_body_entry = ws_client.post(
        "/v1/workspaces/entries",
        headers=hdr,
        json={
            "workspace_id": WS_BETA,
            "kind": "note",
            "harness": "codex",
            "summary": "Conflict",
        },
    )
    assert r_body_entry.status_code == 422
    assert r_body_entry.json()["error"]["code"] == "validation_error"

    r_body_recall = ws_client.post(
        "/v1/workspaces/recall",
        headers=hdr,
        json={"workspace": WS_BETA, "query": "test"},
    )
    assert r_body_recall.status_code == 422

    r_body_sup = ws_client.post(
        "/v1/workspaces/entries/wse_1/supersede",
        headers=hdr,
        json={"workspace_id": WS_BETA, "superseded_by": "wse_2"},
    )
    assert r_body_sup.status_code == 422

    # 6. Non-finite floats (NaN/Infinity) in now or meta return clean 422 (never HTTP 500)
    raw_hdrs = {**hdr, "Content-Type": "application/json"}
    for raw_body in (
        b'{"kind":"note","harness":"codex","summary":"x","now":NaN}',
        b'{"kind":"note","harness":"codex","summary":"x","now":Infinity}',
        b'{"kind":"note","harness":"codex","summary":"x","meta":{"bad":NaN}}',
    ):
        r_nan = ws_client.post("/v1/workspaces/entries", headers=raw_hdrs, content=raw_body)
        assert r_nan.status_code == 422
        assert r_nan.json()["error"]["code"] == "validation_error"

    r_nan_recall = ws_client.post(
        "/v1/workspaces/recall",
        headers=raw_hdrs,
        content=b'{"query":"x","now":NaN}',
    )
    assert r_nan_recall.status_code == 422

    r_nan_sup = ws_client.post(
        "/v1/workspaces/entries/wse_1/supersede",
        headers=raw_hdrs,
        content=b'{"superseded_by":"wse_2","now":-Infinity}',
    )
    assert r_nan_sup.status_code == 422


def test_zero_owner_db_owner_cache_or_owner_llm_access(
    ws_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zone V2 endpoints MUST NEVER open owner.sqlite3, touch owner cache, or call Owner LLM."""

    class _FakeResp:
        def __init__(self, n: int) -> None:
            self.embeddings = [
                type("E", (), {"values": [0.25] * ws_settings.embedding_dim})() for _ in range(n)
            ]

    seen_embed_inputs: list[tuple[str, bool]] = []

    class _FakeModels:
        async def embed_content(self, *, model: str, contents: list[object], config: object):
            return _FakeResp(len(contents))

    fake_vertex = type("C", (), {"aio": type("A", (), {"models": _FakeModels()})()})()
    vault = Vault(ws_settings.effective_encryption_key)
    owner = OwnerStore(ws_settings, vault)
    owner.initialize()
    real_embedder = EmbeddingService(ws_settings, owner, vertex_client=fake_vertex)

    orig_embed_one = real_embedder.embed_one

    async def _spy_embed_one(
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> bytes | None:
        assert use_owner_cache is False, "Zone V2 MUST pass use_owner_cache=False!"
        seen_embed_inputs.append((text, use_owner_cache))
        return await orig_embed_one(text, task_type=task_type, use_owner_cache=use_owner_cache)

    monkeypatch.setattr(real_embedder, "embed_one", _spy_embed_one)

    router = LLMRouter(
        ws_settings,
        primary=FakeLLMProvider("hermes"),
        fallback=FakeLLMProvider("vertex"),
    )

    async def _forbid_llm(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ISOLATION VIOLATION: Zone V2 invoked Owner LLM router!")

    monkeypatch.setattr(router, "generate_json", _forbid_llm)

    svc = MemoryService(ws_settings, vault=vault, embedder=real_embedder, llm_router=router)
    svc.owner = owner
    svc.embedder.owner = owner
    svc.initialize()

    # Poison owner._connect so ANY touch to owner.sqlite3 raises immediately
    def _forbid_owner_connect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("PHYSICAL ISOLATION VIOLATION: Zone V2 touched owner.sqlite3!")

    monkeypatch.setattr(owner, "_connect", _forbid_owner_connect)

    app = create_app(ws_settings, service=svc)
    hdr = _ws_headers(WORKSPACE_ALPHA_TOKEN, WS_ALPHA)
    raw_secret = "sk-proj-ULTRASECRET9876543210abcdef"
    with TestClient(app) as c:
        r_post = c.post(
            "/v1/workspaces/entries",
            headers=hdr,
            json={
                "kind": "architecture",
                "harness": "antigravity",
                "summary": f"Isolation check {raw_secret}",
                "body": "Strictly isolated from owner store",
            },
        )
        assert r_post.status_code == 200
        entry_id = r_post.json()["entry"]["id"]

        assert c.get("/v1/workspaces/entries", headers=hdr).status_code == 200
        assert c.get("/v1/workspaces/brief", headers=hdr).status_code == 200
        assert (
            c.post(
                "/v1/workspaces/recall",
                headers=hdr,
                json={"query": f"Isolation {raw_secret}"},
            ).status_code
            == 200
        )
        assert (
            c.post(
                f"/v1/workspaces/entries/{entry_id}/supersede",
                headers=hdr,
                json={"superseded_by": "wse_next"},
            ).status_code
            == 200
        )

    assert len(seen_embed_inputs) == 2
    assert all(flag is False for _, flag in seen_embed_inputs)
    # Raw secrets MUST be redacted BEFORE reaching the embedder
    assert all(raw_secret not in text for text, _ in seen_embed_inputs)


@pytest.mark.asyncio
async def test_encrypted_backup_and_restore_v2_and_legacy_pre_v2(
    ws_settings: Settings, ws_service: MemoryService, ws_client: TestClient, tmp_path: Path
) -> None:
    # Seed Owner, World, Session, and two V2 Workspaces
    ws_service.owner.add_notebook_entry(
        section="pinned_contract", title="Contract", content="Owner content"
    )
    ws_service.sessions.record_chronicle(
        PINNED_SCOPE, topic="t1", text="Session chronicle", category="event"
    )
    ws_service.workspaces.record_entry(
        WS_ALPHA,
        kind="decision",
        harness="antigravity",
        summary="Alpha backup sentinel UNIQUE_WS_BACKUP_MARKER_1",
        now=500.0,
    )
    ws_service.workspaces.record_entry(
        WS_BETA,
        kind="handoff",
        harness="codex",
        summary="Beta backup sentinel UNIQUE_WS_BACKUP_MARKER_2",
        now=501.0,
    )

    # 1. Global backup endpoint MUST remain strictly admin-only (403 for workspace token)
    assert (
        ws_client.post("/v1/admin/backup", headers=auth_header(WORKSPACE_ALPHA_TOKEN)).status_code
        == 403
    )

    # 2. V2 backup includes workspaces/*.sqlite3, encrypted at rest
    backup_dir = tmp_path / "v2_backups"
    bak = await ws_service.exporter.run_encrypted_backup(local_dir=backup_dir)
    assert bak["verified"] is True
    assert bak["databases_backed_up"] == 5  # owner + world + 1 session + 2 workspaces

    backup_path = Path(bak["backup_file"])
    raw_bak = await asyncio.to_thread(backup_path.read_bytes)
    assert b"SQLite format 3" not in raw_bak
    assert b"UNIQUE_WS_BACKUP_MARKER_1" not in raw_bak
    assert b"UNIQUE_WS_BACKUP_MARKER_2" not in raw_bak

    # 3. Restore V2 backup into a fresh target_data_dir and verify permissions & readability
    restore_dir = tmp_path / "restored_v2_data"
    restored = MemoryExporter.restore_encrypted_backup(backup_path, ws_service.vault, restore_dir)
    assert restored["restored"] is True
    assert len(restored["workspaces_restored"]) == 2
    assert (restore_dir / "owner.sqlite3").is_file()
    assert (restore_dir / "world.sqlite3").is_file()
    assert stat.S_IMODE((restore_dir / "workspaces").stat().st_mode) == 0o700
    alpha_restored_db = restore_dir / "workspaces" / f"{workspace_hash(WS_ALPHA)}.sqlite3"
    assert stat.S_IMODE(alpha_restored_db.stat().st_mode) == 0o600

    restored_cfg = Settings(
        memory_data_dir=restore_dir,
        memory_encryption_key=ws_settings.effective_encryption_key,
        sqlite_durable=False,
    )
    restored_mgr = WorkspaceStoreManager(restored_cfg, ws_service.vault)
    entries_a = restored_mgr.list_entries(WS_ALPHA)
    entries_b = restored_mgr.list_entries(WS_BETA)
    assert entries_a["items"][0]["summary"] == "Alpha backup sentinel UNIQUE_WS_BACKUP_MARKER_1"
    assert entries_b["items"][0]["summary"] == "Beta backup sentinel UNIQUE_WS_BACKUP_MARKER_2"

    # overwrite=False refuses clobbering existing DBs; overwrite=True succeeds
    with pytest.raises(FileExistsError):
        MemoryExporter.restore_encrypted_backup(
            backup_path, ws_service.vault, restore_dir, overwrite=False
        )
    overwritten = MemoryExporter.restore_encrypted_backup(
        backup_path, ws_service.vault, restore_dir, overwrite=True
    )
    assert overwritten["restored"] is True

    # Symlink & legacy Antigravity_Memory restore targets are refused
    sym_target = tmp_path / "sym_restore"
    sym_target.symlink_to(restore_dir)
    with pytest.raises(ValueError, match="symlink_forbidden"):
        MemoryExporter.restore_encrypted_backup(backup_path, ws_service.vault, sym_target)
    with pytest.raises(PermissionError, match="legacy_antigravity_memory_frozen"):
        MemoryExporter.restore_encrypted_backup(
            backup_path, ws_service.vault, tmp_path / "Antigravity_Memory" / "restore"
        )

    # 4. Legacy pre-V2 backup (WITHOUT any workspaces/ directory) restores cleanly with zero errors
    legacy_data_dir = tmp_path / "legacy_pre_v2_src"
    legacy_cfg = Settings(
        memory_data_dir=legacy_data_dir,
        memory_encryption_key=ws_settings.effective_encryption_key,
        sqlite_durable=False,
    )
    legacy_owner = OwnerStore(legacy_cfg, ws_service.vault)
    legacy_owner.initialize()
    legacy_owner.add_notebook_entry(
        section="manual_memo", title="Pre-V2", content="Pre-V2 owner note"
    )
    from hakimi_memory.storage.world_store import WorldStore

    legacy_world = WorldStore(legacy_cfg, ws_service.vault)
    legacy_world.initialize()
    assert not legacy_cfg.workspaces_dir.exists()

    legacy_exporter = MemoryExporter(legacy_cfg, ws_service.vault, legacy_owner, legacy_world)
    legacy_bak = await legacy_exporter.run_encrypted_backup(local_dir=tmp_path / "legacy_bak_out")
    assert legacy_bak["verified"] is True
    assert legacy_bak["databases_backed_up"] == 2

    legacy_restore_dir = tmp_path / "legacy_restored"
    legacy_restored = MemoryExporter.restore_encrypted_backup(
        Path(legacy_bak["backup_file"]), ws_service.vault, legacy_restore_dir
    )
    assert legacy_restored["restored"] is True
    assert legacy_restored["workspaces_restored"] == []
    assert sorted(legacy_restored["databases"]) == ["owner.sqlite3", "world.sqlite3"]
    assert (legacy_restore_dir / "owner.sqlite3").is_file()
    assert (legacy_restore_dir / "world.sqlite3").is_file()
    assert not (legacy_restore_dir / "workspaces").exists()
