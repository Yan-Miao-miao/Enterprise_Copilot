from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.document_repository import DocumentRepository
from app.rag.vector_store import get_vector_store
from app.core.exceptions import DocumentNotFoundError, DocumentStateError
from app.core.storage import delete_stored_file
from app.core.logging import get_logger
from app.models.document import Document, DocumentStatus

logger = get_logger(__name__)

class DocumentService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = DocumentRepository(db)
        self.store = get_vector_store()

    async def delete_document(self, document_id: int) -> None:
        doc = await self.repo.get_by_id(document_id)
        if doc is None:
            raise DocumentNotFoundError("文件不存在")

        await self.store.delete_by_document(document_id)

        try:
            deleted = delete_stored_file(doc.stored_path)
            if deleted:
                logger.info("已删除文件", document_id=document_id, path=doc.stored_path)
            else:
                logger.warning("文件已不存在，跳过", document_id=document_id, path=doc.stored_path)
        except Exception:
            logger.exception("删除文件失败", document_id=document_id)

        await self.repo.delete(document_id)

    async def retry_document(self, document_id: int) -> Document:
        doc = await self.repo.get_by_id(document_id)
        if doc is None:
            raise DocumentNotFoundError("文件不存在")

        if doc.status != DocumentStatus.FAILED:
            raise DocumentStateError(
                f"只有 failed 状态的文档可以重试，当前是 {doc.status}"
            )

        await self.repo.update_status(document_id, DocumentStatus.PENDING)

        updated = await self.repo.get_by_id(document_id)
        if updated is None:
            raise DocumentNotFoundError()
        return updated
        