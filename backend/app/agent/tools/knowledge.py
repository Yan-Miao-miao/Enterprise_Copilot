"""Knowledge 工具：把现有的 RAG 检索包成 Agent 能调用的工具。

============= 它为什么这么薄 =============

因为它**不该**有业务逻辑 —— 真正的检索逻辑（Hybrid 检索、两阶段重排、
追问改写）在 Sprint 2/3 已经写好并验证过了：

    Retriever   -> app/rag/retriever.py    召回 20 + 精排 5
    QueryRewriter -> app/rag/query_rewriter.py  追问改写（实测最高 182 倍）

这个工具只做三件「工具层该做」的事：
    1. 把模型的参数**当作不可信输入**校验
    2. 组装结果，并把「引用来源」和「给模型的正文」分开
    3. 把可恢复的失败变成给模型的提示，而不是异常（规则 ②）

============= 追问改写为什么下沉到这里（3.7）=============

Sprint 3 里改写发生在 service 层，因为那时只有一条固定流水线。
Agent 模式下 **service 层不该替模型改写 query** —— 那会变成"两处都在改"。

但改写本身不能丢（它把「那病假呢？」从 0.0053 提到 0.9706，182 倍），
所以把它放进 Knowledge 工具内部：它解决的是"检索用的 query 不含上下文"，
这本来就是**检索工具自己的职责**。

双保险：工具的 description 里明确要求模型传自包含的完整问题；
万一模型没照做，工具内部的改写还能兜住。
"""

from __future__ import annotations

from typing import Any

from app.agent.tools.base import (
    ToolContext,
    ToolResult,
    coerce_int_arg,
    truncate_tool_result,
)
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.rag.prompt import format_context
from app.rag.query_rewriter import QueryRewriter
from app.rag.retriever import Retriever, source_refs

logger = get_logger(__name__)

# top_n 的硬边界。和 ChatRequest 的 top_n（ge=1, le=20）保持一致，
# 避免"接口能传 20、工具却只认 5"这种不一致。
TOP_N_MIN = 1
TOP_N_MAX = 20


