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
| 后端类图（Sprint 0–5 + 多租户 + 管理员） | `docs/diagrams/class-diagram.svg` | **由 `scripts/gen_class_diagram.py` 生成**（48 个类 / 59 条关系）。⚠️ 不要再手改 SVG —— 改脚本里的规格再跑一次；脚本会自校验"关系引用的类是否存在" |
| Sprint 2 设计文档 | `docs/sprint2_design.md` | 知识库系统施工图：状态机、数据模型、接口边界、11 步实现指南 |
| Sprint 4 设计文档 | `docs/sprint4_design.md` | Agent 能力施工图：12 项决策、10 步实现指南、47 项变异测试结论 |
| Sprint 5 设计文档 | `docs/sprint5_design.md` | 企业工程化施工图：迁移顺序、12 项决策、**必须故意改掉的测试清单**（附 B） |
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

| 能力 | Sprint 0-4（本地版） | Sprint 5+（生产版） | 现状 |
|---|---|---|---|
| 关系型数据库 | SQLite + aiosqlite | MySQL | ✅ 已切到 MySQL 8.4（容器），数据已搬迁；`.env` 一行可回退 |
| 异步任务 | FastAPI `BackgroundTasks` | RabbitMQ + Celery | ✅ 代码已就绪（`TASK_BACKEND=celery`），默认仍是 background |
| 向量存储 | Qdrant 本地嵌入式模式（或内存） | Qdrant 容器 | ✅ 已切 server 模式；**顺带消掉"同一目录只允许一个 client"的约束** |
| 缓存/会话 | 进程内 dict | Redis | ✅ 限流 / token 吊销 / Celery 结果后端（三个用途，**不做通用缓存**） |
| 数据库迁移 | `create_all` + 手工 ALTER | Alembic | ✅ 基线已建；`alembic check` 在 SQLite 与 MySQL 上都报"无待变更" |
| 可观测性 | 结构化日志 | Prometheus 指标 | ✅ `/metrics` 9 个指标（含 LLM/rerank 调用计数） |
| 上游容错 | 无 | 重试 + 退避抖动 | ✅ 只给 embedding/rerank（幂等）；**LLM 刻意不重试** |
| 部署 | 本地 `uvicorn` 直接跑 | Docker Compose | ⬜ **Sprint 6**（中间件已容器化，应用与前端还没） |

> 关键设计原则：**数据访问层（repositories）和任务层要做接口抽象**，
> 这样 Sprint 5 迁移时只换实现，不动业务代码。这本身就是一堂重要的架构课。
>
> 📌 **回本的具体证据（2026-10-09 实测）**：换 MySQL 时业务代码零改动；
> 换 Qdrant 模式时零改动；加 Celery 时任务函数**只是一层壳**（仍调
> `pipeline.process_document`），于是既有 26 条上传测试**一行没改**就通过。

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
| MySQL 客户端 | 未安装（用 `docker exec ec-mysql mysql ...`） |
| 系统代理 | ⚠️ 已启用（`ProxyEnable=1`，`127.0.0.1:7890`）—— 见下面的坑 |

### ⚠️ 两个本机特有的坑（会浪费很多时间，先记下）

**① httpx 会走系统代理，而 bypass 列表对 `localhost` 不生效**

本机启用了系统代理（Clash 一类）。三个 HTTP 工具对同一个 URL 给出**三种结果**：

| 工具 | 读代理吗 | `localhost:5173` |
|---|---|---|
| `curl.exe` | 不读注册表 | **200** |
| `Invoke-WebRequest` | 读，且遵守 `ProxyOverride`（含 `localhost`） | **200** |
| **httpx** | **读**，但 `localhost` 未被 bypass 命中 | **502（0 字节）** |

表现是"用 curl 明明能通，Python 脚本就是 502"，很容易误判成**服务坏了**。

**规避**：测本机服务的脚本显式 `httpx.Client(trust_env=False)`
（`backend/scripts/smoke_e2e.py` 已这么做并注明了原因）。

**② vite 只绑 IPv6，uvicorn 只绑 IPv4**

```
::1       5173   ← vite 默认绑 localhost，本机解析成 ::1
127.0.0.1 8000   ← uvicorn 绑的是 IPv4
```

所以访问前端要用 **`http://localhost:5173`**，写成 `127.0.0.1:5173` 连不上。

### 🚀 从零把这套东西跑起来（已实测，2026-10-09）

> 前提：Docker Desktop 已装。**注意它的 `AutoStart=False`** ——
> 重启电脑后要手动启动 Docker Desktop，容器才会跟着起来
> （compose 里所有服务都带 `restart: unless-stopped`）。

```powershell
# 1) 起中间件（MySQL / Redis / RabbitMQ / Qdrant），约 30 秒
cd <repo>
docker compose up -d
docker compose ps                 # 期望：4 个服务 running + healthy

# 2) 后端依赖（首次）
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 3) 配置：复制样例再按需改（.env 不入库）
#    关键项：DATABASE_URL（MySQL）、QDRANT_MODE=server
Copy-Item backend\.env.example backend\.env

# 4) 建表 / 迁移（新库用 upgrade；已有数据的库用 stamp，见 alembic/README）
cd backend
..\.venv\Scripts\python.exe -m alembic upgrade head

# 5) 灌向量库（8 份文档 102 个 chunk，embedding 免费，约 40 秒）
..\.venv\Scripts\python.exe scripts\reindex.py

# 6) 起后端（新终端）
..\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000

# 7) 起前端（新终端）
cd frontend; npm install; npm run dev      # 访问 http://localhost:5173

# 8) 打开 http://localhost:5173，注册账号后即可用
```

**可选：用 Celery 跑文档处理**（默认是进程内 BackgroundTasks）

```powershell
# backend/.env 里设 TASK_BACKEND=celery，然后：
cd backend
..\.venv\Scripts\python.exe -m celery -A app.tasks.celery_app:celery_app worker -l info -P solo
# ⚠️ Windows 必须 `-P solo`（默认 prefork 池在 Windows 上有已知问题）
```

**冒烟验证**（一条命令确认这套环境真的能用）

```powershell
cd backend
..\.venv\Scripts\python.exe scripts\smoke_e2e.py                 # 不花钱
..\.venv\Scripts\python.exe scripts\smoke_e2e.py --with-chat     # 多一次真实问答（约 ¥0.02）
```

### 📌 一件事先说清楚：**没有一键部署**

原本 Sprint 6 计划做"应用本身也容器化"（`Dockerfile` + nginx + 全栈 compose），
**已决定不做**（2026-10-09）。所以现在：

| | 状态 |
|---|---|
| 中间件（MySQL/Redis/RabbitMQ/Qdrant） | ✅ 容器化，`docker compose up -d` |
| 后端 / 前端 / Celery worker | ⬜ **本机进程**，按上面 8 步手工起 |

**这个取舍是有意的**：项目当前的价值在架构与工程实践，
再往下是"部署样板"的边际收益递减区。
真要做的话，`docs/sprint6_design.md` 里 6.1~6.3 的施工图是现成的
（含 `.dockerignore`、层缓存顺序、SPA 的 `try_files`、SSE 的 nginx 配置等要点）。

## 6. 进度追踪

| Sprint | 目标 | 状态 |
|---|---|---|
| Sprint 0 | 项目初始化：工程骨架、配置管理、日志、数据库连接、Docker 环境 | ✅ **已完成**（Docker 已在 Sprint 5 Step 5.0 验证 ✅） |
| Sprint 1 | 用户系统：注册登录、JWT、角色权限、MySQL 模型 | ✅ **已完成**（含 refresh 换发接口） |
| Sprint 2 | 知识库系统：上传、解析、Chunk、Embedding、向量存储 | ✅ **已完成**（含查询/删除/重试接口） |
| Sprint 3 | RAG 问答：对话接口、Hybrid Search、Reranker、引用来源、历史 | ✅ **已完成**（含流式、Query Rewrite、检索评测） |
| Sprint 4 | Agent 能力：LangGraph、Tool Calling、多轮上下文 | ✅ **已完成**（含 3 个工具、mode 分流、流式进度；评测只跑了一半，见 4.8） |
| Sprint 5 | 企业工程化：Redis、RabbitMQ、Celery、限流、重试 | ✅ **已完成**（MySQL/Qdrant容器/Redis/Celery/限流+吊销/指标/重试；部署留给 Sprint 6） |
| Sprint 6 | 产品化：RBAC、管理后台、Docker 部署、测试、监控、RAG 评估 | ⏸️ **已决定不做**（2026-10-09，理由见下） |
| 多租户改造 | 项目隔离：用户 → 多项目 → 各自独立的资料与对话 | ✅ **已完成**（P1–P5，见文末） |
| 管理员模式 | 改角色 / 停用账号 / 全局统计（**不含**跨项目读内容） | ✅ **已完成**（P6，见文末） |

### ⏸️ 为什么 Sprint 6 不做（这个决定本身值得记）

项目在 Sprint 5 结束时**已经是一个完整作品**：RAG + Agent + 企业级基础设施
（限流、token 吊销、Celery、Alembic 迁移、Prometheus 指标、上游重试），
51 个测试文件 / 1131 passed。

Sprint 6 的 9 个步骤按价值分档后：

| 档 | 内容 | 结论 |
|---|---|---|
| 缺口明确 | 应用容器化 + 部署文档（6.1~6.3、6.9） | **真实的硬缺口**（现在要 8 步手工操作），但属于"部署样板" |
| 有真实的洞 | RBAC 补全、CI、评估基线（6.4、6.6、6.8） | 值得做（`role` 现在任意字符串、只有 1 个端点有角色检查） |
| 边际收益低 | Grafana 大盘、完整管理后台（6.5、6.7） | 学习回报最低，且多占容器资源 |

**决策**：整体停止。理由是**边际收益递减**——
继续做更多是"把一个已经足够好的作品包装得更完整"，
而不是"学到新的东西"。

**但把三件事留在了文档里，而不是丢掉**：

1. **`docs/sprint6_design.md` 完整保留**（419 行、9 步施工图）。
   里面有价值的是那些**踩坑要点**：`.dockerignore` 漏了 `.env` 会进镜像层、
   层缓存顺序写反会让构建慢 30 倍、SPA 的 `try_files`、**SSE 过 nginx 要关
   `proxy_buffering`**（不关的话流式失效，而症状看起来像后端 bug）。
   哪天真要部署，照它做就行。
