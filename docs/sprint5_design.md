# Sprint 5 设计文档：企业工程化

> 这份文档是 Sprint 5 的**施工图**。设计先定下来，再动手写代码。
>
> **⚠️ 协作方式**：按 D1（2026-10 调整）是**AI 写代码 + 讲清逻辑**，
> 所以本文档不标 `# TODO(你)`，改为每步写清 **要达成什么 / 为什么这么设计 / 怎么验证**。
> 你负责审查、实际运行验证、决定方向。
>
> **本文档里标「实测」的都是真实执行结果**；没实测过的会明确标成
> **「待验证」并给出验证命令** —— 这是 Sprint 2 的教训（照文档写完 PDF 解析器，
> 端到端一跑才发现解析器全是死代码）。

---

## 1. 目标与验收标准

**目标**：把「本地能跑」变成「能上线跑」——
外部依赖从进程内/本地文件换成真实中间件，并且**业务代码基本不动**。

**这个 Sprint 的性质与前四个不同**：前四个是"加功能"，这个是**基础设施迁移**。
迁移的价值全在**别把已有的东西弄坏**，所以本文档的重心是
「顺序」和「哪些既有行为必须故意改掉」。

**验收标准**（Sprint 5 结束时必须全部为真）：

| # | 验收项 | 验证方式 |
|---|---|---|
| 1 | `docker compose up -d` 能起来 MySQL / Redis / RabbitMQ / Qdrant 四个依赖服务 | `docker compose ps` 全部 healthy |
| 2 | 切换 `DATABASE_URL` 到 MySQL，**业务代码不改**，全量测试全绿 | `pytest` 输出 ≥ 1066 passed |
| 3 | 数据库结构由 **Alembic** 管理，`alembic upgrade head` 能从空库建出全部表 | 空 MySQL 上跑一次 |
| 4 | 文档处理由 **Celery worker** 执行，上传接口立即返回 202 | 上传后 worker 日志里能看到任务 |
| 5 | **同一 refresh token 不能重复使用**（rotation + 重放检测） | 新测试断言第二次 401 |
| 6 | 超过阈值的请求返回 **429**，且响应体格式与现有 `{code, message}` 一致 | 连打 N+1 次 |
| 7 | 限流**覆盖 `/chat?mode=agent`**（它一次问答 = N 次模型调用） | agent 模式的配额比 rag 低 |
| 8 | 已有 **5 条**"必须故意改掉"的测试被显式更新（见附 B），且 2 条"看着像要改其实不用改"的已澄清 | 逐条对照附 B |
| 9 | Qdrant 切换到 `server` 模式后检索结果与本地模式一致 | 同一问题在两种模式下 hit 相同 |
| 10 | `/metrics` 暴露关键指标（请求数、LLM 调用数、任务数） | curl 有输出 |

第 2、8 条是硬门槛。**第 8 条尤其重要**：不做的话，迁移完会有 6 条测试
"莫名其妙"失败，而排查方向会被带偏。

---

## 2. 前置验证（Step 5.0 的全部内容）

Docker 这个前置从 Sprint 0 就挂着（当时的记录是"守护进程起不来 + 沙箱拒绝 wsl.exe"）。
**在写代码前必须把它了结**，否则整个 Sprint 的容器部分都是空中楼阁。

### 2.1 本轮已完成的验证（实测）

| 检查 | 结果 | 结论 |
|---|---|---|
| Docker CLI | `29.5.3` | 已装 |
| Docker Compose | `v5.1.4` | 已装 |
| Docker Desktop | `Docker Desktop.exe` + `com.docker.backend.exe` **都存在** | 桌面版已安装 |
| `docker-desktop` WSL 发行版 | **存在**（另有 Ubuntu） | 引擎 VM 初始化过 |
| WSL | `2.6.3.0`，内核 `6.6.87.2-1`，默认版本 2 | 正常 |
| **`wsl --status` 可调用** | ✅ | ⚠️ **推翻了 Sprint 0 的结论** |
| **Docker 守护进程** | ❌ `com.docker.service` = Stopped；`npipe:////./pipe/dockerDesktopLinuxEngine` 不存在 | **没在跑** |
| `docker context ls` | 当前 context = `desktop-linux` | 配好了，只差启动 |
| 端口 6379 / 5672 / 15672 / 3306 / 6333 | **全部空闲** | 不会和已有服务冲突 |

**Step 5.0 已完成（实测，2026-10-06）**：

| 检查 | 结果 |
|---|---|
| `docker info` | `29.5.3 / linux`（**OSType=linux 是关键** —— 四个中间件都要 Linux 容器） |
| `docker run --rm hello-world` | ✅ |
| `docker compose version` | `v5.1.4` |
| Docker VM 资源 | 20 CPU / **12.4 GB** 内存（四个中间件实际约用 2~2.5 GB） |
| 磁盘 | C: 42.9 GB / D: 106.2 GB 可用（镜像约 1.5 GB） |
| WSL | `Ubuntu` + `docker-desktop` 均 Running |
| **Docker Desktop 自启** | ⚠️ **`AutoStart = False`** —— 重启电脑后不会自己起来（见 5.4 的 restart 策略） |

**Step 5.0 的通过标准已达成（实测，2026-10-06）** —— `docker compose up -d` 四个服务全部 healthy，
并且**用真实协议交互**确认了可用性（不是只看容器状态）：

| 服务 | 容器状态 | 端口 | 真实协议验证 |
|---|---|---|---|
| MySQL | healthy | 3306 | 握手包版本 `8.4.11`；**`character_set_database = utf8mb4`**（这条是重点，漏了中文会变问号）；库 `enterprise_copilot` 已建 |
| Redis | healthy | 6379 | `SET`→`+OK`、`GET`→`ok`、`DEL`→`:1`（读**写**都验了，不只是 PING） |
| RabbitMQ | healthy | 5672 / 15672 | 发 AMQP 协议头后收到帧类型 **1 = Connection.Start** |
| Qdrant | healthy | 6333 / 6334 | HTTP 200，版本 `1.19.2` |

⚠️ **一个验证方法上的坑（实测踩到）**：`Get-NetTCPConnection -LocalPort <port> -State Listen`
在 Docker Desktop / WSL2 的端口转发下**一律报"未监听"**，而实际上服务完全可达
（同一时刻 Qdrant 的 HTTP 请求是成功的）。**别用这个命令判断中间件是否就绪** ——
要判断就连一次（或用 `docker compose ps` 的 Health 列）。

> 与之配套的一条纪律：**"服务起来了"和"服务能用了"是两件事。**
> 容器 `Started` 只说明进程起了；MySQL 要十几秒才接受连接，
> 而"连不上"和"连上了但库还没建好"是完全不同的故障。
> 所以上面用的是**协议级探测**（握手包 / PING / AMQP 帧 / HTTP 响应），不是端口扫描。

**⚠️ 需要更正 PROJECT_NOTES 的一条记录**：Sprint 0 把 Docker 起不来归因于
"沙箱拒绝调用 `wsl.exe`（E_ACCESSDENIED）"。实测现在 `wsl --status` **能正常调用**，
所以那部分是**沙箱造成的假象，不是环境问题**。
真实情况是：**Docker 装好了、也初始化过了，只是桌面应用没启动。**

> 这一条的教训值得记：**在受限环境里得出的"环境不可用"结论，换环境后必须重新验证。**
> 否则一个假象会当成事实，挡住后面几个月的工作。

### 2.2 Step 5.0 要做的事

```powershell
# 1) 启动 Docker Desktop（需要你点一下；首次可能弹协议/UAC）
Start-Process "C:\Program Files\Docker\Docker\Docker Desktop.exe"

# 2) 等它就绪 —— 下面这条会阻塞到守护进程可用
docker info --format "{{.ServerVersion}} / {{.OSType}}"

# 3) 最简验证
docker run --rm hello-world

# 4) 确认 compose 能编排
docker compose version
```

**通过标准**：`docker info` 打出 ServerVersion（而不是
`failed to connect to the docker API ... The system cannot find the file specified`）。

⚠️ 启动 Docker Desktop 是**你**的操作（要接受协议、可能弹 UAC），我在命令行里
看不到它的 GUI。启动完成后告诉我，我接着跑 2/3/4 步。

### 2.3 如果 Docker 起不来：退路方案（D2 模式的又一次应用）

**不要因为 Docker 卡住就停整个 Sprint。** D2 决策本来就是「本地版 → 生产版」，
照搬这个模式，把 Sprint 5 拆成两半：

| 部分 | 是否依赖 Docker | Docker 不可用时 |
|---|---|---|
| Redis 限流 / refresh 黑名单 | 依赖（Redis 服务） | **本地跑 Redis**？Windows 上没有官方原生版，需要 WSL 里装 —— 那又回到 Docker/WSL 问题 |
| Celery 异步任务 | 依赖（RabbitMQ 或 Redis 作 broker） | Celery **可以**用 SQLite/文件作 broker（`filesystem://`），能跑通链路但只适合验证 |
| MySQL 迁移 + Alembic | 依赖（MySQL 服务） | **MySQL 有 Windows 原生安装包**，可以不用容器 |
| Qdrant server 模式 | 依赖容器（也可用二进制） | Qdrant 有 Windows 二进制 |
| `/metrics` 指标 | **不依赖** | 先做这个 |

**结论**：真起不来时，优先级是
`Alembic（不依赖容器，先把迁移基线立起来）` →
`/metrics` → `本地 MySQL` → 其余等 Docker。

⚠️ 但**先别急着走退路** —— 现在的证据（装好了、VM 有、WSL 通）
强烈指向"Docker 只是没启动"，值得先花 5 分钟确认。

---

## 3. 迁移顺序与依赖关系

```
                     ┌─────────────────────────────────┐
   Step 5.0          │  Docker 守护进程可用             │
   前置              └───────────────┬─────────────────┘
                                     │
              ┌──────────────────────┼──────────────────────┐
              ▼                      ▼                      ▼
      ┌───────────────┐      ┌───────────────┐     ┌───────────────┐
      │ Redis 容器     │      │ RabbitMQ 容器  │     │ Qdrant 容器    │
      └───────┬───────┘      └───────┬───────┘     └───────┬───────┘
              │                      │                     │
     ┌────────┼────────┐             │                     │
     ▼        ▼        ▼             ▼                     ▼
 ┌───────┐┌───────┐┌────────┐  ┌───────────┐        ┌──────────────┐
 │ 限流   ││refresh││Celery  │  │ Celery    │        │ QDRANT_MODE  │
 │       ││黑名单  ││result  │◄─│ broker    │        │ = server     │
 └───────┘└───────┘└────────┘  └───────────┘        └──────────────┘
                                     │
                                     ▼
                            ┌───────────────────┐
                            │ Celery worker      │
                            │ （文档处理搬过去）  │
                            └───────────────────┘

  独立线（不依赖别的步骤，可以并行）：
      Step 5.1 Alembic 基线 ──→ Step 5.6 MySQL 迁移
      Step 5.9 /metrics
```

### 为什么是这个顺序

| 顺序 | 步骤 | 理由 |
|---|---|---|
| 5.0 | Docker 验证 | 后面 5 步都依赖它 |
| 5.1 | **Alembic 基线** | **不依赖容器**，可以先做；而且 MySQL 迁移必须先有 Alembic，否则无从下手 |
| 5.2 | Redis 接入 + 缓存取舍 | Celery 的 result backend 要用它；限流也要用 |
| 5.3 | 限流（含 refresh 黑名单/rotation） | 只依赖 Redis；而且它是"补齐 Sprint 1 的欠账"，越早越好 |
| 5.4 | Celery + RabbitMQ | 依赖 Redis（result backend）；改的是已有的 `process_document` 入口 |
| 5.5 | Qdrant 换 server 模式 | 独立，改动最小（只换配置），适合当"迁移练习"的第一步 |
| 5.6 | **MySQL 迁移** | **放最后**：它牵动的测试最多（时区、外键、JSON 列、`create_all` 失效），要在前面几层都稳定时做 |
| 5.7 | 可观测性（/metrics） | 可与任何步骤并行 |
| 5.8 | 收尾（更新文档与类图） | — |

**⚠️ 为什么 MySQL 必须放最后**：它是唯一会**同时**影响
「全量 1066 条测试 + 真实数据搬迁 + Alembic 历史」的一步。
把它和 Redis/Celery 混在一起做，一旦测试红了根本分不清是哪件事造成的
（Sprint 4 Step 4.6 已经验证过这个教训：抽公共层和加新功能必须分开跑）。

---

## 4. 核心设计决策

### 4.1 D5-1：Docker 只是"没启动"，但要有退路

见第 2 节。**决策**：先花 5 分钟确认（证据充分），失败再走 2.3 的退路。
**不因为一个未验证的假设就改整个 Sprint 的范围。**

### 4.2 D5-2：容器化的边界 —— Sprint 5 只容器化**中间件**，不容器化应用

路线图把 Docker 拆成两处：Sprint 5 是"Redis/RabbitMQ/Celery"，
Sprint 6 才是"Docker 部署"。所以：

| 进容器 | 不进容器（本 Sprint） |
|---|---|
| MySQL / Redis / RabbitMQ / Qdrant | FastAPI 应用、Celery worker、前端 |

理由：
1. **应用容器化会引入"改代码 → 重建镜像"的循环**，在本 Sprint 只会拖慢迭代
2. 应用容器化要处理的东西（多阶段构建、非 root 用户、健康检查、配置注入）
   是 Sprint 6「部署」的主题，混做会让两边都不完整
3. 中间件容器化是**纯收益**：本机不用装 MySQL/Redis，且与生产一致

