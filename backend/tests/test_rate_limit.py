"""限流的测试（Sprint 5 Step 5.3）。

============= ⚠️ 这个文件里最容易踩的坑 =============

**限流的测试会把自己限住。** 整个测试套件的请求都来自同一个（虚拟）IP，
一旦把 Redis 打开、登录限流生效，测试自己第 6 次登录就会被 429 ——
然后你会以为是限流写错了。

两件事让这个问题不会蔓延：

1. `REDIS_ENABLED` 默认为 **False**，所以**其余 1000+ 条测试完全不受影响**
   （这是 D2「先本地跑通」的直接收益）。
2. 本文件里的用例给每个测试**独立的 IP 或用户**（见 `_ip()` / 唯一用户名），
   并在前后清掉 `rl:*` 计数键。

真实 Redis 不可达时，需要它的用例会**跳过** ——
"没装 Docker 也能跑测试"这个前提必须继续成立。
"""

from __future__ import annotations

import socket

import pytest
from httpx import AsyncClient

import app.api.v1.chat as chat_module
from app.core import redis as redis_module
from app.core.config import settings
from app.core.exceptions import RateLimitExceededError
from app.core.rate_limit import count_hit, enforce
from app.core.redis import close_redis, get_redis
from tests.test_chat_agent_api import (
    FakeEmbedder,
    FakeLLM,
    FakeReranker,
    FakeStore,
    ScriptedModel,
    answer,
    use_model,
)

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
CHAT = "/api/v1/chat"
STREAM = "/api/v1/chat/stream"
PASSWORD = "MyP@ssw0rd!2024"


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

DEAD_URL = "redis://127.0.0.1:6399/0"


# ---------------------------------------------------------------------------
# fixtures / 助手
# ---------------------------------------------------------------------------
async def _clear_rate_limit_keys() -> None:
    """清掉本文件制造的计数键。

    ⚠️ 必须清：不清的话用例之间会互相限流（前一个用例把额度打满了），
       表现是"单独跑通过、一起跑就失败"这种最烦人的不稳定。
    """
    client = get_redis()
    if client is None:
        return
    from redis.exceptions import RedisError

    try:
        async for key in client.scan_iter(match="rl:*", count=100):
            await client.delete(key)
    except RedisError:  # pragma: no cover - 只在 Redis 挂掉时走到
        pass


@pytest.fixture
async def redis_on(monkeypatch: pytest.MonkeyPatch):
    """打开限流（连真实 Redis），并在前后清理计数键。"""
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
    # 单例可能是上一个用例留下的（甚至指向死端口），必须重置
    await close_redis()
    await _clear_rate_limit_keys()

    yield

    await _clear_rate_limit_keys()
    await close_redis()


@pytest.fixture
async def redis_off(monkeypatch: pytest.MonkeyPatch):
    """关闭限流（默认状态），并确保单例是干净的。"""
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    await close_redis()
    yield
    await close_redis()


@pytest.fixture
def cheap_pipeline(monkeypatch: pytest.MonkeyPatch):
    """把检索/模型链路换成假实现。

    ⚠️⚠️ **这个 fixture 是必须的，不是"优化"。**

    我第一版没加它，结果限流测试真的调到了：
        embedding 外部 API → Qdrant 检索 → **rerank（付费）** → **LLM（付费）**
    也就是说这条测试**每次运行都在花钱**，而且跑得慢、还依赖外部服务
    （日志里能看到真实的 embedding 请求，以及因为事件循环关闭而
      偶发的 502 —— 那种"时好时坏"正是它依赖了真实服务的证据）。

    严谨性上的教训：**凡是调用会花钱的端点，测试必须把它替换掉。**
    限流测试关心的是"第 N+1 次有没有被拦住"，与答案是什么毫无关系。
    """
    monkeypatch.setattr(chat_module, "get_llm", lambda: FakeLLM())
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    # agent 模式走的是另一条模型路径；给足脚本答案，避免被用光后报错
    use_model(monkeypatch, ScriptedModel([answer("好的。") for _ in range(30)]))


