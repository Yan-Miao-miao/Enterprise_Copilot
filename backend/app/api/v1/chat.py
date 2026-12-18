"""问答接口与会话历史。

四个端点：
    POST   /chat                      提问（核心）
    GET    /conversations             会话列表
    GET    /conversations/{id}        会话详情（含全部消息）
    DELETE /conversations/{id}        删除会话

设计说明：
    决策 1 选的是流式，但按排期先做非流式（Step 3.3），
    流式放 Step 3.5。**Service 层的代码是一样的**，区别只在出口：
        非流式：answer = await llm.chat(...);  return answer
        流式：  async for token in llm.chat_stream(...):  yield token
    先做非流式能把 prompt 和引用调对（这两件事最容易出问题），
    接口层加 SSE 是机械工作。
"""
from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

import asyncio
import contextlib

from app.agent.adapter import get_chat_model
from app.api.deps import chat_rate_limit, get_current_user
from app.core.db import get_db
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.models.user import User
from app.rag.llm import get_llm
from app.rag.prompt import REFUSAL_TEXT, is_refusal
from app.rag.query_rewriter import LLMQueryRewriter
from app.rag.retriever import Retriever
from app.rag.sparse import get_sparse_encoder
from app.rag.sse import (
    SSE_HEADERS,
    delta_event,
    done_event,
    error_event,
    meta_event,
    tool_call_event,
    tool_result_event,
)
from app.rag.vector_store import get_vector_store
from app.rag.embedder import get_embedder
from app.rag.reranker import get_reranker
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    ConversationDetail,
    ConversationRead,
    MessageRead,
    SourceRef,
    ToolCallTrace,
)
from app.services.agent_service import AgentService
from app.services.chat_service import ChatService
from app.services.conversation_flow import ConversationFlow
from app.services.project_service import ProjectService

logger = get_logger(__name__)

router = APIRouter(tags=["问答"])


def _build_retriever() -> Retriever:
    """组装检索链（两个模式共用）。

    单独一个函数而不是内联：RAG 与 Agent 都要它，内联就会有两份 ——
    而"检索链少配了一个组件"的表现是"效果莫名变差"，不报错。
    """
    return Retriever(
        store=get_vector_store(),
        embedder=get_embedder(),
        reranker=get_reranker(),
        sparse_encoder=get_sparse_encoder(),
    )


def _build_service(db: AsyncSession) -> ChatService:
    """组装一次 RAG 问答所需的依赖。

    放在这里而不是每个端点里重复一遍：问答的依赖链有五层
    （store / embedder / reranker / llm / rewriter），散落各处很容易漏一个。
    """
    llm = get_llm()
    return ChatService(
        db,
        retriever=_build_retriever(),
        llm=llm,
        # 改写复用同一个 LLM —— 不需要为它单独配一套凭据
        rewriter=LLMQueryRewriter(llm),
    )


def _build_agent_service(db: AsyncSession) -> AgentService:
    """组装一次 Agent 问答所需的依赖。

    ⚠️ 这里用的是走 langchain-openai 的 `get_chat_model()`，
       和 RAG 路径的 `get_llm()` 是两个客户端 —— 这是 3.11 里
       接受 openai 升级的代价。两者读**同一份** settings.LLM_*，
       有一条测试专门守着"两边不会配置漂移"。
    """
    llm = get_llm()
    return AgentService(
        db,
        model=get_chat_model(),
        retriever=_build_retriever(),
        # Knowledge 工具内部用它做追问改写（3.7）
        rewriter=LLMQueryRewriter(llm),
    )


