"""Zone-isolated dual-priority LLM Router: optional Hermes P1 -> Vertex gemini-4-hydrogen P2.

Security invariant (audit #10):
- Zone 2 background jobs (archiver / fact_extractor) can optionally try Priority 1 local Hermes
  API Server (bypassing proxy, sending ephemeral `X-Hermes-Session-Key: memory-bg:<job_id>`,
  rejecting any `tool_calls`), and cleanly fail over (or route directly when P1 is unconfigured)
  to Priority 2 Vertex `gemini-4-hydrogen` (`store=False`, zero tools, via proxy).
- Zone 1 group compression (untrusted group chats) NEVER calls Owner-privileged Hermes!
  It routes directly to Vertex `gemini-4-hydrogen` (`store=False`, zero tools, zero owner context),
  unless an explicit separate `hermes_isolated_model` is configured.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
from google import genai
from google.auth import exceptions as auth_exceptions
from google.genai import errors as genai_errors
from google.genai import types
from google.oauth2 import service_account

from ..config import Settings

log = logging.getLogger("hakimi_memory.llm_router")

VERTEX_RETRY_MAX_ATTEMPTS = 3
VERTEX_RETRY_INITIAL_DELAY_SECONDS = 1.0
VERTEX_RETRY_BACKOFF_MULTIPLIER = 2.0
VERTEX_RETRY_MAX_DELAY_SECONDS = 8.0
VERTEX_RETRY_JITTER_MAX_SECONDS = 0.5
VERTEX_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
VERTEX_RETRYABLE_STATUS_NAMES: frozenset[str] = frozenset(
    {"UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED", "INTERNAL"}
)


def _extract_http_status(exc: BaseException) -> int | None:
    """Best-effort numeric HTTP status extraction from genai/httpx errors."""
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if isinstance(code, int) and code > 0:
            return code
        resp = getattr(exc, "response", None)
        resp_code = getattr(resp, "status_code", None)
        if isinstance(resp_code, int) and resp_code > 0:
            return resp_code
        return None
    if isinstance(exc, httpx.HTTPStatusError):
        resp_code = getattr(exc.response, "status_code", None)
        if isinstance(resp_code, int) and resp_code > 0:
            return resp_code
    return None


def _is_retryable_vertex_error(exc: BaseException) -> bool:
    """Return True only for transient network/timeout/rate-limit/5xx Vertex failures."""
    if isinstance(exc, httpx.UnsupportedProtocol):
        return False
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.TransportError,
            auth_exceptions.TransportError,
        ),
    ):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = _extract_http_status(exc)
        return status_code in VERTEX_RETRYABLE_STATUS_CODES
    if isinstance(exc, genai_errors.APIError):
        status_code = _extract_http_status(exc)
        if status_code is not None:
            return status_code in VERTEX_RETRYABLE_STATUS_CODES
        if isinstance(exc, genai_errors.ServerError):
            return True
        status_name = str(getattr(exc, "status", "") or "").strip().upper()
        return status_name in VERTEX_RETRYABLE_STATUS_NAMES
    return False


class LLMProviderError(Exception):
    """Recoverable provider error triggering transparent failover."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    provider: str
    model: str
    used_fallback: bool = False


class LLMProvider(Protocol):
    name: str

    def is_available(self) -> bool: ...

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
        job_id: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.2,
    ) -> LLMResponse: ...


