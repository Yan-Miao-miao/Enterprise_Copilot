from pydantic import BaseModel
from datetime import datetime

class DocumentRead(BaseModel):
    """文档响应体。"""
    id: int
    filename: str
    content_type: str
    size_bytes: int
    status: str
    error_message: str | None
    chunk_count: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}