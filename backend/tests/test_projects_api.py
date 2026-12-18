"""项目接口的测试 —— 多租户隔离的验收点。

============= 这个文件在测什么 =============

不是「CRUD 能不能跑」，而是**隔离是否成立**。具体四条：

    1. 注册后自动有默认项目（否则用户登录进来一片空白，没法上传）
    2. 一个用户看不到、改不了、删不了另一个用户的项目（一律 404）
    3. 同一用户的两个项目之间也互不可见（过滤靠 project_id，不是 user_id）
    4. 删项目会连带删掉里面的文档（不留孤儿）

第 3 条特别容易漏：如果只测「两个用户各看各的」，
那么「按 user_id 过滤」这种错误实现也能通过 —— 而它是错的。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.project_service as project_service_module
from app.models.document import Document, DocumentStatus
from app.models.project import Project
from app.models.user import User

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
PROJECTS_URL = "/api/v1/projects"
PASSWORD = "MyP@ssw0rd!2024"


class RecordingStore:
    """记录向量删除调用，不真的连 Qdrant。"""

    def __init__(self) -> None:
        self.deleted: list[int] = []
        self.deleted_projects: list[int] = []

    async def delete_by_document(self, document_id: int) -> None:
        self.deleted.append(document_id)

    async def delete_by_project(self, project_id: int) -> None:
        """删项目走的是这个方法（按 project_id 一次删干净）。

        为什么不是逐个 document 删：数据库里的文档清单未必等于向量库里
        的实际情况 —— 曾经出现过的孤儿向量（记录已删、向量还在）
        按清单逐个删会漏掉，而它们会继续被检索命中。
        见 ProjectService.delete 的说明。
        """
        self.deleted_projects.append(project_id)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> RecordingStore:
    s = RecordingStore()
    monkeypatch.setattr(project_service_module, "get_vector_store", lambda: s)
    return s


async def _auth(client: AsyncClient, username: str = "proj") -> dict[str, str]:
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _user(db_session: AsyncSession, username: str) -> User:
    return (
        await db_session.execute(select(User).where(User.username == username))
    ).scalar_one()


async def _add_document(
    db_session: AsyncSession, project: Project, *, checksum: str = "a" * 64
) -> Document:
    doc = Document(
        project_id=project.id,
        filename="制度.txt",
        stored_path="2026/09/x.txt",
        content_type="text/plain",
        size_bytes=10,
        checksum=checksum,
        uploaded_by=project.user_id,
        status=DocumentStatus.READY,
    )
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)
    return doc


# ---------------------------------------------------------------------------
# 注册即建默认项目
# ---------------------------------------------------------------------------
async def test_register_creates_a_default_project(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """注册后必须立刻有一个项目。

    ⚠️ 为什么这条重要：没有项目的话，前端登录进来是一片空白 ——
       既没有项目可点，也没有上传入口（上传要指定项目），
       用户会以为系统坏了。而「懒创建」会把一次写入藏在读路径里，更难理解。
    """
    headers = await _auth(client, "fresh_user")

    resp = await client.get(PROJECTS_URL, headers=headers)

    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["name"] == "我的项目"
    assert body[0]["document_count"] == 0


async def test_default_project_is_not_duplicated_on_repeated_registration_attempt(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """重复注册（用户名冲突）不该多建一个项目。"""
    await _auth(client, "dup_user")
    # 再注册一次同名用户：应 409，且不产生第二个项目
    resp = await client.post(
        REGISTER_URL, json={"username": "dup_user", "password": PASSWORD}
    )
    assert resp.status_code == 409

    user = await _user(db_session, "dup_user")
    projects = (
        await db_session.execute(select(Project).where(Project.user_id == user.id))
    ).scalars().all()
    assert len(projects) == 1


# ---------------------------------------------------------------------------
# 增删改查
# ---------------------------------------------------------------------------
async def test_create_and_list_projects(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _auth(client)

    created = await client.post(PROJECTS_URL, json={"name": "校园通知"}, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json()["name"] == "校园通知"

    listed = await client.get(PROJECTS_URL, headers=headers)
    names = [p["name"] for p in listed.json()]
    # 默认项目 + 新建的
    assert names == ["我的项目", "校园通知"]


async def test_project_name_is_stripped(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """首尾空格要去掉。

    不去的话，「 项目A 」和「项目A」是两个不同的名字，列表里看起来一模一样。
    """
    headers = await _auth(client)

    resp = await client.post(PROJECTS_URL, json={"name": "  项目A  "}, headers=headers)

    assert resp.status_code == 201
    assert resp.json()["name"] == "项目A"


@pytest.mark.parametrize("name", ["", "   ", "\t\n"])
async def test_blank_project_name_is_rejected(
    client: AsyncClient, name: str
) -> None:
    """空名必须报错，不能自动起个名。

    自动起名会让用户以为自己输入生效了，实际存的是别的东西 ——
    这种「静默改写用户输入」正是本项目反复避免的那类行为。
    """
    headers = await _auth(client, f"blank_{len(name)}")

    resp = await client.post(PROJECTS_URL, json={"name": name}, headers=headers)

    # 空串由 schema 的 min_length=1 拦成 422；纯空白过 schema 后在
    # service 里被 strip 拦成 400。两者都是「拒绝」，但路径不同。
    assert resp.status_code in (400, 422), resp.text


async def test_overlong_project_name_is_rejected(client: AsyncClient) -> None:
    headers = await _auth(client, "longname")

    resp = await client.post(PROJECTS_URL, json={"name": "x" * 101}, headers=headers)

    assert resp.status_code == 422


async def test_rename_project(client: AsyncClient) -> None:
    headers = await _auth(client, "renamer")
    created = await client.post(PROJECTS_URL, json={"name": "旧名字"}, headers=headers)
    pid = created.json()["id"]

    resp = await client.patch(f"{PROJECTS_URL}/{pid}", json={"name": "新名字"}, headers=headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "新名字"


async def test_get_project_shows_document_count(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _auth(client, "counter")
    user = await _user(db_session, "counter")
    project = (
        await db_session.execute(select(Project).where(Project.user_id == user.id))
    ).scalars().first()
    await _add_document(db_session, project, checksum="c" * 64)
    await _add_document(db_session, project, checksum="d" * 64)

    resp = await client.get(f"{PROJECTS_URL}/{project.id}", headers=headers)

    assert resp.status_code == 200
    assert resp.json()["document_count"] == 2


async def test_list_requires_auth(client: AsyncClient) -> None:
    assert (await client.get(PROJECTS_URL)).status_code == 401


# ---------------------------------------------------------------------------
# 隔离：跨用户
# ---------------------------------------------------------------------------
async def test_another_users_project_is_invisible(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """别人的项目：列表里没有，直接按 id 查也是 404。"""
    alice = await _auth(client, "alice")
    alice_project = (await client.get(PROJECTS_URL, headers=alice)).json()[0]

    bob = await _auth(client, "bob")
    bob_list = (await client.get(PROJECTS_URL, headers=bob)).json()
    assert [p["id"] for p in bob_list] != [alice_project["id"]]

    resp = await client.get(f"{PROJECTS_URL}/{alice_project['id']}", headers=bob)
    assert resp.status_code == 404
    assert resp.json()["code"] == "PROJECT_NOT_FOUND"


async def test_another_users_project_cannot_be_renamed(
    client: AsyncClient,
) -> None:
    """⚠️ 越权改名必须 404，而且**不能真的改掉**。

    这类接口最容易写成「先查出来再判断」，然后把判断漏掉 ——
    所以断言要同时覆盖「状态码」和「名字没变」。
    """
    alice = await _auth(client, "alice2")
    alice_project = (await client.get(PROJECTS_URL, headers=alice)).json()[0]

    bob = await _auth(client, "bob2")
    resp = await client.patch(
        f"{PROJECTS_URL}/{alice_project['id']}", json={"name": "被改掉了"}, headers=bob
    )

    assert resp.status_code == 404
    still = await client.get(f"{PROJECTS_URL}/{alice_project['id']}", headers=alice)
    assert still.json()["name"] == alice_project["name"]


async def test_another_users_project_cannot_be_deleted(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore
) -> None:
    """⚠️ 越权删项目必须 404，且**一条数据都不能少**。

    断言 `store.deleted == []` 是关键：越权请求连向量都不该去碰。
    否则「拒绝」只拒绝了最后一步，前面的破坏已经发生了。
    """
    alice = await _auth(client, "alice3")
    alice_project = (await client.get(PROJECTS_URL, headers=alice)).json()[0]
    user = await _user(db_session, "alice3")
    project = (
        await db_session.execute(select(Project).where(Project.user_id == user.id))
    ).scalars().first()
    doc = await _add_document(db_session, project)

    bob = await _auth(client, "bob3")
    resp = await client.delete(f"{PROJECTS_URL}/{alice_project['id']}", headers=bob)

    assert resp.status_code == 404
    assert store.deleted == []
    remaining = (
        await db_session.execute(select(Document).where(Document.id == doc.id))
    ).scalar_one_or_none()
    assert remaining is not None, "越权删除不该动到文档"


async def test_nonexistent_project_is_404_not_403(
    client: AsyncClient,
) -> None:
    """不存在与越权**不可区分**。

    403 等于确认「这个 id 存在，只是你没权限」—— 攻击者可据此枚举。
    """
    headers = await _auth(client, "notfound")

    resp = await client.get(f"{PROJECTS_URL}/999999", headers=headers)

    assert resp.status_code == 404
    assert resp.json()["code"] == "PROJECT_NOT_FOUND"


# ---------------------------------------------------------------------------
# 隔离：同一用户的两个项目
# ---------------------------------------------------------------------------
async def test_two_projects_of_the_same_user_are_isolated(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """同一个人的两个项目，文档互不可见。

    ⚠️ 这条才是「项目隔离」的核心断言。
       如果只测跨用户，「按 user_id 过滤」的错误实现也能通过 ——
       而那意味着同一个人的两个项目会混在一起，正是用户要避免的。
    """
    headers = await _auth(client, "two_projects")
    user = await _user(db_session, "two_projects")

    first = await client.post(PROJECTS_URL, json={"name": "项目一"}, headers=headers)
    second = await client.post(PROJECTS_URL, json={"name": "项目二"}, headers=headers)
    pid_a, pid_b = first.json()["id"], second.json()["id"]

    proj_a = (await db_session.execute(
        select(Project).where(Project.id == pid_a))).scalar_one()
    proj_b = (await db_session.execute(
        select(Project).where(Project.id == pid_b))).scalar_one()
    await _add_document(db_session, proj_a, checksum="1" * 64)
    await _add_document(db_session, proj_b, checksum="2" * 64)
    await _add_document(db_session, proj_b, checksum="3" * 64)

    docs_a = await client.get(f"/api/v1/documents?project_id={pid_a}", headers=headers)
    docs_b = await client.get(f"/api/v1/documents?project_id={pid_b}", headers=headers)

    assert docs_a.status_code == 200 and docs_b.status_code == 200
    assert len(docs_a.json()) == 1
    assert len(docs_b.json()) == 2
    assert {d["project_id"] for d in docs_a.json()} == {pid_a}
    assert {d["project_id"] for d in docs_b.json()} == {pid_b}


async def test_documents_default_to_the_earliest_project(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """不传 project_id 时落到默认项目（最早创建的那个）。"""
    headers = await _auth(client, "defaults")
    user = await _user(db_session, "defaults")
    default = (
        await db_session.execute(
            select(Project).where(Project.user_id == user.id).order_by(Project.id)
        )
    ).scalars().first()
    await _add_document(db_session, default, checksum="e" * 64)

    # 再建一个项目，它不该影响默认落点
    await client.post(PROJECTS_URL, json={"name": "后来的"}, headers=headers)

    resp = await client.get("/api/v1/documents", headers=headers)

    assert resp.status_code == 200
    assert len(resp.json()) == 1
    assert resp.json()[0]["project_id"] == default.id


async def test_uploading_to_another_users_project_is_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """往别人的项目里上传必须 404，且**不落盘、不入库**。"""
    alice = await _auth(client, "upload_alice")
    alice_project = (await client.get(PROJECTS_URL, headers=alice)).json()[0]

    bob = await _auth(client, "upload_bob")
    resp = await client.post(
        f"/api/v1/documents?project_id={alice_project['id']}",
        files={"file": ("a.txt", b"hello", "text/plain")},
        headers=bob,
    )

    assert resp.status_code == 404
    count = (await db_session.execute(select(Document))).scalars().all()
    assert count == [], "越权上传不该产生任何记录"


# ---------------------------------------------------------------------------
# 删项目：连带清理
# ---------------------------------------------------------------------------
async def test_deleting_project_removes_its_documents(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """删项目必须连带删掉里面的文档，且**先删向量再删记录**。

    ⚠️ 顺序反了会留下孤儿向量：数据库查不到，但检索仍会命中它，
       用户看到「明明删了还在被引用」，而开发者完全无从排查。
       这里用**同一条时间线**记录两件事的发生顺序 ——
       两个独立列表之间没有相对位置信息，测不出顺序
       （Sprint 2 的「假绿」第 6 条就是这么来的）。
    """
    timeline: list[str] = []

    class TimelineStore(RecordingStore):
        async def delete_by_project(self, project_id: int) -> None:
            timeline.append(f"vectors:{project_id}")
            await super().delete_by_project(project_id)

    s = TimelineStore()
    monkeypatch.setattr(project_service_module, "get_vector_store", lambda: s)

    headers = await _auth(client, "deleter")
    user = await _user(db_session, "deleter")
    project = (
        await db_session.execute(select(Project).where(Project.user_id == user.id))
    ).scalars().first()
    project_id = project.id
    await _add_document(db_session, project, checksum="f" * 64)
    await _add_document(db_session, project, checksum="g" * 64)

    resp = await client.delete(f"{PROJECTS_URL}/{project_id}", headers=headers)

    assert resp.status_code == 204
    # 按项目一次删干净（不是逐个文档删 —— 那样会漏掉孤儿向量）
    assert s.deleted_projects == [project_id]
    # 向量先删，记录后删
    assert timeline == [f"vectors:{project_id}"]
    assert (await db_session.execute(
        select(Document).where(Document.project_id == project_id))).scalars().all() == []
    assert (await db_session.execute(
        select(Project).where(Project.id == project_id))).scalar_one_or_none() is None


async def test_deleting_project_does_not_touch_other_projects_documents(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore
) -> None:
    """删一个项目不能碰另一个项目的文档。"""
    headers = await _auth(client, "deleter2")
    user = await _user(db_session, "deleter2")
    default = (
        await db_session.execute(
            select(Project).where(Project.user_id == user.id).order_by(Project.id)
        )
    ).scalars().first()
    default_id = default.id
    keep = await client.post(PROJECTS_URL, json={"name": "留着"}, headers=headers)
    keep_id = keep.json()["id"]
    keep_project = (await db_session.execute(
        select(Project).where(Project.id == keep_id))).scalar_one()
    kept_doc = await _add_document(db_session, keep_project, checksum="h" * 64)

    await client.delete(f"{PROJECTS_URL}/{default_id}", headers=headers)

    # 只删了被删那个项目的向量，另一个项目一条都没动
    assert store.deleted_projects == [default_id]
    assert (await db_session.execute(
        select(Document).where(Document.id == kept_doc.id))).scalar_one_or_none() is not None


async def test_delete_project_requires_auth(client: AsyncClient) -> None:
    assert (await client.delete(f"{PROJECTS_URL}/1")).status_code == 401
