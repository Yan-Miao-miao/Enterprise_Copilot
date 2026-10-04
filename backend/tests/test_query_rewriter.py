"""查询改写的测试。

重点覆盖：
    1. 没有历史时不调 LLM（第一轮的问题按定义就是独立的，改写无意义）
    2. 有历史时用历史改写
    3. 模型爱加前缀 / 引号 / 多行 —— 必须清理干净（前缀会被编码进向量）
    4. **任何失败都退回原问题**（改写是锦上添花，绝不能拖垮主流程）
    5. 空结果退回原问题（不能拿空字符串去检索）
"""

from __future__ import annotations

import pytest

from app.core.exceptions import LLMError
from app.rag.query_rewriter import LLMQueryRewriter, _clean, _format_history

HISTORY = [
    {"role": "user", "content": "年假天数是怎么按司龄划分的？"},
    {"role": "assistant", "content": "满1年不满3年5天，满3年不满5年7天……"},
]


class FakeLLM:
    def __init__(self, answer: str = "改写后的问题", *, fail: Exception | None = None) -> None:
        self.answer = answer
        self.fail = fail
        self.calls: list[tuple[list[dict], dict]] = []

    async def chat(self, messages, *, temperature=None, max_tokens=None) -> str:
        self.calls.append((messages, {"temperature": temperature, "max_tokens": max_tokens}))
        if self.fail:
            raise self.fail
        return self.answer


# ---------------------------------------------------------------------------
# 无历史：不调 LLM
# ---------------------------------------------------------------------------
async def test_no_history_skips_llm() -> None:
    """没有历史时直接返回原问题，**不调 LLM**。

    第一轮的问题按定义就是独立的 —— 没有上下文可以依赖，改写不可能
    带来任何改善，只会白白多花一次调用的钱和延迟。
    这也让单轮问答的延迟完全不受本功能影响。
    """
    llm = FakeLLM()
    r = LLMQueryRewriter(llm)

    got = await r.rewrite("年假有几天？", [])

    assert got == "年假有几天？"
    assert llm.calls == []


async def test_whitespace_question_returns_as_is() -> None:
    llm = FakeLLM()
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("   ", HISTORY) == "   "
    assert llm.calls == []


async def test_question_is_stripped() -> None:
    llm = FakeLLM()
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("  年假有几天？  ", []) == "年假有几天？"


# ---------------------------------------------------------------------------
# 有历史：调 LLM 改写
# ---------------------------------------------------------------------------
async def test_rewrites_with_history() -> None:
    llm = FakeLLM("病假期间的工资按什么比例发放？")
    r = LLMQueryRewriter(llm)

    got = await r.rewrite("那病假呢？", HISTORY)

    assert got == "病假期间的工资按什么比例发放？"
    assert len(llm.calls) == 1


async def test_history_is_included_in_prompt() -> None:
    llm = FakeLLM("x")
    r = LLMQueryRewriter(llm)

    await r.rewrite("那病假呢？", HISTORY)

    messages, _ = llm.calls[0]
    joined = " ".join(m["content"] for m in messages)
    assert "年假天数是怎么按司龄划分的？" in joined
    assert "那病假呢？" in joined


async def test_uses_deterministic_temperature() -> None:
    """改写必须用 temperature=0。

    改写结果直接决定检索命中哪些文档 —— 同一个追问每次改成不同的问题，
    会让行为不可复现，评测也没法比。
    """
    llm = FakeLLM("x")
    r = LLMQueryRewriter(llm)

    await r.rewrite("那病假呢？", HISTORY)

    _, kwargs = llm.calls[0]
    assert kwargs["temperature"] == 0.0


async def test_caps_max_tokens() -> None:
    """改写结果是一句话，max_tokens 要收紧。

    给多了模型会开始解释，既慢又容易把解释内容混进检索词。
    """
    llm = FakeLLM("x")
    r = LLMQueryRewriter(llm)

    await r.rewrite("那病假呢？", HISTORY)

    _, kwargs = llm.calls[0]
    assert kwargs["max_tokens"] == 200


