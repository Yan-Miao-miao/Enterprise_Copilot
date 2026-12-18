"""知识库检索接口。

⚠️ 这个接口**不经过 LLM**，直接把检索到的原文和分数返回。

为什么要有它：RAG 出问题时，"检索错了"和"LLM 没用好上下文"是两种
完全不同的故障，但最终都表现为"答案不对"。有这个接口就能把检索单独
拎出来看 —— 它是后面调 top_k / 调 rerank / 上 hybrid 的**测量工具**。

工程上叫「可观测性优先」：先能测量，再谈优化。

`rerank: false` 是这把尺子的关键用法 —— 同一批候选，
一次带重排、一次不带，两个 score 并排对比，就能看出重排到底有没有用。
"""
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.db import get_db
from app.models.user import User
from app.rag.embedder import get_embedder
from app.rag.reranker import get_reranker
from app.rag.retriever import Retriever
from app.rag.sparse import get_sparse_encoder
from app.rag.vector_store import get_vector_store
from app.schemas.search import SearchHit, SearchRequest, SearchResponse
from app.services.project_service import ProjectService

router = APIRouter(prefix="/search", tags=["检索"])


@router.post("", response_model=SearchResponse, summary="检索知识库（不经过 LLM）")
async def search_knowledge(
    payload: SearchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SearchResponse:
    # 先解析项目作用域：越权/不存在在这里就 404，不会走到检索。
    # 这也是「这把尺子」现在多出来的一件事 —— 它必须和 /chat 用**同一条**
    # 解析逻辑，否则调试时量到的结果和真实问答看到的不是一回事。
    project = await ProjectService(db).resolve(current_user.id, payload.project_id)

    retriever = Retriever(
        store=get_vector_store(),
        embedder=get_embedder(),
        reranker=get_reranker(),
        sparse_encoder=get_sparse_encoder(),
    )
    chunks = await retriever.retrieve(
        payload.query,
        project_id=project.id,
        top_k=payload.top_k,
        rerank=payload.rerank,
        top_n=payload.top_n,
        hybrid=payload.hybrid,
    )

    hits = [
        SearchHit(
            document_id=c.document_id,
            chunk_index=c.chunk_index,
            text=c.text,
            filename=c.filename,
            score=c.score,
            vector_score=c.vector_score,
        )
        for c in chunks
    ]

    # 「是否真的重排过」= 请求要求了、且确实有候选。
    # 没有候选时 Retriever 会直接返回空列表，不会去调 rerank
    #（空候选调 rerank 会返回 400）。
    return SearchResponse(
        query=payload.query,
        count=len(hits),
        reranked=bool(payload.rerank and hits),
        results=hits,
    )
