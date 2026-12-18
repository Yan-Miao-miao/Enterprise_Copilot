from app.models.user import User
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from app.core.exceptions import UserAlreadyExistsError

class UserRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_by_username(self, username: str) -> User | None:
        """按用户名查询。登录和注册查重都要用。"""
        stmt = select(User).where(User.username == username)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        """按邮箱查询。注册时检查邮箱是否已被占用。"""
        stmt = select(User).where(User.email == email)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_id(self, user_id: int) -> User | None:
        """按 id 查询。Sprint 1.6 校验 token 后要查用户。"""
        return await self.db.get(User, user_id)

    async def create(self, **fields) -> User:
        """插入新用户并返回。注意要 commit 和 refresh。"""
        user = User(**fields)
        self.db.add(user)
        try:
            await self.db.commit()
        except IntegrityError as e:
            await self.db.rollback()
            raise UserAlreadyExistsError("用户名或邮箱已存在") from e
        await self.db.refresh(user)
        return user

    async def list_all(self) -> list[User]:
        stmt = select(User).order_by(User.id)
        result = await self.db.execute(stmt)
        users = result.scalars().all()
        return users

    # -----------------------------------------------------------------------
    # 管理后台用（P6）
    # -----------------------------------------------------------------------
    async def list_page(
        self, *, limit: int, offset: int, keyword: str | None = None
    ) -> list[User]:
        """分页列出用户，可按用户名/邮箱模糊搜索。

        ⚠️ 为什么必须 order_by(User.id)：SQL 不保证无排序时的返回顺序，
           顺序不稳定会让分页漏数据或重复（Sprint 2 踩过同样的坑）。

        ⚠️ 搜索用 `ilike`（大小写不敏感）并**转义 LIKE 通配符**：
           用户输入的 `%` 和 `_` 在 LIKE 里有特殊含义 —— 不转义的话
           搜 `_` 会匹配所有用户（看起来像"搜索没生效"）。
        """
        stmt = select(User)
        if keyword:
            pattern = "%" + _escape_like(keyword.strip()) + "%"
            stmt = stmt.where(
                User.username.ilike(pattern, escape="\\")
                | User.email.ilike(pattern, escape="\\")
            )
        stmt = stmt.order_by(User.id).limit(limit).offset(offset)
        return list((await self.db.execute(stmt)).scalars().all())

    async def count(self, *, keyword: str | None = None) -> int:
        """与 `list_page` 用**同一套过滤条件**的总数。

        ⚠️ 两处的条件必须一致，否则分页页码会算错 ——
           而症状只是"最后一页是空的"，很容易被当成没问题。
        """
        stmt = select(func.count()).select_from(User)
        if keyword:
            pattern = "%" + _escape_like(keyword.strip()) + "%"
            stmt = stmt.where(
                User.username.ilike(pattern, escape="\\")
                | User.email.ilike(pattern, escape="\\")
            )
        return int((await self.db.execute(stmt)).scalar_one())

    async def count_by_role(self) -> dict[str, int]:
        """按角色统计用户数（管理后台首页用）。"""
        stmt = select(User.role, func.count()).group_by(User.role)
        rows = (await self.db.execute(stmt)).all()
        return {str(role): int(n) for role, n in rows}

    async def count_active_admins(self) -> int:
        """统计**仍然可用**的管理员数量（admin + superadmin，且 is_active）。

        用途：防止最后一个管理员被降级或禁用，导致系统再也没人能管。
        ⚠️ 必须算上 superadmin —— 只数 admin 的话，
           把 admin 全降级了但还有 superadmin 时会被误判成"会锁死"。
        """
        from app.core.roles import ADMIN_ROLES

        stmt = select(func.count()).select_from(User).where(
            User.role.in_(ADMIN_ROLES), User.is_active.is_(True)
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def set_role(self, user_id: int, role: str, *, commit: bool = True) -> bool:
        """改角色。返回是否命中（False = 用户不存在）。

        为什么用 Core update 而不是"查出来再改属性"：
            一次往返、也不必把整行加载进内存。和 `update_status` 同一考虑。

        ⚠️ `commit=False` 是给「改完还要检查一次」的场景用的
           （见 AdminService 的防线 ③）。不这样的话，
           写完再发现"系统没有管理员了"，rollback 是撤不回来的 ——
           因为已经提交了。
        """
        result = await self.db.execute(
            update(User).where(User.id == user_id).values(role=role)
        )
        if commit:
            await self.db.commit()
        return result.rowcount > 0

    async def set_active(
        self, user_id: int, is_active: bool, *, commit: bool = True
    ) -> bool:
        """启用/停用账号。返回是否命中。

        ⚠️ 停用的效果是**立即生效**的：`get_current_user` 每次请求都从库里
           读 `is_active`（而不是编进 JWT），所以停用后旧 token 立刻失效。
           这是 Sprint 1 就定下的行为，有一条测试锁着。
        """
        result = await self.db.execute(
            update(User).where(User.id == user_id).values(is_active=is_active)
        )
        if commit:
            await self.db.commit()
        return result.rowcount > 0


def _escape_like(raw: str) -> str:
    """转义 LIKE 的通配符。

    ⚠️ 不转义的话：搜 `%` 匹配所有用户、搜 `_` 匹配任意单字符 ——
       用户会以为"搜索框没生效"，而实际上是通配符被当成了语法。
    """
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