> 但 Celery worker 在本 Sprint 是**本机进程**（`celery -A app.tasks worker`），
> 到 Sprint 6 再进容器。这不影响任何设计 —— 它本来就不该依赖运行位置。

### 4.3 D5-3：Redis 只做三件明确的事，不做"万能缓存"

引入 Redis 后最容易失控的是"看到什么就缓存什么"。**先冻结用途**：

| 用途 | 数据结构 | key 形如 | 为什么必须用 Redis |
|---|---|---|---|
| **refresh token 黑名单** | SET / STRING(TTL) | `jwt:blacklist:<jti>` | 无状态 JWT 无法主动吊销 —— 这是 Sprint 1 明确的欠账 |
| **限流计数** | 计数器 + TTL | `rl:<scope>:<id>:<window>` | 要跨 worker 共享；进程内 dict 在多进程下失效 |
| **Celery result backend** | Celery 自管 | `celery-task-meta-*` | 任务状态要能被别的进程读 |

**明确不做**（本 Sprint）：

- ❌ **不缓存检索结果**。理由：文档更新/删除后必须失效，而失效策略出错的
  表现是"用户看到已经不存在的资料"——**这种错误比慢几秒严重得多**。
  检索确实贵（rerank 付费），但它有**更安全的省法**：评测数据已经证明
  rerank 只该在小候选集上跑（20 → 5）。要省也是先调 `RETRIEVAL_TOP_K`，
  不是加一层会撒谎的缓存。
- ❌ 不缓存文档列表、不缓存会话（会话状态本来就该以数据库为准）
- ❌ 不用 Redis 做"分布式锁"（本项目没有并发写同一文档的场景）

> **原则**：**缓存只能加速，不能改变事实来源。** 任何"Redis 里没有就查库、
> 有就直接返回"的地方，都要先回答"库里的数据变了怎么办"。

### 4.4 D5-4：限流放在**依赖层**，且必须区分维度

**放在哪一层**：

| 方案 | 取舍 |
|---|---|
| Nginx / 网关 | 本项目没有网关（Sprint 6 才进容器），现在加是空转 |
| **FastAPI 依赖 / 中间件（选它）** | 能拿到 `current_user`，可以按用户限；测试里也能直接打 |
| 每个端点自己写 | 必然漏 —— 加端点的人不会记得限流 |

**⚠️ 但不能用一个全局中间件**：登录接口那时候还没有 `current_user`，
只能按 IP 限；业务接口按 IP 限会误伤同一出口 IP 的整个办公室。
所以：**分两类限流器**，用同一个 Redis 实现。

| 限流器 | 维度 | 阈值（可配） | 备注 |
|---|---|---|---|
| `login_rate_limit` | **IP** | 5 次/分钟 | PROJECT_NOTES 决策里已经写的就是这个数；同时缓解登录时间侧信道 |
| `chat_rate_limit` | **用户** | rag 30 次/分钟 | — |
| `agent_rate_limit` | **用户** | **10 次/分钟** | ⚠️ 见 D5-5 |

**响应规范**：`429` + `Retry-After` 头 + 体与现有错误格式一致：

```json
{"code": "RATE_LIMITED", "message": "请求过于频繁，请 42 秒后重试"}
```

⚠️ **必须复用 `{code, message}` 格式**：现有前端与 `error_handlers.py` 都按这个形状解析，
新写一种格式会让前端在限流时显示"未知错误"。

### 4.5 D5-5：限流的额度要按"模型调用次数"算，不是"请求次数"

这是本 Sprint **最容易被忽略**的一条：

```
一次 rag 问答   = 1 次 LLM + 1 次 rerank
一次 agent 问答 = 2~6 次 LLM + 每次检索 1 次 rerank
```

也就是说，**同一个"1 次请求"的额度，agent 模式可能烧掉 6 倍的额度**。
Sprint 4 的实测数据可以直接引用：agent 那组问题的 **平均耗时 11.4 秒**、
**11 次工具调用 / 10 题**，贵得直观。

**决策**：给 agent 端点单独的、明显更低的配额（10 vs 30 次/分钟），
并且在 `429` 的 message 里提示"可以改用 RAG 模式"。

> 更精细的做法是按 token 数计费限流，但那需要先把 LLM 用量落库
> （`rag/llm.py` 现在只记日志）。**明确不在本 Sprint 做**，记为 Sprint 6 的
> 「用量统计」的一部分。

### 4.6 D5-6：refresh token rotation —— **故意改掉**既有行为

PROJECT_NOTES 决策 2 写得很清楚：当前**刻意不做 rotation**，因为
"没有服务端状态时 rotation 并不更安全"（旧 token 无法作废）。
**现在有 Redis 了，这个前提消失**，所以要真正实现：

```
刷新时：
  1. 校验 refresh token 签名与类型（已有逻辑，复用 load_user_from_token）
  2. 查 Redis：该 jti 是否已被用过（重放）
       - 是 → 判定为 token 被窃取：**吊销该用户整个 token 家族**（jti 前缀按 user 归组）
             并让本次请求 401
       - 否 → 把它加入黑名单（TTL = 该 token 的剩余有效期）
  3. 签发新的 access + refresh（新 jti）
```

**⚠️ 重放的响应必须与其余失败**逐字节一致**。**

`tests/test_auth_refresh.py:299` 那条测试断言"四种失败场景的响应逐字节一致"
（理由同登录接口：响应有差异就等于泄漏"这个 token 格式对/签名对/账号存在"）。
重放是**第五种**失败场景 —— 如果给它单独的错误消息（比如
"检测到 token 重放，已吊销"），就会：
1. 直接让那条测试失败；
2. **更重要的是**：等于告诉攻击者"这个 token 曾经有效"，正是那条测试想防的事。

所以：**重放 → 401 + 与其余失败完全相同的响应体**。吊销家族这件事**只进日志**，
不体现在响应里（与"用户不存在 vs 密码错误"返回同一种响应是同一个原则）。

**⚠️ 必须显式改掉的测试**（不是"意外失败"）：

| 文件:行 | 测试 | 当前锁定的行为 | 怎么改 |
|---|---|---|---|
| `tests/test_auth_refresh.py:123` | `test_refresh_response_has_no_refresh_token` | 刷新响应**不含** refresh_token | **反转**：rotation 后响应**必须带新的 refresh_token** —— 否则客户端第一次刷新后就再也没有可用凭证了。它的 docstring 里已经写了"真正的 rotation 需要 Redis（Sprint 5）" |
| `tests/test_auth_refresh.py:139` | `test_same_refresh_token_can_be_reused` | 同一 refresh token **可重复**换发 | **反转**：第二次应当 401。原 docstring 已经预先写明"Sprint 5 应故意改掉" |
| `tests/test_auth_refresh.py:299` | `test_all_refresh_failures_return_identical_response` | 四种失败响应逐个字节相同 | **扩展**：把"重放"加为第五种，并断言仍然逐字节一致（这条**约束设计**，见上） |

**⚠️ TTL 必须等于 token 的剩余有效期，不能写死 7 天**：
写死的话，一个还剩 1 天过期的 token 会在黑名单里多占 6 天；
更要紧的是**黑名单本身的语义会错**（"已用过"应当是"在它还有效的期间内不可再用"）。

**⚠️ 顺带把 `/logout` 做了**：PROJECT_NOTES 决策 3 说过"无状态 JWT 无法主动失效，
硬做一个只返回 200 的 `/logout` 是假装实现了功能"。现在有了黑名单，
`/logout` 可以**真的**把当前 access token 的 jti 拉黑（TTL = 它的剩余有效期）。
这是 Sprint 1 欠账的正面偿还。

### 4.7 D5-7：Celery 的任务边界与幂等

**接缝已经预留好了**：`documents.py` 两处 `background_tasks.add_task(process_document, doc.id)`，
以及 `pipeline.process_document(document_id)` 这个只收 id 的入口
（PROJECT_NOTES 记过理由：「Sprint 5 换 Celery 后任务在独立进程，
根本不存在请求 session」，所以入口只能传 id）。

```
改前：background_tasks.add_task(process_document, doc.id)      ← 请求进程内跑
改后：process_document_task.delay(doc.id)                       ← 丢给 worker
```

**四个必须定的点**：

| 点 | 决策 | 理由 |
|---|---|---|
| **幂等** | 靠"先删除该文档的旧向量再写入"（`pipeline` 已经是这个顺序） | Celery 的 `acks_late` 下任务可能被执行两次；幂等是重试的前提 |
| **重试** | `autoretry_for=(Exception,)` + 指数退避 + 最多 3 次；**但 `DocumentParseError` 不重试** | 文件本身坏了，重试 3 次只是浪费 3 次 CPU；这一条要显式排除 |
| **任务状态** | **不另建 tasks 表** —— 业务状态仍以 `documents.status` 为唯一事实来源；重试次数/异常栈放 Celery 的 result backend | 另建一张表就是**两个事实来源**，迟早不一致；而"业务上这份文档走到哪一步"只有状态机说了算 |
| **超时** | `soft_time_limit` 按最大的文档估算（当前最大 102 chunk 的语料跑完约 40 秒，给 300 秒） | 卡死的任务会一直占着 worker |

**⚠️ `worker` 与 API 的数据库连接是分开的**：worker 是独立进程，
它用自己创建的 `AsyncSessionLocal`（`pipeline` 里已经是这样）。
不要在任务里复用任何请求级对象 —— 那个 session 早就关了。

### 4.8 D5-8：Alembic 基线怎么建（既有数据的现实）

现状（实测）：

- `alembic==1.14.0` 在 `requirements.txt` 里，但**根本没有 `alembic.ini` 或 `alembic/` 目录**
- 数据库是 `create_all` 建的（`db.py` 的 `init_db`），**只创建不存在的表、不改已有表**
- Sprint 4 加 `messages.tool_calls` 是**手工 `ALTER TABLE`** 做的
- 库里有真实数据：33 用户 / 8 文档 / 4 会话 / 10 消息 / 33 员工 / 148 请假

> ⚠️ **本节已按实测修正**（Step 5.1 做完之后）。原来写的"对现有开发库生成基线"
> 是**错的** —— 理由见下面第 1 条。

**决策：以"当前模型定义"为基线，对着一个空库生成。**

```powershell
# ★ 关键：指向一个"不存在的库文件"，也就是空库
$env:DATABASE_URL="sqlite+aiosqlite:///./data/baseline_tmp.db"
alembic revision --autogenerate -m "baseline: Sprint 0-4 schema"
# 人工审（见下），然后对已有数据的库只打标、不执行：
Remove-Item Env:\DATABASE_URL; Remove-Item data\baseline_tmp.db
alembic stamp head
```

**⚠️ 三条必须人工审的地方**：

1. **⭐ 必须对着空库生成，不能对现有库生成。**
   这是我原方案里最实质的错误：现有库和模型**本来就一致**，
   所以 autogenerate 出来的是一份**空迁移** —— 它在空库上
   **什么表都建不出来**，直接违反"空库能 upgrade head"这条验收标准。
   （对现有库跑 `--autogenerate` 得到的通常是"没有变更"，
   很容易被误读成"很好，结构已经一致了"。）

2. **autogenerate 对自定义类型不生成 import。**
   `AwareDateTime` 会被渲染成 `app.core.db.AwareDateTime(...)` 却没有
   `import app.core.db` → `upgrade` 直接 `NameError`。
   统一改成 `sa.DateTime(timezone=True)`（DDL 一致），
   理由是**迁移应当是冻结的快照、不依赖会演进的应用代码**。

3. **它不是万能的**：不检测约束改名、不检测数据迁移；
   对 SQLite 的 ALTER 支持极差（`env.py` 里开了 `render_as_batch=True` 绕过）。
   每次生成迁移都要人工过一遍。

**为什么不在 MySQL 上生成基线**：基线的意义是"记录我们已经有的结构"，
而那份结构此刻在 SQLite 上。在 MySQL 上生成会得到一份"目标结构"，
两者混在一起就分不清"我们有什么"和"我们要什么"了。

**✅ 验证手段（比"迁移能跑通"强得多）**：`alembic check` ——
它把库的实际结构与模型逐列比对，输出"无待执行变更"才说明两边真的一致。
实测它在**空库**和**现有库**上都返回了"无待执行变更"，
后者**独立证明了 Sprint 4 那次手工 `ALTER TABLE` 加 `tool_calls` 加对了**
（类型与可空性都对，因为开了 `compare_type=True`）。

### 4.9 D5-9：MySQL 迁移要处理的具体差异

`AwareDateTime` 已经解决了最大的坑（时区在 SQLite/MySQL 上读回来会丢，
`core/db.py` 里那个 TypeDecorator 的 `impl` 就是 `DateTime(timezone=True)`，
**DDL 完全不变**，所以迁移时不用动它）。剩下的：

