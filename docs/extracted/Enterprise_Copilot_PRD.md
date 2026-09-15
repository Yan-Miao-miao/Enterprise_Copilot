
Enterprise Copilot 产品需求文档 PRD v1.0
1. 产品背景
随着企业规模扩大，企业内部积累大量知识资产，包括技术文档、产品资料、管理制度、培训材料等。这些信息分散在不同系统中，员工获取信息成本较高。本项目旨在打造企业内部 AI 助手，通过自然语言交互查询企业知识，并结合业务数据和工具完成工作。
2. 产品定位
面向中小型企业的 AI 知识管理与智能办公助手。核心价值：降低员工查找信息成本，实现企业知识沉淀与工作流程智能化。
3. 用户角色
普通员工：查询企业知识、查询个人信息、创建申请。
管理员：管理企业知识库、上传和维护文档。
系统管理员：负责用户和系统配置。
4. 第一版核心功能
模块一：用户认证与权限。支持注册、登录、JWT、角色权限。

模块二：企业知识库管理。支持 PDF、Markdown、TXT、Word 上传，完成异步解析、切分、Embedding、向量存储。

模块三：AI 智能问答。支持 Agent 判断、RAG 检索、Rerank、LLM回答，并提供来源引用。

模块四：Agent 工具调用。第一版实现个人信息查询 Tool 和请假查询 Tool。

模块五：个人工作申请。实现请假申请 Workflow。

模块六：聊天记录与历史。保存用户会话和消息。
5. 第一版系统流程
用户 -> Web页面 -> FastAPI -> Agent -> RAG Tool / SQL Tool -> Vector DB / MySQL -> 返回结果。
6. 初步数据库设计
User：用户信息。
Document：知识库文档。
Conversation：会话。
Message：聊天消息。
LeaveRequest：请假申请。
7. 第一版明确不做
暂不实现多Agent、自动操作企业系统、OCR发票、多租户SaaS、Kafka、微服务架构。
8. 技术目标
FastAPI、asyncio、SQLAlchemy、MySQL、Redis、RabbitMQ、Celery、LangGraph、LangChain/LlamaIndex、Qdrant、BM25+Vector Search、Docker Compose、pytest。
9. 完成标准
用户登录；管理员上传文档；异步解析；知识库问答；答案引用；Agent工具调用；个人数据查询；请假申请；聊天历史保存。

