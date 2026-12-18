"""Leave 工具（`query_my_leave_records`）的测试。

⚠️ 这是本 Sprint 的**安全底线**。两类断言最重要：

    1. **越权**：用 A 的身份调用，绝不能出现 B 的请假数据
    2. **"已用天数"的过滤语义**：只算已批准，跨年按开始日期归属

第 2 类错法的共同点是**不报错**：用户看到"已用 8 天"而实际只批了 5 天，
或者别人的请假被算进自己的余额 —— 而系统一切正常。
"""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.base import ToolContext
from app.agent.tools.leave import RECORD_LIMIT, LeaveQueryTool
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest, LeaveStatus, LeaveType
from app.models.user import User
from app.repositories.employee_repository import EmployeeRepository
from app.repositories.leave_repository import LeaveRepository

# ⚠️ 故意用**不是 1** 的项目 id：用 1 的话「写死成 1」的变异也能通过，
#    测试看起来在验证隔离、实际什么也没验证（Sprint 4 踩过同样的坑）。
PROJECT_ID = 42

VALID_HASH = "$2b$12$" + "x" * 53
YEAR = 2026


async def _make_user(db_session: AsyncSession, username: str | None = None) -> User:
    user = User(username=username or f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _make_employee(
    db_session: AsyncSession, user: User, quota: int = 10
) -> Employee:
    return await EmployeeRepository(db_session).create(
        user_id=user.id,
        employee_no=f"E{uuid4().hex[:6].upper()}",
        department="技术部",
        position="工程师",
        hire_date=date(2021, 1, 1),
        annual_leave_total=quota,
    )


async def _leave(
    db_session: AsyncSession,
    user: User,
    *,
    days: int = 1,
    leave_type: LeaveType = LeaveType.ANNUAL,
    status: LeaveStatus = LeaveStatus.APPROVED,
    start: date | None = None,
    reason: str | None = "事由",
) -> LeaveRequest:
    start = start or date(YEAR, 5, 6)
    return await LeaveRepository(db_session).create(
        user_id=user.id,
        leave_type=leave_type,
        status=status,
        start_date=start,
        end_date=start,
        days=days,
        reason=reason,
    )


def _tool(db_session: AsyncSession, today: date | None = None) -> LeaveQueryTool:
    return LeaveQueryTool(
        leave_repo=LeaveRepository(db_session),
        employee_repo=EmployeeRepository(db_session),
        today=today,
    )


def _ctx(user: User, db_session: AsyncSession) -> ToolContext:
    return ToolContext(user_id=user.id, db=db_session, project_id=PROJECT_ID)


async def _caller_and_other(db_session: AsyncSession) -> tuple[User, User]:
    """造两个用户，并**保证调用者不是 id=1**。

    ⚠️ 理由同 test_tool_employee.py：调用者若是 id=1，
       "把身份写死成 1" 的错误会照样通过 ——
       变异测试实测抓到过这个假绿（见 sprint4_design Step 4.7）。
    """
    await _make_user(db_session)  # 占位，确保 id=1 已被别人占用
    caller = await _make_user(db_session)
    other = await _make_user(db_session)

    assert caller.id != 1 and other.id != 1, (
        "调用者不能是 id=1，否则「身份写死成 1」的错误无法被这组测试发现"
    )
    return caller, other


# ---------------------------------------------------------------------------
# 安全：参数表与身份来源
# ---------------------------------------------------------------------------
def test_parameters_have_no_identity_field() -> None:
    """参数表里只有"过滤条件"，没有"查谁"。"""
    props = LeaveQueryTool.parameters["properties"]

    assert set(props) == {"leave_type", "status", "year"}
    for forbidden in ("user_id", "user", "employee_id", "employee_no"):
        assert forbidden not in props


def test_parameters_declare_enums_as_whitelists() -> None:
    """假别/状态参数的取值必须是**白名单**（3.4 规则 ③）。

    不写 enum 的话，模型传个非法值会静默变成"查不到" ——
    而"查不到"在业务上是合法结果，所以这个错误永远发现不了。
    """
    props = LeaveQueryTool.parameters["properties"]

    assert props["leave_type"]["enum"] == [t.value for t in LeaveType]
    assert props["status"]["enum"] == [s.value for s in LeaveStatus]


def test_parameters_reject_extra_properties() -> None:
    assert LeaveQueryTool.parameters["additionalProperties"] is False


async def test_ignores_injected_user_id_in_args(db_session: AsyncSession) -> None:
    """⚠️ 模型硬塞 user_id 也不生效（模拟 prompt injection 成功）。"""
    me, other = await _caller_and_other(db_session)
    await _make_employee(db_session, me)
    await _leave(db_session, me, days=3, reason="我的年假")
    await _leave(db_session, other, days=9, reason="别人的年假")

    result = await _tool(db_session).run(
        {"user_id": other.id, "year": YEAR}, _ctx(me, db_session)
    )

    assert "我的年假" in result.content
    assert "别人的年假" not in result.content


async def test_only_callers_data_is_returned(db_session: AsyncSession) -> None:
    """两个用户各有记录，A 调用拿到"已用 3 天"而不是"已用 12 天"。

    ⚠️ 调用者特意不是 id=1 —— 否则"已用天数统计的是 id=1 的数据"
       这个错误会照样通过（变异测试实测抓到过）。
    """
    a, b = await _caller_and_other(db_session)
    await _make_employee(db_session, a, quota=10)
    await _make_employee(db_session, b, quota=10)
    await _leave(db_session, a, days=3, leave_type=LeaveType.ANNUAL)
    await _leave(db_session, b, days=9, leave_type=LeaveType.ANNUAL)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(a, db_session))

    assert result.meta["used_days"]["annual"] == 3
    assert "剩余 7 天" in result.content
    assert "9 天" not in result.content


