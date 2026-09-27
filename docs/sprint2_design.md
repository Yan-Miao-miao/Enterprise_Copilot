# Sprint 2 设计文档：知识库系统

> 这份文档是 Sprint 2 的**施工图**。设计已定，代码由本人实现（`# TODO(你):` 标记处）。
> 每完成一步，跑通验证再往下走。

---

## 1. 目标与验收标准

**目标**：完成「文档进得来、存得下、切得开、检得到」的完整链路。

**验收标准**（Sprint 2 结束时必须全部为真）：

| # | 验收项 | 验证方式 |
|---|---|---|
| 1 | 能上传 PDF / DOCX / TXT / MD，落盘并建记录 | `POST /documents` 返回 201 |
| 2 | 上传后能查到处理进度 | `GET /documents/{id}` 返回 status |
| 3 | 后台自动完成 解析 → 切分 → 向量化 → 入库 | 轮询直到 status=READY |
| 4 | 失败时能看出失败原因 | status=FAILED 且 error_message 非空 |
| 5 | 能删除文档，且向量库里的 chunk 同步清除 | 删除后检索不到残留 |
| 6 | 重复上传同一文件不会重复消耗 embedding 额度 | checksum 命中，复用已有结果 |

第 5、6 条最容易被忽略，但它们是**真实项目里最容易出事故的地方**（脏数据、白花钱）。

---

## 2. 核心设计决策

### 2.1 文档状态机（最重要，先定这个）

```
                    ┌──────────────────────────────────────┐
                    ▼                                      │
  PENDING ──> PARSING ──> EMBEDDING ──> READY              │ 重试
     │           │            │                            │
     └───────────┴────────────┴──> FAILED ─────────────────┘
                                     │
                                     └──> （终态，可手动重试回 PENDING）
```

| 状态 | 含义 | 谁能改 |
|---|---|---|
| `PENDING` | 已落盘、已建记录，等待后台处理 | 上传接口 |
| `PARSING` | 正在抽取文本 + 切分 chunk | 后台任务 |
| `EMBEDDING` | 正在调 embedding API + 写向量库 | 后台任务 |
| `READY` | 全部完成，可被检索 | 后台任务 |
| `FAILED` | 任一阶段出错，`error_message` 说明原因 | 后台任务 |

**为什么没有单独的 `CHUNKING` 状态？**
切分是纯内存操作，毫秒级完成。为它加一个状态，前端根本来不及看到，
却要多维护一对状态转换 —— 这是「为了完整而完整」。`PARSING` 涵盖「抽文本 + 切分」。

**为什么 `FAILED` 必须是独立终态而不是回到 `PENDING`？**
如果失败后自动回到 `PENDING`，一个损坏的 PDF 会被无限重试，把 embedding 额度烧光。
失败必须停下来、留下原因、等人决定。

**为什么需要「重试」这条边？**
用户修好文件、或你修好解析器的 bug 之后，要能把 `FAILED` 拉回 `PENDING` 重新跑。
没有这条边，失败的文档就是永久垃圾数据。

**实现建议**：用 `str` 存数据库，用 Python `enum.StrEnum`（3.11+，你是 3.13）在代码里约束。
不用数据库原生 enum —— SQLite 不支持，且 Sprint 5 换 MySQL 时迁移麻烦。

---

### 2.2 数据模型

```python
class Document(Base):
    __tablename__ = "documents"

    id:            int          # PK
    filename:      str          # 用户上传时的原始文件名（仅用于展示）
    stored_path:   str          # 服务端真实存储路径（相对 backend/）
    content_type:  str          # MIME，如 application/pdf
    size_bytes:    int
    checksum:      str          # SHA-256，唯一索引，用于去重
    status:        str          # 状态机
    error_message: str | None   # FAILED 时的原因
    chunk_count:   int = 0      # 切分出的 chunk 数
    uploaded_by:   int          # FK -> users.id
    created_at:    datetime
    updated_at:    datetime
```

**四个关键决策及理由：**