class KnowledgeTool:
    """检索企业内部知识库。"""

    name = "search_knowledge_base"

    # ⚠️ description 是**给模型的说明书**。它要回答三个问题：
    #    什么时候用我 / 什么时候别用我 / 参数怎么填。
    #    特别是「什么时候别用我」—— 不写清楚的话，模型问"我的年假余额"
    #    也会来查知识库，查不到就说"没有相关资料"，而其实该调业务工具。
    description = (
        "检索企业内部知识库（公司制度、规章制度、业务流程、技术文档、产品资料），"
        "返回最相关的原文段落。"
        "当用户询问**文档里有记载**的通用信息时使用，例如："
        "年假/病假规定、报销标准、考勤与加班规则、出差住宿标准、技术方案。"
        "不要用它查**某个人的具体数据**（我的年假还剩几天、我的请假记录）——"
        "那类问题应该用员工信息和请假记录相关的工具。"
        "⚠️ query 必须是**自包含的完整问题**，不要保留「它」「那这个」「上面说的」"
        "这类指代词。如果用户是在追问上一轮的话题，请先把上下文补全成完整问题，"
        "例如用户说「那病假呢？」，应传「病假天数是怎么规定的？」。"
    )

    # ⚠️ 这里**只有模型该填的字段**。
    #    user_id 之类的身份信息由 ToolContext 注入（3.4 规则 ①），
    #    additionalProperties=False 进一步拒绝模型自创参数。
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "要检索的完整问题（自包含、不含指代词）",
            },
            "top_n": {
                "type": "integer",
                "minimum": TOP_N_MIN,
                "maximum": TOP_N_MAX,
                "description": (
                    f"返回的段落条数，默认 {settings.AGENT_KNOWLEDGE_TOP_N}。"
                    "条数多不一定更好：会稀释重点并占用上下文。"
                ),
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        retriever: Retriever,
        rewriter: QueryRewriter | None = None,
        default_top_n: int | None = None,
    ) -> None:
        self.retriever = retriever
        # rewriter 可选：传 None 就退化成"不改写"（便于对比"改写到底有没有用"，
        # 也让不需要它的测试不必造一个假改写器）。
        self.rewriter = rewriter
        self.default_top_n = (
            settings.AGENT_KNOWLEDGE_TOP_N if default_top_n is None else default_top_n
        )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        # ---------- 1. 参数校验（模型输出当不可信输入）----------
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return ToolResult.failure(
                "参数 query 不能为空。请提供一个完整的问题。", tool=self.name
            )
        query = raw_query.strip()

        top_n, err = coerce_int_arg(
            args.get("top_n"), field_name="top_n", minimum=TOP_N_MIN, maximum=TOP_N_MAX
        )
        if err is not None:
            return ToolResult.failure(err, tool=self.name)
        if top_n is None:
            top_n = self.default_top_n

        # ---------- 2. 追问改写（只用于检索）----------
        search_query = query
        if self.rewriter is not None:
            try:
                search_query = await self.rewriter.rewrite(query, ctx.history)
            except Exception:  # noqa: BLE001
                # 改写是"锦上添花"：最坏结果应该是"退化成不改写"，
                # 而不是让整次工具调用失败。
                # （LLMQueryRewriter 自己已经吞掉异常了，这里是防御性的 ——
                #   将来换成别的改写器时不该因为它的 bug 拖垮检索。）
                logger.warning("工具内查询改写失败，用原问题检索", query=query)

        # ---------- 3. 检索 ----------
        try:
            chunks = await self.retriever.retrieve(
                # ⚠️ project_id 来自 ToolContext（代码注入），不是模型参数。
                #    模型看不到也改不了它 —— 否则一次 prompt injection
                #    就能让它去查别人的项目（见 base.py 规则 ①）。
                search_query, project_id=ctx.project_id, rerank=True, top_n=top_n
            )
        except AppError as exc:
            # 数据类错误（上游 embedding / rerank 服务出错、向量库异常）：
            # **返回给模型**，让它决定换个说法或告诉用户这项查不到。
            # 不让它冒泡成 500 —— 一次工具失败不该让整个问答崩掉（3.6）。
            logger.warning(
                "知识库检索失败", code=exc.code, message=exc.message, query=search_query
            )
            return ToolResult.failure(
                f"知识库检索暂时失败（{exc.code}）。"
                f"可以先回答用户其他部分，并说明这部分信息暂时查不到。",
                tool=self.name,
                error_code=exc.code,
            )
        # ⚠️ 这里刻意**不捕获**其他异常（TypeError / AttributeError 等）：
        #    那些是编程错误，必须让它抛穿被人看到，而不是伪装成
        #    "这项查不到"被悄悄吃掉。

        top_score = chunks[0].score if chunks else None

        # ---------- 4. 没检索到 ≠ 出错 ----------
        # 规则 ②：这是正常业务情况，返回可读的说明而不是异常。
        if not chunks:
            logger.info("知识库没有检索到内容", query=search_query)
            return ToolResult(
                content="知识库中没有检索到与这个问题相关的内容。",
                sources=[],
                meta={
                    "tool": self.name,
                    "search_query": search_query,
                    "retrieved": 0,
                    "top_score": None,
                },
            )

        # ---------- 5. 组装结果 ----------
        # 复用 Sprint 3 的 format_context：它带 [1][2] 编号和「来源：文件名」，
        # 正是引用来源需要的形式。重新实现一遍必然漂移。
        content = truncate_tool_result(format_context(chunks))

        logger.info(
            "知识库检索完成",
            query=search_query,
            rewritten=search_query != query,
            retrieved=len(chunks),
            top_score=top_score,
        )

        return ToolResult(
            content=content,
            sources=source_refs(chunks),
            meta={
                "tool": self.name,
                "search_query": search_query,
                "retrieved": len(chunks),
                "top_score": top_score,
            },
        )
