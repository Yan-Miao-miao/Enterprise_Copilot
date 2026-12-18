from __future__ import annotations

import hashlib

from fastapi import APIRouter, BackgroundTasks, Depends, File, Response, UploadFile, status, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.db import get_db
from app.core.logging import get_logger
from app.core.storage import CHUNK_READ_SIZE, generate_stored_path, validate_upload
from app.models.document import DocumentStatus
from app.models.user import User
from app.rag.pipeline import process_document
from app.repositories.document_repository import DocumentRepository
from app.schemas.document import DocumentRead, ImportUrlRequest
from app.core.exceptions import DocumentNotFoundError, TaskEnqueueError
from app.services.document_service import DocumentService
from app.services.ingest_service import IngestService
from app.services.project_service import ProjectService

logger = get_logger(__name__)

router = APIRouter(prefix="/documents", tags=["知识库"])

# 四个接口共用同一段说明，写一次免得四处漂移。
PROJECT_ID_DESCRIPTION = (
    "所属项目 id。**不传则落到你的默认项目**（最早创建的那个）。"
    "传了不属于你的项目会返回 404（与「项目不存在」不可区分）。"
)


async def _dispatch_processing(
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    document_id: int,
) -> None:
    """把文档处理交给后台。

    ============= 为什么两个端点共用这一个助手 =============

    上传和重试都要派发任务。写成两处的话，"入队失败怎么处理"这种逻辑
    必然漏掉一处 —— 而漏掉的那一处会在 broker 挂掉时把文档留在
    `pending` 永远不动。

    ============= 两种模式 =============

    `TASK_BACKEND=background`（默认，D2 的本地版）
        进程内 BackgroundTasks。够用、零依赖，但任务随进程消失，
        多 worker 部署时也没有统一队列。

    `TASK_BACKEND=celery`（Sprint 5）
        交给独立 worker。**入队失败必须显式处理** —— 见下。
    """
    if settings.TASK_BACKEND == "celery":
        # 延迟导入：不开 Celery 的部署（含大部分测试）不必导入 celery
        from app.tasks.document_tasks import process_document_task

        try:
            process_document_task.delay(document_id)
        except Exception as exc:  # noqa: BLE001
            # ⚠️ broker 不可用（RabbitMQ 没起来 / 连不上）。
            #
            # 绝不能让它变成 500，也绝不能**假装成功**：
            # 后者会让文档永远停在 pending，用户以为在处理，
            # 而没有任何地方会报错 —— 这是最糟的失败方式。
            #
            # 所以：置为 failed（否则界面一直显示"处理中"）+ 抛 503。
            logger.error(
                "任务入队失败",
                document_id=document_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            await DocumentRepository(db).update_status(
                document_id,
                DocumentStatus.FAILED,
                error_message=f"任务入队失败（broker 不可用）：{exc}",
            )
            raise TaskEnqueueError(
                "后台任务入队失败（消息队列不可用），文档已标记为失败，请稍后重试"
            ) from exc
    else:
        background_tasks.add_task(process_document, document_id)


@router.post("", response_model=DocumentRead, status_code=201, summary="上传文档")
async def upload_document(
  response: Response,
  background_tasks: BackgroundTasks,
  file: UploadFile = File(...),
  project_id: int | None = Query(None, description=PROJECT_ID_DESCRIPTION),
  db: AsyncSession = Depends(get_db),
  current_user: User = Depends(get_current_user),
) -> DocumentRead:
    # 先解析并**校验**项目归属，再碰文件。
    # 顺序很重要：越权请求不该先把文件写到磁盘上（那会留下垃圾文件，
    # 而且失败路径还得记得清理）。
    project = await ProjectService(db).resolve(current_user.id, project_id)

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

    # 去重是**项目内**去重：同一份文件传进另一个项目会各存一份。
    # 见 Document.__table_args__ 的说明（全局唯一会让第二个项目传不进去）。
    existing = await repo.get_by_checksum(project.id, checksum)
    if existing is not None:
        abs_path.unlink(missing_ok=True)
        response.status_code = status.HTTP_200_OK
        return DocumentRead.model_validate(existing)

    doc = await repo.create(
        project_id=project.id,
        filename=file.filename,
        stored_path=rel_path,
        content_type=file.content_type or "application/octet-stream",
        size_bytes=file.size or 0,
        checksum=checksum,
        uploaded_by=current_user.id,
        status=DocumentStatus.PENDING,
    )

    await _dispatch_processing(background_tasks, db, doc.id)

    return DocumentRead.model_validate(doc)


@router.post(
    "/from-url",
    response_model=list[DocumentRead],
    status_code=201,
    summary="从网址导入（抓取正文 + 附件）",
)
async def import_from_url(
    payload: ImportUrlRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[DocumentRead]:
    """抓取一个网页，把正文（可选连带附件）导入当前项目。

    ============= 返回的是一个**列表**，不是单个文档 =============

    一条校园通知常常是「正文 + 3 个附件」。它们各自是独立的一份资料
    （各自解析、各自切分、各自被检索），所以返回列表。
    **第一条一定是正文**，后面是附件。

    ============= 两个安全边界 =============

    1. **SSRF**：URL 会先经过 `assert_url_is_safe`，拒绝内网/回环地址。
       详见 `app/rag/web.py` 的说明。
    2. **项目归属**：和上传一样，先解析并校验项目，越权 404，
       且**在碰网络之前**就拒绝 —— 不让越权请求白花一次外部请求。
    """
    project = await ProjectService(db).resolve(current_user.id, payload.project_id)

    service = IngestService(db)
    documents = await service.import_url(
        project=project,
        user_id=current_user.id,
        url=payload.url,
        include_attachments=payload.include_attachments,
    )

    for doc in documents:
        # 只有状态是 pending 的才派发（内容已存在的记录不该重新处理）
        if doc.status == DocumentStatus.PENDING:
            await _dispatch_processing(background_tasks, db, doc.id)

    return [DocumentRead.model_validate(doc) for doc in documents]


@router.get("", response_model=list[DocumentRead], summary="文档列表")
async def list_documents(
    limit: int = Query(20, ge=1,le=100, description="每页条数"),
    offset: int = Query(0, ge=0, description="偏移量"),
    project_id: int | None = Query(None, description=PROJECT_ID_DESCRIPTION),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[DocumentRead]:
    project = await ProjectService(db).resolve(current_user.id, project_id)
    repo = DocumentRepository(db)
    docs = await repo.list_by_project(project.id, limit=limit, offset=offset)
    return [DocumentRead.model_validate(doc) for doc in docs]


@router.get("/{document_id}", response_model=DocumentRead, summary="查询文档")
async def get_document(
    document_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DocumentRead:
    # 这里**不需要** project_id：文档 id 已经唯一确定了归属，
    # 越权判断由 get_owned 的 JOIN 完成。
    # 多传一个 project_id 反而会引入「参数和文档不一致时怎么办」的分支。
    doc = await DocumentService(db).get_owned(document_id, current_user.id)
    return DocumentRead.model_validate(doc)


@router.delete("/{document_id}", status_code=204, response_model=None, summary="删除文档")
async def delete_document(
    document_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    await DocumentService(db).delete_document(document_id, user_id=current_user.id)


@router.post("/{document_id}/retry", response_model=DocumentRead, summary="重试失败的文档")
async def retry_document(
    document_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DocumentRead:
    service = DocumentService(db)
    doc = await service.retry_document(document_id, user_id=current_user.id)
    await _dispatch_processing(background_tasks, db, document_id)
    return DocumentRead.model_validate(doc)
