"""API v1 路由汇总。

所有 v1 版本的接口都注册到这个 router，再由 main.py 统一挂载。
好处：将来出 v2 时，只需新建一个 v2/router.py，v1 保持不动，
不会因为升级接口而破坏已有客户端。
"""

from fastapi import APIRouter

from app.api.v1 import health, auth, admin, projects, documents, search, chat

api_router = APIRouter()

# Sprint 1 起会陆续加入：
#   api_router.include_router(auth.router, prefix="/auth", tags=["认证"])
#   api_router.include_router(documents.router, prefix="/documents", tags=["知识库"])
#   api_router.include_router(chat.router, prefix="/chat", tags=["问答"])

api_router.include_router(health.router)

api_router.include_router(auth.router)

api_router.include_router(admin.router)

# 项目必须排在文档之前注册 —— 目前两条路径不冲突（/projects vs /documents），
# 但顺序写对能避免将来加了 /projects/{id}/documents 之类嵌套路由时出现
# 「被 /{document_id} 抢先匹配」这种极难排查的问题。
api_router.include_router(projects.router)

api_router.include_router(documents.router)

api_router.include_router(search.router)

api_router.include_router(chat.router)