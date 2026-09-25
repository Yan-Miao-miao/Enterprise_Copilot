"""时间戳时区行为的测试（跨 Sprint 1 / Sprint 2 的核心约定）。

背景：SQLite 没有原生 datetime 类型，SQLAlchemy 会把值存成**不带偏移量**
的字符串；MySQL 的 DATETIME 同样不保存时区。所以直接用
`DateTime(timezone=True)` 时：写进去是 aware，**读出来变成 naive**。

实测（修复前）：
    数据库里存的字符串     : 2026-09-25 15:37:25.243142      ← 无时区
    commit 前（Python 端） : 2026-09-25 15:37:25.243144+00:00  tzinfo=UTC
    refresh（真实读库）后  : 2026-09-25 15:37:25.243144      tzinfo=None

两个后果：
    1. API 返回 "2026-09-25T15:37:37.480783"（值是 UTC 但没有标记），
       前端 new Date(...) 按本地时间解析，中国时区差 8 小时
    2. naive 与 aware 无法比较，抛
       TypeError: can't compare offset-naive and offset-aware datetimes

修复方式是 core/db.py 里的 AwareDateTime（TypeDecorator），
读取时把丢失的 UTC 补回来。本文件锁定这个行为。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import TypeVar
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AwareDateTime
from app.models.document import Document
from app.models.user import User

VALID_HASH = "$2b$12$" + "x" * 53

T = TypeVar("T")


async def _reload(db_session: AsyncSession, obj: T) -> T:
    """强制从数据库重新读取该对象。

    ⚠️ 为什么不用 `expire_all()` + `get()`：
        在异步 SQLAlchemy 里，对象一旦过期，访问属性会走**同步**的惰性
        加载路径（`state._load_expired`），而那里要发起 IO ——
        结果是直接抛：
            MissingGreenlet: greenlet_spawn has not been called;
            can't call await_only() here.
        `refresh()` 才是显式 `await` 的读库路径。

    为什么必须真的读库才能验证时区修复：
        `expire_on_commit=False`，所以 commit 后对象上留的还是 Python 侧
        的值（aware）。只有强制重新 SELECT，才能证明
        `process_result_value` 把时区补回来了。
    """
    await db_session.refresh(obj)
    return obj


async def _make_document(db_session: AsyncSession) -> Document:
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    doc = Document(
        filename="a.pdf",
        stored_path=f"uploads/{uuid4().hex}.pdf",
        content_type="application/pdf",
        size_bytes=1,
        checksum=uuid4().hex,
        uploaded_by=user.id,
    )
    db_session.add(doc)
    await db_session.commit()
    return doc


# ---------------------------------------------------------------------------
# 模型必须使用 AwareDateTime（防止有人改回 DateTime(timezone=True)）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("model", [User, Document])
@pytest.mark.parametrize("column", ["created_at", "updated_at"])
def test_model_timestamp_columns_use_aware_datetime(
    model: type, column: str
) -> None:
    """所有时间列都必须声明为 AwareDateTime。

    回归防护：改回 DateTime(timezone=True) 后，读出来会静默变成 naive，
    API 返回值少掉时区标记，前端显示差 8 小时 —— 全程不报错。
    """
    column_type = model.__table__.columns[column].type

    assert isinstance(column_type, AwareDateTime), (
        f"{model.__name__}.{column} 用的是 {type(column_type).__name__}，"
        f"必须是 AwareDateTime，否则读回来会丢掉时区"
    )


# ---------------------------------------------------------------------------
# 读回来的时间必须是 aware 且为 UTC
# ---------------------------------------------------------------------------
async def test_created_at_is_timezone_aware_after_read(
    db_session: AsyncSession,
) -> None:
    """从数据库读回来的时间必须带时区。"""
    doc = await _make_document(db_session)

    await _reload(db_session, doc)

    assert doc.created_at.tzinfo is not None, "时区在读库时丢失了"
    assert doc.created_at.utcoffset() == timezone.utc.utcoffset(None)


async def test_updated_at_is_timezone_aware_after_read(
    db_session: AsyncSession,
) -> None:
    doc = await _make_document(db_session)

    await _reload(db_session, doc)

    assert doc.updated_at.tzinfo is not None
    assert doc.updated_at.utcoffset() == timezone.utc.utcoffset(None)


async def test_user_timestamps_are_aware_after_read(db_session: AsyncSession) -> None:
    """Sprint 1 的 User 也一样 —— /auth/me 会返回这个值。"""
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()

    await _reload(db_session, user)

    assert user.created_at.tzinfo is not None
    assert user.updated_at.tzinfo is not None


# ---------------------------------------------------------------------------
# 与「刚生成的 aware 时间」比较（修复前会 TypeError）
# ---------------------------------------------------------------------------
async def test_can_compare_with_fresh_aware_datetime(
    db_session: AsyncSession,
) -> None:
    """库里读出的时间必须能和 datetime.now(timezone.utc) 比较。

    回归防护：这是修复前最直接的崩溃点 ——
        TypeError: can't compare offset-naive and offset-aware datetimes
    任何「记录时间 vs 当前时间」的逻辑（过期判断、超时检测）都会炸。
    """
    doc = await _make_document(db_session)

    await _reload(db_session, doc)

    assert doc.created_at < datetime.now(timezone.utc)
    assert doc.created_at <= doc.updated_at
    assert (datetime.now(timezone.utc) - doc.created_at).total_seconds() < 60


# ---------------------------------------------------------------------------
# API 序列化：前端真正收到的东西
# ---------------------------------------------------------------------------
async def test_isoformat_includes_utc_offset(db_session: AsyncSession) -> None:
    """序列化后必须带 +00:00，否则前端会按本地时间解析。

    回归防护：修复前是 "2026-09-25T15:37:37.480783"（无标记），
    前端 new Date(...) 当成本地时间，中国时区直接差 8 小时。
    """
    doc = await _make_document(db_session)

    await _reload(db_session, doc)
    serialized = doc.created_at.isoformat()

    assert serialized.endswith("+00:00"), f"缺少时区标记: {serialized}"


# ---------------------------------------------------------------------------
# 写入侧校验：拒绝 naive datetime
# ---------------------------------------------------------------------------
async def test_writing_naive_datetime_is_rejected(db_session: AsyncSession) -> None:
    """写入 naive datetime 必须报错，而不是静默当成 UTC。

    理由：naive 意味着「不知道这是哪个时区的时间」。静默假定 UTC
    会把一个明确的错误变成一条悄悄存错的数据 —— 以后完全查不出来。

    注意 SQLAlchemy 会把 ValueError 包装成 StatementError。
    """
    doc = await _make_document(db_session)

    doc.created_at = datetime.now()  # 故意不带时区

    with pytest.raises(StatementError, match="必须带时区"):
        await db_session.commit()
    await db_session.rollback()


async def test_writing_aware_datetime_is_accepted(
    db_session: AsyncSession,
) -> None:
    doc = await _make_document(db_session)
    new_time = datetime.now(timezone.utc)

    doc.created_at = new_time
    await db_session.commit()
    await _reload(db_session, doc)

    assert doc.created_at.tzinfo is not None


# ---------------------------------------------------------------------------
# onupdate 之后仍然是 aware
# ---------------------------------------------------------------------------
async def test_updated_at_stays_aware_after_onupdate(
    db_session: AsyncSession,
) -> None:
    """修改记录触发 onupdate 后，updated_at 仍必须是 aware。

    回归防护：如果时区补偿只在某一条路径上生效，这里就会暴露 ——
    而 onupdate 是后台任务最常触发的路径。
    """
    doc = await _make_document(db_session)
    await _reload(db_session, doc)
    before = doc.updated_at

    await asyncio.sleep(0.02)
    doc.status = "ready"
    await db_session.commit()
    await _reload(db_session, doc)

    assert doc.updated_at.tzinfo is not None
    assert doc.updated_at > before, "updated_at 应自动刷新"


# ---------------------------------------------------------------------------
# 记录一个事实：SQLite 存不了时区，所以必须靠 Python 侧补
# ---------------------------------------------------------------------------
async def test_database_itself_stores_no_timezone(db_session: AsyncSession) -> None:
    """数据库里存的是不带时区的字符串 —— 这是 SQLite/MySQL 的固有限制。

    这个测试不是在断言「应该如此」，而是把这个事实显式记录下来：
    时区信息**只存在于 Python 侧**。所以：
      - 任何绕过 ORM 直接读库的代码（原生 SQL、BI 工具）拿到的都是 UTC 裸值
      - 换数据库不会解决这个问题（MySQL 的 DATETIME 同样不存时区）
    """
    doc = await _make_document(db_session)

    result = await db_session.execute(
        text("SELECT created_at FROM documents WHERE id = :id"), {"id": doc.id}
    )
    raw = result.scalar_one()

    assert "+" not in str(raw), f"数据库里不该出现时区标记，实际: {raw}"
