"""Deterministic unit tests for VertexGeminiProvider bounded async retry resilience."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest
from google.auth import exceptions as auth_exceptions
from google.genai import errors as genai_errors

from hakimi_memory.config import Settings
from hakimi_memory.pipeline import llm_router
from hakimi_memory.pipeline.llm_router import (
    VERTEX_RETRY_MAX_ATTEMPTS,
    LLMProviderError,
    LLMRouter,
    VertexGeminiProvider,
)


class _StubResp:
    def __init__(self, text: str) -> None:
        self.text = text


def _make_fake_client(outcomes: list[Any]) -> tuple[Any, list[dict[str, Any]]]:
    """Build a fake google-genai client returning/raising outcomes in sequence."""
    calls: list[dict[str, Any]] = []
    queue = list(outcomes)

    class _FakeModels:
        async def generate_content(self, *, model: str, contents: str, config: Any) -> _StubResp:
            calls.append({"model": model, "contents": contents, "config": config})
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return _StubResp(str(item))

    client = type("FakeGenAIClient", (), {"aio": type("Aio", (), {"models": _FakeModels()})()})()
    return client, calls


def _patch_sleep_and_jitter(
    monkeypatch: pytest.MonkeyPatch, jitter_value: float = 0.25
) -> list[float]:
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(llm_router.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(llm_router.random, "uniform", lambda a, b: min(b, max(a, jitter_value)))
    return sleeps


@pytest.mark.asyncio
async def test_vertex_transient_504_succeeds_on_retry_and_logs_safely(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleeps = _patch_sleep_and_jitter(monkeypatch, jitter_value=0.2)
    secret_marker = "sk-super-secret-leak-check-99999"
    err_504 = genai_errors.ServerError(
        504,
        {
            "message": f"504 Gateway Timeout secret={secret_marker}",
            "status": "Gateway Timeout",
        },
    )
    fake_client, calls = _make_fake_client([err_504, '{"ok": true}'])
    provider = VertexGeminiProvider(settings, client=fake_client)

    with caplog.at_level(logging.WARNING, logger="hakimi_memory.llm_router"):
        resp = await provider.generate_json(
            system_prompt="sys",
            user_prompt=f"usr {secret_marker}",
            job_id="slice-504",
        )

    assert resp.text == '{"ok": true}'
    assert resp.provider == "vertex"
    assert resp.used_fallback is True
    assert len(calls) == 2
    assert sleeps == [pytest.approx(1.2)]

    retry_logs = [
        r.getMessage() for r in caplog.records if "event=vertex_call_retry" in r.getMessage()
    ]
    assert len(retry_logs) == 1
    assert "attempt=1" in retry_logs[0]
    assert f"max_attempts={VERTEX_RETRY_MAX_ATTEMPTS}" in retry_logs[0]
    assert "exc=ServerError" in retry_logs[0]
    assert "status=504" in retry_logs[0]
    for record in caplog.records:
        assert secret_marker not in record.getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_exc_name", "expected_status"),
    [
        (
            lambda: genai_errors.ClientError(
                429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}
            ),
            "ClientError",
            "429",
        ),
        (
            lambda: genai_errors.ServerError(
                503, {"error": {"code": 503, "status": "UNAVAILABLE"}}
            ),
            "ServerError",
            "503",
        ),
        (
            lambda: genai_errors.ServerError(
                504, {"message": "Gateway Timeout", "status": "Gateway Timeout"}
            ),
            "ServerError",
            "504",
        ),
        (
            lambda: httpx.ReadTimeout("read timed out"),
            "ReadTimeout",
            "none",
        ),
    ],
)
async def test_vertex_transient_errors_retry_to_limit_and_raise_vertex_call_failed(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc_factory: Any,
    expected_exc_name: str,
    expected_status: str,
) -> None:
    sleeps = _patch_sleep_and_jitter(monkeypatch, jitter_value=0.15)
    errors = [exc_factory() for _ in range(VERTEX_RETRY_MAX_ATTEMPTS)]
    fake_client, calls = _make_fake_client(errors)
    provider = VertexGeminiProvider(settings, client=fake_client)

    with (
        caplog.at_level(logging.WARNING, logger="hakimi_memory.llm_router"),
        pytest.raises(LLMProviderError) as exc_info,
    ):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")

    assert exc_info.value.code == "vertex_call_failed"
    assert exc_info.value.__cause__ is errors[-1]
    assert len(calls) == VERTEX_RETRY_MAX_ATTEMPTS
    # Exponential backoff: 1.0 + 0.15, then 2.0 + 0.15; no sleep after final attempt
    assert sleeps == [pytest.approx(1.15), pytest.approx(2.15)]

    msgs = [r.getMessage() for r in caplog.records]
    retry_msgs = [m for m in msgs if "event=vertex_call_retry" in m]
    fail_msgs = [m for m in msgs if "event=vertex_call_failed" in m]
    assert len(retry_msgs) == VERTEX_RETRY_MAX_ATTEMPTS - 1
    assert f"exc={expected_exc_name}" in retry_msgs[0]
    assert f"status={expected_status}" in retry_msgs[0]
    assert len(fail_msgs) == 1
    assert f"attempt={VERTEX_RETRY_MAX_ATTEMPTS}" in fail_msgs[0]
    assert "retryable=True" in fail_msgs[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient_exc",
    [
        TimeoutError("socket timeout"),
        ConnectionResetError("connection reset"),
        httpx.ConnectTimeout("connect timed out"),
        httpx.ConnectError("connect failed"),
        httpx.RemoteProtocolError("peer closed"),
        httpx.TransportError("transport error"),
        httpx.HTTPStatusError(
            "gateway timeout",
            request=httpx.Request("POST", "https://vertex.example/generate"),
            response=httpx.Response(504),
        ),
        genai_errors.ClientError(408, {"error": {"code": 408, "status": "DEADLINE_EXCEEDED"}}),
        genai_errors.ServerError(500, {"error": {"code": 500, "status": "INTERNAL"}}),
        genai_errors.ServerError(502, {"error": {"code": 502, "status": "BAD_GATEWAY"}}),
        auth_exceptions.TransportError("oauth network blip"),
    ],
)
async def test_vertex_all_transient_error_types_recover_on_second_attempt(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    transient_exc: Exception,
) -> None:
    sleeps = _patch_sleep_and_jitter(monkeypatch, jitter_value=0.1)
    fake_client, calls = _make_fake_client([transient_exc, '{"recovered": true}'])
    provider = VertexGeminiProvider(settings, client=fake_client)

    resp = await provider.generate_json(system_prompt="sys", user_prompt="usr")
    assert resp.text == '{"recovered": true}'
    assert len(calls) == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "non_retryable_exc",
    [
        genai_errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}}),
        genai_errors.ClientError(401, {"error": {"code": 401, "status": "UNAUTHENTICATED"}}),
        genai_errors.ClientError(403, {"error": {"code": 403, "status": "PERMISSION_DENIED"}}),
        genai_errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND"}}),
        genai_errors.ClientError(422, {"error": {"code": 422, "status": "INVALID_ARGUMENT"}}),
        genai_errors.ServerError(501, {"error": {"code": 501, "status": "UNIMPLEMENTED"}}),
        httpx.HTTPStatusError(
            "bad request",
            request=httpx.Request("POST", "https://vertex.example/generate"),
            response=httpx.Response(400),
        ),
        httpx.UnsupportedProtocol("bad proxy scheme"),
        auth_exceptions.RefreshError("invalid_grant"),
        ValueError("invalid json_schema"),
    ],
)
async def test_vertex_non_retryable_errors_fail_fast_on_attempt_1(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    non_retryable_exc: Exception,
) -> None:
    sleeps = _patch_sleep_and_jitter(monkeypatch, jitter_value=0.1)
    # Include a second success outcome to prove the provider stops on attempt 1
    fake_client, calls = _make_fake_client([non_retryable_exc, '{"should_not_run": true}'])
    provider = VertexGeminiProvider(settings, client=fake_client)

    with (
        caplog.at_level(logging.WARNING, logger="hakimi_memory.llm_router"),
        pytest.raises(LLMProviderError) as exc_info,
    ):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")

    assert exc_info.value.code == "vertex_call_failed"
    assert exc_info.value.__cause__ is non_retryable_exc
    assert len(calls) == 1
    assert sleeps == []
    assert not any("event=vertex_call_retry" in r.getMessage() for r in caplog.records)
    assert any("retryable=False" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_vertex_empty_response_does_not_retry_as_call_failed(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = _patch_sleep_and_jitter(monkeypatch)
    fake_client, calls = _make_fake_client(["   ", '{"ok": true}'])
    provider = VertexGeminiProvider(settings, client=fake_client)

    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_json(system_prompt="sys", user_prompt="usr")

    assert exc_info.value.code == "vertex_empty_response"
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_router_zone1_session_recovers_from_transient_vertex_504(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = _patch_sleep_and_jitter(monkeypatch, jitter_value=0.0)
    err_504 = genai_errors.ServerError(504, {"message": "Gateway Timeout"})
    fake_client, calls = _make_fake_client([err_504, err_504, '{"profiles": [], "chronicles": []}'])
    vertex = VertexGeminiProvider(settings, client=fake_client)
    router = LLMRouter(settings, primary=None, fallback=vertex)

    parsed, resp = await router.generate_json(
        zone="session",
        system_prompt="sys",
        user_prompt="group slice",
        job_id="batch-1",
    )

    assert parsed == {"profiles": [], "chronicles": []}
    assert resp.provider == "vertex"
    assert router.fallback_calls == 1
    assert len(calls) == 3
    assert sleeps == [pytest.approx(1.0), pytest.approx(2.0)]


@pytest.mark.asyncio
async def test_build_client_keeps_sdk_retry_attempts_at_one(
    tmp_path: Any,
    vault_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify SDK retry_options stays attempts=1 to prevent nested retry multiplication."""
    captured: list[dict[str, Any]] = []

    def _fake_genai_client(**kwargs: Any) -> object:
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(llm_router.genai, "Client", _fake_genai_client)

    s_vkey = Settings(
        memory_data_dir=tmp_path / "d1",
        memory_encryption_key=vault_key,
        vertex_enabled=True,
        vertex_api_key="test-vertex-key",
        vertex_project="proj-1",
    )
    p1 = VertexGeminiProvider(s_vkey)
    try:
        assert p1.is_available() is True
    finally:
        await p1.close()

    s_dev = Settings(
        memory_data_dir=tmp_path / "d2",
        memory_encryption_key=vault_key,
        vertex_enabled=False,
        gemini_api_key="test-dev-key",
    )
    p2 = VertexGeminiProvider(s_dev)
    try:
        assert p2.is_available() is True
    finally:
        await p2.close()

    assert len(captured) == 2
    for call_kwargs in captured:
        assert call_kwargs["http_options"]["retry_options"] == {"attempts": 1}


