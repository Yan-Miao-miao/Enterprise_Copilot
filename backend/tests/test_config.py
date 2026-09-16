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
