"""上传接口（POST /documents）的测试。

重点覆盖：
    1. 新上传返回 201、status=pending、落盘文件存在
    2. 响应体**绝不含 stored_path**（服务端内部路径不该外泄）
    3. 重复上传同一文件返回 200，且不产生第二条记录、不留多余文件
    4. 后台任务只收到 document_id（不传 db / file）
    5. 各类校验失败的状态码：415 / 413 / 400 / 401

为什么第 1 条要写「返回 201 且 body 完整」：
    这个接口曾经漏了最后的 return，导致 response_model 校验失败返回 500，
    但**记录和文件其实都已创建** —— 客户端以为失败、重试才拿到 200。
    而所有负向用例（415/413/401）当时都是通过的。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import documents as documents_module
from app.core import storage
from app.core.config import settings
from app.models.document import Document, DocumentStatus

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
UPLOAD_URL = "/api/v1/documents"
PASSWORD = "MyP@ssw0rd!2024"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把上传根目录重定向到临时目录，避免测试往真实目录写文件。

    注意 patch 的是 `app.core.storage.UPLOAD_ROOT` ——
    `generate_stored_path` 读的是**它自己模块**里的全局变量，
    patch 别处无效。
    """
    monkeypatch.setattr(storage, "UPLOAD_ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """捕获后台任务收到的参数，不真正执行。

    ⚠️ 要 patch `app.api.v1.documents.process_document` ——
    documents.py 里是 `from app.rag.pipeline import process_document`，
    名字在 import 时就绑到 documents 模块上了。
    patch `app.rag.pipeline.process_document` 是**无效**的。

    这也顺便隔离了测试：否则后台任务会用真实的 AsyncSessionLocal
    去连 backend/data/app.db，污染开发数据。
    """
    calls: list[int] = []
    monkeypatch.setattr(documents_module, "process_document", calls.append)
    return calls


async def _auth(client: AsyncClient, username: str = "uploader") -> dict[str, str]:
    await client.post(REGISTER_URL, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN_URL, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _file(name: str = "a.txt", content: bytes = b"hello world",
          mime: str = "text/plain") -> dict:
    return {"file": (name, content, mime)}


# ---------------------------------------------------------------------------
# 成功路径（钉死「漏 return」那个 bug）
# ---------------------------------------------------------------------------
async def test_upload_returns_201_with_full_body(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """新上传必须返回 201 且响应体字段完整。

    回归防护：曾经漏了 `return DocumentRead.model_validate(doc)`，
    导致 response_model 校验失败 → 500。但记录和文件都已经创建，
    客户端以为失败、重试才成功。
    """
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers, files=_file())

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["id"] is not None
    assert body["filename"] == "a.txt"
    assert body["size_bytes"] == 11
    assert body["status"] == "pending"
    assert body["chunk_count"] == 0
    assert body["error_message"] is None


async def test_upload_response_never_exposes_stored_path(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """响应体绝不能含 stored_path。

    那是服务端磁盘路径，返回给客户端没有任何好处，反而暴露目录结构，
    攻击者可据此推断部署布局。同 UserRead 不含 password_hash 是一个原则。
    """
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers, files=_file())

    assert "stored_path" not in resp.text
    assert "uploads" not in resp.text
    assert "checksum" not in resp.text


async def test_upload_writes_file_to_disk(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """文件必须真的落盘，且内容完整。"""
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file(content=b"payload-123"))

    files = [p for p in upload_dir.rglob("*") if p.is_file()]
    assert len(files) == 1
    assert files[0].read_bytes() == b"payload-123"
    # 文件名必须是 uuid，不能残留用户提供的名字
    assert "a" != files[0].stem
    assert len(files[0].stem) == 32


async def test_upload_persists_document_record(
    client: AsyncClient, upload_dir: Path, enqueued: list[int],
    db_session: AsyncSession,
) -> None:
    """数据库记录字段必须正确，且归属当前用户。"""
    headers = await _auth(client, "owner_user")

    resp = await client.post(UPLOAD_URL, headers=headers, files=_file())
    doc_id = resp.json()["id"]

    result = await db_session.execute(select(Document).where(Document.id == doc_id))
    doc = result.scalar_one()

    assert doc.status == DocumentStatus.PENDING
    assert doc.filename == "a.txt"
    assert doc.content_type == "text/plain"
    assert doc.size_bytes == 11
    assert len(doc.checksum) == 64          # sha256 hex
    assert doc.chunk_count == 0

    from app.models.user import User
    user = (await db_session.execute(
        select(User).where(User.id == doc.uploaded_by))).scalar_one()
    assert user.username == "owner_user"


async def test_upload_creates_year_month_subdirectory(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """文件按 年/月 分目录存放，避免单目录堆几万个文件。"""
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file())

    files = [p for p in upload_dir.rglob("*") if p.is_file()]
    rel = files[0].relative_to(upload_dir)
    assert len(rel.parts) == 3              # 年 / 月 / 文件名
    assert len(rel.parts[0]) == 4 and rel.parts[0].isdigit()
    assert len(rel.parts[1]) == 2 and rel.parts[1].isdigit()


# ---------------------------------------------------------------------------
# 后台任务
# ---------------------------------------------------------------------------
async def test_upload_enqueues_background_task(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """必须把任务入队，且**只传 document_id**。"""
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers, files=_file())

    assert enqueued == [resp.json()["id"]]


async def test_background_task_receives_only_int(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """传进去的必须是 int（document_id），不能是 db / file 对象。

    回归防护：若把请求的 db session 传进后台任务，它会在任务执行前就被
    关闭 —— 实测后果是「写入忘记 commit 时事务悬空，其他请求 database is
    locked」以及连接泄漏。所以这里断言参数类型。
    """
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file())

    assert len(enqueued) == 1
    assert isinstance(enqueued[0], int)


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------
async def test_duplicate_upload_returns_200_not_201(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """重复上传同一文件返回 200（没创建新资源），不是 201。"""
    headers = await _auth(client)

    first = await client.post(UPLOAD_URL, headers=headers, files=_file())
    second = await client.post(UPLOAD_URL, headers=headers, files=_file())

    assert first.status_code == 201
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]


async def test_duplicate_upload_creates_no_second_record(
    client: AsyncClient, upload_dir: Path, enqueued: list[int],
    db_session: AsyncSession,
) -> None:
    """去重命中时不能插入第二条记录（checksum 有唯一约束）。"""
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file())
    await client.post(UPLOAD_URL, headers=headers, files=_file())

    docs = (await db_session.execute(select(Document))).scalars().all()
    assert len(docs) == 1


async def test_duplicate_upload_deletes_the_extra_file(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """去重命中时必须删掉刚写的那份多余文件。

    流程是「先落盘算 checksum，再查重」—— 命中时文件已经写下去了，
    不删就变成垃圾（且没有数据库记录指向它，无从清理）。
    """
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file())
    await client.post(UPLOAD_URL, headers=headers, files=_file())

    files = [p for p in upload_dir.rglob("*") if p.is_file()]
    assert len(files) == 1, f"多余文件没被删掉: {files}"


async def test_duplicate_upload_does_not_reenqueue(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """去重命中时不该再入队一次 —— 已有的处理结果可以直接复用。"""
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file())
    await client.post(UPLOAD_URL, headers=headers, files=_file())

    assert len(enqueued) == 1


async def test_different_content_creates_separate_records(
    client: AsyncClient, upload_dir: Path, enqueued: list[int],
    db_session: AsyncSession,
) -> None:
    """内容不同 = checksum 不同 = 两条独立记录。"""
    headers = await _auth(client)

    a = await client.post(UPLOAD_URL, headers=headers, files=_file(content=b"one"))
    b = await client.post(UPLOAD_URL, headers=headers, files=_file(content=b"two"))

    assert a.status_code == 201 and b.status_code == 201
    assert a.json()["id"] != b.json()["id"]
    assert len((await db_session.execute(select(Document))).scalars().all()) == 2


async def test_same_filename_different_content_is_allowed(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """同名但内容不同 —— 文件名不是唯一键，必须都能上传。"""
    headers = await _auth(client)

    a = await client.post(UPLOAD_URL, headers=headers,
                          files=_file(name="report.pdf", content=b"aaa"))
    b = await client.post(UPLOAD_URL, headers=headers,
                          files=_file(name="report.pdf", content=b"bbb"))

    assert a.status_code == 201 and b.status_code == 201
    assert a.json()["id"] != b.json()["id"]


# ---------------------------------------------------------------------------
# 校验失败
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["evil.exe", "script.sh", "payload.php", "x.jsp"])
async def test_unsupported_extension_returns_415(
    client: AsyncClient, upload_dir: Path, enqueued: list[int], name: str
) -> None:
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers, files=_file(name=name))

    assert resp.status_code == 415, resp.text


async def test_double_extension_cannot_bypass_whitelist(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """`report.pdf.exe` 必须被拦下 —— 用 endswith('.pdf') 判断就会放行。"""
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers,
                             files=_file(name="report.pdf.exe"))

    assert resp.status_code == 415


async def test_oversized_file_returns_413(
    client: AsyncClient, upload_dir: Path, enqueued: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers,
                             files=_file(content=b"x" * (1024 * 1024 + 1)))

    assert resp.status_code == 413, resp.text


async def test_empty_file_returns_400(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """空文件返回 400 —— 注意**不是 401**。

    回归防护：这些错误曾抛 InvalidCredentialsError，而它映射到 401，
    会让前端以为登录态失效、去刷新 token 甚至把用户登出。
    """
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers, files=_file(content=b""))

    assert resp.status_code == 400, resp.text
    assert resp.status_code != 401


async def test_rejected_upload_writes_no_file(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """校验失败时不能留下文件 —— 校验必须在落盘之前。"""
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file(name="evil.exe"))

    assert [p for p in upload_dir.rglob("*") if p.is_file()] == []


async def test_rejected_upload_creates_no_record(
    client: AsyncClient, upload_dir: Path, enqueued: list[int],
    db_session: AsyncSession,
) -> None:
    headers = await _auth(client)

    await client.post(UPLOAD_URL, headers=headers, files=_file(name="evil.exe"))

    assert (await db_session.execute(select(Document))).scalars().all() == []


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------
async def test_upload_without_token_returns_401(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    resp = await client.post(UPLOAD_URL, files=_file())

    assert resp.status_code == 401


async def test_upload_with_refresh_token_returns_401(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    """refresh token 不能用来访问业务接口。"""
    await client.post(REGISTER_URL, json={"username": "refresh_user", "password": PASSWORD})
    tokens = (await client.post(
        LOGIN_URL, json={"username": "refresh_user", "password": PASSWORD})).json()

    resp = await client.post(UPLOAD_URL,
                             headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
                             files=_file())

    assert resp.status_code == 401


async def test_upload_missing_file_field_returns_422(
    client: AsyncClient, upload_dir: Path, enqueued: list[int]
) -> None:
    headers = await _auth(client)

    resp = await client.post(UPLOAD_URL, headers=headers)

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 归属
# ---------------------------------------------------------------------------
async def test_upload_belongs_to_the_authenticated_user(
    client: AsyncClient, upload_dir: Path, enqueued: list[int],
    db_session: AsyncSession,
) -> None:
    """两个用户各传一个文件，记录要分别归属自己。"""
    from app.models.user import User

    alice = await _auth(client, "alice")
    bob = await _auth(client, "bob")

    a = await client.post(UPLOAD_URL, headers=alice, files=_file(content=b"alice-data"))
    b = await client.post(UPLOAD_URL, headers=bob, files=_file(content=b"bob-data"))

    users = {u.id: u.username for u in
             (await db_session.execute(select(User))).scalars().all()}
    docs = {d.id: d for d in
            (await db_session.execute(select(Document))).scalars().all()}

    assert users[docs[a.json()["id"]].uploaded_by] == "alice"
    assert users[docs[b.json()["id"]].uploaded_by] == "bob"
