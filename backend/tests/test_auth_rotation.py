"""refresh rotation / 重放检测 / `/logout` 的测试（Sprint 5 Step 5.3b）。

⚠️ 这些用例需要**真实 Redis**（吊销状态存在那里）——
   不可达时跳过，"没装 Docker 也能跑测试"的前提继续成立。

⚠️ 关于测试数量：这一步按约定压缩了用例数，一条覆盖一组相关断言，
   不再为每个边界单开一条。但**三条安全性质一条都不能少**：
   重放检测、家族吊销、`/logout` 真正生效。
"""

from __future__ import annotations

import socket

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.redis import close_redis, get_redis

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
ME = "/api/v1/auth/me"
PASSWORD = "MyP@ssw0rd!2024"


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


needs_redis = pytest.mark.skipif(
    not _port_open("127.0.0.1", 6379),
    reason="本机 6379 没有 Redis（docker compose up -d redis）",
)


@pytest.fixture
async def redis_on(monkeypatch: pytest.MonkeyPatch):
    """打开 Redis（吊销才会生效），并在前后清掉 jwt:* 键。"""
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
    # ⚠️ 打开 Redis 会**连带打开登录限流**（两者共用这个开关），
    #    而本文件每个用例都要注册+登录，全套测试又都来自同一个虚拟 IP ——
    #    于是第 6 次登录就被自己的限流打回 429（实测踩到，两条用例因此失败）。
    #    本文件不测限流，所以直接把配额调高；限流本身在 test_rate_limit.py 测。
    monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_PER_MINUTE", 10_000)
    await close_redis()
    await _clear()

    yield

    await _clear()
    await close_redis()


async def _clear() -> None:
    """清掉本文件制造的吊销键。

    不清的话用例之间会互相影响（前一个用例吊销了用户家族，
    后一个用例刚登录就被判为已吊销），表现是"单独跑通过、一起跑失败"。
    """
    client = get_redis()
    if client is None:
        return
    from redis.exceptions import RedisError

    try:
        async for key in client.scan_iter(match="jwt:*", count=100):
            await client.delete(key)
    except RedisError:  # pragma: no cover
        pass


async def _tokens(client: AsyncClient, username: str) -> dict:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 1. rotation 本身
# ---------------------------------------------------------------------------
@needs_redis
async def test_rotation_issues_fresh_tokens_and_invalidates_the_old_one(
    client: AsyncClient, redis_on
) -> None:
    """一次刷新 = 换一对新凭证，且**旧的立即失效**（这是 rotation 的全部意义）。"""
    t = await _tokens(client, "rot_basic")
    old_refresh = t["refresh_token"]

    first = await client.post(REFRESH, json={"refresh_token": old_refresh})
    assert first.status_code == 200, first.text
    new = first.json()

    assert new["refresh_token"] != old_refresh
    # 新 access token 能用
    assert (await client.get(ME, headers=_auth(new["access_token"]))).status_code == 200
    # 旧的不能再用（重放）
    again = await client.post(REFRESH, json={"refresh_token": old_refresh})
    assert again.status_code == 401


# ---------------------------------------------------------------------------
# 2. 重放检测与家族吊销（本步最关键的安全性质）
# ---------------------------------------------------------------------------
@needs_redis
async def test_replayed_refresh_token_revokes_the_whole_family(
    client: AsyncClient, redis_on
) -> None:
    """⚠️ 检测到重放 -> **整个家族**作废，包括合法用户手上那个新的。

    为什么必须连新的也作废：重放意味着这个 refresh token 可能已被窃取，
    但我们**无法分辨**现在用的是攻击者还是用户 —— 所以两条链一起断，
    让用户重新登录。这是标准做法（refresh token reuse detection）。
    """
    t = await _tokens(client, "rot_replay")
    old_refresh = t["refresh_token"]

    # 正常用一次，拿到新的
    good = (await client.post(REFRESH, json={"refresh_token": old_refresh})).json()
    new_refresh = good["refresh_token"]

    # 攻击者用**旧的**重放
    replay = await client.post(REFRESH, json={"refresh_token": old_refresh})
    assert replay.status_code == 401

    # 家族已被吊销：合法用户手上那个新的也失效
    after = await client.post(REFRESH, json={"refresh_token": new_refresh})
    assert after.status_code == 401, "家族没有一起吊销 —— 攻击者仍可能与用户并存"

    # 连 access token 也一起失效（家族吊销是按签发时间判的）
    assert (await client.get(ME, headers=_auth(good["access_token"]))).status_code == 401