| # | 差异 | 处理 |
|---|---|---|
| 1 | **字符集**。MySQL 默认 `latin1` 在某些版本上仍存在 | `DATABASE_URL` 带 `?charset=utf8mb4`，且建库时 `CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci`。**这一步漏了的话中文会变问号，而且只在写入时才暴露** |
| 2 | **JSON 列** | MySQL 有原生 `JSON`；SQLAlchemy 的 `JSON` 会映射过去。但见第 3 条 |
| 3 | ⚠️ **`JSON` 列的 `None` 语义**（Sprint 4 发现的欠账） | SQLAlchemy 默认 `none_as_null=False`：Python `None` 存成 **JSON 的 `null` 字面量**而不是 SQL NULL。SQLite 上表现为文本 `'null'`，**MySQL 上表现为 JSON null**。ORM 读写正常，但原生 SQL / 导出会看到非 NULL，`WHERE col IS NULL` 查不到。**建议在迁移前统一修掉**（改 `JSON(none_as_null=True)`，DDL 不变）并对历史数据做一次规范化 —— 在 SQLite 上做比在 MySQL 上做容易得多 |
| 4 | 外键强制 | MySQL **默认强制**，SQLite 默认不强制（靠 `enable_sqlite_foreign_keys` 显式打开）。现有测试引擎已经打开了，所以**行为一致**——这正是当初那么做的理由 |
| 5 | `sqlite+aiosqlite` → `mysql+aiomysql` | 需要新增 `aiomysql` 依赖；`_build_engine()` 里的分支已经写好（`settings.is_sqlite` 判断），**只改 `.env`** |
| 6 | 布尔类型 | SQLite 存 INTEGER，MySQL 有 `BOOLEAN`（实为 `TINYINT(1)`）。SQLAlchemy 会处理，但**数据搬迁时要确认 `is_active` 没被反转** |
| 7 | 索引长度 | `utf8mb4` 下 `VARCHAR(255)` 的索引占 1020 字节，InnoDB 单列索引上限 3072 字节 —— 现有字段都不超，但这是**加字段时要记住的约束** |
| 8 | 数据搬迁 | 见下 |

**数据搬迁（而不是"重建一遍"）**：库里 148 条请假记录 + 33 份员工档案是
**演示数据、不是真实数据**，但 8 份文档和它们的 checksum 值得保留
（重建的话 embedding 要重跑，虽然免费但没必要）。**决策**：
写一个一次性脚本，按**表依赖顺序**（`users → employees/leave_requests/documents/conversations → messages`）用 SQLAlchemy 读 SQLite、写 MySQL。
⚠️ 不要用 `mysqldump` 之类的导出工具 —— 它会把 SQLite 的方言细节带过去。

### 4.10 D5-10：Qdrant 换 server 模式 —— 顺便解决一个反复咬人的约束

设计上早就预留了（`settings.QDRANT_MODE = local | server`，
`QdrantVectorStore.__init__` 里两个分支都有测试）。Sprint 5 要做的只是
`QDRANT_MODE=server` + `QDRANT_URL`。

**但这一条有个巨大的附带收益**：`local` 模式**同一个存储目录只允许一个 client** ——
这个约束在 Sprint 4 里咬了我们三次：
跑测试要隔离目录、跑 `reindex.py` 必须先停后端、评测要另起服务时撞锁 500。
换成 `server` 模式后**这些全都不存在了**。

⚠️ 代价：换过去以后，`tests/conftest.py` 里那个 `isolate_qdrant` fixture
（"把向量库路径指向临时目录"）就**失去意义**了。不动它也不会出错（只是白设一个没用的路径），
但**测试会开始碰真实向量库** —— 这正是那个 fixture 的注释里最担心的
（"万一测试里写了什么破坏性操作，真实数据就没了"）。
**所以必须同时改**：测试改为连一个**独立的测试 collection**（如
`enterprise_knowledge_v2_..._test`），而不是靠路径隔离。

### 4.11 D5-11：可观测性先做 metrics，tracing 明确延后

路线图列了 "Prometheus/Grafana监控 + OpenTelemetry链路追踪"。**本 Sprint 只做前一半**：

| 做 | 不做 | 理由 |
|---|---|---|
| `/metrics` 暴露 Prometheus 指标 | Grafana 面板 | 指标端点是**数据来源**，面板是展示；没有数据源的面板是空的 |
| 计数器：HTTP 请求数（按路径/状态码）、LLM 调用数与 token、rerank 调用数、Celery 任务数、限流拒绝数 | OpenTelemetry tracing | 结构化日志（structlog + request_id）已经能做**单请求**的链路串联；tracing 解决的是**跨服务**串联，而本项目此刻只有一个服务。等 Sprint 6 拆出 worker 容器后再做才有意义 |

**⚠️ 指标里必须包含"钱的那几个"**：LLM 调用数、rerank 调用数。
项目已经两次因为"没意识到在花钱"被咬（Sprint 3 把余额跑空、
Sprint 5 的评测被限流打断）——**指标是把"花钱"变可见的最直接手段**。

### 4.12 D5-12：Celery 之外的"错误重试"要一起定

路线图把"错误重试"单列了一条。除了 Celery 的任务重试（D5-7），
还有**调用上游模型**时的重试，这是两码事：

| 上游 | 要不要重试 | 理由 |
|---|---|---|
| embedding | **要**（Sprint 4 实测：密集调用会触发限流 502，隔几秒自己就好） | 幂等、便宜、失败代价是整篇文档处理失败 |
| rerank | **要**（同上） | 幂等 |
| LLM（对话） | **不要自动重试** | ① 贵 ② 不幂等（同样的输入不保证同样的输出）③ 用户已经等了几秒，再重试一次体验更糟；应该**直接报错让用户决定** |

⚠️ 重试必须有**抖动（jitter）**：固定间隔重试会让一批同时失败的任务
在同一时刻再次涌向已经过载的上游（惊群）。指数退避 + 随机抖动是标准做法。

---

## 5. 配置与目录变化

### 5.1 新增配置文件

```
docker-compose.yml          ← 只编排中间件（D5-2）
.env.example                ← 补上新增配置项的样例（.env 本身不入库）
backend/alembic.ini
backend/alembic/
├── env.py                  ← 要接上 Base.metadata 与 settings.resolved_database_url
├── script.py.mako
└── versions/
    └── xxxx_baseline.py
backend/app/tasks/
├── __init__.py             ← 现在是空的
├── celery_app.py           ← Celery 实例 + 配置
└── document_tasks.py       ← process_document_task
backend/scripts/
└── migrate_sqlite_to_mysql.py   ← 一次性数据搬迁
```

### 5.2 新增依赖（`requirements.txt`）

```
# --- 基础设施（Sprint 5）---
redis==5.x                 # 异步客户端；限流/黑名单/result backend
celery==5.x                # 异步任务
aiomysql==0.2.x            # MySQL 异步驱动（Sprint 5 之前是 SQLite/aiosqlite）
# 指标
prometheus-client==0.2x
# Alembic 已在（1.14.0），但以前从没初始化过
```

⚠️ **版本号要在 Step 5.0 用真实安装确认**（照 Sprint 4 Step 4.1 的做法：
先 `pip install --dry-run` 看解析结果，再真装）。**不要照抄这里的 `5.x`** ——
Sprint 4 的教训是"教程里的版本组合在真实解析下会连带升级别的包"
（`langchain-openai` 强制把 `openai` 从 1.59 升到 3.x）。

### 5.3 新增配置项（`app/core/config.py`）

```python
# Redis
REDIS_URL: str = "redis://127.0.0.1:6379/0"
REDIS_ENABLED: bool = False        # 默认关：不装 Redis 也能跑（D2 的本地版）

# 限流
RATE_LIMIT_LOGIN_PER_MINUTE: int = 5      # 按 IP
RATE_LIMIT_CHAT_PER_MINUTE: int = 30      # 按用户
RATE_LIMIT_AGENT_PER_MINUTE: int = 10     # 按用户；agent 贵得多（D5-5）

# Celery
CELERY_BROKER_URL: str = "amqp://guest:guest@127.0.0.1:5672//"
CELERY_RESULT_BACKEND: str = "redis://127.0.0.1:6379/1"
CELERY_TASK_MAX_RETRIES: int = 3
CELERY_TASK_SOFT_TIME_LIMIT: int = 300

# Qdrant server 模式
QDRANT_MODE: Literal["local", "server"] = "local"   # 已有
QDRANT_URL: str = "http://127.0.0.1:6333"           # 已有，server 模式用
```

**⚠️ `REDIS_ENABLED` 默认 `False` 是有意的**：它让"没起 Redis 也能跑测试"
成立，符合 D2「先本地跑通」。但**限流在关闭时必须是"放行"而不是"崩溃"** ——
而且要在启动日志里**明确警告**（"限流已禁用"），否则会出现
"线上忘了开 Redis，等于完全没有限流"这种最糟的情况。

**启动自检要加一条**：`APP_ENV == "prod"` 且 `REDIS_ENABLED=False` → **启动失败**。
（对齐现有的 `validate_for_startup`：JWT 用默认密钥也拒绝启动。）

### 5.4 `docker-compose.yml` 草案

```yaml
services:
  mysql:
    image: mysql:8.4
    environment:
      MYSQL_ROOT_PASSWORD: root
      MYSQL_DATABASE: enterprise_copilot
      MYSQL_USER: copilot
      MYSQL_PASSWORD: copilot
    command: --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci
    ports: ["3306:3306"]
    volumes: ["mysql_data:/var/lib/mysql"]
    healthcheck:
      test: ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1", "-uroot", "-proot"]
      interval: 5s
      retries: 20

  redis:
    image: redis:7-alpine
    ports: ["6379:6379"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      retries: 20

  rabbitmq:
    image: rabbitmq:3-management-alpine
    ports: ["5672:5672", "15672:15672"]     # 15672 = 管理界面
    healthcheck:
      test: ["CMD", "rabbitmq-diagnostics", "-q", "ping"]
      interval: 10s
      retries: 20

  qdrant:
    image: qdrant/qdrant:latest
    ports: ["6333:6333", "6334:6334"]
    volumes: ["qdrant_data:/qdrant/storage"]
    healthcheck:
      test: ["CMD-SHELL", "bash -c ':> /dev/tcp/127.0.0.1/6333' || exit 1"]
      interval: 5s
      retries: 20

volumes:
  mysql_data:
  qdrant_data:
```

**⚠️ 每条都带 healthcheck 是有意的**：`depends_on` 默认只等"容器启动"，
不等"服务可用"。MySQL 启动要十几秒，Celery worker 会在它可用之前就开始连 ——
表现是"任务偶发失败"，而且**重启一次就好了**（最难查的那类）。
要用 `depends_on: {mysql: {condition: service_healthy}}`。

**⚠️ 每条都带 `restart: unless-stopped`，这不是习惯性写法**：
实测 Docker Desktop 的 `AutoStart = False` —— **重启电脑后它不会自己起来**。
带 restart 策略的话，你下次手动启动 Docker Desktop 时四个容器会自动恢复，
不用再 `up -d` 一次。**两个设置要配套理解**：不自启 + 有 restart 策略 =
"你启动 Docker，服务就回来"，而不是"以为在跑、其实早停了"。

**⚠️ Redis 开了 AOF 持久化（`--appendonly yes`）**：黑名单丢了会导致
"已经用过的 refresh token 又能用了" —— 这是**安全问题**，不该因为重启就消失。

**⚠️ 端口映射到宿主机是有意的**：方便本机直接跑 `uvicorn` / `pytest`
（D5-2 决定了应用不进容器）。生产环境应改成不映射。

---

## 6. 分步实现指南

> 每步写清：**改哪里 / 要达成什么 / 怎么验证**。一次只做一步，跑通再往下。

### Step 5.0 — Docker 验证（前置）✅ **已完成（2026-10-06）**

见第 2 节。**通过标准**：`docker run --rm hello-world` 成功 +
`docker compose ps` 四个服务全部 healthy + 宿主机能以**真实协议**连上四个服务。

实测结果见第 2 节末的表格。Docker Desktop 的 `AutoStart=False` 已反映到
`docker-compose.yml` 的 `restart: unless-stopped`。

**遇到的坑**：`Get-NetTCPConnection` 判断端口在不在听 —— 在 WSL2 端口转发下不适用，
四个服务全报"未监听"但实际都可达（见第 2 节的⚠️）。

**容器管理**：`docker compose down` 停掉（保留数据卷）；`docker compose down -v`
会**连数据一起删**（MySQL 里的东西会没）。

### Step 5.1 — Alembic 基线 ✅ **已完成（实测，2026-10-08）**

**改哪里**：`backend/alembic.ini`、`backend/alembic/env.py`、
`backend/alembic/versions/44da52d56f12_baseline_sprint_0_4_schema.py`、
`backend/alembic/README`（写成真正可用的说明）

**要达成**：空库能 `alembic upgrade head` 建出全部 6 张表；现有库 `stamp head` 后
不影响任何行为。

#### 实测结果

| 验证项 | 结果 |
|---|---|
| 空库 `alembic upgrade head` | ✅ 建出 6 张业务表 + `alembic_version` |
| 空库 `alembic check` | ✅ **No new upgrade operations detected** |
| 现有库 `alembic stamp head` | ✅ 版本标记为 `44da52d56f12`；**数据一行没少**（33/8/36/42/33/148 与 stamp 前逐项一致） |
| 现有库 `alembic check` | ✅ **No new upgrade operations detected** |
| 全量测试 | ✅ **1066 passed**（`create_all` 仍留给测试用，未被影响） |
| 基线内容 | 6 个 `create_table` + 14 个索引；`down_revision = None` |

**`alembic check` 是这一步最有价值的工具，而且它带来一个"额外收获"**：
在真实库上跑它得到"无待执行变更"，等于**独立验证了 Sprint 4 那次手工
`ALTER TABLE ... ADD COLUMN tool_calls` 加对了** —— 列的类型、可空性
（开了 `compare_type=True`）都与模型一致。
（这比"测试全绿"更有说服力：测试用的是 `create_all` 建的新库，
根本不经过那条手工 ALTER 的路径。）

#### ⚠️ 我原来这节的写法是错的（做了才知道）

**原方案**："对**现有开发库**生成基线（它会比对 metadata 与真实库）"。
**这是错的**：库和模型本来就一致，autogenerate 出来的是一份**空迁移** ——
它在空库上**什么表都建不出来**，直接违反本步自己的验收标准 3。

