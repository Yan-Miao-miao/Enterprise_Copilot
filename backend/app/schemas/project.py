from datetime import datetime

from pydantic import BaseModel, Field

# 项目名长度上限，与 models/project.py 的 String(100) 保持一致。
# ⚠️ 两处必须一致：schema 限得比列宽长的话，超长名字会在写库时
#    抛 IntegrityError/DataError（500），而不是干净的 422。
NAME_MAX_LENGTH = 100


class ProjectCreate(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=NAME_MAX_LENGTH,
        description="项目名",
    )


class ProjectUpdate(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=NAME_MAX_LENGTH,
        description="新项目名",
    )


class ProjectRead(BaseModel):
    """项目响应体。

    `document_count` 是**计算出来的**，不是表里的列 ——
    由 ProjectService.list_with_counts 用一次 GROUP BY 填进来。
    带上它是为了让项目列表能显示「5 个文件」，用户不必点进去才知道。
    """

    id: int
    name: str
    document_count: int = 0
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
