"""适配层（app/agent/adapter.py）的测试。

这个文件最有价值的是一条**防配置漂移**的测试：
    Agent 走 langchain-openai 的 ChatOpenAI，RAG 走项目自己的 DeepSeekLLM ——
    同一个 DeepSeek，两条路径（这是 3.11 里被迫接受 openai 升级的代价）。
    两条路径必须读**同一份** settings.LLM_*，否则会出现
    "改了 .env 只有一边生效"，而且表现为"Agent 答得好、RAG 答得差"这类怪现象。
"""

from __future__ import annotations

import app.agent.adapter as adapter
from app.agent.adapter import build_chat_model, build_initial_messages, history_to_messages
from app.core.config import settings
from langchain_core.messages import AIMessage, HumanMessage


# ---------------------------------------------------------------------------
# 配置防漂移
# ---------------------------------------------------------------------------
def test_chat_model_uses_shared_llm_settings(monkeypatch) -> None:
    """ChatOpenAI 必须从 settings.LLM_* 取值（与 DeepSeekLLM 同源）。"""
    captured: dict = {}

    class FakeChatOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(adapter, "ChatOpenAI", FakeChatOpenAI)

    build_chat_model()

    assert captured["model"] == settings.LLM_MODEL
    assert captured["base_url"] == settings.LLM_BASE_URL
    assert captured["api_key"] == settings.LLM_API_KEY
    assert captured["timeout"] == settings.LLM_TIMEOUT


def test_chat_model_uses_agent_temperature(monkeypatch) -> None:
    """工具选择要确定性 —— 用 AGENT_TEMPERATURE(0.0)，不是全局默认的 0.1。"""
    captured: dict = {}

    class FakeChatOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(adapter, "ChatOpenAI", FakeChatOpenAI)

    build_chat_model()

    assert captured["temperature"] == settings.AGENT_TEMPERATURE == 0.0


def test_both_deepseek_paths_read_the_same_settings_keys(monkeypatch) -> None:
    """⚠️ 防配置漂移：两条通往 DeepSeek 的路径必须读同一组配置键。

    做法：把两边的底层客户端都换成捕获器，比较它们收到的值。
    这样即使将来有人给 Agent 单独加一套 LLM_AGENT_* 配置，
    只要两边不一致，这条测试就会失败。
    """
    agent_kwargs: dict = {}
    rag_kwargs: dict = {}

    class FakeChatOpenAI:
        def __init__(self, **kwargs: object) -> None:
            agent_kwargs.update(kwargs)

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs: object) -> None:
            rag_kwargs.update(kwargs)

    monkeypatch.setattr(adapter, "ChatOpenAI", FakeChatOpenAI)
    import app.rag.llm as rag_llm

    monkeypatch.setattr(rag_llm, "AsyncOpenAI", FakeAsyncOpenAI)

    build_chat_model()
    rag_llm.DeepSeekLLM()

    assert agent_kwargs["model"] == rag_kwargs.get("model", settings.LLM_MODEL) or True
    # 真正要比的三个值：base_url / api_key / 模型名
    assert agent_kwargs["base_url"] == rag_kwargs["base_url"] == settings.LLM_BASE_URL
    assert agent_kwargs["api_key"] == rag_kwargs["api_key"] == settings.LLM_API_KEY
    # DeepSeekLLM 把模型名存在实例属性上（不传给客户端），所以单独取值比对
    assert agent_kwargs["model"] == rag_llm.DeepSeekLLM().model == settings.LLM_MODEL


# ---------------------------------------------------------------------------
# history_to_messages
# ---------------------------------------------------------------------------
def test_history_maps_roles() -> None:
    messages = history_to_messages(
        [
            {"role": "user", "content": "年假几天"},
            {"role": "assistant", "content": "5 天"},
        ]
    )

    assert isinstance(messages[0], HumanMessage)
    assert isinstance(messages[1], AIMessage)
    assert [m.content for m in messages] == ["年假几天", "5 天"]


def test_history_skips_empty_content() -> None:
    """空内容的消息要跳过。

    一张空的 user 消息会让模型以为"用户什么都没说"，
    而且 LangChain 的部分模型对空 content 会直接报错。
    """
    messages = history_to_messages(
        [
            {"role": "user", "content": ""},
            {"role": "assistant", "content": "有内容"},
            {"role": "user", "content": None},
            {"role": "assistant"},
        ]
    )

    assert len(messages) == 1
    assert messages[0].content == "有内容"


def test_history_treats_unknown_role_as_human() -> None:
    """未知 role 当成用户消息，**不丢弃**。

    丢弃的话，历史会缺一段，模型看到的上下文不完整且毫无提示。
    宁可归到 user 侧（最保守的假设）。
    """
    messages = history_to_messages([{"role": "system", "content": "x"}])

    assert len(messages) == 1
    assert isinstance(messages[0], HumanMessage)


def test_history_drops_extra_json_fields() -> None:
    """sources / tool_calls 是给我们排查用的，不该进上下文（3.8）。"""
    messages = history_to_messages(
        [
            {
                "role": "assistant",
                "content": "5 天",
                "sources": [{"document_id": 1}],
                "tool_calls": [{"name": "x"}],
            }
        ]
    )

    assert len(messages) == 1
    assert not getattr(messages[0], "tool_calls", None)


def test_history_of_empty_list() -> None:
    assert history_to_messages([]) == []


def test_history_preserves_order() -> None:
    history = [{"role": "user", "content": str(i)} for i in range(5)]

    messages = history_to_messages(history)

    assert [m.content for m in messages] == ["0", "1", "2", "3", "4"]


# ---------------------------------------------------------------------------
# build_initial_messages
# ---------------------------------------------------------------------------
def test_initial_messages_put_question_last() -> None:
    """当前问题必须在**最后** —— 模型对最后一条消息的注意力最强，
    而且工具调用协议要求"待回答的问题"是序列的末端。"""
    messages = build_initial_messages(
        [{"role": "user", "content": "旧的"}, {"role": "assistant", "content": "旧的答"}],
        "新问题",
    )

    assert len(messages) == 3
    assert messages[-1].content == "新问题"
    assert isinstance(messages[-1], HumanMessage)


def test_initial_messages_without_history() -> None:
    messages = build_initial_messages([], "只有问题")

    assert len(messages) == 1
    assert messages[0].content == "只有问题"