**正确做法**：基线必须对着**空库**生成。

```powershell
# 1) 指向一个不存在的库文件（= 空库），生成基线
$env:DATABASE_URL="sqlite+aiosqlite:///./data/baseline_tmp.db"
..\.venv\Scripts\python.exe -m alembic revision --autogenerate -m "baseline: Sprint 0-4 schema"
# 2) ★ 人工审一遍（见下面两条陷阱）
# 3) 清掉临时库
Remove-Item Env:\DATABASE_URL; Remove-Item data\baseline_tmp.db

# 4) 空库验证：能建出全部表
$env:DATABASE_URL="sqlite+aiosqlite:///./data/alembic_smoke.db"
..\.venv\Scripts\python.exe -m alembic upgrade head
..\.venv\Scripts\python.exe -m alembic check     # 期望：无待执行变更

# 5) 已有数据的库：stamp（不是 upgrade！upgrade 会报 "table already exists"）
Remove-Item Env:\DATABASE_URL
..\.venv\Scripts\python.exe -m alembic stamp head
..\.venv\Scripts\python.exe -m alembic check
```

#### 陷阱 1：`env.py` 必须 `import app.models`，否则生成"删除所有表"

不 import 的话 `Base.metadata` 是**空的**，autogenerate 会生成
"删掉全部表"的迁移，而且看起来完全正常。
（`core/db.py::init_db` 的注释记着同一个坑。）
本步的 `env.py` 里写了 `import app.models  # noqa: F401` 并注明"别删"。

#### 陷阱 2：`alembic.ini` 必须保持纯 ASCII（实测被咬）

Alembic 用 `encoding="locale"` 读它（`alembic/util/compat.py`），
在 zh-CN Windows 上就是 **GBK**。我在里面写了中文注释，于是：

```
UnicodeDecodeError: 'gbk' codec can't decode byte 0x80 in position 2462
```

报错指向 `configparser`，**完全看不出是"注释里有中文"导致的**。
这和项目里记过的"PowerShell 按 GBK 读 UTF-8 源码"是同一类问题的又一次出现 ——
只是这次发生在 Alembic 内部。

**修法不是改编码，而是让该文件保持 ASCII**（换一台 locale 不同的机器也不会坏）。
中文说明写在 `env.py` 和 `alembic/README` 里（按 UTF-8 读）。

#### 陷阱 3：autogenerate 对自定义类型**不生成 import**

本项目所有时间列都用 `AwareDateTime`（`core/db.py` 的 TypeDecorator），
autogenerate 把它渲染成：

```python
sa.Column('created_at', app.core.db.AwareDateTime(timezone=True), nullable=False),
```

**却没有生成 `import app.core.db`** —— 直接 `upgrade` 会
`NameError: name 'app' is not defined`。

**改成 `sa.DateTime(timezone=True)`**（DDL 与原来完全一致，
因为 `AwareDateTime.impl` 就是 `DateTime(timezone=True)`）。

**为什么不干脆补一行 import**：迁移文件应当是**冻结的快照**，
不该依赖会演进的应用代码。引用 `AwareDateTime` 意味着"将来谁改了那个类的
`impl`，这条历史迁移的含义就被悄悄改了" —— 而这种改动**不会报错**，
只会在某个新环境上建出不一样的表。

⚠️ **每次 autogenerate 后都要检查这一点。**

#### 决策：`create_all` 暂时保留（两个建表来源是有意的过渡状态）

`tests/conftest.py` 就是靠 `Base.metadata.create_all` 建表的，
删掉会让 1066 条测试全红。所以现在：

| 场景 | 建表方式 |
|---|---|
| 测试 / 本地临时库 | `create_all`（快，够用） |
| 正式迁移 | Alembic |

⚠️ **两者会漂移**：`create_all` 用模型，Alembic 用冻结的迁移文件。
改了模型却忘了生成迁移，就会"测试全绿但迁移建出的表不一样"。
**用 `alembic check` 定期检查**。何时让测试也走 Alembic，留给 Step 5.6 决定。

#### 一个无害的副作用（如实记录）

跑 `alembic check` 会在目标库里**创建 `alembic_version` 空表**
（Alembic 读版本号前会确保该表存在）。我的第一次 `check` 就在真实开发库里
建了这张空表。**不影响任何数据**，而且我们本来就要 stamp 它。
但要知道：**`alembic check` 不是只读操作。**

### Step 5.2 — Redis 接入（含缓存取舍）✅ **已完成（实测，2026-10-08）**

**改哪里**：`app/core/redis.py`（新）、`app/core/config.py`、`app/main.py`、
`backend/.env.example`、`requirements.txt`（新增 `redis==6.4.0`）、
`tests/test_redis_client.py`（新 14 条）、**`tests/test_lifespan.py`（新 3 条）**

**要达成**：一个 `get_redis()` 单例 + `REDIS_ENABLED=False` 时全部降级为放行。
**这一步不加任何业务功能** —— 只把"连得上、关得掉、关掉不影响"验证清楚。

#### 实测结果

| 验证项 | 结果 |
|---|---|
| Redis 客户端测试 | ✅ **14 passed**（含与真实 Redis 容器的往返：SET/GET/TTL/INCR） |
| lifespan 测试 | ✅ **3 passed**（新增文件，见下） |
| 变异测试 | ✅ **9 / 9 全部被断言捕获** |
| 全量回归 | ✅ **1086 passed**（1066 + 20 条新增：14 Redis + 3 lifespan + 3 配置），零回归 |
| 依赖解析 | `redis>=5,<7` → 6.4.0，**单包、无连带升级** |

#### 三条契约（Step 5.3 起都依赖）

1. **未启用返回 `None`**，不是抛异常、也不是"空实现"。
   空实现会让调用方省掉判断，于是"我以为 Redis 是开着的"**永远不会暴露**。
2. **降级方向是"放行 + 记日志"**，不是崩溃 —— 但**必须留痕**：
   启动时打警告；`APP_ENV=prod` + 未启用则**拒绝启动**（已加进 `validate_for_startup`）。
3. **惰性连接**：建客户端不发命令（连不上也不炸），失败发生在第一次命令。

#### 发现 ①：`aclose()` 关掉的到底是什么 —— 我的测试先错了

写测试时我断言"关闭后再用旧客户端应当报错"。**测试失败了，而代码是对的**：

```
redis-py 的 aclose() → release 当前连接 → disconnect() 连接池
  → 遍历池中每个连接调 connection.disconnect() → 关闭 socket
  → 但**不把连接对象从列表里移除**，池仍可按需重建连接
```

所以旧客户端再发命令会**成功**（自动重连），这是它的正常设计、不是泄漏。
**"关没关掉"不能用"再 ping 一次会不会报错"判断** —— 要看连接对象自己的
`is_connected`（= 底层 socket 是否断开）。实测：

```
ping 之后:   is_connected=True   _writer=True
aclose 之后: is_connected=False  _writer=False     ← socket 确实断了
```

**顺带**：`from_url()` 建出的客户端 `auto_close_connection_pool` 恰好是 `True`，
所以单写 `aclose()` 也能关掉池 —— 但这个默认值随版本变过（`from_url` 里那段
deprecation 处理就是证据）。所以代码里**显式传 `close_connection_pool=True`**：
不把"关闭是否生效"托付给第三方库的默认值。

> 这条的教训值得单独记：**测试失败时，先怀疑测试的假设，再怀疑代码。**
> 我这次差点去"修"一个完全正确的实现。

#### 发现 ②：当年那次"close_* 从没被调用"的事故，根因是**没有测试跑过 lifespan**

`main.py` 里记着那次事故的后果（Qdrant 目录锁不释放 + httpx 连接池泄漏）。
但它的**根因**一直没被处理：**所有测试都用 httpx 的 ASGITransport，
而它不执行 lifespan** —— 于是"关闭钩子被删掉/改名/漏加"可以完全无声地
通过全部 1066 条测试。

所以本步新增 `tests/test_lifespan.py`，并**故意把 `close_redis` 也写进
`CLOSE_HOOKS` 清单**（新增资源时必须同步加进去，否则这个缺口会重新出现）：

| 测试 | 锁定的性质 |
|---|---|
| `test_shutdown_calls_every_close_hook` | 7 个 close 钩子**每一个**都被调用 |
| `test_database_is_closed_last` | `close_db` 必须是**最后一个**（注释里写明的顺序约定） |
| `test_redis_is_closed_before_database` | 新增的 Redis 也必须排在数据库之前 |

⚠️ 测试里替换掉了 `init_db` 与 `validate_for_startup`：真实 lifespan 的
`init_db()` 会往**开发者的 `data/app.db`** 跑 `create_all`。
测试不该碰真实数据 —— 与 conftest 里隔离向量库是同一个理由。

⚠️ lifespan 是 `@asynccontextmanager` 装饰过的，测试里要用 `async with`
（进入 = 启动，退出 = 关闭）。直接 `__anext__()` 会报
`_AsyncGeneratorContextManager has no attribute '__anext__'` —— 实测踩到。

#### 发现 ③：`CELERY_RESULT_BACKEND` 和我们的 key 撞在同一个 db

配置里原本 `CELERY_RESULT_BACKEND = redis://127.0.0.1:6379/0`，
而我给限流/黑名单用的 `REDIS_URL` 也是 **db 0**。

**后果**：一次 `FLUSHDB`（清限流计数是很正常的运维动作）会**同时清掉所有
异步任务的结果** —— 表现是"任务明明跑完了，状态却查不到"，排查起来会绕很远。

已改成 Celery 用 **db 1**（`TASK_BACKEND=background` 时它还没被用到，
所以这是个零风险的改动）。config、`.env.example` 里都注明了理由。

⚠️ **一个容易漏掉的地方**：改 `config.py` 里的默认值**不等于**改掉了运行时的值 ——
`backend/.env` 里显式写了 `CELERY_RESULT_BACKEND=...6379/0`，**它会覆盖默认值**。
实测就是这么发现的：改完默认值后打印运行时配置，仍然是 `/0`。
所以 `.env`（本地配置，被 gitignore）也要一起改。**这类"改了默认值却没生效"
的问题不会报错，只会让你以为改好了。**

为此加了 3 条配置测试（`tests/test_config.py`），其中
`test_celery_result_backend_uses_a_separate_redis_db` 直接锁住"分 db"这个决定，
防止将来有人"顺手统一一下"把它们改回同一个 db。

#### 决策回顾：缓存只加速，不改变事实来源

D5-3 冻结的三个用途（黑名单 / 限流计数 / Celery result backend）**一个都没扩张**。
本步**没有**引入任何缓存，理由已在 D5-3 写明：
检索结果缓存失效策略出错会让用户看到**已经删除的资料**，
比慢几秒严重得多；要省应该先调 `RETRIEVAL_TOP_K`。

### Step 5.3 — 限流 + refresh rotation + `/logout`

> **分两半做**（下半部分 ⬜ 未开始）。这不是拖延，是本步自己的顺序要求：
> 限流和 rotation 混在一次改动里的话，测试红了分不清是
> "限流把我自己限住了"还是"rotation 逻辑错了"。

#### 5.3a 限流 ✅ **已完成（实测，2026-10-08）**

**改哪里**：`app/core/rate_limit.py`（新）、`app/api/deps.py`、
`app/api/v1/auth.py`、`app/api/v1/chat.py`（两个问答端点）、
`app/core/exceptions.py`（新增 `RateLimitExceededError`）、
`app/core/error_handlers.py`（429 + `Retry-After`）、`app/core/config.py`（三个配额）

**实测结果**

| 验证项 | 结果 |
|---|---|
| 限流测试 | ✅ **19 passed**（`tests/test_rate_limit.py`） |
| 变异测试 | ✅ **12 / 12 全部被捕获** |
| 认证/问答回归 | ✅ **160 passed**（登录/刷新/RBAC/会话/流式） |
| 全量回归 | ✅ **1105 passed**（1086 + 19 条新增），零回归 |
| **外部调用** | ✅ **0 次**（siliconflow / deepseek / qdrant 各 0，见下面发现 ①） |

**落地的东西**

| 项 | 值 | 维度 |
|---|---|---|
| 登录 | 5 次/分钟 | **IP**（此时还没有登录用户） |
| rag 问答 | 30 次/分钟 | **用户** |
| agent 问答 | **10 次/分钟** | **用户**（贵 6 倍） |

- 算法是**固定窗口计数器**（`SET key 0 EX w NX` + `INCR`），
  并在注释里**诚实写了它的弱点**：窗口边界上最多能放过 2 倍配额。
  要精确到边界应该在外层网关做。
- 429 带 `Retry-After` 头；agent 被限时消息里给**出路**（"可改用 RAG 模式"）。
- 限流挂在**依赖**阶段（`dependencies=[Depends(...)]`），
  所以在任何检索/模型调用**之前**就拦住了 —— 被限的请求一分钱不花
  （有一条测试用"会让检索爆炸的假实现"证明了这一点）。

#### 发现 ①：⚠️ **我的第一版限流测试在花钱**

第一版里那几个打 `/chat` 的用例**真的调到了**真实链路：
embedding → Qdrant 检索 → **rerank（付费）** → **LLM（付费）**。
日志里能看到真实的 `POST https://api.siliconflow.cn`，
而且因为跨用例的事件循环已关闭，还会偶发 502 —— 那种"时好时坏"
正是"测试依赖了外部服务"的典型症状。

