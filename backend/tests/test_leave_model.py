"""LeaveRequest 模型的行为测试。

重点覆盖：
    1. 默认值：新申请是 PENDING、days=0、reason=None
    2. 枚举：状态与假别的取值都能存读，且**取值互不重复**
       （假别枚举同时是工具参数的取值白名单 —— 重复会让白名单校验形同虚设）
    3. 外键：user_id 必须指向真实用户
    4. 日期：start/end 是日历日期
    5. repr
"""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import LeaveRequest, LeaveStatus, LeaveType
from app.models.user import User

VALID_HASH = "$2b$12$" + "x" * 53


async def _make_user(db_session: AsyncSession) -> User:
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _make_leave(db_session: AsyncSession, **overrides: object) -> LeaveRequest:
    user = overrides.pop("_user", None) or await _make_user(db_session)

    fields: dict[str, object] = {
        "user_id": user.id,  # type: ignore[union-attr]
        "leave_type": LeaveType.ANNUAL,
        "start_date": date(2026, 3, 2),
        "end_date": date(2026, 3, 4),
        "days": 3,
        "reason": "家庭事务",
    }
    fields.update(overrides)

    row = LeaveRequest(**fields)  # type: ignore[arg-type]
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------
async def test_defaults_are_applied(db_session: AsyncSession) -> None:
    """只填必填字段时，状态是 PENDING、天数为 0、事由为空。"""
    user = await _make_user(db_session)
    row = LeaveRequest(
        user_id=user.id,  # type: ignore[union-attr]
        start_date=date(2026, 5, 1),
        end_date=date(2026, 5, 1),
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)

    assert row.status == LeaveStatus.PENDING
    assert row.leave_type == LeaveType.ANNUAL
    assert row.days == 0
    assert row.reason is None


async def test_default_status_is_stored_as_plain_string(
    db_session: AsyncSession,
) -> None:
    """库里存的必须是 "pending"，而不是 "LeaveStatus.PENDING"。

    这是选 StrEnum 而非 (str, Enum) 的理由。
    """
    row = await _make_leave(db_session)

    result = await db_session.execute(
        select(LeaveRequest.status).where(LeaveRequest.id == row.id)
    )
    assert result.scalar_one() == "pending"


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", list(LeaveStatus))
async def test_every_status_roundtrips(
    db_session: AsyncSession, status: LeaveStatus
) -> None:
    """四种状态都能存进去、原样读出来。

    这四种状态直接决定"已用天数"算不算 —— 见 test 下方的过滤测试。
    """
    row = await _make_leave(db_session, status=status)

    result = await db_session.execute(
        select(LeaveRequest).where(LeaveRequest.id == row.id)
    )
    stored = result.scalar_one()

    assert stored.status == status
    assert stored.status == status.value


@pytest.mark.parametrize("leave_type", list(LeaveType))
async def test_every_leave_type_roundtrips(
    db_session: AsyncSession, leave_type: LeaveType
) -> None:
    """四种假别都能存读。这个枚举同时是工具参数的取值白名单。"""
    row = await _make_leave(db_session, leave_type=leave_type)

    result = await db_session.execute(
        select(LeaveRequest).where(LeaveRequest.id == row.id)
    )
    assert result.scalar_one().leave_type == leave_type.value


def test_status_values_are_distinct() -> None:
    """四个状态不能有重复取值（复制粘贴时很容易撞车）。"""
    values = [s.value for s in LeaveStatus]
    assert len(values) == len(set(values)) == 4


def test_leave_type_values_are_distinct() -> None:
    """四个假别不能重复。

    ⚠️ 这不只是洁癖：假别枚举会被当作工具参数的 enum 白名单用。
       取值重复意味着白名单里有两个相同项，模型传这个值时的校验失去意义。
    """
    values = [t.value for t in LeaveType]
    assert len(values) == len(set(values)) == 4


def test_leave_type_matches_corpus_vocabulary() -> None:
    """假别取值要能覆盖制度文档里出现的类别。

    evaluation/corpus 的三份制度文档讲了年假 / 病假 / 事假 / 加班调休，
    枚举写漏会导致"能问但查不到"。
    """
    values = {t.value for t in LeaveType}
    assert {"annual", "sick", "personal"} <= values


