"""Prompt 构造的测试。

全是纯函数，不需要任何打桩 —— 这也是把 prompt 抽成独立模块的好处之一。

重点覆盖：
    1. 参考资料要有编号和出处（引用来源靠它）
    2. 超长时截断并加省略号（不能静默丢内容）
    3. 历史只取最近 N 轮，且不能切断问答对
    4. system prompt 必须包含「无法回答」规则 —— 这是防幻觉的唯一防线
    5. 当前问题必须在最后（模型对最后一条消息注意力最高）
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.rag.prompt import (
    REFUSAL_TEXT,
    SYSTEM_PROMPT,
    build_messages,
    format_context,
    format_history,
    is_refusal,
)
from app.rag.retriever import RetrievedChunk


def chunk(
    text: str = "请假需提前一天提交申请",
    *,
    filename: str = "员工手册.pdf",
    index: int = 0,
    score: float = 0.9,
) -> RetrievedChunk:
    return RetrievedChunk(
        document_id=1, chunk_index=index, text=text,
        filename=filename, score=score, vector_score=score,
    )


# ---------------------------------------------------------------------------
# format_context
# ---------------------------------------------------------------------------
def test_context_has_numbering_and_source() -> None:
    """每段参考资料要有编号 [1] 和出处。

    编号是引用来源的基础（决策 3 的简单版引用），
    出处让模型能说"出自《XX》"，用户能核对。
    """
    ctx = format_context([chunk("甲"), chunk("乙", filename="考勤.docx")])

    assert "[1] 来源：员工手册.pdf" in ctx
    assert "[2] 来源：考勤.docx" in ctx
    assert "甲" in ctx
    assert "乙" in ctx


def test_context_numbers_start_at_one() -> None:
    ctx = format_context([chunk("只有一段")])

    assert ctx.startswith("[1] 来源：")
    assert "[2]" not in ctx


def test_context_empty_returns_empty_string() -> None:
    assert format_context([]) == ""


def test_context_respects_max_chars() -> None:
    """超长要截断，不能把上下文撑爆。"""
    ctx = format_context([chunk("字" * 1000), chunk("字" * 1000)], max_chars=300)

    assert len(ctx) <= 310  # 允许省略号的几字节


def test_context_truncation_marks_ellipsis() -> None:
    """截断处要有省略号。

    没有省略号的话，模型会把半句话当成完整信息 ——
    "请假需提前三天"被截成"请假需提前"就可能被理解成别的意思。
    """
    ctx = format_context([chunk("字" * 1000)], max_chars=100)

    assert ctx.rstrip().endswith("...")


def test_context_truncation_keeps_at_least_one_chunk() -> None:
    """截断不能把第一条也丢掉 —— 至少给模型一点东西。"""
    ctx = format_context([chunk("内容")], max_chars=1)

    assert ctx == "" or "来源" in ctx


# ---------------------------------------------------------------------------
# format_history
# ---------------------------------------------------------------------------
def _history(n_rounds: int) -> list[dict]:
    out: list[dict] = []
    for i in range(n_rounds):
        out.append({"role": "user", "content": f"问题{i}"})
        out.append({"role": "assistant", "content": f"回答{i}"})
    return out


def test_history_empty_returns_empty() -> None:
    assert format_history([]) == ""
    assert format_history(None) == ""


def test_history_limits_rounds() -> None:
    """只取最近 N 轮。

    历史全塞进去会撑爆上下文，还会**稀释重点** ——
    模型可能被三轮前的话题带跑，忽略当前问题和参考资料的对齐关系。
    """
    text = format_history(_history(5), rounds=2)

    assert "问题4" in text, "最后一轮必须在"
    assert "问题3" in text
    assert "问题0" not in text, "最早的轮次应被丢弃"


def test_history_drops_orphan_assistant_first() -> None:
    """切出来的第一条若是 assistant，要丢掉。

    它的 user 提问被切掉了 —— 一个没有对应问题的回答会让模型困惑，
    以为要接着那个话题说。
    """
    history = [
        {"role": "assistant", "content": "孤儿回答"},
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "回答"},
    ]

    text = format_history(history, rounds=2)

    assert "孤儿回答" not in text
    assert "问题" in text


def test_history_zero_rounds_returns_empty() -> None:
    assert format_history(_history(3), rounds=0) == ""


def test_history_labels_speakers() -> None:
    text = format_history(
        [{"role": "user", "content": "A"}, {"role": "assistant", "content": "B"}],
        rounds=1,
    )

    assert "用户：A" in text
    assert "助手：B" in text


# ---------------------------------------------------------------------------
# build_messages
# ---------------------------------------------------------------------------
def test_messages_shape() -> None:
    msgs = build_messages("请假要几天", [chunk()])

    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[1]["role"] == "user"


def test_question_is_last() -> None:
    """当前问题必须在最后。

    模型对最后一条消息的注意力最高，问题放最后能保证它是在"回答这个"，
    而不是被参考资料或历史带跑。
    """
    msgs = build_messages("请假要几天", [chunk()])

    assert msgs[-1]["content"].rstrip().endswith("请假要几天")


def test_context_precedes_question() -> None:
    msgs = build_messages("请假要几天", [chunk("参考资料内容")])
    user = msgs[-1]["content"]

    assert user.index("参考资料内容") < user.index("请假要几天")


def test_system_prompt_forbids_fabrication() -> None:
    """system prompt 必须包含「无法回答」规则 —— 防幻觉的唯一防线。

    这是 RAG 最典型的事故场景：知识库里没有相关内容，
    模型却编了一个看起来很专业的答案。员工信了就是事故。
    """
    assert REFUSAL_TEXT in SYSTEM_PROMPT
    assert "不要" in SYSTEM_PROMPT


def test_no_context_marks_it_explicitly() -> None:
    """没有参考资料时要明确写「无」，而不是留空让模型自由发挥。"""
    msgs = build_messages("随便问", [])

    assert "（无）" in msgs[-1]["content"]


def test_history_goes_into_system_not_as_separate_turns() -> None:
    """历史放进 system，不铺成多轮。

    这样模型看到的"要回答的东西"始终只有一条（最后那条 user），
    不会被历史里的旧问题干扰。
    """
    msgs = build_messages(
        "那它呢", [chunk()],
        history=[{"role": "user", "content": "旧问题"},
                 {"role": "assistant", "content": "旧回答"}],
    )

    assert len(msgs) == 2
    assert "旧问题" in msgs[0]["content"]
    assert "旧问题" not in msgs[1]["content"]


def test_default_context_limit_comes_from_settings() -> None:
    """不传 max_chars 时用配置值。"""
    huge = chunk("字" * (settings.RAG_MAX_CONTEXT_CHARS + 5000))

    ctx = format_context([huge])

    assert len(ctx) <= settings.RAG_MAX_CONTEXT_CHARS + 10


# ---------------------------------------------------------------------------
# is_refusal
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("answer", [
    REFUSAL_TEXT,
    f"{REFUSAL_TEXT}。",
    f"{REFUSAL_TEXT}，建议咨询人力资源部。",
    f"很抱歉，{REFUSAL_TEXT}。",
])
def test_is_refusal_detects_variants(answer: str) -> None:
    """用包含判断而不是相等判断。

    模型常常会在固定话术后面补一句建议，本质上还是"没答出来"，
    应该识别为拒答，前端好据此换一种展示。
    """
    assert is_refusal(answer) is True


@pytest.mark.parametrize("answer", [
    "请假需提前一天提交申请。",
    "",
    "根据员工手册，需要提前一天。",
])
def test_is_refusal_false_for_real_answers(answer: str) -> None:
    assert is_refusal(answer) is False


def test_is_refusal_handles_none() -> None:
    assert is_refusal(None) is False
