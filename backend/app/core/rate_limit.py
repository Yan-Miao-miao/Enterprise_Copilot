"""限流（Sprint 5 Step 5.3）。

============= 设计要点 =============

**按什么限**（D5-4）：

    scope 是身份维度，不同 scope 各自独立计数：
        login       按 **IP**  —— 这时还没有登录用户，只能按 IP
        chat:rag    按 **用户** —— 按 IP 会误伤同一出口 IP 的整个办公室
        chat:agent  按 **用户**，但额度明显更低（见下）

**额度为什么按 scope 定而不是全局一个数**（D5-5）：

    一次 rag 问答   = 1 次 LLM + 1 次 rerank
    一次 agent 问答 = 2~6 次 LLM + 每次检索 1 次 rerank

    也就是同一个"1 次请求"的额度，agent 可能烧掉 6 倍。
    实测数据：agent 那批问题的**平均耗时 11.4 秒**、**11 次工具调用 / 10 题**。
    所以 agent 用单独的、明显更低的配额。

**算法：固定窗口计数器**（INCR + TTL），不是滑动窗口。

    ⚠️ 诚实说明它的弱点：固定窗口在**窗口边界**上最多能放过 2 倍配额
       （59 秒时打满，61 秒时又能打满）。
       滑动窗口要额外存时间戳（sorted set）或双计数器，代价明显更高。
       对本项目"防止单个用户刷爆付费 API"的目的，固定窗口足够 ——
       要精确到边界的话，应该在外层（网关）做，而不是在这里。

**降级方向：放行，但必须留痕**（D5-3 / Step 5.2 的契约）：

    Redis 未启用、或命令报错 -> **放行**并记日志。
    理由：Redis 挂了不该让整个应用不能登录。
    ⚠️ 但"静默放行"等于没有限流，所以 `APP_ENV=prod` 且未启用时
       启动自检会直接拒绝启动（见 config.validate_for_startup）。
"""

from __future__ import annotations

from dataclasses import dataclass

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.exceptions import RateLimitExceededError
from app.core.logging import get_logger
from app.core.metrics import rate_limited_total
from app.core.redis import get_redis

logger = get_logger(__name__)

#: 默认窗口：1 分钟。配额配置项的名字里写的就是 per_minute，保持一致。
DEFAULT_WINDOW_SECONDS = 60


@dataclass(frozen=True)
class RateLimitDecision:
    """一次计数的结果。`allowed=False` 时 `retry_after` 才有意义。"""

    allowed: bool
    limit: int
    used: int
    retry_after: int
    degraded: bool = False  # True = 没真限流（Redis 不可用），放行了


async def count_hit(
    *,
    scope: str,
    identity: str,
    limit: int,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
) -> RateLimitDecision:
    """记一次请求并判断是否超限。

    ⚠️ 计数器键必须有 TTL。没有 TTL 的话这个身份会被**永久**限流，
       而且只有重启 Redis 才能恢复 —— 这是限流实现里最危险的失败模式，
       所以下面用 `SET ... EX ... NX` 先建键（带着过期时间建成），再 INCR。
       反过来（先 INCR 再 EXPIRE）的话，进程在两步之间挂掉就会留下
       一个没有 TTL 的键。
    """
    key = f"rl:{scope}:{identity}"

    client = get_redis()
    if client is None:
        # 未启用 -> 放行。这里**不抛异常**：Redis 只承担"增强"功能。
        return RateLimitDecision(
            allowed=True, limit=limit, used=0,
            retry_after=0, degraded=True,
        )

    try:
        # 先建键（只在不存在时，且带着 TTL），再自增
        await client.set(key, 0, ex=window_seconds, nx=True)
        used = await client.incr(key)
        ttl = await client.ttl(key)

        if ttl is not None and ttl < 0:
            # 防御性兜底：键存在却没有过期时间（理论上不会发生，
            # 除非有人手工 SET 过）。不修的话这个身份会被永久限流。
            logger.warning("限流键没有 TTL，已补上", key=key)
            await client.expire(key, window_seconds)
            ttl = window_seconds
    except RedisError as exc:
        # ⚠️ 放行 + 记日志。**不要**把这里变成 raise：
        #    Redis 抖动不该导致全站登录失败。
        #    但要留下痕迹 —— 静默放行等于没有限流。
        logger.warning(
            "限流计数失败，本次放行",
            scope=scope,
            error=f"{type(exc).__name__}: {exc}",
        )
        return RateLimitDecision(
            allowed=True, limit=limit, used=0,
            retry_after=0, degraded=True,
        )

    retry_after = ttl if ttl and ttl > 0 else window_seconds
    return RateLimitDecision(
        allowed=used <= limit,
        limit=limit,
        used=used,
        retry_after=retry_after,
    )


async def enforce(
    *,
    scope: str,
    identity: str,
    limit: int,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
    hint: str = "",
) -> None:
    """超过配额就抛 `RateLimitExceededError`，否则什么也不做。

    Args:
        hint: 给用户的"怎么才能继续"的提示（如"可改用 RAG 模式"）。
              429 只说"你超了"是没用的 —— 用户需要出路。
    """
    decision = await count_hit(
        scope=scope, identity=identity, limit=limit,
        window_seconds=window_seconds,
    )
    if decision.allowed:
        return

    message = f"请求过于频繁（每 {window_seconds} 秒上限 {limit} 次），请 {decision.retry_after} 秒后重试"
    if hint:
        message = f"{message}；{hint}"

    logger.warning(
        "触发限流", scope=scope, identity=identity,
        used=decision.used, limit=limit, retry_after=decision.retry_after,
    )
    rate_limited_total.labels(scope=scope).inc()
    raise RateLimitExceededError(message, retry_after=decision.retry_after)


# ---------------------------------------------------------------------------
# 各 scope 的额度（集中在这里，便于一眼看清"哪里限得多、哪里限得少"）
# ---------------------------------------------------------------------------
async def enforce_login_by_ip(ip: str) -> None:
    """登录接口按 IP 限流。

    除了防暴力破解，它还有一个作用：**缓解登录的时间侧信道**。
    实测 `verify_password` 约 186ms，而"用户不存在"会立即返回，
    攻击者能靠响应时间区分两者。当时的决策是"先依赖限流，
    不在认证层做耗时对齐"（那样每次失败登录都烧 186ms CPU，
    反而可被用来做拒绝服务）。这条就是那个决策的落地。
    """
    await enforce(
        scope="login",
        identity=ip,
        limit=settings.RATE_LIMIT_LOGIN_PER_MINUTE,
    )


async def enforce_chat_by_user(user_id: int, mode: str) -> None:
    """问答接口按用户限流；agent 模式的额度单独且更低（D5-5）。"""
    if mode == "agent":
        await enforce(
            scope="chat:agent",
            identity=str(user_id),
            limit=settings.RATE_LIMIT_AGENT_PER_MINUTE,
            hint="也可以改用 RAG 模式提问（额度更高，但不做工具调用）",
        )
    else:
        await enforce(
            scope="chat:rag",
            identity=str(user_id),
            limit=settings.RATE_LIMIT_CHAT_PER_MINUTE,
        )
