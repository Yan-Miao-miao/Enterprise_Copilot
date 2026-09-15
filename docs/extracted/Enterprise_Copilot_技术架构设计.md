
Enterprise Copilot 技术架构设计 v1.0
1. 总体架构
系统采用前后端分离架构。前端负责用户交互，后端使用 FastAPI 提供 API 服务，Agent 层负责智能决策，RAG 层负责企业知识检索，业务服务层负责企业数据访问，基础设施层提供缓存、消息队列、数据库和监控能力。

核心链路：用户 -> Web -> FastAPI -> Agent -> RAG Tool / Business Tool -> 数据源 -> LLM -> 返回结果。
2. 后端分层设计
推荐目录结构：
backend/
├── api/          接口层
├── schemas/      请求响应模型
├── services/     业务逻辑层
├── repositories/ 数据访问层
├── models/       数据库模型
├── agent/        Agent相关逻辑
├── rag/          检索增强生成模块
├── tasks/        Celery异步任务
├── core/         配置、安全、日志
└── tests/        测试代码
3. Agent 架构
采用 LangGraph 构建 Agent 工作流。

用户输入后，Agent 判断任务类型：
1. 企业知识问题 -> 调用 Knowledge Search Tool。
2. 个人业务数据 -> 调用 SQL/Business Tool。
3. 工作任务 -> 调用 Workflow Tool。

Agent负责规划和工具选择，具体业务由 Tool 和 Service 完成。
4. RAG Pipeline
文档上传后进入异步处理流程：
上传文件 -> 文档解析 -> 文本切分 -> Embedding -> 向量存储。

查询流程：
用户问题 -> Query Rewrite -> Hybrid Retrieval(BM25+Vector) -> Rerank -> Context -> LLM回答。

返回结果包含答案和来源引用。
5. 数据存储设计
MySQL：保存用户、权限、业务数据、聊天记录、任务状态。

Qdrant：保存文档Chunk及Embedding。

Redis：缓存、会话状态、限流、分布式锁。

RabbitMQ：处理异步任务消息。
6. 异步任务设计
适合异步处理的任务：
- 文档解析
- Embedding生成
- 大规模知识库导入
- 报告生成

流程：FastAPI提交任务 -> RabbitMQ -> Celery Worker执行 -> 更新任务状态。
7. 工程化设计
包括：
- Docker Compose部署
- pytest测试
- GitHub Actions CI
- 日志系统
- Prometheus/Grafana监控
- OpenTelemetry链路追踪
- JWT认证与RBAC权限控制

