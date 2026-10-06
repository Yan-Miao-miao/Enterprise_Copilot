# Enterprise Copilot — 项目协作备忘录

> 这份文档记录**学习目标、技术决策、协作约定和进度**，是我们双方的事实来源（source of truth）。
> 每次做出新决策或完成一个 Sprint，都要更新这里。

---

## 1. 项目目标

**学 AI 应用开发**，通过从零实现一个企业级 AI 助手项目（Enterprise Copilot）来掌握：

- LLM 应用工程（RAG、Agent、Tool Calling）
- 现代 Python 后端架构（FastAPI、SQLAlchemy、异步）
- 生产级工程化（异步任务、缓存、容器化、可观测性）

副产品是一份可用于简历的完整项目。

## 2. 原始需求文档

| 文档 | 位置 |
|---|---|
| 产品需求 PRD v1.0 | `docs/Enterprise_Copilot_PRD_v1.0.docx` / `docs/extracted/Enterprise_Copilot_PRD.md` |
| 技术架构设计 v1.0 | `docs/Enterprise_Copilot_技术架构设计_v1.0.docx` / `docs/extracted/...md` |
| 开发路线计划 v1.0 | `docs/Enterprise_Copilot_开发路线计划_v1.0.docx` / `docs/extracted/...md` |

## 2.5 架构图

| 图 | 位置 | 说明 |
|---|---|---|
| 后端类图（Sprint 1） | `docs/diagrams/class-diagram.svg` | 逐类核对 `backend/app` 源码生成，含继承 / 组合 / 依赖关系与分层边界 |
| Sprint 2 设计文档 | `docs/sprint2_design.md` | 知识库系统施工图：状态机、数据模型、接口边界、11 步实现指南 |
| 检索评测 | `evaluation/README.md` | 语料、带标注的问题集、基线指标、已知问题 |
| 前端 | `frontend/` | Vue 3 + Vite。登录/注册、文档管理、智能问答（流式） |

**为什么用 SVG 而不是 PNG**：SVG 是纯文本，`git diff` 可读、code review 能看出改了什么；
Markdown 里可以直接内嵌引用，浏览器打开无损缩放。因此它**像源码一样纳入版本管理**
（`.gitignore` 中刻意不忽略 `docs/diagrams/*.svg`）。

**维护约定**：每完成一个 Sprint、新增类或改动类之间的关系后，同步更新此图。
图中虚线灰框表示「目录已建但尚未实现」，Sprint 2 起应逐步把其中的内容画成实框。

## 3. 已确认的关键决策

| # | 决策项 | 选择 | 理由 |
|---|---|---|---|
| D1 | 协作方式 | **AI 写代码 + 讲清逻辑**，本人负责理解、验证、提要求 | **2026-10 调整**（原为「AI 给骨架、本人写核心逻辑」）。原因：本人反馈写代码的时间大量花在打字而非理解逻辑上。改后 AI 负责实现与测试，本人在每步结束时审查代码、实际运行验证、决定方向 |
| D2 | 架构起步策略 | **先本地跑通端到端，Sprint 5 再补基础设施** | 早期用 SQLite + 进程内任务 + 本地向量库，避免被环境问题卡住 |
| D3 | LLM 提供商 | **DeepSeek**（OpenAI 兼容接口） | 国内直连稳定、价格极低、适合大量调试 |
| D4 | LLM 抽象方式 | 通过 OpenAI 兼容 SDK 调用，`base_url` + `model` 走配置，便于换供应商 | 避免厂商锁定 |
| D5 | 文档语言 | 中文；技术文档/代码注释用 Markdown | 与既有文档一致 |

### D2 的落地细节：技术选型的「本地版 → 生产版」映射

| 能力 | Sprint 0-4（本地版） | Sprint 5+（生产版） |
|---|---|---|
| 关系型数据库 | SQLite + aiosqlite | MySQL |
| 异步任务 | FastAPI `BackgroundTasks` | RabbitMQ + Celery |
| 向量存储 | Qdrant 本地嵌入式模式（或内存） | Qdrant 容器 |
| 缓存/会话 | 进程内 dict | Redis |
| 部署 | 本地 `uvicorn` 直接跑 | Docker Compose |

> 关键设计原则：**数据访问层（repositories）和任务层要做接口抽象**，
> 这样 Sprint 5 迁移时只换实现，不动业务代码。这本身就是一堂重要的架构课。

## 4. 协作约定

1. **节奏**：一次只推进一个可验证的小步骤，跑通再往下。
2. **代码交付**：AI 给骨架 + 逐行讲解；标 `# TODO(你):` 的部分由本人实现，AI 不代劳。
3. **验证**：每个步骤都要有可运行的验证方式（命令 + 预期输出），不接受「应该能跑」。
4. **提问**：任何时候可以打断问「为什么这么设计」，AI 必须解释设计取舍而非只给答案。
5. **进度**：每个 Sprint 结束时更新本文档第 6 节的进度表。

## 5. 环境现状

| 工具 | 版本/状态 |
|---|---|
| Python | 3.13.14（Microsoft Store 版） |
| Git | 2.53.0.windows.2 |
| Node | v24.15.0 |
| Docker CLI | v29.5.3 |
| Docker Compose | v5.1.4 |
| uv | 未安装 |
| MySQL 客户端 | 未安装 |

## 6. 进度追踪

| Sprint | 目标 | 状态 |
|---|---|---|
| Sprint 0 | 项目初始化：工程骨架、配置管理、日志、数据库连接、Docker 环境 | ✅ **已完成**（Docker 待 Sprint 5 前处理） |
| Sprint 1 | 用户系统：注册登录、JWT、角色权限、MySQL 模型 | ✅ **已完成**（含 refresh 换发接口） |
| Sprint 2 | 知识库系统：上传、解析、Chunk、Embedding、向量存储 | ✅ **已完成**（含查询/删除/重试接口） |
| Sprint 3 | RAG 问答：对话接口、Hybrid Search、Reranker、引用来源、历史 | ✅ **已完成**（含流式、Query Rewrite、检索评测） |
| Sprint 4 | Agent 能力：LangGraph、Tool Calling、多轮上下文 | ⬜ 未开始 |
| Sprint 5 | 企业工程化：Redis、RabbitMQ、Celery、限流、重试 | ⬜ 未开始 |
| Sprint 6 | 产品化：RBAC、管理后台、Docker 部署、测试、监控、RAG 评估 | ⬜ 未开始 |

