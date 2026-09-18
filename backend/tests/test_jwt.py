"""JWT 令牌的测试。

JWT 是认证的核心，这里的 bug 会导致两类严重问题：
    1. 安全性：伪造的 token 被接受 → 攻击者可冒充任意用户
    2. 可用性：合法 token 被拒绝 → 所有人都无法登录

所以测试要同时覆盖「该拒绝的一定拒绝」和「该通过的一定通过」。
"""

from __future__ import annotations

import base64
import json
import time
from datetime import timedelta

import pytest
from jose import jwt as jose_jwt

from app.core import security
from app.core.config import settings
from app.core.security import (
    ACCESS_TOKEN_EXPIRE,
    REFRESH_TOKEN_EXPIRE,
    create_access_token,
    create_refresh_token,
    decode_token,
)

# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _decode_payload_without_verification(token: str) -> dict:
    """不验签，直接读出 payload。

    用途：只存在于测试中，用于检查「我们签发了什么内容」。
    现实中任何人都能这样读 payload —— 这也证明了 JWT 的 payload 不是加密的。
    """
    part = token.split(".")[1]
    padded = part + "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def _tamper_payload(token: str, **changes: object) -> str:
    """篡改 payload 但保留原签名，用于验证签名校验是否生效。"""
    header, payload_b64, signature = token.split(".")
    payload = _decode_payload_without_verification(token)
    payload.update(changes)
    new_payload = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{new_payload}.{signature}"


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------
def test_secret_key_comes_from_settings() -> None:
    """密钥必须来自配置，绝不能是硬编码的占位符。

    如果这里失败，说明又有人把 SECRET_KEY 写成了固定字符串，
    那任何人都能用同一个字符串伪造 token。
    """
    assert security.SECRET_KEY == settings.JWT_SECRET_KEY
    assert security.SECRET_KEY != "you-secret-key-here"
    assert len(security.SECRET_KEY) >= 32, "密钥过短，容易被暴力破解"


def test_algorithm_comes_from_settings() -> None:
    assert security.ALGORITHM == settings.JWT_ALGORITHM


def test_expire_constants_are_timedelta() -> None:
    """过期时间必须是 timedelta，不能是裸数字。

    裸数字会让 `datetime + expires_delta` 抛 TypeError。
    """
    assert isinstance(ACCESS_TOKEN_EXPIRE, timedelta)
    assert isinstance(REFRESH_TOKEN_EXPIRE, timedelta)


def test_expire_constants_match_settings() -> None:
    """timedelta 的时长必须与 .env 配置一致。"""
    assert ACCESS_TOKEN_EXPIRE == timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    assert REFRESH_TOKEN_EXPIRE == timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)


def test_refresh_token_lives_longer_than_access_token() -> None:
    """refresh token 的有效期必须显著长于 access token，否则失去意义。"""
    assert REFRESH_TOKEN_EXPIRE > ACCESS_TOKEN_EXPIRE


# ---------------------------------------------------------------------------
# 签发
# ---------------------------------------------------------------------------
def test_create_access_token_has_three_parts() -> None:
    """JWT 标准格式是 header.payload.signature 三段。"""
    token = create_access_token(1)

    assert token.count(".") == 2
    assert len(token.split(".")) == 3


def test_create_access_token_payload() -> None:
    token = create_access_token(42)
    payload = _decode_payload_without_verification(token)

    assert payload["sub"] == "42"  # JWT 规范要求 sub 是字符串
    assert payload["type"] == "access"
    assert isinstance(payload["exp"], int)  # exp 必须是 Unix 时间戳整数


def test_create_refresh_token_payload() -> None:
    token = create_refresh_token(42)
    payload = _decode_payload_without_verification(token)

    assert payload["sub"] == "42"
    assert payload["type"] == "refresh"


