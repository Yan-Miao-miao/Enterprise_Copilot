"""密码哈希与安全工具。

⚠️ 关于依赖选择的说明（为什么不用 passlib）
本次开发中实测发现：passlib 1.7.4 与 bcrypt >= 4.1 **不兼容**，会直接崩溃。
原因有两个：
    1. passlib 读取 `bcrypt.__about__.__version__`，而该属性在 bcrypt 4.1 被移除
    2. passlib 初始化后端时会用 >72 字节的密码做自检，而 bcrypt 4.1+ 改为抛异常

passlib 自 2020 年后未再更新，无法指望其修复。因此本项目直接使用 bcrypt 库
（它本身已经提供了 hashpw / gensalt / checkpw 三个完整能力），
避免为一个废弃的封装层而永久锁死 bcrypt 版本。

⚠️ bcrypt 的 72 字节限制
bcrypt 算法本身只处理密码的前 72 字节。注意是 **字节** 不是字符：
    中文在 UTF-8 下占 3 字节，所以 24 个汉字就会超过 72 字节。
不同版本对此的处理不同：
    bcrypt <= 4.0：静默截断（危险，超长部分被忽略）
    bcrypt >= 4.1：抛 ValueError（本项目的版本）
我们选择在应用层显式拒绝并给出清晰错误，而不是静默截断 ——
静默截断意味着 "AAAAAAAA...(很长的A)" 和后面接任意内容的密码等价，是安全隐患。
"""

from __future__ import annotations

import bcrypt

from datetime import datetime, timedelta, timezone
from jose import jwt, JWTError
from app.core.config import settings

# bcrypt 的工作因子（cost）。表示执行 2^COST 轮运算。
#   cost=10 -> 约 60ms     cost=12 -> 约 250ms     cost=14 -> 约 1s
# 12 是当前业界推荐的平衡点：用户登录等待无感，但爆破成本提高约 4000 倍。
# 调高这个值会让旧哈希被 needs_rehash() 标记，用户下次登录时自动升级。
BCRYPT_ROUNDS = 12

# bcrypt 算法能处理的最大密码字节数
MAX_PASSWORD_BYTES = 72


class PasswordHashError(ValueError):
    """密码不符合哈希要求时抛出。

    继承 ValueError 而非 Exception，因为这是「参数不合法」，
    调用方（服务层）应捕获它并转成 HTTP 400，而不是当成 500 服务器错误。
    """


def hash_password(plain_password: str) -> str:
    """把明文密码转成 bcrypt 哈希字符串。

    返回格式（共 60 字符）：
        $2b$12$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy
         │   │  └─ 53 字符 = 盐(22) + 摘要(31)，盐就存在这里，不需要单独保存
         │   └──── cost = 12
         └──────── 算法版本 2b

    关键点：每次调用都会生成**新的随机盐**，所以同一个密码两次哈希结果不同。
    这是有意设计 —— 让攻击者无法通过「哈希相同」判断两个用户用了同一个密码，
    也让预先算好的彩虹表失效。验证时 bcrypt 会从哈希串里自行取出盐。

    Raises:
        PasswordHashError: 密码为空、或超过 72 字节。
    """
    if not plain_password:
        raise PasswordHashError("密码不能为空")

    password_bytes = plain_password.encode("utf-8")
    if len(password_bytes) > MAX_PASSWORD_BYTES:
        raise PasswordHashError(
            f"密码过长：{len(password_bytes)} 字节，上限为 {MAX_PASSWORD_BYTES} 字节。"
            f"（注意中文每个字符占 3 字节，约 {MAX_PASSWORD_BYTES // 3} 个汉字即达上限）"
        )

    # gensalt 生成随机盐并附带 cost 信息
    salt = bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
    hashed = bcrypt.hashpw(password_bytes, salt)
    # bcrypt 返回 bytes，数据库字段是字符串，统一解码为 ASCII（哈希只含 ASCII 字符）
    return hashed.decode("ascii")


