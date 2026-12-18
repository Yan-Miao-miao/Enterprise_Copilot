"""把 SQLite 里的数据搬到 MySQL（Sprint 5 Step 5.6）。

    cd backend
    ..\\.venv\\Scripts\\python.exe scripts\\migrate_sqlite_to_mysql.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\migrate_sqlite_to_mysql.py

============= ⚠️ 用法约定 =============

源库永远是 `data/app.db`（SQLite）；目标库由**环境变量** `DATABASE_URL` 指定。

    $env:DATABASE_URL="mysql+aiomysql://root:root@127.0.0.1:3306/enterprise_copilot"

**故意不读 `settings`**：`settings` 会被 `.env` 覆盖 —— 那正好会造成
"你以为在往 MySQL 写、其实写回了 SQLite"这类事故（本项目已经因为
"默认值被 .env 覆盖"踩过一次）。用独立的环境变量，就必须显式写出来。

============= 设计：用 ORM 写目标库，不手写 INSERT =============

这样目标表的结构与类型**由模型决定**，而不是由我在这里抄一遍列名。
手写 INSERT 的问题：列名/类型抄错不会报错、模型改了这里忘了改、
以及 MySQL 与 SQLite 的差异（JSON 列、时区、布尔）得逐列处理。
用 ORM 的话这些都由 SQLAlchemy 那套方言层处理。

⚠️ 代价：ORM 写入会**按模型重新序列化** JSON 列。
   所以**迁移前必须先跑 `normalize_json_nulls.py`** —— 否则 `'null'` 文本
   会被当成"一个字符串"重新写进去（在 MySQL 的原生 JSON 列上可能直接失败）。
   脚本会先检查残留并拒绝继续。

============= 顺序 =============

按外键依赖顺序插入：users → documents/conversations/employees
→ messages/leave_requests。反过来会撞外键约束（MySQL **默认强制外键**，
SQLite 默认不强制 —— 这也是这里必须按序的原因）。

`id` 一律显式带上：不留 id 的话目标库会重新分配，
而向量库里的 payload 存的是 document_id、日志里提到的是 user_id，
重新分配会让这些引用全部错位。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.db import Base  # noqa: E402
from app.models import (  # noqa: E402
    Conversation,
    Document,
    Employee,
    LeaveRequest,
    Message,
    User,
)

SQLITE_URL = f"sqlite:///{BACKEND_DIR / 'data' / 'app.db'}"

#: 按外键依赖排序（父表在前）
TABLES = [
    ("users", User, "user_id"),
    ("documents", Document, "document_id"),
    ("conversations", Conversation, "conversation_id"),
    ("employees", Employee, "employee_id"),
    ("messages", Message, "message_id"),
    ("leave_requests", LeaveRequest, "leave_request_id"),
]


def _dest_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("  !! 必须显式给出目标库：")
        print('     $env:DATABASE_URL="mysql+aiomysql://root:root@127.0.0.1:3306/enterprise_copilot"')
        raise SystemExit(2)
    if url.startswith("sqlite"):
        print(f"  !! 目标库是 SQLite（{url}）—— 那等于往源库自己写，拒绝执行")
        raise SystemExit(2)

    # ⚠️ 自动把异步驱动换成同步驱动。
    #
    # 应用跑的是 `mysql+aiomysql`（异步），而本脚本用同步 Session
    # （一次性搬迁没必要搞异步）。直接用异步 URL 会报：
    #
    #     MissingGreenlet: greenlet_spawn has not been called;
    #     can't call await_only() here.
    #
    # 这个错完全看不出"是驱动选错了"。而让用户传一个**和 .env 不一样**的
    # URL 又是个新坑（很容易直接复制 .env 的值）——所以这里自动换算：
    # 同一个服务器、同样的凭据，只是换个同步驱动。
    if url.startswith("mysql+aiomysql"):
        url = url.replace("mysql+aiomysql", "mysql+pymysql", 1)
        print("  （目标 URL 的异步驱动已自动换成 mysql+pymysql —— 本脚本是同步的）")
    return url


def main() -> int:
    parser = argparse.ArgumentParser(description="SQLite -> MySQL 数据搬迁")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写入")
    parser.add_argument(
        "--create-tables",
        action="store_true",
        help="先按模型建表（目标库为空时用；结构由 Alembic 管，这里只是方便首次搬迁）",
    )
    args = parser.parse_args()

    dest_url = _dest_url()
    print(f"  源  : {SQLITE_URL}")
    print(f"  目标: {dest_url.split('@')[-1]}")

    src = create_engine(SQLITE_URL)
    dst = create_engine(dest_url, pool_pre_ping=True)

    # ---- 建表（可选）----
    if args.create_tables:
        import app.models  # noqa: F401  确保全部模型都注册到 Base.metadata

        Base.metadata.create_all(dst)
        print("  已在目标库建表")

    # ---- 检查 1：目标库是空的 ----
    with Session(dst) as s:
        existing = {
            name: s.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar_one()
            for name, _m, _k in TABLES
            if s.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    f"WHERE table_schema = DATABASE() AND table_name = '{name}'"
                )
            ).scalar_one()
        }
    not_empty = {k: v for k, v in existing.items() if v}
    if not_empty:
        print(f"  !! 目标库不是空的，拒绝执行（避免重复插入）: {not_empty}")
        print("     需要重来的话先清空，或换一个库名")
        return 1
    print(f"  目标库为空 ✓（已存在 {len(existing)} 张表）")

    # ---- 检查 2：源库 JSON 列没有 'null' 残留 ----
    with Session(src) as s:
        left = s.execute(
            text("SELECT COUNT(*) FROM messages WHERE sources IS 'null' OR tool_calls IS 'null'")
        ).scalar_one()
    if left:
        print(f"  !! messages 里还有 {left} 行 'null' 文本残留")
        print("     先跑 scripts/normalize_json_nulls.py。")
        print("     否则 ORM 会把字符串 'null' 当成值重新写进 MySQL 的原生 JSON 列（可能直接失败）")
        return 1
    print("  JSON 列已规范化 ✓")

    # ---- 读源库 ----
    payload: dict[str, list] = {}
    with Session(src) as s:
        for name, model, _key in TABLES:
            payload[name] = list(s.execute(select(model)).scalars().all())
            print(f"  读取 {name:16} {len(payload[name]):5} 行")

    if args.dry_run:
        print("\n  （--dry-run，未写入任何数据）")
        return 0

    # ---- 写目标库 ----
    # ⚠️ 把 ORM 对象从一个 session 加到另一个 session 是不行的，
    #    所以按列取值重建对象。`_sa_instance_state` 不能带过去。
    with Session(dst) as s:
        for name, model, _key in TABLES:
            cols = [c.key for c in model.__mapper__.columns]
            objs = []
            for row in payload[name]:
                objs.append(model(**{c: getattr(row, c) for c in cols}))
            s.add_all(objs)
            s.flush()
            print(f"  写入 {name:16} {len(objs):5} 行")
        s.commit()

    # ---- 复核：逐表比对行数 ----
    print()
    ok = True
    with Session(dst) as s:
        for name, _m, _k in TABLES:
            n = s.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar_one()
            expect = len(payload[name])
            flag = "✓" if n == expect else "!!"
            ok &= n == expect
            print(f"  {flag} {name:16} 源 {expect:5} -> 目标 {n:5}")

    # ---- 复核：关键字段抽查（中文与 JSON 最容易在迁移中坏掉）----
    print()
    with Session(dst) as s:
        row = s.execute(
            text("SELECT id, username, role FROM users ORDER BY id LIMIT 1")
        ).one()
        print(f"  抽查用户: {row}")
        row = s.execute(
            text("SELECT id, filename, status FROM documents ORDER BY id LIMIT 1")
        ).one()
        print(f"  抽查文档: {row}")
        n_json = s.execute(
            text("SELECT COUNT(*) FROM messages WHERE JSON_LENGTH(sources) > 0")
        ).scalar_one()
        print(f"  跨库 JSON 可解析（JSON_LENGTH>0 的 sources）: {n_json} 行")
        n_null = s.execute(
            text("SELECT COUNT(*) FROM messages WHERE sources IS NULL")
        ).scalar_one()
        print(f"  SQL NULL 仍是 NULL: {n_null} 行")

    print()
    print("  结论:", "搬迁成功 ✓" if ok else "!! 行数不一致，请检查")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
