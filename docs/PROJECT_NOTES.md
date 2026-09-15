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

## 3. 已确认的关键决策

| # | 决策项 | 选择 | 理由 |
|---|---|---|---|
| D1 | 协作方式 | **讲解为主 + AI 提供骨架代码**，核心逻辑留 TODO 由本人实现，AI 负责 review | 以学为主，避免变成「看 AI 写代码」 |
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
| Sprint 0 | 项目初始化：工程骨架、配置管理、日志、数据库连接、Docker 环境 | 🔄 进行中 |
| Sprint 1 | 用户系统：注册登录、JWT、角色权限、MySQL 模型 | ⬜ 未开始 |
| Sprint 2 | 知识库系统：上传、解析、Chunk、Embedding、向量存储 | ⬜ 未开始 |
| Sprint 3 | RAG 问答：对话接口、Hybrid Search、Reranker、引用来源、历史 | ⬜ 未开始 |
| Sprint 4 | Agent 能力：LangGraph、Tool Calling、多轮上下文 | ⬜ 未开始 |
| Sprint 5 | 企业工程化：Redis、RabbitMQ、Celery、限流、重试 | ⬜ 未开始 |
| Sprint 6 | 产品化：RBAC、管理后台、Docker 部署、测试、监控、RAG 评估 | ⬜ 未开始 |

---

## 附：Sprint 0 任务清单

- [ ] 创建项目仓库结构（backend/ frontend/ docs/ 等）
- [ ] Python 虚拟环境与依赖管理
- [ ] FastAPI 应用初始化（分层目录 + 健康检查接口）
- [ ] 配置管理（pydantic-settings + .env）
- [ ] 数据库连接（SQLAlchemy 异步 + SQLite）
- [ ] 结构化日志
- [ ] Docker 环境验证（Docker Desktop 可用）
- [ ] 打通 DeepSeek API 连通性验证脚本
