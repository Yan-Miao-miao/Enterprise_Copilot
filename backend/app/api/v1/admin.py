"""管理接口（P6）。

============= 权限模型 =============

所有端点都要求 `admin` 或 `superadmin`（`require_role`）。
「谁能改谁」的规则不在这里，而在 `AdminService` —— 那是业务规则，
CLI 脚本也要遵守同一套。

============= 三类状态码必须区分开 =============

    401  未登录 / token 失效          -> 前端跳登录页
    403  登录了但没有 admin 权限      -> 提示"权限不足"，**不要**跳登录页
    409  有权限，但这次操作违反业务规则 -> 提示具体原因（改自己 / 越级 / 会锁死）

把 403 和 409 混在一起，用户会分不清"我不该点这个"和"这个操作本身不行"。

============= 刻意没有的端点 =============

    · 删除用户 —— 不可逆，且要连带清理项目/文档/向量/会话。
      停用已经能解决绝大多数诉求，而停用是可逆的。
    · 查看别人的项目/文档 —— 跨项目访问需要审计日志，已明确延后。
    · 重置他人密码 —— 需要先设计"管理员不知道明文"的流程，
      现在硬做等于让管理员能冒充任何人。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.db import get_db
from app.models.user import User
from app.schemas.admin import (
    ActiveUpdate,
    RoleUpdate,
    StatsResponse,
    UserAdminRead,
    UserListResponse,
)
from app.services.admin_service import AdminService

router = APIRouter(prefix="/admin", tags=["管理"])

# 能在管理接口里做事的两类角色。
# ⚠️ 写死成常量而不是每次写字面量：三处写错一处，权限就漏了。
_ADMIN = Depends(require_role("admin", "superadmin"))


@router.get(
    "/users",
    response_model=UserListResponse,
    summary="用户列表（分页 + 搜索）",
)
async def list_users(
    limit: int = Query(20, ge=1, le=100, description="每页条数"),
    offset: int = Query(0, ge=0, description="偏移量"),
    keyword: str | None = Query(
        None, max_length=50, description="按用户名或邮箱模糊搜索"
    ),
    db: AsyncSession = Depends(get_db),
    _: User = _ADMIN,
) -> UserListResponse:
    rows, total = await AdminService(db).list_users(
        limit=limit, offset=offset, keyword=keyword
    )
    return UserListResponse(
        items=[UserAdminRead.model_validate(u) for u in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/stats",
    response_model=StatsResponse,
    summary="全局统计（只有数字，不含任何内容）",
)
async def get_stats(
    db: AsyncSession = Depends(get_db),
    _: User = _ADMIN,
) -> StatsResponse:
    return StatsResponse(**await AdminService(db).stats())


@router.patch(
    "/users/{user_id}/role",
    response_model=UserAdminRead,
    summary="修改用户角色",
)
async def update_user_role(
    user_id: int,
    payload: RoleUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = _ADMIN,
) -> UserAdminRead:
    """改角色。

    ⚠️ 生效是**立即**的：`get_current_user` 每次请求都从库里读 `role`，
       所以对方不需要重新登录，下一次请求就是新权限（升降级都一样）。

    Raises:
        400 INVALID_ROLE             角色名不在白名单
        404                          用户不存在
        409 ADMIN_OPERATION_REJECTED 改自己 / 越级 / 会锁死系统
    """
    user = await AdminService(db).change_role(
        actor=current_user, user_id=user_id, role=payload.role
    )
    return UserAdminRead.model_validate(user)


@router.patch(
    "/users/{user_id}/active",
    response_model=UserAdminRead,
    summary="启用 / 停用账号",
)
async def update_user_active(
    user_id: int,
    payload: ActiveUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = _ADMIN,
) -> UserAdminRead:
    """启用或停用账号。

    ⚠️ 停用是**立即生效**的：对方手上的 access token 下一次请求就会被
       401 拒掉（因为每次都查库校验 `is_active`），不用等它过期。

    ⚠️ 停用**不是删除**：对方的项目、文档、会话全部保留。
       所以这是可逆的 —— 重新启用就恢复。
    """
    user = await AdminService(db).change_active(
        actor=current_user, user_id=user_id, is_active=payload.is_active
    )
    return UserAdminRead.model_validate(user)