@pytest.mark.asyncio
async def test_vertex_exhausted_error_never_leaks_secret_in_exception_or_logs(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _patch_sleep_and_jitter(monkeypatch, jitter_value=0.0)
    secret_marker = "AIzaSySecretTokenValueDoNotLeak12345"
    err = genai_errors.ClientError(
        403,
        {"error": {"code": 403, "message": f"Denied for key {secret_marker}"}},
    )
    fake_client, _calls = _make_fake_client([err])
    provider = VertexGeminiProvider(settings, client=fake_client)

    with (
        caplog.at_level(logging.WARNING, logger="hakimi_memory.llm_router"),
        pytest.raises(LLMProviderError) as exc_info,
    ):
        await provider.generate_json(
            system_prompt=f"sys {secret_marker}",
            user_prompt=f"usr {secret_marker}",
        )

    assert exc_info.value.code == "vertex_call_failed"
    assert secret_marker not in str(exc_info.value)
    for record in caplog.records:
        assert secret_marker not in record.getMessage()


def test_vertex_retry_delay_respects_exponential_cap_and_jitter(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm_router.random, "uniform", lambda _a, b: b)
    provider = VertexGeminiProvider(
        settings,
        max_attempts=5,
        retry_initial_delay=1.0,
        retry_backoff_multiplier=2.0,
        retry_max_delay=4.0,
        retry_jitter_max=0.5,
    )
    assert provider._compute_retry_delay(1) == pytest.approx(1.5)
    assert provider._compute_retry_delay(2) == pytest.approx(2.5)
    assert provider._compute_retry_delay(3) == pytest.approx(4.5)
    assert provider._compute_retry_delay(4) == pytest.approx(4.5)
