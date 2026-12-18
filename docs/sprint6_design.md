# Sprint 6 设计文档：产品化

> 这份文档是 Sprint 6 的**施工图**。设计先定下来，再动手写代码。
>
> **⚠️ 协作方式**：按 D1（2026-10 调整）是**AI 写代码 + 讲清逻辑**，
> 所以本文档不标 `# TODO(你)`，改为每步写清 **要达成什么 / 为什么这么设计 / 怎么验证**。
>
> **验证强度**：按 2026-10-08 起的约定 —— 测试只写"新行为 + 真会出事的
> 不变量"，**变异测试默认不做**，全量测试一步只跑一次。详见 PROJECT_NOTES。

---

## 0. 写这份文档前核实的事实（不是凭记忆）

计划里最容易出错的是"我以为现在是什么样"。以下是**实测**的现状：

| 项 | 实测结果 |
|---|---|
| 端点总数 | **20 个**（`/health` `/ready` `/metrics` + auth 5 + chat 2 + conversations 3 + documents 5 + search 1 + admin 1） |
| RBAC | `require_role("admin", "superadmin")` **只用在 1 个端点**（`GET /admin/users`）；**`role` 字段没有枚举**（`String(20)`，默认 `"employee"`） |
| 管理后台 | **后端只有 1 个只读端点**；**前端完全没有管理界面**（只有 Login / Documents / Chat 三个视图） |
| `Dockerfile` | **一个都没有**（根/backend/frontend 全无）；`docker-compose.yml` 里**只有 4 个中间件** |
| 前端 lockfile | ✅ `package-lock.json` 存在 → 可以用 `npm ci`（可复现安装） |
| 前端路由 | `createWebHistory` → **nginx 必须配 `try_files`**，否则刷新子路径 404 |
| 前端产物 | `index.html` 0.6 KB + CSS 13.4 KB + JS 111.7 KB（gzip 后约 48 KB） |
| CI 配置 | **完全没有**（无 `.github/workflows`、无 GitLab CI、无 Jenkinsfile） |
| 评测基线 | `evaluation/questions.json`（30 题）+ `corpus/`（3 份制度文档）+ 2 份基线结果 |
| 测试规模 | **51 个测试文件、约 1512 条用例、1131 passed** |
| 依赖清单 | `requirements.txt` 在**仓库根**（不是 `backend/`） |

### ⚠️ 一个顺手要清掉的垃圾

仓库根目录有个**名为 `$null` 的空文件**（2026-10-08 21:44 创建，0 字节）。
它是 PowerShell 里 `... > $null` 用错引号留下的产物。
**它会进 git，也可能进 Docker 构建上下文**。收尾时删掉。

---

## 1. 目标与验收标准

**目标**：把「本机能跑」变成「一条命令部署、能看到状态、坏了能查」。
Sprint 5 把中间件换成了真的；Sprint 6 要把**应用本身**也装进去，
并把"管理"和"可观测"补到能演示的程度。

| # | 验收项 | 验证方式 |
|---|---|---|
| 1 | **一条命令全栈起来**：`docker compose up -d` 后 API + 前端 + 4 个中间件全部 healthy | `docker compose ps` |
| 2 | 前端容器能**正确处理前端路由**（刷新 `/chat` 不 404） | `curl -I localhost/chat` → 200 |
| 3 | 前端容器能**反代 `/api`** 到 API 容器（不是靠 vite 的 dev proxy） | `curl localhost/api/v1/health` |
| 4 | API 镜像**不含** `.env` / `data/` / `.venv` / `__pycache__` | 进容器 `ls` 确认；核对 `.dockerignore` |
| 5 | 容器以**非 root 用户**运行 | `docker compose exec api id` |
| 6 | API 容器连的是 **MySQL 容器**、Qdrant 容器、Redis 容器（不是本机服务） | 容器内 `curl /api/v1/ready` |
| 7 | Celery worker 作为**独立容器**起来了，且能处理一份文档 | 上传 → 看 worker 日志 |
| 8 | **RBAC 有三层**：`require_role` 覆盖所有管理端点；`role` 有枚举与校验；有改角色的接口 | 越权测试 + 枚举校验测试 |
| 9 | **前端有管理界面**（用户列表 + 改角色），且非管理员看不到入口 | 浏览器 + 越权测试 |
| 10 | **CI 能在干净环境跑起来**：装依赖 → 起中间件 → 跑测试 → 构建镜像 | CI 配置文件 + 本地模拟一次 |
| 11 | **Grafana 能看图**：至少一个面板显示"LLM/rerank 调用数" | 打开 Grafana |
| 12 | **部署有文档**：README 写清"从零到跑起来"的完整步骤 | 照文档在干净目录走一遍 |