---

## 附：Sprint 0 任务清单

- [x] 创建项目仓库结构（backend/ frontend/ docs/ 等）
- [x] Python 虚拟环境与依赖管理
- [x] FastAPI 应用初始化（分层目录 + 健康检查接口）
- [x] 配置管理（pydantic-settings + .env）
- [x] 数据库连接（SQLAlchemy 异步 + SQLite）
- [x] 结构化日志（structlog + request_id 链路追踪）
- [ ] Docker 环境验证（Docker Desktop 守护进程起不来，推迟到 Sprint 5 前处理）
- [x] 打通 DeepSeek / 硅基流动 API 连通性验证脚本

---

## 附：Sprint 0 完成时的验证结果

验证时间：Sprint 0 结束时。以下均为**真实执行结果**，非推断。

### 单元测试

```
19 passed in 0.19s
```
覆盖：配置读取与类型转换（14 例）、健康检查接口（5 例）。

运行方式：
```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest
```

### 模型服务连通性（scripts/check_models.py）

| 服务 | 结果 |
|---|---|
| DeepSeek `deepseek-chat` | ✅ 正常回复，45 tokens |
| 硅基流动 `BAAI/bge-m3` | ✅ 1024 维，与 `EMBEDDING_DIMENSION` 配置一致 |
| 语义相似度校验 | ✅ 相关句 0.7171 > 无关句 0.5607 |
| 硅基流动 `BAAI/bge-reranker-v2-m3` | ✅ 最相关文档排首位（0.5715 vs 0.0024 / 0.0007）|

运行方式：
```powershell
cd backend
..\.venv\Scripts\python.exe ..\scripts\check_models.py
```

### 接口验证

| 接口 | 结果 |
|---|---|
| `GET /api/v1/health` | `200 {"status":"ok","app_name":"Enterprise Copilot","env":"local","version":"0.1.0"}` |
| `GET /api/v1/ready` | `{"status":"ok","checks":{"database":"ok"}}`（真实执行了 `SELECT 1`） |
| `X-Request-ID` 透传 | 上游传入的 id 被原样复用，实现全链路追踪 |
| `GET /openapi.json` | 正常生成，含全部接口定义 |

启动开发服务器：
```powershell
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
# 交互式文档：http://127.0.0.1:8000/docs
```

---

## 附：环境踩坑记录

这些问题在 Sprint 0 期间实际遇到并已解决，记录备用。

| # | 问题 | 根因 | 解法 |
|---|---|---|---|
| 1 | `python -m venv` 创建后 venv 内无 pip | DSH 沙箱（workspace-write）不允许子进程在临时目录创建/写入文件，`ensurepip` 引导失败 | 需要一次 `danger-full-access` 权限来创建虚拟环境 |
| 2 | `CORS_ORIGINS` 导致应用启动崩溃 | pydantic-settings 对 `list` 字段默认在**读取源头**执行 `json.loads()`，早于 `field_validator` | 设置 `enable_decoding=False`，让原始字符串交给校验器解析 |
| 3 | pytest 输出无意义的缓存权限 warning | pytest 缓存写入使用临时文件，被沙箱拒绝 | `pytest.ini` 加 `-p no:cacheprovider` |
| 4 | Docker Desktop 启动后守护进程未就绪 | `com.docker.service` 处于 Stopped，且沙箱拒绝 `wsl.exe` 调用（`E_ACCESSDENIED`） | 推迟到 Sprint 5 前专门处理；Sprint 0-4 无需 Docker |
| 5 | Windows 控制台输出 emoji 报 `UnicodeEncodeError` | 控制台默认 GBK 编码 | 设 `PYTHONUTF8=1` 与 `PYTHONIOENCODING=utf-8` |
| 6 | `pwd_context.hash()` 直接崩溃 | `passlib 1.7.4` 与 `bcrypt 5.0.0` 不兼容：passlib 读 `bcrypt.__about__.__version__`（4.1 已移除），且其初始化自检用 >72 字节密码（bcrypt 4.1+ 改为抛异常） | 弃用 passlib，改为直接调用 `bcrypt` 库的 `hashpw`/`gensalt`/`checkpw`。passlib 自 2020 年停止维护，不宜依赖 |
| 7 | `decode_token(None)` 抛 `AttributeError` 而非返回 `None` | python-jose 内部执行 `token.rsplit()`，非字符串输入抛的不是 `JWTError`，`except JWTError` 捕获不到，会导致接口 500 | 在 `decode_token` 开头加 `isinstance(token, str)` 前置检查 |

### 工具使用事故（教训）

| 事故 | 原因 | 正确做法 |
|---|---|---|
| 用 `git checkout <file>` 想撤销自己的一行临时改动，结果把该文件**全部未提交修改**回滚到上次提交，用户刚写的 JWT 实现被清空 | 误以为 `git checkout <file>` 是「撤销局部修改」，实际是「整体恢复到 HEAD」 | 只改自己写的那几行，用编辑工具改回去；或先用 `git stash` 保存；或在编辑前就复制备份。**永远不要在含有他人未提交工作的文件上执行 `git checkout`/`git restore`** |

---

## 附：Sprint 1 进度

| 子步骤 | 内容 | 状态 |
|---|---|---|
| 1.1 | User 模型与表结构 | ✅ 完成 |
| 1.2 | 密码哈希（bcrypt） | ✅ 完成 |
| 1.3 | JWT 令牌签发与校验 | ✅ 完成 |
| 1.4 | 用户注册接口 | ✅ 完成 |
| 1.5 | 用户登录接口 | ✅ 完成 |
| 1.6 | 获取当前用户的依赖注入 | ✅ 完成 |
| 1.7 | 角色权限控制 | ✅ 完成 |
| 1.8 | refresh token 换发接口（`POST /auth/refresh`） | ✅ 完成 |

**Sprint 1 全部完成。**

### 测试进度

当前 **183 passed**，分布：

