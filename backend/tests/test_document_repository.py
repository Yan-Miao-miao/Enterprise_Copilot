"""DocumentRepository 的测试。

重点覆盖：
    1. 分页：3 条数据必须返回 3 条（钉死「limit=True 变成 limit(1)」那个 bug）
    2. update_status：存在/不存在返回 True/False，error_message 清空语义
    3. delete：只删目标记录，返回是否真的删掉
    4. create：checksum 唯一冲突转成 DuplicateDocumentError
    5. 唯一性假设：checksum 唯一（scalar_one_or_none 安全）、filename 不唯一
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DuplicateDocumentError
from app.models.document import Document, DocumentStatus
from app.models.user import User
from app.repositories.document_repository import DocumentRepository

VALID_HASH = "$2b$12$" + "x" * 53


async def _reload(db_session: AsyncSession, obj: Document) -> Document:
    """强制从数据库重新读取。

    ⚠️ 为什么不用 `expire_all()`：在异步 SQLAlchemy 里，对象过期后访问属性
    会走**同步**的惰性加载，直接抛 MissingGreenlet。`refresh()` 才是显式
    `await` 的读库路径。
    """
    await db_session.refresh(obj)
    return obj


async def _make_user(db_session: AsyncSession) -> User:
    user = User(username=f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _seed(db_session: AsyncSession, count: int) -> list[Document]:
    """插入 count 个文档，返回它们。"""
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)
    docs = []
    for i in range(count):
        docs.append(
            await repo.create(
                filename=f"file{i}.pdf",
                stored_path=f"uploads/{uuid4().hex}.pdf",
                content_type="application/pdf",
                size_bytes=100 + i,
                checksum=uuid4().hex,
                uploaded_by=user.id,
            )
        )
    return docs


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------
async def test_create_returns_persisted_document(db_session: AsyncSession) -> None:
    docs = await _seed(db_session, 1)

    assert docs[0].id is not None
    assert docs[0].status == DocumentStatus.PENDING
    assert docs[0].chunk_count == 0


async def test_create_with_duplicate_checksum_raises(db_session: AsyncSession) -> None:
    """checksum 唯一约束冲突要转成 DuplicateDocumentError。

    注意：这不是「用户操作错误」，而是「文件已上传过」的正常场景。
    转成业务异常后，service 层可以捕获它并返回已存在的那条记录。
    """
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex
    await repo.create(
        filename="a.pdf", stored_path="p1", content_type="t",
        size_bytes=1, checksum=checksum, uploaded_by=user.id,
    )

    with pytest.raises(DuplicateDocumentError):
        await repo.create(
            filename="b.pdf", stored_path="p2", content_type="t",
            size_bytes=1, checksum=checksum, uploaded_by=user.id,
        )


async def test_create_rolls_back_after_conflict(db_session: AsyncSession) -> None:
    """冲突后 session 必须可用（说明确实 rollback 了）。

    若不 rollback，后续任何查询都会抛 PendingRollbackError ——
    上传接口在去重场景下会连环失败。
    """
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex
    await repo.create(
        filename="a.pdf", stored_path="p1", content_type="t",
        size_bytes=1, checksum=checksum, uploaded_by=user.id,
    )
    with pytest.raises(DuplicateDocumentError):
        await repo.create(
            filename="b.pdf", stored_path="p2", content_type="t",
            size_bytes=1, checksum=checksum, uploaded_by=user.id,
        )

    # session 仍可用
    assert await repo.get_by_checksum(checksum) is not None


async def test_duplicate_filename_is_allowed(db_session: AsyncSession) -> None:
    """文件名可以重复 —— 唯一的是 checksum，不是 filename。"""
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)

    a = await repo.create(
        filename="same.pdf", stored_path="p1", content_type="t",
        size_bytes=1, checksum=uuid4().hex, uploaded_by=user.id,
    )
    b = await repo.create(
        filename="same.pdf", stored_path="p2", content_type="t",
        size_bytes=1, checksum=uuid4().hex, uploaded_by=user.id,
    )

    assert a.id != b.id


# ---------------------------------------------------------------------------
# get_by_checksum / get_by_id
# ---------------------------------------------------------------------------
async def test_get_by_checksum_returns_the_document(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex
    created = await repo.create(
        filename="a.pdf", stored_path="p", content_type="t",
        size_bytes=1, checksum=checksum, uploaded_by=user.id,
    )

    found = await repo.get_by_checksum(checksum)

    assert found is not None
    assert found.id == created.id


async def test_get_by_checksum_returns_none_when_missing(
    db_session: AsyncSession,
) -> None:
    repo = DocumentRepository(db_session)

    assert await repo.get_by_checksum("does-not-exist") is None


async def test_get_by_id_returns_none_when_missing(db_session: AsyncSession) -> None:
    repo = DocumentRepository(db_session)

    assert await repo.get_by_id(999_999) is None


# ---------------------------------------------------------------------------
# list_all —— 分页边界（重点）
# ---------------------------------------------------------------------------
async def test_list_all_returns_all_when_limit_is_large(
    db_session: AsyncSession,
) -> None:
    """3 条数据必须返回 3 条。

    回归防护：曾经写成 `.limit(limit=True).offset(offset=True)`。
    `limit=` 是**方法的关键字参数**不是变量，而 True 在 Python 里等于 1，
    于是等价于 `.limit(1).offset(1)` —— 3 条数据只返回第 2 条，
    **不报任何错**。这类静默错误比崩溃危险得多。
    """
    await _seed(db_session, 3)
    repo = DocumentRepository(db_session)

    result = await repo.list_all(limit=100, offset=0)

    assert len(result) == 3


async def test_list_all_respects_limit(db_session: AsyncSession) -> None:
    await _seed(db_session, 5)
    repo = DocumentRepository(db_session)

    assert len(await repo.list_all(limit=2, offset=0)) == 2


async def test_list_all_respects_offset(db_session: AsyncSession) -> None:
    docs = await _seed(db_session, 5)
    repo = DocumentRepository(db_session)

    page = await repo.list_all(limit=10, offset=2)

    assert len(page) == 3
    assert page[0].id == docs[2].id


async def test_list_all_offset_past_end_returns_empty(db_session: AsyncSession) -> None:
    await _seed(db_session, 3)
    repo = DocumentRepository(db_session)

    assert await repo.list_all(limit=10, offset=99) == []


async def test_list_all_is_ordered_by_id(db_session: AsyncSession) -> None:
    """必须按 id 升序 —— 排序不稳定会导致分页漏数据或重复。"""
    docs = await _seed(db_session, 4)
    repo = DocumentRepository(db_session)

    result = await repo.list_all(limit=10, offset=0)

    assert [d.id for d in result] == sorted(d.id for d in docs)


async def test_pagination_pages_do_not_overlap_or_skip(
    db_session: AsyncSession,
) -> None:
    """逐页取完，应不重不漏地覆盖全部数据。

    这是排序稳定性的真正考验：若没有稳定的 order_by，
    分页可能重复返回同一条、或跳过某一条。
    """
    docs = await _seed(db_session, 5)
    repo = DocumentRepository(db_session)

    collected: list[int] = []
    for offset in range(0, 5, 2):
        page = await repo.list_all(limit=2, offset=offset)
        collected.extend(d.id for d in page)

    assert collected == [d.id for d in docs]
    assert len(set(collected)) == len(collected), "分页出现重复"


# ---------------------------------------------------------------------------
# update_status
# ---------------------------------------------------------------------------
async def test_update_status_returns_true_for_existing(
    db_session: AsyncSession,
) -> None:
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    assert await repo.update_status(docs[0].id, DocumentStatus.READY) is True


async def test_update_status_returns_false_for_missing(
    db_session: AsyncSession,
) -> None:
    """文档不存在时返回 False（rowcount == 0），而不是静默成功。"""
    repo = DocumentRepository(db_session)

    assert await repo.update_status(999_999, DocumentStatus.READY) is False


async def test_update_status_persists_status(db_session: AsyncSession) -> None:
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    await repo.update_status(docs[0].id, DocumentStatus.EMBEDDING)
    await _reload(db_session, docs[0])

    assert docs[0].status == DocumentStatus.EMBEDDING


async def test_update_status_records_error_message(db_session: AsyncSession) -> None:
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    await repo.update_status(
        docs[0].id, DocumentStatus.FAILED, error_message="解析失败：不是有效 PDF"
    )
    await _reload(db_session, docs[0])

    assert docs[0].status == DocumentStatus.FAILED
    assert docs[0].error_message == "解析失败：不是有效 PDF"


async def test_update_status_clears_error_message_on_success(
    db_session: AsyncSession,
) -> None:
    """从 FAILED 恢复成功后，旧的错误信息必须被清掉。

    否则前端会看到一个 READY 的文档还挂着错误原因，非常困惑。
    """
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)
    await repo.update_status(
        docs[0].id, DocumentStatus.FAILED, error_message="boom"
    )

    await repo.update_status(docs[0].id, DocumentStatus.READY)
    await _reload(db_session, docs[0])

    assert docs[0].status == DocumentStatus.READY
    assert docs[0].error_message is None


async def test_update_status_refreshes_updated_at(db_session: AsyncSession) -> None:
    """updated_at 必须自动刷新（列上有 onupdate，不需要手写）。"""
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)
    await _reload(db_session, docs[0])
    before = docs[0].updated_at

    await asyncio.sleep(0.02)
    await repo.update_status(docs[0].id, DocumentStatus.PARSING)
    await _reload(db_session, docs[0])

    assert docs[0].updated_at > before


async def test_update_status_keeps_created_at(db_session: AsyncSession) -> None:
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)
    await _reload(db_session, docs[0])
    before = docs[0].created_at

    await repo.update_status(docs[0].id, DocumentStatus.READY)
    await _reload(db_session, docs[0])

    assert docs[0].created_at == before


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------
async def test_delete_returns_true_for_existing(db_session: AsyncSession) -> None:
    docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    assert await repo.delete(docs[0].id) is True


async def test_delete_returns_false_for_missing(db_session: AsyncSession) -> None:
    repo = DocumentRepository(db_session)

    assert await repo.delete(999_999) is False


async def test_delete_removes_only_the_target(db_session: AsyncSession) -> None:
    """只删目标记录，其他文档必须完好。

    回归防护：where 条件写错（例如漏了 .where()）会删掉全表，
    而且返回的 rowcount 还是「成功」的。
    """
    docs = await _seed(db_session, 3)
    repo = DocumentRepository(db_session)

    await repo.delete(docs[1].id)

    remaining = await repo.list_all(limit=10, offset=0)
    assert len(remaining) == 2
    assert docs[1].id not in {d.id for d in remaining}


async def test_delete_does_not_touch_users(db_session: AsyncSession) -> None:
    """删除文档不能影响用户表（表名写错会删错表）。"""
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)
    doc = await repo.create(
        filename="a.pdf", stored_path="p", content_type="t",
        size_bytes=1, checksum=uuid4().hex, uploaded_by=user.id,
    )

    await repo.delete(doc.id)

    result = await db_session.execute(select(User).where(User.id == user.id))
    assert result.scalar_one_or_none() is not None
