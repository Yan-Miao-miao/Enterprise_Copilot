"""token 吊销：黑名单与家族吊销（Sprint 5 Step 5.3b）。

============= 为什么需要它 =============

JWT 是无状态的：签出去就在有效期内一直有效，**服务端无法回收**。
Sprint 1 因此有两个明确的欠账（PROJECT_NOTES 决策 2 / 决策 3）：

    - 刻意不做 refresh rotation（没有服务端状态时并不更安全）
    - 不做 `/logout`（"硬做一个只返回 200 却什么都不做的 /logout，
      是假装实现了功能，比缺口明确更危险"）

有了 Redis 之后这两个前提都消失了，这里就是那两笔欠账的偿还。

============= 两个键，两种语义 =============

    jwt:blacklist:{jti}        单个 token 作废（`/logout`、已用过的 refresh）
    jwt:revoked_at:{user_id}   家族吊销：该用户在此时间**及之前**签发的全部作废

为什么需要两种：单独拉黑只能处理"这一个 token"。
刷新接口检测到**重放**（同一个 refresh 被用了第二次）时，
说明 token 可能已被窃取 —— 这时要作废的是**整个家族**，
包括攻击者手上那个和用户手上那个。

============= ⚠️ 降级方向：放行（并记日志）=============

Redis 不可用时 `is_*` 一律返回"未吊销"。这与限流一致：
Redis 只承担增强功能，它挂了不该让全站无法认证。

⚠️ 代价必须说清楚：**这意味着 Redis 挂了的时候 `/logout` 是无效的。**
生产环境靠 `validate_for_startup` 拦住（未启用 Redis 直接拒绝启动），
本地/测试环境则是可接受的降级。
"""

from __future__ import annotations

import time

from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.core.metrics import token_revocations_total
from app.core.redis import get_redis
from app.core.security import REFRESH_TOKEN_EXPIRE

logger = get_logger(__name__)

BLACKLIST_PREFIX = "jwt:blacklist:"
REVOKED_AT_PREFIX = "jwt:revoked_at:"


def _blacklist_key(jti: str) -> str:
    return f"{BLACKLIST_PREFIX}{jti}"


def _revoked_key(user_id: int | str) -> str:
    return f"{REVOKED_AT_PREFIX}{user_id}"


async def blacklist_token(jti: str, ttl_seconds: int) -> bool:
    """把单个 token 拉黑。返回是否真的写进去了。

    TTL 必须是**该 token 的剩余有效期**（见 `token_remaining_seconds`），
    过期后黑名单条目就没有意义了（token 本身也失效了）。
    """
    if ttl_seconds <= 0:
        # token 已经过期 —— 无需拉黑：它本来就无效了。
        # 不写的话还能省一个键（过期 token 是最常见的"已失效"情形）。
        return False

    client = get_redis()
    if client is None:
        return False

    try:
        await client.set(_blacklist_key(jti), "1", ex=ttl_seconds)
        token_revocations_total.labels(kind="blacklist").inc()
        return True
    except RedisError as exc:
        logger.warning(
            "拉黑 token 失败（本次未生效）",
            error=f"{type(exc).__name__}: {exc}",
        )
        return False


async def is_blacklisted(jti: str | None) -> bool:
    """该 jti 是否已被拉黑。

    `jti` 为 None（Sprint 5 之前的旧格式 token）→ 返回 False：
    那些 token 无法按 jti 吊销，只能等它过期。这是过渡期的现实。
    """
    if not jti:
        return False

    client = get_redis()
    if client is None:
        return False

    try:
        return bool(await client.exists(_blacklist_key(jti)))
    except RedisError as exc:
        logger.warning(
            "查询黑名单失败（按未拉黑处理）",
            error=f"{type(exc).__name__}: {exc}",
        )
        return False


async def revoke_user_sessions(user_id: int | str) -> bool:
    """吊销该用户**当前已签发**的全部 token（家族吊销）。

    做法是记下"吊销发生在什么时候"，而不是枚举所有 token ——
    我们并没有保存签发记录，也无法枚举。

    TTL 取 refresh token 的有效期：比它更早的 marker 没有意义
    （到那时所有旧 refresh token 都已自然过期）。
    """
    client = get_redis()
    if client is None:
        return False

    now = int(time.time())
    ttl = int(REFRESH_TOKEN_EXPIRE.total_seconds())
    try:
        await client.set(_revoked_key(user_id), str(now), ex=ttl)
        token_revocations_total.labels(kind="family").inc()
        logger.warning("已吊销该用户全部会话", user_id=str(user_id), revoked_at=now)
        return True
    except RedisError as exc:
        logger.warning(
            "家族吊销失败（本次未生效）",
            error=f"{type(exc).__name__}: {exc}",
        )
        return False


async def is_session_revoked(user_id: int | str, issued_at: int | None) -> bool:
    """该 token 是否落在家族吊销的时间点之前。

    ⚠️ 比较用 `<=` 而不是 `<`：`iat` 是**秒级**的，
       吊销与签发落在同一秒时用 `<` 会漏掉（攻击者的 token 恰好是同一秒签发的）。
       代价是同秒内重新登录拿到的 token 也会被判为已吊销 ——
       所以**登录成功时会清掉这个标记**（见 `clear_session_revocation`），
       新会话因此不受影响。
    """
    if issued_at is None:
        return False

    client = get_redis()
    if client is None:
        return False

    try:
        revoked_at = await client.get(_revoked_key(user_id))
    except RedisError as exc:
        logger.warning(
            "查询家族吊销标记失败（按未吊销处理）",
            error=f"{type(exc).__name__}: {exc}",
        )
        return False

    if revoked_at is None:
        return False
    try:
        return issued_at <= int(revoked_at)
    except (TypeError, ValueError):
        # 键里的值坏了（比如被人手工改过）。宁可放行也不要 500 ——
        # 认证失败应当是 401，而不是服务端错误。
        logger.warning("家族吊销标记的值不合法，按未吊销处理", value=str(revoked_at))
        return False


async def clear_session_revocation(user_id: int | str) -> None:
    """登录成功时清除家族吊销标记。

    为什么要清：吊销之后用户重新登录，新 token 的 `iat` 可能与
    `revoked_at` 同秒，按 `<=` 会被判为已吊销 —— 表现是
    "刚登录就被踢出去"，而且只在那一秒内偶发。

    登录需要密码，所以清除标记不会让攻击者受益。
    """
    client = get_redis()
    if client is None:
        return
    try:
        await client.delete(_revoked_key(user_id))
    except RedisError:
        pass
