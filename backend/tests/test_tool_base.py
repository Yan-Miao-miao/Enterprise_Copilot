"""工具层公共定义（base.py）的测试。

这些是"所有工具都会用"的零件，所以它们错了会**同时**影响每一个工具：
    - 限长失效 -> 每次工具调用都可能撑爆上下文
    - 枚举校验放过非法值 -> 静默变成"查不到"，永远发现不了
    - bool 被当成 int -> 模型传 true 变成数字 1，用了它没想表达的值
"""

from __future__ import annotations

import pytest

from app.agent.tools.base import (
    TRUNCATION_NOTE,
    ToolContext,
    ToolResult,
    coerce_enum_arg,
    coerce_int_arg,
    truncate_tool_result,
)
from app.core.config import settings

# ⚠️ 故意用**不是 1** 的项目 id：用 1 的话「写死成 1」的变异也能通过，
#    测试看起来在验证隔离、实际什么也没验证（Sprint 4 踩过同样的坑）。
PROJECT_ID = 42


# ---------------------------------------------------------------------------
# truncate_tool_result
# ---------------------------------------------------------------------------
def test_truncate_is_noop_when_under_limit() -> None:
    assert truncate_tool_result("短内容", max_chars=100) == "短内容"


def test_truncate_appends_note_when_over_limit() -> None:
    result = truncate_tool_result("x" * 500, max_chars=100)

    assert len(result) <= 100
    assert result.endswith(TRUNCATION_NOTE.strip())
    assert result.startswith("x")


def test_truncate_notes_the_truncation() -> None:
    """必须让模型知道"这里被截断了"。

    不注明的话，模型会把半句话当成完整信息，然后基于残缺内容
    给出一个看起来很确定的错误答案。
    """
    result = truncate_tool_result("y" * 1000, max_chars=200)

    assert "截断" in result


@pytest.mark.parametrize("limit", [1, 5, 12, 13, 14, 20, 100])
def test_truncate_never_exceeds_limit(limit: int) -> None:
    """**任何** limit 下返回值都不能超过 limit —— 包括提示语本身放不下的极端情况。

    否则"限长"就是摆设：模型上下文照样被撑爆。
    """
    result = truncate_tool_result("z" * 5000, max_chars=limit)

    assert len(result) <= limit, f"limit={limit} 时返回了 {len(result)} 字符"


def test_truncate_treats_non_positive_limit_as_disabled() -> None:
    """limit <= 0 视为"不限长"，原样返回。

    锁定这个语义，免得将来有人以为 0 表示"全部砍掉"。
    """
    assert truncate_tool_result("abc", max_chars=0) == "abc"
    assert truncate_tool_result("abc", max_chars=-1) == "abc"


def test_truncate_uses_settings_by_default() -> None:
    """不传 max_chars 时读配置。"""
    long_text = "a" * (settings.AGENT_TOOL_RESULT_MAX_CHARS + 500)

    result = truncate_tool_result(long_text)

    assert len(result) <= settings.AGENT_TOOL_RESULT_MAX_CHARS


# ---------------------------------------------------------------------------
# coerce_int_arg
# ---------------------------------------------------------------------------
def test_coerce_int_accepts_valid_value() -> None:
    assert coerce_int_arg(5, field_name="top_n") == (5, None)


def test_coerce_int_none_means_not_provided() -> None:
    """None 不是错误 —— 表示模型没传这个可选参数。"""
    assert coerce_int_arg(None, field_name="top_n") == (None, None)


@pytest.mark.parametrize("value", [True, False])
def test_coerce_int_rejects_bool(value: bool) -> None:
    """⚠️ bool 是 int 的子类，必须显式排除。

    不排除的话 `true` 会被当成数字 1 —— 静默用了一个模型没想表达的值。
    项目在 reranker 的 index 校验里踩过同一个坑（见 test_reranker.py）。
    """
    parsed, err = coerce_int_arg(value, field_name="top_n")

    assert parsed is None
    assert err is not None
    assert "bool" in err


@pytest.mark.parametrize("value", [5.0, "5", [], {}])
def test_coerce_int_rejects_non_int(value: object) -> None:
    parsed, err = coerce_int_arg(value, field_name="top_n")

    assert parsed is None
    assert err is not None


@pytest.mark.parametrize("value", [0, -1, 21, 999])
def test_coerce_int_rejects_out_of_range(value: int) -> None:
    """越界时**显式拒绝**并说明范围，不做静默钳制。

    钳制会让模型以为自己的参数生效了，进而基于错误前提继续推理。
    """
    parsed, err = coerce_int_arg(value, field_name="top_n", minimum=1, maximum=20)

    assert parsed is None
    assert err is not None
    assert "top_n" in err


