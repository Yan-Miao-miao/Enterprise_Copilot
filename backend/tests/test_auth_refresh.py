"""refresh 接口（POST /auth/refresh）的测试。

重点覆盖：
    1. 正常路径：有效 refresh token 能换到新 access token，且**新 token 真的可用**
    2. token 类型隔离：access token 不能拿来换新 token
    3. 权限可立即撤销：停用 / 删除用户后，旧 refresh token 立即失效
    4. 非法凭证（篡改、错误密钥、过期、垃圾串）一律 401
    5. 当前版本刻意不做 rotation —— 这是取舍，不是遗漏

为什么必须有「正向用例」：
    这个接口曾经因为 response_model 写错而返回 500，但所有负向用例
    （非法 token → 401）都是通过的 —— 因为 401 看起来「正确」。
    只有一条 assert status_code == 200 能拦住这类问题。
"""

from __future__ import annotations

import base64
import json
import time

from httpx import AsyncClient
from jose import jwt as jose_jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.user import User

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
REFRESH_URL = "/api/v1/auth/refresh"
ME_URL = "/api/v1/auth/me"
PASSWORD = "MyP@ssw0rd!2024"


async def _register_and_login(client: AsyncClient, username: str) -> dict[str, str]:
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _get_user(db_session: AsyncSession, username: str) -> User:
    result = await db_session.execute(select(User).where(User.username == username))
    return result.scalar_one()


def _forge_refresh_token(user_id: int, *, key: str, exp_offset: int = 3600) -> str:
    """手工签发一个 refresh token，用于构造过期 / 错误密钥等边界输入。

    为什么不用 create_refresh_token：它固定使用 settings 里的 7 天有效期，
    无法造出「已过期」的 token。
    """
    return jose_jwt.encode(
        {"sub": str(user_id), "exp": time.time() + exp_offset, "type": "refresh"},
        key,
        algorithm=settings.JWT_ALGORITHM,
    )


# ---------------------------------------------------------------------------
# 成功路径（最重要：能拦住「负向全过但正向挂了」的问题）
# ---------------------------------------------------------------------------
async def test_refresh_returns_new_access_token(client: AsyncClient) -> None:
    tokens = await _register_and_login(client, "refresh_ok")

    resp = await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["access_token"]
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 1800  # 30 分钟


async def test_refreshed_access_token_actually_works(client: AsyncClient) -> None:
    """换来的 token 必须真的能通过认证 —— 不能只看状态码 200。"""
    tokens = await _register_and_login(client, "refresh_usable")

    refreshed = (
        await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})
    ).json()

    resp = await client.get(ME_URL, headers=_auth(refreshed["access_token"]))

    assert resp.status_code == 200
    assert resp.json()["username"] == "refresh_usable"


async def test_refreshed_token_belongs_to_the_same_user(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """换发的新 token 必须指向原用户，不能串到别人身上。"""
    tokens = await _register_and_login(client, "refresh_owner")

    refreshed = (
        await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})
    ).json()
    resp = await client.get(ME_URL, headers=_auth(refreshed["access_token"]))

    user = await _get_user(db_session, "refresh_owner")
    assert resp.json()["id"] == user.id


async def test_refresh_does_not_leak_password(client: AsyncClient) -> None:
    """回归防护：token 与响应体都不能含明文密码。"""
    tokens = await _register_and_login(client, "refresh_leak")

    resp = await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})

    assert PASSWORD not in resp.text
    assert "password" not in resp.text