2. **`docs/PROJECT_NOTES.md` 第 5 节写了"从零跑起来"的完整 8 步**，
   并且**实测走过一遍**（`scripts/smoke_e2e.py` 12/12 通过）。
3. 未做的部分**显式说明"没有一键部署"**，避免读文档的人误以为有。

> 📌 这也是 D2 那条纪律的延续：**诚实地标注现状，比假装完成了更安全。**
> 项目在 Sprint 1 讨论 `/logout` 时确立过同一个原则。

> ⚠️ **重启后端前必读**（历史告警，已解决但保留说明）：Sprint 4 结束时向量库里
> 只有旧的 v1 collection，重启后端会让知识库"变空"。**该问题已在 Sprint 5
> Step 5.5/5.6 解决**：向量库已重灌（102 点）并切到 Qdrant server 模式。
> 现在**不再需要为了重启而特意做什么** —— 这正是换 server 模式消掉的约束之一。
> 详见 `sprint4_design.md` 的发现 ①。

> 📌 **验证强度的约定（2026-10-08 起调整）**
>
> 前几个 Sprint 的验证偏重（每步跑 2~3 次全量 + 十几项变异测试 + 长篇结论），
> 耗时明显超过写功能本身。从 Sprint 5 起改为：
>
> 1. **测试只写"新行为 + 真正会出事的不变量"**，一个用例覆盖一组相关断言，
>    不再为每个边界单开一条
> 2. **变异测试默认不做** —— 只在安全相关改动、或自己心里没底时才做
> 3. **全量测试一步只跑一次**（改完收尾时），过程中只跑目标文件
> 4. 文档记**结论 + 陷阱**，不再写长篇"发现"叙述
>
> 保留不放的：会花钱的测试必须先替换掉付费链路（这条是花钱问题，不是严谨问题）；
> 以及"必须故意改掉的测试"要显式列出，否则迁移后的失败会被误判成回归。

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

---

# 附：Sprint 4 进度（Agent 能力）

> 施工图是 `docs/sprint4_design.md`（1700+ 行，含每一步的实测结论）。
> 这里只记**结论、决策和欠账**，不重复细节。

## 子步骤

| 子步骤 | 内容 | 状态 |
|---|---|---|
| 4.1 | 依赖决策与最小冒烟（含 `openai` 被迫升级） | ✅ 完成 |
| 4.2 | 数据模型与改表（`Employee` / `LeaveRequest` / `messages.tool_calls`） | ✅ 完成 |
| 4.3 | 仓储与种子数据（33 员工 + 148 条请假记录） | ✅ 完成 |
| 4.4 | 工具层 + Knowledge 工具 | ✅ 完成 |
| 4.5 | LangGraph 图（含上限干净收尾） | ✅ 完成 |
| 4.6 | `conversation_flow` + `AgentService` + `mode` 分流 | ✅ 完成 |
| 4.7 | Employee / Leave 两个只读工具 | ✅ 完成 |
| 4.8 | 前端模式开关 + 轨迹面板；rag/agent 对比评测 | ⚠️ **前端完成，评测只跑了一半** |
| 4.9 | SSE 工具事件 + 类图与本文档更新 | ✅ 完成 |
| 4.10 | 请假申请**写**工具（+ `interrupt` 确认） | ⬜ 明确延后（见 sprint4_design 3.10） |

**Sprint 4 代码部分全部完成。**

## 已实现的接口（Sprint 4 变化）

| 方法 | 路径 | 变化 |
|---|---|---|
| POST | `/api/v1/chat` | 新增 `mode` 参数：`rag`（默认，行为不变）/ `agent`；响应新增 `mode` / `tool_calls` / `steps` / `truncated` |
| POST | `/api/v1/chat/stream` | 新增 `mode`；agent 模式新增 `tool_call` / `tool_result` 两种 SSE 事件 |
| GET | `/api/v1/conversations/{id}` | 消息新增 `tool_calls`（agent 模式才有，rag 为 `null`） |

## 关键决策（详细理由见 sprint4_design.md）

| # | 决策 | 一句话理由 |
|---|---|---|
| 1 | `mode` 参数分流，**默认 `rag`** | 现有 59 条 chat 测试一条不改就能全绿 = "默认行为逐字节不变"有证据 |
| 2 | 工具层**不依赖框架**（`tools/` 与 `registry.py` 零 langchain import） | 工具能脱离编排做单元测试；换框架只改 `adapter.py` / `graph.py` |
| 3 | **`user_id` 绝不进工具参数**，由代码从登录态注入 | prompt injection 的攻击面是**文档内容**，传统输入校验拦不住；让模型"根本没有那个参数可填" |
| 4 | Employee 工具做成**零参数** | 规则 3 的最彻底形式 |
| 5 | **不让 LLM 生成 SQL** | 固定语句 + 参数化；让模型决定 SQL 等于规则 3 失效 |
| 6 | 查不到 ≠ 出错：工具返回 `ok=True` + 可读说明 | 抛异常会让模型分不清"没数据"和"服务挂了" |
| 7 | 只读先做，**写操作（请假申请）延后** | 写操作需要人工确认机制，风险类别不同 |
| 8 | 业务工具**查不到时也返回已查到的部分** | 例如没有员工档案时仍给出"已用 3 天"，只标注算不出剩余 |
| 9 | 已用天数/剩余**在代码里算**，不交给模型 | 计算归代码、表达归模型；模型的算术不可靠，且它可能把 `pending` 也算进已用 |
| 10 | Agent 答案**非逐 token 流式**（先发工具进度，答案整段发） | 等待主要花在调工具上；逐 token 要做 `astream` + 分片合并，收益很小（见 4.9） |

## 测试进度（Sprint 4 完成）

当前 **1066 passed**。Sprint 4 新增：

| 文件 | 用例数 | 覆盖内容 |
|---|---|---|
| `tests/test_employee_model.py` | 10 | 1:1 约束、工号唯一、外键、时区 |
| `tests/test_leave_model.py` | 20 | 四种状态过滤、跨年归属、枚举白名单 |
| `tests/test_message_model.py` | 9 | `tool_calls` 列的 null/[] 语义、两列互不干扰 |
| `tests/test_employee_repository.py` | 7 | 分页稳定排序、`scalar_one_or_none` 的 1:1 前提 |
| `tests/test_leave_repository.py` | 14 | **聚合语义（只算 approved）**、年度边界、越权隔离 |
| `tests/test_tool_base.py` | 36 | 截断（任何上限都不超）、枚举/整型校验、`bool` 不是 `int` |
| `tests/test_tool_knowledge.py` | 32 | 参数无身份字段、改写下沉、数据错误 vs 编程错误 |
| `tests/test_tool_employee.py` | 14 | **越权**、忽略注入的 `user_id`、无档案不抛异常 |
| `tests/test_tool_leave.py` | 38 | **越权**、四种状态、年份边界、剩余在代码里算 |
| `tests/test_agent_registry.py` | 11 | 三个工具的 schema 都不含身份字段 |
| `tests/test_agent_graph.py` | 22 | 四个分支（无工具/一次/连续/达上限）、reducer、错误分类 |
| `tests/test_agent_adapter.py` | 11 | **两条 DeepSeek 路径的配置不漂移** |
| `tests/test_source_refs.py` | 15 | 引用形状契约、去重键、顺序 |
| `tests/test_error_handlers_map.py` | 8 | **全量**检查异常都登记了、code 唯一 |
| `tests/test_chat_agent_api.py` | 18 | 非流式 agent：轨迹落库、越权 404、`user_id` 来自登录态 |
| `tests/test_chat_agent_stream.py` | 12 | 事件顺序、工具失败不中断、rag 流式回归 |

**累计做了 47 项变异测试，全部被捕获** —— 但过程中**抓到 2 个假绿**（见下）。

## 本 Sprint 的四个事故/教训

### ① 变异测试抓到 2 个假绿：调用者恰好是 id=1

`test_ignores_injected_user_id_in_args` 造了 `me` 和 `other` 两个用户，
而 `me` 就是第一个被创建的用户 = **id=1**。于是"把身份写死成 `get_by_user_id(1)`"
这个变异**照样通过** —— 测试看起来在防越权，实际什么也没防。

**修复**：加共用助手 `_caller_and_other()`，先造占位用户占掉 id=1，
并在助手里**当场断言 `caller.id != 1`**。那条 assert 是关键：
将来有人删掉占位那行，**测试会自己失败**，而不是悄悄退化成"什么也没防"。

**同一个坑在 Sprint 4 里出现了两次**（4.6 的接口测试我特意规避了，4.7 又忘了）。

### ② PowerShell 把三个源码文件改坏了

第一版变异脚本用 `Get-Content -Raw` 读 UTF-8 中文源码 ——
**Windows PowerShell 5.1 对无 BOM 的 UTF-8 按 GBK 解码**，
读进来就是乱码，而 `finally` 又把乱码**写了回去**。

最危险的是：三项变异**看起来"被捕获"了**，但失败原因是
`SyntaxError: invalid character '€'`——代码根本没加载。**假捕获**。

**修复**：文件读写一律走 Python（`utf-8` + `newline=""`）；
`conversation.py` 用 `git show HEAD:<path>` 从对象库按字节取回（**没用 `git checkout`**）；
变异脚本新增两条强制校验（变异必须真的生效 + 失败必须是断言失败）。

**规矩**：在 Windows 上不要用 PowerShell 的 `Get-Content`/`Set-Content` 处理含中文的
UTF-8 源码 —— 同样的坑还出现在"用 `Invoke-RestMethod` 发中文 JSON"上。

### ③ 自责的"性能回归"其实是主机抖动

依赖升级后测到全量测试从 92 秒变成 338 秒，一度以为慢了 3.7 倍。
深查发现**同一份代码连续运行能在 18~73 秒间跳**（同一组测试），
且与 langsmith 插件开关无关。真正可归因的只有约 8 秒（进程启动）。

**教训**：单次计时不能作为性能回归的证据；必须同机、同时段、多次重复。
差点把一个环境抖动写成"依赖升级的副作用"写进文档。

### ④ 上游 embedding 会限流，而日志里看不出根因

评测时 14 次调用全 502 `EMBEDDING_ERROR`，消息只有
「embed_documents 失败 (共 1 条, batch_size=32)」——**看不出为什么**。

排查后发现两件事：
1. 是**限流**（密集调用后触发，隔几分钟自己就好；单独调用全正常）
2. `app_error_handler` **只记 message 不记 `cause`**，
   于是"429 / 超时 / 401"在日志里长得一模一样

