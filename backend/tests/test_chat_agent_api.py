"""`/chat?mode=agent` 的接口测试（Sprint 4）。

打桩方式与 test_chat_api.py 一致（假向量库 / 假 embedder / 假 reranker），
**额外**把 Agent 的对话模型换成一个脚本化的假模型 ——
于是"模型决定调哪个工具"这件事在接口层也能被精确控制，且零 API 成本。

重点覆盖：
    1. 默认 mode=rag，且 rag 的响应里 `tool_calls` 是 null（不是空数组）
    2. agent 模式真的能调 Knowledge 工具、拿到引用、并且落库
    3. **工具轨迹里不能出现 user_id**（越权防护在真实请求链路上也成立）
    4. 达到步数上限时是 200 + truncated，不是 500
    5. 未知工具名是 500 AGENT_ERROR（配置类错误要看得见）
    6. agent 模式同样做会话归属校验（404）
    7. 会话详情接口能返回工具轨迹
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.v1.chat as chat_module
from app.agent.graph import TRUNCATED_TEXT
from app.core.config import settings
from app.models.conversation import Message
from app.models.user import User
from app.rag.reranker import RerankResult
from app.rag.vector_store import ScoredPayload

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
CHAT = "/api/v1/chat"
CONVS = "/api/v1/conversations"
PASSWORD = "MyP@ssw0rd!2024"
KNOWLEDGE_TOOL = "search_knowledge_base"


# ---------------------------------------------------------------------------
# 假实现
# ---------------------------------------------------------------------------
class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 8

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 8 for _ in texts]


class FakeStore:
    def __init__(self) -> None:
        self.hits = [
            ScoredPayload(
                score=0.9,
                payload={
                    "document_id": 7,
                    "chunk_index": 2,
                    "text": "年假天数根据工龄计算，满一年享 5 天。",
                    "filename": "休假制度.md",
                },
            )
        ]

    async def search(self, vector, limit, *, project_id: int, sparse_vector=None):
        return self.hits[:limit]


class FakeReranker:
    async def rerank(self, query, documents, *, top_n=None):
        n = len(documents) if top_n is None else min(top_n, len(documents))
        return [RerankResult(index=i, score=0.95 - i * 0.05) for i in range(n)]


class FakeLLM:
    """按 system prompt 区分「查询改写」和「生成回答」两种调用。

    agent 模式只用它做改写（生成由 Agent 模型负责）；
    rag 模式两者都用（有几个测试要跑默认模式，会走到生成）。
    """

    REWRITE_MARK = "查询改写助手"

    def __init__(self, answer: str = "这是 RAG 模式的回答。") -> None:
        self.answer = answer
        self.rewrite_calls: list[list[dict]] = []
        # 单独记"生成回答"的调用，便于断言 agent 模式**没有**走这条路
        self.gen_calls: list[list[dict]] = []

    async def chat(self, messages, *, temperature=None, max_tokens=None) -> str:
        if any(
            self.REWRITE_MARK in (m.get("content") or "")
            for m in messages
            if m.get("role") == "system"
        ):
            self.rewrite_calls.append(messages)
            user = next(m["content"] for m in messages if m["role"] == "user")
            return user.split("【当前问题】")[-1].strip()
        self.gen_calls.append(messages)
        return self.answer

    def chat_stream(self, messages, *, temperature=None, max_tokens=None):
        raise AssertionError("本文件的测试不走流式")


class ScriptedModel:
    """脚本化的 Agent 模型：按顺序返回预设消息。"""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[list] = []
        self.bound_tools: list = []

    def bind_tools(self, tools, **kwargs):
        self.bound_tools = list(tools)
        return self

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        if not self.script:
            raise AssertionError("假模型脚本用完了 —— 图比预期多跑了一轮")
        return self.script.pop(0)


def answer(text: str):
    from langchain_core.messages import AIMessage

    return AIMessage(content=text)


def tool_call(name: str = KNOWLEDGE_TOOL, args: dict | None = None, call_id: str = "c1"):
    from langchain_core.messages import AIMessage

    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": args if args is not None else {"query": "年假几天"},
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch):
    """把外部服务全换成假的；模型由测试自行决定脚本。

    返回一个 dict，其中 `model` 字段可由测试替换（重新 setattr）。
    """
    llm = FakeLLM()
    store = FakeStore()
    monkeypatch.setattr(chat_module, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_module, "get_vector_store", lambda: store)
    monkeypatch.setattr(chat_module, "get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(chat_module, "get_reranker", lambda: FakeReranker())
    return {"llm": llm, "store": store}


def use_model(monkeypatch: pytest.MonkeyPatch, model: ScriptedModel) -> None:
    monkeypatch.setattr(chat_module, "get_chat_model", lambda: model)


async def auth(client: AsyncClient, username: str = "agentuser") -> dict[str, str]:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ---------------------------------------------------------------------------
# 默认模式：rag 行为不变
# ---------------------------------------------------------------------------
async def test_default_mode_is_rag_and_has_null_tool_calls(
    client: AsyncClient, fakes
) -> None:
    """不传 mode 时走 rag，且 `tool_calls` 是 **null**（不是空数组）。

    None 与 [] 语义不同：
        None = "这个模式不适用工具轨迹"
        []   = "调用了 0 次工具"
    前端据此决定要不要渲染轨迹区块。混在一起就分不清了。
    """
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "年假几天"}, headers=h)).json()

    assert body["mode"] == "rag"
    assert body["tool_calls"] is None
    assert body["steps"] is None
    assert body["truncated"] is False


async def test_rag_mode_does_not_need_the_agent_model(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ rag 模式**不能**去构造 Agent 模型。

    构造它会创建第二条通往 DeepSeek 的客户端；如果 rag 路径也碰它，
    就等于"用不上的东西也要初始化"，配置缺失时连纯 RAG 都跑不了。
    """

    def _boom():
        raise AssertionError("rag 模式不该构造 Agent 模型")

    monkeypatch.setattr(chat_module, "get_chat_model", _boom)
    h = await auth(client)

    resp = await client.post(CHAT, json={"question": "年假几天"}, headers=h)

    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# agent 模式：正常路径
