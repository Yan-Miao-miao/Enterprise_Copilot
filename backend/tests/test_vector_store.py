"""QdrantVectorStore 的测试。

全部用 `:memory:` 打桩，不碰真实磁盘。两个理由：
    1. 本地嵌入式模式**同一路径只能被一个 client 打开**，实测会抛
       RuntimeError: Storage folder ... is already accessed by another instance
       用真实路径的话，测试之间、以及与运行中的应用之间都会撞锁
    2. 测试不该留下磁盘残留

重点覆盖：
    1. collection 名字带模型标识（换模型时不会污染旧向量）
    2. ensure_collection 幂等（create_collection 本身不幂等，会抛 already exists）
    3. uuid5 确定性 id -> 重复处理同一文档是**覆盖**而非累加
    4. payload 四字段完整
    5. 按 document_id 删除只动目标文档
    6. collection 不存在时 delete/search 都安全
"""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

import pytest
from qdrant_client import AsyncQdrantClient

import app.rag.vector_store as vs_module
from app.core.config import settings
from app.core.exceptions import VectorStoreError
from app.rag.chunker import Chunk, build_chunks
from app.rag.vector_store import (
    PROJECT_FIELD,
    QdrantVectorStore,
    ScoredPayload,
    VectorStore,
    close_vector_store,
    get_vector_store,
)


# 测试里用的项目 id。⚠️ 故意不是 1 —— 见 test_retriever.py 里的同一条说明。
PROJECT_ID = 42
# 第二个项目：用来验证「跨项目搜不到」，这是本文件最重要的新断言。
OTHER_PROJECT_ID = 77


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> QdrantVectorStore:
    """构造一个指向 :memory: 的 store。

    做法是替换模块里的 AsyncQdrantClient —— 因为 __init__ 里就打开 client，
    直接构造会去锁真实的 backend/data/qdrant 目录。

    这样也顺便验证了「本地/远程分支都走 AsyncQdrantClient」这个约定。
    """
    client = AsyncQdrantClient(":memory:")
    monkeypatch.setattr(vs_module, "AsyncQdrantClient", lambda **kwargs: client)
    return QdrantVectorStore()


def _vecs(store: QdrantVectorStore, n: int, value: float = 0.1) -> list[list[float]]:
    return [[value] * store.dimension for _ in range(n)]


async def _seed(store: QdrantVectorStore, document_id: int, text: str = "x" * 1300,
                filename: str = "a.pdf", value: float = 0.1) -> list[Chunk]:
    chunks = build_chunks(document_id, text, size=500, overlap=50)
    await store.upsert(chunks, _vecs(store, len(chunks), value),
                      project_id=PROJECT_ID, filename=filename)
    return chunks


async def _count(store: QdrantVectorStore) -> int:
    return (await store._client.count(store.collection_name)).count


# ---------------------------------------------------------------------------
# collection 命名
# ---------------------------------------------------------------------------
def test_collection_name_includes_model_slug(store: QdrantVectorStore) -> None:
    """collection 名字必须带 embedding 模型标识。

    为什么：换 embedding 模型 = 维度变了 = 旧向量全部作废。
    若新旧混在同一个 collection 里，检索结果会完全错乱且**不报错**，
    只表现为「效果变差」。名字带模型后，换模型自然写到新 collection。
    """
    assert store.collection_name.startswith(settings.QDRANT_COLLECTION)
    assert settings.EMBEDDING_MODEL.split("/")[-1].split(".")[0] in store.collection_name
    assert "/" not in store.collection_name, "collection 名不应含斜杠"


def test_collection_name_changes_with_model(
    monkeypatch: pytest.MonkeyPatch, store: QdrantVectorStore
) -> None:
    before = store.collection_name
    monkeypatch.setattr(settings, "EMBEDDING_MODEL", "BAAI/bge-large-zh-v1.5")
    assert store.collection_name != before


# ---------------------------------------------------------------------------
# ensure_collection
# ---------------------------------------------------------------------------
async def test_ensure_collection_creates(store: QdrantVectorStore) -> None:
    assert await store._client.collection_exists(store.collection_name) is False

    await store.ensure_collection()

    assert await store._client.collection_exists(store.collection_name) is True


async def test_ensure_collection_is_idempotent(store: QdrantVectorStore) -> None:
    """连续调用两次必须都不报错。

    回归防护：Qdrant 的 create_collection **不幂等**，实测第二次调用会抛
        ValueError: Collection xxx already exists
    所以必须先 collection_exists() 判断。
    """
    await store.ensure_collection()
    await store.ensure_collection()
    await store.ensure_collection()


