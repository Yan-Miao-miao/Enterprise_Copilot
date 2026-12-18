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
from app.core.exceptions import RerankError
from app.rag.reranker import RerankResult
from app.rag.retriever import InvalidQueryError, RetrievedChunk, Retriever
from app.rag.vector_store import ScoredPayload

# ⚠️ 故意用一个**不是 1** 的项目 id。
#    用 1 的话，「把 project_id 写死成 1」这种变异也能通过 ——
#    测试看起来在验证隔离，实际什么也没验证（项目在 Sprint 4 踩过
#    完全一样的坑：调用者恰好是 id=1）。
PROJECT_ID = 42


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
        self.calls: list[dict] = []

    async def search(
        self, vector: list[float], limit: int, *, project_id: int, sparse_vector=None
    ) -> list[ScoredPayload]:
        # 记下 sparse_vector 是不是传了 —— 混合检索的开关靠它；
        # 记下 project_id 是为了能断言「隔离条件真的传到了存储层」。
        self.calls.append({"vector": vector, "limit": limit,
                           "project_id": project_id,
                           "sparse_vector": sparse_vector})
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


class FakeReranker:
    """记录被传入的候选项，返回预置的重排结果。"""

    def __init__(self, results: list[RerankResult] | None = None) -> None:
        self.results = results
        self.calls: list[tuple[str, list[str], int | None]] = []

    async def rerank(self, query, documents, *, top_n=None):
        self.calls.append((query, list(documents), top_n))
        if self.results is not None:
            return self.results
        # 默认行为：把最后一个候选排到第一（制造一个明显的顺序变化）
        return [RerankResult(index=i, score=1.0 - i * 0.1)
                for i in range(len(documents) - 1, -1, -1)]


def make(
    hits: list[ScoredPayload] | None = None,
    embedder: FakeEmbedder | None = None,
    reranker=None,
):
    store = FakeStore(hits)
    emb = embedder or FakeEmbedder()
    return Retriever(store=store, embedder=emb, reranker=reranker), store, emb


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_returns_retrieved_chunks() -> None:
    retriever, _, _ = make([hit()])

    got = await retriever.retrieve("请假要提前几天", project_id=PROJECT_ID)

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

    got = await retriever.retrieve("x", project_id=PROJECT_ID)

    assert got[0].score == 0.987654321


async def test_preserves_store_order() -> None:
    """必须保持向量库返回的顺序（按相关度降序），不得重排。"""
    retriever, _, _ = make([hit(0.9, chunk_index=0), hit(0.5, chunk_index=1),
                            hit(0.1, chunk_index=2)])

    got = await retriever.retrieve("x", project_id=PROJECT_ID)

    assert [c.chunk_index for c in got] == [0, 1, 2]
    assert [c.score for c in got] == [0.9, 0.5, 0.1]


async def test_embeds_the_query() -> None:
    retriever, store, emb = make([hit()])

    await retriever.retrieve("请假要提前几天", project_id=PROJECT_ID)

    assert emb.queries == ["请假要提前几天"]
    assert store.calls[0]["vector"] == [0.1] * 8, "传给 store 的必须是 embedding 的结果"


async def test_query_is_stripped_before_embedding() -> None:
    """首尾空白要去掉后再向量化。

    带空白的 query 会得到略有偏差的向量，而且日志里的长度也不准。
    """
    retriever, _, emb = make([hit()])

    await retriever.retrieve("  请假流程  ", project_id=PROJECT_ID)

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
        await retriever.retrieve(query, project_id=PROJECT_ID)

    assert emb.queries == [], "空查询不该浪费一次 embedding 调用"
    assert store.calls == [], "空查询不该碰向量库"


async def test_invalid_query_has_its_own_code() -> None:
    """空查询要有独立 code，不能和「没检索到」混为一谈。

    前者是调用方传错参数（400），后者是知识库里真没有（正常业务情况）。
    混在一起前端没法区分"你写错了"和"确实没资料"。
    """
    retriever, _, _ = make()

    with pytest.raises(InvalidQueryError) as exc:
        await retriever.retrieve("   ", project_id=PROJECT_ID)

    assert exc.value.code == "INVALID_QUERY"


