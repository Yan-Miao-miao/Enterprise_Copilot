"""Agent 图的测试。

**全部用脚本化的假模型 + 假工具，不联网、零 API 成本。**

一个"假模型"长这样：给它一个预设的消息序列，它按顺序返回 ——
于是"Agent 会不会连续调两个工具""到上限会不会干净收尾""工具报错会不会崩"
这些**行为**都能被精确断言，而不需要真去问模型。

⚠️ 这正是 3.2「工具层与编排解耦」的收益：不用 mock 框架内部，
只要满足 `AgentModel` Protocol 就行。
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import (
    TRUNCATED_TEXT,
    AgentRunResult,
    build_agent_graph,  # noqa: F401  (被下面 import 检查覆盖)
    run_agent,
)
from app.agent.tools.base import ToolContext, ToolResult
from app.core.config import settings
from app.core.exceptions import AgentError, InvalidQuestionError
from app.rag.prompt import REFUSAL_TEXT

# ⚠️ 故意用**不是 1** 的项目 id：用 1 的话「写死成 1」的变异也能通过，
#    测试看起来在验证隔离、实际什么也没验证（Sprint 4 踩过同样的坑）。
PROJECT_ID = 42

# ---------------------------------------------------------------------------
# 假模型 / 假工具
# ---------------------------------------------------------------------------
class ScriptedModel:
    """按预设序列返回消息的假模型。"""

    def __init__(self, script: list[AIMessage]) -> None:
        self.script = list(script)
        self.calls: list[list] = []
        self.bound_tools: list | None = None

    def bind_tools(self, tools: list, **kwargs: object) -> "ScriptedModel":
        self.bound_tools = list(tools)
        return self

    async def ainvoke(self, messages: list) -> AIMessage:
        self.calls.append(list(messages))
        if not self.script:
            raise AssertionError(
                f"假模型脚本用完了 —— 图比预期多跑了 {len(self.calls)} 轮"
            )
        return self.script.pop(0)


def answer(text: str) -> AIMessage:
    return AIMessage(content=text)


def call(name: str, args: dict | None = None, call_id: str = "c1") -> AIMessage:
    """构造一条"模型要求调工具"的消息。"""
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args or {}, "id": call_id, "type": "tool_call"}
        ],
    )


def call_many(*specs: tuple[str, dict, str]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": n, "args": a, "id": i, "type": "tool_call"} for n, a, i in specs
        ],
    )


class FakeTool:
    """可控的假工具。"""

    def __init__(
        self,
        name: str = "search_knowledge_base",
        *,
        results: list[ToolResult] | None = None,
        exc: Exception | None = None,
    ) -> None:
        self.name = name
        self.description = "假工具"
        self.parameters = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        }
        self._results = list(results or [ToolResult(content="工具结果")])
        self.exc = exc
        self.calls: list[dict] = []

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        self.calls.append(args)
        if self.exc is not None:
            raise self.exc
        if not self._results:
            raise AssertionError("假工具的结果用完了")
        return self._results.pop(0)


def _ctx(db_session: AsyncSession, user_id: int = 1) -> ToolContext:
    return ToolContext(user_id=user_id, db=db_session, project_id=PROJECT_ID)


def _src(document_id: int = 1, chunk_index: int = 0, score: float = 0.9) -> dict:
    return {
        "document_id": document_id,
        "chunk_index": chunk_index,
        "filename": "制度.md",
        "score": score,
        "text": f"片段 {document_id}-{chunk_index}",
    }


# ---------------------------------------------------------------------------
# 分支 1：不需要工具
# ---------------------------------------------------------------------------
async def test_direct_answer_without_tools(db_session: AsyncSession) -> None:
    model = ScriptedModel([answer("年假按司龄分档。")])

    result = await run_agent(
        model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="年假怎么算"
    )

    assert isinstance(result, AgentRunResult)
    assert result.answer == "年假按司龄分档。"
    assert result.tool_calls == []
    assert result.sources == []
    assert result.steps == 1
    assert result.truncated is False


async def test_refusal_is_detected(db_session: AsyncSession) -> None:
    """模型自己判断"答不出来"时，refused 要为真（复用 prompt.py 的判定）。"""
    model = ScriptedModel([answer(REFUSAL_TEXT)])

    result = await run_agent(
        model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="食堂菜单"
    )

    assert result.refused is True


# ---------------------------------------------------------------------------
# 分支 2：一次工具调用
# ---------------------------------------------------------------------------
async def test_single_tool_call(db_session: AsyncSession) -> None:
    tool = FakeTool(results=[ToolResult(content="检索到：年假 5 天", sources=[_src()])])
    model = ScriptedModel([call("search_knowledge_base", {"query": "年假"}), answer("5 天。")])

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="年假几天"
    )

    assert result.answer == "5 天。"
    assert result.steps == 2
    assert tool.calls == [{"query": "年假"}]
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["name"] == "search_knowledge_base"
    assert result.tool_calls[0]["args"] == {"query": "年假"}
    assert result.tool_calls[0]["ok"] is True


async def test_tool_result_reaches_the_model(db_session: AsyncSession) -> None:
    """工具结果必须作为 ToolMessage 回到消息序列里 —— 否则模型看不到检索内容。"""
    tool = FakeTool(results=[ToolResult(content="检索到：年假 5 天")])
    model = ScriptedModel([call("search_knowledge_base"), answer("好")])

    await run_agent(model=model, tools=[tool], ctx=_ctx(db_session), question="q")

    second_round = model.calls[1]
    tool_messages = [m for m in second_round if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 1
    assert tool_messages[0].content == "检索到：年假 5 天"


async def test_tool_sources_become_result_sources(db_session: AsyncSession) -> None:
    tool = FakeTool(results=[ToolResult(content="x", sources=[_src(7, 3)])])
    model = ScriptedModel([call("search_knowledge_base"), answer("好")])

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="q"
    )

    assert len(result.sources) == 1
    assert result.sources[0]["document_id"] == 7
    assert result.sources[0]["chunk_index"] == 3


# ---------------------------------------------------------------------------
# 分支 3：连续两次工具调用（跨轮 & 同轮）
# ---------------------------------------------------------------------------
async def test_two_tool_calls_in_separate_rounds(db_session: AsyncSession) -> None:
    """跨轮连续调两个工具 —— 引用要累积而不是覆盖。

    ⚠️ 这条正是 AgentState 里 `sources` 必须带 `operator.add` reducer 的原因：
       不带 reducer 的话第二轮会覆盖第一轮，表现为"引用只剩最后一个"，
       而且**不报错**。
    """
    tool = FakeTool(
        results=[
            ToolResult(content="第一次", sources=[_src(1, 0)]),
            ToolResult(content="第二次", sources=[_src(2, 0)]),
        ]
    )
    model = ScriptedModel(
        [
            call("search_knowledge_base", {"query": "制度"}, "c1"),
            call("search_knowledge_base", {"query": "我的记录"}, "c2"),
            answer("综合答复"),
        ]
    )

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="综合问题"
    )

    assert result.steps == 3
    assert len(result.tool_calls) == 2
    assert {s["document_id"] for s in result.sources} == {1, 2}, "两次的引用都要在"
    assert len(tool.calls) == 2


async def test_multiple_tool_calls_in_one_round(db_session: AsyncSession) -> None:
    """同一条消息里请求两个工具 —— 都要执行。"""
    tool = FakeTool(
        results=[
            ToolResult(content="A", sources=[_src(1, 0)]),
            ToolResult(content="B", sources=[_src(2, 0)]),
        ]
    )
    model = ScriptedModel(
        [call_many(("search_knowledge_base", {"query": "a"}, "c1"),
                   ("search_knowledge_base", {"query": "b"}, "c2")), answer("好")]
    )

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="q"
    )

    assert len(result.tool_calls) == 2
    assert len(result.sources) == 2
    # 第二轮模型应该看到**两条** ToolMessage
    tool_messages = [m for m in model.calls[1] if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 2


async def test_duplicate_sources_are_deduped(db_session: AsyncSession) -> None:
    """两次调用返回**同一个** chunk 时，引用只保留一条。

    去重键是 (document_id, chunk_index)；分数保留较高的那次。
    """
    tool = FakeTool(
        results=[
            ToolResult(content="A", sources=[_src(1, 0, score=0.5)]),
            ToolResult(content="B", sources=[_src(1, 0, score=0.9)]),
        ]
    )
    model = ScriptedModel(
        [
            call("search_knowledge_base", {}, "c1"),
            call("search_knowledge_base", {}, "c2"),
            answer("好"),
        ]
    )

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="q"
    )

    assert len(result.sources) == 1
    assert result.sources[0]["score"] == 0.9, "同一 chunk 保留较高分"


# ---------------------------------------------------------------------------
# 分支 4：达到步数上限 —— 必须干净收尾
# ---------------------------------------------------------------------------
async def test_reaches_max_steps_cleanly(db_session: AsyncSession) -> None:
    """⚠️ 到上限要**正常返回**，不是抛异常。

    框架的 recursion_limit 触发方式是抛 GraphRecursionError，
    用户会看到 500；而"这个问题需要更多步骤"应该是一个正常回答。
    这条测试锁定这个区别。
    """
    tool = FakeTool(results=[ToolResult(content="每次都有结果")])
    # max_steps=1：第一轮决策后就有 tool_calls 且已达上限 -> give_up
    model = ScriptedModel([call("search_knowledge_base")])

    result = await run_agent(
        model=model,
        tools=[tool],
        ctx=_ctx(db_session),
        question="需要很多步的问题",
        max_steps=1,
    )

    assert result.truncated is True
    assert result.answer == TRUNCATED_TEXT
    assert tool.calls == [], "已到上限时不该再执行工具"
    assert result.steps == 1


async def test_max_steps_two_allows_one_tool_round(db_session: AsyncSession) -> None:
    """max_steps=2：还能执行一轮工具，第二轮的 tool_calls 才被截断。"""
    tool = FakeTool(
        results=[ToolResult(content="第一轮", sources=[_src()])]
    )
    model = ScriptedModel(
        [call("search_knowledge_base", {}, "c1"), call("search_knowledge_base", {}, "c2")]
    )

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="q", max_steps=2
    )

    assert result.truncated is True
    assert len(tool.calls) == 1, "只允许执行一轮工具"
    assert len(result.sources) == 1, "已执行那轮的引用仍要保留"


async def test_max_steps_defaults_to_settings(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AGENT_MAX_STEPS", 1)
    model = ScriptedModel([call("search_knowledge_base")])

    result = await run_agent(
        model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="q"
    )

    assert result.truncated is True


async def test_truncated_run_keeps_earlier_sources(db_session: AsyncSession) -> None:
    """到上限收尾时，**已经查到的引用不能丢** —— 那是唯一有价值的产出。"""
    tool = FakeTool(results=[ToolResult(content="查到了", sources=[_src(5, 1)])])
    model = ScriptedModel(
        [call("search_knowledge_base", {}, "c1"), call("search_knowledge_base", {}, "c2")]
    )

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="q", max_steps=2
    )

    assert result.truncated is True
    assert len(result.sources) == 1
    assert result.sources[0]["document_id"] == 5


async def test_recursion_limit_backstop_becomes_agent_error(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兜底防线被触发时，要转成**可读的 AgentError**，而不是裸的框架异常。

    正常永远走不到这里（主保护是 step 计数器）；这条测试确认
    "万一走到了"也有一条明确的报错信息指向排查方向。
    """
    monkeypatch.setattr(settings, "AGENT_RECURSION_LIMIT", 2)
    tool = FakeTool(
        results=[ToolResult(content="x") for _ in range(10)]
    )
    model = ScriptedModel([call("search_knowledge_base") for _ in range(10)])

    with pytest.raises(AgentError, match="兜底"):
        await run_agent(
            model=model,
            tools=[tool],
            ctx=_ctx(db_session),
            question="q",
            max_steps=10,  # 故意大于兜底，让兜底先触发
        )


