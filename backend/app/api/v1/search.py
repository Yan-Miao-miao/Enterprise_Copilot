from fastapi import APIRouter, Depends

from app.api.deps import get_current_user
from app.models.user import User
from app.rag.embedder import get_embedder
from app.rag.retriever import Retriever
from app.rag.vector_store import get_vector_store
from app.schemas.search import SearchHit, SearchRequest, SearchResponse

router = APIRouter(prefix="/search", tags=["检索"])

@router.post("", response_model=SearchResponse, summary="检索知识库（不经过 LLM）")
async def search_knowledge(
    payload: SearchRequest,
    current_user: User = Depends(get_current_user),
) -> SearchResponse:
    retriever = Retriever(store=get_vector_store(), embedder=get_embedder())
    chunks = await retriever.retrieve(payload.query, top_k=payload.top_k)

    hits = [
        SearchHit(
            document_id=c.document_id,
            chunk_index=c.chunk_index,
            text=c.text,
            filename = c.filename,
            score=c.score,
        )
        for c in chunks
    ]
    return SearchResponse(query=payload.query, count=len(hits), results=hits)
