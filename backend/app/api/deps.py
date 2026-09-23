from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession
from collections.abc import Callable

from app.core.db import get_db
from app.core.logging import get_logger
from app.core.security import decode_token
from app.models import User
from app.repositories.user_repository import UserRepository

logger = get_logger(__name__)

bearer_scheme = HTTPBearer(auto_error=False)


def _unauthorized(reason: str) -> HTTPException:
    """构造统一的 401 响应，并记录真实的失败原因。

    为什么响应统一、原因只进日志：
        认证失败意味着请求方身份未经验证，此时任何信息都不该透露。
        如果响应区分「用户不存在」「用户已停用」「token 无效」，
        攻击者就能据此推断系统内部状态（例如某个账号是否存在）。

    为什么仍然需要日志：
        响应统一后，开发者自己也看不出到底哪里失败了。
        把真实原因写进服务端日志（运维可见、攻击者不可见），
        既保证安全又不牺牲可排查性。

    参数:
        reason: 失败原因，仅写入日志，绝不出现在响应里。
    """
    logger.warning("认证失败", reason=reason)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未认证或凭证无效",
        headers={"WWW-Authenticate": "Bearer"},
    )

async def load_user_from_token(
    token: str,
    db: AsyncSession,
    expected_type: str = "access",
) -> User:
    """从 token 解析出用户对象。

    失败时统一返回 401，且带 WWW-Authenticate 头（HTTP 规范要求）。
    """
    payload = decode_token(token, expected_type)
    if payload is None:
        raise _unauthorized(f"invalid_{expected_type}_token")

    sub = payload.get("sub")
    if sub is None:
        raise _unauthorized("missing_sub_claim")

    try:
        user_id = int(sub)
    except (TypeError, ValueError):
        raise _unauthorized("invalid_sub_claim") from None

    user = await UserRepository(db).get_by_id(user_id)

    if user is None:
        raise _unauthorized("user_not_found")

    if not user.is_active:
        raise _unauthorized("user_inactive")

    return user

async def get_current_user(
    credential: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """从 Authorization 头解析出当前登录用户。

    用法：
        @router.get("/me")
        async def me(current_user: User = Depends(get_current_user)):
            ...

    失败时统一返回 401，且带 WWW-Authenticate 头（HTTP 规范要求）。
    """
    if credential is None:
        # 没带 Authorization 头，或 scheme 不是 Bearer
        raise _unauthorized("missing_or_invalid_scheme")

    token = credential.credentials
    # 必须校验 "access"：否则 refresh token 也能直接访问业务接口
    return await load_user_from_token(token, db, expected_type="access")

def require_role(*allowed_roles: str):
    async def _checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,detail="权限不足")
        return current_user
    return _checker