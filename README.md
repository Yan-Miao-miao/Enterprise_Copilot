# Enterprise Copilot

企业知识库 Copilot —— 一个用 FastAPI + Vue 3 从零实现的**企业级 AI 助手**：把公司文档变成可检索的知识库，用 RAG 回答带出处的问题，用 Agent 调用业务工具（查员工、请假、项目），并支持多租户隔离、RBAC、限流与异步任务。

> 项目的完整设计、决策记录与施工笔记在 [`docs/PROJECT_NOTES.md`](docs/PROJECT_NOTES.md)，代码里的注释也大量保留了「为什么这么做、踩过什么坑」。

## 功能

- **知识库**：上传 PDF / DOCX / TXT / Markdown → 解析 → 切分 → 向量化 → 入 Qdrant；支持网址导入
- **RAG 问答**：Hybrid Search（稠密向量 + BM25 稀疏，RRF 融合）→ Rerank 精排 → 带引用的回答；多轮追问先做 Query Rewrite
- **流式输出**：SSE 逐字返回，前端边收边渲染
- **Agent**：LangGraph 编排 + 工具注册表，工具涵盖知识库检索、员工信息、请假申请等业务操作
- **多租户**：项目（Project）维度的数据隔离，会话与检索两条路径都做了约束
- **认证与权限**：JWT 双 Token（access + refresh 轮换、黑名单吊销）、角色 RBAC
- **工程化**：Redis 限流与 Token 吊销、Celery 异步文档处理、Alembic 迁移、Prometheus `/metrics`
- **前端**：登录/注册、文档管理、智能问答、项目管理、管理后台

## 技术栈

| 层 | 选型 |
|---|---|
| 后端 | FastAPI、SQLAlchemy 2.0（async）、Pydantic v2、Alembic |
| 数据库 | MySQL 8.4（测试用内存 SQLite） |
| 向量库 | Qdrant（本地嵌入式 / 容器两种模式） |
| LLM | DeepSeek（OpenAI 兼容协议，`base_url` 可换供应商） |
| Embedding / Rerank | 硅基流动 `BAAI/bge-m3` + `bge-reranker-v2-m3` |
| Agent | LangGraph + LangChain Core |
| 中间件 | Redis（限流/吊销/结果后端）、RabbitMQ + Celery（异步任务） |
| 前端 | Vue 3 + Vite + vue-router |
| 可观测 | structlog、prometheus-client |

## 请求链路

```mermaid
flowchart LR
    U[浏览器 Vue 3] -->|HTTP / SSE| API[FastAPI]
    API --> AUTH[JWT 认证 + RBAC]
    AUTH --> CHAT[Chat / RAG]
    AUTH --> DOC[文档管理]
    CHAT --> AGENT[LangGraph Agent]
    AGENT --> TOOLS[工具: 知识库 / 员工 / 请假]
    TOOLS --> RAG[Hybrid Search + Rerank]
    RAG --> QD[(Qdrant)]
    DOC --> Q[(Celery 队列)]
    Q --> WORKER[Worker: 解析 + 向量化]
    WORKER --> QD
    API --> DB[(MySQL)]
    API --> R[(Redis)]
```

## 快速开始

### 1. 起中间件

```bash
docker compose up -d
docker compose ps     # mysql / redis / rabbitmq / qdrant 都应为 healthy
```

### 2. 配置环境变量

```bash
cp backend/.env.example backend/.env
```

然后按需填写 `.env`：`JWT_SECRET_KEY`、`LLM_API_KEY`（[DeepSeek](https://platform.deepseek.com)）、`EMBEDDING_API_KEY` / `RERANK_API_KEY`（[硅基流动](https://cloud.siliconflow.cn/account/ak)）。`.env` 已被 `.gitignore` 排除，真实密钥不会进版本库。

### 3. 后端

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt   # Windows
# source .venv/bin/activate && pip install -r requirements.txt # macOS / Linux

cd backend
..\.venv\Scripts\python.exe -m alembic upgrade head
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

接口文档：<http://127.0.0.1:8000/docs>，健康检查 `/api/v1/health`，指标 `/metrics`。

### 4. 前端

```bash
cd frontend
npm install
npm run dev     # http://localhost:5173
```

## 目录结构

```
backend/
  app/
    api/v1/       # 路由：auth / documents / chat / search / projects / admin / health
    agent/        # LangGraph 编排层、工具注册表与工具实现
    rag/          # 解析、切分、向量化、混合检索、重排、Prompt、SSE
    models/       # SQLAlchemy 模型
    repositories/ # 数据访问层
    services/     # 业务逻辑
    core/         # 配置、DB、安全、限流、Redis、重试、指标
    tasks/        # Celery 应用与文档处理任务
  alembic/        # 数据库迁移
  tests/          # pytest 用例
frontend/src/     # Vue 3 页面、组件与 API 封装
docs/             # PRD、架构设计、各 Sprint 施工图、类图
evaluation/       # RAG 检索评测集、基线指标与对比脚本
scripts/          # 类图生成、端到端冒烟脚本
```

## 测试

```bash
cd backend
..\.venv\Scripts\python.exe -m pytest
```

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/PROJECT_NOTES.md`](docs/PROJECT_NOTES.md) | 项目事实来源：目标、技术决策、进度、踩坑记录 |
| [`docs/sprint2_design.md`](docs/sprint2_design.md) | 知识库系统：状态机、数据模型、接口边界 |
| [`docs/sprint4_design.md`](docs/sprint4_design.md) | Agent 能力：12 项决策、实现指南 |
| [`docs/sprint5_design.md`](docs/sprint5_design.md) | 企业工程化：迁移顺序、中间件决策 |
| [`docs/sprint6_design.md`](docs/sprint6_design.md) | 部署 |
| [`docs/diagrams/class-diagram.svg`](docs/diagrams/class-diagram.svg) | 后端类图（由 `scripts/gen_class_diagram.py` 生成） |
| [`evaluation/README.md`](evaluation/README.md) | 检索评测：语料、问题集、基线指标 |

## 说明

这是一个**学习 + 作品集**项目：每个 Sprint 都先写设计文档再实现，决策理由和失败经验都留在代码注释与 `docs/` 里。示例数据为虚构，仓库中不含任何真实密钥或用户数据。
