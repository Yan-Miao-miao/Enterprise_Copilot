"""员工档案模型（PRD 模块四：个人信息查询 Tool 的数据来源）。

⚠️ 为什么单独一张表，而不是往 `users` 上加几个字段：

    `users` 是**认证主体**（password_hash / role / is_active）；
    `Employee` 是**业务档案**（部门 / 岗位 / 年假额度）。

    Agent 的工具会读这张表，而工具的入参由**模型**决定。把两者放一张表，
    意味着"模型能影响的那条查询路径"离 password_hash 只有一列之隔。
    分表之后，业务工具那条路径在**结构上**就碰不到凭证字段。

次要理由：将来接真实 HR 系统时，Employee 整张表可以被替换成外部数据源，
而 users 是认证系统的地基，不该跟着动。

⚠️ 与 users 是 **1:1**（user_id 加了 unique）。
    不加的话一个用户能有两条档案，工具里 `get_by_user_id` 取到哪条不确定、
    聚合结果还会翻倍 —— 而且不报错。
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import Date, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import AwareDateTime, Base


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # 1:1 关联到认证用户。unique 是关键约束，见模块文档。
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True
    )

    employee_no: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True)
    department: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    position: Mapped[str] = mapped_column(String(100), nullable=False, default="")

    # 入职日期。用 Date 而不是 DateTime：它是"哪一天"这种日历概念，
    # 带时分秒只会带来"23:59 算不算当天"这类无意义的歧义。
    hire_date: Mapped[date] = mapped_column(Date, nullable=False)

    # 年假额度（天）。
    #
    # ⚠️ 刻意**只存额度**，不存"已用"或"余额"。
    #    已用 = 已批准的请假天数之和，每次算（见 LeaveRequest）。
    #    多存一个冗余字段的话，审批通过时要记得同步更新它，漏一次就永久不一致，
    #    而且没人会发现 —— 用户看到"还剩 5 天"、实际只剩 3 天，极难排查。
    #
    # ⚠️ 这里也**不硬编码人资政策**（如"司龄 1-3 年 = 5 天"）。
    #    政策在制度文档里，由 Knowledge 工具回答；本表的职责只是
    #    "这个人的记录是什么"。否则制度一改就要发版，还会出现
    #    代码与文档两个事实来源互相矛盾。
    annual_leave_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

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
            f"<Employee id={self.id} user={self.user_id} "
            f"no={self.employee_no!r} dept={self.department!r}>"
        )