@needs_redis
async def test_replay_response_is_identical_to_other_failures(
    client: AsyncClient, redis_on
) -> None:
    """⚠️ 重放的响应必须与其余失败**逐字节一致**。

    给它单独的错误消息不仅会破坏既有的一致性测试，更等于告诉攻击者
    "这个 token 曾经有效"（正是那条测试要防的信息泄漏）。
    """
    t = await _tokens(client, "rot_identical")
    refresh_token = t["refresh_token"]
    await client.post(REFRESH, json={"refresh_token": refresh_token})  # 用掉
    replayed = await client.post(REFRESH, json={"refresh_token": refresh_token})

    others = [
        await client.post(REFRESH, json={"refresh_token": "not-a-jwt"}),
        await client.post(REFRESH, json={"refresh_token": ""}),
        await client.post(REFRESH, json={"refresh_token": t["access_token"]}),
    ]

    assert replayed.status_code == 401
    bodies = {replayed.text, *(r.text for r in others)}
    assert len(bodies) == 1, f"响应不一致（泄漏了失败原因）: {bodies}"


@needs_redis
async def test_blacklist_ttl_matches_remaining_lifetime(
    client: AsyncClient, redis_on
) -> None:
    """⚠️ 黑名单 TTL 必须跟着 token 的**剩余**有效期走，不能写死天数。

    ⚠️ 怎么才能验证这一点：刚签发的 refresh token 剩余期**恰好等于**
       默认的 7 天，所以直接看 TTL 是分不出"跟着剩余期"和"写死 7 天"的。
       这里**造一个只剩 90 秒**的 refresh token —— TTL 应当接近 90，
       而不是 604800。
    """
    from datetime import timedelta

    from app.core.security import (
        create_refresh_token,
        decode_token,
        token_jti,
    )

    t = await _tokens(client, "rot_ttl")
    user_id = decode_token(t["refresh_token"], "refresh")["sub"]

    short = create_refresh_token(user_id, timedelta(seconds=90))
    short_jti = token_jti(decode_token(short, "refresh"))

    resp = await client.post(REFRESH, json={"refresh_token": short})
    assert resp.status_code == 200, resp.text

    ttl = await get_redis().ttl(f"jwt:blacklist:{short_jti}")

    assert ttl is not None and 0 < ttl <= 90, (
        f"黑名单 TTL 应当接近该 token 的剩余有效期 90 秒，实际 {ttl}；"
        f"若约等于 604800 说明写死了 7 天"
    )


# ---------------------------------------------------------------------------
# 3. /logout
# ---------------------------------------------------------------------------
@needs_redis
async def test_logout_really_revokes(client: AsyncClient, redis_on) -> None:
    """⚠️ `/logout` 之后，原 access token 必须**立即**失效。

    这正是 Sprint 1 说"硬做一个只返回 200 的 /logout 是假装实现了功能"
    所指的那件事 —— 现在它真的做了。
    """
    t = await _tokens(client, "rot_logout")
    assert (await client.get(ME, headers=_auth(t["access_token"]))).status_code == 200

    resp = await client.post(LOGOUT, headers=_auth(t["access_token"]))
    assert resp.status_code == 200

    assert (await client.get(ME, headers=_auth(t["access_token"]))).status_code == 401


@needs_redis
async def test_logout_also_kills_the_refresh_token(
    client: AsyncClient, redis_on
) -> None:
    """⚠️ 登出必须连 refresh token 一起作废，否则登出**等于没登出**。

    只拉黑 access token 的话，客户端拿手里的 refresh 一刷新就又是一条
    好 access token —— 这是最容易漏掉、也最容易被当成"已经做了"的地方。
    """
    t = await _tokens(client, "rot_logout_refresh")

    await client.post(LOGOUT, headers=_auth(t["access_token"]))

    resp = await client.post(REFRESH, json={"refresh_token": t["refresh_token"]})
    assert resp.status_code == 401, "登出后 refresh 仍可用 —— 登出被绕过了"


@needs_redis
async def test_relogin_works_after_logout(client: AsyncClient, redis_on) -> None:
    """登出后重新登录必须立刻可用。

    ⚠️ 这条防的是一个很容易踩的坑：家族吊销是按**秒级**签发时间判的
       （`iat <= revoked_at`），如果登出和重新登录落在同一秒，
       新 token 会被误判为已吊销 —— 表现是"刚登录就被踢出去"。
       所以登录成功时会**清掉**吊销标记（见 `clear_session_revocation`）。
    """
    t = await _tokens(client, "rot_relogin")
    await client.post(LOGOUT, headers=_auth(t["access_token"]))

    fresh = await _tokens(client, "rot_relogin")  # 同一秒内重新登录

    assert (await client.get(ME, headers=_auth(fresh["access_token"]))).status_code == 200


# ---------------------------------------------------------------------------
# 4. 降级：Redis 关闭时不崩（吊销静默失效，但服务可用）
# ---------------------------------------------------------------------------
async def test_redis_off_keeps_auth_working(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redis 关闭时认证链路必须照常工作（吊销不生效，但不能报错）。"""
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    await close_redis()

    t = await _tokens(client, "rot_off")
    assert (await client.get(ME, headers=_auth(t["access_token"]))).status_code == 200
    assert (await client.post(REFRESH, json={"refresh_token": t["refresh_token"]})).status_code == 200
