"""EmployeeRepository 的行为测试。

仓储层很薄，但有两件事必须锁住：
    1. `get_by_user_id` 用 scalar_one_or_none() 是**依赖 unique 约束**的 ——
       如果哪天有人去掉那个约束，这里会抛 MultipleResultsFound。
       测试保证"1:1"这个前提是真的。
    2. 分页必须有稳定排序键，否则两次查询顺序不同会漏数据。
"""

from __future__ import annotations

from datetime import date
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.user import User
from app.repositories.employee_repository import EmployeeRepository

VALID_HASH = "$2b$12$" + "x" * 53


async def _make_user(db_session: AsyncSession) -> User:
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _make_employee(db_session: AsyncSession, **overrides: object) -> Employee:
    user = overrides.pop("_user", None) or await _make_user(db_session)
    fields: dict[str, object] = {
        "user_id": user.id,  # type: ignore[union-attr]
        "employee_no": f"E{uuid4().hex[:8].upper()}",
        "department": "技术部",
        "position": "工程师",
        "hire_date": date(2022, 6, 1),
        "annual_leave_total": 10,
    }
    fields.update(overrides)
    return await EmployeeRepository(db_session).create(**fields)


# ---------------------------------------------------------------------------
# get_by_user_id
# ---------------------------------------------------------------------------
async def test_get_by_user_id_returns_the_employee(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    emp = await _make_employee(db_session, _user=user, department="财务部")

    found = await EmployeeRepository(db_session).get_by_user_id(user.id)  # type: ignore[union-attr]

    assert found is not None
    assert found.id == emp.id
    assert found.department == "财务部"


async def test_get_by_user_id_returns_none_for_unknown_user(
    db_session: AsyncSession,
) -> None:
    """没有档案时返回 None，而不是抛异常。

    这是有意的：**"这个人没有档案"是正常业务情况**，不是错误。
    工具据此回答"未找到你的员工档案"，而不是让整个问答 500。
    """
    assert await EmployeeRepository(db_session).get_by_user_id(999_999) is None


async def test_get_by_user_id_is_safe_thanks_to_unique_constraint(
    db_session: AsyncSession,
) -> None:
    """锁定 1:1 前提：user_id 有 unique 约束。

    理由：get_by_user_id 内部用 scalar_one_or_none()，它**要求最多一条**。
    一旦去掉 unique 约束且真出现两条，这里会抛 MultipleResultsFound ——
    与其在生产环境炸，不如在这里明确锁定这个前提。
    """
    from app.models.employee import Employee as E

    cols = {c.name: c for c in E.__table__.columns}
    assert cols["user_id"].unique is True, "user_id 必须唯一，否则 get_by_user_id 不安全"


# ---------------------------------------------------------------------------
# exists_for_user
# ---------------------------------------------------------------------------
async def test_exists_for_user(db_session: AsyncSession) -> None:
    repo = EmployeeRepository(db_session)
    user = await _make_user(db_session)

    assert await repo.exists_for_user(user.id) is False  # type: ignore[union-attr]
    await _make_employee(db_session, _user=user)
    assert await repo.exists_for_user(user.id) is True  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------
async def test_create_persists_and_refreshes(db_session: AsyncSession) -> None:
    """create 返回的对象必须已带 id 和时间戳（refresh 过）。"""
    emp = await _make_employee(db_session)

    assert emp.id is not None
    assert emp.created_at is not None
    assert emp.updated_at is not None


# ---------------------------------------------------------------------------
# list_all
# ---------------------------------------------------------------------------
async def test_list_all_is_ordered_by_id(db_session: AsyncSession) -> None:
    created = [await _make_employee(db_session) for _ in range(3)]

    rows = await EmployeeRepository(db_session).list_all()

    ids = [r.id for r in rows]
    assert ids == sorted(ids), "必须按 id 升序（稳定排序键）"
    assert {r.id for r in created} <= set(ids)


async def test_list_all_respects_limit_and_offset(db_session: AsyncSession) -> None:
    for _ in range(4):
        await _make_employee(db_session)

    repo = EmployeeRepository(db_session)
    all_rows = await repo.list_all(limit=100)
    page1 = await repo.list_all(limit=2, offset=0)
    page2 = await repo.list_all(limit=2, offset=2)

    assert len(page1) == 2
    assert [r.id for r in page1] == [r.id for r in all_rows[0:2]]
    assert [r.id for r in page2] == [r.id for r in all_rows[2:4]]
