"""工具注册表：按一次请求组装工具，并把工具定义导出给模型。

============= 为什么工具是"每次请求组装"而不是全局单例 =============

工具的依赖（检索器、改写器）可以是单例，但**工具列表本身**必须每次请求组装，
而且组装时不能把「当前是谁」塞进工具的 schema ——

    ❌ 错误做法：工具参数里带 user_id，由模型填
       -> 一次 prompt injection 就能让 A 读到 B 的数据（3.4 规则 ①）

    ✅ 正确做法：身份信息走 ToolContext，由代码在调用时注入
       -> 模型的 parameters 里**根本没有**这个字段

Sprint 4 只有 Knowledge 一个工具。等 Step 4.7 加上 Employee / Leave 工具时，
它们同样只在 `parameters` 里暴露"假别""年份"这种**不含身份**的参数。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.base import AgentTool
from app.agent.tools.employee import EmployeeTool
from app.agent.tools.knowledge import KnowledgeTool
from app.agent.tools.leave import LeaveQueryTool
from app.rag.query_rewriter import QueryRewriter
from app.rag.retriever import Retriever
from app.repositories.employee_repository import EmployeeRepository
from app.repositories.leave_repository import LeaveRepository


def build_tools(
    *,
    db: AsyncSession,
    retriever: Retriever,
    rewriter: QueryRewriter | None = None,
) -> list[AgentTool]:
    """构造本次请求可用的工具列表。

    依赖用**关键字参数**显式传入，不在这里 import 全局单例：
    调用方（service 层）负责装配，测试则直接注入假实现 ——
    这样工具层的测试不需要 Qdrant、不需要真的 embedding/rerank 服务。

    ⚠️ 三个工具分成两类，安全性要求不同：

        只读知识库   search_knowledge_base   —— 检索所有文档，与身份无关
        只读个人数据 get_my_employee_profile —— **只查 ctx.user_id 的数据**
                     query_my_leave_records

       后两个的参数表里**没有 user_id**（3.4 规则 ①）：
       身份由代码注入，模型无从指定查谁。
    """
    employee_repo = EmployeeRepository(db)

    return [
        KnowledgeTool(retriever=retriever, rewriter=rewriter),
        EmployeeTool(employee_repo=employee_repo),
        LeaveQueryTool(
            leave_repo=LeaveRepository(db),
            # 请假工具要读额度才能算出"剩余"—— 让计算发生在代码里，
            # 而不是让模型拿额度减已用（见 leave.py 的模块文档）
            employee_repo=employee_repo,
        ),
    ]


def tool_schemas(tools: list[AgentTool]) -> list[dict[str, Any]]:
    """把工具导出成模型能看懂的定义（OpenAI / LangChain 通用形状）。

    单独一个函数而不是让适配层直接读 tool 的属性：
    这样"给模型看的形状"只有一处实现，换框架时只改这里。
    """
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in tools
    ]


def find_tool(tools: list[AgentTool], name: str) -> AgentTool | None:
    """按名字找工具。找不到返回 None。

    将来会用到：如果模型幻觉出一个不存在的工具名，需要能明确报错
    （这属于 3.6 里的**配置类**错误 —— 该抛穿，而不是伪装成"查不到"）。
    """
    for tool in tools:
        if tool.name == name:
            return tool
    return None
