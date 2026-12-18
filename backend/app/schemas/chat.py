"""问答与会话历史的请求/响应模型。"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# 问答模式（Sprint 4）。
#   rag   = 固定流水线（改写 → 检索 → 生成），Sprint 3 的行为
#   agent = 由模型自己决定调哪个工具、调几次
ChatMode = Literal["rag", "agent"]


# ---------------------------------------------------------------------------
# 提问
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    question: str = Field(
        ..., min_length=1, max_length=1000, description="用户问题"
    )
    project_id: int | None = Field(
        None,
        description="在哪个项目里提问。不传则用你的默认项目（最早创建的那个）。"
                    "传了不属于你的项目返回 404。",
    )
    conversation_id: int | None = Field(
        None,
        description="会话 id。不传则新建一个会话；传了则在该会话里继续追问",
    )
    top_k: int = Field(
        20, ge=1, le=100, description="粗排召回条数（一般不用改）"
    )
    top_n: int = Field(
        5, ge=1, le=20, description="送进 prompt 的参考资料条数。条数多不一定更好 —— "
                                    "会稀释重点并占用上下文"
    )
    mode: ChatMode = Field(
        "rag",
        description="问答模式。默认 rag（Sprint 3 的固定流水线，行为不变）；"
                    "agent 会用工具调用，可以查业务数据，但更慢也更贵。"
                    "⚠️ top_k / top_n 只在 rag 模式下生效",
    )


class SourceRef(BaseModel):
    """一条引用来源（决策 3 的「简单版引用」：在答案末尾列出来源）。

    存了 text 原文快照，而不是只存 document_id 到时再查 ——
    文档重新处理或被删除后，历史记录里的引用不该跟着变。
    """

    document_id: int
    chunk_index: int
    filename: str
    score: float = Field(..., description="该片段的最终相关度（重排分数）")
    text: str = Field(..., description="被引用的原文片段")


class ToolCallTrace(BaseModel):
    """一次工具调用的轨迹（Sprint 4 的 agent 模式才有）。

    ⚠️ 与 `SourceRef` 分开建模，不混进 `sources`：
        `sources` 的元素**一定**指向一段文档（有 document_id / chunk_index），
        而工具调用没有这些字段。混在一起前端就得判断两种形状 ——
        项目因为"两类信息塞进同一个通道"踩过坑（认证失败原因的泄露），
        教训是形状不同的东西就分开放。

    ⚠️ `args` 里不会有 user_id：身份由代码注入、不在工具参数里
       （见 sprint4_design 3.4 规则 ①），所以轨迹不涉及"谁查了谁"。
    """

    name: str = Field(..., description="工具名")
    args: dict = Field(default_factory=dict, description="模型填的参数")
    ok: bool = Field(True, description="这次调用是否成功")
    result_summary: str = Field("", description="结果摘要（截断，仅供排查）")
    ms: int | None = Field(None, description="工具执行耗时（毫秒）")
    meta: dict = Field(
        default_factory=dict,
        description="工具自己的排查信息。例如 Knowledge 工具会在这里放"
                    "**实际用于检索的、改写后的问题** —— 检索没命中时，"
                    "这一段常常是唯一能解释原因的线索",
    )


class ChatResponse(BaseModel):
    conversation_id: int
    message_id: int = Field(..., description="本次助手回复的消息 id")
    answer: str
    sources: list[SourceRef] = Field(
        default_factory=list, description="本次回答依据的文档片段"
    )
    # 下面几个是排查用的元信息：答案不对时，先看检索有没有给对东西
    retrieved: int = Field(
        ...,
        description="rag 模式 = 实际送进 prompt 的参考资料条数；"
                    "agent 模式 = 多轮工具调用汇总去重后的引用条数",
    )
    top_score: float | None = Field(
        None, description="检索结果的最高分。为 null 表示没有任何引用来源"
    )
    refused: bool = Field(
        False,
        description="模型（或分数短路）判定「没有相关资料」。前端可据此换一种展示",
    )
    search_query: str = Field(
        "",
        description="实际用于检索的问题。多轮追问时它可能和用户原话不同 —— "
                    "查询改写会把「那病假呢？」补全成完整问题。"
                    "暴露出来是为了能验证改写有没有生效",
    )
    # --- Sprint 4 ---
    mode: ChatMode = Field(
        "rag",
        description="**实际**使用的模式。回显它是因为将来可能有路由/降级 —— "
                    "客户端需要知道真正走了哪条路（同 search_query 的思路）",
    )
    tool_calls: list[ToolCallTrace] | None = Field(
        None,
        description="agent 模式下这次回答调用了哪些工具。"
                    "rag 模式为 null —— 语义是「这个概念不适用」，"
                    "而不是「调用了 0 次」（那是空数组）",
    )
    steps: int | None = Field(
        None, description="agent 模式的决策步数（一步 = 一次模型决策 + 一轮工具）"
    )
    truncated: bool = Field(
        False,
        description="agent 模式是否因达到步数上限而提前收尾。为真时答案会说明"
                    "「没能查完」，前端可以提示用户把问题拆细",
    )


# ---------------------------------------------------------------------------
# 会话历史
# ---------------------------------------------------------------------------
class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    content: str
    sources: list[SourceRef] | None = None
    # agent 模式的工具轨迹。rag 模式的历史消息这里是 None（老数据也是 None）。
    tool_calls: list[ToolCallTrace] | None = None
    created_at: datetime


class ConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    # 会话所属项目 —— 前端据此知道「这条对话属于哪个项目」，
    # 也是项目隔离在响应层面的可见证据（与 DocumentRead.project_id 一致）。
    project_id: int
    title: str
    created_at: datetime
    updated_at: datetime


class ConversationDetail(ConversationRead):
    messages: list[MessageRead] = Field(default_factory=list)