**① `filename` 和 `stored_path` 必须分开。**

绝不能拿用户提供的文件名当磁盘路径。两个攻击面：
- **路径穿越**：文件名传 `../../app/core/config.py` 就能覆盖你的源码
- **重名覆盖**：两个用户都传 `report.pdf`，后者覆盖前者

正确做法：存储名用 `uuid4().hex`，原始文件名只存数据库用于展示。

**② `checksum` 加唯一索引，用于去重。**

同一份文件重复上传时，直接复用已有的 chunk 和向量，**不重复调 embedding API**。
embedding 是按 token 收费的，这是真金白银。第 6 条验收标准就是它。

注意：去重是「同一份文件」而不是「同一份内容的不同用户」——
`uploaded_by` 不同时是否复用，取决于你的权限模型。**Sprint 2 先简单处理：
checksum 命中就复用，并把新记录也指向同一份 chunk。** 权限隔离留到 Sprint 6。

**③ `uploaded_by` 现在就加。**

Sprint 2 用不上（所有人能看所有文档），但 Sprint 6 要做「员工只能看自己部门的文档」时，
没有这个字段就要改表结构 + 回填历史数据。**外键现在加，成本为零。**

**④ `error_message` 不能省。**

`FAILED` 状态如果只有状态没有原因，用户看到的就是「失败了」三个字，
你自己排查也只能靠翻日志。把异常信息截断后存进去。

---

### 2.3 分层与接口边界（D2 明确要求）

你的 D2 决策写了：**「数据访问层（repositories）和任务层要做接口抽象，
这样 Sprint 5 迁移时只换实现，不动业务代码。」** Sprint 2 是第一次真正用到它。

要抽象**四个**东西，都放在 `backend/app/rag/` 下：

```
backend/app/rag/
├── __init__.py
├── interfaces.py        # 抽象基类（Protocol / ABC）
├── parsers.py           # DocumentParser 实现：PDF / DOCX / TXT / MD
├── chunker.py           # 切分逻辑
├── embedder.py          # EmbeddingProvider 实现：硅基流动
└── vector_store.py      # VectorStore 实现：Qdrant
```

**① `VectorStore` —— 为什么必须抽象**

Sprint 5 要把 Qdrant 从「本地嵌入式」换成「容器」。如果业务代码里直接
`from qdrant_client import QdrantClient`，换的时候要满项目改 import。

接口：

```python
class VectorStore(Protocol):
    async def ensure_collection(self, dimension: int) -> None: ...
    async def upsert(self, chunks: list[Chunk]) -> None: ...
    async def delete_by_document(self, document_id: int) -> None: ...
    async def search(self, vector: list[float], top_k: int) -> list[Chunk]: ...  # Sprint 3 用
```

**② `EmbeddingProvider` —— 这里藏着一个大坑**

```python
class EmbeddingProvider(Protocol):
    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...
```

⚠️ **换 embedding 模型 = 维度变了 = 整个向量库必须重建。**
bge-m3 是 1024 维，换成别的模型可能是 768 或 1536。新旧向量混在同一个 collection 里，
检索结果会完全错乱，而且**不会报错**，只会「效果变差」—— 这种 bug 极难排查。

所以：collection 名字里应该带上模型标识（如 `enterprise_knowledge_bge_m3`），
或者在 collection 里存 `model_name` 并校验。**建议前者，简单可靠。**

**③ `DocumentParser` —— 按文件类型分发**

```python
class DocumentParser(Protocol):
    def supports(self, content_type: str, filename: str) -> bool: ...
    def parse(self, path: Path) -> str: ...   # 返回纯文本
```

用注册表模式（list of parsers，按顺序找第一个 supports 的），加新格式只需加一个类。

**④ `DocumentRepository`** —— 跟 `UserRepository` 一样，纯数据存取，无需抽象基类。

---

### 2.4 文件存储策略

```
backend/data/uploads/
└── 2026/09/
    ├── 3f2a1b...c9.pdf
    └── 8d4e7f...12.docx
```

