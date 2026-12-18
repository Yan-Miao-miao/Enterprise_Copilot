"""项目模型 —— 多租户隔离的基本单位。

============= 为什么需要「项目」这一层 =============

原来的模型是「用户 → 文档」，一个用户的所有文档进同一个向量库集合，
检索时不做任何过滤。两个问题：

    1. **内容串味**：同一个词在不同主题下含义不同（「报名时间」既可能是
       校园通知的、也可能是公司培训的）。混在一起检索会把两套答案
       一起交给模型，而模型**不会报错**，只会答得微妙地不对。
    2. **没有边界**：`uploaded_by` 写了但从来没被读过 —— 列表/查看/删除
       三个接口都不校验归属，用户 A 能操作 B 的文档。

加上项目这一层之后，隔离的规则是：

    用户 → 多个项目 → 每个项目自己的资料（文件/网址）与对话

============= 为什么「项目」而不是「标签」或「分类」 =============

标签是**多对多**的：一份文档可以同时属于「校园」和「报销」。
那样检索过滤条件就变成「标签里包含 X」，而文档重复、删除语义、
权限归属都会跟着变复杂。

项目是**一对一**的：一份资料只属于一个项目。这让「删项目 = 删干净」
「一个文件在两个项目里各存一份」这两件事都变得没有歧义。

============= 为什么不给 name 加唯一约束 =============

同一用户有两个同名项目只是「看起来乱」，不是数据错误。
加唯一约束会凭空多出一条失败路径（建项目可能 409），
而它挡住的并不是真问题 —— 项目 id 才是身份，名字只是给人看的。

（对比：`documents.checksum` 的唯一约束是**必须**的，
因为那里撞了意味着真的会少存一份文件。判断标准是「撞了会不会丢数据」。）
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import AwareDateTime, Base


class Project(Base):
    """一个项目：某个用户下的一个隔离空间。"""

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # 归属用户。**这就是隔离的边界**：
    # 所有越权判断最终都归结为「这个项目的 user_id 是不是当前登录用户」。
    #
    # ⚠️ 将来做「拉人进项目」时，这个字段不会变成多对多 ——
    #    而是新增一张 project_members 表。理由：owner 和 member 的权限
    #    不一样（成员不能删项目），塞进同一个字段就表达不了。
    #
    # ⚠️ `ondelete="CASCADE"`：项目没有独立存在的意义，用户被删掉时
    #    项目应当跟着走。不加的话，删用户会被外键挡住
    #    （SQLite 开了 PRAGMA foreign_keys=ON，MySQL 默认强制）。
    #
    #    ⚠️ 注意**文档故意不跟着级联**：删文档要先删向量再删文件
    #    （顺序见 DocumentService），数据库级联会绕过这套流程，
    #    留下孤儿向量 —— 而孤儿向量会继续被检索命中，且极难排查。
    #    所以用户有文档时删用户会失败，这是**有意的安全行为**：
    #    宁可拒绝，也不留下看不见的脏数据。
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        AwareDateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<Project id={self.id} user={self.user_id} name={self.name!r}>"