# ---------------------------------------------------------------------------
# 已用天数的过滤语义（本文件最重要的一组）
# ---------------------------------------------------------------------------
async def test_only_approved_counts_toward_used_days(db_session: AsyncSession) -> None:
    """四种状态各一条，只有 approved 计入已用。

    把 pending 算进去 -> 用户看到"已用 8 天"而实际只批了 5 天。
    把 rejected/cancelled 算进去 -> 没批的假也占了额度。
    两种都不会报错。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)
    await _leave(db_session, user, days=5, status=LeaveStatus.APPROVED)
    await _leave(db_session, user, days=2, status=LeaveStatus.PENDING)
    await _leave(db_session, user, days=3, status=LeaveStatus.REJECTED)
    await _leave(db_session, user, days=1, status=LeaveStatus.CANCELLED)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert result.meta["used_days"]["annual"] == 5
    assert "已用 5 天" in result.content
    assert "剩余 5 天" in result.content


async def test_other_leave_types_do_not_count_toward_annual(
    db_session: AsyncSession,
) -> None:
    """病假/事假不能占年假额度。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)
    await _leave(db_session, user, days=4, leave_type=LeaveType.ANNUAL)
    await _leave(db_session, user, days=7, leave_type=LeaveType.SICK)
    await _leave(db_session, user, days=2, leave_type=LeaveType.PERSONAL)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert result.meta["used_days"]["annual"] == 4
    assert result.meta["used_days"]["sick"] == 7
    assert "剩余 6 天" in result.content


async def test_previous_year_is_excluded(db_session: AsyncSession) -> None:
    """去年的已批准请假不能算进今年。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)
    await _leave(db_session, user, days=6, start=date(YEAR - 1, 8, 1))
    await _leave(db_session, user, days=2, start=date(YEAR, 3, 1))

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert result.meta["used_days"]["annual"] == 2


async def test_explicit_other_year_can_be_queried(db_session: AsyncSession) -> None:
    """指定年份时要能查到那一年（说明年份过滤是双向的，不是"只挡过去"）。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)
    await _leave(db_session, user, days=6, start=date(YEAR - 1, 8, 1))

    result = await _tool(db_session).run({"year": YEAR - 1}, _ctx(user, db_session))

    assert result.meta["used_days"]["annual"] == 6


