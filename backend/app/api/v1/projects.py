"""项目接口 —— 多租户隔离的入口。

============= 这些接口决定了「隔离」是否成立 =============

一个用户只能看到、只能操作**自己的**项目。实现上的约定：

    · 越权与不存在一律返回 404（ProjectNotFoundError），
      绝不返回 403 —— 403 等于确认「这个 id 存在」，可被用来枚举。
    · 归属判断只在 ProjectRepository.get_owned 里实现一次，
      接口层不写 `project.user_id == current_user.id`。

============= 为什么没有「成员」相关接口 =============

「拉人进项目」是后续需求，当前刻意不做。但数据模型已经为它留好了位置：
`projects.user_id` 是 owner；将来加一张 project_members 表，
「能访问这个项目」就从「user_id 相等」变成「user_id 相等 OR 在成员表里」。

⚠️ 改动只需动 `ProjectRepository.get_owned` 一处 —— 这正是把它做成
   唯一入口的目的。
"""

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.db import get_db
from app.models.user import User
from app.schemas.project import ProjectCreate, ProjectRead, ProjectUpdate
from app.services.project_service import ProjectService

router = APIRouter(prefix="/projects", tags=["项目"])


@router.post("", response_model=ProjectRead, status_code=201, summary="新建项目")
async def create_project(
    payload: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProjectRead:
    project = await ProjectService(db).create(current_user.id, payload.name)
    # 新建的项目必然是空的，document_count 直接给 0，
    # 不必再查一次库（查了也一定是 0）。
    return ProjectRead(
        id=project.id,
        name=project.name,
        document_count=0,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


@router.get("", response_model=list[ProjectRead], summary="项目列表")
async def list_projects(
    limit: int = Query(50, ge=1, le=100, description="每页条数"),
    offset: int = Query(0, ge=0, description="偏移量"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ProjectRead]:
    rows = await ProjectService(db).list_with_counts(
        current_user.id, limit=limit, offset=offset
    )
    return [
        ProjectRead(
            id=p.id,
            name=p.name,
            document_count=count,
            created_at=p.created_at,
            updated_at=p.updated_at,
        )
        for p, count in rows
    ]


@router.get("/{project_id}", response_model=ProjectRead, summary="项目详情")
async def get_project(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProjectRead:
    service = ProjectService(db)
    project, count = await service.get_with_count(current_user.id, project_id)
    return ProjectRead(
        id=project.id,
        name=project.name,
        document_count=count,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


@router.patch("/{project_id}", response_model=ProjectRead, summary="重命名项目")
async def rename_project(
    project_id: int,
    payload: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProjectRead:
    project = await ProjectService(db).rename(current_user.id, project_id, payload.name)
    return ProjectRead(
        id=project.id,
        name=project.name,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


@router.delete(
    "/{project_id}", status_code=204, response_model=None, summary="删除项目（连带资料）"
)
async def delete_project(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    """删除项目，**连同里面所有资料**。

    ⚠️ 这是不可逆操作，前端必须二次确认。
       这里不做「软删除」：软删除会让「删了还能被检索到」成为一个
       随时可能复发的坑，而本项目没有回收站需求。
    """
    await ProjectService(db).delete(current_user.id, project_id)
