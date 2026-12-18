from __future__ import annotations

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.db import AsyncSessionLocal
from app.core.exceptions import DocumentParseError, EmbeddingError
from app.core.logging import get_logger
from app.core.storage import resolve_stored_path
from app.models.document import DocumentStatus
from app.rag.chunker import build_chunks
from app.rag.embedder import get_embedder
from app.rag.parsers import parse_document
from app.rag.sparse import get_sparse_encoder
from app.rag.vector_store import get_vector_store
from app.repositories.document_repository import DocumentRepository

logger = get_logger(__name__)

MAX_ERROR_MESSAGE = 500

async def process_document(document_id: int):
    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)
        doc = await repo.get_by_id(document_id)
        if doc is None:
            logger.warning("文档不存在，跳过处理", document_id=document_id)
            return 
        logger.info("开始处理文档", document_id=document_id, filename=doc.filename)

        try:
            await repo.update_status(document_id, DocumentStatus.PARSING)
            abs_path = resolve_stored_path(doc.stored_path)
            text = parse_document(abs_path)
            chunks = build_chunks(document_id, text)
            if not chunks:
                raise DocumentParseError("切分后没有得到任何 chunk（文件内容可能全是空白）")

            await repo.update_status(document_id, DocumentStatus.EMBEDDING)
            embedder = get_embedder()
            vectors = await embedder.embed_documents([c.text for c in chunks])
            if len(vectors) != len(chunks):
                raise EmbeddingError("文本向量化失败")

            store = get_vector_store()
            await store.delete_by_document(document_id)
            # 稀疏向量（混合检索里 BM25 的那一半）在本地算 —— 中文要先分词，
            # 见 app/rag/sparse.py。和稠密向量一起写进去，检索时才能混合。
            sparse_vectors = get_sparse_encoder().encode_many([c.text for c in chunks])
            # ⚠️ project_id 从**数据库记录**取，不从调用方传进来：
            #    后台任务只拿到 document_id（见 Sprint 2 决策 ⑦），
            #    多传一个参数就多一个可能与真实归属不一致的入口。
            #    以库里的归属为准，重新处理（retry / reindex）后归属也不会漂。
            await store.upsert(
                chunks,
                vectors,
                project_id=doc.project_id,
                filename=doc.filename,
                sparse_vectors=sparse_vectors,
            )

            await repo.update_status(
                document_id, 
                DocumentStatus.READY,
                error_message=None,
                chunk_count=len(chunks),
            )

            logger.info("文档处理完毕", document_id=document_id, chunks=len(chunks))

        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_MESSAGE]
            try:
                await repo.update_status(document_id, DocumentStatus.FAILED, error_message=reason)
            except Exception:
                # 落库失败也要记下来，但不能让它顶掉原始错误 ——
                # 否则运维看到的是"数据库断了"，而真正的问题是"文件是扫描件"
                logger.exception("失败状态落库失败", document_id=document_id)
            logger.exception("文档处理失败", document_id=document_id)
            raise