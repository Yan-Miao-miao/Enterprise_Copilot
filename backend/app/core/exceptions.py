class AppError(Exception):
    def __init__(self, message: str = "处理失败", code: str = "APP_ERROR"):
        self.message = message
        self.code = code 
        super().__init__(self.message)


class UserAlreadyExistsError(AppError):
    def __init__(self, message: str = "用户名或邮箱已被占用"):
        super().__init__(message, code="USER_ALREADY_EXISTS")

class InvalidCredentialsError(AppError):
    def __init__(self, message = "用户名或密码错误"):
        super().__init__(message, code="INVALID_CREDENTIALS")

class UnsupportedFileTypeError(AppError):
    def __init__(self, message: str = "不支持文件类型"):
        super().__init__(message, code="UNSUPPORTED_FILE_TYPE")

class FileTooLargeError(AppError):
    def __init__(self, message: str = "文件超过大小限制"):
        super().__init__(message, code="FILE_TOO_LARGE")


class InvalidFileError(AppError):
    """上传的文件本身不合法（空文件名、空内容、含非法字符等）。

    为什么不复用 InvalidCredentialsError：那个映射到 HTTP 401。
    文件格式问题与「身份未验证」毫无关系 —— 返回 401 会让前端
    以为登录态失效，进而去刷新 token 甚至把用户登出。
    本异常映射到 400（客户端输入错误）。
    """

    def __init__(self, message: str = "文件不合法"):
        super().__init__(message, code="INVALID_FILE")


class DocumentNotFoundError(AppError):
    def __init__(self, message: str = "文档不存在"):
        super().__init__(message, code="DOCUMENT_NOT_FOUND")

class DuplicateDocumentError(AppError):
    def __init__(self, message = "文档已存在"):
        super().__init__(message, code="DUPLICATE_DOCUMENT")

class DocumentParseError(AppError):
    def __init__(self, message = "文件解析失败"):
        super().__init__(message, code="DOCUMENT_PARSE_ERROR")

class EmbeddingError(AppError):
    """文本向量化失败：网络、鉴权、额度、维度不符等。"""

    def __init__(self, message: str = "文本向量化失败"):
        super().__init__(message, code="EMBEDDING_ERROR")

class VectorStoreError(AppError):
    """向量库操作失败：连接、建表、写入、检索等。

    code 必须独立于基类的 APP_ERROR —— 否则在日志和响应里
    与「未分类的通用错误」完全无法区分，排查时看不出是向量库出的问题。
    """

    def __init__(self, message: str = "向量库操作失败"):
        super().__init__(message, code="VECTOR_STORE_ERROR")

class DocumentStateError(AppError):
    """文档当前状态不允许该操作（如对非 FAILED 的文档执行重试）。"""

    def __init__(self, message: str = "文档当前状态不允许该操作"):
        super().__init__(message, code="DOCUMENT_STATE_ERROR")

class RerankError(AppError):
    """重排序失败：网络、鉴权、额度、返回结构异常等。

    与 EmbeddingError 同属「上游模型服务出问题」，所以也映射 502。
    单独一个 code 是为了和向量化区分开 —— 两个阶段都调外部 API，
    但排查方向完全不同（一个查 embedding 服务，一个查 rerank 服务）。
    """

    def __init__(self, message: str = "重排序失败"):
        super().__init__(message, code="RERANK_ERROR")

class LLMError(AppError):
    """大模型调用失败：网络、鉴权、额度、返回内容为空等。

    三个上游服务（embedding / rerank / LLM）都有独立 code，
    因为它们指向**不同的服务商和排查方向**：
        EmbeddingError -> 硅基流动的向量模型
        RerankError    -> 硅基流动的重排模型
        LLMError       -> DeepSeek 的对话模型
    """

    def __init__(self, message: str = "大模型调用失败"):
        super().__init__(message, code="LLM_ERROR")

class ConversationNotFoundError(AppError):
    """会话不存在，或不属于当前用户。

    ⚠️ 故意把「不存在」和「不属于你」合并成同一个异常。
    如果告诉调用方「存在但不是你的」，就等于泄漏了「这个 id 有效」——
    攻击者可以据此枚举出系统里有多少会话。
    统一返回 404，让两种情况无法区分。
    """

    def __init__(self, message: str = "会话不存在"):
        super().__init__(message, code="CONVERSATION_NOT_FOUND")

class InvalidQuestionError(AppError):
    """提问为空或纯空白。

    为什么不复用 InvalidFileError（虽然同为 400）：
        那个的 code 是 INVALID_FILE，日志里会写成
        「业务异常 code=INVALID_FILE message=提问内容不能为空」——
        排查的人会去翻文件上传的代码。独立 code 才能一眼定位。

    为什么接口层已经用 min_length=1 拦了，这里还要再拦一次：
        min_length 只管**长度**。「   」「\\t」长度不为 0，能过 schema，
        但作为问题毫无意义。两层各管一段：格式归 schema，语义归业务。
    """

    def __init__(self, message: str = "提问内容不能为空"):
        super().__init__(message, code="INVALID_QUESTION")