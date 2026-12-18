"""会话与消息的数据访问。"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, Message


class ConversationRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # -----------------------------------------------------------------------
    # 会话
    # -----------------------------------------------------------------------
    async def create(
        self, *, user_id: int, project_id: int, title: str = ""
    ) -> Conversation:
        conv = Conversation(user_id=user_id, project_id=project_id, title=title[:200])
        self.db.add(conv)
        await self.db.commit()
        await self.db.refresh(conv)
        return conv

    async def get_by_id(self, conversation_id: int) -> Conversation | None:
        return await self.db.get(Conversation, conversation_id)

    async def list_by_project(
        self, project_id: int, *, limit: int = 20, offset: int = 0
    ) -> list[Conversation]:
        """列出某**项目**的会话，最近更新的在前。

        ⚠️ 按项目而不是按用户：同一个用户的两个项目之间也要互不可见，
           否则切项目时看到的还是上一个项目的对话。
           排序用 updated_at（最近聊过的在前）+ id 兜底（时间相同时顺序稳定）。
        """
        stmt = (
            select(Conversation)
            .where(Conversation.project_id == project_id)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def list_by_user(
        self, user_id: int, *, limit: int = 20, offset: int = 0
    ) -> list[Conversation]:
        """列出某用户的会话，最近更新的在前。

        ⚠️ 现在接口层已经改成按项目列（`list_by_project`）。本方法保留，
           但**不该再被接口调用** —— 它会把用户所有项目混在一起。
           留着是因为历史数据迁移脚本可能用到。
        """
        stmt = (
            select(Conversation)
            .where(Conversation.user_id == user_id)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def delete(self, conversation_id: int) -> bool:
        """删除会话。返回是否真的删掉了。

        ⚠️ 必须**先删消息再删会话**：messages.conversation_id 是外键，
        而 SQLite 开了 PRAGMA foreign_keys=ON（Step 2.2 验证过），
        直接删会话会因为子记录还在而报 FOREIGN KEY constraint failed。
        （没有配 cascade delete 是有意的 —— 删会话删掉几十条消息这种事
          应该显式写出来，而不是藏在 ORM 的级联配置里。）
        """
        await self.db.execute(
            delete(Message).where(Message.conversation_id == conversation_id)
        )
        result = await self.db.execute(
            delete(Conversation).where(Conversation.id == conversation_id)
        )
        await self.db.commit()
        return result.rowcount > 0

    async def delete_by_project(self, project_id: int) -> int:
        """删掉一个项目下的**全部**会话与消息，返回删掉的会话数。

        ⚠️ 顺序同样是「先消息、后会话」：消息表刻意没有级联，
           直接删会话会撞外键（见 `delete` 的说明）。
           而且必须用**一条 DELETE ... WHERE conversation_id IN (...)**
           而不是逐个会话删 —— 逐个删在会话多时是一串往返，
           而且中途失败会留下"删了一半"的状态。
        """
        conversation_ids = select(Conversation.id).where(
            Conversation.project_id == project_id
        )
        await self.db.execute(
            delete(Message).where(Message.conversation_id.in_(conversation_ids))
        )
        result = await self.db.execute(
            delete(Conversation).where(Conversation.project_id == project_id)
        )
        await self.db.commit()
        return int(result.rowcount or 0)

    async def touch(self, conversation_id: int) -> None:
        """更新会话的 updated_at（让它在列表里排到最前）。

        为什么要显式做：`onupdate` 只在**这一行被 UPDATE 时**触发。
        新消息写进 messages 表并不会碰到 conversations 行，
        所以不显式更新的话，会话列表的顺序永远是"创建时间"而不是"最近聊过"。
        """
        conv = await self.db.get(Conversation, conversation_id)
        if conv is not None:
            # 赋一个"和原值不同"的值才会生成 UPDATE。但时间戳本来就每次不同，
            # 直接改 title 为原值不会触发 —— 所以用显式的 update 语句更可靠。
            from datetime import datetime, timezone

            from sqlalchemy import update

            await self.db.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(updated_at=datetime.now(timezone.utc))
            )
            await self.db.commit()

    # -----------------------------------------------------------------------
    # 消息
    # -----------------------------------------------------------------------
    async def add_message(
        self,
        *,
        conversation_id: int,
        role: str,
        content: str,
        sources: list | None = None,
        tool_calls: list | None = None,
    ) -> Message:
        msg = Message(
            conversation_id=conversation_id,
            role=role,
            content=content,
            sources=sources,
            # Agent 模式的工具调用轨迹（Sprint 4）。rag 模式传 None ——
            # None 表示"这个概念不适用"，与"确实调用了 0 次工具"（空列表）不同。
            tool_calls=tool_calls,
        )
        self.db.add(msg)
        await self.db.commit()
        await self.db.refresh(msg)
        return msg

    async def get_messages(
        self, conversation_id: int, *, limit: int | None = None
    ) -> list[Message]:
        """按时间正序取消息。

        取「最近 limit 条」时必须先倒序取、再翻转 ——
        直接正序 + limit 拿到的是**最早**的若干条，不是最近的。
        """
        if limit is None:
            stmt = (
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.id)
            )
            return list((await self.db.execute(stmt)).scalars().all())

        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.id.desc())
            .limit(limit)
        )
        rows = list((await self.db.execute(stmt)).scalars().all())
        rows.reverse()
        return rows

    async def count_messages(self, conversation_id: int) -> int:
        stmt = select(func.count()).select_from(Message).where(
            Message.conversation_id == conversation_id
        )
        return int((await self.db.execute(stmt)).scalar_one())