_SAFE_HERMES_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class HermesProvider:
    """Priority 1 local DX4600 Hermes API adapter (OpenAI-compatible /v1/chat/completions)."""

    name = "hermes"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "hermes-agent",
        provider: str = "",
        reasoning_effort: str = "",
        timeout_seconds: float = 180.0,
        cleanup_sessions: bool = True,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.model = model.strip() or "hermes-agent"
        self.provider = provider.strip()
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.timeout_seconds = float(timeout_seconds)
        self.cleanup_sessions = bool(cleanup_sessions)
        self._client = http_client
        self._owns_client = http_client is None

    def is_available(self) -> bool:
        return bool(self.base_url and self.model)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # Local DX4600 Docker network: MUST bypass SOCKS5 proxy!
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            )
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _cleanup_session(self, session_id: str) -> None:
        if not self.cleanup_sessions or not session_id:
            return
        if not _SAFE_HERMES_SESSION_ID_RE.match(session_id):
            return
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            await self._get_client().delete(
                f"{self.base_url}/api/sessions/{session_id}",
                headers=headers,
                timeout=5.0,
            )
        except Exception:
            pass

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
        if not self.is_available():
            raise LLMProviderError("hermes_unconfigured")
        url = f"{self.base_url}/v1/chat/completions"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Hermes-Session-Key": f"memory-bg:{job_id or uuid.uuid4().hex[:12]}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        effective_system = system_prompt
        if json_schema is not None:
            schema_text = json.dumps(json_schema, ensure_ascii=False, separators=(",", ":"))
            effective_system = (
                f"{system_prompt.rstrip()}\n\n"
                "Output ONLY a single JSON object strictly matching this JSON Schema "
                f"(exact field names and types):\n{schema_text}"
            )

        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": effective_system},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "temperature": temperature,
            "max_completion_tokens": int(max_tokens),
            "response_format": {"type": "json_object"},
        }
        if self.provider:
            body["provider"] = self.provider
        if self.reasoning_effort:
            body["model_options"] = {"reasoning_effort": self.reasoning_effort}
        try:
            resp = await self._get_client().post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise LLMProviderError("hermes_timeout", str(exc)) from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError("hermes_network_error", str(exc)) from exc

        session_id = str(resp.headers.get("X-Hermes-Session-Id") or "").strip()
        try:
            if resp.status_code in {404, 405, 501}:
                raise LLMProviderError("hermes_endpoint_disabled", f"HTTP {resp.status_code}")
            if resp.status_code == 429:
                raise LLMProviderError("hermes_rate_limited", "HTTP 429")
            if resp.status_code >= 400:
                raise LLMProviderError("hermes_http_error", f"HTTP {resp.status_code}")

            try:
                data = resp.json()
            except ValueError as exc:
                raise LLMProviderError("hermes_invalid_json") from exc

            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                raise LLMProviderError("hermes_empty_choices")
            message = choices[0].get("message") or {}
            # Security gate: reject any response attempting tool calls
            if message.get("tool_calls") or message.get("function_call"):
                raise LLMProviderError("hermes_tool_call_rejected")
            content = str(message.get("content") or "").strip()
            if not content:
                raise LLMProviderError("hermes_empty_content")
            return LLMResponse(
                text=content, provider="hermes", model=self.model, used_fallback=False
            )
        finally:
            if session_id:
                await self._cleanup_session(session_id)