第 1、4、8、12 条是硬门槛。**第 12 条尤其**：一份跑不起来的部署文档等于没写。

---

## 2. 分步实现指南

> 顺序有依赖关系，按序做。每步单独可验证。

### Step 6.1 — 容器化后端（API）

**改哪里**：`backend/Dockerfile`（新）、`.dockerignore`（新）

**要达成**：API 能作为容器跑起来、连容器里的中间件、以非 root 运行。

**关键设计点**

| 点 | 做法 | 为什么 |
|---|---|---|
| 基础镜像 | `python:3.13-slim` | 本机是 3.13.14；slim 比完整版小很多 |
| 依赖安装 | 先 `COPY requirements.txt` 再 `pip install`，**最后**才 `COPY .` | Docker 层缓存：改代码不用重装依赖（否则每次构建都装 5 分钟） |
| 非 root | 建 `appuser` + `USER appuser` | 容器逃逸时降低影响面；也是大多数安全扫描的硬要求 |
| 依赖位置 | `requirements.txt` 在**仓库根** → 构建上下文要影响 `COPY` 路径 | 实测发现，不是假设 |
| 健康检查 | `HEALTHCHECK` 打 `/api/v1/health` | ⚠️ 必须用 `/health` **不是** `/ready` —— 后者查数据库，数据库抖动会让容器被反复重启 |
| 启动命令 | `uvicorn app.main:app --host 0.0.0.0` | ⚠️ 容器里必须 `0.0.0.0`，绑 `127.0.0.1` 的话外面连不上（很常见的坑） |
| 时区 | 镜像里设 `TZ=Asia/Shanghai` | 日志时间对不上会让排查很难受 |

⚠️ **构建上下文的问题**：`requirements.txt` 在仓库根，而代码在 `backend/`。
两种做法：
- (a) 构建上下文设为仓库根，用 `-f backend/Dockerfile` → `COPY` 路径都要带前缀
- (b) 把 `requirements.txt` 复制一份到 `backend/`

**选 (a)**：单一事实来源。复制一份的话，改了根目录忘了改 backend 的，
两个文件会漂移，而且**不会报错**（用的是旧的那份）。

**验证**

```powershell
docker compose build api
docker compose up -d api
docker compose exec api id                    # 期望：非 root
docker compose exec api curl -s localhost:8000/api/v1/health
docker compose exec api ls /app               # 期望：没有 .env / data / .venv
```

### Step 6.2 — 容器化前端（nginx）

**改哪里**：`frontend/Dockerfile`（新）、`frontend/nginx.conf`（新）

**要达成**：静态文件由 nginx 提供，`/api` 反代到 API 容器，**刷新子路径不 404**。

**两阶段构建**：

```
阶段 1（node）  npm ci → npm run build   → dist/
阶段 2（nginx） COPY --from=阶段1 dist/ → /usr/share/nginx/html
```

为什么两阶段：最终镜像里有 node_modules（几百 MB）**毫无用处**，
而两阶段只把 `dist/`（约 130 KB）带过去。这是镜像瘦身最立竿见影的一步。

**⚠️ nginx 配置里三个不能少的东西**

| 配置 | 不配的后果 |
|---|---|
| `try_files $uri $uri/ /index.html;` | 前端用 `createWebHistory`，刷新 `/chat` 时 nginx 找 `/chat` 这个文件 → **404**。这是 SPA 部署最常见的坑 |
| `location /api { proxy_pass http://api:8000; }` | 生产环境没有 vite 的 dev proxy，前端调 `/api/...` 会 404 |
| SSE 的三个头（见下） | 流式问答会"卡住不输出" |

⚠️ **SSE 必须的 nginx 配置**（不配的话 `/chat/stream` 会失效）：

