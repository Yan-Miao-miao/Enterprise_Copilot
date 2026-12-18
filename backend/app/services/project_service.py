"""项目的业务逻辑。

============= 这个类最重要的一个方法：`resolve` =============

所有「从请求里拿到的 project_id」都必须经过它，不许直接查库。
它同时完成三件事：

    1. 没传 project_id 时，落到用户的默认项目
    2. 传了但不是该用户的 → ProjectNotFoundError（404，不泄漏存在性）
    3. 返回**校验过的** Project 对象，调用方拿它的 id 去过滤数据

把这三件事收在一个方法里，是为了让「越权」只有一处实现。
分散写的话，一定会有某个接口忘了校验 —— 而那正是当前代码的现状
（`uploaded_by` 写了但从来没被读过）。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import InvalidProjectNameError, ProjectNotFoundError
from app.core.logging import get_logger
from app.core.storage import delete_stored_file
from app.models.project import Project
from app.rag.vector_store import get_vector_store
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.document_repository import DocumentRepository
from app.repositories.project_repository import ProjectRepository

logger = get_logger(__name__)

# 注册时自动创建的项目名。用户登录进来立刻就有东西可点，
# 而不是面对一个「必须先去建项目才能上传」的空界面。
DEFAULT_PROJECT_NAME = "我的项目"

NAME_MAX_LENGTH = 100


def normalize_name(raw: str) -> str:
    """把项目名整理成可存的形式，不合法就抛 400。

    为什么 strip：用户复制粘贴时常带首尾空格。不 strip 的话
    「 项目A 」和「项目A」是两个不同的名字，列表里看起来一模一样。

    为什么空名要报错而不是自动起个名：
        自动起名会让用户以为自己输入生效了，实际存的是别的东西 ——
        这种「静默改写用户输入」正是本项目反复避免的那类行为。
    """
    name = (raw or "").strip()
    if not name:
        raise InvalidProjectNameError("项目名不能为空")
    if len(name) > NAME_MAX_LENGTH:
        raise InvalidProjectNameError(f"项目名不能超过 {NAME_MAX_LENGTH} 个字符")
    return name


class ProjectService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = ProjectRepository(db)
        self.documents = DocumentRepository(db)
        self.conversations = ConversationRepository(db)
        self._store = None

    @property
    def store(self):
        """向量库，**懒加载**。

        ⚠️ 为什么不在 __init__ 里取：本类被注册流程用到（建默认项目），
           而注册跟向量库毫无关系。在 __init__ 里构造 client 意味着
           「注册一个用户也要连一次 Qdrant」—— 向量库没起来时连注册都会挂，
           而且每个请求都白建一个 client。

           只有 delete() 真的需要删向量，那时才建。
        """
        if self._store is None:
            self._store = get_vector_store()
        return self._store

    # -----------------------------------------------------------------------
    # 解析作用域
    # -----------------------------------------------------------------------
    async def resolve(self, user_id: int, project_id: int | None) -> Project:
        """把「请求里的 project_id（可能是 None）」解析成一个**校验过的**项目。

        Args:
            user_id: 当前登录用户。
            project_id: 请求带来的项目 id；None 表示「用我的默认项目」。

        Raises:
            ProjectNotFoundError: 项目不存在、不是该用户的、或者该用户
                一个项目都没有（此时提示他先建一个）。

        ⚠️ 为什么「没传」要落到默认项目，而不是报错要求必填：
            老客户端（以及上传页最简用法）不带这个参数。让它们继续
            可用，行为是「进你最早的那个项目」，这是唯一合理的默认。
            等前端做完项目切换，界面上会一直带着明确的 project_id。
        """
        if project_id is None:
            project = await self.repo.get_default(user_id)
            if project is None:
                # 一个项目都没有 —— 这不是「越权」，是「还没建」。
                # 但对外仍返回 404 + 明确文案，让用户知道该做什么。
                raise ProjectNotFoundError("你还没有任何项目，请先创建一个项目")
            return project

        project = await self.repo.get_owned(project_id, user_id)
        if project is None:
            raise ProjectNotFoundError()
        return project

    # -----------------------------------------------------------------------
    # 增删改查
    # -----------------------------------------------------------------------
    async def create(self, user_id: int, name: str) -> Project:
        return await self.repo.create(user_id=user_id, name=normalize_name(name))

    async def list_with_counts(
        self, user_id: int, *, limit: int = 50, offset: int = 0
    ) -> list[tuple[Project, int]]:
        """列出项目，并带上每个项目的文档数。

        返回 (项目, 文档数) 的列表，而不是把 count 塞进 Project 对象 ——
        那是**表里没有的字段**，塞进 ORM 对象会让「这个属性从哪来的」
        变得可疑，而且 save 时可能被当成列写回去。

        计数用一次 GROUP BY 拿全（见 count_documents_by_project），
        不是每个项目查一次。
        """
        projects = await self.repo.list_by_user(user_id, limit=limit, offset=offset)
        counts = await self.repo.count_documents_by_project([p.id for p in projects])
        return [(p, counts.get(p.id, 0)) for p in projects]

    async def get(self, user_id: int, project_id: int) -> Project:
        project = await self.repo.get_owned(project_id, user_id)
        if project is None:
            raise ProjectNotFoundError()
        return project

    async def get_with_count(self, user_id: int, project_id: int) -> tuple[Project, int]:
        """单个项目 + 它的文档数。

        为什么不复用 `list_with_counts` 再筛一个出来：
            那样为了一个计数要把用户的全部项目查一遍，
            项目多了就是白读。这里只查目标项目那一行。
        """
        project = await self.get(user_id, project_id)
        counts = await self.repo.count_documents_by_project([project.id])
        return project, counts.get(project.id, 0)

    async def rename(self, user_id: int, project_id: int, name: str) -> Project:
        # 先校验归属，再改名 —— 顺序不能反。
        # 反过来的话，一个越权请求也会真的改掉别人的项目名。
        await self.get(user_id, project_id)
        normalized = normalize_name(name)
        await self.repo.rename(project_id, normalized)
        updated = await self.repo.get_by_id(project_id)
        if updated is None:  # pragma: no cover - 并发删除才会走到
            raise ProjectNotFoundError()
        return updated

    async def delete(self, user_id: int, project_id: int) -> None:
        """删项目，**连同里面的全部资料**。

        ============= 为什么顺序是「向量 → 文件 → 记录」=============

        这是 Sprint 2 定下的规矩（见 DocumentService.delete_document），
        删项目只是把它放大到多个文档：

            先删记录的话，万一后面删向量失败，向量库里会残留这些 chunk，
            检索**仍然会命中它们**，而按 document_id 回查数据库得到 None ——
            用户看到「明明删了还在被引用」，开发者完全无从排查。

            反过来（先删向量），即使中途失败，记录还在，重试即可 ——
            三步都是幂等的。

        文件删除失败只记日志不中止：文件是惰性的（只占磁盘、不污染检索）。

        ⚠️ 会话也要一起删（P3 补上）：否则删了项目还留着它的聊天记录 ——
           那些会话的 project_id 指向一个已经不存在的项目，
           既列不出来（列表按项目过滤）、也删不掉，成为孤儿数据。
           顺序同样是「先消息、后会话」（消息表刻意没有级联）。
        """

        project = await self.get(user_id, project_id)

        documents = await self.documents.list_all_in_project(project.id)
        logger.info(
            "删除项目，开始清理资料",
            project_id=project.id,
            documents=len(documents),
        )

        # ⚠️ 按 **project_id** 一次删干净，而不是按文档清单逐个删。
        #
        # 理由：数据库里的文档清单未必等于向量库里的实际情况 ——
        # 如果曾经留下过孤儿向量（文档记录已删、向量还在），
        # 按清单逐个删就会**漏掉它们**，而这些残留会继续被检索命中
        # （只要 project_id 对得上），且从此无从清理。
        # 按 project_id 删是「以向量库自己的账为准」，一定删干净。
        await self.store.delete_by_project(project.id)

        for doc in documents:
            try:
                delete_stored_file(doc.stored_path)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "删除项目内文件失败", project_id=project.id, document_id=doc.id
                )

        for doc in documents:
            await self.documents.delete(doc.id)

        # 会话在文档之后删：两者互不依赖，但把「资料」放在「对话」前面，
        # 读日志时顺序与用户的心智一致（先没资料，再没对话）。
        deleted_conversations = await self.conversations.delete_by_project(project.id)

        await self.repo.delete(project.id)
        logger.info(
            "项目已删除",
            project_id=project.id,
            documents=len(documents),
            conversations=deleted_conversations,
        )

    # -----------------------------------------------------------------------
    # 注册时用
    # -----------------------------------------------------------------------
    async def ensure_default(self, user_id: int) -> Project:
        """确保用户有一个项目；没有就建一个默认的。幂等。

        用在注册流程里。为什么不直接在 UserService 里 new 一个 Project：
            「默认项目叫什么、要不要判断已存在」是项目的业务规则，
            放在这里才能保证「注册时建的」和「后来补建的」完全一致。
        """
        existing = await self.repo.get_default(user_id)
        if existing is not None:
            return existing
        return await self.repo.create(user_id=user_id, name=DEFAULT_PROJECT_NAME)
