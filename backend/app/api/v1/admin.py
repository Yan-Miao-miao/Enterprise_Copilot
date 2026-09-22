from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.db import get_db
from app.models import User
from app.schemas.user import UserRead
from app.repositories.user_repository import UserRepository

router = APIRouter(prefix="/admin", tags=["管理"])

@router.get(
    "/users",
    response_model=list[UserRead],
    summary="列出所有用户（仅管理员）",
    dependencies=[Depends(require_role("admin", "superadmin"))],
)
async def list_user(db: AsyncSession = Depends(get_db)) -> list[UserRead]:
    users = await UserRepository(db).list_all()
    return [UserRead.model_validate(u) for u in users]

