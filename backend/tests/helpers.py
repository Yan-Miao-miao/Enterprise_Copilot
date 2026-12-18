"""测试用的公共构造助手。

============= 为什么单独一个文件 =============

引入 `projects` 之后，「造一条文档」变成了「造用户 → 造项目 → 造文档」。
如果每个测试文件各写一遍，就有 5 份几乎相同的代码，而它们迟早漂移 ——
某个文件忘了设 project_id，测试会以 `NOT NULL constraint failed`
的形式失败，但失败原因看起来像「模型写错了」，而不是「助手过期了」。

放在这里，改一次就全改到了。

📌 用法（tests 是包，backend/ 在 sys.path 里）：
    from tests.helpers import make_document, make_project, make_user
"""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.document import Document
from app.models.project import Project
from app.models.user import User

# 长度 60，模拟真实 bcrypt 哈希（这里不测密码逻辑，只求满足必填约束）
VALID_HASH = "$2b$12$" + "x" * 53


async def make_user(
    db_session: AsyncSession, username: str | None = None
) -> User:
    """建一个用户。

    默认用户名带随机后缀，避免多个测试之间撞唯一约束。
    """
    user = User(username=username or f"u_{uuid4().hex[:8]}", password_hash=VALID_HASH)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def make_project(
    db_session: AsyncSession,
    user: User | None = None,
    *,
    name: str = "测试项目",
) -> Project:
    """建一个项目。不传 user 就顺手建一个。"""
    owner = user or await make_user(db_session)
    project = Project(user_id=owner.id, name=name)
    db_session.add(project)
    await db_session.commit()
    await db_session.refresh(project)
    return project


async def make_conversation(
    db_session: AsyncSession,
    project: Project | None = None,
    *,
    title: str = "测试会话",
) -> Conversation:
    """建一个会话（挂在某个项目下）。

    引入 `conversations.project_id` 之后（P3），会话和文档一样
    必须先有项目。不传 project 就顺手造一个。
    """
    proj = project or await make_project(db_session)
    conv = Conversation(
        user_id=proj.user_id, project_id=proj.id, title=title
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)
    return conv


async def make_document(    db_session: AsyncSession,
    project: Project | None = None,
    *,
    user: User | None = None,
    **overrides: object,
) -> Document:
    """建一条文档记录。

    默认值都合法，overrides 用于让各测试只覆盖自己关心的字段。
    checksum 默认随机，保证多次调用不会撞 (project_id, checksum) 唯一约束。

    ⚠️ 这里刻意让 `project` 和 `user` 可以只传一个：
        大多数测试只关心「文档属于某个项目」，不关心那个项目的属主是谁。
        强行要求两个都传，会让测试代码里充满与断言无关的噪音。
    """
    if project is None:
        project = await make_project(db_session, user)

    fields: dict[str, object] = {
        "project_id": project.id,
        "filename": "report.pdf",
        "stored_path": f"data/uploads/2026/09/{uuid4().hex}.pdf",
        "content_type": "application/pdf",
        "size_bytes": 1024,
        "checksum": uuid4().hex,
        "uploaded_by": project.user_id,
    }
    fields.update(overrides)

    doc = Document(**fields)  # type: ignore[arg-type]
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)
    return doc
