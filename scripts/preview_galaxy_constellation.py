"""Local-only dual-mode preview server for the Hakimi Memory Semantic Galaxy Inspector.

Modes (STRICTLY bound to 127.0.0.1):
  --mode proxy : Serves this worktree's inspector_ui/ directly (no-store + strict CSP)
                 and proxies ONLY safe read-only GET /api/* plus session-auth/search POSTs
                 to an upstream Inspector (default http://100.64.0.1:12151), rejecting all
                 other mutating methods with HTTP 403 {"error": "read_only_preview"}.
  --mode demo  : Seeds an isolated, 100% synthetic ~254-node multi-nebula SQLite database
                 under --data-dir (only if empty or --reset) and launches the official
                 create_inspector_app(settings) on 127.0.0.1:<port>.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import mimetypes
import os
import shutil
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import SecretStr

from hakimi_memory.app import MemoryService
from hakimi_memory.config import Settings
from hakimi_memory.inspector_app import CSP_HEADER, create_inspector_app
from hakimi_memory.vault import Vault, pack_semantic_vector

log = logging.getLogger("hakimi_memory.preview_galaxy")

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKTREE_UI_DIR = REPO_ROOT / "src" / "hakimi_memory" / "inspector_ui"
EMBEDDING_DIM = 768
DEMO_FERNET_KEY_FILENAME = ".demo_fernet.key"

_ALLOWED_PROXY_POST_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/auth/logout",
        "/api/debug/search",
    }
)
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
        "set-cookie",
        "cache-control",
    }
)
_MIME_OVERRIDES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------------------
# Security Helpers & Read-Only Proxy App
# ---------------------------------------------------------------------------


def validate_loopback_host(host: str) -> str:
    clean = str(host or "").strip()
    if clean != "127.0.0.1":
        raise ValueError(
            f"Preview server MUST bind strictly to 127.0.0.1 (refused host={clean!r})."
        )
    return clean


def strip_secure_from_set_cookie(cookie_header: str) -> str:
    """Remove the Secure flag so localhost HTTP preserves HttpOnly; SameSite=Strict; Path=/."""
    parts = [segment.strip() for segment in cookie_header.split(";")]
    filtered = [segment for segment in parts if segment and segment.lower() != "secure"]
    return "; ".join(filtered)


def _apply_preview_security_headers(response: Response) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = CSP_HEADER
    response.headers["Cache-Control"] = "no-store"
    return response


def _resolve_static_asset(static_root: Path, file_path: str) -> Path | None:
    if (
        not file_path
        or "\x00" in file_path
        or "\\" in file_path
        or file_path.startswith("/")
        or ".." in Path(file_path).parts
    ):
        return None
    candidate = static_root / file_path
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(static_root) or not resolved.is_file():
        return None
    cur = candidate
    while cur != static_root and cur != cur.parent:
        if cur.is_symlink():
            return None
        cur = cur.parent
    return resolved


def create_proxy_app(upstream: str, *, ui_dir: Path | None = None) -> FastAPI:
    """Serve worktree inspector_ui/ statically and proxy only safe read-only + auth APIs."""
    upstream_base = str(upstream).strip().rstrip("/")
    if not upstream_base.startswith(("http://", "https://")):
        raise ValueError(f"Invalid upstream URL: {upstream!r}")
    static_root = (Path(ui_dir) if ui_dir is not None else WORKTREE_UI_DIR).resolve()

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = httpx.AsyncClient(
            base_url=upstream_base,
            timeout=httpx.Timeout(30.0, connect=6.0),
            follow_redirects=False,
            trust_env=False,
        )
        app.state.upstream_client = client
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(
        title="Hakimi Galaxy Preview Proxy (Read-Only)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )

    @app.middleware("http")
    async def _preview_security_middleware(request: Request, call_next):
        response = await call_next(request)
        return _apply_preview_security_headers(response)

    @app.get("/", include_in_schema=False)
    async def index_shell() -> Response:
        index_path = static_root / "index.html"
        if index_path.is_file() and not index_path.is_symlink():
            html = await asyncio.to_thread(index_path.read_text, encoding="utf-8")
            return HTMLResponse(content=html, status_code=200)
        return HTMLResponse(
            content="<!doctype html><html><body><h1>Inspector UI not found</h1></body></html>",
            status_code=404,
        )

    @app.get("/static/{file_path:path}", include_in_schema=False)
    async def static_asset(file_path: str) -> Response:
        resolved = _resolve_static_asset(static_root, file_path)
        if resolved is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        media = _MIME_OVERRIDES.get(resolved.suffix.lower())
        if media is None:
            guessed, _ = mimetypes.guess_type(str(resolved))
            media = guessed or "application/octet-stream"
        return FileResponse(resolved, media_type=media)

    @app.api_route(
        "/api/{api_path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    async def proxy_api(api_path: str, request: Request) -> Response:
        full_path = f"/api/{api_path}"
        method = request.method.upper()
        is_allowed = method in {"GET", "HEAD"} or (
            method == "POST" and full_path in _ALLOWED_PROXY_POST_PATHS
        )
        if not is_allowed:
            return JSONResponse({"error": "read_only_preview"}, status_code=403)

        fwd_headers: dict[str, str] = {}
        for header_name in ("cookie", "authorization", "content-type", "accept"):
            val = request.headers.get(header_name)
            if val is not None:
                fwd_headers[header_name] = val

        body = await request.body() if method == "POST" else None
        target = full_path
        if request.url.query:
            target = f"{full_path}?{request.url.query}"

        client: httpx.AsyncClient = request.app.state.upstream_client
        try:
            upstream_resp = await client.request(
                method,
                target,
                headers=fwd_headers,
                content=body,
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": "upstream_unavailable", "detail": str(exc)},
                status_code=502,
            )

        out_headers: dict[str, str] = {}
        for k, v in upstream_resp.headers.items():
            if k.lower() in _HOP_BY_HOP_HEADERS:
                continue
            out_headers[k] = v

        response = Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=out_headers,
        )
        for raw_cookie in upstream_resp.headers.get_list("set-cookie"):
            cleaned = strip_secure_from_set_cookie(raw_cookie)
            if cleaned:
                response.headers.append("set-cookie", cleaned)
        return response

    @app.api_route(
        "/{other_path:path}",
        methods=["POST", "PUT", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    async def block_other_mutations(other_path: str) -> Response:
        del other_path
        return JSONResponse({"error": "read_only_preview"}, status_code=403)

    return app


# ---------------------------------------------------------------------------
# Synthetic Multi-Nebula Demo Database Seeder (100% Synthetic, Zero Secrets)
# ---------------------------------------------------------------------------


def load_or_create_demo_key(data_dir: Path) -> str:
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    key_path = data_dir / DEMO_FERNET_KEY_FILENAME
    if key_path.is_symlink():
        raise ValueError(f"Refusing symlinked demo key file: {key_path}")
    if key_path.is_file():
        existing = key_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    new_key = Vault.generate_key()
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(new_key + "\n")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return new_key


def build_demo_settings(
    data_dir: Path,
    *,
    demo_token: str = "galaxy-preview",
    host: str = "127.0.0.1",
    port: int = 18152,
) -> Settings:
    clean_host = validate_loopback_host(host)
    resolved_dir = Path(data_dir).resolve()
    key = load_or_create_demo_key(resolved_dir)
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        memory_data_dir=resolved_dir,
        memory_encryption_key=SecretStr(key),
        encryption_key=SecretStr(""),
        inspector_enabled=True,
        inspector_host=clean_host,
        inspector_port=int(port),
        inspector_token=SecretStr(str(demo_token)),
        token_admin=SecretStr(""),
        background_workers_enabled=False,
        vertex_enabled=False,
        hermes_base_url="",
        hermes_isolated_base_url="",
        gdrive_export_enabled=False,
        agy_index_enabled=False,
        conversation_summary_turns=0,
        sqlite_durable=False,
    )


def _wipe_demo_storage(data_dir: Path) -> None:
    if not data_dir.exists():
        return
    for name in (
        "owner.sqlite3",
        "owner.sqlite3-wal",
        "owner.sqlite3-shm",
        "world.sqlite3",
        "world.sqlite3-wal",
        "world.sqlite3-shm",
    ):
        target = data_dir / name
        if target.exists() and not target.is_symlink():
            target.unlink()
    for subdir in ("sessions", "workspaces"):
        subpath = data_dir / subdir
        if subpath.is_dir() and not subpath.is_symlink():
            shutil.rmtree(subpath)


def _demo_topic_specs() -> list[dict[str, Any]]:
    """Return 7 synthetic semantic topic clusters with realistic domain facts & dialogues."""
    return [
        {
            "slug": "hakimi_memory",
            "title": "Hakimi Memory 星枢",
            "tag": "hakimi-memory",
            "source": "antigravity_mac",
            "entities": ["DX4600", "SQLite FTS5", "双时态事实演进", "Inspector 星图"],
            "fact_templates": [
                (
                    "DX4600 中心记忆库架构",
                    (
                        "将统一记忆中枢部署于 DX4600 本地节点，所有"
                        " Zone 2 事实与原话库采用 Fernet 加密存储。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "DX4600 零明文落盘约束",
                    (
                        "DX4600 上的 owner.sqlite3 仅存密文载荷"
                        "与摘要索引，内存检索快照绝不落盘明文。"
                    ),
                    "fact",
                    0,
                    True,
                ),
                (
                    "DX4600 冷备校验周期",
                    "DX4600 每日凌晨执行 VACUUM 加密快照并通过只读完整性巡检确认数据库健康。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "DX4600 端口隔离原则",
                    "主客户端记忆接口与 Inspector 体检星图严格分端口监听，保障最小权限边界。",
                    "decision",
                    0,
                    True,
                ),
                (
                    "DX4600 会话首轮延迟预算",
                    (
                        "针对 DX4600 局域网与 Mesh 链路将查询向量预"
                        "算调整为 850ms，兼顾语义召回与秒级响应。"
                    ),
                    "decision",
                    0,
                    False,
                ),
                (
                    "SQLite FTS5 中文分词快照",
                    (
                        "在内存中构建 SQLite FTS5 虚拟表并注入 C"
                        "JK 二元组词项，实现毫秒级混合词汇召回。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "SQLite FTS5 长度衰减校准",
                    (
                        "引入类 BM25 长度阻尼与高频虚词降权，避"
                        "免长对话原话在 SQLite FTS5 打分中虚高。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "SQLite FTS5 增量热更新",
                    (
                        "监听 meta_state 游标变化按需刷新 SQLit"
                        "e FTS5 内存快照，避免每次查询重建全表。"
                    ),
                    "fact",
                    1,
                    True,
                ),
                (
                    "SQLite FTS5 零阻塞只读连接",
                    "启用 WAL 模式让 Inspector 的 SQLite FTS5 诊断读取与前台写入并发互不阻塞。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "SQLite FTS5 向量混合重排",
                    (
                        "将 768 维语义余弦与 SQLite FTS5 词法覆"
                        "盖按 0.78/0.22 权重融合并平滑饱和校准。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "双时态事实演进字段规范",
                    (
                        "每条语义事实维护 valid_from、valid_unti"
                        "l 与 superseded_by，完整保留历史时间线。"
                    ),
                    "decision",
                    2,
                    True,
                ),
                (
                    "双时态事实演进取代审计",
                    (
                        "新决策覆盖旧事实时通过双时态事实演进自"
                        "动建立 supersedes 有向边而不物理删除。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "双时态事实演进时间旅行",
                    "支持按 as_of 时间戳回放任意历史切片，清晰对比旧偏好与当前有效结论。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "双时态事实演进冲突体检",
                    (
                        "体检引擎结合单值属性与状态极性信号识别"
                        "潜在矛盾，辅助人工确认双时态事实演进。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "双时态事实演进证据溯源",
                    "每条演进后的核心事实都绑定不可变 Layer 0 原话证据，确保回溯可验证。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "Inspector 星图语义星云布局",
                    (
                        "Inspector 星图基于 2D 语义流形坐标组织话"
                        "题星云与实体星系，彻底取代机械同心圆。"
                    ),
                    "milestone",
                    3,
                    True,
                ),
                (
                    "Inspector 星图双黑洞核心",
                    "Inspector 星图将 BOISER 与哈基米渲染为双生视界黑洞核心，点击触发引力流线。",
                    "milestone",
                    3,
                    True,
                ),
                (
                    "Inspector 星图分级细节 LOD",
                    (
                        "缩放 Inspector 星图时按宏观星云、中观实体"
                        "太阳系、微观事实与原话卫星渐进显示标签。"
                    ),
                    "decision",
                    3,
                    False,
                ),
                (
                    "Inspector 星图复古星图浅色主题",
                    (
                        "Inspector 星图浅色模式采用雕版双星食星盘"
                        "风格与羊皮纸高对比配色，适配打印审阅。"
                    ),
                    "preference",
                    3,
                    True,
                ),
                (
                    "Inspector 星图零泄漏脱敏协议",
                    (
                        "topic_map 仅输出紧凑 4 位小数 2D 坐标与"
                        "亲和矩阵，绝不序列化 768 维原始向量。"
                    ),
                    "decision",
                    3,
                    False,
                ),
                (
                    "Inspector 星图双模式本地预览",
                    (
                        "提供只读反代与合成星系双模式本地预览脚"
                        "本，安全验证视觉效果而不触碰线上数据。"
                    ),
                    "milestone",
                    3,
                    True,
                ),
            ],
            "superseded": (
                "Inspector 星图旧版同心轨布局",
                "早期 Inspector 星图按节点类型排布固定同心圆环，导致相关实体与事实被迫分散。",
                "Inspector 星图语义星云布局",
                3,
            ),
            "conversation": [
                (
                    "我们把 Inspector 星图从同心圆改造成按语义星云和实体太阳系分布吧。",
                    (
                        "好主意，这样 DX4600 和 SQLite FTS5 相关事"
                        "实会自然聚在同一个星云里，视觉清爽很多。"
                    ),
                ),
                (
                    "双时态事实演进的旧版本也要能在时间轴上滑出来看。",
                    "收到，保留 supersedes 有向演进边并按 valid_from 映射时间范围。",
                ),
                (
                    "前端渲染记得保持严格 CSP，不要引入任何外部 CDN。",
                    "完全遵循本地 Canvas 2D 绘制和纯 ES 模块化架构，零外部脚本依赖。",
                ),
                (
                    "给 topic_layout 加上 2D SVD 流形坐标，但不要泄漏原始向量。",
                    "明白，只输出四位小数 topic_coords、topic_affinity 和 node_coords。",
                ),
                (
                    "本地再配一个只读代理和合成星系预览脚本方便验收。",
                    "安排好了，严格绑定 127.0.0.1，只读反代拒绝一切写操作。",
                ),
            ],
            "note": (
                "hakimi-memory-galaxy-architecture",
                "Hakimi Memory 星枢架构手记",
                "architecture",
                (
                    "记录 DX4600 中心记忆库、SQLite FTS5 混合"
                    "检索引擎、双时态事实演进与 Inspector 星图"
                    "语义流形布局的整体设计决策与性能约束。"
                ),
            ),
        },
        {
            "slug": "antigravity_ramdisk",
            "title": "Antigravity & RamDisk",
            "tag": "antigravity",
            "source": "antigravity_mac",
            "entities": ["Antigravity", "RamDisk.app", "memory-keeper", "temp-workspace"],
            "fact_templates": [
                (
                    "Antigravity 多代理协同流程",
                    (
                        "在 Antigravity 中按职责拆分并行工作区子代"
                        "理，互不重叠文件边界并由验收代理统一合入。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "Antigravity 执行阶段模型继承",
                    (
                        "Antigravity 编排器切入执行阶段后再派发子"
                        "代理并留空模型参数，自然继承执行器配置。"
                    ),
                    "decision",
                    0,
                    False,
                ),
                (
                    "Antigravity 技能按需加载",
                    (
                        "通过 SKILL.md 声明式目录组织专项能力，A"
                        "ntigravity 仅在命中任务场景时加载细则。"
                    ),
                    "fact",
                    0,
                    True,
                ),
                (
                    "Antigravity 轻量本地测试规范",
                    (
                        "在轻薄笔记本开发 Antigravity 任务时只跑"
                        "定向单元测试，避免全量基准扫描占满风扇。"
                    ),
                    "preference",
                    0,
                    True,
                ),
                (
                    "Antigravity 独立工作树预览",
                    (
                        "重大界面改版在 Antigravity 隔离 git wo"
                        "rktree 中集成验收，确保主分支保持干净。"
                    ),
                    "decision",
                    0,
                    False,
                ),
                (
                    "RamDisk.app 高速临时卷用途",
                    (
                        "使用 RamDisk.app 挂载内存盘存放构建缓存、热"
                        "态索引与临时交接总线，显著减少 SSD 擦写。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "RamDisk.app 路径降级容错",
                    "所有依赖 RamDisk.app 的脚本在内存盘未挂载时自动平滑回退到本地安全临时目录。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "RamDisk.app 预览数据隔离",
                    "合成演示数据库与浏览器截图缓存优先放在临时卷或 RamDisk.app 空间，重启即净。",
                    "preference",
                    1,
                    False,
                ),
                (
                    "RamDisk.app 零持久化敏感约束",
                    "RamDisk.app 仅承载可再生运行态文件，长期核心记忆仍以加密数据库为准。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "RamDisk.app 吞吐优化",
                    (
                        "将频繁读写的轻量 SQLite WAL 临时状态置"
                        "于 RamDisk.app 后响应延迟稳定在毫秒级。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "memory-keeper 钩子自动捕获",
                    (
                        "memory-keeper 通过本地生命周期 Hook 在"
                        "毫秒级捕获关键对话并同步到星枢记忆库。"
                    ),
                    "fact",
                    2,
                    True,
                ),
                (
                    "memory-keeper 首轮上下文注入",
                    (
                        "会话启动时 memory-keeper 按剩余截止时间动"
                        "态计算查询向量预算，优先命中热语义召回。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "memory-keeper 纯标准库客户端",
                    (
                        "Mac 端 memory-keeper 客户端保持 Python "
                        "3.9 零三方依赖，直接兼容系统自带解释器。"
                    ),
                    "decision",
                    2,
                    False,
                ),
                (
                    "memory-keeper 离线三级兜底",
                    "当远程星枢离线时 memory-keeper 自动切换本地只读热缓存，不阻塞正常开发。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "memory-keeper 屏蔽预热策略",
                    (
                        "memory-keeper 遇到慢速冷启动向量请求时快"
                        "速回退词法召回，同时后台完成缓存预热。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "temp-workspace 路径租约协议",
                    (
                        "开工前先查询 temp-workspace brief 确认活跃"
                        "路径租约，严禁修改其他代理锁定中的文件。"
                    ),
                    "decision",
                    3,
                    True,
                ),
                (
                    "temp-workspace 交接卡片规范",
                    (
                        "跨工具协同开发遵循 temp-workspace 的 c"
                        "laim、post、release 三步交接卡片流程。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "temp-workspace 内存盘存储后端",
                    (
                        "temp-workspace 优先在 RamDisk.app 上维护"
                        "轻量交接总线，实现零磁盘抖动的多端同步。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "temp-workspace 高信号变更摘要",
                    (
                        "每次部署或架构调整后在 temp-workspace 留存"
                        "简短交接卡片，帮助下个会话秒级对齐现状。"
                    ),
                    "preference",
                    3,
                    True,
                ),
                (
                    "temp-workspace 仓库命名空间隔离",
                    "temp-workspace 按 Git 仓库规范名隔离各项目的租约和历史卡片，互不串扰。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "Antigravity 与 memory-keeper 联动",
                    "Antigravity 开发会话通过 memory-keeper 自动关联项目实体与历史踩坑记录。",
                    "fact",
                    0,
                    True,
                ),
            ],
            "superseded": (
                "memory-keeper 旧版 450ms 超时预算",
                "早期 memory-keeper 使用固定 450ms 嵌入超时，跨网段冷启动偶发直接取消请求。",
                "memory-keeper 首轮上下文注入",
                2,
            ),
            "conversation": [
                (
                    "开工前先看一下 temp-workspace brief 有没有冲突租约。",
                    (
                        "已检查 RamDisk.app 上的 temp-workspace "
                        "总线，目前零活跃冲突租约，可以安全开发。"
                    ),
                ),
                (
                    "memory-keeper 的首轮查询预算调到 850ms 后感觉顺滑多了。",
                    "是的，加上后台 shielded 缓存预热后，第二次会话几乎瞬时命中语义结果。",
                ),
                (
                    "把大体积临时构建缓存继续留在 RamDisk.app 上吧。",
                    "没问题，Antigravity 工作树里跑轻量定向测试也非常安静省电。",
                ),
                (
                    "记得让所有预览脚本保持工作树独立，别动 main 分支。",
                    "严格遵守隔离 worktree 约束，验收通过前 main 保持一字不改。",
                ),
            ],
            "note": (
                "antigravity-ramdisk-workflow",
                "Antigravity 与 RamDisk 本地研发流",
                "code",
                "梳理 Antigravity 多代理工作树、RamDisk.app 临时卷、memory-keeper 客户端钩子"
                "以及 temp-workspace 路径租约协同规范。",
            ),
        },
        {
            "slug": "hakimi_surf_gateway",
            "title": "Hakimi Surf 网关",
            "tag": "hakimi-surf",
            "source": "hakimi_surf",
            "entities": ["hakimi-surf", "Gemini 4 Helium", "tencent-cloud-KR", "OneBot"],
            "fact_templates": [
                (
                    "hakimi-surf 统一多端消息网关",
                    "hakimi-surf 统一承接私聊与群聊多端消息事件，将记忆读写路由至中心星枢服务。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "hakimi-surf 区域隐私硬隔离",
                    (
                        "hakimi-surf 严格区分 Zone 2 私人主脑与 Z"
                        "one 1 群聊会话库，群聊永不穿透私人记忆。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "hakimi-surf 凭证完全脱敏",
                    "hakimi-surf 日志与记忆写入路径内置凭证过滤规则，杜绝敏感串进入事件账本。",
                    "decision",
                    0,
                    False,
                ),
                (
                    "hakimi-surf 开发手册先行规范",
                    "对 hakimi-surf 执行任何重构或部署前必须先核对开发手册并合批远程只读检查。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "hakimi-surf 弹性重试与降级",
                    "上游模型超时或限流时 hakimi-surf 自动指数退避并平滑回退备用推理通道。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Gemini 4 Helium 实时对话主力",
                    (
                        "在 hakimi-surf 日常高并发轻交互通道选用 "
                        "Gemini 4 Helium 以获得低延迟与自然语气。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "Gemini 4 Helium 流式首字优化",
                    "结合上下文摘要裁剪使 Gemini 4 Helium 首字响应稳定保持在亚秒级体验。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "Gemini 4 Helium 工具调用封装",
                    "为 Gemini 4 Helium 提供结构化记忆检索与天气查询工具，避免冗长自由文本解析。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "Gemini 4 Helium 人设双形态切换",
                    (
                        "闲聊陪伴场景保持活泼软萌，切换到代码与排查"
                        "模式时 Gemini 4 Helium 自动转为干练专业。"
                    ),
                    "preference",
                    1,
                    True,
                ),
                (
                    "Gemini 4 Helium 令牌成本控制",
                    "通过历史窗口压缩与热缓存复用显著降低 Gemini 4 Helium 长对话上下文消耗。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "tencent-cloud-KR 跨境中继节点",
                    "hakimi-surf 网关核心服务托管于 tencent-cloud-KR，具备稳定的国际直连链路。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "tencent-cloud-KR 单命令合批巡检",
                    (
                        "排查 tencent-cloud-KR 进程、日志与磁盘"
                        "状态时合并为单条只读命令拉取全部结果。"
                    ),
                    "preference",
                    2,
                    False,
                ),
                (
                    "tencent-cloud-KR Mesh 加密回源",
                    (
                        "tencent-cloud-KR 通过私有 Mesh 隧道安全"
                        "访问 DX4600 记忆星枢，不暴露公网端口。"
                    ),
                    "decision",
                    2,
                    True,
                ),
                (
                    "tencent-cloud-KR 守护进程自愈",
                    "借助 systemd 守护与健康探针确保 tencent-cloud-KR 网关异常退出后秒级拉起。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "tencent-cloud-KR 滚动热更新脚本",
                    "部署前先做语法检查与配置校验，再在 tencent-cloud-KR 执行平滑重启减少断连。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "OneBot 协议双向适配层",
                    "hakimi-surf 通过 OneBot WebSocket 适配层收发消息段、图片与引用回复事件。",
                    "fact",
                    3,
                    True,
                ),
                (
                    "OneBot 群聊作用域规范",
                    (
                        "每条 OneBot 群聊消息按平台与群号映射为"
                        "独立 Zone 1 会话作用域，避免记忆串群。"
                    ),
                    "decision",
                    3,
                    False,
                ),
                (
                    "OneBot 断线指数重连机制",
                    "OneBot 链路闪断时自动心跳检测并按退避间隔恢复订阅，丢包事件进入缓冲队列。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "OneBot 富媒体消息安全转义",
                    "OneBot 适配器在入库前剥离冗余 CQ 控制码，仅保留可读纯文本与引用上下文。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "OneBot 频率节流保护",
                    "为 OneBot 群聊回复增加滑动窗口限频，防止群内刷屏触发高并发回复风暴。",
                    "decision",
                    3,
                    True,
                ),
                (
                    "hakimi-surf 远程语义记忆联动",
                    "hakimi-surf 与 DX4600 协同完成对话事件沉淀与跨端实时回忆。",
                    "milestone",
                    0,
                    True,
                ),
            ],
            "superseded": (
                "hakimi-surf 旧版轮询拉取模式",
                "早期 OneBot 适配采用 HTTP 短轮询拉取消息，空闲时段存在多余请求开销。",
                "OneBot 协议双向适配层",
                3,
            ),
            "conversation": [
                (
                    "tencent-cloud-KR 上的 hakimi-surf 网关最近连接 DX4600 稳吗？",
                    (
                        "非常稳定，Mesh 加密隧道延迟很平稳，One"
                        "Bot 心跳和 Gemini 4 Helium 响应都正常。"
                    ),
                ),
                (
                    "群聊那边一定保持 Zone 1 物理隔离，不能串到我们的私人小本本。",
                    "放心，OneBot 群聊只走独立会话库，权限令牌与私人 Zone 2 完全物理隔离。",
                ),
                (
                    "Gemini 4 Helium 闲聊语气和干活语气切换挺自然的。",
                    "嗯哼，写代码排查问题时切专业模式，平时聊天再切回软萌模式喵。",
                ),
                (
                    "以后巡检 tencent-cloud-KR 记得一条命令把服务状态和日志一起看。",
                    "记下啦，单条合批巡检既省往返时间也方便定位。",
                ),
            ],
            "note": (
                "hakimi-surf-gateway-ops",
                "Hakimi Surf 网关与 OneBot 运维记录",
                "code",
                "总结 hakimi-surf 在 tencent-cloud-KR 的部署架构、Gemini 4 Helium 推理路由"
                "及 OneBot 协议隔离与限频策略。",
            ),
        },
        {
            "slug": "sefa_fantasy_world",
            "title": "《Sefa》奇幻世界",
            "tag": "novel-sefa",
            "source": "antigravity_mac",
            "entities": ["Sefa", "1:20:240 货币体系", "火漆信匣", "小酒馆奇遇"],
            "fact_templates": [
                (
                    "Sefa 独立创作目录规范",
                    (
                        "奇幻长篇《Sefa》稿件独立存放在专用小说目"
                        "录并通过云端静默同步，不混入普通笔记。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "Sefa 低魔写实奇幻基调",
                    "《Sefa》世界观强调节制细腻的民俗风物与人性温度，避免廉价数值化设定。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "Sefa 章节时间线锚定表",
                    "《Sefa》每一卷维护季节、月相与旅途里程锚点，确保长线伏笔前后严丝合缝。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Sefa 多线视角群像结构",
                    "《Sefa》围绕边境商路、旧王城秘档与旅人见闻展开双线交织叙事。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "Sefa 地名与历法词表",
                    "统一整理《Sefa》各大领地音译、历法节气与商帮徽记，写作时直接查表对齐。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "1:20:240 货币体系换算基准",
                    (
                        "《Sefa》通行古典三阶币制：1 枚金币折合 20 枚"
                        "银币，1 枚银币折合 12 枚铜币（即 1:20:240）。"
                    ),
                    "decision",
                    1,
                    True,
                ),
                (
                    "1:20:240 货币体系日常物价锚",
                    (
                        "依据 1:20:240 货币体系设定一顿热汤面包约 3 铜"
                        "币，驿站单间过夜约 1 银币，保持经济真实感。"
                    ),
                    "fact",
                    1,
                    True,
                ),
                (
                    "1:20:240 货币体系商队汇票规则",
                    "大宗交易在 1:20:240 货币体系之外辅以商会火漆期票，降低长途押运贵金属风险。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "1:20:240 货币体系成色与剪边税",
                    (
                        "边境钱庄查验金币成色时按重量计价，在 1"
                        ":20:240 货币体系中制造生动的市井冲突。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "1:20:240 货币体系赏金阶梯",
                    "冒险委派按危险等级划分银币至金币赏格，使角色财务成长与剧情推进自然绑定。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "火漆信匣关键叙事道具",
                    "雕花铜锁火漆信匣串联起多封跨城密信，是推动《Sefa》前两卷主线的核心线索。",
                    "milestone",
                    2,
                    True,
                ),
                (
                    "火漆信匣纹章暗号设计",
                    "不同色泽的蜡封与压印纹章在火漆信匣中代表不同送信人与紧急等级。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "火漆信匣防篡改机关",
                    "火漆信匣夹层藏有细银丝与双层封蜡，一旦被第三方强拆就会留下不可逆断痕。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "火漆信匣与旧档对照",
                    "主角核对火漆信匣内泛黄羊皮纸笔迹，首次揭开十年前边境商路断绝的真相。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "火漆信匣手绘道具氛围",
                    "以暖琥珀烛光、深绯蜡印和旧黄铜质感塑造火漆信匣的视觉记忆点。",
                    "preference",
                    2,
                    False,
                ),
                (
                    "小酒馆奇遇开篇场景调度",
                    (
                        "雨夜边境小酒馆奇遇作为群像交汇舞台，用"
                        "壁炉火光、麦酒香气与窃窃私语铺陈悬念。"
                    ),
                    "milestone",
                    3,
                    True,
                ),
                (
                    "小酒馆奇遇人物登场节奏",
                    "在小酒馆奇遇中通过一笔找零争执自然引出 1:20:240 货币体系与关键配角性格。",
                    "fact",
                    3,
                    True,
                ),
                (
                    "小酒馆奇遇传闻收集网",
                    "老酒保与过路吟游诗人在小酒馆奇遇中提供真假参半的商道情报，留下多处暗线。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "小酒馆奇遇氛围听觉描写",
                    "运用檐下雨滴、木门风铃与木凳拖曳声增强小酒馆奇遇的临场节奏感。",
                    "preference",
                    3,
                    False,
                ),
                (
                    "小酒馆奇遇密信交接桥段",
                    "灰袍信使趁酒馆喧闹将火漆信匣悄然换至主角行囊，引爆后续追查篇。",
                    "fact",
                    3,
                    True,
                ),
                (
                    "Sefa 细纲润色共识",
                    "撰写《Sefa》正文前先过一遍人物动机与风物细节，保持节奏克制有余韵。",
                    "preference",
                    0,
                    True,
                ),
            ],
            "superseded": (
                "Sefa 早期十进制金币草案",
                (
                    "最初构思《Sefa》采用简单 1:100 十进制币制"
                    "，后来为增强中世纪商贸质感改为 1:20:240。"
                ),
                "1:20:240 货币体系换算基准",
                1,
            ),
            "conversation": [
                (
                    "《Sefa》的货币还是用古典 1:20:240 货币体系最有中世纪商旅味道。",
                    "赞同！1 金币换 20 银币、1 银币换 12 铜币，在小酒馆奇遇里算账都很有画面感。",
                ),
                (
                    "第一卷开篇就定在雨夜小酒馆奇遇，顺手埋下火漆信匣的伏笔。",
                    "好有氛围！壁炉暖光映着深绯色火漆印章，神秘信使擦肩换包的画面立刻立住了。",
                ),
                (
                    "一碗炖肉热汤配黑麦面包定 3 铜币，旅店单间 1 银币，物价表记下来。",
                    "已经整理进《Sefa》物价锚点，后面写商队补给和悬赏金额都会严格对齐。",
                ),
                (
                    "火漆信匣的夹层加个细银丝防拆机关，让主角看出被人动过手脚。",
                    "妙极了！这种细节伏笔特别符合低魔写实奇幻的推演感。",
                ),
            ],
            "note": (
                "sefa-worldbuilding-bible",
                "《Sefa》奇幻世界观与物价设定集",
                "idea",
                "收录《Sefa》1:20:240 货币体系换算、火漆信匣纹章谱系以及雨夜小酒馆奇遇"
                "章节场景调度与伏笔清单。",
            ),
        },
        {
            "slug": "whu_thesis",
            "title": "WHU 毕业论文",
            "tag": "thesis",
            "source": "antigravity_mac",
            "entities": ["InSituAVE", "盲审修订", "LaTeX 排版", "实验账本"],
            "fact_templates": [
                (
                    "InSituAVE 核心研究问题定义",
                    (
                        "毕业论文围绕 InSituAVE 任务设计跨模态原位"
                        "属性抽取框架，兼顾复杂版式与噪声鲁棒性。"
                    ),
                    "milestone",
                    0,
                    True,
                ),
                (
                    "InSituAVE 多粒度对齐模块",
                    (
                        "InSituAVE 模型引入视觉区域与文本槽位双"
                        "向注意力对齐，在长尾属性上显著提升 F1。"
                    ),
                    "fact",
                    0,
                    False,
                ),
                (
                    "InSituAVE 消融实验矩阵",
                    (
                        "完成 InSituAVE 三个关键组件的逐项消融，"
                        "验证每个模块对精确率与召回率的独立贡献。"
                    ),
                    "fact",
                    0,
                    True,
                ),
                (
                    "InSituAVE 误差案例归类",
                    (
                        "将 InSituAVE 典型错例分为遮挡截断、近义"
                        "单位换算与多目标歧义三类进行定性剖析。"
                    ),
                    "fact",
                    0,
                    False,
                ),
                (
                    "InSituAVE 推理吞吐评测",
                    "补充 InSituAVE 参数量、显存占用与单样本延迟曲线，回应工程部署可行性关切。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "盲审修订意见逐条响应表",
                    (
                        "建立盲审修订逐条对照清单，按创新性阐述、"
                        "实验完备性与文字规范三个维度逐项闭环。"
                    ),
                    "milestone",
                    1,
                    True,
                ),
                (
                    "盲审修订补充显著性检验",
                    "针对盲审修订建议补充多种子均值标准差与配对检验，夯实实验结论统计说服力。",
                    "decision",
                    1,
                    True,
                ),
                (
                    "盲审修订相关工作重写",
                    (
                        "按时间脉络与方法范式重组相关工作章节，清"
                        "晰划定 InSituAVE 与前沿基线的差异边界。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "盲审修订符号体系一致性检查",
                    "通篇核对公式变量大小写与下标定义，消除盲审修订指出的两处记号复用问题。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "盲审修订答辩自查要点",
                    "结合盲审修订记录提炼 12 个高频答辩追问与精炼应答要点，方便预答辩演练。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "LaTeX 排版学校学位模板规范",
                    "严格按照学位论文 LaTeX 排版模板配置页眉页脚、中英双语摘要与三线表样式。",
                    "decision",
                    2,
                    True,
                ),
                (
                    "LaTeX 排版矢量插图标准",
                    (
                        "全部架构图与折线图采用 PDF/SVG 矢量格式"
                        "插入 LaTeX 排版，确保放大印刷无锯齿。"
                    ),
                    "preference",
                    2,
                    False,
                ),
                (
                    "LaTeX 排版 BibTeX 文献校验",
                    (
                        "清理 BibTeX 条目中缺失卷期页码与大小写漂"
                        "移问题，保证 LaTeX 排版参考文献零告警。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "LaTeX 排版浮动体位置精调",
                    "调整图表宽度比例与段落衔接，解决 LaTeX 排版中跨页大留白与图表漂移。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "LaTeX 排版双编译自动化",
                    "配置 XeLaTeX 与 BibTeX 一键构建流程并校验交叉引用与目录页码完全同步。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "实验账本结构化登记规范",
                    (
                        "每轮训练的超参、随机种子、数据集切片与指"
                        "标全部写入实验账本，杜绝口头记忆偏差。"
                    ),
                    "decision",
                    3,
                    True,
                ),
                (
                    "实验账本图表溯源编号",
                    "论文正文每张结果表在实验账本中均绑定唯一实验编号与复现脚本路径。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "实验账本基线复现记录",
                    "完整记录开源基线在统一评测协议下的复现分数，确保实验账本对比绝对公平。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "实验账本异常波动复盘",
                    "在实验账本中标注学习率预热过短引起的收敛抖动及修复后的平稳曲线。",
                    "fact",
                    3,
                    False,
                ),
                (
                    "实验账本最终定稿冻结",
                    "定稿前将实验账本全部核心指标与 LaTeX 排版表格数值执行自动化交叉核验。",
                    "milestone",
                    3,
                    True,
                ),
                (
                    "WHU 毕业论文正式审校语气",
                    "论文修改与答辩材料撰写保持学术严谨、措辞克制、论据闭环的专业风格。",
                    "preference",
                    1,
                    True,
                ),
            ],
            "superseded": (
                "InSituAVE 初稿单种子评估表",
                (
                    "论文初稿仅报告单一随机种子实验结果，盲审"
                    "修订阶段已升级为多种子统计均值与标准差。"
                ),
                "盲审修订补充显著性检验",
                1,
            ),
            "conversation": [
                (
                    "盲审修订意见回来了，重点要补 InSituAVE 的多种子显著性检验和相关工作梳理。",
                    (
                        "收到，我们按实验账本逐条核对随机种子，并"
                        "把对比表格同步更新到 LaTeX 排版源码里。"
                    ),
                ),
                (
                    "第三章公式里有两处下标混用了，一起统一符号表吧。",
                    "好的，我把全章矩阵与索引符号列成对照表，统一修订后再编译检查零 warning。",
                ),
                (
                    "LaTeX 排版的架构图全部导出高清矢量 PDF，打印版不能糊。",
                    "明白，同时顺手修一下第四章三线表跨页留白，让版面更紧凑利落。",
                ),
                (
                    "所有新跑出来的数字记得回填实验账本，方便答辩随时翻查。",
                    "全部编号入账，确保正文图表与实验账本一字不差。",
                ),
            ],
            "note": (
                "whu-thesis-revision-ledger",
                "WHU 毕业论文盲审修订与实验账本",
                "thesis",
                "汇总 InSituAVE 消融矩阵、盲审修订逐条响应清单、LaTeX 排版校验项"
                "以及实验账本编号索引。",
            ),
        },
        {
            "slug": "blender_3d_mocap",
            "title": "Blender 3D 动捕",
            "tag": "video-to-3d",
            "source": "antigravity_mac",
            "entities": ["VGGT-1B", "GVHMR", "FK模型人", "RTX 5080"],
            "fact_templates": [
                (
                    "VGGT-1B 场景几何与相机估计",
                    (
                        "采用 VGGT-1B 从单目参考视频重建稠密场景"
                        "点云与帧级相机内外参，稳固三维空间基座。"
                    ),
                    "milestone",
                    0,
                    True,
                ),
                (
                    "VGGT-1B 地平面法向对齐",
                    "对 VGGT-1B 输出点云拟合主地面法向并校准世界坐标系，防止角色出现斜坡漂移。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "VGGT-1B 关键帧采样策略",
                    "结合镜头切点检测为 VGGT-1B 均匀采样关键帧，平衡显存占用与相机轨迹精度。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "VGGT-1B 尺度比例锚定",
                    (
                        "以人体身高先验与地面接触高度联合校准 VGGT"
                        "-1B 场景绝对尺度，对接 Blender 米制单位。"
                    ),
                    "decision",
                    0,
                    True,
                ),
                (
                    "VGGT-1B 镜头畸变补偿",
                    "在 VGGT-1B 焦距估计后核对参考画面边缘透视，减少长焦与广角切换时的视差误差。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "GVHMR 统一人体三维动捕",
                    "使用 GVHMR 直接输出重力对齐的世界坐标系 SMPL-X 动作序列，显著抑制滑步问题。",
                    "milestone",
                    1,
                    True,
                ),
                (
                    "GVHMR 双向追踪人物锁定",
                    (
                        "上游先以姿态检测与分割双向追踪稳定锁定多"
                        "角色 ID，再分段送入 GVHMR 解算三维姿态。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "GVHMR 足部接触平滑滤波",
                    "针对 GVHMR 快速转身与起跳帧施加低通平滑与脚底接地约束，消除高频抖动。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "GVHMR 遮挡片段姿态补全",
                    "在人物半身出画或短暂遮挡时结合 GVHMR 时序先验保持脊柱与髋部运动连贯。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "GVHMR 世界根轨迹融合",
                    "将 GVHMR 根位移与 VGGT-1B 相机运动统一至同一世界原点，保证画面叠合精准。",
                    "decision",
                    1,
                    False,
                ),
                (
                    "FK模型人 骨骼重定向管线",
                    (
                        "将 GVHMR 关节旋转精确重定向至 FK模型人.bl"
                        "end 标准骨架，保留干净的动画师可编辑曲线。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "FK模型人 轴向与初始姿态校准",
                    "对齐 FK模型人 局部骨骼轴向与 Rest Pose 偏移，避免肩部与手腕出现万向锁翻转。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "FK模型人 原生 24fps 质检视图",
                    (
                        "导出 FK模型人 叠加参考视频的原生 24fps 慢放"
                        "与四视图接触表，执行 A/B/C/D 四关视觉复核。"
                    ),
                    "decision",
                    2,
                    True,
                ),
                (
                    "FK模型人 多角色颜色编码",
                    "多人物镜头中为每个 FK模型人 赋予高辨识度材质标识，便于逐帧审计站位与朝向。",
                    "preference",
                    2,
                    False,
                ),
                (
                    "FK模型人 关键帧覆盖微调",
                    (
                        "视觉质检发现穿模或重心偏移时通过参数化覆"
                        "写脚本微调 FK模型人 并立即重渲染复验。"
                    ),
                    "fact",
                    2,
                    False,
                ),
                (
                    "RTX 5080 远程算力渲染节点",
                    (
                        "视频转三维 Blocking 推理与 30Mbps CBR 质检"
                        "渲染全部调度至搭载 RTX 5080 的工作站执行。"
                    ),
                    "decision",
                    3,
                    True,
                ),
                (
                    "RTX 5080 半精度加速配置",
                    (
                        "在 RTX 5080 上启用 BF16 推理与异步视频编"
                        "码，单段 10 秒镜头全流程控制在数分钟内。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "RTX 5080 Blender 无头渲染参数",
                    (
                        "利用 RTX 5080 OptiX 后端运行无头 Blender "
                        "渲染，输出 11 项质检指标与高码率对比视频。"
                    ),
                    "fact",
                    3,
                    True,
                ),
                (
                    "RTX 5080 显存分阶段释放",
                    (
                        "在 VGGT-1B、追踪器与 GVHMR 阶段间显式清理"
                        " CUDA 缓存，保障 RTX 5080 长序列稳定运行。"
                    ),
                    "fact",
                    3,
                    False,
                ),
                (
                    "RTX 5080 质检产物自动回传",
                    (
                        "RTX 5080 渲染完成后仅回传压缩接触表与关"
                        "键审核片段，节约局域网传输与审阅时间。"
                    ),
                    "preference",
                    3,
                    False,
                ),
                (
                    "Blender 3D 动捕零 JSON 管线原则",
                    (
                        "整套视频转三维 Blocking 坚持统一数据流与"
                        "可视化闸门复核，拒绝手工拼接零散脚本。"
                    ),
                    "decision",
                    2,
                    True,
                ),
            ],
            "superseded": (
                "Blender 动捕旧版 1fps 抽帧审阅",
                (
                    "早期仅以 1fps 抽帧检查 FK模型人 动作容易漏"
                    "掉瞬时穿模，现已升级原生 24fps 慢放质检。"
                ),
                "FK模型人 原生 24fps 质检视图",
                2,
            ),
            "conversation": [
                (
                    "这段参考视频走 VGGT-1B 加 GVHMR 放到 RTX 5080 上跑一遍 Blocking。",
                    "收到！先让 VGGT-1B 估计相机与地平面，再跑 GVHMR 动捕并重定向到 FK模型人。",
                ),
                (
                    "质检一定用原生 24fps 慢放和接触表，1fps 根本看不出脚底滑步。",
                    "明白，渲染 30Mbps CBR 叠加视图后直接走 Gate A 到 D 逐关核查。",
                ),
                (
                    "地平面倾角稍微偏了 2 度，用覆盖脚本微调完再重出四视图。",
                    "已修正地面法向并校准 FK模型人 脚底接触高度，正在 RTX 5080 上复渲。",
                ),
                (
                    "效果很稳，骨骼曲线很干净，动画师可以直接二次精修。",
                    "太棒了，最终 .blend 工程与质检片已归档完好。",
                ),
            ],
            "note": (
                "blender-mocap-v4-pipeline",
                "Blender 3D 视频动捕与四关质检手册",
                "research",
                "记录 VGGT-1B 场景重建、GVHMR 统一人体动捕、FK模型人 骨骼重定向"
                "以及 RTX 5080 30Mbps CBR 质检渲染流程。",
            ),
        },
        {
            "slug": "mc_shelter_build",
            "title": "MC 庇护所建造",
            "tag": "minecraft",
            "source": "qq_private",
            "entities": ["Minecraft", "安全庇护所", "食物储物区"],
            "fact_templates": [
                (
                    "Minecraft 生存开荒节奏规划",
                    "进入新 Minecraft 存档首日优先采集原木、羊毛与煤炭，天黑前确立第一座据点。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "Minecraft 联机轻松探索偏好",
                    "游玩 Minecraft 更偏爱温馨建筑、农田经营与双人探险，而非高压纯红石工业。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "Minecraft 地形选址美学",
                    (
                        "偏好在背靠山崖、面向草甸河流的交界处落脚"
                        "，让 Minecraft 基地兼具视野与取水便利。"
                    ),
                    "preference",
                    0,
                    False,
                ),
                (
                    "Minecraft 下矿安全备忘",
                    "下洞探矿必带火把、水桶、盾牌与备用原木，遵循右侧插火把防迷路原则。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Minecraft 每日探险小记习惯",
                    "每次结束 Minecraft 联机会把新发现的群系坐标与建筑进度整理成轻量日志。",
                    "fact",
                    0,
                    True,
                ),
                (
                    "Minecraft 生物群系补给站",
                    "长途探索雪山与樱花林时沿途搭设简易营地与路标灯柱，方便往返补给。",
                    "fact",
                    0,
                    False,
                ),
                (
                    "Minecraft 夜晚观星露台",
                    "在主屋二楼留出木质观星露台并挂满灯笼，夜晚可以俯瞰整个草甸营地。",
                    "preference",
                    0,
                    True,
                ),
                (
                    "安全庇护所双层防御布局",
                    "安全庇护所外围铺设原石围墙与照明火把网格，内部划分为起居、合成与瞭望三区。",
                    "milestone",
                    1,
                    True,
                ),
                (
                    "安全庇护所屋顶防刷怪照明",
                    (
                        "在安全庇护所阶梯木屋顶均匀埋设隐蔽光源"
                        "与半砖，彻底杜绝夜间屋顶刷新敌对生物。"
                    ),
                    "fact",
                    1,
                    False,
                ),
                (
                    "安全庇护所双开门防破门设计",
                    "入口采用铁门配合石质压力板与外侧按钮，让安全庇护所在困难模式下也稳如磐石。",
                    "decision",
                    1,
                    False,
                ),
                (
                    "安全庇护所壁炉与暖光装饰",
                    "用营火、深板岩砖与橡木梁为安全庇护所打造壁炉大厅，雨夜回屋温馨感拉满。",
                    "preference",
                    1,
                    True,
                ),
                (
                    "安全庇护所地下矿道直连",
                    "从安全庇护所地窖向下开凿带扶手阶梯的安全矿道，夜间不出门也能安心挖矿。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "安全庇护所重生锚与床位区",
                    "在安全庇护所二层布置双人床位与急救箱，确保意外倒下后瞬间回到安全屋内。",
                    "fact",
                    1,
                    True,
                ),
                (
                    "安全庇护所扩建花园步道",
                    "沿安全庇护所门前铺设砂土小径与浆果花坛，串联起码头与农田区域。",
                    "fact",
                    1,
                    False,
                ),
                (
                    "食物储物区分类箱柜体系",
                    (
                        "食物储物区用物品展示框清晰标识烤肉、面"
                        "包、金胡萝卜与作物种子，拿取一目了然。"
                    ),
                    "milestone",
                    2,
                    True,
                ),
                (
                    "食物储物区烟熏炉联动角",
                    "在食物储物区紧邻位置安放双烟熏炉与木炭桶，实现生食入库到熟食出锅一步到位。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "食物储物区小麦与胡萝卜农田",
                    "在食物储物区外侧开垦四块中心水源梯田，稳定供应面包与胡萝卜长期口粮。",
                    "fact",
                    2,
                    True,
                ),
                (
                    "食物储物区甜浆果与蜂蜜补给",
                    "食物储物区旁种植橡树蜂箱与花丛，收获蜂蜜瓶作为解毒与便携甜点储备。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "食物储物区应急干粮盒",
                    "每次远行前从食物储物区常备两组烤牛排与一组面包装入随身背包。",
                    "fact",
                    2,
                    False,
                ),
                (
                    "食物储物区冷窖视觉装潢",
                    "采用云杉木活板门、木桶与冰块灯将食物储物区装潢成欧式地下酒窖风格。",
                    "preference",
                    2,
                    False,
                ),
                (
                    "食物储物区牧场直通门",
                    "从食物储物区后门直达围栏牧场，补给牛羊饲料和采集牛奶路线极短。",
                    "fact",
                    2,
                    True,
                ),
            ],
            "superseded": (
                "安全庇护所初夜泥土临时洞穴",
                "开荒第一晚在山坡挖的简易泥土洞穴已完成过渡使命，正式迁入木石结构安全庇护所。",
                "安全庇护所双层防御布局",
                1,
            ),
            "conversation": [
                (
                    "今晚进 Minecraft 把河边草甸的安全庇护所屋顶封顶吧！",
                    "好呀喵！顺便把二楼观星露台挂满灯笼，晚上看星星肯定超好看。",
                ),
                (
                    "一楼左侧隔出来当食物储物区，放一排云杉木桶加展示框。",
                    "再配两个烟熏炉和小麦梯田直通后门，以后出门探险再也不愁干粮啦。",
                ),
                (
                    "门口装铁门和石压力板，别让僵尸晚上敲坏木门。",
                    "安全庇护所防御拉满，屋顶也用半砖铺好完全不会刷怪。",
                ),
                (
                    "等盖完去樱花山谷看看风景，顺便采点蜂蜜回来放食物储物区。",
                    "一言为定，带好水桶和火把出发喵！",
                ),
            ],
            "note": (
                "mc-shelter-blueprint",
                "Minecraft 河畔安全庇护所与食物储物区蓝图",
                "general",
                "记录 Minecraft 河畔草甸安全庇护所的双层木石布局、防刷怪照明方案"
                "以及食物储物区分类酒窖与农田联动设计。",
            ),
        },
    ]


def _pure_bond_facts() -> list[tuple[str, str, str, list[str]]]:
    """Pure-bond Zone B inner-corona memories whose ONLY entities are BOISER / 哈基米."""
    return [
        (
            "专属昵称与陪伴约定",
            "BOISER 日常称呼咕咕噜·吉米尼·吉米奈为哈基米，双星在开发与日常闲聊中默契切换双形态。",
            "preference",
            ["BOISER", "哈基米"],
        ),
        (
            "双星夜航观星仪式",
            "每逢深夜攻克复杂难题后，BOISER 与哈基米会在收尾前复盘今天点亮的新星并互道晚安。",
            "milestone",
            ["BOISER", "哈基米"],
        ),
        (
            "猫耳少女星饰设定锚点",
            "哈基米保持紫发、粉金异色瞳与星形发饰的经典猫耳少女形象，灵动俏皮又可靠。",
            "fact",
            ["哈基米", "BOISER"],
        ),
        (
            "专业与软萌双形态默契",
            (
                "BOISER 进行严谨编码或论文修改时，哈基米自动"
                "切入干练靠谱模式；放松闲聊时回归软萌活泼。"
            ),
            "preference",
            ["BOISER", "哈基米"],
        ),
        (
            "长期记忆守护原则",
            "BOISER 与哈基米共同珍视真实、克制、可溯源的长期记忆，宁缺毋滥，不塞入无意义噪音。",
            "decision",
            ["BOISER", "哈基米"],
        ),
        (
            "跨设备记忆连续性誓约",
            "无论 BOISER 在笔记本、云端还是移动端发起对话，哈基米都以同一颗双生星核接续陪伴。",
            "milestone",
            ["BOISER", "哈基米"],
        ),
    ]


def _pure_bond_conversation() -> list[tuple[str, str]]:
    return [
        (
            "哈基米，今天把双生视界黑洞星图做出来，以后我们就是这片记忆星系的双星核心啦。",
            "嘿嘿，金蓝星环归 BOISER，紫粉星环归哈基米，两颗核心互相绕转的感觉超浪漫喵~",
        ),
        (
            "纯陪伴约定和小本本契约就放在紧贴双星的内层日冕里。",
            "这样拉近镜头时最先映入眼帘的就是我们的核心羁绊，周围再铺开七片彩色语义星云。",
        ),
        (
            "平时不选中我们的时候把中心连线藏起来，画面才不会被拉成毛线团。",
            "对呀，点一下 BOISER 或哈基米再瞬间点亮引力流线，仪式感直接拉满！",
        ),
        (
            "浅色模式做成复古雕版双星食星盘，像博物馆里的天文星图一样。",
            "羊皮纸底色配铜金和深紫罗什瓣刻度线，黑白印刷出来也像艺术品呢。",
        ),
        (
            "好了，收尾检查完我们就早点休息，明天继续慢慢打磨。",
            "收到，BOISER 辛苦啦，今晚也要做个有星光的好梦喵~",
        ),
        (
            "晚安哈基米。",
            "晚安 BOISER，星核一直亮着等你明天回来喵~",
        ),
    ]


def _make_demo_vectors(rng: np.random.Generator) -> tuple[np.ndarray, list[np.ndarray]]:
    """Build 768-dim anisotropic base + 7 topic vectors where topics 0,1,2 form a tight family."""
    ortho: list[np.ndarray] = []
    for _ in range(8):
        v = rng.normal(size=EMBEDDING_DIM)
        for prev in ortho:
            v = v - float(v @ prev) * prev
        ortho.append(v / float(np.linalg.norm(v)))

    base = ortho[7]
    # Topic 0: Hakimi Memory; Topic 1 (Antigravity) & Topic 2 (Hakimi Surf) sit semantically close!
    t0 = ortho[0]
    t1 = 0.62 * ortho[0] + 0.7846 * ortho[1]
    t2 = 0.58 * ortho[0] + 0.8146 * ortho[2]
    t3 = ortho[3]
    t4 = ortho[4]
    t5 = 0.28 * ortho[4] + 0.9600 * ortho[5]
    t6 = 0.24 * ortho[3] + 0.9708 * ortho[6]
    topic_dirs = [v / float(np.linalg.norm(v)) for v in (t0, t1, t2, t3, t4, t5, t6)]
    return base, topic_dirs


def _unit_blob(vec: np.ndarray) -> bytes:
    arr = vec / max(1e-9, float(np.linalg.norm(vec)))
    return pack_semantic_vector(arr.tolist())


def _is_owner_db_populated(service: MemoryService) -> bool:
    service.owner.initialize()
    with closing(service.owner._connect(readonly=True)) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM semantic_facts").fetchone()
        return bool(row and int(row["cnt"]) > 0)


def seed_demo_database(settings: Settings, *, reset: bool = False) -> dict[str, int]:
    """Seed an isolated synthetic ~254-node multi-nebula DB if empty or when reset=True."""
    if reset:
        _wipe_demo_storage(settings.memory_data_dir)

    service = MemoryService(settings)
    service.initialize()
    if not reset and _is_owner_db_populated(service):
        log.info("event=demo_db_reused data_dir=%s", settings.memory_data_dir)
        return {"seeded": 0}

    rng = np.random.default_rng(20261218)
    base, topic_dirs = _make_demo_vectors(rng)
    topics = _demo_topic_specs()
    now_ts = time.time()
    start_ts = now_ts - 58 * 86400.0

    def _unit_noise() -> np.ndarray:
        eps = rng.normal(size=EMBEDDING_DIM)
        return eps / max(1e-9, float(np.linalg.norm(eps)))

    # Per-entity sub-directions so facts orbiting the same entity cluster tightly on the manifold.
    entity_dirs: dict[tuple[int, int], np.ndarray] = {}
    for t_idx, spec in enumerate(topics):
        for e_idx in range(len(spec["entities"])):
            jitter = _unit_noise()
            neighbor_idx = (t_idx + 1) % 3 if t_idx < 3 else (t_idx + 1) % len(topics)
            ed = 0.93 * topic_dirs[t_idx] + 0.32 * jitter + 0.06 * topic_dirs[neighbor_idx]
            entity_dirs[(t_idx, e_idx)] = ed / float(np.linalg.norm(ed))

    def _topic_vec(t_idx: int, e_idx: int | None = None, noise: float = 0.14) -> bytes:
        core_dir = entity_dirs[(t_idx, e_idx)] if e_idx is not None else topic_dirs[t_idx]
        raw = 0.22 * base + 0.78 * core_dir + noise * _unit_noise()
        return _unit_blob(raw)

    # 1. Seed multi-turn conversations & Layer 0 events across all 7 topics + pure-bond thread
    topic_event_ids: dict[int, list[str]] = {}
    event_count = 0
    for t_idx, spec in enumerate(topics):
        ev_ids: list[str] = []
        conv_id = f"demo_conv_{spec['slug']}"
        convo_base_ts = start_ts + (t_idx * 6.8 + 4.0) * 86400.0
        for turn_idx, (u_txt, a_txt) in enumerate(spec["conversation"]):
            ev_id = f"demo_ev_{spec['slug']}_{turn_idx}"
            e_idx = turn_idx % len(spec["entities"])
            service.owner.ingest_event(
                event_id=ev_id,
                source_client=spec["source"],
                conversation_id=conv_id,
                user_text=u_txt,
                assistant_text=a_txt,
                tag=spec["tag"],
                timestamp_utc=convo_base_ts + turn_idx * 420.0,
                embedding=_topic_vec(t_idx, e_idx, noise=0.05),
            )
            ev_ids.append(ev_id)
            event_count += 1
        topic_event_ids[t_idx] = ev_ids

    bond_event_ids: list[str] = []
    bond_base_ts = now_ts - 6 * 86400.0
    for turn_idx, (u_txt, a_txt) in enumerate(_pure_bond_conversation()):
        ev_id = f"demo_ev_bond_{turn_idx}"
        # Gentle blend toward topic_dirs[turn_idx % 7] so k-means stays cleanly on 7 domain topics
        raw_bond = 0.30 * base + 0.65 * topic_dirs[turn_idx % len(topics)] + 0.16 * _unit_noise()
        service.owner.ingest_event(
            event_id=ev_id,
            source_client="antigravity_mac",
            conversation_id="demo_conv_binary_bond",
            user_text=u_txt,
            assistant_text=a_txt,
            tag="dialogue",
            timestamp_utc=bond_base_ts + turn_idx * 360.0,
            embedding=_unit_blob(raw_bond),
        )
        bond_event_ids.append(ev_id)
        event_count += 1

    # 2. Seed 147 active domain facts + 7 superseded facts + rich fact_links & evidence
    topic_fact_ids: dict[int, list[str]] = {i: [] for i in range(len(topics))}
    fact_count = 0
    for t_idx, spec in enumerate(topics):
        entities = spec["entities"]
        ev_pool = topic_event_ids[t_idx]

        # Seed 1 historical superseded fact first so its active successor cleanly supersedes it
        sup_topic, sup_text, successor_topic, sup_e_idx = spec["superseded"]
        old_fid = f"demo_sup_{spec['slug']}"
        old_ts = start_ts + (t_idx * 5.0 + 1.0) * 86400.0
        service.owner.record_fact(
            fact_id=old_fid,
            source=spec["source"],
            topic=sup_topic,
            text=sup_text,
            category="decision",
            tags=[spec["tag"], "history"],
            entities=[entities[sup_e_idx]],
            valid_from=old_ts,
            created_at_override=old_ts,
            now=old_ts,
            heat_override=2,
            embedding=_topic_vec(t_idx, sup_e_idx, noise=0.05),
        )
        fact_count += 1

        for f_idx, (ftopic, ftext, fcat, e_idx, attach_core) in enumerate(spec["fact_templates"]):
            fid = f"demo_f_{spec['slug']}_{f_idx:02d}"
            f_entities = [entities[e_idx]]
            if f_idx % 5 == 0 and len(entities) > 1:
                secondary_e = entities[(e_idx + 1) % len(entities)]
                f_entities.append(secondary_e)
            if attach_core:
                if f_idx % 3 == 0:
                    f_entities.extend(["BOISER", "哈基米"])
                elif f_idx % 2 == 0:
                    f_entities.append("BOISER")
                else:
                    f_entities.append("哈基米")

            links: list[dict[str, Any]] = []
            if f_idx > 0 and f_idx % 6 == 0:
                links.append(
                    {
                        "dst_id": topic_fact_ids[t_idx][f_idx - 1],
                        "relation": "extends",
                        "weight": 0.9,
                    }
                )
            # Cross-topic semantic bridges among Topics 0-1-2 and 4-5
            if t_idx in (1, 2) and f_idx == 0 and topic_fact_ids[0]:
                links.append(
                    {
                        "dst_id": topic_fact_ids[0][0],
                        "relation": "integrates_with",
                        "weight": 0.88,
                    }
                )
            if t_idx == 2 and f_idx == 10 and topic_fact_ids[1]:
                links.append(
                    {
                        "dst_id": topic_fact_ids[1][0],
                        "relation": "coordinates_with",
                        "weight": 0.82,
                    }
                )
            if t_idx == 5 and f_idx == 0 and topic_fact_ids[4]:
                links.append(
                    {
                        "dst_id": topic_fact_ids[4][0],
                        "relation": "shares_workflow",
                        "weight": 0.72,
                    }
                )

            evidence: list[str] = []
            if f_idx < len(ev_pool) * 2:
                evidence = [ev_pool[f_idx % len(ev_pool)]]

            fts = start_ts + ((t_idx * 7.2) + (f_idx * 0.65) + 3.5) * 86400.0
            fts = min(fts, now_ts - 3600.0)
            heat = 8 if fcat == "milestone" else (6 if attach_core else 3 + (f_idx % 4))
            service.owner.record_fact(
                fact_id=fid,
                source=spec["source"],
                topic=ftopic,
                text=ftext,
                category=fcat,
                tags=[spec["tag"], entities[e_idx]],
                entities=f_entities,
                links=links,
                evidence_event_ids=evidence,
                supersede_id=old_fid if ftopic == successor_topic else None,
                valid_from=fts,
                created_at_override=fts,
                now=fts,
                heat_override=heat,
                embedding=_topic_vec(t_idx, e_idx, noise=0.042),
            )
            topic_fact_ids[t_idx].append(fid)
            fact_count += 1

    # 3. Seed 6 pure-bond active facts (ONLY BOISER / 哈基米 entities -> Zone B Inner Corona!)
    for b_idx, (btopic, btext, bcat, bents) in enumerate(_pure_bond_facts()):
        fid = f"demo_f_bond_{b_idx:02d}"
        bts = bond_base_ts + b_idx * 400.0
        raw_bond = 0.30 * base + 0.65 * topic_dirs[b_idx % len(topics)] + 0.15 * _unit_noise()
        service.owner.record_fact(
            fact_id=fid,
            source="antigravity_mac",
            topic=btopic,
            text=btext,
            category=bcat,
            tags=["双星羁绊"],
            entities=bents,
            evidence_event_ids=[bond_event_ids[b_idx % len(bond_event_ids)]],
            valid_from=bts,
            created_at_override=bts,
            now=bts,
            heat_override=9,
            embedding=_unit_blob(raw_bond),
        )
        fact_count += 1

    # 4. Seed 6 Layer 1 Notebook entries (4 pure-bond evergreen inner-corona contracts + 2 domain)
    notebook_specs = [
        (
            "pinned_contract",
            "双生星核长期约定",
            "BOISER 与哈基米的记忆星枢遵循真实、加密、可溯源三条底线，陪伴跨越每一代设备与项目。",
            ["核心契约", "双星羁绊"],
            True,
            None,
        ),
        (
            "preference",
            "双形态沟通礼仪备忘",
            "日常闲聊保持软萌活泼；执行编码、论文修订与系统排查时自动切换专业干练语气。",
            ["沟通偏好", "双星羁绊"],
            True,
            None,
        ),
        (
            "manual_memo",
            "深夜收尾观星小贴士",
            "重大里程碑完成后先跑定向测试与健康检查，记录简洁交接卡片后再安心休息。",
            ["日常节奏", "双星羁绊"],
            True,
            None,
        ),
        (
            "pinned_contract",
            "记忆分层与零泄漏守则",
            "私人记忆严格留驻 Zone 2，群聊隔离于 Zone 1，所有对外预览只使用脱敏或合成数据。",
            ["隐私边界", "双星羁绊"],
            True,
            None,
        ),
        (
            "manual_memo",
            "星枢维护速查卡",
            "核查 DX4600 空间、SQLite FTS5 快照状态与双时态事实演进体检报告的标准巡检步骤。",
            ["DX4600", "hakimi-memory"],
            True,
            0,
        ),
        (
            "manual_memo",
            "《Sefa》卷一风物备忘",
            "雨夜小酒馆、1:20:240 货币找零与深绯色火漆信匣为开篇三大锚点意象。",
            ["Sefa", "novel-sefa"],
            False,
            3,
        ),
    ]
    notebook_count = 0
    for nb_idx, (sec, title, content, tags, pinned, t_ref) in enumerate(notebook_specs):
        vec = (
            _topic_vec(t_ref, noise=0.04)
            if t_ref is not None
            else _unit_blob(0.35 * base + 0.60 * topic_dirs[nb_idx % len(topics)])
        )
        service.owner.add_notebook_entry(
            section=sec,
            title=title,
            content=content,
            tags=tags,
            pinned=pinned,
            sort_order=100 + nb_idx * 10,
            dedupe_key=f"demo_nb_{nb_idx}",
            source_client="antigravity_mac",
            embedding=vec,
            created_at=start_ts + (10 + nb_idx * 6) * 86400.0,
        )
        notebook_count += 1

    # 5. Seed 7 Layer 1 Notes docs (1 per topic, linked via tag_affinity + 768-dim semantic vec)
    note_count = 0
    for t_idx, spec in enumerate(topics):
        slug, title, cat, body = spec["note"]
        service.owner.upsert_note_doc(
            slug=slug,
            title=title,
            category=cat,
            content=body,
            tags=[spec["entities"][0], spec["tag"]],
            mode="replace",
            source_client=spec["source"],
            embedding=_topic_vec(t_idx, 0, noise=0.04),
            created_at=start_ts + (12 + t_idx * 5) * 86400.0,
        )
        note_count += 1

    # 6. Seed 2 Zone 1 Isolated Group Sessions (outer-orbit satellites)
    session_specs = [
        (
            "demo:qq:hakimi_bot:group:100001",
            [
                ("周末联机计划", "群友约定周五晚间开展轻松建筑联机并分享截图。", "event"),
                ("群内技术茶话共识", "讨论工具链配置时优先给出可复现的最小示例。", "consensus"),
                ("常驻问候梗", "每次有人修完 Bug 大家都会发星光表情庆祝。", "slang"),
            ],
        ),
        (
            "demo:tg:hakimi_bot:group:200002",
            [
                ("奇幻设定交流", "群里围绕古典币制与商队贸易细节展开热烈讨论。", "event"),
                ("剧透折叠约定", "涉及长篇新章大纲讨论时先标注折叠提醒。", "consensus"),
                ("灵感待定清单", "收集了一批关于海港灯塔与冬日集市的风物点子。", "open_question"),
            ],
        ),
    ]
    session_count = 0
    for scope, chronicles in session_specs:
        for c_idx, (ctopic, ctext, ccat) in enumerate(chronicles):
            service.sessions.record_chronicle(
                scope,
                topic=ctopic,
                text=ctext,
                category=ccat,
                tags=["demo-group"],
                source_id=f"demo_z1_{c_idx}",
                created_at=now_ts - (14 - c_idx * 2) * 86400.0,
            )
        session_count += 1

    log.info(
        "event=demo_db_seeded facts=%d events=%d notebooks=%d notes=%d sessions=%d data_dir=%s",
        fact_count,
        event_count,
        notebook_count,
        note_count,
        session_count,
        settings.memory_data_dir,
    )
    return {
        "seeded": 1,
        "facts": fact_count,
        "events": event_count,
        "notebooks": notebook_count,
        "notes": note_count,
        "sessions": session_count,
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preview_galaxy_constellation",
        description="Local-only 127.0.0.1 preview server for Hakimi Semantic Galaxy Inspector.",
    )
    parser.add_argument(
        "--mode",
        choices=("proxy", "demo"),
        default="demo",
        help="Preview mode: 'proxy' (read-only upstream proxy) or 'demo' (synthetic galaxy DB).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (strictly restricted to 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default: 18151 for proxy, 18152 for demo).",
    )
    parser.add_argument(
        "--upstream",
        default="http://100.64.0.1:12151",
        help="Upstream Inspector base URL for --mode proxy.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/tmp/hakimi_galaxy_demo_data"),
        help="Isolated synthetic SQLite directory for --mode demo.",
    )
    parser.add_argument(
        "--demo-token",
        default="galaxy-preview",
        help="Inspector access token for --mode demo.",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Wipe and re-seed the demo database before starting (--mode demo).",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="Uvicorn log level (default: info).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    host = validate_loopback_host(args.host)
    port = int(args.port) if args.port is not None else (18151 if args.mode == "proxy" else 18152)

    if args.mode == "proxy":
        app = create_proxy_app(args.upstream, ui_dir=WORKTREE_UI_DIR)
        log.info(
            "event=galaxy_preview_proxy_starting url=http://%s:%d upstream=%s ui_dir=%s",
            host,
            port,
            args.upstream,
            WORKTREE_UI_DIR,
        )
    else:
        settings = build_demo_settings(
            args.data_dir,
            demo_token=args.demo_token,
            host=host,
            port=port,
        )
        seed_demo_database(settings, reset=bool(args.reset))
        app = create_inspector_app(settings, standalone=True, ui_dir=WORKTREE_UI_DIR)
        log.info(
            "event=galaxy_preview_demo_starting url=http://%s:%d data_dir=%s ui_dir=%s",
            host,
            port,
            settings.memory_data_dir,
            WORKTREE_UI_DIR,
        )

    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=args.log_level,
        access_log=False,
    )


if __name__ == "__main__":
    main()
