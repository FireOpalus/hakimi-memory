"""Vertex AI (global / regional) embedding service with SHA-256 content-hash cache & proxy."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from google import genai
from google.auth import exceptions as google_auth_exceptions
from google.genai import errors as genai_errors
from google.genai import types
from google.oauth2 import service_account

from ..config import Settings
from ..vault import is_semantic_blob, pack_semantic_vector

if TYPE_CHECKING:
    from ..storage.owner_store import OwnerStore

log = logging.getLogger("hakimi_memory.embedder")

_TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_GENAI_STATUSES: frozenset[str] = frozenset(
    {"UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED", "INTERNAL"}
)


def _is_transient_embed_error(exc: BaseException) -> bool:
    """Return True ONLY for transient transport/service errors that warrant a cooldown.

    NEVER returns True for 400 INVALID_ARGUMENT or other non-transient 4xx client errors.
    """
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.TransportError,
            google_auth_exceptions.TransportError,
            genai_errors.ServerError,
        ),
    ):
        return True
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and val in _TRANSIENT_HTTP_STATUSES:
            return True
    resp = getattr(exc, "response", None)
    if resp is not None:
        rc = getattr(resp, "status_code", None)
        if isinstance(rc, int) and not isinstance(rc, bool) and rc in _TRANSIENT_HTTP_STATUSES:
            return True
    status = getattr(exc, "status", None)
    if isinstance(status, str) and status.strip().upper() in _TRANSIENT_GENAI_STATUSES:
        return True
    return False


def is_gemini_embedding_2(model: str) -> bool:
    """Return True when ``model`` targets any Gemini Embedding 2 variant."""
    return str(model or "").strip().lower().split("/")[-1].startswith("gemini-embedding-2")


def is_global_only_embedding_model(model: str) -> bool:
    """Return True for GA Gemini Embedding 2 models served exclusively on Vertex ``global``."""
    norm = str(model or "").strip().lower().split("/")[-1]
    return norm.startswith("gemini-embedding-2") and not norm.endswith("-preview")


def doc_doc_cos_threshold(base_001: float, model: str, *, delta: float = -0.03) -> float:
    """Adjust doc-to-doc cosine gates for Gemini Embedding 2's slightly wider angular spread."""
    if is_gemini_embedding_2(model):
        return round(float(base_001) + float(delta), 4)
    return float(base_001)


def build_titled_doc_text(
    model: str,
    title: str | None,
    body: str,
    *,
    max_chars: int = 12000,
) -> str:
    """Build a document embedding string using inline ``title: ... | text: ...`` on Emb2.

    NEVER persist the returned string into SQLite Vault payloads or FTS5 indexes; pass it
    strictly to the embedding layer.
    """
    body_clean = str(body or "").strip()
    title_raw = " ".join(str(title or "").replace("|", " ").split()).strip()
    if not title_raw and not body_clean:
        return ""
    if is_gemini_embedding_2(model):
        ct = title_raw or "none"
        cb = body_clean or ct
        return f"title: {ct} | text: {cb}"[:max_chars]
    return " ".join(p for p in (title_raw, body_clean) if p)[:max_chars]


def format_embedding_wire_text(
    text: str,
    *,
    model: str,
    task_type: str,
    title: str | None = None,
    query_task: str = "question answering",
) -> str:
    """Apply Gemini Embedding 2 inline task/document prefixes idempotently at wire time."""
    raw = str(text or "").strip()
    if not raw or not is_gemini_embedding_2(model):
        return raw
    tt = str(task_type or "").strip().upper()
    if tt == "RETRIEVAL_QUERY":
        if raw.startswith("task: ") and " | query: " in raw[:96]:
            return raw
        qt = (query_task or "question answering").strip() or "question answering"
        return f"task: {qt} | query: {raw}"
    if tt == "SEMANTIC_SIMILARITY":
        if raw.startswith("task: ") and " | query: " in raw[:96]:
            return raw
        return f"task: sentence similarity | query: {raw}"
    if raw.startswith("title: ") and " | text: " in raw[:240]:
        return raw
    ct = " ".join(str(title or "").replace("|", " ").split()).strip() or "none"
    return f"title: {ct} | text: {raw}"