async def test_ensure_collection_uses_configured_dimension(store: QdrantVectorStore) -> None:
    await store.ensure_collection()

    info = await store._client.get_collection(store.collection_name)

    # ⚠️ 现在是**命名向量**（dense / sparse 并存），所以 vectors 是个
    #    dict 而不是单个 VectorParams —— 混合检索要求两者共存。
    vectors = info.config.params.vectors
    assert isinstance(vectors, dict), "应该是命名向量（dense + sparse）"
    assert vectors["dense"].size == settings.EMBEDDING_DIMENSION


async def test_ensure_collection_creates_sparse_field(store: QdrantVectorStore) -> None:
    """collection 必须有稀疏向量字段 —— 混合检索的前提。

    回归防护：老的 collection 只有稠密向量。实测 Qdrant **不支持**给已有的、
    只有稠密的 collection 补稀疏字段
    （ValueError: Vector sparse does not exist in the collection），
    所以 ensure_collection 必须能识别旧结构并重建。
    """
    await store.ensure_collection()

    info = await store._client.get_collection(store.collection_name)

    sparse = info.config.params.sparse_vectors
    assert sparse and "sparse" in sparse


async def test_ensure_collection_failure_wraps_as_vector_store_error(
    store: QdrantVectorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建表失败要包成 VectorStoreError，并保留原始异常。"""

    async def boom(*args, **kwargs):
        raise ConnectionError("qdrant down")

    monkeypatch.setattr(store._client, "collection_exists", boom)

    with pytest.raises(VectorStoreError) as exc_info:
        await store.ensure_collection()

    assert isinstance(exc_info.value.__cause__, ConnectionError), "原始异常被丢掉了"


async def test_ensured_flag_avoids_repeat_lookups(
    store: QdrantVectorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二次调用应命中 _ensured 缓存，不再查询。"""
    await store.ensure_collection()
    calls = {"n": 0}
    original = store._client.collection_exists

    async def counting(name: str):
        calls["n"] += 1
        return await original(name)

    monkeypatch.setattr(store._client, "collection_exists", counting)
    await store.ensure_collection()

    assert calls["n"] == 0, "缓存没生效，每次都在查 collection_exists"


# ---------------------------------------------------------------------------
# upsert
# ---------------------------------------------------------------------------
async def test_upsert_writes_points(store: QdrantVectorStore) -> None:
    chunks = await _seed(store, 1)

    assert await _count(store) == len(chunks)


async def test_upsert_is_idempotent_by_chunk(store: QdrantVectorStore) -> None:
    """重复写入同一批 chunk 必须**覆盖**而不是累加。

    这是 uuid5 确定性 id 的核心价值：文档重新处理时不会残留旧向量，
    也不会产生重复点。若 id 用 uuid4，重跑一次 count 就翻倍。
    """
    chunks = await _seed(store, 1)
    first = await _count(store)

    await store.upsert(chunks, _vecs(store, len(chunks), 0.9), project_id=PROJECT_ID, filename="a.pdf")

    assert await _count(store) == first, "重复 upsert 产生了额外点位"


async def test_upsert_updates_payload_on_overwrite(store: QdrantVectorStore) -> None:
    """覆盖时应更新 payload（例如文件名改了）。"""
    chunks = await _seed(store, 1, filename="旧名.pdf")

    await store.upsert(chunks, _vecs(store, len(chunks)), project_id=PROJECT_ID, filename="新名.pdf")

    hits = await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=1)
    assert hits[0].payload["filename"] == "新名.pdf"


async def test_upsert_payload_has_all_fields(store: QdrantVectorStore) -> None:
    """payload 必须含 document_id / chunk_index / text / filename。

    text 存在 payload 里是为了检索命中后直接返回，不用回查数据库。
    """
    chunks = await _seed(store, 7, text="z" * 700, filename="手册.pdf")

    hits = await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=len(chunks))

    assert hits
    for hit in hits:
        assert set(hit.payload) >= {
            "document_id", "chunk_index", "text", "filename", PROJECT_FIELD,
        }
        assert hit.payload["document_id"] == 7
        assert hit.payload["filename"] == "手册.pdf"
        # 项目归属必须真的写进去 —— 漏了的话这条向量永远检索不到
        assert hit.payload[PROJECT_FIELD] == PROJECT_ID
    assert {h.payload["chunk_index"] for h in hits} == {c.index for c in chunks}


async def test_upsert_with_empty_list_is_noop(store: QdrantVectorStore) -> None:
    await store.upsert([], [], project_id=PROJECT_ID, filename="a.pdf")

    assert await store._client.collection_exists(store.collection_name) is False


