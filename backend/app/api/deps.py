from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession
from collections.abc import Callable

from app.core.config import settings
from app.core.db import get_db
from app.core.logging import get_logger
from app.core.rate_limit import enforce_chat_by_user, enforce_login_by_ip
from app.core.security import (
    decode_token,
    token_issued_at,
    token_jti,
)
from app.core.token_store import is_blacklisted, is_session_revoked
from app.models import User
from app.repositories.user_repository import UserRepository
from app.schemas.chat import ChatRequest

logger = get_logger(__name__)

bearer_scheme = HTTPBearer(auto_error=False)


def unauthorized(reason: str) -> HTTPException:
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

def get_client_ip(request: Request) -> str:
    """取用于限流的客户端 IP。

    ============= ⚠️ 这个函数里有一个真实的安全取舍 =============

    `X-Forwarded-For` **只有在自己信任的反向代理后面才可信**。

    如果我们无条件相信它，攻击者只要每次请求都换一个
    `X-Forwarded-For: 1.2.3.<随机>`，登录限流就**完全失效** ——
    每个请求都被当成来自不同 IP，5 次/分钟的配额形同虚设。
    这是"实现了一个限流但等于没有"的典型写法。

    所以默认**只看 TCP 连接的对端地址**（`request.client.host`），
    只有在明确部署了可信代理时才设 `TRUST_PROXY_HEADERS=true`
    （见 config 里那个开关的说明）。

    取 XFF 的**第一段**：代理链是"客户端, 代理1, 代理2"，
    最左边才是原始客户端。
    """
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first

    if request.client is None:
        # 极少数情况（如 ASGI 传输没提供 client 信息）
        return "unknown"
    return request.client.host


async def login_rate_limit(request: Request) -> None:
    """登录接口的限流依赖：按 IP 限制尝试次数。

    放在依赖里而不是写在处理函数开头，是为了让"哪些端点被限流"
    在路由声明处一眼可见（`dependencies=[Depends(login_rate_limit)]`），
    而不是埋在函数体里靠人记得加。
    """
    await enforce_login_by_ip(get_client_ip(request))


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
        raise unauthorized(f"invalid_{expected_type}_token")

    sub = payload.get("sub")
    if sub is None:
        raise unauthorized("missing_sub_claim")

    try:
        user_id = int(sub)
    except (TypeError, ValueError):
        raise unauthorized("invalid_sub_claim") from None

    # ⚠️ 吊销检查（Sprint 5 Step 5.3b）。这是 `/logout` 能真正生效的地方 ——
    #    没有这两步，登出只是客户端把 token 丢掉，服务端仍然认它。
    if await is_blacklisted(token_jti(payload)):
        raise unauthorized("token_blacklisted")
    if await is_session_revoked(user_id, token_issued_at(payload)):
        raise unauthorized("session_revoked")

    user = await UserRepository(db).get_by_id(user_id)

    if user is None:
        raise unauthorized("user_not_found")

    if not user.is_active:
        raise unauthorized("user_inactive")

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
        raise unauthorized("missing_or_invalid_scheme")

    token = credential.credentials
    # 必须校验 "access"：否则 refresh token 也能直接访问业务接口
    return await load_user_from_token(token, db, expected_type="access")

def require_role(*allowed_roles: str):
    async def _checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,detail="权限不足")
        return current_user
    return _checker


# ---------------------------------------------------------------------------
# 限流依赖（Sprint 5 Step 5.3）
#
# ⚠️ 必须定义在 `get_current_user` **之后**：`chat_rate_limit` 在函数签名里
#    用 `Depends(get_current_user)` 引用了它，而默认参数是在**定义时**求值的。
#    放在前面会直接 NameError（实测踩到）。
# ---------------------------------------------------------------------------
async def chat_rate_limit(
    payload: ChatRequest,
    current_user: User = Depends(get_current_user),
) -> None:
    """问答接口的限流依赖：按用户，且 agent 模式的额度更低。

    ⚠️ 为什么这里能读到 `payload`：
       FastAPI 会缓存请求体解析结果，**依赖与端点拿到的是同一个对象**，
       所以依赖里读 body 不会把请求体消耗掉。
       这样"额度取决于 mode"就不必写进每个端点的函数体里。

    ⚠️ 身份用 `current_user.id`，**不用 IP**：按 IP 限会误伤
       同一出口 IP 后面的整个办公室（共用 NAT 很常见）。
    """
    await enforce_chat_by_user(current_user.id, payload.mode)