async def test_cross_year_leave_is_attributed_by_start_date(
    db_session: AsyncSession,
) -> None:
    """跨年请假按开始日期整体归属，不拆分（3.3 的简化决定）。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)
    await LeaveRepository(db_session).create(
        user_id=user.id,
        leave_type=LeaveType.ANNUAL,
        status=LeaveStatus.APPROVED,
        start_date=date(YEAR, 12, 30),
        end_date=date(YEAR + 1, 1, 2),
        days=4,
    )
    tool = _tool(db_session)

    this_year = await tool.run({"year": YEAR}, _ctx(user, db_session))
    next_year = await tool.run({"year": YEAR + 1}, _ctx(user, db_session))

    assert this_year.meta["used_days"]["annual"] == 4
    assert next_year.meta["used_days"]["annual"] == 0


async def test_year_defaults_to_current_year(db_session: AsyncSession) -> None:
    """不传 year 时用"今年"（注入 today 让断言不依赖真实日期）。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)
    await _leave(db_session, user, days=3, start=date(YEAR, 6, 1))

    result = await _tool(db_session, today=date(YEAR, 9, 9)).run(
        {}, _ctx(user, db_session)
    )

    assert result.meta["year"] == YEAR
    assert result.meta["used_days"]["annual"] == 3
    assert f"{YEAR} 年度" in result.content


# ---------------------------------------------------------------------------
# 剩余天数的计算（必须在代码里算，不能靠模型）
# ---------------------------------------------------------------------------
async def test_remaining_is_computed_in_code(db_session: AsyncSession) -> None:
    """⚠️ "剩余"由工具直接给出结论。

    让模型拿额度减已用的话，它可能算错，也可能把 pending 也算进去 ——
    而那是业务规则，不该由它临场判断。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=15)
    await _leave(db_session, user, days=4, status=LeaveStatus.APPROVED)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert "额度 15 天" in result.content
    assert "已用 4 天" in result.content
    assert "剩余 11 天" in result.content


async def test_remaining_can_be_negative_and_that_is_shown(
    db_session: AsyncSession,
) -> None:
    """超额请假时剩余是负数 —— 如实显示，不要把它截成 0。

    截成 0 会掩盖"批了超过额度的假"这个值得注意的情况。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=3)
    await _leave(db_session, user, days=5, status=LeaveStatus.APPROVED)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert "剩余 -2 天" in result.content


