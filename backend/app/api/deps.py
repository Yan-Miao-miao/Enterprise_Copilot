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
    payload = decode_token(token, "access")
    if payload is None:
        # 涵盖：格式非法、签名不匹配、已过期、是 refresh token
        raise _unauthorized("invalid_or_expired_token")

    sub = payload.get("sub")
    if sub is None:
        raise _unauthorized("missing_sub_claim")

    try:
        user_id = int(sub)
    except (TypeError, ValueError):
        # sub 被人为改成非数字（签名校验通常会先拦下，这里是防御性兜底）
        raise _unauthorized("invalid_sub_claim") from None

    user = await UserRepository(db).get_by_id(user_id)

    if user is None:
        # 场景：token 未过期，但用户已被删除
        raise _unauthorized("user_not_found")

    if not user.is_active:
        # 场景：token 签发后用户被停用。
        # JWT 是无状态的，签出去就管不着，所以每次请求都要重新查库校验。
        # 这牺牲了「无状态」的性能优势，换来「权限可立即撤销」。
        raise _unauthorized("user_inactive")

    return user

def require_role(*allowed_roles: str):
    async def _checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,detail="权限不足")
        return current_user
    return _checker