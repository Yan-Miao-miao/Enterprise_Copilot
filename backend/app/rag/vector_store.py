"""向量库（Qdrant）。

支持两种检索模式：
    纯稠密      只有语义向量
    混合检索    稠密（语义）+ 稀疏（关键词/BM25），由 Qdrant 做 RRF 融合

两种模式的取舍见 app/rag/sparse.py 的说明。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid5

from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)

from app.core.config import settings
from app.core.exceptions import VectorStoreError
from app.core.logging import get_logger
from app.rag.chunker import Chunk

logger = get_logger(__name__)

# 稠密向量字段名。用命名向量（named vector）而不是匿名，
# 因为混合检索要求稠密和稀疏并存 —— 匿名向量无法和第二个向量区分。
DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "sparse"

# 融合时每一路各取多少候选。取 2 倍是经验值：RRF 只看名次，
# 多给一点让"某一路排得靠前"的条目有机会冒出来。
PREFETCH_MULTIPLIER = 2

# ---------------------------------------------------------------------------
# collection 结构版本
# ---------------------------------------------------------------------------
# 向量结构变更时（例如 v1 只有稠密、v2 加了稀疏）**必须递增**。
#
# ⚠️ 为什么用版本号，而不是"检测到旧结构就删掉重建"：
#     检测+重建的触发点在 `ensure_collection`，而它会被**检索**间接调用 ——
#     也就是说，一次查询就可能把整个向量库删掉。**读操作销毁数据**是不能
#     接受的：万一判断逻辑有 bug，损失不可逆。
#
#     版本号让新旧结构用**不同的名字**共存：
#         老 collection 原样保留，不会被就地改写，也不会被删
#         新 collection 从空开始，重新处理文档后填充
#     代价是文档要重新处理一遍才能进新 collection ——
#     而 embedding 免费，所以代价只是时间。
#     确认无误后，老 collection 可以手工删掉。
#
# 用法：换 embedding 模型、改切分参数、改向量结构时都递增它，
#       然后跑 backend/scripts/reindex.py 重新处理所有文档。
#
# v3（多租户改造 P2）：payload 新增 `project_id`，且**所有检索都按它过滤**。
#     为什么这算"结构变更"、要递增版本：
#         老 v2 的点没有 `project_id` 字段，带过滤条件的检索**一条都命中不了** ——
#         不报错，只是知识库看起来"空了"。
#         递增版本号让新老 collection 用不同名字共存：老库原样保留（可回退），
#         新库从空开始，跑一次 reindex 填充。代价只是时间（embedding 免费）。
SCHEMA_VERSION = "v3"

# payload 里表示「这条向量属于哪个项目」的字段名。
#
# ⚠️ 它是**隔离的唯一依据**：检索时用它过滤，删项目时用它清理。
#    改名等于让所有历史向量失效，所以定下来就别动。
PROJECT_FIELD = "project_id"


class VectorStore(Protocol):
    async def ensure_collection(self) -> None: ...
    async def upsert(
        self,
        chunks: list[Chunk],
        vectors: list[list[float]],
        *,
        project_id: int,
        filename: str,
        sparse_vectors: list[qm.SparseVector] | None = None,
    ) -> None: ...
    async def delete_by_document(self, document_id: int) -> None: ...
    async def delete_by_project(self, project_id: int) -> None: ...
    async def search(
        self,
        vector: list[float],
        limit: int,
        *,
        project_id: int,
        sparse_vector: qm.SparseVector | None = None,
    ) -> list[ScoredPayload]: ...
    async def close(self) -> None: ...


@dataclass(frozen=True)
class ScoredPayload:
    """一条检索结果：分数 + 原始 payload。

    为什么要带 score：没有分数就无法判断检索质量。
    实测同一份文档，相关 chunk 的 rerank 分可以到 0.99，
    而"看起来也相关"的无关内容向量分也有 0.35 —— 光看文本看不出来。
    """
    score: float
    payload: dict[str, Any]


class QdrantVectorStore:
    def __init__(self) -> None:
        self.dimension = settings.EMBEDDING_DIMENSION

        if settings.QDRANT_MODE == "local":
            self._client = AsyncQdrantClient(path=str(settings.resolved_qdrant_path))
        else:
            self._client = AsyncQdrantClient(url=settings.QDRANT_URL)
        self._ensured = False
        # 记录本次进程里是否已经确认过 collection 结构，
        # 避免每次检索都去查一次 schema。
        self._sparse_ready = False

    @property
    def collection_name(self) -> str:
        """collection 名：前缀 + 结构版本 + embedding 模型标识。

        三段各有各的必要性：
            前缀          区分不同项目/环境的库
            结构版本      向量结构变了就打不开老库，见 SCHEMA_VERSION 的说明
            模型标识      换 embedding 模型 = 维度变了 = 老向量作废；
                          混在一起检索会完全错乱而且**不报错**，只表现为"效果变差"
        """
        slug = settings.EMBEDDING_MODEL.replace("/", "_").replace(".", "-")
        return f"{settings.QDRANT_COLLECTION}_{SCHEMA_VERSION}_{slug}"

    # -----------------------------------------------------------------------
    # 建表
    # -----------------------------------------------------------------------
    async def _existing_sparse_config(self) -> bool:
        """已存在的 collection 里有没有稀疏向量字段。"""
        try:
            info = await self._client.get_collection(self.collection_name)
        except Exception:  # noqa: BLE001
            return False
        sparse = getattr(info.config.params, "sparse_vectors", None)
        return bool(sparse) and SPARSE_VECTOR_NAME in sparse

    async def ensure_collection(self) -> None:
        """确保 collection 存在，且结构与当前配置一致。

        结构变更的正常路径是**递增 SCHEMA_VERSION**：那样新结构用一个新名字，
        老 collection 原样保留，不会被删。见 SCHEMA_VERSION 的说明。

        ⚠️ 这里的"检测到旧结构就删掉重建"只是一道**兜底**：
            同名 collection 却是旧结构，说明有人手工建过、或者版本号忘记递增。
            正常流程不该走到这里 —— 因为删除是不可逆的。
        """
        if self._ensured:
            return

        try:
            exists = await self._client.collection_exists(self.collection_name)
            if exists:
                has_sparse = await self._existing_sparse_config()
                if has_sparse:
                    self._ensured = True
                    self._sparse_ready = True
                    await self._ensure_project_index()
                    return
                # 兜底：同名却是旧结构。实测 Qdrant 不支持给已有的、
                # 只有稠密向量的 collection 补稀疏字段
                # （ValueError: Vector sparse does not exist），只能重建。
                logger.warning(
                    "同名 collection 结构过旧（缺稀疏向量字段），正在重建；"
                    "所有文档需要重新处理。正常迁移应该靠递增 SCHEMA_VERSION",
                    name=self.collection_name,
                )
                await self._client.delete_collection(self.collection_name)

            await self._client.create_collection(
                collection_name=self.collection_name,
                vectors_config={
                    DENSE_VECTOR_NAME: VectorParams(
                        size=self.dimension,
                        distance=Distance.COSINE,
                    )
                },
                sparse_vectors_config={
                    # Modifier.IDF 让 Qdrant 用集合统计信息自动算 IDF ——
                    # 这是"BM25"里 IDF 那一半，我们只负责送词频。
                    SPARSE_VECTOR_NAME: qm.SparseVectorParams(modifier=qm.Modifier.IDF)
                },
            )

            logger.info(
                "创建 Qdrant collection（稠密 + 稀疏）",
                name=self.collection_name,
                dimension=self.dimension,
                distance="COSINE",
                sparse_modifier="IDF",
            )

            self._ensured = True
            self._sparse_ready = True
            await self._ensure_project_index()

        except Exception as e:
            raise VectorStoreError(f"创建 collection 失败: {self.collection_name}") from e

    async def _ensure_project_index(self) -> None:
        """给 `project_id` 建 payload 索引（幂等）。

        ============= 为什么必须有这个索引 =============

        Qdrant 的过滤**没有索引也能工作**，只是退化成全量扫描。
        现在数据量小、感觉不到；但每次问答都要扫全库，
        项目一多就是线性变慢 —— 而这种变慢不会报错，
        只会让人觉得"最近怎么越来越慢"。

        更重要的一点：Qdrant 对**未建索引的字段**做过滤时，
        在分片/大规模场景下行为与有索引时不完全一致（可能漏召回）。
        建了索引，过滤语义才是明确的。

        ============= 为什么忽略失败 =============

        索引创建失败（例如权限、或已存在且结构不同）不该让整个服务起不来 ——
        检索仍然能用，只是慢一些。所以只记警告。
        但**检索的正确性不依赖这个索引**（过滤条件本身照常生效），
        所以这里降级是安全的。
        """
        try:
            await self._client.create_payload_index(
                collection_name=self.collection_name,
                field_name=PROJECT_FIELD,
                field_schema=qm.PayloadSchemaType.INTEGER,
            )
        except Exception:  # noqa: BLE001
            # 已存在时 Qdrant 会报错，这是最常见的情况，不必惊动。
            logger.debug(
                "project_id 索引已存在或创建失败（不影响检索正确性）",
                collection=self.collection_name,
            )

    # -----------------------------------------------------------------------
    # 写入
    # -----------------------------------------------------------------------
    async def upsert(
        self,
        chunks: list[Chunk],
        vectors: list[list[float]],
        *,
        project_id: int,
        filename: str,
        sparse_vectors: list[qm.SparseVector] | None = None,
    ) -> None:
        if len(chunks) != len(vectors):
            raise ValueError(f"chunks 与 vectors 数量不匹配: {len(chunks)} vs {len(vectors)}")

        if sparse_vectors is not None and len(sparse_vectors) != len(chunks):
            raise ValueError(
                f"sparse_vectors 与 chunks 数量不匹配: "
                f"{len(sparse_vectors)} vs {len(chunks)}"
            )

        if not chunks:
            return

        await self.ensure_collection()

        points = []
        for i, c in enumerate(chunks):
            vector: dict[str, Any] = {DENSE_VECTOR_NAME: vectors[i]}
            if sparse_vectors is not None:
                vector[SPARSE_VECTOR_NAME] = sparse_vectors[i]
            points.append(
                PointStruct(
                    id=str(uuid5(NAMESPACE_URL, f"doc:{c.document_id}:chunk:{c.index}")),
                    vector=vector,
                    payload={
                        "document_id": c.document_id,
                        "chunk_index": c.index,
                        "text": c.text,
                        "filename": filename,
                        # ⚠️ 必须写进去：检索按它过滤。漏了的话这条向量
                        #    会**永远检索不到**（不是报错，是静默消失）。
                        PROJECT_FIELD: project_id,
                    },
                )
            )

        await self._client.upsert(self.collection_name, points=points)

        logger.debug(
            "upsert 完成: collection=%s, project=%s, %d 条",
            self.collection_name,
            project_id,
            len(points),
        )

    async def delete_by_document(self, document_id: int) -> None:
        if not await self._client.collection_exists(self.collection_name):
            return
        await self._client.delete(
            self.collection_name,
            points_selector=Filter(must=[
                FieldCondition(key="document_id", match=MatchValue(value=document_id))
            ])
        )

        logger.info("已删除文档向量", document_id=document_id)

    async def delete_by_project(self, project_id: int) -> None:
        """删掉一个项目下的**全部**向量。

        为什么要单独一个方法（而不是逐个 document 删）：
            删项目时，数据库里那份文档清单未必等于向量库里的实际情况 ——
            如果曾经出现过孤儿向量（文档记录已删、向量还在），
            按 document 列表逐个删就会**漏掉它们**，而这些残留会继续
            被检索命中（只要 project_id 对得上），且无从清理。
            按 project_id 删是"以向量库自己的账为准"，一定删干净。
        """
        if not await self._client.collection_exists(self.collection_name):
            return
        await self._client.delete(
            self.collection_name,
            points_selector=Filter(must=[
                FieldCondition(key=PROJECT_FIELD, match=MatchValue(value=project_id))
            ])
        )

        logger.info("已删除项目全部向量", project_id=project_id)

    async def close(self) -> None:
        await self._client.close()

    # -----------------------------------------------------------------------
    # 检索
    # -----------------------------------------------------------------------
    async def search(
        self,
        vector: list[float],
        limit: int,
        *,
        project_id: int,
        sparse_vector: qm.SparseVector | None = None,
    ) -> list[ScoredPayload]:
        """在**某个项目内**检索。

        ============= 为什么 project_id 是必填的 =============

        ⚠️ 它**没有默认值**，这是有意的：漏传会直接 `TypeError`，
           在开发时就炸，而不是上线后静默地把别人的内容捞出来。

        「逻辑隔离」这种方案最典型的翻车方式，就是某个新代码路径忘了带
        过滤条件 —— 而症状只是"怎么搜出来别的项目的东西"，
        不报错、不崩溃，极难定位。把参数设成必填，让编译器/解释器
        替我们守住这条线，比写注释提醒可靠得多。

        这也是项目一贯的做法：能靠类型/签名防住的错误，不靠纪律。

        传了 sparse_vector 就走**混合检索**：稠密和稀疏各取一批候选，
        由 Qdrant 用 RRF 融合。

        为什么用 RRF（Reciprocal Rank Fusion）而不是分数加权：
            两种分数**尺度完全不同** —— 余弦相似度在 0~1，稀疏分是无上界的
            实数（实测有 1.3863）。直接相加需要先归一化，而归一化方式
            本身又要调参。RRF 只看**名次**：`Σ 1/(k + rank)`，零调参、
            也不需要两边可比。工程上最省心。

        ⚠️ 过滤条件对**两路候选都生效**（见下面 prefetch 的 filter 参数）。
           只给最终结果加过滤是不够的：那会让候选池里塞满别的项目的内容，
           把真正相关的挤出去，然后才被过滤掉 —— 表现为"检索质量莫名变差"。
        """
        if not await self._client.collection_exists(self.collection_name):
            return []

        # 隔离条件：这一条贯穿本次检索的所有分支（稠密 / 混合）。
        project_filter = Filter(
            must=[
                FieldCondition(
                    key=PROJECT_FIELD, match=MatchValue(value=project_id)
                )
            ]
        )

        if sparse_vector is not None and sparse_vector.indices and self._sparse_ready:
            prefetch_limit = max(limit * PREFETCH_MULTIPLIER, limit)
            res = await self._client.query_points(
                self.collection_name,
                prefetch=[
                    qm.Prefetch(
                        query=vector, using=DENSE_VECTOR_NAME, limit=prefetch_limit,
                        filter=project_filter,
                    ),
                    qm.Prefetch(
                        query=sparse_vector, using=SPARSE_VECTOR_NAME,
                        limit=prefetch_limit, filter=project_filter,
                    ),
                ],
                query=qm.FusionQuery(fusion=qm.Fusion.RRF),
                query_filter=project_filter,
                limit=limit,
            )
        else:
            # 没有稀疏向量（或 collection 还没有稀疏字段）-> 退回纯稠密。
            # 这是一条**真实的降级路径**：编码器出问题、或旧 collection
            # 还没重建时，检索仍然可用，只是退化成纯语义检索。
            #
            # ⚠️ 降级的是"检索方式"，**不是隔离** —— 项目过滤在两条路上都在。
            res = await self._client.query_points(
                self.collection_name,
                query=vector,
                using=DENSE_VECTOR_NAME,
                query_filter=project_filter,
                limit=limit,
            )

        return [ScoredPayload(score=p.score, payload=p.payload or {}) for p in res.points]


# ---------------------------------------------------------------------------
# 模块级单例
# ---------------------------------------------------------------------------
_store: QdrantVectorStore | None = None


def get_vector_store() -> QdrantVectorStore:
    global _store
    if _store is None:
        _store = QdrantVectorStore()
    return _store


async def close_vector_store() -> None:
    global _store
    if _store is not None:
        await _store.close()
        _store = None
