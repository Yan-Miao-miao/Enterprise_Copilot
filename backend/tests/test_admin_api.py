"""管理接口（P6）的测试。

============= 这个文件的重心是「能不能把自己锁死」=============

管理接口能改**权限**，所以它的 bug 比业务接口严重得多。这里重点覆盖：

    1. 角色白名单 —— 写错不报错就静默失权（改造前的真实问题）
    2. 三条越权防线 —— 改自己 / 同级互改 / 把最后的管理员弄没
    3. 停用的**立即生效**（旧 token 马上 401）
    4. 统计接口只有数字、不含任何内容

⚠️ 每条越权断言都同时检查「状态码」和「**数据没被改动**」。
   只看状态码的话，"先改了再报错"这种实现也能通过。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.roles import ALL_ROLES
from app.models.user import User

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
ADMIN_USERS = "/api/v1/admin/users"
ADMIN_STATS = "/api/v1/admin/stats"
PASSWORD = "MyP@ssw0rd!2024"


async def _make_user(
    client: AsyncClient, db_session: AsyncSession, username: str, role: str = "employee"
) -> tuple[str, int]:
    """注册 + 设角色 + 登录，返回 (access_token, user_id)。"""
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})

    user = (
        await db_session.execute(select(User).where(User.username == username))
    ).scalar_one()
    if role != "employee":
        user.role = role
        await db_session.commit()

    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"], user.id


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _reload(db_session: AsyncSession, user_id: int) -> User:
    """从库里重新读（确认改动到底有没有落库）。"""
    await db_session.rollback()  # 丢掉可能的身份映射缓存
    return (
        await db_session.execute(select(User).where(User.id == user_id))
    ).scalar_one()


# ---------------------------------------------------------------------------
# 角色白名单
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_role", ["administrator", "root", "adm", "", "   ", "管理员"])
async def test_invalid_role_is_rejected(
    client: AsyncClient, db_session: AsyncSession, bad_role: str
) -> None:
    """白名单之外的角色一律 400。

    ⚠️ 改造前 `role` 是任意字符串：往库里写 `'Admin'`（大写）不报错，
       但 `require_role` 做精确比较，于是**静默失去所有权限** ——
       没有任何提示，只能靠人发现"怎么突然进不去了"。

    ⚠️ 注意这里**不含 `'Admin'`** —— 大写是被规范化接受的（见下一条测试）。
       白名单拦的是"根本不是角色名"的输入，不是大小写。
    """
    super_token, _ = await _make_user(client, db_session, f"role_s_{len(bad_role)}", "superadmin")
    target_token, target_id = await _make_user(client, db_session, f"role_t_{len(bad_role)}")

    resp = await client.patch(
        f"{ADMIN_USERS}/{target_id}/role", json={"role": bad_role}, headers=_auth(super_token)
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["code"] == "INVALID_ROLE"
    # 数据没被改
    assert (await _reload(db_session, target_id)).role == "employee"


async def test_role_is_case_insensitive_and_normalized(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """`'Admin'` 会被规范化成 `'admin'` 而不是被拒。

    大小写不敏感是有意的：`Admin` 和 `admin` 在用户心里是同一个东西，
    直接拒绝会让人困惑。但**入库的永远是小写**。
    """
    super_token, _ = await _make_user(client, db_session, "norm_super", "superadmin")
    _, target_id = await _make_user(client, db_session, "norm_target")

    resp = await client.patch(
        f"{ADMIN_USERS}/{target_id}/role", json={"role": "  ADMIN  "}, headers=_auth(super_token)
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "admin"
    assert (await _reload(db_session, target_id)).role == "admin"


def test_all_roles_constant_covers_the_three_roles() -> None:
    assert set(ALL_ROLES) == {"employee", "admin", "superadmin"}


# ---------------------------------------------------------------------------
# 防线 ①：不能改自己
# ---------------------------------------------------------------------------
async def test_admin_cannot_change_own_role(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """改自己的角色必须 409。

    ⚠️ 这不是"理论上可能"：界面上自己那一行最显眼，最容易点错。
       一次误操作把自己降级，系统就没人能管了。
    """
    token, my_id = await _make_user(client, db_session, "self_role", "superadmin")

    resp = await client.patch(
        f"{ADMIN_USERS}/{my_id}/role", json={"role": "employee"}, headers=_auth(token)
    )

    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "ADMIN_OPERATION_REJECTED"
    # ⚠️ 必须断言**消息内容**，不能只看状态码。
    #    因为防线②（目标等级必须严格低于自己）本身也能拦住"改自己" ——
    #    只断言 409 的话，把防线①整段删掉测试照样通过（变异测试实测如此）。
    #    断言消息才钉住"用户能看懂这是'不能改自己'，而不是'级别不对'"。
    assert "自己" in body["message"], body["message"]
    assert (await _reload(db_session, my_id)).role == "superadmin"


async def test_admin_cannot_disable_self(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token, my_id = await _make_user(client, db_session, "self_active", "admin")

    resp = await client.patch(
        f"{ADMIN_USERS}/{my_id}/active", json={"is_active": False}, headers=_auth(token)
    )

    assert resp.status_code == 409
    assert "自己" in resp.json()["message"]
    assert (await _reload(db_session, my_id)).is_active is True


# ---------------------------------------------------------------------------
# 防线 ②：目标等级必须严格低于操作者
# ---------------------------------------------------------------------------
async def test_admin_cannot_modify_another_admin(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """admin 管不了另一个 admin（同级互改会让系统变成"谁点得快谁说了算"）。"""
    admin_token, _ = await _make_user(client, db_session, "peer_a", "admin")
    _, peer_id = await _make_user(client, db_session, "peer_b", "admin")

    resp = await client.patch(
        f"{ADMIN_USERS}/{peer_id}/role", json={"role": "employee"}, headers=_auth(admin_token)
    )

    assert resp.status_code == 409
    assert (await _reload(db_session, peer_id)).role == "admin"


async def test_admin_cannot_modify_superadmin(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """低权限的管理员不能降级比自己高的账号。"""
    admin_token, _ = await _make_user(client, db_session, "low_admin", "admin")
    _, super_id = await _make_user(client, db_session, "high_super", "superadmin")

    resp = await client.patch(
        f"{ADMIN_USERS}/{super_id}/role", json={"role": "employee"}, headers=_auth(admin_token)
    )

    assert resp.status_code == 409
    assert (await _reload(db_session, super_id)).role == "superadmin"


async def test_superadmin_can_manage_admin(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """superadmin 能管 admin（这就是等级存在的意义）。"""
    super_token, _ = await _make_user(client, db_session, "top_super", "superadmin")
    _, admin_id = await _make_user(client, db_session, "under_admin", "admin")

    resp = await client.patch(
        f"{ADMIN_USERS}/{admin_id}/role", json={"role": "employee"}, headers=_auth(super_token)
    )

    assert resp.status_code == 200, resp.text
    assert (await _reload(db_session, admin_id)).role == "employee"


async def test_admin_can_promote_employee(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """admin 能把 employee 提成 admin。

    ⚠️ 但提上去之后就管不了了（同级）—— 这是有意的取舍，见 core/roles.py。
       要收回权限需要 superadmin。
    """
    admin_token, _ = await _make_user(client, db_session, "promoter", "admin")
    _, emp_id = await _make_user(client, db_session, "promotee")

    resp = await client.patch(
        f"{ADMIN_USERS}/{emp_id}/role", json={"role": "admin"}, headers=_auth(admin_token)
    )

    assert resp.status_code == 200, resp.text
    assert (await _reload(db_session, emp_id)).role == "admin"


# ---------------------------------------------------------------------------
# 防线 ③：不能把系统弄成"没有管理员"
# ---------------------------------------------------------------------------
async def test_last_admin_guard_rolls_back(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """防线 ③ 触发时，写入必须**真的回滚**。

    ============= 为什么这条只能在 service 层测 =============

    ⚠️ 防线 ③ 在**接口路径上其实不可达**：
       能动这个接口的人自己就是启用的管理员，而且不能改自己 ——
       所以改完之后系统里必然还剩他自己一个管理员。
       它是纯粹的兜底（规则将来放宽、或库里数据异常时才用得上）。

       所以这里不硬造一个"走接口能触发"的场景（那会变成测试一个
       现实中不存在的路径），而是直接验证**回滚语义本身**：
       未提交的降级 + 防线检查 -> 抛错 + 库里数据不变。

    ⚠️ 这条测的是一个真实写出来的 bug：第一版实现是
       「先 set_role（已 commit）→ 再检查」，
       那样 rollback 根本撤不回来 —— 系统会真的锁死，
       而接口仍然返回 409，看起来像是拦住了。
    """
    from app.core.roles import AdminOperationError
    from app.services.admin_service import AdminService

    _, only_admin_id = await _make_user(client, db_session, "solo_admin", "admin")
    service = AdminService(db_session)

    # 未提交地把它降级，再跑防线检查 -> 必须抛错并回滚
    await service.users.set_role(only_admin_id, "employee", commit=False)
    with pytest.raises(AdminOperationError):
        await service._assert_admins_remain()

    # ⚠️ 关键：这里**不能用会先 rollback 的助手**去读。
    #    第一版就是用了 `_reload`（它内部先 rollback），
    #    于是"防线检查有没有回滚"完全看不出来 —— 把回滚那句删掉，
    #    测试照样通过（变异测试实测如此）。
    #
    #    正确的观察点：回滚之后，未提交的 UPDATE 应当**已被丢弃**，
    #    所以直接查同一个事务里看到的值还是 admin。
    #    如果代码没有回滚，事务里还留着 pending 的 UPDATE，读出来会是 employee。
    from sqlalchemy import text as _text

    current = (
        await db_session.execute(
            _text("SELECT role FROM users WHERE id = :uid"), {"uid": only_admin_id}
        )
    ).scalar_one()
    assert current == "admin", "防线③ 抛错后没有回滚 —— 系统会真的锁死"


# ---------------------------------------------------------------------------
# 停用账号
# ---------------------------------------------------------------------------
async def test_disabling_account_takes_effect_immediately(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用后，对方手上的 token **下一次请求**就失效。

    ⚠️ 靠的是 `get_current_user` 每次请求都查库校验 `is_active`，
       而不是等 token 过期（access token 有效期内否则一直能用）。
    """
    admin_token, _ = await _make_user(client, db_session, "disabler", "admin")
    victim_token, victim_id = await _make_user(client, db_session, "victim")

    assert (await client.get(ME, headers=_auth(victim_token))).status_code == 200

    resp = await client.patch(
        f"{ADMIN_USERS}/{victim_id}/active", json={"is_active": False},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False

    # 旧 token 立刻失效
    assert (await client.get(ME, headers=_auth(victim_token))).status_code == 401


async def test_reenabling_account_restores_access(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用是可逆的 —— 重新启用后能正常登录。

    ⚠️ 这也是「停用而不是删除」的理由：删用户不可逆，
       而且会留下孤儿数据（项目/文档/向量）。
    """
    admin_token, _ = await _make_user(client, db_session, "enabler", "admin")
    _, user_id = await _make_user(client, db_session, "comeback")

    await client.patch(
        f"{ADMIN_USERS}/{user_id}/active", json={"is_active": False},
        headers=_auth(admin_token),
    )
    resp = await client.patch(
        f"{ADMIN_USERS}/{user_id}/active", json={"is_active": True},
        headers=_auth(admin_token),
    )

    assert resp.status_code == 200
    assert resp.json()["is_active"] is True
    login = await client.post(LOGIN, json={"username": "comeback", "password": PASSWORD})
    assert login.status_code == 200


async def test_disabling_keeps_user_data(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用不删数据 —— 用户和它的项目都还在。"""
    from app.models.project import Project

    admin_token, _ = await _make_user(client, db_session, "keeper_admin", "admin")
    _, user_id = await _make_user(client, db_session, "keeper")

    await client.patch(
        f"{ADMIN_USERS}/{user_id}/active", json={"is_active": False},
        headers=_auth(admin_token),
    )

    user = await _reload(db_session, user_id)
    assert user is not None
    projects = (
        await db_session.execute(select(Project).where(Project.user_id == user_id))
    ).scalars().all()
    assert len(projects) == 1, "注册时建的默认项目应当保留"


# ---------------------------------------------------------------------------
# 权限矩阵
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", [ADMIN_USERS, ADMIN_STATS])
async def test_employee_cannot_access_admin_endpoints(
    client: AsyncClient, db_session: AsyncSession, path: str
) -> None:
    """普通员工访问任何管理接口都是 403（不是 401）。"""
    token, _ = await _make_user(client, db_session, f"emp_{path.split('/')[-1]}")

    resp = await client.get(path, headers=_auth(token))

    assert resp.status_code == 403
    assert resp.status_code != 401


@pytest.mark.parametrize("method", ["role", "active"])
async def test_employee_cannot_mutate(
    client: AsyncClient, db_session: AsyncSession, method: str
) -> None:
    token, _ = await _make_user(client, db_session, f"emp_mut_{method}")
    _, target_id = await _make_user(client, db_session, f"target_{method}")
    body = {"role": "admin"} if method == "role" else {"is_active": False}

    resp = await client.patch(
        f"{ADMIN_USERS}/{target_id}/{method}", json=body, headers=_auth(token)
    )

    assert resp.status_code == 403
    # 数据没被改
    assert (await _reload(db_session, target_id)).role == "employee"


async def test_unauthenticated_is_401(client: AsyncClient) -> None:
    assert (await client.get(ADMIN_STATS)).status_code == 401


async def test_missing_user_is_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token, _ = await _make_user(client, db_session, "ghost_hunter", "superadmin")

    resp = await client.patch(
        f"{ADMIN_USERS}/999999/role", json={"role": "admin"}, headers=_auth(token)
    )

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 用户列表
# ---------------------------------------------------------------------------
async def test_list_is_paginated_with_total(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """分页要返回 total —— 前端靠它算页码。

    只给数组的话，前端只能靠"这页满了没满"猜有没有下一页，
    而正好整除时会多出一页空的。
    """
    token, _ = await _make_user(client, db_session, "pager_admin", "admin")
    for i in range(5):
        await _make_user(client, db_session, f"pager_{i}")

    resp = await client.get(f"{ADMIN_USERS}?limit=2&offset=0", headers=_auth(token))

    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 2
    assert body["total"] >= 6
    assert body["limit"] == 2 and body["offset"] == 0


async def test_list_search_matches_username_and_email(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token, _ = await _make_user(client, db_session, "searcher", "admin")
    await _make_user(client, db_session, "alice_zzz")
    await _make_user(client, db_session, "bob_zzz")

    resp = await client.get(f"{ADMIN_USERS}?keyword=alice_zzz", headers=_auth(token))

    names = [u["username"] for u in resp.json()["items"]]
    assert names == ["alice_zzz"]
    assert resp.json()["total"] == 1


async def test_list_search_escapes_like_wildcards(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """搜索里的 `%` / `_` 必须当普通字符，不能当 LIKE 通配符。

    ⚠️ 不转义的话：搜 `%` 会匹配**所有**用户、搜 `_` 会匹配任意单字符 ——
       用户会以为"搜索框没生效"，而实际上是通配符被当成了语法。
    """
    token, _ = await _make_user(client, db_session, "escaper", "admin")
    await _make_user(client, db_session, "plain_user")

    resp = await client.get(f"{ADMIN_USERS}?keyword=%25", headers=_auth(token))  # "%"

    assert resp.status_code == 200
    # 没有用户名真的含 "%"，所以结果应当是 0
    assert resp.json()["total"] == 0


async def test_list_never_exposes_password_hash(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    token, _ = await _make_user(client, db_session, "leak_checker", "admin")

    resp = await client.get(ADMIN_USERS, headers=_auth(token))

    assert "password" not in resp.text
    assert "$2b$" not in resp.text


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------
async def test_stats_returns_numbers_only(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """统计只给数字，不给任何内容。

    ⚠️ 「管理员能看全局数字」和「管理员能读别人的资料」是两件事。
       后者需要审计日志，已明确延后 —— 所以 schema 里根本不出现内容字段。
    """
    token, _ = await _make_user(client, db_session, "stats_reader", "admin")

    resp = await client.get(ADMIN_STATS, headers=_auth(token))

    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"users", "projects", "documents", "conversations"}
    assert body["users"]["total"] >= 1
    assert body["users"]["active"] >= 1
    assert isinstance(body["users"]["by_role"], dict)
    assert "admin" in body["users"]["by_role"]
    assert body["documents"]["failed"] >= 0
    # 不含任何内容字段
    for forbidden in ("filename", "title", "content", "text"):
        assert forbidden not in resp.text


async def test_stats_counts_failed_documents(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """失败文档数必须是**真算出来的**，不是硬编码 0。

    ⚠️ 这条补的是变异测试抓到的漏洞：
       第一版只断言 `failed >= 0`，把实现改成硬编码 0 照样通过 ——
       等于没测。而 failed 恰恰是运维最需要看的数字
       （失败 = 用户上传了东西但检索不到，而用户自己看不出来）。

       所以这里**真的造两条 failed + 一条 ready**，然后断言精确值。
    """
    from app.models.document import Document, DocumentStatus
    from tests.helpers import make_document, make_project

    token, _ = await _make_user(client, db_session, "stats_failed", "admin")

    project = await make_project(db_session)
    await make_document(db_session, project, status=DocumentStatus.FAILED)
    await make_document(db_session, project, status=DocumentStatus.FAILED)
    await make_document(db_session, project, status=DocumentStatus.READY)

    resp = await client.get(ADMIN_STATS, headers=_auth(token))

    body = resp.json()
    assert body["documents"]["failed"] == 2, body["documents"]
    assert body["documents"]["ready"] == 1, body["documents"]
    assert body["documents"]["total"] == 3


async def test_stats_counts_match_database(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """统计数字要和库里对得上（不能是硬编码或查错表）。"""
    from sqlalchemy import func

    from app.models.document import Document
    from app.models.project import Project

    token, _ = await _make_user(client, db_session, "stats_checker", "admin")

    resp = await client.get(ADMIN_STATS, headers=_auth(token))
    body = resp.json()

    users_total = (await db_session.execute(
        select(func.count()).select_from(User))).scalar_one()
    projects_total = (await db_session.execute(
        select(func.count()).select_from(Project))).scalar_one()
    docs_total = (await db_session.execute(
        select(func.count()).select_from(Document))).scalar_one()

    assert body["users"]["total"] == users_total
    assert body["projects"]["total"] == projects_total
    assert body["documents"]["total"] == docs_total