- **按 `年/月` 分目录**：避免单目录堆几万个文件（`ls` 卡死、文件系统性能下降）
- **文件名用 `uuid4().hex` + 原扩展名**：杜绝路径穿越和重名覆盖
- **扩展名要从白名单校验**，不能直接取用户传的后缀（`evil.exe` 也能叫 `.pdf`）
- 用 `settings.UPLOAD_DIR`，它已经是相对 `backend/` 的路径（`config.py` 里已处理好）

---

### 2.5 同步还是异步？→ 用 `BackgroundTasks`

**决策：Sprint 2 用 FastAPI 内置的 `BackgroundTasks`。**

理由：
- 解析 + embedding 是几十秒级操作，同步会卡住 HTTP 请求直到超时
- `BackgroundTasks` 是 FastAPI 内置，**零额外依赖**
- 完全符合 D2「本地版用进程内任务，Sprint 5 换 RabbitMQ + Celery」

**接口语义**：`POST /documents` **立即返回 201 + status=PENDING**，
前端靠轮询 `GET /documents/{id}` 看进度。

⚠️ **这里有个必踩的坑，我先说清楚：**

**`BackgroundTasks` 里绝对不要复用请求作用域的 `db` session。**

```python
# ❌ 错误：后台任务拿到的是请求的 session
@router.post("/documents")
async def upload(db: AsyncSession = Depends(get_db), background: BackgroundTasks = ...):
    background.add_task(process, db, doc.id)

# ✅ 正确：只传 document_id，任务自己开 session
async def process_document(document_id: int) -> None:
    async with AsyncSessionLocal() as db:      # 自己的 session
        ...
```

> **⚠️ 更正（原先这里写「必然炸」，实测发现不是）**
>
> 实测执行顺序（FastAPI 0.115.6）：
> ```
> 1. get_db 创建 session
> 2. 端点返回响应
> 3. get_db 的 finally 执行 —— session 已经 close()
> 4. 后台任务才开始
> ```
>
> 也就是说 session **确实在后台任务之前就被关了**。但复用它在简单场景下
> **能跑通** —— 因为 `Session.close()` 不是「销毁」，只是释放连接，
> 之后再用会重新取一条连接。`session.is_active` 也仍然是 `True`。
>
> **真正的失败模式比崩溃更隐蔽**，实测结果：
>
> | 场景 | 结果 |
> |---|---|
> | 简单 SELECT | 能跑通 |
> | 写入 + 显式 commit | 能跑通 |
> | **写入但忘记 commit** | **事务悬空 → 其他请求 `database is locked`** |
> | 连接回收 | SQLAlchemy 警告：连接未归还连接池，被 GC 强制丢弃 |
> | 任务中途抛异常 | `get_db` 的 rollback 兜底**已经过去**，没有任何回滚 |
>
> 也就是说：它不会立刻报错，而是**悄悄锁住数据库、泄漏连接**。
> 这比直接崩溃危险得多。
>
> **还有一条决定性理由**：Sprint 5 换成 Celery 后，任务在**独立进程**里跑，
> 根本不存在「请求 session」这个东西。现在就把 `process_document(document_id)`
> 写成自包含的形式，Sprint 5 只需换调用方 —— 这正是 D2「接口抽象」的收益。
> 若现在图省事传 `db` 进去，Sprint 5 必须重写。

**另一个取舍**：`BackgroundTasks` 在进程内，**进程重启则任务丢失**，
文档会永远卡在 `PARSING`。本地开发可接受，Sprint 5 换 Celery 后解决。
但要记在文档里，别当成 bug 排查半天。

---

### 2.6 切分策略

**先跑通，再优化。** 第一版用固定长度 + 重叠：

- `chunk_size = 500` 字符
- `overlap = 50` 字符
- 优先在**段落边界**（`\n\n`）断开，找不到再退到句号，最后才硬切

**为什么必须重叠**：一个句子被从中间切断，两半的语义都不完整。
重叠 50 字符保证跨边界的信息至少在一个 chunk 里是完整的。

