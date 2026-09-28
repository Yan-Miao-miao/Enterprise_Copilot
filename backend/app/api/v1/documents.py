from __future__ import annotations

import hashlib

from fastapi import APIRouter, BackgroundTasks, Depends, File, Response, UploadFile, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel

from app.api.deps import get_current_user
from app.core.db import get_db
from app.core.storage import CHUNK_READ_SIZE, generate_stored_path, validate_upload
from app.models.document import DocumentStatus
from app.models.user import User
from app.rag.pipeline import process_document
from app.repositories.document_repository import DocumentRepository
from app.schemas.document import DocumentRead
from app.core.exceptions import DocumentNotFoundError
from app.services.document_service import DocumentService

router = APIRouter(prefix="/documents", tags=["知识库"])

@router.post("", response_model=DocumentRead, status_code=201, summary="上传文档")
async def upload_document(
  response: Response,
  background_tasks: BackgroundTasks,
  file: UploadFile = File(...),
  db: AsyncSession = Depends(get_db),
  current_user: User = Depends(get_current_user),
) -> DocumentRead:
    repo = DocumentRepository(db)
    # ⚠️ 顺序不能反：必须先校验拿到真实扩展名，再用它生成落盘路径。
    # 曾经写成 generate_stored_path(".txt") —— 扩展名硬编码，validate_upload
    # 的返回值被丢弃，于是**所有文件都被存成 .txt**：PDF/DOCX 上传后
    # 会被 TextParser 当成纯文本解码，编码失败 -> 文档永远 failed。
    extension = validate_upload(file.filename, file.size or 0)
    rel_path, abs_path = generate_stored_path(extension)
    sha256 = hashlib.sha256()
    try:
        with abs_path.open("wb") as f:
            while chunk := await file.read(CHUNK_READ_SIZE):
                f.write(chunk)
                sha256.update(chunk)
    except Exception:
        abs_path.unlink(missing_ok=True)
        raise
    checksum = sha256.hexdigest()

    existing = await repo.get_by_checksum(checksum)
    if existing is not None:
        abs_path.unlink(missing_ok=True)
        response.status_code = status.HTTP_200_OK
        return DocumentRead.model_validate(existing)

    doc = await repo.create(
        filename=file.filename,
        stored_path=rel_path,
        content_type=file.content_type or "application/octet-stream",
        size_bytes=file.size or 0,
        checksum=checksum,
        uploaded_by=current_user.id,
        status=DocumentStatus.PENDING,
    )

    background_tasks.add_task(process_document, doc.id)

    return DocumentRead.model_validate(doc)

@router.get("", response_model=list[DocumentRead], summary="文档列表")
async def list_documents(
    limit: int = Query(20, ge=1,le=100, description="每页条数"),
    offset: int = Query(0, ge=0, description="偏移量"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[DocumentRead]:
    repo = DocumentRepository(db)
    docs = await repo.list_all(limit=limit, offset=offset)
    return [DocumentRead.model_validate(doc) for doc in docs]

@router.get("/{document_id}", response_model=DocumentRead, summary="查询文档")
async def get_document(
    document_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DocumentRead:
    repo = DocumentRepository(db)
    doc = await repo.get_by_id(document_id)
    if doc is None:
        raise DocumentNotFoundError()
    return DocumentRead.model_validate(doc)

@router.delete("/{document_id}", status_code=204, response_model=None, summary="删除文档")
async def delete_document(
    document_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    await DocumentService(db).delete_document(document_id)


@router.post("/{document_id}/retry", response_model=DocumentRead, summary="重试失败的文档")
async def retry_document(
    document_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DocumentRead:
    service = DocumentService(db)
    doc = await service.retry_document(document_id)
    background_tasks.add_task(process_document, document_id)
    return DocumentRead.model_validate(doc)