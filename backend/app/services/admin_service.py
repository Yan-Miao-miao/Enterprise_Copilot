"""管理后台的业务逻辑。

============= 这个文件的核心是三条防线 =============

管理接口能改**权限**，所以它本身必须比业务接口更小心：

    ① 不能改自己
       一次误操作把自己降级或禁用，就没人能管了。
       这不是"理论上可能"—— 界面上自己那一行最显眼，最容易点错。

    ② 目标等级必须**严格低于**操作者
       防止同级互改。两个 admin 能互相降级的话，系统会陷入
       「谁最后点得快谁说了算」。代价是 admin 提上去的 admin 收不回来，
       需要 superadmin 处理 —— 见 `core/roles.py` 的说明。

    ③ 操作后必须还有可用的管理员
       前两条已经覆盖了大部分情况，但这是**独立的兜底**：
       规则改了、或者库里本来就只有一个人，都可能绕过前两条。
       所以每次改动后再数一遍。

============= 为什么这些规则写在 service 而不是接口 =============

接口层只该做 HTTP 的事（解析、状态码）。而「谁能改谁」是业务规则，
将来 CLI 脚本、批量导入也要遵守同一套 —— 放在接口里就守不住了。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DocumentNotFoundError
from app.core.logging import get_logger
from app.core.roles import (
    AdminOperationError,
    normalize_role,
    role_level,
)
from app.models.conversation import Conversation, Message
from app.models.document import Document, DocumentStatus
from app.models.project import Project
from app.models.user import User
from app.repositories.user_repository import UserRepository

logger = get_logger(__name__)


class AdminService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.users = UserRepository(db)

    # -----------------------------------------------------------------------
    # 用户管理
    # -----------------------------------------------------------------------
    async def list_users(
        self, *, limit: int, offset: int, keyword: str | None = None
    ) -> tuple[list[User], int]:
        """分页列出用户，返回 (这一页, 总数)。"""
        rows = await self.users.list_page(limit=limit, offset=offset, keyword=keyword)
        total = await self.users.count(keyword=keyword)
        return rows, total

    async def change_role(self, *, actor: User, user_id: int, role: str) -> User:
        """改一个用户的角色。

        Raises:
            InvalidRoleError: 角色名不在白名单。
            DocumentNotFoundError: 目标用户不存在（复用 404，不新造一个）。
            AdminOperationError: 改自己 / 越级 / 会锁死系统。
        """
        new_role = normalize_role(role)
        target = await self._get_target(user_id)

        self._assert_can_manage(actor, target, action="把角色改成别的")

        if target.role == new_role:
            # 幂等：已经是这个角色就不算错，直接返回。
            # 报错反而让前端要额外判断"是不是没变"。
            return target

        # ⚠️ 先不提交：改完要验一遍"还有没有管理员"，
        #    发现不对时才能真的回滚掉（见 _assert_admins_remain）。
        await self.users.set_role(target.id, new_role, commit=False)
        await self._assert_admins_remain()
        await self.db.commit()

        logger.info(
            "管理员修改角色",
            actor_id=actor.id,
            actor_role=actor.role,
            target_id=target.id,
            old_role=target.role,
            new_role=new_role,
        )
        return await self._get_target(user_id)

    async def change_active(
        self, *, actor: User, user_id: int, is_active: bool
    ) -> User:
        """启用 / 停用账号。

        ⚠️ 停用是**立即生效**的：`get_current_user` 每次请求都从库里读
           `is_active`，所以对方的旧 token 马上失效，不需要等它过期。

        ⚠️ 停用不等于删除：数据（项目、文档、会话）全部保留。
           所以这是可逆操作 —— 删用户才是不可逆的，而这里刻意不提供。
        """
        target = await self._get_target(user_id)

        self._assert_can_manage(actor, target, action="启用或停用")

        if target.is_active == is_active:
            return target

        await self.users.set_active(target.id, is_active, commit=False)
        await self._assert_admins_remain()
        await self.db.commit()

        logger.info(
            "管理员改变账号状态",
            actor_id=actor.id,
            target_id=target.id,
            is_active=is_active,
        )
        return await self._get_target(user_id)

    # -----------------------------------------------------------------------
    # 统计
    # -----------------------------------------------------------------------
    async def stats(self) -> dict:
        """全局统计。

        ============= 这里刻意**不返回任何内容** =============

        只给数量，不给标题、文件名、用户名之外的任何东西 ——
        因为「管理员能看全局数字」和「管理员能读别人的资料」是两件事。
        后者需要审计日志，已明确延后。

        ⚠️ 每个数字都是**一条 COUNT**，不加载任何行。
           用 `len(select(...).all())` 的写法在数据多时会把整表读进内存。
        """
        async def count(model, *where) -> int:
            stmt = select(func.count()).select_from(model)
            for cond in where:
                stmt = stmt.where(cond)
            return int((await self.db.execute(stmt)).scalar_one())

        by_role = await self.users.count_by_role()

        return {
            "users": {
                "total": await count(User),
                "active": await count(User, User.is_active.is_(True)),
                "by_role": by_role,
            },
            "projects": {
                "total": await count(Project),
            },
            "documents": {
                "total": await count(Document),
                # 失败数单独给出：这是运维最需要看的一个数字
                # （失败 = 用户上传了东西但检索不到，用户自己看不出来）
                "failed": await count(Document, Document.status == DocumentStatus.FAILED),
                "ready": await count(Document, Document.status == DocumentStatus.READY),
            },
            "conversations": {
                "total": await count(Conversation),
                "messages": await count(Message),
            },
        }

    # -----------------------------------------------------------------------
    # 内部：三条防线
    # -----------------------------------------------------------------------
    async def _get_target(self, user_id: int) -> User:
        target = await self.users.get_by_id(user_id)
        if target is None:
            # 复用 404：管理接口也不该泄漏"这个 id 有效"
            raise DocumentNotFoundError("用户不存在")
        return target

    @staticmethod
    def _assert_can_manage(actor: User, target: User, *, action: str) -> None:
        """防线 ①②：不能改自己，目标等级必须严格低于自己。"""
        if actor.id == target.id:
            raise AdminOperationError(
                f"不能{action}自己 —— 避免一次误操作把自己降权或禁用，"
                "导致系统再没人能管理。如需变更请联系更高级别的管理员。"
            )

        actor_level = role_level(actor.role)
        target_level = role_level(target.role)

        if target_level >= actor_level:
            raise AdminOperationError(
                f"不能{action}同级别或更高级别的账号"
                f"（你是 {actor.role}，目标是 {target.role}）—— 同级互改会变成谁点得快谁说了算。"
            )

    async def _assert_admins_remain(self) -> None:
        """防线 ③：改动之后必须还有可用的管理员。

        ⚠️ 这是**独立兜底**，不依赖前两条规则：
           规则将来可能调整，而"系统必须有人能管"这条不能破。

        ⚠️ 调用方必须用 `commit=False` 写入，本方法在**提交之前**检查 ——
           这样回滚才真的能撤掉改动。
           （第一版写成"写完再检查"，而写入已经 commit，
             rollback 根本撤不回来 —— 系统会真的锁死。
             这个 bug 是写的过程中发现的，不是测试抓到的。）
        """
        remaining = await self.users.count_active_admins()
        if remaining < 1:
            await self.db.rollback()
            raise AdminOperationError(
                "这次操作会让系统里没有任何可用的管理员，已拒绝并回滚。"
                "请先指定另一个管理员。"
            )