# ---------------------------------------------------------------------------
# top_k
# ---------------------------------------------------------------------------
async def test_top_k_is_forwarded() -> None:
    retriever, store, _ = make([hit()])

    await retriever.retrieve("x", top_k=7, project_id=PROJECT_ID)

    assert store.calls[0]["limit"] == 7


async def test_default_top_k_comes_from_settings() -> None:
    retriever, store, _ = make([hit()])

    await retriever.retrieve("x", project_id=PROJECT_ID)

    assert store.calls[0]["limit"] == settings.RETRIEVAL_TOP_K


async def test_top_k_zero_is_respected_not_treated_as_unset() -> None:
    """top_k=0 是显式传值，不能因为 `if not top_k` 被当成没传。

    （本用例同时钉住「用 is not None 判断而不是真值判断」这个写法。）
    """
    retriever, store, _ = make([hit()])

    await retriever.retrieve("x", top_k=0, project_id=PROJECT_ID)

    assert store.calls[0]["limit"] == 0


# ---------------------------------------------------------------------------
# 空知识库
# ---------------------------------------------------------------------------
async def test_empty_knowledge_base_returns_empty_list() -> None:
    """知识库为空时返回空列表，不是报错。

    「没检索到」是正常业务情况，不是故障 —— 上层（3.3）要据此回答
    「根据现有资料无法回答」。
    """
    retriever, _, _ = make([])

    assert await retriever.retrieve("随便问点什么", project_id=PROJECT_ID) == []


# ---------------------------------------------------------------------------
# payload 字段缺失
# ---------------------------------------------------------------------------
async def test_skips_hit_without_text() -> None:
    """缺 text 的条目要跳过，但不能影响其他条目。

    没有正文的片段拼不进 prompt。payload 是向量库里的数据，
    key 可能缺失（老数据、手工写入）。
    """
    retriever, _, _ = make([hit(0.9, text=None), hit(0.8, chunk_index=1)])

    got = await retriever.retrieve("x", project_id=PROJECT_ID)

    assert len(got) == 1
    assert got[0].chunk_index == 1


async def test_skips_hit_with_empty_text() -> None:
    retriever, _, _ = make([hit(text=""), hit(0.8, chunk_index=1)])

    assert len(await retriever.retrieve("x", project_id=PROJECT_ID)) == 1


@pytest.mark.parametrize("field", ["document_id", "chunk_index"])
async def test_skips_hit_without_locator_field(field: str) -> None:
    """缺 document_id / chunk_index 也要跳过。

    这两个字段是 3.3 做引用来源用的 —— 缺了就没法告诉用户
    「这段话出自哪份文件的第几段」。
    更要紧的是：字段声明是 int，若漏成 None，会在很远的地方
    （SearchHit 校验时）才炸，极难排查。
    """
    retriever, _, _ = make([hit(**{field: None}), hit(0.8, chunk_index=1)])

    got = await retriever.retrieve("x", project_id=PROJECT_ID)

    assert len(got) == 1
    assert got[0].chunk_index == 1


async def test_missing_filename_falls_back_to_empty_string() -> None:
    """filename 缺失退化成空串，不跳过。

    正文和定位字段都在，只是没文件名 —— 引用时少个出处名，
    但内容本身仍然有用，不该整条丢掉。
    """
    retriever, _, _ = make([hit(filename=None)])

    got = await retriever.retrieve("x", project_id=PROJECT_ID)

    assert len(got) == 1
    assert got[0].filename == ""


async def test_all_hits_incomplete_returns_empty() -> None:
    retriever, _, _ = make([hit(text=None), hit(text="")])

    assert await retriever.retrieve("x", project_id=PROJECT_ID) == []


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


# ---------------------------------------------------------------------------
# 重排集成
# ---------------------------------------------------------------------------
def _three_hits() -> list[ScoredPayload]:
    return [
        hit(0.90, chunk_index=0, text="候选A"),
        hit(0.80, chunk_index=1, text="候选B"),
        hit(0.70, chunk_index=2, text="候选C"),
    ]