async def test_upsert_length_mismatch_raises(store: QdrantVectorStore) -> None:
    chunks = build_chunks(1, "x" * 1300, size=500, overlap=50)

    with pytest.raises(ValueError, match="不匹配"):
        await store.upsert(chunks, _vecs(store, 1), project_id=PROJECT_ID, filename="a.pdf")


async def test_upsert_filename_is_keyword_only(store: QdrantVectorStore) -> None:
    """filename 必须是仅关键字参数，避免位置传参传错。

    （如果它变成第二个位置参数，很容易把 filename 当成 vectors 传进来。）
    """
    chunks = [Chunk(document_id=1, index=0, text="a")]

    with pytest.raises(TypeError):
        await store.upsert(chunks, _vecs(store, 1), "a.pdf")  # type: ignore[misc]


async def test_upsert_point_id_is_deterministic_uuid(store: QdrantVectorStore) -> None:
    """point id 必须是 uuid5 算出的合法 UUID。

    回归防护：曾经想用 f"{document_id}_{chunk_index}"，但 Qdrant
    本地模式**只接受合法 UUID 或整数**，实测会抛
        ValueError: Point id 1_0 is not a valid UUID
    """
    chunk = Chunk(document_id=3, index=5, text="hello")
    await store.upsert([chunk], _vecs(store, 1), project_id=PROJECT_ID, filename="a.pdf")

    expected = str(uuid5(NAMESPACE_URL, "doc:3:chunk:5"))
    found = await store._client.retrieve(store.collection_name, ids=[expected])

    assert len(found) == 1, "用预期 uuid5 取不到点，说明 id 算法变了"


# ---------------------------------------------------------------------------
# delete_by_document
# ---------------------------------------------------------------------------
async def test_delete_removes_only_target_document(store: QdrantVectorStore) -> None:
    await _seed(store, 1)
    other = await _seed(store, 2, text="y" * 700, value=0.3)
    total = await _count(store)

    await store.delete_by_document(1)

    assert await _count(store) == len(other)


async def test_delete_leaves_other_documents_intact(store: QdrantVectorStore) -> None:
    await _seed(store, 1)
    await _seed(store, 2, text="y" * 700, value=0.3)

    await store.delete_by_document(1)

    hits = await store.search(_vecs(store, 1, 0.3)[0], project_id=PROJECT_ID, limit=10)
    assert hits
    assert {h.payload["document_id"] for h in hits} == {2}


async def test_delete_on_missing_collection_is_safe(store: QdrantVectorStore) -> None:
    """collection 不存在时删除不应报错。

    回归防护：原先用 `if self.collection_name is None` 判断，而该属性是
    f-string、永远返回 str —— 判断永不成立，于是真的去删一个不存在的
    collection，实测抛 ValueError: Collection xxx not found。

    这个场景很真实：文档上传后立刻解析失败，从未写进向量库，此时用户删它。
    """
    await store.delete_by_document(999)


async def test_delete_missing_document_is_safe(store: QdrantVectorStore) -> None:
    """删一个不存在的 document_id 不应报错，也不应影响其他数据。"""
    kept = await _seed(store, 1)

    await store.delete_by_document(999)

    assert await _count(store) == len(kept)


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------
async def test_search_on_missing_collection_returns_empty(store: QdrantVectorStore) -> None:
    assert await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=5) == []


async def test_search_returns_payloads(store: QdrantVectorStore) -> None:
    await _seed(store, 1, filename="a.pdf")

    hits = await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=3)

    assert hits
    assert all(isinstance(h, ScoredPayload) for h in hits)
    assert hits[0].payload["document_id"] == 1


async def test_search_returns_score(store: QdrantVectorStore) -> None:
    """search 必须把 score 带出来。

    回归防护：原先实现是 `return [p.payload for p in res.points]` ——
    **分数被丢掉了**。后果是"检索质量"完全无法测量：调 top_k、
    加 reranker、上 hybrid 都没有对比依据，只能靠"感觉答案对不对"。

    Step 3.1 的全部意义就是造这把尺子，所以这条必须钉死。
    """
    await _seed(store, 1)

    hits = await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=1)

    assert isinstance(hits[0].score, float)


async def test_search_scores_are_ordered_desc(store: QdrantVectorStore) -> None:
    """检索结果按分数降序 —— 调用方（Retriever）直接依赖这个顺序。"""
    await _seed(store, 1, text="x" * 3000)

    hits = await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=5)

    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)