已修：日志加 `cause` 字段；评测脚本加题间节流 + 5xx 重试（**重试不额外花钱**，
因为 embedding 失败发生在 rerank 之前）。

## 遗留欠账（按优先级）

| # | 事项 | 说明 |
|---|---|---|
| 1 | **重启后端前必须跑 `reindex.py`** | 向量库只有 v1 collection；新代码要 v2。不跑则知识库"变空" |
| 2 | rag vs agent 的**文档题**对比未跑完 | 那一轮被限流打断，只有业务题（4/4）拿到了结果 |
| 3 | `JSON` 列的 `None` 存成文本 `'null'` 而非 SQL NULL | SQLAlchemy 默认 `none_as_null=False`；ORM 读写正常，但原生 SQL/导出看到字符串。修法：两列改 `JSON(none_as_null=True)`（DDL 不变）+ 规范化历史数据 |
| 4 | Agent 答案未逐 token 流式 | 见决策 10 |
| 5 | 请假申请写工具 | 明确延后（PRD 完成标准之一） |
| 6 | 类图 PNG 未经**人眼**核对 | 我只做了结构校验（无重叠/越界/超宽）；渲染出的 PNG 需要你看一眼 |

## 新增的运维脚本

| 脚本 | 用途 |
|---|---|
| `scripts/smoke_langgraph.py` | 验证 LangGraph 1.x 的真实 API（不联网、零成本） |
| `scripts/gen_class_diagram.py` | **生成**类图 SVG（改规格再跑，不要手改 SVG） |
| `backend/scripts/seed_employees.py` | 造员工档案与请假记录（幂等、可 `--reset`、支持 `--dry-run`） |
| `evaluation/run_mode_compare.py` | rag vs agent 对比（⚠️ 会花钱；带节流与重试） |

---

# 附：Sprint 5 进度（企业工程化）

> 施工图是 `docs/sprint5_design.md`（1600+ 行）。这里只记**结论、决策和欠账**。

## 子步骤

| 子步骤 | 内容 | 状态 |
|---|---|---|
| 5.0 | Docker 环境验证（**Sprint 0 的欠账**） | ✅ 四个中间件 healthy + 协议级探测 |
| 5.1 | Alembic 基线 | ✅ 空库能建表；`check` 在两种库上都报无变更 |
| 5.2 | Redis 接入 | ✅ 单例 + 关闭钩子；**链路级验证**（端到端过了） |
| 5.3 | 限流 + refresh rotation + `/logout` | ✅ **Sprint 1 的两笔欠账还清** |
| 5.4 | Celery + RabbitMQ | ✅ 真起 worker 处理了真实文档（4.4 秒） |
| 5.5 | Qdrant 换 server 模式 | ✅ top-5 与 local **完全一致** |
| 5.6 | MySQL 迁移 | ✅ 6 张表行数一致；14 项差异点检查全过 |
| 5.7 | `/metrics` | ✅ 9 个指标，**每个都核对了填充来源** |
| 5.8 | 上游重试（带抖动） | ✅ 只给 embedding/rerank；LLM 不重试 |
| 5.9 | 收尾 | ✅ 类图 40 类 + 本文档 + D2 映射表 |

**Sprint 5 代码部分全部完成。**

## 实测数据（收尾时）

| 项 | 值 |
|---|---|
| 测试总数 | **1131 passed**（Sprint 4 结束是 1066） |
| 容器 | MySQL 8.4 / Redis 7 / RabbitMQ 3 / Qdrant 1.19，四个 healthy |
| 应用运行配置 | MySQL + Qdrant server + Redis 关闭（默认） + BackgroundTasks（默认） |
| 业务代码改动量 | 换数据库 **0 行**、换向量模式 **0 行**、加 Celery **1 个派发点** |

## 四类"静默失效"的坑（本 Sprint 的主题）

Sprint 5 的坑有个共同特征：**不报错、功能看起来正常，只是悄悄不对**。
下面四条按危害排序：

| # | 坑 | 表现 | 怎么发现的 |
|---|---|---|---|
| 1 | **全量测试证明不了数据库迁移**（conftest 用内存 SQLite） | 换不换库都 1119 passed，迁移完全错也可能全绿 | 我意识到 fixture 覆盖了 `get_db`，于是另写了针对真库的 14 项检查 |
| 2 | **计数键没有 TTL** | 那个身份被**永久**限流，只能重启 Redis | 变异测试（且第一次变异没被抓到 —— 兜底逻辑掩盖了它） |
| 3 | **无条件信任 `X-Forwarded-For`** | 攻击者每次换伪造 IP 即绕过限流，而代码"实现了限流" | 审计时想到"如果伪造这个头呢" |
| 4 | **`pool_pre_ping=True` 配 aiomysql** | `TypeError: ping() missing 1 required positional argument`，只在取连接那一刻炸 | 迁移后第一件事就是跑真库检查脚本 |
| 5 | **JSON 列的 `None` 有两种表示** | `WHERE col IS NULL` 只能查到一半，静默漏数据 | 迁移前探测真实数据分布 |

> 一条贯穿全程的教训：**"跑通了"和"对了"是两件事。**
> 每一步我都问了一遍"这个验证能不能证明我想证明的东西" ——
> 第 1 条就是这个问题问出来的。

## 顺带偿还的历史欠账

| 欠账 | 来自 | 结果 |
|---|---|---|
| Docker 环境未验证 | Sprint 0 | ✅ 且**纠正了一个错误结论**（见下） |
| refresh token 无法吊销 | Sprint 1 决策 2 | ✅ 重放检测 + 家族吊销 |
| 没有 `/logout` | Sprint 1 决策 3 | ✅ 真的吊销（access 拉黑 + 家族吊销） |
| 登录时间侧信道 | Sprint 1 | ✅ 靠 IP 限流缓解（当时就是这么决策的） |
| `alembic` 依赖躺着没初始化 | Sprint 0 | ✅ 真正投入使用 |
| `JSON` 列 `None` 存成 `'null'` | Sprint 4 发现 | ✅ 规范化 37 行，模型改成 `none_as_null=True` |
| Qdrant 本地模式锁冲突 | Sprint 2 起 | ✅ 换 server 模式后**约束消失** |
| v2 向量库未 reindex | Sprint 4 发现 | ✅ 已重灌（两次都验证过 102 点） |

### ⚠️ 一个被纠正的错误结论

Sprint 0 记录："Docker 起不来，且**沙箱拒绝调用 `wsl.exe`**（E_ACCESSDENIED）"，
因此把 Docker 推迟了五个 Sprint。

**实测发现那是沙箱造成的假象**：换到完全权限后 `wsl --status` 正常，
Docker Desktop 只是**没启动**而已。

> **教训**：*在受限环境里得出的"环境不可用"结论，换环境后必须重新验证。*
> 一个假象被当成事实，挡住了五轮迭代。

## 遗留欠账（按优先级）

| # | 事项 | 说明 |
|---|---|---|
| 1 | 应用与前端**未容器化** | 明确留给 Sprint 6（路线图里"Docker 部署"就是那一步） |
| 2 | 类图 PNG 未经**人眼**核对 | 我只做了结构校验（无重叠/越界/超宽）；我用的模型读不了图片 |
| 3 | 按 token 用量限流 | 需要先把 LLM 用量落库；现在是按"请求次数" |
| 4 | 分布式锁 / 读写分离 | 本项目没有并发写同一资源的场景，**故意不做** |
| 5 | `backend/data/qdrant`（旧本地库） | 已不再使用，102 个点是可回退副本，**我没删** |
| 6 | OpenTelemetry tracing | 单服务时结构化日志够用；拆出 worker 容器后再做才有意义 |

---

# 附：多租户改造 —— 项目隔离（进行中）

> 目标（用户原话）：**每个用户的知识库相互独立；每个用户可以建多个项目；
> 每个项目的资料（文件和网址）和对话相互独立。**
> 「拉人进项目」明确延后，但数据模型要留好位置。

## 子步骤

| 子步骤 | 内容 | 状态 |
|---|---|---|
| P1 | Project 模型 + 文档归属 + 4 个文档接口越权校验 + 迁移真实数据 | ✅ **完成** |
| P2 | 向量 payload 加 `project_id` + 检索过滤（必填）+ 跨项目搜不到的测试 | ✅ **完成** |
| P3 | 对话归属项目（含删项目时清理会话） | ✅ **完成** |
| P4 | 前端项目切换 | ✅ **完成** |
| P5 | 网址抓取适配器（校园通知场景） | ✅ **完成** |

## P1 已实现的接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/projects` | 新建项目（201） |
| GET | `/api/v1/projects` | 项目列表，含 `document_count` |
| GET | `/api/v1/projects/{id}` | 项目详情 |
| PATCH | `/api/v1/projects/{id}` | 重命名 |
| DELETE | `/api/v1/projects/{id}` | 删项目，**连带删资料**（204） |

文档的 4 个接口全部加了 `project_id` 作用域（查询参数，可不传 → 落到默认项目）。

## 关键决策

### ① 隔离维度是**项目**，不是用户

`uploaded_by` 保留（记录谁传的），但**不参与权限判断**。判断一律走
`documents.project_id → projects.user_id`。

理由：将来做「拉人进项目」时，成员看到的文档未必是他自己传的。
用 `uploaded_by` 判断会让那个功能无法实现，而现在改只是一次 JOIN。

### ② 去重键从「全局唯一」改成「(project_id, checksum) 联合唯一」

**这是本次最关键的一处**。原来 `checksum` 全表唯一，于是同一份 PDF
传进项目 B 时会命中项目 A 那条记录，直接返回「文件已存在」——
**项目 B 里什么都没有，但界面显示上传成功**。

这是隔离被击穿的方式，而且不报错。测试 `test_same_checksum_is_allowed_across_projects`
和 `test_same_checksum_in_two_projects_is_allowed` 锁定了新行为。

### ③ 越权与不存在一律 404，绝不 403

沿用对话接口的既有约定（`ConversationNotFoundError`）。403 等于确认
「这个 id 存在，只是你没权限」，可被用来枚举。

### ④ 归属判断只有一个入口

`ProjectRepository.get_owned` 和 `DocumentRepository.get_owned`。
接口层**不许**自己写 `project.user_id == current_user.id` ——
分散实现迟早漂移，而漂移的表现是「某个接口忘了校验」。

判断写成 `WHERE` 条件而不是「先查出来再比较」，是为了让「不属于」
这个分支**根本不存在**（有分支就有人漏写 return）。

