"""pytest 全局配置与共享 fixture。"""

from __future__ import annotations

import sys
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# 让测试能 import app.* —— 把 backend/ 加入模块搜索路径
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings  # noqa: E402
from app.core.db import Base, enable_sqlite_foreign_keys, get_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def isolate_qdrant(tmp_path_factory: pytest.TempPathFactory) -> None:
    """把向量库路径指向临时目录，避免与正在运行的开发服务器抢锁。

    ⚠️ 这个 fixture 不是可有可无的：

        Qdrant 本地模式**同一个存储路径只允许一个 client**。默认配置指向
        backend/data/qdrant，而开发服务器（uvicorn）会一直占着它的锁。
        只要开发服务器开着，任何真的构造 QdrantVectorStore 的测试都会炸：

            RuntimeError: Storage folder ...\\backend\\data\\qdrant
            is already accessed by another instance of Qdrant client.

        表现为「测试莫名其妙失败」，而且**只有在开发服务器运行时才复现** ——
        测试不该依赖这种外部状态。

        顺带还有一个更重要的理由：测试绝不该碰开发者真实的向量库目录。
        万一测试里写了什么破坏性操作，真实数据就没了。

    QDRANT_PATH 用绝对路径：resolved_qdrant_path 对绝对路径原样返回，
    不会再去拼 backend/ 前缀。
    """
    original = settings.QDRANT_PATH
    settings.QDRANT_PATH = str(tmp_path_factory.mktemp("qdrant"))
    yield
    settings.QDRANT_PATH = original


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """提供一个内存数据库会话。

    为什么用内存 SQLite：
    - 测试跑完即销毁，不会污染开发用的 data/app.db
    - 每个测试都是全新的数据库，测试之间互不影响

    为什么需要 StaticPool：
    SQLite 的 ":memory:" 数据库存在于**单个连接**的生命周期内。
    默认连接池会开多个连接，导致建表在连接 A、查询在连接 B，
    结果就是 "no such table" 这种诡异错误。
    StaticPool 强制所有请求复用同一个连接，问题消失。
    """
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # 必须和应用的引擎一样开启外键约束，否则测试环境与生产行为不一致：
    # MySQL 默认强制外键，SQLite 默认不强制 —— 不统一就会出现
    # 「测试全绿，换 MySQL 后突然报错」。详见 core/db.py 的说明。
    enable_sqlite_foreign_keys(engine)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """提供测试用的 HTTP 客户端，直接调用 FastAPI 应用，无需启动服务器。

    ASGITransport 的作用：让 httpx 绕过网络层，直接调用 ASGI 应用。
    比启动真实服务器快得多，也不需要占用端口。
    """

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        # 用测试专用的内存数据库替换真实的数据库依赖
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()
