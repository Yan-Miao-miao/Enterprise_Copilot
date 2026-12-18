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
    # 归属项目（多租户改造 P3）—— 会话的隔离维度，与文档一致。
    #
    # ⚠️ 为什么必须归属项目，而不只是归属用户：
    #    多轮对话靠**历史**做指代消解。不隔离的话，用户在项目 A 聊了五轮、
    #    切到项目 B 提问，历史里还是 A 的内容 —— 模型会拿着 A 的上下文
    #    回答 B 的问题。串得不明显，但确实会串。
    #
    # ⚠️ `ondelete="CASCADE"`：删项目时会话跟着走。
    #    但**不要依赖它**：消息表挂在会话下面、且刻意没有级联，
    #    直接删项目会因消息还在而失败。真正的清理顺序写在
    #    ConversationRepository.delete_by_project 里（先删消息再删会话）。
    #    这里加 CASCADE 只是为了「删用户 → 项目 → 会话」这条链不断。
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False, index=True,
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
    sources: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )

    # 工具调用轨迹（Sprint 4 的 Agent 模式才有，rag 模式为 None）。
    # 元素形如：
    #   {"name": "query_leave", "args": {...}, "ok": true,
    #    "result_summary": "...", "ms": 123}
    #
    # ⚠️ 为什么不和 sources 合并成一列：
    #     1. 语义不同 —— sources 的元素**一定**指向一段文档
    #        （document_id / chunk_index / filename / text），
    #        而工具调用根本没有这些字段。混在一起前端就得判断两种形状。
    #     2. 多工具调用时 sources 需要"按文档去重合并"，这个逻辑只对文档引用有意义。
    #     3. 项目已经因为"两类信息塞进同一个通道"踩过坑（认证失败原因的泄露），
    #        教训是形状不同的东西就分开放。
    #
    # ⚠️ 这里存 args 是安全的：工具的 user_id 由代码注入、不在参数里
    #    （见 sprint4_design 3.4 规则 ①），所以轨迹里不会出现"谁查了谁"。
    #
    # ⚠️ `none_as_null=True`（Sprint 5 Step 5.6 加的）—— 这不是可有可无的开关：
    #
    #    SQLAlchemy 的 `JSON` **默认**把 Python `None` 存成 JSON 的
    #    `null` **字面量**，而不是 SQL NULL。实测后果是同一列里
    #    两种表示混着（本库真实数据）：
    #
    #        typeof=null  10 条   ← 真正的 SQL NULL（手工 ALTER 加列时老行留下的）
    #        typeof=text  16 条   ← 文本 'null'（ORM 写入的）
    #
    #    于是 `WHERE tool_calls IS NULL` 只能查到一半 —— 而且**不报错**，
    #    只是静默漏数据。改到 MySQL 后语义会更乱（那边是原生 JSON 类型），
    #    所以要在**迁移之前**修掉。
    #
    #    `none_as_null=True` 只影响**参数绑定**，DDL 完全不变。
    tool_calls: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime, default=lambda: datetime.now(timezone.utc)
    )

    def __repr__(self) -> str:
        preview = (self.content or "")[:20]
        return f"<Message id={self.id} role={self.role} content={preview!r}>"
