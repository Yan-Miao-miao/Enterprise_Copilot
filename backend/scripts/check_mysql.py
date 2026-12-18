"""在真实 MySQL 上验证"SQLite 与 MySQL 的差异点"（Sprint 5 Step 5.6）。

    cd backend
    ..\\.venv\\Scripts\\python.exe scripts\\check_mysql.py

============= 为什么需要单独一个脚本 =============

**全量测试套件基本上测不到 MySQL。** `tests/conftest.py` 里的 `client`
fixture 把 `get_db` 覆盖成了**内存 SQLite** —— 也就是说
"全量 pytest 在 MySQL 上全绿"这个结论**换不换数据库都会成立**，
它验证不了迁移。这是个很容易自我欺骗的地方。

真正会出问题的是**两种数据库的差异点**，这个脚本逐个验证它们：

    1. 连接与库存在（含字符集）
    2. `AwareDateTime` —— 时区在 MySQL 上更容易丢
    3. `JSON` 列 —— MySQL 是原生 JSON 类型，行为与 SQLite 的文本不同
    4. 外键强制 —— MySQL 默认强制，SQLite 默认不强制
    5. 中文与超长文本往返
    6. 已迁移的数据能被读出来（含原生 JSON 函数）

⚠️ 它**写数据**（用临时用户名/文档名），跑完自己清理。
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.db import AsyncSessionLocal  # noqa: E402
from app.models.conversation import Conversation, Message  # noqa: E402
from app.models.user import User  # noqa: E402

MARK = "mysqlcheck_"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  {'✓' if ok else '!!'} {name}" + (f"   {detail}" if detail else ""))


async def main() -> int:
    print(f"  目标: {settings.DATABASE_URL.split('@')[-1]}")
    if settings.is_sqlite:
        print("  !! 当前配置还是 SQLite —— 这个脚本要针对 MySQL 跑")
        return 2

    async with AsyncSessionLocal() as db:
        # ---------- 1. 连接与字符集 ----------
        ver = (await db.execute(text("SELECT VERSION()"))).scalar_one()
        charset = (
            await db.execute(text("SELECT @@character_set_database"))
        ).scalar_one()
        check("连接 MySQL", True, f"版本 {ver}")
        check(
            "库字符集是 utf8mb4",
            charset.lower().startswith("utf8mb4"),
            charset,
        )

        # ---------- 2. AwareDateTime ----------
        # 写入 aware 时间，读回来必须**仍是 aware**（SQLite/MySQL 都会丢 tz，
        # 项目靠 TypeDecorator 补回来）。这是 Sprint 1 修过的坑。
        now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        u = User(username=f"{MARK}{now.timestamp():.0f}", password_hash="x", role="employee")
        u.created_at = now
        db.add(u)
        await db.flush()
        got = (
            await db.execute(select(User).where(User.id == u.id))
        ).scalar_one().created_at
        check("写 aware 读回来仍是 aware", got.tzinfo is not None, str(got))
        check("时间数值一致（没漂移）", got.replace(tzinfo=None) == now.replace(tzinfo=None), str(got))

        # naive 必须被**拒绝**（AwareDateTime.process_bind_param 有意如此）
        #
        # ⚠️ 用 SAVEPOINT（begin_nested）而不是整段 `db.rollback()`：
        #    后者会把**之前插入的用户也一起回滚掉**，于是后面的
        #    `Conversation(user_id=u.id)` 撞外键约束 —— 表现是"外键检查失败"，
        #    而真正的原因是这个测试把自己的前置数据删了。（实测踩到）
        try:
            async with db.begin_nested():
                u2 = User(username=f"{MARK}naive", password_hash="x", role="employee")
                u2.created_at = datetime(2026, 1, 1)
                db.add(u2)
                await db.flush()
            check("naive datetime 被拒绝", False, "竟然写进去了")
        except Exception as exc:  # noqa: BLE001
            check("naive datetime 被拒绝", True, type(exc).__name__)

        # ---------- 3. JSON 列 ----------
        conv = Conversation(user_id=u.id, title="check")
        db.add(conv)
        await db.flush()

        payload = [{"document_id": 1, "chunk_index": 0, "text": "中文内容"}]
        db.add(Message(conversation_id=conv.id, role="assistant", content="a", sources=payload))
        db.add(Message(conversation_id=conv.id, role="assistant", content="b", sources=[]))
        db.add(Message(conversation_id=conv.id, role="user", content="c", sources=None))
        await db.flush()

        rows = list(
            (
                await db.execute(
                    select(Message.sources).where(Message.conversation_id == conv.id)
                )
            ).scalars()
        )
        check("JSON 列表往返", rows[0] == payload, str(rows[0])[:60])
        check("空数组与 None 不混淆", rows[1] == [] and rows[2] is None, f"{rows[1]!r} / {rows[2]!r}")

        n_null = (
            await db.execute(
                text("SELECT COUNT(*) FROM messages WHERE conversation_id=:c AND sources IS NULL"),
                {"c": conv.id},
            )
        ).scalar_one()
        n_len = (
            await db.execute(
                text("SELECT COUNT(*) FROM messages WHERE conversation_id=:c AND JSON_LENGTH(sources) = 1"),
                {"c": conv.id},
            )
        ).scalar_one()
        check("None 存成真正的 SQL NULL", n_null == 1, f"{n_null} 行")
        check("原生 JSON 函数可用", n_len == 1, f"JSON_LENGTH=1 的 {n_len} 行")

        # ---------- 4. 外键强制 ----------
        try:
            async with db.begin_nested():
                db.add(Message(conversation_id=10**9, role="user", content="orphan"))
                await db.flush()
            check("外键被强制", False, "插进了不存在的会话")
        except IntegrityError:
            check("外键被强制", True, "IntegrityError")

        # ---------- 5. 中文与长文本 ----------
        cn = "员工年假与调休制度：符合条件的员工每年可享受带薪年假。"
        long_text = cn * 300  # 约 9000 字符，超过 VARCHAR(255)
        c2 = Conversation(user_id=u.id, title=cn[:100])
        db.add(c2)
        await db.flush()
        db.add(Message(conversation_id=c2.id, role="assistant", content=long_text, sources=[]))
        await db.flush()
        got_text = (
            await db.execute(
                select(Message.content).where(Message.conversation_id == c2.id)
            )
        ).scalar_one()
        check("中文往返无损", got_text[:len(cn)] == cn, got_text[:24])
        check(f"长文本无损（{len(long_text)} 字符）", got_text == long_text)

        # ---------- 6. 已迁移的数据 ----------
        n_users = (await db.execute(text("SELECT COUNT(*) FROM users"))).scalar_one()
        n_msgs = (await db.execute(text("SELECT COUNT(*) FROM messages"))).scalar_one()
        cn_users = (
            await db.execute(
                text("SELECT COUNT(*) FROM employees WHERE department = '财务部'")
            )
        ).scalar_one()
        check("已迁移数据可读", n_users >= 33 and n_msgs >= 42, f"users={n_users} messages={n_msgs}")
        check("迁移后的中文未被损坏", cn_users > 0, f"'财务部' {cn_users} 人")

        # ---------- 清理 ----------
        await db.rollback()
        async with AsyncSessionLocal() as clean:
            await clean.execute(
                text("DELETE FROM messages WHERE conversation_id IN "
                     "(SELECT id FROM conversations WHERE user_id = :u)"),
                {"u": u.id},
            )
            await clean.execute(
                text("DELETE FROM conversations WHERE user_id = :u"), {"u": u.id}
            )
            await clean.execute(text("DELETE FROM users WHERE username LIKE :p"), {"p": f"{MARK}%"})
            await clean.commit()
        print("  （测试数据已清理）")

    print()
    bad = [r for r in results if not r[1]]
    print(f"  共 {len(results)} 项，通过 {len(results) - len(bad)}，失败 {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
