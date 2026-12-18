from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.user_repository import UserRepository
from app.schemas.user import UserCreate
from app.models.user import User
from app.core.security import hash_password, verify_password
from app.core.exceptions import UserAlreadyExistsError
from app.schemas.user import UserLogin
from app.core.exceptions import InvalidCredentialsError
from app.services.project_service import ProjectService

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

        # 注册完立刻给一个默认项目。
        #
        # ⚠️ 为什么必须现在建，而不是等用户第一次上传时懒创建：
        #    没有项目的话，前端登录进来是一片空白 —— 既没有项目可点，
        #    也没有上传入口（上传要指定项目）。用户会以为系统坏了。
        #    而「懒创建」会把一次写入藏在读路径里，更难理解。
        #
        # 失败时整个注册回滚吗？不 —— 用户已经建好了，项目没建成
        # 只是让他多点一步「新建项目」，不该因此判定注册失败。
        # 所以这里不吞异常：真出错时让 500 暴露出来，
        # 而不是留下一个「注册成功但用不了」的账户。
        await ProjectService(self.db).ensure_default(user.id)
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