# ---------------------------------------------------------------------------
# rotation：Sprint 5 Step 5.3b 起的行为
#
# ⚠️ 这两条是**故意改掉**的，不是意外失败（原 docstring 里就写明了
#    "Sprint 5 引入 Redis 黑名单后应故意改掉它"）。
#    Redis 打开时的 rotation / 重放 / 家族吊销行为见 test_auth_rotation.py。
# ---------------------------------------------------------------------------
async def test_refresh_returns_a_new_refresh_token(client: AsyncClient) -> None:
    """刷新响应必须带上**新的** refresh token。

    ⚠️ Sprint 5 之前这里断言的是"**不**返回 refresh_token"，那是有意的取舍：
       无服务端状态时换发新的并不更安全（旧的无法作废）。

       Step 5.3b 引入 Redis 后前提变了：
       这次刷新会把**用过的那个** refresh 拉黑，所以必须回传新的 ——
       否则客户端第一次刷新后就再也没有可用凭证了。
    """
    tokens = await _register_and_login(client, "no_rotation")

    resp = await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})

    assert resp.status_code == 200
    body = resp.json()
    assert "refresh_token" in body
    assert body["refresh_token"] != tokens["refresh_token"], "必须是新的，不能原样返回旧的"


async def test_same_refresh_token_can_be_reused_when_redis_disabled(
    client: AsyncClient,
) -> None:
    """⚠️ 这是**降级行为**，不是设计目标。

    `REDIS_ENABLED=False`（默认）时黑名单写不进去，所以吊销完全不生效，
    同一个 refresh token 可以重复使用 —— **测试默认跑在这个模式下**。

    Redis 打开时正确行为是"第二次使用 -> 401 并且吊销整个家族"
    （见 `test_auth_rotation.py::test_replayed_refresh_token_revokes_the_whole_family`）。

    生产环境靠 `config.validate_for_startup` 拦住"prod 且未启用 Redis"，
    所以这个降级只存在于本地/测试环境。
    """
    tokens = await _register_and_login(client, "reuse_refresh")
    refresh_token = tokens["refresh_token"]

    first = await client.post(REFRESH_URL, json={"refresh_token": refresh_token})
    second = await client.post(REFRESH_URL, json={"refresh_token": refresh_token})

    assert first.status_code == 200
    assert second.status_code == 200


# ---------------------------------------------------------------------------
# token 类型隔离
# ---------------------------------------------------------------------------
async def test_access_token_cannot_be_used_to_refresh(client: AsyncClient) -> None:
    """access token 只有 30 分钟，若能拿来换新 token，短期凭证设计就失效了。"""
    tokens = await _register_and_login(client, "access_as_refresh")

    resp = await client.post(REFRESH_URL, json={"refresh_token": tokens["access_token"]})

    assert resp.status_code == 401


async def test_refresh_token_cannot_access_business_endpoint(client: AsyncClient) -> None:
    """反向隔离：refresh token 有效期 7 天，绝不能直接访问业务接口。"""
    tokens = await _register_and_login(client, "refresh_as_access")

    resp = await client.get(ME_URL, headers=_auth(tokens["refresh_token"]))

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 权限可立即撤销（这个接口存在的最重要理由）
# ---------------------------------------------------------------------------
async def test_inactive_user_refresh_token_is_rejected(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """停用用户后，其旧 refresh token 必须立刻失效。

    JWT 是无状态的，签出去就管不着。如果刷新时不查库校验 is_active，
    被停用的用户只要拿着有效期 7 天的 refresh token，就能无限换发新的
    access token —— 停用操作等于没做。

    这条测试锁住「刷新时必须查库」这个决策：将来若有人为了性能
    去掉那次查询，这里会立刻失败。
    """
    tokens = await _register_and_login(client, "inactive_refresh")

    user = await _get_user(db_session, "inactive_refresh")
    user.is_active = False
    await db_session.commit()

    resp = await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})

    assert resp.status_code == 401


async def test_deleted_user_refresh_token_is_rejected(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """场景：token 未过期，但用户已被删除。"""
    tokens = await _register_and_login(client, "deleted_refresh")

    user = await _get_user(db_session, "deleted_refresh")
    await db_session.delete(user)
    await db_session.commit()

    resp = await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})

    assert resp.status_code == 401