def verify_password(plain_password: str, password_hash: str) -> bool:
    """校验明文密码与哈希是否匹配。

    设计原则：**只返回 True/False，绝不抛异常。**
    因为登录接口对「密码错误」和「用户不存在」应返回同样的响应，
    不泄露「这个用户名是否存在」的信息（防止用户名枚举攻击）。
    如果这里抛异常，调用方就必须到处写 try/except，容易漏掉。

    以下情况统一返回 False：
        - 密码为空
        - 哈希为空、None 或格式非法（例如数据库里的脏数据）
        - 密码不匹配
    """
    if not plain_password or not password_hash:
        return False

    try:
        password_bytes = plain_password.encode("utf-8")
        # bcrypt 5.x 对超长密码抛 ValueError，这里一并按「验证失败」处理。
        # 注意不要在此截断密码：截断会让超长密码的错误前缀也能通过验证。
        if len(password_bytes) > MAX_PASSWORD_BYTES:
            return False

        return bcrypt.checkpw(password_bytes, password_hash.encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError):
        # 哈希格式非法（脏数据）、类型不对等情况
        return False


def needs_rehash(password_hash: str) -> bool:
    """判断已有哈希是否需要用当前配置重新计算。

    使用场景：将来把 BCRYPT_ROUNDS 从 12 提到 14 时，数据库里的旧哈希
    仍是 cost=12。可以在用户**下次成功登录时**用新 cost 重新哈希并更新，
    实现「无感知升级」，而不需要强制所有人改密码。

    返回 True 的情况：
        - 哈希格式非法，无法解析
        - 哈希使用的 cost 低于当前 BCRYPT_ROUNDS
        - 哈希使用的算法不是 bcrypt
    """
    if not password_hash:
        return True

    try:
        # bcrypt 哈希格式固定为 $2b$<cost>$...，cost 是第 2 段
        parts = password_hash.split("$")
        if len(parts) < 4 or parts[1] not in ("2a", "2b", "2y"):
            return True

        cost = int(parts[2])
        return cost < BCRYPT_ROUNDS
    except (ValueError, IndexError, AttributeError):
        return True

SECRET_KEY = settings.JWT_SECRET_KEY
ALGORITHM = settings.JWT_ALGORITHM
ACCESS_TOKEN_EXPIRE = timedelta(minutes = settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
REFRESH_TOKEN_EXPIRE = timedelta(days = settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)

def _create_token(subject: str | int, expires_delta: timedelta, token_type: str) -> str:
    expire = datetime.now(timezone.utc) + expires_delta
    payload = {
        "sub": str(subject),
        "exp": expire,
        "type": token_type,
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)

def create_access_token(subject: str | int, expires_delta: timedelta | None = None) -> str:
    """签发 access token。

    subject = 用户标识（一般用 user.id）。
    """
    if expires_delta is None:
        expires_delta = ACCESS_TOKEN_EXPIRE
    return _create_token(subject, expires_delta, "access")

def create_refresh_token(subject: str | int) -> str:
    """签发 refresh token。有效期比 access token 长得多。"""
    return _create_token(subject, REFRESH_TOKEN_EXPIRE, "refresh")

def decode_token(token: str, expected_type: str | None = None) -> dict | None:
    """解码并验证 token。失败返回 None，不抛异常（和 verify_password 同一原则）。

    以下情况统一返回 None：
        - token 为 None、空字符串或非字符串类型
        - 格式非法
        - 签名不匹配（被篡改、或用别的密钥签发）
        - 已过期
        - expected_type 非 None 且与 token 中的 type 不一致
    """
    # 前置检查：不满足契约的输入直接拒绝。
    # 必要性：python-jose 内部会调用 token.rsplit()，传入 None 时抛 AttributeError
    # 而不是 JWTError，下面的 except 捕获不到，会导致接口 500 而不是返回 401。
    if not isinstance(token, str) or not token:
        return None

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    # 校验放在 try 外面
    if expected_type is not None and payload.get("type") != expected_type:
        return None
    return payload
