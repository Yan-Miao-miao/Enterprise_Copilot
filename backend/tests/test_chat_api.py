"""问答接口与会话历史的测试。

打桩：假 embedder + 假向量库 + 假 reranker + 假 LLM，真实数据库。
这样整条链路（API -> ChatService -> Retriever -> prompt -> LLM）都真的跑，
只有最外部的三个服务是假的。

重点覆盖：
    1. 引用来源正确落库（含原文快照）
    2. 检索分数过低 -> 直接返回「无法回答」，**不调 LLM**（省 token 且确定）
    3. 防幻觉：知识库里没有的问题必须被识别为拒答
    4. 归属隔离：别人的会话一律 404（不能泄漏"这个 id 有效"）
    5. 历史被带进 prompt（多轮）
    6. 消息顺序与标题
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.v1.chat as chat_module
from app.core.exceptions import LLMError
from app.models.conversation import Conversation, Message
from app.rag.prompt import REFUSAL_TEXT
from app.rag.reranker import RerankResult
from app.rag.vector_store import ScoredPayload

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
CHAT = "/api/v1/chat"
CONVS = "/api/v1/conversations"
PASSWORD = "MyP@ssw0rd!2024"


# ---------------------------------------------------------------------------
# 假实现
# ---------------------------------------------------------------------------
class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 8

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 8 for _ in texts]


class FakeStore:
    """按预置的候选项返回检索结果（分数已排好序）。"""

    def __init__(self, hits: list[ScoredPayload] | None = None) -> None:
        self.hits = hits if hits is not None else DEFAULT_HITS
        # 记下每次检索用的项目 id —— 用来断言「接口传下来的作用域
        # 真的流到了存储层」，这是隔离链路上最容易断的一环。
        self.searched_projects: list[int] = []

    async def search(self, vector, limit, *, project_id: int, sparse_vector=None):
        self.searched_projects.append(project_id)
        return self.hits[:limit]


class FakeReranker:
    """默认按给定的分数列表重排。

    ⚠️ 必须让重排分数可控：Retriever 默认开启重排，最终 score 来自
    重排器而不是向量库。如果这里写死一个常量，测出来的分数全是它，
    向量库那边的分数就完全没被覆盖到。
    """

    def __init__(self, scores: list[float] | None = None) -> None:
        self.scores = scores
        self.calls: list[tuple[str, list[str], int | None]] = []

    async def rerank(self, query, documents, *, top_n=None):
        self.calls.append((query, list(documents), top_n))
        n = len(documents)
        if top_n is not None:
            n = min(top_n, n)
        scores = self.scores if self.scores is not None else [1.0 - i * 0.1 for i in range(n)]
        return [RerankResult(index=i, score=scores[i]) for i in range(min(n, len(scores)))]


class FakeLLM:
    """按 system prompt 区分「查询改写」和「生成回答」两种调用。

    为什么必须区分：改写和生成走的是同一个 LLMProvider。如果不区分，
    改写会把"回答"当成"改写后的问题"，检索用的就不是真实会发生的输入了 ——
    测试通过但测的不是真的。
    """

    REWRITE_MARK = "查询改写助手"

    def __init__(self, answer: str = "请假需提前一天提交申请。", *,
                 rewritten: str | None = None, fail: bool = False) -> None:
        self.answer = answer
        # None 表示「原样返回问题」—— 模拟"问题已完整、无需改写"
        self.rewritten = rewritten
        self.fail = fail
        self.calls: list[list[dict]] = []
        self.rewrite_calls: list[list[dict]] = []

    def _is_rewrite(self, messages: list[dict]) -> bool:
        return any(
            m.get("role") == "system" and self.REWRITE_MARK in (m.get("content") or "")
            for m in messages
        )

    async def chat(self, messages, *, temperature=None, max_tokens=None) -> str:
        if self.fail:
            raise LLMError("上游挂了")
        if self._is_rewrite(messages):
            self.rewrite_calls.append(messages)
            if self.rewritten is not None:
                return self.rewritten
            # 原样返回当前问题（从 user 消息里取）
            user = next(m["content"] for m in messages if m["role"] == "user")
            return user.split("【当前问题】")[-1].strip()
        self.calls.append(messages)
        return self.answer


def payload(score: float, *, index: int = 0, text: str = "请假需提前一天提交申请",
            filename: str = "员工手册.pdf") -> ScoredPayload:
    return ScoredPayload(
        score=score,
        payload={"document_id": 1, "chunk_index": index, "text": text, "filename": filename},
    )


DEFAULT_HITS = [payload(0.95, index=0), payload(0.80, index=1), payload(0.60, index=2)]
# 让重排分数与向量分数一致，这样断言里能直接用同一组数字 ——
# 真实场景下重排分数会重新分布，但测的是"分数有没有正确流到响应里"。
DEFAULT_RERANK_SCORES = [0.95, 0.80, 0.60]


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch):
    """把三个外部服务换成假的。返回可检视的对象。"""
    llm = FakeLLM()
    store = FakeStore()
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: store)
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker",
                        lambda: FakeReranker(DEFAULT_RERANK_SCORES))
    return {"llm": llm, "store": store}


# ---------------------------------------------------------------------------
# 查询改写
# ---------------------------------------------------------------------------
async def test_first_turn_does_not_rewrite(client: AsyncClient, fakes) -> None:
    """第一轮不该触发改写。

    没有历史可以依赖，改写不可能改善任何东西，只会白白多花一次调用。
    这也让单轮问答的延迟完全不受这个功能影响。
    """
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "请假要提前几天"}, headers=h)).json()

    assert fakes["llm"].rewrite_calls == []
    assert body["search_query"] == "请假要提前几天"


async def test_followup_is_rewritten_for_retrieval(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, fakes
) -> None:
    """追问会被改写，且**改写结果用于检索**、原话用于展示。

    这是 Query Rewrite 的核心：检索需要完整问题，用户看的要是自己说的话。
    """
    fakes["llm"].rewritten = "请假需要提前几天提交申请？"
    h = await auth(client)
    first = (await client.post(CHAT, json={"question": "请假流程是什么"}, headers=h)).json()

    resp = await client.post(
        CHAT, json={"question": "那要提前几天？",
                    "conversation_id": first["conversation_id"]},
        headers=h,
    )
    body = resp.json()

    assert len(fakes["llm"].rewrite_calls) == 1, "第二轮应该触发一次改写"
    assert body["search_query"] == "请假需要提前几天提交申请？"


async def test_rewrite_does_not_leak_into_history(
    client: AsyncClient, fakes, db_session: AsyncSession
) -> None:
    """历史里存的必须是**用户原话**，不是改写后的问题。

    用户看到自己的提问被改写会很困惑；而且下一轮的历史又会被再次改写，
    越滚越偏。
    """
    fakes["llm"].rewritten = "改写后的问题内容"
    h = await auth(client)
    first = (await client.post(CHAT, json={"question": "第一问"}, headers=h)).json()
    await client.post(
        CHAT, json={"question": "那它呢？", "conversation_id": first["conversation_id"]},
        headers=h,
    )

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == first["conversation_id"])
        .order_by(Message.id)
    )).scalars().all())

    user_contents = [m.content for m in rows if m.role == "user"]
    assert "那它呢？" in user_contents
    assert "改写后的问题内容" not in user_contents


async def test_rewrite_failure_does_not_break_chat(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改写失败不能拖垮问答 —— 最坏是退化成「没有改写」。

    这条是本功能最重要的约束。改写是锦上添花，不是必需环节。
    """
    class BrokenRewriterLLM(FakeLLM):
        async def chat(self, messages, *, temperature=None, max_tokens=None) -> str:
            if self._is_rewrite(messages):
                raise LLMError("改写挂了")
            return await super().chat(messages, temperature=temperature,
                                      max_tokens=max_tokens)

    llm = BrokenRewriterLLM(answer="正常回答")
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker",
                        lambda: FakeReranker(DEFAULT_RERANK_SCORES))
    h = await auth(client)
    first = (await client.post(CHAT, json={"question": "第一问"}, headers=h)).json()

    resp = await client.post(
        CHAT, json={"question": "那第二问呢", "conversation_id": first["conversation_id"]},
        headers=h,
    )

    assert resp.status_code == 200
    assert resp.json()["answer"] == "正常回答"
    # 改写失败 -> 退回原问题
    assert resp.json()["search_query"] == "那第二问呢"


