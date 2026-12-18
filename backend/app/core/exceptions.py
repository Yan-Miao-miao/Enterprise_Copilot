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


class ProjectNotFoundError(AppError):
    """项目不存在，或不属于当前用户。

    ⚠️ 和 `ConversationNotFoundError` 同一个理由，故意把「不存在」和
    「不属于你」合并成一个异常：

        如果告诉调用方「项目存在但不是你的」，就等于确认了「这个 id 有效」——
        攻击者可以据此枚举系统里有多少项目、哪些 id 是活的。
        统一 404，让两种情况无法区分。

    这也和对话接口的既有约定一致（`test_chat_agent_api` 锁定了「越权 404」），
    不在这里另立一套规矩。
    """

    def __init__(self, message: str = "项目不存在"):
        super().__init__(message, code="PROJECT_NOT_FOUND")


class InvalidProjectNameError(AppError):
    """项目名为空或超长。映射 400。

    为什么不复用 InvalidFileError：那个的 code 是 INVALID_FILE，
    日志里会写成「code=INVALID_FILE message=项目名不能为空」，
    排查的人会去翻文件上传的代码。独立 code 才能一眼定位。
    """

    def __init__(self, message: str = "项目名不合法"):
        super().__init__(message, code="INVALID_PROJECT_NAME")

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


class AgentError(AppError):
    """Agent 编排失败。

    映射 500，理由：这是**我们自己的问题**，不是上游服务的问题
    （上游各有自己的 code，如 LLMError / RerankError，那些映射 502）。

    什么情况会抛它：
        1. 模型幻觉出一个不存在的工具名 —— 这是编程/配置错误，
           必须让人看到，而不是当成"查不到"静默继续（见 sprint4_design 3.6）
        2. 模型跑完整个循环却什么都没产出（空回答）

    ⚠️ 注意区分：**工具内部的**数据类错误（上游 502、查不到数据）
       不抛这个异常，而是作为 ToolResult 返回给模型自己处理。
       见 app/agent/tools/base.py 的规则 ②。
    """

    def __init__(self, message: str = "Agent 执行失败"):
        super().__init__(message, code="AGENT_ERROR")


class RateLimitExceededError(AppError):
    """请求超过配额。映射 429 Too Many Requests。

    ⚠️ 必须带 `retry_after`（秒）：429 只告诉客户端"你被限了"，
       不告诉它"多久后能重试"的话，客户端只能瞎猜 ——
       要么立刻重试（把限流变成更猛的攻击），要么永久放弃。
       这个值会写进 `Retry-After` 响应头（HTTP 标准字段）。

    为什么带上"可以改用 RAG 模式"这类提示：
        agent 模式一次问答 = 2~6 次模型调用，额度是 rag 的数倍。
       用户被限时最需要的不是"你超了"，而是"怎么才能继续问"。

    为什么单独一个 code 而不是复用通用错误：
       前端对 429 的处理与其他 4xx 完全不同（应当退避重试，
       而不是弹"操作失败"）。客户端要能只看 code 就分辨出来。
    """

    def __init__(
        self,
        message: str = "请求过于频繁，请稍后重试",
        retry_after: int = 60,
    ):
        super().__init__(message, code="RATE_LIMITED")
        self.retry_after = max(1, int(retry_after))


class TaskEnqueueError(AppError):
    """后台任务入队失败（Sprint 5 Step 5.4）。映射 503 Service Unavailable。

    什么时候会抛：`TASK_BACKEND=celery` 而 broker（RabbitMQ）不可用时，
    `task.delay()` 会抛异常。

    ⚠️ 为什么必须是 503 而不是 500 或"假装成功"：

        500      听起来是"我们的代码有 bug"，实际是**依赖服务不可用** ——
                 排查方向会被带偏，客户端也不知道该重试
        假装成功  最危险：文档会永远停在 `pending`，用户以为在处理，
                 其实任务根本没进队列。**没有任何地方会报错。**

    所以：明确失败 + 明确原因，并且把文档置为 `failed`
    （否则它会一直显示"处理中"）。
    """

    def __init__(self, message: str = "后台任务入队失败，请稍后重试"):
        super().__init__(message, code="TASK_ENQUEUE_FAILED")


class FetchError(AppError):
    """抓取网址失败：网络问题、目标站点返回错误、内容过大。映射 502。

    为什么是 502 而不是 500：这是**上游**（对方站点）的问题，
    不是我们的代码错，也不是用户的请求错 —— 换个时间重试可能就好了。
    """

    def __init__(self, message: str = "抓取失败"):
        super().__init__(message, code="FETCH_ERROR")


class UnsafeUrlError(AppError):
    """网址指向内网/回环/非 http(s)，拒绝抓取。映射 400。

    ⚠️ 必须和 FetchError 分开一个 code：这是**安全拒绝**，不是「抓不到」。
       日志里要能一眼区分「用户试图打内网」和「对方站点挂了」——
       前者需要看是谁在试探，后者只需要重试。
    """

    def __init__(self, message: str = "该网址不允许抓取"):
        super().__init__(message, code="UNSAFE_URL")


class InvalidRoleError(AppError):
    """角色名不在白名单里。映射 400。

    ⚠️ 为什么不静默忽略、或者当成 employee 处理：
       那样用户会以为设置生效了，实际权限没变 —— 正是改造前
       `'Admin'` 大写那种静默失权的来源。

    📌 定义在这里（而不是 core/roles.py）是**项目约定**：
       所有业务异常集中在 exceptions.py，`error_handlers.py` 才能
       靠 `inspect` 全量检查"有没有漏登记"。放在别处的话，
       `test_every_app_error_subclass_is_registered` 会**看不见它** ——
       漏登记就会静默降级成 400，而这正是那个测试要防的事。
    """

    def __init__(self, message: str = "角色不合法"):
        super().__init__(message, code="INVALID_ROLE")


class AdminOperationError(AppError):
    """管理操作被业务规则拒绝（改自己、越级、会锁死系统）。映射 409。

    为什么是 409 而不是 403：
        403 是「你没有这个接口的权限」，而这里是「你有权限，
        但这次操作违反了一条业务规则」—— 两者要能区分开。
        前端对它们的处理完全不同：403 该提示"权限不足"，
        409 该把具体原因（不能改自己 / 级别不够）显示出来。
    """

    def __init__(self, message: str = "该操作不被允许"):
        super().__init__(message, code="ADMIN_OPERATION_REJECTED")