@router.post(
    "/chat",
    response_model=ChatResponse,
    summary="提问（rag = 固定 RAG 流水线，agent = 工具调用）",
    # 按用户限流；额度取决于 body 里的 mode（agent 明显更低，见 D5-5）。
    # ⚠️ 限流在依赖阶段完成 —— 早于任何检索/模型调用，所以被限的请求
    #    **一分钱都不花**。
    dependencies=[Depends(chat_rate_limit)],
)
async def chat(
    payload: ChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ChatResponse:
    """提问。

    `mode` 决定走哪条路（默认 `rag`，即 Sprint 3 的行为，逐字节不变）：

        rag   固定流水线：改写 → 检索 → 生成。快、便宜，只能查文档。
        agent 由模型决定调哪个工具、调几次。能查业务数据，但更慢也更贵。

    两条路**共用**会话与落库（`ConversationFlow`），所以会话归属校验、
    历史时序、引用形状完全一致 —— 前端不需要为 agent 模式单独适配。
    """
    # 解析项目作用域（越权/不存在在这里就 404，早于任何检索与模型调用）。
    # ⚠️ 两条路径共用这一次解析：分开写就必然有一处漂移。
    project = await ProjectService(db).resolve(current_user.id, payload.project_id)

    if payload.mode == "agent":
        agent_result = await _build_agent_service(db).ask(
            user_id=current_user.id,
            project_id=project.id,
            question=payload.question,
            conversation_id=payload.conversation_id,
            # top_k / top_n 是"固定流水线"的调参，agent 模式下由模型
            # 通过工具参数决定条数，所以这里不传（见 ChatRequest.mode 的说明）
        )
        return ChatResponse(
            conversation_id=agent_result.conversation_id,
            message_id=agent_result.message_id,
            answer=agent_result.answer,
            sources=[SourceRef(**s) for s in agent_result.sources],
            retrieved=agent_result.retrieved,
            top_score=agent_result.top_score,
            refused=agent_result.refused,
            # agent 模式下改写发生在 Knowledge 工具内部（每次调用各不相同），
            # 所以没有单一的 search_query —— 去 tool_calls[].meta 里看每次的值
            search_query="",
            mode="agent",
            tool_calls=[ToolCallTrace(**t) for t in agent_result.tool_calls],
            steps=agent_result.steps,
            truncated=agent_result.truncated,
        )

    service = _build_service(db)
    result = await service.ask(
        user_id=current_user.id,
        project_id=project.id,
        question=payload.question,
        conversation_id=payload.conversation_id,
        top_k=payload.top_k,
        top_n=payload.top_n,
    )
    return ChatResponse(
        conversation_id=result.conversation_id,
        message_id=result.message_id,
        answer=result.answer,
        sources=[SourceRef(**s) for s in result.sources],
        retrieved=result.retrieved,
        top_score=result.top_score,
        refused=result.refused,
        search_query=result.search_query,
        mode="rag",
    )


@router.post(
    "/chat/stream",
    summary="提问（流式，SSE）",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "SSE 事件流，事件格式见 app/rag/sse.py",
        }
    },
    # 与非流式同一套限流。⚠️ 依赖阶段抛错时**流还没开始**，
    # 所以能正常返回 429 状态码；一旦开始 yield 就只能用 error 事件报错了。
    dependencies=[Depends(chat_rate_limit)],
)
async def chat_stream(
    payload: ChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """流式问答。

    ⚠️ 与 /chat（非流式）的关键差异 —— 错误处理的时机：

        /chat 出任何错都能返回对应的 HTTP 状态码（400/404/502）。
        /chat/stream 一旦开始 yield，**响应头就已经发出去了**，
        状态码锁定为 200，之后无法再改。

        所以：
          - prepare() 阶段的异常（提问为空、会话不存在、检索失败）
            会在开始 yield **之前**抛出，仍能按正常 HTTP 错误返回；
          - 流开始之后的异常（LLM 断流）只能通过 error 事件告诉前端。

        这是流式接口最常见的坑：前端看到 HTTP 200 就以为成功了，
        结果流里是个错误。

    `mode=agent` 时走另一条流式路径（`_agent_stream_response`）：
    它**先发工具进度**（`tool_call` / `tool_result`），最后发答案。
    """
    # ⚠️ 项目解析必须在**流开始之前**完成 —— 和上面「流开始前的错误用状态码」
    #    是同一条规矩：越权在这里抛 ProjectNotFoundError，能正常返回 404；
    #    一旦进了 event_stream 就只能用 error 事件报错了。
    project = await ProjectService(db).resolve(current_user.id, payload.project_id)

    if payload.mode == "agent":
        return _agent_stream_response(
            db=db, payload=payload, current_user=current_user, project_id=project.id
        )

    service = _build_service(db)

    # 前半段在流开始前完成 —— 这里的异常会走正常的错误处理器
    (
        conv_id, messages, sources, retrieved, top_score, short_circuit, search_query,
    ) = await service.prepare(
        user_id=current_user.id,
        project_id=project.id,
        question=payload.question,
        conversation_id=payload.conversation_id,
        top_k=payload.top_k,
        top_n=payload.top_n,
    )

    question = payload.question.strip()

    async def event_stream():
        # 提问先落库，保证"用户问了什么"不会丢
        await service.save_user_message(conv_id=conv_id, question=question)

        answer_parts: list[str] = []

        try:
            # ---------- 短路：无可用资料 ----------
            if short_circuit:
                yield meta_event(
                    conversation_id=conv_id, sources=[], retrieved=0,
                    top_score=top_score,
                )
                answer_parts.append(REFUSAL_TEXT)
                msg_id = await service.save_assistant_message(
                    conv_id=conv_id, answer=REFUSAL_TEXT, sources=[]
                )
                yield delta_event(REFUSAL_TEXT)
                yield done_event(
                    message_id=msg_id, answer=REFUSAL_TEXT, refused=True
                )
                return

            # ---------- 正常流式生成 ----------
            # 引用来源先发：它来自检索，不依赖模型输出，
            # 让用户能边看答案边看依据。
            yield meta_event(
                conversation_id=conv_id, sources=sources,
                retrieved=retrieved, top_score=top_score,
            )

            async for piece in service.answer_stream(messages):
                answer_parts.append(piece)
                yield delta_event(piece)

            full = "".join(answer_parts)
            if not full.strip():
                # 流正常结束但什么都没有 —— 不该发生，但静默存空字符串
                # 会让历史里出现一条没有内容的回答，更难排查。
                raise AppError("模型没有返回任何内容")

            msg_id = await service.save_assistant_message(
                conv_id=conv_id, answer=full, sources=sources
            )
            yield done_event(
                message_id=msg_id, answer=full, refused=is_refusal(full)
            )

        except AppError as exc:
            yield await _fail(service, conv_id, answer_parts, sources, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("流式问答失败", conversation_id=conv_id)
            yield await _fail(
                service, conv_id, answer_parts, sources, "INTERNAL_ERROR", str(exc)[:200]
            )

    return StreamingResponse(event_stream(), headers=SSE_HEADERS)


def _agent_stream_response(
    *,
    db: AsyncSession,
    payload: ChatRequest,
    current_user: User,
    project_id: int,
) -> StreamingResponse:
    """agent 模式的流式：**先发工具进度，最后发答案**。

    ============= 为什么答案不是逐 token 的 =============

    逐 token 需要把图里的模型调用改成 `astream` 并处理分片合并
    （工具调用的参数也是分片到达的，要按 index 拼），复杂度不低。

    而 agent 模式的答案是**一两句话**，多秒的等待主要花在**调工具**上 ——
    所以先把"正在调哪个工具、成没成"发出去，收益最大、复杂度最低。
    答案整段一次性发（前端本来也是整段渲染）。

    这是**有意的取舍**，不是遗漏：要做逐 token，把 `decide` 节点改成流式调用、
    再把 chunk 累积成 AIMessage 即可，但收益很小。详见 sprint4_design 4.9。

    ============= 与 rag 流式路径的两点不同 =============

    1. **`meta`（引用来源）最后才发**。rag 路径"开头先发引用"的前提是
       "引用在生成前就确定了"；agent 模式下 Knowledge 工具可能第 2 步才被调用，
       这个前提不成立。
    2. **用户提问在整轮结束时才落库**（`save_turn` 一起写）。
       rag 路径是"先存提问、再流式补回答"。代价：agent 模式中途断开时，
       这一问一答都不会留下。这是已知取舍 —— 要做成一样，
       需要把 AgentService 拆成 prepare / save 两步。
    """
    service = _build_agent_service(db)
    question = payload.question.strip()

    async def event_stream():
        # 图的进度回调 → 队列 → SSE 事件。
        # 为什么用队列 + 后台任务：`run_agent` 是"跑到完再返回"的，
        # 要边跑边把进度吐出来，就得让生产者和消费者解耦。
        queue: asyncio.Queue = asyncio.Queue()

        async def on_progress(event: dict) -> None:
            await queue.put({"kind": "progress", "event": event})

        async def run() -> None:
            try:
                result = await service.ask(
                    user_id=current_user.id,
                    project_id=project_id,
                    question=question,
                    conversation_id=payload.conversation_id,
                    on_progress=on_progress,
                )
                await queue.put({"kind": "result", "result": result})
            except Exception as exc:  # noqa: BLE001
                # CancelledError 不在这里接（它是 BaseException）——
                # 客户端断开时任务应当真的被取消掉，继续跑只是白烧额度。
                await queue.put({"kind": "exception", "exc": exc})

        task = asyncio.create_task(run())
        try:
            while True:
                item = await queue.get()

                if item["kind"] == "progress":
                    evt = item["event"]
                    if evt["type"] == "tool_call":
                        yield tool_call_event(
                            index=evt["index"], name=evt["name"], args=evt["args"]
                        )
                    else:
                        yield tool_result_event(
                            index=evt["index"],
                            name=evt["name"],
                            ok=evt["ok"],
                            ms=evt.get("ms"),
                            summary=evt.get("summary", ""),
                            error_code=evt.get("error_code"),
                            meta=evt.get("meta"),
                        )
                    continue

                if item["kind"] == "result":
                    result = item["result"]
                    yield meta_event(
                        conversation_id=result.conversation_id,
                        sources=result.sources,
                        retrieved=result.retrieved,
                        top_score=result.top_score,
                    )
                    yield delta_event(result.answer)
                    yield done_event(
                        message_id=result.message_id,
                        answer=result.answer,
                        refused=result.refused,
                    )
                    return

                # exception
                exc = item["exc"]
                if isinstance(exc, AppError):
                    yield error_event(code=exc.code, message=exc.message)
                else:
                    logger.exception("Agent 流式问答失败")
                    yield error_event(
                        code="INTERNAL_ERROR", message=str(exc)[:200] or "内部错误"
                    )
                return
        finally:
            # 客户端断开时生成器被关闭 —— 必须把后台任务取消掉，
            # 否则它会继续调模型和工具（白烧额度），而且没人收结果。
            if not task.done():
                task.cancel()
                with contextlib.suppress(Exception):
                    await task

    return StreamingResponse(event_stream(), headers=SSE_HEADERS)


async def _fail(
    service: ChatService,
    conv_id: int,
    answer_parts: list[str],
    sources: list[dict],
    code: str,
    message: str,
) -> str:
    """出错时的收尾：尽量把已经生成的部分存下来，再发 error 事件。

    为什么要存已生成的部分：
        用户可能已经看到了大半段答案（delta 事件已经发出去了）。
        如果这时不存，用户刷新页面会发现那段答案凭空消失 ——
        比存一段不完整的答案更让人困惑。
        先存下来，历史至少和用户看到的一致。
    """
    partial = "".join(answer_parts).strip()
    if partial:
        try:
            await service.save_assistant_message(
                conv_id=conv_id, answer=partial, sources=sources
            )
        except Exception:  # noqa: BLE001
            # 落库也失败时不能再抛 —— 已经在一个 except 分支里了，
            # 再抛会让错误事件发不出去，前端只能干等到超时。
            logger.exception("保存部分回答失败", conversation_id=conv_id)
    return error_event(code=code, message=message)


@router.get(
    "/conversations",
    response_model=list[ConversationRead],
    summary="会话列表",
)
async def list_conversations(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    project_id: int | None = Query(
        None, description="列出哪个项目的会话。不传则用你的默认项目。"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ConversationRead]:
    # 会话列表只碰 conversations 表，不用构造检索链（见 _build_service 的说明）。
    # 但仍要解析项目作用域：不按项目过滤的话，切项目看到的还是上一个项目的对话。
    project = await ProjectService(db).resolve(current_user.id, project_id)
    flow = ConversationFlow(db)
    rows = await flow.list_conversations(
        project_id=project.id, limit=limit, offset=offset
    )
    return [ConversationRead.model_validate(r) for r in rows]


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationDetail,
    summary="会话详情（含全部消息）",
)
async def get_conversation(
    conversation_id: int,
    project_id: int | None = Query(
        None, description="会话所在项目。不传则用你的默认项目。"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ConversationDetail:
    project = await ProjectService(db).resolve(current_user.id, project_id)
    flow = ConversationFlow(db)
    conv, messages = await flow.get_conversation(
        user_id=current_user.id,
        project_id=project.id,
        conversation_id=conversation_id,
    )
    detail = ConversationDetail.model_validate(conv)
    detail.messages = [
        MessageRead(
            id=m.id,
            role=m.role,
            content=m.content,
            sources=(
                [SourceRef(**s) for s in m.sources] if m.sources else None
            ),
            # agent 模式的历史消息带工具轨迹；rag 模式是 None（老数据也是 None）
            tool_calls=(
                [ToolCallTrace(**t) for t in m.tool_calls] if m.tool_calls else None
            ),
            created_at=m.created_at,
        )
        for m in messages
    ]
    return detail


@router.delete(
    "/conversations/{conversation_id}",
    status_code=204,
    # ⚠️ 必须显式写 response_model=None：文件顶部有 from __future__ import
    #    annotations，会让 `-> None` 被解析成 NoneType（truthy），
    #    进而被当成"声明了响应模型"，与 204 冲突而在注册路由时抛
    #    AssertionError（Step 2.11 踩过一次）。
    response_model=None,
    summary="删除会话",
)
async def delete_conversation(
    conversation_id: int,
    project_id: int | None = Query(
        None, description="会话所在项目。不传则用你的默认项目。"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    project = await ProjectService(db).resolve(current_user.id, project_id)
    flow = ConversationFlow(db)
    await flow.delete_conversation(
        user_id=current_user.id,
        project_id=project.id,
        conversation_id=conversation_id,
    )