async def auth(client: AsyncClient, username: str = "chatuser") -> dict[str, str]:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ---------------------------------------------------------------------------
# POST /chat —— 正常路径
# ---------------------------------------------------------------------------
async def test_chat_creates_conversation(client: AsyncClient, fakes) -> None:
    h = await auth(client)

    resp = await client.post(CHAT, json={"question": "请假要提前几天"}, headers=h)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["conversation_id"] > 0
    assert body["answer"] == "请假需提前一天提交申请。"
    assert body["refused"] is False


async def test_chat_returns_sources(client: AsyncClient, fakes) -> None:
    """引用来源要完整返回（决策 3 的简单版引用）。"""
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "请假要提前几天"}, headers=h)).json()

    assert len(body["sources"]) == 3
    first = body["sources"][0]
    assert first["filename"] == "员工手册.pdf"
    assert first["chunk_index"] == 0
    assert first["score"] == 0.95
    assert first["text"] == "请假需提前一天提交申请"


async def test_chat_reports_retrieval_metadata(client: AsyncClient, fakes) -> None:
    """返回检索元信息 —— 答案不对时，先看检索有没有给对东西。"""
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "x"}, headers=h)).json()

    assert body["retrieved"] == 3
    assert body["top_score"] == 0.95


async def test_chat_persists_both_messages(client: AsyncClient, fakes,
                                           db_session: AsyncSession) -> None:
    """一问一答都要落库，且顺序正确。"""
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "请假要提前几天"}, headers=h)).json()
    conv_id = body["conversation_id"]

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
    )).scalars().all())

    assert [m.role for m in rows] == ["user", "assistant"]
    assert rows[0].content == "请假要提前几天"
    assert rows[1].content == "请假需提前一天提交申请。"


