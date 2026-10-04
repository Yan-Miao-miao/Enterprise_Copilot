"""查询改写（Query Rewrite）：把多轮对话里的「追问」补全成能独立检索的问题。

================= 为什么需要它（实测数据） =================

多轮对话里，用户第二轮常常只说一个指代式追问：

    第一轮：年假天数是怎么按司龄划分的？
    第二轮：那病假呢？              <- 这句话本身不含任何可检索信息

而检索用的是**原始问题**，不含历史。实测（evaluation/ 的评测集）：

    完整问题                          指代追问            分数保留
    年假天数是怎么按司龄划分的？       那病假呢？           5.9%
    去上海出差住宿费标准是多少？       那北京呢？           0.6%
    法定节假日加班费怎么算？           休息日加班呢？       91.6%

前两个退化到几乎失效 —— **因为追问里一个实词都没有**。
第三个没退化，因为它自带可检索词「加班」。

**这就是本模块要解决的问题**：检索前先用对话历史把追问补全成完整问题。

    那北京呢？  ->  北京的出差住宿费标准是多少？

================= 它和「生成回答」是两件事 =================

    查询改写：用 LLM 把问题**补全**   —— 输入历史+追问，输出一个完整问题
    生成回答：用 LLM 根据检索结果回答 —— 输入参考资料+问题，输出答案

分开做的理由：改写的目标是"让检索能命中"，不是"回答问题"。
混在一起（比如让 LLM 直接回答而不检索）就退化成纯对话模型了，
那正是 RAG 要避免的。

代价：多一次 LLM 调用（只在**有历史**时发生，见 rewrite() 的实现）。
"""

from __future__ import annotations

from typing import Protocol

from app.core.config import settings
from app.core.logging import get_logger
from app.rag.llm import LLMProvider

logger = get_logger(__name__)

# 改写结果通常就是一句话，给多了纯属浪费。
# 模型若想啰嗦也超不过这个长度。
REWRITE_MAX_TOKENS = 200

# 改写要求确定性：同一个追问 + 同一段历史，每次都应该改成同一个问题。
# 用 0.0 而不是全局默认的 0.1 —— 改写结果会直接影响检索命中的文档，
# 不该有随机性。
REWRITE_TEMPERATURE = 0.0

# 模型常见的"多嘴"前缀。实测它会输出「改写后的问题：xxx」这类格式，
# 直接拿去检索会把前缀也编码进向量，影响命中。
_PREFIXES = (
    "改写结果：", "改写结果:", "改写后的问题：", "改写后的问题:",
    "改写后：", "改写后:", "问题：", "问题:",
    "完整问题：", "完整问题:", "结果是：", "结果是:",
    "答案：", "答案:",
)

SYSTEM_PROMPT = """你是一个查询改写助手。你的任务是把用户在多轮对话中的**追问**，改写成一个脱离上下文也能被理解的**完整问题**。

严格遵守以下规则：
1. 如果用户的问题本身已经完整、不依赖上下文就能理解，**原样返回**，一个字都不要改。
   这种情况很常见，不要为了改写而改写。
2. 如果问题里有指代词（它、他、她、那、这个、上述、前者、该…）或省略了关键信息，
   根据【对话历史】把它补全成一个完整问题。
3. **只输出改写后的问题本身**。不要输出任何解释、前缀、引号或 Markdown 标记。
   不要写「改写后的问题：」这类字样。
4. 不要回答问题，只改写问题。
5. 使用与原问题相同的语言。
6. 如果对话历史不足以补全问题，把原问题原样返回。"""


class QueryRewriter(Protocol):
    """查询改写接口。

    和 EmbeddingProvider / Reranker 一样抽成 Protocol：
    将来换成规则改写、或者小模型专用改写器时，ChatService 一行都不用改。
    """

    async def rewrite(self, question: str, history: list[dict]) -> str:
        """把追问改写为可独立检索的问题。"""
        ...


