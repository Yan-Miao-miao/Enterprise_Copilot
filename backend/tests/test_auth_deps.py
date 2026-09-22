"""认证依赖（get_current_user）与 /auth/me 的测试。

重点覆盖：
    1. 正常路径：有效 access token 能取到用户
    2. token 类型隔离：refresh token 不能当 access 用
    3. 各种非法凭证都被拒绝
    4. 认证失败响应完全一致（防止通过错误消息推断用户状态）
    5. 权限可立即撤销：停用/删除用户后，旧 token 立即失效
"""

from __future__ import annotations

import time

import pytest
from httpx import AsyncClient
from jose import jwt as jose_jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token
from app.models.user import User

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
ME_URL = "/api/v1/auth/me"
PASSWORD = "MyP@ssw0rd!2024"


async def _register_and_login(client: AsyncClient, username: str) -> dict[str, str]:
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_me_returns_current_user(client: AsyncClient) -> None:
    tokens = await _register_and_login(client, "me_ok")

    resp = await client.get(ME_URL, headers=_auth(tokens["access_token"]))

    assert resp.status_code == 200
    body = resp.json()
    assert body["username"] == "me_ok"
    assert body["role"] == "employee"
    # 响应体绝不能含密码哈希
    assert "password" not in resp.text


async def test_me_returns_the_token_owner(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """验证返回的确实是 token 对应的那个用户，而不是别的用户。"""
    await _register_and_login(client, "owner_a")
    tokens_b = await _register_and_login(client, "owner_b")

    resp = await client.get(ME_URL, headers=_auth(tokens_b["access_token"]))

    assert resp.status_code == 200
    assert resp.json()["username"] == "owner_b"

    result = await db_session.execute(select(User).where(User.username == "owner_b"))
    assert resp.json()["id"] == result.scalar_one().id


async def test_valid_token_returns_www_authenticate_absent_on_success(
    client: AsyncClient,
) -> None:
    """成功响应不应带 WWW-Authenticate（那是 401 的标识）。"""
    tokens = await _register_and_login(client, "no_wwa")

    resp = await client.get(ME_URL, headers=_auth(tokens["access_token"]))

    assert resp.status_code == 200
    assert "WWW-Authenticate" not in resp.headers


# ---------------------------------------------------------------------------
# 缺少或格式错误的凭证
# ---------------------------------------------------------------------------
async def test_missing_authorization_header_returns_401(client: AsyncClient) -> None:
    resp = await client.get(ME_URL)

    assert resp.status_code == 401
    assert resp.headers.get("WWW-Authenticate") == "Bearer"


async def test_non_bearer_scheme_returns_401(client: AsyncClient) -> None:
    """scheme 不是 Bearer（例如 Basic）应被拒绝。"""
    tokens = await _register_and_login(client, "basic_scheme")

    resp = await client.get(
        ME_URL, headers={"Authorization": f"Basic {tokens['access_token']}"}
    )

    assert resp.status_code == 401


@pytest.mark.parametrize(
    "token",
    [
        "garbage",
        "a.b.c",
        "only.two",
        "",
        "eyJhbGciOiJIUzI1NiJ9",  # 只有 header
        ".....",
        "x" * 5000,
    ],
)
async def test_malformed_token_returns_401(client: AsyncClient, token: str) -> None:
    resp = await client.get(ME_URL, headers=_auth(token))

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# token 类型与签名
# ---------------------------------------------------------------------------
async def test_refresh_token_cannot_access_protected_endpoint(client: AsyncClient) -> None:
    """refresh token 有效期 7 天，若能访问业务接口，短期凭证设计就失效了。"""
    tokens = await _register_and_login(client, "refresh_guard")

    resp = await client.get(ME_URL, headers=_auth(tokens["refresh_token"]))

    assert resp.status_code == 401


async def test_token_signed_with_wrong_key_returns_401(client: AsyncClient) -> None:
    forged = jose_jwt.encode(
        {"sub": "1", "exp": time.time() + 3600, "type": "access"},
        "attacker-key",
        algorithm="HS256",
    )

    resp = await client.get(ME_URL, headers=_auth(forged))

    assert resp.status_code == 401


async def test_expired_token_returns_401(client: AsyncClient) -> None:
    from datetime import timedelta

    expired = create_access_token(1, timedelta(seconds=-10))

    resp = await client.get(ME_URL, headers=_auth(expired))

    assert resp.status_code == 401


async def test_tampered_subject_returns_401(client: AsyncClient) -> None:
    """篡改 sub 冒充他人必须被签名校验拦下。"""
    import base64
    import json

    tokens = await _register_and_login(client, "tamper_me")
    token = tokens["access_token"]
    header, payload_b64, signature = token.split(".")

    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))
    payload["sub"] = "1"  # 冒充 id=1 的用户
    new_payload = (
        base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    )

    resp = await client.get(ME_URL, headers=_auth(f"{header}.{new_payload}.{signature}"))

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 认证失败响应必须一致（防止推断用户状态）
# ---------------------------------------------------------------------------
async def test_all_auth_failures_return_identical_response(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """核心安全用例：所有认证失败必须返回完全相同的响应。

    曾经的问题是错误消息区分了「用户不存在」「用户已停用」「token 无效」，
    攻击者据此可以推断：某个 token 对应的用户是否存在、是否被停用。
    """
    tokens = await _register_and_login(client, "identical_resp")

    # 场景 A：refresh token 当 access 用
    a = await client.get(ME_URL, headers=_auth(tokens["refresh_token"]))

    # 场景 B：token 有效但用户不存在（用真实密钥签一个不存在的 id）
    ghost = create_access_token(999999)
    b = await client.get(ME_URL, headers=_auth(ghost))

    # 场景 C：乱码 token
    c = await client.get(ME_URL, headers=_auth("garbage.token.here"))

    # 场景 D：不带任何凭证
    d = await client.get(ME_URL)

    responses = [a, b, c, d]
    statuses = {r.status_code for r in responses}
    bodies = {r.text for r in responses}

    assert statuses == {401}, f"状态码不一致: {statuses}"
    assert len(bodies) == 1, f"响应体有 {len(bodies)} 种，会泄露用户状态: {bodies}"


async def test_inactive_user_response_matches_other_failures(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用用户的 401 响应也必须与其他失败完全一致。"""
    tokens = await _register_and_login(client, "inactive_identical")

    result = await db_session.execute(
        select(User).where(User.username == "inactive_identical")
    )
    user = result.scalar_one()
    user.is_active = False
    await db_session.commit()

    inactive = await client.get(ME_URL, headers=_auth(tokens["access_token"]))
    garbage = await client.get(ME_URL, headers=_auth("garbage"))

    assert inactive.status_code == garbage.status_code == 401
    assert inactive.text == garbage.text
    assert "停用" not in inactive.text  # 不能暴露账号状态


# ---------------------------------------------------------------------------
# 权限可立即撤销
# ---------------------------------------------------------------------------
async def test_disabled_user_token_stops_working_immediately(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """JWT 是无状态的，但停用用户后旧 token 必须立即失效。

    这验证了 get_current_user 每次请求都查库校验 is_active。
    如果为了性能省略这次查询，被开除的员工拿着旧 token 还能继续访问系统。
    """
    tokens = await _register_and_login(client, "revoke_now")
    token = tokens["access_token"]

    # 停用前可访问
    assert (await client.get(ME_URL, headers=_auth(token))).status_code == 200

    result = await db_session.execute(select(User).where(User.username == "revoke_now"))
    user = result.scalar_one()
    user.is_active = False
    await db_session.commit()

    # token 本身仍未过期，但访问必须被拒绝
    assert (await client.get(ME_URL, headers=_auth(token))).status_code == 401


async def test_deleted_user_token_stops_working(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """用户被删除后，其未过期的 token 也必须失效。"""
    tokens = await _register_and_login(client, "delete_me")
    token = tokens["access_token"]

    assert (await client.get(ME_URL, headers=_auth(token))).status_code == 200

    result = await db_session.execute(select(User).where(User.username == "delete_me"))
    await db_session.delete(result.scalar_one())
    await db_session.commit()

    assert (await client.get(ME_URL, headers=_auth(token))).status_code == 401


async def test_token_for_nonexistent_user_is_rejected(client: AsyncClient) -> None:
    """用真实密钥签发的、指向不存在用户的 token 必须被拒绝。"""
    ghost = create_access_token(999999)

    resp = await client.get(ME_URL, headers=_auth(ghost))

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 依赖可复用性
# ---------------------------------------------------------------------------
async def test_get_current_user_is_reusable_dependency(client: AsyncClient) -> None:
    """确认依赖注入正常工作：同一 token 可多次访问受保护接口。"""
    tokens = await _register_and_login(client, "reuse_dep")

    first = await client.get(ME_URL, headers=_auth(tokens["access_token"]))
    second = await client.get(ME_URL, headers=_auth(tokens["access_token"]))

    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
