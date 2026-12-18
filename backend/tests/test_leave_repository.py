"""LeaveRepository 的行为测试。

这个文件测的是**会展示给用户的数字**。「已用年假」算错一次，
用户就会怀疑整个系统 —— 而且算错的三种方式都**不会报错**：
    1. 把 pending / rejected / cancelled 也算进已用
    2. 把病假 / 事假也算进年假
    3. 把去年（或别人）的记录算进来

所以每一类都单独测，并且覆盖"零记录"这个边界。
"""

from __future__ import annotations

from datetime import date
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import LeaveRequest, LeaveStatus, LeaveType
from app.models.user import User
from app.repositories.leave_repository import LeaveRepository

VALID_HASH = "$2b$12$" + "x" * 53
YEAR = 2026


async def _make_user(db_session: AsyncSession) -> User:
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _add_leave(
    db_session: AsyncSession,
    user: User,
    *,
    days: int,
    leave_type: LeaveType = LeaveType.ANNUAL,
    status: LeaveStatus = LeaveStatus.APPROVED,
    start: date | None = None,
) -> LeaveRequest:
    start = start or date(YEAR, 5, 6)
    return await LeaveRepository(db_session).create(
        user_id=user.id,  # type: ignore[union-attr]
        leave_type=leave_type,
        status=status,
        start_date=start,
        end_date=start,
        days=days,
    )


# ---------------------------------------------------------------------------
# sum_approved_days —— 零记录边界（coalesce 的作用）
# ---------------------------------------------------------------------------
async def test_returns_zero_when_no_records(db_session: AsyncSession) -> None:
    """没有任何记录时返回 **0**，不是 None。

    ⚠️ 这条是本文件最重要的测试之一：
        SQL 的 SUM 在无匹配行时返回 **NULL**，不是 0。
        少了 func.coalesce(..., 0)，上层会拿到 None，
        然后 `total - None` 直接抛 TypeError —— 而且只在
        "这个人今年没请过假"这种**最常见**的情况下触发。
    """
    user = await _make_user(db_session)

    used = await LeaveRepository(db_session).sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 0
    assert used is not None


# ---------------------------------------------------------------------------
# 只算 approved
# ---------------------------------------------------------------------------
async def test_only_approved_is_counted(db_session: AsyncSession) -> None:
    """四种状态各造一条，只有 approved 的那条算数。"""
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=5, status=LeaveStatus.APPROVED)
    await _add_leave(db_session, user, days=2, status=LeaveStatus.PENDING)
    await _add_leave(db_session, user, days=3, status=LeaveStatus.REJECTED)
    await _add_leave(db_session, user, days=1, status=LeaveStatus.CANCELLED)

    used = await LeaveRepository(db_session).sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 5, "只应统计 approved 的 5 天，其余三种状态都不算"


async def test_pending_alone_counts_as_zero(db_session: AsyncSession) -> None:
    """只有待审批记录时，已用是 0（还没批下来不能算占额度）。"""
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=4, status=LeaveStatus.PENDING)

    used = await LeaveRepository(db_session).sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 0


# ---------------------------------------------------------------------------
# 假别隔离
# ---------------------------------------------------------------------------
async def test_other_leave_types_are_not_counted(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=3, leave_type=LeaveType.ANNUAL)
    await _add_leave(db_session, user, days=7, leave_type=LeaveType.SICK)
    await _add_leave(db_session, user, days=2, leave_type=LeaveType.PERSONAL)

    repo = LeaveRepository(db_session)
    assert await repo.sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    ) == 3
    assert await repo.sum_approved_days(
        user.id, LeaveType.SICK, year=YEAR  # type: ignore[union-attr]
    ) == 7


# ---------------------------------------------------------------------------
# 用户隔离（越权防护的数据层前提）
# ---------------------------------------------------------------------------
async def test_other_users_are_not_counted(db_session: AsyncSession) -> None:
    me = await _make_user(db_session)
    other = await _make_user(db_session)
    await _add_leave(db_session, me, days=3)
    await _add_leave(db_session, other, days=9)

    used = await LeaveRepository(db_session).sum_approved_days(
        me.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 3, "绝不能把别人的请假算进来"


# ---------------------------------------------------------------------------
# 年度边界
# ---------------------------------------------------------------------------
async def test_previous_year_is_excluded(db_session: AsyncSession) -> None:
    """去年的已批准年假不能算进今年。"""
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=6, start=date(YEAR - 1, 8, 1))
    await _add_leave(db_session, user, days=2, start=date(YEAR, 3, 1))

    used = await LeaveRepository(db_session).sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 2


