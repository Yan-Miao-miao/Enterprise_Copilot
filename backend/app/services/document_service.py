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

    async def get_owned(self, document_id: int, user_id: int) -> Document:
        """取一个属于该用户的文档，否则 404。

        ⚠️ 越权与不存在**返回同一个异常**（DocumentNotFoundError → 404）。
           告诉调用方「存在但不是你的」就等于确认了这个 id 有效，
           攻击者可以据此枚举。和 ProjectNotFoundError / 对话接口同一个约定。

        为什么这个方法和 repository 里的 get_owned 都保留：
            repository 那个返回 None（数据层不抛业务异常），
            这个抛异常（业务层要中断流程）。分层各司其职。
        """
        doc = await self.repo.get_owned(document_id, user_id)
        if doc is None:
            raise DocumentNotFoundError()
        return doc

    async def delete_document(self, document_id: int, *, user_id: int) -> None:
        # 先校验归属再动手 —— 顺序不能反：反过来的话，越权请求也会真的删掉别人的文档。
        doc = await self.get_owned(document_id, user_id)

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

    async def retry_document(self, document_id: int, *, user_id: int) -> Document:
        doc = await self.get_owned(document_id, user_id)

        if doc.status != DocumentStatus.FAILED:
            raise DocumentStateError(
                f"只有 failed 状态的文档可以重试，当前是 {doc.status}"
            )

        await self.repo.update_status(document_id, DocumentStatus.PENDING)

        updated = await self.repo.get_by_id(document_id)
        if updated is None:
            raise DocumentNotFoundError()
        return updated