def test_subject_is_always_string() -> None:
    """传入 int 或 str 都应得到字符串 sub。"""
    assert _decode_payload_without_verification(create_access_token(7))["sub"] == "7"
    assert _decode_payload_without_verification(create_access_token("7"))["sub"] == "7"


def test_tokens_are_unique() -> None:
    """同一用户两次签发的 token 不应相同（exp 至少精确到秒）。

    注意：如果同一秒内签发两次，exp 会相同，此时 token 确实会一样。
    这里通过不同 subject 保证必然不同，避免测试不稳定。
    """
    assert create_access_token(1) != create_access_token(2)


# ---------------------------------------------------------------------------
# 自定义过期时间
# ---------------------------------------------------------------------------
def test_custom_expires_delta_is_respected() -> None:
    token = create_access_token(1, timedelta(hours=3))
    payload = _decode_payload_without_verification(token)

    remaining = payload["exp"] - int(time.time())
    assert 3 * 3600 - 60 <= remaining <= 3 * 3600 + 60


def test_zero_expires_delta_is_not_replaced_by_default() -> None:
    """回归测试：timedelta(0) 是 falsy，不能用 `or` 设默认值。

    曾经的写法 `expires_delta or ACCESS_TOKEN_EXPIRE` 会把「立即过期」
    静默替换成默认的 30 分钟，导致 token 有效期比预期长得多。
    正确写法是 `if expires_delta is None`。
    """
    token = create_access_token(1, timedelta(0))
    payload = _decode_payload_without_verification(token)

    remaining = payload["exp"] - int(time.time())
    # 允许几秒的执行误差，但不能是默认的 30 分钟
    assert remaining <= 5, f"timedelta(0) 被替换成了默认有效期（剩余 {remaining} 秒）"


def test_negative_expires_delta_produces_expired_token() -> None:
    assert decode_token(create_access_token(1, timedelta(seconds=-10))) is None


# ---------------------------------------------------------------------------
# 解码：正常路径
# ---------------------------------------------------------------------------
def test_decode_valid_access_token() -> None:
    payload = decode_token(create_access_token(99), "access")

    assert payload is not None
    assert payload["sub"] == "99"
    assert payload["type"] == "access"


def test_decode_valid_refresh_token() -> None:
    payload = decode_token(create_refresh_token(99), "refresh")

    assert payload is not None
    assert payload["sub"] == "99"
    assert payload["type"] == "refresh"


def test_decode_without_expected_type_accepts_both() -> None:
    """不传 expected_type 表示「不校验类型」，两种 token 都应收下。

    这个默认行为很重要：内部调用（如只需要知道 sub）不必关心 token 类型。
    """
    assert decode_token(create_access_token(1)) is not None
    assert decode_token(create_refresh_token(1)) is not None


# ---------------------------------------------------------------------------
# 解码：类型混用必须被拒绝
# ---------------------------------------------------------------------------
def test_refresh_token_cannot_be_used_as_access_token() -> None:
    """核心安全用例。

    refresh token 有效期长得多（7 天 vs 30 分钟）。如果它能当 access token 用，
    攻击者只要拿到一次 refresh token，就能获得 7 天的完整接口访问权限 ——
    refresh token 的短命设计就白费了。
    """
    refresh = create_refresh_token(1)

    assert decode_token(refresh, "access") is None
    assert decode_token(refresh, "refresh") is not None


def test_access_token_cannot_be_used_as_refresh_token() -> None:
    """反向也必须拒绝，否则短命 token 能换来新的长命 token。"""
    access = create_access_token(1)

    assert decode_token(access, "refresh") is None
    assert decode_token(access, "access") is not None


def test_unknown_expected_type_rejects_all() -> None:
    """传入不存在的类型名时，任何 token 都不应通过。"""
    assert decode_token(create_access_token(1), "superadmin") is None


# ---------------------------------------------------------------------------
# 解码：安全性
# ---------------------------------------------------------------------------
def test_token_signed_with_wrong_key_is_rejected() -> None:
    """用别的密钥签发的 token 必须被拒绝。"""
    forged = jose_jwt.encode(
        {"sub": "1", "exp": time.time() + 3600, "type": "access"},
        "attacker-key",
        algorithm="HS256",
    )

    assert decode_token(forged) is None


