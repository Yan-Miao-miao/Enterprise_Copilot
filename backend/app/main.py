"""FastAPI 应用入口。

启动方式（在 backend/ 目录下）：
    uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

--reload 会在代码改动时自动重启，仅开发用。
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.db import close_db, init_db
from app.core.logging import (
    bind_request_id,
    clear_request_context,
    get_logger,
    setup_logging,
)
from app.agent.adapter import close_chat_model
from app.core.metrics import observe_http
from app.core.redis import close_redis
from app.rag.embedder import close_embedder
from app.rag.llm import close_llm
from app.rag.reranker import close_reranker
from app.rag.vector_store import close_vector_store

# 日志必须最先初始化，否则后续模块的 import 期日志会丢失
setup_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """应用生命周期钩子。

    yield 之前 = 启动时执行（建连接池、建表、预热模型）
    yield 之后 = 关闭时执行（释放资源）

    为什么不用已废弃的 @app.on_event("startup")：
    lifespan 能保证「启动」和「关闭」写在同一处，资源配对不易遗漏。
    """
    # ---------- 启动 ----------
    logger.info(
        "应用启动中",
        app_name=settings.APP_NAME,
        env=settings.APP_ENV,
        debug=settings.APP_DEBUG,
        llm_model=settings.LLM_MODEL,
        embedding_model=settings.EMBEDDING_MODEL,
    )

    # 启动自检：配置有致命问题时立即失败，而不是等第一个请求进来才炸
    settings.validate_for_startup()

    # ⚠️ Redis 关闭时必须留下**明显的痕迹**。
    #    它关闭的后果不是"报错"，而是"限流和 token 吊销静默失效" ——
    #    没有任何功能看起来是坏的，直到被刷爆或者旧 token 被盗用。
    #    生产环境这种情况已经被 validate_for_startup 拦住了（拒绝启动），
    #    所以这里主要提醒本地/测试环境。
    if not settings.REDIS_ENABLED:
        logger.warning(
            "Redis 未启用：限流与 refresh token 吊销都不会生效",
            hint="需要时设 REDIS_ENABLED=true（本机可 docker compose up -d redis）",
        )

    await init_db()
    logger.info("应用启动完成")

    yield

    # ---------- 关闭 ----------
    logger.info("应用正在关闭")
    # ⚠️ 顺序：先释放业务资源，最后关数据库。
    #    这三个单例之前定义了 close_* 却从没被调用过 ——
    #    后果是 Qdrant 本地模式的存储目录锁不被释放（下次启动可能撞
    #    "Storage folder ... already accessed by another instance"），
    #    以及 httpx 连接池泄漏。
    await close_llm()
    # Agent 用的 ChatOpenAI 是第二条通往 DeepSeek 的路径（Sprint 4），
    # 它同样持有 httpx 连接池，必须一起关。
    await close_chat_model()
    await close_reranker()
    await close_embedder()
    await close_vector_store()
    # Redis 放最后几个：它的关闭不依赖别的资源，且即使前面某个 close 抛异常，
    # 已经建立的连接也不该留着（所以不放在最前面跟数据库抢顺序）。
    await close_redis()
    await close_db()
    logger.info("应用已关闭")


app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",    description="企业内部 AI 知识管理与智能办公助手",
    lifespan=lifespan,
    # 生产环境关闭交互式文档，避免暴露内部接口结构
    docs_url="/docs" if settings.is_development else None,
    redoc_url="/redoc" if settings.is_development else None,
    openapi_url="/openapi.json" if settings.is_development else None,
)

from app.core.error_handlers import register_exception_handler
register_exception_handler(app)

# ---------------------------------------------------------------------------
# 中间件
# ---------------------------------------------------------------------------
# 注意：中间件执行顺序是「后添加的先执行」（像洋葱一样包在外面）。
# 所以 CORS 最后添加 = 最外层，能覆盖所有响应，包括异常响应。

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_context_middleware(request: Request, call_next) -> Response:
    """为每个请求生成 request_id，记录耗时，并输出访问日志。

    request_id 的价值：一次请求会穿过 api -> service -> repository 多层，
    每层都可能打日志。有了 request_id，你就能在成千上万条日志里
    把属于同一次请求的日志全部捞出来，这对排查线上问题几乎不可或缺。
    """
    # 优先复用上游（网关/前端）传来的 request_id，便于全链路追踪
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
    bind_request_id(request_id)

    start = time.perf_counter()
    # 显式初始化成 None：未捕获异常时它不会被赋值，
    # 而 finally 里要判断"有没有拿到响应"。用 `dir()` 之类的花招来判断
    # 可读性差、也容易在重构后失效。
    response: Response | None = None
    try:
        response = await call_next(request)
    except Exception:
        # 未捕获异常也要记录，否则日志里看不到失败的请求
        logger.exception(
            "请求处理异常",
            method=request.method,
            path=request.url.path,
            duration_ms=round((time.perf_counter() - start) * 1000, 2),
        )
        raise
    else:
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "请求完成",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        # 把 request_id 回传给客户端，方便用户报障时直接提供这个编号
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        # ⚠️ 指标在这里记，而不是在 `else` 里：
        #    未捕获异常走的是 except 分支（拿不到 response），
        #    记在 else 里的话**所有 5xx 都不计数** —— 而 5xx 恰恰最该被看到。
        #
        # ⚠️ `path` 用**路由模板**（`/api/v1/documents/{document_id}`），
        #    不是真实路径。用真实路径的话每个文档 id 都会变成一条独立的时间序列，
        #    本地测没问题、上线后内存一路涨。
        #    404 时 route 可能不存在，退化成字面量，免得任意探测 URL 制造无限序列。
        route = request.scope.get("route")
        metric_path = getattr(route, "path", None) or "<unmatched>"
        observe_http(
            method=request.method,
            path=metric_path,
            # 异常穿过中间件时没有 response —— 那必然是 5xx
            status_code=response.status_code if response is not None else 500,
            seconds=time.perf_counter() - start,
        )
        # 必须清理，否则 request_id 会残留到下一个请求（协程复用同一上下文）
        clear_request_context()


# ---------------------------------------------------------------------------
# 路由挂载
# ---------------------------------------------------------------------------
# 所有接口统一挂在 /api/v1 下，便于将来并行支持 /api/v2
app.include_router(api_router, prefix="/api/v1")
