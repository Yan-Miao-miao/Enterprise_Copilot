"""**会话的项目隔离**（多租户改造 P3）。

============= 为什么会话也要隔离 =============

多轮对话靠**历史**做指代消解。用户在项目 A 聊了五轮、切到项目 B 提问，
如果历史没有按项目切，模型会拿着 A 的上下文回答 B 的问题 ——
比如 A 里刚聊过「校园通知的报名时间」，B 里问「截止到几号」，
它会把 A 的日期答出来。**不报错、看起来很正常**，这是最难发现的一类错误。

所以这个文件测三件事：

    1. 会话列表按项目过滤（同一用户的两个项目互不可见）
    2. 拿项目 A 的会话 id 在项目 B 里提问/看详情/删除 -> 一律 404
    3. 删项目连带删掉它的会话与消息（不留孤儿数据）
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.v1.chat as chat_module
import app.services.project_service as project_service_module
from app.models.conversation import Conversation, Message
from app.models.project import Project
from app.models.user import User
from app.rag.reranker import RerankResult
from app.rag.vector_store import ScoredPayload

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
CHAT = "/api/v1/chat"
CONVS = "/api/v1/conversations"
PROJECTS = "/api/v1/projects"
PASSWORD = "MyP@ssw0rd!2024"


class FakeStore:
    async def search(self, vector, limit, *, project_id: int, sparse_vector=None):
        return [
            ScoredPayload(
                score=0.9,
                payload={
                    "document_id": 1, "chunk_index": 0,
                    "text": "请假需提前一天提交申请", "filename": "手册.pdf",
                    "project_id": project_id,
                },
            )
        ][:limit]


class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 8

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 8 for _ in texts]


class FakeReranker:
    async def rerank(self, query, documents, *, top_n=None):
        n = len(documents) if top_n is None else min(top_n, len(documents))
        return [RerankResult(index=i, score=1.0 - i * 0.1) for i in range(n)]


class FakeLLM:
    REWRITE_MARK = "查询改写助手"

    def _is_rewrite(self, messages) -> bool:
        return any(
            m.get("role") == "system" and self.REWRITE_MARK in (m.get("content") or "")
            for m in messages
        )

    async def chat(self, messages, *, temperature=None, max_tokens=None) -> str:
        if self._is_rewrite(messages):
            user = next(m["content"] for m in messages if m["role"] == "user")
            return user.split("【当前问题】")[-1].strip()
        return "请假需提前一天提交申请。"


class RecordingStore:
    """删项目时记录向量清理调用。"""

    def __init__(self) -> None:
        self.deleted_projects: list[int] = []

    async def delete_by_document(self, document_id: int) -> None:
        pass

    async def delete_by_project(self, project_id: int) -> None:
        self.deleted_projects.append(project_id)


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    monkeypatch.setattr(chat_module, "get_llm", lambda: FakeLLM())
    monkeypatch.setattr(
        project_service_module, "get_vector_store", lambda: RecordingStore()
    )


async def _auth(client: AsyncClient, username: str = "conv") -> dict[str, str]:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _new_project(client: AsyncClient, h: dict[str, str], name: str) -> int:
    resp = await client.post(PROJECTS, json={"name": name}, headers=h)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _ask(
    client: AsyncClient, h: dict[str, str], question: str, project_id: int | None = None
) -> dict:
    body: dict = {"question": question}
    if project_id is not None:
        body["project_id"] = project_id
    resp = await client.post(CHAT, json=body, headers=h)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _user(db_session: AsyncSession, username: str) -> User:
    return (
        await db_session.execute(select(User).where(User.username == username))
    ).scalar_one()


# ---------------------------------------------------------------------------
# 会话归属项目
# ---------------------------------------------------------------------------
async def test_new_conversation_belongs_to_the_requested_project(
    client: AsyncClient,
) -> None:
    h = await _auth(client, "conv_owner")
    pid = await _new_project(client, h, "校园通知")

    body = await _ask(client, h, "报名时间是什么时候", pid)

    listed = await client.get(f"{CONVS}?project_id={pid}", headers=h)
    assert listed.status_code == 200
    ids = [c["id"] for c in listed.json()]
    assert body["conversation_id"] in ids
    assert {c["project_id"] for c in listed.json()} == {pid}


async def test_conversation_list_is_scoped_to_one_project(
    client: AsyncClient,
) -> None:
    """同一个用户的两个项目，会话列表互不可见。

    ⚠️ 这条防的是「按 user_id 列会话」的错误实现 ——
       那样切项目时看到的还是上一个项目的对话，
       而用户会以为「怎么切了项目还在聊刚才那件事」。
    """
    h = await _auth(client, "conv_two")
    pid_a = await _new_project(client, h, "项目甲")
    pid_b = await _new_project(client, h, "项目乙")

    await _ask(client, h, "甲里的问题", pid_a)
    await _ask(client, h, "甲里的第二个问题", pid_a)
    await _ask(client, h, "乙里的问题", pid_b)

    list_a = (await client.get(f"{CONVS}?project_id={pid_a}", headers=h)).json()
    list_b = (await client.get(f"{CONVS}?project_id={pid_b}", headers=h)).json()

    assert len(list_a) == 2
    assert len(list_b) == 1
    assert not ({c["id"] for c in list_a} & {c["id"] for c in list_b})
    assert {c["project_id"] for c in list_a} == {pid_a}
    assert {c["project_id"] for c in list_b} == {pid_b}


async def test_conversation_list_defaults_to_default_project(
    client: AsyncClient,
) -> None:
    """不传 project_id 时列默认项目的会话（兼容还没做项目切换的前端）。"""
    h = await _auth(client, "conv_default")
    pid = await _new_project(client, h, "后来的项目")
    await _ask(client, h, "默认项目里的问题")          # 不传 -> 默认项目
    await _ask(client, h, "第二个项目里的问题", pid)

    default_list = (await client.get(CONVS, headers=h)).json()
    other_list = (await client.get(f"{CONVS}?project_id={pid}", headers=h)).json()

    assert len(default_list) == 1
    assert len(other_list) == 1
    assert default_list[0]["id"] != other_list[0]["id"]


# ---------------------------------------------------------------------------
# 跨项目访问 -> 404
# ---------------------------------------------------------------------------
async def test_continuing_a_conversation_from_another_project_is_404(
    client: AsyncClient,
) -> None:
    """拿项目 A 的会话 id 在项目 B 里追问 -> 404。

    ⚠️ 这是隔离最容易被击穿的一处：`conversation_id` 是请求体里的一个
       普通整数，如果只校验「这个会话是不是你的」而不校验「是不是这个项目的」，
       同一个用户就能把 A 的历史带进 B —— 而历史里可能有 A 的敏感内容。
    """
    h = await _auth(client, "conv_cross1")
    pid_a = await _new_project(client, h, "项目甲")
    pid_b = await _new_project(client, h, "项目乙")
    conv_a = (await _ask(client, h, "甲里的问题", pid_a))["conversation_id"]

    resp = await client.post(
        CHAT,
        json={"question": "接着刚才那个说", "project_id": pid_b,
              "conversation_id": conv_a},
        headers=h,
    )

    assert resp.status_code == 404
    assert resp.json()["code"] == "CONVERSATION_NOT_FOUND"


async def test_conversation_detail_from_another_project_is_404(
    client: AsyncClient,
) -> None:
    h = await _auth(client, "conv_cross2")
    pid_a = await _new_project(client, h, "项目甲")
    pid_b = await _new_project(client, h, "项目乙")
    conv_a = (await _ask(client, h, "甲里的问题", pid_a))["conversation_id"]

    resp = await client.get(f"{CONVS}/{conv_a}?project_id={pid_b}", headers=h)

    assert resp.status_code == 404
    assert resp.json()["code"] == "CONVERSATION_NOT_FOUND"


async def test_deleting_a_conversation_from_another_project_is_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """跨项目删会话 -> 404，且**会话必须还在**。"""
    h = await _auth(client, "conv_cross3")
    pid_a = await _new_project(client, h, "项目甲")
    pid_b = await _new_project(client, h, "项目乙")
    conv_a = (await _ask(client, h, "甲里的问题", pid_a))["conversation_id"]

    resp = await client.delete(f"{CONVS}/{conv_a}?project_id={pid_b}", headers=h)

    assert resp.status_code == 404
    still = (await db_session.execute(
        select(Conversation).where(Conversation.id == conv_a))).scalar_one_or_none()
    assert still is not None


async def test_another_users_conversation_is_404(
    client: AsyncClient,
) -> None:
    """别人的会话：即使猜到 id 也读不到。"""
    alice = await _auth(client, "conv_alice")
    conv = (await _ask(client, alice, "爱丽丝的问题"))["conversation_id"]

    bob = await _auth(client, "conv_bob")
    resp = await client.get(f"{CONVS}/{conv}", headers=bob)

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 删项目 -> 连带删会话与消息
# ---------------------------------------------------------------------------
async def test_deleting_project_removes_its_conversations_and_messages(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """删项目必须把它的会话和消息一起清掉。

    ⚠️ 不清的话，那些会话的 project_id 指向一个已不存在的项目 ——
       既列不出来（列表按项目过滤）、也删不掉（详情接口也要项目作用域），
       成为**永久孤儿数据**。
    """
    h = await _auth(client, "conv_del")
    pid = await _new_project(client, h, "要删的项目")
    await _ask(client, h, "一个问题", pid)
    await _ask(client, h, "第二个问题", pid)

    conv_ids = [c.id for c in (await db_session.execute(
        select(Conversation).where(Conversation.project_id == pid)
    )).scalars().all()]
    assert len(conv_ids) == 2
    msg_count_before = len((await db_session.execute(
        select(Message).where(Message.conversation_id.in_(conv_ids))
    )).scalars().all())
    assert msg_count_before > 0, "每个会话至少有一问一答"

    resp = await client.delete(f"{PROJECTS}/{pid}", headers=h)
    assert resp.status_code == 204

    assert (await db_session.execute(
        select(Conversation).where(Conversation.project_id == pid))).scalars().all() == []
    assert (await db_session.execute(
        select(Message).where(Message.conversation_id.in_(conv_ids)))).scalars().all() == []


async def test_deleting_project_does_not_touch_other_projects_conversations(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    h = await _auth(client, "conv_del2")
    keep_pid = await _new_project(client, h, "留着的项目")
    doomed_pid = await _new_project(client, h, "要删的项目")
    await _ask(client, h, "留着的问题", keep_pid)
    await _ask(client, h, "要删的问题", doomed_pid)

    kept_ids = [c.id for c in (await db_session.execute(
        select(Conversation).where(Conversation.project_id == keep_pid)
    )).scalars().all()]
    assert len(kept_ids) == 1

    await client.delete(f"{PROJECTS}/{doomed_pid}", headers=h)

    remaining = (await db_session.execute(
        select(Conversation).where(Conversation.project_id == keep_pid))).scalars().all()
    assert [c.id for c in remaining] == kept_ids
    # 消息也还在
    assert (await db_session.execute(
        select(Message).where(Message.conversation_id == kept_ids[0])
    )).scalars().all()
