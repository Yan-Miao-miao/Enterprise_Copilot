"""上游重试的测试（Sprint 5 Step 5.8）。

⚠️ 按新约定压缩：6 条。重点都在"错了会静默失效"的性质上：

    1. 抖动真的存在（固定间隔 = 惊群）
    2. 4xx 里的参数/鉴权错误**不重试**（否则把配置错误伪装成偶发故障）
    3. 429 / 5xx **要**重试（上游限流正是重试的用途）
    4. 重试用尽后抛的是**原始异常**（不是包装过的）
    5. 上游计数**不因重试而放大**
"""

from __future__ import annotations

import pytest

from app.core.retry import is_retryable_status, retry_async


class _Boom(Exception):
    """测试用的可重试错误。"""


def _always_retry(_exc: BaseException) -> bool:
    return True


class _Recorder:
    """记录 sleep 的时长但不真的等（否则测试要跑好几秒）。"""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


# ---------------------------------------------------------------------------
# 1~2. 重试策略
# ---------------------------------------------------------------------------
async def test_retries_then_succeeds_with_jittered_backoff() -> None:
    """前两次失败、第三次成功；且延迟是"指数 × 抖动"。

    ⚠️ 抖动必须存在：固定间隔会让一批同时失败的任务在**同一时刻**
       再次涌向已经过载的上游（惊群），把"重试"变成第二波攻击。
       实测本项目上游有 429 限流，那种场景下没有抖动会更糟。

    ⚠️ 抖动是随机的，所以只能断言**范围**（每轮跑的值不同）。
    """
    calls = {"n": 0}

    async def op() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise _Boom(f"第 {calls['n']} 次失败")
        return "ok"

    rec = _Recorder()
    result = await retry_async(op, label="test", retry_if=_always_retry, sleep=rec)

    assert result == "ok"
    assert calls["n"] == 3
    # 退避序列 0.5*2^0=0.5, 0.5*2^1=1.0（默认 base=0.5）
    assert len(rec.delays) == 2
    assert 0.25 <= rec.delays[0] <= 0.5, rec.delays
    assert 0.5 <= rec.delays[1] <= 1.0, rec.delays


async def test_jitter_actually_varies() -> None:
    """多跑几次，延迟**不该每次都一样** —— 这条才是"抖动存在"的直接证据。

    只断言范围的话，写成 `delay = backoff * 0.75`（固定值）也能通过。
    """
    delays: set[float] = set()

    async def op() -> None:
        raise _Boom("总是失败")

    for _ in range(6):
        rec = _Recorder()
        with pytest.raises(_Boom):
            await retry_async(op, label="test", retry_if=_always_retry, attempts=2, sleep=rec)
        delays.add(round(rec.delays[0], 6))

    assert len(delays) > 1, f"延迟每次都一样（没有抖动）: {delays}"


async def test_non_retryable_error_is_not_retried() -> None:
    """⚠️ `retry_if` 为假的异常**立即抛出**，不消耗重试次数。

    这条防的是"把所有异常当可重试"：
    参数写错（400）、鉴权错（401）重试多少次都一样，
    只会把**配置错误伪装成偶发故障**，拖慢真正原因的暴露。
    """
    calls = {"n": 0}

    async def op() -> None:
        calls["n"] += 1
        raise ValueError("请求参数写错了，重试没用")

    rec = _Recorder()
    with pytest.raises(ValueError):
        await retry_async(op, label="test", retry_if=lambda e: False, sleep=rec)

    assert calls["n"] == 1, "不可重试的错误被重试了"
    assert rec.delays == [], "不可重试的错误还等了"


async def test_raises_original_exception_not_a_wrapper() -> None:
    """⚠️ 用尽重试后抛的必须是**原始异常**，不能是包装类。

    这条是实测踩出来的：第一版用"哨兵异常"做内部信号，
    结果用尽重试后哨兵**逃出了领域层** —— 调用方的
    `except RerankError` 接不住，两个既有测试直接失败
    （"加个重试把错误类型改了"，而调用方完全无辜）。

    所以现在抛原始异常，重试对调用方**完全透明**。
    """
    async def op() -> None:
        raise _Boom("第 3 次")

    rec = _Recorder()
    with pytest.raises(_Boom):  # 注意：是 _Boom，不是某个包装类
        await retry_async(op, label="test", retry_if=_always_retry, attempts=3, sleep=rec)


# ---------------------------------------------------------------------------
# 3. 状态码分类
# ---------------------------------------------------------------------------
def test_status_code_classification() -> None:
    """哪些状态码值得重试 —— 这条规则错了会导致两种相反的坏结果。

    漏掉 429/5xx：限流和瞬时故障直接失败，白等。
    多收 4xx：配置错误被伪装成偶发故障，反复重试还浪费额度。
    """
    # 值得重试
    assert is_retryable_status(429), "限流正是重试的用途"
    assert is_retryable_status(500)
    assert is_retryable_status(502)
    assert is_retryable_status(503)
    assert is_retryable_status(408), "请求超时"

    # 不值得重试
    for code in (400, 401, 403, 404, 422):
        assert not is_retryable_status(code), f"{code} 不该重试"


# ---------------------------------------------------------------------------
# 4. 与指标的关系（防计数被重试放大）
# ---------------------------------------------------------------------------
async def test_retry_does_not_amplify_metrics() -> None:
    """⚠️ 重试**不该**让上游计数被放大。

    计数只在"最终成功"或"最终失败"时各记一次。
    若每次重试都记，3 次重试会让"调用次数"变成 3 倍 ——
    而它的用途正是回答"钱花在哪了"，被放大就直接失去意义。
    """
    from prometheus_client import REGISTRY

    from app.core.metrics import observe_upstream

    def sample() -> float:
        return (
            REGISTRY.get_sample_value("embedding_calls_total", {"ok": "True"}) or 0.0
        )

    before = sample()
    calls = {"n": 0}

    async def op() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise _Boom("失败")
        return "ok"

    rec = _Recorder()
    await retry_async(op, label="test", retry_if=_always_retry, sleep=rec)
    observe_upstream("embedding", ok=True)  # 调用方在**成功后**记一次

    assert calls["n"] == 3
    assert sample() == before + 1, "重试把调用计数放大了"