# ---------------------------------------------------------------------------
# 错误处理（3.6 的分界线）
# ---------------------------------------------------------------------------
async def test_unknown_tool_name_raises_agent_error(db_session: AsyncSession) -> None:
    """模型幻觉出不存在的工具名 -> **抛穿**（配置类错误）。

    伪装成"查不到"的话，这个 bug 永远不会被发现 ——
    只会表现为"有时候回答不完整"。
    """
    model = ScriptedModel([call("no_such_tool")])

    with pytest.raises(AgentError, match="不存在的工具"):
        await run_agent(
            model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="q"
        )


async def test_programming_error_from_tool_propagates(db_session: AsyncSession) -> None:
    """工具里的编程错误必须抛穿 —— 不能被框架或图吃掉。

    这条同时验证了"自己写工具节点"的一个好处：
    没有 ToolNode 的 handle_tool_errors 在中间把异常转成 ToolMessage。
    """
    tool = FakeTool(exc=TypeError("我写错了"))
    model = ScriptedModel([call("search_knowledge_base")])

    with pytest.raises(TypeError):
        await run_agent(
            model=model, tools=[tool], ctx=_ctx(db_session), question="q"
        )


async def test_tool_failure_text_reaches_model_and_loop_continues(
    db_session: AsyncSession,
) -> None:
    """**数据类**错误（ok=False）要回到模型，并让循环继续。

    一次工具失败不该让整个问答结束：模型还可以回答其他部分，
    或者说明"这项暂时查不到"。
    """
    tool = FakeTool(
        results=[ToolResult.failure("知识库检索暂时失败（RERANK_ERROR）。")]
    )
    model = ScriptedModel([call("search_knowledge_base"), answer("抱歉，制度那部分暂时查不到。")])

    result = await run_agent(
        model=model, tools=[tool], ctx=_ctx(db_session), question="q"
    )

    assert result.tool_calls[0]["ok"] is False
    assert "RERANK_ERROR" in model.calls[1][-1].content
    assert result.answer == "抱歉，制度那部分暂时查不到。"