def _ip(name: str) -> dict[str, str]:
    """给测试一个独立的来源 IP。

    ⚠️ 只在 `TRUST_PROXY_HEADERS=True` 时才有效 —— 默认配置**不信任**这个头，
       那是有意的（见下面的 test_spoofed_forwarded_header_does_not_bypass）。
    """
    return {"X-Forwarded-For": f"10.9.{abs(hash(name)) % 250}.{abs(hash(name)) % 250}"}


async def _register(client: AsyncClient, username: str, ip: str | None = None) -> None:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})


async def _login(
    client: AsyncClient, username: str, ip: str | None = None
) -> tuple[int, dict]:
    headers = _ip(username) if ip else {}
    resp = await client.post(
        LOGIN, json={"username": username, "password": PASSWORD}, headers=headers
    )
    return resp.status_code, (resp.json() if resp.content else {})


async def _auth(client: AsyncClient, username: str) -> dict[str, str]:
    """注册并登录，返回认证头。

    ⚠️ 用一个**独立 IP**（配合 `TRUST_PROXY_HEADERS=True`）：否则同一测试里
       注册 N 个用户就会撞上"同 IP 5 次/分钟"的登录限流，
       表现是"测试自己把自己限住了"。
    """
    await _register(client, username)
    status, body = await _login(client, username, ip=username)
    assert status == 200, f"登录失败（{status}）: {body}"
    return {"Authorization": f"Bearer {body['access_token']}"}


