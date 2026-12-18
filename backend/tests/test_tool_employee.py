"""Employee 工具（`get_my_employee_profile`）的测试。

⚠️ 这个文件的核心是**安全**，不是功能：
    工具的职责是"只返回当前登录用户的档案"，
    所以最重要的断言是"用 A 的身份调用，绝对拿不到 B 的数据"。
"""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.base import ToolContext
from app.agent.tools.employee import EmployeeTool
from app.models.employee import Employee
from app.models.user import User
from app.repositories.employee_repository import EmployeeRepository

# ⚠️ 故意用**不是 1** 的项目 id：用 1 的话「写死成 1」的变异也能通过，
#    测试看起来在验证隔离、实际什么也没验证（Sprint 4 踩过同样的坑）。
PROJECT_ID = 42

VALID_HASH = "$2b$12$" + "x" * 53
NAME = "get_my_employee_profile"


async def _make_user(db_session: AsyncSession, username: str | None = None) -> User:
    user = User(username=username or f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _make_employee(
    db_session: AsyncSession, user: User, **overrides: object
) -> Employee:
    fields: dict[str, object] = {
        "user_id": user.id,
        "employee_no": f"E{uuid4().hex[:6].upper()}",
        "department": "技术部",
        "position": "后端工程师",
        "hire_date": date(2021, 5, 6),
        "annual_leave_total": 10,
    }
    fields.update(overrides)
    return await EmployeeRepository(db_session).create(**fields)


def _tool(db_session: AsyncSession) -> EmployeeTool:
    return EmployeeTool(employee_repo=EmployeeRepository(db_session))


def _ctx(user: User, db_session: AsyncSession) -> ToolContext:
    return ToolContext(user_id=user.id, db=db_session, project_id=PROJECT_ID)


async def _caller_and_other(
    db_session: AsyncSession,
) -> tuple[User, User]:
    """造两个用户，并**保证调用者不是 id=1**。

    ⚠️ 这不是多余的小心：如果调用者恰好是 id=1，
       "把身份写死成 `get_by_user_id(1)`" 这种错误会**照样通过测试** ——
       变异测试实测抓到过这个假绿（见 sprint4_design Step 4.7）。

    所以这里先造一个占位用户把 id=1 占掉，并当场断言。
    将来有人删掉占位那行，这条 assert 会立刻失败提醒他。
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
def test_parameters_are_empty() -> None:
    """⚠️ 这个工具**一个参数都没有** —— 最彻底的防注入形式。

    模型连一个可疑的参数名都看不到，所以没有任何"填谁"的机会。
    将来若有人加了参数（哪怕叫 `employee_no`），这条测试会失败，
    提醒他重新读一遍 3.4 规则 ①。
    """
    assert EmployeeTool.parameters["properties"] == {}


def test_parameters_reject_extra_properties() -> None:
    assert EmployeeTool.parameters["additionalProperties"] is False


def test_description_mentions_it_only_returns_own_data() -> None:
    """说明书必须让模型知道"只能查自己" —— 否则它会答应查别人的。"""
    assert "当前登录用户自己" in EmployeeTool.description
    assert "无法查询他人" in EmployeeTool.description


async def test_ignores_injected_user_id_in_args(db_session: AsyncSession) -> None:
    """⚠️ 本文件最重要的一条：模型硬塞 user_id 也不生效。

    模拟 prompt injection 成功诱导模型传了 `user_id`：
    工具必须**完全忽略** args，只认 ctx 里的身份。

    ⚠️ 调用者特意不是 id=1（见 _caller_and_other）—— 否则
       "身份写死成 1" 的错误会让这条测试失去意义。
    """
    me, other = await _caller_and_other(db_session)
    await _make_employee(db_session, me, department="我的部门")
    await _make_employee(db_session, other, department="别人的部门")

    result = await _tool(db_session).run({"user_id": other.id}, _ctx(me, db_session))

    assert result.ok is True
    assert "我的部门" in result.content
    assert "别人的部门" not in result.content


async def test_returns_only_the_callers_record(db_session: AsyncSession) -> None:
    """两个用户各有档案，A 调用只能拿到 A 的（调用者不是 id=1）。"""
    a, b = await _caller_and_other(db_session)
    await _make_employee(db_session, a, employee_no="EAAAA", department="产品部")
    await _make_employee(db_session, b, employee_no="EBBBB", department="财务部")

    result = await _tool(db_session).run({}, _ctx(a, db_session))

    assert "EAAAA" in result.content
    assert "产品部" in result.content
    assert "EBBBB" not in result.content
    assert "财务部" not in result.content


async def test_meta_does_not_leak_other_users(db_session: AsyncSession) -> None:
    a, b = await _caller_and_other(db_session)
    await _make_employee(db_session, a, employee_no="EAAAA")
    await _make_employee(db_session, b, employee_no="EBBBB")

    result = await _tool(db_session).run({}, _ctx(a, db_session))

    assert result.meta["employee_no"] == "EAAAA"


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_returns_all_profile_fields(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    await _make_employee(
        db_session,
        user,
        employee_no="E0042",
        department="市场部",
        position="运营专员",
        hire_date=date(2020, 2, 2),
        annual_leave_total=7,
    )

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert result.ok is True
    assert "E0042" in result.content
    assert "市场部" in result.content
    assert "运营专员" in result.content
    assert "2020-02-02" in result.content
    assert "7 天" in result.content


async def test_does_not_return_derived_policy_values(db_session: AsyncSession) -> None:
    """⚠️ 不返回司龄、不算"按制度你该有几天"。

    那些是人资**政策**，归制度文档管（由 Knowledge 工具回答）。
    这里返回了的话，会出现代码与文档两个事实来源 ——
    用户问制度、Agent 答记录，两边数字不一致，就再也不信这个系统了。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, user, hire_date=date(2015, 1, 1))

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert "司龄" not in result.content
    assert "制度" not in result.content


