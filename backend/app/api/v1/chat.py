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

from app.api.deps import get_current_user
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
)
from app.services.chat_service import ChatService

logger = get_logger(__name__)

router = APIRouter(tags=["问答"])


def _build_service(db: AsyncSession) -> ChatService:
    """组装一次问答所需的依赖。

    放在这里而不是每个端点里重复一遍：问答的依赖链有五层
    （store / embedder / reranker / llm / rewriter），散落各处很容易漏一个。
    """
    llm = get_llm()
    return ChatService(
        db,
        retriever=Retriever(
            store=get_vector_store(),
            embedder=get_embedder(),
            reranker=get_reranker(),
            sparse_encoder=get_sparse_encoder(),
        ),
        llm=llm,
        # 改写复用同一个 LLM —— 不需要为它单独配一套凭据
        rewriter=LLMQueryRewriter(llm),
    )


@router.post("/chat", response_model=ChatResponse, summary="提问（RAG 问答）")
async def chat(
    payload: ChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ChatResponse:
    service = _build_service(db)
    result = await service.ask(
        user_id=current_user.id,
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
    """
    service = _build_service(db)

    # 前半段在流开始前完成 —— 这里的异常会走正常的错误处理器
    (
        conv_id, messages, sources, retrieved, top_score, short_circuit, search_query,
    ) = await service.prepare(
        user_id=current_user.id,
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
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ConversationRead]:
    service = _build_service(db)
    rows = await service.list_conversations(
        user_id=current_user.id, limit=limit, offset=offset
    )
    return [ConversationRead.model_validate(r) for r in rows]


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationDetail,
    summary="会话详情（含全部消息）",
)
async def get_conversation(
    conversation_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ConversationDetail:
    service = _build_service(db)
    conv, messages = await service.get_conversation(
        user_id=current_user.id, conversation_id=conversation_id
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
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    service = _build_service(db)
    await service.delete_conversation(
        user_id=current_user.id, conversation_id=conversation_id
    )
