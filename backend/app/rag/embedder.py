"""文本向量化：把 chunk 文本转成向量。

为什么把这层单独抽出来：
    Step 2.9 的向量库要写死维度，Step 2.10 的 pipeline 要批量调用。
    把「怎么调硅基流动」封在这里，将来换供应商（或换成本地模型）
    只需改这一个文件，pipeline 不用动。
"""

from __future__ import annotations

from typing import Protocol

from openai import AsyncOpenAI

from app.core.config import settings
from app.core.exceptions import EmbeddingError
from app.core.metrics import observe_upstream
from app.core.retry import is_retryable_status, retry_async


def _is_transient(exc: BaseException) -> bool:
    """embedding 的失败值不值得重试。

    ⚠️ 这个判断必须放在**调用方**（只有它知道用的是哪个 SDK、
       它的异常怎么表示"限流"）。retry 模块不该 import openai ——
       那样它就被钉死在某个 SDK 上了。

    openai SDK 的异常形状（实测 + 官方文档）：
        - `APIStatusError` 及其子类带 `status_code`（HTTP 状态码）
        - `APIConnectionError` / `APITimeoutError` 是**网络类**，没有 status_code

    网络类也值得重试：它通常是瞬时的。
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return is_retryable_status(status)
    return type(exc).__name__.startswith("APIConnection") or type(exc).__name__.startswith(
        "APITimeout"
    )
from app.core.logging import get_logger

logger = get_logger(__name__)


class EmbeddingProvider(Protocol):
    """向量化接口。

    为什么把 embed_documents 和 embed_query 分开：
        bge-m3 这类模型对「查询」和「文档」可以用不同的指令前缀
        （非对称检索）。现在两者实现相同，但接口分开后将来加前缀
        不需要改调用方。这也是 Sprint 3 接 Reranker 时的接口形状。
    """

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """批量向量化文档片段。返回顺序必须与输入一一对应。"""
        ...

    async def embed_query(self, text: str) -> list[float]:
        """向量化单条查询。"""
        ...


class SiliconFlowEmbedder:
    """硅基流动（OpenAI 兼容协议）实现。"""

    def __init__(self) -> None:
        self.model = settings.EMBEDDING_MODEL
        self.dimension = settings.EMBEDDING_DIMENSION
        self.batch_size = settings.EMBEDDING_BATCH_SIZE
        self._client = AsyncOpenAI(
            api_key=settings.EMBEDDING_API_KEY,
            base_url=settings.EMBEDDING_BASE_URL,
            timeout=settings.LLM_TIMEOUT,
        )

    async def close(self) -> None:
        """释放底层 HTTP 连接池。

        为什么必须关：AsyncOpenAI 内部维护连接池，不显式关闭的话
        进程退出时连接不会干净释放，日志里会出现未关闭连接的警告。
        """
        await self._client.close()

    async def _embed_batch(self, batch: list[str]):
        """调用一次上游。"""
        return await self._client.embeddings.create(
            model=self.model,
            input=batch,
        )

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """批量向量化，内部自动分批。

        Raises:
            EmbeddingError: 网络/鉴权/额度问题，或返回条数、维度不符
        """
        # 防御性检查：类型标注是 list[str]，正常不会传 None，
        # 但这里是公开入口，传进来就早失败比在后面 len() 崩掉好。
        if texts is None:
            return []

        # 空列表直接返回：实测给 API 传空列表会 400
        # （{'code': 20015, 'message': 'The parameter is invalid.'}）
        if not texts:
            return []

        all_embeddings: list[list[float]] = []
        total = len(texts)

        try:
            for start in range(0, total, self.batch_size):
                batch = texts[start : start + self.batch_size]

                try:
                    resp = await retry_async(
                        lambda: self._embed_batch(batch),
                        label="embedding",
                        retry_if=_is_transient,
                    )
                except Exception:
                    # 记指标（含失败）—— 免费额度也会限流，
                    # 而"限流"在日志里和"网络抖动"长得一样，靠计数区分。
                    observe_upstream("embedding", ok=False)
                    raise

                # 校验 1：返回条数必须与请求一致。
                # 若服务商静默丢了一条，后面的向量就会和文本**错位** ——
                # 检索出来的是别人的内容，而且完全不报错。
                if len(resp.data) != len(batch):
                    raise EmbeddingError(
                        f"Embedding 返回条数不匹配: 期望 {len(batch)} 条, "
                        f"实际 {len(resp.data)} 条 (batch 起点={start})"
                    )

                # 按 index 重排（防御性）：实测本服务的 index 严格递增，
                # 但 OpenAI 兼容协议保留 index 字段正是为了应对乱序返回。
                # 排序零成本，能防住整个类别的错误。
                items = sorted(resp.data, key=lambda i: i.index)

                batch_embeddings: list[list[float]] = []
                for item in items:
                    vec = item.embedding
                    # 校验 2：维度必须与配置一致。
                    # 维度错配不会报错，只会让检索效果变差 —— 极难排查。
                    if len(vec) != self.dimension:
                        raise EmbeddingError(
                            f"Embedding 维度不匹配: 期望 {self.dimension}, "
                            f"实际 {len(vec)} (index={item.index})"
                        )
                    batch_embeddings.append(vec)

                # 用 key=value 而不是 %d 占位符：结构化字段能被
                # Loki/ELK 单独检索和聚合，拼进消息文本就只能全文搜。
                logger.debug(
                    "embedding 批次完成",
                    done=min(start + self.batch_size, total),
                    total=total,
                    batch_size=len(batch),
                )

                all_embeddings.extend(batch_embeddings)

            return all_embeddings

        except EmbeddingError:
            raise
        except Exception as e:
            raise EmbeddingError(
                f"embed_documents 失败 (共 {total} 条, batch_size={self.batch_size})"
            ) from e

    async def embed_query(self, text: str) -> list[float]:
        """向量化单条查询。

        实测单条调用与批量内同文本的向量**完全相同**，
        所以直接复用 embed_documents 取第一条即可，不用另写一套调用逻辑。
        """
        return (await self.embed_documents([text]))[0]


# ---------------------------------------------------------------------------
# 模块级单例
# ---------------------------------------------------------------------------
# AsyncOpenAI 内部维护连接池，每次调用都新建 client 很浪费。
# ⚠️ 必须在应用关闭时调用 close_embedder()，否则连接不会释放。
_embedder: SiliconFlowEmbedder | None = None


def get_embedder() -> SiliconFlowEmbedder:
    """获取全局唯一的 embedder 实例。"""
    global _embedder
    if _embedder is None:
        _embedder = SiliconFlowEmbedder()
    return _embedder


async def close_embedder() -> None:
    """关闭并释放 embedder。应用关闭时调用。"""
    global _embedder
    if _embedder is not None:
        await _embedder.close()
        _embedder = None