**修法**：加 `cheap_pipeline` fixture，把 `get_llm` / `get_vector_store` /
`get_embedder` / `get_reranker` 和 agent 的模型全部换成假实现
（复用 `test_chat_agent_api.py` 里那一套，不重复抄）。

**并且做了验证而不是假设**：跑一遍测试并统计日志里的外部请求 ——

```
siliconflow 出现次数: 0
deepseek   出现次数: 0
qdrant     出现次数: 0
```

**教训（值得记进规矩）**：*凡是会调用付费端点的测试，必须先把那条链路替换掉。*
限流测试关心的是"第 N+1 次有没有被拦住"，与答案是什么毫无关系。

#### 发现 ②：`X-Forwarded-For` 默认**不能信** —— 信了等于没限流

这是本步最重要的一条安全决策。

如果无条件相信 `X-Forwarded-For`，攻击者每次登录都换一个
`X-Forwarded-For: 1.2.3.<随机>`，就被当成来自不同 IP ——
5 次/分钟的配额**完全失效**，而代码看起来"实现了限流"。

所以：默认**只认 TCP 对端地址**（`request.client.host`），
只有明确部署了可信代理时才设 `TRUST_PROXY_HEADERS=true`（默认 False）。
有一条测试专门锁住这个：伪造 6 次 XFF，第 6 次**仍然必须**是 429。

#### 发现 ③：变异测试抓到一个**假绿**，而根因是我自己的兜底逻辑

变异"把 `SET` 的 `ex=` 参数去掉"（= 计数键没有 TTL，那个身份会被**永久**限流）
竟然**没有被捕获**，19 条测试全过。

原因：实现里还有一道防御性兜底（发现 `ttl < 0` 就补上过期时间），
把变异造成的后果**补救**了 —— 所以"键有 TTL"这个性质依然成立，
测试通过是**正确的**，这个变异实际上是**等价变异**。

但我要的性质比"有 TTL"更精确：**TTL 应当是创建时就带的**，
兜底只该是安全网、不该变成常规路径（否则每次请求都多一次往返 + 一条警告）。

**修法**：额外断言**没有触发兜底那条警告**（`caplog`）。
于是变异被捕获，而断言本身是有意义的。

> 这条的通用启示：**变异没被捕获时，先问"这是等价变异，还是测试不够精确"。**
> 等价变异应该被识别并记录，而不是硬造一条测试去抓它；
> 而"性质成立但机制退化了"这种情况，值得把机制也断言上。

#### 发现 ④：两个实现细节上的坑

**`chat_rate_limit` 必须定义在 `get_current_user` 之后。**
它在函数签名里用 `Depends(get_current_user)`，而默认参数**在定义时求值** ——
放在前面直接 `NameError: name 'get_current_user' is not defined`（实测踩到）。

**`dependencies=[...]` 挂在路由上，不挂在函数上。**
所以 `chat.dependencies` 是空的，得去 `app.routes` 里查 `APIRoute.dependencies`
才能确认挂上了（我第一版检查方式错了，误以为没生效）。

#### 发现 ⑤：`REDIS_ENABLED` 默认 False 救了整个测试套件

整份测试套件都从**同一个（虚拟）IP** 登录。如果限流在测试里默认生效，
1000+ 条测试会在第 6 次登录时集体 429 —— 而且是"看起来像限流写错了"的失败。

默认关闭（D2）让这件事没有发生：**加完整套限流，160 条认证/问答测试零改动通过。**

而限流测试自己则靠两件事避免互相干扰：每个用例用**独立的 IP / 用户名**，
并在前后清掉 `rl:*` 计数键（不清的话会"单独跑通过、一起跑就失败"）。

#### 5.3b refresh rotation + `/logout` ✅ **已完成（实测，2026-10-08）**

**改哪里**：`app/core/security.py`（token 加 `jti` / `iat`）、
`app/core/token_store.py`（新）、`app/api/deps.py`（吊销检查）、
`app/api/v1/auth.py`（rotation + `/logout`）、`app/schemas/token.py`

**实测结果**：`test_auth_rotation.py`（8 条）+ `test_auth_refresh.py`（18 条）
共 **26 passed / 10.77s**；全量 **1113 passed**（零回归）。
按新约定**未做变异测试**。

**两个键**

| 键 | 用途 | TTL |
|---|---|---|
| `jwt:blacklist:{jti}` | 单个 token 作废（`/logout`、已用过的 refresh） | **该 token 的剩余有效期** |
| `jwt:revoked_at:{user_id}` | 家族吊销：拒绝 `iat <= 该时间` 的 token | refresh 有效期同长 |

**关键设计点**

1. **`/logout` 必须同时吊销 refresh 家族。** 只拉黑 access token 的话，
   客户端拿手里的 refresh 一刷新就又是一条好 access token —— **登出等于没登出**。
   代价是"登出所有设备"的语义（另一台设备也会失效），已写进接口 docstring。
2. **重放的响应与其余失败逐字节一致**（复用 `deps.unauthorized`）。
   给它单独的消息不仅破坏一致性测试，更等于告诉攻击者"这个 token 曾经有效"。
3. **比较用 `<=` 而非 `<`**：`iat` 是秒级的，吊销与签发同秒时 `<` 会漏掉。
   代价是同秒内重新登录也会被判已吊销 → 所以**登录成功时清掉吊销标记**。
   有一条测试专门守这个（`test_relogin_works_after_logout`）。
4. **旧格式 token 的过渡**：Sprint 5 之前签发的 token 没有 `jti`/`iat`，
   而它们最长还有 7 天有效期。`token_jti` / `token_issued_at` 缺字段时
   返回 `None` → 按"无法吊销"处理，而不是崩掉。

**踩到的两个坑**

- **打开 Redis 会连带打开登录限流**（同一个开关），而本文件每个用例都要登录、
  全套测试又都来自同一个虚拟 IP → 第 6 次登录被自己的 429 打回（实测 2 条失败）。
  修法：fixture 里把 `RATE_LIMIT_LOGIN_PER_MINUTE` 调高（本文件不测限流）。
  **这就是 5.3a 里预判的"限流的测试把自己限住"，换个文件又踩了一次。**
- **"TTL 跟着剩余有效期走"这条最初写错了断言**：刚签发的 refresh 剩余期
  **恰好等于**默认 7 天，所以看 TTL 分不出"跟着剩余期"还是"写死 7 天"。
  改用**只剩 90 秒**的 token 来验证（为此给 `create_refresh_token` 加了
  可选的 `expires_delta`，与 `create_access_token` 对齐）。

**⚠️ 故意改掉的既有测试**（这是本步的"必须做"，不是回归）

| 原测试 | 改成 | 为什么 |
|---|---|---|
| `test_refresh_response_has_no_refresh_token` | `test_refresh_returns_a_new_refresh_token`（**断言反转**） | rotation 后必须回传新的，否则客户端第一次刷新后没有可用凭证 |
| `test_same_refresh_token_can_be_reused` | `test_same_refresh_token_can_be_reused_when_redis_disabled`（**改名 + 说明这是降级行为**） | Redis 关闭时吊销是 no-op，行为确实不变 —— 但要说清这是**降级**而非设计目标 |
| `test_all_refresh_failures_return_identical_response` | **未改** | 它只测 4 种失败，重放那种的"逐字节一致"在新文件里验证（需要 Redis 打开才能制造重放） |

> 实测发现：第 2 条在默认配置（Redis 关）下**本来就会通过** ——
> 所以"必须故意改掉"的清单要按**配置**区分，不能只看"行为变了没有"。

### Step 5.4 — Celery + RabbitMQ ✅ **已完成（实测，2026-10-09）**

**改哪里**：`app/tasks/celery_app.py`（新）、`app/tasks/document_tasks.py`（新）、
`app/api/v1/documents.py`（新增统一派发助手 + 两处调用点）、
`app/core/exceptions.py`（`TaskEnqueueError` → 503）、`requirements.txt`（celery 5.6.3）

**要达成**：上传接口仍在**入库后立刻返回**，但处理交给 worker。

#### 实测结果

| 验证项 | 结果 |
|---|---|
| 任务测试 | ✅ **6 passed**（`tests/test_celery_tasks.py`，压缩后按新约定） |
| 既有上传/重试测试 | ✅ **26 passed 零改动**（默认 `background` 模式行为完全不变） |
| **端到端** | ✅ 真起 worker：`documents.process` 注册成功、连上 RabbitMQ、结果回 Redis db1 |
| **真实处理一份文档** | ✅ 解析 → embedding（免费）→ **先删旧向量** → upsert 3 条 → 成功，**4.4 秒** |
| **连续两个任务** | ✅ 都成功（验证了常驻事件循环，见下） |
| **幂等性** | ✅ 重处理两份文档后**向量总数仍是 102**（"先删后写"真的生效） |
| 全量回归 | ✅ **1119 passed**（1113 + 6 条新增），零回归 |

#### 任务只是一层壳（这是本步最重要的设计）

`process_document_task` 只做三件事：收 id → 调 `pipeline.process_document(id)` → 返回可序列化 dict。
处理逻辑**一行都没搬过来**。收益：

1. 既有的 26 条上传测试零改动通过
2. 新测试**不用起 broker** 就能验证任务行为（6 条里 4 条是纯进程内）
3. 将来换任务框架只改这一个文件

#### ⚠️ 坑 1：事件循环 —— "第一个成功、第二个全失败"

`process_document` 是 async，而 Celery 任务同步，所以得自己跑循环。
**不能每次 `asyncio.run()`**：`process_document` 用的是模块级 `AsyncSessionLocal`
（绑定全局 async engine），而 async engine 连接池的内部锁**跟事件循环绑定** ——
第一个任务跑完后那个循环就关了，第二个会报 `Event loop is closed`。

**表现极有迷惑性：第一个任务永远成功。**（与限流那个"第一个永远成功"的坑同类）

修法：为每个 worker 进程维护一个**常驻事件循环**。
实测已端到端验证：连派两个任务都成功。

#### ⚠️ 坑 2：坏文件不该重试（`dont_autoretry_for`）

`autoretry_for=(Exception,)` 配合 `retry_backoff=True` + `retry_jitter=True`
拿到指数退避 + 抖动（**抖动不是可选的**：固定间隔会让一批失败任务同时
再打已经过载的上游，把"重试"变成第二波攻击）。

但"文件本身坏了"重试 3 次只是白烧 3 次 CPU。排除它需要
`dont_autoretry_for=(DocumentParseError,)` —— **实测确认** Celery 会先匹配它
（`celery/app/autoretry.py` 的 line 45 早于 line 47）。

写这条测试时踩了个小坑：假 `retry` 抛的哨兵异常**必须定义在模块级**，
定义在测试函数内部的话 Celery 序列化不了，会把结果包成
`UnpickleableExceptionWrapper`，于是 `isinstance` 断言失败——而重试其实已经发生了。

#### 设计决策（对齐 D5-7）

| 点 | 决策 | 理由 |
|---|---|---|
| 幂等 | 靠"先删该文档的旧向量再写入" | `acks_late` 下 worker 崩溃会让任务重新入队，可能执行两次 |
| 任务状态 | **不另建 tasks 表** | 业务状态以 `documents.status` 为唯一事实来源；另建表就是两个事实来源 |
| `task_acks_late` | 开 | worker 崩溃时任务重新入队而不是丢失 |
| `worker_prefetch_multiplier=1` | 设 1 | 默认 4 会让长任务（几十秒）在队列里白等，空闲 worker 拿不到活 |
| `task_soft_time_limit` | 300 秒 | 卡死的任务会一直占着 worker |

#### 入队失败：503 + 文档置 failed（**不能假装成功**）

broker 不可用时 `delay()` 抛异常。两个错误做法都被明确排除了：

- 变成 **500**：听起来是"我们的代码有 bug"，实际是依赖服务不可用，排查方向被带偏
- **假装成功**：最危险 —— 文档永远停在 `pending`，用户以为在处理，
  而**没有任何地方会报错**

所以：返回 503（`TASK_ENQUEUE_FAILED`）+ 把文档置为 `failed` 并写入原因。
有一条测试完整覆盖（断状态码、code、以及**数据库里的状态确实变了**）。

#### 已知限制

- **Windows 上必须 `-P solo`**（默认 prefork 池在 Windows 有已知问题）。
  这是本机开发的限制，Sprint 6 进容器（Linux）后可用默认池。
- worker 的日志里 INFO 级别显示成 `WARNING/MainProcess` —— 因为 structlog 写 stderr 而
  Celery 按 stderr 给行打标。**只是显示问题**，不影响功能，没去修。
⚠️ **Windows 上 Celery 的 prefork 池有已知问题**，用 `-P solo` 或 `-P threads`。
这是**本机开发**的限制（Sprint 6 进容器后是 Linux，用默认 prefork 即可）。

### Step 5.5 — Qdrant 换 server 模式 ✅ **已完成（实测，2026-10-09）**

**改哪里**：`backend/.env`（`QDRANT_MODE=server`）、
`tests/conftest.py`（隔离方式从"路径"改成"collection"，见 D5-10）

**要达成**：检索结果与 local 模式**一致**。

#### 实测结果

| 验证项 | 结果 |
|---|---|
| 重新灌库 | ✅ 容器里 **0 → 102**，8 份文档全 OK |
| **检索结果一致性** | ✅ 两个 store 各 102 点；3 个查询的 **top-5 完全一致**（连分数都一致） |
| 相关测试 | ✅ **164 passed**（vector_store / retriever / pipeline / documents / crud / source_refs） |
| **容器停掉时** | ✅ **122 passed** —— 测试**不依赖** Qdrant 容器（`store` fixture 用的是 `:memory:`） |
| 全量回归 | ✅ **1119 passed**，零回归（本条不新增测试 —— 换模式不产生新行为） |