```nginx
proxy_buffering off;          # 不关的话 nginx 会攒满缓冲区才发 → 流式变成一次性
proxy_cache off;
proxy_read_timeout 300s;      # 默认 60s，agent 模式可能跑 10+ 秒，长任务会被掐断
```

**为什么要显式写这三个**：项目已经为 SSE 在应用侧做了不少事
（`X-Accel-Buffering: no` 响应头、事件协议设计），
但**nginx 这一层不配就等于白做** —— 而且症状是"前端一直转圈没有输出"，
看起来像后端 bug。

**验证**

```powershell
docker compose up -d web
curl -I http://localhost/chat          # 期望 200（不是 404）
curl http://localhost/api/v1/health    # 期望 JSON
# SSE 真实性：能看到多个事件逐个到达，而不是一次性吐出
curl -N -X POST http://localhost/api/v1/chat/stream -H "Content-Type: application/json" -d '{"question":"年假几天"}' -H "Authorization: Bearer <token>"
```

### Step 6.3 — Celery worker 容器 + 生产 compose

**改哪里**：`docker-compose.prod.yml`（新，或改造现有 compose）、
`backend/Dockerfile`（复用同一个镜像，不同启动命令）

**要达成**：`docker compose up -d` 一条命令起全栈；worker 独立容器。

**设计要点**

- **worker 复用 API 的镜像**，只是 `command` 不同
  （`celery -A app.tasks.celery_app:celery_app worker -l info`）。
  两个 Dockerfile 会让依赖漂移 —— 而"worker 和 API 的依赖不一致"
  是那种**本地永远测不出来**的问题。
- **Linux 容器里用默认 prefork 池**（不加 `-P solo`）。
  ⚠️ 本机开发必须 `-P solo`（Windows 的已知问题），
  但容器是 Linux，用默认池才是对的 —— 这点写进注释，免得有人"照抄本机命令"。
- **`depends_on` 带 `condition: service_healthy`**：Sprint 5 已经吃过
  "等容器启动 ≠ 等服务可用"的亏（MySQL 要十几秒）。
- `TASK_BACKEND=celery` 在生产 compose 里设上（本地默认仍是 `background`）。
- **不映射数据库/Redis 端口到宿主机**（Sprint 5 的 compose 映射了，
  那是为了方便本机跑 pytest；生产不该暴露）。

**⚠️ 一个必须面对的取舍：本机能不能跑通"全容器"？**

Docker Desktop 的 `AutoStart=False`（实测），且资源有限。
全容器栈会同时跑 6 个服务（4 中间件 + API + web + worker = 7 个）。

**这需要在 Step 6.3 开始时先实测一次资源占用**，不够的话给两条路：
- 生产 compose 支持**按需起**（`docker compose up -d mysql redis api`）
- 把 Grafana 之类非必需的放到可选的 profile 里（`--profile observability`）

### Step 6.4 — RBAC 补全

**改哪里**：`app/models/user.py`（角色枚举）、`app/api/deps.py`（校验）、
`app/api/v1/admin.py`（改角色接口）、`app/schemas/user.py`

**要达成**：三层

| 层 | 现在 | 目标 |
|---|---|---|
| **角色的合法值** | ❌ 无枚举（`String(20)` 任意字符串） | `RoleEnum`（StrEnum）+ 校验 |
| **端点的角色要求** | 只有 1 个端点有 | 所有管理端点 + 文档删除等敏感操作 |
| **角色变更接口** | ❌ 不存在（只能改数据库） | `PATCH /admin/users/{id}/role` |

**⚠️ 三个必须想清楚的点**

**① 谁能改角色？**
`admin` 不能改 `superadmin`（否则管理员能提权到超管 —— 这是越权）。
规则：**只能改比自己低的角色**。需要一份"角色等级"定义。

**② 不能把自己降级到没有管理员。**
如果系统里最后一个 `superadmin` 把自己降成 `employee`，
就**再也没有人能管理了**。要有"至少保留一个 superadmin"的检查。
（这类"把自己锁在门外"的问题，靠人工小心是防不住的。）

**③ 改角色后，旧 token 里还带着旧角色吗？**
⚠️ **实测确认过**：`get_current_user` 每次都从**数据库**查用户，
所以角色变更**立即生效**（已有测试 `test_role_change_takes_effect_immediately` 守着）。
如果哪天改成"把 role 放进 token"（听起来能省一次查询），
就必须配 Sprint 5 的吊销机制 —— 否则旧 token 会带着旧权限用到过期。
**这条写进注释**。

