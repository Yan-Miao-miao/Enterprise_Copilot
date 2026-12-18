"""重排序（Rerank）：把「粗排召回的候选」重新精排。

================= 为什么需要它（实测数据） =================

向量检索的余弦分数**区分度很差**。同一份文档、同一批候选实测：

    查询「怎么切换模型供应商」  -> 相关段落 0.6583
    查询「CC Switch」          -> 相关段落 0.6280
    查询「Homebrew install」   -> 相关段落 0.5442
    查询「红烧肉怎么做才好吃」  -> 完全无关，却也有 0.3511

相关 0.54~0.66，无关 0.35 —— 只差 0.19。而 0.35 是个"看起来也不低"的分数：
一份讲 Claude Code 安装的文档，对着「红烧肉怎么做」居然有 0.35 的相似度。

**后果**：「有没有相关资料」这个判断无法用向量分数做阈值 ——
定高了误杀相关内容，定低了拦不住无关内容。

同一个查询交给 reranker，分数是：

    相关   0.983
    无关   0.00002

相差**五个数量级**。阈值随便定都很安全。

所以决策「检索不到就回答"根据现有资料无法回答"」必须建立在 rerank 分数上。

================= 它为什么比向量检索准 =================

    向量检索 = 双塔（bi-encoder）
        问题和文档**各自独立**编码成向量，编码时互相看不见。
        向量可以预先算好存库，所以快；代价是丢失了细粒度的交互信息。

    rerank = 交叉编码器（cross-encoder）
        把 (问题, 文档) **拼在一起**送进模型，让两者互相注意。
        准得多，但无法预计算 —— 每个候选都要跑一次模型。

所以它只能用于精排小候选集，不能拿来全库检索。

================= 两阶段检索的标准做法 =================

    Stage 1  召回（快、粗）：向量检索 top-20        <- Retriever
    Stage 2  精排（慢、准）：reranker 从 20 取 top-5  <- 本模块

粗排设大（保证召回率，别漏掉正确答案），精排设小（保证精度，给 LLM 的
上下文有限）。这也是 settings 里 RETRIEVAL_TOP_K=20 / RERANK_TOP_N=5 的由来。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx

from app.core.config import settings
from app.core.exceptions import RerankError
from app.core.metrics import observe_upstream
from app.core.retry import is_retryable_status, retry_async


def _is_transient(exc: BaseException) -> bool:
    """重排的失败值不值得重试。

    ⚠️ 判断放在**调用方**：只有它知道上游是谁、错误怎么表示。
       retry 模块不该 import httpx —— 那样它就被钉死在某个客户端上了。

    - 带 `status_code`（HTTP 层失败）-> 按状态码分类：429/5xx/408 重试，其它 4xx 不重试
    - 没有 status_code 且原异常是 httpx 的 -> 网络类，通常是瞬时的 -> 重试
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return is_retryable_status(status)
    return isinstance(exc.__cause__, httpx.HTTPError)
from app.core.logging import get_logger

logger = get_logger(__name__)

# 单个请求的超时。rerank 要同步等模型推理，候选多时会更慢，
# 比 embedding 的单批耗时更长，所以给得宽一些。
RERANK_TIMEOUT = 30.0


@dataclass(frozen=True)
class RerankResult:
    """一条重排结果。

    ⚠️ index 指向**输入 documents 列表的下标**，不是文档 id。
        硅基流动的 rerank 接口默认**不返回原文**（`document` 字段是 null），
        只给 index 和 relevance_score。所以必须自己拿 index 回查原始候选 ——
        这是最容易踩的坑（以为响应里带原文）。
    """
    index: int
    score: float


class Reranker(Protocol):
    """重排序接口。

    抽象成 Protocol 的目的和 EmbeddingProvider 一样：
    将来换成 BGE 本地部署、Cohere、或者自研模型时，
    只加一个实现类，Retriever 一行都不用改。
    """

    async def rerank(
        self, query: str, documents: list[str], *, top_n: int | None = None
    ) -> list[RerankResult]: ...