| 文件 | 用例数 | 覆盖内容 |
|---|---|---|
| `tests/test_config.py` | 14 | 配置读取、类型转换、派生属性 |
| `tests/test_health.py` | 5 | 健康检查接口、request_id |
| `tests/test_user_model.py` | 8 | 模型约束、默认值、时间戳、唯一性 |
| `tests/test_security.py` | 26 | 密码哈希、盐、边界值、性能特征 |
| `tests/test_jwt.py` | 37 | 签发、解码、篡改、伪造、类型混用、畸形输入 |
| `tests/test_auth_register.py` | 22 | 注册接口：成功、冲突、格式、边界、字符集 |
| `tests/test_auth_login.py` | 15 | 登录接口：token 隔离、枚举防护、停用账号、边界 |
| `tests/test_auth_deps.py` | 22 | 认证依赖：凭证校验、响应一致性、权限撤销 |
| `tests/test_auth_rbac.py` | 16 | 角色权限矩阵、401/403 区分、角色变更即时生效 |
| `tests/test_auth_refresh.py` | 18 | refresh 换发：正向可用性、类型隔离、权限即时撤销、不 rotation |

### 已实现的接口

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/api/v1/health` | 公开 |
| GET | `/api/v1/ready` | 公开 |
| POST | `/api/v1/auth/register` | 公开 |
| POST | `/api/v1/auth/login` | 公开 |
| GET | `/api/v1/auth/me` | 任意已登录用户 |
| POST | `/api/v1/auth/refresh` | 公开（凭 refresh token） |
| GET | `/api/v1/admin/users` | admin / superadmin |

### 角色模型

| 角色 | 说明 | 当前权限 |
|---|---|---|
| `employee` | 普通员工（注册时默认） | 查询自己的信息 |
| `admin` | 管理员 | 查看全部用户 |
| `superadmin` | 系统管理员 | 同 admin |

**设计选择：权限显式列出而非层级继承**
接口上写 `require_role("admin", "superadmin")` 而不是定义 `superadmin > admin > employee` 的等级关系。
理由：权限关系显式可见，避免「为什么这个接口 superadmin 能进」的隐性规则困惑。项目规模小时显式优于隐式。

### 权限设计的两个关键点

**① 401 与 403 必须严格区分**

| 状态码 | 含义 | 触发条件 | 客户端应如何反应 |
|---|---|---|---|
| 401 | 未认证 | 无 token / token 无效 / 用户已停用 | 跳转登录页 |
| 403 | 已认证但无权限 | 角色不匹配 | 提示权限不足，**不要跳登录页** |

若把「未登录访问管理员接口」返回 403，前端会陷入「明明登录了却一直说权限不足」的死循环。
实现上天然正确：`require_role` 内部先依赖 `get_current_user`，后者先抛 401。

**② 角色不编码进 token，每次请求查库**

`get_current_user` 每次请求都从数据库读取 `role` 和 `is_active`，而不是把它们放进 JWT payload。
代价是每请求一次数据库查询，换来的是**权限变更立即生效**：
- 管理员降级为员工 → 旧 token 立即失去管理员权限
- 用户被停用/删除 → 旧 token 立即失效

若把角色编码进 token，降级后旧 token 仍带着 admin 角色直到过期，这是常见的权限设计错误。
测试 `test_role_change_takes_effect_immediately` 锁定了这一行为。

### 认证失败的统一响应原则（重要）

**项目中出现过三次同类问题**，都是「错误消息差异泄露系统状态」：

| 位置 | 曾经的泄露 | 攻击者能推断 |
|---|---|---|
| 登录接口 | 「用户不存在」vs「密码错误」 | 哪些用户名有效 → 可针对性爆破 |
| `get_current_user` | 「用户不存在」vs「用户已停用」vs「token 无效」 | token 对应用户的存在与状态 |

**统一原则**：
1. **认证相关的失败响应必须逐字节一致**——状态码、响应体、响应头全部相同
2. 真实失败原因**只写服务端日志**（`_unauthorized(reason=...)`），不进响应
3. 判断标准：「这个错误消息如果被攻击者看到，他能推断出什么？」只要涉及系统状态就必须统一

**测试保障**：`test_all_auth_failures_return_identical_response` 会对比 4 种失败场景的响应，
一旦有人给某个分支加了区分性消息，测试立刻失败。

### 认证依赖的设计要点

| 要点 | 说明 |
|---|---|
| `HTTPBearer(auto_error=False)` | 默认的 `auto_error=True` 会返回 403 且格式不统一；关掉后由我们返回规范的 401 |
| 401 带 `WWW-Authenticate: Bearer` | HTTP 规范要求，客户端据此决定是否刷新 token |
| `decode_token(token, "access")` 必须传类型 | 否则 refresh token 能直接访问业务接口 |
| 每次请求都查库校验 `is_active` | JWT 无状态，签出去就管不着。查库牺牲性能换来「权限可立即撤销」——停用/删除用户后旧 token 立刻失效 |
| 401 用 `HTTPException` 而非 `AppError` | `HTTPException` 表达传输层问题（协议层认证失败），`AppError` 表达业务规则被违反 |

### 登录接口的安全约定

| 约定 | 原因 |
|---|---|
| 「用户不存在」「密码错误」「账号停用」返回**逐字节相同**的 401 响应 | 防止用户名枚举攻击：响应有差异时，攻击者可先收集有效用户名再爆破密码 |
| `is_active` 检查放在密码校验**之后** | 只有知道正确密码的人才能得知「账号已停用」 |
| `create_access_token(user.id)`，绝不传请求对象 | 曾经传了整个 `UserLogin` 对象，`str()` 把明文密码写进了 JWT payload（payload 仅 Base64 编码，任何人可解） |
| 登录密码**不做字符集校验** | 校验应在注册时严格、登录时宽松；登录加校验会导致将来放宽注册规则后老用户无法登录 |

### refresh token 的取舍（Sprint 1.8）

**决策 1：刷新时**必须**查库校验 `is_active`。**

JWT 是无状态的，签出去就管不着。若刷新时不查库，被停用或删除的用户只要拿着
有效期 7 天的 refresh token，就能无限换发新的 access token —— 停用操作等于没做，
`deps.py` 里精心设计的「权限可立即撤销」整个失效。

代价：每次刷新多一次数据库查询。这是有意的交换。
测试 `test_inactive_user_refresh_token_is_rejected` 锁定了这一行为。

**决策 2：刻意不做 refresh token rotation。**

「每次刷新都签发新 refresh token」听起来更安全，但在**没有服务端状态**的前提下
它并不更安全：旧的 refresh token 无法作废，攻击者偷到旧 token 照样能用到 7 天后过期。

真正的 rotation 需要记录已用过的 token，检测到重放时吊销整个家族 —— 那需要 Redis，
是 Sprint 5 的事。所以当前版本：**同一 refresh token 在有效期内可重复使用**。

这是 D2「先本地跑通，Sprint 5 再补基础设施」的又一次应用。
测试 `test_same_refresh_token_can_be_reused` 锁定该行为，
Sprint 5 引入黑名单后应**故意改掉**它（而不是意外失败）。

**决策 3：不做 `/logout` 接口。**

同理，无状态 JWT 无法主动失效。硬做一个只返回 200 却什么都不做的 `/logout`
是**假装实现了功能**，比缺口明确更危险。正确做法：前端丢弃 token，
Sprint 5 用 Redis 黑名单实现真正的吊销。

**设计要点：`load_user_from_token` 抽成共用函数**

`get_current_user`（校验 access）与 `/auth/refresh`（校验 refresh）需要**完全相同**的
「解析 token → 取 sub → 查库 → 校验 is_active」逻辑，只是 token 类型不同。
若复制粘贴，就会出现两处逻辑漂移 —— 项目里已经因为「错误消息差异泄露」踩过三次同类坑。

因此抽成 `deps.load_user_from_token(token, db, expected_type=...)`，两条路径共用。
`decode_token(token, expected_type)` 的第二个参数就是为类型隔离设计的。

### 已知未处理的取舍

**登录的时间侧信道**：`verify_password` 耗时约 186ms，而「用户不存在」会立即返回，
攻击者可通过响应时间区分两者。本版本未处理，原因：
- 若「用户不存在」也做假 bcrypt 校验来对齐耗时，每次失败登录都消耗 186ms CPU，
  可被利用进行拒绝服务攻击
- Sprint 5 的限流（同一 IP 每分钟限 5 次）能更经济地缓解该问题

**决策**：先依赖限流，不在认证层做耗时对齐。

### 已实现的分层约定

```
api/           HTTP 细节（状态码、请求解析），不含业务逻辑
schemas/       请求/响应模型 + 格式校验（pydantic）
services/      业务规则（唯一性检查、密码哈希），不依赖 Web 框架
repositories/  数据存取（SQLAlchemy 查询），不关心业务语义
core/          配置、日志、数据库、安全、异常定义
```

关键设计：
- **依赖注入只在 api 层用 FastAPI 的 `Depends`**，service/repository 用普通构造函数注入，与框架解耦
- **业务异常定义在 `core/exceptions.py`**，避免 repositories 与 services 互相导入造成循环依赖
- **全局异常处理器**把 `AppError` 子类统一转成 HTTP 状态码，接口层无需写 try/except
- **密码字符集限制为可打印 ASCII**（0x21-0x7E），从根上规避 bcrypt 的 72 字节上限问题

### 密码字符集决策记录

**决策**：密码只允许可打印 ASCII 字符（英文字母、数字、符号），拒绝中文、日文、emoji、空格。

**理由**：
1. bcrypt 只处理前 72 **字节**。非 ASCII 字符占多字节（中文 3、emoji 4），
   64 字符的中文密码 = 192 字节，会触发 `PasswordHashError` 变成 500 错误。
   实测触发 500 的最少字符数：emoji 19 个、中文 25 个、带重音拉丁字母 37 个。
2. 全角字母（`ＭｙＰａｓｓ`）与半角视觉相同但编码不同，会造成「看着对但输不对」。
3. 空格与控制字符不可见，用户难以复现自己设置的密码。

**代价**：不支持 emoji 等「强密码」写法。若将来要支持，应改为「先 SHA-256 预哈希再 bcrypt」
的方案（消除 72 字节限制），而不是放宽字符集。

### 安全事件记录

项目初期曾误将真实 API 密钥写入 `backend/.env.example`（该文件会提交到 Git）。
经查证：**两个密钥均未进入 Git 历史**（遍历全部 git 对象搜索确认无匹配），
`backend/.env` 已被 `.gitignore` 正确排除。事后已轮换 DeepSeek 密钥并规范文件用途。

---

## 附：Sprint 2 进度

| 子步骤 | 内容 | 状态 |
|---|---|---|
| 2.1 | 依赖与配置（qdrant-client / pypdf / python-docx / python-multipart、切分参数、扩展名白名单） | ✅ 完成 |
| 2.2 | Document 模型与状态枚举 | ✅ 完成 |
| 2.3 | 文件存储工具（校验、路径生成、校验和、越界防护） | ✅ 完成 |
| 2.4 | DocumentRepository | ✅ 完成 |
| 2.5 | 上传接口（落盘 + 去重 + 入队） | ✅ 完成 |
| 2.6 | 解析器（PDF / DOCX / TXT / MD + 文本清洗） | ✅ 完成 |
| 2.7 | Chunk 切分（滑动窗口 + 重叠） | ✅ 完成 |
| 2.8 | Embedding Provider（硅基流动，分批 + 维度校验） | ✅ 完成 |
| 2.9 | 向量库（Qdrant，本地嵌入式） | ✅ 完成 |
| 2.10 | 处理流水线（解析→切分→向量化→入库→状态流转） | ✅ 完成 |
| 2.11 | 查询 / 列表 / 删除 / 重试接口 | ✅ 完成 |

**Sprint 2 全部完成。**

### 已实现的接口（Sprint 2 新增）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/documents` | 上传。新建返回 201，去重命中返回 200 |
| GET | `/api/v1/documents` | 列表，`limit`(1-100) / `offset` 分页 |
| GET | `/api/v1/documents/{id}` | 单个查询（前端靠它轮询进度） |
| DELETE | `/api/v1/documents/{id}` | 删除，返回 204 |
| POST | `/api/v1/documents/{id}/retry` | 重试失败的文档（仅 failed 可重试） |

