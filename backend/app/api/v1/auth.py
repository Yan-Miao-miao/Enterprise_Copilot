from fastapi import APIRouter, Depends, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.user import UserCreate, UserRead, UserLogin
from app.services.user_service import UserService
from app.schemas.token import Token, RefreshRequest, TokenRefresh
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    token_jti,
    token_remaining_seconds,
)
from app.core.config import settings
from app.core.token_store import (
    blacklist_token,
    clear_session_revocation,
    is_blacklisted,
    revoke_user_sessions,
)
from app.api.deps import (
    bearer_scheme,
    get_current_user,
    load_user_from_token,
    login_rate_limit,
    unauthorized,
)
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

@router.post(
    "/login",
    response_model=Token,
    summary="用户登录",
    # 按 IP 限流。放在 dependencies 里而不是函数体开头：
    # "这个端点被限流"在路由声明处一眼可见，不需要读函数体。
    dependencies=[Depends(login_rate_limit)],
)
async def login(data: UserLogin, db: AsyncSession = Depends(get_db)) -> Token:
    service = UserService(db)
    user = await service.authenticate(data)
    # ⚠️ 清掉家族吊销标记：吊销之后重新登录，新 token 的 iat 可能与
    #    revoked_at 落在同一秒，按 <= 比较会被判为已吊销 ——
    #    表现是"刚登录就被踢出去"，且只偶发。登录需要密码，清除不损安全。
    await clear_session_revocation(user.id)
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
    """刷新（Sprint 5 Step 5.3b：**带 rotation 与重放检测**）。

    流程：

        1. 先自己解一次 token 拿 jti / iat（`load_user_from_token` 拿到黑名单
           token 会直接 401，那样就**没法区分"重放"和"普通失效"**了）
        2. 该 jti 已在黑名单 -> 判定为**重放**（同一 refresh 被用了第二次，
           说明 token 可能已被窃取）-> 吊销该用户**整个家族** -> 401
        3. 其余校验（签名/类型/过期/用户存在且激活/家族是否已吊销）
           复用 `load_user_from_token`，避免两处逻辑漂移
        4. 把用过的这个 refresh 拉黑（TTL = 它的剩余有效期）
        5. 签发**新的** access + refresh

    ⚠️ 重放的响应必须与其余失败**逐字节一致**（有测试锁死这一点）：
       给它单独的错误消息不仅会破坏那条测试，更等于告诉攻击者
       "这个 token 曾经有效"。所以走同一个 `unauthorized()`。
    """
    payload = decode_token(data.refresh_token, "refresh")
    if payload is None:
        raise unauthorized("invalid_refresh_token")

    user_id = payload.get("sub")
    jti = token_jti(payload)

    if await is_blacklisted(jti):
        # 重放：同一个 refresh 第二次使用。吊销整个家族 ——
        # 攻击者手上那个和用户手上那个都要作废。
        if user_id is not None:
            await revoke_user_sessions(user_id)
        raise unauthorized("refresh_token_replayed")

    # 其余校验复用同一条路径（用户存在/激活/家族已吊销/黑名单）
    user = await load_user_from_token(data.refresh_token, db, "refresh")

    # 用过的 refresh 立即作废（TTL 取它的剩余有效期，不是写死的 7 天）
    await blacklist_token(jti, token_remaining_seconds(payload))

    return TokenRefresh(
        access_token=create_access_token(user.id),
        refresh_token=create_refresh_token(user.id),
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/logout", summary="登出（真正吊销，不只是客户端丢弃 token）")
async def logout(
    credential: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    current_user: User = Depends(get_current_user),
) -> dict:
    """登出。

    ============= 为什么这样才算"真的登出" =============

    Sprint 1 没做这个接口，理由写得很清楚：
        "无状态 JWT 无法主动失效。硬做一个只返回 200 却什么都不做的
         /logout 是**假装实现了功能**，比缺口明确更危险。"

    现在有 Redis 了，所以它真的做事，而且是**两件**：

        1. 把当前 access token 的 jti 拉黑（TTL = 它的剩余有效期）
        2. **吊销该用户的整个 refresh 家族**

    ⚠️ 第 2 件不能省：只拉黑 access token 的话，客户端拿手里的 refresh
       token 一刷新就又是一条好 access token —— 登出等于没登出。

    ⚠️ 代价（明确写下）：这是「登出所有设备」的语义。
       同一账号在另一台设备上的登录也会失效。要支持"只登出这一台"，
       需要按设备维度记录会话（本项目没有这个需求，故不做）。
    """
    if credential is not None:
        payload = decode_token(credential.credentials, "access")
        if payload is not None:
            await blacklist_token(token_jti(payload), token_remaining_seconds(payload))

    await revoke_user_sessions(current_user.id)
    return {"message": "已登出"}