"""`/chat/stream?mode=agent` 的测试（Sprint 4 Step 4.9）。

假实现复用 `test_chat_agent_api.py` 里的那一套（脚本化模型 + 假检索链），
不重复抄一遍 —— 两份「假模型」迟早会漂移，而漂移的那份会悄悄失去覆盖。

重点覆盖：
    1. 事件顺序：tool_call → tool_result → meta → delta → done
    2. **工具失败只发 ok=false，整条流继续**（3.6 的分界线）
    3. 未知工具 -> error 事件（流已开始，改不了状态码了）
    4. SSE 响应头三行齐全
    5. rag 模式**不受新事件影响**（回归）
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.v1.chat as chat_module
from app.agent.graph import TRUNCATED_TEXT
from app.core.config import settings
from app.models.conversation import Message
from tests.test_chat_agent_api import (
    KNOWLEDGE_TOOL,
    FakeEmbedder,
    FakeLLM,
    FakeReranker,
    FakeStore,
    ScriptedModel,
    answer,
    auth,
    tool_call,
    use_model,
)

STREAM = "/api/v1/chat/stream"
CONVS = "/api/v1/conversations"


def parse_sse(text: str) -> list[dict]:
    """把 SSE 响应体解析成事件列表（与前端同一套逻辑的参考实现）。"""
    events = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block.startswith("data:"):
            continue
        events.append(json.loads(block[len("data:") :].strip()))
    return events


def types_of(events: list[dict]) -> list[str]:
    return [e["type"] for e in events]


class StreamingFakeLLM(FakeLLM):
    """在 `FakeLLM` 上补出流式生成。

    为什么需要：本文件有一条 rag 流式的回归测试，而 rag 的 `/chat/stream`
    走的是 `llm.chat_stream`；`FakeLLM`（为 agent 测试写的）对它是直接抛错的。
    """

    async def chat_stream(self, messages, *, temperature=None, max_tokens=None):
        text = await self.chat(
            messages, temperature=temperature, max_tokens=max_tokens
        )
        for ch in text:  # 逐字发，尽量贴近真实流式的行为
            yield ch


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch):
    llm = StreamingFakeLLM()
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FakeStore())
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    return {"llm": llm}


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_agent_stream_event_sequence(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整事件序列，且顺序正确。"""
    model = ScriptedModel([tool_call(args={"query": "年假几天"}), answer("满一年 5 天。")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream")

    resp = await client.post(
        STREAM, json={"question": "年假几天", "mode": "agent"}, headers=h
    )

    assert resp.status_code == 200, resp.text
    events = parse_sse(resp.text)
    assert types_of(events) == ["tool_call", "tool_result", "meta", "delta", "done"]

    call, result = events[0], events[1]
    assert call["index"] == 1
    assert call["name"] == KNOWLEDGE_TOOL
    assert call["args"] == {"query": "年假几天"}
    assert result["index"] == 1, "index 要与 tool_call 配上"
    assert result["ok"] is True
    assert isinstance(result["ms"], int)

    assert events[3]["text"] == "满一年 5 天。"
    assert events[4]["answer"] == "满一年 5 天。"


async def test_tool_call_arrives_before_tool_result(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 进度事件必须在工具**执行前**发出去。

    等它跑完再发就失去意义了 —— agent 模式下最长的等待就是"正在调工具"。
    """
    model = ScriptedModel([tool_call(), answer("好")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream2")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    assert events[0]["type"] == "tool_call"
    assert events[1]["type"] == "tool_result"


async def test_agent_stream_without_tools(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不调工具时没有进度事件，只有 meta/delta/done。"""
    model = ScriptedModel([answer("直接回答。")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream3")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    assert types_of(events) == ["meta", "delta", "done"]


async def test_meta_comes_after_tool_events(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ agent 模式下 `meta` **最后**才发，这是与 rag 路径的有意差异。

    rag 的"开头先发引用"建立在"引用在生成前就确定了"之上；
    agent 模式下 Knowledge 工具可能第 2 步才被调用，这个前提不成立。
    """
    model = ScriptedModel([tool_call(), answer("好")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream4")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    assert types_of(events).index("meta") > types_of(events).index("tool_result")


async def test_multiple_tool_calls_get_distinct_indexes(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续两轮工具 -> index 递增，前端才能把 call/result 配对。"""
    model = ScriptedModel(
        [
            tool_call(args={"query": "a"}, call_id="c1"),
            tool_call(args={"query": "b"}, call_id="c2"),
            answer("好"),
        ]
    )
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream5")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    calls = [e for e in events if e["type"] == "tool_call"]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [c["index"] for c in calls] == [1, 2]
    assert [r["index"] for r in results] == [1, 2]


# ---------------------------------------------------------------------------
# 失败处理（3.6 分界线）
# ---------------------------------------------------------------------------
async def test_tool_failure_does_not_break_the_stream(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 工具失败只体现在 `ok=false` 上，**整条流继续**。

    数据类错误会作为结果回给模型，它可以换个工具或如实说明哪项没查到。
    前端该展示"这项没查到"，而不是弹错误框。

    ⚠️ 这里必须抛 `VectorStoreError`（AppError 子类）而不是 `RuntimeError`：
       前者是**数据类**错误（向量库暂时出问题），工具会把它转成失败结果；
       后者是编程错误，按 3.6 的设计**必须抛穿**，那会让整条流以 error 结束。
       —— 我第一版写的就是 RuntimeError，测试失败是测试错，不是代码错。
    """
    from app.core.exceptions import VectorStoreError

    class FailingStore(FakeStore):
        async def search(self, vector, limit, *, project_id: int, sparse_vector=None):
            raise VectorStoreError("模拟向量库暂时不可用")

    monkeypatch.setattr(chat_module, "get_vector_store", lambda: FailingStore())
    model = ScriptedModel([tool_call(), answer("制度那部分暂时查不到。")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream6")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    assert resp.status_code == 200, resp.text
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"] is False
    assert result["error_code"] == "VECTOR_STORE_ERROR"
    # 流没有中断：后面还有正常答案
    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == "制度那部分暂时查不到。"


async def test_unknown_tool_yields_error_event(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未知工具是**配置类**错误 -> error 事件。

    ⚠️ 这时流已经开始、响应头已发出，所以**不能再改状态码**，
       只能靠 error 事件告诉前端。这正是流式接口最容易踩的坑。
    """
    model = ScriptedModel([tool_call(name="no_such_tool")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream7")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    assert resp.status_code == 200, "流已开始，HTTP 层面仍是 200"
    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "AGENT_ERROR"


async def test_truncated_run_still_returns_answer(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """达到步数上限时也要正常收尾（发 done，不是 error）。"""
    monkeypatch.setattr(settings, "AGENT_MAX_STEPS", 1)
    model = ScriptedModel([tool_call()])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream8")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    events = parse_sse(resp.text)

    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == TRUNCATED_TEXT


# ---------------------------------------------------------------------------
# 响应头与落库
# ---------------------------------------------------------------------------
async def test_agent_stream_headers(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSE 响应头三行缺一不可（`X-Accel-Buffering` 最容易漏）。"""
    model = ScriptedModel([answer("好")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream9")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)

    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"


async def test_agent_stream_persists_trace(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """流式路径同样要把工具轨迹落库。"""
    model = ScriptedModel([tool_call(), answer("好")])
    use_model(monkeypatch, model)
    h = await auth(client, "agentstream10")

    resp = await client.post(STREAM, json={"question": "x", "mode": "agent"}, headers=h)
    done = parse_sse(resp.text)[-1]

    stored = (
        await db_session.execute(select(Message).where(Message.id == done["message_id"]))
    ).scalar_one()
    assert stored.tool_calls is not None
    assert stored.tool_calls[0]["name"] == KNOWLEDGE_TOOL


# ---------------------------------------------------------------------------
# 回归：rag 流式不受影响
# ---------------------------------------------------------------------------
async def test_rag_stream_emits_no_tool_events(
    client: AsyncClient, fakes
) -> None:
    """rag 模式不该出现任何 tool_call / tool_result 事件。

    新增事件类型最容易犯的错是"顺手给所有模式都发了" ——
    老前端会忽略它们，所以**功能上看不出来**，但协议语义已经错了。
    """
    h = await auth(client, "ragstream1")

    resp = await client.post(STREAM, json={"question": "年假几天"}, headers=h)
    events = parse_sse(resp.text)

    assert "tool_call" not in types_of(events)
    assert "tool_result" not in types_of(events)
    assert types_of(events)[0] == "meta", "rag 仍然是开头先发引用"
    assert types_of(events)[-1] == "done"


async def test_rag_non_stream_still_works(client: AsyncClient, fakes) -> None:
    """非流式 rag 也不能受影响（默认 mode 的行为是硬门槛）。"""
    h = await auth(client, "ragstream2")

    resp = await client.post("/api/v1/chat", json={"question": "年假几天"}, headers=h)

    assert resp.status_code == 200, resp.text
    assert resp.json()["mode"] == "rag"
    assert resp.json()["tool_calls"] is None