**中文按字符数即可**（不要按空格分词，中文没空格）。bge-m3 的上下文窗口足够大，
500 字符远未触及上限。

参数放 `settings`，方便后续调优做 A/B 对比。

---

## 3. 分步实现指南

> 每步都给出：改哪个文件 → 骨架代码 → `TODO(你)` 的核心逻辑 → 验证方式。
> **一次只做一步，跑通验证再往下。**

### Step 2.1 — 依赖与配置

**新增依赖**（加到 `requirements.txt`）：

```
qdrant-client==1.19.1     # 向量库
pypdf==6.19.0             # PDF 解析
python-docx==1.2.0        # DOCX 解析
python-multipart==0.0.32  # 文件上传必需（见 Step 2.5）
```

> 版本号已用 `pip download` 确认可用（2026-09 时点的最新版）。
>
> ⚠️ `python-multipart` 最初漏了。FastAPI 不在核心依赖里带它，
> 缺了会在**注册路由时**（import 阶段）直接抛
> `RuntimeError: Form data requires "python-multipart" to be installed.`
> 不是运行时错误，很容易被误判成 import 顺序问题。

**`app/core/config.py` 需要补的配置**（`QDRANT_*` / `EMBEDDING_*` / `UPLOAD_DIR` 已存在）：

```python
CHUNK_SIZE: int = 500
CHUNK_OVERLAP: int = 50
ALLOWED_EXTENSIONS: list[str] = [".pdf", ".docx", ".txt", ".md"]
```

`ALLOWED_EXTENSIONS` 是 list，注意 `enable_decoding=False` 已开，
复用现成的 `_parse_cors_origins` 那套逗号分隔解析思路（可以抽个通用校验器）。

**验证**：`python -c "from app.core.config import settings; print(settings.CHUNK_SIZE)"`

---

### Step 2.2 — Document 模型

**新文件** `app/models/document.py`，并在 `app/models/__init__.py` 导出
（⚠️ 必须导出，否则 `create_all` 看不到它 —— 你在 `db.py` 里写过这个注释）。

```python
from enum import StrEnum

class DocumentStatus(StrEnum):
    PENDING = "pending"
    PARSING = "parsing"
    EMBEDDING = "embedding"
    READY = "ready"
    FAILED = "failed"

class Document(Base):
    __tablename__ = "documents"
    # TODO(你): 按 2.2 节的字段表定义所有列
    #   提示：checksum 用 unique=True, index=True
    #        uploaded_by 用 ForeignKey("users.id")
    #        status 用 String(20) + default=DocumentStatus.PENDING
```

同时在 `app/core/db.py` 的 `init_db()` 里补 `from app.models import document`。

**验证**：写 `tests/test_document_model.py`，测默认值、唯一约束、状态枚举。
启动应用确认 `documents` 表被创建。

---

### Step 2.3 — 文件存储工具

**新文件** `app/core/storage.py`：

```python
def generate_stored_path(original_filename: str) -> tuple[str, Path]:
    """返回 (相对路径, 绝对路径)。"""

def validate_upload(filename: str, size: int, content_type: str) -> None:
    """校验扩展名白名单 + 大小上限，不合法抛异常。"""

def compute_checksum(path: Path) -> str:
    """计算 SHA-256。"""
```

**`TODO(你)`**：
1. `generate_stored_path` —— 用 `uuid4().hex` + 白名单里的扩展名，按 `年/月` 建子目录
2. `validate_upload` —— 扩展名必须在白名单；大小不超过 `settings.MAX_UPLOAD_SIZE_MB`
3. `compute_checksum` —— **分块读取**（如每次 64KB），不要把整个文件读进内存

**新增异常**（`app/core/exceptions.py`）：

```python
class UnsupportedFileTypeError(AppError):   # → 415
class FileTooLargeError(AppError):          # → 413
class DocumentNotFoundError(AppError):      # → 404
```

别忘了在 `error_handlers.py` 的 `EXCEPTION_STATUS_MAP` 里登记，否则会回退成 400。

