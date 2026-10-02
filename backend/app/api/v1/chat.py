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
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.db import get_db
from app.models.user import User
from app.rag.llm import get_llm
from app.rag.retriever import Retriever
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

router = APIRouter(tags=["问答"])


def _build_service(db: AsyncSession) -> ChatService:
    """组装一次问答所需的依赖。

    放在这里而不是每个端点里重复一遍：问答的依赖链有四层
    （store / embedder / reranker / llm），散落各处很容易漏一个。
    """
    return ChatService(
        db,
        retriever=Retriever(
            store=get_vector_store(),
            embedder=get_embedder(),
            reranker=get_reranker(),
        ),
        llm=get_llm(),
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
    )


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