async def test_assistant_message_stores_sources_snapshot(
    client: AsyncClient, fakes, db_session: AsyncSession
) -> None:
    """assistant 消息要存引用来源的**原文快照**。

    排查"答案不对"时，第一件事就是确认"当时模型看到了什么"。
    只存 document_id 的话，文档重新处理或删除后就无法复现了。
    """
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "x"}, headers=h)).json()
    row = (await db_session.execute(
        select(Message).where(Message.id == body["message_id"])
    )).scalar_one()

    assert row.sources
    assert row.sources[0]["text"] == "请假需提前一天提交申请"


async def test_conversation_title_from_question(client: AsyncClient, fakes,
                                                db_session: AsyncSession) -> None:
    h = await auth(client)
    long_q = "请" * 100

    body = (await client.post(CHAT, json={"question": long_q}, headers=h)).json()
    conv = (await db_session.execute(
        select(Conversation).where(Conversation.id == body["conversation_id"])
    )).scalar_one()

    assert conv.title == "请" * 30


async def test_chat_continues_existing_conversation(client: AsyncClient, fakes) -> None:
    h = await auth(client)
    first = (await client.post(CHAT, json={"question": "第一问"}, headers=h)).json()

    second = (await client.post(
        CHAT, json={"question": "第二问", "conversation_id": first["conversation_id"]},
        headers=h,
    )).json()

    assert second["conversation_id"] == first["conversation_id"]


async def test_history_is_carried_into_prompt(client: AsyncClient, fakes) -> None:
    """多轮：第二次提问时，prompt 里要带上一轮的内容。

    这是多轮对话能做指代消解的前提（「它要提前几天？」——「它」指什么）。
    """
    h = await auth(client)
    first = (await client.post(CHAT, json={"question": "请假要提前几天"}, headers=h)).json()

    await client.post(
        CHAT, json={"question": "那病假呢", "conversation_id": first["conversation_id"]},
        headers=h,
    )

    second_call = fakes["llm"].calls[-1]
    system = second_call[0]["content"]
    assert "请假要提前几天" in system, "上一轮的提问应出现在历史里"
    assert "请假需提前一天提交申请。" in system, "上一轮的回答也应出现"


