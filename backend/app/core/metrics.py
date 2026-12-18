"""Prometheus 指标（Sprint 5 Step 5.7）。

============= ⚠️ 指标里最该有的是"钱的那几个" =============

本项目已经**两次**因为"没意识到在花钱"被咬：

    Sprint 3  评测反复跑，把 API 余额跑空
    Sprint 4  评测被上游限流打断，而且日志里看不出根因

所以除常规的 HTTP 指标外，**必须**有 LLM / rerank / embedding 的调用计数。
它们是把"花钱"变成可见的最直接手段 —— 没有它们的话，
"这个月为什么账单这么高"只能靠翻日志数。

============= 基数（cardinality）的坑 =============

Prometheus 的每个标签组合都是一条独立的时间序列。**绝不能把
用户输入放进标签**（如 `question` / `query`）—— 那样每次请求都产生
新序列，内存会一路涨到把服务撑爆。

所以标签只用**有限枚举**：`method` / `path`（路由模板）/ `status`，
以及工具名、模型名这类固定集合。

⚠️ `path` 用**路由模板**而不是真实路径：
   `/api/v1/documents/{document_id}` 而不是 `/api/v1/documents/42`。
   用真实路径的话，每个文档 id 都会变成一条新序列 —— 这正是 A2 里
   反复警告的基数问题，而且它很隐蔽：本地测没问题，上线几千个 id 后内存爆。

============= 为什么在模块级创建指标 =============

`prometheus_client` 的注册表是**进程级单例**：同名指标重复创建会
`Duplicated timeseries in CollectorRegistry` 报错。放在模块级
（只在第一次 import 时执行）是最稳的写法 —— 测试里反复 import 也不会重复注册。

============= 这个模块不 import 业务代码 =============

指标应当能被任何层调用（rag / agent / api / worker），所以它只依赖
prometheus_client 本身，不反向依赖业务模块，避免循环导入。
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
http_requests_total = Counter(
    "http_requests_total",
    "HTTP 请求数",
    ["method", "path", "status"],
)

http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "path"],
    # 默认桶是 5ms~10s，对"一次 agent 问答要 11 秒"来说上限太低，
    # 会把所有慢请求都塞进 +Inf 桶，等于看不出慢到什么程度。
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
)

# ---------------------------------------------------------------------------
# ⚠️ 上游调用：这三个是"钱"的窗口
# ---------------------------------------------------------------------------
llm_calls_total = Counter(
    "llm_calls_total",
    "LLM 调用次数（每次都是钱）",
    ["provider", "ok"],  # provider: deepseek / openai（agent 那条路径）
)

embedding_calls_total = Counter(
    "embedding_calls_total",
    "embedding 调用次数（本项目用的模型免费，但会限流）",
    ["ok"],
)

rerank_calls_total = Counter(
    "rerank_calls_total",
    "rerank 调用次数（**按 input_tokens 计费**，是花费大头）",
    ["ok"],
)

# ---------------------------------------------------------------------------
# Agent 与后台任务
# ---------------------------------------------------------------------------
agent_tool_calls_total = Counter(
    "agent_tool_calls_total",
    "Agent 工具调用次数",
    ["tool", "ok"],  # tool 是固定集合（3 个工具），基数安全
)

celery_tasks_total = Counter(
    "celery_tasks_total",
    "Celery 任务数",
    ["task", "status"],  # status: received / succeeded / failed / retried
)

# ---------------------------------------------------------------------------
# 限流
# ---------------------------------------------------------------------------
rate_limited_total = Counter(
    "rate_limited_total",
    "被限流拒绝的请求数",
    ["scope"],
)

# ---------------------------------------------------------------------------
# 吊销（Sprint 5 Step 5.3b）
# ---------------------------------------------------------------------------
token_revocations_total = Counter(
    "token_revocations_total",
    "token 吊销次数",
    ["kind"],  # blacklist（单个）/ family（家族重放）
)

# ⚠️ 这里刻意**没有**"当前向量库点数"这类 Gauge：
#    它需要一个异步调用来取值，而指标应当能被同步地读、也不能让 /metrics
#    去发网络请求（抓取频率很高）。声明一个永远没人填的 Gauge 更糟 ——
#    它会被当成 0 读走，属于**误导**而不是"暂时没数据"。
#    这类"当前状态"更适合放在 `/ready`（那里本来就查外部依赖）。


def observe_http(*, method: str, path: str, status_code: int, seconds: float) -> None:
    """记录一次 HTTP 请求。

    ⚠️ `path` 必须是**路由模板**（FastAPI 的 `request.scope["route"].path`），
       不是真实路径 —— 见模块 docstring 里的基数说明。
    """
    http_requests_total.labels(method=method, path=path, status=str(status_code)).inc()
    http_request_duration_seconds.labels(method=method, path=path).observe(seconds)


def observe_upstream(kind: str, *, ok: bool, provider: str = "") -> None:
    """记录一次上游模型调用。`kind` 取 llm / embedding / rerank。

    用统一入口是为了**不漏**：新增一个上游调用点时，
    只需要调这一个函数，而不是记住"要去 import 哪个指标"。
    """
    if kind == "llm":
        llm_calls_total.labels(provider=provider or "deepseek", ok=str(ok)).inc()
    elif kind == "embedding":
        embedding_calls_total.labels(ok=str(ok)).inc()
    elif kind == "rerank":
        rerank_calls_total.labels(ok=str(ok)).inc()
    else:  # pragma: no cover - 参数写错时尽早暴露
        raise ValueError(f"未知的上游类型: {kind}")
