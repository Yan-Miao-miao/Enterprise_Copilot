"""大模型对话调用。

和 EmbeddingProvider / Reranker 一样抽成 Protocol：
    将来换 GPT / Claude / 本地 vLLM，只加一个实现类，
    ChatService 一行都不用改。

注意本项目是**多供应商**的（刻意如此）：
    embedding + rerank -> 硅基流动
    LLM(对话)          -> DeepSeek
DeepSeek 没有 embedding 接口，所以这两组配置指向不同服务商。
三个上游各自有独立的异常 code（EmbeddingError / RerankError / LLMError），
排查时能一眼看出是哪个环节出的问题。
"""

from __future__ import annotations

from typing import Protocol

from openai import AsyncOpenAI

from app.core.config import settings
from app.core.exceptions import LLMError
from app.core.logging import get_logger

logger = get_logger(__name__)


class LLMProvider(Protocol):
    """对话模型接口。

    只暴露一个 chat 方法 —— 参数是标准的 OpenAI messages 格式
    （[{"role": "system"|"user"|"assistant", "content": "..."}]）。
    用这个通用格式而不是自定义结构，是为了将来换供应商时
    prompt 那一层完全不用动。
    """

    async def chat(
        self,
        messages: list[dict],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """发一轮对话，返回模型回复的纯文本。"""
        ...


class DeepSeekLLM:
    """DeepSeek（OpenAI 兼容协议）实现。"""

    def __init__(self) -> None:
        self.model = settings.LLM_MODEL
        self._default_temperature = settings.LLM_TEMPERATURE
        self._default_max_tokens = settings.LLM_MAX_TOKENS
        self._client = AsyncOpenAI(
            api_key=settings.LLM_API_KEY,
            base_url=settings.LLM_BASE_URL,
            timeout=settings.LLM_TIMEOUT,
        )

    async def chat(
        self,
        messages: list[dict],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """发一轮对话。

        Raises:
            LLMError: 网络/鉴权/额度问题，或返回内容为空。
        """
        if not messages:
            # 空 messages 会让接口报错，但错误信息很难懂。
            # 早失败，信息更明确。
            raise LLMError("messages 不能为空")

        try:
            resp = await self._client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=(
                    temperature if temperature is not None else self._default_temperature
                ),
                max_tokens=(
                    max_tokens if max_tokens is not None else self._default_max_tokens
                ),
            )
        except Exception as exc:
            raise LLMError(f"对话模型调用失败 (model={self.model})") from exc

        # 防御：choices 为空、或 content 为 None。
        # 这两种情况都不该发生，但真发生时若直接取 [0] 会抛 IndexError，
        # 报错信息和"模型返回异常"毫无关联，极难排查。
        if not resp.choices:
            raise LLMError("对话模型没有返回任何候选结果")

        content = resp.choices[0].message.content
        if not content or not content.strip():
            raise LLMError("对话模型返回了空内容")

        usage = getattr(resp, "usage", None)
        logger.info(
            "LLM 调用完成",
            model=self.model,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            answer_len=len(content),
        )
        return content

    async def close(self) -> None:
        """释放底层 HTTP 连接池。应用关闭时必须调用。"""
        await self._client.close()


# ---------------------------------------------------------------------------
# 模块级单例
# ---------------------------------------------------------------------------
_llm: DeepSeekLLM | None = None


def get_llm() -> DeepSeekLLM:
    global _llm
    if _llm is None:
        _llm = DeepSeekLLM()
    return _llm


async def close_llm() -> None:
    global _llm
    if _llm is not None:
        await _llm.close()
        _llm = None
