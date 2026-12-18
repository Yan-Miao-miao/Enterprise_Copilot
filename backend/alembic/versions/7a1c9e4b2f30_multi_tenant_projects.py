"""multi-tenant: projects + documents.project_id

Revision ID: 7a1c9e4b2f30
Revises: 44da52d56f12
Create Date: 2026-10-24

============= 这次迁移在做什么 =============

引入「项目」这一层，把原来的「用户 → 文档」改成「用户 → 项目 → 文档」。

三件事：
    1. 建 `projects` 表
    2. `documents` 加 `project_id`（非空，外键到 projects）
    3. 去重键从「全局唯一 checksum」改成「(project_id, checksum) 联合唯一」

============= 为什么必须回填，而不是直接加非空列 =============

直接加 `nullable=False` 的列，在**已有数据的表**上会失败（老行没有值）。
所以分三步走：先加可空列 → 回填 → 再改成非空。

⚠️ 不回填的后果是「知识库看起来变空了」：文档记录还在，但 project_id
   为 NULL，而所有查询都按 project_id 过滤 —— 一条也查不到，也不报错。
   这个坑本项目已经踩过一次（Sprint 4 结束时向量库只有旧 collection），
   文档里专门记了。

============= 为什么给**每个**用户都建项目，而不只是有文档的 =============

只给有文档的用户建，那些「注册了但还没上传」的用户就会卡住：
上传接口解析不出默认项目 → 404「你还没有任何项目」——
而他们本该能直接上传。

============= ⚠️ 向量库不在这里处理 =============

本迁移只动关系型数据库。向量 payload 里的 `project_id` 由第二步单独做
（那需要重新处理文档）。所以**升级完、做第二步之前**，检索仍然是全局的 ——
数据库层的隔离已经生效（接口看不到别人的文档），但向量层还没有。

这是有意的分步：先让「数据归属」正确，再让「检索」跟上。
两步之间系统可用，只是隔离不完整。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7a1c9e4b2f30'
down_revision: Union[str, None] = '44da52d56f12'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DEFAULT_PROJECT_NAME = "我的项目"


def upgrade() -> None:
    bind = op.get_bind()

    # ------------------------------------------------------------------
    # 1) projects 表
    # ------------------------------------------------------------------
    op.create_table(
        'projects',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        # ⚠️ ondelete='CASCADE'：项目没有独立存在的意义，用户删了项目跟着走。
        #    不加的话删用户会被外键挡住（SQLite 开了 foreign_keys，MySQL 默认强制）。
        #    注意 documents 刻意**不**级联 —— 删文档要先删向量，数据库级联
        #    会绕过那套流程，留下孤儿向量（见 models/project.py 的说明）。
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('projects', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_projects_user_id'), ['user_id'], unique=False
        )

    # ------------------------------------------------------------------
    # 2) documents.project_id —— 先可空，否则已有行无法满足非空约束
    # ------------------------------------------------------------------
    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.add_column(sa.Column('project_id', sa.Integer(), nullable=True))

    # ------------------------------------------------------------------
    # 3) 回填：每个用户建一个默认项目，把他的文档挂进去
    # ------------------------------------------------------------------
    #
    # 用原生 SQL 而不是 ORM：迁移文件必须是**冻结的快照**，
    # 不能依赖会演进的应用模型（否则将来改模型会悄悄改变这条历史迁移的含义）。
    users = bind.execute(sa.text("SELECT id FROM users ORDER BY id")).fetchall()
    for (user_id,) in users:
        # 时间列是 NOT NULL，且各数据库对默认值的处理不完全一致，
        # 所以显式用 CURRENT_TIMESTAMP（SQLite 与 MySQL 都支持）。
        bind.execute(
            sa.text(
                "INSERT INTO projects (user_id, name, created_at, updated_at) "
                "VALUES (:user_id, :name, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"user_id": user_id, "name": DEFAULT_PROJECT_NAME},
        )

    # 把每个用户最早的（也是唯一的）项目作为他所有文档的归属
    bind.execute(
        sa.text(
            "UPDATE documents SET project_id = ("
            "  SELECT p.id FROM projects p"
            "  WHERE p.user_id = documents.uploaded_by"
            "  ORDER BY p.id LIMIT 1"
            ")"
        )
    )

    # 兜底检查：回填后仍有 project_id 为 NULL 的行，说明存在
    # uploaded_by 指向不存在用户的脏数据。**必须显式失败**，
    # 不能让它静默进入非空约束的 ALTER —— 那样报错信息会指向
    # 「约束无法添加」，而真正的原因是数据脏。
    orphans = bind.execute(
        sa.text("SELECT COUNT(*) FROM documents WHERE project_id IS NULL")
    ).scalar()
    if orphans:
        raise RuntimeError(
            f"回填后仍有 {orphans} 条文档的 project_id 为 NULL —— "
            "它们的 uploaded_by 指向了不存在的用户。"
            "请先修复这些文档（或删除它们）再重跑迁移。"
        )

    # ------------------------------------------------------------------
    # 4) 收紧约束：非空 + 外键 + 索引 + 换唯一约束
    # ------------------------------------------------------------------
    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.alter_column(
            'project_id', existing_type=sa.Integer(), nullable=False
        )
        batch_op.create_foreign_key(
            'fk_documents_project_id', 'projects', ['project_id'], ['id']
        )
        batch_op.create_index(
            batch_op.f('ix_documents_project_id'), ['project_id'], unique=False
        )
        # 去重键改造：全局唯一 -> 项目内唯一
        batch_op.drop_index(batch_op.f('ix_documents_checksum'))
        batch_op.create_index(
            batch_op.f('ix_documents_checksum'), ['checksum'], unique=False
        )
        batch_op.create_unique_constraint(
            'uq_documents_project_checksum', ['project_id', 'checksum']
        )


def downgrade() -> None:
    """回退：去掉项目这一层。

    ⚠️ 回退会**丢失项目划分** —— 同一个用户在两个项目里的文档会合并回
    一个池子，而 (project_id, checksum) 联合唯一在合并后可能冲突
    （同一份文件在两个项目里各存一份）。所以回退前必须手工去重，
    这里不做自动处理：自动删数据比报错危险得多。
    """
    bind = op.get_bind()

    duplicates = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM ("
            "  SELECT checksum FROM documents"
            "  GROUP BY checksum HAVING COUNT(*) > 1"
            ")"
        )
    ).scalar()
    if duplicates:
        raise RuntimeError(
            f"无法回退：有 {duplicates} 个 checksum 在多个项目里重复存在，"
            "回退到全局唯一约束会冲突。请先手工合并或删除重复文档。"
        )

    with op.batch_alter_table('documents', schema=None) as batch_op:
        batch_op.drop_constraint('uq_documents_project_checksum', type_='unique')
        batch_op.drop_index(batch_op.f('ix_documents_checksum'))
        batch_op.create_index(
            batch_op.f('ix_documents_checksum'), ['checksum'], unique=True
        )
        batch_op.drop_index(batch_op.f('ix_documents_project_id'))
        batch_op.drop_constraint('fk_documents_project_id', type_='foreignkey')
        batch_op.drop_column('project_id')

    with op.batch_alter_table('projects', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_projects_user_id'))

    op.drop_table('projects')
