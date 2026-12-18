"""检索接口的请求/响应模型。"""
from pydantic import BaseModel, Field


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500, description="查询内容")

    project_id: int | None = Field(
        None,
        description="在哪个项目内检索。不传则用你的默认项目（最早创建的那个）。"
                    "传了不属于你的项目返回 404。",
    )
    top_k: int = Field(
        20, ge=1, le=100,
        description="粗排（向量检索）召回条数。设大一些保证召回率，别漏掉正确答案",
    )
    rerank: bool = Field(
        True,
        description="是否重排序。传 false 可对比「纯向量」与「加重排」的结果差异",
    )
    hybrid: bool = Field(
        True,
        description="是否启用混合检索（稠密语义 + 稀疏关键词，RRF 融合）。"
                    "传 false 就是纯语义检索 —— 用于对比 Hybrid Search 有没有用",
    )
    top_n: int | None = Field(
        None, ge=1, le=50,
        description="重排后保留条数。不传则用服务端默认（RERANK_TOP_N）",
    )


class SearchHit(BaseModel):
    document_id: int
    chunk_index: int
    filename: str
    text: str

    score: float = Field(
        ...,
        description="最终相关度。重排生效时是 rerank 分数，否则是向量余弦分数",
    )
    vector_score: float | None = Field(
        None,
        description="粗排的向量余弦分数。与 score 并排看，能判断重排把谁提上来了",
    )


class SearchResponse(BaseModel):
    query: str
    count: int
    # 本次检索实际是否重排过（请求要求了、且确实有候选可排）
    reranked: bool
    results: list[SearchHit]
