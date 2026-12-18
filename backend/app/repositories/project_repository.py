"""项目的数据访问。

============= 隔离逻辑全部集中在这里 =============

「这个项目是不是你的」这个判断，只在本模块实现一次（`get_owned`）。
上层（service / api）不许自己写 `project.user_id == current_user.id` ——
那会变成多处实现，而多处实现迟早漂移，漂移的表现是
「某个接口忘了校验」，且不报错。

项目已经因为「同一逻辑两处实现」吃过一次亏（认证失败原因泄露，
见 PROJECT_NOTES），所以这里刻意只留一个入口。
"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.project import Project


class ProjectRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # -----------------------------------------------------------------------
    # 读
    # -----------------------------------------------------------------------
    async def get_by_id(self, project_id: int) -> Project | None:
        """按主键查询，**不校验归属**。

        ⚠️ 只给「已经知道调用方有权」的内部路径用（例如拿到 document 之后
           顺着 document.project_id 回查名字）。凡是来自外部请求的
           project_id，一律用 `get_owned`。
        """
        return await self.db.get(Project, project_id)

    async def get_owned(self, project_id: int, user_id: int) -> Project | None:
        """查一个**属于该用户**的项目；不是他的就返回 None。

        为什么用一条 SQL 带 `user_id` 条件，而不是「先查出来再比较」：
            先查出来再比较，代码里就出现了「不属于」这个分支，
            而分支必然有人漏写 return、或者把 403/404 写错。
            条件写进 WHERE，越权与不存在就**自然合并**成同一种结果。

        返回 None 的两种情况（不存在 / 不是你的）调用方**不该区分** ——
        见 ProjectNotFoundError 的说明。
        """
        stmt = select(Project).where(
            Project.id == project_id, Project.user_id == user_id
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_default(self, user_id: int) -> Project | None:
        """该用户的「默认项目」= 最早创建的那个。

        ⚠️ 为什么用「最早创建的」而不是加一个 `is_default` 布尔列：
            布尔列要维护「一个用户最多一个 true」这个不变量，
            而 SQLite/MySQL 都没有原生的部分唯一索引（要写触发器或
            应用层兜底）。一旦出现两个 true，「默认项目是哪个」
            就变成不确定的 —— 上传的文件会随机落进某一个项目，
            而且**完全不报错**。

            按 id 升序取第一个是确定的、不需要维护的，删掉之后
            下一个自然顶上。代价是不能「手动指定默认项目」，
            而当前需求里没有这个诉求。
        """
        stmt = (
            select(Project)
            .where(Project.user_id == user_id)
            .order_by(Project.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def list_by_user(
        self, user_id: int, *, limit: int = 50, offset: int = 0
    ) -> list[Project]:
        """列出某用户的全部项目。

        为什么必须 order_by id：SQL 不保证无排序时的返回顺序，
        顺序不稳定会让分页漏数据或重复（Sprint 2 踩过同样的坑）。
        """
        stmt = (
            select(Project)
            .where(Project.user_id == user_id)
            .order_by(Project.id)
            .limit(limit)
            .offset(offset)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def count_by_user(self, user_id: int) -> int:
        stmt = select(func.count()).select_from(Project).where(
            Project.user_id == user_id
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def count_documents_by_project(
        self, project_ids: list[int]
    ) -> dict[int, int]:
        """一次查出多个项目的文档数，返回 `{project_id: count}`。

        为什么不是「每个项目查一次」：项目列表要显示「N 个文件」，
        逐个查就是 N+1 次查询。一个 GROUP BY 就够了，
        而且项目再多也只有一次往返。
        """
        if not project_ids:
            return {}
        stmt = (
            select(Document.project_id, func.count())
            .where(Document.project_id.in_(project_ids))
            .group_by(Document.project_id)
        )
        rows = (await self.db.execute(stmt)).all()
        return {int(pid): int(n) for pid, n in rows}

    # -----------------------------------------------------------------------
    # 写
    # -----------------------------------------------------------------------
    async def create(self, *, user_id: int, name: str) -> Project:
        project = Project(user_id=user_id, name=name[:100])
        self.db.add(project)
        await self.db.commit()
        await self.db.refresh(project)
        return project

    async def rename(self, project_id: int, name: str) -> bool:
        project = await self.db.get(Project, project_id)
        if project is None:
            return False
        project.name = name[:100]
        await self.db.commit()
        return True

    async def delete(self, project_id: int) -> bool:
        """删项目记录，返回是否真的删掉了。

        ⚠️ 本方法**只删 projects 表那一行**。项目里的文档、向量、磁盘文件
           由 service 层按「向量 → 文件 → 记录」的顺序先清掉。
           顺序反了会留下孤儿向量：数据库查不到，但检索仍然命中，
           用户会看到「明明删了还在被引用」且无从排查（Sprint 2 的教训）。
        """
        stmt = delete(Project).where(Project.id == project_id)
        result = await self.db.execute(stmt)
        await self.db.commit()
        return result.rowcount > 0
