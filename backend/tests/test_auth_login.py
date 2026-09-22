"""登录接口的 HTTP 层测试。

重点覆盖安全性：用户名枚举防护、停用账号、token 类型隔离。
这些是「功能看起来正常但存在漏洞」的典型场景。
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decode_token
from app.models.user import User

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
PASSWORD = "MyP@ssw0rd!2024"


async def _register(client: AsyncClient, username: str, password: str = PASSWORD) -> None:
    resp = await client.post(
        REGISTER_URL, json={"username": username, "password": password}
    )
    assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------
async def test_login_success_returns_tokens(client: AsyncClient) -> None:
    await _register(client, "login_ok")

    resp = await client.post(LOGIN_URL, json={"username": "login_ok", "password": PASSWORD})

    assert resp.status_code == 200
    body = resp.json()
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 1800  # 30 分钟


async def test_access_token_payload_contains_user_id(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """token 的 sub 必须是用户 id，且不能含任何敏感信息。"""
    await _register(client, "sub_check")
    resp = await client.post(LOGIN_URL, json={"username": "sub_check", "password": PASSWORD})
    token = resp.json()["access_token"]

    result = await db_session.execute(select(User).where(User.username == "sub_check"))
    user = result.scalar_one()

    payload = decode_token(token, "access")
    assert payload is not None
    assert payload["sub"] == str(user.id)
    assert payload["type"] == "access"


async def test_token_does_not_leak_password(client: AsyncClient) -> None:
    """回归测试：曾经把整个请求对象传给 create_access_token，
    导致 str(subject) 把明文密码写进 JWT payload。

    JWT 的 payload 只是 Base64 编码，任何人拿到 token 都能解出内容。
    """
    await _register(client, "leak_login")
    resp = await client.post(LOGIN_URL, json={"username": "leak_login", "password": PASSWORD})
    body = resp.json()

    assert PASSWORD not in body["access_token"]
    assert PASSWORD not in body["refresh_token"]

    payload = decode_token(body["access_token"], "access")
    assert PASSWORD not in str(payload)
    assert "username=" not in str(payload)  # 不应出现对象的 repr


async def test_login_username_is_case_sensitive(client: AsyncClient) -> None:
    """用户名区分大小写（SQLite 的字符串比较默认区分大小写）。"""
    await _register(client, "CaseUser")

    resp = await client.post(LOGIN_URL, json={"username": "caseuser", "password": PASSWORD})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# token 类型隔离
# ---------------------------------------------------------------------------
async def test_refresh_token_cannot_be_used_as_access_token(client: AsyncClient) -> None:
    """refresh token 有效期 7 天，若能当 access token 用，短期凭证设计就失效了。"""
    await _register(client, "type_isolation")
    resp = await client.post(
        LOGIN_URL, json={"username": "type_isolation", "password": PASSWORD}
    )
    body = resp.json()

    assert decode_token(body["access_token"], "access") is not None
    assert decode_token(body["access_token"], "refresh") is None
    assert decode_token(body["refresh_token"], "access") is None
    assert decode_token(body["refresh_token"], "refresh") is not None


async def test_refresh_token_expires_later_than_access_token(client: AsyncClient) -> None:
    await _register(client, "exp_check")
    body = (
        await client.post(LOGIN_URL, json={"username": "exp_check", "password": PASSWORD})
    ).json()

    access_payload = decode_token(body["access_token"], "access")
    refresh_payload = decode_token(body["refresh_token"], "refresh")

    assert refresh_payload["exp"] > access_payload["exp"]
    # refresh 应比 access 晚约 7 天 - 30 分钟
    diff_days = (refresh_payload["exp"] - access_payload["exp"]) / 86400
    assert 6.9 < diff_days < 7.0


# ---------------------------------------------------------------------------
# 失败路径
# ---------------------------------------------------------------------------
async def test_wrong_password_returns_401(client: AsyncClient) -> None:
    await _register(client, "wrong_pw")

    resp = await client.post(
        LOGIN_URL, json={"username": "wrong_pw", "password": "WrongPassword1!"}
    )

    assert resp.status_code == 401
    assert resp.json()["code"] == "INVALID_CREDENTIALS"


async def test_unknown_username_returns_401(client: AsyncClient) -> None:
    resp = await client.post(
        LOGIN_URL, json={"username": "no_such_user", "password": PASSWORD}
    )

    assert resp.status_code == 401
    assert resp.json()["code"] == "INVALID_CREDENTIALS"


async def test_unknown_user_and_wrong_password_are_indistinguishable(
    client: AsyncClient,
) -> None:
    """用户名枚举防护：两种失败的响应必须逐字节一致。

    如果「用户不存在」和「密码错误」返回不同消息，攻击者就能先枚举出
    有效用户名列表，再针对性爆破密码。
    """
    await _register(client, "enum_target")

    wrong_pw = await client.post(
        LOGIN_URL, json={"username": "enum_target", "password": "WrongPassword1!"}
    )
    no_user = await client.post(
        LOGIN_URL, json={"username": "definitely_not_exists", "password": PASSWORD}
    )

    assert wrong_pw.status_code == no_user.status_code == 401
    assert wrong_pw.text == no_user.text
    assert wrong_pw.json() == no_user.json()


async def test_inactive_user_cannot_login(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用账号必须拒绝登录，且响应与密码错误一致。"""
    await _register(client, "inactive_user")

    result = await db_session.execute(
        select(User).where(User.username == "inactive_user")
    )
    user = result.scalar_one()
    user.is_active = False
    await db_session.commit()

    resp = await client.post(
        LOGIN_URL, json={"username": "inactive_user", "password": PASSWORD}
    )

    assert resp.status_code == 401
    assert resp.json()["code"] == "INVALID_CREDENTIALS"
    # 不能暴露「账号已停用」这个信息
    assert "停用" not in resp.text


