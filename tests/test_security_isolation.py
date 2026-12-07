"""Security, physical zone isolation, Vault encryption-at-rest, and taint sanitizer tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService
from hakimi_memory.vault import Vault, cosine_similarity_blobs, pack_semantic_vector

from .conftest import (
    ADMIN_TOKEN,
    OTHER_SCOPE,
    OWNER_TOKEN,
    PINNED_SCOPE,
    PINNED_SESSION_TOKEN,
    SESSION_TOKEN,
    WORLD_TOKEN,
    auth_header,
)


def test_healthz_unauthenticated_and_minimal(client: TestClient) -> None:
    resp = client.get("/v1/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["service"] == "hakimi-memory"
    assert "owner" not in body
    assert "events_total" not in body


def test_docs_disabled_by_default(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_query_string_token_rejected(client: TestClient) -> None:
    resp = client.get(f"/v1/auth/whoami?token={OWNER_TOKEN}")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_token"


def test_zone1_and_zone0_penetration_against_zone2(client: TestClient) -> None:
    # Seed sensitive Zone 2 data with owner token
    r = client.post(
        "/v1/events",
        headers=auth_header(OWNER_TOKEN),
        json={
            "dedupe_key": "pen-test-secret-1",
            "user": "这是主人绝密心事",
            "assistant": "本喵替你牢牢锁进 Zone 2 喵",
            "tag": "private",
        },
    )
    assert r.status_code == 200
    ev_id = r.json()["id"]

    # Every Zone 2 and MCP endpoint MUST return 403 for session & world tokens
    zone2_probes = [
        ("GET", "/v1/events", None),
        ("GET", f"/v1/events/{ev_id}", None),
        ("POST", "/v1/events", {"user": "x", "assistant": "y"}),
        ("POST", "/v1/events/batch", {"events": [{"user": "x", "assistant": "y"}]}),
        ("GET", "/v1/notebook", None),
        ("POST", "/v1/notebook", {"section": "manual_memo", "content": "x"}),
        ("GET", "/v1/notes", None),
        ("GET", "/v1/episodes", None),
        ("GET", "/v1/facts", None),
        ("POST", "/v1/facts", {"source": "s", "topic": "t", "text": "x"}),
        ("POST", "/v1/recall", {"query": "绝密心事"}),
        ("POST", "/v1/resonance/probe", {"query_text": "绝密心事"}),
        ("GET", "/v1/session-context", None),
        ("GET", "/v1/sync/hot-cache", None),
        ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        ("GET", "/v1/admin/stats", None),
    ]
    for tok in (SESSION_TOKEN, PINNED_SESSION_TOKEN, WORLD_TOKEN):
        for method, url, payload in zone2_probes:
            res = client.request(method, url, headers=auth_header(tok), json=payload)
            assert res.status_code == 403, f"Leak! {tok} {method} {url} -> {res.status_code}"
            assert res.json()["error"]["code"] == "zone_forbidden"

    # Zone 0 world token MUST be blocked from owner_private ledger & is_owner=true shares/engagement
    world_owner_probes = [
        (
            "POST",
            "/v1/world/ledger",
            {
                "source_module": "qq",
                "event_type": "todo",
                "summary": "secret",
                "visibility": "owner_private",
            },
        ),
        ("GET", "/v1/world/ledger?include_owner_private=true", None),
        (
            "POST",
            "/v1/world/ledger/any/consume",
            {"consumer": "qq", "allow_owner_private": True},
        ),
        (
            "POST",
            "/v1/world/pending-shares",
            {
                "target_scope": "owner:qq:1",
                "is_owner": True,
                "expires_at": 9999999999.0,
            },
        ),
        ("GET", "/v1/world/pending-shares?is_owner=true", None),
        (
            "PATCH",
            "/v1/world/pending-shares/sh_1",
            {"status": "delivered", "is_owner": True},
        ),
        ("GET", "/v1/world/engagement/owner:qq:1?is_owner=true", None),
        (
            "POST",
            "/v1/world/engagement/owner:qq:1",
            {"action": "shared", "is_owner": True},
        ),
    ]
    for method, url, payload in world_owner_probes:
        res = client.request(method, url, headers=auth_header(WORLD_TOKEN), json=payload)
        assert res.status_code == 403, (
            f"World leaked owner_private: {method} {url} -> {res.status_code}"
        )
        assert res.json()["error"]["code"] == "owner_private_forbidden"


def test_status_hides_owner_metrics_from_world_and_session(client: TestClient) -> None:
    r_sess = client.get("/v1/status", headers=auth_header(SESSION_TOKEN))
    assert r_sess.status_code == 200
    assert set(r_sess.json().keys()) == {"status", "principal", "zone", "server_time_utc"}

    r_world = client.get("/v1/status", headers=auth_header(WORLD_TOKEN))
    assert r_world.status_code == 200
    body = r_world.json()
    assert "world" in body
    assert "owner" not in body
    assert "client_activity" not in body
    assert "pipeline" not in body

    r_owner = client.get("/v1/status", headers=auth_header(OWNER_TOKEN))
    assert r_owner.status_code == 200
    assert "owner" in r_owner.json()
    assert "client_activity" in r_owner.json()


def test_session_scope_pinning_and_header_guard(client: TestClient) -> None:
    # Pinned token can access PINNED_SCOPE
    ok = client.get(f"/v1/sessions/{PINNED_SCOPE}/stats", headers=auth_header(PINNED_SESSION_TOKEN))
    assert ok.status_code == 200

    # Pinned token blocked on OTHER_SCOPE
    denied = client.get(
        f"/v1/sessions/{OTHER_SCOPE}/stats", headers=auth_header(PINNED_SESSION_TOKEN)
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "scope_mismatch"

    # Mismatched X-Hakimi-Session-Scope header rejected
    hdr = {**auth_header(SESSION_TOKEN), "X-Hakimi-Session-Scope": OTHER_SCOPE}
    mismatch = client.get(f"/v1/sessions/{PINNED_SCOPE}/stats", headers=hdr)
    assert mismatch.status_code == 403
    assert mismatch.json()["error"]["code"] == "scope_mismatch"

    # Malformed / traversal scope rejected
    bad = client.get("/v1/sessions/bad..scope/stats", headers=auth_header(SESSION_TOKEN))
    assert bad.status_code == 422


def test_vault_encryption_at_rest_and_surf_wire_compat(
    client: TestClient, service: MemoryService, vault_key: str
) -> None:
    secret_marker = "呼噜呼噜顺顺毛_ANCHOR_TEXT_98765"
    client.post(
        "/v1/events",
        headers=auth_header(OWNER_TOKEN),
        json={"user": secret_marker, "assistant": "收到喵", "dedupe_key": "enc-check-1"},
    )
    client.post(
        "/v1/notebook",
        headers=auth_header(OWNER_TOKEN),
        json={"section": "pinned_contract", "content": secret_marker},
    )
    client.post(
        f"/v1/sessions/{PINNED_SCOPE}/chronicles",
        headers=auth_header(SESSION_TOKEN),
        json={"topic": "梗", "text": secret_marker, "category": "slang"},
    )

    # Assert ZERO plaintext on disk across owner.sqlite3 and session DB
    assert secret_marker.encode("utf-8") not in service.owner.db_path.read_bytes()
    _, _, sess_path = service.sessions.db_path(PINNED_SCOPE)
    assert secret_marker.encode("utf-8") not in sess_path.read_bytes()

    # Verify 100% wire compatibility with hakimi-surf's Vault.seal/open/digest
    vault = Vault(vault_key)
    sealed = vault.seal("owner-memory:e:om_1", {"topic": "t", "text": "hello"})
    plain = json.loads(Fernet(vault_key.encode("ascii")).decrypt(sealed))
    assert plain == {"context": "owner-memory:e:om_1", "data": {"topic": "t", "text": "hello"}}

    idx_key = hmac.digest(base64.urlsafe_b64decode(vault_key), b"hakimi-index-v1", "sha256")
    raw = json.dumps(
        ["owner-memory-topic", "abc"], ensure_ascii=True, separators=(",", ":")
    ).encode()
    assert (
        vault.digest("owner-memory-topic", "abc")
        == hmac.new(idx_key, raw, hashlib.sha256).hexdigest()
    )

    # Verify E1 float16 vector cosine similarity
    v1 = pack_semantic_vector([1.0, 0.0, 0.0, 0.0])
    v2 = pack_semantic_vector([0.8, 0.6, 0.0, 0.0])
    sim = cosine_similarity_blobs(v1, v2)
    assert sim is not None and abs(sim - 0.8) < 0.01


def test_zone0_taint_firewall_rejects_secrets(client: TestClient) -> None:
    res = client.post(
        "/v1/world/events",
        headers=auth_header(OWNER_TOKEN),
        json={
            "source": "openclaw",
            "event_type": "note",
            "topic": "leak",
            "summary": "Here is api_key: sk-1234567890abcdefghijklmnop",
        },
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "secret_detected"


def test_admin_only_endpoints(client: TestClient) -> None:
    assert client.get("/v1/admin/stats", headers=auth_header(OWNER_TOKEN)).status_code == 403
    ok = client.get("/v1/admin/stats", headers=auth_header(ADMIN_TOKEN))
    assert ok.status_code == 200
    assert "owner" in ok.json()
    assert "world" in ok.json()
    assert "sessions" in ok.json()


def test_zone1_never_opens_owner_sqlite_even_with_real_embedder(
    settings, tmp_path, monkeypatch
) -> None:
    """Audit #24-1: Zone 1 operations MUST NEVER touch Zone 2 owner.sqlite3 embedding_cache."""
    from hakimi_memory.app import MemoryService, create_app
    from hakimi_memory.pipeline.embedder import EmbeddingService
    from hakimi_memory.pipeline.llm_router import LLMRouter
    from hakimi_memory.storage.owner_store import OwnerStore
    from hakimi_memory.vault import Vault

    from .conftest import FakeLLMProvider

    class _FakeResp:
        def __init__(self, n: int) -> None:
            self.embeddings = [
                type("E", (), {"values": [0.25] * settings.embedding_dim})() for _ in range(n)
            ]

    class _FakeModels:
        async def embed_content(self, *, model: str, contents: list[str], config: object):
            return _FakeResp(len(contents))

    fake_vertex = type("C", (), {"aio": type("A", (), {"models": _FakeModels()})()})()
    vault = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, vault)
    owner.initialize()
    real_embedder = EmbeddingService(settings, owner, vertex_client=fake_vertex)
    router = LLMRouter(
        settings,
        primary=FakeLLMProvider("openclaw"),
        fallback=FakeLLMProvider(
            "vertex",
            responses=[
                '{"profiles": [], "chronicles": [{"topic":"t","category":"slang",'
                '"text":"群梗","tags":["g"],"evidence_seqs":[1]}]}'
            ],
        ),
    )
    svc = MemoryService(settings, vault=vault, embedder=real_embedder, llm_router=router)
    svc.owner = owner
    svc.embedder.owner = owner

    # Poison owner._connect so ANY touch to owner.sqlite3 raises immediately!
    def _forbid_owner_connect(*_args, **_kwargs):
        raise AssertionError("PHYSICAL ISOLATION VIOLATION: Zone 1 touched owner.sqlite3!")

    monkeypatch.setattr(owner, "_connect", _forbid_owner_connect)

    app = create_app(settings, service=svc)
    with TestClient(app) as c:
        hdr = auth_header(SESSION_TOKEN)
        assert (
            c.post(
                f"/v1/sessions/{PINNED_SCOPE}/chronicles",
                headers=hdr,
                json={"topic": "群聊梗", "text": "笑死", "category": "slang"},
            ).status_code
            == 200
        )
        assert (
            c.post(
                f"/v1/sessions/{PINNED_SCOPE}/prefetch",
                headers=hdr,
                json={"user_id": "123", "query": "笑死", "recall": True},
            ).status_code
            == 200
        )
        assert (
            c.post(
                f"/v1/sessions/{PINNED_SCOPE}/probe-resonance",
                headers=hdr,
                json={"query_text": "笑死", "limit": 2},
            ).status_code
            == 200
        )
        assert (
            c.post(
                f"/v1/sessions/{PINNED_SCOPE}/slices",
                headers=hdr,
                json={
                    "epoch": 0,
                    "first_seq": 1,
                    "last_seq": 1,
                    "kind": "fold",
                    "messages": [{"seq": 1, "role": "user", "user_id": "123", "text": "群梗"}],
                },
            ).status_code
            == 200
        )
        assert (
            c.post(
                f"/v1/sessions/{PINNED_SCOPE}/compress", headers=hdr, json={"force": True}
            ).status_code
            == 200
        )


