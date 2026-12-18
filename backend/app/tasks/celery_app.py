"""Celery 应用实例（Sprint 5 Step 5.4）。

============= 为什么单独一个模块 =============

Celery 的 worker 启动命令需要一个可导入的应用对象：

    celery -A app.tasks.celery_app:celery_app worker -l info -P solo

把它和任务定义分开，是为了避免"导入任务模块的副作用"：
启动 API 进程时不需要 worker，但任务模块会被 API 导入（要 `.delay()`）。

============= 配置里的几个关键项 =============

`task_acks_late=True` + `task_reject_on_worker_lost=True`
    worker 崩溃时任务会**重新入队**，而不是丢失。
    代价：任务可能被执行两次 —— 所以任务必须**幂等**。
    `pipeline.process_document` 是幂等的（先删该文档的旧向量再写入），
    这正是当初把它写成那个顺序的原因。

`worker_prefetch_multiplier=1`
    默认值是 4：worker 会一次预取 4 个任务。对**长任务**（文档处理几十秒）
    来说，这会让后 3 个任务在队列里白等，而其它空闲 worker 拿不到活。
    设成 1 才是"一次拿一个"。

`task_soft_time_limit`
    卡死的任务会一直占着 worker。软超时抛异常（可被捕获、能写数据库），
    比硬超时（直接杀进程、状态留在 PENDING）友好得多。
"""

from __future__ import annotations

from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "enterprise_copilot",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    # ⚠️ 必须显式列出任务模块：worker 是独立进程，
    #    不会执行 API 的导入链，不写这里就找不到任务。
    include=["app.tasks.document_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
    # broker 还没起来时（比如 compose 还在启动中）自动重试连接，
    # 而不是让 worker 直接退出。
    broker_connection_retry_on_startup=True,
)
