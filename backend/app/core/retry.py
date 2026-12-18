"""上游调用的重试（Sprint 5 Step 5.8）。

============= 只给 embedding / rerank 重试，**LLM 不重试** =============

这是有意的不对称（D5-12）：

    embedding / rerank   **幂等**（同样的输入产生同样的向量/排序），
                         便宜或免费，失败一次的代价是"整篇文档处理失败"
                         -> 值得重试

    LLM 对话             ① 贵 ② **不幂等**（同样输入不保证同样输出）
                         ③ 用户已经等了几秒，再重试一次体验更糟
                         -> **不重试**，直接报错让用户决定

所以这个模块被 embedder / reranker 使用，而 `llm.py` **刻意不 import 它**。

============= ⚠️ 用"谓词"而不是"哨兵异常" =============

第一版我让调用方抛一个 `RetryableUpstreamError` 来标记"值得重试"。
**这是错的**：用尽重试后那个哨兵会逃出领域层 ——
调用方的 `except RerankError` 接不住，测试立刻抓到了
（"加了重试之后错误类型变了"，而调用方完全无辜）。

现在改成 `retry_if` 谓词：

    - 决定"值不值得重试"的判断由**调用方**给出（它才懂自己 SDK 的异常形状）
    - 不可重试 -> 立即抛出，**不消耗重试次数**
    - 用尽重试 -> 抛**原始异常**（不是包装过的），对调用方完全透明，
                 就像没包过重试一样

============= ⚠️ 抖动（jitter）不是可选项 =============

固定间隔重试会**惊群**：一批任务在同一个时刻失败后，会在同一个时刻
再次涌向已经过载的上游 —— 相当于把"重试"变成"第二波攻击"。
本项目实测见过上游限流（Sprint 4：密集调用后连续 502）。

所以延迟是"指数退避 × 随机系数"：

    延迟 = min(max_delay, base × 2^(attempt-1)) × uniform(0.5, 1.0)

下限留 0.5：完全随机到 0 的话，一批任务会同时重试（等于没有退避）。
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

T = TypeVar("T")


def is_retryable_status(status_code: int) -> bool:
    """HTTP 状态码是否值得重试。

    - **429**：限流。上游明确说"你太快了，等会儿再来" —— 正是重试的用途。
    - **5xx**：上游自己的问题，通常瞬时。
    - **408**：请求超时。
    - 其它 4xx：**请求本身不对**，重试多少次都一样。
      ⚠️ 尤其不要重试 400/401/403 —— 那会把"我们的参数/密钥写错了"
      伪装成"偶发故障"，拖慢真正原因的暴露。
    """
    return status_code in (408, 429) or status_code >= 500


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    *,
    label: str,
    retry_if: Callable[[BaseException], bool],
    attempts: int | None = None,
    base_delay: float | None = None,
    max_delay: float | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """执行 `operation`；`retry_if(exc)` 为真时退避重试。

    Args:
        operation: **无参协程工厂**（`lambda: self._post(payload)`）。
            ⚠️ 不能传协程本身 —— 协程只能被 await 一次，
            第二次重试会报 `cannot reuse already awaited coroutine`，
            而且**只在真的发生重试时**才暴露。
        label: 日志用的名字（embedding / rerank）。
        retry_if: 判断异常是否值得重试。**必填** ——
            强制调用方显式表明策略，而不是默认"什么错都重试"。
        sleep: 可注入，测试里换成"记录但不真等"。

    Raises:
        最后一次的**原始异常**（不包装），或任何 `retry_if` 为假的异常（立即抛）。
    """
    n_attempts = attempts if attempts is not None else settings.UPSTREAM_RETRY_ATTEMPTS
    delay_base = base_delay if base_delay is not None else settings.UPSTREAM_RETRY_BASE_DELAY
    delay_cap = max_delay if max_delay is not None else settings.UPSTREAM_RETRY_MAX_DELAY

    for attempt in range(1, n_attempts + 1):
        try:
            return await operation()
        except Exception as exc:
            if not retry_if(exc):
                # 不可重试：立即抛出。**不消耗重试次数**，
                # 因为重试它没有任何意义（结果必然一样）。
                raise

            if attempt >= n_attempts:
                logger.warning(
                    "上游重试已用尽",
                    label=label,
                    attempts=n_attempts,
                    error=f"{type(exc).__name__}: {str(exc)[:140]}",
                )
                # ⚠️ 抛**原始异常**，不包装：调用方原有的 except 照旧生效，
                #    就像没包过重试一样。包装的话错误类型会变，
                #    而调用方完全无辜（第一版就踩了这个）。
                raise

            backoff = min(delay_cap, delay_base * (2 ** (attempt - 1)))
            delay = backoff * random.uniform(0.5, 1.0)
            logger.info(
                "上游调用失败，将重试",
                label=label,
                attempt=attempt,
                of=n_attempts,
                delay_s=round(delay, 3),
                error=f"{type(exc).__name__}: {str(exc)[:100]}",
            )
            await sleep(delay)

    raise AssertionError("unreachable")  # pragma: no cover