**验证**

```powershell
pytest tests/test_auth_rbac.py tests/test_admin_api.py -q
```
新增用例覆盖：改比自己高的角色 → 403；降级最后一个 superadmin → 400；
非法角色值 → 422；改角色后旧 token 立即生效。

### Step 6.5 — 管理后台前端

**改哪里**：`frontend/src/views/Admin.vue`（新）、`router/index.js`、
`api/admin.js`（新）、`components/AppShell.vue`（导航加入口）

**要达成**：管理员能看用户列表、改角色；非管理员**看不到入口**。

**⚠️ 一个必须说清的安全边界**

**前端隐藏入口不是安全措施。** 真正的防线是后端的 `require_role`
（已经在 Step 6.4 补全）。前端隐藏只是**体验优化** ——
不然普通员工点进管理页看到一堆 403，会以为系统坏了。

如果只做前端隐藏而忘了后端校验，那就是**假装实现了权限**。
（项目在 Sprint 1 讨论 `/logout` 时已经确立过这个原则：
"硬做一个只返回 200 却什么都不做的接口，是假装实现了功能，比缺口明确更危险"。）

**验证**：管理员能改角色并看到生效；普通员工在导航里**看不到**管理入口
（且手动访问 `/admin` 会得到 403 + 一个明确的提示，不是白屏）。

### Step 6.6 — CI

**改哪里**：`.github/workflows/ci.yml`（新）、`.dockerignore`

**要达成**：干净环境里能自动跑完"装依赖 → 起中间件 → 跑测试 → 构建镜像"。

**⚠️ 这一步的价值不在"跑绿"，而在"发现本地环境的隐含依赖"。**

本项目的测试有几个**只在特定环境成立**的前提：

| 前提 | 在 CI 上的后果 |
|---|---|
| 本机 6379 有 Redis | 限流/吊销测试会**静默跳过**（它们是 `skipif`）→ CI 可能"全绿"但没真测 |
| `backend/.env` 存在 | CI 上没有 → 配置默认值可能不满足启动自检 |
| Qdrant 容器在跑 | ⚠️ 实测**不需要**（测试用 `:memory:`），但要**证明**这点 |
| 测试默认 `REDIS_ENABLED=False` | CI 里也不该打开（否则 1000+ 测试会被限流打挂 —— Sprint 5 的教训） |

**所以 CI 的第一版要刻意做两件事**：
1. **显式统计跳过了多少用例**（`pytest -rs`），并把"跳过数"打出来
   —— 静默跳过是"假绿"的一种，Sprint 4 已经吃过变异测试假绿的亏
2. 用 `docker compose up -d --wait` 起中间件（`--wait` 会等 healthy）

**⚠️ 用户使用 GitHub 之外的托管**：本机环境看不出用的哪个平台。
所以 CI 配置文件写成 GitHub Actions 的形式（最常见），
但**把"要跑哪几条命令"写成平台无关的脚本**
（`scripts/ci.sh` 或 PowerShell 版），换平台时只改触发方式。

### Step 6.7 — 可观测性收尾（Grafana）

**改哪里**：`docker-compose.prod.yml`（加两个服务 + `observability` profile）、
`observability/prometheus.yml`（新）、`observability/grafana/`（新）

**要达成**：Prometheus 抓 `/metrics`，Grafana 至少有一个面板显示
**LLM / rerank 调用数**。

**⚠️ 为什么只需要"一个面板"**

Sprint 5 已经把指标端点做好了（9 个指标）。这一步的目标是
**把数据流打通**（Prometheus 抓得到 → Grafana 画得出），
不是做一套漂亮的大盘。面板做多了，一旦某个查询写错，
整个 dashboard 报错，反而看不出是哪条的问题。

**优先做这三个面板**（其他以后加）：
1. **LLM / rerank 调用速率**（这是"钱"的窗口 —— 项目被咬过两次）
2. HTTP 请求速率与 5xx 比例
3. 限流拒绝数（`rate_limited_total` by scope）

