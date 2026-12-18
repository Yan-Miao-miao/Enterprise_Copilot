"""请假记录的数据访问。

本模块里最要紧的是 `sum_approved_days`  —— "已用年假"这个数字
会直接展示给用户，算错一次用户就会怀疑整个系统。

它的三个过滤条件都容易写错，且**都不会报错**（只会静默给出错数字）：
    1. 只算 status = approved（pending 还没批、rejected 被驳回、cancelled 已撤销）
    2. 只算对应 leave_type（病假不能占年假额度）
    3. 只算对应年度（去年的不能算进今年）
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import LeaveRequest, LeaveStatus, LeaveType


class LeaveRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def sum_approved_days(
        self,
        user_id: int,
        leave_type: str | LeaveType,
        *,
        year: int,
    ) -> int:
        """统计某用户某年度某假别下**已批准**的天数。

        ⚠️ 聚合在 SQL 层用 SUM 完成，不把记录全捞回 Python 再 sum：
           一是省内存和网络往返，二是"过滤条件写在 SQL 里"意味着
           分页/并发下结果仍然正确 —— 捞回来再算的话，将来有人给
           查询加上 limit 就会静默算少。

        ⚠️ `func.coalesce(..., 0)` 不能省：没有任何匹配行时 SUM 返回的是
           **NULL** 而不是 0，直接取用会让上层拿到 None，
           然后 `total - None` 抛 TypeError。

        ⚠️ 年度边界用 `start_date` 的**范围条件**，不用 `extract(year ...)`：
           1. 范围条件能用上 start_date 上的索引；extract() 会让索引失效
           2. 语义明确、SQLite / MySQL 行为一致

        ⚠️ 跨年请假按 **start_date 的年份**整体归属，不拆分。
           这是 Sprint 4 的简化决定，必须写进工具的描述里，
           否则模型会按自己理解的规则回答。
        """
        start = date(year, 1, 1)
        end = date(year, 12, 31)

        stmt = select(func.coalesce(func.sum(LeaveRequest.days), 0)).where(
            LeaveRequest.user_id == user_id,
            LeaveRequest.leave_type == leave_type,
            LeaveRequest.status == LeaveStatus.APPROVED,
            LeaveRequest.start_date >= start,
            LeaveRequest.start_date <= end,
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def list_by_user(
        self,
        user_id: int,
        *,
        leave_type: str | LeaveType | None = None,
        status: str | LeaveStatus | None = None,
        year: int | None = None,
        limit: int = 50,
    ) -> list[LeaveRequest]:
        """列出某用户的请假记录，最近的在前。

        ⚠️ 所有过滤条件都是可选的，但 `user_id` **不是** ——
           它由调用方（工具）从登录态注入，绝不是模型能传的参数。
           见 docs/sprint4_design.md 3.4 规则 ①。
        """
        stmt = select(LeaveRequest).where(LeaveRequest.user_id == user_id)

        if leave_type is not None:
            stmt = stmt.where(LeaveRequest.leave_type == leave_type)
        if status is not None:
            stmt = stmt.where(LeaveRequest.status == status)
        if year is not None:
            stmt = stmt.where(
                LeaveRequest.start_date >= date(year, 1, 1),
                LeaveRequest.start_date <= date(year, 12, 31),
            )

        # 按 start_date 倒序 + id 兜底：同一天可能有多条，
        # 只按 start_date 排序时顺序不稳定，分页会漏数据或重复。
        stmt = stmt.order_by(LeaveRequest.start_date.desc(), LeaveRequest.id.desc())
        stmt = stmt.limit(limit)
        return list((await self.db.execute(stmt)).scalars().all())

    async def count_for_user(self, user_id: int) -> int:
        """某用户有多少条请假记录。种子脚本用它做幂等判断。"""
        stmt = select(func.count()).select_from(LeaveRequest).where(
            LeaveRequest.user_id == user_id
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def create(self, **fields: object) -> LeaveRequest:
        row = LeaveRequest(**fields)  # type: ignore[arg-type]
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row