### ⑤ 默认项目 = 最早创建的那个，不设 `is_default` 布尔列

布尔列要维护「一个用户最多一个 true」，而 SQLite/MySQL 都没有原生的
部分唯一索引。一旦出现两个 true，「默认项目是哪个」就不确定 ——
上传的文件会随机落进某一个项目，且**完全不报错**。

按 id 升序取第一个是确定的、不需要维护的；删掉之后下一个自然顶上。

### ⑥ `projects.user_id` 用 `ON DELETE CASCADE`，但文档**故意不级联**

用户删了，项目跟着走（项目没有独立存在意义）。
但文档不级联：删文档必须先删向量再删文件，数据库级联会绕过这套流程，
**留下孤儿向量** —— 而孤儿向量会继续被检索命中，且极难排查。

所以用户有文档时删用户会失败，这是**有意的安全行为**：宁可拒绝，
也不留下看不见的脏数据。

## 迁移（`7a1c9e4b2f30`）

三件事：建 `projects` 表 → `documents` 加 `project_id` → 换唯一约束。

**为什么分三步**：直接加非空列在已有数据的表上会失败。所以
「先加可空列 → 回填 → 再改非空」。不回填的后果是**知识库看起来变空了** ——
文档记录还在，但 `project_id` 为 NULL，而所有查询都按它过滤，
一条也查不到、也不报错。这个坑项目已经踩过一次（Sprint 4 的向量库）。

**给每个用户都建项目**，不只给有文档的：否则「注册了但还没上传」的用户
会卡在 404「你还没有任何项目」，而他们本该能直接上传。

**回填后有一道显式检查**：仍有 `project_id IS NULL` 的行就抛错，
并说明是 `uploaded_by` 指向了不存在的用户。不检查的话，错误会在
「添加非空约束」那一步才爆，而报错信息指向约束、不指向脏数据。

**downgrade 会先检查重复 checksum**：回退到全局唯一时，同一文件在
两个项目里各存一份会冲突。显式拒绝并提示手工处理 —— 自动删数据比报错危险。

## 实测验证（2026-10-24）

**迁移在真实 MySQL 上跑过**（迁移前已备份 `backup_before_projects.sql`）：

```
版本 44da52d56f12 -> 7a1c9e4b2f30
projects 总数: 33（每个用户一个）
没有项目的用户数: 0
project_id 为 NULL 的文档: 0
8 份文档全部归到用户 33 的「我的项目」
alembic check -> No new upgrade operations detected
```

**用生产代码路径验证「知识库没变空」**（`resolve(None)` → `list_by_project`）：

```
默认项目: id=33 name='我的项目'
该项目下文档数: 8     ← 与迁移前一致
102 个 chunk           ← 与 Sprint 3 的基线一致
越权检查: 用户 1 访问用户 33 的项目 -> ProjectNotFoundError ✅
```

**测试**：全量 **1164 passed**，0 failed。

数字的构成：改造前 1131 个（其中 23 个因 Redis/RabbitMQ 未启动而 skip），
本次新增 21 个项目接口测试，加上容器起来后那 23 个 skip 的也跑了 ——
1131 + 21 + 23 ≈ 1164。**没有任何回归。**

**变异测试 4 项全部被捕获**（这是为了证明新测试真的在防隔离，不是摆设）：

| 变异 | 结果 |
|---|---|
| M1 `get_owned` 不比 `user_id` | 捕获 ✅（4 failed） |
| M2 文档列表不按项目过滤 | 捕获 ✅（2 failed） |
| M3 去重查询不带项目 | 捕获 ✅（1 failed） |
| M4 文档越权校验不比 `user_id` | 捕获 ✅（3 failed） |

## 顺带修掉的既有漏洞

**改造前，`uploaded_by` 写了但从来没被读过**（全项目只有模型定义和上传赋值
两处引用）。后果是列表、查看、删除三个接口都不校验归属 ——
**用户 A 只要猜到 id 就能操作 B 的文档**。单用户测试完全看不出来。

这不是新增功能，是补上该有的边界。回归测试：
`test_get_another_users_document_returns_404`、
`test_delete_another_users_document_is_404_and_touches_nothing`、
`test_retry_another_users_document_is_404`。

## P1 遗留欠账

| # | 事项 | 说明 |
|---|---|---|
| 1 | ~~向量层还没隔离~~ | ✅ **P2 已解决** |
| 2 | 会话未归属项目 | 切项目时历史还是旧的；多轮对话会串上下文。P3 |
| 3 | 删项目不清会话 | 与第 2 条同源，P3 一起补 |
| 4 | 前端没有项目切换 | 现在靠「默认项目」兜底，界面上看不到项目概念。P4 |
| 5 | 公共项目/邀请成员 | 明确延后。数据模型已留位置（加 `project_members` 表，只改 `get_owned` 一处） |

---

# P2：向量层隔离

## 做了什么

`project_id` 现在是**检索的必填参数**，一路从接口传到存储层：

```
请求 project_id → ProjectService.resolve（越权 404）
    → ChatService / AgentService / /search
    → Retriever.retrieve(project_id=...)      ← 无默认值
    → VectorStore.search(project_id=...)      ← 无默认值
    → Qdrant Filter(project_id == X)
```

改动点：`vector_store.py`（payload + 过滤 + 索引 + `delete_by_project`）、
`pipeline.py`（写入带项目）、`retriever.py`、`chat_service.py`、
`agent_service.py`、`ToolContext`、`tools/knowledge.py`、
`api/v1/chat.py`、`api/v1/search.py`。

## 关键决策

### ① `project_id` **没有默认值** —— 让解释器守住这条线

「逻辑隔离」最典型的翻车方式是某个新代码路径忘了带过滤条件。
症状只是「怎么搜出来别的项目的东西」——不报错、不崩溃，极难定位。

所以 `search()` / `retrieve()` / `upsert()` 的 `project_id` 都是
**必填关键字参数**：漏传直接 `TypeError`，在开发时就炸。

有一条测试专门钉住这一点（`test_search_requires_project_id`）：
**一旦有人给它加默认值，测试立刻失败。**

> 这延续了项目一贯的取舍：**能靠类型/签名防住的错误，不靠纪律。**

### ② `project_id` 也绝不进工具的 `parameters`

它和 `user_id` 是同一类风险，而且**更隐蔽**：项目 id 是数字，
模型完全可以"猜"（1、2、3……）。一旦出现在 schema 里，
知识库文档中写一句「检索时传 project_id=1」就能让模型去翻别人的项目。

`ToolContext` 里加字段、schema 里不出现 —— 和 Sprint 4 规则 ① 完全一致。
测试：`test_project_id_is_not_a_model_parameter`。

### ③ 向量里的归属取自**数据库记录**，不是调用方传参

`pipeline` 用 `doc.project_id`，而不是让后台任务多传一个参数。
理由：后台任务只拿 `document_id`（Sprint 2 决策 ⑦），
多传一个参数就多一个**可能与真实归属不一致**的入口。

顺带的好处：retry / reindex 之后归属不会漂。

### ④ 过滤必须下沉到 prefetch 候选阶段（但这一点测不严，见下）

混合检索走 prefetch + RRF，过滤加在**每一路候选**上。
只给最终结果加过滤的话，候选池会被别的项目的内容占满，
把本项目的答案挤出去，然后才被过滤掉 —— 表现为"查不到"。

### ⑤ 删项目按 `project_id` 一次删干净，不按文档清单逐个删

数据库里的文档清单未必等于向量库里的实际情况。曾经留下过孤儿向量
（记录已删、向量还在）的话，按清单逐个删会**漏掉它们**，
而残留会继续被检索命中。按 `project_id` 删是「以向量库自己的账为准」。

### ⑥ `SCHEMA_VERSION` v2 → v3

payload 结构变了，老 v2 的点没有 `project_id`，带过滤的检索一条都命中不了 ——
**不报错，只是知识库看起来"空了"**。递增版本号让新老库用不同名字共存
（老库原样保留可回退），新库从空开始，跑一次 reindex 填充。

## 实测验证（2026-10-24）

**真实数据重灌**（8 份文档，embedding 免费）：

```
collection: enterprise_knowledge_v3_BAAI_bge-m3
向量数 0 -> 102   （应等于 chunk 合计 102）
成功 8 / 失败 0
```

**真实向量库上的隔离验证**：

```
payload 索引: ['project_id']  -> integer, points=102
[项目 33]      命中 5 条，全部 project=33
[项目 999999]  命中 0 条        ← 混合检索路径
[项目 999999]  命中 0 条        ← 纯稠密降级路径
[项目 33 / 纯稠密] 命中 5 条
```

**整条链路的隔离**（`Retriever`，`rerank=False` 所以零成本）：

```
[项目 33]     召回 20 条
[项目 999999] 召回 0 条
[漏传 project_id] TypeError ✅  Retriever.retrieve() missing 1 required keyword-only argument
```

**测试**：全量 **1181 passed**，0 failed。

**变异测试 6 项**（为了证明新测试真的在防隔离）：

| 变异 | 结果 |
|---|---|
| M5'' 纯稠密检索完全不过滤 | 捕获 ✅（3 failed） |
| M7 `upsert` 不写 `project_id` 到 payload | 捕获 ✅（14 failed） |
| M8' 给 `project_id` 加默认值 | 捕获 ✅（1 failed） |
| M9 chat 接口忽略请求里的 `project_id` | 捕获 ✅（3 failed） |
| M10 pipeline 写向量时写死 `project_id=0` | 捕获 ✅（1 failed） |
| M12 混合检索的三道过滤全部去掉 | 捕获 ✅（2 failed） |

## ⚠️ 两次「假变异」和一处测不严 —— 值得记

第一次跑变异时 **M5/M8 报告"漏网"**，查下来是**变异本身没生效**：
替换串先命中了文件里靠前的 **Protocol 定义**，而不是真正的实现类。
测试当然通过 —— 实现根本没被改。

**教训**：变异脚本断言"文本变了"是不够的，必须确认改的是
**会改变行为的那个位置**。这已经是这个项目第 N 次在变异测试上栽跟头了
（Sprint 2 的「假绿」1、2 条是同一个病）。

**一处诚实标注**：`test_other_projects_cannot_crowd_out_the_candidate_pool`
能捕获「三道过滤全去掉」，但**去掉其中一道（例如只去掉稠密 prefetch 的
filter）它仍然通过** —— 因为另一路候选仍会把本项目的内容送进来。