#### 验证方式：**不用跑付费评测**

原计划写的是"两种模式各跑一次 `run_eval.py`"（会触发付费 rerank）。
实际改用**更便宜也更直接**的做法：同一份 embedding、同一份数据，
只切换 `QDRANT_MODE` 构造两个 store，**dense 检索**对比 top-5。

    local : enterprise_knowledge_v2_BAAI_bge-m3   102 点
    server: enterprise_knowledge_v2_BAAI_bge-m3   102 点

    '年假天数怎么算'   命中一致=True   前 3 条 [(3,0),(3,1),(3,2)] 分数 [0.6449, 0.6364, 0.6083]
    '报销需要哪些材料' 命中一致=True   前 3 条 [(4,2),(4,0),(4,3)] 分数 [0.6796, 0.6756, 0.638]
    '加班有调休吗'     命中一致=True   前 3 条 [(5,2),(5,0),(5,1)] 分数 [0.6992, 0.675, 0.665]

**embedding 免费、跳过 rerank** → 这次对照验证**零成本**。
（要证明的是"两种模式拿到同一批数据、同一套索引、同样的结果"，
不需要经过 rerank —— rerank 只是对候选重新排序，两种模式用的是同一个 reranker。）

#### 第一个收益：**不用停任何东西**

换之前：`reindex.py` 必须先停后端（本地模式同一存储目录只允许一个 client），
这个约束在 Sprint 2/3/4 一共咬了三次（测试要隔离目录、评测起服务撞锁 500）。

换之后：**直接跑 reindex，全程没停任何服务**。约束消失。

#### conftest：路径隔离 → **collection 隔离**（这一步不做就是隐患）

`server` 模式下**路径不再有意义**（存储服务端管），
只留原来的路径隔离等于什么都没做 —— 测试会直接读写**真实的 collection**。
而测试里会按 `document_id` 删向量（id 就是 1/2/3 这些真实文档的 id），
真数据会被删掉。所以 fixture 改成同时做两条隔离：

| 隔离 | 作用 |
|---|---|
| `QDRANT_PATH` → 临时目录 | local 模式下避免抢锁（保留） |
| `QDRANT_COLLECTION` → `*_test` | **server 模式下避免碰真实数据**（新增） |

⚠️ 代价：server 模式下会在真实 Qdrant 里建一个 `*_test` collection。
名字明确、业务读不到，**故意不自动删除**（删除要异步 client，
会给 session 级 sync fixture 引入一堆复杂度，收益只是少一个空 collection）。

#### 遗留

- `backend/data/qdrant`（本地模式的存储目录）现在**不再被使用**。
  里面的 102 个点还在，没删 —— 要清理的话由你决定（它是一份可回退的副本）。
- 容器停掉时测试仍能通过，所以**开发/CI 不强制要求起 Qdrant**；
  但**跑应用**必须起（`QDRANT_MODE=server` 会连 `QDRANT_URL`）。

### Step 5.6 — MySQL 迁移 ✅ **已完成（实测，2026-10-09）**

**改哪里**：`backend/.env`、`requirements.txt`（`aiomysql==0.3.2`）、
`app/core/db.py`（`pool_pre_ping`，见发现 ②）、
`app/models/conversation.py`（`JSON(none_as_null=True)`）、
`scripts/normalize_json_nulls.py`（新）、`scripts/migrate_sqlite_to_mysql.py`（新）、
`scripts/check_mysql.py`（新）

#### 实测结果

| 验证项 | 结果 |
|---|---|
| JSON null 规范化 | ✅ 37 行文本 `'null'` → SQL NULL；**空数组 `[]` 19 行保住** |
| 数据搬迁 | ✅ 6 张表逐表行数一致（33/8/36/33/42/148） |
| MySQL 专项检查 | ✅ **14 / 14**（`scripts/check_mysql.py`） |
| Alembic（MySQL 上） | ✅ `stamp` 基线；`check` → No new upgrade operations detected |
| 全量测试 | ✅ **1119 passed** |
| 已迁移数据完好 | ✅ 中文未损（"财务部" 6 人）、原生 JSON 函数可用 |

#### ⚠️ 方法论的坑：**全量测试证明不了 MySQL**

`tests/conftest.py` 的 `client` fixture 把 `get_db` 覆盖成了**内存 SQLite** ——
所以"1119 passed"这个结论**换不换数据库都会成立**。如果只看它，
迁移可能完全是错的却依然全绿。**这是个很容易自我欺骗的地方。**

所以另写了 `scripts/check_mysql.py`，专门验证**两种数据库的差异点**（14 项）：

```
✓ 库字符集是 utf8mb4            ✓ 写 aware 读回来仍是 aware（时区没丢）
✓ 时间数值一致（没漂移）          ✓ naive datetime 被拒绝（StatementError）
✓ JSON 列表往返                 ✓ 空数组与 None 不混淆
✓ None 存成真正的 SQL NULL      ✓ 原生 JSON 函数可用（JSON_LENGTH）
✓ 外键被强制（IntegrityError）   ✓ 中文往返无损
✓ 长文本无损（8100 字符）         ✓ 已迁移数据可读
✓ 迁移后的中文未被损坏            （共 14 项，全过）
```

#### 发现 ①：JSON 列的 `None` 在库里**有两种表示**（Sprint 4 欠账的具体样子）

实测本库真实数据：

| `tool_calls` | 条数 | 来源 |
|---|---|---|
| `typeof=null` | 10 | 真正的 SQL NULL —— Sprint 4 **手工 ALTER** 加列时老行留下的 |
| `typeof=text`，值 `'null'` | 16 | JSON 字面量 null 被**存成了文本** —— ORM 写入的 |

后果：`WHERE tool_calls IS NULL` 只能查到前 10 条，**而且不报错**，只是静默漏数据。

根因是 SQLAlchemy 的 `JSON` **默认** `none_as_null=False`。
改成 `none_as_null=True`（只影响参数绑定，DDL 不变）**只解决新写入** ——
历史数据必须用 `scripts/normalize_json_nulls.py` 洗一遍。

⚠️ 脚本只改 `'null'`，**必须保留 `'[]'`**：`None`（"没有这个概念"）和 `[]`
（"有但为空"）是不同语义，合并了前端就分不出两者。

#### 发现 ②：`pool_pre_ping=True` 在 aiomysql 上**直接抛 TypeError**

```
dialects/mysql/pymysql.py:109 in do_ping
    dbapi_connection.ping()
TypeError: AsyncAdapt_aiomysql_connection.ping() missing 1 required positional
           argument: 'reconnect'
```

`MySQLDialect_aiomysql` **继承自** pymysql 方言，而继承来的 `do_ping` 是**同步**实现 ——
aiomysql 的连接需要 `ping(reconnect)`，同步调用少了那个参数。

**这个错只在真的连 MySQL 时出现，而且只在"从池里取连接"那一刻**，
看起来完全不像"某个配置项选错了"。原配置里 `pool_pre_ping=True` 是
Sprint 0 就写好的（SQLite 分支用不到它，所以一直没暴露）。

**修法**：MySQL 分支改为 `pool_pre_ping=False`，改用
`pool_recycle=3600` + `connect_args={"init_command": "SET SESSION wait_timeout=28800"}`
保障"拿到失效连接"的问题（注释里写清了为什么）。

#### 发现 ③：检查脚本自己的事务管理错误，会伪装成"外键检查失败"

检查"naive datetime 被拒绝"时我用了整段 `db.rollback()` 收尾 ——
结果它把**之前插入的用户也一起回滚掉了**，于是后面
`Conversation(user_id=u.id)` 撞外键约束，报出来的错**完全指错了方向**。

改用 SAVEPOINT（`async with db.begin_nested()`）：只回滚那一条，
前置数据不受影响。**两个负向检查都改成了这个写法。**

#### 搬迁脚本的一个设计决定：用 ORM 写，不手写 INSERT

目标表结构由**模型**决定，而不是在脚本里抄一遍列名。收益：
列名/类型不会抄错、模型改了这里自动跟上、MySQL 与 SQLite 的差异（JSON 列、
时区、布尔）都由 SQLAlchemy 方言层处理。

⚠️ 代价：ORM 会**按模型重新序列化** JSON 列 —— 所以**必须先跑
`normalize_json_nulls.py`**，否则文本 `'null'` 会被当成"一个字符串"重新写进去
（MySQL 原生 JSON 列上可能直接失败）。脚本会先检查残留并拒绝继续。

另外脚本**不读 `settings`**（源库写死 `data/app.db`，目标库只认环境变量）：
`settings` 会被 `.env` 覆盖，那正好会造成"你以为在往 MySQL 写、其实写回了 SQLite"
——本项目已经因为"默认值被 .env 覆盖"踩过一次（见 5.2 发现 ③）。

#### 遗留

- `data/app.db`（SQLite）**保留**，是一份可回退的副本。`.env` 里写了回退方法。
- 迁移脚本用**同步** `mysql+pymysql`（一次性搬迁没必要搞异步）。
  直接传 `mysql+aiomysql` 会报 `MissingGreenlet` —— **完全看不出是驱动选错了**，
  所以脚本会**自动换算** URL（同一个服务器、同样的凭据，只换同步驱动）。
- `scripts/check_mysql.py` 退出时有一句 `Event loop is closed` 噪音
  （GC 关连接时循环已停）。只在一次性脚本里出现，应用有 lifespan 管关闭，没去修。

### Step 5.7 — 可观测性（`/metrics`）✅ **已完成（实测，2026-10-09）**

**改哪里**：`app/core/metrics.py`（新）、`app/main.py`（中间件里记 HTTP 指标）、
`app/api/v1/health.py`（`/metrics` 端点 + `/ready` 增加 Redis 检查）、
`app/rag/{llm,reranker,embedder}.py`、`app/core/{rate_limit,token_store}.py`、
`app/agent/graph.py`、`app/tasks/document_tasks.py`

#### 实测结果

| 验证项 | 结果 |
|---|---|
| 指标测试 | ✅ **6 passed**（`tests/test_metrics.py`） |
| **5xx 真的被计数** | ✅ 实测：故意抛 500 的端点，`status="500"` 计数 0 → 1 |
| **指标无"声明了没人填"** | ✅ 9 个指标逐个核对填充来源（见下） |
| `/metrics` 端到端 | ✅ 200，9 个指标名都在响应里 |
| 全量回归 | ✅ **1125 passed**（1119 + 6 条新增），零回归 |

#### 指标清单（9 个）与填充来源

| 指标 | 填充来源 |
|---|---|
| `http_requests_total` / `http_request_duration_seconds` | `main.py`（中间件） |
| `llm_calls_total` / `embedding_calls_total` / `rerank_calls_total` | `llm.py` / `embedder.py` / `reranker.py` |
| `agent_tool_calls_total` | `graph.py` |
| `celery_tasks_total` | `document_tasks.py` |
| `rate_limited_total` | `rate_limit.py` |
| `token_revocations_total` | `token_store.py` |

**没有"声明了没人填"的指标** —— 这点专门做了核对：
声明一个永远没人填的 Gauge 比不声明更糟，它会被当成 0 读走，属于**误导**。
（我原本加了一个"当前向量库点数"的 Gauge，核对时发现没人填，**删掉了** ——
那类"当前状态"更适合放 `/ready`。）

#### ⚠️ 三个设计要点

**① `path` 标签必须用路由模板，不是真实路径。**
用真实路径的话 `/documents/1`、`/documents/2`… 每个 id 都是一条新的时间序列，
本地测没问题、上线几千个 id 后内存爆，**而且不报错**。
另外 404 时 route 不存在，退化成字面量 `<unmatched>` ——
否则探测器随便扫 `/admin`、`/phpmyadmin` 也会制造无限序列。两条都有测试守。

**② 指标记在 `finally` 里，不是 `else` 里。**
未捕获异常走的是 `except` 分支（拿不到 response），记在 `else` 里的话
**所有 5xx 都不计数** —— 而 5xx 恰恰最该被看到。实测验证：0 → 1。

**③ 失败也要计数。** rerank 按 input_tokens 计费，**被限流时也可能已经计过费**。
只统计成功的话"账单比预期高"完全查不出来。

#### `/ready` 现在也检查 Redis

未启用时报 `disabled（限流与 token 吊销不生效）` 而不是 `ok` ——
这两种状态对运维的意义完全不同；都报 ok 会把生产环境"忘了开 Redis"掩盖过去。

⚠️ 但 Redis 报错时**故意不算 unhealthy**：它挂掉只影响限流与吊销，
核心问答/检索/认证仍可用。算 unhealthy 会让编排器反复重启一个其实能服务的实例，
**把小故障放大成全站不可用**。"降级"这个语义正是为此存在的。

#### ⚠️ `/metrics` 不加鉴权：有意的取舍

Prometheus 的标准抓取方式不带认证头，给它加鉴权通常等于"要么抓不到、
要么得在两处维护凭据"。代价是 `/metrics` 会暴露路由列表、请求量、错误率。

**所以生产环境应当只在内网暴露它**（网关层面限制）。
`include_in_schema=False`：不进 OpenAPI 文档，它不是给业务调用方用的。
**这是有意的取舍，不是忘了** —— 忘了会被当漏洞。

### Step 5.8 — 上游重试（带抖动）✅ **已完成（实测，2026-10-09）**

**改哪里**：`app/core/retry.py`（新）、`app/core/config.py`（3 个参数）、
`app/rag/embedder.py`、`app/rag/reranker.py`

#### 实测结果