# ---------------------------------------------------------------------------
# 查不到 ≠ 出错（3.4 规则 ②）
# ---------------------------------------------------------------------------
async def test_no_records_is_not_an_error(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _make_employee(db_session, user)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert result.ok is True
    assert "没有符合条件" in result.content
    assert result.meta["used_days"]["annual"] == 0


async def test_missing_employee_profile_still_returns_used_days(
    db_session: AsyncSession,
) -> None:
    """没有员工档案时**仍然**返回已用天数，只是算不出剩余。

    直接报"查不到"会丢掉已经能查到的信息 ——
    而"已用 3 天"仍然是有用的答案。
    """
    user = await _make_user(db_session)  # 故意不建 Employee
    await _leave(db_session, user, days=3)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert result.ok is True
    assert "已用 3 天" in result.content
    assert "额度未知" in result.content
    assert result.meta["annual_quota"] is None


# ---------------------------------------------------------------------------
# 参数校验（枚举白名单 / 年份范围）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["holiday", "", "annual'; DROP TABLE--"])
async def test_invalid_leave_type_is_rejected(
    bad: str, db_session: AsyncSession
) -> None:
    """非法假别被拒，且**不发起任何查询**。

    被放过的话，查询会静默返回空结果 —— 而"查不到"是合法结果，
    所以这个 bug 永远发现不了，只表现为"这功能有时候不好使"。

    ⚠️ 注意 `"ANNUAL "`（带空格大写）**不在**这个列表里：
       它归一化后是合法值，属于下面那条"大小写不敏感"的测试。
       我第一版把它写进了非法列表，结果测试失败 —— 是测试写错了，不是代码错。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    await _leave(db_session, user, days=3)

    result = await _tool(db_session).run(
        {"leave_type": bad, "year": YEAR}, _ctx(user, db_session)
    )

    assert result.ok is False
    assert "leave_type" in result.content


async def test_valid_leave_type_is_case_insensitive(db_session: AsyncSession) -> None:
    """大小写/空格归一化 —— 模型常写成 "Annual" 或 " annual "。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    await _leave(db_session, user, days=3, leave_type=LeaveType.ANNUAL)
    await _leave(db_session, user, days=5, leave_type=LeaveType.SICK)

    result = await _tool(db_session).run(
        {"leave_type": "  ANNUAL ", "year": YEAR}, _ctx(user, db_session)
    )

    assert result.ok is True
    assert result.meta["used_days"] == {"annual": 3}, "只应汇总年假"


@pytest.mark.parametrize("bad", ["unknown", "done", "审批中"])
async def test_invalid_status_is_rejected(bad: str, db_session: AsyncSession) -> None:
    """非法状态被拒。

    ⚠️ 不要把 `"APPROVED"`（大写）放进来 —— 它归一化后是合法值。
       （我第一版就是这么写的，测试失败是测试错，不是代码错。）
    """
    user = await _make_user(db_session)

    result = await _tool(db_session).run({"status": bad}, _ctx(user, db_session))

    assert result.ok is False
    assert "status" in result.content


async def test_valid_status_is_case_insensitive(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    await _leave(db_session, user, days=1, status=LeaveStatus.PENDING)

    result = await _tool(db_session).run(
        {"status": " PENDING ", "year": YEAR}, _ctx(user, db_session)
    )

    assert result.ok is True
    assert result.meta["records"] == 1


@pytest.mark.parametrize("bad", [1999, 2101, 0, -5])
async def test_year_out_of_range_is_rejected(
    bad: int, db_session: AsyncSession
) -> None:
    user = await _make_user(db_session)

    result = await _tool(db_session).run({"year": bad}, _ctx(user, db_session))

    assert result.ok is False
    assert "year" in result.content


@pytest.mark.parametrize("bad", ["2026", 2026.0, True])
async def test_non_integer_year_is_rejected(bad: object, db_session: AsyncSession) -> None:
    """`True` 也在列表里：bool 是 int 的子类，不显式排除会被当成 1。"""
    user = await _make_user(db_session)

    result = await _tool(db_session).run({"year": bad}, _ctx(user, db_session))

    assert result.ok is False


# ---------------------------------------------------------------------------
# 过滤与展示
# ---------------------------------------------------------------------------
async def test_status_filter_applies_to_records(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    await _leave(db_session, user, days=1, status=LeaveStatus.APPROVED)
    await _leave(db_session, user, days=1, status=LeaveStatus.PENDING)
    await _leave(db_session, user, days=1, status=LeaveStatus.REJECTED)

    result = await _tool(db_session).run(
        {"status": "pending", "year": YEAR}, _ctx(user, db_session)
    )

    assert result.meta["records"] == 1
    assert "[待审批]" in result.content
    assert "[已批准]" not in result.content


async def test_records_show_dates_type_days_and_status(
    db_session: AsyncSession,
) -> None:
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    await _leave(
        db_session,
        user,
        days=3,
        leave_type=LeaveType.ANNUAL,
        status=LeaveStatus.APPROVED,
        start=date(YEAR, 4, 8),
        reason="年假出行",
    )

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert "2026-04-08" in result.content
    assert "年假" in result.content
    assert "3 天" in result.content
    assert "[已批准]" in result.content
    assert "年假出行" in result.content


async def test_record_list_is_capped(db_session: AsyncSession) -> None:
    """记录太多时只显示前 N 条并注明 —— 结果会进模型上下文，不设上限会撑爆。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    for i in range(RECORD_LIMIT + 5):
        await _leave(db_session, user, days=1, start=date(YEAR, 1, 1 + (i % 27)))

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert result.meta["records"] == RECORD_LIMIT
    assert "仅显示" in result.content


async def test_explains_that_only_approved_counts(db_session: AsyncSession) -> None:
    """结果里要写明过滤口径，否则模型可能自己"修正"这个数字。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert "只统计已批准" in result.content


async def test_does_not_answer_policy_questions(db_session: AsyncSession) -> None:
    """只返回记录，不搬制度规定 —— 政策归 Knowledge 工具。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, quota=10)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert "司龄" not in result.content
    assert "制度" not in result.content


# ---------------------------------------------------------------------------
# 其他
# ---------------------------------------------------------------------------
async def test_sources_are_empty(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert result.sources == []


async def test_extra_unknown_args_are_ignored(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _make_employee(db_session, user)

    result = await _tool(db_session).run(
        {"whatever": 1, "user_id": 999}, _ctx(user, db_session)
    )

    assert result.ok is True


async def test_content_is_truncated_when_needed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "AGENT_TOOL_RESULT_MAX_CHARS", 80)
    user = await _make_user(db_session)
    await _make_employee(db_session, user)
    for i in range(20):
        await _leave(db_session, user, days=1, reason="很长的理由" * 10)

    result = await _tool(db_session).run({"year": YEAR}, _ctx(user, db_session))

    assert len(result.content) <= 80