async def test_blank_question_is_rejected(db_session: AsyncSession) -> None:
    model = ScriptedModel([])

    for bad in ("", "   ", "\t"):
        with pytest.raises(InvalidQuestionError):
            await run_agent(
                model=model, tools=[FakeTool()], ctx=_ctx(db_session), question=bad
            )


async def test_empty_model_output_raises_agent_error(db_session: AsyncSession) -> None:
    """模型跑完循环却什么都没产出 —— 必须报错，不能静默存一条空回答。"""
    model = ScriptedModel([answer("   ")])

    with pytest.raises(AgentError, match="没有任何产出"):
        await run_agent(
            model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="q"
        )


async def test_non_positive_max_steps_is_rejected(db_session: AsyncSession) -> None:
    model = ScriptedModel([])

    with pytest.raises(AgentError, match="AGENT_MAX_STEPS"):
        await run_agent(
            model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="q", max_steps=0
        )


# ---------------------------------------------------------------------------
# 多轮上下文与 schema
# ---------------------------------------------------------------------------
async def test_history_is_prepended_as_real_messages(db_session: AsyncSession) -> None:
    """历史用**原生多轮** form（3.8），不是塞进 system 字符串。"""
    model = ScriptedModel([answer("接着答")])
    history = [
        {"role": "user", "content": "年假几天"},
        {"role": "assistant", "content": "5 天"},
    ]

    await run_agent(
        model=model,
        tools=[FakeTool()],
        ctx=_ctx(db_session),
        question="那病假呢",
        history=history,
    )

    first = model.calls[0]
    assert len(first) == 3, "2 条历史 + 1 条当前提问"
    assert isinstance(first[0], HumanMessage)
    assert first[0].content == "年假几天"
    assert first[1].content == "5 天"
    assert first[2].content == "那病假呢"