async def test_rerank_replaces_score() -> None:
    """重排生效后，score 应该变成 rerank 分数。

    这是重排的全部意义：向量分数区分度太差（实测无关内容也有 0.35），
    换成 rerank 分数才有可用的判断依据。
    """
    rr = FakeReranker([RerankResult(index=2, score=0.99)])
    retriever, _, _ = make(_three_hits(), reranker=rr)

    got = await retriever.retrieve("q", project_id=PROJECT_ID)

    assert got[0].chunk_index == 2
    assert got[0].score == 0.99


async def test_rerank_preserves_vector_score() -> None:
    """必须保留粗排的向量分数。

    两个分数并排才能看出"重排把谁提上来了" —— 这是判断重排有没有用的
    唯一依据。只留一个分数的话，重排就成了黑盒。
    """
    rr = FakeReranker([RerankResult(index=2, score=0.99)])
    retriever, _, _ = make(_three_hits(), reranker=rr)

    got = await retriever.retrieve("q", project_id=PROJECT_ID)

    assert got[0].score == 0.99          # rerank 分数
    assert got[0].vector_score == 0.70   # 粗排时它排第三


async def test_rerank_reorders_by_rerank_score() -> None:
    rr = FakeReranker([
        RerankResult(index=2, score=0.9),
        RerankResult(index=0, score=0.5),
    ])
    retriever, _, _ = make(_three_hits(), reranker=rr)

    got = await retriever.retrieve("q", project_id=PROJECT_ID)

    assert [c.chunk_index for c in got] == [2, 0]


async def test_rerank_receives_candidate_texts() -> None:
    rr = FakeReranker()
    retriever, _, _ = make(_three_hits(), reranker=rr)

    await retriever.retrieve("问题", top_k=3, project_id=PROJECT_ID)

    query, documents, top_n = rr.calls[0]
    assert query == "问题"
    assert documents == ["候选A", "候选B", "候选C"]
    assert top_n == settings.RERANK_TOP_N


async def test_rerank_top_n_forwarded() -> None:
    rr = FakeReranker()
    retriever, _, _ = make(_three_hits(), reranker=rr)

    await retriever.retrieve("q", top_n=2, project_id=PROJECT_ID)

    assert rr.calls[0][2] == 2


async def test_rerank_disabled_skips_reranker() -> None:
    """rerank=False 时完全不碰 reranker —— 这是对比实验的开关。"""
    rr = FakeReranker()
    retriever, _, _ = make(_three_hits(), reranker=rr)

    got = await retriever.retrieve("q", rerank=False, project_id=PROJECT_ID)

    assert rr.calls == []
    assert [c.score for c in got] == [0.90, 0.80, 0.70]
    assert all(c.vector_score == c.score for c in got)


async def test_no_reranker_configured_falls_back_to_vector() -> None:
    """没注入 reranker 时退化成纯向量检索，不报错。"""
    retriever, _, _ = make(_three_hits(), reranker=None)

    got = await retriever.retrieve("q", project_id=PROJECT_ID)

    assert len(got) == 3
    assert got[0].score == 0.90


async def test_empty_candidates_skips_reranker() -> None:
    """候选为空时不能调 reranker。

    回归防护：实测空 documents 调 rerank 接口会返回
        HTTP 400 {"code":20015,"message":"List should have at least 1 item..."}
    知识库为空是极常见的场景（新部署、刚清空）。
    """
    rr = FakeReranker()
    retriever, _, _ = make([], reranker=rr)

    got = await retriever.retrieve("q", project_id=PROJECT_ID)

    assert got == []
    assert rr.calls == [], "空候选不该发 rerank 请求（会 400）"


async def test_reranker_returning_empty_falls_back_to_candidates() -> None:
    """上游返回 200 但结果为空时，退回粗排结果并告警，而不是返回空。

    这个分支不该发生（接口有结果就一定返回），但真发生时
    "静默返回空列表"会让用户以为知识库里没东西 —— 比退回粗排更糟。
    """
    rr = FakeReranker([])
    retriever, _, _ = make(_three_hits(), reranker=rr)

    got = await retriever.retrieve("q", project_id=PROJECT_ID)

    assert len(got) == len(_three_hits()), "应退回全部候选（不足 top_n 时不截断）"
    assert got[0].score == 0.90, "应退回向量分数而非 rerank 分数"