### Sprint 2 的关键决策

**① 文档状态机**：`pending → parsing → embedding → ready`，`failed` 是独立终态。
不用自动重试 —— 否则一个损坏的 PDF 会被无限重试烧光 embedding 额度。

**② 删除顺序必须是「向量 → 文件 → 记录」**（实测依据）
先删记录、向量删除又失败时，向量库里会残留该文档的 chunk，检索**仍会命中它**，
而按 `document_id` 回查数据库得到 `None` —— 用户看到「明明删了还在被引用」，
开发者完全无从排查。反过来即使后面失败，记录还在，重试即可（三步都幂等）。
文件删除失败只记日志不中止：文件是惰性的（只占磁盘、不污染检索）。

**③ collection 名字带 embedding 模型标识**（`enterprise_knowledge_BAAI_bge-m3`）
换模型 = 维度变了 = 旧向量作废。混在同一 collection 里检索会完全错乱，
而且**不报错**，只表现为「效果变差」。

**④ point id 用 uuid5**（`uuid5(NAMESPACE_URL, f"doc:{id}:chunk:{i}")`）
确定性 -> 重复处理同一文档是**覆盖**而非累加。
⚠️ Qdrant 本地模式**只接受合法 UUID 或整数**，所以不能用 `f"{id}_{i}"` 拼接。
⚠️ 即使有确定性 id，`upsert` 前仍必须先 `delete_by_document`：
重试后 chunk 数变少时，多出来的旧向量不会被覆盖，会残留下来。