async def test_history_extra_fields_do_not_leak_into_context(
    db_session: AsyncSession,
) -> None:
    """历史里的 sources / tool_calls 是给我们排查用的，不该进模型上下文（3.8）。"""
    model = ScriptedModel([answer("好")])
    history = [
        {
            "role": "assistant",
            "content": "5 天",
            "sources": [_src()],
            "tool_calls": [{"name": "x", "args": {}, "ok": True}],
        }
    ]

    await run_agent(
        model=model, tools=[FakeTool()], ctx=_ctx(db_session), question="q", history=history
    )

    first = model.calls[0]
    assert len(first) == 2
    assert first[0].content == "5 天"
    assert not hasattr(first[0], "tool_calls") or not first[0].tool_calls


async def test_bound_schema_has_no_identity_field(db_session: AsyncSession) -> None:
    """⚠️ 安全断言：真正绑定给模型的 schema 里没有身份字段。

    这一条测的是"发给模型的那份东西"，而不是工具自己的 `parameters`
    —— 两者不一致的话，真正生效的是这一份。
    """
    model = ScriptedModel([answer("好")])

    await run_agent(
        model=model,
        tools=[FakeTool(name="search_knowledge_base")],
        ctx=_ctx(db_session, user_id=999),
        question="q",
    )

    assert model.bound_tools is not None
    props = model.bound_tools[0]["function"]["parameters"]["properties"]
    assert "user_id" not in props
    assert props == {"query": {"type": "string"}}