async def test_role_change_reflected_in_refreshed_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """降级后换发的新 token 不能还带着旧角色。

    因为角色根本不写进 token（每次请求都查库读 role），换发只是重新签一个
    sub 相同的 token，权限自然跟随数据库。这条测试确认这个设计仍然成立。
    """
    tokens = await _register_and_login(client, "role_refresh")

    user = await _get_user(db_session, "role_refresh")
    user.role = "admin"
    await db_session.commit()

    refreshed = (
        await client.post(REFRESH_URL, json={"refresh_token": tokens["refresh_token"]})
    ).json()
    resp = await client.get(ME_URL, headers=_auth(refreshed["access_token"]))

    assert resp.status_code == 200
    assert resp.json()["role"] == "admin"


# ---------------------------------------------------------------------------
# 非法凭证
# ---------------------------------------------------------------------------
async def test_garbage_token_returns_401(client: AsyncClient) -> None:
    resp = await client.post(REFRESH_URL, json={"refresh_token": "not-a-jwt"})

    assert resp.status_code == 401


async def test_empty_token_returns_401(client: AsyncClient) -> None:
    """空串不应导致 500（decode_token 内部会安全返回 None）。"""
    resp = await client.post(REFRESH_URL, json={"refresh_token": ""})

    assert resp.status_code == 401


async def test_token_signed_with_wrong_key_returns_401(client: AsyncClient) -> None:
    tokens = await _register_and_login(client, "wrong_key_refresh")
    forged = _forge_refresh_token(1, key="attacker-key")

    resp = await client.post(REFRESH_URL, json={"refresh_token": forged})

    assert resp.status_code == 401
    assert tokens["refresh_token"] != forged


async def test_expired_refresh_token_returns_401(client: AsyncClient, db_session: AsyncSession) -> None:
    """refresh token 也有过期时间，过期后必须重新登录。"""
    await _register_and_login(client, "expired_refresh")
    user = await _get_user(db_session, "expired_refresh")

    expired = _forge_refresh_token(user.id, key=settings.JWT_SECRET_KEY, exp_offset=-10)

    resp = await client.post(REFRESH_URL, json={"refresh_token": expired})

    assert resp.status_code == 401


async def test_tampered_subject_returns_401(client: AsyncClient) -> None:
    """篡改 sub 冒充他人必须被签名校验拦下。"""
    tokens = await _register_and_login(client, "tamper_refresh")
    header, payload_b64, signature = tokens["refresh_token"].split(".")

    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))
    payload["sub"] = "1"  # 冒充 id=1 的用户
    new_payload = (
        base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    )

    resp = await client.post(REFRESH_URL, json={"refresh_token": f"{header}.{new_payload}.{signature}"})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 失败响应一致性 + 输入校验
# ---------------------------------------------------------------------------
async def test_all_refresh_failures_return_identical_response(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """四种失败场景的响应必须逐字节一致。

    理由同登录接口：如果响应有差异，攻击者就能据此推断
    token 是「格式错」「签名错」还是「用户已停用」，
    进而判断某个账号是否存在、是否被停用。
    """
    tokens = await _register_and_login(client, "identical_refresh")
    await _register_and_login(client, "identical_inactive")

    inactive_user = await _get_user(db_session, "identical_inactive")
    inactive_tokens = (
        await client.post(LOGIN_URL, json={"username": "identical_inactive", "password": PASSWORD})
    ).json()
    inactive_user.is_active = False
    await db_session.commit()

    responses = [
        await client.post(REFRESH_URL, json={"refresh_token": "not-a-jwt"}),
        await client.post(REFRESH_URL, json={"refresh_token": ""}),
        await client.post(REFRESH_URL, json={"refresh_token": tokens["access_token"]}),
        await client.post(REFRESH_URL, json={"refresh_token": inactive_tokens["refresh_token"]}),
    ]

    for resp in responses:
        assert resp.status_code == 401
    assert len({r.text for r in responses}) == 1, [r.text for r in responses]


async def test_missing_field_returns_422(client: AsyncClient) -> None:
    assert (await client.post(REFRESH_URL, json={})).status_code == 422
