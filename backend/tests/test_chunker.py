"""Chunk 切分的测试。

核心是四条**不变量**（invariant）—— 它们必须对任意合法参数都成立：
    1. 每个 chunk 长度 <= size
    2. 无内容丢失（原文字符都出现在某个 chunk 里）
    3. 相邻 chunk 恰好重叠 overlap 个字符
    4. 一定终止（overlap < size 保证 step >= 1）

为什么用「唯一标记」构造文本：
    如果文本里有重复片段（比如 "aaaa..."），测量相邻 chunk 的
    「最长公共前后缀」会得到虚假的重叠长度 —— 实测用 "0123456789..."
    测量 size=50/overlap=0 会得出「重叠 50」的错误结论。
    用 <000> <001> ... 这种唯一样本才能可靠检测重叠与内容丢失。
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.rag.chunker import Chunk, build_chunks, split_text


def _marked_text(count: int) -> str:
    """构造含唯一标记的文本，每个块 5 字符，便于精确定位。"""
    return "".join(f"<{i:03d}>" for i in range(count))


def _borderline_overlap(a: str, b: str) -> int:
    """相邻块的实际重叠长度（最长公共前后缀）。"""
    best = 0
    for k in range(1, min(len(a), len(b)) + 1):
        if a[-k:] == b[:k]:
            best = k
    return best


# ---------------------------------------------------------------------------
# 不变量 1：每个 chunk 不超过 size
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("size", "overlap"),
    [(10, 0), (10, 5), (60, 0), (60, 10), (60, 59), (100, 25), (500, 50)],
)
def test_every_chunk_is_at_most_size(size: int, overlap: int) -> None:
    """无论参数如何，单个 chunk 都不能超过 size。

    超长会导致超出 embedding 模型的 token 上限，或让单条向量概括太多
    内容而降低检索精度。
    """
    text = _marked_text(300)

    chunks = split_text(text, size=size, overlap=overlap)

    assert chunks
    over = [c for c in chunks if len(c) > size]
    assert over == [], f"有 {len(over)} 个 chunk 超长: {[len(c) for c in over][:3]}"


# ---------------------------------------------------------------------------
# 不变量 2：无内容丢失
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("size", "overlap"),
    [(10, 0), (10, 5), (60, 0), (60, 10), (60, 30), (100, 25)],
)
def test_no_content_is_lost(size: int, overlap: int) -> None:
    """原文的每个标记都必须出现在至少一个 chunk 里。

    这是最容易悄悄出错的地方：主循环若把 start 推得比 end 还快，
    中间就会漏掉一段，而 chunk 数看起来完全正常。
    """
    count = 300
    text = _marked_text(count)

    chunks = split_text(text, size=size, overlap=overlap)

    joined = "\n".join(chunks)
    missing = [i for i in range(count) if f"<{i:03d}>" not in joined]
    assert missing == [], f"丢失了标记: {missing[:5]}"


# ---------------------------------------------------------------------------
# 不变量 3：相邻重叠恰好等于 overlap
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("overlap", [0, 1, 10, 20, 30])
def test_consecutive_chunks_overlap_exactly(overlap: int) -> None:
    """两个「满长度」的相邻 chunk 必须恰好重叠 overlap 个字符。

    为什么需要重叠：句子被从中间切断时两半语义都不完整，
    重叠保证跨边界的信息至少在一个 chunk 里是完整的。
    重叠量少了会丢上下文，多了会浪费 embedding 额度。
    """
    size = 60
    chunks = split_text(_marked_text(300), size=size, overlap=overlap)

    full = [c for c in chunks if len(c) == size]
    assert len(full) >= 3, "样本太短，无法验证重叠"

    measured = [_borderline_overlap(a, b) for a, b in zip(full, full[1:])]
    assert set(measured) == {overlap}, f"实际重叠 {sorted(set(measured))}，期望 {overlap}"


def test_overlap_is_zero_when_disabled() -> None:
    """overlap=0 时相邻块不应有重叠，但也不能有缺口。"""
    size = 60
    chunks = split_text(_marked_text(300), size=size, overlap=0)

    full = [c for c in chunks if len(c) == size]
    assert all(_borderline_overlap(a, b) == 0 for a, b in zip(full, full[1:]))


# ---------------------------------------------------------------------------
# 不变量 4：一定终止
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("size", "overlap"),
    [(10, 9), (10, 5), (500, 499), (1000, 999)],
)
def test_terminates_even_with_tiny_step(size: int, overlap: int) -> None:
    """step = size - overlap 最小时（=1）也必须正常结束。

    回归防护：若 overlap >= size，step <= 0，start 永远不前进 ——
    死循环，且**不报任何错**，只会把 CPU 占满。
    本测试确保极端但合法的参数能跑完。
    """
    text = "x" * 2000

    chunks = split_text(text, size=size, overlap=overlap)

    assert len(chunks) > 0
    # step=1 时块数应约为 (n - overlap) / 1
    expected = len(text) - overlap if size - overlap == 1 else None
    if expected is not None:
        assert len(chunks) == pytest.approx(expected, abs=2)


# ---------------------------------------------------------------------------
# 边界情况
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["", "   ", "\n\n\n", "\t \r\n "])
def test_blank_text_returns_empty_list(text: str) -> None:
    """空 / 纯空白返回 []，不是 ['']。

    为什么必须返回 []：空串会被 embedding 成一个「和谁都像」的向量，
    既浪费 API 调用又污染检索结果 —— 用户搜什么它都可能冒出来。
    """
    assert split_text(text, size=60, overlap=10) == []


def test_text_shorter_than_size_returns_single_chunk() -> None:
    assert split_text("short", size=60, overlap=10) == ["short"]


def test_text_exactly_size_returns_single_chunk() -> None:
    """恰好等于 size 时只切一块，不能多切出一个空块。"""
    text = "x" * 60

    chunks = split_text(text, size=60, overlap=10)

    assert chunks == [text]


def test_text_just_over_size_splits_into_two() -> None:
    chunks = split_text("x" * 61, size=60, overlap=10)

    assert [len(c) for c in chunks] == [60, 11]


def test_surrounding_whitespace_is_stripped() -> None:
    assert split_text("   abcdef   ", size=60, overlap=10) == ["abcdef"]


def test_single_character_text() -> None:
    assert split_text("x", size=60, overlap=10) == ["x"]


def test_last_chunk_may_be_shorter_than_size() -> None:
    """最后一块允许短于 size，但必须包含原文的结尾。"""
    text = "x" * 130

    chunks = split_text(text, size=60, overlap=10)

    assert len(chunks[-1]) < 60
    assert text.endswith(chunks[-1][-10:])


# ---------------------------------------------------------------------------
# 参数校验（含「错误消息必须指向正确的变量」）
# ---------------------------------------------------------------------------
def test_size_zero_raises() -> None:
    with pytest.raises(ValueError, match="size"):
        split_text("x" * 10, size=0, overlap=0)


def test_negative_size_raises() -> None:
    with pytest.raises(ValueError, match="size"):
        split_text("x" * 10, size=-1, overlap=0)


def test_negative_overlap_raises() -> None:
    with pytest.raises(ValueError, match="overlap"):
        split_text("x" * 10, size=60, overlap=-1)


@pytest.mark.parametrize("overlap", [60, 61, 1000])
def test_overlap_not_less_than_size_raises(overlap: int) -> None:
    """overlap >= size 必须报错 —— 否则 step <= 0 会死循环。"""
    with pytest.raises(ValueError, match="overlap"):
        split_text("x" * 10, size=60, overlap=overlap)


def test_error_message_names_the_wrong_variable() -> None:
    """错误消息必须指向**真正出问题**的那个变量。

    回归防护：曾经把消息改串了分支 ——
        `if overlap < 0: raise ValueError("size 必须为正数...")`
    于是 overlap=-1 时报「size 必须为正数」，而 size 明明是 60。
    排查的人会去查 size，方向完全被带偏。

    所以这里不只断言「抛了 ValueError」，还断言消息里**不含**另一个变量名。
    """
    with pytest.raises(ValueError) as exc_info:
        split_text("x" * 10, size=60, overlap=-1)

    message = str(exc_info.value)
    assert "overlap" in message
    assert "size" not in message, f"overlap 出错却提到了 size: {message!r}"


def test_size_error_message_does_not_mention_overlap() -> None:
    """size 出错时，消息里不能出现 overlap。

    ⚠️ 这条断言不能省。`size <= 0` 的校验在功能上被 `overlap >= size`
    兜住了（size=0/overlap=0 时 0 >= 0 也成立），所以删掉前者**仍然会抛错**，
    只是消息变成「overlap(0) 必须小于 size(0)」—— 而真正的问题是 size
    必须为正数。若只断言「抛了 ValueError 且消息含 size」，
    这个差异测不出来（overlap 那条消息里也含 "size" 三个字母）。
    """
    with pytest.raises(ValueError) as exc_info:
        split_text("x" * 10, size=0, overlap=0)

    message = str(exc_info.value)
    assert "size" in message
    assert "overlap" not in message, (
        f"size=0 出错却提到了 overlap，会把排查方向带偏: {message!r}"
    )


def test_negative_size_error_does_not_mention_overlap() -> None:
    with pytest.raises(ValueError) as exc_info:
        split_text("x" * 10, size=-1, overlap=0)

    message = str(exc_info.value)
    assert "size" in message
    assert "overlap" not in message, f"{message!r}"


def test_error_message_includes_actual_value() -> None:
    """消息里要带上实际值，否则日志里看不出错成了多少。"""
    with pytest.raises(ValueError, match="-1"):
        split_text("x" * 10, size=60, overlap=-1)


# ---------------------------------------------------------------------------
# build_chunks
# ---------------------------------------------------------------------------
def test_build_chunks_attaches_document_id_and_index() -> None:
    chunks = build_chunks(7, "x" * 130, size=60, overlap=10)

    assert isinstance(chunks, list)
    assert all(isinstance(c, Chunk) for c in chunks)
    assert {c.document_id for c in chunks} == {7}
    assert [c.index for c in chunks] == list(range(len(chunks)))


def test_build_chunks_text_matches_split_text() -> None:
    """build_chunks 的文本应与 split_text 完全一致（只是附加了元数据）。"""
    text = _marked_text(100)

    built = build_chunks(1, text, size=60, overlap=10)
    plain = split_text(text, size=60, overlap=10)

    assert [c.text for c in built] == plain


def test_build_chunks_uses_settings_defaults() -> None:
    """不传参数时取 settings 里的配置。

    这样 pipeline 调用时不用自己读配置，也不会出现
    「两处各写一个默认值、改了一处忘了另一处」。
    """
    text = "y" * (settings.CHUNK_SIZE * 3)

    chunks = build_chunks(1, text)

    assert len(chunks) > 1
    assert all(len(c.text) <= settings.CHUNK_SIZE for c in chunks)


def test_build_chunks_empty_text_returns_empty() -> None:
    assert build_chunks(1, "", size=60, overlap=10) == []


def test_chunk_is_immutable() -> None:
    """Chunk 是值对象，创建后不该被改动。

    可变的块对象在「切分 -> embedding -> 向量库」链路上传递时，
    很容易在某一环被意外修改，且不可哈希就无法当缓存键。
    """
    chunk = Chunk(document_id=1, index=0, text="abc")

    with pytest.raises(Exception):
        chunk.text = "changed"  # type: ignore[misc]
