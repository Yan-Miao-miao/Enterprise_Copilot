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

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_db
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

    # Sprint 2 起会在这里继续检查 Qdrant；Sprint 5 加 Redis / RabbitMQ

    return ReadyResponse(status="ok" if healthy else "degraded", checks=checks)
