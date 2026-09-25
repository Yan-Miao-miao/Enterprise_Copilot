from sqlalchemy import String, Boolean, Integer
from sqlalchemy.orm import Mapped, mapped_column
from app.core.db import AwareDateTime, Base
from datetime import datetime, timezone


class User(Base):
    __tablename__ = "users"          # 表名，习惯用复数

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True)
    # 可空字段：类型写成 Optional
    full_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    email: Mapped[str] = mapped_column(String(100), nullable=True, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable = False)
    role: Mapped[str] = mapped_column(String(20), default="employee", nullable = False)
    # 带时区的当前时间。
    # 用 AwareDateTime 而不是 DateTime(timezone=True)：后者在 SQLite / MySQL
    # 上读回来会丢掉时区（变成 naive），详见 core/db.py 里的说明。
    created_at: Mapped[datetime] = mapped_column(AwareDateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(AwareDateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))