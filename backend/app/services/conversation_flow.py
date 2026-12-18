"""会话与消息的读写流程 —— RAG（`ChatService`）与 Agent（`AgentService`）共用。

============= 为什么要抽这一层 =============

「取会话 / 新建会话 / 归属校验 / 读历史 / 把这一问一答写库」这几件事，
两种模式**完全一样**。复制一遍的代价不是多写几行代码，而是：

    ⚠️ **归属校验会漂移** —— 任何一处漏了 `conv.user_id != user_id`，
       就是"能读别人的会话"，而且**不会有任何报错**。

项目有先例：`api/deps.py` 的 `load_user_from_token` 被抽成共用函数，
理由正是「权限校验复制粘贴会导致两处漂移」。这里遵循同一条规矩。

============= 本模块不做什么 =============

不做检索、不拼 prompt、不调模型 —— 那些是各个 Service 自己的事。
本模块只碰「会话」和「消息」两张表。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConversationNotFoundError
from app.models.conversation import Conversation, Message, MessageRole
from app.repositories.conversation_repository import ConversationRepository

# 会话标题取提问的前多少个字。
# 放在这里而不是 chat_service：它是**会话**的属性，不是问答算法的属性。
TITLE_MAX_CHARS = 30


class ConversationFlow:
    """会话与消息的读写。

    用法：在一次请求里 new 一个，贯穿该请求的读历史 → 写问答。
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = ConversationRepository(db)

    # -----------------------------------------------------------------------
    # 会话
    # -----------------------------------------------------------------------
    async def resolve(
        self,
        *,
        user_id: int,
        project_id: int,
        conversation_id: int | None,
        question: str,
    ) -> Conversation:
        """取会话；`conversation_id` 为 None 时新建一个。

        ⚠️ 归属校验：**不存在**、**不属于当前用户**、**不属于当前项目**
           三种情况都抛同一个异常。

           区分开会泄漏"这个 id 有效"，让人能枚举出系统里有多少会话。
           （见 ConversationNotFoundError 的注释，和登录接口"用户不存在
           vs 密码错误"返回同一种响应是同一个原则。）

        ⚠️ 为什么还要校验 project_id（多租户改造 P3）：
           只校验 user_id 的话，同一个用户在项目 A 的会话可以被项目 B
           的请求读到 —— 而多轮对话靠历史做指代消解，串了之后
           模型会拿着 A 的上下文回答 B 的问题，且**完全不报错**。
        """
        if conversation_id is None:
            return await self.repo.create(
                user_id=user_id, project_id=project_id,
                title=question[:TITLE_MAX_CHARS],
            )

        conv = await self.repo.get_by_id(conversation_id)
        if conv is None or conv.user_id != user_id or conv.project_id != project_id:
            raise ConversationNotFoundError()
        return conv

    async def list_conversations(
        self, *, project_id: int, limit: int = 20, offset: int = 0
    ) -> list[Conversation]:
        """列出**某个项目**的会话。

        ⚠️ 按项目而不是按用户 —— 否则切项目时看到的还是上一个项目的对话。
        """
        return await self.repo.list_by_project(
            project_id, limit=limit, offset=offset
        )

    async def get_conversation(
        self, *, user_id: int, project_id: int, conversation_id: int
    ) -> tuple[Conversation, list[Message]]:
        """取会话详情（含全部消息）。

        ⚠️ 同样先做归属校验 —— 这个接口最容易漏，因为"读详情"看起来无害。
        """
        conv = await self.repo.get_by_id(conversation_id)
        if conv is None or conv.user_id != user_id or conv.project_id != project_id:
            raise ConversationNotFoundError()
        messages = await self.repo.get_messages(conversation_id)
        return conv, messages

    async def delete_conversation(
        self, *, user_id: int, project_id: int, conversation_id: int
    ) -> None:
        conv = await self.repo.get_by_id(conversation_id)
        if conv is None or conv.user_id != user_id or conv.project_id != project_id:
            raise ConversationNotFoundError()
        await self.repo.delete(conversation_id)

    # -----------------------------------------------------------------------
    # 历史
    # -----------------------------------------------------------------------
    async def history(self, conversation_id: int) -> list[dict]:
        """读最近几轮对话，形如 `[{"role": ..., "content": ...}]`。

        ⚠️ **必须在写入本轮消息之前调用。**
           顺序反了的话，历史里会包含当前问题，模型会看到"用户问了 X"两次。
           这个顺序错误不会报错，只会让回答质量悄悄变差 ——
           所以两个 Service 都必须走这个方法，不能各自读一遍。
        """
        recent = await self.repo.get_messages(
            conversation_id, limit=settings.RAG_HISTORY_ROUNDS * 2
        )
        return [{"role": m.role, "content": m.content} for m in recent]

    # -----------------------------------------------------------------------
    # 消息
    # -----------------------------------------------------------------------
    async def save_user_message(self, *, conversation_id: int, question: str) -> None:
        """先把提问落库。

        为什么抢在生成之前存：模型调用可能失败、用户可能中途关闭页面。
        先把提问存下来，历史里至少留下"用户问了什么"——
        否则用户会看到自己的问题凭空消失。
        """
        await self.repo.add_message(
            conversation_id=conversation_id, role=MessageRole.USER, content=question
        )

    async def save_assistant_message(
        self,
        *,
        conversation_id: int,
        answer: str,
        sources: list[dict] | None = None,
        tool_calls: list[dict] | None = None,
    ) -> int:
        """把助手的回答落库，返回消息 id。

        ⚠️ 为什么要存 sources / tool_calls（都是 JSON 列）：
            排查"答案不对"时，第一件要确认的事就是"当时模型看到了什么"。
            只存答案的话，事后完全无法复现 —— 文档可能已被重新处理甚至删除，
            工具查到的业务数据也可能早就变了。
        """
        msg = await self.repo.add_message(
            conversation_id=conversation_id,
            role=MessageRole.ASSISTANT,
            content=answer,
            sources=sources,
            tool_calls=tool_calls,
        )
        # 让会话在列表里排到最前
        await self.repo.touch(conversation_id)
        return msg.id

    async def save_turn(
        self,
        *,
        conversation_id: int,
        question: str,
        answer: str,
        sources: list[dict] | None = None,
        tool_calls: list[dict] | None = None,
    ) -> Message:
        """把这一问一答一起写库（非流式路径用）。

        为什么 user 和 assistant 分两次写而不是一次事务：
            界面需要**立即**看到自己的提问（哪怕回答还没生成），
            而 assistant 消息要等模型返回。分两次写也让"回答生成失败"时
            用户的问题不至于丢失 —— 流式路径正是靠这个形状
            （`save_user_message` 先写，`save_assistant_message` 后补）。
        """
        await self.save_user_message(conversation_id=conversation_id, question=question)
        msg = await self.repo.add_message(
            conversation_id=conversation_id,
            role=MessageRole.ASSISTANT,
            content=answer,
            sources=sources,
            tool_calls=tool_calls,
        )
        await self.repo.touch(conversation_id)
        return msg
