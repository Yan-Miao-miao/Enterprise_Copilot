from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.core.exceptions import AppError, InvalidCredentialsError, UserAlreadyExistsError, UnsupportedFileTypeError, FileTooLargeError, DocumentNotFoundError, InvalidFileError, DuplicateDocumentError,DocumentParseError, EmbeddingError, VectorStoreError, DocumentStateError, RerankError, LLMError, ConversationNotFoundError, InvalidQuestionError, AgentError, RateLimitExceededError, TaskEnqueueError, ProjectNotFoundError, InvalidProjectNameError, FetchError, UnsafeUrlError, InvalidRoleError, AdminOperationError
from app.core.logging import get_logger

logger = get_logger(__name__)

EXCEPTION_STATUS_MAP: dict[type[AppError], int] = {
  UserAlreadyExistsError: status.HTTP_409_CONFLICT,
  InvalidCredentialsError: status.HTTP_401_UNAUTHORIZED,
  UnsupportedFileTypeError: status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
  FileTooLargeError: status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
  DocumentNotFoundError: status.HTTP_404_NOT_FOUND,
  InvalidFileError: status.HTTP_400_BAD_REQUEST,
  DuplicateDocumentError: status.HTTP_409_CONFLICT,
  DocumentParseError: status.HTTP_422_UNPROCESSABLE_ENTITY,
  # 上游模型服务的问题（网络/鉴权/额度），不是我们的错 -> 502
  EmbeddingError: status.HTTP_502_BAD_GATEWAY,
  RerankError: status.HTTP_502_BAD_GATEWAY,
  LLMError: status.HTTP_502_BAD_GATEWAY,
  # 我们自己的向量存储出问题 -> 500
  VectorStoreError: status.HTTP_500_INTERNAL_SERVER_ERROR,
  DocumentStateError: status.HTTP_409_CONFLICT,
  ConversationNotFoundError: status.HTTP_404_NOT_FOUND,
  # 项目越权与项目不存在**故意共用 404** —— 403 等于确认「这个 id 存在」，
  # 会被用来枚举。与对话接口的既有约定保持一致。
  ProjectNotFoundError: status.HTTP_404_NOT_FOUND,
  InvalidProjectNameError: status.HTTP_400_BAD_REQUEST,
  InvalidQuestionError: status.HTTP_400_BAD_REQUEST,
  # Agent 编排失败 —— 是我们自己的问题（模型幻觉出不存在的工具、跑完循环却没有产出），
  # 不是上游服务的问题。上游各有独立 code 且映射 502，见上面。
  AgentError: status.HTTP_500_INTERNAL_SERVER_ERROR,
  # 超过配额 -> 429。注意**不是** 403（无权限）也不是 400（请求有问题）：
  # 请求本身完全合法，只是暂时太频繁，等一会儿再来就行。
  RateLimitExceededError: status.HTTP_429_TOO_MANY_REQUESTS,
  # 依赖服务（broker）不可用 -> 503。不是我们的代码错（500），
  # 也不是请求有问题（4xx）—— 是"暂时没法处理，稍后重试"。
  TaskEnqueueError: status.HTTP_503_SERVICE_UNAVAILABLE,
  # 网址抓取（P5）：上游站点的问题 -> 502；URL 不安全 -> 400。
  # ⚠️ 两个 code 必须分开：日志里要能一眼区分「用户试图打内网」
  #    和「对方站点挂了」，处理方式完全不同。
  FetchError: status.HTTP_502_BAD_GATEWAY,
  UnsafeUrlError: status.HTTP_400_BAD_REQUEST,
  # 角色/管理操作（P6）。三者要能区分开：
  #   INVALID_ROLE              角色名不在白名单 -> 400（客户端传错了）
  #   ADMIN_OPERATION_REJECTED  有权限但违反业务规则 -> 409（改自己/越级/会锁死）
  #   403                       压根没有这个接口的权限（由 require_role 抛 HTTPException）
  InvalidRoleError: status.HTTP_400_BAD_REQUEST,
  AdminOperationError: status.HTTP_409_CONFLICT,
}

async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    status_code = EXCEPTION_STATUS_MAP.get(type(exc), status.HTTP_400_BAD_REQUEST)

    # ⚠️ 把**根因**也记进日志。
    #
    # 为什么必须记：EmbeddingError / RerankError / LLMError 这类包装异常
    # 在 raise 时用了 `from e`，但消息里只有一句概括
    # （如「embed_documents 失败 (共 1 条, batch_size=32)」）。
    # 只记 message 的话，排查时**看不到真正的原因** ——
    # 是 429 限流？超时？401 密钥失效？三种情况的处理方式完全不同，
    # 而日志里它们长得一模一样。
    #
    # 实测踩到：评测里 14 次调用全部 502 EMBEDDING_ERROR，
    # 但日志里完全看不出为什么，只能另外写脚本复现。
    cause = None
    if exc.__cause__ is not None:
        cause = f"{type(exc.__cause__).__name__}: {exc.__cause__}"

    logger.warning(
        "业务异常",
        code=exc.code,
        message=exc.message,
        cause=cause,
        path=request.url.path,
    )

    headers = None
    # ⚠️ 429 必须带 `Retry-After`。
    #    不带的话客户端只能猜"等多久"，常见结果是**立刻重试**——
    #    那把限流变成了更密集的攻击，等于没限。
    #    这是 HTTP 标准字段（RFC 9110），浏览器与各家 SDK 都认。
    if isinstance(exc, RateLimitExceededError):
        headers = {"Retry-After": str(exc.retry_after)}

    return JSONResponse(
        status_code=status_code,
        content={"code": exc.code, "message": exc.message},
        headers=headers,
    )

def register_exception_handler(app: FastAPI) -> None:
    app.add_exception_handler(AppError, app_error_handler)