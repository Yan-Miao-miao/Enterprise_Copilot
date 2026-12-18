from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, delete
from sqlalchemy.exc import IntegrityError

from app.models.document import Document
from app.models.project import Project
from app.core.exceptions import DuplicateDocumentError


class DocumentRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # -----------------------------------------------------------------------
    # 读
    # -----------------------------------------------------------------------
    async def get_by_checksum(self, project_id: int, checksum: str) -> Document | None:
        """按 (项目, 内容校验和) 查询，用于上传去重。

        ⚠️ 为什么必须带 project_id：去重键从「全局唯一」改成了
        「项目内唯一」（见 Document.__table_args__）。不带项目查的话，
        用户把同一份文件传进第二个项目时会命中第一个项目的那条记录，
        于是新项目里**什么都没有**，但界面显示上传成功。

        这里用 scalar_one_or_none() 仍然是安全的：联合唯一约束保证
        同一 (project_id, checksum) 最多一条。
        """
        stmt = select(Document).where(
            Document.project_id == project_id, Document.checksum == checksum
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_id(self, file_id: int) -> Document | None:
        """按主键查询，**不校验归属**。

        ⚠️ 只给内部路径用（后台任务按 id 处理文档）。凡是来自外部请求的
           document_id，一律用 `get_owned`。

        用 db.get() 而不是 select()：它会先查会话的身份映射（identity map），
        若该对象已在本会话中加载过就直接返回，省一次数据库往返。
        """
        return await self.db.get(Document, file_id)

    async def get_owned(self, document_id: int, user_id: int) -> Document | None:
        """查一个**属于该用户的**文档；不是他的就返回 None。

        ============= 这是越权判断的唯一入口 =============

        「文档属于用户」的定义是：`document.project_id` 指向的项目
        的 `user_id` 等于当前用户。所以判断必须 JOIN 到 projects ——
        光看 `documents.uploaded_by` 是不够的：将来做「拉人进项目」之后，
        项目成员看到的文档未必是他自己传的。

        ⚠️ 为什么用一条 SQL 带条件，而不是「先 get_by_id 再比较」：
            后者会在代码里留下「不属于」这个分支，而分支就有人漏写、
            或者把 403/404 写错。条件写进 WHERE，越权与不存在
            **自然合并**成同一种结果，想写错都难。

        ⚠️ 返回 None 的两种情况（不存在 / 不是你的）调用方**不该区分** ——
            见 ProjectNotFoundError 的说明（403 会泄漏 id 有效性）。
        """
        stmt = (
            select(Document)
            .join(Project, Project.id == Document.project_id)
            .where(Document.id == document_id, Project.user_id == user_id)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def list_by_project(
        self, project_id: int, limit: int, offset: int
    ) -> list[Document]:
        """分页列出某个项目的文档，按 id 升序。

        为什么必须 order_by：
            SQL 不保证不加排序时的返回顺序。顺序不稳定时，同一页数据在
            两次查询里可能不同 —— 分页会漏数据或重复。

        为什么用 id 而不是 created_at 当排序键：
            created_at 可能相同（同一微秒内插入），不是稳定排序键。
            主键天然唯一且递增，是分页最可靠的选择。
        """
        stmt = (
            select(Document)
            .where(Document.project_id == project_id)
            .order_by(Document.id)
            .limit(limit)
            .offset(offset)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def list_all_in_project(self, project_id: int) -> list[Document]:
        """取某个项目的**全部**文档（不分页）。

        用途只有一个：删项目时要逐个清掉它们的向量和磁盘文件，
        分页取会漏掉一半（而且漏掉的那一半会变成孤儿向量）。
        """
        stmt = (
            select(Document).where(Document.project_id == project_id).order_by(Document.id)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    # -----------------------------------------------------------------------
    # 写
    # -----------------------------------------------------------------------
    async def create(self, **fields) -> Document:
        """插入文档记录并返回。

        为什么要捕获 IntegrityError：
            (project_id, checksum) 有联合唯一约束，但这里捕获它是**并发兜底**，
            不是主流程。正常的去重由调用方先调 get_by_checksum 完成；
            只有两个请求同时上传同一文件（都查不到、都插入）时，
            才会有一个撞上唯一约束。

        为什么转成 DuplicateDocumentError 而不是让 IntegrityError 冒泡：
            IntegrityError 是存储层细节，不该泄漏给调用方。转成业务异常后，
            调用方可以捕获它并重新查询、返回已存在的那条记录 ——
            对用户来说「重复上传」是正常场景，不是错误。

        注意：这里刻意不复用 UserAlreadyExistsError。同样是唯一约束冲突，
        在用户场景是「操作错误」，在文档场景是「正常去重」，语义不同。
        """
        document = Document(**fields)
        self.db.add(document)
        try:
            await self.db.commit()
        except IntegrityError as e:
            await self.db.rollback()
            raise DuplicateDocumentError("文件已存在") from e
        await self.db.refresh(document)
        return document

    async def update_status(
            self, document_id: int, status: str, *, error_message: str | None = None, chunk_count: int | None = None,
    ) -> bool:
        """更新文档处理状态，返回是否更新成功（即文档是否存在）。

        为什么用 Core update() 而不是「先查出来再改属性」：
            后台任务会频繁调用本方法。直接发 UPDATE 只需一条 SQL，
            也不必把整行（含可能很长的 error_message）加载进内存。

        为什么 error_message 是仅关键字参数（*,）：
            status 和 error_message 都是字符串，位置传参极易搞反
            （把错误信息写进状态字段）。强制写参数名可以杜绝这类错误。

        注意 error_message 默认为 None，会**清空**已有的错误信息 ——
            这正是想要的行为：文档从 FAILED 重试成功后，旧的失败原因
            必须被清掉，否则前端会看到一个 READY 的文档还挂着错误原因。

        注意不要手写 updated_at：
            该列上已声明 onupdate，SQLAlchemy 在任何 UPDATE 语句里都会
            自动带上它（ORM 属性赋值和 Core update 都验证过）。
        """
        values: dict = {"status": status, "error_message": error_message}
        if chunk_count is not None:
            values["chunk_count"] = chunk_count
        stmt = (
            update(Document)
            .where(Document.id == document_id)
            .values(**values)
        )
        result = await self.db.execute(stmt)
        await self.db.commit()
        return result.rowcount > 0

    async def delete(self, document_id: int) -> bool:
        """删除文档记录，返回是否真的删掉了（即文档是否存在）。

        ⚠️ 本方法**只删数据库记录**，不碰向量库和磁盘文件。

        另外两样由 service 层编排，且顺序必须是「向量 → 文件 → 记录」。
        反过来（先删记录）一旦后续步骤失败，就会留下**孤儿向量**：
        数据库里查不到这个文档，但向量库里还残留着它的 chunk，
        会持续污染后续检索，而且很难定位和清理。

        换句话说：这个顺序是业务流程，不是数据存取 —— 所以它不属于
        repository 的职责。在这里塞删文件/删向量会破坏分层。
        """
        stmt = delete(Document).where(Document.id == document_id)
        result = await self.db.execute(stmt)
        await self.db.commit()
        return result.rowcount > 0
