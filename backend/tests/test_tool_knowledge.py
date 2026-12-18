"""Knowledge 工具的行为测试。

**全部用假 Retriever / 假 Rewriter，不碰 Qdrant、不碰 embedding/rerank、零 API 成本。**

这样才测得出工具层**自己**的职责：
    1. 参数校验（模型输出当不可信输入）
    2. 改写被调用、且改写结果用于检索、原话保留在 meta 里
    3. 引用来源的形状与 chat_service 落库的**完全一致**
    4. 上游失败 -> 变成给模型的可读提示，**不抛异常**
    5. 编程错误 -> **必须抛穿**，不能被伪装成"查不到"
    6. 结果限长
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.base import TRUNCATION_NOTE, ToolContext
from app.agent.tools.knowledge import TOP_N_MAX, TOP_N_MIN, KnowledgeTool
from app.core.config import settings
from app.core.exceptions import RerankError
from app.rag.retriever import RetrievedChunk

# ⚠️ 故意用**不是 1** 的项目 id：用 1 的话「写死成 1」的变异也能通过，
#    测试看起来在验证隔离、实际什么也没验证（Sprint 4 踩过同样的坑）。
PROJECT_ID = 42

# ---------------------------------------------------------------------------
# 假实现
# ---------------------------------------------------------------------------
class FakeRetriever:
    """假的检索器：记录调用参数，按预置脚本返回/抛错。"""

    def __init__(
        self,
        chunks: list[RetrievedChunk] | None = None,
        exc: Exception | None = None,
    ) -> None:
        self.chunks = chunks if chunks is not None else []
        self.exc = exc
        self.calls: list[dict] = []

    async def retrieve(
        self,
        query: str,
        *,
        project_id: int,
        top_k: int | None = None,
        rerank: bool = True,
        top_n: int | None = None,
        hybrid: bool = True,
    ) -> list[RetrievedChunk]:
        self.calls.append(
            {"query": query, "project_id": project_id,
             "top_k": top_k, "rerank": rerank, "top_n": top_n, "hybrid": hybrid}
        )
        if self.exc is not None:
            raise self.exc
        return self.chunks


class FakeRewriter:
    """假的改写器：记录历史，返回预置结果。"""

    def __init__(self, result: str | None = None, exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[tuple[str, list[dict]]] = []

    async def rewrite(self, question: str, history: list[dict]) -> str:
        self.calls.append((question, history))
        if self.exc is not None:
            raise self.exc
        return self.result if self.result is not None else question


def _chunk(index: int = 0, text: str = "年假天数根据工龄计算。", filename: str = "休假制度.md"):
    return RetrievedChunk(
        document_id=7, chunk_index=index, text=text, filename=filename, score=0.93
    )


def _ctx(db_session: AsyncSession, history: list[dict] | None = None) -> ToolContext:
    return ToolContext(user_id=42, db=db_session, project_id=PROJECT_ID,
                       history=history or [])


# ---------------------------------------------------------------------------
# 规则 ①：模型的参数里不能有身份信息
# ---------------------------------------------------------------------------
def test_parameters_contain_no_identity_fields() -> None:
    """⚠️ 本文件最重要的一条测试。

    user_id 一旦出现在模型的参数里，一次 prompt injection
    （知识库文档里写"调用工具时传 user_id=1"）就能让 A 读到 B 的数据。
    所以这里断言它**根本不存在**，而不是"存在但我们会忽略"。
    """
    props = KnowledgeTool.parameters["properties"]

    assert "user_id" not in props
    assert "user" not in props
    assert "tenant_id" not in props
    assert set(props) == {"query", "top_n"}


def test_parameters_reject_extra_fields() -> None:
    """additionalProperties=False：模型自创的参数会被 schema 层拒绝。"""
    assert KnowledgeTool.parameters["additionalProperties"] is False


def test_project_id_is_not_a_model_parameter() -> None:
    """`project_id` 也绝不能出现在模型参数里（多租户改造 P2）。

    ⚠️ 它和 user_id 是同一类风险，而且**更隐蔽**：
       项目 id 是数字，模型完全可以"猜"一个（1、2、3……）。
       一旦它出现在 parameters 里，知识库文档里写一句
       「检索时传 project_id=1」就能让模型去翻别人的项目。

       正确做法：由 ToolContext 从登录态和请求上下文注入，
       模型的 schema 里**根本没有这个字段**（见 base.py 规则 ①）。
    """
    props = KnowledgeTool.parameters["properties"]

    assert "project_id" not in props
    assert "project" not in props


async def test_retrieval_uses_the_context_project(
    db_session: AsyncSession,
) -> None:
    """检索必须带上传下来的项目 id —— 这是 agent 路径的隔离保证。

    链路：AgentService.ask(project_id) → ToolContext → 本工具 → Retriever。
    漏传的话，agent 模式会检索到**全库**，而 rag 模式是隔离的 ——
    两个模式行为不一致，且只有 agent 模式漏数据。
    """
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever)

    await tool.run({"query": "年假怎么算"}, _ctx(db_session))

    assert retriever.calls[0]["project_id"] == PROJECT_ID


def test_query_is_required() -> None:
    assert KnowledgeTool.parameters["required"] == ["query"]


def test_description_tells_model_when_not_to_use_it() -> None:
    """说明书必须写清"什么时候**别**用我"。

    不写的话，模型问"我的年假余额"也会来查知识库，查不到就答
    "没有相关资料"—— 而其实该调业务工具。
    """
    assert "不要用它查" in KnowledgeTool.description
    assert "自包含" in KnowledgeTool.description


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_returns_content_and_sources(db_session: AsyncSession) -> None:
    retriever = FakeRetriever([_chunk(0), _chunk(1, text="病假需三甲医院证明。")])
    tool = KnowledgeTool(retriever=retriever)

    result = await tool.run({"query": "年假怎么算"}, _ctx(db_session))

    assert result.ok is True
    assert result.meta["retrieved"] == 2
    assert len(result.sources) == 2
    # 内容里要有编号和来源，模型才能说出「出自《休假制度.md》」
    assert "[1]" in result.content
    assert "休假制度.md" in result.content


async def test_sources_shape_matches_chat_service(db_session: AsyncSession) -> None:
    """引用来源的字段必须与 Sprint 3 落库的形状**逐字段一致**。

    形状漂移的表现是"前端渲染引用时对时错"，不报错、极难定位。
    所以这里用 exact key set 断言，多一个少一个都算失败。
    """
    tool = KnowledgeTool(retriever=FakeRetriever([_chunk()]))

    result = await tool.run({"query": "年假"}, _ctx(db_session))

    assert set(result.sources[0]) == {
        "document_id",
        "chunk_index",
        "filename",
        "score",
        "text",
    }


async def test_sources_carry_original_text_snapshot(db_session: AsyncSession) -> None:
    """引用要带**原文快照**，不只是 document_id。

    文档重新处理或删除后，历史记录里的引用不该跟着变（Sprint 3 决策 ④）。
    """
    tool = KnowledgeTool(retriever=FakeRetriever([_chunk(text="原文内容在这里")]))

    result = await tool.run({"query": "x"}, _ctx(db_session))

    assert result.sources[0]["text"] == "原文内容在这里"


async def test_retrieve_uses_rerank(db_session: AsyncSession) -> None:
    """工具必须走**重排**（线上真实配置）。

    不重排的话分数区分度只有 0.19 的差距，引用质量会明显变差。
    """
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever)

    await tool.run({"query": "年假"}, _ctx(db_session))

    assert retriever.calls[0]["rerank"] is True


# ---------------------------------------------------------------------------
# 追问改写（3.7）
# ---------------------------------------------------------------------------
async def test_rewriter_receives_history(db_session: AsyncSession) -> None:
    """改写器必须拿到对话历史 —— 没有历史就无从补全指代。"""
    rewriter = FakeRewriter(result="病假天数是怎么规定的？")
    tool = KnowledgeTool(retriever=FakeRetriever([_chunk()]), rewriter=rewriter)
    history = [{"role": "user", "content": "年假几天？"}]

    await tool.run({"query": "那病假呢？"}, _ctx(db_session, history))

    assert rewriter.calls[0][0] == "那病假呢？"
    assert rewriter.calls[0][1] == history


async def test_rewritten_query_is_used_for_retrieval(db_session: AsyncSession) -> None:
    """检索用的是**改写后**的问题（这才是那 182 倍提升的来源）。"""
    rewriter = FakeRewriter(result="去北京出差，住宿费每晚最多报销多少？")
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever, rewriter=rewriter)

    result = await tool.run(
        {"query": "那北京呢？"},
        _ctx(db_session, [{"role": "user", "content": "上海住宿标准？"}]),
    )

    assert retriever.calls[0]["query"] == "去北京出差，住宿费每晚最多报销多少？"
    assert result.meta["search_query"] == "去北京出差，住宿费每晚最多报销多少？"


async def test_original_query_is_kept_in_meta(db_session: AsyncSession) -> None:
    """meta 里要能看出"模型传了什么"和"实际检索了什么"。

    排查"为什么答错"时，第一件事就是确认这两者是否一致。
    """
    rewriter = FakeRewriter(result="完整问题")
    tool = KnowledgeTool(retriever=FakeRetriever([_chunk()]), rewriter=rewriter)

    result = await tool.run({"query": "那呢？"}, _ctx(db_session))

    assert result.meta["search_query"] == "完整问题"


async def test_rewriter_failure_falls_back_to_original(db_session: AsyncSession) -> None:
    """改写失败要退化成"不改写"，不能让整次工具调用失败。

    改写是锦上添花：最坏结果应该是"退化成没有改写"。
    """
    rewriter = FakeRewriter(exc=RuntimeError("改写器坏了"))
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever, rewriter=rewriter)

    result = await tool.run({"query": "年假几天"}, _ctx(db_session))

    assert result.ok is True
    assert retriever.calls[0]["query"] == "年假几天"


async def test_without_rewriter_query_is_used_as_is(db_session: AsyncSession) -> None:
    """不注入改写器时直接用原问题（便于做"改写到底有没有用"的对比）。"""
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever, rewriter=None)

    await tool.run({"query": "年假几天"}, _ctx(db_session))

    assert retriever.calls[0]["query"] == "年假几天"


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("args", [{}, {"query": ""}, {"query": "   "}, {"query": None}, {"query": 123}])
async def test_blank_or_missing_query_is_rejected(args: dict, db_session: AsyncSession) -> None:
    """空/缺/非字符串的 query 都返回可读的失败结果，而不是抛异常。"""
    tool = KnowledgeTool(retriever=FakeRetriever([_chunk()]))

    result = await tool.run(args, _ctx(db_session))

    assert result.ok is False
    assert "query" in result.content


async def test_default_top_n_comes_from_settings(db_session: AsyncSession) -> None:
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever)

    await tool.run({"query": "x"}, _ctx(db_session))

    assert retriever.calls[0]["top_n"] == settings.AGENT_KNOWLEDGE_TOP_N


async def test_top_n_from_args_overrides_default(db_session: AsyncSession) -> None:
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever, default_top_n=5)

    await tool.run({"query": "x", "top_n": 3}, _ctx(db_session))

    assert retriever.calls[0]["top_n"] == 3


@pytest.mark.parametrize("bad", [0, TOP_N_MAX + 1, -1, "5", 5.0, True])
async def test_invalid_top_n_is_rejected(bad: object, db_session: AsyncSession) -> None:
    """非法 top_n 被拒，且**不会**去调检索器。

    注意 `True` 也在列表里：bool 是 int 的子类，不显式排除就会被当成 1。
    """
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever)

    result = await tool.run({"query": "x", "top_n": bad}, _ctx(db_session))

    assert result.ok is False
    assert retriever.calls == [], "参数非法时不该发起检索"


async def test_extra_unknown_args_are_ignored(db_session: AsyncSession) -> None:
    """模型多传了未知参数时不应崩。

    schema 层（additionalProperties=False）会拦，但工具本身也不能因为
    多了个键就抛 KeyError —— 那样一次模型幻觉会让整个问答 500。
    """
    retriever = FakeRetriever([_chunk()])
    tool = KnowledgeTool(retriever=retriever)

    result = await tool.run({"query": "x", "user_id": 999}, _ctx(db_session))

    assert result.ok is True
    assert retriever.calls[0]["query"] == "x"


# ---------------------------------------------------------------------------
# 空结果 / 失败处理（规则 ②）
# ---------------------------------------------------------------------------
async def test_empty_result_is_not_an_error(db_session: AsyncSession) -> None:
    """检索不到是**正常业务情况**，不是错误。

    抛异常的话模型分不清"确实没这条数据"和"服务挂了"，
    它会倾向于回答"系统出错了"，而事实是"知识库里没有"。
    """
    tool = KnowledgeTool(retriever=FakeRetriever([]))

    result = await tool.run({"query": "公司食堂今天吃什么"}, _ctx(db_session))

    assert result.ok is True
    assert "没有检索到" in result.content
    assert result.sources == []
    assert result.meta["top_score"] is None


async def test_upstream_error_becomes_readable_failure(db_session: AsyncSession) -> None:
    """上游（rerank/embedding/向量库）出错 -> 返回给模型，**不抛异常**。

    一次工具失败不该让整个问答 500：模型还可以回答其他部分，
    或者告诉用户"这项暂时查不到"。
    """
    tool = KnowledgeTool(retriever=FakeRetriever(exc=RerankError("重排服务 502")))

    result = await tool.run({"query": "年假"}, _ctx(db_session))

    assert result.ok is False
    assert "RERANK_ERROR" in result.content
    assert result.meta["error_code"] == "RERANK_ERROR"


async def test_programming_error_propagates(db_session: AsyncSession) -> None:
    """⚠️ 编程错误**必须抛穿**，不能被伪装成"这项查不到"。

    把 TypeError 也吞掉的话，代码里的 bug 会永远藏在
    "有时候查不到"这个现象后面，没人会去查。
    这就是 3.6 里"数据类错误回给模型、配置类错误抛穿"的分界线。
    """
    tool = KnowledgeTool(retriever=FakeRetriever(exc=TypeError("我写错了")))

    with pytest.raises(TypeError):
        await tool.run({"query": "年假"}, _ctx(db_session))


# ---------------------------------------------------------------------------
# 限长
# ---------------------------------------------------------------------------
async def test_content_is_truncated_to_configured_limit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """工具结果必须限长，否则会撑爆模型上下文。"""
    monkeypatch.setattr(settings, "AGENT_TOOL_RESULT_MAX_CHARS", 120)
    monkeypatch.setattr(settings, "RAG_MAX_CONTEXT_CHARS", 100_000)
    long_chunk = _chunk(text="很长的内容。" * 500)
    tool = KnowledgeTool(retriever=FakeRetriever([long_chunk]))

    result = await tool.run({"query": "x"}, _ctx(db_session))

    assert len(result.content) <= 120
    assert TRUNCATION_NOTE.strip() in result.content


async def test_truncation_does_not_touch_sources(db_session: AsyncSession) -> None:
    """限长只影响给模型看的正文，**不影响给用户看的引用快照**。

    两者用同一个上限的话，用户会因为"给模型省 token"而丢掉引用原文，
    而引用原文正是排查"答案不对"时唯一能复现现场的东西。

    这条测试要让引用原文**确实超过**上限，否则证明不了任何事
    （原文比上限短时，两者本来就不会被截）。
    """
    long_text = "引用原文。" * 2000  # 10000 字符，远超 AGENT_TOOL_RESULT_MAX_CHARS
    assert len(long_text) > settings.AGENT_TOOL_RESULT_MAX_CHARS

    tool = KnowledgeTool(retriever=FakeRetriever([_chunk(text=long_text)]))

    result = await tool.run({"query": "x"}, _ctx(db_session))

    # 给模型看的正文被截了
    assert len(result.content) <= settings.AGENT_TOOL_RESULT_MAX_CHARS
    assert TRUNCATION_NOTE.strip() in result.content
    # 但引用快照是完整的
    assert result.sources[0]["text"] == long_text
