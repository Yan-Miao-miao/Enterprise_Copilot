"""conversations.project_id —— 会话归属项目（多租户改造 P3）

Revision ID: 3c5d8a71e204
Revises: 7a1c9e4b2f30
Create Date: 2026-10-24

============= 这次迁移在做什么 =============

给 `conversations` 加 `project_id`（非空，外键到 projects），
并把已有的会话回填到各自用户的默认项目。

============= 为什么必须回填 =============

不回填的话，老会话的 project_id 为 NULL，而列表接口按 project_id 过滤 ——
用户打开历史会话会**一条都看不到**，也不报错。
这和 P1 的「知识库看起来变空了」是同一个坑。

回填规则：每个会话归到**它所属用户的最早创建的那个项目**
（也就是 `ProjectRepository.get_default` 的同一规则）。

⚠️ 这条规则必须和 `ProjectRepository.get_default` 保持一致：
   如果迁移用「id 最小的项目」而代码用别的规则，就会出现
   「迁移后老会话在项目 A，但默认项目是 B」—— 用户还是看不到历史。
   目前两边都是「id 升序取第一个」，一致性由这条注释守着。

============= ⚠️ 依赖 P1 已执行 =============

本迁移假设 `projects` 表已存在、且每个用户至少有一个项目
（P1 的迁移 `7a1c9e4b2f30` 保证了这一点）。若手工跳步执行会失败 ——
这是有意的：与其猜一个项目 id，不如明确报错。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3c5d8a71e204'
down_revision: Union[str, None] = '7a1c9e4b2f30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    # 1) 先加可空列（已有数据无法满足非空约束）
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('project_id', sa.Integer(), nullable=True))

    # 2) 回填：每个会话归到它所属用户的最早创建的项目
    bind.execute(
        sa.text(
            "UPDATE conversations SET project_id = ("
            "  SELECT p.id FROM projects p"
            "  WHERE p.user_id = conversations.user_id"
            "  ORDER BY p.id LIMIT 1"
            ")"
        )
    )

    # 3) 兜底检查：还有 NULL 说明存在「用户没有项目」的脏数据。
    #    必须显式失败 —— 否则错误会在加非空约束那一步才爆，
    #    而报错信息指向约束、不指向真正的原因。
    orphans = bind.execute(
        sa.text("SELECT COUNT(*) FROM conversations WHERE project_id IS NULL")
    ).scalar()
    if orphans:
        raise RuntimeError(
            f"回填后仍有 {orphans} 条会话的 project_id 为 NULL —— "
            "它们的 user_id 指向了不存在的用户，或该用户没有项目。"
            "请先修复这些会话（或删除它们）再重跑迁移。"
        )

    # 4) 收紧约束
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.alter_column(
            'project_id', existing_type=sa.Integer(), nullable=False
        )
        # ondelete CASCADE：删用户 -> 项目 -> 会话 这条链不能断。
        # 但删项目时**不能**依赖它（消息表没有级联，会先撞外键），
        # 真正的清理顺序在 ConversationRepository.delete_by_project 里。
        batch_op.create_foreign_key(
            'fk_conversations_project_id', 'projects', ['project_id'], ['id'],
            ondelete='CASCADE',
        )
        batch_op.create_index(
            batch_op.f('ix_conversations_project_id'), ['project_id'], unique=False
        )


def downgrade() -> None:
    """回退：去掉会话的项目归属。

    ⚠️ 回退会丢失「哪些会话属于哪个项目」这个信息，会话本身保留。
       这是可接受的 —— 回退本来就是为了回到「没有项目概念」的状态。
    """
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_conversations_project_id'))
        batch_op.drop_constraint('fk_conversations_project_id', type_='foreignkey')
        batch_op.drop_column('project_id')