# ---------------------------------------------------------------------------
# 外键
# ---------------------------------------------------------------------------
async def test_user_id_must_reference_existing_user(db_session: AsyncSession) -> None:
    db_session.add(
        LeaveRequest(
            user_id=999_999,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 2),
            days=1,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


# ---------------------------------------------------------------------------
# 日期
# ---------------------------------------------------------------------------
async def test_dates_roundtrip_as_calendar_dates(db_session: AsyncSession) -> None:
    row = await _make_leave(
        db_session, start_date=date(2026, 2, 9), end_date=date(2026, 2, 13)
    )

    result = await db_session.execute(
        select(LeaveRequest).where(LeaveRequest.id == row.id)
    )
    stored = result.scalar_one()

    assert stored.start_date == date(2026, 2, 9)
    assert stored.end_date == date(2026, 2, 13)


async def test_reason_holds_long_text(db_session: AsyncSession) -> None:
    """reason 用 Text 而非 String(255)：请假事由可能很长，截断会丢关键信息。"""
    long_reason = "说明：" + "很长的理由" * 200
    row = await _make_leave(db_session, reason=long_reason)

    result = await db_session.execute(
        select(LeaveRequest.reason).where(LeaveRequest.id == row.id)
    )
    assert result.scalar_one() == long_reason


# ---------------------------------------------------------------------------
# 已用天数的过滤语义（本 Sprint 最容易写错的地方）
# ---------------------------------------------------------------------------
async def test_only_approved_counts_toward_days_used(db_session: AsyncSession) -> None:
    """「已用年假」只能算 approved 的记录。

    ⚠️ 这是 Sprint 4 最容易写错、也最容易被测试漏掉的一处：
       把 pending 算进去 -> 用户看到"已用 8 天"，而实际只批了 5 天；
       把 rejected 算进去 -> 被驳回的申请也占了额度。

    这里用一条聚合查询锁定过滤条件，Step 4.3 的 LeaveRepository
    必须实现成同样的语义。
    """
    from sqlalchemy import func

    user = await _make_user(db_session)
    counts = {
        LeaveStatus.APPROVED: 5,
        LeaveStatus.PENDING: 2,
        LeaveStatus.REJECTED: 3,
        LeaveStatus.CANCELLED: 1,
    }
    for status, days in counts.items():
        await _make_leave(
            db_session, _user=user, status=status, days=days, leave_type=LeaveType.ANNUAL
        )

    result = await db_session.execute(
        select(func.coalesce(func.sum(LeaveRequest.days), 0)).where(
            LeaveRequest.user_id == user.id,  # type: ignore[union-attr]
            LeaveRequest.leave_type == LeaveType.ANNUAL,
            LeaveRequest.status == LeaveStatus.APPROVED,
        )
    )

    assert result.scalar_one() == 5, "只应统计 approved 的 5 天"


async def test_other_leave_types_do_not_count_toward_annual(
    db_session: AsyncSession,
) -> None:
    """病假 / 事假不能算进年假已用。"""
    from sqlalchemy import func

    user = await _make_user(db_session)
    await _make_leave(
        db_session, _user=user, leave_type=LeaveType.ANNUAL, status=LeaveStatus.APPROVED, days=4
    )
    await _make_leave(
        db_session, _user=user, leave_type=LeaveType.SICK, status=LeaveStatus.APPROVED, days=7
    )

    result = await db_session.execute(
        select(func.coalesce(func.sum(LeaveRequest.days), 0)).where(
            LeaveRequest.user_id == user.id,  # type: ignore[union-attr]
            LeaveRequest.leave_type == LeaveType.ANNUAL,
            LeaveRequest.status == LeaveStatus.APPROVED,
        )
    )

    assert result.scalar_one() == 4


async def test_other_users_do_not_count(db_session: AsyncSession) -> None:
    """别人的请假不能算进我的已用 —— 对应越权测试的前置条件。"""
    from sqlalchemy import func

    me = await _make_user(db_session)
    other = await _make_user(db_session)
    await _make_leave(db_session, _user=me, status=LeaveStatus.APPROVED, days=3)
    await _make_leave(db_session, _user=other, status=LeaveStatus.APPROVED, days=9)

    result = await db_session.execute(
        select(func.coalesce(func.sum(LeaveRequest.days), 0)).where(
            LeaveRequest.user_id == me.id,  # type: ignore[union-attr]
            LeaveRequest.status == LeaveStatus.APPROVED,
        )
    )

    assert result.scalar_one() == 3


# ---------------------------------------------------------------------------
# repr
# ---------------------------------------------------------------------------
async def test_repr_distinguishes_requests(db_session: AsyncSession) -> None:
    first = await _make_leave(db_session, start_date=date(2026, 1, 5))
    second = await _make_leave(db_session, start_date=date(2026, 6, 5))

    assert repr(first) != repr(second)
    assert "2026-01-05" in repr(first)
