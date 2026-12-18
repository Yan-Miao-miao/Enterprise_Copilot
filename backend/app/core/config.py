"""应用配置管理。

设计要点
--------
1. 所有配置集中在这一个 Settings 类中，其他地方一律 `from app.core.config import settings`。
   禁止在业务代码里出现 `os.getenv(...)` —— 那样配置就散落各处、无法统一校验。

2. 值来源于（优先级从高到低）：
      真实环境变量  >  backend/.env 文件  >  本文件中的默认值
   这样 Docker / CI 里可以直接注入环境变量，本地开发则靠 .env，行为一致。

3. 字段名与 backend/.env 中的变量名**逐一大写对应**，便于互相查找。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ---------------------------------------------------------------------------
# 路径基准
# ---------------------------------------------------------------------------
# 本文件位于 backend/app/core/config.py
#   parents[0] = backend/app/core
#   parents[1] = backend/app
#   parents[2] = backend          <- 项目后端的根目录
#
# 为什么需要它：.env 里的 DATABASE_URL 写的是相对路径 "./data/app.db"。
# 如果直接拿这个相对路径用，最终落到哪个目录取决于「你在哪里执行命令」，
# 从项目根目录跑和从 backend/ 跑会生成两个不同的数据库文件 —— 这是个隐蔽的坑。
# 所以我们统一以 backend/ 为基准，把相对路径转成绝对路径。
BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """全局配置对象。实例化时即完成读取 + 类型转换 + 校验。"""

    # SettingsConfigDict 是 pydantic-settings v2 的配置方式（v1 用的是内部 class Config）
    model_config = SettingsConfigDict(
        # .env 文件的绝对路径。即使从任意目录启动服务也能正确找到
        env_file=BACKEND_DIR / ".env",
        # 使用 UTF-8 读取，否则中文注释在某些 Windows 环境下会乱码
        env_file_encoding="utf-8",
        # 允许 .env 中存在 Settings 类里没有定义的变量。
        # 设为 False 会更严格（能帮你发现拼错的变量名），但也会因为注释/临时变量而报错。
        # 这里选 True，代价是变量名拼错时不会报错 —— 所以下面所有字段都要仔细核对。
        extra="ignore",
        # 大小写不敏感：.env 里写 app_name 或 APP_NAME 都能读到
        case_sensitive=False,
        # ⚠️ 关键设置，踩过坑：默认值为 True 时，pydantic-settings 会对
        # list / dict 这类「复杂类型」字段在读取源头就执行 json.loads()。
        # 这意味着 .env 里必须写 ["http://a.com"] 这种 JSON 格式，
        # 而且这个解码发生在 field_validator 之前 —— 校验器根本没机会介入，
        # 直接抛 SettingsError 导致应用启动失败。
        # 关掉它之后，.env 的值会以原始字符串形式交给下面的校验器自行解析，
        # 于是就能支持更符合直觉的逗号分隔写法。
        enable_decoding=False,
    )

    # =======================================================================
    # 应用基础配置
    # =======================================================================
    APP_NAME: str = "Enterprise Copilot"
    APP_ENV: Literal["local", "dev", "staging", "prod"] = "local"
    APP_DEBUG: bool = False
    APP_HOST: str = "127.0.0.1"
    APP_PORT: int = 8000
    CORS_ORIGINS: list[str] = Field(default_factory=list)

    # =======================================================================
    # 数据库
    # =======================================================================
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/app.db"
    DATABASE_ECHO: bool = False
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 20

    # =======================================================================
    # JWT 认证
    # =======================================================================
    JWT_SECRET_KEY: str = "CHANGE_ME"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # =======================================================================
    # LLM —— 对话模型（DeepSeek）
    # =======================================================================
    # 注意：DeepSeek 兼容 OpenAI 协议，所以我们用 openai SDK 调用，
    # 只把 base_url 指向 DeepSeek 即可。换供应商 = 改这一个变量。
    LLM_BASE_URL: str = "https://api.deepseek.com/v1"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = "deepseek-chat"
    LLM_TEMPERATURE: float = 0.1
    LLM_MAX_TOKENS: int = 2048
    LLM_TIMEOUT: int = 60

    # =======================================================================
    # Embedding —— 向量化（硅基流动）
    # =======================================================================
    # 为什么和 LLM 分开配置？因为 DeepSeek 没有 Embedding 接口，
    # 这两组配置指向**不同的服务商**。这是本项目第一个「多供应商」设计点。
    EMBEDDING_BASE_URL: str = "https://api.siliconflow.cn/v1"
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_MODEL: str = "BAAI/bge-m3"
    EMBEDDING_DIMENSION: int = 1024
    EMBEDDING_BATCH_SIZE: int = 32

    # =======================================================================
    # Rerank —— 重排序（硅基流动）
    # =======================================================================
    RERANK_BASE_URL: str = "https://api.siliconflow.cn/v1"
    RERANK_API_KEY: str = ""
    RERANK_MODEL: str = "BAAI/bge-reranker-v2-m3"
    RETRIEVAL_TOP_K: int = 20
    RERANK_TOP_N: int = 5

    # =======================================================================
    # RAG 问答（Sprint 3）
    # =======================================================================
    # 「检索不到」的分数阈值。
    #
    # ⚠️ 默认 0.0 = **不做分数短路**，只拦「一个候选都没有」（空知识库）。
    #    这是实测之后改的，原因如下。
    #
    # 最初的设想（已推翻）：用 rerank 分数做阈值，太低就直接返回
    # 「根据现有资料无法回答」，省一次 LLM 调用。
    # 在线数据推翻了这个设想 —— 用户问「文档在讲什么」，实测：
    #
    #     查询                        rerank 最高分
    #     「技术架构」                  0.7199      <- 正常
    #     「这个文档的主要内容是什么」     0.0181      <- 勉强过阈值
    #     「文档在讲什么」                0.0032      <- 被 0.01 的阈值误拒 ✗
    #     「红烧肉怎么做」（真无关）       0.0000228   <- 正确拒绝
    #
    #     「文档在讲什么」是个**元问题**（问文档本身，而不是文档里的
    #     某个知识点）。reranker 是交叉编码器，它判断"问题和这段文本的
    #     相关性"——而那段文本在陈述架构，不是在说明自己是什么。
    #     所以分数低是**合理的**，但结论是错的：答案明明就在上下文里。
    #
    # 更根本的问题：这个分数跨 query 极不稳定（实测 0.0000228 ~ 0.7199，
    # 跨越 5 个数量级），"误拒的元问题"和"真无关的内容"在这个区间里重叠，
    # 不存在安全的阈值。
    #
    # 实测验证（把候选直接交给 LLM，让它按 prompt 规则自己判断）：
    #     「文档在讲什么」      -> 正确作答（还总结出了架构要点）
    #     「红烧肉怎么做」      -> 正确拒答
    #     「公司的年假有几天」   -> 正确拒答
    #     「用了什么框架」      -> 正确作答
    #     4/4 全部符合预期
    #
    # 结论：误拒的代价（用户以为没资料，实际有）远大于多调一次 LLM 的代价
    #       （约 330 prompt tokens）。所以默认关掉分数短路。
    #
    # 如果将来要做成本控制（比如知识库很大、QPS 很高），可以把它调高 ——
    # 但要清楚代价是**会误拒元问题**，并且应该先用真实 query 分布验证阈值。
    RAG_MIN_RERANK_SCORE: float = 0.0

    # 带最近几轮对话进 prompt。「轮」= 一问一答。
    RAG_HISTORY_ROUNDS: int = 3

    # 参考资料拼进 prompt 的字数上限。防止长文档把上下文撑爆
    # （5 条 chunk × 500 字 = 2500 字，正常不会触发）。
    RAG_MAX_CONTEXT_CHARS: int = 6000

    # =======================================================================
    # Agent（Sprint 4）
    # =======================================================================
    # Agent 循环的最大步数。一步 = 模型决策一次 + 工具执行一次。
    #
    # 为什么要有上限：Agent 是个循环，没有终止保证就会无限烧 API 额度。
    # 取 6 的依据：本项目最复杂的场景是「查制度 + 查个人记录 + 综合」，
    # 正常 2~3 步完成；留一倍余量给「模型第一次参数填错、自己纠正」。
    #
    # ⚠️ 这是**业务层**的上限（达到时干净收尾、把已拿到的信息答出来）。
    #    框架层的兜底是 AGENT_RECURSION_LIMIT，见那边的说明。
    AGENT_MAX_STEPS: int = 6

    # 工具调用需要确定性：同一个问题应该调同样的工具、同样的参数。
    # 用 0.0 而不是全局默认的 0.1 —— 和 QueryRewriter 用 0.0 是同一个理由：
    # 工具选择会直接决定答案依据什么数据，不该有随机性。
    AGENT_TEMPERATURE: float = 0.0

    # 单个工具结果进入模型上下文的字数上限。
    #
    # 为什么必须有：工具结果会进模型上下文。一个没设上限的查询
    # （比如"列出所有文档"）会撑爆上下文、烧钱，还顺带把 prompt 里的
    # 指令挤掉。超出时**截断并注明**，而不是静默丢弃。
    AGENT_TOOL_RESULT_MAX_CHARS: int = 4000

    # Knowledge 工具默认送进结果的片段条数（对齐 RERANK_TOP_N）。
    # 模型可以在工具参数里覆盖它。
    AGENT_KNOWLEDGE_TOP_N: int = 5

    # 框架级兜底：LangGraph 的 recursion_limit。
    #
    # 为什么业务上限之外还要它：AGENT_MAX_STEPS 靠 state 里的计数器实现，
    # 万一计数器写错了（比如条件边判断反了），循环就没人管了。
    # 它是**最后一道防线**，触发方式是抛 GraphRecursionError（当 500 处理）——
    # 所以设得比业务上限宽松，正常情况下永远不该走到它。
    #
    # ⚠️ 必须 > 2 * AGENT_MAX_STEPS：每一步 = 模型调用 + 工具调用 = 2 个 superstep。
    #    配错了会在运行到业务上限时**先**被框架抛异常，用户看到 500
    #    而不是"信息不足"的正常回答。启动自检会拦这个配置错误。
    AGENT_RECURSION_LIMIT: int = 20

    # =======================================================================
    # 向量数据库
    # =======================================================================
    QDRANT_MODE: Literal["local", "server"] = "local"
    QDRANT_PATH: str = "./data/qdrant"
    QDRANT_URL: str = "http://127.0.0.1:6333"
    QDRANT_COLLECTION: str = "enterprise_knowledge"

    # =======================================================================
    # Redis（Sprint 5 Step 5.2）
    # 用途只有三个，别扩张（见 docs/sprint5_design.md D5-3）：
    #     1. refresh token 黑名单（jti 级别的吊销）
    #     2. 限流计数（要跨 worker 共享，进程内 dict 在多进程下失效）
    #     3. Celery 的 result backend
    # ❌ 不缓存检索结果、不缓存会话 —— 缓存失效策略出错会让用户看到
    #    已经删除的资料，比慢几秒严重得多。
    # =======================================================================
    #
    # ⚠️ 默认关闭是**有意的**（D2「先本地跑通」的直接应用）：
    #    没有 Redis 也能启动、也能跑测试。
    #    代价是**限流与 token 吊销都不生效** —— 所以 APP_ENV=prod
    #    且这里为 False 时，启动自检会**直接拒绝启动**。
    #    "忘了开 Redis 于是完全没有限流"是最糟的情况：它不报错、
    #    功能看起来一切正常，只会在被刷爆时才发现。
    REDIS_ENABLED: bool = False
    REDIS_URL: str = "redis://127.0.0.1:6379/0"

    # --- 限流配额（每分钟，Sprint 5 Step 5.3）---
    # ⚠️ agent 明显低于 rag，这不是随手定的：一次 agent 问答 = 2~6 次 LLM
    #    + 每次检索 1 次 rerank，同一个"1 次请求"可能烧掉 6 倍。
    #    实测：agent 那批问题平均耗时 11.4 秒、11 次工具调用 / 10 题。
    RATE_LIMIT_LOGIN_PER_MINUTE: int = 5      # 按 IP；同时缓解登录的时间侧信道
    RATE_LIMIT_CHAT_PER_MINUTE: int = 30      # 按用户（rag 模式）
    RATE_LIMIT_AGENT_PER_MINUTE: int = 10     # 按用户（agent 模式，贵得多）

    # ⚠️ 是否信任 `X-Forwarded-For` 头来判定客户端 IP。
    #
    # **默认 false**，因为无条件相信它会让限流完全失效：
    # 攻击者每次请求换一个 XFF 值，就被当成来自不同 IP，
    # 登录限流的 5 次/分钟形同虚设。
    #
    # 只有**明确部署了可信反向代理**（Nginx/Traefik/云 LB）时才打开。
    # 本项目当前没有代理，所以默认关闭。
    TRUST_PROXY_HEADERS: bool = False

    # --- 上游重试（Sprint 5 Step 5.8）---
    # ⚠️ 只作用于 embedding / rerank（幂等、便宜）；**LLM 刻意不重试**
    #    （贵、不幂等、用户已经等了几秒）。见 core/retry.py 的说明。
    #
    # 退避是"指数 × 抖动"：固定间隔会让一批失败任务在同一时刻
    # 再次涌向已经过载的上游（惊群），把重试变成第二波攻击。
    UPSTREAM_RETRY_ATTEMPTS: int = 3
    UPSTREAM_RETRY_BASE_DELAY: float = 0.5
    UPSTREAM_RETRY_MAX_DELAY: float = 8.0

    # =======================================================================
    # 异步任务
    # =======================================================================
    TASK_BACKEND: Literal["background", "celery"] = "background"
    CELERY_BROKER_URL: str = "amqp://guest:guest@127.0.0.1:5672//"
    #
    # ⚠️ Celery 的结果**故意用 db 1**，和上面 REDIS_URL 的 db 0 分开。
    #    两者混在一个 db 里的话，一次运维操作 FLUSHDB（清缓存/清限流计数，
    #    很正常的动作）会**同时清掉所有异步任务的结果** ——
    #    表现是"任务明明跑完了，状态却查不到"。
    #    这种故障排查起来会绕很远，分开是最省事的预防。
    CELERY_RESULT_BACKEND: str = "redis://127.0.0.1:6379/1"
    #
    # 任务重试：指数退避 + 抖动（Celery 的 retry_backoff / retry_jitter）。
    # ⚠️ 抖动不是可选项：固定间隔重试会让一批同时失败的任务在**同一时刻**
    #    再次涌向已经过载的上游（惊群），把"重试"变成"第二波攻击"。
    CELERY_TASK_MAX_RETRIES: int = 3
    # 卡死的任务会一直占着 worker，所以要设上限。
    # 当前最大语料（102 chunks）实测约 40 秒跑完，300 秒留足余量。
    CELERY_TASK_SOFT_TIME_LIMIT: int = 300

    # =======================================================================
    # 文件上传与文档处理（Sprint 2 使用）
    # =======================================================================
    UPLOAD_DIR: str = "./data/uploads"
    MAX_UPLOAD_SIZE_MB: int = 50

    # 允许上传的扩展名（小写、含点）。在 .env 中多个值用逗号分隔。
    #
    # 为什么用白名单而不是黑名单：黑名单永远列不全。除了 .exe / .php，
    # 还有 .phtml / .jsp / .svg / .html 一堆能触发脚本执行的扩展名，
    # 以及 `report.pdf.exe` 这种双扩展名绕过。白名单是唯一可靠的做法。
    ALLOWED_EXTENSIONS: list[str] = Field(
        default_factory=lambda: [".pdf", ".docx", ".txt", ".md"]
    )

    # --- 网址抓取（校园通知场景）---
    # 单个页面的抓取超时。给得比普通请求宽松：对方站点常常很慢。
    INGEST_HTTP_TIMEOUT_SECONDS: float = 20.0

    # 单次抓取的字节上限（页面和每个附件各自适用）。
    # ⚠️ 必须有上限：否则一个指向大文件的 URL 就能把内存吃光。
    INGEST_MAX_BYTES: int = 20 * 1024 * 1024

    # 一个页面最多顺带导入几个附件。
    # 校园通知常见「正文 + 3~5 个附件」，给到 10 够用；
    # 再多就是异常页面（比如整页都是附件列表），该手工处理。
    INGEST_MAX_ATTACHMENTS: int = 10

    # 抓取时使用的 User-Agent。
    # ⚠️ 如实说明自己是谁，不要伪装成浏览器 —— 这是抓取的礼貌边界。
    INGEST_USER_AGENT: str = "EnterpriseCopilot/0.1 (knowledge-base importer)"

    # --- 文本切分（RAG 的前置步骤）---
    # 单个 chunk 的目标字符数。中文按字符计（中文没有空格可分词）。
    # 500 字符远未触及 bge-m3 的 8192 token 上限，留足余量。
    CHUNK_SIZE: int = 500
    # 相邻 chunk 的重叠字符数。
    # 为什么必须重叠：一个句子被从中间切断时，两半的语义都不完整。
    # 重叠保证跨边界的信息至少在一个 chunk 里是完整的。
    #
    # ⚠️ 必须严格小于 CHUNK_SIZE。否则切分算法每步只能前进
    #    (CHUNK_SIZE - CHUNK_OVERLAP) <= 0 个字符，会陷入死循环。
    #    启动自检会拦截这个配置错误。
    CHUNK_OVERLAP: int = 50

    # =======================================================================
    # 日志
    # =======================================================================
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    LOG_FORMAT: Literal["console", "json"] = "console"

    # =======================================================================
    # 校验器
    # =======================================================================
    @field_validator("CORS_ORIGINS", "ALLOWED_EXTENSIONS", mode="before")
    @classmethod
    def _parse_csv_lists(cls, v: object) -> object:
        """把逗号分隔的字符串转成列表（多个 list 字段共用）。

        为什么必须手写？因为环境变量只能是字符串。
        .env 里写的是 `CORS_ORIGINS=http://a.com,http://b.com`，
        而 pydantic 对 list[str] 默认只接受 JSON 形式 `["http://a.com"]`。
        没有这个校验器，启动时会直接抛 ValidationError。

        另外要兼顾三种输入：字符串（来自 .env）、列表（来自代码默认值/测试）、空值。
        """
        if isinstance(v, str):
            # 空字符串 -> 空列表，避免出现 [""] 这种脏数据
            if not v.strip():
                return []
            return [item.strip() for item in v.split(",") if item.strip()]
        return v

    @field_validator("ALLOWED_EXTENSIONS", mode="after")
    @classmethod
    def _normalize_extensions(cls, v: list[str]) -> list[str]:
        """把扩展名统一成小写、带前导点的形式。

        为什么需要：.env 里手写时极易写成 `PDF` 或 `pdf`，
        而上传校验是拿 `Path(filename).suffix.lower()` 去比对的。
        不做归一化的话，配置看起来生效了、实际永远匹配不上 ——
        这种「配置静默失效」是最难排查的一类问题。

        顺便去掉空项，避免 `.pdf,,.txt` 产生空字符串。
        """
        normalized: list[str] = []
        for ext in v:
            ext = ext.strip().lower()
            if not ext:
                continue
            if not ext.startswith("."):
                ext = f".{ext}"
            normalized.append(ext)
        return normalized

    # =======================================================================
    # 派生属性
    # =======================================================================
    # 下面这些不是配置项，而是从配置推导出来的便捷值。
    # 用 property 而不是字段，因为它们不应该被 .env 覆盖。
    # 前缀加下划线之外的命名要注意：pydantic 会忽略以 _ 开头的属性，
    # 所以用普通名字 + @property 是安全的。
    # =======================================================================

    @property
    def is_development(self) -> bool:
        """是否处于本地/开发环境。用于决定是否开启详细报错、是否暴露 API 文档。"""
        return self.APP_ENV in ("local", "dev")

    @property
    def is_sqlite(self) -> bool:
        """当前是否使用 SQLite。

        用途：SQLite 不需要连接池参数，Sprint 5 换 MySQL 时才启用。
        业务代码里可以用它做分支，避免把数据库差异硬编码到各处。
        """
        return self.DATABASE_URL.startswith("sqlite")

    @property
    def sync_database_url(self) -> str:
        """把异步驱动换成同步驱动。

        用途：Alembic 数据库迁移和 pytest 的部分场景需要同步连接。
        例：sqlite+aiosqlite:///x.db -> sqlite:///x.db
        """
        return self.DATABASE_URL.replace("+aiosqlite", "").replace("+aiomysql", "+pymysql")

    @property
    def resolved_database_url(self) -> str:
        """把 DATABASE_URL 中的相对路径解析为基于 backend/ 的绝对路径。

        这是为了解决前面提到的「在哪个目录启动服务」的坑。
        SQLite 特有的处理，MySQL 的 URL 不含文件路径，原样返回。
        """
        if not self.is_sqlite:
            return self.DATABASE_URL

        prefix = "sqlite+aiosqlite:///"
        if not self.DATABASE_URL.startswith(prefix):
            return self.DATABASE_URL

        raw_path = self.DATABASE_URL[len(prefix):]
        path = Path(raw_path)
        if not path.is_absolute():
            path = (BACKEND_DIR / path).resolve()
        # 确保父目录存在，否则 SQLite 首次连接会因目录不存在而失败
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"{prefix}{path.as_posix()}"

    @property
    def resolved_upload_dir(self) -> Path:
        path = Path(self.UPLOAD_DIR)
        if not path.is_absolute():
            path = (BACKEND_DIR / path).resolve()
        return path

    @property
    def resolved_qdrant_path(self) -> Path:
        """把 QDRANT_PATH 解析成基于 backend/ 的绝对路径。

        为什么需要：和 resolved_database_url / resolved_upload_dir 同一个理由 ——
        QDRANT_PATH 在 .env 里写的是相对路径 "./data/qdrant"，直接用的话，
        往哪写取决于「你在哪个目录启动服务」：从项目根目录跑和从 backend/
        跑会生成两份完全独立的向量库，而且检索起来「时灵时不灵」，
        极难排查。统一以 backend/ 为基准。

        Sprint 5 换成 Qdrant 容器时走 QDRANT_URL，这个属性就不再被使用。
        """
        path = Path(self.QDRANT_PATH)
        if not path.is_absolute():
            path = (BACKEND_DIR / path).resolve()
        return path

    def validate_for_startup(self) -> None:
        """启动时的配置自检。

        为什么需要它：很多配置错误（比如忘了填 API Key）如果在第一次调用
        LLM 时才暴露，排查成本很高。我们在应用启动时就主动检查并给出
        明确的修复指引，这叫「快速失败（fail fast）」。

        注意：只在非测试环境严格校验，避免 pytest 需要真实密钥才能跑。
        """
        problems: list[str] = []

        # --- 与环境无关的纯逻辑约束（任何环境都必须成立）---
        # 放在这里而不是 field_validator：它是「两个字段之间」的关系，
        # 单字段校验器看不到彼此。且这类错误一旦漏过，表现是切分死循环，
        # 比启动报错难排查得多。
        if self.CHUNK_SIZE <= 0:
            problems.append(f"CHUNK_SIZE 必须为正数，当前为 {self.CHUNK_SIZE}")

        if self.CHUNK_OVERLAP < 0:
            problems.append(f"CHUNK_OVERLAP 不能为负数，当前为 {self.CHUNK_OVERLAP}")

        if self.CHUNK_OVERLAP >= self.CHUNK_SIZE:
            problems.append(
                f"CHUNK_OVERLAP({self.CHUNK_OVERLAP}) 必须小于 "
                f"CHUNK_SIZE({self.CHUNK_SIZE})，"
                f"否则切分每步只能前进 "
                f"{self.CHUNK_SIZE - self.CHUNK_OVERLAP} 个字符，会陷入死循环"
            )

        # --- Agent 相关（Sprint 4）---
        # 同样是「两个字段之间」的关系，所以放在这里而不是 field_validator。
        if self.AGENT_MAX_STEPS <= 0:
            problems.append(f"AGENT_MAX_STEPS 必须为正数，当前为 {self.AGENT_MAX_STEPS}")

        if self.AGENT_RECURSION_LIMIT <= 2 * self.AGENT_MAX_STEPS:
            problems.append(
                f"AGENT_RECURSION_LIMIT({self.AGENT_RECURSION_LIMIT}) 必须大于 "
                f"2 * AGENT_MAX_STEPS({self.AGENT_MAX_STEPS})"
                f"={2 * self.AGENT_MAX_STEPS}：每一步 Agent 循环 = 模型调用 + "
                f"工具调用 = 2 个 superstep，配小了会在到达业务上限之前"
                f"就被框架抛 GraphRecursionError，用户看到 500 而不是"
                f"「信息不足」的正常回答"
            )

        # --- 环境相关的约束 ---
        if self.JWT_SECRET_KEY in ("", "CHANGE_ME"):
            problems.append("JWT_SECRET_KEY 未配置，请在 backend/.env 中设置")

        if self.APP_ENV == "prod":
            # 生产环境必须把三组密钥都配好
            if not self.LLM_API_KEY:
                problems.append("LLM_API_KEY 未配置（生产环境必需）")
            if not self.EMBEDDING_API_KEY:
                problems.append("EMBEDDING_API_KEY 未配置（生产环境必需）")
            if self.APP_DEBUG:
                problems.append("生产环境不应开启 APP_DEBUG")

            # ⚠️ Redis 关闭时**限流与 token 吊销都完全不生效**，而且不报错。
            #    这是"静默降级"，比启动失败危险得多 —— 宁可起不来。
            if not self.REDIS_ENABLED:
                problems.append(
                    "REDIS_ENABLED 为 False（生产环境必需）："
                    "关闭时限流与 refresh token 吊销都不会生效，"
                    "而且不会有任何报错。请配置 Redis 后开启。"
                )

        if problems:
            detail = "\n".join(f"  - {p}" for p in problems)
            raise RuntimeError(f"配置校验失败，请修复后重试：\n{detail}")


# ---------------------------------------------------------------------------
# 单例访问
# ---------------------------------------------------------------------------
# @lru_cache 的作用：第一次调用 get_settings() 时读取并解析 .env，
# 之后所有调用都直接返回同一个对象。
#
# 为什么要单例？Settings() 每次实例化都会重新读文件、跑校验，有性能开销；
# 更重要的是，如果多处各自实例化，配置就不再是「唯一事实来源」了。
#
# 为什么用函数而不是模块级 `settings = Settings()`？
# 因为模块级实例化会在 **import 时就执行**，如果 .env 配置有误，
# 报错发生在 import 阶段 —— 那会让 pytest 收集用例时就直接崩溃，
# 错误信息也难定位。用函数延迟到真正需要时才创建，更可控。
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取全局唯一的配置实例（带缓存）。"""
    return Settings()


# 便捷别名：绝大多数场景直接用它
settings = get_settings()
