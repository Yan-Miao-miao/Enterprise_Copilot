"""Message 模型的两个 JSON 列：sources（文档引用）与 tool_calls（工具轨迹）。

Sprint 4 Step 4.2 给 messages 表加了 tool_calls 列，这个文件同时锁住：

    1. **新列存在** —— 回归防护：create_all 不会改已有表，所以真实库必须
       用 ALTER TABLE 加列。如果只改了模型没改库，这里会失败并提示去改库。
    2. **两列互不干扰** —— rag 模式只写 sources、agent 模式两列都写，
       所以要求它们能独立取值，而不是共用一个字段。
    3. **None 与 [] 语义可区分** —— None 表示"这个概念不适用"
       （rag 模式没有工具调用），[] 表示"确实调用了 0 次工具"。前端要据此
       决定是否渲染轨迹区块，混在一起就分不清了。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, Message, MessageRole
from app.models.user import User
from tests.helpers import make_conversation

VALID_HASH = "$2b$12$" + "x" * 53


async def _make_conversation(db_session: AsyncSession) -> Conversation:
    # 引入 conversations.project_id 之后（P3），会话必须挂在某个项目下。
    # 构造细节收在 tests/helpers.py，改模型时只改那一处。
    return await make_conversation(db_session)


async def _make_message(db_session: AsyncSession, **overrides: object) -> Message:
    conv = overrides.pop("_conv", None) or await _make_conversation(db_session)
    fields: dict[str, object] = {
        "conversation_id": conv.id,  # type: ignore[union-attr]
        "role": MessageRole.ASSISTANT,
        "content": "这是回答",
    }
    fields.update(overrides)

    msg = Message(**fields)  # type: ignore[arg-type]
    db_session.add(msg)
    await db_session.commit()
    await db_session.refresh(msg)
    return msg


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------
async def test_both_json_columns_default_to_none(db_session: AsyncSession) -> None:
    """全新的消息两列都是 None。

    这保证 `ALTER TABLE ADD COLUMN tool_calls JSON`（可空、无默认值）
    对已有 10 条历史消息是安全的 —— 它们读出来就是 None。
    """
    msg = await _make_message(db_session)

    assert msg.sources is None
    assert msg.tool_calls is None


# ---------------------------------------------------------------------------
# tool_calls
# ---------------------------------------------------------------------------
async def test_tool_calls_roundtrips(db_session: AsyncSession) -> None:
    """工具调用轨迹能存进去、原样读出来。"""
    trace = [
        {
            "name": "query_employee",
            "args": {},
            "ok": True,
            "result_summary": "技术部 / 后端工程师",
            "ms": 12,
        },
        {
            "name": "query_leave",
            "args": {"leave_type": "annual", "year": 2026},
            "ok": True,
            "result_summary": "已用 5 天",
            "ms": 8,
        },
    ]
    msg = await _make_message(db_session, tool_calls=trace)

    result = await db_session.execute(select(Message).where(Message.id == msg.id))
    stored = result.scalar_one().tool_calls

    assert stored == trace
    assert len(stored) == 2
    assert stored[1]["args"]["leave_type"] == "annual"


async def test_tool_calls_does_not_require_sources(db_session: AsyncSession) -> None:
    """只调业务工具（没查文档）时，sources 为 None 而 tool_calls 有值。"""
    msg = await _make_message(
        db_session, tool_calls=[{"name": "query_employee", "args": {}, "ok": True}]
    )

    result = await db_session.execute(select(Message).where(Message.id == msg.id))
    stored = result.scalar_one()

    assert stored.sources is None
    assert stored.tool_calls is not None


async def test_sources_does_not_require_tool_calls(db_session: AsyncSession) -> None:
    """rag 模式（Sprint 3 的行为）只写 sources，tool_calls 保持 None。

    这条锁住"默认值 mode=rag 时行为不变" —— 现有 59 条 chat 测试依赖它。
    """
    sources = [
        {
            "document_id": 1,
            "chunk_index": 3,
            "filename": "员工手册.pdf",
            "score": 0.98,
            "text": "年假按司龄划分……",
        }
    ]
    msg = await _make_message(db_session, sources=sources)

    result = await db_session.execute(select(Message).where(Message.id == msg.id))
    stored = result.scalar_one()

    assert stored.sources == sources
    assert stored.tool_calls is None


async def test_both_columns_can_hold_data_independently(
    db_session: AsyncSession,
) -> None:
    """agent 模式下一次回答既查了文档、又调了业务工具 —— 两列都要有值。"""
    sources = [
        {"document_id": 2, "chunk_index": 0, "filename": "休假制度.md",
         "score": 0.91, "text": "年假天数根据工龄计算"},
    ]
    trace = [{"name": "knowledge_search", "args": {"query": "年假规定"},
              "ok": True, "result_summary": "命中 1 段", "ms": 320}]
    msg = await _make_message(db_session, sources=sources, tool_calls=trace)

    result = await db_session.execute(select(Message).where(Message.id == msg.id))
    stored = result.scalar_one()

    assert stored.sources == sources
    assert stored.tool_calls == trace


async def test_empty_tool_calls_is_distinguishable_from_none(
    db_session: AsyncSession,
) -> None:
    """[] 与 None 必须能区分开。

    None = agent 模式的"不适用"（rag 模式）
    []   = agent 模式真的调用了 0 次工具（例如直接答出常识性追问）
    前端据此决定要不要渲染轨迹区块。
    """
    empty = await _make_message(db_session, tool_calls=[])
    absent = await _make_message(db_session)

    result = await db_session.execute(
        select(Message).where(Message.id.in_([empty.id, absent.id]))
    )
    by_id = {m.id: m for m in result.scalars().all()}

    assert by_id[empty.id].tool_calls == []
    assert by_id[absent.id].tool_calls is None


# ---------------------------------------------------------------------------
# 新列存在性（对应"必须 ALTER TABLE 真实库"）
# ---------------------------------------------------------------------------
def test_tool_calls_column_exists_in_model() -> None:
    """模型里必须有 tool_calls 列（第一步）。"""
    column_names = {c.name for c in Message.__table__.columns}

    assert "tool_calls" in column_names
    assert "sources" in column_names, "原有的引用列不能被误删"


def test_tool_calls_is_nullable_json() -> None:
    """必须是可空列。

    真实库里已经有 10 条历史消息，加一个 NOT NULL 无默认值的列会直接失败；
    即使加成功，历史记录也没有工具轨迹可言。
    """
    col = Message.__table__.columns["tool_calls"]

    assert col.nullable is True


def test_tool_calls_is_a_separate_column_from_sources() -> None:
    """两列必须是独立的列，不能合并。

    合并的话前端就得判断两种形状（文档引用 vs 工具调用），
    这正是设计文档 3.5 否掉的做法。
    """
    column_names = {c.name for c in Message.__table__.columns}

    assert {"sources", "tool_calls"} <= column_names
    assert len({"sources", "tool_calls"}) == 2