def _format_history(history: list[dict], rounds: int) -> str:
    """把最近几轮对话拼成给改写器看的上下文。

    比生成回答时用的历史短一些没关系 —— 改写只需要知道"在聊什么话题"，
    不需要完整的前文。这里复用同一个配置值，保持行为一致。
    """
    if not history:
        return ""
    recent = history[-(rounds * 2):]
    lines = []
    for msg in recent:
        speaker = "用户" if msg.get("role") == "user" else "助手"
        # 助手的回答可能很长（几百字），全塞进改写 prompt 既浪费又没必要。
        # 截断到前 120 字，够判断"在聊什么话题"了。
        content = (msg.get("content") or "")[:120]
        lines.append(f"{speaker}：{content}")
    return "\n".join(lines)


def _clean(raw: str) -> str:
    """把模型输出整理成一个干净的问题。

    三件事，都是实测会遇到的情况：
        1. 模型爱加前缀（「改写后的问题：xxx」）—— 前缀会被编码进向量，
           直接影响命中，必须剥掉
        2. 模型可能返回多行（先解释一句再给问题）—— 取第一行非空内容
        3. 可能被引号包起来（「"xxx"」）—— 剥掉首尾引号
    """
    text = (raw or "").strip()
    if not text:
        return ""

    # 只取第一行非空内容
    for line in text.splitlines():
        line = line.strip()
        if line:
            text = line
            break

    # 剥前缀（可能有多个，循环剥）
    changed = True
    while changed:
        changed = False
        for prefix in _PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                changed = True

    # 剥首尾引号
    for quote in ('"', "'", "「", "」", "“", "”", "《", "》"):
        if text.startswith(quote):
            text = text[1:].strip()
        if text.endswith(quote):
            text = text[:-1].strip()

    return text.strip()


class LLMQueryRewriter:
    """用对话模型做改写。

    为什么直接复用 LLMProvider 而不是另建一个客户端：
        改写和生成可以走同一个模型（deepseek-chat 完全够用），
        没有必要为它单独配置一套 base_url / api_key。
        真要换成专用小模型时，换的是注入进来的那个 LLMProvider。
    """

    def __init__(self, llm: LLMProvider) -> None:
        self.llm = llm

    async def rewrite(self, question: str, history: list[dict]) -> str:
        """把追问改写为可独立检索的问题。

        ⚠️ 没有历史时**直接返回原问题，不调 LLM**。
            第一轮的问题按定义就是独立的（没有上下文可以依赖），
            改写不可能带来任何改善，白白多花一次调用的钱和延迟。
            这也让单轮问答的延迟完全不受本功能影响。

        ⚠️ 任何失败都**退回原问题**，绝不向上抛异常。
            改写是"锦上添花"：它失败时最坏的结果应该是"退化成没有改写"
            （也就是现在的行为），而不是让整个问答挂掉。
            这是本模块最重要的设计约束。
        """
        normalized = (question or "").strip()
        if not normalized:
            return question

        if not history:
            return normalized

        history_text = _format_history(history, settings.RAG_HISTORY_ROUNDS)
        if not history_text:
            return normalized

        user_content = f"【对话历史】\n{history_text}\n\n【当前问题】\n{normalized}"

        try:
            raw = await self.llm.chat(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                temperature=REWRITE_TEMPERATURE,
                max_tokens=REWRITE_MAX_TOKENS,
            )
        except Exception:  # noqa: BLE001
            # 故意捕获所有异常（包括 LLMError 和网络错误）：
            # 改写失败不该影响主流程。记日志便于发现"改写一直没生效"。
            logger.warning("查询改写失败，退回原问题", question=normalized)
            return normalized

        rewritten = _clean(raw)

        # 模型返回空白 / 只剩前缀 -> 退回原问题
        if not rewritten:
            logger.warning("查询改写结果为空，退回原问题", question=normalized, raw=raw[:80])
            return normalized

        if rewritten != normalized:
            logger.info(
                "查询改写生效",
                original=normalized,
                rewritten=rewritten,
            )
        else:
            logger.debug("问题已完整，未改写", question=normalized)

        return rewritten