**⑤ 抽不出文本必须报错，绝不返回空串**
实测无文本层的 PDF（扫描件），`extract_text()` 返回 `''` 且**不报错**。
若直接返回空串，后面会一路静默走完：切分 → 0 个 chunk → embedding 跳过 →
`status=ready`，用户看到「处理成功」但 RAG 永远检索不到。三个解析器行为必须一致。

**⑥ 解析后必须做文本清洗**（真实 PDF 实测后补上）
- **康熙部首等 CJK 兼容字符**：`⼀`(U+2F00) 与 `一`(U+4E00) 视觉相同但码位不同，
  不归一化则字面检索匹配不上。实测某 10 页中文 PDF 有 83 个。
- **控制字符**：pypdf 在部分 PDF 里拿 `\x01` 当**空格**用，实测占正文 **9.19%**（304 个）。
  它们会被一起向量化污染向量，还让正文粘成 `Claude\x01Code\x01终端部署`。
  换成空格后词间空格顺带恢复。
- ⚠️ **不能对全文做 NFKC** —— 实测会把中文全角标点转成半角
  （`，。：；（）？！` → `,。:;()?!`），破坏中文排版。
  只对「视觉相同、码位不同」的 CJK 兼容区逐个字符归一化。

**⑦ 后台任务只传 `document_id`，不传 db session**
实测执行顺序是「端点返回 → `get_db` 的 finally 关闭 session → 后台任务」。
复用它在简单场景下**能跑通**（`Session.close()` 只是释放连接），
但真正的失败模式更隐蔽：写入忘记 commit 时事务悬空导致其他请求
`database is locked`、连接未归还连接池、任务抛异常时 rollback 兜底已过去。
另一条决定性理由：Sprint 5 换 Celery 后任务在独立进程，根本不存在请求 session。

### 时间戳的时区约定（跨 Sprint 1 / 2，已修复）

**问题**：SQLite 没有原生 datetime 类型，SQLAlchemy 会把值存成**不带偏移量**
的字符串；MySQL 的 `DATETIME` **同样不保存时区**。所以直接用
`DateTime(timezone=True)` 时，写进去是 aware、**读出来变成 naive**：

```
数据库里存的字符串     : 2026-09-25 15:37:25.243142        ← 无时区
commit 前（Python 端） : 2026-09-25 15:37:25.243144+00:00  tzinfo=UTC
读回来之后             : 2026-09-25 15:37:25.243144        tzinfo=None
```

**两个后果**（都不报错，静默出错）：
1. API 返回 `"2026-09-25T15:37:37.480783"` —— 值是 UTC 但没有标记，
   前端 `new Date(...)` 按本地时间解析，中国时区**差 8 小时**
2. naive 与 aware 无法比较，抛
   `TypeError: can't compare offset-naive and offset-aware datetimes`

**影响范围**：Sprint 1 的 `/auth/me`、`/admin/users` 当时已在返回这种时间。

**为什么测试没抓到**：原来的 `test_updated_at_changes_but_created_at_does_not`
比较的两个值**都来自同一条读库路径**，两边都是 naive，比较自然成功。
测试覆盖不到「库里的值 vs Python 新生成的值」这种混合比较。

**修复**：`core/db.py` 新增 `AwareDateTime`（`TypeDecorator`），
读取时把丢失的 UTC 补回来；同时校验写入侧，拒绝 naive datetime。
`User` 与 `Document` 的时间列都改用它。

修复后 `/auth/me` 返回 `"2026-09-25T16:10:43.145905Z"`（带 `Z` 标记）。

**⚠️ 不需要数据迁移**：`AwareDateTime` 的 `impl` 仍是 `DateTime(timezone=True)`，
生成的 DDL 与原写法**完全相同**（SQLite / MySQL 都是 `DATETIME`）——
改动纯粹在 Python 侧。

**为什么不让 naive 静默当成 UTC**：naive 意味着「不知道是哪个时区的时间」。
静默假定 UTC 会把一个明确的错误变成一条悄悄存错的数据，以后完全查不出来。
直接报错，写代码的人当场就会改成 `datetime.now(timezone.utc)`。

**遗留提醒**：时区信息**只存在于 Python 侧**。任何绕过 ORM 直接读库的地方
（原生 SQL、BI 工具、数据导出）拿到的都是 UTC 裸值，需要自行按 UTC 解释。

### 测试进度（Sprint 2 完成）

当前 **548 passed**。Sprint 2 新增：

| 文件 | 用例数 | 覆盖内容 |
|---|---|---|
| `tests/test_document_model.py` | 20 | 默认值、状态枚举、唯一约束、外键强制生效、repr |
| `tests/test_storage.py` | 62 | 路径穿越、扩展名白名单、大小边界、分块校验和 |
| `tests/test_document_repository.py` | 24 | 分页边界、状态更新语义、删除隔离、去重冲突 |
| `tests/test_aware_datetime.py` | 13 | 时区往返、naive 拒绝、序列化标记、onupdate |
| `tests/test_documents_api.py` | 26 | 上传：201/200、去重、415/413/400、响应不含 stored_path |
| `tests/test_parsers.py` | 65 | 三格式解析、扫描件报错、表格不丢、编码、文本清洗 |
| `tests/test_chunker.py` | 48 | 四条不变量（不超长/不丢内容/重叠精确/必终止） |
| `tests/test_embedder.py` | 24 | 分批、条数校验、维度校验、index 重排、异常包装 |
| `tests/test_vector_store.py` | 28 | 幂等建表、uuid5 覆盖、payload 完整性、精确删除 |
| `tests/test_pipeline.py` | 19 | 状态流转交错顺序、失败落库、重新抛出、先删后写 |
| `tests/test_documents_crud_api.py` | 27 | **删除三步顺序**、三样都删、仅 failed 可重试 |

