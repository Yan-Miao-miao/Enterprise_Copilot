"""验证 langgraph 1.x 的真实 API —— 不调用任何模型，纯图结构。

为什么需要这个脚本（Step 4.1）：

    langgraph 1.x 和网上流行的 0.2/0.3 教程差异很大。`sprint4_design.md` 里
    关于 1.x 的描述是**解开 wheel 读源码**得到的，不是运行结果。文档里的东西
    必须真跑一次才算数 —— 这是 Sprint 2 的教训：`f"{doc_id}_{i}"` 当 Qdrant
    point id 看着完全合理，实测直接 ValueError。

它验证四件事：

    1. import 路径对不对（1.x 里 prebuilt 是独立包 langgraph-prebuilt）
    2. StateGraph 的建图 API 与条件边循环
    3. 带 reducer 的 state（add_messages）真的会累加消息而不是覆盖
    4. 工具的参数 schema 里**没有** user_id（对应设计文档 3.4 规则 ①）

运行方式（在 backend/ 目录下）：
    python ../scripts/smoke_langgraph.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Annotated, TypedDict

# 让脚本能 import app.*（和 check_models.py 一致的做法）
BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))


# ===========================================================================
# ⚠️ 模块级导入：这不是风格问题，是**必须**的
# ===========================================================================
# 本文件顶部有 `from __future__ import annotations`（PEP 563），所以下面
# `State` 里的 `Annotated[list, add_messages]` 会被存成**字符串**，直到
# StateGraph 内部调用 `get_type_hints()` 才求值 —— 而 get_type_hints 用的是
# **模块全局命名空间**。
#
# 实测踩到（Step 4.1，第一次运行这个脚本）：
#     只在函数内 `from langgraph.graph.message import add_messages`
#     -> StateGraph(State) 抛 NameError: name 'add_messages' is not defined
#
# 报错位置离真正的原因（reducer 没在模块顶层）隔了一层，很容易误判成
# "langgraph 版本不兼容"。app/agent/graph.py 里定义 AgentState 时必须照此办理。
_CORE_ERROR: Exception | None = None
_PREBUILT_ERROR: Exception | None = None

try:
    from langgraph.graph import END, START, StateGraph
    from langgraph.graph.message import add_messages
except Exception as exc:  # noqa: BLE001
    _CORE_ERROR = exc

try:
    # ⚠️ 1.x 起 prebuilt 是**独立包**（langgraph-prebuilt），不在 langgraph 里
    from langgraph.prebuilt import ToolNode, tools_condition  # noqa: F401
except Exception as exc:  # noqa: BLE001
    _PREBUILT_ERROR = exc


class State(TypedDict):
    """测试用 state。

    `Annotated[list, add_messages]` 里的 reducer 决定多个节点返回 messages 时
    是**追加**还是**覆盖**。没有它，后一个节点会把前一个的消息冲掉 ——
    Agent 的多轮工具调用会因此彻底失效。
    """

    messages: Annotated[list, add_messages]
    step: int


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def fail(msg: str) -> None:
    print(f"  [FAIL] {msg}")


def info(msg: str) -> None:
    print(f"         {msg}")


# ---------------------------------------------------------------------------
# 1. import 路径
# ---------------------------------------------------------------------------
def check_imports() -> bool:
    print("\n[1/4] import 路径")

    if _CORE_ERROR is not None:
        fail(f"langgraph 核心 import 失败：{_CORE_ERROR.__class__.__name__}: {_CORE_ERROR}")
        return False

    ok("langgraph.graph -> START / END / StateGraph")
    ok("langgraph.graph.message -> add_messages")

    # langgraph 1.x 没有根 __init__.py（是命名空间包），所以没有 __version__。
    # 这不是问题，只是说明"用 __version__ 判断版本"这条路走不通。
    try:
        import langgraph

        info(f"langgraph.__version__ = {getattr(langgraph, '__version__', '(无，命名空间包)')}")
    except Exception as exc:  # noqa: BLE001
        info(f"import langgraph 本身失败（可忽略）：{exc}")

    # 分开验证 prebuilt，是为了让"缺 langgraph-prebuilt"有一条明确的报错，
    # 而不是等到建图时才发现。
    if _PREBUILT_ERROR is not None:
        fail(
            f"langgraph.prebuilt import 失败：{_PREBUILT_ERROR.__class__.__name__}: "
            f"{_PREBUILT_ERROR}\n"
            "         → 1.x 起它来自独立包 langgraph-prebuilt，"
            "确认它已显式写进 requirements.txt"
        )
        return False

    ok("langgraph.prebuilt -> ToolNode / tools_condition")
    return True


# ---------------------------------------------------------------------------
# 2. 建图 + 异步执行（含条件边循环）
# ---------------------------------------------------------------------------
async def check_graph() -> bool:
    print("\n[2/4] 建图与异步执行")

    if _CORE_ERROR is not None:
        fail("跳过：langgraph 核心 import 失败")
        return False

    def planner(state: State) -> dict:
        """模拟 Agent 的决策节点：追加一条消息并把 step +1。"""
        return {"messages": [("ai", "planning")], "step": state.get("step", 0) + 1}

    def finish(state: State) -> dict:
        return {"messages": [("ai", "done")]}

    def route(state: State) -> str:
        # 条件边：step 还没到 1 就再跑一次 planner（形成循环），否则收尾
        return "finish" if state.get("step", 0) >= 1 else "planner"

    builder = StateGraph(State)
    builder.add_node("planner", planner)
    builder.add_node("finish", finish)
    builder.add_edge(START, "planner")
    builder.add_conditional_edges(
        "planner", route, {"planner": "planner", "finish": "finish"}
    )
    builder.add_edge("finish", END)

    try:
        graph = builder.compile()
    except Exception as exc:  # noqa: BLE001
        fail(f"compile() 失败：{exc.__class__.__name__}: {exc}")
        return False

    ok("StateGraph 的 add_node / add_edge / add_conditional_edges / compile 均可用")

    try:
        result = await graph.ainvoke({"messages": [("user", "hi")], "step": 0})
    except Exception as exc:  # noqa: BLE001
        fail(f"ainvoke() 失败：{exc.__class__.__name__}: {exc}")
        return False

    messages = result.get("messages") or []
    ok(f"ainvoke() 返回 {len(messages)} 条消息，step={result.get('step')}")
    for m in messages:
        info(f"  {type(m).__name__}: {getattr(m, 'content', m)!r}")

    # 关键断言 1：add_messages 必须是**追加**语义（1 条 user + 2 条 ai = 3 条）。
    # 如果 reducer 没生效，这里会是 1 条 —— 那 Agent 的多轮上下文就全错了。
    if len(messages) != 3:
        fail(f"add_messages 没有累加：期望 3 条，实际 {len(messages)} 条")
        return False
    ok("add_messages 是追加语义（3 条消息），多轮上下文可用")

    # 关键断言 2：条件边真的走了循环（planner 只执行一次就收敛）
    if result.get("step") != 1:
        fail(f"条件边/循环行为异常：step={result.get('step')}，期望 1")
        return False
    ok("条件边按预期路由（循环 → 终止）")
    return True


# ---------------------------------------------------------------------------
# 3. 工具定义与参数 schema
# ---------------------------------------------------------------------------
async def check_tool_binding() -> bool:
    print("\n[3/4] 工具定义与参数 schema")

    try:
        from langchain_core.tools import StructuredTool
    except Exception as exc:  # noqa: BLE001
        fail(f"import langchain_core.tools 失败：{exc.__class__.__name__}: {exc}")
        return False

    async def query_leave(leave_type: str, year: int) -> str:
        """查询指定假别和年份的已用天数。"""
        return f"{year} 年 {leave_type} 已用 3 天"

    try:
        tool = StructuredTool.from_function(
            coroutine=query_leave,
            name="query_leave",
            description="查询当前登录用户的请假记录（只读）",
        )
    except Exception as exc:  # noqa: BLE001
        fail(f"StructuredTool.from_function 失败：{exc.__class__.__name__}: {exc}")
        return False

    ok(f"StructuredTool 构造成功：name={tool.name}")

    # 取出模型能填的参数名（两种 args_schema 形态都兼容）
    schema = getattr(tool, "args_schema", None)
    props: dict = {}
    if isinstance(schema, dict):
        props = schema.get("properties", {}) or {}
    elif schema is not None and hasattr(schema, "model_json_schema"):
        props = (schema.model_json_schema() or {}).get("properties", {}) or {}
    info(f"args_schema 类型 = {type(schema).__name__}")
    info(f"模型可填参数 = {list(props)}")

    if not props:
        fail("没能取到参数 schema —— 需要换一种读取方式再确认")
        return False

    # ★ 这是设计文档 3.4 规则 ① 的落地检查：
    #   模型可填的参数里**不能**有 user_id，它必须由代码（闭包/上下文）注入，
    #   否则 prompt injection 可以让模型指定别人的 user_id 越权读取。
    if "user_id" in props:
        fail("参数 schema 里出现了 user_id —— 这会允许模型自行指定用户，越权风险")
        return False
    ok("参数 schema 里没有 user_id（符合 3.4 规则 ① 的设计）")
    return True


# ---------------------------------------------------------------------------
# 4. langgraph.types 的关键符号
# ---------------------------------------------------------------------------
def check_types() -> bool:
    print("\n[4/4] langgraph.types 的公开符号")
    try:
        from langgraph.types import Command, interrupt  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        fail(f"langgraph.types import 失败：{exc.__class__.__name__}: {exc}")
        return False
    ok("interrupt / Command 可用（Step 4.10 写操作的确认机制会用到）")
    return True


async def main() -> int:
    print("=" * 68)
    print("  Enterprise Copilot - LangGraph 1.x API 冒烟检查")
    print("=" * 68)

    results = {
        "import 路径": check_imports(),
        "建图与异步执行": await check_graph(),
        "工具定义与参数 schema": await check_tool_binding(),
        "langgraph.types 符号": check_types(),
    }

    print("\n" + "=" * 68)
    print("  检查结果汇总")
    print("=" * 68)
    for name, passed in results.items():
        print(f"  {'[OK]  ' if passed else '[FAIL]'} {name}")

    all_passed = all(results.values())
    print()
    if all_passed:
        print("  Step 4.1 的 LangGraph 部分全部通过，文档中关于 1.x 的 API 描述属实。")
    else:
        print("  存在失败项 —— 说明 sprint4_design.md 里对应的描述需要修正。")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
