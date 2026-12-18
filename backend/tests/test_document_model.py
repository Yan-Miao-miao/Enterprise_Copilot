"""Document 模型的行为测试。

这些测试锁定「表设计意图」：字段约束、默认值、状态枚举、时间戳行为。
以后有人改模型时不小心破坏这些约定，测试会立刻失败。

重点覆盖：
    1. 默认值：新文档是 PENDING、chunk_count=0
    2. 状态枚举：五个值都能存读，且 StrEnum 可直接与字符串比较
    3. 唯一约束：checksum 唯一（去重的基础）、filename 可重复
    4. 外键：uploaded_by 必须指向真实用户
    5. repr：能区分不同文档（不是固定字符串）
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document, DocumentStatus
from app.models.project import Project
from app.models.user import User
from tests.helpers import make_document, make_project, make_user

# 长度 60，模拟真实 bcrypt 哈希（这里不测密码逻辑，只求满足必填约束）
VALID_HASH = "$2b$12$" + "x" * 53


async def _make_user(db_session: AsyncSession, username: str | None = None) -> User:
    """建一个用户供 uploaded_by 外键使用。

    默认用户名带随机后缀，避免多个测试之间撞唯一约束。
    """
    return await make_user(db_session, username)


async def _make_project(db_session: AsyncSession, user: User | None = None) -> Project:
    return await make_project(db_session, user)


async def _make_document(db_session: AsyncSession, **overrides: object) -> Document:
    """建一个文档记录。

    默认值都合法，overrides 用于让各测试只覆盖自己关心的字段。
    checksum 默认随机，保证多次调用不会撞 (project_id, checksum) 唯一约束。

    支持 `_user=` 和 `_project=` 两个特殊参数（不进 Document 字段）：
    想验证「同一项目内 checksum 唯一」或「不同项目可以重复」时要用到。
    """
    user = overrides.pop("_user", None)
    project = overrides.pop("_project", None)
    return await make_document(
        db_session, project, user=user, **overrides  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------
async def test_defaults_are_applied(db_session: AsyncSession) -> None:
    """只填必填字段时，status 应为 PENDING、chunk_count 应为 0。"""
    doc = await _make_document(db_session)

    assert doc.id is not None
    assert doc.status == DocumentStatus.PENDING
    assert doc.chunk_count == 0
    assert doc.error_message is None


async def test_status_enum_is_str_compatible(db_session: AsyncSession) -> None:
    """StrEnum 成员必须能直接当字符串用。

    这是选 StrEnum 而非 (str, Enum) 的理由：后者 f-string 出来是
    "DocumentStatus.PENDING"，存进数据库会变成一列看不懂的值。
    """
    doc = await _make_document(db_session)

    assert DocumentStatus.PENDING == "pending"
    assert f"{DocumentStatus.PENDING}" == "pending"
    assert str(DocumentStatus.PENDING) == "pending"


async def test_default_status_is_stored_as_plain_string(db_session: AsyncSession) -> None:
    """数据库里存的必须是 "pending"，而不是 "DocumentStatus.PENDING"。"""
    doc = await _make_document(db_session)

    result = await db_session.execute(
        text("SELECT status FROM documents WHERE id = :id"), {"id": doc.id}
    )
    assert result.scalar_one() == "pending"


# ---------------------------------------------------------------------------
# 状态枚举
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", list(DocumentStatus))
async def test_every_status_value_roundtrips(
    db_session: AsyncSession, status: DocumentStatus
) -> None:
    """五个状态值都能存进去、原样读出来。"""
    doc = await _make_document(db_session, status=status)

    result = await db_session.execute(select(Document).where(Document.id == doc.id))
    stored = result.scalar_one()

    assert stored.status == status
    assert stored.status == status.value


async def test_all_status_values_are_distinct() -> None:
    """五个状态不能有重复取值（复制粘贴时很容易撞车）。"""
    values = [s.value for s in DocumentStatus]

    assert len(values) == len(set(values)) == 5


# ---------------------------------------------------------------------------
# 时间戳
# ---------------------------------------------------------------------------
async def test_timestamps_are_set_on_insert(db_session: AsyncSession) -> None:
    doc = await _make_document(db_session)

    assert doc.created_at is not None
    assert doc.updated_at is not None


async def test_updated_at_changes_but_created_at_does_not(
    db_session: AsyncSession,
) -> None:
    """修改记录时 updated_at 刷新，created_at 保持不变。

    这是 default / onupdate 的核心区别：
      default  -> 只在 INSERT 时生效
      onupdate -> 只在 UPDATE 时生效

    回归防护：这个字段曾经被拼写成 uodated_at，导致列名错误。
    """
    doc = await _make_document(db_session)
    created_before = doc.created_at
    updated_before = doc.updated_at

    await asyncio.sleep(0.02)
    doc.status = DocumentStatus.READY
    await db_session.commit()
    await db_session.refresh(doc)

    assert doc.created_at == created_before, "created_at 不应随修改而变化"
    assert doc.updated_at > updated_before, "updated_at 应自动刷新"


async def test_updated_at_column_is_named_correctly(db_session: AsyncSession) -> None:
    """列名必须叫 updated_at。

    回归防护：曾经拼写成 uodated_at，列名跟着错，
    任何引用 Document.updated_at 的代码都会 AttributeError。
    """
    column_names = {c.name for c in Document.__table__.columns}

    assert "updated_at" in column_names
    assert "uodated_at" not in column_names
    assert hasattr(Document, "updated_at")


# ---------------------------------------------------------------------------
# 唯一约束
# ---------------------------------------------------------------------------
async def test_checksum_must_be_unique_within_a_project(
    db_session: AsyncSession,
) -> None:
    """同一个项目里，同一个 checksum 不能插入两次 —— 这是去重机制的基础。"""
    user = await _make_user(db_session)
    project = await _make_project(db_session, user)
    checksum = uuid4().hex
    await _make_document(db_session, checksum=checksum, _user=user, _project=project)

    db_session.add(
        Document(
            project_id=project.id,
            filename="copy.pdf",
            stored_path="data/uploads/2026/09/other.pdf",
            content_type="application/pdf",
            size_bytes=1024,
            checksum=checksum,  # 重复
            uploaded_by=user.id,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_same_checksum_is_allowed_across_projects(
    db_session: AsyncSession,
) -> None:
    """同一份文件可以同时存在于**两个不同项目**里。

    ⚠️ 这是项目隔离的核心断言，不是可有可无的边界。

    如果 checksum 保持全表唯一，用户把《员工手册.pdf》传进项目 B 时
    会命中项目 A 那条记录，直接返回「文件已存在」——
    项目 B 里**什么都没有**，但界面显示上传成功。
    这是隔离被击穿的方式，而且不报错。

    所以唯一约束必须是 (project_id, checksum) 联合唯一。
    """
    user = await _make_user(db_session)
    project_a = await _make_project(db_session, user)
    project_b = await _make_project(db_session, user)

    checksum = uuid4().hex
    doc_a = await _make_document(db_session, checksum=checksum, _project=project_a)
    doc_b = await _make_document(db_session, checksum=checksum, _project=project_b)

    assert doc_a.id != doc_b.id
    assert doc_a.project_id != doc_b.project_id
    # 两份记录各自属于各自的项目，删一个不影响另一个
    assert doc_a.project_id == project_a.id
    assert doc_b.project_id == project_b.id


async def test_duplicate_filename_is_allowed(db_session: AsyncSession) -> None:
    """文件名可以重复 —— 不同用户传同名文件是完全正常的。

    真正保证唯一性的是 checksum（内容）和 stored_path（磁盘位置），
    不是 filename。如果误给 filename 加了 unique，第二个用户就传不上来。
    """
    first = await _make_document(db_session, filename="report.pdf")
    second = await _make_document(db_session, filename="report.pdf")

    assert first.id != second.id
    assert first.stored_path != second.stored_path


async def test_duplicate_stored_path_is_allowed_by_schema(
    db_session: AsyncSession,
) -> None:
    """stored_path 在 schema 层没有唯一约束。

    这是**记录当前状态**而非认可它：路径由 uuid4 生成，实际上不会撞，
    所以没加约束。但如果将来改成按文件名生成路径，这里必须补唯一约束，
    否则会静默覆盖别人的文件。
    """
    path = f"data/uploads/2026/09/{uuid4().hex}.pdf"
    await _make_document(db_session, stored_path=path)
    second = await _make_document(db_session, stored_path=path)

    assert second.id is not None  # 未报错，说明没有唯一约束


# ---------------------------------------------------------------------------
# 外键
# ---------------------------------------------------------------------------
async def test_foreign_keys_pragma_is_enabled(db_session: AsyncSession) -> None:
    """外键约束必须处于开启状态。

    SQLite 默认 `PRAGMA foreign_keys=OFF`，此时模型里的 ForeignKey
    只是一句文档说明、不产生任何约束。而 MySQL **默认强制**外键 ——
    两边不一致会导致「测试全绿，Sprint 5 换 MySQL 后突然大面积报错」，
    而且那时面对的是积累了几个月脏数据。

    所以 core/db.py 用事件监听显式开启（应用引擎与测试引擎都要），
    本测试锁定该行为，防止有人误删。
    """
    result = await db_session.execute(text("PRAGMA foreign_keys"))

    assert result.scalar_one() == 1, "外键约束被关闭了 —— 见 core/db.py 的说明"


async def test_uploaded_by_must_reference_existing_user(
    db_session: AsyncSession,
) -> None:
    """外键约束：不能给不存在的用户挂文档。

    回归防护：SQLite 默认不启用外键，这个测试最初是失败的
    （插入 uploaded_by=999999 竟然成功）。修复方式是 core/db.py 里
    的 enable_sqlite_foreign_keys()。
    """
    db_session.add(
        Document(
            project_id=(await _make_project(db_session)).id,
            filename="orphan.pdf",
            stored_path=f"data/uploads/2026/09/{uuid4().hex}.pdf",
            content_type="application/pdf",
            size_bytes=1,
            checksum=uuid4().hex,
            uploaded_by=999_999,  # 不存在的用户
        )
    )

    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


# ---------------------------------------------------------------------------
# error_message
# ---------------------------------------------------------------------------
async def test_error_message_holds_long_text(db_session: AsyncSession) -> None:
    """error_message 必须是 Text 而非 String(255)。

    异常堆栈很容易超过 255 字符；用 String 会被静默截断，
    导致「失败原因」只看到前半句，排查时最关键的部分丢了。
    """
    long_reason = "Traceback: " + "x" * 2000
    doc = await _make_document(
        db_session, status=DocumentStatus.FAILED, error_message=long_reason
    )

    result = await db_session.execute(select(Document).where(Document.id == doc.id))
    stored = result.scalar_one().error_message

    assert stored == long_reason
    assert len(stored) == len(long_reason), "不应被截断"


# ---------------------------------------------------------------------------
# repr
# ---------------------------------------------------------------------------
async def test_repr_distinguishes_documents(db_session: AsyncSession) -> None:
    """repr 必须能区分不同文档。

    回归防护：曾经把示例格式当字面量返回
    （`return f"<Document id=1 name='a.pdf' status=pending>"`），
    结果所有文档打印出来一模一样，日志里完全无法定位问题。
    """
    first = await _make_document(db_session, filename="first.pdf")
    second = await _make_document(db_session, filename="second.docx")

    assert repr(first) != repr(second)


async def test_repr_contains_identity_fields(db_session: AsyncSession) -> None:
    """repr 里要能看到 id、文件名和状态。"""
    doc = await _make_document(db_session, filename="visible.pdf")
    rendered = repr(doc)

    assert str(doc.id) in rendered
    assert "visible.pdf" in rendered
    assert str(doc.status) in rendered
