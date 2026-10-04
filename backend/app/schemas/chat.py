"""问答与会话历史的请求/响应模型。"""
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# 提问
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    question: str = Field(
        ..., min_length=1, max_length=1000, description="用户问题"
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


class ChatResponse(BaseModel):
    conversation_id: int
    message_id: int = Field(..., description="本次助手回复的消息 id")
    answer: str
    sources: list[SourceRef] = Field(
        default_factory=list, description="本次回答依据的文档片段"
    )
    # 下面几个是排查用的元信息：答案不对时，先看检索有没有给对东西
    retrieved: int = Field(..., description="实际送进 prompt 的参考资料条数")
    top_score: float | None = Field(
        None, description="检索结果的最高分。为 null 表示知识库为空"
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


# ---------------------------------------------------------------------------
# 会话历史
# ---------------------------------------------------------------------------
class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    content: str
    sources: list[SourceRef] | None = None
    created_at: datetime


class ConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    created_at: datetime
    updated_at: datetime


class ConversationDetail(ConversationRead):
    messages: list[MessageRead] = Field(default_factory=list)