def test_coerce_int_accepts_range_bounds() -> None:
    """边界值本身是合法的（闭区间）。"""
    assert coerce_int_arg(1, field_name="top_n", minimum=1, maximum=20) == (1, None)
    assert coerce_int_arg(20, field_name="top_n", minimum=1, maximum=20) == (20, None)


# ---------------------------------------------------------------------------
# coerce_enum_arg
# ---------------------------------------------------------------------------
def test_coerce_enum_normalizes_case_and_space() -> None:
    """大小写和首尾空格要归一化 —— 模型经常写成 "Annual" 或 " annual "。"""
    assert coerce_enum_arg("  ANNUAL ", ("annual", "sick"), field_name="leave_type") == (
        "annual",
        None,
    )


def test_coerce_enum_rejects_unknown_value_and_lists_allowed() -> None:
    """非法值必须被拒，而且**告诉模型合法取值** —— 否则它无从纠正。"""
    parsed, err = coerce_enum_arg("holiday", ("annual", "sick"), field_name="leave_type")

    assert parsed is None
    assert err is not None
    assert "annual" in err and "sick" in err


def test_coerce_enum_accepts_none_as_not_provided() -> None:
    """⚠️ `None` 表示"模型没传这个可选参数"，**不是错误**。

    这一点必须与 `coerce_int_arg(None)` 一致（那里返回 `(None, None)`）。
    两个同类函数语义不一致时调用方一定踩坑 ——
    Step 4.7 实测：可选枚举参数被全判成"不能为空"，25 条测试一起失败，
    而根因只有这一处。
    """
    assert coerce_enum_arg(None, ("annual",), field_name="leave_type") == (None, None)


def test_coerce_enum_none_semantics_match_int_helper() -> None:
    """直接对照两个函数的 None 语义，防止将来又改歪一个。"""
    assert coerce_enum_arg(None, ("annual",), field_name="x") == coerce_int_arg(
        None, field_name="x"
    )


def test_coerce_enum_rejects_non_string() -> None:
    parsed, err = coerce_enum_arg(123, ("annual",), field_name="leave_type")

    assert parsed is None
    assert err is not None
    assert "字符串" in err


def test_coerce_enum_rejects_injection_attempt() -> None:
    """注入尝试必须被拒。

    ⚠️ 这条不只是"防御 SQL 注入"（我们本来就参数化了）——
       更要紧的是：非法值若被放过，查询会**静默返回空结果**，
       业务上"查不到"是合法结果，所以这个 bug 永远不会被发现，
       只会表现为"这个功能有时候不好使"。
    """
    parsed, err = coerce_enum_arg(
        "annual' OR '1'='1", ("annual", "sick"), field_name="leave_type"
    )

    assert parsed is None
    assert err is not None


# ---------------------------------------------------------------------------
# ToolResult / ToolContext
# ---------------------------------------------------------------------------
def test_tool_result_defaults_to_success() -> None:
    r = ToolResult(content="ok")

    assert r.ok is True
    assert r.sources == []
    assert r.meta == {}


def test_tool_result_failure_sets_flag_and_meta() -> None:
    r = ToolResult.failure("出错了", tool="x")

    assert r.ok is False
    assert r.content == "出错了"
    assert r.meta["ok"] is False
    assert r.meta["tool"] == "x"


def test_tool_result_sources_are_independent_per_instance() -> None:
    """两个结果的 sources 不能共享同一个 list。

    共享的话，给 A 加引用会**同时**改到 B —— 而且完全不报错。
    """
    a = ToolResult(content="a")
    b = ToolResult(content="b")

    a.sources.append({"document_id": 1})

    assert b.sources == []


def test_tool_context_history_is_independent_per_instance() -> None:
    """history 用了 default_factory，不能是可变默认参数那样共享。"""
    a = ToolContext(user_id=1, db=None, project_id=1)  # type: ignore[arg-type]
    b = ToolContext(user_id=2, db=None, project_id=1)  # type: ignore[arg-type]

    a.history.append({"role": "user", "content": "x"})

    assert b.history == []


def test_tool_context_is_frozen() -> None:
    """上下文定义后不应被改 —— 尤其是 user_id（改了就是越权）。"""
    ctx = ToolContext(user_id=1, db=None, project_id=1)  # type: ignore[arg-type]

    with pytest.raises(Exception):
        ctx.user_id = 2  # type: ignore[misc]