async def test_current_question_not_duplicated_in_history(client: AsyncClient, fakes) -> None:
    """当前问题不能既在历史里、又在末尾。

    历史是在写入本轮消息**之前**读的。如果顺序反了，
    模型会看到"用户问了 X"两次。
    """
    h = await auth(client)

    await client.post(CHAT, json={"question": "唯一的问题"}, headers=h)

    user_msg = fakes["llm"].calls[-1][-1]["content"]
    assert user_msg.count("唯一的问题") == 1


# ---------------------------------------------------------------------------
# 防幻觉 / 拒答
# ---------------------------------------------------------------------------
async def test_low_score_still_calls_llm(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分数很低时**也要**交给 LLM 判断，不能按分数短路。

    ⚠️ 这条测试原来是反的（断言低分短路、不调 LLM），后来被真实数据推翻：
        用户问「文档在讲什么」（元问题，问文档本身而不是文档里的知识点），
        rerank 最高只有 0.0032，被 0.01 的阈值误拒 —— 而答案就在上下文里。
        把同样的候选交给 LLM，它能正确作答；给「红烧肉怎么做」这种真无关的
        问题，它又能正确拒答（4/4 实测）。

    根因：rerank 分数跨 query 极不稳定（实测 0.0000228 ~ 0.7199，跨越五个
    数量级），「误拒的元问题」和「真无关的内容」在这个区间里重叠，不存在
    安全的阈值。所以判断权交给 LLM 和 prompt 规则。
    """
    llm = FakeLLM(answer="这份文档讲的是技术架构。")
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store",
                        lambda: FakeStore([payload(0.0032), payload(0.0011, index=1)]))
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker([0.0032, 0.0011]))
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "文档在讲什么"}, headers=h)).json()

    assert len(llm.calls) == 1, "低分也必须交给 LLM 判断，不能短路"
    assert body["refused"] is False
    assert body["answer"] == "这份文档讲的是技术架构。"


async def test_medium_score_still_calls_llm(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分数中等（灰区）时要交给 LLM 判断，不能短路。

    回归依据：实测「Windows 上怎么安装」这个**文档里确实有答案**、
    但问得含糊的问题，rerank 最高分只有 0.2785。
    """
    llm = FakeLLM(answer="根据资料，Windows 上可以这样安装。")
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store",
                        lambda: FakeStore([payload(0.2785), payload(0.1, index=1)]))
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker([0.2785, 0.1]))
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "Windows 上怎么安装"}, headers=h)).json()

    assert len(llm.calls) == 1, "灰区必须交给 LLM 判断"
    assert body["refused"] is False


async def test_llm_itself_refuses_when_context_is_irrelevant(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真正无关时由 **LLM 自己**拒答 —— 这才是现在的防线。

    实测：把明显无关的上下文给 deepseek-chat，它按 prompt 规则正确拒答
    （「红烧肉怎么做」和「公司的年假有几天」都对）。
    所以去掉分数短路不会让模型开始编答案。
    """
    llm = FakeLLM(answer=f"{REFUSAL_TEXT}。")
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker([1e-8]))
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "红烧肉怎么做"}, headers=h)).json()

    assert len(llm.calls) == 1, "要先交给 LLM，由它判断并拒答"
    assert body["refused"] is True
    assert body["answer"] == f"{REFUSAL_TEXT}。"


async def test_empty_knowledge_base_is_refused(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """知识库为空时给出拒答，而不是让模型自由发挥。"""
    llm = FakeLLM()
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore([]))
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "随便问"}, headers=h)).json()

    assert body["refused"] is True
    assert body["top_score"] is None
    assert llm.calls == []


async def test_llm_refusal_is_flagged(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型自己说"无法回答"时，要标记 refused。

    前端据此换一种展示（比如不列引用、提示换个问法）。
    """
    llm = FakeLLM(answer=f"{REFUSAL_TEXT}。")
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "文档里没有的问题"}, headers=h)).json()

    assert body["refused"] is True
    assert body["answer"] == f"{REFUSAL_TEXT}。"


