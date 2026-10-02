"""问答编排：把检索、prompt、大模型、历史串成一次完整的问答。

这是 Sprint 3 的主干。它做的事情看起来简单，但每一步的顺序和
失败处理都有讲究，详见 ask() 里的注释。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConversationNotFoundError, InvalidQuestionError
from app.core.logging import get_logger
from app.models.conversation import MessageRole
from app.rag.llm import LLMProvider
from app.rag.prompt import REFUSAL_TEXT, build_messages, is_refusal
from app.rag.retriever import RetrievedChunk, Retriever
from app.repositories.conversation_repository import ConversationRepository

logger = get_logger(__name__)

# 会话标题取提问的前多少个字
TITLE_MAX_CHARS = 30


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


class ChatService:
    def __init__(
        self,
        db: AsyncSession,
        *,
        retriever: Retriever,
        llm: LLMProvider,
    ) -> None:
        self.db = db
        self.repo = ConversationRepository(db)
        self.retriever = retriever
        self.llm = llm

    async def ask(
        self,
        *,
        user_id: int,
        question: str,
        conversation_id: int | None = None,
        top_k: int | None = None,
        top_n: int | None = None,
    ) -> ChatResult:
        """回答一个问题，并把这一问一答存进历史。"""
        normalized = (question or "").strip()
        if not normalized:
            raise InvalidQuestionError()

        # ---------- 1. 取会话或新建 ----------
        if conversation_id is None:
            conv = await self.repo.create(
                user_id=user_id, title=normalized[:TITLE_MAX_CHARS]
            )
        else:
            conv = await self.repo.get_by_id(conversation_id)
            # ⚠️ 归属校验：不存在 和 不属于当前用户 都返回同一个异常。
            #    区分开会泄漏"这个 id 有效"，让人能枚举出系统里的会话。
            if conv is None or conv.user_id != user_id:
                raise ConversationNotFoundError()

        # ---------- 2. 读历史（在写入本轮消息**之前**读）----------
        # 顺序很重要：如果先写 user 消息再读历史，历史里就会包含
        # 当前问题，模型会看到"用户问了 X"两次。
        recent = await self.repo.get_messages(
            conv.id, limit=settings.RAG_HISTORY_ROUNDS * 2
        )
        history = [{"role": m.role, "content": m.content} for m in recent]

        # ---------- 3. 检索 ----------
        chunks: list[RetrievedChunk] = await self.retriever.retrieve(
            normalized, top_k=top_k, rerank=True, top_n=top_n
        )
        top_score = chunks[0].score if chunks else None

        # ---------- 4. 相关性短路 ----------
        # 分数低到"明显完全无关"时，不必花 token 调 LLM。
        #
        # ⚠️ 阈值取得很低（settings.RAG_MIN_RERANK_SCORE，默认 0.01），
        #    因为实测「Windows 上怎么安装」这种**文档里确实有答案**、
        #    但问得含糊的问题，rerank 最高分只有 0.2785。
        #    阈值设高会把它误判成"没有资料"。
        #    所以这里只拦"完全无关"（实测这类是 0.0000），灰区交给 LLM 判断。
        #
        # ⚠️ 注意第一个条件是 `not chunks`，不能只判分数：
        #    知识库为空时 chunks 是空列表、top_score 是 None，
        #    只写 `top_score < 阈值` 会因 None 比较而报错，
        #    只写 `top_score is not None and ...` 则会**放它过去调 LLM** ——
        #    让模型在没有任何参考资料的情况下自由发挥，正是要避免的。
        if not chunks or top_score < settings.RAG_MIN_RERANK_SCORE:
            logger.info(
                "检索无可用资料，直接返回无法回答",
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
            )

        # ---------- 5. 组装 prompt 并调用 LLM ----------
        messages = build_messages(normalized, chunks, history=history)
        answer = await self.llm.chat(messages)

        # ---------- 6. 存历史 ----------
        sources = [
            {
                "document_id": c.document_id,
                "chunk_index": c.chunk_index,
                "filename": c.filename,
                "score": c.score,
                "text": c.text,
            }
            for c in chunks
        ]
        return await self._save_and_return(
            conv_id=conv.id,
            question=normalized,
            answer=answer,
            sources=sources,
            retrieved=len(chunks),
            top_score=top_score,
            refused=is_refusal(answer),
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
    ) -> ChatResult:
        """把这一问一答写库，并返回结果。

        为什么把 user 消息和 assistant 消息分开两次写：
            界面需要**立即**看到自己的提问（哪怕回答还没生成），
            而 assistant 消息要等模型返回。分两次写也让"回答生成失败"
            时用户的问题不至于丢失 —— 虽然当前实现是失败就整体不存，
            但接口形状已经为流式（先存提问、再逐段补回答）留好了位置。

        ⚠️ 为什么 assistant 消息也要存 sources：
            排查"答案不对"时，第一件要确认的事就是"当时模型看到了什么"。
            只存答案的话，事后完全无法复现当时的检索结果 ——
            文档可能已经被重新处理甚至删除了。
        """
        await self.repo.add_message(
            conversation_id=conv_id,
            role=MessageRole.USER,
            content=question,
        )
        msg = await self.repo.add_message(
            conversation_id=conv_id,
            role=MessageRole.ASSISTANT,
            content=answer,
            sources=sources,
        )
        # 让会话在列表里排到最前
        await self.repo.touch(conv_id)

        return ChatResult(
            conversation_id=conv_id,
            message_id=msg.id,
            answer=answer,
            sources=sources,
            retrieved=retrieved,
            top_score=top_score,
            refused=refused,
        )

    # -----------------------------------------------------------------------
    # 流式问答
    # -----------------------------------------------------------------------
    async def prepare(
        self,
        *,
        user_id: int,
        question: str,
        conversation_id: int | None = None,
        top_k: int | None = None,
        top_n: int | None = None,
    ) -> tuple[int, list[dict], list[dict], int, float | None, bool]:
        """流式路径的前半段：取会话、读历史、检索、判断是否短路。

        返回 (conv_id, messages, sources, retrieved, top_score, short_circuit)。

        为什么把"前半段"和"流式生成"拆开：
            前半段全是 await 完成的确定动作，异常可以按普通 HTTP 错误
            返回（此时还没开始流，状态码还能改）。
            一旦开始 yield，响应头就发出去了，**之后无法再改状态码** ——
            所以能在流开始前做完的事，都要在流开始前做完。
        """
        normalized = (question or "").strip()
        if not normalized:
            raise InvalidQuestionError()

        if conversation_id is None:
            conv = await self.repo.create(
                user_id=user_id, title=normalized[:TITLE_MAX_CHARS]
            )
        else:
            conv = await self.repo.get_by_id(conversation_id)
            if conv is None or conv.user_id != user_id:
                raise ConversationNotFoundError()

        recent = await self.repo.get_messages(
            conv.id, limit=settings.RAG_HISTORY_ROUNDS * 2
        )
        history = [{"role": m.role, "content": m.content} for m in recent]

        chunks: list[RetrievedChunk] = await self.retriever.retrieve(
            normalized, top_k=top_k, rerank=True, top_n=top_n
        )
        top_score = chunks[0].score if chunks else None

        sources = [
            {
                "document_id": c.document_id,
                "chunk_index": c.chunk_index,
                "filename": c.filename,
                "score": c.score,
                "text": c.text,
            }
            for c in chunks
        ]

        # 分数太低或没有候选 -> 短路，不发流（前端收到 meta + done 即可）
        if not chunks or top_score < settings.RAG_MIN_RERANK_SCORE:
            logger.info(
                "检索无可用资料，流式路径直接拒绝",
                conversation_id=conv.id,
                top_score=top_score,
            )
            return conv.id, [], [], 0, top_score, True

        messages = build_messages(normalized, chunks, history=history)
        return conv.id, messages, sources, len(chunks), top_score, False

    async def save_user_message(self, *, conv_id: int, question: str) -> None:
        """先把提问落库。

        为什么要抢在生成之前存：模型调用可能失败、用户可能中途关闭页面。
        先把提问存下来，历史里至少留下"用户问了什么" ——
        否则用户会看到自己的问题凭空消失。
        """
        await self.repo.add_message(
            conversation_id=conv_id, role=MessageRole.USER, content=question
        )

    async def save_assistant_message(
        self, *, conv_id: int, answer: str, sources: list[dict]
    ) -> int:
        """把助手的回答落库，返回消息 id。"""
        msg = await self.repo.add_message(
            conversation_id=conv_id,
            role=MessageRole.ASSISTANT,
            content=answer,
            sources=sources,
        )
        await self.repo.touch(conv_id)
        return msg.id

    async def answer_stream(self, messages: list[dict]):
        """转发 LLM 的流式输出。

        这一层只做类型收敛（把具体实现藏在 Protocol 后面），不加业务逻辑。
        """
        async for piece in self.llm.chat_stream(messages):
            yield piece

    # -----------------------------------------------------------------------
    # 会话历史
    # -----------------------------------------------------------------------
    async def list_conversations(
        self, *, user_id: int, limit: int = 20, offset: int = 0
    ) -> list:
        return await self.repo.list_by_user(user_id, limit=limit, offset=offset)

    async def get_conversation(self, *, user_id: int, conversation_id: int):
        conv = await self.repo.get_by_id(conversation_id)
        if conv is None or conv.user_id != user_id:
            raise ConversationNotFoundError()
        messages = await self.repo.get_messages(conversation_id)
        return conv, messages

    async def delete_conversation(self, *, user_id: int, conversation_id: int) -> None:
        conv = await self.repo.get_by_id(conversation_id)
        if conv is None or conv.user_id != user_id:
            raise ConversationNotFoundError()
        await self.repo.delete(conversation_id)