**验证**：写 `tests/test_storage.py`。
**必须测路径穿越**：传 `../../etc/passwd` 和 `..\\..\\windows\\system32\\cmd.exe`，
断言生成的路径仍在 `UPLOAD_DIR` 之内。

---

### Step 2.4 — DocumentRepository

**新文件** `app/repositories/document_repository.py`，照 `UserRepository` 的样子写：

```python
class DocumentRepository:
    async def create(self, **fields) -> Document
    async def get_by_id(self, document_id: int) -> Document | None
    async def get_by_checksum(self, checksum: str) -> Document | None   # 去重用
    async def list_all(self, limit: int, offset: int) -> list[Document]
    async def update_status(self, document_id: int, status: str,
                            *, error_message: str | None = None) -> None
    async def delete(self, document_id: int) -> None
```

**`TODO(你)`**：见下面「2.4 的关键决策」。

> ⚠️ **更正（原先这里写错了）**：本文档最初写「`update_status` 要同时更新 `updated_at`」，
> 这是错的。`updated_at` 列上已经声明了 `onupdate=`，SQLAlchemy 在**任何** UPDATE
> 语句里都会自动带上它 —— ORM 属性赋值和 Core `update()` 语句都验证过。
> 手动再设一次是多余的。正确做法是**写个测试验证它自动生效**，而不是手写。

---

### Step 2.5 — 上传接口（第一个可验证里程碑）

**新文件** `app/api/v1/documents.py` + `app/schemas/document.py`：

```python
@router.post("", response_model=DocumentRead, status_code=201, summary="上传文档")
async def upload_document(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DocumentRead:
    # TODO(你):
    #   1. validate_upload(file.filename, ...) 校验
    #   2. 落盘（注意：分块读写，别一次 read() 整个文件进内存）
    #   3. compute_checksum
    #   4. get_by_checksum 命中则复用，否则建新记录 status=PENDING
    #   5. background.add_task(process_document, doc.id)   ← 只传 id！
    #   6. 返回 DocumentRead
```

**⚠️ 关键点**：`add_task` **只传 `document_id`**，不传 `db`、不传 `file`。
后台任务自己开 session、自己从磁盘读文件。理由见 2.5 节的坑。

在 `router.py` 挂载：`api_router.include_router(documents.router)`

**验证**（这是 Sprint 2 的第一个里程碑）：
```powershell
curl -X POST http://127.0.0.1:8000/api/v1/documents -H "Authorization: Bearer <token>" -F "file=@test.txt"
# 期望：201，status=pending
```
再查 `GET /documents/{id}` 确认记录存在。

---

### Step 2.6 — 解析器

**新文件** `app/rag/parsers.py`：

```python
class TxtParser:      # .txt / .md —— 直接按 UTF-8 读
class PdfParser:      # .pdf —— pypdf
class DocxParser:     # .docx —— python-docx
```

**`TODO(你)`**：
- PDF 要**逐页**抽取并拼接（`PdfReader(path).pages`）
- 编码兜底：TXT 可能不是 UTF-8（GBK 很常见），`errors="replace"` 或尝试多种编码
- 抽不出文本时要**明确报错**（扫描版 PDF 是图片，没有文本层 —— 这种情况必须
  给出「可能是扫描件」的提示，而不是返回空字符串）

**验证**：写 `tests/test_parsers.py`，用 `tmp_path` 造临时文件。
测一个空的/损坏的文件，断言抛出可理解的异常而不是崩溃。

---

### Step 2.7 — Chunk 切分

**新文件** `app/rag/chunker.py`：

```python
@dataclass
class Chunk:
    document_id: int
    index: int          # 在文档内的序号，用于回溯
    text: str

def split_text(text: str, *, size: int, overlap: int) -> list[str]:
    ...
```

**`TODO(你)`**：按 2.6 节的策略实现。核心逻辑值得你自己写：
1. 先按 `\n\n` 分段
2. 段太长则按句号切
3. 仍然太长则硬切
4. 组装时保证相邻 chunk 有 `overlap` 个字符的重叠

