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
    QdrantVectorStore,
    ScoredPayload,
    VectorStore,
    close_vector_store,
    get_vector_store,
)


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
    await store.upsert(chunks, _vecs(store, len(chunks), value), filename=filename)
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

    assert info.config.params.vectors.size == settings.EMBEDDING_DIMENSION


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

    await store.upsert(chunks, _vecs(store, len(chunks), 0.9), filename="a.pdf")

    assert await _count(store) == first, "重复 upsert 产生了额外点位"


async def test_upsert_updates_payload_on_overwrite(store: QdrantVectorStore) -> None:
    """覆盖时应更新 payload（例如文件名改了）。"""
    chunks = await _seed(store, 1, filename="旧名.pdf")

    await store.upsert(chunks, _vecs(store, len(chunks)), filename="新名.pdf")

    hits = await store.search(_vecs(store, 1)[0], limit=1)
    assert hits[0].payload["filename"] == "新名.pdf"


async def test_upsert_payload_has_all_fields(store: QdrantVectorStore) -> None:
    """payload 必须含 document_id / chunk_index / text / filename。

    text 存在 payload 里是为了检索命中后直接返回，不用回查数据库。
    """
    chunks = await _seed(store, 7, text="z" * 700, filename="手册.pdf")

    hits = await store.search(_vecs(store, 1)[0], limit=len(chunks))

    assert hits
    for hit in hits:
        assert set(hit.payload) >= {"document_id", "chunk_index", "text", "filename"}
        assert hit.payload["document_id"] == 7
        assert hit.payload["filename"] == "手册.pdf"
    assert {h.payload["chunk_index"] for h in hits} == {c.index for c in chunks}


async def test_upsert_with_empty_list_is_noop(store: QdrantVectorStore) -> None:
    await store.upsert([], [], filename="a.pdf")

    assert await store._client.collection_exists(store.collection_name) is False


async def test_upsert_length_mismatch_raises(store: QdrantVectorStore) -> None:
    chunks = build_chunks(1, "x" * 1300, size=500, overlap=50)

    with pytest.raises(ValueError, match="不匹配"):
        await store.upsert(chunks, _vecs(store, 1), filename="a.pdf")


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
    await store.upsert([chunk], _vecs(store, 1), filename="a.pdf")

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

    hits = await store.search(_vecs(store, 1, 0.3)[0], limit=10)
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
    assert await store.search(_vecs(store, 1)[0], limit=5) == []


async def test_search_returns_payloads(store: QdrantVectorStore) -> None:
    await _seed(store, 1, filename="a.pdf")

    hits = await store.search(_vecs(store, 1)[0], limit=3)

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

    hits = await store.search(_vecs(store, 1)[0], limit=1)

    assert isinstance(hits[0].score, float)


async def test_search_scores_are_ordered_desc(store: QdrantVectorStore) -> None:
    """检索结果按分数降序 —— 调用方（Retriever）直接依赖这个顺序。"""
    await _seed(store, 1, text="x" * 3000)

    hits = await store.search(_vecs(store, 1)[0], limit=5)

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
    await store.upsert(chunks1, [v1] * len(chunks1), filename="a.txt")
    await store.upsert(chunks2, [v2] * len(chunks2), filename="b.txt")

    hits = await store.search(v1, limit=20)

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

    assert len(await store.search(_vecs(store, 1)[0], limit=2)) == 2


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
