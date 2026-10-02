from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.core.exceptions import AppError, InvalidCredentialsError, UserAlreadyExistsError, UnsupportedFileTypeError, FileTooLargeError, DocumentNotFoundError, InvalidFileError, DuplicateDocumentError,DocumentParseError, EmbeddingError, VectorStoreError, DocumentStateError, RerankError, LLMError, ConversationNotFoundError, InvalidQuestionError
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
  InvalidQuestionError: status.HTTP_400_BAD_REQUEST,
}

async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    status_code = EXCEPTION_STATUS_MAP.get(type(exc), status.HTTP_400_BAD_REQUEST)
    logger.warning(
        "业务异常",
        code = exc.code,
        message = exc.message,
        path = request.url.path,
    )
    return JSONResponse(
        status_code=status_code,
        content={"code": exc.code, "message": exc.message},
    )

def register_exception_handler(app: FastAPI) -> None:
    app.add_exception_handler(AppError, app_error_handler)