"""Celery 文档处理任务的测试（Sprint 5 Step 5.4）。

⚠️ 按新约定压缩了用例数：6 条，每条覆盖一组相关断言。
   但三件"真出事会很难查"的性质一条都不能少：

       1. 任务只是一层壳 → 可以直接调，不用起 broker
       2. **常驻事件循环**（否则"第一个任务成功、第二个全失败"）
       3. **解析错误不重试**（否则坏文件白烧 3 次 CPU）
       4. 入队失败 → 503 且文档置 failed（否则永远停在 pending）
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import storage
from app.core.config import settings
from app.core.exceptions import DocumentParseError
from app.models.document import Document, DocumentStatus
from app.rag import pipeline
from app.tasks import document_tasks
from app.tasks.document_tasks import process_document_task

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
UPLOAD_URL = "/api/v1/documents"
PASSWORD = "MyP@ssw0rd!2024"


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """上传目录重定向到临时目录（与 test_documents_api 同一做法）。"""
    monkeypatch.setattr(storage, "UPLOAD_ROOT", tmp_path)
    return tmp_path


def _file(name: str = "a.txt", content: bytes = b"hello world") -> dict:
    return {"file": (name, content, "text/plain")}


class _RetriedSentinel(Exception):
    """假 `retry` 抛的哨兵异常。

    ⚠️ 必须定义在**模块级**：定义在测试函数内部的话，Celery 序列化不了它，
       会把结果包成 `UnpickleableExceptionWrapper`，
       于是 `isinstance(result.result, _RetriedSentinel)` 断言失败 ——
       而重试其实**已经发生了**（实测踩到，浪费了一轮排查）。
    """


async def _auth(client: AsyncClient, username: str = "celeryuser") -> dict[str, str]:
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ---------------------------------------------------------------------------
# 1~3. 任务本身（不需要 broker）
# ---------------------------------------------------------------------------
def test_task_is_a_thin_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """任务只负责"收 id → 调 pipeline"，处理逻辑没有搬进来。

    这正是"现有测试可以不起 broker 就验证处理逻辑"的原因，
    也是将来换任务框架时只需要改这一个文件的原因。
    """
    seen: list[int] = []

    async def fake_process(document_id: int) -> None:
        seen.append(document_id)

    # ⚠️ 任务内部是"函数里现 import"，所以 patch 模块属性才有效
    monkeypatch.setattr(pipeline, "process_document", fake_process)

    result = process_document_task.apply(args=[7])

    assert result.successful(), result.result
    assert seen == [7]
    assert result.result == {"document_id": 7, "ok": True}, "返回值必须可 JSON 序列化"


def test_tasks_reuse_one_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """⚠️ 多个任务必须复用**同一个**事件循环。

    这是本步最容易踩、表现最有迷惑性的坑：

        `process_document` 用的是模块级的 `AsyncSessionLocal`
        （绑定在全局 async engine 上），而 async engine 的连接池
        内部锁是**跟事件循环绑定**的。如果每个任务都 `asyncio.run()`，
        第一个任务跑完后那个循环就关了 —— 第二个任务开始报
        `RuntimeError: Event loop is closed`，而**第一个永远是成功的**。
    """
    loops: list[asyncio.AbstractEventLoop] = []

    async def fake_process(document_id: int) -> None:
        loops.append(asyncio.get_running_loop())

    monkeypatch.setattr(pipeline, "process_document", fake_process)

    assert process_document_task.apply(args=[1]).successful()
    assert process_document_task.apply(args=[2]).successful()

    assert len(loops) == 2
    assert loops[0] is loops[1], "两次任务用了不同的事件循环"
    assert not loops[0].is_closed(), "第一次之后循环就被关了"


def test_parse_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """⚠️ 文件本身坏掉 -> **不重试**；其它错误 -> 重试。

    坏文件重试 3 次只是白烧 3 次 CPU，结果还是失败。
    实现靠 Celery 的 `dont_autoretry_for`（它会先在 autoretry 之前匹配）。

    ⚠️ 这里把 `task.retry` 换成会抛哨兵异常的假实现 ——
       eager 模式下"重试"和"不重试"最终都表现为任务失败，光看结果分不出来，
       必须看 `retry` 有没有被调用。
    """
    retried: list[dict] = []

    def fake_retry(*args, **kwargs):
        retried.append(kwargs)
        raise _RetriedSentinel()

    monkeypatch.setattr(process_document_task, "retry", fake_retry)

    async def parse_boom(document_id: int) -> None:
        raise DocumentParseError("文件坏了")

    monkeypatch.setattr(pipeline, "process_document", parse_boom)
    result = process_document_task.apply(args=[1])

    assert isinstance(result.result, DocumentParseError), result.result
    assert retried == [], "解析错误不该重试"
    assert DocumentParseError in process_document_task.dont_autoretry_for

    async def other_boom(document_id: int) -> None:
        raise RuntimeError("向量库暂时挂了")

    monkeypatch.setattr(pipeline, "process_document", other_boom)
    result = process_document_task.apply(args=[2])

    assert isinstance(result.result, _RetriedSentinel), result.result
    assert len(retried) == 1, "其它错误应当重试"

def test_retry_and_queue_options() -> None:
    """重试与队列的几个选项必须开着（都是"错了会很难查"的那类）。

    - `retry_backoff` / `retry_jitter`：固定间隔重试会**惊群**
      （一批失败任务同时再打已经过载的上游）
    - `task_acks_late`：worker 崩溃时任务重新入队而不是丢失
      （代价是可能执行两次 —— 所以任务必须幂等）
    - `worker_prefetch_multiplier=1`：默认值 4 会让长任务在队列里白等
    """
    from app.tasks.celery_app import celery_app

    assert process_document_task.retry_backoff is True
    assert process_document_task.retry_jitter is True
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.task_soft_time_limit == settings.CELERY_TASK_SOFT_TIME_LIMIT


# ---------------------------------------------------------------------------
# 4~6. 派发（经过 API）
# ---------------------------------------------------------------------------
async def test_celery_mode_enqueues_to_worker(
    client: AsyncClient,
    upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`TASK_BACKEND=celery` 时走 worker，**不走** BackgroundTasks。

    两个都跑的话文档会被处理两遍（幂等所以不致命，但白烧一遍 CPU 和钱）。
    """
    monkeypatch.setattr(settings, "TASK_BACKEND", "celery")
    delay_calls: list[int] = []
    background_calls: list[int] = []

    class _FakeTask:
        def delay(self, document_id: int) -> None:
            delay_calls.append(document_id)

    monkeypatch.setattr(document_tasks, "process_document_task", _FakeTask())
    monkeypatch.setattr(
        "app.api.v1.documents.process_document", background_calls.append
    )

    h = await _auth(client, "celery_enqueue")
    resp = await client.post(UPLOAD_URL, files=_file(), headers=h)

    assert resp.status_code == 201, resp.text
    assert delay_calls == [resp.json()["id"]], "任务没有交给 worker"
    assert background_calls == [], "同时走了进程内后台任务，会处理两遍"


async def test_enqueue_failure_returns_503_and_marks_document_failed(
    client: AsyncClient,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⚠️ broker 挂掉时：**503 + 文档置 failed**。

    绝不能变成 500（听起来像我们的 bug），更不能**假装成功** ——
    那样文档会永远停在 pending，用户以为在处理，而没有任何地方会报错。
    """
    monkeypatch.setattr(settings, "TASK_BACKEND", "celery")

    class _BoomTask:
        def delay(self, document_id: int) -> None:
            raise RuntimeError("broker 不可用")

    monkeypatch.setattr(document_tasks, "process_document_task", _BoomTask())

    h = await _auth(client, "celery_boom")
    resp = await client.post(UPLOAD_URL, files=_file(), headers=h)

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["code"] == "TASK_ENQUEUE_FAILED"
    assert "入队失败" in body["message"]

    # ⚠️ 光返回 503 不够：文档必须被标记，否则界面一直显示"处理中"
    doc = (await db_session.execute(select(Document))).scalars().one()
    assert doc.status == DocumentStatus.FAILED
    assert doc.error_message is not None and "入队失败" in doc.error_message