# ---------------------------------------------------------------------------
# 清理模型输出
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("raw", "expected"), [
    ("病假工资怎么算？", "病假工资怎么算？"),
    ("改写后的问题：病假工资怎么算？", "病假工资怎么算？"),
    ("改写结果：病假工资怎么算？", "病假工资怎么算？"),
    ("问题：病假工资怎么算？", "病假工资怎么算？"),
    ('"病假工资怎么算？"', "病假工资怎么算？"),
    ("「病假工资怎么算？」", "病假工资怎么算？"),
    ("病假工资怎么算？\n\n解释：我根据历史补全了问题", "病假工资怎么算？"),
    ("  病假工资怎么算？  ", "病假工资怎么算？"),
])
def test_clean_strips_model_noise(raw: str, expected: str) -> None:
    """模型爱加前缀 / 引号 / 多行解释，都要清掉。

    前缀会被编码进查询向量，直接影响命中 —— 实测模型经常输出
    「改写后的问题：xxx」这种格式。
    """
    assert _clean(raw) == expected


def test_clean_empty_returns_empty() -> None:
    assert _clean("") == ""
    assert _clean("   \n  ") == ""


async def test_prefixed_answer_is_cleaned() -> None:
    """端到端：模型带前缀时，最终返回的是干净的问题。"""
    llm = FakeLLM("改写后的问题：病假工资怎么算？")
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("那病假呢？", HISTORY) == "病假工资怎么算？"


# ---------------------------------------------------------------------------
# 历史格式化
# ---------------------------------------------------------------------------
def test_format_history_labels_speakers() -> None:
    text = _format_history(HISTORY, rounds=3)

    assert "用户：年假天数是怎么按司龄划分的？" in text
    assert "助手：满1年不满3年5天" in text


def test_format_history_truncates_long_assistant_reply() -> None:
    """助手的回答可能几百字，截断 —— 改写只需要知道"在聊什么话题"。"""
    long_reply = [{"role": "assistant", "content": "答" * 500}]

    text = _format_history(long_reply, rounds=1)

    assert len(text) < 200


def test_format_history_limits_rounds() -> None:
    many = []
    for i in range(6):
        many.append({"role": "user", "content": f"问题{i}"})
        many.append({"role": "assistant", "content": f"回答{i}"})

    text = _format_history(many, rounds=1)

    assert "问题5" in text
    assert "问题0" not in text


def test_format_history_empty() -> None:
    assert _format_history([], rounds=3) == ""


# ---------------------------------------------------------------------------
# 失败降级 —— 本模块最重要的约束
# ---------------------------------------------------------------------------
async def test_llm_error_falls_back_to_original() -> None:
    """LLM 报错时退回原问题，**不向上抛**。

    改写是"锦上添花"：失败时最坏的结果应该是"退化成没有改写"
    （也就是之前的行为），而不是让整个问答挂掉。
    """
    llm = FakeLLM(fail=LLMError("上游挂了"))
    r = LLMQueryRewriter(llm)

    got = await r.rewrite("那病假呢？", HISTORY)

    assert got == "那病假呢？"


async def test_arbitrary_exception_falls_back() -> None:
    """连非 LLMError 的意外异常也要兜住。

    改写失败的原因可能很多（网络、解析、模型返回意外结构），
    全都在这里兜住，主流程才不会被它拖垮。
    """
    llm = FakeLLM(fail=RuntimeError("意料之外"))
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("那病假呢？", HISTORY) == "那病假呢？"


@pytest.mark.parametrize("empty", ["", "   ", "\n\n"])
async def test_empty_rewrite_falls_back(empty: str) -> None:
    """模型返回空白时退回原问题。

    不能拿空字符串去检索 —— embedding 对空串不报错，会返回一个
    无意义向量，然后检索出一堆随机内容（Step 3.1 踩过的坑）。
    """
    llm = FakeLLM(empty)
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("那病假呢？", HISTORY) == "那病假呢？"


async def test_prefix_only_rewrite_falls_back() -> None:
    """模型只返回一个前缀（「改写后的问题：」）时也要退回原问题。"""
    llm = FakeLLM("改写后的问题：")
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("那病假呢？", HISTORY) == "那病假呢？"


async def test_unchanged_question_is_fine() -> None:
    """模型判断问题已完整、原样返回 —— 这是正常情况，不是失败。"""
    llm = FakeLLM("报销标准是多少？")
    r = LLMQueryRewriter(llm)

    assert await r.rewrite("报销标准是多少？", HISTORY) == "报销标准是多少？"
