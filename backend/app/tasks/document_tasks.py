"""文档处理任务（Sprint 5 Step 5.4）。

============= 这个文件刻意很薄 =============

任务函数**只是一层壳**：收 id、调 `pipeline.process_document(id)`。
真正的处理逻辑一行都没搬 —— 好处是：

    1. 现有测试可以直接调 `process_document(id)`，**不用起 broker**
    2. 换任务框架（Rq / arq / 自研）只改这个文件
    3. `-P solo` 之外想同步跑一次任务，也能直接调用

`documents.py` 的两处派发点当初就是按"Sprint 5 换成 Celery"设计的
（只传 id，不传 session / user 对象）—— 独立进程里根本不存在请求 session。

============= ⚠️ 这里有一个必踩的坑：事件循环 =============

`process_document` 是 async 的，而 Celery 任务是同步的，所以要自己跑事件循环。

**不能每次 `asyncio.run()`**：`process_document` 用的是模块级的
`AsyncSessionLocal`（绑定在一个全局 async engine 上），而 async engine 的
连接池内部锁是**跟事件循环绑定的** —— 第一次 `asyncio.run()` 之后那个循环就关了，
第二次再用同一个 engine 就会报 `RuntimeError: Event loop is closed`
或 `attached to a different loop`。

表现很有迷惑性：**第一个任务成功，第二个开始全失败**。

所以这里为**每个 worker 进程**维护一个常驻事件循环，所有任务都在它上面跑。
"""

from __future__ import annotations

import asyncio
from typing import Any, Coroutine, TypeVar

from celery.exceptions import SoftTimeLimitExceeded

from app.core.exceptions import DocumentParseError
from app.core.logging import get_logger
from app.core.metrics import celery_tasks_total
from app.tasks.celery_app import celery_app

logger = get_logger(__name__)

T = TypeVar("T")

#: 每个 worker 进程一个常驻事件循环（见模块 docstring 的说明）
_loop: asyncio.AbstractEventLoop | None = None


def _run(coro: Coroutine[Any, Any, T]) -> T:
    """在常驻事件循环上跑一个协程。"""
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
    return _loop.run_until_complete(coro)


@celery_app.task(
    bind=True,
    name="documents.process",
    # 出错了重试；指数退避 + 抖动（jitter 必须有，否则重试会惊群）
    autoretry_for=(Exception,),
    # ⚠️ 但"文件本身坏了"不该重试：重试 3 次只是白烧 3 次 CPU，
    #    结果还是失败。Celery 会先匹配 dont_autoretry_for（见
    #    celery/app/autoretry.py），所以这里能精确排除它。
    dont_autoretry_for=(DocumentParseError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def process_document_task(self, document_id: int) -> dict:
    """处理一份文档。

    ⚠️ **幂等**是硬要求，不是加分项：`task_acks_late` 下 worker 崩溃会让任务
       重新入队，同一个 id 可能被执行两次。
       `process_document` 靠"先删该文档的旧向量再写入"保证幂等。

    ⚠️ 返回一个可序列化的 dict（进 result backend），**不要返回 ORM 对象**：
       JSON 序列化不了，任务会在"已经成功之后"报错，状态错乱。
    """
    from app.rag.pipeline import process_document

    logger.info(
        "开始处理文档（worker）",
        document_id=document_id,
        attempt=self.request.retries + 1,
    )
    celery_tasks_total.labels(task="documents.process", status="received").inc()
    try:
        _run(process_document(document_id))
    except SoftTimeLimitExceeded:
        # 软超时：能捕获、能记日志，比硬超时（直接杀进程）友好
        celery_tasks_total.labels(task="documents.process", status="timeout").inc()
        logger.warning("文档处理超时，任务将结束", document_id=document_id)
        raise
    except DocumentParseError as exc:
        # 文件本身坏了 —— 不重试（dont_autoretry_for 会放行这个异常）
        celery_tasks_total.labels(task="documents.process", status="parse_error").inc()
        logger.warning(
            "文档解析失败（不重试）",
            document_id=document_id,
            error=str(exc)[:200],
        )
        raise
    except Exception as exc:  # noqa: BLE001
        celery_tasks_total.labels(task="documents.process", status="retried").inc()
        logger.warning(
            "文档处理失败，将由 Celery 按退避策略重试",
            document_id=document_id,
            retries=self.request.retries,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise

    celery_tasks_total.labels(task="documents.process", status="succeeded").inc()
    logger.info("文档处理完成（worker）", document_id=document_id)
    return {"document_id": document_id, "ok": True}
