"""Retriever 的测试。

全部打桩，不打真实 embedding API、不碰磁盘。

重点覆盖：
    1. 空 / 纯空白 query 必须被拒（实测 embedding 对空字符串**不报错**）
    2. top_k 生效，默认取 settings.RETRIEVAL_TOP_K
    3. payload 字段缺失时跳过 + 告警，不能让 None 漏到下游
    4. 分数正确透传（Step 3.1 的全部意义就是这把「尺子」）
    5. query 传给 embedding 前要去掉首尾空白
    6. 空知识库返回空列表，不是报错
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.rag.retriever import InvalidQueryError, RetrievedChunk, Retriever
from app.rag.vector_store import ScoredPayload


# ---------------------------------------------------------------------------
# 假实现
# ---------------------------------------------------------------------------
class FakeEmbedder:
    def __init__(self, vector: list[float] | None = None) -> None:
        self.vector = vector if vector is not None else [0.1] * 8
        self.queries: list[str] = []

    async def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return self.vector

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.vector for _ in texts]


class FakeStore:
    def __init__(self, hits: list[ScoredPayload] | None = None) -> None:
        self.hits = hits or []
        self.calls: list[tuple[list[float], int]] = []

    async def search(self, vector: list[float], limit: int) -> list[ScoredPayload]:
        self.calls.append((vector, limit))
        return self.hits[:limit]


def hit(
    score: float = 0.9,
    *,
    document_id: int | None = 1,
    chunk_index: int | None = 0,
    text: str | None = "请假需提前一天提交申请",
    filename: str | None = "制度.txt",
) -> ScoredPayload:
    payload: dict = {}
    if document_id is not None:
        payload["document_id"] = document_id
    if chunk_index is not None:
        payload["chunk_index"] = chunk_index
    if text is not None:
        payload["text"] = text
    if filename is not None:
        payload["filename"] = filename
    return ScoredPayload(score=score, payload=payload)


def make(hits: list[ScoredPayload] | None = None, embedder: FakeEmbedder | None = None):
    store = FakeStore(hits)
    emb = embedder or FakeEmbedder()
    return Retriever(store=store, embedder=emb), store, emb


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_returns_retrieved_chunks() -> None:
    retriever, _, _ = make([hit()])

    got = await retriever.retrieve("请假要提前几天")

    assert len(got) == 1
    assert isinstance(got[0], RetrievedChunk)
    assert got[0].document_id == 1
    assert got[0].chunk_index == 0
    assert got[0].text == "请假需提前一天提交申请"
    assert got[0].filename == "制度.txt"


async def test_score_is_passed_through() -> None:
    """分数必须原样透传 —— 这是 Step 3.1 那把「尺子」的核心。

    回归防护：vector_store.search() 曾经只返回 payload、把 score 丢掉，
    于是"检索质量"完全无法测量。没有分数就没法对比
    top_k / reranker / hybrid 的效果。
    """
    retriever, _, _ = make([hit(score=0.987654321)])

    got = await retriever.retrieve("x")

    assert got[0].score == 0.987654321


async def test_preserves_store_order() -> None:
    """必须保持向量库返回的顺序（按相关度降序），不得重排。"""
    retriever, _, _ = make([hit(0.9, chunk_index=0), hit(0.5, chunk_index=1),
                            hit(0.1, chunk_index=2)])

    got = await retriever.retrieve("x")

    assert [c.chunk_index for c in got] == [0, 1, 2]
    assert [c.score for c in got] == [0.9, 0.5, 0.1]


async def test_embeds_the_query() -> None:
    retriever, store, emb = make([hit()])

    await retriever.retrieve("请假要提前几天")

    assert emb.queries == ["请假要提前几天"]
    assert store.calls[0][0] == [0.1] * 8, "传给 store 的必须是 embedding 的结果"


async def test_query_is_stripped_before_embedding() -> None:
    """首尾空白要去掉后再向量化。

    带空白的 query 会得到略有偏差的向量，而且日志里的长度也不准。
    """
    retriever, _, emb = make([hit()])

    await retriever.retrieve("  请假流程  ")

    assert emb.queries == ["请假流程"]


# ---------------------------------------------------------------------------
# 空查询
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("query", ["", "   ", "\t", "\n", "  \t\n  "])
async def test_empty_query_is_rejected(query: str) -> None:
    """空 / 纯空白 query 必须抛 InvalidQueryError。

    回归防护：实测 embedding 接口对空字符串**不报错**，会返回一个
    1024 维的无意义向量。若不在这里拦住，空查询会检索出一堆随机内容，
    用户看到「有结果」但全是垃圾，且**没有任何报错** —— 最难排查的那类 bug。
    """
    retriever, store, emb = make([hit()])

    with pytest.raises(InvalidQueryError):
        await retriever.retrieve(query)

    assert emb.queries == [], "空查询不该浪费一次 embedding 调用"
    assert store.calls == [], "空查询不该碰向量库"


async def test_invalid_query_has_its_own_code() -> None:
    """空查询要有独立 code，不能和「没检索到」混为一谈。

    前者是调用方传错参数（400），后者是知识库里真没有（正常业务情况）。
    混在一起前端没法区分"你写错了"和"确实没资料"。
    """
    retriever, _, _ = make()

    with pytest.raises(InvalidQueryError) as exc:
        await retriever.retrieve("   ")

    assert exc.value.code == "INVALID_QUERY"


# ---------------------------------------------------------------------------
# top_k
# ---------------------------------------------------------------------------
async def test_top_k_is_forwarded() -> None:
    retriever, store, _ = make([hit()])

    await retriever.retrieve("x", top_k=7)

    assert store.calls[0][1] == 7


async def test_default_top_k_comes_from_settings() -> None:
    retriever, store, _ = make([hit()])

    await retriever.retrieve("x")

    assert store.calls[0][1] == settings.RETRIEVAL_TOP_K


async def test_top_k_zero_is_respected_not_treated_as_unset() -> None:
    """top_k=0 是显式传值，不能因为 `if not top_k` 被当成没传。

    （本用例同时钉住「用 is not None 判断而不是真值判断」这个写法。）
    """
    retriever, store, _ = make([hit()])

    await retriever.retrieve("x", top_k=0)

    assert store.calls[0][1] == 0


# ---------------------------------------------------------------------------
# 空知识库
# ---------------------------------------------------------------------------
async def test_empty_knowledge_base_returns_empty_list() -> None:
    """知识库为空时返回空列表，不是报错。

    「没检索到」是正常业务情况，不是故障 —— 上层（3.3）要据此回答
    「根据现有资料无法回答」。
    """
    retriever, _, _ = make([])

    assert await retriever.retrieve("随便问点什么") == []


# ---------------------------------------------------------------------------
# payload 字段缺失
# ---------------------------------------------------------------------------
async def test_skips_hit_without_text() -> None:
    """缺 text 的条目要跳过，但不能影响其他条目。

    没有正文的片段拼不进 prompt。payload 是向量库里的数据，
    key 可能缺失（老数据、手工写入）。
    """
    retriever, _, _ = make([hit(0.9, text=None), hit(0.8, chunk_index=1)])

    got = await retriever.retrieve("x")

    assert len(got) == 1
    assert got[0].chunk_index == 1


async def test_skips_hit_with_empty_text() -> None:
    retriever, _, _ = make([hit(text=""), hit(0.8, chunk_index=1)])

    assert len(await retriever.retrieve("x")) == 1


@pytest.mark.parametrize("field", ["document_id", "chunk_index"])
async def test_skips_hit_without_locator_field(field: str) -> None:
    """缺 document_id / chunk_index 也要跳过。

    这两个字段是 3.3 做引用来源用的 —— 缺了就没法告诉用户
    「这段话出自哪份文件的第几段」。
    更要紧的是：字段声明是 int，若漏成 None，会在很远的地方
    （SearchHit 校验时）才炸，极难排查。
    """
    retriever, _, _ = make([hit(**{field: None}), hit(0.8, chunk_index=1)])

    got = await retriever.retrieve("x")

    assert len(got) == 1
    assert got[0].chunk_index == 1


async def test_missing_filename_falls_back_to_empty_string() -> None:
    """filename 缺失退化成空串，不跳过。

    正文和定位字段都在，只是没文件名 —— 引用时少个出处名，
    但内容本身仍然有用，不该整条丢掉。
    """
    retriever, _, _ = make([hit(filename=None)])

    got = await retriever.retrieve("x")

    assert len(got) == 1
    assert got[0].filename == ""


async def test_all_hits_incomplete_returns_empty() -> None:
    retriever, _, _ = make([hit(text=None), hit(text="")])

    assert await retriever.retrieve("x") == []


# ---------------------------------------------------------------------------
# 契约
# ---------------------------------------------------------------------------
def test_retriever_uses_protocol_shape() -> None:
    """Retriever 依赖的是 VectorStore / EmbeddingProvider 两个 Protocol，
    实现类必须满足（否则 3.6 换成 hybrid store 时会静默不匹配）。
    """
    from app.rag.embedder import EmbeddingProvider
    from app.rag.vector_store import QdrantVectorStore, VectorStore

    assert {"search"} <= {n for n in dir(VectorStore) if not n.startswith("_")}
    assert {"search", "upsert", "delete_by_document"} <= {
        n for n in dir(QdrantVectorStore) if not n.startswith("_")
    }
    assert {"embed_query", "embed_documents"} <= {
        n for n in dir(EmbeddingProvider) if not n.startswith("_")
    }
