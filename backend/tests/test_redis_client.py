"""Redis 客户端的测试（Sprint 5 Step 5.2）。

这一层要验证的性质只有三条，但每一条都对应一种"静默失效"：
    1. 关掉时返回 `None`（而不是空实现 —— 那会让"以为开着"永远不暴露）
    2. 连不上时**建客户端不炸**（惰性连接），失败发生在第一次命令
    3. 关闭后单例被释放（否则连接池泄漏）

⚠️ 与真实 Redis 交互的用例在 Redis 不可达时**跳过**，
   这样"没装 Docker 也能跑测试"这个 D2 前提仍然成立。
   但跳过不等于不验证 —— 只要 Redis 在，它们就会真的跑（本机已用容器验证过）。
"""

from __future__ import annotations

import socket

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core import redis as redis_module
from app.core.config import settings
from app.core.redis import _mask_url, close_redis, get_redis

# ---------------------------------------------------------------------------
# 探针：Redis 在不在（用裸 socket，不依赖 redis 库也不依赖 Docker CLI）
# ---------------------------------------------------------------------------
def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


REDIS_UP = _port_open("127.0.0.1", 6379)
needs_redis = pytest.mark.skipif(
    not REDIS_UP, reason="本机 6379 没有 Redis（docker compose up -d redis）"
)

# 一个确定连不上的端口：用来验证"惰性连接"
DEAD_URL = "redis://127.0.0.1:6399/0"


@pytest.fixture(autouse=True)
async def _reset_singleton():
    """每个用例前后都把单例清掉。

    不这么做的话，前一个用例建好的客户端会漏到下一个用例里，
    于是"关掉时返回 None"这类断言会因为**残留状态**而假通过或假失败。
    """
    await close_redis()
    yield
    await close_redis()


# ---------------------------------------------------------------------------
# 1. 关闭时降级
# ---------------------------------------------------------------------------
async def test_disabled_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """未启用 -> 返回 None（而不是抛异常，也不是空实现）。"""
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)

    assert get_redis() is None


async def test_disabled_does_not_raise_even_with_garbage_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使 URL 是垃圾，只要没启用就不该有任何反应。

    这条防的是"把连接动作写在了判断之前"这种写法 ——
    那样关掉 Redis 反而会因为解析地址而崩。
    """
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(settings, "REDIS_URL", "这不是一个 URL")

    assert get_redis() is None


async def test_close_when_never_created_is_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从没建过客户端就关闭，不能报错（关闭钩子会无条件调用它）。"""
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)

    await close_redis()  # 不抛异常即通过


# ---------------------------------------------------------------------------
# 2. 惰性连接（连不上也不该在建客户端时炸）
# ---------------------------------------------------------------------------
async def test_client_creation_does_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⚠️ Redis 连不上时，`get_redis()` 仍然**成功返回客户端**。

    这是有意的：Redis 只承担限流/黑名单这类"增强"功能，
    不该成为应用**启动**的硬依赖。失败要发生在第一次真实命令上，
    由调用方按"放行 + 记日志"处理。
    """
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", DEAD_URL)

    client = get_redis()

    assert client is not None, "建客户端不该失败"
    # 失败推迟到命令执行时 —— 而且必须是 redis 自己的异常类型，
    # 不是某些难以归类的底层错误（调用方要按类型决定是否降级）
    with pytest.raises(RedisConnectionError):
        await client.ping()


async def test_command_error_is_catchable_as_redis_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命令失败要能被 `redis.exceptions.RedisError` 统一捕获。

    Step 5.3 的限流会写 `except RedisError: 放行`。如果底层抛的是
    别的异常（比如 OSError），那个 except 就漏掉了 ——
    表现是"Redis 一挂，登录接口 500"，而限流的降级设计完全没起作用。
    """
    from redis.exceptions import RedisError

    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", DEAD_URL)

    with pytest.raises(RedisError):
        await get_redis().ping()  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 3. 单例与关闭
# ---------------------------------------------------------------------------
async def test_same_instance_is_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", DEAD_URL)

    assert get_redis() is get_redis()


async def test_close_releases_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """关闭后单例必须被释放，下次拿到的是**新**客户端。

    如果 `close_redis()` 只关连接、不把 `_redis` 置回 None，
    下次 `get_redis()` 会返回一个**已经关掉的**客户端 ——
    表现是"关闭过一次之后，所有 Redis 操作都失败"，而且只在重启后复现。
    """
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", DEAD_URL)

    first = get_redis()
    await close_redis()
    second = get_redis()

    assert first is not second


