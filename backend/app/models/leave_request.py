"""请假记录模型（PRD 模块四：请假查询 Tool 的数据来源）。

本 Sprint（Sprint 4）**只读**：工具按条件查询、聚合已用天数。
提交请假申请是**写操作**，风险类别不同（模型能往库里写数据），
需要人工确认机制，见 docs/sprint4_design.md 3.10 —— 明确不在 Sprint 4 做。

⚠️ 状态过滤是最容易写错、也最容易被测试漏掉的地方：
    "已用年假" 只能算 status = approved 的记录。
    把 pending 算进去，用户会看到"已用 8 天"而实际只批了 5 天。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from enum import StrEnum

from sqlalchemy import Date, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import AwareDateTime, Base


class LeaveStatus(StrEnum):
    """请假单状态。

    用 StrEnum + String 存数据库，不用数据库原生 enum ——
    理由同 DocumentStatus：SQLite 不支持原生 enum，
    且 Sprint 5 换 MySQL 时迁移麻烦。
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class LeaveType(StrEnum):
    """假别。

    ⚠️ 这个枚举同时是**工具参数的取值白名单**（见 sprint4_design 3.4 规则 ③）。
       模型不能传枚举之外的值，否则会静默变成"查不到"而不是报错，更难发现。
    """

    ANNUAL = "annual"
    SICK = "sick"
    PERSONAL = "personal"
    OTHER = "other"


class LeaveRequest(Base):
    __tablename__ = "leave_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )

    leave_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=LeaveType.ANNUAL, index=True
    )

    start_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)

    # 天数。由申请时算好存下来（而不是每次用 end - start 推导）：
    # 一是请假可能只请半天、二是排除周末节假日的规则可能变，
    # 存当时的计算结果才能保证历史记录不被后来的规则改动篡改。
    days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=LeaveStatus.PENDING, index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        AwareDateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return (
            f"<LeaveRequest id={self.id} user={self.user_id} "
            f"type={self.leave_type} {self.start_date}~{self.end_date} "
            f"status={self.status}>"
        )