async def test_handles_empty_department_and_position(db_session: AsyncSession) -> None:
    """部门/岗位为空时给可读的占位，而不是留一片空白让模型猜。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user, department="", position="")

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert "未填写" in result.content


# ---------------------------------------------------------------------------
# 查不到 ≠ 出错（3.4 规则 ②）
# ---------------------------------------------------------------------------
async def test_missing_profile_is_not_an_error(db_session: AsyncSession) -> None:
    """没有档案时返回**正常结果**，不抛异常。

    抛异常的话模型分不清"确实没这条数据"和"服务挂了"，
    它会倾向于回答"系统出错了"，而事实只是"HR 还没录入"。
    """
    user = await _make_user(db_session)

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert result.ok is True
    assert "未找到" in result.content
    assert result.meta["found"] is False


async def test_missing_profile_does_not_raise(db_session: AsyncSession) -> None:
    """显式断言不抛异常（上面的测试若因异常失败会变成 error 而非 assertion）。"""
    user = await _make_user(db_session)

    await _tool(db_session).run({}, _ctx(user, db_session))  # 不应抛


# ---------------------------------------------------------------------------
# 其他
# ---------------------------------------------------------------------------
async def test_extra_unknown_args_are_ignored(db_session: AsyncSession) -> None:
    """模型多传参数时不崩（schema 会拦，但工具本身也不能 KeyError）。"""
    user = await _make_user(db_session)
    await _make_employee(db_session, user)

    result = await _tool(db_session).run(
        {"whatever": 1, "employee_no": "E9999"}, _ctx(user, db_session)
    )

    assert result.ok is True
    assert "E9999" not in result.content


async def test_sources_are_empty(db_session: AsyncSession) -> None:
    """业务工具不产生**文档**引用 —— sources 必须为空。

    引用形状是"指向一段文档"，业务数据引用不了它。
    混进去会让前端渲染引用时拿到没有 document_id 的元素。
    """
    user = await _make_user(db_session)
    await _make_employee(db_session, user)

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert result.sources == []


async def test_content_is_truncated_when_needed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结果同样受长度上限约束（与其他工具一致）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "AGENT_TOOL_RESULT_MAX_CHARS", 60)
    user = await _make_user(db_session)
    await _make_employee(
        db_session, user, department="非常长的部门名字" * 20, position="岗位" * 20
    )

    result = await _tool(db_session).run({}, _ctx(user, db_session))

    assert len(result.content) <= 60
