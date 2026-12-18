"""Redis 客户端单例（Sprint 5 Step 5.2）。

============= 这个模块为什么这么小 =============

它**只负责"拿到一个能用的客户端"**，不含任何业务逻辑
（限流、黑名单都在 Step 5.3 及以后）。这样做的原因：
"连得上 / 关得掉 / 关掉不影响" 是一个**可以单独验证**的性质，
混在业务里就很难判断"这次失败是 Redis 的问题还是业务逻辑的问题"。

============= 三条约定（Step 5.3 起都依赖它们）=============

1. **未启用时返回 `None`，而不是抛异常、也不是返回一个空实现。**

   为什么不用"空实现"（no-op stub）：那样调用方就不用写判断，
   于是"我以为 Redis 是开着的"这种 bug **永远不会暴露** ——
   限流会静默失效，而且代码看起来完全正常。

   返回 `None` 强制调用方做一次显式判断，判断动作本身就是一次提醒。

2. **调用方的降级方向是"放行"，不是"崩溃"。**

   Redis 挂了不该让整个应用不能登录。所以拿不到客户端（`None`）
   或命令报错时，业务上应当**放行并记日志**，而不是抛 500。

   ⚠️ 但"放行"必须**留下痕迹**：静默放行等于没有限流。
   所以启动时会打一条明确的警告（见 `main.py`），
   而且 `APP_ENV=prod` + 未启用会直接**拒绝启动**（见 `validate_for_startup`）。

3. **连接是惰性的 —— 建客户端不连服务器。**

   `from_url()` 只解析地址、不会建立连接，第一次执行命令时才连。
   所以 Redis 没起来时 `get_redis()` 不会失败，失败会发生在**第一次命令**上。

   这是有意的：否则应用启动就依赖 Redis 的可用性，
   而 Redis 只承担限流/黑名单这类"增强"功能，不该是启动的硬依赖。
"""

from __future__ import annotations

import re

from redis.asyncio import Redis, from_url

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# 单例。与 get_llm / get_vector_store / get_chat_model 同一个模式。
_redis: Redis | None = None

# 把 URL 里的密码遮掉再打日志。Redis URL 形如
# redis://:password@host:6379/0 —— 直接打出来等于把口令写进日志文件。
_PASSWORD_RE = re.compile(r"://([^:/@]*):([^@]*)@")


def _mask_url(url: str) -> str:
    """遮掉 URL 里的密码部分，用于日志。"""
    return _PASSWORD_RE.sub(r"://\1:***@", url)


def get_redis() -> Redis | None:
    """返回 Redis 客户端；未启用时返回 `None`。

    ⚠️ 返回 `None` 是**契约**，不是意外：调用方必须判断。
       降级方向是"放行 + 记日志"（见模块 docstring 第 1、2 条）。

    ⚠️ 这里不做连接探测（不打 PING）：那会把"建客户端"变成一次网络往返，
       而且每次调用都要付出代价。连接是否可用由**第一次真实命令**回答，
       调用方本来就该处理命令异常。
    """
    global _redis
    if not settings.REDIS_ENABLED:
        return None
    if _redis is None:
        _redis = from_url(
            settings.REDIS_URL,
            # 返回 str 而不是 bytes。计数器、JSON、jti 都是文本，
            # 不设的话每个调用点都要 `.decode()`，漏一个就是
            # "b'5' != '5'" 这种很难一眼看出的比较失败。
            decode_responses=True,
        )
        logger.info("Redis 客户端已创建", url=_mask_url(settings.REDIS_URL))
    return _redis


async def close_redis() -> None:
    """关闭连接池。应用关闭时调用。

    ⚠️ 必须真的被调用：`main.py` 的关闭流程里记着一次事故 ——
       `close_*` 定义了却从没调用，后果是连接池泄漏 + Qdrant 目录锁不释放。

    ⚠️ 用 `aclose()` 而不是 `close()`：redis-py 5.x 起
       `close()` 是同步的**废弃别名**，在 async 上下文里用它
       等于把关闭动作丢进后台、调用方无法确认真的关掉了。
    """
    global _redis
    if _redis is not None:
        # ⚠️ 显式传 `close_connection_pool=True`，不依赖默认值。
        #
        # 实测：`from_url()` 建出来的客户端 `auto_close_connection_pool` 恰好是 True，
        # 所以单写 `aclose()` 也能关掉池 —— 但这个默认值随版本变过，
        # 靠它等于"关闭动作是否生效"取决于第三方库的默认值。写显式的最省心。
        #
        # ⚠️ 关闭后**旧客户端对象还能用**（再发命令时连接池会重建连接），
        #    这是 redis-py 的正常设计，不是泄漏。
        #    所以"关没关掉"不能用"再 ping 一次会不会报错"来判断 ——
        #    要看连接对象自己的 `is_connected`（socket 是否断开）。
        await _redis.aclose(close_connection_pool=True)
        _redis = None
        logger.info("Redis 连接已关闭")
