"""检索器：把「一句自然语言问题」变成「一组相关的文档片段」。

这是 RAG 链路的入口，承担两阶段检索的前半段：

    Stage 1  召回（本模块）：向量检索，快而粗，多取一些（RETRIEVAL_TOP_K=20）
    Stage 2  精排（可选）：reranker，慢而准，从中挑出 RERANK_TOP_N=5

为什么要分两阶段：向量检索的分数区分度差（实测无关内容也有 0.35），
不能直接拿来当"有没有相关资料"的依据。reranker 的分数区分度是它的
五个数量级（0.983 vs 0.00002），但 reranker 无法预计算、每个候选都要
跑一次模型，所以只能用于小候选集。两者配合才是标准做法。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.rag.embedder import EmbeddingProvider
from app.rag.reranker import Reranker
from app.rag.sparse import SparseEncoder
from app.rag.vector_store import VectorStore

logger = get_logger(__name__)


class InvalidQueryError(AppError):
    """查询内容不合法（空、纯空白）。

    为什么单独一个 code：空查询和"没检索到"是两回事 ——
        前者是调用方传错了参数（400）
        后者是知识库里真没有（正常业务情况）
    混在一起会让前端没法区分"你写错了"和"确实没资料"。
    """

    def __init__(self, message: str = "查询内容不能为空"):
        super().__init__(message, code="INVALID_QUERY")


@dataclass(frozen=True)
class RetrievedChunk:
    """检索到的一个文档片段 —— RAG 链路的「统一货币」。

    vector_store 给的是存储层的通用结构（分数 + 原始 payload dict），
    这里转成领域层的强类型结构。3.3 的 prompt 拼接基于它，
    调用方不用再到处写 payload["text"]。

    为什么带 filename 和 document_id：引用来源要靠它们告诉用户
    「这段话出自《员工手册》第 3 段」。
    """

    document_id: int
    chunk_index: int
    text: str
    filename: str
    score: float
    # 粗排（向量检索）的原始分数。重排之后 score 会变成 rerank 分数，
    # 但这里保留原值 —— 两个分数并排看，才能判断重排到底把谁提上来了。
    # 没有重排时它等于 score。
    vector_score: float | None = None


def source_refs(chunks: list[RetrievedChunk]) -> list[dict]:
    """把检索结果转成**引用来源快照**（落库 / 返回给前端用）。

    ⚠️ 这个 dict 的形状是**前后端契约的一部分**，所以必须只有一处实现：
        `Message.sources`（落库）、`ChatResponse.sources`（接口）、
        Agent 工具的 sources（Sprint 4）全部走它。
        Sprint 3 在 chat_service 里手写过两次，Sprint 4 的工具层本来是第三处 ——
        三份复制粘贴的形状迟早会漂移，而漂移的表现是
        「前端渲染引用时对时错」，不报错、极难定位。
        （项目已经因为「同一逻辑两处实现」吃过一次亏：认证失败原因泄露。）

    为什么带 text（原文快照）而不只存 document_id：
        向量库里的 chunk 会随文档重新处理而变化（重新切分后 chunk_index
        对应的内容可能不同），甚至文档被删掉。只存 id 的话，
        历史记录会被后来的变更篡改 —— 见 Sprint 3 决策 ④。
    """
    return [
        {
            "document_id": c.document_id,
            "chunk_index": c.chunk_index,
            "filename": c.filename,
            "score": c.score,
            "text": c.text,
        }
        for c in chunks
    ]


def dedupe_source_refs(refs: list[dict]) -> list[dict]:
    """对**一个平铺的**引用列表去重。

    去重键是 `(document_id, chunk_index)` —— 它唯一标识一个 chunk：
        point id 是 uuid5(doc:ID:chunk:I)，同一 chunk 必然同键；
        不同文档的相同 chunk_index 不会被误合并。

    同一 chunk 出现多次时**保留最高分**：
        两次检索用的 query 可能不同（其中一次是改写后的），
        分数高的那次说明它在更贴切的问法下被认可 —— 这比"第一次的分数"有用。

    ⚠️ 顺序保持**首次出现的顺序**（dict 保序，且替换值时不会改变键的位置）：
       调用方（prompt 组装）依赖这个顺序做 [1][2] 编号。
       重排会让编号和模型看到的内容对不上，引用就错位了。
    """
    merged: dict[tuple, dict] = {}
    for ref in refs:
        key = (ref.get("document_id"), ref.get("chunk_index"))
        current = merged.get(key)
        if current is None or (ref.get("score") or 0.0) > (current.get("score") or 0.0):
            merged[key] = ref
    return list(merged.values())


def merge_source_refs(source_lists: list[list[dict]]) -> list[dict]:
    """把多次检索的引用来源合并去重（Agent 一次问答可能调多次 Knowledge 工具）。

    就是"先拼平、再去重"，单独一个函数是为了让调用方读起来是它的本意。
    """
    return dedupe_source_refs([ref for refs in source_lists for ref in refs])


class Retriever:
    """封装「问题 -> 向量化 -> 召回 ->（可选）重排 -> 强类型结果」。

    为什么用构造注入而不是模块级单例（和 pipeline.py 不同）：
        本类无状态、纯编排。注入让测试可以直接传入假 store / 假 embedder /
        假 reranker，不必 monkeypatch 模块全局变量。

    reranker 是可选的：传 None 就退化成纯向量检索。
    这让"对比加不加重排"变成一次参数切换，不用改代码。
    """

    def __init__(
        self,
        store: VectorStore,
        embedder: EmbeddingProvider,
        reranker: Reranker | None = None,
        sparse_encoder: SparseEncoder | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.reranker = reranker
        # 传了稀疏编码器才能做混合检索；传 None 就退化成纯向量检索
        # （也让测试和对比实验不必依赖 jieba）。
        self.sparse_encoder = sparse_encoder

    async def retrieve(
        self,
        query: str,
        *,
        project_id: int,
        top_k: int | None = None,
        rerank: bool = True,
        top_n: int | None = None,
        hybrid: bool = True,
    ) -> list[RetrievedChunk]:
        """在**指定项目内**检索与 query 最相关的文档片段，按相关度降序。

        Args:
            query: 用户问题。
            project_id: **必填**，检索范围限定在这个项目内。
                没有默认值是有意的：漏传直接 TypeError，
                而不是悄悄搜到别人的内容（见 VectorStore.search 的说明）。
            top_k: 粗排召回条数，默认 settings.RETRIEVAL_TOP_K。
            rerank: 是否执行重排。默认 True —— 重排能显著提升精度，
                    想让调用方"默认拿到好结果"；要对比原始向量结果时
                    显式传 False。
            top_n: 重排后保留条数，默认 settings.RERANK_TOP_N。
            hybrid: 是否启用混合检索（稠密 + 稀疏 RRF 融合）。
                    传 False 就是纯语义检索 —— 用于对比实验。

        Raises:
            InvalidQueryError: query 为空或纯空白。
            RerankError: 重排服务失败。
        """
        normalized = query.strip()
        if not normalized:
            # 实测 embedding 对空字符串**不报错**，会返回一个 1024 维的
            # 无意义向量 —— 于是空查询会检索出一堆随机内容，用户看到
            # 「有结果」但全是垃圾，且没有任何报错。必须在这里显式拦住。
            raise InvalidQueryError()

        vector = await self.embedder.embed_query(normalized)

        # 混合检索的"关键词"那一路：同样的查询文本再算一个稀疏向量，
        # 由 Qdrant 用 RRF 和稠密结果融合。见 app/rag/sparse.py。
        sparse_vector = (
            self.sparse_encoder.encode(normalized)
            if self.sparse_encoder is not None and hybrid
            else None
        )

        k = top_k if top_k is not None else settings.RETRIEVAL_TOP_K
        hits = await self.store.search(
            vector, limit=k, project_id=project_id, sparse_vector=sparse_vector
        )

        candidates: list[RetrievedChunk] = []
        for hit in hits:
            payload = hit.payload

            # payload 是「向量库里的数据」，key 可能缺失（老数据、别处写入）。
            # 缺定位字段的片段没法做引用来源，缺正文的片段拼不进 prompt ——
            # 两种都要跳过，但不能静默丢，否则检索"少了几条"会毫无线索。
            document_id = payload.get("document_id")
            chunk_index = payload.get("chunk_index")
            text = payload.get("text")
            if document_id is None or chunk_index is None or not text:
                logger.warning(
                    "检索命中的条目字段不完整，已跳过",
                    document_id=document_id,
                    chunk_index=chunk_index,
                    has_text=bool(text),
                )
                continue

            candidates.append(
                RetrievedChunk(
                    document_id=document_id,
                    chunk_index=chunk_index,
                    text=text,
                    filename=payload.get("filename") or "",
                    score=hit.score,
                    vector_score=hit.score,
                )
            )

        # 记实际参与检索的 query 长度和实际生效的 k ——
        # 调用方不传 top_k 时 top_k 是 None，记它没有意义。
        logger.info(
            "召回完成",
            query_len=len(normalized),
            top_k=k,
            project_id=project_id,
            hits=len(candidates),
        )

        # 三个"不重排"的条件：没要求、没配置 reranker、或者没有候选。
        # 第三个很关键 —— 候选为空时调 rerank 会直接 400（实测）。
        if not rerank or self.reranker is None or not candidates:
            return candidates

        return await self._rerank(normalized, candidates, top_n)

    async def _rerank(
        self,
        query: str,
        candidates: list[RetrievedChunk],
        top_n: int | None,
    ) -> list[RetrievedChunk]:
        """精排。失败时不静默降级 —— 让 RerankError 冒到上层。

        为什么不在这里 try/except 退回粗排结果：
            重排失败意味着"分数不再可信"，而 3.3 要靠 rerank 分数判断
            「有没有相关资料」。悄悄退回向量分数会让那个判断失灵，
            而且用户完全看不出来 —— 比直接报错危险得多。
        """
        n = top_n if top_n is not None else settings.RERANK_TOP_N

        results = await self.reranker.rerank(
            query, [c.text for c in candidates], top_n=n
        )

        if not results:
            # 上游返回了 200 但结果为空（异常情况，不该发生）。
            # 这时退回粗排前 n 条并告警 —— 比返回空列表好，
            # 至少用户还能拿到点东西，且日志里有线索。
            logger.warning(
                "重排序未返回任何结果，退回向量召回结果",
                candidates=len(candidates),
                top_n=n,
            )
            return candidates[:n]

        # 就地替换分数，保留 vector_score 供对比。
        # ⚠️ results 里的 index 是**候选列表的下标**（接口不返回原文），
        #    所以只能用 candidates[r.index] 回查。
        return [
            replace(candidates[r.index], score=r.score)
            for r in results
        ]
