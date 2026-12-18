"""异常 → HTTP 状态码映射的回归测试。

为什么要单独一个文件守它：
    `app_error_handler` 的取值方式是
        EXCEPTION_STATUS_MAP.get(type(exc), status.HTTP_400_BAD_REQUEST)
    —— 默认值是 **400**。所以"新增异常忘了登记"不会报错，
    只会静默地把一个 500 变成 400，把排查方向带偏
    （明明是服务端问题，前端却以为是自己参数写错了）。

    Step 2.3 的注意事项、以及本 Sprint 5.3 都专门提过这个坑，
    但之前只有零散的逐条断言（test_storage.py / test_reranker.py）。
    这个文件把它变成**全量**检查：新增异常类却忘了登记，测试立刻失败。
"""

from __future__ import annotations

import inspect

import pytest
from fastapi import status

import app.core.exceptions as exceptions
from app.core.error_handlers import EXCEPTION_STATUS_MAP
from app.core.exceptions import AgentError, AppError


def _all_app_error_subclasses() -> list[type[AppError]]:
    return [
        cls
        for _, cls in inspect.getmembers(exceptions, inspect.isclass)
        if issubclass(cls, AppError) and cls is not AppError
    ]


def test_every_app_error_subclass_is_registered() -> None:
    """⚠️ 每一个 AppError 子类都必须在映射表里。

    漏了的话它不是"报错"，而是**静默降级成 400** ——
    这正是最难发现的一类问题。
    """
    missing = [
        cls.__name__
        for cls in _all_app_error_subclasses()
        if cls not in EXCEPTION_STATUS_MAP
    ]

    assert not missing, (
        f"以下异常没有登记到 EXCEPTION_STATUS_MAP，会静默回退成 400：{missing}"
        f" —— 请到 app/core/error_handlers.py 里补上"
    )


def test_map_has_no_stale_entries() -> None:
    """映射表里也不该有"已经不存在的异常"（重构后会留下死条目）。"""
    known = set(_all_app_error_subclasses())

    stale = [cls.__name__ for cls in EXCEPTION_STATUS_MAP if cls not in known]

    assert not stale, f"映射表里有已不存在的异常类：{stale}"


def test_error_codes_are_unique() -> None:
    """每个异常的 code 必须唯一。

    code 是排查时的第一线索（日志里只写 code 和 message）。
    复制粘贴一个新异常却忘了改 code，会让日志里出现两个不同的错误
    长得一模一样 —— 排查的人会去翻错的代码。
    """
    codes: dict[str, list[str]] = {}
    for cls in _all_app_error_subclasses():
        try:
            code = cls().code
        except TypeError:
            continue  # 需要必填参数的异常，跳过
        codes.setdefault(code, []).append(cls.__name__)

    duplicated = {code: names for code, names in codes.items() if len(names) > 1}

    assert not duplicated, f"这些 code 被多个异常共用：{duplicated}"


def test_every_subclass_has_a_meaningful_code() -> None:
    """code 不能是基类的默认值 APP_ERROR。

    全部是 APP_ERROR 的话，日志里根本无法区分是哪个环节出的问题 ——
    这等于没有 code。
    """
    vague = []
    for cls in _all_app_error_subclasses():
        try:
            exc = cls()
        except TypeError:
            continue
        if exc.code == "APP_ERROR":
            vague.append(cls.__name__)

    assert not vague, f"这些异常没有自己的 code（沿用基类默认值）：{vague}"


def test_every_subclass_is_instantiable_with_defaults() -> None:
    """每个异常都要能无参构造。

    不能在 raise 的地方才发现"这个异常必须传参数"——
    那样错误路径本身会抛 TypeError，把一个可读的业务错误变成 500。
    """
    for cls in _all_app_error_subclasses():
        try:
            exc = cls()
        except TypeError as err:
            pytest.fail(f"{cls.__name__}() 无法无参构造：{err}")

        assert isinstance(exc.message, str) and exc.message, f"{cls.__name__} 的 message 为空"
        assert isinstance(exc.code, str) and exc.code, f"{cls.__name__} 的 code 为空"


# ---------------------------------------------------------------------------
# Sprint 4 新增的 AgentError
# ---------------------------------------------------------------------------
def test_agent_error_maps_to_500() -> None:
    """Agent 编排失败是**我们自己的**问题，不是上游的 —— 所以是 500 不是 502。

    （上游各有独立 code 且映射 502：EmbeddingError / RerankError / LLMError。）
    """
    assert EXCEPTION_STATUS_MAP[AgentError] == status.HTTP_500_INTERNAL_SERVER_ERROR


def test_agent_error_carries_its_code() -> None:
    exc = AgentError("模型请求了不存在的工具 'x'")

    assert exc.code == "AGENT_ERROR"
    assert "不存在的工具" in exc.message
    assert str(exc) == exc.message


def test_agent_error_is_not_confused_with_upstream_errors() -> None:
    """AgentError 必须与三个上游错误**区分开**。

    混在一起的话，"Agent 编排写错了"和"DeepSeek 挂了"在日志里长得一样，
    但排查方向完全不同。
    """
    from app.core.exceptions import EmbeddingError, LLMError, RerankError

    codes = {
        AgentError().code,
        EmbeddingError().code,
        RerankError().code,
        LLMError().code,
    }

    assert len(codes) == 4