关键测试均经**变异测试**验证有效（故意改坏代码，确认测试会失败）。
累计做了 50+ 项变异，其中发现 **6 次「测试写了但测不到东西」**——
每次都是变异测试发现的，详见下面「测试有效性」。

### 测试有效性：六次「假绿」

变异测试多次发现「测试通过但没测到东西」。记录如下，因为它们比 bug 本身更值得警惕：

| # | 现象 | 根因 |
|---|---|---|
| 1 | 变异脚本报「全部捕获」，实际全是假 | 字符串替换没生效（缩进/行尾不匹配），却没校验 |
| 2 | 同上 | pytest 传了 `--timeout` 而 `pytest-timeout` 没装，命令直接报错，每个变异都被记成"失败=捕获" |
| 3 | `test_utf8_is_tried_before_gbk` 测不出顺序 | 选词不当：`中文测试内容` 的 UTF-8 字节恰好非法 GBK，会自然回退；实测 1024 个两字组合里 625 个才属于「两种编码都合法」 |
| 4 | 分页顺序断言测不出错位 | 用了重复字符串，最长公共前后缀会误判；必须用唯一标记 |
| 5 | 状态流转顺序测不出「进度滞后」 | 只断言了三个状态之间的先后，没断言它们**相对于实际工作**的位置 |
| 6 | **删除顺序**测不出 | 用了三个独立列表记录，列表之间没有相对位置信息 |

**共同教训**：变异脚本必须先跑基线并断言变异真的生效；断言必须记录**同一条时间线**，
而不是几个互不相干的列表。

### 真实 PDF 端到端验证（Sprint 2 收尾）

用一份真实中文 PDF（10 页、913 KB）走完整链路，结果：

```
上传 201 -> 后台处理 -> ready, chunk_count=8, error_message=null
向量库 count=8 与 chunk_count 一致
抽出文本 3,647 字符，替换字符 '�' 0 个，含中文
语义检索：
  「如何安装 CC Switch」  -> 命中下载 MSI 安装包的段落 ✓
  「Windows 上的部署步骤」 -> 命中 CC Switch 安装与核心流程段落 ✓
```

**这次验证发现了两个问题**（单元测试都没抓到）：

1. **`documents.py` 把扩展名硬编码成 `".txt"`** —— 所有文件都存成 `.txt`，
   于是 PDF/DOCX 上传后被 `TextParser` 当纯文本解码 → 编码失败 → 永远 `failed`。
   **Step 2.6 写的 PDF/DOCX 解析器等于死代码。**
   为什么测试没抓到：上传测试全都传 `.txt` 文件，从没断言过「落盘扩展名与上传类型一致」。

2. **文本清洗缺失** —— 见上面「关键决策 ⑥」。

**教训**：单元测试用 `.txt` 就能通过，是因为它绕过了「按类型分发解析器」这条路径。
**类型相关的功能必须用该类型的真实文件端到端验证一次。**

---

# 附：Sprint 3 进度（RAG 问答）

## 子步骤

| 子步骤 | 内容 | 状态 |
|---|---|---|
| 3.1 | Retriever + 纯检索接口（含 `ScoredPayload` 带分数、`InvalidQueryError`） | ✅ 完成 |
| 3.2 | Reranker（硅基流动 bge-reranker-v2-m3，20 → 5） | ✅ 完成 |
| 3.3 | Prompt + LLM 生成 + 引用来源 + 对话历史 | ✅ 完成 |
| 3.4 | Conversation / Message 模型与历史接口 | ✅ 完成（并入 3.3） |
| 3.5 | 流式输出（SSE） | ✅ 完成 |
| 3.6 | Hybrid Search（稠密 + 稀疏 RRF 融合） | ✅ 完成 |
| 3.7 | 前端问答页 | ✅ 完成 |
| — | Query Rewrite（3.3 发现的问题，路线图外补做） | ✅ 完成 |
| — | 检索评测集与基线（路线图的「RAG 效果评估」提前做） | ✅ 完成 |

**Sprint 3 全部完成。**

## 已实现的接口（Sprint 3 新增）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/search` | 检索（不经过 LLM）—— 调试与评测用的「尺子」 |
| POST | `/api/v1/chat` | 提问（非流式） |
| POST | `/api/v1/chat/stream` | 提问（SSE 流式） |
| GET | `/api/v1/conversations` | 会话列表 |
| GET | `/api/v1/conversations/{id}` | 会话详情（含全部消息与引用） |
| DELETE | `/api/v1/conversations/{id}` | 删除会话 |

## Sprint 3 的关键决策

### ① 两阶段检索：召回 20 → 精排 5

**为什么分两阶段**：向量检索是**双塔**（问题和文档各自独立编码，编码时互相
看不见），可以预计算所以快，但精度有限；reranker 是**交叉编码器**（两者拼在
一起送进模型互相注意），准得多但无法预计算，每个候选都要跑一次模型。

所以：粗排要快要多（别漏掉正确答案），精排要准要少（给 LLM 的上下文有限）。

**实测的分数区分度对比**（同一份文档）：

```
                向量余弦       rerank
相关内容        0.54~0.66      0.98
完全无关        0.35           0.0000
```

向量分数只差 0.19，rerank 差**五个数量级**。所以「有没有相关资料」的判断
必须建立在 rerank 分数上 —— 这也是为什么决策 ② 的阈值方案被推翻了。

### ② 分数阈值不可用（被数据双重确认，方案已废弃）

最初用 `RAG_MIN_RERANK_SCORE = 0.01` 做「没有资料」的短路。**已废弃，默认改 0。**

**证据 A**：元问题（应该能答）与负样本（应该拒答）的分数完全重叠

| 类型 | 问题 | 分数 |
|---|---|---|
| **元问题**（应该能答） | 文档在讲什么？ | **0.0032** |
| 负样本（应该拒答） | 公司停车场的月租是多少钱？ | 0.0098 |
| 负样本 | 员工可以带宠物来上班吗？ | 0.0035 |

「应该能答」的落在「应该拒答」的区间**里面**，没有阈值能切开。

**证据 B**：合法的指代追问「那北京呢？」（答案就在文档里）只有 **0.0053**，
同样落在负样本区间 —— 用 0.01 做阈值会把它误拒。

**实测验证「把判断权交给 LLM」是可行的**（4/4 全对）：

```
「文档在讲什么」      -> 正确作答（还总结了架构要点）
「红烧肉怎么做」      -> 正确拒答
「公司的年假有几天」   -> 正确拒答
「用了什么框架」      -> 正确作答
```