async def test_search_score_is_high_for_identical_vector(store: QdrantVectorStore) -> None:
    """用与入库完全相同的向量查询，余弦相似度应接近 1.0。

    （注意：这里两个文档的向量方向必须**不同**，否则余弦相似度无法区分 ——
    余弦只看方向，同方向的向量无论长度都算完全相同。）
    """
    dim = store.dimension
    v1 = [1.0] + [0.0] * (dim - 1)
    v2 = [0.0, 1.0] + [0.0] * (dim - 2)

    chunks1 = build_chunks(1, "x" * 300, size=100, overlap=10)
    chunks2 = build_chunks(2, "y" * 300, size=100, overlap=10)
    await store.upsert(chunks1, [v1] * len(chunks1), project_id=PROJECT_ID, filename="a.txt")
    await store.upsert(chunks2, [v2] * len(chunks2), project_id=PROJECT_ID, filename="b.txt")

    hits = await store.search(v1, project_id=PROJECT_ID, limit=20)

    doc1 = [h for h in hits if h.payload["document_id"] == 1]
    doc2 = [h for h in hits if h.payload["document_id"] == 2]
    assert doc1 and doc2, "两份文档的 chunk 都应该被召回"

    assert all(h.score > 0.99 for h in doc1), "同向向量余弦相似度应接近 1"
    assert all(h.score < 0.01 for h in doc2), "正交向量余弦相似度应接近 0"

    # 同向的必须排在前面
    ids = [h.payload["document_id"] for h in hits]
    assert ids == [1] * len(doc1) + [2] * len(doc2)


async def test_search_respects_limit(store: QdrantVectorStore) -> None:
    await _seed(store, 1, text="x" * 5000)

    assert len(await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=2)) == 2


# ---------------------------------------------------------------------------
# 混合检索
# ---------------------------------------------------------------------------
def _sparse(word_freq: dict[str, float]):
    """构造一个稀疏向量（词 -> 词频），用 crc32 当索引，和线上一致。"""
    import zlib

    from qdrant_client import models as qm

    return qm.SparseVector(
        indices=[zlib.crc32(w.encode("utf-8")) for w in word_freq],
        values=list(word_freq.values()),
    )


async def test_upsert_with_sparse_vectors(store: QdrantVectorStore) -> None:
    """带稀疏向量的写入不应报错。"""
    dim = store.dimension
    chunks = build_chunks(1, "x" * 300, size=100, overlap=10)
    vectors = [[1.0] + [0.0] * (dim - 1) for _ in chunks]
    sparse = [_sparse({"年假": 1.0}) for _ in chunks]

    await store.upsert(chunks, vectors, project_id=PROJECT_ID, filename="a.md", sparse_vectors=sparse)

    assert await _count(store) == len(chunks)


async def test_sparse_vectors_length_mismatch_raises(store: QdrantVectorStore) -> None:
    """稀疏向量条数不匹配必须报错。

    不校验的话，稀疏向量会和错误的 chunk 绑在一起 ——
    检索出来的是别人的内容，且完全不报错（和 embedding 批次错位同一类风险）。
    """
    chunks = build_chunks(1, "x" * 300, size=100, overlap=10)

    with pytest.raises(ValueError, match="sparse_vectors"):
        await store.upsert(
            chunks, _vecs(store, len(chunks)),
            project_id=PROJECT_ID, filename="a.md",
            sparse_vectors=[_sparse({"年假": 1.0})],   # 少给了几条
        )


