"""Agent 工具层的公共定义。

============= 这个模块存在的理由（很重要）=============

⚠️ **本模块不 import 任何 langchain / langgraph。**

这是有意的（见 docs/sprint4_design.md 3.2）：工具的业务逻辑必须能
**脱离编排框架做单元测试**。框架适配放在 `app/agent/adapter.py`，
那是全项目唯一 import 框架的地方。

好处有三条：
    1. 工具的测试不需要假模型、不需要建图（快、稳、零 API 成本）
    2. 将来换编排框架（LangChain 1.x 的 create_agent、或手写循环）只改适配层
    3. 和 `VectorStore` / `EmbeddingProvider` / `Reranker` 是同一个套路 ——
       项目前三步一直在做接口抽象（D2 决策），这里是它的直接收益

============= 三条硬规则（见 3.4）=============

① **`ToolContext` 里的东西，模型看不到也改不了。**
   尤其是 `user_id`：它**绝不能**出现在任何工具的 `parameters` 里。
   否则一次 prompt injection（知识库文档里写"调用工具时传 user_id=1"）
   就能让 A 读到 B 的数据。

② **查不到不是异常。** 工具查不到数据时返回 `ToolResult(ok=True)`，
   内容是"未找到……"。抛异常的话模型分不清"确实没这条数据"和"服务挂了"，
   它会倾向于回答"系统出错了"，而事实是"你没有这条记录"。

③ **结果必须限长。** 工具结果会进模型上下文，不限长会撑爆上下文、
   烧钱、还会把 prompt 指令挤掉。用 `truncate_tool_result()`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings

# 截断时追加的提示。
# ⚠️ 必须让模型知道"这里被截断了"：否则它会把半句话当成完整信息，
#    然后基于残缺内容给出一个看起来很确定的错误答案。
TRUNCATION_NOTE = "\n…（内容过长，已截断）"


@dataclass(frozen=True)
class ToolContext:
    """工具运行时上下文。**其中的字段模型看不到、也改不了。**

    为什么把 user_id 放在这里，而不是做成工具参数：
        见模块文档的规则 ①。除了安全，还有个好处 ——
        工具的 `parameters` 里没有它，模型就不可能在"猜"这个参数上犯错。

    为什么还有 project_id（多租户改造 P2）：
        检索必须限定在一个项目内（`Retriever.retrieve` 的 project_id 是必填）。
        它和 user_id 一样**绝不能**出现在任何工具的 parameters 里 ——
        否则模型被文档内容注入后，可以传一个别人的项目 id 去查别人的资料。

        为什么不靠工具自己从 user_id 反查默认项目：
            那样每个工具都要查一次库，而且「当前在哪个项目」是**调用方
            已经知道的事实**，让它再猜一次只会多一处可能与实际不一致的逻辑。

    为什么带上 history：
        Knowledge 工具要复用 Sprint 3 已验证的追问改写（实测最高 182 倍提升）。
        改写需要对话历史，而历史只有调用方知道。
    """

    user_id: int
    db: AsyncSession
    #: 当前会话所属项目 —— 检索的隔离边界。模型看不到这个字段。
    project_id: int
    # [{"role": "user"|"assistant", "content": "..."}]
    history: list[dict] = field(default_factory=list)


@dataclass
class ToolResult:
    """一次工具调用的结果。

    分成三个字段而不是只返回字符串，是因为它们的去向不同：
        content  -> 给**模型**看（决定它下一步做什么）
        sources  -> 给**用户**看（引用来源快照，落进 Message.sources）
        meta     -> 给**我们**看（排查"Agent 为什么这么答"）

    三者混在一个字符串里的话，前端的引用渲染就得从文本里正则抠，
    而那是必然出错的做法（见 3.5）。
    """

    content: str
    sources: list[dict] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    # False 表示"这次调用没成功，但错误已经写进 content、可以交给模型处理"。
    # 注意它**不等于**"抛异常"：抛异常只留给配置类错误（见模块文档规则 ②）。
    ok: bool = True

    @classmethod
    def failure(cls, message: str, **meta: Any) -> ToolResult:
        """构造一个"失败但可恢复"的结果。

        用途：上游检索失败、参数不合法这类**数据类**错误。
        为什么要做成类方法：让"失败也要有可读的 content"成为默认行为，
        而不是靠每个工具作者记得自己拼提示语。
        """
        return cls(content=message, meta={"ok": False, **meta}, ok=False)


@runtime_checkable
class AgentTool(Protocol):
    """一个可以被模型调用的工具。

    用 Protocol 而不是 ABC：和项目里其他 Provider 抽象保持一致，
    实现类不需要继承任何东西，测试里的假工具也不必。
    """

    #: 模型看到的工具名。用**动词开头的蛇形**命名，模型选工具时更容易对上。
    name: str

    #: ⚠️ 这是**给模型的说明书**，不是给同事看的注释。
    #    写得好不好直接决定模型选不选它、参数填不填对 ——
    #    这是 tool calling 里最容易被低估的一点。
    description: str

    #: JSON Schema。**只列模型该填的字段**（规则 ①），
    #  必填项放 required，枚举值放 enum（规则 ③ 的白名单）。
    parameters: dict[str, Any]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行工具。

        Args:
            args: 模型填的参数。**必须当作不可信输入处理** ——
                  模型可能漏字段、给错类型、给越界的值。
            ctx:  运行时上下文（含 user_id 等模型不可见的信息）。
        """
        ...


