"""员工档案的数据访问。

和 UserRepository / DocumentRepository 一样：**纯数据存取**，不含业务语义
（不判断"这个员工该有多少年假"，那是人资政策，归制度文档管）。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee


class EmployeeRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_by_user_id(self, user_id: int) -> Employee | None:
        """按用户 id 取档案。

        ⚠️ 用 scalar_one_or_none() 是安全的：`employees.user_id` 上有 unique
           约束（1:1），最多命中一条。这正是加那个约束带来的好处 ——
           没有它的话这里必须用 scalars().all() 自己处理多条，
           而且"一个用户两条档案、取到哪条不确定"这种 bug 不会报错。
        """
        stmt = select(Employee).where(Employee.user_id == user_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def exists_for_user(self, user_id: int) -> bool:
        """是否已有档案。种子脚本用它做幂等判断。"""
        stmt = select(Employee.id).where(Employee.user_id == user_id).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def create(self, **fields: object) -> Employee:
        """插入档案并返回。

        不捕获 IntegrityError：本表没有像 documents.checksum 那样的
        「并发兜底」语义，唯一约束冲突在这里就是**调用方的 bug**
        （比如种子脚本没做幂等），应该让它抛出来被看见。
        """
        employee = Employee(**fields)  # type: ignore[arg-type]
        self.db.add(employee)
        await self.db.commit()
        await self.db.refresh(employee)
        return employee

    async def list_all(self, limit: int = 100, offset: int = 0) -> list[Employee]:
        """分页列出，按 id 升序（稳定排序键，理由同 DocumentRepository）。"""
        stmt = select(Employee).order_by(Employee.id).limit(limit).offset(offset)
        return list((await self.db.execute(stmt)).scalars().all())