async def test_next_year_is_excluded(db_session: AsyncSession) -> None:
    """明年的记录（比如提前请好的假）也不能算进今年。"""
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=4, start=date(YEAR + 1, 1, 5))

    used = await LeaveRepository(db_session).sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 0


async def test_year_boundary_days_are_inclusive(db_session: AsyncSession) -> None:
    """1 月 1 日和 12 月 31 日都算在当年内（边界包含）。"""
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=1, start=date(YEAR, 1, 1))
    await _add_leave(db_session, user, days=2, start=date(YEAR, 12, 31))

    used = await LeaveRepository(db_session).sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )

    assert used == 3, "两个边界日都应计入"


async def test_cross_year_leave_is_attributed_by_start_date(
    db_session: AsyncSession,
) -> None:
    """跨年请假按 **start_date 的年份**整体归属，不拆分。

    这是 Sprint 4 的简化决定（见 LeaveRepository 的注释）。
    锁定它，是为了让将来真要改成"按天拆分"时是**故意改**，
    而不是有人无意中改了却没发现。
    """
    user = await _make_user(db_session)
    # 从 12 月 30 日请到次年 1 月 2 日，共 4 天，起始年在 YEAR
    await LeaveRepository(db_session).create(
        user_id=user.id,  # type: ignore[union-attr]
        leave_type=LeaveType.ANNUAL,
        status=LeaveStatus.APPROVED,
        start_date=date(YEAR, 12, 30),
        end_date=date(YEAR + 1, 1, 2),
        days=4,
    )
    repo = LeaveRepository(db_session)

    this_year = await repo.sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR  # type: ignore[union-attr]
    )
    next_year = await repo.sum_approved_days(
        user.id, LeaveType.ANNUAL, year=YEAR + 1  # type: ignore[union-attr]
    )

    assert this_year == 4, "按 start_date 归属，全部算在起始年"
    assert next_year == 0, "不拆分到次年"


# ---------------------------------------------------------------------------
# list_by_user
# ---------------------------------------------------------------------------
async def test_list_by_user_returns_only_that_user(db_session: AsyncSession) -> None:
    me = await _make_user(db_session)
    other = await _make_user(db_session)
    await _add_leave(db_session, me, days=1)
    await _add_leave(db_session, other, days=1)

    rows = await LeaveRepository(db_session).list_by_user(me.id)  # type: ignore[union-attr]

    assert len(rows) == 1
    assert all(r.user_id == me.id for r in rows)


async def test_list_by_user_is_most_recent_first(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=1, start=date(YEAR, 1, 10))
    await _add_leave(db_session, user, days=1, start=date(YEAR, 11, 10))
    await _add_leave(db_session, user, days=1, start=date(YEAR, 6, 10))

    rows = await LeaveRepository(db_session).list_by_user(user.id)  # type: ignore[union-attr]

    starts = [r.start_date for r in rows]
    assert starts == sorted(starts, reverse=True), "最近的在前"


async def test_list_by_user_filters(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _add_leave(db_session, user, days=1, leave_type=LeaveType.ANNUAL)
    await _add_leave(db_session, user, days=1, leave_type=LeaveType.SICK)
    await _add_leave(db_session, user, days=1, status=LeaveStatus.PENDING)
    await _add_leave(db_session, user, days=1, start=date(YEAR - 1, 5, 6))

    repo = LeaveRepository(db_session)
    uid = user.id  # type: ignore[union-attr]

    assert len(await repo.list_by_user(uid, leave_type=LeaveType.ANNUAL)) == 3
    assert len(await repo.list_by_user(uid, status=LeaveStatus.PENDING)) == 1
    assert len(await repo.list_by_user(uid, year=YEAR)) == 3
    assert len(await repo.list_by_user(uid, year=YEAR - 1)) == 1


async def test_list_by_user_respects_limit(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    for month in range(1, 6):
        await _add_leave(db_session, user, days=1, start=date(YEAR, month, 1))

    rows = await LeaveRepository(db_session).list_by_user(user.id, limit=2)  # type: ignore[union-attr]

    assert len(rows) == 2


# ---------------------------------------------------------------------------
# count_for_user
# ---------------------------------------------------------------------------
async def test_count_for_user(db_session: AsyncSession) -> None:
    repo = LeaveRepository(db_session)
    user = await _make_user(db_session)

    assert await repo.count_for_user(user.id) == 0  # type: ignore[union-attr]
    await _add_leave(db_session, user, days=1)
    await _add_leave(db_session, user, days=1)
    assert await repo.count_for_user(user.id) == 2  # type: ignore[union-attr]
