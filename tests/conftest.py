"""Shared pytest fixtures for hakimi-memory (fast, lightweight, isolated temp dirs)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hakimi_memory.app import MemoryService, create_app
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.llm_router import LLMProviderError, LLMResponse, LLMRouter
from hakimi_memory.vault import Vault, pack_semantic_vector

OWNER_TOKEN = "test-owner-token-abcdef123456"
WORLD_TOKEN = "test-world-token-abcdef123456"
SESSION_TOKEN = "test-session-token-abcdef123456"
PINNED_SESSION_TOKEN = "test-pinned-session-token-123456"
ADMIN_TOKEN = "test-admin-token-abcdef123456"

PINNED_SCOPE = "home:onebot:10001:group:88888"
OTHER_SCOPE = "home:onebot:10001:group:99999"


class FakeEmbedder:
    """Deterministic local E1 float16 semantic embedder for unit tests (zero network calls)."""

    def __init__(self, dim: int = 32) -> None:
        self.dim = dim
        self.calls: list[str] = []

    def _vec(self, text: str) -> bytes:
        vals = [0.0] * self.dim
        for tok in str(text).lower().split():
            h = hashlib.blake2s(tok.encode("utf-8"), digest_size=4).digest()
            vals[h[0] % self.dim] += 1.0 if (h[1] & 1) else -1.0
        if not any(vals):
            vals[0] = 1.0
        return pack_semantic_vector(vals)

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> bytes:
        self.calls.append(text)
        return self._vec(text)

    async def embed_texts(
        self,
        texts: list[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> list[bytes]:
        return [
            await self.embed_one(t, task_type=task_type, use_owner_cache=use_owner_cache)
            for t in texts
        ]

    async def close(self) -> None:
        return None


class FakeLLMProvider:
    def __init__(
        self,
        name: str,
        *,
        responses: list[str] | None = None,
        fail_code: str | None = None,
        model: str = "fake-model",
    ) -> None:
        self.name = name
        self.model = model
        self.responses = list(responses or [])
        self.fail_code = fail_code
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
        job_id: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.2,
    ) -> LLMResponse:
        self.calls.append({"job_id": job_id, "user_prompt": user_prompt})
        if self.fail_code:
            raise LLMProviderError(self.fail_code)
        text = self.responses.pop(0) if self.responses else "{}"
        return LLMResponse(
            text=text,
            provider=self.name,
            model=self.model,
            used_fallback=(self.name == "vertex"),
        )


@pytest.fixture()
def vault_key() -> str:
    return Vault.generate_key()


@pytest.fixture()
def settings(tmp_path: Path, vault_key: str) -> Settings:
    import json

    pinned = json.dumps(
        [
            {
                "token": PINNED_SESSION_TOKEN,
                "principal": "pinned_group_88888",
                "zone": "session",
                "allowed_scopes": [PINNED_SCOPE],
            }
        ]
    )
    return Settings(
        memory_data_dir=tmp_path / "data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        token_surf_world=WORLD_TOKEN,
        token_surf_session=SESSION_TOKEN,
        token_admin=ADMIN_TOKEN,
        memory_tokens_json=pinned,
        background_workers_enabled=False,
        sqlite_durable=False,
        archive_threshold=4,
        archive_batch_size=2,
    )


@pytest.fixture()
def service(settings: Settings) -> MemoryService:
    embedder = FakeEmbedder()
    primary = FakeLLMProvider("openclaw", model="openclaw/main")
    fallback = FakeLLMProvider("vertex", model="gemini-4-hydrogen")
    router = LLMRouter(settings, primary=primary, fallback=fallback)
    svc = MemoryService(settings, embedder=embedder, llm_router=router)
    svc.initialize()
    return svc


@pytest.fixture()
def client(settings: Settings, service: MemoryService) -> TestClient:
    app = create_app(settings, service=service)
    with TestClient(app) as c:
        yield c


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