# ---------------------------------------------------------------------------
# 4. 密码不能进日志
# ---------------------------------------------------------------------------
def test_mask_url_hides_password() -> None:
    masked = _mask_url("redis://:s3cr3t@127.0.0.1:6379/0")

    assert "s3cr3t" not in masked
    assert "***" in masked
    assert masked.endswith("127.0.0.1:6379/0"), "主机与库号要保留，否则日志没用"


def test_mask_url_leaves_passwordless_url_alone() -> None:
    """没有密码的 URL 不该被改得看不懂。"""
    url = "redis://127.0.0.1:6379/0"

    assert _mask_url(url) == url


# ---------------------------------------------------------------------------
# 5. 配置自检：生产环境必须开 Redis
# ---------------------------------------------------------------------------
def test_prod_without_redis_fails_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """⚠️ 生产环境 + 未启用 Redis -> **拒绝启动**。

    这是本节最重要的一条约束：Redis 关闭时"限流和 token 吊销静默失效"，
    没有任何功能看起来是坏的。宁可起不来，也不要悄悄裸奔。
    """
    monkeypatch.setattr(settings, "APP_ENV", "prod")
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)

    with pytest.raises(RuntimeError) as exc:
        settings.validate_for_startup()

    assert "REDIS_ENABLED" in str(exc.value)


def test_local_without_redis_starts_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    """本地/测试环境不启用 Redis 必须能正常启动（D2 的前提）。"""
    monkeypatch.setattr(settings, "APP_ENV", "local")
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)

    settings.validate_for_startup()  # 不抛异常即通过


# ---------------------------------------------------------------------------
# 6. 与真实 Redis 的往返（Redis 不在时跳过）
# ---------------------------------------------------------------------------
@needs_redis
async def test_real_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实读写：SET / GET / TTL / DEL 都要能用。

    只验证 PING 是不够的 —— PING 不碰数据结构，
    而 Step 5.3 依赖的是计数器（INCR/EXPIRE）与 TTL。
    """
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
    client = get_redis()
    assert client is not None

    key = "sprint5:step5.2:probe"
    try:
        assert await client.ping() is True

        await client.set(key, "v", ex=30)
        assert await client.get(key) == "v"
        assert 0 < await client.ttl(key) <= 30

        # 计数器 + 过期：Step 5.3 的限流就是这两个组合
        await client.delete(key)
        assert await client.incr(key) == 1
        assert await client.incr(key) == 2
        await client.expire(key, 60)
        assert await client.ttl(key) > 0
    finally:
        await client.delete(key)


@needs_redis
async def test_decode_responses_returns_str(monkeypatch: pytest.MonkeyPatch) -> None:
    """⚠️ 必须返回 `str` 而不是 `bytes`。

    这是 `decode_responses=True` 的存在理由：不设的话每个调用点都要
    `.decode()`，漏一个就是 `b'5' != '5'` 这种一眼看不出的比较失败 ——
    而它恰好出现在"限流计数够不够阈值"这个判断上。
    """
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
    client = get_redis()

    key = "sprint5:step5.2:decode"
    try:
        await client.set(key, "42")
        value = await client.get(key)

        assert isinstance(value, str)
        assert value == "42"
    finally:
        await client.delete(key)


@needs_redis
async def test_close_really_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """⚠️ 关闭必须**真的断开底层 socket**。

    这条是"关闭钩子"唯一有意义的断言 —— `main.py` 里记着一次事故：
    `close_*` 定义了却从没被调用，后果是连接池泄漏。

    ⚠️ **不能用"再 ping 一次会不会报错"来判断！** 我第一版就是这么写的，
    结果是测试失败而代码是对的：redis-py 的连接池在 `disconnect()` 之后
    **仍可重建连接**，所以旧客户端再发命令会成功。
    这是它的正常设计，不是泄漏。

    正确的观察点是连接对象自己的 `is_connected`（= 底层 socket 是否已断开）。
    """
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
    client = get_redis()
    assert client is not None
    await client.ping()  # 确保池里至少有一个已建立的连接

    pooled = client.connection_pool._available_connections
    assert pooled, "ping 之后池里应当有连接可供观察"
    conn = pooled[0]
    assert conn.is_connected is True

    await close_redis()

    assert conn.is_connected is False, "关闭后底层 socket 应当已断开"
