"""FastAPI application factory & MemoryService dependency container."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .api import (
    mcp_server,
    routes_admin,
    routes_knowledge,
    routes_owner,
    routes_self,
    routes_sessions,
    routes_workspaces,
    routes_world,
)
from .auth import ApiError, TokenRegistry, new_request_id
from .config import Settings
from .exporter import MemoryExporter
from .pipeline.archiver import EpisodeArchiver
from .pipeline.embedder import EmbeddingService
from .pipeline.fact_extractor import FactExtractor
from .pipeline.knowledge_distiller import KnowledgeDistiller
from .pipeline.knowledge_ingestor import KnowledgeIngestor
from .pipeline.llm_router import LLMRouter
from .pipeline.session_compressor import SessionCompressor
from .pipeline.workers import BackgroundSupervisor
from .retrieval import HybridRetriever
from .storage.agy_index import AgyIndex
from .storage.knowledge_store import KnowledgeStore
from .storage.owner_store import OwnerStore
from .storage.self_store import SelfStore
from .storage.session_store import SessionStoreManager
from .storage.sqlite_util import check_not_symlink
from .storage.workspace_store import WorkspaceStoreManager
from .storage.world_store import WorldStore
from .vault import Vault

log = logging.getLogger("hakimi_memory.app")


class MemoryService:
    """Top-level service container holding physically isolated Zone 2/1/0 stores and pipelines."""

    def __init__(
        self,
        settings: Settings,
        *,
        vault: Vault | None = None,
        embedder: EmbeddingService | None = None,
        llm_router: LLMRouter | None = None,
    ) -> None:
        self.s = settings
        enc_key = settings.effective_encryption_key
        if vault is not None:
            self.vault = vault
        elif enc_key:
            self.vault = Vault(enc_key)
        else:
            raise ValueError(
                "HAKIMI_MEMORY_ENCRYPTION_KEY (or HAKIMI_ENCRYPTION_KEY) must be configured."
            )

        self.owner = OwnerStore(settings, self.vault)
        self.self_store = SelfStore(settings, self.vault)
        self.world = WorldStore(settings, self.vault)
        self.sessions = SessionStoreManager(settings, self.vault)
        self.workspaces = WorkspaceStoreManager(settings, self.vault)
        self.knowledge = KnowledgeStore(settings, self.vault)
        self.embedder = embedder if embedder is not None else EmbeddingService(settings, self.owner)
        self.llm_router = llm_router if llm_router is not None else LLMRouter(settings)
        self.agy = AgyIndex(self.owner) if settings.agy_index_enabled else None
        self._warmup: asyncio.Task | None = None
        self.retriever = HybridRetriever(
            settings, self.owner, self.world, embedder=self.embedder, agy=self.agy
        )
        self.knowledge_ingestor = KnowledgeIngestor(settings, self.knowledge, self.embedder)
        self.knowledge_distiller = KnowledgeDistiller(
            settings, self.knowledge, self.llm_router, self.embedder
        )
        self.archiver = EpisodeArchiver(
            settings,
            self.owner,
            self.llm_router,
            self.embedder,
            knowledge_distiller=self.knowledge_distiller,
        )
        self.fact_extractor = FactExtractor(self.owner, self.llm_router, self.embedder)
        self.session_compressor = SessionCompressor(self.sessions, self.llm_router, self.embedder)
        self.exporter = MemoryExporter(
            settings, self.vault, self.owner, self.world, self_store=self.self_store
        )
        self.workers = BackgroundSupervisor(
            settings,
            self.owner,
            self.embedder,
            self.archiver,
            self.fact_extractor,
            self.exporter,
            agy=self.agy,
            session_compressor=self.session_compressor,
            workspaces=self.workspaces,
            knowledge=self.knowledge,
            self_store=self.self_store,
            world_store=self.world,
        )

    def initialize(self) -> None:
        self.owner.initialize()
        self.world.initialize()
        if self.s.self_db_path.exists() or self.s.self_db_path.is_symlink():
            self.self_store.initialize()
        if self.s.knowledge_enabled and (
            self.s.knowledge_db_path.exists() or self.s.knowledge_db_path.is_symlink()
        ):
            self.knowledge.initialize()
        check_not_symlink(self.s.sessions_dir, root=self.s.memory_data_dir)
        self.s.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.s.sessions_dir.chmod(0o700)
        except OSError:
            pass
        check_not_symlink(self.s.workspaces_dir, root=self.s.memory_data_dir)
        self.s.workspaces_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.s.workspaces_dir.chmod(0o700)
        except OSError:
            pass

    async def start(self) -> None:
        self.initialize()
        if self.agy is not None:
            await asyncio.to_thread(self.agy.refresh)
            self._warmup = asyncio.create_task(asyncio.to_thread(self.retriever.snapshot_stats))
        self.workers.start()

    async def close(self) -> None:
        await self.workers.stop()
        await self.archiver.close_reviews()
        if self._warmup is not None:
            await asyncio.gather(self._warmup, return_exceptions=True)
            self._warmup = None
        await self.retriever.aclose()
        self.retriever.invalidate()
        await self.embedder.close()
        await self.llm_router.close()


def create_app(
    settings: Settings | None = None,
    *,
    service: MemoryService | None = None,
) -> FastAPI:
    cfg = settings if settings is not None else Settings()
    svc = service if service is not None else MemoryService(cfg)
    registry = TokenRegistry.from_settings(cfg)

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.started_at = time.time()
        await svc.start()
        try:
            yield
        finally:
            await svc.close()

    docs_url = "/docs" if cfg.memory_docs_enabled else None
    redoc_url = "/redoc" if cfg.memory_docs_enabled else None
    openapi_url = "/openapi.json" if cfg.memory_docs_enabled else None

    app = FastAPI(
        title="Hakimi Memory Hub",
        version=__version__,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        lifespan=_lifespan,
    )
    app.state.settings = cfg
    app.state.service = svc
    app.state.token_registry = registry
    app.state.started_at = time.time()

    @app.middleware("http")
    async def _body_limit_and_request_id(request: Request, call_next):
        req_id = new_request_id()
        request.state.request_id = req_id
        max_bytes = cfg.memory_max_body_bytes
        if request.url.path == "/v1/knowledge/upload":
            max_bytes = max(max_bytes, int(cfg.knowledge_max_upload_bytes * 1.4) + 131072)
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "error": {
                                "code": "payload_too_large",
                                "message": f"Request body exceeds {max_bytes} bytes.",
                                "request_id": req_id,
                            }
                        },
                    )
            except ValueError:
                pass
        body = await request.body()
        if len(body) > max_bytes:
            return JSONResponse(
                status_code=413,
                content={
                    "error": {
                        "code": "payload_too_large",
                        "message": f"Request body exceeds {max_bytes} bytes.",
                        "request_id": req_id,
                    }
                },
            )
        response = await call_next(request)
        response.headers["X-Request-Id"] = req_id
        return response

    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        req_id = getattr(request.state, "request_id", new_request_id())
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.error_message,
                    "request_id": req_id,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        req_id = getattr(request.state, "request_id", new_request_id())
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "Request validation failed.",
                    "request_id": req_id,
                }
            },
        )

    app.include_router(routes_admin.router)
    app.include_router(routes_owner.router)
    app.include_router(routes_self.router)
    app.include_router(routes_world.router)
    app.include_router(routes_sessions.router)
    app.include_router(routes_workspaces.router)
    app.include_router(routes_knowledge.router)
    app.include_router(mcp_server.router)
    return app