def test_tampered_subject_is_rejected() -> None:
    """篡改 sub（例如把自己改成管理员 id）必须被签名校验拦下。

    JWT 的 payload 只是 Base64 编码、可被任意修改，
    安全性完全依赖签名 —— 这个测试就是在验证这一点。
    """
    token = create_access_token(123)
    tampered = _tamper_payload(token, sub="1")

    assert decode_token(tampered) is None


def test_tampered_expiry_is_rejected() -> None:
    """篡改过期时间延长有效期，必须被拒绝。"""
    token = create_access_token(1, timedelta(seconds=1))
    tampered = _tamper_payload(token, exp=int(time.time()) + 999999)

    assert decode_token(tampered) is None


def test_tampered_token_type_is_rejected() -> None:
    """把 refresh token 的 type 改成 access，也必须失败（签名对不上）。"""
    refresh = create_refresh_token(1)
    tampered = _tamper_payload(refresh, type="access")

    assert decode_token(tampered, "access") is None


def test_alg_none_attack_is_rejected() -> None:
    """经典的 alg=none 攻击：攻击者声明「本 token 未签名」，期望服务端跳过校验。

    防御手段是 decode 时传入 algorithms=[...] 白名单。
    这个测试确保白名单一直存在 —— 一旦被移除，任何人都能伪造 token。
    """
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "none", "typ": "JWT"}).encode()
    ).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "1", "exp": int(time.time()) + 3600, "type": "access"}).encode()
    ).rstrip(b"=").decode()
    unsigned_token = f"{header}.{payload}."

    assert decode_token(unsigned_token, "access") is None


# ---------------------------------------------------------------------------
# 解码：异常输入必须安全返回 None，绝不抛异常
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        "not-a-token",
        "only.two",
        "a.b.c.d",
        "eyJhbGciOiJIUzI1NiJ9",  # 只有 header
        "..",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.",  # 缺签名
        "\x00\x01\x02",  # 二进制垃圾
    ],
)
def test_malformed_token_returns_none(bad_token: str) -> None:
    """畸形 token 必须返回 None 而不是抛异常。

    理由：认证失败是**预期内**的情况（用户乱改 token、token 过期），
    不应该变成 500 服务器错误。调用方也不该被迫写 try/except。
    """
    assert decode_token(bad_token) is None


def test_decode_none_token_returns_none() -> None:
    assert decode_token(None) is None  # type: ignore[arg-type]


def test_decode_empty_string_returns_none() -> None:
    assert decode_token("") is None


def test_decode_never_raises_for_random_input() -> None:
    """模糊测试：一批随机/恶意输入都不应让函数抛异常。"""
    nasty_inputs = [
        "a" * 10000,
        "$" * 100,
        '{"alg":"none"}',
        "eyJhbGciOiJIUzI1NiJ9." + "x" * 5000 + ".y",
        ".....",
        "\n\r\t",
        "Bearer something",
        "0" * 100,
    ]

    for value in nasty_inputs:
        result = decode_token(value)  # 不应抛异常
        assert result is None, f"输入 {value[:30]!r} 意外通过了校验"


# ---------------------------------------------------------------------------
# payload 不加密（认知验证）
# ---------------------------------------------------------------------------
def test_payload_is_readable_without_key() -> None:
    """验证 payload 是明文可读的 —— 这是文档性的测试。

    它存在的意义是提醒：绝不要把密码、身份证号等敏感信息放进 JWT payload。
    token 本身（Base64 部分）可以随意解码，签名只保证「未被篡改」，
    不保证「保密」。
    """
    token = create_access_token(12345)
    payload = _decode_payload_without_verification(token)

    assert payload["sub"] == "12345"  # 无需任何密钥就读出来了