| 验证项 | 结果 |
|---|---|
| 重试测试 | ✅ **6 passed**（`tests/test_retry.py`） |
| **真实上游端到端** | ✅ rerank 正常路径未被包装弄坏（返回排序 `index=0/2`）；embedding 1024 维 |
| **真实 400 被正确分类** | ✅ 实测上游返回 400 → `is_retryable_status(400) = False` |
| `llm.py` 未引入重试 | ✅ 核对过（LLM 刻意不重试） |
| 全量回归 | ✅ **1131 passed**（1125 + 6 条新增），零回归 |

#### 核心：**只给 embedding / rerank 重试，LLM 不重试**

这是有意的不对称（D5-12）：

| | 幂等 | 成本 | 结论 |
|---|---|---|---|
| embedding / rerank | ✅ 同样输入→同样输出 | 便宜/免费 | **重试**（失败代价是整篇文档处理失败） |
| LLM 对话 | ❌ 同样输入不保证同样输出 | 贵 | **不重试** —— ① 贵 ② 不幂等 ③ 用户已经等了几秒 |

`llm.py` **刻意不 import** `core/retry.py`，并已验证。

#### ⚠️ 抖动（jitter）不是可选项

固定间隔重试会**惊群**：一批任务同时失败后会在同一时刻再次涌向已经过载的上游
—— 把"重试"变成"第二波攻击"。本项目实测见过上游限流（Sprint 4：密集调用后连续 502），
那种场景下没有抖动会更糟。

延迟 = `min(max_delay, base × 2^(n-1)) × uniform(0.5, 1.0)`：
下限留 0.5 是因为"完全随机到 0"会让一批任务同时重试（等于没退避）。

**测试里专门有一条验证"抖动真的存在"**：多跑几次断言延迟值**不完全相同** ——
只断言范围的话，写成固定值 `backoff × 0.75` 也能通过。

#### ⚠️ 只重试"值得重试"的失败

```
要重试：网络错误 / 超时 / 408 / 429 / 5xx
不重试：其它 4xx（400 参数错、401 鉴权错…）
```

不重试 4xx 的理由：重试多少次都一样，只会把**配置错误伪装成偶发故障**，
拖慢真正原因的暴露。

**翻译工作放在调用方**（`_embed_batch` / `_post`），不在 retry 模块里 ——
只有调用方知道用的是哪个 SDK、它的异常怎么表示"限流"。
retry 模块不该 import openai，否则就被钉死在某个 SDK 上了。

**实测确认**：上游对空 documents 返回 400，被正确判定为不可重试。

#### 指标与重试的关系（防计数被放大）

计数只在**最终成功**或**最终失败**时各记一次。若每次重试都记，
3 次重试会让"调用次数"变成 3 倍 —— 而它的用途正是回答"钱花在哪了"，
被放大就直接失去意义。有一条测试专门守这个。

#### ⚠️ 一个 API 设计错误，被既有测试当场抓到

第一版我用**哨兵异常**做"值得重试"的信号：调用方抛 `RetryableUpstreamError`，
retry 模块捕获它并重试。听起来合理，但**用尽重试后那个哨兵会逃出领域层** ——
调用方的 `except RerankError` 接不住：

```
tests/test_reranker.py::test_network_error_is_wrapped
tests/test_reranker.py::test_rerank_error_has_its_own_code
   E  app.core.retry.RetryableUpstreamError: 重排上游返回 500（可重试）
```

**两个既有测试直接失败**，而调用方完全无辜 —— 它只是加了个重试，
错误类型却变了。（值得注意的是：这是**回归**，不是 5.6 那种"必须故意改掉"的测试。
判断依据是"不加这个改动时它是绿的"。）

**改成谓词式**：`retry_async(..., retry_if=判断函数)`。

| | 哨兵异常（错） | 谓词（对） |
|---|---|---|
| 谁判断 | 调用方抛特定异常 | 调用方给一个判断函数 |
| 用尽重试后抛什么 | **哨兵** → 泄漏到调用方 | **原始异常** → 对调用方完全透明 |
| 既有测试的影响 | 2 条失败 | 一条不用改 |

谓词的实现放在调用方（`_is_transient`），因为**只有它知道上游是谁、
错误怎么表示**。retry 模块不 import openai / httpx ——
否则它就被钉死在某个客户端上了。

状态码通过**异常实例上的属性**传给谓词（而不是新造异常子类）：
新造 `AppError` 子类会牵动"异常注册表全量检查"那条测试
（它要求每个 AppError 子类都在状态码映射里），而这里只是一个查询用的属性。

#### 一个容易写错的地方：传协程工厂而不是协程

`retry_async(operation, ...)` 的 `operation` 是**无参协程工厂**。
传协程本身的话，第二次重试会报 `cannot reuse already awaited coroutine`
—— 而且只在"真的发生重试"时才暴露。类型标注和 docstring 都写明了这点。

### Step 5.9 — 收尾 ✅ **已完成（2026-10-09）**

| 项 | 结果 |
|---|---|
| 类图 | ✅ **40 个类 / 44 条关系**（生成式：改了 `CLASSES` / `RELATIONS` 规格再跑） |
| 类图结构校验 | ✅ 无越界 / 无重叠 / **无文字超宽**（3 处超宽已修） |
| 类图 PNG | ✅ 已渲染（251 KB，供人眼预览） |
| PROJECT_NOTES 进度表 | ✅ Sprint 5 → ✅；**Sprint 0 的 Docker 行也改成已解决** |
| PROJECT_NOTES D2 映射表 | ✅ 加了「现状」列 + **回本的具体证据** |
| PROJECT_NOTES Sprint 5 章节 | ✅ 子步骤表、四类"静默失效"坑、欠账偿还、**被纠正的错误结论** |
| 测试总数写入 | ✅ `1131 passed`（Sprint 4 结束是 1066） |

**⚠️ 生成器的自校验当场抓到我两个笔误**：`Rel("auth 路由", ...)` 和
`Rel(..., "models/ 会话")` 引用了不存在的类名，脚本直接报错退出
（而不是画一条指向空气的线）。这正是 Sprint 4 把它从"手改 SVG"改成
"改规格 + 生成"的价值 —— **人有笔误，程序能查出来；手改 SVG 查不出来**。

**同样是结构校验的价值**：它自动发现 3 处文字会溢出盒子
（`固定窗口；login 按 IP...` 这类长注释）。这类问题肉眼要放大才看得出，
而脚本一次就列全了。

---

## 7. 验证清单（Sprint 5 收尾时逐条确认）

- [ ] `docker compose ps` 四个服务全部 healthy
- [ ] `alembic upgrade head` 在空库上能建出全部表
- [ ] **`alembic check` 在空库与现有库上都报"无待执行变更"**（比"迁移能跑"强得多）✅ 已达成
- [ ] 全量 `pytest` 在 **MySQL** 上 ≥ 1066 passed ✅ **1119 passed**（但注意：它证明不了迁移，见 5.6 的方法论警告）
- [ ] MySQL 差异点专项检查（字符集/时区/JSON/外键/中文/长文本）✅ **14/14**（`scripts/check_mysql.py`）
- [ ] Celery worker 能处理文档；broker 挂掉时接口返回 503 且文档置 FAILED
- [ ] 同一 refresh token 第二次使用 → 401；且家族被吊销
- [ ] `/logout` 后原 access token 立即失效
- [ ] 登录限流 429 + `Retry-After`；换 IP 不误伤 ✅ 已达成
- [ ] **伪造 `X-Forwarded-For` 不能绕过限流** ✅ 已达成（默认不信任该头）
- [ ] agent 配额低于 rag，且 429 提示"可改用 RAG 模式" ✅ 已达成
- [ ] **限流测试不产生任何外部调用**（不花钱）✅ 已验证（siliconflow/deepseek/qdrant 各 0 次）
- [ ] `REDIS_ENABLED=False` 时全部放行且有启动警告 ✅ 已达成
- [ ] **关闭钩子全部被调用，且 `close_db` 最后**（新增 `tests/test_lifespan.py` 守住）✅ 已达成
- [ ] `APP_ENV=prod` + `REDIS_ENABLED=False` → 启动失败 ✅ 已达成（两条配置测试守住）
- [ ] Qdrant server 模式检索结果与 local 一致 ✅ 已达成（3 个查询 top-5 完全一致）
- [ ] 测试不再碰真实向量库（改用独立 collection）✅ 已达成（conftest 双保险）
- [ ] 附 B 的 **5 条**测试全部**显式更新**（不是意外失败），且每条都同步改了 docstring ✅ 已达成（另发现"按配置区分"的修正）
- [ ] `/metrics` 有 LLM / rerank 调用计数 ✅ 已达成（9 个指标，全部有填充来源）
- [ ] 上游重试：429/5xx 重试、4xx 不重试、带抖动、LLM 不重试 ✅ 已达成（真实上游 400 分类已实测）
- [ ] 类图与 PROJECT_NOTES 已更新 ✅ **已达成（Step 5.9）**：类图 40 类 / 44 关系（生成式）；PROJECT_NOTES 进度表 + D2 映射表现状列 + Sprint 5 章节

---

## 8. 常见陷阱速查