# ---------------------------------------------------------------------------
# 错误处理
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "expected"), [
    ("", 422),        # schema 的 min_length=1 拦下（长度就是 0）
    ("   ", 400),     # 长度不为 0 能过 schema，被 InvalidQuestionError 拦下
    ("\t", 400),
])
async def test_blank_question_rejected(
    client: AsyncClient, fakes, question: str, expected: int
) -> None:
    """空/纯空白提问要按对应层次拦下，且 code 要正确。

    两层各管一段：schema 管长度（422），业务管语义（400）。
    「   」长度是 3，能过 schema，但作为问题毫无意义。
    """
    h = await auth(client)

    resp = await client.post(CHAT, json={"question": question}, headers=h)

    assert resp.status_code == expected, resp.text
    if expected == 400:
        assert resp.json()["code"] == "INVALID_QUESTION"


async def test_llm_failure_returns_502(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "get_llm", lambda: FakeLLM(fail=True))
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    h = await auth(client)

    resp = await client.post(CHAT, json={"question": "x"}, headers=h)

    assert resp.status_code == 502
    assert resp.json()["code"] == "LLM_ERROR"


async def test_chat_requires_auth(client: AsyncClient) -> None:
    assert (await client.post(CHAT, json={"question": "x"})).status_code == 401


# ---------------------------------------------------------------------------
# 归属隔离
# ---------------------------------------------------------------------------
async def test_cannot_continue_another_users_conversation(
    client: AsyncClient, fakes
) -> None:
    """别人的会话 id -> 404。

    ⚠️ 不能返回 403：那等于告诉调用方"这个 id 是有效的"，
    攻击者可以据此枚举出系统里有多少会话。
    不存在和不属于你，对外必须无法区分。
    """
    h1 = await auth(client, "owner")
    conv_id = (await client.post(CHAT, json={"question": "我的问题"}, headers=h1)).json()[
        "conversation_id"
    ]

    h2 = await auth(client, "intruder")
    resp = await client.post(
        CHAT, json={"question": "偷看", "conversation_id": conv_id}, headers=h2
    )

    assert resp.status_code == 404
    assert resp.json()["code"] == "CONVERSATION_NOT_FOUND"


async def test_conversation_list_is_scoped_to_user(client: AsyncClient, fakes) -> None:
    h1 = await auth(client, "owner")
    await client.post(CHAT, json={"question": "我的会话"}, headers=h1)

    h2 = await auth(client, "other")
    rows = (await client.get(CONVS, headers=h2)).json()

    assert rows == []


async def test_cannot_read_another_users_conversation(client: AsyncClient, fakes) -> None:
    h1 = await auth(client, "owner")
    conv_id = (await client.post(CHAT, json={"question": "我的问题"}, headers=h1)).json()[
        "conversation_id"
    ]

    h2 = await auth(client, "intruder")

    assert (await client.get(f"{CONVS}/{conv_id}", headers=h2)).status_code == 404


async def test_cannot_delete_another_users_conversation(client: AsyncClient, fakes) -> None:
    h1 = await auth(client, "owner")
    conv_id = (await client.post(CHAT, json={"question": "我的问题"}, headers=h1)).json()[
        "conversation_id"
    ]

    h2 = await auth(client, "intruder")
    assert (await client.delete(f"{CONVS}/{conv_id}", headers=h2)).status_code == 404

    # 原主人还能看到
    assert (await client.get(f"{CONVS}/{conv_id}", headers=h1)).status_code == 200


