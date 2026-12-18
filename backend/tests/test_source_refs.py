"""引用来源（source_refs / dedupe_source_refs / merge_source_refs）的测试。

这三个函数决定的形状是**前后端契约的一部分**：
    Message.sources（落库）→ ConversationDetail → 前端引用渲染
形状或合并规则错了，表现是"引用时对时错"或"引用缺了几条"，
而且**不会报错** —— 所以每一步都要单独锁住。
"""

from __future__ import annotations

from app.rag.retriever import (
    RetrievedChunk,
    dedupe_source_refs,
    merge_source_refs,
    source_refs,
)


def _chunk(document_id: int = 1, chunk_index: int = 0, score: float = 0.9) -> RetrievedChunk:
    return RetrievedChunk(
        document_id=document_id,
        chunk_index=chunk_index,
        text=f"正文 {document_id}-{chunk_index}",
        filename="制度.md",
        score=score,
        vector_score=score - 0.1,
    )


def _ref(document_id: int = 1, chunk_index: int = 0, score: float = 0.9) -> dict:
    return {
        "document_id": document_id,
        "chunk_index": chunk_index,
        "filename": "制度.md",
        "score": score,
        "text": f"正文 {document_id}-{chunk_index}",
    }


# ---------------------------------------------------------------------------
# source_refs
# ---------------------------------------------------------------------------
def test_source_refs_has_exactly_the_contract_fields() -> None:
    """字段集合必须精确 —— 多一个少一个都算破坏契约。"""
    refs = source_refs([_chunk()])

    assert set(refs[0]) == {
        "document_id",
        "chunk_index",
        "filename",
        "score",
        "text",
    }


def test_source_refs_excludes_vector_score() -> None:
    """vector_score 是排查用的中间值，**不该**进契约。

    它只用于对比"粗排 vs 精排把谁提上来了"，前端不需要，
    而且将来检索策略变化时它可能消失 —— 进了契约就得一直兼容。
    """
    refs = source_refs([_chunk()])

    assert "vector_score" not in refs[0]


def test_source_refs_preserves_order_and_count() -> None:
    refs = source_refs([_chunk(1, 0), _chunk(2, 5), _chunk(3, 1)])

    assert [r["document_id"] for r in refs] == [1, 2, 3]
    assert [r["chunk_index"] for r in refs] == [0, 5, 1]


def test_source_refs_of_empty_list() -> None:
    assert source_refs([]) == []


def test_source_refs_keeps_full_text_even_if_long() -> None:
    """引用快照存**完整**原文，不做任何截断。

    截断的话，"当时的依据是什么"就查不全了 —— 而那正是排查答案错误
    唯一能复现现场的东西。
    """
    long_text = "原文" * 5000
    chunk = RetrievedChunk(
        document_id=1, chunk_index=0, text=long_text, filename="f.md", score=0.9
    )

    refs = source_refs([chunk])

    assert refs[0]["text"] == long_text


# ---------------------------------------------------------------------------
# dedupe_source_refs
# ---------------------------------------------------------------------------
def test_dedupe_keeps_max_score() -> None:
    """同一 chunk 出现多次时保留**较高**分。"""
    refs = dedupe_source_refs([_ref(1, 0, 0.5), _ref(1, 0, 0.8), _ref(1, 0, 0.6)])

    assert len(refs) == 1
    assert refs[0]["score"] == 0.8


def test_dedupe_preserves_first_seen_order() -> None:
    """顺序必须是首次出现的顺序 —— prompt 的 [1][2] 编号依赖它。

    按分数重排的话，编号和模型看到的顺序会不一致，引用就错位了。
    """
    refs = dedupe_source_refs([_ref(3, 0, 0.1), _ref(1, 0, 0.99), _ref(3, 0, 0.2)])

    assert [r["document_id"] for r in refs] == [3, 1], "按首次出现顺序，不按分数"


def test_dedupe_does_not_merge_different_chunks() -> None:
    refs = dedupe_source_refs([_ref(1, 0), _ref(1, 1), _ref(1, 2)])

    assert len(refs) == 3


def test_dedupe_does_not_merge_same_index_in_different_documents() -> None:
    """不同文档的 chunk_index 相同**不能**被合并。

    这是去重键必须用 (document_id, chunk_index) 而不是只用 chunk_index
    的原因 —— 只用 index 会把不同文档的同序号片段吞掉，
    表现为"引用少了几条"且不报错。
    """
    refs = dedupe_source_refs([_ref(1, 0), _ref(2, 0)])

    assert len(refs) == 2


def test_dedupe_handles_missing_score() -> None:
    """score 为 None 时不能抛异常（按 0 处理）。"""
    refs = dedupe_source_refs(
        [{"document_id": 1, "chunk_index": 0, "score": None}, _ref(1, 0, 0.4)]
    )

    assert len(refs) == 1
    assert refs[0]["score"] == 0.4


def test_dedupe_of_empty_list() -> None:
    assert dedupe_source_refs([]) == []


def test_dedupe_collapses_refs_missing_coordinates() -> None:
    """⚠️ 已知限制：缺 document_id / chunk_index 的引用会被键 (None, None) 归并成一条。

    这是**记录当前行为，不是认可它**：
        正常路径不会产生这种数据（`source_refs` 的入参 RetrievedChunk 里
        两个字段都是必填，且 Retriever 会跳过 payload 不完整的命中）。
        但将来若有别处直接构造引用，要记得这个坑。
    只丢掉"多出来的重复项"而不是整条丢弃 —— 宁可少一条也不要凭空吞掉引用。
    """
    refs = dedupe_source_refs([{"score": 0.1}, {"score": 0.2}])

    assert len(refs) == 1


# ---------------------------------------------------------------------------
# merge_source_refs
# ---------------------------------------------------------------------------
def test_merge_flattens_and_dedupes() -> None:
    """多次检索合并：先拼平，再去重。"""
    merged = merge_source_refs(
        [[_ref(1, 0, 0.5), _ref(2, 0, 0.7)], [_ref(1, 0, 0.95)]]
    )

    assert len(merged) == 2
    assert merged[0]["document_id"] == 1
    assert merged[0]["score"] == 0.95
    assert merged[1]["document_id"] == 2


def test_merge_of_multiple_empty_lists() -> None:
    assert merge_source_refs([[], [], []]) == []


def test_merge_of_no_lists() -> None:
    assert merge_source_refs([]) == []
