from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.user import UserCreate, UserRead, UserLogin
from app.services.user_service import UserService
from app.schemas.token import Token, RefreshRequest, TokenRefresh
from app.core.security import create_access_token, create_refresh_token
from app.core.config import settings
from app.api.deps import get_current_user, load_user_from_token
from app.models.user import User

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

@router.get("/me", response_model=UserRead, summary="获取当前登录用户")
async def read_me(current_user: User = Depends(get_current_user)) -> UserRead:
    return UserRead.model_validate(current_user)

@router.post("/refresh", response_model=TokenRefresh, summary="刷新 access token")
async def refresh(data: RefreshRequest, db: AsyncSession = Depends(get_db)) -> TokenRefresh:
    user = await load_user_from_token(data.refresh_token, db, "refresh")
    access = create_access_token(user.id)
    return TokenRefresh(access_token=access, expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60)