# ---------------------------------------------------------------------------
# GET /conversations/{id}
# ---------------------------------------------------------------------------
async def test_conversation_detail_has_messages(client: AsyncClient, fakes) -> None:
    h = await auth(client)
    conv_id = (await client.post(CHAT, json={"question": "第一问"}, headers=h)).json()[
        "conversation_id"
    ]

    body = (await client.get(f"{CONVS}/{conv_id}", headers=h)).json()

    assert body["id"] == conv_id
    assert [m["role"] for m in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["content"] == "第一问"


async def test_conversation_detail_sources_round_trip(client: AsyncClient, fakes) -> None:
    """引用来源要能原样读回来（存 JSON、读回来还是结构化数据）。"""
    h = await auth(client)
    conv_id = (await client.post(CHAT, json={"question": "x"}, headers=h)).json()[
        "conversation_id"
    ]

    body = (await client.get(f"{CONVS}/{conv_id}", headers=h)).json()
    assistant = body["messages"][1]

    assert assistant["sources"][0]["filename"] == "员工手册.pdf"
    assert assistant["sources"][0]["text"] == "请假需提前一天提交申请"


async def test_conversation_detail_missing_returns_404(client: AsyncClient, fakes) -> None:
    h = await auth(client)

    assert (await client.get(f"{CONVS}/999999", headers=h)).status_code == 404


async def test_message_order_is_chronological(client: AsyncClient, fakes) -> None:
    """多轮之后消息必须按时间正序返回。

    回归防护：取「最近 N 条」时要先倒序取再翻转 ——
    直接正序 + limit 拿到的是**最早**的若干条，不是最近的。
    """
    h = await auth(client)
    conv_id = (await client.post(CHAT, json={"question": "问题一"}, headers=h)).json()[
        "conversation_id"
    ]
    for q in ["问题二", "问题三"]:
        await client.post(CHAT, json={"question": q, "conversation_id": conv_id}, headers=h)

    body = (await client.get(f"{CONVS}/{conv_id}", headers=h)).json()
    contents = [m["content"] for m in body["messages"]]

    assert contents == ["问题一", "请假需提前一天提交申请。",
                        "问题二", "请假需提前一天提交申请。",
                        "问题三", "请假需提前一天提交申请。"]


# ---------------------------------------------------------------------------
# GET /conversations
# ---------------------------------------------------------------------------
async def test_conversation_list_shape(client: AsyncClient, fakes) -> None:
    h = await auth(client)
    await client.post(CHAT, json={"question": "标题来源"}, headers=h)

    rows = (await client.get(CONVS, headers=h)).json()

    assert len(rows) == 1
    assert rows[0]["title"] == "标题来源"
    assert "created_at" in rows[0]


async def test_most_recently_updated_conversation_is_first(
    client: AsyncClient, fakes
) -> None:
    """最近聊过的会话排最前。

    回归防护：新消息写进 messages 表**不会**碰 conversations 行，
    onupdate 不会触发 —— 不显式 touch 的话顺序永远按创建时间。
    """
    h = await auth(client)
    first = (await client.post(CHAT, json={"question": "第一个"}, headers=h)).json()[
        "conversation_id"
    ]
    second = (await client.post(CHAT, json={"question": "第二个"}, headers=h)).json()[
        "conversation_id"
    ]

    # 回到第一个继续聊
    await client.post(CHAT, json={"question": "再说一句", "conversation_id": first}, headers=h)

    rows = (await client.get(CONVS, headers=h)).json()

    assert rows[0]["id"] == first, f"应排到最前，实际顺序 {[r['id'] for r in rows]}"
    assert second in [r["id"] for r in rows]


# ---------------------------------------------------------------------------
# DELETE /conversations/{id}
# ---------------------------------------------------------------------------
async def test_delete_conversation(client: AsyncClient, fakes) -> None:
    h = await auth(client)
    conv_id = (await client.post(CHAT, json={"question": "问题"}, headers=h)).json()[
        "conversation_id"
    ]

    resp = await client.delete(f"{CONVS}/{conv_id}", headers=h)

    assert resp.status_code == 204
    assert resp.content == b""
    assert (await client.get(f"{CONVS}/{conv_id}", headers=h)).status_code == 404


async def test_delete_removes_messages_too(client: AsyncClient, fakes,
                                           db_session: AsyncSession) -> None:
    """删会话必须连消息一起删。

    回归防护：messages.conversation_id 是外键，且 SQLite 开了
    PRAGMA foreign_keys=ON。不先删消息直接删会话会报
    FOREIGN KEY constraint failed。
    """
    h = await auth(client)
    conv_id = (await client.post(CHAT, json={"question": "问题"}, headers=h)).json()[
        "conversation_id"
    ]

    await client.delete(f"{CONVS}/{conv_id}", headers=h)

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == conv_id)
    )).scalars().all())
    assert rows == []


async def test_delete_missing_conversation_returns_404(client: AsyncClient, fakes) -> None:
    h = await auth(client)

    assert (await client.delete(f"{CONVS}/999999", headers=h)).status_code == 404


async def test_conversation_endpoints_require_auth(client: AsyncClient) -> None:
    assert (await client.get(CONVS)).status_code == 401
    assert (await client.get(f"{CONVS}/1")).status_code == 401
    assert (await client.delete(f"{CONVS}/1")).status_code == 401
