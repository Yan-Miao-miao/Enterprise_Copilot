"""把我们的工具与对话模型接到 LangGraph 上。

⚠️ **本文件与 `graph.py` 是仅有的两处 import langchain / langgraph 的地方。**
   工具层（`app/agent/tools/`）与 `registry.py` 刻意不依赖框架 ——
   理由见 sprint4_design 3.2：工具的业务逻辑必须能脱离编排框架做单元测试。
   换编排框架时，只改这两个文件。

============= 一个重要的实测结论 =============

工具的 `parameters`（手写 JSON Schema）**原样**交给 `bind_tools` 就行，
不需要"转成 pydantic 模型再交给框架"。

实测（探针，零 API 调用）确认：`bind_tools` 之后模型实际看到的 schema
与我们的 `parameters` **逐字段一致**，包括 `additionalProperties: false`。

这意味着 3.4 规则 ① 的安全保证（"模型的参数里没有 user_id"）
在**线上那一份 schema 上**也成立，而不是只在我们自己的代码里成立。
中间少一层转换，就少一个"schema 被改写"的失效点。
"""

from __future__ import annotations

import contextlib
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_openai import ChatOpenAI

from app.core.config import settings


class AgentModel(Protocol):
    """Agent 用到的对话模型，只要求两个能力。

    为什么定一个自己的 Protocol 而不是直接用 `ChatOpenAI`：
        测试要注入**脚本化的假模型**（按预设序列返回 tool_calls / 最终答案），
        这样"Agent 会不会连续调两个工具""达到上限会不会干净收尾"
        这些行为都能测，且**零 API 成本**。
        真实的 `ChatOpenAI` 天然满足这个 Protocol。
    """

    def bind_tools(self, tools: list[Any], **kwargs: Any) -> AgentModel:
        """把工具定义绑定到模型上，返回一个"能调工具的模型"。"""
        ...

    async def ainvoke(self, messages: list[BaseMessage]) -> BaseMessage:
        """同步等一次完整回复（Agent 的决策节点用）。"""
        ...


def build_chat_model() -> ChatOpenAI:
    """构造 Agent 用的对话模型（DeepSeek，走 OpenAI 兼容协议）。

    ⚠️ 这是通往 DeepSeek 的**第二条路径**（第一条是 app/rag/llm.py 的
       `DeepSeekLLM`）。3.11 记录过：`langchain-openai` 强制升级了 `openai`，
       我们接受了它。代价就是这里多一个客户端。

       缓解措施：两者共用 `settings.LLM_*` 配置，所以**不会配置漂移**；
       另有一条测试锁住"两边读的是同一份配置"。

    为什么 temperature 用 AGENT_TEMPERATURE(0.0)：
        工具选择必须确定性 —— 同一个问题该调同样的工具、同样的参数。
        和 QueryRewriter 用 0.0 是同一个理由。
    """
    return ChatOpenAI(
        model=settings.LLM_MODEL,
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        temperature=settings.AGENT_TEMPERATURE,
        timeout=settings.LLM_TIMEOUT,
    )


def history_to_messages(history: list[dict]) -> list[BaseMessage]:
    """把库里的对话历史转成 LangChain 消息（原生多轮，见 3.8）。

    ⚠️ **只取 role / content**：
       历史里 assistant 消息还带着 sources / tool_calls（JSON 列），
       那些是**给我们排查用的**，塞进模型上下文只会浪费 token 并干扰它。

    ⚠️ 用原生多轮（user/assistant 交替）而不是像 RAG 那样把历史塞进 system：
       工具调用协议要求消息序列完整（assistant 的 tool_calls 与 tool 的
       响应必须成对），塞进 system 字符串没法表达这个结构。
    """
    messages: list[BaseMessage] = []
    for item in history:
        content = str(item.get("content") or "")
        if not content:
            continue
        if item.get("role") == "assistant":
            messages.append(AIMessage(content=content))
        else:
            messages.append(HumanMessage(content=content))
    return messages


def build_initial_messages(history: list[dict], question: str) -> list[BaseMessage]:
    """组装 Agent 的初始消息序列：历史 + 当前问题。"""
    messages = history_to_messages(history)
    messages.append(HumanMessage(content=question))
    return messages


# ---------------------------------------------------------------------------
# 模块级单例
# ---------------------------------------------------------------------------
# 为什么要单例：ChatOpenAI 内部维护 httpx 连接池。每个请求新建一个的话，
# 每次问答都要重新握手，而且旧 client 不关会泄漏连接 ——
# 和 llm.py / embedder.py / reranker.py 里那三个单例是同一个理由。
_chat_model: ChatOpenAI | None = None


def get_chat_model() -> ChatOpenAI:
    """获取全局唯一的 Agent 对话模型实例。"""
    global _chat_model
    if _chat_model is None:
        _chat_model = build_chat_model()
    return _chat_model


async def close_chat_model() -> None:
    """释放底层连接池。应用关闭时必须调用。

    ⚠️ `ChatOpenAI` 自己**没有** `aclose()` / `close()`（实测确认属性不存在），
       要关的是它底下的 openai 客户端（`root_async_client`）——
       那才是持有 httpx 连接池的东西。

       不关的后果和 `close_llm` 一样：连接池泄漏，日志里出现未关闭连接的警告。
       （main.py 里已经因为"定义了 close_* 却从没调用"吃过一次亏，
        所以新加的单例必须同时接上关闭钩子。）
    """
    global _chat_model
    if _chat_model is None:
        return
    # 关闭失败不该让整个应用关闭流程崩掉 —— 这是"尽力而为"的清理动作。
    with contextlib.suppress(Exception):
        await _chat_model.root_async_client.close()
    _chat_model = None
