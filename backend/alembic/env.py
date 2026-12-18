"""Alembic 运行环境（Sprint 5 Step 5.1）。

============= 这个文件干了三件"不写就会出事"的事 =============

1. **必须 import `app.models`**，否则 `Base.metadata` 是**空的**，
   于是 autogenerate 会生成一份"**删除所有表**"的迁移 ——
   而且它看起来完全正常。`core/db.py::init_db` 的注释记着同一个坑
   （不导入模型就没有表，且不报错）。

2. **数据库地址从 `settings` 读，不写在 alembic.ini 里**。
   写在 ini 里的话，就会出现"应用连 A 库、迁移改 B 库"这种事 ——
   而且两边都不会报错。ini 里那一行已经被注释掉了。

3. **SQLite 要开 `render_as_batch=True`**。SQLite 的 ALTER 能力极弱
   （不能改列类型、不能加约束），Alembic 的 batch 模式会用
   "建新表 → 拷数据 → 换名"来绕过。不开的话，将来某次迁移会在
   SQLite 上直接报错，而那份迁移在 MySQL 上明明是对的。

⚠️ 关于 async：本项目的引擎是 async（aiosqlite / aiomysql），
   所以模板用的是 Alembic 的 `async` 版本（`alembic init -t async`）。
   同步的逻辑放在 `do_run_migrations` 里，由 `run_sync` 丢进异步连接执行。
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# ⚠️ 这一行是"让 metadata 不为空"的关键，别删。
#    导入包会执行 app/models/__init__.py，它导入全部模型并注册到 Base.metadata。
#    在 env.py 里可以放文件顶部（不像 core/db.py 那样有循环导入问题，
#    因为 env.py 不被应用代码导入）。
import app.models  # noqa: F401
from app.core.config import settings
from app.core.db import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 用应用自己的配置覆盖 ini 里的地址。这样"迁移的库"和"应用连的库"必然一致。
config.set_main_option("sqlalchemy.url", settings.resolved_database_url)

target_metadata = Base.metadata


def _common_context_kwargs() -> dict:
    """online / offline 共用的配置。

    `compare_type=True`：autogenerate 默认**不检测列类型变化**，
        所以"把 String(50) 改成 String(100)"这类改动会被静默忽略 ——
        迁移文件里什么都不生成，而你以为已经改过了。
    """
    return {
        "target_metadata": target_metadata,
        "compare_type": True,
        # SQLite 的 ALTER 能力极弱，batch 模式用"重建表"绕过（见模块 docstring 第 3 条）
        "render_as_batch": settings.is_sqlite,
    }


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不连库。"""
    context.configure(
        url=settings.resolved_database_url,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **_common_context_kwargs(),
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, **_common_context_kwargs())
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