async def test_hybrid_finds_what_dense_misses(store: QdrantVectorStore) -> None:
    """**混合检索的核心价值**：稠密漏掉的、靠关键词捞回来。

    构造一个受控场景：
        文档A 的稠密向量和查询**同向**（向量检索必然排第一）
        文档B 的稠密向量和查询**正交**（向量检索几乎看不见它）
        但「AX-2000」这个词只出现在文档B 里

    ⚠️ 关键是把 limit 设得**远小于总点数**。
        第一版 limit=20 而总点数只有 6 —— 纯稠密也会把文档B 一起返回
        （只是分数接近 0），于是"混合检索捞回了它"这个断言变得毫无意义。
        变异测试（把混合分支改成 `if False` 强制走纯稠密）没被抓到，
        就是这个原因。现在文档A 有几十个 chunk，limit 只取 5，
        纯稠密**不可能**把文档B 挤进来。

    这就是为什么企业知识库需要 Hybrid Search：产品型号、内部编号这类词
    向量模型没见过，会当成噪声；而它们恰恰是员工最常精确检索的东西。
    """
    dim = store.dimension
    same_as_query = [1.0] + [0.0] * (dim - 1)
    orthogonal = [0.0, 1.0] + [0.0] * (dim - 2)

    # 文档A 造很多 chunk，把 limit 占满
    chunks_a = build_chunks(1, "休假制度的说明" * 300, size=100, overlap=10)
    chunks_b = build_chunks(2, "AX-2000 设备保修期为三年" * 30, size=100, overlap=10)
    assert len(chunks_a) > 5, "文档A 要有足够多的 chunk 才能占满 limit"

    await store.upsert(
        chunks_a, [same_as_query] * len(chunks_a),
        project_id=PROJECT_ID, filename="制度.md",
        sparse_vectors=[_sparse({"休假": 1.0, "制度": 1.0}) for _ in chunks_a],
    )
    await store.upsert(
        chunks_b, [orthogonal] * len(chunks_b),
        project_id=PROJECT_ID, filename="设备手册.md",
        sparse_vectors=[_sparse({"AX-2000": 1.0}) for _ in chunks_b],
    )

    limit = 5

    # --- 纯稠密：文档A 占满全部名额 ---
    dense_only = await store.search(same_as_query, project_id=PROJECT_ID, limit=limit)
    dense_ids = {h.payload["document_id"] for h in dense_only}

    # --- 混合：查询向量仍指向文档A，但关键词是文档B 的型号 ---
    hybrid = await store.search(
        same_as_query, project_id=PROJECT_ID, limit=limit,
        sparse_vector=_sparse({"AX-2000": 1.0})
    )
    hybrid_ids = {h.payload["document_id"] for h in hybrid}

    assert dense_ids == {1}, f"纯稠密不该找到文档B，实际 {dense_ids}"
    assert 2 in hybrid_ids, (
        "混合检索应该把文档B 捞进来 —— 它只靠关键词那一路才找得到"
    )


async def test_hybrid_requires_sparse_data_in_index(store: QdrantVectorStore) -> None:
    """写入时没存稀疏向量的话，混合检索也捞不到东西。

    这条和上一条配合，钉住"写入"和"检索"两端：
        - 只改检索端（永远走稠密）-> 上一条失败
        - 只改写入端（不写稀疏）  -> 这条失败
    """
    dim = store.dimension
    same_as_query = [1.0] + [0.0] * (dim - 1)
    orthogonal = [0.0, 1.0] + [0.0] * (dim - 2)

    chunks_a = build_chunks(1, "休假制度的说明" * 300, size=100, overlap=10)
    chunks_b = build_chunks(2, "AX-2000 设备保修期为三年" * 30, size=100, overlap=10)

    await store.upsert(chunks_a, [same_as_query] * len(chunks_a), project_id=PROJECT_ID, filename="制度.md")
    # ⚠️ 故意**不传** sparse_vectors —— 模拟写入端丢失稀疏向量
    await store.upsert(chunks_b, [orthogonal] * len(chunks_b), project_id=PROJECT_ID, filename="设备手册.md")

    hybrid = await store.search(
        same_as_query, project_id=PROJECT_ID, limit=5,
        sparse_vector=_sparse({"AX-2000": 1.0})
    )

    assert {h.payload["document_id"] for h in hybrid} == {1}, (
        "没有稀疏数据时，关键词那一路应该是空的"
    )


async def test_hybrid_falls_back_to_dense_without_sparse(store: QdrantVectorStore) -> None:
    """不传稀疏向量时退回纯稠密 —— 这是一条真实的降级路径。

    编码器出问题、或旧 collection 还没重建时，检索仍然可用，
    只是退化成纯语义检索。
    """
    chunks = build_chunks(1, "x" * 300, size=100, overlap=10)
    await store.upsert(chunks, [[1.0] + [0.0] * (store.dimension - 1)] * len(chunks),
                       project_id=PROJECT_ID, filename="a.md")

    hits = await store.search([1.0] + [0.0] * (store.dimension - 1), project_id=PROJECT_ID, limit=3,
                              sparse_vector=None)

    assert hits


async def test_hybrid_with_empty_sparse_vector_falls_back(
    store: QdrantVectorStore
) -> None:
    """空稀疏向量（全是停用词的查询）也要退回纯稠密，不能报错。"""
    from qdrant_client import models as qm

    chunks = build_chunks(1, "x" * 300, size=100, overlap=10)
    await store.upsert(chunks, [[1.0] + [0.0] * (store.dimension - 1)] * len(chunks),
                       project_id=PROJECT_ID, filename="a.md")

    hits = await store.search(
        [1.0] + [0.0] * (store.dimension - 1), project_id=PROJECT_ID, limit=3,
        sparse_vector=qm.SparseVector(indices=[], values=[]),
    )

    assert hits