def test_owner_token_forbidden_on_zone0_group_shares_and_engagement(client: TestClient) -> None:
    """Audit #24-2: is_owner=False group shares & engagement require world|admin (never owner)."""
    hdr = auth_header(OWNER_TOKEN)
    probes = [
        (
            "POST",
            "/v1/world/pending-shares",
            {"target_scope": PINNED_SCOPE, "is_owner": False, "expires_at": 9999999999.0},
        ),
        ("GET", "/v1/world/pending-shares?is_owner=false", None),
        ("PATCH", "/v1/world/pending-shares/sh_x", {"status": "delivered", "is_owner": False}),
        ("GET", f"/v1/world/engagement/{PINNED_SCOPE}?is_owner=false", None),
        ("POST", f"/v1/world/engagement/{PINNED_SCOPE}", {"action": "shared", "is_owner": False}),
    ]
    for method, url, body in probes:
        res = client.request(method, url, headers=hdr, json=body)
        assert res.status_code == 403, (
            f"Expected 403 for owner on {method} {url}, got {res.status_code}"
        )
        assert res.json()["error"]["code"] == "zone_forbidden"

    # Also verify world group share rejects secrets in topic_key / source_event_id (#24-4)
    bad = client.post(
        "/v1/world/pending-shares",
        headers=auth_header(WORLD_TOKEN),
        json={
            "target_scope": PINNED_SCOPE,
            "is_owner": False,
            "topic_key": "api_key: sk-1234567890abcdefghijklmnop",
            "expires_at": 9999999999.0,
        },
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "secret_detected"
