"""问答编排（**RAG 模式**）：把检索、prompt、大模型串成一次完整的问答。

这是 Sprint 3 的主干。会话与消息的读写已经抽到
`app/services/conversation_flow.py`（Agent 模式也要用同一套），
所以本模块现在只负责**问答算法本身**：

    改写（只为检索） → 两阶段检索 → 无候选则短路 → 拼 prompt → 调模型

每一步的顺序和失败处理都有讲究，详见 ask() 里的注释。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import InvalidQuestionError
from app.core.logging import get_logger
from app.rag.llm import LLMProvider
from app.rag.prompt import REFUSAL_TEXT, build_messages, is_refusal
from app.rag.query_rewriter import QueryRewriter
from app.rag.retriever import RetrievedChunk, Retriever, source_refs
from app.services.conversation_flow import ConversationFlow

logger = get_logger(__name__)


@dataclass
class ChatResult:
    """一次问答的结果。"""

    conversation_id: int
    message_id: int
    answer: str
    sources: list[dict]
    retrieved: int
    top_score: float | None
    refused: bool
    # 实际用于检索的问题。多轮追问时它和用户原话不同 ——
    # 暴露出来是为了能验证改写有没有生效、改成了什么。
    search_query: str = ""


class ChatService:
    def __init__(
        self,
        db: AsyncSession,
        *,
        retriever: Retriever,
        llm: LLMProvider,
        rewriter: QueryRewriter,
    ) -> None:
        self.db = db
        # 会话与消息统一走 ConversationFlow（与 AgentService 共用）。
        # 归属校验、读历史的时序、落库顺序都在那里，不再各写一份。
        self.flow = ConversationFlow(db)
        self.retriever = retriever
        self.llm = llm
        self.rewriter = rewriter

    async def ask(
        self,
        *,
        user_id: int,
        project_id: int,
        question: str,
        conversation_id: int | None = None,
        top_k: int | None = None,
        top_n: int | None = None,
    ) -> ChatResult:
        """回答一个问题，并把这一问一答存进历史。

        Args:
            project_id: 检索范围。**必填** —— 见 Retriever.retrieve 的说明。
        """
        normalized = (question or "").strip()
        if not normalized:
            raise InvalidQuestionError()

        # ---------- 1. 取会话或新建（含归属校验）----------
        conv = await self.flow.resolve(
            user_id=user_id, project_id=project_id,
            conversation_id=conversation_id, question=normalized,
        )

        # ---------- 2. 读历史（在写入本轮消息**之前**）----------
        # 顺序很重要：先写 user 消息再读历史的话，历史里会包含当前问题，
        # 模型会看到"用户问了 X"两次。ConversationFlow.history 的注释里
        # 也钉了这条，两个模式都不会写错。
        history = await self.flow.history(conv.id)

        # ---------- 3. 查询改写 ----------
        # 多轮对话里用户常常只说一句指代式追问（「那病假呢？」），
        # 这句话本身不含可检索信息。实测检索分数会退化到 0.6%~5.9%。
        # 所以检索前先用历史把它补全成完整问题。
        #
        # ⚠️ 改写只用于**检索**，历史里存的仍是用户的原话 —— 用户看到自己的
        #    提问被改写了会很困惑，而且第二轮的历史又会被再次改写，越滚越偏。
        search_query = await self.rewriter.rewrite(normalized, history)

        # ---------- 4. 检索 ----------
        chunks: list[RetrievedChunk] = await self.retriever.retrieve(
            search_query, project_id=project_id, top_k=top_k, rerank=True, top_n=top_n
        )
        top_score = chunks[0].score if chunks else None

        # ---------- 5. 无候选时短路 ----------
        # ⚠️ 只在**一个候选都没有**时短路（空知识库、检索真的什么都没返回）。
        #
        # 曾经这里还判断"分数太低就短路"，后来实测推翻了：
        #     用户问「文档在讲什么」（元问题，问文档本身）rerank 最高只有
        #     0.0032，被 0.01 的阈值误拒 —— 而答案明明就在上下文里。
        #     把同样的候选交给 LLM，它能正确作答；给"红烧肉怎么做"这种
        #     真无关的问题，它又能正确拒答（4/4 实测）。
        #
        # 所以"有没有相关资料"的判断交给 LLM 和 prompt 里的规则，
        # 不靠一个跨 query 极不稳定的分数（实测跨度 0.0000228 ~ 0.7199）。
        # 详见 settings.RAG_MIN_RERANK_SCORE 的注释。
        if not chunks or top_score < settings.RAG_MIN_RERANK_SCORE:
            logger.info(
                "检索无候选，直接返回无法回答",
                conversation_id=conv.id,
                top_score=top_score,
                threshold=settings.RAG_MIN_RERANK_SCORE,
            )
            return await self._save_and_return(
                conv_id=conv.id,
                question=normalized,
                answer=REFUSAL_TEXT,
                sources=[],
                retrieved=0,
                top_score=top_score,
                refused=True,
                search_query=search_query,
            )

        # ---------- 6. 组装 prompt 并调用 LLM ----------
        # ⚠️ 注意这里传的是 normalized（用户原话）而不是 search_query：
        #    改写是为了**检索**，不是为了回答。回答要针对用户真正问的那句话。
        messages = build_messages(normalized, chunks, history=history)
        answer = await self.llm.chat(messages)

        # ---------- 7. 存历史 ----------
        return await self._save_and_return(
            conv_id=conv.id,
            question=normalized,
            answer=answer,
            sources=source_refs(chunks),
            retrieved=len(chunks),
            top_score=top_score,
            refused=is_refusal(answer),
            search_query=search_query,
        )

    async def _save_and_return(
        self,
        *,
        conv_id: int,
        question: str,
        answer: str,
        sources: list[dict],
        retrieved: int,
        top_score: float | None,
        refused: bool,
        search_query: str = "",
    ) -> ChatResult:
        """把这一问一答写库，并返回结果。

        落库本身（含"为什么分两次写"、"为什么 assistant 消息也要存引用"）
        在 ConversationFlow.save_turn 里，本方法只负责组装返回值。

        ⚠️ rag 模式**不写 tool_calls**（保持 None）：
           它没有工具调用这个概念，而 None 与空列表语义不同
           （"不适用" vs "调用了 0 次"）。前端据此决定要不要渲染轨迹区块。
        """
        msg = await self.flow.save_turn(
            conversation_id=conv_id,
            question=question,
            answer=answer,
            sources=sources,
        )

        return ChatResult(
            conversation_id=conv_id,
            message_id=msg.id,
            answer=answer,
            sources=sources,
            retrieved=retrieved,
            top_score=top_score,
            refused=refused,
            search_query=search_query,
        )

    # -----------------------------------------------------------------------
    # 流式问答
    # -----------------------------------------------------------------------
    async def prepare(
        self,
        *,
        user_id: int,
        project_id: int,
        question: str,
        conversation_id: int | None = None,
        top_k: int | None = None,
        top_n: int | None = None,
    ) -> tuple[int, list[dict], list[dict], int, float | None, bool, str]:
        """流式路径的前半段：取会话、读历史、改写查询、检索、判断是否短路。

        返回 (conv_id, messages, sources, retrieved, top_score,
              short_circuit, search_query)。

        为什么把"前半段"和"流式生成"拆开：
            前半段全是 await 完成的确定动作，异常可以按普通 HTTP 错误
            返回（此时还没开始流，状态码还能改）。
            一旦开始 yield，响应头就发出去了，**之后无法再改状态码** ——
            所以能在流开始前做完的事，都要在流开始前做完。
        """
        normalized = (question or "").strip()
        if not normalized:
            raise InvalidQuestionError()

        conv = await self.flow.resolve(
            user_id=user_id, project_id=project_id,
            conversation_id=conversation_id, question=normalized,
        )
        history = await self.flow.history(conv.id)

        # 查询改写只用于检索，历史里存的仍是用户原话（同 ask()）
        search_query = await self.rewriter.rewrite(normalized, history)

        chunks: list[RetrievedChunk] = await self.retriever.retrieve(
            search_query, project_id=project_id, top_k=top_k, rerank=True, top_n=top_n
        )
        top_score = chunks[0].score if chunks else None
        sources = source_refs(chunks)

        # 没有候选 -> 短路，不发流（前端收到 meta + delta + done 即可）
        # 注意这里**不按分数短路**，理由同 ask()：元问题的 rerank 分数
        # 天然很低，按分数拦会误拒。详见 settings.RAG_MIN_RERANK_SCORE。
        if not chunks or top_score < settings.RAG_MIN_RERANK_SCORE:
            logger.info(
                "检索无候选，流式路径直接拒绝",
                conversation_id=conv.id,
                top_score=top_score,
            )
            return conv.id, [], [], 0, top_score, True, search_query

        messages = build_messages(normalized, chunks, history=history)
        return conv.id, messages, sources, len(chunks), top_score, False, search_query

    async def save_user_message(self, *, conv_id: int, question: str) -> None:
        """先把提问落库（流式路径用，理由见 ConversationFlow）。"""
        await self.flow.save_user_message(conversation_id=conv_id, question=question)

    async def save_assistant_message(
        self, *, conv_id: int, answer: str, sources: list[dict]
    ) -> int:
        """把助手的回答落库，返回消息 id。"""
        return await self.flow.save_assistant_message(
            conversation_id=conv_id, answer=answer, sources=sources
        )

    async def answer_stream(self, messages: list[dict]):
        """转发 LLM 的流式输出。

        这一层只做类型收敛（把具体实现藏在 Protocol 后面），不加业务逻辑。
        """
        async for piece in self.llm.chat_stream(messages):
            yield piece
