"""网址导入服务：把一条网页通知变成项目里的一份资料。

============= 为什么落在 service 层 =============

它同时要碰三样东西：网络抓取、磁盘文件、数据库记录 —— 这正是
「业务编排」的职责（和 `DocumentService.delete_document` 同一层）。

============= 复用现有 pipeline 的做法 =============

    URL → 抽取正文 → **写成一个 .md 文件** → 建 Document 记录 → 派发处理

⚠️ 关键决定：**落成文件**，而不是把文本直接塞进向量库。
   理由见 `app/rag/web.py` 顶部：直接塞会造出第二条入库路径，
   切分/清洗/稀疏编码全要复制一遍，两条路径必然漂移。

   落成文件之后，`process_document` 一行不改，retry / reindex 也照常可用。

============= 附件的处理 =============

附件（PDF/DOCX）逐个下载成文件、各建一条 Document —— 它们和手工上传的
文件走完全相同的处理路径。这样「正文」和「附件」在知识库里是平级的
两份资料，检索时都可能被命中。

⚠️ 附件数量与大小都有上限（见 settings.INGEST_*）：
   没有上限的话，一个「整页都是附件列表」的页面就能把磁盘和内存吃光。
"""

from __future__ import annotations

from app.core.config import settings
from app.core.exceptions import DocumentParseError, FetchError, InvalidFileError
from app.core.logging import get_logger
from app.core.storage import delete_stored_file, generate_stored_path
from app.models.document import DocumentStatus
from app.models.project import Project
from app.rag.web import FetchedPage, Fetcher, HttpxFetcher, fetch_page
from app.repositories.document_repository import DocumentRepository

logger = get_logger(__name__)

# 正文落盘用的扩展名。
# ⚠️ 必须是上传白名单里有的类型（.md），否则 `process_document` 里的
#    解析器分发会抛 UnsupportedFileType —— 而那时记录已经建好了，
#    表现为「导入成功但状态 failed」，很难看出是扩展名的问题。
BODY_EXTENSION = ".md"