class EmbeddingService:
    """Async gemini-embedding-2 (768-dim float16) client with hash cache and SOCKS5 proxy."""

    def __init__(
        self,
        settings: Settings,
        owner_store: OwnerStore | None = None,
        *,
        vertex_client: Any = None,
        developer_client: Any = None,
        timeout: float = 20.0,
        query_cache_ttl: float = 600.0,
        query_cache_max: int = 256,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self.s = settings
        self.owner = owner_store
        self.timeout = float(timeout)
        self._injected_vertex = vertex_client
        self._injected_dev = developer_client
        self._vertex_client: Any = None
        self._dev_client: Any = None
        self._transports: list[httpx.AsyncClient] = []
        self._built = False
        self._vertex_cooldown_until = 0.0
        self._dev_cooldown_until = 0.0
        self._sem = asyncio.Semaphore(4)
        # In-memory LRU cache for Zone 1 documents (strictly NEVER touches Zone 2 owner.sqlite3!)
        self._mem_cache: OrderedDict[str, bytes] = OrderedDict()
        self._mem_cache_max = 512
        # Dedicated in-memory TTL LRU cache for RETRIEVAL_QUERY (NEVER written to owner.sqlite3
        # or mixed with document caches; safe across zones).
        self._query_cache: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._query_cache_ttl = max(0.0, float(query_cache_ttl))
        self._query_cache_max = max(1, int(query_cache_max))
        self._monotonic_clock = monotonic_clock

    def _make_transport(self) -> httpx.AsyncClient:
        proxy = self.s.effective_proxy_url
        client = httpx.AsyncClient(
            timeout=self.timeout,
            proxy=proxy,
            trust_env=False,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=8),
        )
        self._transports.append(client)
        return client

    def _ensure_clients(self) -> None:
        if self._built:
            return
        self._built = True
        if self._injected_vertex is not None:
            self._vertex_client = self._injected_vertex
        elif self.s.vertex_enabled:
            self._vertex_client = self._build_vertex_client()
        if self._injected_dev is not None:
            self._dev_client = self._injected_dev
        else:
            self._dev_client = self._build_developer_client()

    def effective_vertex_embedding_location(self) -> str:
        """Resolve a safe Vertex embedding location for the configured model."""
        raw_loc = self.s.vertex_embedding_location.strip()
        model_norm = str(self.s.embedding_model or "").strip().lower().split("/")[-1]
        if is_global_only_embedding_model(self.s.embedding_model):
            location = raw_loc or "global"
            if location == "us-central1":
                log.info(
                    "event=vertex_embed_location_override model=%s from=%s to=global",
                    self.s.embedding_model,
                    location,
                )
                return "global"
            return location
        location = raw_loc or "us-central1"
        if (
            model_norm == "gemini-embedding-001"
            or (model_norm.startswith("gemini-embedding-2") and model_norm.endswith("-preview"))
        ) and location == "global":
            log.info(
                "event=vertex_embed_location_override model=%s from=%s to=us-central1",
                self.s.embedding_model,
                location,
            )
            return "us-central1"
        return location

    def _build_vertex_client(self) -> Any:
        sa_path = self.s.vertex_service_account_file.strip()
        vkey = self.s.vertex_api_key.get_secret_value().strip()
        location = self.effective_vertex_embedding_location()
        if sa_path and Path(sa_path).is_file():
            try:
                sa_info = json.loads(Path(sa_path).read_text(encoding="utf-8"))
                project = self.s.vertex_project.strip() or str(sa_info.get("project_id") or "")
                if project:
                    creds = service_account.Credentials.from_service_account_info(
                        sa_info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
                    )
                    transport = self._make_transport()
                    return genai.Client(
                        enterprise=True,
                        vertexai=True,
                        credentials=creds,
                        project=project,
                        location=location,
                        http_options={
                            "timeout": int(self.timeout * 1000),
                            "retry_options": {"attempts": 1},
                            "httpx_async_client": transport,
                        },
                    )
            except Exception as exc:
                log.warning("event=vertex_embed_sa_init_failed exc=%s", type(exc).__name__)
        if vkey:
            transport = self._make_transport()
            project = self.s.vertex_project.strip() or None
            return genai.Client(
                enterprise=True,
                vertexai=True,
                api_key=vkey,
                project=project,
                location=location if project else None,
                http_options={
                    "timeout": int(self.timeout * 1000),
                    "retry_options": {"attempts": 1},
                    "httpx_async_client": transport,
                },
            )
        return None

    def _build_developer_client(self) -> Any:
        api_key = self.s.gemini_api_key.get_secret_value().strip()
        if not api_key:
            return None
        transport = self._make_transport()
        return genai.Client(
            enterprise=False,
            vertexai=False,
            api_key=api_key,
            http_options={
                "api_version": "v1beta",
                "timeout": int(self.timeout * 1000),
                "retry_options": {"attempts": 1},
                "httpx_async_client": transport,
            },
        )

    async def close(self) -> None:
        for tr in self._transports:
            try:
                await tr.aclose()
            except Exception:
                pass
        self._transports.clear()

    def _hash_key(self, wire_text: str, task_type: str) -> str:
        raw = f"{self.s.embedding_model}:{self.s.embedding_dim}:{task_type}:{wire_text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def _call_client(
        self, client: Any, texts: list[str], task_type: str, *, strict: bool = False
    ) -> list[bytes | None]:
        wire_texts = [
            format_embedding_wire_text(
                t,
                model=self.s.embedding_model,
                task_type=task_type,
                query_task=self.s.embedding_query_task,
            )
            for t in texts
        ]
        wire_contents: Any = (
            [types.Content(parts=[types.Part(text=t)]) for t in wire_texts]
            if (is_gemini_embedding_2(self.s.embedding_model) and len(wire_texts) > 1)
            else wire_texts
        )
        cfg = types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=self.s.embedding_dim,
            auto_truncate=False if strict else None,
        )
        resp = await client.aio.models.embed_content(
            model=self.s.embedding_model,
            contents=wire_contents,
            config=cfg,
        )
        embs = getattr(resp, "embeddings", None) or []
        if len(embs) != len(wire_texts):
            raise ValueError(
                f"unexpected embedding count: got {len(embs)}, expected {len(wire_texts)}"
            )
        out: list[bytes | None] = []
        for idx in range(len(wire_texts)):
            vals = getattr(embs[idx], "values", None)
            stats = getattr(embs[idx], "statistics", None)
            if strict and (
                bool(getattr(stats, "truncated", False))
                or not vals
                or len(vals) != self.s.embedding_dim
                or not any(vals)
            ):
                raise ValueError("truncated or invalid embedding")
            if vals:
                out.append(pack_semantic_vector(list(vals)))
            else:
                out.append(None)
        return out

    async def embed_strict(self, text: str, *, task_type: str = "RETRIEVAL_DOCUMENT") -> bytes:
        """Single exact Vertex input for passage trials, without trimming, cache or fallback."""
        self._ensure_clients()
        if self._vertex_client is None:
            raise RuntimeError("strict embeddings require Vertex")
        async with self._sem:
            (vector,) = await self._call_client(self._vertex_client, [text], task_type, strict=True)
        if not is_semantic_blob(vector) or vector is None:
            raise ValueError("missing embedding")
        return vector

    async def embed_strict_batch(
        self, texts: Sequence[str], *, task_type: str = "RETRIEVAL_DOCUMENT"
    ) -> list[bytes]:
        """Strict Vertex batch embeddings without trimming, cache, or developer fallback."""
        raw_texts = list(texts)
        if not raw_texts:
            return []
        self._ensure_clients()
        if self._vertex_client is None:
            raise RuntimeError("strict embeddings require Vertex")
        async with self._sem:
            blobs = await self._call_client(self._vertex_client, raw_texts, task_type, strict=True)
        if len(blobs) != len(raw_texts) or any(not is_semantic_blob(b) or b is None for b in blobs):
            raise ValueError("missing or invalid embedding in strict batch")
        return [bytes(b) for b in blobs if b is not None]

    def _now_monotonic(self) -> float:
        return (
            float(self._monotonic_clock())
            if self._monotonic_clock is not None
            else time.monotonic()
        )

    def _query_cache_key(self, text: str, task_type: str) -> str:
        raw = f"{self.s.embedding_model}:{self.s.embedding_dim}:{task_type}:{text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _query_cache_get(self, qkey: str) -> bytes | None:
        if self._query_cache_ttl <= 0.0:
            self._query_cache.clear()
            return None
        entry = self._query_cache.get(qkey)
        if entry is None:
            return None
        expires_at, blob = entry
        if self._now_monotonic() >= expires_at:
            self._query_cache.pop(qkey, None)
            return None
        self._query_cache.move_to_end(qkey)
        return blob

    def _query_cache_put(self, qkey: str, blob: bytes) -> None:
        if self._query_cache_ttl <= 0.0 or not is_semantic_blob(blob):
            return
        now = self._now_monotonic()
        while self._query_cache:
            oldest_key, (oldest_exp, _) = next(iter(self._query_cache.items()))
            if now >= oldest_exp:
                self._query_cache.pop(oldest_key, None)
            else:
                break
        self._query_cache[qkey] = (now + self._query_cache_ttl, blob)
        self._query_cache.move_to_end(qkey)
        while len(self._query_cache) > self._query_cache_max:
            self._query_cache.popitem(last=False)

    def _mem_cache_get(self, chash: str) -> bytes | None:
        val = self._mem_cache.get(chash)
        if val is not None:
            self._mem_cache.move_to_end(chash)
        return val

    def _mem_cache_put(self, chash: str, blob: bytes) -> None:
        self._mem_cache[chash] = blob
        self._mem_cache.move_to_end(chash)
        while len(self._mem_cache) > self._mem_cache_max:
            self._mem_cache.popitem(last=False)

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> list[bytes | None]:
        items = [str(t or "").strip()[:14000] for t in texts]
        if not items:
            return []
        self._ensure_clients()
        is_query = str(task_type or "").strip().upper() == "RETRIEVAL_QUERY"
        results: list[bytes | None] = [None] * len(items)
        missing_indices: list[int] = []
        missing_texts: list[str] = []
        missing_hashes: list[str] = []

        for idx, text in enumerate(items):
            if not text:
                continue
            wire_text = format_embedding_wire_text(
                text,
                model=self.s.embedding_model,
                task_type=task_type,
                query_task=self.s.embedding_query_task,
            )
            if is_query:
                chash = self._query_cache_key(wire_text, task_type)
                cached_q = self._query_cache_get(chash)
                if is_semantic_blob(cached_q):
                    results[idx] = cached_q
                    continue
            else:
                chash = self._hash_key(wire_text, task_type)
                if use_owner_cache and self.owner is not None:
                    cached = await asyncio.to_thread(
                        self.owner.get_cached_embedding,
                        chash,
                        model=self.s.embedding_model,
                        dim=self.s.embedding_dim,
                    )
                    if is_semantic_blob(cached):
                        results[idx] = cached
                        continue
                elif not use_owner_cache:
                    cached_mem = self._mem_cache_get(chash)
                    if is_semantic_blob(cached_mem):
                        results[idx] = cached_mem
                        continue
            missing_indices.append(idx)
            missing_texts.append(wire_text)
            missing_hashes.append(chash)

        if not missing_texts:
            return results

        now = self._now_monotonic()
        blobs: list[bytes | None] | None = None
        async with self._sem:
            if self._vertex_client is not None and now >= self._vertex_cooldown_until:
                try:
                    blobs = await self._call_client(self._vertex_client, missing_texts, task_type)
                except Exception as exc:
                    transient = _is_transient_embed_error(exc)
                    log.warning(
                        "event=vertex_embed_failed exc=%s transient=%s",
                        type(exc).__name__,
                        transient,
                    )
                    if transient:
                        self._vertex_cooldown_until = self._now_monotonic() + 30.0
            if blobs is None and self._dev_client is not None and now >= self._dev_cooldown_until:
                try:
                    blobs = await self._call_client(self._dev_client, missing_texts, task_type)
                except Exception as exc:
                    transient = _is_transient_embed_error(exc)
                    log.warning(
                        "event=dev_embed_failed exc=%s transient=%s",
                        type(exc).__name__,
                        transient,
                    )
                    if transient:
                        self._dev_cooldown_until = self._now_monotonic() + 30.0

        if blobs:
            for idx, chash, blob in zip(missing_indices, missing_hashes, blobs, strict=False):
                if is_semantic_blob(blob):
                    results[idx] = blob
                    if blob is not None:
                        if is_query:
                            self._query_cache_put(chash, blob)
                        elif use_owner_cache and self.owner is not None:
                            await asyncio.to_thread(
                                self.owner.put_cached_embedding,
                                chash,
                                model=self.s.embedding_model,
                                dim=self.s.embedding_dim,
                                raw_vec=blob,
                            )
                        elif not use_owner_cache:
                            self._mem_cache_put(chash, blob)
        return results

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        use_owner_cache: bool = True,
    ) -> bytes | None:
        batch = await self.embed_texts([text], task_type=task_type, use_owner_cache=use_owner_cache)
        return batch[0] if batch else None

    async def _call_media_client(
        self,
        client: Any,
        raw_bytes: bytes,
        *,
        mime_type: str,
        caption: str | None = None,
    ) -> bytes | None:
        parts: list[Any] = [types.Part.from_bytes(data=raw_bytes, mime_type=mime_type)]
        clean_caption = str(caption or "").strip()[:2000]
        if clean_caption:
            # Per Google multimodal embedding docs: NEVER prepend text task/title prefixes
            # to multimodal Content parts.
            parts.append(types.Part(text=clean_caption))
        content = types.Content(parts=parts)
        cfg = types.EmbedContentConfig(output_dimensionality=self.s.embedding_dim)
        resp = await client.aio.models.embed_content(
            model=self.s.embedding_model,
            contents=content,
            config=cfg,
        )
        embs = getattr(resp, "embeddings", None) or []
        if not embs:
            return None
        vals = getattr(embs[0], "values", None)
        if not vals:
            return None
        return pack_semantic_vector(list(vals))

    async def embed_media_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        caption: str | None = None,
    ) -> bytes | None:
        """Native multimodal embedding on gemini-embedding-2 (images/PDF -> 768d E1 float16).

        Strictly guards against non-emb2 models and unsupported MIME types (e.g. SVG),
        never prepends text task prefixes, and uses only the in-memory LRU cache (never
        writing Zone K media hashes into Zone 2 owner.sqlite3).
        """
        if not isinstance(data, bytes | bytearray | memoryview):
            return None
        raw_bytes = bytes(data)
        if not raw_bytes:
            return None
        clean_mime = str(mime_type or "").strip().lower().split(";", 1)[0].strip()
        if not clean_mime or clean_mime == "image/svg+xml":
            return None
        if not is_gemini_embedding_2(self.s.embedding_model):
            return None

        clean_caption = str(caption or "").strip()[:2000]
        h = hashlib.sha256()
        h.update(f"{self.s.embedding_model}:{self.s.embedding_dim}:media:{clean_mime}:".encode())
        h.update(clean_caption.encode("utf-8"))
        h.update(b"\0")
        h.update(raw_bytes)
        mhash = h.hexdigest()

        cached = self._mem_cache_get(mhash)
        if is_semantic_blob(cached):
            return cached

        self._ensure_clients()
        now = self._now_monotonic()
        blob: bytes | None = None
        async with self._sem:
            if self._vertex_client is not None and now >= self._vertex_cooldown_until:
                try:
                    blob = await self._call_media_client(
                        self._vertex_client,
                        raw_bytes,
                        mime_type=clean_mime,
                        caption=clean_caption or None,
                    )
                except Exception as exc:
                    transient = _is_transient_embed_error(exc)
                    log.warning(
                        "event=vertex_media_embed_failed exc=%s transient=%s",
                        type(exc).__name__,
                        transient,
                    )
                    if transient:
                        self._vertex_cooldown_until = self._now_monotonic() + 30.0
            if blob is None and self._dev_client is not None and now >= self._dev_cooldown_until:
                try:
                    blob = await self._call_media_client(
                        self._dev_client,
                        raw_bytes,
                        mime_type=clean_mime,
                        caption=clean_caption or None,
                    )
                except Exception as exc:
                    transient = _is_transient_embed_error(exc)
                    log.warning(
                        "event=dev_media_embed_failed exc=%s transient=%s",
                        type(exc).__name__,
                        transient,
                    )
                    if transient:
                        self._dev_cooldown_until = self._now_monotonic() + 30.0

        if is_semantic_blob(blob) and blob is not None:
            self._mem_cache_put(mhash, blob)
            return blob
        return None