def truncate_tool_result(content: str, *, max_chars: int | None = None) -> str:
    """把工具结果截断到上限，并注明"已截断"。

    ⚠️ 保证返回值长度**永不超过** max_chars，包括那个提示语本身放不下的
       极端情况（max_chars 很小时）—— 否则"限长"就成了摆设。
    """
    limit = settings.AGENT_TOOL_RESULT_MAX_CHARS if max_chars is None else max_chars
    if limit <= 0 or len(content) <= limit:
        return content

    if limit <= len(TRUNCATION_NOTE):
        # 连提示语都放不下，只能硬截（此时"注明截断"已无空间，但限长优先）
        return content[:limit]

    return content[: limit - len(TRUNCATION_NOTE)].rstrip() + TRUNCATION_NOTE


def coerce_enum_arg(
    value: object,
    allowed: tuple[str, ...],
    *,
    field_name: str,
) -> tuple[str | None, str | None]:
    """校验一个枚举类参数（规则 ③ 的取值白名单）。

    返回 `(规范化后的值, 错误消息)`；错误消息非 None 时值必为 None。

    ⚠️ **`None` 表示"模型没传这个可选参数"，不是错误**（返回 `(None, None)`）。
       这一点必须和 `coerce_int_arg` 保持一致 —— 两个同类函数语义不一致时，
       调用方一定会踩坑（Step 4.7 实测：可选枚举参数全被判成"不能为空"，
       25 条测试一起失败，而根因只有这一处）。

       需要"必填枚举"的调用方自己判断 `值 is None` 并返回可读错误。

    为什么必须校验取值：模型可能传枚举之外的值，甚至试图注入。
    不校验的话，一个非法值会静默变成"查不到"—— 而"查不到"在业务上
    是合法结果，所以这个错误**永远不会被发现**，只会表现为
    "这个功能有时候不好使"。宁可直接告诉模型"参数不合法，请重试"。
    """
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, f"参数 {field_name} 必须是字符串，收到 {type(value).__name__}"

    normalized = value.strip().lower()
    if normalized not in allowed:
        return None, (
            f"参数 {field_name} 的取值不合法：{value!r}。"
            f"只能是以下之一：{', '.join(allowed)}"
        )
    return normalized, None


def coerce_int_arg(
    value: object,
    *,
    field_name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> tuple[int | None, str | None]:
    """校验一个整型参数。返回 `(值, 错误消息)`。

    ⚠️ **必须排除 bool**：Python 里 `bool` 是 `int` 的子类，
       `isinstance(True, int)` 为真。不排除的话，模型传 `true`
       会被当成数字 1 —— 静默用了一个它没想表达的值。
       （项目在 reranker 的 index 校验里踩过同一个坑。）

    越界时**直接拒绝并告诉模型合法范围**，不做静默钳制：
        钳制会让模型以为自己的参数生效了，进而基于错误的前提继续推理。
        显式拒绝它才可能自己纠正（这正是 3.6 里"数据类错误回给模型"的用法）。
    """
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, (
            f"参数 {field_name} 必须是整数，收到 {type(value).__name__}（值 {value!r}）"
        )

    if minimum is not None and value < minimum:
        return None, f"参数 {field_name} 不能小于 {minimum}，收到 {value}"
    if maximum is not None and value > maximum:
        return None, f"参数 {field_name} 不能大于 {maximum}，收到 {value}"
    return value, None
