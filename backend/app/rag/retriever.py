from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.rag.embedder import EmbeddingProvider
from app.rag.vector_store import VectorStore

logger = get_logger(__name__)

class InvalidQueryError(AppError):
    def __init__(self, message = "查询内容不能为空"):
        super().__init__(message, code="INVALID_QUERY")

@dataclass(frozen=True)
class RetrievedChunk:
    document_id: int
    chunk_index: int
    text: str
    filename: str
    score: float

class Retriever:
    def __init__(self, store: VectorStore, embedder: EmbeddingProvider) -> None:
        self.store = store
        self.embedder = embedder

    async def retrieve(
            self, query: str, *, top_k: int | None = None
    ) -> list[RetrievedChunk]:
        """检索与 query 最相关的文档片段，按相关度降序。

        Args:
            query: 用户问题。
            top_k: 召回条数，默认用 settings.RETRIEVAL_TOP_K
                   （这是「粗排」数量，给 3.2 的 reranker 留出候选集）。

        Raises:
            InvalidQueryError: query 为空或纯空白。
        """
        normalized = query.strip()
        if not normalized:
            # 实测 embedding 对空字符串**不报错**，会返回一个 1024 维的
            # 无意义向量 —— 于是空查询会检索出一堆随机内容，用户看到
            # 「有结果」但全是垃圾，且没有任何报错。必须在这里显式拦住。
            raise InvalidQueryError()

        vector = await self.embedder.embed_query(normalized)

        k = top_k if top_k is not None else settings.RETRIEVAL_TOP_K
        hits = await self.store.search(vector, limit=k)

        chunks: list[RetrievedChunk] = []
        for hit in hits:
            payload = hit.payload

            # payload 是「向量库里的数据」，key 可能缺失（老数据、别处写入）。
            # 缺定位字段的片段没法做引用来源，缺正文的片段拼不进 prompt ——
            # 两种都要跳过，但不能静默丢，否则检索"少了几条"会毫无线索。
            document_id = payload.get("document_id")
            chunk_index = payload.get("chunk_index")
            text = payload.get("text")
            if document_id is None or chunk_index is None or not text:
                logger.warning(
                    "检索命中的条目字段不完整，已跳过",
                    document_id=document_id,
                    chunk_index=chunk_index,
                    has_text=bool(text),
                )
                continue

            chunks.append(
                RetrievedChunk(
                    document_id=document_id,
                    chunk_index=chunk_index,
                    text=text,
                    filename=payload.get("filename") or "",
                    score=hit.score,
                )
            )

        # 记实际参与检索的 query 长度和实际生效的 k ——
        # 调用方不传 top_k 时 top_k 是 None，记它没有意义。
        logger.info(
            "检索完成",
            query_len=len(normalized),
            top_k=k,
            hits=len(chunks),
        )
        return chunks