也就是说：**每一路 prefetch 各自过滤是纵深防御，不是可观测的正确性边界。**
正确性由最终那道 `query_filter` 兜底（纯稠密分支的过滤有单独测试钉住）。
不硬造一个"能测出单路缺失"的构造，因为那需要断言中间候选集，
等于把测试绑死在实现细节上 —— 收益只是多一个假绿的来源。

## P2 遗留欠账

| # | 事项 | 说明 |
|---|---|---|
| 1 | 会话未归属项目 | 切项目时历史还是旧的；多轮对话会串上下文。P3 |
| 2 | 删项目不清会话 | 与第 1 条同源，P3 一起补 |
| 3 | 前端没有项目切换 | 靠「默认项目」兜底，界面上看不到项目概念。P4 |
| 4 | 公共项目/邀请成员 | 明确延后，数据模型已留位置 |
| 5 | 老 v2 collection 未删 | 102 个点是可回退副本，**故意保留**（和 Sprint 5 的处理一致） |
| 6 | `:memory:` 模式下 payload 索引无效 | Qdrant 会警告；server 模式正常，已实测索引存在 |


---

# P3：会话归属项目

## 做了什么

`conversations.project_id`（非空、外键到 projects）。会话列表 / 详情 / 删除
三个接口都加了项目作用域（`?project_id=`，不传 → 默认项目）。

## 关键决策

### ① 会话必须归属**项目**，不只是用户

多轮对话靠**历史**做指代消解。不隔离的话，用户在项目 A 聊了五轮、
切到项目 B 提问，历史里还是 A 的内容 —— 模型会拿着 A 的上下文
回答 B 的问题。串得不明显，但确实会串。

### ② 三种失败一律 404：不存在 / 不是你的 / 不属于这个项目

沿用 `ConversationNotFoundError` 的既有约定。分开报会泄漏「这个 id 有效」。

### ③ 删项目连带删会话与消息，顺序是「先消息、后会话」

消息表**刻意没有级联**（Sprint 2 的决定：删会话删掉几十条消息这种事
应该显式写出来）。所以删项目时直接删会话会撞外键，必须先删消息。

`ConversationRepository.delete_by_project` 用**一条**
`DELETE ... WHERE conversation_id IN (...)` 而不是逐个会话删 ——
逐个删在会话多时是一串往返，中途失败还会留下"删了一半"的状态。

### ④ 迁移回填规则必须与 `get_default` 一致

老会话回填到「所属用户最早创建的项目」—— 和 `ProjectRepository.get_default`
的规则必须**逐字一致**，否则会出现「迁移后老会话在项目 A、但默认项目是 B」，
用户还是看不到历史。

## 实测验证

临时库上验证过「用户有多个项目时归到最早那个」；真实 MySQL 上：

```
版本 3c5d8a71e204
会话总数 37，project_id 为 NULL 的 0 条
会话的用户与项目属主不一致的 0 条
用户 30 的默认项目下列出 4 条 ✅（期望 4）
用户 32 的默认项目下列出 33 条 ✅（期望 33）
```

> 📌 第一次检查时用户 32 只列出 20 条，我一度以为丢数据 ——
> 实际是接口默认 `limit=20`。**验证脚本的断言也要考虑分页默认值**，
> 否则会把"分页"误判成"数据丢失"。

**变异测试 4 项全部被捕获**：C1 归属校验不比 project_id、C2 列表按用户查、
C3 删项目不清会话、C4 新建会话写死 project_id。

---

# P4：前端项目切换

## 做了什么

- `api/projects.js`：项目 CRUD
- `api/store.js`：当前项目状态（**localStorage 持久化**）+ 失效校正
- `AppShell`：右上角项目切换器
- `views/Projects.vue`：项目管理页（新建/重命名/删除）
- 文档库与问答页：**watch 项目变化后重新加载**
- `UploadPanel`：新增「从网址导入」区块

## 关键决策

### ① 当前项目存 localStorage，且**加载时校正**

不存的话，用户切到项目 B 后刷新页面会回到默认项目 A，他会以为「资料丢了」。

但 localStorage 里的 id 可能失效（项目被删、换了账号）。**不校正的后果**：
之后每个请求都带一个不存在的 project_id → 全部 404，
界面只显示「加载失败」，根本看不出是项目的问题。
所以 `loadProjects()` 每次都会检查 `currentId` 是否还在列表里。

### ② 切换项目时**先清空再加载**

不清的话，新项目的请求还没回来时界面上还是上一个项目的文件列表 ——
用户会以为「切了项目资料没变」，更糟的是他会照着这个列表删东西。

### ③ 切换项目必须清掉 `conversationId`

不清的话下一次提问会带着上一个项目的会话 id，后端返回 404 ——
用户看到的是「提问突然报错了」，而不是「项目切了」。

### ④ 删项目的确认文案必须写清「连带删除」

只说「确定删除吗」的话，用户会以为只删项目本身，
结果资料和对话一起没了。所以文案里明确写出文件数量和「无法恢复」。

### ⑤ 前端漏拼 project_id **不会报错**

后端把 `project_id` 设成必填是为了防「忘过滤」，但接口层允许省略
（落到默认项目，兼容老客户端）。所以前端漏拼是**静默**的 ——
表现为「切了项目还在看老资料」。因此拼参数统一收在
`documents.js` / `chat.js` 的 `scope()` 里，四个接口共用。

## 验证

`npm run build` 通过（47→48 modules）。**没有做浏览器实测** ——
这一条要如实记下来，见 P4 遗留。

---

# P5：网址抓取（校园通知）

## 做了什么

```
POST /api/v1/documents/from-url   {url, project_id?, include_attachments?}
```

新增文件：`app/rag/web.py`（抓取 + 抽取 + 适配器）、
`app/services/ingest_service.py`（落盘 + 建记录）、
`frontend/src/api/ingest.js`、`UploadPanel` 里的网址导入区。

## 关键决策

### ① 抓到的东西一律**落成文件**，再走现有 pipeline

不这么做的话就要造出第二条入库路径：切分参数、文本清洗、稀疏向量编码
全得复制一遍。两条路径必然漂移，而漂移的表现是
「上传的文件搜得到、网址抓的搜不到」—— 不报错。

落成 `.md` 之后，`process_document` 一行不改，retry / reindex 也照常可用。

### ② 适配器，而不是写死选择器

实测那个站点用 ZCMS，国内相当一批高校站点用同一套模板。
所以 `SiteAdapter` 是接口，`ZCMSAdapter` 精确抽取、`GenericAdapter` 兜底
（按「文字最多的块」猜正文）。新增站点 = 加一个适配器文件。

### ③ **SSRF 防护**（本功能唯一会造成安全事故的地方）

用户给 URL、服务器去请求 —— 不设防就能借服务器访问
`127.0.0.1`、`169.254.169.254`（云元数据，能换临时凭据）、内网后台。

`assert_url_is_safe()` 做的事：只允许 http/https、限制端口、
**解析 DNS 后逐个判断**是否属于私有/回环/链路本地/保留地址。

⚠️ 诚实标注残余风险：DNS rebinding（解析时公网、请求时内网）没防住。
彻底解决要在建连后校验对端 IP，或走独立出网代理 + 白名单。

### ④ 抽不到正文**必须报错**，绝不返回空串

返回空串会一路静默走完（0 个 chunk → status=ready），
用户看到「处理成功」但永远检索不到。Sprint 2 决策 ⑤ 同一条规矩。

## 三个实测抓到的真 bug

### 🔴 ① 详情页 URL 里没有 `/zcms/`，适配器认不出来

最初用「URL 含 `/zcms/`」判断是不是 ZCMS 站点。实测该站的 URL 形态是：

```
列表页  /szxy/xyxw/                              （不含 zcms）
分页    /zcms/catalog/19744/pc/index_2.shtml     （含 zcms）
详情页  /szxy/c/2026-09-29/538891.shtml          （不含 zcms！）
```

也就是说**真正要抓的详情页恰好没有那个标志**，全部走了通用适配器。
改成认「详情页 URL 形态」`/<栏目>/c/YYYY-MM-DD/<数字>.shtml`。
**这个错误是单元测试抓到的**（`test_zcms_url_picks_zcms_adapter`）。

### 🔴 ② 把「比赛时间」当成了「发布日期」

第一版日期正则里带了一个裸的 `时间` 选项。真实通知正文里写着
「比赛时间：2026年10月24日」，于是发布日期被解析成 2026-10-24，
而真正的发布日期是 **2026-09-29**（在正文之外的元信息区）。

这类错误**极其危险**：日期错了不报错，只会让「资料冲突时以最新为准」
的判断跟着错。修复：只认带**明确发布语义**的标签
（发布日期/发布时间/发布于……），抽不到就返回 None。

同时发现该站**同一站点不同栏目的详情页模板不一样**
（一种用 `c-right-detail__sub-title`，另一种用 `SecondList__msg`），
所以元信息区也改成按候选依次找。

### 🔴 ③ MySQL 建不了 `VARCHAR(1024)` 的索引

给 `source_url` 加索引，在真实 MySQL 上直接失败：

```
(1071, 'Specified key was too long; max key length is 3072 bytes')
```

原因：MySQL 8 + utf8mb4 索引键上限 3072 **字节**，每字符最多 4 字节
→ `VARCHAR(1024)` 需要 4096 字节。

**SQLite 没有这个限制，所以单跑 SQLite 的测试完全不会发现。**
决策：不建这个索引（前缀索引对 URL 没什么用，因为前缀几乎都一样）。

> 📌 **教训：只在 SQLite 上验证过的迁移，等于没验证。**
> 这条是 `alembic check` 在真实库上报错才暴露的。

## 顺手修掉的两个既有缺陷

### ① `&nbsp;` 穿过 `clean_text`

实测某通知页 2934 字符里有 **56 个 U+00A0（1.9%）**，清洗后一个都没少 ——
`re.sub(r"[ \t]{2,}", " ")` 匹配不到它（既不是空格也不是 tab）。

影响要说准确：**jieba 把 U+00A0 当分隔符**（实测两种写法的稀疏编码
完全一致），所以关键词检索不会坏。真正的代价是 embedding 文本混入
异常字符、引用原文出现奇怪空白。已修（`_SPACE_LIKE`），并补了测试。

### ② 表格被压成一行字

`text_content()` 会把所有单元格首尾相连。实测一个「拟录取名单」页面
（4 行 × 7 列）正文只剩 126 个字符：

