"""会话与消息模型（PRD 模块六：聊天记录与历史）。

为什么对话要持久化，而不是只放在前端：
    1. **多轮对话要靠历史做指代消解**。「它要提前几天？」——「它」指什么？
       只有把上文一起送进模型，它才知道在问什么。
    2. 用户关掉页面再回来，历史还在。
    3. 排查问题时能看到「当时模型看到的上下文到底是什么」——
       这是 RAG 系统最重要的一条排查线索：答案不对，
       是**检索给错了**，还是**模型没用好**？历史里两者都在。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import JSON, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import AwareDateTime, Base


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class Conversation(Base):
    """一次会话（一问一答的容器）。"""

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    # 用首条提问的前若干字做标题，纯粹为了会话列表能看懂。
    # 不存空串：没有标题时前端展示「新会话」。
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        AwareDateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<Conversation id={self.id} user={self.user_id} title={self.title!r}>"


class Message(Base):
    """会话里的一条消息。"""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversations.id"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    # 这条回答依据了哪些文档片段（引用来源）。
    # 只有 assistant 消息会有；存 JSON 数组，元素形如
    #   {"document_id": 1, "chunk_index": 3, "filename": "手册.pdf",
    #    "score": 0.98, "text": "..."}
    #
    # ⚠️ 为什么不只存 document_id 到时候再查：
    #     向量库里的 chunk 会随着文档重新处理而变化（重新切分后
    #     chunk_index 对应的内容可能不同），甚至文档被删掉。
    #     把「当时依据的原文」快照下来，历史记录才不会被后来的变更篡改。
    sources: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime, default=lambda: datetime.now(timezone.utc)
    )

    def __repr__(self) -> str:
        preview = (self.content or "")[:20]
        return f"<Message id={self.id} role={self.role} content={preview!r}>"