**边界情况**（写测试时覆盖）：
- 空文本 → 返回空列表，不是 `[""]`
- 文本比 `size` 还短 → 返回单个 chunk
- `overlap >= size` → 必须报错，否则会死循环

**验证**：`tests/test_chunker.py`，断言切出的 chunk 拼回去能覆盖原文，
且每个 chunk 长度 ≤ size。

---

### Step 2.8 — Embedding Provider

**新文件** `app/rag/embedder.py`：

```python
class SiliconFlowEmbedder:
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        # TODO(你): 调 settings.EMBEDDING_BASE_URL
        #   注意 1: 必须分批，用 settings.EMBEDDING_BATCH_SIZE（32）
        #   注意 2: 校验返回维度 == settings.EMBEDDING_DIMENSION，不符就报错
        #   注意 3: 加超时（settings.LLM_TIMEOUT 思路）+ 失败重试
    async def embed_query(self, text: str) -> list[float]:
        ...
```

**为什么必须校验维度**：见 2.3 节 ②。返回 768 维却写进 1024 维的 collection，
Qdrant 会直接报错（这是好事）；但如果 collection 建成了 768 维，
错误就被掩盖了，表现为「检索效果莫名变差」。

**复用现有资产**：`scripts/check_models.py` 里已经验证过硅基流动的调用方式，
照着写即可。openai SDK 已在依赖里。

---

### Step 2.9 — VectorStore（Qdrant）

**新文件** `app/rag/vector_store.py`：

```python
class QdrantVectorStore:
    def __init__(self) -> None: ...
    async def ensure_collection(self, dimension: int) -> None: ...
    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None: ...
    async def delete_by_document(self, document_id: int) -> None: ...
    async def search(self, vector, top_k) -> list[Chunk]: ...   # Sprint 3
```

**collection 命名**：带上模型标识，如 `enterprise_knowledge_bge_m3`（见 2.3 节 ②）。

**payload 结构**（存进 Qdrant 的元数据，Sprint 3 要用）：

```python
{
    "document_id": int,
    "chunk_index": int,
    "text": str,            # 原文，检索到直接返回，不用回查数据库
    "filename": str,
    "uploaded_by": int,
}
```

**`TODO(你)`**：
- `ensure_collection` 要**幂等**（已存在就跳过），用 `Cosine` 距离
- `upsert` 使用确定性的 point id，这样重复处理同一文档是**覆盖**而不是产生重复点
- `delete_by_document` 用 payload filter（`document_id == x`）

> ⚠️ **更正（本文档原先建议 `f"{document_id}_{chunk_index}"`，实测不可用）**
>
> Qdrant **本地嵌入式模式对 point id 有硬性要求：必须是合法 UUID 或整数**。
> 实测结果：
>
> | id 形式 | 结果 |
> |---|---|
> | `"1_0"`（下划线拼接） | ❌ `ValueError: Point id 1_0 is not a valid UUID` |
> | `"1"`（纯数字字符串） | ❌ 同上 —— 字符串必须是 UUID，纯数字串也不行 |
> | `1`（整数） | ✅ |
> | uuid4 / uuid5 字符串 | ✅ |
>
> 所以确定性 id 只能用两种方案：
>
> **方案 A（推荐）：uuid5**
> ```python
> from uuid import NAMESPACE_URL, uuid5
> point_id = str(uuid5(NAMESPACE_URL, f"doc:{document_id}:chunk:{chunk_index}"))
> ```
> 确定性（同输入永远同 id，所以是覆盖）、天然合法 UUID、**不会碰撞**。
>
> **方案 B：派生整数**
> ```python
> point_id = document_id * 1_000_000 + chunk_index
> ```
> 更简单，但要求 `chunk_index < 1_000_000` —— 单个文档的 chunk 数必须小于这个数，
> 否则会和下一个文档的 id 撞车并**静默覆盖别人的向量**。
> 50MB 文档 / 500 字符 ≈ 10 万 chunk，目前安全，但这是隐含假设。
>
> 结论用 A：少一个隐含约束。

