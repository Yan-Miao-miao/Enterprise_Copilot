from __future__ import annotations

import hashlib

from fastapi import APIRouter, BackgroundTasks, Depends, File, Response, UploadFile, status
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
    rel_path, abs_path = generate_stored_path(".txt")
    extension = validate_upload(file.filename, file.size or 0)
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