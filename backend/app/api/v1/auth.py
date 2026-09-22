from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.user import UserCreate, UserRead, UserLogin
from app.services.user_service import UserService
from app.schemas.token import Token
from app.core.security import create_access_token, create_refresh_token
from app.core.config import settings

router = APIRouter(prefix="/auth", tags=["认证"])

@router.post(
    "/register",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    summary="用户注册"
)
async def register(data: UserCreate, db: AsyncSession = Depends(get_db)) -> UserRead:
    service = UserService(db)
    user = await service.register(data)
    return UserRead.model_validate(user)

@router.post("/login", response_model=Token, summary="用户登录")
async def login(data: UserLogin, db: AsyncSession = Depends(get_db)) -> Token:
    service = UserService(db)
    user = await service.authenticate(data)
    access = create_access_token(user.id)
    refresh = create_refresh_token(user.id)
    return Token(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60
    )