**⚠️ 放在 `profiles: [observability]` 里**：默认 `up -d` 不启动它们。
理由见 Step 6.3 的资源取舍 —— 演示核心功能不需要 Grafana 常驻。

### Step 6.8 — RAG 评估基线

**改哪里**：`evaluation/results/`（新基线文件）、`evaluation/README.md`

**要达成**：**在 MySQL + Qdrant server 这套新环境上重跑一次检索评测**，
留下基线，并把与 Sprint 3 的差异讲清楚。

**⚠️ 这一步很轻，但有三个必须写清楚的点**

1. **会花钱**（rerank 计费，30 题约 ¥0.3）。按项目规矩，
   先说清消耗再动手 —— 而且**Sprint 4 就因为上游限流让一轮评测作废过**，
   所以要先确认限流已过（Sprint 5 加了节流与重试，情况会好些）。
2. **结果可能和 Sprint 3 不同**，而且**不一定是变差**：
   环境换了（Qdrant server 的索引实现可能与 local 模式有细微差异）、
   `SCHEMA_VERSION` 升级过、文档也变多了（Sprint 2 的语料之外还有本项目自己的文档）。
   **差异要解释，不能只说"变好了/变差了"。**
3. **`evaluation/README.md` 顶部已有成本说明**，新基线要按同一格式记录。

### Step 6.9 — 收尾

- [ ] 类图：`python scripts\gen_class_diagram.py`（改规格再跑，别手改 SVG）
- [ ] `PROJECT_NOTES.md`：进度表、D2 映射表（"部署"那一行终于能打勾）、Sprint 6 章节
- [ ] **部署文档**（这条是验收标准 12）：从零开始怎么跑起来
- [ ] 删掉仓库根的 `$null` 垃圾文件
- [ ] 把实测的测试总数写进文档

---

## 3. 核心设计决策

### D6-1：构建上下文用仓库根，不复制 `requirements.txt`

见 Step 6.1。**不复制**是因为两个副本必然漂移，而且漂移了不报错。

### D6-2：worker 复用 API 镜像，不单独写 Dockerfile

见 Step 6.3。两个镜像的依赖漂移是"本地永远测不出来"的问题。

### D6-3：前端隐藏入口 ≠ 权限控制

见 Step 6.5。真正的防线在后端。前端隐藏只是体验。

### D6-4：Grafana 放 `profiles`，默认不启动

见 Step 6.7。资源有限，核心演示不需要它常驻。

### D6-5：CI 必须显式报告"跳过了多少用例"

见 Step 6.6。静默跳过是假绿的一种。本项目对假绿有明确警惕
（Sprint 4 变异测试抓到过 2 个假绿）。

### D6-6：不改 `role` 的存储方式（仍然是字符串列 + 应用层枚举）

可以把 `role` 改成数据库枚举类型，但那需要 `ALTER TABLE`
（Sprint 5 刚把迁移理顺，为这个改一次不划算）。
用 **Python 侧 `StrEnum` + pydantic 校验**已经能拿到主要收益：
非法值在入口就被拦住。数据库层不加约束的风险是"绕过应用直连数据库写脏值"，
而本项目没有这种场景。

### D6-7：本 Sprint **不做**的事（明确排除）

| 不做 | 理由 |
|---|---|
| Kubernetes | 远超项目规模；Docker Compose 已经能证明部署能力 |
| GitHub Actions 之外的 CI | 先打通一条；平台无关的命令抽成脚本即可 |
| 完整 Grafana 大盘 | 见 D6-4，先打通数据流 |
| 改 `role` 为数据库枚举 | 见 D6-6 |
| 前端单元测试 | 本项目的价值在后端架构；前端只做构建 + 冒烟 |
| 按 token 用量限流 | 需要先落库 LLM 用量，属于"计量"而不是"部署" |

---

## 4. 验证清单（Sprint 6 收尾时逐条确认）

