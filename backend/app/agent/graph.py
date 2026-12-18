"""Agent 的 LangGraph 编排。

============= 图的形状 =============

    START ─> decide ──(没有 tool_calls)──────────────────> END
                │
                ├──(有 tool_calls 且 step < 上限)──> tools ──> decide
                │
                └──(有 tool_calls 但 step 已达上限)──> give_up ──> END

`decide`   = 一次模型决策（顺带把 step +1）
`tools`    = 执行这一轮请求的所有工具，把结果作为 ToolMessage 塞回消息序列
`give_up`  = **干净收尾**：只把 truncated 置真，不抛异常

============= 为什么"到上限"要走 give_up 而不是靠框架抛异常 =============

框架的 `recursion_limit` 触发方式是**抛 GraphRecursionError**。用户看到的是
500 错误、前端弹"服务器错误"，而实际情况只是"这个问题需要更多步骤"——
那应该是一个**正常回答**（"我查到了 X 但没能确认 Y"），不是崩溃。

所以主保护是 state 里的 step 计数器（见 3.6），`recursion_limit` 只作兜底：
万一计数器写错了（比如条件边判断反了），它还能拦住无限循环。
两条防线都配了日志，触发兜底时会明确报错，而不是悄悄降级。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from operator import add
from typing import Annotated, Any, TypedDict

from langchain_core.messages import BaseMessage, ToolMessage

# ⚠️⚠️ reducer（add_messages）必须在**模块顶层** import，不能挪进函数里。
#
#    本文件有 `from __future__ import annotations`，所以下面 AgentState 里
#    `Annotated[list, add_messages]` 会先被存成**字符串**，直到 StateGraph
#    内部调用 get_type_hints() 才求值 —— 而那是用**模块全局命名空间**求值的。
#
#    只在函数内 import 的话会抛：
#        NameError: name 'add_messages' is not defined
#    而且报错位置在 langgraph 内部（graph/state.py -> get_type_hints），
#    离真正的原因隔了一层，很容易误判成"langgraph 版本不兼容"。
#    Step 4.1 实测踩到，见 sprint4_design 第 9 节陷阱表。
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from app.agent.adapter import (
    AgentModel,
    build_initial_messages,
    history_to_messages,  # noqa: F401  (re-export，方便调用方从这一处引用)
)
from app.agent.registry import find_tool
from app.agent.tools.base import AgentTool, ToolContext
from app.core.config import settings
from app.core.exceptions import AgentError, InvalidQuestionError
from app.core.logging import get_logger
from app.core.metrics import agent_tool_calls_total
from app.rag.prompt import is_refusal
from app.rag.retriever import dedupe_source_refs

logger = get_logger(__name__)

# 轨迹里每条结果摘要的最大长度。
# 不存全文：轨迹是给人快速扫的，全文会把它撑成第二个内容副本。
TRACE_SUMMARY_MAX_CHARS = 120

# 达到步数上限时给用户的答复。
# 为什么由代码固定，而不是让模型"随便说点什么"：
#   到上限时最后一条模型消息往往是"我要调工具"（没有正文），
#   硬凑一句会像是模型的结论，而它其实没下结论。
#   如实说明"没查完、建议拆细"比编一句话有用。
TRUNCATED_TEXT = (
    "抱歉，这个问题需要多步查询才能完成，我没能在限定步数内给出完整答案。"
    "建议把问题拆得更具体一些，或者分几次提问。"
)


class AgentState(TypedDict):
    """图的共享状态。

    ⚠️ `tool_calls` 和 `sources` 必须带 `operator.add` reducer。
       不带的话，第二轮工具调用会**覆盖**第一轮的结果 ——
       表现为"连续调两个工具时引用只剩最后一个"，而且不报错。
       （`messages` 用 `add_messages` 是同理：它是追加语义。）
    """

    messages: Annotated[list, add_messages]
    step: int
    # 轨迹：每次工具调用的 {name, args, ok, result_summary, ms}，落库用
    tool_calls: Annotated[list, add]
    # 每次工具调用返回的引用来源（平铺累积），收尾时统一去重
    sources: Annotated[list, add]
    truncated: bool


#: 进度回调：Agent 在调工具前后会调它，把进度推给调用方（流式接口用）。
#: 事件形如 {"type": "tool_call", "index": 1, "name": ..., "args": {...}}
#:         {"type": "tool_result", "index": 1, "name": ..., "ok": ..., "ms": ...}
ProgressCallback = Callable[[dict], Awaitable[None]]


@dataclass
class AgentRunResult:
    """一次 Agent 问答的结果。

    与 `ChatResult` 的分工：这里只负责"Agent 跑出了什么"，
    落库/会话归属那些事归 service 层。
    """

    answer: str
    sources: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    steps: int = 0
    truncated: bool = False
    refused: bool = False


def build_agent_graph(
    *,
    model: AgentModel,
    tools: list[AgentTool],
    ctx: ToolContext,
    max_steps: int,
    on_progress: ProgressCallback | None = None,
):
    """编译 Agent 图。

    ⚠️ 每次请求都要重新编译：工具的执行依赖当前请求的 `ctx`（含 user_id），
       不能跨请求复用同一个已编译的图。编译本身很便宜（不涉及网络），
       相对一次模型调用可以忽略。

    `on_progress` 用于把"正在调哪个工具"实时推给调用方（流式接口用）。
    ⚠️ 它**故意不做 try/except**：回调抛异常（比如客户端已断开、
       SSE 写不进去）就应该让整次运行停下来 —— 继续跑下去只是白烧额度。
    """

    async def decide(state: AgentState) -> dict:
        """一次模型决策。"""
        step = state.get("step", 0) + 1
        logger.info("Agent 决策", step=step, max_steps=max_steps)
        response = await model.ainvoke(state["messages"])
        return {"messages": [response], "step": step}

    async def execute_tools(state: AgentState) -> dict:
        """执行这一轮请求的所有工具。

        为什么自己写而不用预置的 `ToolNode`：
            1. 未知工具名要变成**明确的 AgentError**（配置类错误，见 3.6），
               而不是框架自己抛的裸异常
            2. 轨迹和引用要能直接写进 state（预置节点只写 messages，
               那些额外输出只能走旁路收集器，更绕也更难测）
            3. 顺序执行，轨迹顺序 == 模型请求顺序，断言起来干净
        """
        last = state["messages"][-1]
        calls = list(getattr(last, "tool_calls", None) or [])

        tool_messages: list[BaseMessage] = []
        trace: list[dict] = []
        refs: list[dict] = []

        # 编号跨轮连续：state["tool_calls"] 里已经累积了前几轮的轨迹，
        # 所以 index 从它之后接着数。这样前端拿 index 就能唯一配对
        # tool_call 与 tool_result（同名工具在一轮里可能被调多次）。
        base_index = len(state.get("tool_calls") or [])

        for offset, call in enumerate(calls):
            name = call.get("name") or ""
            args = call.get("args") or {}
            call_id = call.get("id") or name
            index = base_index + offset + 1

            tool = find_tool(tools, name)
            if tool is None:
                # 配置类错误：模型幻觉出了一个不存在的工具。
                # 必须抛穿让人看到 —— 伪装成"查不到"会让这个 bug 永远发现不了。
                available = ", ".join(t.name for t in tools)
                raise AgentError(
                    f"模型请求了不存在的工具 {name!r}（可用工具：{available}）"
                )

            if on_progress is not None:
                # 执行**之前**就发：agent 模式下最长的等待是"正在调工具"，
                # 等它跑完再发就失去意义了。
                await on_progress(
                    {"type": "tool_call", "index": index, "name": name, "args": args}
                )

            started = time.perf_counter()
            result = await tool.run(args, ctx)
            elapsed_ms = int((time.perf_counter() - started) * 1000)

            # 工具调用计数。`name` 是固定枚举（工具只有几个），基数安全；
            # ⚠️ 绝不能把 `args` 或用户问题做成标签 —— 那会让时间序列无限增长。
            agent_tool_calls_total.labels(tool=name, ok=str(result.ok)).inc()

            if on_progress is not None:
                await on_progress(
                    {
                        "type": "tool_result",
                        "index": index,
                        "name": name,
                        "ok": result.ok,
                        "ms": elapsed_ms,
                        "summary": (result.content or "")[:TRACE_SUMMARY_MAX_CHARS],
                        "error_code": (result.meta or {}).get("error_code"),
                        # 与落库的轨迹保持一致：流式看到的和事后查到的应当一样
                        "meta": dict(result.meta or {}),
                    }
                )

            tool_messages.append(
                ToolMessage(content=result.content, tool_call_id=str(call_id))
            )
            trace.append(
                {
                    "name": name,
                    "args": args,
                    "ok": result.ok,
                    "result_summary": (result.content or "")[:TRACE_SUMMARY_MAX_CHARS],
                    "ms": elapsed_ms,
                    # 工具自己的排查信息（如 Knowledge 工具实际用于检索的
                    # **改写后**的问题）。排查"为什么答错"时，这一段常常是
                    # 唯一能解释"检索为什么没命中"的线索。
                    "meta": dict(result.meta or {}),
                }
            )
            refs.extend(result.sources)

            logger.info(
                "工具执行完成",
                tool=name,
                ok=result.ok,
                ms=elapsed_ms,
                sources=len(result.sources),
            )

        # 注意 sources 返回的是**平铺列表**，operator.add 会把它累加到 state 上
        return {"messages": tool_messages, "tool_calls": trace, "sources": refs}

    def give_up(state: AgentState) -> dict:
        """到上限了：只标记，不抛异常（见模块文档）。"""
        logger.warning(
            "Agent 达到步数上限，干净收尾",
            step=state.get("step", 0),
            max_steps=max_steps,
        )
        return {"truncated": True}

    def route_after_decide(state: AgentState) -> str:
        """决定下一步：执行工具 / 收尾 / 到上限。"""
        last = state["messages"][-1]
        pending = bool(getattr(last, "tool_calls", None))

        if not pending:
            return "answer"
        if state.get("step", 0) >= max_steps:
            return "give_up"
        return "tools"

    builder = StateGraph(AgentState)
    builder.add_node("decide", decide)
    builder.add_node("tools", execute_tools)
    builder.add_node("give_up", give_up)

    builder.add_edge(START, "decide")
    builder.add_conditional_edges(
        "decide",
        route_after_decide,
        {"answer": END, "tools": "tools", "give_up": "give_up"},
    )
    builder.add_edge("tools", "decide")
    builder.add_edge("give_up", END)

    return builder.compile()


async def run_agent(
    *,
    model: AgentModel,
    tools: list[AgentTool],
    ctx: ToolContext,
    question: str,
    history: list[dict] | None = None,
    max_steps: int | None = None,
    on_progress: ProgressCallback | None = None,
) -> AgentRunResult:
    """跑一次完整的 Agent 问答。

    Args:
        on_progress: 可选。工具执行前后各回调一次，用于把进度推给前端
                     （流式接口用）。回调抛异常会中止整次运行 —— 那是
                     有意为之：客户端已断开时继续跑只是白烧额度。

    Raises:
        InvalidQuestionError: 提问为空或纯空白。
        AgentError: 编排失败（模型请求了不存在的工具、跑完循环却没有产出、
                    或兜底防线被触发）。
    """
    normalized = (question or "").strip()
    if not normalized:
        raise InvalidQuestionError()

    limit = settings.AGENT_MAX_STEPS if max_steps is None else max_steps
    if limit <= 0:
        raise AgentError(f"AGENT_MAX_STEPS 必须为正数，当前为 {limit}")

    # 把工具定义绑到模型上。传的是**我们的 JSON Schema**（实测原样上线路）。
    bound = model.bind_tools([_tool_schema(t) for t in tools])

    graph = build_agent_graph(
        model=bound, tools=tools, ctx=ctx, max_steps=limit, on_progress=on_progress
    )

    initial_state: AgentState = {
        "messages": build_initial_messages(history or [], normalized),
        "step": 0,
        "tool_calls": [],
        "sources": [],
        "truncated": False,
    }

    try:
        final = await graph.ainvoke(
            initial_state,
            # 兜底防线。正常情况下永远走不到 —— 走到这里说明主保护失效了。
            config={"recursion_limit": settings.AGENT_RECURSION_LIMIT},
        )
    except GraphRecursionError as exc:
        raise AgentError(
            f"Agent 循环触发了框架兜底上限（recursion_limit="
            f"{settings.AGENT_RECURSION_LIMIT}）。这说明 step 计数器没生效，"
            f"请检查 build_agent_graph 的 route_after_decide 与 "
            f"AGENT_RECURSION_LIMIT > 2 * AGENT_MAX_STEPS 这条自检"
        ) from exc

    return _to_result(final)


def _tool_schema(tool: AgentTool) -> dict[str, Any]:
    """单个工具的 OpenAI 形状定义。

    与 `app/agent/registry.py::tool_schemas` 保持一致 —— 这里复用同一形状，
    只是少一层列表包装。
    """
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


def _to_result(final: dict) -> AgentRunResult:
    """把图跑完的最终状态整理成结果。"""
    truncated = bool(final.get("truncated"))
    messages = list(final.get("messages") or [])
    sources = dedupe_source_refs(list(final.get("sources") or []))

    if truncated:
        answer = TRUNCATED_TEXT
    else:
        last = messages[-1] if messages else None
        content = getattr(last, "content", "") or ""
        answer = str(content).strip()
        if not answer:
            # 不该发生（没截断就说明最后一条是模型的正文）。
            # 静默返回空串会让历史里出现一条没有内容的回答，更难排查。
            raise AgentError("模型跑完了整个循环却没有任何产出")

    result = AgentRunResult(
        answer=answer,
        sources=sources,
        tool_calls=list(final.get("tool_calls") or []),
        steps=int(final.get("step") or 0),
        truncated=truncated,
        refused=is_refusal(answer),
    )

    logger.info(
        "Agent 运行结束",
        steps=result.steps,
        tool_calls=len(result.tool_calls),
        sources=len(result.sources),
        truncated=result.truncated,
        refused=result.refused,
    )
    return result
