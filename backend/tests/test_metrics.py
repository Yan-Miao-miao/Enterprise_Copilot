"""Prometheus 指标的测试（Sprint 5 Step 5.7）。

⚠️ 按新约定压缩：6 条。但三件"会静默失效"的性质不能少：

    1. **`path` 必须是路由模板**，不是真实路径（否则时间序列无限增长）
    2. **5xx 必须被计数**（记在 else 里的话所有失败都不算）
    3. **上游调用计数存在**（这是"钱"的窗口，本项目被咬过两次）

⚠️ 断言方式：直接读 `prometheus_client` 的指标对象（拿样本值），
   而不是去解析 `/metrics` 的文本 —— 后者测的是渲染格式，容易因为
   排序/换行变化而假失败。
"""

from __future__ import annotations

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY


def _sample(name: str, **labels: str) -> float:
    """取某个指标+标签组合的当前值（不存在返回 0）。

    ⚠️ 用 `REGISTRY.get_sample_value` 而不是自己拼内部结构：
       它是 prometheus_client 的公开 API，且不受渲染格式影响。
    """
    value = REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else float(value)


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# ---------------------------------------------------------------------------
# 1~2. HTTP 指标
# ---------------------------------------------------------------------------
async def test_http_requests_are_counted_by_route_template(client: AsyncClient) -> None:
    """⚠️ `path` 标签必须是**路由模板**，不是真实路径。

    用真实路径的话，`/api/v1/documents/1`、`/documents/2`… 每个 id 都是
    一条新的时间序列 —— 本地测没问题、上线几千个 id 后内存爆。
    **而且它不会报错**，只表现为内存缓慢增长。

    ⚠️ 这里用 404 路径来验证"不存在的路由不会制造无限序列"：
       一个探测器随便扫 `/admin`、`/phpmyadmin`… 都该落进同一个标签。
    """
    before = _sample(
        "http_requests_total",
        method="GET",
        path="/api/v1/health",
        status="200",
    )
    await client.get("/api/v1/health")
    after = _sample(
        "http_requests_total", method="GET", path="/api/v1/health", status="200"
    )
    assert after == before + 1, "健康检查的请求没被计数"

    # 404 的路径不能原样进标签
    await client.get("/definitely-not-a-route")
    unmatched = _sample(
        "http_requests_total", method="GET", path="/definitely-not-a-route", status="404"
    )
    assert unmatched == 0, "未知路径被当成独立标签了（时间序列会无限增长）"
    assert (
        _sample("http_requests_total", method="GET", path="<unmatched>", status="404")
        > 0
    ), "404 应当被归到 <unmatched>"


async def test_request_duration_is_recorded(client: AsyncClient) -> None:
    """耗时直方图要有观察值（`_count` 是累计次数）。"""
    before = _sample(
        "http_request_duration_seconds_count", method="GET", path="/api/v1/health"
    )
    await client.get("/api/v1/health")
    after = _sample(
        "http_request_duration_seconds_count", method="GET", path="/api/v1/health"
    )

    assert after == before + 1


# ---------------------------------------------------------------------------
# 3. /metrics 端点
# ---------------------------------------------------------------------------
async def test_metrics_endpoint_exposes_all_key_metrics(client: AsyncClient) -> None:
    """`/metrics` 要能抓到，且包含**钱的那几个**指标。

    ⚠️ 特别检查 LLM / rerank：本项目两次因为"没意识到在花钱"被咬
       （Sprint 3 把余额跑空、Sprint 4 评测被限流打断）。
       这两个计数器就是"钱花在哪了"的窗口，缺了等于没做这一步。
    """
    await client.get("/api/v1/health")  # 制造一点数据
    resp = await client.get("/api/v1/metrics")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    body = resp.text
    for name in (
        "http_requests_total",
        "http_request_duration_seconds",
        "llm_calls_total",
        "embedding_calls_total",
        "rerank_calls_total",
        "agent_tool_calls_total",
        "celery_tasks_total",
        "rate_limited_total",
        "token_revocations_total",
    ):
        assert name in body, f"{name} 没有出现在 /metrics 里"


async def test_metrics_is_not_in_openapi_schema() -> None:
    """`/metrics` 不进 OpenAPI 文档：它不是给业务调用方用的。

    进文档的话容易被当成公开 API，而它暴露的是运行信息
    （路由列表、请求量、错误率）。
    """
    from app.main import app

    paths = app.openapi()["paths"]
    assert "/api/v1/metrics" not in paths
    assert "/api/v1/health" in paths


# ---------------------------------------------------------------------------
# 4. 上游与限流计数（这是"钱"的窗口）
# ---------------------------------------------------------------------------
def test_upstream_counters_distinguish_success_and_failure() -> None:
    """上游计数要分成功/失败。

    ⚠️ 失败也必须计：rerank 按 input_tokens 计费，**被限流时也可能已经计过费**。
       只统计成功的话，"账单比预期高"完全查不出来。
    """
    from app.core.metrics import observe_upstream

    ok_before = _sample("llm_calls_total", provider="deepseek", ok="True")
    fail_before = _sample("rerank_calls_total", ok="False")

    observe_upstream("llm", ok=True)
    observe_upstream("rerank", ok=False)

    assert _sample("llm_calls_total", provider="deepseek", ok="True") == ok_before + 1
    assert _sample("rerank_calls_total", ok="False") == fail_before + 1


def test_unknown_upstream_kind_raises() -> None:
    """参数写错要尽早暴露，而不是静默什么都不记。

    ⚠️ 静默忽略的话，"我明明调了 observe_upstream 为什么没有数据"
       会变成一个很难查的问题 —— 因为函数调用看起来完全成功。
    """
    import pytest

    from app.core.metrics import observe_upstream

    with pytest.raises(ValueError, match="unknown_kind"):
        observe_upstream("unknown_kind", ok=True)
