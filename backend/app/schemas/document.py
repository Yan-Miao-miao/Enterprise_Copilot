from pydantic import BaseModel, Field
from datetime import datetime


class ImportUrlRequest(BaseModel):
    """从网址导入的请求体。"""

    url: str = Field(
        ...,
        min_length=1,
        max_length=2048,
        description="要抓取的网页地址（http/https）。"
                    "指向内网或非 http 的地址会被拒绝（400）。",
    )
    project_id: int | None = Field(
        None,
        description="导入到哪个项目。不传则用你的默认项目。",
    )
    include_attachments: bool = Field(
        True,
        description="是否连带导入正文里的附件（PDF/DOCX 等）。"
                    "附件数量有上限（见 INGEST_MAX_ATTACHMENTS）。",
    )

class DocumentRead(BaseModel):
    """文档响应体。

    ⚠️ 不含 `stored_path`（服务端内部路径不该外泄），
    但**包含 `project_id`** —— 前端要据此判断这份文档属于哪个项目，
    也是「项目隔离」在响应层面的可见证据。
    """
    id: int
    project_id: int
    filename: str
    content_type: str
    size_bytes: int
    status: str
    error_message: str | None
    chunk_count: int
    # 来源网址（从网页导入的才有）—— 前端据此给出「查看原文」链接。
    source_url: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