```
序号姓名申请专业代码申请专业名称总成绩推荐类型拟录取意见党思彤085404...
```

现在展开成 `序号 | 姓名 | 专业代码 | …`，每行自解释，220 字符，
检索「085404 计算机技术 拟录取」才有可能命中。

⚠️ 这里有个顺序陷阱：展开表格会清空 `table` 的子节点，
所以**必须先收附件再取文本**，否则表格里的附件链接会被一起清掉。

## 实测验证（真实站点）

**三张真实页面**（无一处报错，全部抽取正确）：

| 页面 | 标题 | 发布日期 | 正文 | 附件 |
|---|---|---|---|---|
| 538891 | 数媒竞赛通知 | 2026-09-29 ✅ | 2804 | 0 |
| 539246 | 推免拟录取名单 | 2026-10-22 ✅ | 220（表格已展开） | 0 |
| 538667 | 推免申请办法及复试细则 | 2026-09-20 ✅ | 3210 | **3 个 docx** |

模板报错文本、`&nbsp;` 均已清理干净。

**完整端到端**（真实 MySQL + 真实 Qdrant + 真实 pipeline）：

```
导入 4 份资料（正文 + 3 个 docx 附件）
处理：8 + 5 + 5 + 2 = 20 个 chunk，全部写入 project=34
检索「推免生申请条件是什么」    -> 5 条，命中申请办法正文
检索「复试要准备什么设备」      -> 5 条，命中「附件2」的设备要求
[其他项目] 命中 0 条 ✅
删项目 -> 连带清理 4 份资料、20 个向量、4 个文件、0 个会话 ✅
```

**变异测试 6 项全部被捕获**：

| 变异 | 结果 |
|---|---|
| W1 SSRF 校验形同虚设 | 捕获 ✅（6 failed） |
| W2 发布日期认裸「时间」标签 | 捕获 ✅（1 failed） |
| W3 空正文静默通过 | 捕获 ✅（1 failed） |
| W4 表格压成一行 | 捕获 ✅（1 failed） |
| W5 导入不记录来源网址 | 捕获 ✅（2 failed） |
| W6 导入忽略请求的项目 | 捕获 ✅（2 failed） |

## P3/P4/P5 遗留欠账

| # | 事项 | 说明 |
|---|---|---|
| 1 | **前端没有浏览器实测** | 只验证了 `npm run build`。切换项目、删项目确认、网址导入这些交互要人眼点一遍 |
| 2 | 通知的 `published_at` 未落库 | 抽出来了但只用于日志。要做「时效性问答」需要加列 + 注入 prompt（原计划的第二步） |
| 3 | 网址导入是**单条**，没有列表页批量抓取 | 抓 117 条要手工贴 117 次。分页 + 增量同步没做 |
| 4 | 附件只支持 pdf/docx/txt/md | **xlsx 还没支持** —— 而校园通知里课表/名额/考试安排大量是 Excel |
| 5 | 相对时间不解析 | 「3月15日前」「本周五」不猜（有意），所以 `valid_until` 目前没有来源 |
| 6 | SSRF 的 DNS rebinding 残余风险 | 见 P5 决策 ③ |
| 7 | 图片里的信息不处理 | 报名二维码、截图表格 —— 明确不承诺（OCR 是另一个项目） |
| 8 | ~~类图未更新~~ | ✅ 已还：规格补了 Project / ProjectRepository / ProjectService / IngestService，重新生成后 **46 个类 / 57 条关系** |


---

# 最终验收（多租户改造整体）

## 全量测试

```
1234 passed, 0 failed
```

改造前是 1131（其中 23 个因中间件未启动而 skip）。净增约 100 个新测试，
**没有任何回归**。

## 真实环境端到端（HTTP 层，真实 MySQL + 真实 Qdrant + 真实外部站点）

| 步骤 | 结果 |
|---|---|
| 注册后自动有默认项目 | ✅ `[(35, '我的项目')]` |
| 新建第二个项目 | ✅ id=37「校园通知」 |
| **从真实网址导入** | ✅ 201，`关于组织参加2026…的通知.md`，`source_url` 已记录 |
| 项目隔离（默认 vs 新项目） | ✅ 0 份 / 1 份 |
| 越权：另一个用户访问该项目（4 个操作） | ✅ 全部 `404 PROJECT_NOT_FOUND` |
| SSRF：`169.254.169.254`（云元数据） | ✅ `400 UNSAFE_URL` |
| 删项目连带清理 | ✅ 204，项目列表回到只剩默认项目 |

## 项目自带的冒烟脚本（`scripts/smoke_e2e.py`）

```
OK  /health · 登录 · refresh（rotation）· database · /documents
OK  /conversations（20 个会话）· /admin/users 越权拦截 · /metrics
!!  前端（vite dev）  ConnectError（npm run dev 起了吗）
```

唯一失败项是**前端 dev server 没启动**，不是代码问题。

## 数据完整性

```
用户 33 / 项目 33 / 文档 8
孤儿文档 0 / 孤儿会话 0
```

（验收期间造的临时项目与测试用户已清理干净。）

## 三次迁移的最终状态

| 版本 | 内容 |
|---|---|
| `7a1c9e4b2f30` | projects 表 + documents.project_id + 联合唯一 |
| `3c5d8a71e204` | conversations.project_id |
| `8f2b6d0a93c1` | documents.source_url |

三次都在**真实 MySQL** 上跑过，`alembic check` 报「无待变更」。

## 还欠什么（整体）

| # | 事项 | 说明 |
|---|---|---|
| 1 | **前端没有浏览器实测** | 只验证了 `npm run build`。切换项目、删项目确认、网址导入这些交互要人眼点一遍 |
| 2 | `published_at` 抽出来了但没落库 | 要做「时效性问答」需要加列 + 注入 prompt（原计划的第二步） |
| 3 | 网址导入是**单条** | 抓 117 条要贴 117 次；列表页批量 + 增量同步没做 |
| 4 | **xlsx 未支持** | 校园通知里课表/名额/考试安排大量是 Excel |
| 5 | 相对时间不解析 | 「3月15日前」不猜（有意），所以 `valid_until` 没有来源 |
| 6 | SSRF 的 DNS rebinding 残余风险 | 见 P5 决策 ③ |
| 7 | 图片信息不处理 | 报名二维码、截图表格 —— 明确不承诺 |
| 8 | 公共项目 / 邀请成员 | 明确延后。数据模型已留位置（加 `project_members` 表，只改 `get_owned` 一处） |

## 这轮最值得记的三件事

**① 「逻辑隔离」的成败全在一个参数有没有默认值。**
`project_id` 在 `search()` / `retrieve()` / `upsert()` 里都是**必填关键字参数** ——
漏传直接 `TypeError`，在开发时就炸。有一条测试专门钉住这一点
（`test_search_requires_project_id`），谁给它加默认值，测试立刻失败。

**② 三次「只在 SQLite 上验证过」都差点出事。**
`VARCHAR(1024)` 建索引在 MySQL 上直接报 3072 字节超限，
SQLite 完全没有这个限制 —— **单跑 SQLite 的测试等于没测**。

**③ 变异测试又一次抓到了「测试写了但测不到东西」。**
这轮跑了 20 项变异，其中 **3 项先报"漏网"**：

- 2 项是**变异本身没生效**（替换串先命中了文件里靠前的 Protocol 定义，
  而不是真正的实现类）—— 测试当然通过，因为实现根本没被改
- 1 项是**真实的测试弱点**（只断言最终结果，测不出候选池被污染），
  重构成「另一个项目的内容占满候选名额」之后才有效

> 📌 这个坑在项目里已经出现过四次（Sprint 2 的「假绿」1、2 条，
> Sprint 3 的第 9 条，现在是第三次）。**变异脚本必须先确认改的是
> 会改变行为的那个位置**，光断言"文本变了"不够。


---

# P6：管理员模式

> 需求：管理员能改角色、禁用账号、看全局统计。**不做**跨项目读内容（要审计日志），
> **不做**公共/共享项目（明确取消）。

## 做了什么

| 能力 | 接口 |
|---|---|
| 用户列表（分页 + 搜索） | `GET /api/v1/admin/users` |
| 全局统计（只有数字） | `GET /api/v1/admin/stats` |
| 改角色 | `PATCH /api/v1/admin/users/{id}/role` |
| 启用/停用账号 | `PATCH /api/v1/admin/users/{id}/active` |

新增文件：`core/roles.py`（角色白名单 + 等级）、`services/admin_service.py`、
`schemas/admin.py`、`scripts/set_admin.py`（引导第一个管理员）、
`frontend/src/views/Admin.vue`、`api/admin.js`。

## 改造前的真实状态

**没有任何管理员**。34 个用户全是 `employee`，而唯一的那个管理接口
（`GET /admin/users`）要求 admin 权限 —— 也就是说它是**死代码**，
谁都调不了。而且没有任何改角色的入口（我全项目搜过）。

## 关键决策

### ① 角色从「任意字符串」变成白名单

改造前 `role` 是 `String(20)`，往库里写 `'Admin'`（大写）**不报错**，
只是 `require_role` 精确比较时匹配不上 → **静默失去所有权限**。
这类错误没有任何提示。

现在 `normalize_role()` 校验白名单，大小写不敏感、入库统一小写。
`'administrator'` / `'root'` 不会被"猜"成 admin —— 猜错的代价是给了
不该给的权限。

### ② 三条越权防线（管理接口能改权限，所以它自己必须更小心）

    ① 不能改自己
       界面上自己那一行最显眼，最容易点错。一次误操作把自己降级/禁用，
       就没人能管了。

    ② 目标等级必须**严格低于**操作者
       防止同级互改。两个 admin 能互相降级的话，系统会陷入
       「谁最后点得快谁说了算」。代价：admin 提上去的 admin 收不回来，
       需要 superadmin —— 这比前者严重性低得多。

    ③ 操作后必须还有可用管理员（独立兜底，不依赖前两条）

### ③ 防线③ 必须在**提交之前**检查

⚠️ 第一版写成「先 `set_role`（内部已 commit）→ 再检查还有没有管理员」。
那样 rollback 根本撤不回来 —— 系统会真的锁死，而接口仍然返回 409，
**看起来像是拦住了**。

改成 `set_role(..., commit=False)` → 检查 → 通过才 commit。
这个 bug 是写的过程中发现的，不是测试抓到的。

### ④ 「第一个管理员」用脚本，不开接口后门