| # | 项 | 状态 |
|---|---|---|
| 1 | `docker compose up -d` 后 7 个服务全部 healthy | ⬜ |
| 2 | `curl -I localhost/chat` → 200（SPA 路由） | ⬜ |
| 3 | `/api` 经 nginx 反代可用 | ⬜ |
| 4 | API 镜像内无 `.env` / `data/` / `.venv` | ⬜ |
| 5 | 容器内 `id` 显示非 root | ⬜ |
| 6 | 容器内 `/ready` 显示 database/redis/qdrant 正常 | ⬜ |
| 7 | worker 容器能处理上传的文档 | ⬜ |
| 8 | 越权改角色 → 403；降级最后一个 superadmin → 400；非法角色 → 422 | ⬜ |
| 9 | 非管理员看不到管理入口，手访得 403 提示 | ⬜ |
| 10 | CI 能跑完并**报告跳过数** | ⬜ |
| 11 | Grafana 有 LLM/rerank 调用速率面板 | ⬜ |
| 12 | 照部署文档在干净目录能走通 | ⬜ |
| 13 | 全量测试 ≥ 1131 passed，零回归 | ⬜ |
| 14 | 类图与 PROJECT_NOTES 已更新 | ⬜ |

---

## 5. 常见陷阱速查

| 陷阱 | 后果 | 规避 |
|---|---|---|
| **uvicorn 绑 `127.0.0.1`** | 容器里绑回环地址，宿主机**完全连不上**，日志看起来一切正常 | 容器内必须 `--host 0.0.0.0` |
| **nginx 没配 `try_files`** | SPA 刷新子路径 404（用户"前进后退正常、一刷新就白屏"） | `try_files $uri $uri/ /index.html;` |
| **nginx 没关 `proxy_buffering`** | SSE 流式变成一次性输出，或一直转圈 | `proxy_buffering off` + 调长 `proxy_read_timeout` |
| `HEALTHCHECK` 打 `/ready` | 数据库抖动 → 容器被反复重启（把局部故障放大成不可用） | 健康检查打 `/health`（不查外部依赖） |
| Docker 层缓存顺序写反 | 改一行代码就重装全部依赖，构建从 10 秒变 5 分钟 | 先 `COPY requirements.txt`，`pip install`，**最后** `COPY .` |
| 忘了 `.dockerignore` | `.env`（含密钥）/ `.venv` / `data/` 进镜像 —— **密钥泄漏进镜像层，删掉也还在层里** | 先写 `.dockerignore` 再写 Dockerfile |
| 生产 compose 映射了 DB 端口 | 数据库直接暴露到宿主机（Sprint 5 为了方便 pytest 映射过，生产要去掉） | 生产 compose 只映射 web/API |
| worker 里照抄本机 `-P solo` | Linux 容器里白丢并发能力（`-P solo` 是 Windows 的权宜） | 容器里用默认 prefork 池，注释写明原因 |
| 前端隐藏入口就当做了权限 | **假装的权限控制**，改个 URL 就能进 | 后端 `require_role` 是唯一防线 |
| CI 里静默跳过测试 | "全绿"但限流/吊销测试根本没跑 | CI 输出跳过数（`pytest -rs`），并核对 |
| CI 里打开 `REDIS_ENABLED` | 1000+ 测试从同一 IP 登录 → 被自己的登录限流打挂（Sprint 5 实测） | CI 保持默认关闭；限流测试自己开 |
| 只改了 `config.py` 默认值 | `.env` 会覆盖它 → 运行时仍是旧值（Sprint 5 实测） | 改默认值后**打印一次运行时配置**确认 |

---

## 6. 与 Sprint 5 的衔接（哪些已经就绪）

| Sprint 6 需要的 | Sprint 5 已经提供的 |
|---|---|
| 中间件容器 | `docker-compose.yml` 4 个服务 + healthcheck + `restart: unless-stopped` |
| 数据库迁移 | Alembic 基线；`alembic check` 在 MySQL 上通过 |
| 异步任务 | Celery 代码就绪（`TASK_BACKEND=celery`），只差 worker 容器 |
| 指标数据源 | `/metrics` 9 个指标（含 LLM/rerank 计数） |
| 限流保护 | 已生效（一旦 `REDIS_ENABLED=true`） |
| 部署文档的素材 | `.env.example` 已含全部配置项与说明 |

**⚠️ 没有就绪、必须在 Sprint 6 处理的**：
- 镜像与 `.dockerignore`（一个都没有）
- nginx 配置（SSR/SPA 与 SSE 都靠它）
- CI（完全没有）
- 管理后台前端（完全没有）
- `role` 的枚举与校验（现在任意字符串都能存进去）
