"""文档模型。

这个模型是 Sprint 2 的核心 —— 它同时承担三件事：
    1. 记录文件存在哪（stored_path）
    2. 记录处理到哪一步了（status / error_message）
    3. 记录谁传的、内容是否重复（uploaded_by / checksum）

📌 多租户改造（当前）：新增 `project_id` 作为**唯一归属维度**。
    `uploaded_by` 保留（记录是谁传的，将来做「项目成员」时有用），
    但**不再参与权限判断** —— 权限判断一律走 project_id。
    理由：项目才是隔离边界；用 uploaded_by 判断会让「共享项目」无法实现。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import AwareDateTime, Base


class DocumentStatus(StrEnum):
    PENDING = "pending"
    PARSING = "parsing"
    EMBEDDING = "embedding"
    READY = "ready"
    FAILED = "failed"


class Document(Base):
    __tablename__ = "documents"

    # ⚠️ 去重键从「全局唯一」改成「**项目内**唯一」。
    #
    # 为什么必须改：原来 checksum 全表唯一，于是同一份 PDF 传进项目 A
    # 之后再传进项目 B 时，会命中 A 那条记录并直接返回「文件已存在」——
    # B 项目里**什么都没有**，但界面显示上传成功。
    # 这是隔离被击穿的方式之一，而且不报错。
    #
    # 改成联合唯一之后：同一文件在两个项目里各存一份（各自一条记录、
    # 各自一份向量），删一个不影响另一个。这正是「项目互不干扰」的含义。
    __table_args__ = (
        UniqueConstraint("project_id", "checksum", name="uq_documents_project_checksum"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # 归属项目 —— 文档的**唯一**归属维度。
    #
    # ⚠️ 不能为空：允许为空就等于允许存在「不属于任何项目」的孤儿文档，
    #    而那种文档既检索不到（检索按项目过滤）、也删不掉（列表按项目列），
    #    只会占着磁盘和向量库。从模型上堵死比事后清理可靠。
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id"), nullable=False, index=True
    )

    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # 不再 unique=True —— 唯一性由上面的联合约束表达。
    # index 保留：按 checksum 反查（排查「这文件是不是重复了」）仍需要它。
    checksum: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True, default=DocumentStatus.PENDING)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    uploaded_by: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # 来源网址（P5）。文件上传的文档为 None。
    #
    # ⚠️ 为什么需要它：
    #     1. 用户看到一条「通知」时，要能点回原始页面核对 —— 引用来源只
    #        给出正文片段，看不出它出自哪个页面。
    #     2. 同一个网址被再次导入时，可以据此判断「这条已经抓过了」，
    #        而不是重复存一份内容完全相同的东西。
    #
    # ⚠️ 为什么不做唯一约束：同一页面改了内容后重新导入，应当**允许**
    #    产生一条新记录（旧的那条留着可追溯）。真正防重复的是
    #    (project_id, checksum) —— 内容没变时它自然就拦住了。
    #
    # ⚠️ 为什么**不加索引**（这条是实测踩出来的）：
    #    MySQL 8 + utf8mb4 下，索引键最长 3072 字节，而每字符最多占 4 字节
    #    -> VARCHAR(1024) 需要 4096 字节，建索引直接报：
    #        (1071, 'Specified key was too long; max key length is 3072 bytes')
    #    可以改成前缀索引（source_url(255)），但对 URL 来说前缀几乎相同，
    #    查起来没什么用 —— 为一个用不上的索引去折腾不值得。
    #    真要按来源查，应该另存一列归一化后的 key（例如域名 + 路径哈希）。
    source_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    created_at: Mapped[datetime] = mapped_column(AwareDateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(AwareDateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def __repr__(self) -> str:
        return f"<Document id={self.id} name={self.filename!r} status={self.status}>"