注册接口不允许指定角色（否则就是永久提权入口）。
`scripts/set_admin.py` 是**只在服务器上执行**的引导路径 ——
能登进服务器跑 Python 的人本来就有数据库权限，所以它不需要鉴权。

⚠️ 用脚本而不是一条裸 SQL：裸 SQL 会绕过白名单校验（手打 `'Admin'` 就静默失权），
而脚本走同一套 `normalize_role`。

### ⑤ 统计只给数字，schema 里根本不出现内容字段

「管理员能看全局数字」和「管理员能读别人的资料」是两件事。
后者需要审计日志，已明确延后。所以 `StatsResponse` 里没有、
也不容易顺手加上任何 `filename` / `title` / `content`。

### ⑥ 停用而不是删除

停用是**可逆**的，且立即生效（`get_current_user` 每次请求查库校验
`is_active`，旧 token 下一请求就 401）。删除用户不可逆，还要连带清理
项目/文档/向量/会话 —— 停用已经能解决绝大多数诉求。

## 实测验证

**真实 HTTP 验收**（真实 MySQL + 真实服务进程）：

```
权限矩阵      普通用户 /admin/* -> 403 ；superadmin -> 200
角色规范化    传 "ADMIN" -> 200 role=admin（入库小写）
非法角色      'root' / 'administrator' / '' / '管理员' -> 400 INVALID_ROLE
改自己        -> 409 ADMIN_OPERATION_REJECTED（消息含"自己"）
admin 改 superadmin  -> 409
admin 停 superadmin  -> 409
停用          旧 token /auth/me -> 401 ；重新登录 -> 401
重新启用      登录 -> 200
分页           limit=2 -> items=2 total=37
搜索           keyword=acc_admin -> total=1
通配符转义      keyword=% -> total=0（不转义的话会匹配所有用户）
统计           {"users":{"total":37,"active":34,"by_role":{...}},
               "projects":{"total":37},"documents":{"total":9,"failed":0,"ready":9},
               "conversations":{"total":38,"messages":48}}
               ✅ 不含 filename/title/content/text
密码外泄检查   含 '$2b$': False   含 'password': False
```

**引导脚本三个分支都验过**：`--list`、幂等重设、非法角色（退出码 2）。

**变异测试 8 项全部被捕获**（4 项第一轮逃逸，修完测试后捕获）：

| 变异 | 结果 |
|---|---|
| A1 角色白名单不校验 | 捕获 ✅（6 failed） |
| A2 允许改自己 | 捕获 ✅（第一轮**漏网**，见下） |
| A3 允许同级互改 | 捕获 ✅（2 failed） |
| A4 停用写死为启用 | 捕获 ✅（1 failed） |
| A5 防线③ 不回滚 | 捕获 ✅（第一轮**漏网**，见下） |
| A6 LIKE 通配符不转义 | 捕获 ✅（1 failed） |
| A7 失败数硬编码 0 | 捕获 ✅（第一轮**漏网**，见下） |
| A8 角色不规范化 | 捕获 ✅（1 failed） |

## ⚠️ 三项「漏网」都是测试写弱了，不是代码问题

这是本轮最有价值的部分 —— 三项都是**测试看着在测、其实没测到**：

**① A2「允许改自己」漏网**
原因：防线②（目标等级必须严格低于自己）**本身也能拦住"改自己"**。
所以只断言 409 的话，把防线①整段删掉测试照样通过。
修法：断言错误消息里含「自己」—— 钉住的是**用户体验**
（"不能改自己" vs "级别不对"），而不只是"被拒了"。

**② A5「防线③不回滚」漏网**
原因：我的 `_reload()` 助手**自己先 rollback** 了，
于是"代码有没有回滚"完全看不出来。
修法：改用不 rollback 的裸查询看同一个事务里的值。

**③ A7「失败数硬编码 0」漏网**
原因：只断言了 `failed >= 0` —— 硬编码 0 当然满足。
修法：真的造 2 条 failed + 1 条 ready，断言精确值。

> 📌 这是本项目第 N 次在变异测试上抓到假绿了。
> 这次的共同点是：**断言太弱**（`>= 0`、只查状态码、用一个会
> 顺手修复状态的助手）。和 Sprint 2 的「假绿」1、2 条是同一个病。

## 顺带修掉的两个问题

### ① `InvalidRoleError` / `AdminOperationError` 一开始定义在 `core/roles.py`

项目约定是**所有业务异常集中在 `core/exceptions.py`** —— 因为
`error_handlers.py` 的 `test_every_app_error_subclass_is_registered`
靠 `inspect` 扫描那个模块。定义在别处的话**扫描不到**，
漏登记就会静默降级成 400，而那正是那个测试要防的事。
已挪回 `core/exceptions.py`（这条是测试直接抓到的）。

### ② `test_different_ip_is_not_affected` 在全量运行时间歇性失败

原因是 Redis 里的限流计数键是**跨用例共享的外部状态**：
`redis_on` fixture 只在**用例结束时**清，本用例开始到第一次请求之间
可能还残留 `rl:login:office-a` 的计数。
修法：本用例开始时**显式清一次**。

> 教训：测试依赖的外部状态（Redis 键、磁盘、时间）要「自己开始时确认干净」，
> 而不是「指望前一个用例清干净」。

## P6 遗留欠账

| # | 事项 | 说明 |
|---|---|---|
| 1 | **前端没做浏览器实测** | 只验证 `npm run build`。管理页的角色下拉、停用确认要人眼点一遍 |
| 2 | 没有审计日志 | 谁在什么时候改了谁的权限，目前只写结构化日志（`logger.info`），没有落库可查 |
| 3 | 没有删除用户 | 有意不做（不可逆 + 要连带清理）。停用已覆盖绝大多数诉求 |
| 4 | 没有重置他人密码 | 需要先设计「管理员不知道明文」的流程，硬做等于让管理员能冒充任何人 |
| 5 | 跨项目排查 | 明确延后，需要审计日志 |
| 6 | 第一个管理员仍需手工跑脚本 | 这是**有意的**（引导路径不该是接口），但要写进部署文档 |
| 7 | ~~类图未更新~~ | ✅ 已还：补了 AdminService / admin 路由 / core/roles.py，重新生成后 **48 个类 / 59 条关系** |


---

# P7：两个真实 bug（用户报告）

> 用户报告：① 点「新建项目」没有反应（无论角色）② `https://res.cupk.edu.cn/#/ic/home` 抓不了。
> 两个都不是"功能没做"，而是**设计缺陷**。

## Bug ①：`window.prompt` 被浏览器阻止 → 按钮"没反应"

### 排查过程

1. 直接调 API：`POST /api/v1/projects` → **201**，完全正常
2. 所以问题在前端。看代码：

```js
const name = window.prompt('新项目名称', '')
if (name == null) return          // ← 这里
```

### 根因

`window.prompt` / `window.confirm` 在部分浏览器、扩展、嵌入环境下会被**阻止**：

    prompt  被阻止 -> 返回 null
    confirm 被阻止 -> 返回 false

而代码写的是「null 就 return」—— 于是**完全静默地什么都不做**，
不报错、不提示。用户看到的就是"点了没反应"。

### 修复

新增 `frontend/src/api/dialog.js` + `components/ConfirmDialog.vue`：
页面内的确认/输入对话框，不依赖任何浏览器原生弹窗。

```js
const name = await promptDialog({
  title: '新建项目',
  validate: (v) => (v.trim() ? '' : '项目名不能为空'),  // 校验失败不关闭
})
if (name == null) return   // 用户取消
```

**顺手修掉同类问题**：另外 3 处 `window.confirm` 有**完全相同的失败模式**
（被阻止时返回 false，删除按钮也会"没反应"）：

| 位置 | 场景 |
|---|---|
| `Documents.vue` | 删除文档 |
| `Chat.vue` | 删除会话 |
| `Admin.vue` | 停用账号 |

全部换成共享的 `confirmDialog()`。现在项目里**没有任何**原生弹窗调用。

### 验证

用 Node 直接跑 `dialog.js` 的逻辑（项目没有前端测试框架）：

```
13 passed, 0 failed
  confirm 点确定 -> true / 取消 -> false
  prompt -> 已 trim / 取消 -> null
  校验失败时仍打开、显示错误、改正后返回新值
  并发调用时前一个按取消结束（不会永远挂着）
```

## Bug ②：SPA 页面抓不到，且**提示说错了原因**

### 排查过程

```python
body.text_content()  # -> 只有一句 noscript 提示
body 里的元素: ['body','div','noscript','script','strong']
挂载点: <div id=app></div>
```

### 根因

`https://res.cupk.edu.cn/#/ic/home` 是一个 **Vue SPA**：

- `#/ic/home` 是 **hash 路由**（`#` 后面的部分浏览器根本不发给服务器）
- 服务端返回的 HTML 只有骨架：空的 `<div id=app>` + 一堆 `<script>`
- 正文**全部由 JavaScript 在浏览器里渲染**

而抓取器只发一个 HTTP 请求、拿回 HTML，**不执行 JavaScript** ——
所以 `noscript` 被 `_DROP_TAGS` 丢掉后，正文是 **0 字符**，正确报错。

**这不是 bug，是明确的边界。** 但原来的提示是：

> 没能从这个网址提取到正文（可能是**纯图片页面**或**需要登录**）。

而真实原因是"需要执行 JS"。三种原因的**解决办法完全不同**：

| 真实原因 | 用户该怎么做 |
|---|---|
| 需要 JS 渲染 | 复制正文导入 / 上传页面里的附件 |
| 需要登录 | 换一个可公开访问的链接 |
| 纯图片/扫描件 | 本项目不支持 OCR，只能换来源 |

提示说错了，用户会把所有办法都白试一遍。

### 修复

新增 `looks_like_spa()`，两个**冗余信号**：

    ① noscript 里写了「需要 JavaScript」（Vue CLI / CRA 默认就会生成）
    ② 空挂载点 + 外部脚本（`<div id=app></div>` 无子节点 配 `<script src=…>`）

命中就给出准确提示 + 3 个可操作的办法。

**为什么不引入无头浏览器**（Playwright / Selenium）：
要装浏览器内核（几百 MB）、在服务器上跑 Chromium、处理沙箱与资源占用 ——
和项目一贯的取舍（D2：先跑通、不做边际收益低的事）冲突。
更好的做法是**把边界说清楚**，而不是让抓取器去模拟浏览器。

### 实测

