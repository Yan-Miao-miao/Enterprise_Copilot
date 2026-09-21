"""注册接口的 HTTP 层测试。

这些测试通过 ASGITransport 直接调用 FastAPI 应用，不启动真实服务器，
所以跑得很快，也不会占用端口。

覆盖四类场景（这也是接口测试应该覆盖的最小集合）：
    1. 成功路径
    2. 业务规则冲突（重复用户名/邮箱）
    3. 格式校验失败（密码长度、字符集、用户名长度）
    4. 边界值（最短/最长合法输入）
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

REGISTER_URL = "/api/v1/auth/register"
VALID_PASSWORD = "MyP@ssw0rd!2024"


# ---------------------------------------------------------------------------
# 1. 成功路径
# ---------------------------------------------------------------------------
async def test_register_success(client: AsyncClient) -> None:
    """正常注册应返回 201 和用户信息。"""
    resp = await client.post(
        REGISTER_URL,
        json={"username": "zhangsan", "password": VALID_PASSWORD, "full_name": "张三"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["username"] == "zhangsan"
    assert body["full_name"] == "张三"
    assert body["role"] == "employee"  # 新用户默认角色
    assert body["is_active"] is True
    assert body["email"] is None
    assert body["id"] > 0


async def test_register_response_never_contains_password(client: AsyncClient) -> None:
    """响应体绝不能出现密码或密码哈希。

    这是最容易造成严重事故的疏漏：把 password_hash 返回给前端，
    等于把离线爆破的材料送给攻击者。
    """
    resp = await client.post(
        REGISTER_URL, json={"username": "leak_check", "password": VALID_PASSWORD}
    )

    raw = resp.text
    assert VALID_PASSWORD not in raw
    assert "password_hash" not in raw
    assert "password" not in raw


async def test_password_is_hashed_in_database(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """数据库里存的必须是 bcrypt 哈希，绝不能是明文。"""
    await client.post(
        REGISTER_URL, json={"username": "hash_check", "password": VALID_PASSWORD}
    )

    result = await db_session.execute(select(User).where(User.username == "hash_check"))
    user = result.scalar_one()

    assert user.password_hash != VALID_PASSWORD
    assert user.password_hash.startswith("$2b$")
    assert len(user.password_hash) == 60


async def test_register_with_optional_email(client: AsyncClient) -> None:
    resp = await client.post(
        REGISTER_URL,
        json={
            "username": "with_mail",
            "password": VALID_PASSWORD,
            "email": "user@corp.com",
        },
    )

    assert resp.status_code == 201
    assert resp.json()["email"] == "user@corp.com"


# ---------------------------------------------------------------------------
# 2. 业务规则冲突
# ---------------------------------------------------------------------------
async def test_duplicate_username_returns_409(client: AsyncClient) -> None:
    """重复用户名应返回 409，且响应格式为统一业务错误结构。"""
    payload = {"username": "dup_user", "password": VALID_PASSWORD}
    assert (await client.post(REGISTER_URL, json=payload)).status_code == 201

    resp = await client.post(REGISTER_URL, json=payload)

    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "USER_ALREADY_EXISTS"
    assert "用户名" in body["message"]


async def test_duplicate_email_returns_409(client: AsyncClient) -> None:
    first = {"username": "mail_a", "password": VALID_PASSWORD, "email": "same@corp.com"}
    second = {"username": "mail_b", "password": VALID_PASSWORD, "email": "same@corp.com"}

    assert (await client.post(REGISTER_URL, json=first)).status_code == 201
    resp = await client.post(REGISTER_URL, json=second)

    assert resp.status_code == 409
    assert resp.json()["code"] == "USER_ALREADY_EXISTS"
    assert "邮箱" in resp.json()["message"]


async def test_multiple_users_without_email_are_allowed(client: AsyncClient) -> None:
    """邮箱可选：多个不填邮箱的用户不应冲突。

    SQL 标准中 NULL != NULL，所以唯一索引不会阻止多个 NULL。
    这个测试确保「邮箱可选」和「邮箱唯一」可以共存。
    """
    r1 = await client.post(REGISTER_URL, json={"username": "nomail_a", "password": VALID_PASSWORD})
    r2 = await client.post(REGISTER_URL, json={"username": "nomail_b", "password": VALID_PASSWORD})

    assert r1.status_code == 201
    assert r2.status_code == 201


# ---------------------------------------------------------------------------
# 3. 格式校验
# ---------------------------------------------------------------------------
async def test_password_too_short_returns_422(client: AsyncClient) -> None:
    resp = await client.post(REGISTER_URL, json={"username": "short_pw", "password": "Ab1!"})

    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "password"]


async def test_password_too_long_returns_422(client: AsyncClient) -> None:
    resp = await client.post(
        REGISTER_URL, json={"username": "long_pw", "password": "Ab1!" * 17}
    )

    assert resp.status_code == 422


async def test_username_too_short_returns_422(client: AsyncClient) -> None:
    resp = await client.post(REGISTER_URL, json={"username": "ab", "password": VALID_PASSWORD})

    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "username"]


async def test_username_too_long_returns_422(client: AsyncClient) -> None:
    resp = await client.post(
        REGISTER_URL, json={"username": "a" * 51, "password": VALID_PASSWORD}
    )

    assert resp.status_code == 422


async def test_missing_fields_returns_422(client: AsyncClient) -> None:
    assert (await client.post(REGISTER_URL, json={})).status_code == 422
    assert (await client.post(REGISTER_URL, json={"username": "only_name"})).status_code == 422
    assert (await client.post(REGISTER_URL, json={"password": VALID_PASSWORD})).status_code == 422


# ---------------------------------------------------------------------------
# 4. 密码字符集限制（回归测试：防止 500 错误复现）
# ---------------------------------------------------------------------------
async def test_chinese_password_rejected(client: AsyncClient) -> None:
    """中文密码必须返回 422 而不是 500。

    背景：bcrypt 只处理前 72 字节，中文占 3 字节，25 个汉字即超限。
    曾经因为缺少字符集校验，这种情况会抛 PasswordHashError 变成 500。
    """
    resp = await client.post(
        REGISTER_URL, json={"username": "cn_user", "password": "密" * 25}
    )

    assert resp.status_code == 422
    assert resp.status_code != 500


async def test_emoji_password_rejected(client: AsyncClient) -> None:
    """emoji 占 4 字节，19 个就超 72 字节上限，必须被拦下。"""
    resp = await client.post(
        REGISTER_URL, json={"username": "emoji_user", "password": "MyPass123😀"}
    )

    assert resp.status_code == 422


async def test_password_with_space_rejected(client: AsyncClient) -> None:
    """空格会让用户难以复现自己设的密码，一并拒绝。"""
    resp = await client.post(
        REGISTER_URL, json={"username": "space_user", "password": "My Pass 123"}
    )

    assert resp.status_code == 422


async def test_fullwidth_letters_rejected(client: AsyncClient) -> None:
    """全角字母与半角视觉相同但编码不同，必须拒绝以免用户困惑。"""
    resp = await client.post(
        REGISTER_URL, json={"username": "fullwidth_user", "password": "ＭｙＰａｓｓ１２３"}
    )

    assert resp.status_code == 422


async def test_control_characters_rejected(client: AsyncClient) -> None:
    """控制字符不可见，会导致用户无法通过键盘输入自己设的密码。"""
    resp = await client.post(
        REGISTER_URL, json={"username": "ctrl_user", "password": "MyPass\x01123"}
    )

    assert resp.status_code == 422


async def test_accented_letters_rejected(client: AsyncClient) -> None:
    """带重音符号的字母占 2 字节，同样会导致字节超限。"""
    resp = await client.post(
        REGISTER_URL, json={"username": "accent_user", "password": "caféPass123"}
    )

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 5. 边界值
# ---------------------------------------------------------------------------
async def test_exactly_8_char_password_is_accepted(client: AsyncClient) -> None:
    """最短合法密码（8 字符）。"""
    resp = await client.post(REGISTER_URL, json={"username": "min_pw", "password": "Ab1!Ab1!"})

    assert resp.status_code == 201


async def test_exactly_64_char_password_is_accepted(client: AsyncClient) -> None:
    """最长合法密码（64 字符 = 64 字节，未触及 bcrypt 的 72 字节上限）。"""
    resp = await client.post(
        REGISTER_URL, json={"username": "max_pw", "password": "Ab1!" * 16}
    )

    assert resp.status_code == 201


async def test_exactly_3_char_username_is_accepted(client: AsyncClient) -> None:
    resp = await client.post(REGISTER_URL, json={"username": "abc", "password": VALID_PASSWORD})

    assert resp.status_code == 201


async def test_exactly_50_char_username_is_accepted(client: AsyncClient) -> None:
    resp = await client.post(
        REGISTER_URL, json={"username": "a" * 50, "password": VALID_PASSWORD}
    )

    assert resp.status_code == 201
