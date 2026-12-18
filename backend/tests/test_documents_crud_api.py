"""文档 CRUD 接口的测试（列表 / 查询 / 删除 / 重试）。

上传接口的测试在 test_documents_api.py，这里只管 Step 2.11 新增的四个端点。

重点覆盖：
    1. 删除顺序必须是「向量 -> 文件 -> 记录」（钉死调用顺序）
    2. 删除要三样都清掉，不能只删数据库记录
    3. 只有 FAILED 状态可以重试，其他状态 409
    4. 分页参数与 limit 上限
    5. 删除文件失败**不应阻止**记录删除（文件是惰性的，只要记日志）
    6. **项目隔离**：别人的文档一律 404，看不到也删不掉

⚠️ 多租户改造后，测试的构造顺序变了：
    必须先 `_auth()` 登录（注册时会自动建一个默认项目），
    再往**那个项目**里放文档 —— 否则接口按项目过滤，一条也查不到。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.document_service as service_module
from app.models.document import Document, DocumentStatus
from app.models.project import Project
from app.models.user import User
from app.repositories.document_repository import DocumentRepository

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
DOCS_URL = "/api/v1/documents"
PASSWORD = "MyP@ssw0rd!2024"


# ---------------------------------------------------------------------------
# 打桩：记录删除时各步骤的调用顺序
# ---------------------------------------------------------------------------
class RecordingStore:
    def __init__(self, timeline: list[str], *, fail: bool = False) -> None:
        self.timeline = timeline
        self.fail = fail

    async def delete_by_document(self, document_id: int) -> None:
        self.timeline.append(f"vector:{document_id}")
        if self.fail:
            raise RuntimeError("向量库连接超时")


@pytest.fixture
def timeline(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """把「删向量 / 删文件 / 删记录」三步记进**同一条时间线**。

    ⚠️ 三个独立列表是测不出顺序的 —— 它们之间没有相对位置信息。
    必须放进同一个列表，才能验证「向量 -> 文件 -> 记录」这个顺序本身。
    （和 test_pipeline.py 里验证状态写入交错顺序是同一个道理。）
    """
    events: list[str] = []

    class RecordingRepo(DocumentRepository):
        def __init__(self, db: AsyncSession) -> None:
            super().__init__(db)

        async def delete(self, document_id: int) -> bool:
            events.append(f"record:{document_id}")
            return await super().delete(document_id)

    def fake_delete_file(rel_path: str) -> bool:
        events.append(f"file:{rel_path}")
        return True

    monkeypatch.setattr(service_module, "DocumentRepository", RecordingRepo)
    monkeypatch.setattr(service_module, "delete_stored_file", fake_delete_file)
    return events


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, timeline: list[str]) -> RecordingStore:
    s = RecordingStore(timeline)
    monkeypatch.setattr(service_module, "get_vector_store", lambda: s)
    return s


async def _auth(client: AsyncClient, username: str = "crud") -> dict[str, str]:
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _default_project(
    db_session: AsyncSession, username: str = "crud"
) -> Project:
    """取某个用户的默认项目（最早创建的那个）。

    注册流程会自动建它，所以 `_auth()` 之后一定存在。
    文档必须挂在这个项目里，接口才看得到 —— 这正是隔离的表现。
    """
    user = (
        await db_session.execute(select(User).where(User.username == username))
    ).scalar_one()
    project = (
        await db_session.execute(
            select(Project).where(Project.user_id == user.id).order_by(Project.id)
        )
    ).scalars().first()
    assert project is not None, "注册后应当自动创建默认项目"
    return project


async def _make_document(
    db_session: AsyncSession,
    project: Project | None = None,
    *,
    status: str = DocumentStatus.READY,
    **overrides: Any,
) -> Document:
    """建一条文档。

    不传 project 时会自己造一个（连同用户）—— 给「不需要登录也能构造数据」
    的负向用例用（例如未认证访问时，数据是否会被改动）。
    """
    if project is None:
        user = User(username=f"owner_{id(overrides)}", password_hash="x" * 60)
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)
        project = Project(user_id=user.id, name="测试项目")
        db_session.add(project)
        await db_session.commit()
        await db_session.refresh(project)

    fields: dict[str, Any] = {
        "project_id": project.id,
        "filename": "制度.txt",
        "stored_path": "2026/09/abc.txt",
        "content_type": "text/plain",
        "size_bytes": 10,
        "checksum": ("c" * 64),
        "uploaded_by": project.user_id,
        "status": status,
    }
    fields.update(overrides)
    doc = Document(**fields)
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)
    return doc


# ---------------------------------------------------------------------------
# GET /documents（列表）
# ---------------------------------------------------------------------------
async def test_list_documents(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _auth(client)
    project = await _default_project(db_session)
    await _make_document(db_session, project, checksum="a" * 64)
    await _make_document(db_session, project, checksum="b" * 64)

    resp = await client.get(DOCS_URL, headers=headers)

    assert resp.status_code == 200
    assert len(resp.json()) == 2


async def test_list_respects_limit(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _auth(client)
    project = await _default_project(db_session)
    for i in range(3):
        await _make_document(db_session, project, checksum=f"{i}" * 64)

    resp = await client.get(f"{DOCS_URL}?limit=1", headers=headers)

    assert len(resp.json()) == 1


async def test_list_respects_offset(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _auth(client)
    project = await _default_project(db_session)
    docs = [
        await _make_document(db_session, project, checksum=f"{i}" * 64)
        for i in range(3)
    ]

    resp = await client.get(f"{DOCS_URL}?limit=10&offset=2", headers=headers)

    assert [d["id"] for d in resp.json()] == [docs[2].id]


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=-1", "offset=-1"])
async def test_list_rejects_invalid_pagination(
    client: AsyncClient, query: str
) -> None:
    """分页参数越界要被拒。

    limit 不设上限的话，前端传 limit=999999 会把全表读进内存。
    """
    headers = await _auth(client, f"pg_{query.replace('=', '_').replace('-', 'n')}")

    resp = await client.get(f"{DOCS_URL}?{query}", headers=headers)

    assert resp.status_code == 422, resp.text


async def test_list_never_exposes_stored_path(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _auth(client)
    project = await _default_project(db_session)
    await _make_document(db_session, project)

    resp = await client.get(DOCS_URL, headers=headers)

    assert "stored_path" not in resp.text


async def test_list_requires_auth(client: AsyncClient) -> None:
    assert (await client.get(DOCS_URL)).status_code == 401


async def test_list_only_shows_own_project_documents(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """列表只返回**自己项目**里的文档。

    ⚠️ 这条防的是改造前真实存在的漏洞：
       `uploaded_by` 写了但从来没被读过，列表接口无条件返回全部人的文档。
       单用户测试时完全看不出来，多人一用就是真问题。
    """
    headers = await _auth(client)
    mine = await _default_project(db_session)

    # 别人的项目 + 文档
    other_user = User(username="someone_else", password_hash="x" * 60)
    db_session.add(other_user)
    await db_session.commit()
    await db_session.refresh(other_user)
    other_project = Project(user_id=other_user.id, name="别人的项目")
    db_session.add(other_project)
    await db_session.commit()
    await db_session.refresh(other_project)

    await _make_document(db_session, mine, checksum="m" * 64)
    await _make_document(db_session, other_project, checksum="o" * 64)

    resp = await client.get(DOCS_URL, headers=headers)

    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["project_id"] == mine.id


# ---------------------------------------------------------------------------
# GET /documents/{id}
# ---------------------------------------------------------------------------
async def test_get_document(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project, status=DocumentStatus.PENDING)

    resp = await client.get(f"{DOCS_URL}/{doc.id}", headers=headers)

    assert resp.status_code == 200
    assert resp.json()["id"] == doc.id
    assert resp.json()["status"] == "pending"


async def test_get_missing_document_returns_404(client: AsyncClient) -> None:
    headers = await _auth(client)

    resp = await client.get(f"{DOCS_URL}/999999", headers=headers)

    assert resp.status_code == 404
    assert resp.json()["code"] == "DOCUMENT_NOT_FOUND"


async def test_get_document_requires_auth(client: AsyncClient) -> None:
    assert (await client.get(f"{DOCS_URL}/1")).status_code == 401


async def test_get_another_users_document_returns_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """别人的文档：**404，不是 403**。

    ⚠️ 403 等于确认「这个 id 存在」，攻击者可以据此枚举出系统里有哪些文档。
       统一 404 让「不存在」和「不是你的」无法区分 —— 与对话接口的既有约定一致。
    """
    headers = await _auth(client)

    other_user = User(username="intruder_target", password_hash="x" * 60)
    db_session.add(other_user)
    await db_session.commit()
    await db_session.refresh(other_user)
    other_project = Project(user_id=other_user.id, name="别人的项目")
    db_session.add(other_project)
    await db_session.commit()
    await db_session.refresh(other_project)
    doc = await _make_document(db_session, other_project)

    resp = await client.get(f"{DOCS_URL}/{doc.id}", headers=headers)

    assert resp.status_code == 404
    assert resp.json()["code"] == "DOCUMENT_NOT_FOUND"


# ---------------------------------------------------------------------------
# DELETE /documents/{id} —— 顺序是重点
# ---------------------------------------------------------------------------
async def test_delete_calls_in_correct_order(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore,
    timeline: list[str],
) -> None:
    """必须「先删向量 -> 再删文件 -> 最后删记录」。

    实测后果（顺序反了、且向量删除失败）：
        向量库里残留该文档的 chunk，检索仍会命中它，
        而按 document_id 回查数据库得到 None ——
        用户看到「明明删了还在被引用」，开发者完全无从排查。

    断言的是**完整时间线**，不是"三个都被调用了"。
    三个独立列表测不出顺序（它们之间没有相对位置信息）。
    """
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project)

    resp = await client.delete(f"{DOCS_URL}/{doc.id}", headers=headers)

    assert resp.status_code == 204
    assert timeline == [
        f"vector:{doc.id}",
        f"file:{doc.stored_path}",
        f"record:{doc.id}",
    ]


async def test_delete_removes_all_three(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore,
    timeline: list[str],
) -> None:
    """三样都要删：向量、磁盘文件、数据库记录。

    只删记录的话会留下"孤儿向量"（污染检索）和"孤儿文件"（占磁盘）。
    """
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project)

    await client.delete(f"{DOCS_URL}/{doc.id}", headers=headers)

    kinds = [e.split(":")[0] for e in timeline]
    assert kinds == ["vector", "file", "record"]
    assert (await db_session.execute(
        select(Document).where(Document.id == doc.id))).scalar_one_or_none() is None


async def test_delete_returns_204_without_body(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore,
    timeline: list[str],
) -> None:
    """DELETE 返回 204 且**不能有响应体**（HTTP 规范）。

    回归防护：声明 status_code=204 时若还带 response_model，FastAPI 在
    注册路由阶段就抛 AssertionError: Status code 204 must not have a response body。
    注意本项目文件顶部有 `from __future__ import annotations`，
    会让 `-> None` 被解析成 NoneType（truthy）从而被当成响应模型 ——
    所以必须显式写 response_model=None。
    """
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project)

    resp = await client.delete(f"{DOCS_URL}/{doc.id}", headers=headers)

    assert resp.status_code == 204
    assert resp.content == b""


async def test_delete_missing_document_returns_404(
    client: AsyncClient, store: RecordingStore, timeline: list[str]
) -> None:
    headers = await _auth(client)

    resp = await client.delete(f"{DOCS_URL}/999999", headers=headers)

    assert resp.status_code == 404
    assert timeline == [], "文档不存在就不该碰向量库/文件/记录"


async def test_delete_requires_auth(client: AsyncClient, db_session: AsyncSession) -> None:
    doc = await _make_document(db_session)

    assert (await client.delete(f"{DOCS_URL}/{doc.id}")).status_code == 401


async def test_delete_another_users_document_is_404_and_touches_nothing(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore,
    timeline: list[str],
) -> None:
    """删别人的文档必须 404，且**什么都不碰**。

    ⚠️ 这是最危险的一条：改造前删除接口只按 id 删，
       不校验归属 —— 用户 A 只要猜到 id 就能删掉 B 的文档。
       注意断言 `timeline == []`：越权请求连向量都不该去碰，
       否则「拒绝」只拒绝了最后一步，前面的破坏已经发生了。
    """
    headers = await _auth(client)

    other_user = User(username="delete_victim", password_hash="x" * 60)
    db_session.add(other_user)
    await db_session.commit()
    await db_session.refresh(other_user)
    other_project = Project(user_id=other_user.id, name="别人的项目")
    db_session.add(other_project)
    await db_session.commit()
    await db_session.refresh(other_project)
    doc = await _make_document(db_session, other_project)

    resp = await client.delete(f"{DOCS_URL}/{doc.id}", headers=headers)

    assert resp.status_code == 404
    assert timeline == []
    assert (await db_session.execute(
        select(Document).where(Document.id == doc.id))).scalar_one_or_none() is not None


async def test_delete_aborts_when_vector_delete_fails(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    timeline: list[str],
) -> None:
    """向量删除失败必须**中止整个删除**，不能继续删记录。

    这一步失败意味着检索仍会命中该文档 —— 此时把记录删掉就变成了
    「孤儿向量」，用户再也无法通过接口清理它。

    ⚠️ 当前实现下，底层异常（RuntimeError）不是 AppError，全局异常处理器
    不接管它，所以它会直接冒泡 —— 真实服务器上客户端收到的是 Starlette 的
    裸 500，而不是本项目统一的 {code, message} 格式。
    建议在 service 里包一层：
        try:
            await self.store.delete_by_document(document_id)
        except Exception as exc:
            raise VectorStoreError(f"删除向量失败: {document_id}") from exc
    这样客户端能拿到 code=VECTOR_STORE_ERROR，日志里也有明确分类。
    """
    failing = RecordingStore(timeline, fail=True)
    monkeypatch.setattr(service_module, "get_vector_store", lambda: failing)
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project)

    with pytest.raises(Exception):
        await client.delete(f"{DOCS_URL}/{doc.id}", headers=headers)

    # 只走到了向量这一步，文件和记录都不该被碰
    assert timeline == [f"vector:{doc.id}"]
    assert (await db_session.execute(
        select(Document).where(Document.id == doc.id))).scalar_one_or_none() is not None


async def test_delete_continues_when_file_delete_fails(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件删除失败**不应阻止**记录删除。

    理由：文件是惰性的 —— 留在磁盘上只是占空间，不会污染检索。
    而硬报错会让用户因为一个文件权限问题永远删不掉这条记录。
    """
    events: list[str] = []

    class RecordingRepo(DocumentRepository):
        def __init__(self, db: AsyncSession) -> None:
            super().__init__(db)

        async def delete(self, document_id: int) -> bool:
            events.append(f"record:{document_id}")
            return await super().delete(document_id)

    def boom(rel_path: str) -> bool:
        events.append(f"file:{rel_path}")
        raise PermissionError("文件被占用")

    monkeypatch.setattr(service_module, "DocumentRepository", RecordingRepo)
    monkeypatch.setattr(service_module, "delete_stored_file", boom)
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project)

    resp = await client.delete(f"{DOCS_URL}/{doc.id}", headers=headers)

    assert resp.status_code == 204, resp.text
    # 文件删失败，但流程继续走到了删记录
    assert events == [f"file:{doc.stored_path}", f"record:{doc.id}"]
    assert (await db_session.execute(
        select(Document).where(Document.id == doc.id))).scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# POST /documents/{id}/retry