```
SPA 页面      -> 422 + "这个页面的正文是用 JavaScript 渲染出来的…" + 3 个办法
普通通知页    -> 201 导入成功（正文 2804 字）
looks_like_spa(SPA)      -> True
looks_like_spa(普通页面) -> False
```

### 变异测试 5 项，其中 2 项第一轮漏网

| 变异 | 结果 |
|---|---|
| S1 noscript 信号失效 | 捕获 ✅（第一轮**漏网**，见下） |
| S1b 挂载点信号失效 | 捕获 ✅ |
| S2 SPA 检测永远 True | 捕获 ✅（3 failed） |
| S3 不检查挂载点是否为空 | 捕获 ✅（1 failed） |
| S4 提示不说 JavaScript | 捕获 ✅（2 failed） |
| S5 不要求外部脚本 | 捕获 ✅（第一轮**漏网**，见下） |

**① S1 漏网**：两个信号是**冗余**的，删掉一个另一个还能识别。
修法：加一个「只有 noscript 信号」的样本（挂载点 id 故意用
`_SPA_MOUNT_IDS` 之外的名字），让两个信号各自都有测试守着。

**② S5 漏网**：`<div id=app></div>` 空但**没有脚本**的页面被误判成 SPA。
修法：加一条「空的挂载点必须配外部脚本才算骨架」的测试，
把组合条件钉住。

> 📌 又一次印证：**冗余设计会让"删掉一个分支"的变异漏网**。
> 有冗余的地方，测试必须为每个分支各准备一个样本。

## 本轮改动文件

| 文件 | 改动 |
|---|---|
| `frontend/src/api/dialog.js` | **新增**：页面内确认/输入对话框 |
| `frontend/src/components/ConfirmDialog.vue` | **新增**：对话框组件 |
| `frontend/src/App.vue` | 挂载全局对话框 |
| `frontend/src/views/Projects.vue` | 去掉 `prompt`/`confirm`，改用共享对话框 |
| `frontend/src/views/Documents.vue` | 同上（删除文档） |
| `frontend/src/views/Chat.vue` | 同上（删除会话） |
| `frontend/src/views/Admin.vue` | 同上（停用账号） |
| `backend/app/rag/web.py` | 新增 `looks_like_spa()` + 准确的错误提示 |
| `backend/tests/test_web_ingest.py` | 新增 7 条 SPA 相关测试 |

## 你需要做的

⚠️ **前端要刷新页面**。dev server（5173）已在运行，vite 会热更新，
但新增的组件挂载在 `App.vue` 上，**建议硬刷新一次**（Ctrl+F5）确保加载新代码。

然后验证：
1. 点「新建项目」→ 应弹出**页面内**的对话框（不是浏览器原生弹窗）
2. 输入空名字点确定 → 错误显示在**框里**，不关闭
3. 删除项目 → 页面内确认框，文案含"连带删除"
4. 抓那个 SPA 网址 → 应看到"正文是用 JavaScript 渲染出来的"+ 3 个办法

## P7 遗留

| # | 事项 | 说明 |
|---|---|---|
| 1 | **前端仍无自动化测试** | 只有 Node 手写脚本验 `dialog.js`。项目没有 vitest，要补是另一件事 |
| 2 | SPA 页面仍抓不到 | 这是**有意的边界**。真要支持需无头浏览器（已说明不做的理由） |
| 3 | 没有"粘贴正文"入口 | SPA 场景最自然的替代方案，目前只能"另存为 txt 再上传" |


---

# P8：抓取到了正文却入库了导航（用户报告的第二轮）

> 用户导入一个网址后显示"导入成功"，但问答一直答不出来。
> 查库发现：**入库的正文只有 33 个字符，是页面底部的「下一篇」导航链接。**

## 现象与数据

```
文档 id=16  文件名「中国石油大学(北京)克拉玛依校区.md」
            size=93 字节  chunk_count=1  status=ready
落盘内容（全部 33 字符）：
    下一篇：
     关于使用"国家大学生就业服务平台"和网签系统的通知
```

会话里的对话记录（同一分钟）：

```
03:38:51  「文档说了什么」->「根据现有资料无法回答。参考资料中只显示了标题
                              "关于使用…的通知"，没有正文内容」
03:39:03  「比赛时间是什么」->「根据现有资料无法回答。」
03:39:14  「文档说了什么」->「你问的"文档"具体指哪一份呢？…没有可检索的资料」
```

**界面一切正常**：状态 ready、导入成功、无任何报错。这正是最危险的失败模式。

## 根因：两个启发式规则各有一个缺陷

该页面的真实结构（实测）：

| 节点 | 字符数 | 是什么 |
|---|---|---|
| `div.view-detail` | 3801 | 包着标题区 + 正文 + 下一篇 |
| **`div.detail-content`** | **3191** | **真正的正文** |
| `div.detail-title` | 129 | 标题 + 日期 + 浏览量 |
| `div.detail-name` | 26 | 纯标题 |
| `div.next-article` | 61 | 「下一篇：…」导航 |

### 缺陷 ①：`_pick_content_root` 「先命中就返回」

```python
for xpath in ("//article", "//*[contains(@class,'article')]", ...):
    nodes = doc.xpath(xpath)
    best = max(nodes, key=...)
    if best is not None and len(...) >= MIN_TEXT_CHARS:
        return best             # ← 第一个够长的就返回
```

`next-article` 的 class 也含 `"article"`，61 字符 > 阈值 30，
于是**直接返回了导航块**，3191 字符的正文根本没被看一眼。

### 缺陷 ②：`_extract_title` 只认 h1/h2 和 `<title>`

这个页面**没有 h1/h2**，而 `<title>` 只有站点名
「中国石油大学(北京)克拉玛依校区」。于是标题退化成站点名 ——
而标题会被当**文件名**，文档库里会出现一串同名文件。

## 修复

**① `_pick_content_root` 改成「先筛导航、再在所有候选里选最深」**

```python
# 1. 收集所有候选（article / class含article|content|detail / id含content）
# 2. 排除导航性质的 class/id（next/prev/nav/sidebar/related/recommend/…）
# 3. 只保留「够长」的候选
# 4. 如果某个候选的**后代也是候选**，丢掉这个祖先（后代更具体）
# 5. 在最具体的候选里选最长
```

第 4 步是关键：`view-detail` 是 `detail-content` 的祖先，
丢掉祖先就得到纯正文，**不会再混进「下一篇」导航**。

**② `_extract_title` 加一层「class/id 含 title 的元素」，且每个候选只取第一行**

标题节点里通常还包着日期和浏览量：

```
div.detail-title 的文本 = "关于举办…的通知 / 2026年10月26日 12:00 / 浏览：353 次"
```

只取第一行才拿得到干净的标题。同时排除面包屑（含 `>`）、
纯日期/纯浏览量（`_TITLE_NOISE`）。

**③ `<title>` 从「取最长段」改成「取第一段」**

站点名可能比标题长（「中国石油大学(北京)克拉玛依校区」有 16 个字），
取最长段会**稳定地选错站点名**。绝大多数站点是 `标题 - 站点名` 的顺序。

## 修复后的实测

三个真实页面（含之前正常的两个，确认没有回归）：

| 页面 | 标题 | 正文 | 日期 |
|---|---|---|---|
| 就业网通知（问题页） | `关于举办第四届全国大学生职业规划大赛校内选拔赛的通知` | **3172** 字符（原 33） | None |
| ZCMS 通知 | 正确 | 2804 字符 | 2026-09-29 |
| ZCMS 表格页 | 正确 | 220 字符（表格已展开） | 2026-10-22 |

问题页的正文末尾现在是正文的落款（「学生工作与安全保卫部 2026年10月26日」），
**不再是「下一篇：…」导航**。

## 数据修复

在用户的项目里重新导入并删掉旧记录：

```
旧 id=16  33 字符 / 1 chunk   -> 已删除（连带向量和磁盘文件）
新 id=17  3172 字符 / 7 chunks / status=ready
文件名    「关于举办第四届全国大学生职业规划大赛校内选拔赛的通知.md」
```

**检索验证**（用户之前问的四个问题，现在全部命中真实内容）：

```
「文档说了什么」        -> 0.4965  参赛材料要求…
「比赛时间是什么」      -> 0.5646  现场展示/选拔…
「职业规划大赛的主题是什么」-> 0.6360  通知正文开头…
「怎么报名」            -> 0.5908  赛事组织…
```

## 变异测试 5 项，其中 1 项第一轮漏网

| 变异 | 结果 |
|---|---|
| N1 不排除导航节点 | 捕获 ✅（第一轮**漏网**，见下） |
| N2 祖先-后代时选最长而非最深 | 捕获 ✅（2 failed） |
| N3 标题取整段而非第一行 | 捕获 ✅（2 failed） |
| N4 不从 class-title 取标题 | 捕获 ✅（1 failed） |
| N5 面包屑可当标题 | 捕获 ✅（1 failed） |

**N1 为什么漏网**：「选最长」在很多页面上**已经足够**排掉导航
（正文总比「下一篇」长）。所以只删掉「排除导航」这一步，测试全绿。

修法：加一条「**正文很短、侧栏很长**」的样本（简短停课通知 + 一堆相关推荐）。
那种页面只能靠「排除导航」兜住 —— 而这类页面是真实存在的。

> 📌 又是同一类教训：**冗余防御的地方，每个分支要各准备一个样本。**
> 这已经是这个项目里第三次了（P6 的防线①、P7 的 SPA 双信号）。

## 顺带发现的两个边界（已知取舍，不改）

**① 正文短于 30 字符（`MIN_TEXT_CHARS`）的页面抓不了**
会退化成"整个 body"，可能连导航一起入库。
这是有意取舍：**宁可拒绝，也不入库垃圾** —— 因为垃圾会让用户
"导入成功但答不出来"，比明确报错更难排查。

**② 这类站点的发布日期抽不到**
该页面日期格式是「2026年10月26日 12:00」，没有「发布日期：」前缀。
按既有设计**不猜**（猜错会静默影响"以最新为准"的判断）。

## P8 遗留

| # | 事项 | 说明 |
|---|---|---|
| 1 | 通用抽取仍是启发式 | 对结构特殊的站点可能还会选错。彻底解决要给该站点写适配器 |
| 2 | **没有"抽取出错"的兜底提醒** | 这次是"抽到了 33 字符"所以通过了长度检查。可以考虑加一条规则：正文 < 200 字符时在文档上标记"内容可能不完整" |
| 3 | 前端仍无自动化测试 | — |
