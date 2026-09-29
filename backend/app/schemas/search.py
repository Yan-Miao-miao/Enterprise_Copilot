from pydantic import BaseModel, Field

class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500, description="查询内容")
    top_k: int = Field(5, ge=1, le=50, description="返回条数")

class SearchHit(BaseModel):
    document_id: int
    chunk_index: int
    filename: str
    text: str
    score: float


class SearchResponse(BaseModel):
    query: str
    count: int
    results: list[SearchHit]