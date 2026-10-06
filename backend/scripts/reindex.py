"""重新处理知识库里的全部文档。

什么时候需要跑它：
    - 递增了 SCHEMA_VERSION（向量结构变更，新 collection 是空的）
    - 换了 embedding 模型（collection 名字会变，同样是空的）
    - 改了切分参数（CHUNK_SIZE / CHUNK_OVERLAP）—— 旧的 chunk 划分已经过时
    - 改了文本清洗或解析逻辑 —— 入库的正文需要重新生成

为什么要有这个脚本，而不是用 /documents/{id}/retry 接口：
    retry 只接受 `failed` 状态的文档（那是个有意设计的约束 ——
    避免对正在处理的文档重复入队）。而上面这些场景要重做的恰恰是
    `ready` 的文档。硬把 ready 改成 failed 再 retry 是绕过状态机，
    不该那么干。

用法（**需要先停掉后端**）：
    cd backend
    ..\\.venv\\Scripts\\python.exe scripts\\reindex.py
    ..\\.venv\\Scripts\\python.exe scripts\\reindex.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\reindex.py --only-failed

⚠️ 为什么必须先停后端：
    Qdrant 本地模式**同一个存储目录只允许一个 client**。
    后端在跑时会占着锁，这个脚本打不开向量库：
        RuntimeError: Storage folder ... is already accessed by another instance
    （Sprint 5 换成 Qdrant 容器后就没了这个限制，走 QDRANT_MODE=server。）
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 让脚本能 import app.*
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from app.core.db import AsyncSessionLocal  # noqa: E402
from app.core.logging import get_logger, setup_logging  # noqa: E402
from app.models.document import Document, DocumentStatus  # noqa: E402
from app.rag.embedder import close_embedder  # noqa: E402
from app.rag.pipeline import process_document  # noqa: E402
from app.rag.reranker import close_reranker  # noqa: E402
from app.rag.vector_store import (  # noqa: E402
    SCHEMA_VERSION,
    close_vector_store,
    get_vector_store,
)

setup_logging()
logger = get_logger("reindex")


def _explain_lock_error() -> None:
    print()
    print("=" * 74)
    print("打不开向量库 —— 很可能后端还在运行")
    print("=" * 74)
    print("  Qdrant 本地模式同一个存储目录只允许一个 client。")
    print("  请先停掉正在运行的后端（Ctrl+C），再跑这个脚本。")
    print()
    print("  （Sprint 5 换成 Qdrant 容器后就没这个限制了：QDRANT_MODE=server）")


async def main() -> int:
    parser = argparse.ArgumentParser(description="重新处理知识库文档")
    parser.add_argument("--dry-run", action="store_true", help="只列出要处理的文档，不动数据")
    parser.add_argument("--only-failed", action="store_true",
                        help="只处理 failed 的（等价于批量 retry）")
    args = parser.parse_args()

    print(f"向量结构版本: {SCHEMA_VERSION}")

    try:
        store = get_vector_store()
        await store.ensure_collection()
    except RuntimeError as exc:
        if "already accessed" in str(exc):
            _explain_lock_error()
            return 2
        raise

    print(f"collection  : {store.collection_name}")
    before = (await store._client.count(store.collection_name)).count
    print(f"当前向量数  : {before}")

    async with AsyncSessionLocal() as db:
        stmt = select(Document).order_by(Document.id)
        if args.only_failed:
            stmt = stmt.where(Document.status == DocumentStatus.FAILED)
        docs = list((await db.execute(stmt)).scalars().all())

    if not docs:
        print()
        print("没有需要处理的文档。")
        await close_vector_store()
        return 0

    print()
    print("=" * 74)
    print(f"待处理 {len(docs)} 份文档")
    print("=" * 74)
    for d in docs:
        print(f"  id={d.id:3} {d.status:8} chunks={d.chunk_count:3}  {d.filename}")

    if args.dry_run:
        print()
        print("（--dry-run，未做任何改动）")
        await close_vector_store()
        return 0

    print()
    print("=" * 74)
    print("开始处理（embedding 免费，稀疏向量本地算）")
    print("=" * 74)

    ok = failed = 0
    for d in docs:
        try:
            await process_document(d.id)
            ok += 1
            mark = "OK"
        except Exception as exc:  # noqa: BLE001
            failed += 1
            mark = f"失败 {type(exc).__name__}: {str(exc)[:70]}"
        print(f"  id={d.id:3} {d.filename[:44]:46} {mark}")

    print()
    print("=" * 74)
    print("结果")
    print("=" * 74)
    async with AsyncSessionLocal() as db:
        docs = list((await db.execute(
            select(Document).order_by(Document.id))).scalars().all())
        chunks = sum(d.chunk_count for d in docs)
        not_ready = [d for d in docs if d.status != DocumentStatus.READY]
        for d in docs:
            flag = "" if d.status == DocumentStatus.READY else "   <<< 不是 ready"
            print(f"  {d.chunk_count:3} chunks  {d.status:8}  {d.filename}{flag}")
            if d.error_message:
                print(f"        {d.error_message[:110]}")

    after = (await store._client.count(store.collection_name)).count
    print()
    print(f"  成功 {ok} / 失败 {failed}")
    print(f"  文档 {len(docs)} 份 / chunk 合计 {chunks}")
    print(f"  向量数 {before} -> {after}   （应等于 chunk 合计 {chunks}）")

    await close_reranker()
    await close_embedder()
    await close_vector_store()

    return 0 if failed == 0 and not not_ready and after == chunks else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
