"""User 模型的行为测试。

这些测试锁定的是「表设计意图」：字段约束、默认值、时间戳行为。
以后如果有人改模型时不小心破坏了这些约定，测试会立刻失败。
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

VALID_HASH = "$2b$12$" + "x" * 53  # 长度 60，模拟真实 bcrypt 哈希


@pytest_asyncio.fixture
async def session(db_session: AsyncSession) -> AsyncSession:
    """本文件沿用 session 这个名字，实际复用 conftest 里的共享 fixture。

    为什么不在这里自建引擎：两份重复的引擎创建代码 = 两份配置。
    实际上就因此漏掉过 `PRAGMA foreign_keys=ON`，导致测试环境与
    MySQL 生产环境的外键行为不一致。统一走 conftest，改一处全局生效。
    """
    return db_session


async def test_defaults_are_applied(session: AsyncSession) -> None:
    """只填必填字段时，其余应有合理默认值。"""
    user = User(username="zhangsan", password_hash=VALID_HASH)
    session.add(user)
    await session.commit()
    await session.refresh(user)

    assert user.id is not None  # 自增生效
    assert user.role == "employee"  # 新用户默认是普通员工
    assert user.is_active is True
    assert user.full_name is None
    assert user.email is None


async def test_timestamps_are_set_on_insert(session: AsyncSession) -> None:
    """插入时应自动填充 created_at 和 updated_at。"""
    user = User(username="lisi", password_hash=VALID_HASH)
    session.add(user)
    await session.commit()
    await session.refresh(user)

    assert user.created_at is not None
    assert user.updated_at is not None


async def test_updated_at_changes_but_created_at_does_not(session: AsyncSession) -> None:
    """修改记录时 updated_at 刷新，created_at 保持不变。

    这是 default / onupdate 的核心区别：
      default  -> 只在 INSERT 时生效
      onupdate -> 只在 UPDATE 时生效
    """
    user = User(username="wangwu", password_hash=VALID_HASH)
    session.add(user)
    await session.commit()
    await session.refresh(user)
    created_before = user.created_at
    updated_before = user.updated_at

    await asyncio.sleep(0.02)
    user.full_name = "王五"
    await session.commit()
    await session.refresh(user)

    assert user.created_at == created_before, "created_at 不应随修改而变化"
    assert user.updated_at > updated_before, "updated_at 应自动刷新"


async def test_username_must_be_unique(session: AsyncSession) -> None:
    """用户名唯一约束：防止重复注册。"""
    session.add(User(username="dup", password_hash=VALID_HASH))
    await session.commit()

    session.add(User(username="dup", password_hash=VALID_HASH))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_email_must_be_unique(session: AsyncSession) -> None:
    """邮箱唯一约束：避免同一邮箱注册多个账号。"""
    session.add(User(username="a", password_hash=VALID_HASH, email="same@corp.com"))
    await session.commit()

    session.add(User(username="b", password_hash=VALID_HASH, email="same@corp.com"))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_multiple_users_may_omit_email(session: AsyncSession) -> None:
    """邮箱可选：多个不填邮箱的用户不应互相冲突。

    SQL 标准中 NULL != NULL，所以唯一索引不会阻止多个 NULL 值。
    这个特性保证了「邮箱可选」和「邮箱唯一」可以共存。
    """
    session.add(User(username="no_mail_1", password_hash=VALID_HASH))
    session.add(User(username="no_mail_2", password_hash=VALID_HASH))
    await session.commit()  # 不应抛异常

    result = await session.execute(select(User).where(User.email.is_(None)))
    assert len(result.scalars().all()) == 2


async def test_password_hash_is_required(session: AsyncSession) -> None:
    """password_hash 必须由业务代码提供，缺失时立即失败。

    这体现了「快速失败」：如果给 password_hash 设了默认值（如空字符串），
    忘记赋值会静默产生一个永远无法登录的账号，问题要到用户投诉才暴露。
    """
    session.add(User(username="no_password"))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_password_hash_supports_bcrypt_length(session: AsyncSession) -> None:
    """字段长度必须容纳 bcrypt 的 60 字符哈希，不能截断。

    长度不足会导致哈希被静默截断，登录验证永远失败 —— 极难排查。
    """
    session.add(User(username="hashlen", password_hash=VALID_HASH))
    await session.commit()

    result = await session.execute(select(User).where(User.username == "hashlen"))
    stored = result.scalar_one().password_hash
    assert stored == VALID_HASH
    assert len(stored) == 60