class VertexGeminiProvider:
    """Priority 2 Vertex AI gemini-4-hydrogen adapter (store=False, zero tools, proxy)."""

    name = "vertex"

    def __init__(
        self,
        settings: Settings,
        *,
        client: Any = None,
        timeout_seconds: float = 90.0,
        max_attempts: int = VERTEX_RETRY_MAX_ATTEMPTS,
        retry_initial_delay: float = VERTEX_RETRY_INITIAL_DELAY_SECONDS,
        retry_backoff_multiplier: float = VERTEX_RETRY_BACKOFF_MULTIPLIER,
        retry_max_delay: float = VERTEX_RETRY_MAX_DELAY_SECONDS,
        retry_jitter_max: float = VERTEX_RETRY_JITTER_MAX_SECONDS,
    ) -> None:
        self.s = settings
        self.timeout_seconds = float(timeout_seconds)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_initial_delay = max(0.0, float(retry_initial_delay))
        self.retry_backoff_multiplier = max(1.0, float(retry_backoff_multiplier))
        self.retry_max_delay = max(0.0, float(retry_max_delay))
        self.retry_jitter_max = max(0.0, float(retry_jitter_max))
        self._injected_client = client
        self._client: Any = None
        self._transport: httpx.AsyncClient | None = None
        self._built = False

    def _compute_retry_delay(self, attempt: int) -> float:
        """Bounded exponential backoff + small additive jitter for 1-indexed attempt."""
        base = min(
            self.retry_max_delay,
            self.retry_initial_delay * (self.retry_backoff_multiplier ** max(0, attempt - 1)),
        )
        jitter = random.uniform(0.0, self.retry_jitter_max) if self.retry_jitter_max > 0.0 else 0.0
        return base + jitter

    def _build_client(self) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        proxy = self.s.effective_proxy_url
        sa_path = self.s.vertex_service_account_file.strip()
        vkey = self.s.vertex_api_key.get_secret_value().strip()
        dev_key = self.s.gemini_api_key.get_secret_value().strip()
        location = self.s.vertex_location.strip() or "global"

        if self.s.vertex_enabled and sa_path and Path(sa_path).is_file():
            try:
                sa_info = json.loads(Path(sa_path).read_text(encoding="utf-8"))
                project = self.s.vertex_project.strip() or str(sa_info.get("project_id") or "")
                if project:
                    creds = service_account.Credentials.from_service_account_info(
                        sa_info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
                    )
                    self._transport = httpx.AsyncClient(
                        timeout=self.timeout_seconds,
                        proxy=proxy,
                        trust_env=False,
                        follow_redirects=False,
                    )
                    return genai.Client(
                        enterprise=True,
                        vertexai=True,
                        credentials=creds,
                        project=project,
                        location=location,
                        http_options={
                            "timeout": int(self.timeout_seconds * 1000),
                            # Keep SDK retries disabled; generate_json() owns bounded async retries.
                            "retry_options": {"attempts": 1},
                            "httpx_async_client": self._transport,
                        },
                    )
            except Exception as exc:
                log.warning("event=vertex_llm_sa_init_failed exc=%s", type(exc).__name__)
        if self.s.vertex_enabled and vkey:
            self._transport = httpx.AsyncClient(
                timeout=self.timeout_seconds, proxy=proxy, trust_env=False, follow_redirects=False
            )
            project = self.s.vertex_project.strip() or None
            return genai.Client(
                enterprise=True,
                vertexai=True,
                api_key=vkey,
                project=project,
                location=location if project else None,
                http_options={
                    "timeout": int(self.timeout_seconds * 1000),
                    # Keep SDK retries disabled; generate_json() owns bounded async retries.
                    "retry_options": {"attempts": 1},
                    "httpx_async_client": self._transport,
                },
            )
        if dev_key:
            self._transport = httpx.AsyncClient(
                timeout=self.timeout_seconds, proxy=proxy, trust_env=False, follow_redirects=False
            )
            return genai.Client(
                enterprise=False,
                vertexai=False,
                api_key=dev_key,
                http_options={
                    "api_version": "v1beta",
                    "timeout": int(self.timeout_seconds * 1000),
                    # Keep SDK retries disabled; generate_json() owns bounded async retries.
                    "retry_options": {"attempts": 1},
                    "httpx_async_client": self._transport,
                },
            )
        return None

    def _get_client(self) -> Any:
        if not self._built:
            self._built = True
            self._client = self._build_client()
        return self._client

    def is_available(self) -> bool:
        return self._get_client() is not None

    async def close(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()
            self._transport = None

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
        client = self._get_client()
        if client is None:
            raise LLMProviderError("vertex_unconfigured")
        model = self.s.llm_fallback_model.strip() or "gemini-4-hydrogen"
        # Thinking models (e.g. gemini-4-hydrogen) count thought_tokens inside max_output_tokens;
        # use LOW thinking + headroom so structured JSON never truncates at MAX_TOKENS.
        effective_max_tokens = min(16384, max(int(max_tokens) + 4096, 6144))
        cfg_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "max_output_tokens": effective_max_tokens,
            "thinking_config": types.ThinkingConfig(thinking_level="LOW"),
            "response_mime_type": "application/json",
        }
        if json_schema is not None:
            cfg_kwargs["response_json_schema"] = json_schema
        cfg = types.GenerateContentConfig(**cfg_kwargs)
        resp: Any = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = await client.aio.models.generate_content(
                    model=model,
                    contents=user_prompt,
                    config=cfg,
                )
                break
            except Exception as exc:
                status_code = _extract_http_status(exc)
                retryable = _is_retryable_vertex_error(exc)
                if retryable and attempt < self.max_attempts:
                    delay = self._compute_retry_delay(attempt)
                    log.warning(
                        "event=vertex_call_retry model=%s attempt=%d max_attempts=%d "
                        "exc=%s status=%s delay_s=%.2f",
                        model,
                        attempt,
                        self.max_attempts,
                        type(exc).__name__,
                        status_code if status_code is not None else "none",
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                log.warning(
                    "event=vertex_call_failed model=%s attempt=%d max_attempts=%d "
                    "retryable=%s exc=%s status=%s",
                    model,
                    attempt,
                    self.max_attempts,
                    retryable,
                    type(exc).__name__,
                    status_code if status_code is not None else "none",
                )
                detail = (
                    f"{type(exc).__name__}({status_code})"
                    if status_code is not None
                    else type(exc).__name__
                )
                raise LLMProviderError("vertex_call_failed", detail) from exc
        text = str(getattr(resp, "text", "") or "").strip()
        if not text:
            raise LLMProviderError("vertex_empty_response")
        return LLMResponse(text=text, provider="vertex", model=model, used_fallback=True)


class LLMRouter:
    """Zone-aware LLM router with optional Hermes P1 -> Vertex P2 failover and circuit breaker."""

    def __init__(
        self,
        settings: Settings,
        *,
        primary: LLMProvider | None = None,
        isolated_primary: LLMProvider | None = None,
        fallback: LLMProvider | None = None,
        cooldown_seconds: float = 120.0,
    ) -> None:
        self.s = settings
        iso_base_url = settings.hermes_isolated_base_url.strip() or settings.hermes_base_url.strip()
        iso_api_key = (
            settings.hermes_isolated_api_key.get_secret_value().strip()
            or settings.hermes_api_key.get_secret_value().strip()
        )
        iso_provider = settings.hermes_isolated_provider.strip() or settings.hermes_provider.strip()
        self.primary: LLMProvider | None = (
            primary
            if primary is not None
            else (
                HermesProvider(
                    base_url=settings.hermes_base_url,
                    api_key=settings.hermes_api_key.get_secret_value(),
                    model=settings.hermes_model,
                    provider=settings.hermes_provider,
                    reasoning_effort=settings.hermes_reasoning_effort,
                    timeout_seconds=settings.hermes_timeout_seconds,
                    cleanup_sessions=settings.hermes_cleanup_sessions,
                )
                if settings.hermes_base_url.strip()
                else None
            )
        )
        self.isolated_primary: LLMProvider | None = (
            isolated_primary
            if isolated_primary is not None
            else (
                HermesProvider(
                    base_url=iso_base_url,
                    api_key=iso_api_key,
                    model=settings.hermes_isolated_model,
                    provider=iso_provider,
                    reasoning_effort=settings.hermes_isolated_reasoning_effort,
                    timeout_seconds=settings.hermes_isolated_timeout_seconds,
                    cleanup_sessions=settings.hermes_cleanup_sessions,
                )
                if iso_base_url and settings.hermes_isolated_model.strip()
                else None
            )
        )
        self.fallback: LLMProvider = (
            fallback if fallback is not None else VertexGeminiProvider(settings)
        )
        self._cooldown_seconds = float(cooldown_seconds)
        self._primary_cooldown_until = 0.0
        self._isolated_cooldown_until = 0.0
        self.primary_calls = 0
        self.isolated_calls = 0
        self.fallback_calls = 0
        self.failover_count = 0
        self.last_primary_error: str | None = None
        self.last_isolated_error: str | None = None

    @staticmethod
    def _extract_json_text(raw: str) -> str:
        s = raw.strip()
        if s.startswith("```"):
            lines = s.splitlines()
            if len(lines) >= 2:
                lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                s = "\n".join(lines).strip()
        return s

    async def generate_json(
        self,
        *,
        zone: Literal["owner", "session"],
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
        job_id: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.2,
    ) -> tuple[dict[str, Any], LLMResponse]:
        """Generate & parse JSON respecting strict Zone 1 vs Zone 2 isolation."""
        is_owner = zone == "owner"
        p1: LLMProvider | None = self.primary if is_owner else self.isolated_primary
        cooldown_until = self._primary_cooldown_until if is_owner else self._isolated_cooldown_until
        now = time.monotonic()

        if p1 is not None and p1.is_available() and now >= cooldown_until:
            try:
                resp = await p1.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    json_schema=json_schema,
                    job_id=job_id,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                parsed = json.loads(self._extract_json_text(resp.text))
                if not isinstance(parsed, dict):
                    raise LLMProviderError("primary_non_object_json")
                if is_owner:
                    self.primary_calls += 1
                    self.last_primary_error = None
                else:
                    self.isolated_calls += 1
                    self.last_isolated_error = None
                return parsed, resp
            except (LLMProviderError, ValueError) as exc:
                self.failover_count += 1
                err_code = getattr(exc, "code", type(exc).__name__)
                next_ok = time.monotonic() + self._cooldown_seconds
                if is_owner:
                    self.last_primary_error = err_code
                    self._primary_cooldown_until = next_ok
                else:
                    self.last_isolated_error = err_code
                    self._isolated_cooldown_until = next_ok
                log.warning(
                    "event=llm_primary_failover zone=%s reason=%s",
                    zone,
                    err_code,
                )

        # Priority 2: Vertex AI gemini-4-hydrogen (zero tools, store=False)
        resp = await self.fallback.generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_schema=json_schema,
            job_id=job_id,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        try:
            parsed = json.loads(self._extract_json_text(resp.text))
        except ValueError as exc:
            raise LLMProviderError("fallback_invalid_json") from exc
        if not isinstance(parsed, dict):
            raise LLMProviderError("fallback_non_object_json")
        self.fallback_calls += 1
        return parsed, resp

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        primary_configured = bool(self.primary is not None and self.primary.is_available())
        primary_ok = bool(primary_configured and now >= self._primary_cooldown_until)
        iso_configured = bool(
            self.isolated_primary is not None and self.isolated_primary.is_available()
        )
        iso_ok = bool(iso_configured and now >= self._isolated_cooldown_until)
        primary_model = str(getattr(self.primary, "model", "") or "")
        primary_effort = str(getattr(self.primary, "reasoning_effort", "") or "")
        iso_model = str(getattr(self.isolated_primary, "model", "") or "")
        iso_effort = str(getattr(self.isolated_primary, "reasoning_effort", "") or "")
        z2_backend = (
            f"hermes:{primary_model}"
            if (primary_ok and primary_model)
            else ("hermes" if primary_ok else f"vertex:{self.s.llm_fallback_model}")
        )
        z1_backend = (
            f"hermes:{iso_model}"
            if (iso_ok and iso_model)
            else ("hermes" if iso_ok else f"vertex:{self.s.llm_fallback_model}")
        )
        return {
            "summarizer_backend": z2_backend,
            "zone1_backend": z1_backend,
            "fallback_backend": f"vertex:{self.s.llm_fallback_model}",
            "hermes_configured": primary_configured,
            "hermes_healthy": primary_ok,
            "hermes_model": primary_model if primary_configured else "",
            "hermes_reasoning_effort": primary_effort if primary_configured else "",
            "zone1_isolated_hermes": iso_configured,
            "zone1_isolated_healthy": iso_ok,
            "zone1_isolated_model": iso_model if iso_configured else "",
            "zone1_isolated_reasoning_effort": iso_effort if iso_configured else "",
            "primary_calls": self.primary_calls,
            "isolated_calls": self.isolated_calls,
            "fallback_calls": self.fallback_calls,
            "failover_count": self.failover_count,
            "last_primary_error": self.last_primary_error,
            "last_isolated_error": self.last_isolated_error,
        }

    async def close(self) -> None:
        for prov in (self.primary, self.isolated_primary, self.fallback):
            close_fn = getattr(prov, "close", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    pass
