"""DocumentRepository 的测试。

重点覆盖：
    1. 分页：3 条数据必须返回 3 条（钉死「limit=True 变成 limit(1)」那个 bug）
    2. update_status：存在/不存在返回 True/False，error_message 清空语义
    3. delete：只删目标记录，返回是否真的删掉
    4. create：同一项目内 checksum 冲突转成 DuplicateDocumentError
    5. **项目作用域**：list_by_project / get_by_checksum / get_owned
       都必须只认自己那个项目 —— 这是多租户隔离的数据层保证
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DuplicateDocumentError
from app.models.document import Document, DocumentStatus
from app.models.project import Project
from app.models.user import User
from app.repositories.document_repository import DocumentRepository
from tests.helpers import make_project, make_user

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
    return await make_user(db_session)


async def _make_project(db_session: AsyncSession, user: User | None = None) -> Project:
    return await make_project(db_session, user)


async def _seed(
    db_session: AsyncSession, count: int, *, project: Project | None = None
) -> tuple[Project, list[Document]]:
    """在某个项目里插入 count 个文档，返回 (项目, 文档列表)。

    ⚠️ 返回值带上 project 是必须的：所有读取方法现在都要求 project_id，
    测试不能再「只拿文档列表」—— 那样每个测试都要自己再造一遍项目。
    """
    proj = project or await _make_project(db_session)
    repo = DocumentRepository(db_session)
    docs = []
    for i in range(count):
        docs.append(
            await repo.create(
                project_id=proj.id,
                filename=f"file{i}.pdf",
                stored_path=f"uploads/{uuid4().hex}.pdf",
                content_type="application/pdf",
                size_bytes=100 + i,
                checksum=uuid4().hex,
                uploaded_by=proj.user_id,
            )
        )
    return proj, docs


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------
async def test_create_returns_persisted_document(db_session: AsyncSession) -> None:
    _, docs = await _seed(db_session, 1)

    assert docs[0].id is not None
    assert docs[0].status == DocumentStatus.PENDING
    assert docs[0].chunk_count == 0


async def test_create_with_duplicate_checksum_raises(db_session: AsyncSession) -> None:
    """**同一项目内** checksum 唯一约束冲突要转成 DuplicateDocumentError。

    注意：这不是「用户操作错误」，而是「文件已上传过」的正常场景。
    转成业务异常后，service 层可以捕获它并返回已存在的那条记录。
    """
    project = await _make_project(db_session)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex
    await repo.create(
        project_id=project.id, filename="a.pdf", stored_path="p1",
        content_type="t", size_bytes=1, checksum=checksum,
        uploaded_by=project.user_id,
    )

    with pytest.raises(DuplicateDocumentError):
        await repo.create(
            project_id=project.id, filename="b.pdf", stored_path="p2",
            content_type="t", size_bytes=1, checksum=checksum,
            uploaded_by=project.user_id,
        )


async def test_same_checksum_in_two_projects_is_allowed(
    db_session: AsyncSession,
) -> None:
    """同一份文件在两个项目里各存一份 —— 隔离的核心保证。

    如果这里抛 DuplicateDocumentError，说明唯一约束又变回全局了，
    后果是「用户把同一份 PDF 传进第二个项目时，界面显示成功，
    但那个项目里什么都没有」。
    """
    user = await _make_user(db_session)
    project_a = await _make_project(db_session, user)
    project_b = await _make_project(db_session, user)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex

    a = await repo.create(
        project_id=project_a.id, filename="手册.pdf", stored_path="pa",
        content_type="application/pdf", size_bytes=1, checksum=checksum,
        uploaded_by=user.id,
    )
    b = await repo.create(
        project_id=project_b.id, filename="手册.pdf", stored_path="pb",
        content_type="application/pdf", size_bytes=1, checksum=checksum,
        uploaded_by=user.id,
    )

    assert a.id != b.id
    assert a.project_id == project_a.id
    assert b.project_id == project_b.id


async def test_create_rolls_back_after_conflict(db_session: AsyncSession) -> None:
    """冲突后 session 必须可用（说明确实 rollback 了）。

    若不 rollback，后续任何查询都会抛 PendingRollbackError ——
    上传接口在去重场景下会连环失败。
    """
    project = await _make_project(db_session)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex

    # ⚠️ 先把 id 取出来存成普通 int。
    #    `rollback()` 会让 session 里的所有对象过期，之后再访问
    #    `project.id` 会触发一次**同步**的惰性加载 —— 在异步会话里
    #    直接抛 MissingGreenlet，而报错位置看起来和断言毫无关系。
    project_id = project.id
    owner_id = project.user_id

    await repo.create(
        project_id=project_id, filename="a.pdf", stored_path="p1",
        content_type="t", size_bytes=1, checksum=checksum,
        uploaded_by=owner_id,
    )
    with pytest.raises(DuplicateDocumentError):
        await repo.create(
            project_id=project_id, filename="b.pdf", stored_path="p2",
            content_type="t", size_bytes=1, checksum=checksum,
            uploaded_by=owner_id,
        )

    # session 仍可用
    assert await repo.get_by_checksum(project_id, checksum) is not None


async def test_duplicate_filename_is_allowed(db_session: AsyncSession) -> None:
    """文件名可以重复 —— 唯一的是 (项目, checksum)，不是 filename。"""
    project = await _make_project(db_session)
    repo = DocumentRepository(db_session)

    a = await repo.create(
        project_id=project.id, filename="same.pdf", stored_path="p1",
        content_type="t", size_bytes=1, checksum=uuid4().hex,
        uploaded_by=project.user_id,
    )
    b = await repo.create(
        project_id=project.id, filename="same.pdf", stored_path="p2",
        content_type="t", size_bytes=1, checksum=uuid4().hex,
        uploaded_by=project.user_id,
    )

    assert a.id != b.id


# ---------------------------------------------------------------------------
# get_by_checksum / get_by_id
# ---------------------------------------------------------------------------
async def test_get_by_checksum_returns_the_document(db_session: AsyncSession) -> None:
    project = await _make_project(db_session)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex
    created = await repo.create(
        project_id=project.id, filename="a.pdf", stored_path="p",
        content_type="t", size_bytes=1, checksum=checksum,
        uploaded_by=project.user_id,
    )

    found = await repo.get_by_checksum(project.id, checksum)

    assert found is not None
    assert found.id == created.id


async def test_get_by_checksum_is_project_scoped(db_session: AsyncSession) -> None:
    """去重查询必须按项目隔离。

    ⚠️ 这条测试防的是「隔离被击穿」的具体方式：
       如果 get_by_checksum 不带 project_id，用户把文件传进项目 B 时
       会命中项目 A 的记录 → 返回 200 + 项目 A 的文档 → 项目 B 里没有文件。
       界面显示成功，用户完全察觉不到。
    """
    user = await _make_user(db_session)
    project_a = await _make_project(db_session, user)
    project_b = await _make_project(db_session, user)
    repo = DocumentRepository(db_session)
    checksum = uuid4().hex

    await repo.create(
        project_id=project_a.id, filename="手册.pdf", stored_path="pa",
        content_type="t", size_bytes=1, checksum=checksum, uploaded_by=user.id,
    )

    # 项目 A 里能查到
    assert await repo.get_by_checksum(project_a.id, checksum) is not None
    # 项目 B 里**查不到** —— 所以 B 会真的新建一条记录
    assert await repo.get_by_checksum(project_b.id, checksum) is None


async def test_get_by_checksum_returns_none_when_missing(
    db_session: AsyncSession,
) -> None:
    project = await _make_project(db_session)
    repo = DocumentRepository(db_session)

    assert await repo.get_by_checksum(project.id, "does-not-exist") is None


async def test_get_by_id_returns_none_when_missing(db_session: AsyncSession) -> None:
    repo = DocumentRepository(db_session)

    assert await repo.get_by_id(999_999) is None


# ---------------------------------------------------------------------------
# get_owned —— 越权判断的唯一入口
# ---------------------------------------------------------------------------
async def test_get_owned_returns_document_for_owner(db_session: AsyncSession) -> None:
    project, docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    found = await repo.get_owned(docs[0].id, project.user_id)

    assert found is not None
    assert found.id == docs[0].id


async def test_get_owned_returns_none_for_another_user(
    db_session: AsyncSession,
) -> None:
    """别人的文档必须查不到。

    ⚠️ 这是当前代码里**真实存在的漏洞**的回归防护：
       改造前 uploaded_by 写了但从来没被读过 ——
       列表、查看、删除三个接口都不校验归属，
       用户 A 只要猜到 id 就能操作 B 的文档。
    """
    project, docs = await _seed(db_session, 1)
    other = await _make_user(db_session)
    repo = DocumentRepository(db_session)

    assert await repo.get_owned(docs[0].id, other.id) is None


async def test_get_owned_returns_none_when_missing(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    repo = DocumentRepository(db_session)

    assert await repo.get_owned(999_999, user.id) is None


# ---------------------------------------------------------------------------
# list_by_project —— 分页边界（重点）
# ---------------------------------------------------------------------------
async def test_list_by_project_returns_all_when_limit_is_large(
    db_session: AsyncSession,
) -> None:
    """3 条数据必须返回 3 条。

    回归防护：曾经写成 `.limit(limit=True).offset(offset=True)`。
    `limit=` 是**方法的关键字参数**不是变量，而 True 在 Python 里等于 1，
    于是等价于 `.limit(1).offset(1)` —— 3 条数据只返回第 2 条，
    **不报任何错**。这类静默错误比崩溃危险得多。
    """
    project, _ = await _seed(db_session, 3)
    repo = DocumentRepository(db_session)

    result = await repo.list_by_project(project.id, limit=100, offset=0)

    assert len(result) == 3


async def test_list_by_project_only_returns_that_project(
    db_session: AsyncSession,
) -> None:
    """列表必须按项目隔离 —— 这是「两个项目互不干扰」最直接的断言。

    ⚠️ 两个项目**故意属于同一个用户**：
       这样才能证明过滤条件是 project_id，而不是 user_id。
       如果只测「两个用户各自的文档」，「按 user_id 过滤」也能通过，
       而那恰好是错的 —— 同一个人的两个项目之间也必须互不可见。
    """
    user = await _make_user(db_session)
    project_a = await _make_project(db_session, user)
    project_b = await _make_project(db_session, user)
    _, docs_a = await _seed(db_session, 2, project=project_a)
    _, docs_b = await _seed(db_session, 3, project=project_b)
    repo = DocumentRepository(db_session)

    listed_a = await repo.list_by_project(project_a.id, limit=100, offset=0)
    listed_b = await repo.list_by_project(project_b.id, limit=100, offset=0)

    assert {d.id for d in listed_a} == {d.id for d in docs_a}
    assert {d.id for d in listed_b} == {d.id for d in docs_b}
    assert not ({d.id for d in listed_a} & {d.id for d in listed_b})


async def test_list_by_project_respects_limit(db_session: AsyncSession) -> None:
    project, _ = await _seed(db_session, 5)
    repo = DocumentRepository(db_session)

    assert len(await repo.list_by_project(project.id, limit=2, offset=0)) == 2


async def test_list_by_project_respects_offset(db_session: AsyncSession) -> None:
    project, docs = await _seed(db_session, 5)
    repo = DocumentRepository(db_session)

    page = await repo.list_by_project(project.id, limit=10, offset=2)

    assert len(page) == 3
    assert page[0].id == docs[2].id


async def test_list_by_project_offset_past_end_returns_empty(
    db_session: AsyncSession,
) -> None:
    project, _ = await _seed(db_session, 3)
    repo = DocumentRepository(db_session)

    assert await repo.list_by_project(project.id, limit=10, offset=99) == []


async def test_list_by_project_is_ordered_by_id(db_session: AsyncSession) -> None:
    """必须按 id 升序 —— 排序不稳定会导致分页漏数据或重复。"""
    project, docs = await _seed(db_session, 4)
    repo = DocumentRepository(db_session)

    result = await repo.list_by_project(project.id, limit=10, offset=0)

    assert [d.id for d in result] == sorted(d.id for d in docs)


async def test_pagination_pages_do_not_overlap_or_skip(
    db_session: AsyncSession,
) -> None:
    """逐页取完，应不重不漏地覆盖全部数据。

    这是排序稳定性的真正考验：若没有稳定的 order_by，
    分页可能重复返回同一条、或跳过某一条。
    """
    project, docs = await _seed(db_session, 5)
    repo = DocumentRepository(db_session)

    collected: list[int] = []
    for offset in range(0, 5, 2):
        page = await repo.list_by_project(project.id, limit=2, offset=offset)
        collected.extend(d.id for d in page)

    assert collected == [d.id for d in docs]
    assert len(set(collected)) == len(collected), "分页出现重复"


async def test_list_all_in_project_returns_everything(
    db_session: AsyncSession,
) -> None:
    """删项目要用它取全部文档 —— 分页取会漏，漏掉的就成了孤儿向量。"""
    project, docs = await _seed(db_session, 7)
    repo = DocumentRepository(db_session)

    result = await repo.list_all_in_project(project.id)

    assert len(result) == 7
    assert [d.id for d in result] == sorted(d.id for d in docs)


# ---------------------------------------------------------------------------
# update_status
# ---------------------------------------------------------------------------
async def test_update_status_returns_true_for_existing(
    db_session: AsyncSession,
) -> None:
    _, docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    assert await repo.update_status(docs[0].id, DocumentStatus.READY) is True


async def test_update_status_returns_false_for_missing(
    db_session: AsyncSession,
) -> None:
    """文档不存在时返回 False（rowcount == 0），而不是静默成功。"""
    repo = DocumentRepository(db_session)

    assert await repo.update_status(999_999, DocumentStatus.READY) is False


async def test_update_status_persists_status(db_session: AsyncSession) -> None:
    _, docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    await repo.update_status(docs[0].id, DocumentStatus.EMBEDDING)
    await _reload(db_session, docs[0])

    assert docs[0].status == DocumentStatus.EMBEDDING


async def test_update_status_records_error_message(db_session: AsyncSession) -> None:
    _, docs = await _seed(db_session, 1)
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
    _, docs = await _seed(db_session, 1)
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
    _, docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)
    await _reload(db_session, docs[0])
    before = docs[0].updated_at

    await asyncio.sleep(0.02)
    await repo.update_status(docs[0].id, DocumentStatus.PARSING)
    await _reload(db_session, docs[0])

    assert docs[0].updated_at > before


async def test_update_status_keeps_created_at(db_session: AsyncSession) -> None:
    _, docs = await _seed(db_session, 1)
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
    _, docs = await _seed(db_session, 1)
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
    project, docs = await _seed(db_session, 3)
    repo = DocumentRepository(db_session)

    await repo.delete(docs[1].id)

    remaining = await repo.list_by_project(project.id, limit=10, offset=0)
    assert len(remaining) == 2
    assert docs[1].id not in {d.id for d in remaining}


async def test_delete_does_not_touch_users(db_session: AsyncSession) -> None:
    """删除文档不能影响用户表（表名写错会删错表）。"""
    project, docs = await _seed(db_session, 1)
    repo = DocumentRepository(db_session)

    await repo.delete(docs[0].id)

    result = await db_session.execute(select(User).where(User.id == project.user_id))
    assert result.scalar_one_or_none() is not None
