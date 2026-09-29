from __future__ import annotations

from typing import Protocol, Any
from uuid import NAMESPACE_URL, uuid5
from dataclasses import dataclass

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)

from app.core.config import settings
from app.core.logging import get_logger
from app.rag.chunker import Chunk
from app.core.exceptions import VectorStoreError

logger = get_logger(__name__)

class VectorStore(Protocol):
    async def ensure_collection(self) -> None: ...
    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None: ...
    async def delete_by_document(self, document_id: int) -> None: ...
    async def search(self, vector: list[float], limit: int) -> list[ScoredPayload]: ...
    async def close(self) -> None: ...

@dataclass(frozen=True)
class ScoredPayload:
    score: float
    payload: dict[str, Any]

class QdrantVectorStore:
    def __init__(self) -> None:
        self.dimension = settings.EMBEDDING_DIMENSION

        if settings.QDRANT_MODE == "local":
            self._client = AsyncQdrantClient(path=str(settings.resolved_qdrant_path))
        else:
            self._client = AsyncQdrantClient(url=settings.QDRANT_URL)
        self._ensured = False

    @property
    def collection_name(self) -> str:
        slug = settings.EMBEDDING_MODEL.replace("/", "_").replace(".", "-")
        return f"{settings.QDRANT_COLLECTION}_{slug}"

    async def ensure_collection(self) -> None:
        if self._ensured:
            return

        try:
            exists = await self._client.collection_exists(self.collection_name)
            if exists:
                self._ensured = True
                return 

            await self._client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(
                    size=self.dimension,
                    distance=Distance.COSINE,
                ),
            )

            logger.info("创建 Qdrant collection", name=self.collection_name,
                        dimension=self.dimension, distance="COSINE")

            self._ensured = True

        except Exception as e:
            raise VectorStoreError(f"创建 collection 失败: {self.collection_name}") from e

    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]], *, filename: str) -> None:
        if len(chunks) != len(vectors):
            raise ValueError(f"chunks 与 vectors 数量不匹配: {len(chunks)} vs {len(vectors)}")

        if not chunks:
            return 

        await self.ensure_collection()

        points = [
            PointStruct(
                id=str(uuid5(NAMESPACE_URL, f"doc:{c.document_id}:chunk:{c.index}")),
                vector=vectors[i],
                payload={
                    "document_id": c.document_id,
                    "chunk_index": c.index,
                    "text": c.text,
                    "filename": filename,   
                },
            )
            for i, c in enumerate(chunks)
        ]

        await self._client.upsert(self.collection_name, points=points)

        logger.debug(
            "upsert 完成: collection=%s, %d 条",
            self.collection_name,
            len(points),
        )

    async def delete_by_document(self, document_id: int) -> None:
        if not await self._client.collection_exists(self.collection_name):
            return                      # 没有 collection 就没有东西可删
        await self._client.delete(
            self.collection_name,
            points_selector=Filter(must=[
                FieldCondition(key="document_id", match=MatchValue(value=document_id))
            ])
        )

        logger.info("已删除文档向量", document_id=document_id)
        
    async def close(self) -> None:
        await self._client.close()

    async def search(self, vector: list[float], limit: int) -> list[ScoredPayload]:
        if not await self._client.collection_exists(self.collection_name):
            return []
        res = await self._client.query_points(self.collection_name, query=vector, limit=limit)
        return [ScoredPayload(score=p.score, payload=p.payload or {}) for p in res.points]

_store: QdrantVectorStore | None = None

def get_vector_store() -> QdrantVectorStore:
    global _store
    if _store is None:
        _store = QdrantVectorStore()
    return _store

async def close_vector_store() -> None:
    global _store
    if _store is not None:
        await _store.close()
        _store = None