# ---------------------------------------------------------------------------
async def test_retry_failed_document(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[int] = []
    import app.api.v1.documents as docs_module
    monkeypatch.setattr(docs_module, "process_document", enqueued.append)

    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(
        db_session, project, status=DocumentStatus.FAILED, error_message="上次失败了"
    )

    resp = await client.post(f"{DOCS_URL}/{doc.id}/retry", headers=headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "pending"
    assert resp.json()["error_message"] is None
    assert enqueued == [doc.id], "重试必须重新入队，且只传 document_id"


@pytest.mark.parametrize(
    "status",
    [DocumentStatus.PENDING, DocumentStatus.PARSING, DocumentStatus.EMBEDDING,
     DocumentStatus.READY],
)
async def test_retry_rejected_for_non_failed_status(
    client: AsyncClient, db_session: AsyncSession, status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有 FAILED 能重试，其他状态一律 409。

    对 PARSING 重试尤其危险：文档正在处理，再入队一次会让**同一个文档
    被并行处理两遍**，两遍都在写向量库和更新状态，结果不可预测。
    对 READY 重试则是白白重跑一遍解析+embedding，烧掉额度。
    """
    import app.api.v1.documents as docs_module
    enqueued: list[int] = []
    monkeypatch.setattr(docs_module, "process_document", enqueued.append)

    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(
        db_session, project, status=status, checksum=status.value[0] * 64
    )

    resp = await client.post(f"{DOCS_URL}/{doc.id}/retry", headers=headers)

    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "DOCUMENT_STATE_ERROR"
    assert enqueued == [], "被拒绝时不该入队"


async def test_retry_does_not_change_status_of_rejected_document(
    client: AsyncClient, db_session: AsyncSession,
) -> None:
    headers = await _auth(client)
    project = await _default_project(db_session)
    doc = await _make_document(db_session, project, status=DocumentStatus.READY)

    await client.post(f"{DOCS_URL}/{doc.id}/retry", headers=headers)

    await db_session.refresh(doc)
    assert doc.status == DocumentStatus.READY


async def test_retry_missing_document_returns_404(
    client: AsyncClient,
) -> None:
    headers = await _auth(client)

    resp = await client.post(f"{DOCS_URL}/999999/retry", headers=headers)

    assert resp.status_code == 404


async def test_retry_requires_auth(client: AsyncClient, db_session: AsyncSession) -> None:
    doc = await _make_document(db_session, status=DocumentStatus.FAILED)

    assert (await client.post(f"{DOCS_URL}/{doc.id}/retry")).status_code == 401


async def test_retry_another_users_document_is_404(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重试别人的文档必须 404，且不入队。"""
    import app.api.v1.documents as docs_module
    enqueued: list[int] = []
    monkeypatch.setattr(docs_module, "process_document", enqueued.append)

    headers = await _auth(client)

    other_user = User(username="retry_victim", password_hash="x" * 60)
    db_session.add(other_user)
    await db_session.commit()
    await db_session.refresh(other_user)
    other_project = Project(user_id=other_user.id, name="别人的项目")
    db_session.add(other_project)
    await db_session.commit()
    await db_session.refresh(other_project)
    doc = await _make_document(db_session, other_project, status=DocumentStatus.FAILED)

    resp = await client.post(f"{DOCS_URL}/{doc.id}/retry", headers=headers)

    assert resp.status_code == 404
    assert enqueued == [], "越权请求不该触发后台任务"
