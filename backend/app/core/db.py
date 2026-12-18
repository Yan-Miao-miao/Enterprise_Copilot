"""数据库连接与会话管理。

架构说明（这是个重要设计点，但保持简短）：
    engine      -> 全局唯一，管理连接池，进程启动时创建一次
    sessionmaker-> 会话工厂，每个请求创建一个 Session
    get_db()    -> FastAPI 依赖注入用的生成器，请求结束自动关闭会话

为什么 Session 必须「一个请求一个」而不是全局共享：
SQLAlchemy 的 Session 内部维护身份映射（identity map）和事务状态，不是线程安全的。
多个请求共用一个 Session 会导致事务互相污染、数据串台。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime, timezone

from sqlalchemy import DateTime, event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。

    Sprint 1 定义模型时继承它：
        class User(Base):
            __tablename__ = "users"
            ...
    """


class AwareDateTime(TypeDecorator[datetime]):
    """带时区的 datetime：读出来时自动补回 UTC。

    ⚠️ 为什么必须用它，而不是直接用 DateTime(timezone=True)
        SQLite 没有原生 datetime 类型，SQLAlchemy 会把值存成**不带偏移量**
        的字符串；MySQL 的 DATETIME 同样不保存时区。
        结果是：写进去是 aware，**读出来却变成 naive** —— 时区信息在
        第一次读库时就丢了，而且不报任何错。

    实测（Sprint 2 发现）：
        数据库里存的字符串   : 2026-09-25 15:37:25.243142   ← 无时区
        commit 前（Python 端）: 2026-09-25 15:37:25.243144+00:00  tzinfo=UTC
        读回来之后            : 2026-09-25 15:37:25.243144       tzinfo=None

    两个具体后果：
        1. API 返回 "2026-09-25T15:37:37.480783" —— 值其实是 UTC，
           但 JSON 里没有 Z 也没有 +00:00，前端 new Date(...) 会按
           **本地时间**解析，中国时区直接差 8 小时。
        2. naive 与 aware 无法比较，会抛
           TypeError: can't compare offset-naive and offset-aware datetimes

    为什么用 TypeDecorator 而不是换列类型：
        它的 impl 仍是 DateTime(timezone=True)，生成的 DDL 与原来**完全相同**
        （SQLite 与 MySQL 都是 DATETIME），所以**不需要数据迁移** ——
        改动纯粹在 Python 侧。
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: object
    ) -> datetime | None:
        """写入数据库前校验：必须是带时区的时间。

        为什么要报错而不是静默当 UTC 处理：
            传进来 naive datetime 意味着「不知道这是哪个时区的时间」。
            静默假定 UTC 会把一个明确的错误变成一条悄悄存错的数据 ——
            以后排查时完全看不出问题出在哪。直接报错，让写代码的人
            当场改成 datetime.now(timezone.utc)。
        """
        if value is not None and value.tzinfo is None:
            raise ValueError(
                "写入数据库的 datetime 必须带时区："
                "请用 datetime.now(timezone.utc)，不要用 datetime.now()"
            )
        return value

    def process_result_value(
        self, value: datetime | None, dialect: object
    ) -> datetime | None:
        """从数据库读出后，把丢失的 UTC 时区补回去。"""
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


def enable_sqlite_foreign_keys(target_engine: AsyncEngine) -> None:
    """为 SQLite 引擎的每个连接开启外键约束。

    ⚠️ 为什么必须显式开启
    SQLite 默认 `PRAGMA foreign_keys=OFF`。这意味着 CREATE TABLE 里的
    `FOREIGN KEY` 只是一句**文档说明，不产生任何约束** ——
    插入 `uploaded_by=999999`（根本不存在的用户）不会报错。

    后果非常隐蔽：你以为数据有完整性保障，实际上早就脏了，
    而且脏数据是**悄悄**积累的，等发现时已经很难清理。

    ⚠️ 为什么必须在测试环境也开启（这一点最关键）
    MySQL **默认强制**外键约束。如果只在应用里开、测试引擎没开，
    就会出现「测试全绿，Sprint 5 换成 MySQL 后突然大面积报错」——
    而且那时你面对的是已经积累了几个月的脏数据，修复成本极高。
    所以 tests/conftest.py 里的内存引擎也必须调用本函数。

    为什么用事件监听而不是 URL 参数
    aiosqlite 不支持通过 URL query 传 PRAGMA，只能在每个连接建立后执行。

    为什么监听 sync_engine
    SQLAlchemy 的事件系统是同步的，AsyncEngine 底层包着一个同步引擎，
    事件要挂在那一层上。
    """

    @event.listens_for(target_engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: object, connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _build_engine() -> AsyncEngine:
    """创建异步引擎。

    SQLite 与 MySQL 的连接参数差异很大，这里做条件分支：
      - SQLite 不支持连接池大小配置，传了会报错
      - MySQL 需要连接池来复用以降低握手开销
    """
    if settings.is_sqlite:
        # SQLite 的连接参数通过 URL query 传递（aiosqlite 驱动）
        sqlite_engine = create_async_engine(
            settings.resolved_database_url,
            echo=settings.DATABASE_ECHO,
            # SQLite 默认禁止跨线程使用连接，FastAPI 的协程调度会触发这个限制
            connect_args={"check_same_thread": False},
        )
        # 不开启的话，模型里的 ForeignKey 等于没写（见上面的说明）
        enable_sqlite_foreign_keys(sqlite_engine)
        return sqlite_engine

    return create_async_engine(
        settings.resolved_database_url,
        echo=settings.DATABASE_ECHO,
        pool_size=settings.DATABASE_POOL_SIZE,
        max_overflow=settings.DATABASE_MAX_OVERFLOW,
        # 防止 MySQL 8 小时后自动断开空闲连接导致的 "server has gone away"
        pool_recycle=3600,
        # ⚠️ `pool_pre_ping` 对 MySQL 是**默认关闭**的（不是省事，是必须）：
        #
        #    `MySQLDialect_aiomysql` 继承自 pymysql 方言，而继承来的 `do_ping`
        #    是**同步**实现 —— 它调 `dbapi_connection.ping()`，但 aiomysql 的
        #    连接需要 `ping(reconnect)`。于是在**每次从池里取连接**时抛：
        #
        #        TypeError: AsyncAdapt_aiomysql_connection.ping()
        #                   missing 1 required positional argument: 'reconnect'
        #
        #    这个错**只在真的连 MySQL 时出现，而且只在取连接那一刻**，
        #    看起来完全不像"配置项选错了"。（SQLite 分支用不到这个参数，
        #    所以之前一直没暴露。实测踩到。）
        #
        #    替代保障：
        #      - `pool_recycle=3600` 主动回收空闲连接（这是主线）
        #      - MySQL 自己的 `wait_timeout`
        #    `connect_args` 里再加一个 `init_command` 让服务端把超时调长，
        #    双保险（见下）。
        pool_pre_ping=False,
        connect_args={"init_command": "SET SESSION wait_timeout=28800"},
    )


# 全局唯一引擎与会话工厂
engine: AsyncEngine = _build_engine()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    # expire_on_commit=False 很重要：
    # 默认 True 时，commit 后对象的所有属性会失效，再访问会触发新的查询。
    # 在异步场景下这种隐式 IO 会导致 MissingGreenlet 错误。
    expire_on_commit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入：为每个请求提供独立的数据库会话。

    用法：
        @router.get("/users")
        async def list_users(db: AsyncSession = Depends(get_db)):
            ...

    异常安全：即使接口抛异常，finally 也会关闭会话，不会泄漏连接。
    这里不做自动 commit —— 由业务代码显式提交，避免「意外写入」。
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            # 出错时回滚，保证不会留下半完成的事务
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db() -> None:
    """建表。

    注意：这是开发期的便捷方式（create_all）。
    Sprint 5 会引入 Alembic 做正式的数据库迁移 ——
    create_all 只会「创建不存在的表」，**不会修改已有表结构**，
    所以一旦线上有数据就不能再靠它改 schema。
    """
    # ⚠️ 关键步骤：必须先 import 所有模型，它们才会注册到 Base.metadata。
    #
    # SQLAlchemy 的模型类只在「被 import 时」才向 Base.metadata 注册自己。
    # 如果这里不导入，create_all 看到的 metadata 是空的，
    # 表就永远不会被创建 —— 而且不会有任何报错，只是查询时报 "no such table"。
    #
    # 这个 import 必须写在函数内部而不是文件顶部：
    # 放在顶部会导致循环导入（models.user 需要从本模块导入 Base）。
    #
    # 📌 每新增一个模型，都要在这里补上导入。
    # 📌 每新增一个模型，都要在 app/models/__init__.py 里导出
    #    （那才是真正决定建表的地方 —— 导入 app.models 包会执行它，
    #     它会导入全部模型，从而注册到 Base.metadata）。
    #    这里顺带列出来只是让"有哪些模型"一眼可见。
    from app.models import (  # noqa: F401
        user,
        project,
        document,
        conversation,
        employee,
        leave_request,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("数据库初始化完成", dialect=engine.dialect.name, tables=len(Base.metadata.tables))


async def close_db() -> None:
    """关闭引擎，释放所有连接。应用关闭时调用。"""
    await engine.dispose()
    logger.info("数据库连接已关闭")
