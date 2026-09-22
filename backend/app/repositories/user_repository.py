from app.models.user import User
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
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
        """按邮箱查询。注册时检查邮箱是否已占用。"""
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

