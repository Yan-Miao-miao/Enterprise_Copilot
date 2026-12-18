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

from collections.abc import AsyncIterator
from typing import Protocol

from openai import AsyncOpenAI

from app.core.config import settings
from app.core.exceptions import LLMError
from app.core.metrics import observe_upstream
from app.core.logging import get_logger

logger = get_logger(__name__)


class LLMProvider(Protocol):
    """对话模型接口。

    只暴露两个方法 —— 参数是标准的 OpenAI messages 格式
    （[{"role": "system"|"user"|"assistant", "content": "..."}]）。
    用这个通用格式而不是自定义结构，是为了将来换供应商时
    prompt 那一层完全不用动。

    chat / chat_stream 分成两个方法而不是"一个方法带 stream 开关"：
        返回类型完全不同（str vs AsyncIterator[str]），
        混在一个方法里要么类型标注写不清，要么调用方每次都要判断
        拿到的是字符串还是迭代器 —— 两种情况都得写一遍。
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

    def chat_stream(
        self,
        messages: list[dict],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        """发一轮对话，逐段产出回复文本。

        注意这是**普通函数**（不是 async def）—— 它返回一个异步迭代器，
        调用方用 `async for` 消费。写成 async def 的话返回的是协程，
        得先 await 再 async for，多一层且容易写错。
        """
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
            observe_upstream("llm", ok=False, provider="deepseek")
            raise LLMError(f"对话模型调用失败 (model={self.model})") from exc
        else:
            observe_upstream("llm", ok=True, provider="deepseek")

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

    async def chat_stream(
        self,
        messages: list[dict],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        """流式发一轮对话，逐段产出文本。

        ⚠️ 与 chat() 的两个重要差异：

        1. **不能在这里判断"答案是否为空"**
           chat() 里会检查空内容并抛 LLMError。流式下每段都可能有内容、
           也可能整轮都没内容（模型拒答走别的字段），只有**收完整个流**
           才知道。所以空值判断上移到调用方（ChatService 在流结束后做）。

        2. **异常只能在迭代过程中抛出**
           建立连接成功、但中途断流，异常会在 async for 里出现。
           把它包成 LLMError 让上层的处理逻辑统一。

        为什么用 try/except 包住整个迭代而不是只包 create：
            网络中断发生在读流的过程中，不在建立连接时。
        """
        if not messages:
            raise LLMError("messages 不能为空")

        try:
            stream = await self._client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=(
                    temperature if temperature is not None else self._default_temperature
                ),
                max_tokens=(
                    max_tokens if max_tokens is not None else self._default_max_tokens
                ),
                stream=True,
            )

            async for chunk in stream:
                # 防御：某些实现会发一个只带 usage、没有 choices 的收尾块；
                # 也有的会在 delta 里放 reasoning_content 而 content 为空。
                # 不加判断的话这里会 IndexError 或产出 None。
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                piece = getattr(delta, "content", None)
                if piece:
                    yield piece

        except LLMError:
            raise
        except Exception as exc:
            observe_upstream("llm", ok=False, provider="deepseek")
            raise LLMError(f"流式对话失败 (model={self.model})") from exc
        else:
            # 流式正常走完 —— 记一次调用。
            # ⚠️ 不记 token 数：流式响应里 usage 通常拿不到
            #    （要 provider 显式支持 stream_options），
            #    而"调用次数"已经能回答"钱花在哪了"。
            observe_upstream("llm", ok=True, provider="deepseek")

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
