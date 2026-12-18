"""健康检查接口。

作用：
1. 运维探针（k8s liveness/readiness probe）用它判断服务是否存活
2. 我们开发时用它验证「应用能起来、数据库连得上」

设计上分两个接口：
  /health  -> 轻量，只表示进程存活，**不查数据库**。给高频探针用。
  /ready   -> 重量，检查所有外部依赖（数据库等）。给启动就绪判断用。
分开的原因：如果 /health 也查数据库，数据库抖动会导致容器被反复重启，
这在实际运维中是个经典事故。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_db
from app.core.redis import get_redis
from app.schemas.health import HealthResponse, ReadyResponse

router = APIRouter(tags=["系统"])


@router.get("/health", response_model=HealthResponse, summary="存活探针")
async def health() -> HealthResponse:
    """仅确认进程存活，不触碰任何外部依赖。"""
    return HealthResponse(
        status="ok",
        app_name=settings.APP_NAME,
        env=settings.APP_ENV,
        version="0.1.0",
    )


@router.get("/ready", response_model=ReadyResponse, summary="就绪探针")
async def ready(db: AsyncSession = Depends(get_db)) -> ReadyResponse:
    """检查外部依赖是否可用。

    这里执行一条最轻量的 SQL 来验证数据库连接。
    `SELECT 1` 不涉及任何表，开销极小，却足以证明连接池工作正常。
    """
    checks: dict[str, str] = {}
    healthy = True

    # --- 检查数据库 ---
    try:
        await db.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001 - 探针需要捕获所有异常并如实上报
        checks["database"] = f"error: {exc.__class__.__name__}"
        healthy = False

    # --- 检查 Redis（限流 / token 吊销依赖它）---
    # ⚠️ 未启用 Redis 时报 "disabled" 而不是 "ok"：
    #    这两种状态对运维的意义完全不同 —— 前者意味着**限流和吊销都不生效**。
    #    都报 ok 的话，生产环境"忘了开 Redis"会被探针掩盖过去。
    if not settings.REDIS_ENABLED:
        checks["redis"] = "disabled（限流与 token 吊销不生效）"
    else:
        client = get_redis()
        try:
            await client.ping()
            checks["redis"] = "ok"
        except Exception as exc:  # noqa: BLE001
            checks["redis"] = f"error: {exc.__class__.__name__}"
            # ⚠️ 这里**故意不算 unhealthy**：Redis 挂掉只影响限流与吊销，
            #    核心问答/检索/认证仍然可用。算 unhealthy 会让编排器
            #    反复重启一个其实能服务的实例，把小故障放大成全站不可用。
            #    "降级"这个语义正是为此存在的。

    return ReadyResponse(status="ok" if healthy else "degraded", checks=checks)


@router.get("/metrics", summary="Prometheus 指标", include_in_schema=False)
async def metrics() -> Response:
    """Prometheus 抓取端点。

    ============= ⚠️ 关于鉴权：本 Sprint 先不加，但要知道为什么 =============

    Prometheus 的标准抓取方式**不带认证头**（可以配，但默认没有），
    所以给这个端点加鉴权通常等于"要么抓不到、要么得在两处维护凭据"。

    代价与缓解（**这是有意的取舍，不是忘了**）：

        - `/metrics` 会暴露路由列表、请求量、错误率这类运行信息
        - 所以生产环境应当**只在内网暴露**它（网关层面限制），
          或让 Prometheus 从内网侧抓取

    `include_in_schema=False`：不进 OpenAPI 文档 —— 它不是给业务调用方用的。
    """
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
