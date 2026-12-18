"""把 `messages` 表里 JSON 列的 `'null'` 文本规范化成真正的 SQL NULL。

    cd backend
    ..\\.venv\\Scripts\\python.exe scripts\\normalize_json_nulls.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\normalize_json_nulls.py

============= 为什么需要它 =============

SQLAlchemy 的 `JSON` **默认**把 Python `None` 存成 JSON 的 `null` **字面量**，
而不是 SQL NULL。于是同一个逻辑值 `None` 在库里有两种表示：

    typeof=null  10 条   ← 真正的 SQL NULL（Sprint 4 手工 ALTER 加列时老行）
    typeof=text  16 条   ← 文本 'null'（ORM 写入的）

后果：`WHERE tool_calls IS NULL` 只能查到一半，而且**不报错**，
只是静默漏数据。模型已经改成 `JSON(none_as_null=True)`（只影响新写入），
这个脚本负责把**历史数据**也统一过来。

============= 为什么必须在迁移 MySQL 之前做 =============

SQLite 上 `'null'` 是文本；MySQL 的原生 JSON 类型对它能给出**拒绝写入**或
存成 JSON null 两种不同结果，取决于驱动和版本。先在 SQLite 上统一，
迁移脚本就只需要处理一种形态。

============= ⚠️ 它不该动的东西 =============

只改 `'null'`（4 个字符）这一种值。`'[]'`（空数组）**必须保留** ——
它和 `None` 是不同语义：

    None    "这次没有引用/没有工具调用"（rag 模式的 tool_calls）
    []      "有这个概念，但这次是空的"（assistant 消息的 sources）

把它们合并会让前端分不出"字段不存在"和"字段是空列表"。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, update  # noqa: E402

from app.core.db import AsyncSessionLocal  # noqa: E402
from app.models.conversation import Message  # noqa: E402

#: 只处理这两列（本项目的 JSON 列）
JSON_COLUMNS = ("sources", "tool_calls")


async def main() -> int:
    parser = argparse.ArgumentParser(description="规范化 JSON 列的 None 表示")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不改数据")
    args = parser.parse_args()

    async with AsyncSessionLocal() as db:
        # 先统计（用 ORM 查，让 SQLAlchemy 按 JSON 列的规则解析）
        rows = list((await db.execute(select(Message.id, Message.sources, Message.tool_calls))).all())

        to_fix: list[tuple[int, str]] = []
        for msg_id, sources, tool_calls in rows:
            for name, value in (("sources", sources), ("tool_calls", tool_calls)):
                # ORM 读到 `None` 分不出是 SQL NULL 还是文本 'null'
                # （JSON 列都会解析成 None），所以这里只看"值是不是 None"，
                # 具体哪种形态交给下面的原生 SQL 判断。
                if value is None:
                    to_fix.append((msg_id, name))

        print(f"  消息总数: {len(rows)}")
        print(f"  ORM 视角为 None 的 (id, 列) 组合: {len(to_fix)}")

        # 用原生 SQL 看真实形态 —— 这一步是关键，
        # 不区分的话会重复处理、也无法报告"实际改了几行"。
        from sqlalchemy import text

        report: dict[str, int] = {}
        for col in JSON_COLUMNS:
            r = await db.execute(
                text(
                    f"SELECT typeof({col}) AS t, COUNT(*) FROM messages "
                    f"WHERE {col} IS NULL OR {col} = 'null' GROUP BY 1"
                )
            )
            for t, n in r.all():
                report[f"{col}/{t}"] = n

        print("  库里的真实形态:")
        for key, n in sorted(report.items()):
            print(f"    {key:22} {n} 行")

        if args.dry_run:
            print("\n  （--dry-run，未做任何改动）")
            return 0

        total = 0
        for col in JSON_COLUMNS:
            result = await db.execute(
                text(f"UPDATE messages SET {col} = NULL WHERE {col} IS 'null'")
            )
            total += result.rowcount or 0
            print(f"  {col}: 规范化 {result.rowcount} 行")

        await db.commit()

        # 复核：规范化之后不该再有 'null' 文本
        for col in JSON_COLUMNS:
            r = await db.execute(
                text(f"SELECT COUNT(*) FROM messages WHERE {col} IS 'null'")
            )
            left = r.scalar_one()
            print(f"  复核 {col}: 剩余 'null' 文本 = {left}")
            if left:
                print("  !! 还有残留，规范化没做干净")
                return 1

    print(f"\n  完成，共规范化 {total} 行")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
