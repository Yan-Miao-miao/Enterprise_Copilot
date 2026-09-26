from sqlalchemy.ext.asyncio import async_sessionmaker
from app.core.logging import get_logger
from app.repositories.document_repository import DocumentRepository
from app.core.db import AsyncSessionLocal

logger = get_logger(__name__)

async def process_document(document_id: int):
    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)
        doc = await repo.get_by_id(document_id)
        if doc is None:
            return 
        logger.info("开始处理文档", document_id=document_id, filename=doc.filename)