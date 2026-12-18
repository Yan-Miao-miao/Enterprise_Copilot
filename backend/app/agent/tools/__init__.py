"""Agent 工具层。

对外只暴露两样东西：
    - `base` 里的三个核心类型（AgentTool / ToolContext / ToolResult）
    - 各个具体工具

⚠️ 本包**不 import 任何 langchain / langgraph** —— 见 base.py 的模块文档。
"""

from app.agent.tools.base import (
    AgentTool,
    ToolContext,
    ToolResult,
    coerce_enum_arg,
    coerce_int_arg,
    truncate_tool_result,
)
from app.agent.tools.employee import EmployeeTool
from app.agent.tools.knowledge import KnowledgeTool
from app.agent.tools.leave import LeaveQueryTool

__all__ = [
    "AgentTool",
    "ToolContext",
    "ToolResult",
    "KnowledgeTool",
    "EmployeeTool",
    "LeaveQueryTool",
    "coerce_enum_arg",
    "coerce_int_arg",
    "truncate_tool_result",
]