async def test_reranker_error_propagates() -> None:
    """重排失败必须向上抛，不能静默降级。

    理由：3.3 要靠 rerank 分数判断"有没有相关资料"。悄悄退回向量分数
    会让那个判断失灵，而且用户完全看不出来 —— 比直接报错危险得多。
    """

    class Boom:
        async def rerank(self, query, documents, *, top_n=None):
            raise RerankError("上游挂了")

    retriever, _, _ = make(_three_hits(), reranker=Boom())

    with pytest.raises(RerankError):
        await retriever.retrieve("q", project_id=PROJECT_ID)


async def test_vector_score_equals_score_without_rerank() -> None:
    """没重排时两个分数相等 —— 让调用方能一致地读 vector_score。"""
    rr = FakeReranker()
    retriever, _, _ = make(_three_hits(), reranker=rr)

    got = await retriever.retrieve("q", rerank=False, project_id=PROJECT_ID)

    assert all(c.vector_score == c.score for c in got)


# ---------------------------------------------------------------------------
# 混合检索开关
# ---------------------------------------------------------------------------
class FakeSparseEncoder:
    def __init__(self) -> None:
        self.encoded: list[str] = []

    def encode(self, text: str):
        from qdrant_client import models as qm

        self.encoded.append(text)
        return qm.SparseVector(indices=[1, 2], values=[1.0, 1.0])

    def encode_many(self, texts):
        return [self.encode(t) for t in texts]


def make_with_sparse(hits=None, reranker=None, sparse_encoder=None):
    store = FakeStore(hits)
    emb = FakeEmbedder()
    return (
        Retriever(store=store, embedder=emb, reranker=reranker,
                  sparse_encoder=sparse_encoder),
        store, emb,
    )


async def test_hybrid_passes_sparse_vector_to_store() -> None:
    """开启混合检索时，稀疏向量要传给向量库。"""
    enc = FakeSparseEncoder()
    retriever, store, _ = make_with_sparse(_three_hits(), sparse_encoder=enc)

    await retriever.retrieve("年假有几天", hybrid=True, project_id=PROJECT_ID)

    assert store.calls[0]["sparse_vector"] is not None
    assert enc.encoded == ["年假有几天"]


async def test_hybrid_disabled_passes_none() -> None:
    """hybrid=False 时不传稀疏向量 —— 这是对比实验的开关。

    同一个查询跑两次（开/关），就能看出 Hybrid Search 到底有没有用。
    """
    enc = FakeSparseEncoder()
    retriever, store, _ = make_with_sparse(_three_hits(), sparse_encoder=enc)

    await retriever.retrieve("年假有几天", hybrid=False, project_id=PROJECT_ID)

    assert store.calls[0]["sparse_vector"] is None
    assert enc.encoded == [], "关了就不该浪费一次编码"


async def test_no_sparse_encoder_falls_back_to_dense() -> None:
    """没注入稀疏编码器时退化成纯向量检索，不报错。

    这让测试和对比实验不必依赖 jieba。
    """
    retriever, store, _ = make_with_sparse(_three_hits(), sparse_encoder=None)

    got = await retriever.retrieve("q", hybrid=True, project_id=PROJECT_ID)

    assert store.calls[0]["sparse_vector"] is None
    assert len(got) == 3


async def test_sparse_encoder_uses_normalized_query() -> None:
    """稀疏编码用的是 strip 之后的查询，和稠密那边保持一致。

    两边用了不同的文本，融合出来的结果就不可解释了。
    """
    enc = FakeSparseEncoder()
    retriever, _, _ = make_with_sparse(_three_hits(), sparse_encoder=enc)

    await retriever.retrieve("  年假有几天  ", project_id=PROJECT_ID)

    assert enc.encoded == ["年假有几天"]


async def test_sparse_encoder_not_called_for_empty_query() -> None:
    """空查询在编码之前就被拦下 —— 不该走到任何编码器。"""
    enc = FakeSparseEncoder()
    retriever, _, _ = make_with_sparse(_three_hits(), sparse_encoder=enc)

    with pytest.raises(InvalidQueryError):
        await retriever.retrieve("   ", project_id=PROJECT_ID)

    assert enc.encoded == []