| 陷阱 | 后果 | 规避 |
|---|---|---|
| 以为 `depends_on` 会等服务就绪 | 应用/worker 先连上，偶发失败，重启就好（最难查） | 每条服务配 `healthcheck` + `condition: service_healthy` |
| 用 `Get-NetTCPConnection -State Listen` 判断中间件就绪 | **WSL2 端口转发下它一律报"未监听"**，于是你会以为服务没起来，去修一个不存在的问题（实测踩到：四个服务全报未监听，而 Qdrant 的 HTTP 请求同一时刻是成功的） | 连一次（协议级探测）或用 `docker compose ps` 的 Health 列 |
| **验证脚本里重新实现一遍被测逻辑** | 脚本和真实代码悄悄漂移，结论就是错的，而你会去修一个不存在的问题（实测踩到：我按"把 `-` 也换成 `_`"算 collection 名，于是断言"代码要找的 collection 不存在"，而它好好地在那儿、还是 102 个点） | **调用代码自己的属性/函数**（`store.collection_name`），不要照抄它的逻辑 |
| 把"容器 Started"当成"服务可用" | MySQL 要十几秒才接受连接；"连不上"和"连上了但库没建好"是两种故障 | 用协议级探测：握手包 / `PING` / AMQP 帧 / HTTP 响应 |
| MySQL 建库漏了 `utf8mb4` | 中文变问号，**只在写入时才暴露** | `DATABASE_URL` 带 `?charset=utf8mb4` + 建库指定 collation |
| `env.py` 只 import `Base` 不 import `app.models` | `metadata` 是空的，autogenerate 生成"删除所有表" | 显式 `from app import models`（Sprint 2 同款坑） |
| autogenerate 生成的迁移直接 `upgrade` 已有库 | `duplicate column name`（`tool_calls` 已被手工加过） | 已有库用 `stamp head`，只有新库才 `upgrade` |
| 黑名单 TTL 写死 7 天 | "已用过"的语义错；白占内存 | TTL = token **剩余**有效期 |
| 限流的测试把自己限住 | 一片 429，看起来像功能坏了 | 每个测试用不同 user/IP；或测试里调高配额 |
| `REDIS_ENABLED=False` 却在 prod 跑 | **等于完全没有限流**，而且没人发现 | `validate_for_startup` 里对 prod 直接拒绝启动 |
| 在限流关闭时让代码抛异常 | 没装 Redis 就完全跑不起来，违反 D2 | 关闭 = 放行 + 启动日志明确警告 |
| MySQL 上忘了验证 `AwareDateTime` 拒绝 naive | 时区悄悄丢失（Sprint 1 修过的坑） | 那条"必须 aware"的测试要在 MySQL 上再跑一遍 |
| 缓存检索结果 | 文档更新后用户看到已删除的资料 | 本 Sprint 明确不缓存（D5-3）；要省就调 `RETRIEVAL_TOP_K` |
| 固定间隔重试上游 | 惊群：一批失败任务同时再打已经过载的上游 | 指数退避 + **随机抖动** |
| LLM 调用也自动重试 | 贵、不幂等、用户等更久 | LLM 不自动重试，直接报错 |
| Celery 任务里复用请求级 session | session 早就关了 → 各种诡异错误 | worker 里自己开 `AsyncSessionLocal`（`pipeline` 已是） |
| `acks_late` 下任务重复执行 | 同一文档两份向量 | 靠"先删旧向量再写入"的幂等（已具备） |
| 损坏文件也重试 3 次 | 浪费 3 次 CPU | `DocumentParseError` 显式排除在重试之外 |
| Windows 上用 Celery 默认 prefork | 已知不稳定 | 本机用 `-P solo`（容器里用默认） |
| 测试改连 server 模式后仍靠路径隔离 | 测试开始写真实向量库，可能删掉真数据 | 改成隔离 **collection**（D5-10） |
| 忘了关 Redis 连接 | 连接池泄漏（`main.py` 已有一次同类事故） | 关闭钩子里加 `close_redis()` |
| 直接照抄依赖版本号 | Sprint 4 实测：`langchain-openai` 连带把 `openai` 从 1.59 升到 3.x | 每个新依赖都先 `pip install --dry-run` 看解析结果 |
| **对着现有库生成 Alembic 基线** | 库与模型本来就一致 → autogenerate 生成**空迁移** → 空库上一个表都建不出，而"没有变更"看起来还挺好 | 基线必须对着**空库**生成（`DATABASE_URL` 指向不存在的文件）；已有库只用 `stamp head` |
| **在 `alembic.ini` 里写非 ASCII（中文注释）** | Alembic 用 `encoding="locale"` 读它（zh-CN Windows = GBK）→ `UnicodeDecodeError`，报错指向 configparser，**看不出是注释导致的**（实测被咬） | 该文件保持**纯 ASCII**；中文说明写 `env.py` / `alembic/README` |
| autogenerate 对自定义类型不生成 import | `AwareDateTime` 被渲染成 `app.core.db.AwareDateTime(...)` 却没 import → `upgrade` 时 `NameError` | 改成 `sa.DateTime(timezone=True)`（DDL 一致）；迁移应是冻结快照，不依赖应用代码。**每次都要检查** |
| `env.py` 只 import `Base` 不 import `app.models` | `metadata` 为空 → 生成"删除所有表"的迁移，且看起来正常 | `import app.models  # noqa: F401` |
| 把 `alembic check` 当只读命令 | 它会在目标库**创建 `alembic_version` 空表**（读版本号前先确保表存在）。不伤数据，但不是只读 | 知道就好；真要在生产上查，先意识到这一点 |
| 以为"迁移跑过了"就等于"结构对" | 迁移只反映写它时的意图；模型改了忘生成迁移就漂移 | `alembic check` 才是判据 |
| **用"再 ping 一次会不会报错"判断连接池关没关** | redis-py 的池在 `disconnect()` 后**仍可按需重建连接**，旧客户端再发命令会成功 → 测试失败而代码是对的，你会去修一个正确的实现（实测踩到） | 看连接对象自己的 `is_connected`（socket 是否断开） |
| 把"关闭是否生效"托付给 `aclose()` 的默认值 | `auto_close_connection_pool` 的默认值随版本变过（`from_url` 里那段 deprecation 处理就是证据） | 显式传 `close_connection_pool=True` |
| 两个用途共用同一个 Redis db | 一次 `FLUSHDB`（清限流计数）会**同时清掉**另一个用途的数据：任务结果或黑名单 | 不同用途分 db（本项目的 Celery 结果用 db 1） |
| 以为 httpx 的 ASGITransport 会跑 lifespan | 它**不执行 lifespan** → "关闭钩子被删掉/漏加"可以无声通过全部测试（这正是当年 `close_*` 从不被调用那次事故的根因） | 用 `async with lifespan(app)` 直接测关闭段（`tests/test_lifespan.py`） |
| 断言第三方库行为前不先实测它 | 你会照着**想象中**的语义写断言，然后在测试失败时去改正确的代码（Step 5.2 实测踩到） | 先写个 10 行探针把真实行为打出来 |
| **改了 `config.py` 的默认值就以为改好了** | `backend/.env` 里显式写的同名项**会覆盖默认值** → 运行时仍是旧值，而且不报错（实测：改完打印出来还是 `/0`） | 改默认值后**打印一次运行时配置**确认；`.env` / `.env.example` 一起改 |
| **测试打到了会花钱的端点** | 每次跑测试都在花钱，而且慢、还依赖外部服务（表现为偶发 502 —— "时好时坏"就是它依赖了外部服务的症状）（Step 5.3 实测踩到：限流测试真的调了 rerank + LLM） | 凡是会调付费端点的测试，先用 fixture 把该链路整体替换掉；跑完**验证日志里没有外部请求** |
| 无条件信任 `X-Forwarded-For` | 攻击者每次换一个伪造 IP 就被当成不同来源，限流**完全失效**，而代码看起来"实现了限流" | 默认只认 TCP 对端地址；`TRUST_PROXY_HEADERS` 默认 False，只在可信代理后打开 |
| **计数键没有 TTL** | 那个身份被**永久**限流，只能重启 Redis 才能恢复 | `SET key 0 EX w NX` 先建键（带 TTL），不要"先 INCR 再 EXPIRE"（两步之间挂掉就留下无 TTL 的键） |
| 限流依赖定义在 `get_current_user` 之前 | `Depends(get_current_user)` 在**定义时**求值 → 直接 `NameError` | 把依赖函数放在它们引用的依赖之后 |
| 用 `fn.dependencies` 检查限流挂上没有 | `dependencies=[...]` 挂在**路由**上，函数上是空的 → 误以为没生效 | 查 `app.routes` 里的 `APIRoute.dependencies` |
| 变异没被捕获就以为"测试不够" | 可能是**等价变异**（实现里有兜底把它补救了），硬造测试去抓它是白费力气 | 先判断"这是等价变异，还是性质对了但机制退化了"；后者才值得把机制也断言上 |
| **以为"全量测试绿了"就等于"数据库迁移成功了"** | conftest 把 `get_db` 覆盖成**内存 SQLite**，所以换不换数据库都全绿 —— 迁移可能完全错却依然 1119 passed（实测：Step 5.6） | 数据库差异点必须**单独写脚本**针对真库验证（`scripts/check_mysql.py`） |
| `pool_pre_ping=True` 配 MySQL 异步驱动 | `MySQLDialect_aiomysql` 继承自 pymysql 的**同步** `do_ping` → `TypeError: ping() missing 1 required positional argument`，只在取连接那一刻炸，看不出是配置问题 | MySQL 分支用 `pool_pre_ping=False` + `pool_recycle` + `init_command` 调 `wait_timeout` |
| 检查里用整段 `rollback()` 收尾负向用例 | 会把**前置数据一起回滚**，后续报出完全指错方向的错（实测：伪装成"外键约束失败"） | 用 SAVEPOINT（`async with db.begin_nested()`）只回滚那一条 |
| 迁移脚本读 `settings` 取目标库 | `.env` 会覆盖默认值 → "你以为在往 MySQL 写、其实写回了 SQLite" | 源库写死、目标库只认环境变量，且拒绝 `sqlite` 目标 |
| **监控指标用真实路径/用户输入做标签** | 每个 id 都是一条新的时间序列 → 内存缓慢涨到爆，**而且不报错** | 只用有限枚举：路由**模板**、工具名、状态码；404 归到 `<unmatched>` |
| 指标记在 `else` 里而不是 `finally` 里 | 未捕获异常走 except 分支 → **所有 5xx 都不计数**，而 5xx 恰恰最该被看到 | 记在 `finally`；用 `response is None` 判断是否异常 |
| 只统计成功的上游调用 | rerank **被限流时也可能已计费** → "账单比预期高"查不出来 | 成功/失败都计数 |
| 声明了却没人填的指标 | 会被当成 0 读走 —— 属于**误导**，比没有更糟 | 加完指标核对一遍填充来源（本次核对发现 1 个，已删） |
| 给 `/metrics` 加鉴权 | Prometheus 标准抓取不带认证头 → 要么抓不到、要么两处维护凭据 | 有意不加，改为**只在内网暴露** + `include_in_schema=False` |
| **把所有异常都当可重试** | 400（参数错）/401（鉴权错）重试多少次都一样，只会把**配置错误伪装成偶发故障**，拖慢真正原因的暴露 | 只用 `RetryableUpstreamError` 标记"值得重试"，其余立即抛出、不消耗次数 |
| 重试用**固定间隔** | 一批同时失败的任务会在同一时刻再次涌向已经过载的上游（惊群）→ 重试变成第二波攻击 | 指数退避 × 随机抖动（下限 0.5，避免全随机到 0） |
| 压测式断言"抖动存在" | 只断言范围的话，`backoff * 常数` 也能通过 | 多跑几次断言延迟值**不完全相同** |
| 重试时每次都记上游指标 | 3 次重试 → 调用数变成 3 倍，而它的用途正是回答"钱花在哪" | 只在**最终成功/最终失败**各记一次 |
| `retry_async` 传协程而不是协程工厂 | 第二次重试报 `cannot reuse already awaited coroutine`，**只在真的重试时**暴露 | 传无参 lambda（`lambda: self._post(payload)`） |
| 用**哨兵异常**做"值得重试"的内部信号 | 用尽重试后哨兵**逃出领域层**，调用方的 `except RerankError` 接不住 → 加个重试却改掉了错误类型（实测：2 个既有测试失败，调用方完全无辜） | 改成**谓词**（`retry_if=`），用尽重试抛**原始异常**，对调用方透明 |
| 为"带状态码"新造异常子类 | 会牵动"异常注册表全量检查"那条测试（要求每个 AppError 子类都在状态码映射里） | 把状态码挂在异常**实例**的属性上（只是查询用） |

---

## 9. 与 Sprint 6 的衔接

| Sprint 6 要做的 | 依赖 Sprint 5 的什么 |
|---|---|
| 应用与前端进容器 | 中间件已在 compose 里；`Dockerfile` 只需加 app/worker 两个服务 |
| Docker Compose 一键部署 | 网络/卷已定义好 |
| 监控告警（Grafana） | `/metrics` 的指标已存在 |
| OpenTelemetry 链路追踪 | 拆出 worker 容器后，"跨服务串联"才有意义（D5-11） |
| RBAC 完善 | 限流已按用户维度，权限中间件可以复用同一套依赖 |
| 管理后台 | 任务状态可从 Celery result backend 读 |
| RAG 效果评估 | MySQL 上重跑评测基线；Qdrant server 模式不再有锁冲突 |
| 用量统计/按量限流 | Sprint 5 只做了"按次数"；按 token 需要先落库 LLM 用量（D5-5） |

---

## 附 A：本 Sprint 明确不做

| 不做 | 理由 |
|---|---|
| 应用与前端进容器 | Sprint 6 的主题；混做会让两边都不完整（D5-2） |
| 缓存检索结果 | 失效策略出错会让用户看到已删除的资料，比慢几秒严重得多（D5-3） |
| OpenTelemetry tracing | 只有一个服务时，结构化日志 + request_id 已经够用（D5-11） |
| 按 token 用量限流 | 需要先落库 LLM 用量，记为 Sprint 6 |
| 分布式锁 | 本项目没有并发写同一资源的场景 |
| 读写分离 / 连接池调优 | 单机 MySQL，先把"能用"做对 |
| 用 `mysqldump` 迁数据 | 会把 SQLite 方言细节带过去（D5-9） |
| Galera / 主从等高可用 | 远超本项目的规模 |

## 附 B：必须"**故意改掉**"的既有测试（显式清单）

**这一节是本文档最重要的部分之一。** 迁移会改变一些**已经被测试锁定的行为**，
如果不显式改，它们会"莫名其妙"失败，而排查方向会被带偏
（Sprint 4 的教训：把"抽公共层"和"加新功能"混在一起，测试红了分不清原因）。

| # | 文件:行 | 测试 | 当前锁定的行为 | 怎么改 |
|---|---|---|---|---|
| 1 | `tests/test_auth_refresh.py:123` | `test_refresh_response_has_no_refresh_token` | 刷新响应**不含** refresh_token | **反转**：rotation 后必须返回新的 refresh token（理由见 D5-6） |
| 2 | `tests/test_auth_refresh.py:139` | `test_same_refresh_token_can_be_reused` | 同一 refresh token 可重复使用 | **反转**：第二次 401。docstring 里已经预先写了"Sprint 5 应故意改掉" |
| 3 | `tests/test_auth_refresh.py:299` | `test_all_refresh_failures_return_identical_response` | 四种失败响应逐字节一致 | **扩展**：把"重放"加为第五种并断言仍一致（这条**约束设计**） |
| 4 | `tests/conftest.py` 的 `isolate_qdrant` | 靠**路径隔离**避免抢锁 | local 模式独有 | 改成隔离 **collection**（server 模式不再需要路径隔离，而留着会让测试碰真实库） |
| 5 | `tests/test_documents_api.py` 的 `enqueued` fixture | 它是 `monkeypatch.setattr(documents_module, "process_document", calls.append)`，因此上传后**同步**就进了 pending | 换成 Celery 后处理在别的进程 | 改成 patch **`process_document_task.delay`**（断言点从"处理完了"变成"任务已入队"） |
| — | `tests/test_auth_deps.py:289` | `test_get_current_user_is_reusable_dependency` | 同一 **access** token 可多次访问 | ✅ **不用改** —— 它用的是 access token，重复使用是**正确行为**。（⚠️ 我第一版把这条错列成了"要改"：只看了名字里的 `reuse` 就下结论，实际读完才发现用的是 access token。列在这里是为了提醒后来人：看到名字别急着改。） |
| — | 直接调 `pipeline.process_document` 的测试 | 进程内调用 | — | ✅ **不用改** —— 任务函数本身仍可进程内调用，这正是 D5-7 "任务只是一层壳"的收益 |

**执行纪律**：每改掉一条，都在**同一个 commit** 里更新那条测试的 docstring，
写清"为什么现在改成这样"。否则下一个看代码的人只看到"行为和描述不一致"。

---

## 附 C：本 Sprint 顺带偿还的历史欠账

| 欠账 | 来自 | 在 Sprint 5 的哪一步还 |
|---|---|---|
| Docker 环境未验证 | Sprint 0 | Step 5.0 |
| refresh token 无法吊销 | Sprint 1 决策 2 | Step 5.3 |
| 没有 `/logout` | Sprint 1 决策 3 | Step 5.3 |
| 登录时间侧信道 | Sprint 1 决策 | Step 5.3（靠限流缓解，与当时写的决策一致） |
| `alembic` 依赖躺着没初始化 | Sprint 0 | Step 5.1 |
| `JSON` 列 `None` 存成 `'null'` | Sprint 4 发现 | Step 5.6（**迁移前修，在 SQLite 上更容易**） |
| Qdrant 本地模式锁冲突反复咬人 | Sprint 2 起 | Step 5.5（换 server 模式后消失） |
| v2 向量库未 reindex | Sprint 4 发现 | Step 5.5（换 server 模式时本来就要重建） |
