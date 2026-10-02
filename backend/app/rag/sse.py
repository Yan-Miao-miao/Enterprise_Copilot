"""Server-Sent Events（SSE）的事件协议。

为什么单独一个模块：
    流式的"事件格式"是**前后端的契约**。散在 service 里用字符串拼，
    前端一旦对不上就只能靠猜。集中定义成构造函数，两边都引用同一份
    结构说明，改格式时也有唯一的地方要改。

================= 协议 =================

每条事件是一行 `data: <json>\\n\\n`（标准 SSE 帧）。四种类型：

    {"type": "meta",  "conversation_id": 1, "sources": [...],
     "retrieved": 5, "top_score": 0.98}
        开头先发。**引用来源在生成开始前就确定了**（它来自检索，
        不依赖模型输出），所以要尽早发给前端 —— 用户可以边看答案
        边看依据，而不是等生成完才看到。

    {"type": "delta", "text": "CC "}
        正文增量。前端 append 到当前气泡。

    {"type": "done",  "message_id": 12, "refused": false, "answer": "完整答案"}
        正常结束。带上完整答案是为了让前端能**校正**累积结果 ——
        网络抖动导致丢包时，累积的文本会和真实答案不一致。

    {"type": "error", "code": "LLM_ERROR", "message": "..."}
        出错。用事件而不是 HTTP 状态码报错，因为**响应头在流开始时就
        已经发出去了**，之后无法再改状态码 —— 这是流式接口最常见的坑。

为什么消息体用 JSON 而不是纯文本：
    需要带 text / answer / refused 等结构化字段。纯文本的话
    前端就得靠约定猜，且无法扩展。
"""

from __future__ import annotations

import json

# SSE 帧的分隔：data: 前缀 + 内容 + 两个换行（空行表示一条事件结束）
_SSE_SUFFIX = "\n\n"

# 响应头。三行都有必要：
#   text/event-stream 告诉浏览器/代理这是事件流
#   charset=utf-8      中文必须显式声明
#   no-cache           禁止中间层缓冲 —— 否则"流式"会变成"等全部生成完
#                      再一次性吐出"，完全失去意义（nginx 默认会缓冲）
SSE_HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    # 禁用 nginx 缓冲。不加这行，生产环境上 SSE 会被 nginx 攒着一起发。
    "X-Accel-Buffering": "no",
}


def _frame(payload: dict) -> str:
    """把字典编成一条 SSE 帧。

    ensure_ascii=False 是必须的：默认会把中文转成 \\uXXXX，
    传输量翻几倍，而且调试时日志里全是转义码，看不出在说什么。
    """
    return f"data: {json.dumps(payload, ensure_ascii=False)}{_SSE_SUFFIX}"


def meta_event(
    *, conversation_id: int, sources: list[dict], retrieved: int, top_score: float | None
) -> str:
    return _frame(
        {
            "type": "meta",
            "conversation_id": conversation_id,
            "sources": sources,
            "retrieved": retrieved,
            "top_score": top_score,
        }
    )


def delta_event(text: str) -> str:
    return _frame({"type": "delta", "text": text})


def done_event(*, message_id: int, answer: str, refused: bool) -> str:
    return _frame(
        {"type": "done", "message_id": message_id, "answer": answer, "refused": refused}
    )


def error_event(*, code: str, message: str) -> str:
    return _frame({"type": "error", "code": code, "message": message})