**结论**：短路只在「一个候选都没有」（空知识库）时触发，
「有没有相关资料」交给 LLM 和 prompt 规则。误拒的代价（用户以为没资料，
实际有）远大于多调一次 LLM 的代价（约 330 prompt tokens）。

### ③ 空查询必须在检索层拦住

**实测 embedding 对空字符串不报错**，会返回一个 1024 维的无意义向量。
不拦的话，空查询会检索出一堆随机内容，用户看到「有结果」但全是垃圾，
且**没有任何报错**。

两层各管一段：schema 的 `min_length=1` 管长度（`""` → 422），
Retriever 的 `strip()` 管语义（`"   "` → 400 `INVALID_QUERY`）。

### ④ 引用来源存原文快照，不只存 document_id

向量库里的 chunk 会随文档重新处理而变化（重新切分后 `chunk_index` 对应的
内容可能不同），甚至文档被删掉。**把「当时依据的原文」快照下来，
历史记录才不会被后来的变更篡改。**

而且排查「答案不对」时，第一件事就是确认「当时模型看到了什么」——
只存答案的话事后完全无法复现。

### ⑤ 流式接口：流开始前的错误用状态码，流开始后用事件

**响应头一旦发出，状态码就锁死了。** 所以把流程拆成两段：

```
prepare()      取会话 / 读历史 / 改写 / 检索   -> 异常按正常 HTTP 错误返回
event_stream() 逐段生成                        -> 只能靠 error 事件报错
```

这是流式接口最常见的坑：前端看到 `200 OK` 以为成功了，结果流里是个错误。

SSE 响应头三行缺一不可，其中 `X-Accel-Buffering: no` 最容易漏 ——
不加的话 nginx 会把整个流攒着一起发，「流式」退化成「等全部生成完再返回」，
而且功能上完全正常，你只会觉得「怎么不流畅」。

### ⑥ Query Rewrite：多轮追问先补全再检索

**问题**（评测集实测）：检索用的是**原始问题**，不含历史。指代式追问
（「那病假呢？」）一个实词都没有，检索分数退化到 0.6%~5.9%：

| 对照 | 完整问题 | 指代追问 | 保留 |
|---|---|---|---|
| 年假天数… → 那病假呢？ | 0.9041 | 0.0532 | **5.9%** |
| 上海住宿… → 那北京呢？ | 0.8442 | 0.0053 | **0.6%** |
| 加班费… → 休息日加班呢？ | 0.8917 | 0.8171 | 91.6% |

**规律**：追问里**一个实词都没有**时检索基本失效；自带实词（「加班」）就还好。

**修复后**：

| 追问 | 改写结果 | 无改写 | 有改写 | 提升 |
|---|---|---|---|---|
| 那病假呢？ | 病假天数是怎么按司龄划分的？ | 0.0538 | **0.7540** | 14.0x |
| 那北京呢？ | 去北京出差，住宿费每晚最多能报销多少？ | 0.0053 | **0.9706** | 182.0x |
| 休息日加班呢？ | 休息日加班，加班费怎么算？ | 0.8171 | **0.9202** | 1.1x |
| 那产假呢？ | 产假有几天？ | 0.0861 | **0.3916** | 4.5x |

「休息日加班呢？」只提升 1.1 倍 —— 因为它本来就自带实词没退化。
**说明改写的价值精确地集中在「一个实词都没有」的追问上**，不是无差别提升。

三个设计约束：
1. **没有历史就不调 LLM** —— 第一轮按定义就是独立的，改写不可能改善，
   只会白花一次调用。这也让单轮问答的延迟完全不受影响。
2. **改写只用于检索，历史里存用户原话** —— 用户看到自己的提问被改写会困惑，
   而且下一轮历史又会被再次改写，越滚越偏。
3. **任何失败都退回原问题** —— 改写是锦上添花，最坏结果应该是"退化成没有
   改写"，而不是让整个问答挂掉。异常、空输出、只剩前缀，全部兜住。

### ⑦ Hybrid Search：稠密 + 稀疏 RRF 融合

**为什么需要**：向量检索强在语义，弱在**字面**。搜专有名词、产品型号、
内部编号（AX-2000、INC-20240315）时，向量模型没见过这些词会当成噪声 ——
而企业知识库里恰恰充满这类词。

**实测验证价值**（`test_hybrid_finds_what_dense_misses`）：文档A 稠密与查询
同向、文档B 正交但含「AX-2000」，limit=5：

```
纯稠密 -> 只返回文档A
混合   -> 文档B 靠关键词那一路被捞进来
```

**为什么用 RRF（Reciprocal Rank Fusion）**：两种分数量纲完全不同
（余弦 0~1，稀疏分无上界，实测有 1.3863），直接加权要先归一化、
而归一化本身又要调参。RRF 只看**名次**：`Σ 1/(k+rank)`，零调参。

**中文的特殊难点**：BM25 需要「词」，而中文没有空格，必须先分词（jieba）。

**jieba 的领域词问题**（实测后才加了 `userdict.txt`）：

```
年假     -> ['年', '假']        ← 核心业务词被切成单字
陪产假   -> ['陪', '产假']
重排序   -> ['重', '排序']
AX-2000  -> ['AX', '-', '2000']
```

后果：查「年假」切出 `['年','假']`，而「2024 **年**」里也有「年」→ 误命中。

所以做了两件事：`userdict.txt`（**只收实测切错的词**，不是越长越好）+
正则提取型号（型号整体追加，jieba 的片段也保留，不牺牲召回）。

**⚠️ 词索引必须用 `zlib.crc32`，不能用内置 `hash()`**：

Python 内置 `hash()` 对字符串**每个进程都会换随机种子**（PYTHONHASHSEED）。
用它当词 id 的话，重启之后同一个词的索引就变了，于是**检索悄悄失效** ——
不报错、只是搜不到，而且本地测试还全过（同一进程内是稳定的）。
有专门的回归测试把实现钉死在 crc32 上。

### ⑧ collection 结构版本（`SCHEMA_VERSION`）

collection 名从 `enterprise_knowledge_BAAI_bge-m3` 变成
`enterprise_knowledge_v2_BAAI_bge-m3`。

**为什么用版本号，而不是「检测到旧结构就删掉重建」**：重建的触发点在
`ensure_collection`，而它会被**检索**间接调用 —— 一次查询就可能删掉整个
向量库。**读操作销毁数据**是不可接受的（判断逻辑有 bug 时损失不可逆）。