async def test_old_dense_only_collection_is_rebuilt(
    store: QdrantVectorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧结构（只有稠密）的 collection 要被识别并重建。

    回归防护：实测 Qdrant **不支持**给已有的、只有稠密向量的 collection
    补一个稀疏字段：
        ValueError: Vector sparse does not exist in the collection
    所以 ensure_collection 必须先探测结构、发现不一致就删掉重建。
    不重建的话，所有写入都会失败 —— 而且报错发生在很远的地方。
    """
    # 手工造一个"旧结构"：只有稠密，没有稀疏
    from qdrant_client.models import Distance as _Distance
    from qdrant_client.models import VectorParams as _VectorParams

    await store._client.create_collection(
        collection_name=store.collection_name,
        vectors_config=_VectorParams(size=store.dimension, distance=_Distance.COSINE),
    )
    store._ensured = False
    store._sparse_ready = False

    await store.ensure_collection()

    info = await store._client.get_collection(store.collection_name)
    assert info.config.params.sparse_vectors, "应该已经被重建成带稀疏字段的结构"
    assert store._sparse_ready is True


# ---------------------------------------------------------------------------
# 生命周期与契约
# ---------------------------------------------------------------------------
async def test_close_closes_client(store: QdrantVectorStore) -> None:
    await store.ensure_collection()
    await store.close()   # 不应抛异常


async def test_get_vector_store_is_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """必须单例。

    回归防护：__init__ 里就打开 client，本地模式下**同一路径只能被一个
    client 访问** —— 构造第二个会抛
        RuntimeError: Storage folder ... is already accessed by another instance
    """
    client = AsyncQdrantClient(":memory:")
    monkeypatch.setattr(vs_module, "AsyncQdrantClient", lambda **kwargs: client)

    first = get_vector_store()
    second = get_vector_store()

    assert first is second
    await close_vector_store()


async def test_close_vector_store_resets_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vs_module, "AsyncQdrantClient", lambda **kwargs: AsyncQdrantClient(":memory:"))
    first = get_vector_store()

    await close_vector_store()
    second = get_vector_store()

    assert first is not second
    await close_vector_store()


def test_implementation_satisfies_protocol() -> None:
    """Protocol 声明的方法，实现类必须都有。

    回归防护：曾经 Protocol 里有 search 但类里没实现 —— 契约失效。
    （同类问题在 Step 2.8 的 embedder 上也出现过：Protocol 写
    embed_documnets、实现写 embed_document，两边都不对。）
    """
    protocol_methods = {n for n in dir(VectorStore) if not n.startswith("_")}
    impl_methods = {n for n in dir(QdrantVectorStore) if not n.startswith("_")}

    assert protocol_methods - impl_methods == set()


def test_local_mode_branch_uses_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """QDRANT_MODE=local 时必须用 path=，且是解析后的绝对路径。

    相对路径会随「在哪个目录启动服务」而变，导致两份独立的向量库 ——
    和 UPLOAD_DIR 是同一个坑。
    """
    captured: dict = {}

    def fake_client(**kwargs):
        captured.update(kwargs)
        return AsyncQdrantClient(":memory:")

    monkeypatch.setattr(vs_module, "AsyncQdrantClient", fake_client)
    monkeypatch.setattr(settings, "QDRANT_MODE", "local")

    QdrantVectorStore()

    assert "path" in captured
    assert "url" not in captured
    assert captured["path"] == str(settings.resolved_qdrant_path)


def test_server_mode_branch_uses_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_client(**kwargs):
        captured.update(kwargs)
        return AsyncQdrantClient(":memory:")

    monkeypatch.setattr(vs_module, "AsyncQdrantClient", fake_client)
    monkeypatch.setattr(settings, "QDRANT_MODE", "server")

    QdrantVectorStore()

    assert "url" in captured
    assert "path" not in captured


# ---------------------------------------------------------------------------
# 项目隔离（多租户改造 P2）—— 本文件最重要的新增部分
# ---------------------------------------------------------------------------
async def test_search_only_returns_the_given_project(
    store: QdrantVectorStore,
) -> None:
    """**隔离的核心断言**：同一个查询，在项目 A 里搜不到项目 B 的内容。

    ⚠️ 这里刻意让两个项目的内容**完全一样**（同样的文本、同样的向量）。
       如果内容不同，检索本来就可能因为相关性差异而漏掉另一个，
       断言就测不出「过滤到底有没有生效」—— 那会变成一条假绿。

       内容相同 + 结果只来自一个项目，才能证明是**过滤条件**在起作用。
    """
    same_text = "年假规定：入职满一年享 5 天年假。"
    chunks_a = build_chunks(1, same_text, size=500, overlap=50)
    chunks_b = build_chunks(2, same_text, size=500, overlap=50)

    await store.upsert(chunks_a, _vecs(store, len(chunks_a), 0.5),
                       project_id=PROJECT_ID, filename="制度.md")
    await store.upsert(chunks_b, _vecs(store, len(chunks_b), 0.5),
                       project_id=OTHER_PROJECT_ID, filename="制度.md")

    hits_a = await store.search(_vecs(store, 1, 0.5)[0],
                                project_id=PROJECT_ID, limit=100)
    hits_b = await store.search(_vecs(store, 1, 0.5)[0],
                                project_id=OTHER_PROJECT_ID, limit=100)

    assert {h.payload["document_id"] for h in hits_a} == {1}
    assert {h.payload["document_id"] for h in hits_b} == {2}
    assert {h.payload[PROJECT_FIELD] for h in hits_a} == {PROJECT_ID}
    assert {h.payload[PROJECT_FIELD] for h in hits_b} == {OTHER_PROJECT_ID}


async def test_search_on_empty_project_returns_nothing(
    store: QdrantVectorStore,
) -> None:
    """项目里没内容时返回空列表，而不是"退化成搜全库"。

    ⚠️ 这条防的是一种很自然的错误实现：
       「过滤条件为空就不过滤」。那样新用户建了个空项目、提问，
       会看到别的项目的内容，而且完全不报错。
    """
    await store.upsert(build_chunks(1, "y" * 600, size=500, overlap=50),
                       _vecs(store, 2), project_id=PROJECT_ID, filename="a.md")

    assert await store.search(_vecs(store, 1)[0], project_id=999999, limit=10) == []


async def test_hybrid_search_is_also_project_scoped(
    store: QdrantVectorStore,
) -> None:
    """**混合检索那条路也必须把过滤下沉到候选阶段**。

    ============= 这条测试为什么这么构造 =============

    只断言"最终结果里没有别的项目"是**测不出问题**的 ——
    最终结果上还有一道过滤，即使候选阶段没过滤，最后也会被滤掉。

    真正的差别在**候选池**：
        别的项目里如果有大量高相关内容，没过滤的候选阶段会被它们占满，
        把本项目的真正答案挤出 top-k —— 然后才被最终过滤掉，
        于是结果变成**空**。用户看到"查不到"，而我们没有任何报错。

    所以这里故意让另一个项目（PROJECT 77）里有 40 条**又同向、又命中关键词**
    的内容，本项目（42）只有 1 条正交的：
        候选阶段不过滤 -> 本项目那条挤不进 top-10 -> 最终结果为空
        候选阶段过滤   -> 本项目那条是唯一候选 -> 正常返回

    （第一版就是只断言了最终结果，变异测试把 prefetch 的 filter 删掉后
      依然全绿 —— 这正是项目笔记里记的「第 9 条假绿」同一种错法。）
    """
    dim = store.dimension
    same_as_query = [1.0] + [0.0] * (dim - 1)
    orthogonal = [0.0, 1.0] + [0.0] * (dim - 2)

    # 本项目：1 条，稠密方向**不正对**查询（只靠关键词才排得上）
    chunks_mine = build_chunks(1, "内部编号 AX-2000 的报销流程说明", size=100, overlap=10)
    # 别的项目：几十条，稠密正对查询 + 也命中关键词 -> 会占满候选池
    chunks_other = build_chunks(2, "AX-2000 设备保修期为三年" * 200, size=100, overlap=10)
    assert len(chunks_other) > 20, "另一个项目要有足够多的候选才能占满 prefetch"

    await store.upsert(
        chunks_mine, [orthogonal] * len(chunks_mine),
        project_id=PROJECT_ID, filename="制度.md",
        sparse_vectors=[_sparse({"AX-2000": 1.0}) for _ in chunks_mine],
    )
    await store.upsert(
        chunks_other, [same_as_query] * len(chunks_other),
        project_id=OTHER_PROJECT_ID, filename="设备手册.md",
        sparse_vectors=[_sparse({"AX-2000": 1.0}) for _ in chunks_other],
    )

    hits = await store.search(
        same_as_query, project_id=PROJECT_ID, limit=5,
        sparse_vector=_sparse({"AX-2000": 1.0}),
    )

    assert hits, (
        "本项目的结果被别的项目挤光了 —— 过滤没有下沉到 prefetch 候选阶段"
    )
    assert {h.payload["document_id"] for h in hits} == {1}
    assert {h.payload[PROJECT_FIELD] for h in hits} == {PROJECT_ID}


async def test_other_projects_cannot_crowd_out_the_candidate_pool(
    store: QdrantVectorStore,
) -> None:
    """别的项目不能把本项目的候选挤光，让结果变成空。

    场景：查询词在谁的文档里都没有 -> 关键词那一路没有候选
    -> 结果完全由稠密候选决定。此时如果候选阶段不按项目过滤，
    别的项目的高相似内容会占满名额，本项目的片段进不了候选池，
    最终结果是**空** —— 用户看到"这个项目里查不到"，而内容明明在那里。

    ============= 这条测试实际能证明什么（诚实说明）=============

    实测确认：它能捕获「混合检索的三道过滤（两路 prefetch + 最终）全部去掉」。
    但**去掉其中一道**（例如只去掉稠密 prefetch 的 filter）它仍然通过 ——
    因为另一路候选仍会把本项目的内容送进来，最终结果看不出差别。

    也就是说：**每一路 prefetch 各自过滤是纵深防御，不是可观测的正确性边界。**
    正确性由最终那道 `query_filter` 兜底（纯稠密分支的过滤有单独的测试钉住）。
    这里不硬造一个"能测出单路缺失"的构造，因为那需要断言中间候选集，
    等于把测试绑死在实现细节上 —— 而收益只是多一个假绿的来源。
    """
    dim = store.dimension
    similar = [0.9] + [0.1] * (dim - 1)   # 和查询很接近
    identical = [1.0] + [0.0] * (dim - 1)  # 和查询完全一致

    # 本项目：几条"接近但不完全一致"的内容
    chunks_mine = build_chunks(1, "内部制度的说明" * 100, size=100, overlap=10)
    # 别的项目：几十条"完全一致"的内容 —— 不设防时会占满稠密候选
    chunks_other = build_chunks(2, "别的项目的说明" * 400, size=100, overlap=10)
    assert len(chunks_other) > 10, "另一个项目要足够多才能占满 prefetch"

    await store.upsert(chunks_mine, [similar] * len(chunks_mine),
                       project_id=PROJECT_ID, filename="我的.md")
    await store.upsert(chunks_other, [identical] * len(chunks_other),
                       project_id=OTHER_PROJECT_ID, filename="别人的.md")

    # ⚠️ 关键词在谁的文档里都没有 -> 结果只由稠密候选决定
    hits = await store.search(
        identical, project_id=PROJECT_ID, limit=5,
        sparse_vector=_sparse({"这个词谁的文档里都没有": 1.0}),
    )

    assert hits, "本项目的结果被别的项目挤光了 —— 隔离过滤失效"
    assert {h.payload["document_id"] for h in hits} == {1}
    assert {h.payload[PROJECT_FIELD] for h in hits} == {PROJECT_ID}


async def test_delete_by_project_removes_only_that_project(
    store: QdrantVectorStore,
) -> None:
    """按项目删：目标项目清空，另一个项目完好。"""
    await store.upsert(build_chunks(1, "x" * 1300, size=500, overlap=50),
                       _vecs(store, 3), project_id=PROJECT_ID, filename="a.md")
    await store.upsert(build_chunks(2, "y" * 600, size=500, overlap=50),
                       _vecs(store, 2), project_id=OTHER_PROJECT_ID, filename="b.md")

    await store.delete_by_project(PROJECT_ID)

    assert await store.search(_vecs(store, 1)[0], project_id=PROJECT_ID, limit=10) == []
    assert len(await store.search(_vecs(store, 1)[0],
                                  project_id=OTHER_PROJECT_ID, limit=10)) == 2


async def test_delete_by_project_on_missing_collection_is_safe(
    store: QdrantVectorStore,
) -> None:
    """collection 还不存在时删项目不能报错（新库、空库都会走到）。"""
    await store.delete_by_project(123)  # 不抛异常即通过


def test_search_requires_project_id() -> None:
    """`project_id` 必须是**必填关键字参数**。

    ⚠️ 这条测试守的是「隔离不能靠纪律」这条设计。
       如果哪天有人给它加了默认值（例如 `project_id: int = 0`），
       新代码路径漏传时会静默搜到别的项目 —— 不报错、极难发现。
       这条测试会让那次改动立刻失败。
    """
    import inspect

    sig = inspect.signature(QdrantVectorStore.search)
    param = sig.parameters["project_id"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty, (
        "project_id 不能有默认值 —— 见 QdrantVectorStore.search 的说明"
    )

    upsert_sig = inspect.signature(QdrantVectorStore.upsert)
    assert upsert_sig.parameters["project_id"].default is inspect.Parameter.empty
