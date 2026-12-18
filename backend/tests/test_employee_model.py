"""Employee 模型的行为测试。

重点覆盖表设计的**意图**（而不只是字段存在）：
    1. 1:1 约束：user_id 唯一 —— 一个用户不能有两条档案
    2. employee_no 唯一
    3. 外键：user_id 必须指向真实用户
    4. 只存额度、不算余额：annual_leave_total 是普通字段，默认 0
    5. 时间戳带时区（AwareDateTime，不是裸 DateTime）
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.user import User

VALID_HASH = "$2b$12$" + "x" * 53


async def _make_user(db_session: AsyncSession) -> User:
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _make_employee(db_session: AsyncSession, **overrides: object) -> Employee:
    """建一条员工档案。默认值都合法，overrides 只覆盖关心的字段。"""
    user = overrides.pop("_user", None) or await _make_user(db_session)

    fields: dict[str, object] = {
        "user_id": user.id,  # type: ignore[union-attr]
        "employee_no": f"E{uuid4().hex[:8].upper()}",
        "department": "技术部",
        "position": "后端工程师",
        "hire_date": date(2023, 3, 1),
        "annual_leave_total": 10,
    }
    fields.update(overrides)

    emp = Employee(**fields)  # type: ignore[arg-type]
    db_session.add(emp)
    await db_session.commit()
    await db_session.refresh(emp)
    return emp


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------
async def test_defaults_are_applied(db_session: AsyncSession) -> None:
    """只填必填字段时，department / position 为空串、年假额度为 0。"""
    user = await _make_user(db_session)
    emp = Employee(
        user_id=user.id,  # type: ignore[union-attr]
        employee_no=f"E{uuid4().hex[:6].upper()}",
        hire_date=date(2024, 1, 15),
    )
    db_session.add(emp)
    await db_session.commit()
    await db_session.refresh(emp)

    assert emp.department == ""
    assert emp.position == ""
    assert emp.annual_leave_total == 0


async def test_annual_leave_total_is_a_plain_stored_field(
    db_session: AsyncSession,
) -> None:
    """年假额度是**存下来的值**，不是从别处推导的。

    这是设计决定（sprint4_design 3.3 ②）：额度存库、已用靠聚合。
    如果哪天有人加了 annual_leave_used / annual_leave_balance 冗余字段，
    这个测试会通过但下面的"没有余额字段"断言会失败 —— 那正是提醒他
    去读一遍 3.3 ② 的理由。
    """
    emp = await _make_employee(db_session, annual_leave_total=15)

    result = await db_session.execute(select(Employee).where(Employee.id == emp.id))
    assert result.scalar_one().annual_leave_total == 15

    column_names = {c.name for c in Employee.__table__.columns}
    assert "annual_leave_used" not in column_names, "已用天数应当靠聚合算，不该有冗余列"
    assert "annual_leave_balance" not in column_names, "余额同理，不该有冗余列"


# ---------------------------------------------------------------------------
# 1:1 约束
# ---------------------------------------------------------------------------
async def test_user_id_must_be_unique(db_session: AsyncSession) -> None:
    """一个用户不能有两条员工档案。

    不加 unique 的话，工具里 get_by_user_id 取到哪条不确定、
    聚合结果还会翻倍 —— 而且不报错，是最难发现的一类问题。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, _user=user)

    db_session.add(
        Employee(
            user_id=user.id,  # type: ignore[union-attr]
            employee_no=f"E{uuid4().hex[:6].upper()}",  # 工号不同，只有 user_id 重复
            hire_date=date(2024, 1, 1),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_employee_no_must_be_unique(db_session: AsyncSession) -> None:
    """工号唯一 —— 两个不同的人不能共用工号。"""
    no = f"E{uuid4().hex[:8].upper()}"
    await _make_employee(db_session, employee_no=no)

    db_session.add(
        Employee(
            user_id=(await _make_user(db_session)).id,  # type: ignore[union-attr]
            employee_no=no,  # 重复
            hire_date=date(2024, 1, 1),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


# ---------------------------------------------------------------------------
# 外键
# ---------------------------------------------------------------------------
async def test_user_id_must_reference_existing_user(db_session: AsyncSession) -> None:
    """不能给不存在的用户挂档案。

    依赖 core/db.py 的 enable_sqlite_foreign_keys() ——
    SQLite 默认 `PRAGMA foreign_keys=OFF`，那时这条会静默成功。
    """
    db_session.add(
        Employee(
            user_id=999_999,  # 不存在
            employee_no=f"E{uuid4().hex[:6].upper()}",
            hire_date=date(2024, 1, 1),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


# ---------------------------------------------------------------------------
# 日期与时间戳
# ---------------------------------------------------------------------------
async def test_hire_date_roundtrips_as_calendar_date(db_session: AsyncSession) -> None:
    """hire_date 是日历日期（date），不带时分秒。

    用 Date 而非 DateTime 的理由：它是"哪一天"这种日历概念，
    带时分秒只会带来"23:59 算不算当天"这类无意义的歧义。
    """
    emp = await _make_employee(db_session, hire_date=date(2021, 7, 20))

    result = await db_session.execute(select(Employee).where(Employee.id == emp.id))
    stored = result.scalar_one().hire_date

    assert stored == date(2021, 7, 20)
    assert not isinstance(stored, datetime), "不应变成 datetime"


async def test_timestamps_are_timezone_aware(db_session: AsyncSession) -> None:
    """created_at / updated_at 必须带时区。

    回归防护：SQLite / MySQL 都不保存时区，直接用 DateTime(timezone=True)
    会读回来变成 naive，接口返回的时间会比本地时间差 8 小时，且不报错。
    core/db.py 的 AwareDateTime 专门解决这个，本测试锁定它。
    """
    emp = await _make_employee(db_session)

    assert emp.created_at.tzinfo is not None, "created_at 丢了时区"
    assert emp.updated_at.tzinfo is not None, "updated_at 丢了时区"


async def test_updated_at_changes_but_created_at_does_not(
    db_session: AsyncSession,
) -> None:
    emp = await _make_employee(db_session)
    created_before, updated_before = emp.created_at, emp.updated_at

    await asyncio.sleep(0.02)
    emp.annual_leave_total = 20
    await db_session.commit()
    await db_session.refresh(emp)

    assert emp.created_at == created_before
    assert emp.updated_at > updated_before


async def test_stored_timestamp_is_utc_text(db_session: AsyncSession) -> None:
    """落库的值应当是 UTC 语义（与代码里 datetime.now(timezone.utc) 一致）。"""
    emp = await _make_employee(db_session)

    result = await db_session.execute(
        text("SELECT created_at FROM employees WHERE id = :id"), {"id": emp.id}
    )
    raw = result.scalar_one()

    assert raw is not None
    # SQLite 存成无偏移量的字符串，所以只能断言"值接近当前 UTC 时间"
    parsed = datetime.fromisoformat(str(raw).replace("Z", "")).replace(tzinfo=timezone.utc)
    delta = abs((datetime.now(timezone.utc) - parsed).total_seconds())
    assert delta < 300, f"落库时间与当前 UTC 相差 {delta:.0f} 秒，可能是本地时间被当成了 UTC"


# ---------------------------------------------------------------------------
# repr
# ---------------------------------------------------------------------------
async def test_repr_distinguishes_employees(db_session: AsyncSession) -> None:
    """repr 要能区分不同的人（否则日志里完全无法定位）。"""
    first = await _make_employee(db_session, department="技术部")
    second = await _make_employee(db_session, department="财务部")

    assert repr(first) != repr(second)
    assert str(first.id) in repr(first)
    assert "技术部" in repr(first)
