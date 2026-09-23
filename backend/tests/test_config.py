"""配置管理的测试。

这些测试的价值：配置是最容易「改错但不报错」的地方。
比如把 APP_PORT 写成 "8000 "（带空格），或把布尔值写成字符串，
如果没有测试，问题会推迟到运行时才以奇怪的方式暴露。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import BACKEND_DIR, Settings, get_settings


def test_settings_loads_from_env_file() -> None:
    """真实 .env 应能被正确读取。"""
    s = get_settings()

    assert s.APP_NAME == "Enterprise Copilot"
    assert s.APP_ENV == "local"
    assert s.LLM_MODEL == "deepseek-chat"
    assert s.EMBEDDING_MODEL == "BAAI/bge-m3"


def test_type_conversion_from_strings() -> None:
    """环境变量永远是字符串，pydantic 必须转成正确的 Python 类型。"""
    s = Settings(
        APP_PORT="9000",  # type: ignore[arg-type]
        APP_DEBUG="true",  # type: ignore[arg-type]
        LLM_TEMPERATURE="0.7",  # type: ignore[arg-type]
    )

    assert s.APP_PORT == 9000
    assert isinstance(s.APP_PORT, int)
    assert s.APP_DEBUG is True
    assert isinstance(s.APP_DEBUG, bool)
    assert s.LLM_TEMPERATURE == 0.7
    assert isinstance(s.LLM_TEMPERATURE, float)


def test_boolean_false_string_is_parsed() -> None:
    """经典的坑：非空字符串在 Python 里都是真值，pydantic 必须特殊处理。"""
    assert Settings(APP_DEBUG="false").APP_DEBUG is False  # type: ignore[arg-type]
    assert Settings(APP_DEBUG="0").APP_DEBUG is False  # type: ignore[arg-type]
    assert Settings(APP_DEBUG="no").APP_DEBUG is False  # type: ignore[arg-type]
    assert Settings(APP_DEBUG="1").APP_DEBUG is True  # type: ignore[arg-type]


def test_cors_origins_comma_separated_is_parsed() -> None:
    """逗号分隔的字符串应被解析成列表（这是自定义校验器的职责）。"""
    s = Settings(CORS_ORIGINS="http://a.com,http://b.com")  # type: ignore[arg-type]

    assert s.CORS_ORIGINS == ["http://a.com", "http://b.com"]


def test_cors_origins_empty_string_gives_empty_list() -> None:
    """空值不应产生 [''] 这种脏数据。"""
    assert Settings(CORS_ORIGINS="").CORS_ORIGINS == []  # type: ignore[arg-type]
    assert Settings(CORS_ORIGINS="  ,  ").CORS_ORIGINS == []  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 文档处理相关配置（Sprint 2）
# ---------------------------------------------------------------------------
def test_allowed_extensions_comma_separated_is_parsed() -> None:
    """复用与 CORS_ORIGINS 相同的逗号分隔解析逻辑。"""
    s = Settings(ALLOWED_EXTENSIONS=".pdf,.txt")  # type: ignore[arg-type]

    assert s.ALLOWED_EXTENSIONS == [".pdf", ".txt"]


def test_allowed_extensions_are_normalized() -> None:
    """大小写、缺前导点、空项都要被归一化。

    不归一化的话，配置看起来生效、实际永远匹配不上 ——
    上传校验是拿 Path(filename).suffix.lower() 去比对的，
    这种「配置静默失效」最难排查。
    """
    s = Settings(ALLOWED_EXTENSIONS="PDF, .Txt ,,md")  # type: ignore[arg-type]

    assert s.ALLOWED_EXTENSIONS == [".pdf", ".txt", ".md"]


def test_allowed_extensions_default_is_a_fresh_list() -> None:
    """默认值必须每次新建，不能所有实例共享同一个 list 对象。"""
    a = Settings().ALLOWED_EXTENSIONS
    b = Settings().ALLOWED_EXTENSIONS

    assert a == [".pdf", ".docx", ".txt", ".md"]
    assert a is not b


def test_chunk_params_defaults() -> None:
    s = Settings()

    assert s.CHUNK_SIZE == 500
    assert s.CHUNK_OVERLAP == 50
    # 默认值必须满足 overlap < size，否则开箱即坏
    assert s.CHUNK_OVERLAP < s.CHUNK_SIZE


@pytest.mark.parametrize(
    ("size", "overlap"),
    [
        (500, 500),  # 相等 -> 每步前进 0 字符 -> 死循环
        (500, 600),  # 重叠比 chunk 本身还大 -> 每步前进负数
        (0, 0),  # size 为 0
        (500, -1),  # 负重叠
    ],
)
def test_validate_for_startup_rejects_bad_chunk_params(size: int, overlap: int) -> None:
    """切分参数非法时必须在启动就报错。

    这些值不会让程序立刻崩溃，而是让切分陷入死循环 ——
    比启动失败难排查得多，所以必须在启动时拦下。
    """
    s = Settings(
        JWT_SECRET_KEY="a-real-key",  # 排除 JWT 那条，聚焦切分参数
        CHUNK_SIZE=size,
        CHUNK_OVERLAP=overlap,
    )

    with pytest.raises(RuntimeError, match="CHUNK_"):
        s.validate_for_startup()


def test_validate_for_startup_accepts_valid_chunk_params() -> None:
    """合法参数不应误报。"""
    s = Settings(JWT_SECRET_KEY="a-real-key", CHUNK_SIZE=500, CHUNK_OVERLAP=50)

    s.validate_for_startup()


def test_invalid_env_value_is_rejected() -> None:
    """非法枚举值应直接报错，而不是静默接受。"""
    with pytest.raises(ValidationError):
        Settings(APP_ENV="production")  # type: ignore[arg-type]  # 应为 prod


def test_invalid_log_format_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(LOG_FORMAT="xml")  # type: ignore[arg-type]


def test_is_sqlite_derived_property() -> None:
    assert Settings(DATABASE_URL="sqlite+aiosqlite:///./x.db").is_sqlite is True
    assert Settings(DATABASE_URL="mysql+aiomysql://u:p@h:3306/db").is_sqlite is False


def test_resolved_database_url_makes_path_absolute() -> None:
    """相对路径应被解析成基于 backend/ 的绝对路径。

    否则从不同目录启动服务会生成两个不同的数据库文件。
    """
    s = Settings(DATABASE_URL="sqlite+aiosqlite:///./data/app.db")
    resolved = s.resolved_database_url

    assert resolved.startswith("sqlite+aiosqlite:///")
    assert str(BACKEND_DIR).replace("\\", "/") in resolved
    assert resolved.endswith("/data/app.db")


def test_resolved_database_url_keeps_mysql_unchanged() -> None:
    """MySQL 的 URL 不含文件路径，不应被改动。"""
    url = "mysql+aiomysql://user:pw@127.0.0.1:3306/db?charset=utf8mb4"
    assert Settings(DATABASE_URL=url).resolved_database_url == url


def test_is_development_derived_property() -> None:
    assert Settings(APP_ENV="local").is_development is True
    assert Settings(APP_ENV="dev").is_development is True
    assert Settings(APP_ENV="prod").is_development is False


def test_validate_for_startup_raises_without_jwt_secret() -> None:
    """JWT 密钥未配置时，启动自检应报错并给出指引。"""
    s = Settings(JWT_SECRET_KEY="CHANGE_ME")

    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        s.validate_for_startup()


def test_get_settings_is_cached() -> None:
    """get_settings 应返回同一个实例（单例）。"""
    assert get_settings() is get_settings()


def test_get_settings_cache_can_be_cleared() -> None:
    first = get_settings()
    get_settings.cache_clear()
    second = get_settings()

    assert first is not second
    # 清理缓存后重新读取，内容应一致
    assert first.APP_NAME == second.APP_NAME