class IngestService:
    def __init__(self, db, *, fetcher: Fetcher | None = None) -> None:
        self.db = db
        self.repo = DocumentRepository(db)
        self.fetcher = fetcher or HttpxFetcher()

    async def import_url(
        self,
        *,
        project: Project,
        user_id: int,
        url: str,
        include_attachments: bool = True,
    ) -> list:
        """抓取一个网址并导入它的正文（可选连带附件）。

        Returns:
            新建的 Document 列表，**第一条一定是正文**，后面是附件。
            （顺序有语义：调用方通常只关心正文那条，附件是附带的。）

        Raises:
            UnsafeUrlError: URL 不安全。
            FetchError: 网络/目标站点问题。
            DocumentParseError: 抽不到正文。
        """
        page = await fetch_page(url, fetcher=self.fetcher)

        created = [
            await self._save(
                project=project,
                user_id=user_id,
                filename=self._body_filename(page),
                content=page.text.encode("utf-8"),
                extension=BODY_EXTENSION,
                content_type="text/markdown",
                source_url=page.url,
            )
        ]

        if not include_attachments or not page.attachments:
            return created

        # 附件数量上限：超出部分不静默丢弃，记日志（用户可能想知道）。
        attachments = page.attachments[: settings.INGEST_MAX_ATTACHMENTS]
        if len(page.attachments) > len(attachments):
            logger.warning(
                "附件数量超过上限，只导入前几个",
                url=url,
                total=len(page.attachments),
                imported=len(attachments),
                limit=settings.INGEST_MAX_ATTACHMENTS,
            )

        for att in attachments:
            try:
                resource = await self.fetcher.get(att.url)
            except Exception as exc:  # noqa: BLE001
                # ⚠️ 单个附件失败**不中止整次导入**：正文已经成功入库了，
                #    因为一个坏链接就把整条通知判失败，用户会以为整个导入没成。
                logger.warning(
                    "附件下载失败，已跳过", url=att.url, error=str(exc)[:200]
                )
                continue

            extension = self._extension_of(att.url)
            if extension is None:
                logger.warning("附件类型不在白名单，已跳过", url=att.url)
                continue

            created.append(
                await self._save(
                    project=project,
                    user_id=user_id,
                    filename=att.filename,
                    content=resource.content,
                    extension=extension,
                    content_type=resource.content_type or "application/octet-stream",
                    source_url=att.url,
                )
            )

        logger.info(
            "网址导入完成",
            url=url,
            project_id=project.id,
            documents=len(created),
        )
        return created

    # -----------------------------------------------------------------------
    # 内部
    # -----------------------------------------------------------------------
    def _body_filename(self, page: FetchedPage) -> str:
        """正文的「文件名」= 通知标题。

        ⚠️ 为什么用标题而不是 URL 末段：
           知识库里显示 `539246.shtml` 毫无意义，而
           `2027年接收推免生拟录取名单` 一眼就知道是什么。

        ⚠️ 必须清洗：标题里可能有 `/`、`\\`、换行、超长 ——
           这些会破坏落盘路径或撑爆 255 字符的列。
        """
        raw = (page.title or "").strip() or "未命名网页"
        safe = raw.replace("/", "_").replace("\\", "_").replace("\n", " ").strip()
        # 数据库列是 String(255)，留出扩展名和可能的去重后缀
        return (safe[:200] or "未命名网页") + BODY_EXTENSION

    @staticmethod
    def _extension_of(url: str) -> str | None:
        """从 URL 取扩展名，并校验它在白名单里。

        ⚠️ 不在白名单就**跳过**而不是硬存：存下去也会在解析阶段失败，
           变成一条永远 failed 的记录，反而更让人困惑。
        """
        from urllib.parse import urlparse

        path = urlparse(url).path.lower()
        for ext in settings.ALLOWED_EXTENSIONS:
            if path.endswith(ext):
                return ext
        return None

    async def _save(
        self,
        *,
        project: Project,
        user_id: int,
        filename: str,
        content: bytes,
        extension: str,
        content_type: str,
        source_url: str,
    ):
        """写盘 + 建记录（去重逻辑与上传接口一致：项目内按内容去重）。"""
        import hashlib

        checksum = hashlib.sha256(content).hexdigest()

        existing = await self.repo.get_by_checksum(project.id, checksum)
        if existing is not None:
            # 内容完全相同的资料已经在这个项目里了 —— 不重复存。
            # （同一份通知被转发到多个栏目时，这是常态。）
            logger.info(
                "内容已存在，跳过导入", project_id=project.id, document_id=existing.id
            )
            return existing

        rel_path, abs_path = generate_stored_path(extension)
        try:
            abs_path.write_bytes(content)
        except OSError as exc:
            raise InvalidFileError("保存抓取内容失败") from exc

        return await self.repo.create(
            project_id=project.id,
            filename=filename[:255],
            stored_path=rel_path,
            content_type=content_type,
            size_bytes=len(content),
            checksum=checksum,
            uploaded_by=user_id,
            status=DocumentStatus.PENDING,
            source_url=source_url[:1024],
        )


def cleanup_failed_files(documents: list) -> None:
    """导入失败时把已经落盘的文件删掉（目前没被调用，留给将来的补偿逻辑）。

    写在这里是提醒：`_save` 是**逐个**提交的，如果第二个附件写盘失败，
    第一个已经落盘了。要保证「要么全成、要么全不成」，需要显式补偿。
    当前选择的取舍是：**部分成功比整体失败更好**（正文已经进来了），
    所以只在日志里记录，不做回滚。
    """
    for doc in documents:
        try:
            delete_stored_file(doc.stored_path)
        except Exception:  # noqa: BLE001
            logger.exception("清理失败文件时出错", document_id=doc.id)
