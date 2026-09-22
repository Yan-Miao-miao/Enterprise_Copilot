from pydantic import BaseModel, Field, field_validator
from datetime import datetime, timezone

class UserCreate(BaseModel):
    """注册请求体。"""
    username: str = Field(min_length=3, max_length=50, description="登录用户名")
    password: str = Field(min_length=8, max_length=64, description="密码：仅允许英文字母、数字、符号")
    email: str | None = None
    full_name: str | None = None

    @field_validator("password")
    @classmethod
    def validate_password_charset(cls, v: str) -> str:
        """限制密码为可打印 ASCII 字符。

        为什么需要这个限制（两个理由）：
        1. bcrypt 只处理密码的前 72 **字节**。非 ASCII 字符在 UTF-8 下占多字节
           （中文 3 字节、emoji 4 字节），64 字符的中文密码就是 192 字节，
           会直接触发 PasswordHashError 变成 500 错误。
           限定 ASCII 后每字符恒为 1 字节，字节上限不可能被触及。
        2. 统一字符集可以避免「看起来一样但编码不同」的密码问题，
           例如全角 Ａ 与半角 A、不同 Unicode 归一化形式。

        为什么用白名单而不是 isascii()：
        isascii() 会放行控制字符（\\x00-\\x1f）和空格。
        密码里的不可见控制字符会导致用户无法通过键盘复现自己设的密码，
        也会让日志、命令行传参出现诡异问题。所以只允许 0x21-0x7E
        （可打印且非空格），即英文字母、数字、常见符号。
        """
        if not all(0x21 <= ord(ch) <= 0x7E for ch in v):
            raise ValueError(
                "密码只能包含英文字母、数字和符号（不支持中文、日文、emoji、空格）"
            )
        return v

class UserRead(BaseModel):
    """用户信息响应体。⚠️ 绝对不能包含 password_hash！"""
    id: int
    username: str
    email: str | None
    full_name: str | None
    role: str
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}   # ← 让 pydantic 能从 ORM 对象读取属性

class UserLogin(BaseModel):
    username: str
    password: str