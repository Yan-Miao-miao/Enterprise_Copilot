"""process_document 的测试。

全部打桩，不打真实 API、不碰磁盘：
    pipeline.parse_document      -> 返回预置文本
    pipeline.resolve_stored_path -> 返回假路径（不读真实文件）
    pipeline.get_embedder        -> 假 embedder
    pipeline.get_vector_store    -> 假 store（记录调用顺序）
    pipeline.AsyncSessionLocal   -> 测试用的内存库
    pipeline.DocumentRepository  -> 记录状态流转的子类

重点覆盖：
    1. 成功路径的状态流转与字段（chunk_count / error_message 清空）
    2. 任何一步失败都必须落 FAILED + error_message
    3. 失败后**必须重新抛出**（不能吞），否则日志里没有 traceback
    4. 落库本身失败时**不能顶掉原始异常**
    5. upsert 之前必须先 delete_by_document（否则重试会残留旧向量）
    6. 文档不存在时不崩
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.rag.pipeline as pipeline
from app.core.db import Base, enable_sqlite_foreign_keys
from app.core.exceptions import DocumentParseError, EmbeddingError, VectorStoreError
from app.models.document import Document, DocumentStatus
from app.models.project import Project
from app.models.user import User
from app.repositories.document_repository import DocumentRepository

RAW_TEXT = "请假流程：员工需提前一天在系统提交申请，由直属主管审批。" * 30


# ---------------------------------------------------------------------------
# 假 embedder / 假 store
# ---------------------------------------------------------------------------
class FakeEmbedder:
    def __init__(self, events: list[str] | None = None, *,
                 fail: bool = False, count_delta: int = 0) -> None:
        self.events = events
        self.fail = fail
        self.count_delta = count_delta
        self.calls: list[list[str]] = []

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.events is not None:
            self.events.append("embed")
        if self.fail:
            raise EmbeddingError("上游服务不可用")
        return [[0.1] * 8 for _ in range(len(texts) + self.count_delta)]


class FakeStore:
    """记录调用顺序，用来验证「先删后写」。"""

    def __init__(self, *, fail_on_upsert: bool = False,
                 events: list[str] | None = None) -> None:
        self.fail_on_upsert = fail_on_upsert
        self.events = events
        self.calls: list[tuple[str, Any]] = []

    async def delete_by_document(self, document_id: int) -> None:
        self.calls.append(("delete", document_id))
        if self.events is not None:
            self.events.append("delete")

    async def upsert(self, chunks, vectors, *, project_id: int, filename: str,
                     sparse_vectors=None) -> None:
        self.calls.append(("upsert", len(chunks)))
        # 记下项目归属有没有正确传下来 —— 漏了的话向量永远检索不到
        self.project_id = project_id
        # 记下稀疏向量有没有一起写进去 —— 混合检索靠它
        self.sparse_vectors = sparse_vectors
        if self.events is not None:
            self.events.append("upsert")
        if self.fail_on_upsert:
            raise VectorStoreError("写入向量库失败")

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def db_factory(monkeypatch: pytest.MonkeyPatch):
    eng = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    enable_sqlite_foreign_keys(eng)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(pipeline, "AsyncSessionLocal", factory)
    yield factory
    await eng.dispose()


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """记录「状态写入」与「实际处理步骤」的**交错顺序**。

    ⚠️ 只记录状态之间的先后是不够的 —— 那样测不出
    「EMBEDDING 状态写在了向量化之后」这类错误（状态序列看起来仍然正常，
    但前端轮询到的进度是滞后的）。必须把两件事放进同一条时间线。
    """
    recorded: list[str] = []

    class RecordingRepo(DocumentRepository):
        def __init__(self, db: AsyncSession) -> None:
            super().__init__(db)

        async def update_status(self, document_id: int, status: str, **kw: Any) -> bool:
            recorded.append(f"status:{status}")
            return await super().update_status(document_id, status, **kw)

    monkeypatch.setattr(pipeline, "DocumentRepository", RecordingRepo)
    return recorded


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, events: list[str]):
    """把解析、embedding、向量库全部换掉。

    假对象会把「自己被调用」也写进同一条 events 时间线，
    这样才能验证状态写入与实际工作的交错顺序。
    """
    embedder = FakeEmbedder(events)
    store = FakeStore(events=events)

    def fake_parse(path):
        events.append("parse")
        return RAW_TEXT

    monkeypatch.setattr(pipeline, "parse_document", fake_parse)
    monkeypatch.setattr(pipeline, "resolve_stored_path", lambda rel: "dummy/path.txt")
    monkeypatch.setattr(pipeline, "get_embedder", lambda: embedder)
    monkeypatch.setattr(pipeline, "get_vector_store", lambda: store)
    return {"embedder": embedder, "store": store, "events": events}


async def _make_document(factory, **overrides) -> int:
    async with factory() as db:
        user = User(username="owner", password_hash="x" * 60)
        db.add(user)
        await db.commit()
        await db.refresh(user)
        # 引入 projects 之后文档必须挂在某个项目下（project_id 非空）。
        project = Project(user_id=user.id, name="测试项目")
        db.add(project)
        await db.commit()
        await db.refresh(project)
        doc = Document(
            project_id=project.id,
            filename="制度.txt",
            stored_path="2026/09/abc.txt",
            content_type="text/plain",
            size_bytes=100,
            checksum="c" * 64,
            uploaded_by=user.id,
            **overrides,
        )
        db.add(doc)
        await db.commit()
        await db.refresh(doc)
        return doc.id


async def _read(factory, document_id: int) -> Document:
    async with factory() as db:
        return (await db.execute(
            select(Document).where(Document.id == document_id))).scalar_one()


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------
async def test_success_sets_ready(db_factory, fakes, events) -> None:
    doc_id = await _make_document(db_factory)

    await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.READY
    assert doc.error_message is None
    assert doc.chunk_count > 0


async def test_upsert_carries_the_document_project(db_factory, fakes, events) -> None:
    """写向量时必须带上文档的 project_id（多租户改造 P2）。

    ⚠️ 漏了会怎样：那条向量没有项目归属，带过滤的检索**永远找不到它** ——
       文档状态是 ready、chunk_count 也正常，但问答就是查不到，
       而且不报任何错。这是最难排查的一类问题。

    归属取自**数据库记录**（doc.project_id），不是调用方传参：
    后台任务只拿 document_id，多传一个参数就多一个可能不一致的入口。
    """
    doc_id = await _make_document(db_factory)

    await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert fakes["store"].project_id == doc.project_id


async def test_status_written_before_each_step(db_factory, fakes, events) -> None:
    """状态写入与实际处理步骤的交错顺序必须正确。

    期望时间线：
        status:parsing -> parse -> status:embedding -> embed
        -> delete -> upsert -> status:ready

    为什么必须验证「交错」而不是只验证状态先后：
        PARSING 若写在解析**之后**、EMBEDDING 若写在向量化**之后**，
        状态序列本身看起来完全正常（仍是 PARSING -> EMBEDDING -> READY），
        但前端轮询到的进度是滞后的 —— 用户会看到「还在解析」
        而实际上已经解析完了。只有把两件事放进同一条时间线才能测出来。
    """
    doc_id = await _make_document(db_factory)

    await pipeline.process_document(doc_id)

    assert events == [
        f"status:{DocumentStatus.PARSING}",
        "parse",
        f"status:{DocumentStatus.EMBEDDING}",
        "embed",
        "delete",
        "upsert",
        f"status:{DocumentStatus.READY}",
    ]


async def test_chunk_count_matches_embedded_texts(db_factory, fakes) -> None:
    doc_id = await _make_document(db_factory)

    await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    sent = fakes["embedder"].calls[0]
    assert doc.chunk_count == len(sent)


async def test_success_clears_previous_error_message(db_factory, fakes) -> None:
    """从 FAILED 重试成功后，旧的错误信息必须被清掉。"""
    doc_id = await _make_document(
        db_factory, status=DocumentStatus.FAILED, error_message="上次失败了")

    await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.READY
    assert doc.error_message is None


# ---------------------------------------------------------------------------
# 先删后写
# ---------------------------------------------------------------------------
async def test_delete_called_before_upsert(db_factory, fakes) -> None:
    """必须先删旧向量再写入。

    回归防护：uuid5 的确定性 id 只能覆盖「索引仍然存在」的 chunk。
    重试后 chunk 数变少时（切分参数改了、或内容变了），多出来的旧向量
    会残留并被检索引到 —— 实测：6 块改成 3 块后库里仍有 6 条。
    """
    doc_id = await _make_document(db_factory)

    await pipeline.process_document(doc_id)

    assert fakes["store"].names() == ["delete", "upsert"]


async def test_delete_uses_the_same_document_id(db_factory, fakes) -> None:
    doc_id = await _make_document(db_factory)

    await pipeline.process_document(doc_id)

    assert fakes["store"].calls[0] == ("delete", doc_id)


# ---------------------------------------------------------------------------
# 失败路径：解析
# ---------------------------------------------------------------------------
async def test_parse_failure_sets_failed(
    db_factory, fakes, events, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(path):
        raise DocumentParseError("文件内容为空")

    monkeypatch.setattr(pipeline, "parse_document", boom)
    doc_id = await _make_document(db_factory)

    with pytest.raises(DocumentParseError):
        await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.FAILED
    assert "DocumentParseError" in doc.error_message
    assert "文件内容为空" in doc.error_message


async def test_parse_failure_stops_before_embedding(
    db_factory, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "parse_document",
                        lambda path: (_ for _ in ()).throw(DocumentParseError("坏文件")))
    doc_id = await _make_document(db_factory)

    with pytest.raises(DocumentParseError):
        await pipeline.process_document(doc_id)

    assert fakes["embedder"].calls == [], "解析就失败了，不该再调 embedding"
    assert fakes["store"].calls == [], "解析就失败了，不该写向量库"


async def test_empty_chunks_sets_failed(
    db_factory, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """切分出 0 块也算失败 —— 不能默默标成 READY。

    回归防护：原先写的是 `if chunks is None`，而 build_chunks 永远返回 list，
    那个判断永不成立，这个 case 就漏过去了。
    """
    monkeypatch.setattr(pipeline, "build_chunks", lambda *a, **kw: [])
    doc_id = await _make_document(db_factory)

    with pytest.raises(DocumentParseError):
        await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.FAILED


# ---------------------------------------------------------------------------
# 失败路径：embedding / 向量库
# ---------------------------------------------------------------------------
async def test_embedding_failure_sets_failed(
    db_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeStore()
    monkeypatch.setattr(pipeline, "parse_document", lambda path: RAW_TEXT)
    monkeypatch.setattr(pipeline, "resolve_stored_path", lambda rel: "x")
    monkeypatch.setattr(pipeline, "get_embedder", lambda: FakeEmbedder(fail=True))
    monkeypatch.setattr(pipeline, "get_vector_store", lambda: store)
    doc_id = await _make_document(db_factory)

    with pytest.raises(EmbeddingError):
        await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.FAILED
    assert "EmbeddingError" in doc.error_message
    assert store.calls == [], "向量化就失败了，不该碰向量库"


async def test_vector_count_mismatch_is_failure(
    db_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """embedding 返回条数与 chunk 数不符时必须失败。

    错位的向量比没有向量更危险：检索出来的是别人的内容。
    """
    monkeypatch.setattr(pipeline, "parse_document", lambda path: RAW_TEXT)
    monkeypatch.setattr(pipeline, "resolve_stored_path", lambda rel: "x")
    monkeypatch.setattr(pipeline, "get_embedder", lambda: FakeEmbedder(count_delta=-1))
    monkeypatch.setattr(pipeline, "get_vector_store", lambda: FakeStore())
    doc_id = await _make_document(db_factory)

    with pytest.raises(EmbeddingError):
        await pipeline.process_document(doc_id)

    assert (await _read(db_factory, doc_id)).status == DocumentStatus.FAILED


async def test_vector_store_failure_sets_failed(
    db_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeStore(fail_on_upsert=True)
    monkeypatch.setattr(pipeline, "parse_document", lambda path: RAW_TEXT)
    monkeypatch.setattr(pipeline, "resolve_stored_path", lambda rel: "x")
    monkeypatch.setattr(pipeline, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(pipeline, "get_vector_store", lambda: store)
    doc_id = await _make_document(db_factory)

    with pytest.raises(VectorStoreError):
        await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.FAILED
    assert "VectorStoreError" in doc.error_message
    assert doc.chunk_count == 0, "失败了不该记 chunk 数"


# ---------------------------------------------------------------------------
# 失败必须重新抛出
# ---------------------------------------------------------------------------
async def test_exception_is_reraised(db_factory, fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    """任务失败必须重新抛出，不能吞掉。

    落库是给用户看的，re-raise 是给运维看的（日志里能有完整 traceback）。
    吞掉的话日志里只剩一行手写消息，定位不到出错位置。
    """
    monkeypatch.setattr(pipeline, "parse_document",
                        lambda path: (_ for _ in ()).throw(DocumentParseError("坏文件")))
    doc_id = await _make_document(db_factory)

    with pytest.raises(DocumentParseError):
        await pipeline.process_document(doc_id)


async def test_original_exception_survives_when_recording_fails(
    db_factory, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """落库本身失败时，抛出的必须是**原始异常**。

    回归防护：原先写的是
        try: await repo.update_status(FAILED, ...)
        except: raise
    `raise` 会重新抛出**当前正在处理**的异常（也就是落库那个），
    把原始的解析失败顶掉 —— 运维看到「数据库断了」，
    而真正的问题是「文件是扫描件」。实测确认原始异常会丢失。
    """
    call_count = {"n": 0}

    class FailingOnRecord(DocumentRepository):
        async def update_status(self, document_id: int, status: str, **kw: Any) -> bool:
            call_count["n"] += 1
            # 前两次（PARSING / EMBEDDING）正常，落 FAILED 时失败
            if status == DocumentStatus.FAILED:
                raise RuntimeError("数据库连接断了")
            return await super().update_status(document_id, status, **kw)

    monkeypatch.setattr(pipeline, "DocumentRepository", FailingOnRecord)
    monkeypatch.setattr(pipeline, "parse_document",
                        lambda path: (_ for _ in ()).throw(DocumentParseError("原始错误")))
    doc_id = await _make_document(db_factory)

    with pytest.raises(DocumentParseError, match="原始错误"):
        await pipeline.process_document(doc_id)


# ---------------------------------------------------------------------------
# 边界
# ---------------------------------------------------------------------------
async def test_missing_document_returns_quietly(db_factory, fakes) -> None:
    """文档已被删除时应安静返回，不抛异常。

    场景：用户上传后立刻删除，后台任务才轮到执行。
    """
    await pipeline.process_document(999_999)   # 不应抛异常


async def test_missing_document_does_not_call_pipeline_steps(db_factory, fakes) -> None:
    await pipeline.process_document(999_999)

    assert fakes["embedder"].calls == []
    assert fakes["store"].calls == []


async def test_error_message_is_truncated(
    db_factory, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超长错误信息必须截断到 MAX_ERROR_MESSAGE。

    异常消息可能带上整个请求体或堆栈片段，不截断会存进几百 KB 的字符串。
    """
    huge = "x" * 5000
    monkeypatch.setattr(pipeline, "parse_document",
                        lambda path: (_ for _ in ()).throw(DocumentParseError(huge)))
    doc_id = await _make_document(db_factory)

    with pytest.raises(DocumentParseError):
        await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert len(doc.error_message) <= pipeline.MAX_ERROR_MESSAGE


async def test_error_message_includes_exception_type(
    db_factory, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """错误信息要带异常类型名。

    只存消息的话，「超时」和「解析失败」在库里都是普通文字，
    带上类型名才能快速分类排查。
    """
    monkeypatch.setattr(pipeline, "parse_document",
                        lambda path: (_ for _ in ()).throw(TimeoutError("超时了")))
    doc_id = await _make_document(db_factory)

    with pytest.raises(TimeoutError):
        await pipeline.process_document(doc_id)

    assert (await _read(db_factory, doc_id)).error_message.startswith("TimeoutError: ")


async def test_resolve_failure_is_recorded(
    db_factory, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stored_path 越界（数据库被污染）也要落库，不能裸崩。"""
    monkeypatch.setattr(pipeline, "resolve_stored_path",
                        lambda rel: (_ for _ in ()).throw(ValueError("stored_path 越界")))
    doc_id = await _make_document(db_factory)

    with pytest.raises(ValueError):
        await pipeline.process_document(doc_id)

    doc = await _read(db_factory, doc_id)
    assert doc.status == DocumentStatus.FAILED
    assert "ValueError" in doc.error_message