⚠️ **Qdrant 本地模式还有两个坑（均实测确认）**：

1. **同一路径同时只能被一个 client 访问**：
   ```
   RuntimeError: Storage folder ... is already accessed by another instance
   of Qdrant client. If you require concurrent access, use Qdrant server instead.
   ```
   应用里用全局单例；**测试必须用 `:memory:`**（实测可用），否则测试之间会互相撞锁。

2. **`create_collection` 不幂等**：
   ```
   第二次调用 -> ValueError: Collection t already exists
   ```
   必须先 `collection_exists()` 判断。

**补充实测（对实现有用）**：
- `AsyncQdrantClient` **支持**本地模式（`path=`）与 `:memory:`，全流程（建表/写入/检索/过滤删除）均通过 —— 所以接口可以放心用 `async def`
- 整数 id 覆盖语义确认：同 id 二次 upsert 后 `count` 仍为 1，payload 被更新
- **维度不对时 Qdrant 自己会报错**：`Vector dimension error: expected dim: 8, got 12`
  （好消息，但 embedder 层的校验仍要保留 —— 那里报错更早、信息更清楚）

---

### Step 2.10 — 把链路串起来

**新文件** `app/rag/pipeline.py`：

```python
async def process_document(document_id: int) -> None:
    """后台任务入口。⚠️ 自己开 session，不复用请求的 db。"""
    async with AsyncSessionLocal() as db:
        repo = DocumentRepository(db)
        doc = await repo.get_by_id(document_id)
        if doc is None:
            return

        try:
            # TODO(你): 1. update_status(PARSING)
            #           2. 解析 → 切分
            #           3. update_status(EMBEDDING)
            #           4. embed_documents（分批）
            #           5. ensure_collection + upsert
            #           6. 更新 chunk_count + status=READY
            pass
        except Exception as exc:
            # 关键：失败必须落库，否则前端永远看到 PARSING
            await repo.update_status(
                document_id, DocumentStatus.FAILED,
                error_message=f"{type(exc).__name__}: {exc}"[:500],
            )
            logger.exception("文档处理失败", document_id=document_id)
            raise   # 让日志里有完整 traceback
```

**`TODO(你)`**：上面 6 个步骤。注意 `except` 里**既落库又 re-raise** ——
落库是为了让用户看到，re-raise 是为了让日志留下 traceback，两者都要。

---

### Step 2.11 — 查询与删除接口

```python
GET    /api/v1/documents           # 列表（分页）
GET    /api/v1/documents/{id}      # 单个，含 status 和 error_message
DELETE /api/v1/documents/{id}      # 删除：先删向量，再删文件，最后删记录
POST   /api/v1/documents/{id}/retry  # FAILED → PENDING，重新入队
```

**`TODO(你)`**：`DELETE` 的顺序很重要 ——
**先删向量库，再删文件，最后删数据库记录**。
反过来的话，中间任何一步失败都会留下「孤儿向量」（数据库里没记录，但向量库里有），
这些向量会污染后续检索，且很难清理。

---

## 4. 验证清单（Sprint 2 收尾时逐条确认）

- [ ] 上传 4 种格式各一个，全部走到 READY
- [ ] 上传一个损坏的 PDF，status=FAILED 且 error_message 有可读原因
- [ ] 上传同一个文件两次，第二次不重新调 embedding（看日志）
- [ ] 删除文档后，Qdrant 里该 `document_id` 的点数为 0
- [ ] 文件名传 `../../evil.txt`，不产生 `UPLOAD_DIR` 之外的文件
- [ ] 超过 `MAX_UPLOAD_SIZE_MB` 的文件被拒（413）
- [ ] 全量 pytest 通过
- [ ] 更新 `PROJECT_NOTES.md` 进度表

---

## 5. 常见陷阱速查

