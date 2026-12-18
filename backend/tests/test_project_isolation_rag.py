"""**项目隔离的端到端验收**（多租户改造 P2）。

============= 这个文件在测什么 =============

不是「检索功能能不能用」，而是**隔离链路有没有断**：

    请求里的 project_id
        → ProjectService.resolve（越权校验）
        → ChatService / SearchService
        → Retriever.retrieve
        → VectorStore.search（真正加过滤的地方）

这条链上有 5 个环节。任何一环漏传，症状都是
「检索到了别的项目的内容」—— **不报错、不崩溃**，极难发现。

所以这里用一个**记录 project_id 的假存储**，逐环断言它收到了正确的值。
这比"用真实向量库跑一遍看结果"更可靠：真实向量库在内容不同的情况下，
漏过滤也未必能观察到差异（相关内容本来就可能占满 top-n）。

============= 与 test_vector_store.py 的分工 =============

    test_vector_store.py  证明「存储层**确实**按 project_id 过滤」
    本文件                证明「接口层**确实**把 project_id 传到了存储层」

两者缺一不可：只测前者，可能接口根本没传；只测后者，可能存储层没过滤。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.v1.chat as chat_module
import app.api.v1.search as search_module
from app.models.project import Project
from app.models.user import User
from app.rag.reranker import RerankResult
from app.rag.vector_store import ScoredPayload

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
CHAT = "/api/v1/chat"
CHAT_STREAM = "/api/v1/chat/stream"
SEARCH = "/api/v1/search"
PROJECTS = "/api/v1/projects"
PASSWORD = "MyP@ssw0rd!2024"


# ---------------------------------------------------------------------------
# 假实现
# ---------------------------------------------------------------------------
class RecordingStore:
    """记录每次检索收到的 project_id，返回一组固定候选。"""

    def __init__(self) -> None:
        self.searched_projects: list[int] = []

    async def search(self, vector, limit, *, project_id: int, sparse_vector=None):
        self.searched_projects.append(project_id)
        return [
            ScoredPayload(
                score=0.9,
                payload={
                    "document_id": 1,
                    "chunk_index": 0,
                    "text": "请假需提前一天提交申请",
                    "filename": "员工手册.pdf",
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
    """改写和生成走同一个 provider，按 system prompt 区分。"""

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


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> RecordingStore:
    s = RecordingStore()
    # chat 和 search 是两个模块，各自 import 了 get_vector_store ——
    # 只 patch 一处的话，另一条路径仍然走真实向量库（会真的连 Qdrant）。
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: s)
    monkeypatch.setattr(search_module, "get_vector_store", lambda: s)
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(search_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    monkeypatch.setattr(search_module, "get_reranker", lambda: FakeReranker())
    monkeypatch.setattr(chat_module, "get_llm", lambda: FakeLLM())
    return s


async def _auth(client: AsyncClient, username: str = "isolation") -> dict[str, str]:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _user(db_session: AsyncSession, username: str) -> User:
    return (
        await db_session.execute(select(User).where(User.username == username))
    ).scalar_one()


async def _default_project(db_session: AsyncSession, username: str) -> Project:
    user = await _user(db_session, username)
    return (
        await db_session.execute(
            select(Project).where(Project.user_id == user.id).order_by(Project.id)
        )
    ).scalars().first()


async def _new_project(
    client: AsyncClient, headers: dict[str, str], name: str
) -> int:
    resp = await client.post(PROJECTS, json={"name": name}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


# ---------------------------------------------------------------------------
# /chat：作用域一路传到存储层
# ---------------------------------------------------------------------------
async def test_chat_searches_the_requested_project(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore
) -> None:
    """传了 project_id，存储层收到的必须就是它。"""
    h = await _auth(client, "iso_chat1")
    pid = await _new_project(client, h, "校园通知")

    resp = await client.post(
        CHAT, json={"question": "报名截止时间是什么时候", "project_id": pid}, headers=h
    )

    assert resp.status_code == 200, resp.text
    assert store.searched_projects == [pid]


async def test_chat_without_project_id_uses_the_default_project(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore
) -> None:
    """不传就落到默认项目（最早创建的那个）。

    ⚠️ 这是兼容老客户端的关键：前端还没做项目切换时，
       不带 project_id 也必须能正常问答。
    """
    h = await _auth(client, "iso_chat2")
    default = await _default_project(db_session, "iso_chat2")
    await _new_project(client, h, "后来的项目")  # 不该影响默认落点

    resp = await client.post(CHAT, json={"question": "请假要提前几天"}, headers=h)

    assert resp.status_code == 200, resp.text
    assert store.searched_projects == [default.id]


async def test_chat_in_two_projects_uses_each_scope_separately(
    client: AsyncClient, db_session: AsyncSession, store: RecordingStore
) -> None:
    """同一个用户的两个项目，各问一次，存储层收到的 id 各是各的。

    ⚠️ 这条防的是「只取第一个项目」或「作用域被缓存」这类错误 ——
       它们都会让第二个项目的提问悄悄查了第一个项目的内容。
    """
    h = await _auth(client, "iso_chat3")
    pid_a = await _new_project(client, h, "项目甲")
    pid_b = await _new_project(client, h, "项目乙")

    await client.post(CHAT, json={"question": "甲的问题", "project_id": pid_a}, headers=h)
    await client.post(CHAT, json={"question": "乙的问题", "project_id": pid_b}, headers=h)

    assert store.searched_projects == [pid_a, pid_b]


async def test_chat_on_another_users_project_is_404_and_never_searches(
    client: AsyncClient, store: RecordingStore
) -> None:
    """越权提问必须 404，且**一次检索都没发生**。

    ⚠️ 断言 `searched_projects == []` 是关键：
       如果先检索再校验权限，别人的内容已经被读进内存了 ——
       就算最后返回 404，信息也已经泄漏（而且白花了 embedding/rerank 的钱）。
    """
    alice = await _auth(client, "iso_alice")
    alice_pid = await _new_project(client, alice, "爱丽丝的项目")

    bob = await _auth(client, "iso_bob")
    resp = await client.post(
        CHAT, json={"question": "偷看别人的资料", "project_id": alice_pid}, headers=bob
    )

    assert resp.status_code == 404
    assert resp.json()["code"] == "PROJECT_NOT_FOUND"
    assert store.searched_projects == []


# ---------------------------------------------------------------------------
# /chat/stream：流式路径同样隔离
# ---------------------------------------------------------------------------
async def test_chat_stream_searches_the_requested_project(
    client: AsyncClient, store: RecordingStore
) -> None:
    h = await _auth(client, "iso_stream1")
    pid = await _new_project(client, h, "流式项目")

    resp = await client.post(
        CHAT_STREAM, json={"question": "报名时间", "project_id": pid}, headers=h
    )

    assert resp.status_code == 200
    assert store.searched_projects == [pid]


async def test_chat_stream_on_another_users_project_returns_404(
    client: AsyncClient, store: RecordingStore
) -> None:
    """流式接口的越权必须在**流开始前**返回 404。

    ⚠️ 一旦开始 yield，响应头就发出去了（状态码锁定 200），
       越权只能变成流里的一个 error 事件 —— 前端拿不到 404，
       错误处理会完全不同。所以解析项目必须是流之前的第一步。
    """
    alice = await _auth(client, "iso_stream_alice")
    alice_pid = await _new_project(client, alice, "别人的")

    bob = await _auth(client, "iso_stream_bob")
    resp = await client.post(
        CHAT_STREAM, json={"question": "偷看", "project_id": alice_pid}, headers=bob
    )

    assert resp.status_code == 404
    assert store.searched_projects == []


# ---------------------------------------------------------------------------
# /search：调试用的「尺子」也必须同一条作用域
# ---------------------------------------------------------------------------
async def test_search_uses_the_requested_project(
    client: AsyncClient, store: RecordingStore
) -> None:
    """检索接口必须和 /chat 用同一条解析逻辑。

    否则调试时量到的结果和真实问答看到的不是一回事 ——
    而这正是「尺子」唯一的价值。
    """
    h = await _auth(client, "iso_search1")
    pid = await _new_project(client, h, "检索项目")

    resp = await client.post(
        SEARCH, json={"query": "报名时间", "project_id": pid}, headers=h
    )

    assert resp.status_code == 200, resp.text
    assert store.searched_projects == [pid]


async def test_search_on_another_users_project_is_404(
    client: AsyncClient, store: RecordingStore
) -> None:
    alice = await _auth(client, "iso_search_alice")
    alice_pid = await _new_project(client, alice, "别人的")

    bob = await _auth(client, "iso_search_bob")
    resp = await client.post(
        SEARCH, json={"query": "偷看", "project_id": alice_pid}, headers=bob
    )

    assert resp.status_code == 404
    assert store.searched_projects == []
