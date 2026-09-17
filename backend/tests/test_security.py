"""密码哈希的测试。

安全代码的测试尤其重要：这里的 bug 不会让程序崩溃，
而是静默地削弱安全性（比如盐没生效、错误密码也能通过）。
"""

from __future__ import annotations

import time

import pytest

from app.core.security import (
    BCRYPT_ROUNDS,
    MAX_PASSWORD_BYTES,
    PasswordHashError,
    hash_password,
    needs_rehash,
    verify_password,
)


# ---------------------------------------------------------------------------
# hash_password
# ---------------------------------------------------------------------------
def test_hash_password_returns_bcrypt_format() -> None:
    """哈希必须是合法的 bcrypt 格式，长度 60。"""
    h = hash_password("mypassword123")

    assert h.startswith("$2b$")
    assert len(h) == 60


def test_hash_password_uses_configured_cost() -> None:
    """哈希中应嵌入配置的 cost，否则将来无法通过 needs_rehash 升级。"""
    h = hash_password("mypassword123")

    cost = int(h.split("$")[2])
    assert cost == BCRYPT_ROUNDS


def test_same_password_produces_different_hashes() -> None:
    """盐必须生效：同一密码两次哈希结果应不同。

    如果这个测试失败，说明盐是固定的，
    攻击者可以用彩虹表一次性破解所有用户。
    """
    h1 = hash_password("mypassword123")
    h2 = hash_password("mypassword123")

    assert h1 != h2


def test_hash_password_rejects_empty_password() -> None:
    with pytest.raises(PasswordHashError, match="不能为空"):
        hash_password("")


def test_hash_password_rejects_password_over_72_bytes() -> None:
    """超过 72 字节必须显式拒绝，而不是静默截断。

    静默截断的后果：「72个A + 任意内容」的所有密码会被认为是同一个密码。
    """
    too_long = "A" * (MAX_PASSWORD_BYTES + 1)

    with pytest.raises(PasswordHashError, match="密码过长"):
        hash_password(too_long)


def test_hash_password_accepts_exactly_72_bytes() -> None:
    """边界值：正好 72 字节应该被接受。"""
    h = hash_password("A" * MAX_PASSWORD_BYTES)

    assert verify_password("A" * MAX_PASSWORD_BYTES, h) is True


def test_chinese_password_byte_limit() -> None:
    """中文每个字符占 3 字节，24 个汉字就达到 72 字节上限。"""
    ok_password = "中" * 24  # 72 字节
    assert verify_password(ok_password, hash_password(ok_password)) is True

    too_long = "中" * 25  # 75 字节
    with pytest.raises(PasswordHashError):
        hash_password(too_long)


def test_hash_password_supports_chinese() -> None:
    password = "我的密码是中文123"
    h = hash_password(password)

    assert verify_password(password, h) is True


# ---------------------------------------------------------------------------
# verify_password
# ---------------------------------------------------------------------------
def test_verify_password_correct() -> None:
    h = hash_password("correct-horse-battery-staple")

    assert verify_password("correct-horse-battery-staple", h) is True


def test_verify_password_wrong() -> None:
    h = hash_password("mypassword123")

    assert verify_password("wrongpassword", h) is False


def test_verify_password_is_case_sensitive() -> None:
    h = hash_password("MyPassword")

    assert verify_password("mypassword", h) is False


def test_verify_password_accepts_any_valid_hash_of_same_password() -> None:
    """因为每次盐不同，两个哈希都应能验证同一个密码。"""
    h1 = hash_password("mypassword123")
    h2 = hash_password("mypassword123")

    assert verify_password("mypassword123", h1) is True
    assert verify_password("mypassword123", h2) is True


@pytest.mark.parametrize(
    ("password", "bad_hash"),
    [
        ("mypassword", ""),  # 空哈希（脏数据）
        ("mypassword", "not-a-hash-at-all"),  # 垃圾字符串
        ("mypassword", "$2b$12$tooshort"),  # 半截哈希
        ("mypassword", "$2b$99$" + "x" * 53),  # 非法 cost
        ("", "$2b$12$" + "x" * 53),  # 空密码
    ],
)
def test_verify_password_returns_false_for_bad_input(
    password: str, bad_hash: str
) -> None:
    """任何非法输入都必须返回 False，绝不抛异常。

    理由：登录接口对「密码错误」和「用户不存在」要返回相同响应，
    调用方不应该被迫在每次验证时写 try/except。
    """
    assert verify_password(password, bad_hash) is False


def test_verify_password_returns_false_for_none_hash() -> None:
    """数据库里的 NULL 也要安全处理。"""
    assert verify_password("mypassword", None) is False  # type: ignore[arg-type]


def test_verify_password_returns_false_for_overlong_password() -> None:
    """超长密码不应通过验证，也不应抛异常。

    这里刻意**不截断**再做验证：截断会让
    「正确密码 + 多余字符」也能登录成功。
    """
    h = hash_password("A" * MAX_PASSWORD_BYTES)
    overlong = "A" * (MAX_PASSWORD_BYTES + 5)

    assert verify_password(overlong, h) is False


# ---------------------------------------------------------------------------
# needs_rehash
# ---------------------------------------------------------------------------
def test_needs_rehash_false_for_current_cost() -> None:
    h = hash_password("mypassword123")

    assert needs_rehash(h) is False


def test_needs_rehash_true_for_lower_cost() -> None:
    """cost 更低的哈希应被标记为需要升级。"""
    import bcrypt

    salt = bcrypt.gensalt(rounds=4)  # 使用较低的 cost
    low_cost_hash = bcrypt.hashpw(b"mypassword123", salt).decode("ascii")

    assert needs_rehash(low_cost_hash) is True


@pytest.mark.parametrize("bad_hash", ["", "xxx", "$2b$abc$def", "$1$md5$hash"])
def test_needs_rehash_true_for_invalid_hash(bad_hash: str) -> None:
    assert needs_rehash(bad_hash) is True


# ---------------------------------------------------------------------------
# 性能特征
# ---------------------------------------------------------------------------
def test_bcrypt_is_deliberately_slow() -> None:
    """验证 bcrypt 确实足够慢。

    这个测试是「安全性的可执行断言」：
    bcrypt 的价值就在于让爆破成本变高。如果耗时掉到个位数毫秒，
    说明 cost 配置错了（或退化成了快速哈希），安全性形同虚设。

    参考：cost=12 在现代 CPU 上约 150-400ms。
    这里放宽到 20ms 下限，避免 CI 环境波动导致误报。
    """
    start = time.perf_counter()
    hash_password("benchmark-password")
    elapsed_ms = (time.perf_counter() - start) * 1000

    assert elapsed_ms > 20, f"bcrypt 太快了（{elapsed_ms:.1f}ms），cost 配置可能有误"