# ---------------------------------------------------------------------------
async def test_agent_mode_calls_knowledge_tool(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = ScriptedModel([tool_call(args={"query": "年假几天"}), answer("满一年 5 天。")])
    use_model(monkeypatch, model)
    h = await auth(client)

    body = (
        await client.post(CHAT, json={"question": "年假几天", "mode": "agent"}, headers=h)
    ).json()

    assert body["mode"] == "agent"
    assert body["answer"] == "满一年 5 天。"
    assert body["steps"] == 2
    assert body["truncated"] is False
    assert len(body["tool_calls"]) == 1
    trace = body["tool_calls"][0]
    assert trace["name"] == KNOWLEDGE_TOOL
    assert trace["args"] == {"query": "年假几天"}
    assert trace["ok"] is True
    assert isinstance(trace["ms"], int)
    # ⚠️ agent 模式的回答来自 **Agent 模型**，不是 RAG 的 llm.chat ——
    #    走错路的话，答案照样能出来，但工具调用就形同虚设了。
    assert fakes["llm"].gen_calls == [], "agent 模式不该走 RAG 的生成路径"


async def test_agent_mode_returns_sources_from_the_tool(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """引用必须真的来自检索（用的是假向量库里的那条 payload）。"""
    model = ScriptedModel([tool_call(), answer("满一年 5 天。")])
    use_model(monkeypatch, model)
    h = await auth(client)

    body = (
        await client.post(CHAT, json={"question": "年假几天", "mode": "agent"}, headers=h)
    ).json()

    assert len(body["sources"]) == 1
    src = body["sources"][0]
    assert src["document_id"] == 7
    assert src["chunk_index"] == 2
    assert src["filename"] == "休假制度.md"
    assert "工龄" in src["text"], "引用要带原文快照"
    assert body["retrieved"] == 1
    assert body["top_score"] == pytest.approx(0.95)


async def test_agent_trace_carries_tool_meta(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轨迹里要能看到 **实际用于检索的（改写后的）问题**。

    检索没命中时，这一段常常是唯一能解释原因的线索。
    """
    model = ScriptedModel([tool_call(args={"query": "那病假呢？"}), answer("好")])
    use_model(monkeypatch, model)
    h = await auth(client)

    body = (
        await client.post(
            CHAT, json={"question": "那病假呢？", "mode": "agent"}, headers=h
        )
    ).json()

    meta = body["tool_calls"][0]["meta"]
    assert meta["tool"] == KNOWLEDGE_TOOL
    assert meta["search_query"] == "那病假呢？"
    assert meta["retrieved"] == 1


async def test_agent_mode_without_tool_calls(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型直接答（不调工具）时，轨迹是**空数组**而非 null。

    这里与 rag 模式的 null 形成对照：agent 模式确实"调用了 0 次工具"。
    """
    model = ScriptedModel([answer("年假是 5 天。")])
    use_model(monkeypatch, model)
    h = await auth(client)

    body = (
        await client.post(CHAT, json={"question": "年假几天", "mode": "agent"}, headers=h)
    ).json()

    assert body["tool_calls"] == []
    assert body["steps"] == 1
    assert body["sources"] == []


async def test_agent_mode_ignores_top_k_and_top_n(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """top_k / top_n 是固定流水线的调参，agent 模式下由模型决定条数。

    传了不报错（向后兼容），但不应影响行为。
    """
    model = ScriptedModel([answer("直接答")])
    use_model(monkeypatch, model)
    h = await auth(client)

    resp = await client.post(
        CHAT,
        json={"question": "x", "mode": "agent", "top_k": 3, "top_n": 1},
        headers=h,
    )

    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 安全：身份不进模型参数、也不进轨迹
# ---------------------------------------------------------------------------
async def test_agent_bound_schema_has_no_identity_field(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 真实请求链路上，绑定给模型的 schema 里不能有身份字段。"""
    model = ScriptedModel([answer("x")])
    use_model(monkeypatch, model)
    h = await auth(client)

    await client.post(CHAT, json={"question": "x", "mode": "agent"}, headers=h)

    assert model.bound_tools, "必须把工具绑给模型"
    props = model.bound_tools[0]["function"]["parameters"]["properties"]
    assert "user_id" not in props


async def test_agent_tool_receives_authenticated_user_id(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """⚠️ 工具拿到的 `user_id` 必须来自**登录态**。

    这条是 3.4 规则 ① 在**真实链路**上的验证：
        JWT → get_current_user → AgentService → ToolContext → 工具

    之前只测过"schema 里没有 user_id"（那是"模型填不了"），
    却没测过"代码注入的那个值对不对"（那是"注入得对不对"）。
    两者缺一不可 —— 注入错了照样查别人的数据，而且不报错。

    为了让断言有区分度，这里注册两个用户并用**第二个**：
    如果代码把 user_id 写死成 1，这条会失败。
    """
    import app.services.agent_service as agent_service_module

    seen: dict = {}

    class SpyTool:
        name = KNOWLEDGE_TOOL
        description = "间谍工具"
        parameters = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

        async def run(self, args, ctx):
            from app.agent.tools.base import ToolResult

            seen["user_id"] = ctx.user_id
            seen["history_is_list"] = isinstance(ctx.history, list)
            return ToolResult(content="ok")

    monkeypatch.setattr(agent_service_module, "build_tools", lambda **kw: [SpyTool()])
    model = ScriptedModel([tool_call(args={}), answer("done")])
    use_model(monkeypatch, model)

    await auth(client, "spyfirst")  # 占掉 id=1
    h = await auth(client, "spysecond")
    expected = (
        await db_session.execute(select(User.id).where(User.username == "spysecond"))
    ).scalar_one()
    assert expected != 1, "本测试要求被验证的用户不是 id=1，否则写死 1 的错误也能通过"

    await client.post(CHAT, json={"question": "x", "mode": "agent"}, headers=h)

    assert seen["user_id"] == expected
    assert seen["history_is_list"] is True


async def test_agent_trace_contains_no_user_id(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """工具轨迹里不能出现 user_id。

    轨迹会**落库**并回给前端。若 user_id 混进来，
    等于把"谁查了谁"写进了历史记录。
    """
    model = ScriptedModel([tool_call(), answer("x")])
    use_model(monkeypatch, model)
    h = await auth(client)

    body = (
        await client.post(CHAT, json={"question": "x", "mode": "agent"}, headers=h)
    ).json()

    blob = f"{body['tool_calls']}"
    assert "user_id" not in blob
    assert "password" not in blob


# ---------------------------------------------------------------------------
# 上限 / 错误
# ---------------------------------------------------------------------------
async def test_agent_truncated_run_is_200_not_500(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """⚠️ 达到步数上限是**正常回答**（200 + truncated），不是 500。

    框架的 recursion_limit 触发方式是抛异常；而"这个问题需要更多步骤"
    应该如实告诉用户，不是崩一个服务器错误给他。
    """
    monkeypatch.setattr(settings, "AGENT_MAX_STEPS", 1)
    model = ScriptedModel([tool_call()])
    use_model(monkeypatch, model)
    h = await auth(client)

    resp = await client.post(
        CHAT, json={"question": "需要很多步的问题", "mode": "agent"}, headers=h
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["truncated"] is True
    assert body["answer"] == TRUNCATED_TEXT
    assert body["tool_calls"] == [], "已到上限，不该执行工具"


async def test_agent_unknown_tool_is_500_agent_error(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型幻觉出不存在的工具 -> 500 + AGENT_ERROR（配置类错误要看得见）。"""
    model = ScriptedModel([tool_call(name="no_such_tool")])
    use_model(monkeypatch, model)
    h = await auth(client)

    resp = await client.post(
        CHAT, json={"question": "x", "mode": "agent"}, headers=h
    )

    assert resp.status_code == 500, resp.text
    assert resp.json()["code"] == "AGENT_ERROR"


async def test_agent_mode_respects_conversation_ownership(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agent 模式同样要做会话归属校验 —— 别人的会话一律 404。

    这条必须单独测：即使两个模式共用 ConversationFlow，
    将来有人给 agent 模式另写一条路径时，这条测试会立刻失败。
    """
    model = ScriptedModel([answer("x")])
    use_model(monkeypatch, model)

    h1 = await auth(client, "owner")
    h2 = await auth(client, "intruder")
    conv_id = (
        await client.post(CHAT, json={"question": "我的会话"}, headers=h1)
    ).json()["conversation_id"]

    resp = await client.post(
        CHAT,
        json={"question": "偷看", "mode": "agent", "conversation_id": conv_id},
        headers=h2,
    )

    assert resp.status_code == 404, resp.text


async def test_agent_mode_requires_auth(client: AsyncClient, fakes) -> None:
    resp = await client.post(CHAT, json={"question": "x", "mode": "agent"})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 落库与会话详情
# ---------------------------------------------------------------------------
async def test_agent_trace_is_persisted(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """工具轨迹必须落库 —— 排查"Agent 为什么这么答"时历史里得有。"""
    model = ScriptedModel([tool_call(args={"query": "年假"}), answer("5 天")])
    use_model(monkeypatch, model)
    h = await auth(client)

    body = (
        await client.post(CHAT, json={"question": "年假几天", "mode": "agent"}, headers=h)
    ).json()

    rows = list(
        (
            await db_session.execute(
                select(Message).where(Message.id == body["message_id"])
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    stored = rows[0]
    assert stored.tool_calls is not None
    assert stored.tool_calls[0]["name"] == KNOWLEDGE_TOOL
    assert stored.sources is not None


async def test_rag_message_has_null_tool_calls_in_db(
    client: AsyncClient, fakes, db_session: AsyncSession
) -> None:
    """rag 模式落库时 tool_calls 必须是 NULL，不是空数组。

    它是"这个概念不适用"，而空数组会被误读成"调用了 0 次工具"。
    """
    h = await auth(client)

    body = (await client.post(CHAT, json={"question": "年假几天"}, headers=h)).json()

    stored = (
        await db_session.execute(select(Message).where(Message.id == body["message_id"]))
    ).scalar_one()
    assert stored.tool_calls is None


async def test_conversation_detail_exposes_tool_trace(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会话详情接口要把工具轨迹一并返回（前端据此展示"查了什么"）。"""
    model = ScriptedModel([tool_call(), answer("5 天")])
    use_model(monkeypatch, model)
    h = await auth(client)

    conv_id = (
        await client.post(CHAT, json={"question": "年假几天", "mode": "agent"}, headers=h)
    ).json()["conversation_id"]

    detail = (await client.get(f"{CONVS}/{conv_id}", headers=h)).json()

    assistant = [m for m in detail["messages"] if m["role"] == "assistant"]
    assert len(assistant) == 1
    assert assistant[0]["tool_calls"][0]["name"] == KNOWLEDGE_TOOL
    assert assistant[0]["sources"][0]["document_id"] == 7


async def test_agent_multi_turn_uses_history(
    client: AsyncClient, fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二轮要把第一轮的历史作为**原生多轮**喂给模型（3.8）。"""
    model = ScriptedModel([answer("第一轮回答"), tool_call(args={"query": "那病假呢"}), answer("第二轮回答")])
    use_model(monkeypatch, model)
    h = await auth(client)

    first = (
        await client.post(CHAT, json={"question": "年假几天", "mode": "agent"}, headers=h)
    ).json()
    second = (
        await client.post(
            CHAT,
            json={
                "question": "那病假呢",
                "mode": "agent",
                "conversation_id": first["conversation_id"],
            },
            headers=h,
        )
    ).json()

    assert second["conversation_id"] == first["conversation_id"]
    # 第二轮第一次模型调用应该看到：历史(user,assistant) + 当前提问
    second_round_messages = model.calls[1]
    contents = [getattr(m, "content", "") for m in second_round_messages]
    assert "年假几天" in contents
    assert "第一轮回答" in contents
    assert contents[-1] == "那病假呢"
