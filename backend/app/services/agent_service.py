"""Agent 模式的问答编排（Sprint 4）。

============= 与 ChatService 的分工 =============

    ChatService  = 固定流水线：改写 → 检索 → 生成，一条路走到底
    AgentService = 让**模型自己决定**调哪个工具、调几次

两者共用 `ConversationFlow`（会话解析 / 归属校验 / 读历史 / 写问答），
所以：

    ⚠️ 会话归属校验、读历史的时序、引用与轨迹的落库形状
       在两种模式下**完全一致** —— 前端不需要为 agent 模式单独适配，
       也不存在"某个模式忘了校验归属"的可能。

两者不共用的只有"怎么得到答案"，那正是 `mode` 参数的语义。

============= 一个关键的安全点 =============

`ToolContext` 里的 `user_id` 来自**当前登录态**（代码），
不进任何工具的 `parameters`（模型看不到）。
所以一次 prompt injection 也无法让 Agent 去查别人的数据 ——
见 sprint4_design 3.4 规则 ①。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import ProgressCallback, run_agent
from app.agent.registry import build_tools
from app.agent.tools.base import ToolContext
from app.core.exceptions import InvalidQuestionError
from app.core.logging import get_logger
from app.rag.query_rewriter import QueryRewriter
from app.rag.retriever import Retriever
from app.services.conversation_flow import ConversationFlow

logger = get_logger(__name__)


@dataclass
class AgentChatResult:
    """一次 Agent 问答的结果。

    `retrieved` / `top_score` 在 agent 模式下是**多轮工具调用汇总去重后**的值
    （见 docs/sprint4_design.md 5.2 里对这两个字段语义的说明）。
    """

    conversation_id: int
    message_id: int
    answer: str
    sources: list[dict]
    tool_calls: list[dict]
    retrieved: int
    top_score: float | None
    steps: int
    truncated: bool
    refused: bool


class AgentService:
    def __init__(
        self,
        db: AsyncSession,
        *,
        model,
        retriever: Retriever,
        rewriter: QueryRewriter,
    ) -> None:
        self.db = db
        self.flow = ConversationFlow(db)
        self.model = model
        self.retriever = retriever
        self.rewriter = rewriter

    async def ask(
        self,
        *,
        user_id: int,
        project_id: int,
        question: str,
        conversation_id: int | None = None,
        max_steps: int | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AgentChatResult:
        """跑一次 Agent 问答，并把这一问一答（含工具轨迹）存进历史。

        Args:
            project_id: 检索的隔离边界。和 user_id 一样由**代码注入**，
                        绝不来自模型（见 base.py 规则 ①）。
            on_progress: 可选。工具执行前后的进度回调，流式接口用它把
                         "正在调哪个工具"实时推给前端。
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
        # 这份历史有两个用途：
        #   1. 作为多轮消息喂给模型（3.8：原生多轮，不是塞进 system）
        #   2. 注入 ToolContext，供 Knowledge 工具做追问改写（3.7）
        history = await self.flow.history(conv.id)

        # ---------- 3. 组装工具与上下文 ----------
        # ⚠️ user_id 在这里从**登录态**注入，绝不来自模型。
        tools = build_tools(
            db=self.db, retriever=self.retriever, rewriter=self.rewriter
        )
        ctx = ToolContext(
            user_id=user_id, db=self.db, project_id=project_id, history=history
        )

        # ---------- 4. 跑图 ----------
        run = await run_agent(
            model=self.model,
            tools=tools,
            ctx=ctx,
            question=normalized,
            history=history,
            max_steps=max_steps,
            on_progress=on_progress,
        )

        # ---------- 5. 落库（含工具轨迹）----------
        # tool_calls 与 sources 都存快照：排查"Agent 为什么这么答"时，
        # 要能看出它当时调了什么工具、拿到什么、以及依据了哪段原文。
        msg = await self.flow.save_turn(
            conversation_id=conv.id,
            question=normalized,
            answer=run.answer,
            sources=run.sources,
            tool_calls=run.tool_calls,
        )

        # 汇总后的最高分（agent 模式下可能来自多轮检索中的任意一次）
        scores = [s.get("score") or 0.0 for s in run.sources]
        top_score = max(scores) if scores else None

        logger.info(
            "Agent 问答完成",
            conversation_id=conv.id,
            steps=run.steps,
            tool_calls=len(run.tool_calls),
            sources=len(run.sources),
            truncated=run.truncated,
        )

        return AgentChatResult(
            conversation_id=conv.id,
            message_id=msg.id,
            answer=run.answer,
            sources=run.sources,
            tool_calls=run.tool_calls,
            retrieved=len(run.sources),
            top_score=top_score,
            steps=run.steps,
            truncated=run.truncated,
            refused=run.refused,
        )