# ---------------------------------------------------------------------------
# 1. 降级：关闭 / Redis 不可用 -> 全部放行
# ---------------------------------------------------------------------------
async def test_disabled_means_everything_allowed(
    client: AsyncClient, redis_off, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ Redis 关闭时必须**全部放行**，不能崩。

    登录 6 次（超过 5 次/分钟的配额）不该被限 —— 否则"没装 Redis
    也能跑起来"这个前提就不成立了。
    """
    await _register(client, "rloff")

    for i in range(6):
        status, body = await _login(client, "rloff")
        assert status == 200, f"第 {i + 1} 次登录被限了: {body}"


async def test_disabled_decision_is_marked_degraded(
    redis_off,
) -> None:
    """降级状态要能从返回值看出来（否则"没在限流"是隐形的）。"""
    decision = await count_hit(scope="probe", identity="x", limit=1)

    assert decision.allowed is True
    assert decision.degraded is True


async def test_redis_error_means_allow_not_crash(
    redis_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ Redis 连不上 -> **放行**，不是抛 500。

    Redis 只承担"限流"这个增强功能，它挂了不该让全站登录失败。
    """
    monkeypatch.setattr(settings, "REDIS_URL", DEAD_URL)
    await close_redis()

    decision = await count_hit(scope="probe", identity="x", limit=1)

    assert decision.allowed is True
    assert decision.degraded is True, "降级必须被标记，否则静默失效"


async def test_enforce_passes_when_degraded(redis_on, monkeypatch) -> None:
    """`enforce` 在降级时不抛异常（这是端点能正常工作的前提）。"""
    monkeypatch.setattr(settings, "REDIS_URL", DEAD_URL)
    await close_redis()

    await enforce(scope="probe", identity="x", limit=0)  # 不抛即通过


# ---------------------------------------------------------------------------
# 2. 计数器的正确性（不经过 HTTP）
# ---------------------------------------------------------------------------
@needs_redis
async def test_counter_counts_and_limits(redis_on) -> None:
    decisions = [
        await count_hit(scope="probe", identity="c1", limit=2, window_seconds=60)
        for _ in range(3)
    ]

    assert [d.used for d in decisions] == [1, 2, 3]
    assert [d.allowed for d in decisions] == [True, True, False]
    assert decisions[-1].retry_after > 0


@needs_redis
async def test_counter_key_always_has_ttl(redis_on, caplog) -> None:
    """⚠️ 计数键**必须有 TTL**，而且是**创建时**就带上。

    没有 TTL 的键会让那个身份被**永久**限流，只能重启 Redis 才能恢复 ——
    这是限流实现里最危险的失败模式。所以实现里用 `SET ... EX ... NX`
    先建键（带着过期时间建成），而不是"先 INCR 再 EXPIRE"
    （后者在两步之间挂掉就会留下没有 TTL 的键）。

    ⚠️ 光断言 `ttl > 0` 是**不够的** —— 变异测试实测发现了这一点：
       实现里还有一道防御性兜底（发现 TTL < 0 就补上），
       所以即使把 `ex=` 去掉，`ttl` 仍然大于 0，断言照样通过（**假绿**）。
       兜底只该是安全网，不该变成常规路径，所以这里额外断言
       **没有触发兜底的那条警告** —— 那才说明 TTL 是创建时带的。
    """
    await count_hit(scope="probe", identity="ttl", limit=5)

    client = get_redis()
    ttl = await client.ttl("rl:probe:ttl")

    assert ttl is not None and ttl > 0, f"计数键没有 TTL（ttl={ttl}）"
    assert "限流键没有 TTL" not in caplog.text, (
        "TTL 是被兜底补上的，而不是创建时带的 —— "
        "说明 SET 少了 ex= 参数（正常路径不该依赖兜底）"
    )


@needs_redis
async def test_different_identities_are_independent(redis_on) -> None:
    """A 打满配额不影响 B。"""
    for _ in range(3):
        await count_hit(scope="probe", identity="aaa", limit=3)

    other = await count_hit(scope="probe", identity="bbb", limit=3)

    assert other.allowed is True and other.used == 1


@needs_redis
async def test_different_scopes_are_independent(redis_on) -> None:
    """同一个身份在不同 scope 下各算各的（rag 和 agent 的配额互不影响）。"""
    for _ in range(3):
        await count_hit(scope="chat:rag", identity="u1", limit=3)

    agent = await count_hit(scope="chat:agent", identity="u1", limit=3)

    assert agent.allowed is True and agent.used == 1


# ---------------------------------------------------------------------------
# 3. 登录限流（按 IP）
# ---------------------------------------------------------------------------
@needs_redis
async def test_login_is_limited_by_ip(
    client: AsyncClient, redis_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同 IP 第 6 次登录 -> 429，且带 `Retry-After`。"""
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    await _register(client, "rllogin")

    codes = []
    for _ in range(6):
        status, _body = await _login(client, "rllogin", ip="login-limit-ip")
        codes.append(status)

    assert codes[:5] == [200] * 5, f"前 5 次应当正常: {codes}"
    assert codes[5] == 429, f"第 6 次应当被限: {codes}"


@needs_redis
async def test_login_429_has_retry_after_header(
    client: AsyncClient, redis_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 429 必须带 `Retry-After`，否则客户端只能瞎猜多久后重试。

    实测过：没有这个头时，客户端的常见反应是**立刻重试** ——
    那把限流变成了更密集的攻击，等于没限。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    await _register(client, "rlheader")

    resp = None
    for _ in range(6):
        resp = await client.post(
            LOGIN,
            json={"username": "rlheader", "password": PASSWORD},
            headers=_ip("header-ip"),
        )

    assert resp is not None and resp.status_code == 429
    assert "retry-after" in {k.lower() for k in resp.headers}
    assert int(resp.headers["Retry-After"]) > 0
    body = resp.json()
    assert body["code"] == "RATE_LIMITED"
    assert "重试" in body["message"]


@needs_redis
async def test_different_ip_is_not_affected(
    client: AsyncClient, redis_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换一个来源 IP（例如另一个办公室）不该被误伤。

    ⚠️ 这里必须**显式清一次计数键**，不能只依赖 `redis_on` fixture 的清理。
       原因：`redis_on` 在**上一个用例结束时**清过一次，但本用例开始到
       第一次请求之间，其他用例（或同一个用例重跑）可能又留下了 `rl:login:office-a`
       的计数 —— 实测表现就是「单独跑通过、全量跑失败」。

       计数键是**跨用例共享的外部状态**（在 Redis 里，不在测试进程里），
       所以"每个用例开始时自己确认干净"比"指望前一个用例清干净"可靠。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    await _clear_rate_limit_keys()
    await _register(client, "rlipa")
    await _register(client, "rlipb")

    for _ in range(6):
        await _login(client, "rlipa", ip="office-a")

    status, body = await _login(client, "rlipb", ip="office-b")

    assert status == 200, f"另一个 IP 被误伤了: {body}"


@needs_redis
async def test_spoofed_forwarded_header_does_not_bypass(
    client: AsyncClient, redis_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️⚠️ 默认**不信任** `X-Forwarded-For`：伪造它不能绕过限流。

    这是本文件里最重要的一条安全测试。

    如果无条件相信这个头，攻击者只要每次登录都换一个
    `X-Forwarded-For: 1.2.3.<随机>`，就被当成来自不同 IP ——
    5 次/分钟的配额**完全失效**，而代码看起来"实现了限流"。

    所以默认只认 TCP 对端地址；只有明确部署了可信代理时才开
    `TRUST_PROXY_HEADERS`。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    await _register(client, "rlspoof")

    codes = []
    for i in range(6):
        # 每次换一个伪造的 IP
        resp = await client.post(
            LOGIN,
            json={"username": "rlspoof", "password": PASSWORD},
            headers={"X-Forwarded-For": f"1.2.3.{i}"},
        )
        codes.append(resp.status_code)

    assert codes[5] == 429, (
        f"伪造 X-Forwarded-For 竟然绕过了限流: {codes}"
        "（说明 get_client_ip 在默认配置下信任了这个头）"
    )


# ---------------------------------------------------------------------------
# 4. 问答限流（按用户，agent 额度更低）
# ---------------------------------------------------------------------------
@needs_redis
async def test_chat_is_limited_by_user_not_ip(
    client: AsyncClient, redis_on, cheap_pipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 问答按**用户**限流，不按 IP。

    按 IP 的话，同一个出口 IP 后面的整个办公室会被一起限住
    （共用 NAT 很常见）。这里把 RATE_LIMIT_CHAT_PER_MINUTE 调到 2，
    然后：A 打满 -> A 被限，B（同 IP）仍然正常。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MINUTE", 2)

    ha = await _auth(client, "rlchata")
    hb = await _auth(client, "rlchatb")

    codes_a = []
    for _ in range(3):
        resp = await client.post(CHAT, json={"question": "年假几天"}, headers=ha)
        codes_a.append(resp.status_code)

    assert codes_a[:2] == [200, 200]
    assert codes_a[2] == 429, f"A 应当被限: {codes_a}"

    # B 用**同一个来源 IP**，但不同用户 -> 不该受影响
    resp_b = await client.post(CHAT, json={"question": "年假几天"}, headers=hb)
    assert resp_b.status_code == 200, "B 被 A 的配额牵连了（说明限的是 IP 不是用户）"


@needs_redis
async def test_agent_quota_is_lower_than_rag(
    client: AsyncClient, redis_on, cheap_pipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ agent 的额度必须明显低于 rag（D5-5）。

    一次 agent 问答 = 2~6 次 LLM + 每次检索 1 次 rerank，
    同一个"1 次请求"可能烧掉 6 倍。这里把两个配额设成 2 和 5，
    验证 agent 的第 3 次被限、而 rag 的第 3 次仍然通过。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_AGENT_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MINUTE", 5)

    h = await _auth(client, "rlquota")

    agent_codes = []
    for _ in range(3):
        resp = await client.post(
            CHAT, json={"question": "我今年还剩几天年假", "mode": "agent"}, headers=h
        )
        agent_codes.append(resp.status_code)
    assert agent_codes[2] == 429, f"agent 第 3 次应当被限: {agent_codes}"

    # rag 用的是**另一个 scope**，不受 agent 已用掉的影响
    rag_codes = []
    for _ in range(3):
        resp = await client.post(
            CHAT, json={"question": "年假几天", "mode": "rag"}, headers=h
        )
        rag_codes.append(resp.status_code)
    assert rag_codes == [200, 200, 200], (
        f"rag 被 agent 的配额牵连了（说明两者共用 scope）: {rag_codes}"
    )


@needs_redis
async def test_agent_429_suggests_rag(
    client: AsyncClient, redis_on, cheap_pipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agent 被限时的提示要给出**出路**（改用 RAG），而不只是"你超了"。"""
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_AGENT_PER_MINUTE", 1)

    h = await _auth(client, "rlhint")
    await client.post(CHAT, json={"question": "x", "mode": "agent"}, headers=h)
    resp = await client.post(CHAT, json={"question": "x", "mode": "agent"}, headers=h)

    assert resp.status_code == 429
    assert "RAG" in resp.json()["message"], resp.json()["message"]


@needs_redis
async def test_limited_request_costs_nothing(
    client: AsyncClient, redis_on, cheap_pipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 被限流的请求**不该走到检索/模型调用**。

    限流写在依赖阶段（早于处理函数），所以第 N+1 次请求在花任何钱之前
    就被拦住了。这条用一个会抛异常的假检索器来证明：
    如果请求走到了检索，测试会以另一种方式失败。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MINUTE", 1)

    def _explode():
        raise AssertionError("被限流的请求竟然走到了检索层")

    h = await _auth(client, "rlcost")
    first = await client.post(CHAT, json={"question": "年假几天"}, headers=h)
    assert first.status_code == 200, first.text

    monkeypatch.setattr(chat_module, "get_vector_store", _explode)
    monkeypatch.setattr(chat_module, "get_embedder", _explode)

    second = await client.post(CHAT, json={"question": "年假几天"}, headers=h)

    assert second.status_code == 429, second.text


@needs_redis
async def test_stream_endpoint_is_also_limited(
    client: AsyncClient, redis_on, cheap_pipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 流式端点也必须限流 —— 它同样会调模型。

    两个端点漏掉一个是很常见的疏忽（"我记得加了"）。
    """
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MINUTE", 1)

    h = await _auth(client, "rlstream")
    first = await client.post(STREAM, json={"question": "年假几天"}, headers=h)
    assert first.status_code == 200

    second = await client.post(STREAM, json={"question": "年假几天"}, headers=h)

    assert second.status_code == 429, (
        "流式端点没被限流（依赖挂漏了）"
    )


# ---------------------------------------------------------------------------
# 5. 异常本身的契约
# ---------------------------------------------------------------------------
def test_rate_limit_error_clamps_retry_after() -> None:
    """`retry_after` 必须是正整数（0 或负数会让客户端立刻重试）。"""
    assert RateLimitExceededError(retry_after=0).retry_after == 1
    assert RateLimitExceededError(retry_after=-5).retry_after == 1


def test_rate_limit_error_code_and_status_mapping() -> None:
    """code 必须是 RATE_LIMITED，且映射到 429。

    前端只看 `code` 就要能分辨"该退避重试"和"操作失败"。
    """
    from fastapi import status

    from app.core.error_handlers import EXCEPTION_STATUS_MAP

    assert RateLimitExceededError().code == "RATE_LIMITED"
    assert EXCEPTION_STATUS_MAP[RateLimitExceededError] == status.HTTP_429_TOO_MANY_REQUESTS
