"""工具注册表的测试。

注册表很薄，但它承担一个**安全职责**：
    决定"哪些工具存在、每个工具暴露哪些参数给模型"。
所以这里重点断言 —— 导出的 schema 里**没有任何身份字段**。
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.registry import build_tools, find_tool, tool_schemas
from app.agent.tools.base import AgentTool, ToolContext, ToolResult
from app.agent.tools.knowledge import KnowledgeTool
from app.rag.retriever import RetrievedChunk

# ⚠️ 故意用**不是 1** 的项目 id：用 1 的话「写死成 1」的变异也能通过，
#    测试看起来在验证隔离、实际什么也没验证（Sprint 4 踩过同样的坑）。
PROJECT_ID = 42


class FakeRetriever:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def retrieve(self, query: str, **kwargs: object) -> list[RetrievedChunk]:
        self.calls.append({"query": query, **kwargs})
        return []


class FakeRewriter:
    async def rewrite(self, question: str, history: list[dict]) -> str:
        return question


class FakeClockTool:
    """一个最小实现，用来验证 AgentTool 是个真 Protocol。"""

    name = "now"
    description = "返回当前时间"
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        return ToolResult(content="2026-10-06")


def test_build_tools_returns_all_three_tools(db_session: AsyncSession) -> None:
    """Sprint 4 一共三个工具：知识库 + 员工档案 + 请假记录。"""
    tools = build_tools(db=db_session, retriever=FakeRetriever(), rewriter=FakeRewriter())

    assert len(tools) == 3
    names = [t.name for t in tools]
    assert names == [
        "search_knowledge_base",
        "get_my_employee_profile",
        "query_my_leave_records",
    ]


def test_build_tools_works_without_rewriter(db_session: AsyncSession) -> None:
    """rewriter 是可选的（便于做"改写有没有用"的对比）。"""
    tools = build_tools(db=db_session, retriever=FakeRetriever())

    assert isinstance(tools[0], KnowledgeTool)


def test_tool_schemas_use_openai_shape(db_session: AsyncSession) -> None:
    """导出的形状要能被 OpenAI / LangChain 直接吃下。"""
    tools = build_tools(db=db_session, retriever=FakeRetriever())

    schemas = tool_schemas(tools)

    for schema in schemas:
        assert schema["type"] == "function"
        assert set(schema["function"]) == {"name", "description", "parameters"}
    assert schemas[0]["function"]["name"] == "search_knowledge_base"


def test_exported_schema_leaks_no_identity_field(db_session: AsyncSession) -> None:
    """⚠️ 安全断言：**每一个**导出给模型的 schema 里都不能有身份字段。

    这是 3.4 规则 ① 的最后一道检查 —— 前面测的是各工具自己的 parameters，
    这里测的是"真正发给模型的那份东西"。两者不一致的话，
    真正生效的是这一份。

    ⚠️ 必须遍历**所有**工具：只查第一个的话，将来新增的工具漏了参数
       也发现不了（而新增的正是会碰个人数据的那些）。
    """
    schemas = tool_schemas(build_tools(db=db_session, retriever=FakeRetriever()))

    for schema in schemas:
        name = schema["function"]["name"]
        props = schema["function"]["parameters"]["properties"]
        for forbidden in (
            "user_id",
            "user",
            "employee_id",
            "tenant_id",
            "token",
            "password_hash",
        ):
            assert forbidden not in props, f"{name} 的 schema 里泄漏了 {forbidden}"


def test_personal_data_tools_take_no_identity_parameter(
    db_session: AsyncSession,
) -> None:
    """碰个人数据的两个工具，参数表里只能有"过滤条件"，不能有"查谁"。

    员工档案工具应当是**完全无参**的 —— 那是最彻底的防注入形式。
    """
    tools = build_tools(db=db_session, retriever=FakeRetriever())
    by_name = {t.name: t for t in tools}

    assert by_name["get_my_employee_profile"].parameters["properties"] == {}
    assert set(by_name["query_my_leave_records"].parameters["properties"]) == {
        "leave_type",
        "status",
        "year",
    }


def test_all_tools_reject_extra_properties(db_session: AsyncSession) -> None:
    """每个工具都要 `additionalProperties: False`。"""
    tools = build_tools(db=db_session, retriever=FakeRetriever())

    for tool in tools:
        assert tool.parameters.get("additionalProperties") is False, tool.name


def test_find_tool_by_name(db_session: AsyncSession) -> None:
    tools = build_tools(db=db_session, retriever=FakeRetriever())

    assert find_tool(tools, "search_knowledge_base") is tools[0]
    assert find_tool(tools, "query_my_leave_records") is tools[2]


def test_find_tool_returns_none_for_unknown_name(db_session: AsyncSession) -> None:
    """模型幻觉出不存在的工具名时返回 None，由调用方决定怎么处理。

    这属于**配置类**错误（不该发生）—— 调用方应该明确报错，
    而不是当成"查不到"静默继续（3.6）。
    """
    assert find_tool(build_tools(db=db_session, retriever=FakeRetriever()), "no_such_tool") is None


def test_agent_tool_protocol_is_runtime_checkable() -> None:
    """Protocol 要能用于 isinstance 检查（假工具在测试里很常见）。"""
    assert isinstance(FakeClockTool(), AgentTool)


def test_all_tools_satisfy_protocol(db_session: AsyncSession) -> None:
    for tool in build_tools(db=db_session, retriever=FakeRetriever()):
        assert isinstance(tool, AgentTool), tool.name


async def test_tools_are_stateless_across_calls(db_session: AsyncSession) -> None:
    """同一个工具实例可以被不同用户、不同会话反复调用。

    为什么重要：工具实例是按依赖构造的（不是按请求），如果它把
    ctx 存在自己身上，就会出现"上一个用户的信息泄漏给下一个用户"。
    这条测试锁定"身份只走 run() 的参数"这个设计。
    """
    retriever = FakeRetriever()
    tool = KnowledgeTool(retriever=retriever)

    await tool.run({"query": "a"}, ToolContext(user_id=1, db=db_session, project_id=1))
    await tool.run({"query": "b"}, ToolContext(user_id=2, db=db_session, project_id=1))

    assert len(retriever.calls) == 2
    assert not hasattr(tool, "user_id")
