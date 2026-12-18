"""角色权限控制的测试。

权限测试的核心是「权限矩阵」：把角色 × 接口的组合全部覆盖一遍，
而不是只测「管理员能进」这一个正向场景。

权限 bug 的特点：功能看起来正常（管理员能用），但越权访问没有被拦住，
属于静默的安全缺陷。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
ME_URL = "/api/v1/auth/me"
ADMIN_USERS_URL = "/api/v1/admin/users"
PASSWORD = "MyP@ssw0rd!2024"


async def _make_user(
    client: AsyncClient, db_session: AsyncSession, username: str, role: str
) -> str:
    """注册用户、设置角色、登录，返回 access token。"""
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})

    if role != "employee":
        result = await db_session.execute(select(User).where(User.username == username))
        user = result.scalar_one()
        user.role = role
        await db_session.commit()

    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 权限矩阵：谁能访问 /admin/users
# ---------------------------------------------------------------------------
async def test_employee_cannot_access_admin_endpoint(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """普通员工访问管理员接口必须返回 403（不是 401）。"""
    token = await _make_user(client, db_session, "role_employee", "employee")

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))

    assert resp.status_code == 403


async def test_admin_can_access_admin_endpoint(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token = await _make_user(client, db_session, "role_admin", "admin")

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))

    assert resp.status_code == 200
    # ⚠️ P6 起改成**分页结构**（{items,total,limit,offset}），不再是裸数组 ——
    #    裸数组没法算页码：前端只能靠"这页满了没满"猜有没有下一页，
    #    而正好整除时会多出一页空的。
    body = resp.json()
    assert isinstance(body["items"], list)
    assert isinstance(body["total"], int)


async def test_superadmin_can_access_admin_endpoint(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token = await _make_user(client, db_session, "role_super", "superadmin")

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))

    assert resp.status_code == 200


async def test_unauthenticated_gets_401_not_403(client: AsyncClient) -> None:
    """没有 token 时必须是 401（未认证），而不是 403（权限不足）。

    这个区分很重要：
        401 -> 客户端应该去登录
        403 -> 已登录但权限不够，前端不应反复跳登录页
    如果这里返回 403，前端会陷入「明明登录了却一直提示权限不足」的困惑。
    """
    resp = await client.get(ADMIN_USERS_URL)

    assert resp.status_code == 401
    assert resp.status_code != 403


async def test_invalid_token_gets_401_not_403(client: AsyncClient) -> None:
    resp = await client.get(ADMIN_USERS_URL, headers=_auth("garbage.token.here"))

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 权限检查发生在认证之后
# ---------------------------------------------------------------------------
async def test_disabled_admin_cannot_access(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """即使角色是 admin，账号被停用后也不能访问（401 优先于 403）。"""
    token = await _make_user(client, db_session, "disabled_admin", "admin")

    result = await db_session.execute(
        select(User).where(User.username == "disabled_admin")
    )
    user = result.scalar_one()
    user.is_active = False
    await db_session.commit()

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))

    assert resp.status_code == 401


async def test_role_change_takes_effect_immediately(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """角色降级必须立即生效（依赖每次请求查库，而非信任 token 内容）。

    如果角色信息编码在 token 里，降级后旧 token 仍会带着 admin 角色，
    直到过期为止 —— 这是常见的权限设计错误。
    """
    token = await _make_user(client, db_session, "demote_me", "admin")
    assert (await client.get(ADMIN_USERS_URL, headers=_auth(token))).status_code == 200

    # 降级为普通员工
    result = await db_session.execute(select(User).where(User.username == "demote_me"))
    user = result.scalar_one()
    user.role = "employee"
    await db_session.commit()

    # 同一个 token 立即失去权限
    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))
    assert resp.status_code == 403


async def test_role_promotion_takes_effect_immediately(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """角色升级也应立即生效，无需重新登录。"""
    token = await _make_user(client, db_session, "promote_me", "employee")
    assert (await client.get(ADMIN_USERS_URL, headers=_auth(token))).status_code == 403

    result = await db_session.execute(select(User).where(User.username == "promote_me"))
    user = result.scalar_one()
    user.role = "admin"
    await db_session.commit()

    assert (await client.get(ADMIN_USERS_URL, headers=_auth(token))).status_code == 200


# ---------------------------------------------------------------------------
# 响应内容
# ---------------------------------------------------------------------------
async def test_admin_users_list_contains_all_users(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _make_user(client, db_session, "list_a", "employee")
    await _make_user(client, db_session, "list_b", "employee")
    admin_token = await _make_user(client, db_session, "list_admin", "admin")

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(admin_token))

    assert resp.status_code == 200
    usernames = {u["username"] for u in resp.json()["items"]}
    assert {"list_a", "list_b", "list_admin"} <= usernames


async def test_admin_users_list_never_exposes_password(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """用户列表绝不能包含密码哈希 —— 这是最容易泄漏敏感数据的接口。"""
    await _make_user(client, db_session, "leak_admin", "admin")
    token = await _make_user(client, db_session, "leak_reader", "admin")

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))

    assert "password" not in resp.text
    assert "$2b$" not in resp.text


async def test_admin_users_list_ordered_by_id(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token = await _make_user(client, db_session, "order_admin", "admin")

    resp = await client.get(ADMIN_USERS_URL, headers=_auth(token))

    ids = [u["id"] for u in resp.json()["items"]]
    assert ids == sorted(ids)


# ---------------------------------------------------------------------------
# require_role 工厂本身
# ---------------------------------------------------------------------------
async def test_require_role_rejects_unknown_role(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """要求一个不存在的角色时，任何人都不能通过（包括 superadmin）。

    这是防御性设计：避免因角色名拼写错误而意外放行。
    """
    from fastapi import Depends, FastAPI

    from app.api.deps import require_role
    from app.core.db import get_db

    app = FastAPI()

    @app.get("/boss-only", dependencies=[Depends(require_role("boss"))])
    async def boss_only() -> dict[str, str]:
        return {"ok": "yes"}

    from httpx import ASGITransport

    async def _override_get_db():  # type: ignore[no-untyped-def]
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db

    super_token = await _make_user(client, db_session, "unknown_role_super", "superadmin")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.get("/boss-only", headers=_auth(super_token))

    assert resp.status_code == 403


async def test_require_role_accepts_multiple_roles(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """require_role 接受多个角色时，任一匹配即可通过。"""
    admin_token = await _make_user(client, db_session, "multi_admin", "admin")
    super_token = await _make_user(client, db_session, "multi_super", "superadmin")

    assert (await client.get(ADMIN_USERS_URL, headers=_auth(admin_token))).status_code == 200
    assert (await client.get(ADMIN_USERS_URL, headers=_auth(super_token))).status_code == 200


@pytest.mark.parametrize("role", ["employee", "admin", "superadmin"])
async def test_me_endpoint_accessible_by_all_roles(
    client: AsyncClient, db_session: AsyncSession, role: str
) -> None:
    """/auth/me 不限制角色，所有已登录用户都能访问。"""
    token = await _make_user(client, db_session, f"me_{role}", role)

    resp = await client.get(ME_URL, headers=_auth(token))

    assert resp.status_code == 200
    assert resp.json()["role"] == role
