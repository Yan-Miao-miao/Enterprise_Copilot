"""documents.source_url —— 记录网址来源（多租户改造 P5）

Revision ID: 8f2b6d0a93c1
Revises: 3c5d8a71e204
Create Date: 2026-10-24

============= 这次迁移在做什么 =============

给 `documents` 加一个**可空**的 `source_url` 列（含索引）。
文件上传的文档这一列为 NULL，从网址导入的才有值。

============= 为什么可空、为什么不需要回填 =============

已有的 8 份文档都是文件上传的，它们**确实没有来源网址** ——
NULL 在这里是准确的语义（「不是从网页来的」），不是"还没填"。

所以这次迁移不需要回填，也不会出现 P1/P3 那种
「回填漏了 → 数据看起来是空的」的问题：
所有查询都不按 source_url 过滤，它只用于展示和去重提示。

============= 为什么不加唯一约束 =============

同一页面改了内容后重新导入，应当**允许**产生一条新记录
（旧的那条留着可追溯）。真正防重复的是
`(project_id, checksum)` —— 内容没变时它自然就拦住了。

============= ⚠️ 为什么**没有索引**（实测踩出来的）=============

第一版给 source_url 加了索引，在真实 MySQL 上直接失败：

    (1071, 'Specified key was too long; max key length is 3072 bytes')

原因：MySQL 8 + utf8mb4 的索引键上限是 3072 **字节**，而每个字符最多占
4 字节 -> `VARCHAR(1024)` 需要 4096 字节，超了。
（SQLite 没有这个限制，所以单跑 SQLite 的测试**不会**发现。）

可以改成前缀索引 `source_url(255)`，但 URL 的前缀几乎都一样
（`https://` + 域名），这种索引查起来没什么用。
所以干脆不建 —— 真要按来源查，应该另存一列归一化后的 key。

📌 教训：**只在 SQLite 上验证过的迁移，等于没验证。**
   这条是 `alembic check` 在真实库上报错才暴露的。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8f2b6d0a93c1'
down_revision: Union[str, None] = '3c5d8a71e204'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.add_column(sa.Column('source_url', sa.String(length=1024), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.drop_column('source_url')
