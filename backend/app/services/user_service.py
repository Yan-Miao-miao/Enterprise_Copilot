from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.user_repository import UserRepository
from app.schemas.user import UserCreate
from app.models.user import User
from app.core.security import hash_password, verify_password
from app.core.exceptions import UserAlreadyExistsError
from app.schemas.user import UserLogin
from app.core.exceptions import InvalidCredentialsError

class UserService:
    def __init__(self, db: AsyncSession) -> None:
        self.repo = UserRepository(db)
        self.db = db

    async def register(self, data: UserCreate) -> User:
        '''注册新用户'''
        if await self.repo.get_by_username(data.username) is not None:
            raise UserAlreadyExistsError("用户名已被占用")
        if data.email is not None and await self.repo.get_by_email(data.email) is not None:
            raise UserAlreadyExistsError("邮箱已被占用")

        hashed = hash_password(data.password)

        user = await self.repo.create(
            username = data.username,
            password_hash = hashed,
            email = data.email,
            full_name = data.full_name,
        )
        return user

    async def authenticate(self, data: UserLogin) -> User:
        user = await self.repo.get_by_username(data.username)
        if user is None:
            raise InvalidCredentialsError()
        if not verify_password(data.password, user.password_hash):
            raise InvalidCredentialsError()
        if not user.is_active:
            raise InvalidCredentialsError()
        return user