版本号让新旧结构用**不同的名字**共存：老 collection 原样保留，
新 collection 从空开始，重新处理文档后填充。代价是文档要重新处理一遍，
而 embedding 免费，所以代价只是时间。

**实测确认**：Qdrant 不支持给已有的、只有稠密向量的 collection 补稀疏字段
（`ValueError: Vector sparse does not exist in the collection`），所以只能换名字。

## 检索评测（`evaluation/`）

路线图里「RAG 效果评估」是 Sprint 6 的事，但**先做了** —— 因为在只有
1 份文档、3 个 chunk 的语料上，无论问什么检索都会把所有内容捞回来，
**排序能力根本没被考验过**，后面的优化（Query Rewrite / Hybrid）改完也无从
判断有没有变好。

**语料**（8 份 / 102 chunk）刻意做成不均衡：3 份制度文档只占 12% 的 chunk，
两份大文档占 80% —— 用来测「少数派文档会不会被大文档挤掉」。

**基线**：

```
Hit@5        30/30  100.0%
Top-1 准确率  28/30   93.3%
MRR           0.9667
```

**最有价值的结论**：21 个制度类问题**全部命中且全部排第一**，
而制度文档只占 12% 的 chunk —— 两阶段检索确实能在大量干扰中定位小文档。

**诚实标注**：Top-1 里那 2 个「没排第一」经核实是**标注歧义**不是检索失败
（`point id`/`UUID` 在 sprint2_design 出现 14 次、PROJECT_NOTES 3 次；
状态机 15 次 vs 5 次，话题本来就跨文档）。评测集保留原样 ——
**标注偏严比偏松好**，但 README 里写清了实际有效 Top-1 是 30/30。

**⚠️ 成本提醒**：评测会消耗真实的 rerank 额度（付费），
一次全量约几十次调用。见 `evaluation/README.md` 顶部的说明。

## 运维脚本

| 脚本 | 用途 |
|---|---|
| `backend/scripts/check_models.py` | 检查三个模型服务连通性（Sprint 0） |
| `backend/scripts/reindex.py` | 重新处理全部文档（换模型 / 改切分参数 / 变更向量结构后用） |
| `evaluation/run_eval.py` | 跑检索评测 |

`reindex.py` 需要**先停掉后端** —— Qdrant 本地模式独占存储目录。
（Sprint 5 换成 Qdrant 容器后就没这个限制。）

## 测试进度（Sprint 3 完成）

当前 **782 passed**。Sprint 3 新增：

| 文件 | 用例数 | 覆盖内容 |
|---|---|---|
| `tests/test_retriever.py` | 47 | 空查询、分数透传、payload 缺字段、重排集成、hybrid 开关 |
| `tests/test_reranker.py` | 26 | index 回查、空候选、异常包装、index 越界与 bool、单例 |
| `tests/test_prompt.py` | 26 | 编号/出处、截断、历史轮数、拒答规则、is_refusal |
| `tests/test_chat_api.py` | 37 | 引用落库、LLM 自拒答、多轮历史、归属隔离、**查询改写** |
| `tests/test_chat_stream.py` | 22 | 事件序列、短路发完整序列、出错发 error 事件、SSE 响应头 |
| `tests/test_query_rewriter.py` | 28 | 无历史不调 LLM、前缀清理、失败降级、确定性参数 |
| `tests/test_sparse.py` | 46 | **crc32 确定性**、领域词整词、型号提取、碰撞累加、批量顺序 |
| `tests/test_vector_store.py` | 39 | 幂等建表、uuid5 覆盖、**混合检索捞回稠密漏掉的**、旧结构重建 |

**全部关键路径都经变异测试验证有效。** 累计做了 70+ 项变异。

### 测试有效性：又添三次「假绿」

上一节记了六次，Sprint 3 又添三次，都是变异测试发现的：

| # | 现象 | 根因 |
|---|---|---|
| 7 | 「EMBEDDING 状态挪到向量化之后」没被抓到 | 只断言了状态之间的先后，没断言它们**相对于实际工作**的位置；改成记录交错时间线才有效 |
| 8 | 「删除顺序」换序没被抓到 | 用了三个独立列表记录，列表之间没有相对位置信息；改成同一条时间线 |
| 9 | Hybrid 的两条变异没被抓到 | 测试里 `limit=20` 比总点数还大，**纯稠密也能返回全部结果**，「混合检索捞回了它」这个断言毫无意义 |

**第 9 条的教训特别值得记**：断言必须让**被测行为成为结果的决定因素**。
如果不开混合检索也能通过，那这条测试就等于没写。

## 本轮的三个事故（教训）

这三件事不是代码问题，但值得记下来。

### ① 验证脚本污染了真实数据库

写 Query Rewrite 的验证脚本时，**忘了给 `pipeline.AsyncSessionLocal` 打桩**。
后台任务自己开 session，走的是模块级名字 —— 只覆盖 `Depends(get_db)` 不够。
结果：接口写内存库、后台任务读**真实库**，把 8 条文档写了进去；
脚本结束时又删掉了临时上传目录，于是这些记录全部变成 `failed`。

**教训**：「后台任务」的打桩要覆盖它**自己打开资源的那条路径**，
不是调用它的那条路径。

### ② 把用户充的余额跑空了

反复跑全量评测（每次 30 个问题 × rerank）和三轮改写验证，把 1 元额度用完了。

**关键认知偏差**：用户说过「embedding 是免费的」，我据此默认整条链路都便宜。
但 **rerank 是付费的**，而且评测天然要跑很多次调用。

**教训**：凡是要调付费 API 的操作，**先说清大概消耗多少**再动手；
不反复跑全量评测（只在改检索逻辑前后各一次）；
能直接调函数就不起 HTTP 服务、能只查数据库就不调模型。

（`evaluation/README.md` 顶部已补上成本说明。）

### ③ 阈值参数在一两个样本上定值 = 猜

决策 ② 里那个 0.01 的阈值，是依据「Windows 上怎么安装 = 0.2785」这**一个**
数据点从 0.3 降下来的，当时还自认为"已经很保守了"并写了注释解释。

真实数据一来，0.01 依然是错的。**而且真正的问题不是「阈值取多少」，
是「不该用分数做这个判断」。**

**教训**：参数在样本不足时定的值都是猜；更该先问的是
「有没有比这个参数更可靠的判断方式？」


