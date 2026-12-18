"""管理后台的请求/响应模型。

⚠️ 这些 schema 里**没有任何"内容"字段**（文件名、文档标题、对话内容）。
   「管理员能看全局数字」和「管理员能读别人的资料」是两件事，
   后者需要审计日志，已明确延后。schema 里不出现，将来也就不容易被顺手加上。
"""

from pydantic import BaseModel, Field

from app.core.roles import ALL_ROLES


class RoleUpdate(BaseModel):
    role: str = Field(
        ...,
        description=f"新角色。只能是：{', '.join(ALL_ROLES)}（大小写不敏感）",
        examples=["admin"],
    )


class ActiveUpdate(BaseModel):
    is_active: bool = Field(..., description="true = 启用，false = 停用（立即生效）")


class UserAdminRead(BaseModel):
    """管理后台的用户行。

    ⚠️ 比 `UserRead` 多了 `updated_at`（能看出最后一次变更时间），
       但**同样不含 password_hash** —— 这一条不能破。
    """

    id: int
    username: str
    email: str | None
    full_name: str | None
    role: str
    is_active: bool
    created_at: object
    updated_at: object

    model_config = {"from_attributes": True}


class UserListResponse(BaseModel):
    """分页的用户列表。

    ⚠️ 返回 `total` 而不是只返回数组：前端要算页码。
       只给数组的话，前端只能靠"这页满了没满"猜有没有下一页 ——
       而正好整除时会多出一页空的。
    """

    items: list[UserAdminRead]
    total: int
    limit: int
    offset: int


class RoleCount(BaseModel):
    role: str
    count: int


class UsersStats(BaseModel):
    total: int
    active: int
    by_role: dict[str, int]


class ProjectsStats(BaseModel):
    total: int


class DocumentsStats(BaseModel):
    total: int
    #: 处理失败的文档数。运维最需要看的一个数字 ——
    #: 失败意味着"用户上传了东西但检索不到"，而用户自己看不出来。
    failed: int
    ready: int


class ConversationsStats(BaseModel):
    total: int
    messages: int


class StatsResponse(BaseModel):
    """全局统计。

    ⚠️ 只有数字，没有任何内容。见模块顶部说明。
    """

    users: UsersStats
    projects: ProjectsStats
    documents: DocumentsStats
    conversations: ConversationsStats
