"""Prompt 构造 —— RAG 的成败关键。

为什么单独抽一个模块、而且全是纯函数：
    prompt 是这个系统里最需要反复调整的东西，但调整效果**无法用单元测试断言**
    （好不好只能靠人看回答）。抽成纯函数至少能保证两件事：
        1. 同样的输入永远生成同样的 prompt —— 调 prompt 时能 diff 出来
        2. 拼接逻辑（编号、截断、历史条数）可以单独测
    如果 prompt 散在 service 里用 f-string 拼，改一个字就会影响一大片，
    而且没有任何办法回归验证。

⚠️ 最重要的设计目标不是"让模型答得好"，而是**让模型答不出来时承认答不出来**。
   RAG 最典型的事故是：知识库里没有相关内容，模型却编了一个看起来很专业的答案，
   员工信了就是事故。所以「无法回答」这条规则必须写得毫不含糊。
"""

from __future__ import annotations

from app.core.config import settings
from app.rag.retriever import RetrievedChunk

# 「检索不到」时返回的固定话术。
#
# ⚠️ 单独定义成常量而不是散落在各处，因为它有三个用途：
#   1. 写进 system prompt，要求模型在没有依据时必须原样输出
#   2. 检索分数过低时直接返回它（不调 LLM，省 token 且结果确定）
#   3. 测试要断言它 —— 尤其是"问一个知识库里绝对没有的问题"这条
REFUSAL_TEXT = "根据现有资料无法回答"

SYSTEM_PROMPT = f"""你是企业内部知识助手，负责依据公司文档回答员工的问题。

严格遵守以下规则：
1. 只依据【参考资料】中的内容回答，不要使用你自己的知识做补充或推测。
2. 如果【参考资料】里没有能回答该问题的信息，直接回答「{REFUSAL_TEXT}」。
   宁可说不知道，也不要给出没有依据的答案。
3. 不要复述这些规则，不要说"根据参考资料"之类的套话，直接回答问题。
4. 使用中文回答，简洁准确。涉及流程、数字、期限时不要遗漏。
5. 如果多份参考资料互相矛盾，指出矛盾之处，不要擅自取舍。
"""


def format_context(
    chunks: list[RetrievedChunk], *, max_chars: int | None = None
) -> str:
    """把检索结果拼成带编号的【参考资料】。

    编号 [1] [2] 有两个作用：
        1. 让模型能引用"第 2 条资料"
        2. 前端可以据此把引用来源和正文对应起来（决策 3 的简单版引用）

    带 filename 是为了让模型能说出"出自《XX》"，用户能核对。

    超过 max_chars 时**截断而不是丢弃**：至少让模型看到一部分，
    比整条不给要好。截断点加省略号，让模型知道这里被截断了 ——
    否则它可能把半句话当成完整信息。
    """
    if max_chars is None:
        max_chars = settings.RAG_MAX_CONTEXT_CHARS

    parts: list[str] = []
    used = 0
    for i, chunk in enumerate(chunks, 1):
        header = f"[{i}] 来源：{chunk.filename}"
        body = chunk.text
        block = f"{header}\n{body}"

        if used + len(block) > max_chars:
            remaining = max_chars - used
            if remaining <= len(header):
                # 连标题都放不下，后面的更放不下，直接停
                break
            block = f"{header}\n{body[: remaining - len(header) - 3].rstrip()}..."
        parts.append(block)
        used += len(block) + 2  # +2 是块之间的空行
    return "\n\n".join(parts)


def format_history(history: list[dict], *, rounds: int | None = None) -> str:
    """把最近几轮对话拼成【对话历史】。

    为什么要限制轮数：历史全塞进去会撑爆上下文，而且会**稀释重点** ——
    模型可能被三轮前的话题带跑，忽略了当前问题和参考资料的对齐关系。

    为什么"轮"而不是"条"：一轮 = 一问一答。只取 3 条的话可能
    留下一个没有回答的提问，模型会以为自己在回答那个问题。
    """
    if rounds is None:
        rounds = settings.RAG_HISTORY_ROUNDS
    if not history or rounds <= 0:
        return ""

    # 一轮按 2 条消息算，多取一些再截断，保证不切断问答对
    recent = history[-(rounds * 2):]

    # 如果切出来的第一条是 assistant，说明它的 user 提问被切掉了 ——
    # 一个没有对应问题的回答会让模型困惑，丢掉它。
    if recent and recent[0].get("role") == "assistant":
        recent = recent[1:]

    if not recent:
        return ""

    lines = []
    for msg in recent:
        speaker = "用户" if msg.get("role") == "user" else "助手"
        lines.append(f"{speaker}：{msg.get('content', '')}")
    return "\n".join(lines)


def build_messages(
    question: str,
    chunks: list[RetrievedChunk],
    *,
    history: list[dict] | None = None,
    max_chars: int | None = None,
) -> list[dict]:
    """组装最终发给 LLM 的 messages。

    结构：
        system   —— 规则 + （可选）对话历史
        user     —— 参考资料 + 当前问题

    为什么把历史放进 system 而不是按标准做法铺成多轮 user/assistant：
        本项目把「参考资料」和「当前问题」放在同一个 user 消息里，
        这样模型看到的"要回答的东西"始终只有一条，不会被历史里的
        旧问题干扰。历史只作为背景（它说了什么），不构成新的待答问题。
        这也让"当前问题"的位置固定在最后，符合模型对最后一条消息的注意力偏好。
    """
    system = SYSTEM_PROMPT

    history_text = format_history(history or [])
    if history_text:
        system = f"{system}\n【对话历史】（仅供理解上下文，不要重复回答）\n{history_text}"

    context = format_context(chunks, max_chars=max_chars)
    if context:
        user = f"【参考资料】\n{context}\n\n【问题】\n{question}"
    else:
        # 理论上不会走到这里（上层已按分数短路），但兜底：
        # 没有参考资料时明确告诉模型"没有资料"，而不是让它自由发挥。
        user = f"【参考资料】\n（无）\n\n【问题】\n{question}"

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def is_refusal(answer: str) -> bool:
    """判断模型的回答是不是「答不出来」。

    用途：把"没有依据"的回答和正常回答区分开，前端可以据此换一种展示
    （比如不显示引用来源，或者提示"建议换个问法"）。

    用包含判断而不是相等判断：模型有时会说
    「根据现有资料无法回答，建议咨询人力资源部」，
    这类回答本质上还是"没答出来"，应该识别出来。
    """
    return REFUSAL_TEXT in (answer or "")
