"""流式问答（SSE）的测试。

打桩：假 embedder / 向量库 / reranker / LLM（流式版），真实数据库。

重点覆盖：
    1. 事件协议：meta -> delta* -> done，顺序和字段
    2. 引用来源在**第一个**事件里就发出（不等生成完）
    3. 短路时也发完整序列（meta + delta + done），前端不用特判
    4. 提问先落库（生成失败也不丢问题）
    5. 出错时发 error 事件（状态码已锁定 200，只能靠事件报错）
    6. 出错时把已生成的部分存下来
    7. SSE 响应头（中文编码、禁用缓冲）
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.v1.chat as chat_module
from app.core.exceptions import LLMError
from app.models.conversation import Message
from app.rag.prompt import REFUSAL_TEXT
from app.rag.vector_store import ScoredPayload

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
STREAM = "/api/v1/chat/stream"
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
    def __init__(self, hits: list[ScoredPayload] | None = None) -> None:
        self.hits = hits if hits is not None else DEFAULT_HITS

    async def search(self, vector, limit, *, project_id: int, sparse_vector=None):
        return self.hits[:limit]


class FakeReranker:
    def __init__(self, scores: list[float] | None = None) -> None:
        self.scores = scores or [0.95, 0.80, 0.60]

    async def rerank(self, query, documents, *, top_n=None):
        from app.rag.reranker import RerankResult

        n = min(top_n or len(documents), len(documents), len(self.scores))
        return [RerankResult(index=i, score=self.scores[i]) for i in range(n)]


class FakeLLM:
    """流式版：把预置答案切成小块 yield。"""

    def __init__(self, answer: str = "请假需提前一天。", *,
                 chunks: list[str] | None = None, fail_after: int | None = None) -> None:
        self.answer = answer
        self.chunks = chunks
        self.fail_after = fail_after
        self.calls: list[list[dict]] = []

    async def chat(self, messages, *, temperature=None, max_tokens=None) -> str:
        self.calls.append(messages)
        return self.answer

    async def _pieces(self):
        if self.chunks is not None:
            return self.chunks
        return [self.answer[i:i + 3] for i in range(0, len(self.answer), 3)]

    async def _gen(self):
        pieces = await self._pieces()
        for i, piece in enumerate(pieces):
            if self.fail_after is not None and i >= self.fail_after:
                raise LLMError("流中断了")
            yield piece

    def chat_stream(self, messages, *, temperature=None, max_tokens=None):
        self.calls.append(messages)
        return self._gen()


def payload(score: float, *, index: int = 0,
            text: str = "请假需提前一天提交申请",
            filename: str = "员工手册.pdf") -> ScoredPayload:
    return ScoredPayload(
        score=score,
        payload={"document_id": 1, "chunk_index": index, "text": text, "filename": filename},
    )


DEFAULT_HITS = [payload(0.95, index=0), payload(0.80, index=1), payload(0.60, index=2)]


def install(monkeypatch: pytest.MonkeyPatch, *, llm=None, store=None, reranker=None):
    llm = llm or FakeLLM()
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: store or FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: reranker or FakeReranker())
    return llm


async def auth(client: AsyncClient, username: str = "streamuser") -> dict[str, str]:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def parse_sse(text: str) -> list[dict]:
    """把 SSE 响应体解析成事件列表。

    顺便充当"协议解析器"的参考实现 —— 前端写的是同一套逻辑。
    """
    events = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block.startswith("data:"):
            continue
        events.append(json.loads(block[len("data:"):].strip()))
    return events


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_stream_event_sequence(client: AsyncClient, monkeypatch) -> None:
    install(monkeypatch)
    h = await auth(client)

    resp = await client.post(STREAM, json={"question": "请假要几天"}, headers=h)

    assert resp.status_code == 200
    types = [e["type"] for e in parse_sse(resp.text)]
    assert types[0] == "meta"
    assert types[-1] == "done"
    assert set(types[1:-1]) == {"delta"}


async def test_stream_deltas_reconstruct_answer(client: AsyncClient, monkeypatch) -> None:
    install(monkeypatch, llm=FakeLLM(answer="请假需提前一天提交申请。"))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "x"}, headers=h)).text)

    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert deltas == "请假需提前一天提交申请。"


async def test_stream_done_carries_full_answer(client: AsyncClient, monkeypatch) -> None:
    """done 事件要带完整答案，供前端校正累积结果。

    网络抖动导致丢包时，累积的 deltas 会和真实答案不一致 ——
    以 done 里的 answer 为准。
    """
    install(monkeypatch, llm=FakeLLM(answer="完整答案在这里。"))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "x"}, headers=h)).text)
    done = events[-1]

    assert done["answer"] == "完整答案在这里。"
    assert done["message_id"] > 0
    assert done["refused"] is False


async def test_meta_is_first_and_carries_sources(client: AsyncClient, monkeypatch) -> None:
    """引用来源要在**第一个**事件里发出。

    它来自检索、不依赖模型输出，所以没必要等生成完 ——
    用户能边看答案边看依据。
    """
    install(monkeypatch)
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "x"}, headers=h)).text)
    meta = events[0]

    assert meta["type"] == "meta"
    assert meta["conversation_id"] > 0
    assert len(meta["sources"]) == 3
    assert meta["sources"][0]["filename"] == "员工手册.pdf"
    assert meta["retrieved"] == 3
    assert meta["top_score"] == 0.95


async def test_stream_saves_messages(client: AsyncClient, monkeypatch,
                                     db_session: AsyncSession) -> None:
    install(monkeypatch, llm=FakeLLM(answer="回答内容"))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "问题内容"}, headers=h)).text)
    conv_id = events[0]["conversation_id"]

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
    )).scalars().all())

    assert [m.role for m in rows] == ["user", "assistant"]
    assert rows[0].content == "问题内容"
    assert rows[1].content == "回答内容"
    assert rows[1].sources


# ---------------------------------------------------------------------------
# 短路
# ---------------------------------------------------------------------------
async def test_empty_knowledge_base_emits_full_sequence(client: AsyncClient, monkeypatch) -> None:
    """知识库为空（一个候选都没有）时要发完整的事件序列（meta + delta + done）。

    这样前端**不用特判**：看到 meta 就建气泡，看到 delta 就追加，
    看到 done 就收尾。缺任何一个都会让前端的处理逻辑多一个分支。

    ⚠️ 注意短路条件只有「没有候选」，**不含**「分数低」——
        低分（比如元问题「文档在讲什么」的 0.0032）必须交给 LLM 判断，
        详见 test_low_score_still_calls_llm。
    """
    llm = install(monkeypatch, store=FakeStore([]))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "知识库还空着"}, headers=h)).text)

    assert [e["type"] for e in events] == ["meta", "delta", "done"]
    assert events[0]["sources"] == []
    assert events[0]["retrieved"] == 0
    assert events[1]["text"] == REFUSAL_TEXT
    assert events[2]["refused"] is True
    assert llm.calls == [], "没有候选时不该调 LLM"


async def test_low_score_still_streams_from_llm(client: AsyncClient, monkeypatch) -> None:
    """分数很低也要交给 LLM —— 不能按分数短路。

    回归依据：用户问「文档在讲什么」（元问题），真实 rerank 最高只有 0.0032，
    被 0.01 的阈值误拒，而答案就在上下文里。详见 config 里的说明。
    """
    llm = install(monkeypatch,
                  store=FakeStore([payload(0.0032), payload(0.0011, index=1)]),
                  reranker=FakeReranker([0.0032, 0.0011]),
                  llm=FakeLLM(answer="讲的是技术架构。"))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "文档在讲什么"}, headers=h)).text)

    assert len(llm.calls) == 1, "低分也必须交给 LLM"
    assert events[-1]["answer"] == "讲的是技术架构。"
    assert events[-1]["refused"] is False


async def test_empty_knowledge_base_still_saves_messages(client: AsyncClient, monkeypatch,
                                                         db_session: AsyncSession) -> None:
    """短路时提问和拒答也要进历史 —— 用户能看到自己问过什么。"""
    install(monkeypatch, store=FakeStore([]))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "没资料的问题"}, headers=h)).text)
    conv_id = events[0]["conversation_id"]

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
    )).scalars().all())

    assert [m.role for m in rows] == ["user", "assistant"]
    assert rows[1].content == REFUSAL_TEXT
    assert rows[1].sources == []


# ---------------------------------------------------------------------------
# 多轮
# ---------------------------------------------------------------------------
async def test_stream_carries_history(client: AsyncClient, monkeypatch) -> None:
    llm = install(monkeypatch, llm=FakeLLM(answer="第一轮回答"))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "第一轮提问"}, headers=h)).text)
    conv_id = events[0]["conversation_id"]

    await client.post(STREAM, json={"question": "第二轮提问", "conversation_id": conv_id},
                      headers=h)

    system = llm.calls[-1][0]["content"]
    assert "第一轮提问" in system
    assert "第一轮回答" in system


async def test_stream_continues_conversation(client: AsyncClient, monkeypatch) -> None:
    install(monkeypatch)
    h = await auth(client)

    first = parse_sse((await client.post(
        STREAM, json={"question": "第一问"}, headers=h)).text)
    second = parse_sse((await client.post(
        STREAM, json={"question": "第二问",
                      "conversation_id": first[0]["conversation_id"]}, headers=h)).text)

    assert second[0]["conversation_id"] == first[0]["conversation_id"]


# ---------------------------------------------------------------------------
# 错误处理
# ---------------------------------------------------------------------------
async def test_llm_failure_emits_error_event(client: AsyncClient, monkeypatch) -> None:
    """LLM 失败要发 error 事件。

    回归重点：流一旦开始，响应头就已发出、状态码锁定 200，
    **无法再改成 502**。只能靠事件告诉前端出错了 ——
    这是流式接口最容易漏的一点（前端看到 200 就以为成功）。
    """
    install(monkeypatch, llm=FakeLLM(chunks=["好", "的"], fail_after=1))
    h = await auth(client)

    resp = await client.post(STREAM, json={"question": "x"}, headers=h)

    assert resp.status_code == 200, "流已开始，状态码只能是 200"
    events = parse_sse(resp.text)
    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "LLM_ERROR"


async def test_partial_answer_is_saved_on_failure(client: AsyncClient, monkeypatch,
                                                  db_session: AsyncSession) -> None:
    """出错时要把已生成的部分存下来。

    用户已经通过 delta 看到那部分内容了。不存的话，刷新页面
    那段答案会凭空消失 —— 比存一段不完整的更让人困惑。
    """
    install(monkeypatch, llm=FakeLLM(chunks=["前半段", "后半段"], fail_after=1))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "x"}, headers=h)).text)
    conv_id = events[0]["conversation_id"]

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
    )).scalars().all())

    assert len(rows) == 2
    assert rows[1].content == "前半段", "应存下已生成的部分"


async def test_question_saved_even_if_llm_fails(client: AsyncClient, monkeypatch,
                                                db_session: AsyncSession) -> None:
    """模型失败时，提问也不能丢。

    否则用户会看到自己的问题凭空消失 —— 比看到错误提示更糟。
    """
    install(monkeypatch, llm=FakeLLM(chunks=[], fail_after=0))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "我的问题"}, headers=h)).text)
    conv_id = events[0]["conversation_id"]

    rows = list((await db_session.execute(
        select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
    )).scalars().all())

    assert rows[0].content == "我的问题"


async def test_empty_answer_emits_error(client: AsyncClient, monkeypatch) -> None:
    """流正常结束但一个字都没有 -> 报错，不能静默存空回答。

    存一条空回答会让历史里出现没有内容的记录，事后无从判断是
    "模型没说话"还是"存的时候出了问题"。
    """
    install(monkeypatch, llm=FakeLLM(chunks=[]))
    h = await auth(client)

    events = parse_sse((await client.post(
        STREAM, json={"question": "x"}, headers=h)).text)

    assert events[-1]["type"] == "error"


# ---------------------------------------------------------------------------
# 流开始前的错误 -> 正常 HTTP 状态码
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "expected"), [
    ("", 422),
    ("   ", 400),
])
async def test_blank_question_before_stream(client: AsyncClient, monkeypatch,
                                            question: str, expected: int) -> None:
    """提问非法时能在流开始**之前**发现，所以能返回正常状态码。

    prepare() 阶段全是 await 完成的确定动作 —— 这正是把它和
    流式生成拆开的意义：能在流开始前做完的检查都放前面。
    """
    install(monkeypatch)
    h = await auth(client)

    resp = await client.post(STREAM, json={"question": question}, headers=h)

    assert resp.status_code == expected


async def test_missing_conversation_before_stream(client: AsyncClient, monkeypatch) -> None:
    install(monkeypatch)
    h = await auth(client)

    resp = await client.post(
        STREAM, json={"question": "x", "conversation_id": 999999}, headers=h
    )

    assert resp.status_code == 404
    assert resp.json()["code"] == "CONVERSATION_NOT_FOUND"


async def test_cannot_stream_into_another_users_conversation(
    client: AsyncClient, monkeypatch
) -> None:
    install(monkeypatch)
    h1 = await auth(client, "owner_user")
    events = parse_sse((await client.post(
        STREAM, json={"question": "我的问题"}, headers=h1)).text)
    conv_id = events[0]["conversation_id"]

    h2 = await auth(client, "intruder_user")
    resp = await client.post(
        STREAM, json={"question": "偷看", "conversation_id": conv_id}, headers=h2
    )

    assert resp.status_code == 404


async def test_stream_requires_auth(client: AsyncClient) -> None:
    assert (await client.post(STREAM, json={"question": "x"})).status_code == 401


# ---------------------------------------------------------------------------
# 响应头与协议细节
# ---------------------------------------------------------------------------
async def test_sse_headers(client: AsyncClient, monkeypatch) -> None:
    """响应头三行都有必要，缺一个都会出问题。

    - text/event-stream  否则浏览器不当事件流处理
    - charset=utf-8      否则中文乱码
    - no-cache / X-Accel-Buffering
                         否则中间层（尤其 nginx）会攒着一起发，
                         "流式"退化成"等全部生成完再一次性返回"
    """
    install(monkeypatch)
    h = await auth(client)

    resp = await client.post(STREAM, json={"question": "x"}, headers=h)

    assert resp.headers["content-type"].startswith("text/event-stream")
    assert "utf-8" in resp.headers["content-type"]
    assert "no-cache" in resp.headers.get("cache-control", "")
    assert resp.headers.get("x-accel-buffering") == "no"


async def test_frames_use_sse_format(client: AsyncClient, monkeypatch) -> None:
    """每条事件必须是 `data: <json>` 加空行的标准 SSE 帧。"""
    install(monkeypatch)
    h = await auth(client)

    text = (await client.post(STREAM, json={"question": "x"}, headers=h)).text

    assert text.count("data: ") >= 3
    assert "\n\n" in text


async def test_chinese_is_not_escaped(client: AsyncClient, monkeypatch) -> None:
    """中文不能被转成 \\uXXXX。

    ensure_ascii=True（默认）会把每个中文字符变成 6 字节转义码，
    传输量翻几倍，而且日志里看不出在说什么。
    """
    install(monkeypatch, llm=FakeLLM(answer="中文答案"))
    h = await auth(client)

    text = (await client.post(STREAM, json={"question": "x"}, headers=h)).text

    assert "中文答案" in text
    assert "\\u4e2d" not in text