async def test_inactive_user_response_matches_wrong_password(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用账号的响应也要和密码错误完全一致，否则同样能枚举用户。"""
    await _register(client, "inactive_same")
    await _register(client, "active_same")

    result = await db_session.execute(
        select(User).where(User.username == "inactive_same")
    )
    user = result.scalar_one()
    user.is_active = False
    await db_session.commit()

    inactive = await client.post(
        LOGIN_URL, json={"username": "inactive_same", "password": PASSWORD}
    )
    wrong_pw = await client.post(
        LOGIN_URL, json={"username": "active_same", "password": "WrongPassword1!"}
    )

    assert inactive.status_code == wrong_pw.status_code
    assert inactive.text == wrong_pw.text


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------
async def test_login_missing_fields_returns_422(client: AsyncClient) -> None:
    assert (await client.post(LOGIN_URL, json={})).status_code == 422
    assert (await client.post(LOGIN_URL, json={"username": "x"})).status_code == 422


async def test_login_password_has_no_charset_restriction(client: AsyncClient) -> None:
    """登录接口的密码不做字符集校验 —— 只判断能否匹配。

    校验规则应该在注册时严格、登录时宽松。若登录也加校验，
    一旦将来放宽注册规则，老用户就会连登录都做不到。
    这里验证含非 ASCII 的密码能正常走到认证逻辑（返回 401 而不是 422）。
    """
    resp = await client.post(
        LOGIN_URL, json={"username": "anyone", "password": "任意非ASCII密码"}
    )

    assert resp.status_code == 401  # 认证失败，而不是格式校验失败


async def test_login_with_empty_password_returns_401_not_500(client: AsyncClient) -> None:
    """空密码不应导致 500。"""
    await _register(client, "empty_pw_user")

    resp = await client.post(
        LOGIN_URL, json={"username": "empty_pw_user", "password": ""}
    )

    assert resp.status_code == 401


async def test_login_with_overlong_password_returns_401_not_500(client: AsyncClient) -> None:
    """超长密码不应导致 500（verify_password 内部会安全返回 False）。"""
    await _register(client, "long_pw_user")

    resp = await client.post(
        LOGIN_URL, json={"username": "long_pw_user", "password": "A" * 500}
    )

    assert resp.status_code == 401