class SiliconFlowReranker:
    """硅基流动的 rerank 实现（BAAI/bge-reranker-v2-m3）。

    实测的接口形状：
        POST https://api.siliconflow.cn/v1/rerank
        {"model": "BAAI/bge-reranker-v2-m3",
         "query": "...", "documents": ["...", ...], "top_n": 3}

        -> 200 {"id": "...",
                "results": [{"index": 0, "document": null,
                             "relevance_score": 0.9831098318099976}, ...],
                "meta": {"billed_units": {"input_tokens": 113}}}

    ⚠️ 它是**按 input_tokens 计费**的（不像 embedding 那个免费模型），
       所以 top_k 别设太大 —— 20 条候选一次调用成本很低，但 200 条就不是了。
    """

    def __init__(self) -> None:
        # 不用 httpx 的 base_url + 相对路径：base_url=".../v1" 配 "/rerank"
        # 会按 RFC 3986 把路径整段替换掉，变成 ".../rerank"（丢掉 /v1）。
        # 显式拼完整 URL 最不容易出错。
        self._url = settings.RERANK_BASE_URL.rstrip("/") + "/rerank"
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {settings.RERANK_API_KEY}"},
            timeout=RERANK_TIMEOUT,
        )

    async def _post(self, payload: dict):
        """发一次请求。

        ⚠️ 不可重试的失败（4xx 里的参数/鉴权错）交给 `_is_transient` 判断，
           它会立即放行抛出 —— 重试那种错只会把"我们的请求写错了"
           伪装成偶发故障。
        """
        try:
            resp = await self._client.post(self._url, json=payload)
        except httpx.HTTPError as exc:
            # 网络类错误（连不上/超时）：包成 RerankError，但保留原异常链，
            # 让 `_is_transient` 能通过 __cause__ 认出它是"瞬时的"。
            raise RerankError(f"重排序请求失败: {exc}") from exc

        if resp.status_code != 200:
            # ⚠️ 仍然记一次失败指标：rerank 按 input_tokens 计费，
            #    4xx 也可能已经计过费。
            observe_upstream("rerank", ok=False)
            err = RerankError(
                f"重排序失败 (HTTP {resp.status_code}): {resp.text[:200]}"
            )
            # 状态码挂到实例上供 `_is_transient` 判断。
            # ⚠️ 不新造一个异常子类：`RerankError` 是 AppError，
            #    新增子类会牵动"异常注册表全量检查"那条测试
            #    （它要求每个 AppError 子类都在状态码映射里）。
            #    这里只是一个查询用的属性，不该影响异常体系。
            err.status_code = resp.status_code
            raise err

        return resp

    async def rerank(
        self, query: str, documents: list[str], *, top_n: int | None = None
    ) -> list[RerankResult]:
        """对 documents 按与 query 的相关性重排，返回 index + 分数（降序）。

        Args:
            query: 用户问题。
            documents: 候选文本（粗排召回的结果）。
            top_n: 只保留前 N 条；None 表示全部返回。

        Raises:
            RerankError: 网络失败、非 200 响应、响应结构异常。
        """
        # ⚠️ 空列表必须在这里就返回，不能调用接口。
        #    实测空 documents 会返回：
        #        HTTP 400 {"code":20015,
        #                  "message":"List should have at least 1 item after validation, not 0"}
        #    这个场景很真实：知识库为空、或检索没召回任何东西。
        if not documents:
            return []

        payload: dict = {
            "model": settings.RERANK_MODEL,
            "query": query,
            "documents": documents,
        }
        if top_n is not None:
            payload["top_n"] = top_n

        try:
            resp = await retry_async(
                lambda: self._post(payload), label="rerank", retry_if=_is_transient
            )
        except RerankError:
            # 重试用尽（或不可重试的失败）—— retry 里已经记过日志，
            # 这里只补指标。指标要**在最终失败时记一次**，
            # 而不是每次重试都记，否则次数会被放大成 3 倍。
            observe_upstream("rerank", ok=False)
            raise

        observe_upstream("rerank", ok=True)

        try:
            body = resp.json()
        except ValueError as exc:
            raise RerankError("重排序返回的不是合法 JSON") from exc

        results: list[RerankResult] = []
        for item in body.get("results") or []:
            index = item.get("index")
            # 越界防护：index 越界会让上层把分数安到**另一个候选**头上，
            # 甚至 IndexError 崩掉。而"分数错位"是最难发现的一类 bug ——
            # 结果看起来完全正常，只是排序莫名其妙。
            #
            # ⚠️ 额外排除 bool：Python 里 bool 是 int 的子类，
            #    `isinstance(True, int)` 为真，于是 JSON 里的 true 会被
            #    当成下标 1。上游正常不会这么返回，但类型不设防就会静默错位。
            if (
                not isinstance(index, int)
                or isinstance(index, bool)
                or not 0 <= index < len(documents)
            ):
                logger.warning(
                    "重排返回了越界的 index，已跳过",
                    index=index,
                    total=len(documents),
                )
                continue
            results.append(
                RerankResult(index=index, score=float(item.get("relevance_score") or 0.0))
            )

        # 实测接口已按 relevance_score 降序返回，这里不重排 ——
        # 信任上游顺序，但记下条数便于对比 top_n 是否生效。
        logger.info(
            "重排序完成",
            candidates=len(documents),
            kept=len(results),
            top_n=top_n,
        )
        return results

    async def close(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------
# 模块级单例
# ---------------------------------------------------------------------------
# 为什么需要单例：httpx.AsyncClient 内部维护连接池，
# 每次请求都新建一个会反复握手上百次，而且旧 client 不关会泄漏连接。
_reranker: SiliconFlowReranker | None = None


def get_reranker() -> SiliconFlowReranker:
    global _reranker
    if _reranker is None:
        _reranker = SiliconFlowReranker()
    return _reranker


async def close_reranker() -> None:
    global _reranker
    if _reranker is not None:
        await _reranker.close()
        _reranker = None