| 陷阱 | 后果 | 规避 |
|---|---|---|
| 后台任务复用请求的 `db` | 文档永远停在 PENDING | 任务里 `async with AsyncSessionLocal()` |
| 用用户文件名当存储路径 | 路径穿越 / 覆盖源码 | `uuid4().hex` + 白名单扩展名 |
| 失败不落库 | 前端永远看到 PARSING | `except` 里必须 `update_status(FAILED)` |
| 不校验 embedding 维度 | 检索效果莫名变差，不报错 | 断言 `len(vec) == EMBEDDING_DIMENSION` |
| 先删记录再删向量 | 孤儿向量污染检索 | 删除顺序：向量 → 文件 → 记录 |
| 一次 `read()` 整个大文件 | 内存爆掉 | 分块读写（64KB） |
| 把整个文件一次性喂给 embedding | 超 token 上限 | 必须先切分再分批 embed |
| 忘了在 `models/__init__.py` 导出 | `create_all` 静默不建表 | 参考 `db.py` 里那段注释 |
| **SQLite 外键默认关闭** | 脏数据悄悄积累，换 MySQL 才爆 | `enable_sqlite_foreign_keys()`，**测试引擎也要调** |
| **`create_all` 不改已有表** | 改了模型，库里还是旧结构 | 开发期删库重建；正式迁移靠 Sprint 5 的 Alembic |

### 已解决：Step 2.2 实际踩到并修复的两个坑

**① SQLite 外键约束默认是关闭的。**

`PRAGMA foreign_keys=OFF` 时，模型里的 `ForeignKey` 只是一句文档说明 ——
插入 `uploaded_by=999999`（根本不存在的用户）**不会报错**。

这个坑最阴的地方在于：**MySQL 默认强制外键**。如果只在应用引擎开启、
测试引擎没开，就会出现「测试全绿，Sprint 5 换 MySQL 后突然大面积报错」，
而且那时面对的是积累了几个月脏数据，清理成本极高。

修复：`core/db.py` 新增 `enable_sqlite_foreign_keys(engine)`，
用 `event.listens_for(engine.sync_engine, "connect")` 在每个连接上执行 PRAGMA。
**应用引擎和测试引擎都必须调用。**

这也解释了为什么 `test_user_model.py` 里那份重复的引擎 fixture 被改成
复用 `conftest` 的共享 fixture —— **两份重复的配置代码，就是漏配的根源**。

**② `create_all` 不会修改已存在的表。**

模型里把 `updated_at` 拼成 `uodated_at`、之后修正，测试全绿 ——
但**运行中的数据库列名仍然是错的**。因为 `create_all` 只创建不存在的表，
看到 `documents` 已存在就跳过了。

这正是 `db.py` 里早就写下的提醒：「一旦线上有数据就不能再靠它改 schema」。
本次因为 `documents` 表为空，用 `ALTER TABLE ... RENAME COLUMN` 就地修正；
将来有数据后必须走 Alembic（Sprint 5）。

**这两个坑都由测试锁定**，经变异测试验证：
把 `updated_at` 拼错 → 3 例失败；`__repr__` 改回硬编码 → 2 例失败；
去掉测试引擎的外键开启 → 2 例失败。

---

## 6. 与后续 Sprint 的衔接

| Sprint | 依赖 Sprint 2 的什么 |
|---|---|
| Sprint 3 | `VectorStore.search()`、chunk 的 payload（text/filename/document_id） |
| Sprint 4 | 同一个 `VectorStore` 作为 Knowledge Tool 的后端 |
| Sprint 5 | 把 `BackgroundTasks` 换成 Celery —— **因为有了 `pipeline.process_document` 这个入口，只需换调用方，业务逻辑不动** |
| Sprint 5 | Qdrant 本地 → 容器：只需换 `QdrantVectorStore.__init__` |
| Sprint 6 | `uploaded_by` 字段做权限隔离；`checksum` 做去重统计 |

**这就是 D2「接口抽象」的回报**：Sprint 5 的两次基础设施迁移，
都不需要改 `pipeline.py` 里的业务逻辑。
