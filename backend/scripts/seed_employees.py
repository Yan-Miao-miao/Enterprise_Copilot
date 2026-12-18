"""给现有用户造员工档案与请假记录（开发/演示用的**假数据**）。

⚠️⚠️ 这是**种子数据**，不是真实 HR 数据。⚠️⚠️
    对外演示时必须说清楚。Agent 会很有说服力地报出"你今年还剩 N 天年假"——
    一个自信的错误答案比一个含糊的答案危险得多。

为什么要这个脚本（Sprint 4 的硬前置）：
    PRD 模块四要"个人信息查询 Tool"和"请假查询 Tool"，但项目里
    **一条业务数据都没有**。没有数据，工具就算写对了也验证不了。

为什么要脚本而不是数据库迁移：
    这是**开发用假数据**，不该进正式的 schema 变更历史。
    而且它必须能重复执行、能清理。

用法（在 backend/ 目录下）：
    ..\\.venv\\Scripts\\python.exe scripts\\seed_employees.py --dry-run   # 只看会做什么
    ..\\.venv\\Scripts\\python.exe scripts\\seed_employees.py             # 造数据
    ..\\.venv\\Scripts\\python.exe scripts\\seed_employees.py --reset     # 先清空这两张表再造

幂等性：已存在档案的用户会跳过；已有请假记录的用户不会重复插入。
        所以跑第二遍不会产生重复行（这是本脚本的验收标准之一）。

不需要停后端：本脚本只读写 SQLite，不碰 Qdrant。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date
from pathlib import Path

# 让脚本能 import app.*
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import delete, select  # noqa: E402

from app.core.db import AsyncSessionLocal  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.leave_request import LeaveRequest, LeaveStatus, LeaveType  # noqa: E402
from app.models.user import User  # noqa: E402
from app.repositories.employee_repository import EmployeeRepository  # noqa: E402
from app.repositories.leave_repository import LeaveRepository  # noqa: E402

# ---------------------------------------------------------------------------
# 假数据模板
# ---------------------------------------------------------------------------
# ⚠️ 全部由 user_id **确定性推导**，不用 random：
#    同一个用户每次跑出来的部门、额度、请假记录都一模一样。
#    好处是幂等可验证（跑两遍结果相同），出问题时也能复现。
#    用 random 的话，"第二遍数据不一样"会被误当成幂等失败。
DEPARTMENTS = ["技术部", "产品部", "财务部", "人力资源部", "市场部", "运营部"]
POSITIONS = ["工程师", "高级工程师", "产品经理", "会计", "HRBP", "运营专员"]

# 年假额度候选。真实企业按司龄分档，这里只是让不同人看起来不一样 ——
# ⚠️ 这个"分档规则"是**假数据生成规则**，不是业务逻辑。
#    真要回答"按制度我该有几天"，那是 Knowledge 工具查制度文档的事。
LEAVE_QUOTA = [5, 7, 10, 15]


def build_employee_fields(user_id: int) -> dict:
    """由一个 user_id 确定性地推出档案字段。"""
    return {
        "user_id": user_id,
        "employee_no": f"E{user_id:04d}",
        "department": DEPARTMENTS[user_id % len(DEPARTMENTS)],
        "position": POSITIONS[user_id % len(POSITIONS)],
        "hire_date": date(2019 + (user_id % 6), 1 + (user_id % 12), 1 + (user_id % 27)),
        "annual_leave_total": LEAVE_QUOTA[user_id % len(LEAVE_QUOTA)],
    }


def build_leave_rows(user_id: int, year: int) -> list[dict]:
    """给一个员工造 4~5 条请假记录。

    ⚠️ 刻意覆盖**全部四种状态**和**多种假别**：
        年假/病假/事假 × approved/pending/rejected/cancelled。
        这样"已用年假只算 approved"这条过滤规则才**能**被验证 ——
        如果只造 approved 的数据，过滤写错了也看不出来。

    已批准的年假天数 = 2 + (user_id % 3)，即 2~4 天。
    """
    approved_annual_days = 2 + (user_id % 3)

    rows: list[dict] = [
        # 已批准的年假 —— 唯一计入"已用"的一条
        {
            "leave_type": LeaveType.ANNUAL,
            "start_date": date(year, 4, 8),
            "end_date": date(year, 4, 8 + approved_annual_days),
            "days": approved_annual_days,
            "status": LeaveStatus.APPROVED,
            "reason": "年假出行",
        },
        # 已批准的病假 —— 不能占年假额度
        {
            "leave_type": LeaveType.SICK,
            "start_date": date(year, 7, 3),
            "end_date": date(year, 7, 3),
            "days": 1,
            "status": LeaveStatus.APPROVED,
            "reason": "感冒发热",
        },
        # 待审批的年假 —— **不该**计入已用（还没批下来）
        {
            "leave_type": LeaveType.ANNUAL,
            "start_date": date(year, 12, 1),
            "end_date": date(year, 12, 2),
            "days": 2,
            "status": LeaveStatus.PENDING,
            "reason": "年末休假",
        },
        # 被驳回的年假 —— **不该**计入已用
        {
            "leave_type": LeaveType.ANNUAL,
            "start_date": date(year, 9, 10),
            "end_date": date(year, 9, 12),
            "days": 3,
            "status": LeaveStatus.REJECTED,
            "reason": "项目冲刺期不予批准",
        },
    ]

    # 一半的人加一条已撤销的事假
    if user_id % 2 == 0:
        rows.append(
            {
                "leave_type": LeaveType.PERSONAL,
                "start_date": date(year, 2, 5),
                "end_date": date(year, 2, 5),
                "days": 1,
                "status": LeaveStatus.CANCELLED,
                "reason": "临时取消",
            }
        )

    return [{**row, "user_id": user_id} for row in rows]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="造员工档案与请假记录（假数据）")
    parser.add_argument("--dry-run", action="store_true", help="只显示会做什么，不写库")
    parser.add_argument(
        "--reset", action="store_true", help="先清空 employees / leave_requests 再造"
    )
    parser.add_argument(
        "--year",
        type=int,
        default=date.today().year,
        help="请假记录落在哪一年（默认今年，因为「已用年假」是按年度统计的）",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def seed(*, dry_run: bool, reset: bool, year: int) -> int:
    async with AsyncSessionLocal() as db:
        emp_repo = EmployeeRepository(db)
        leave_repo = LeaveRepository(db)

        users = list((await db.execute(select(User).order_by(User.id))).scalars().all())
        print(f"库里有 {len(users)} 个用户")

        if reset:
            if dry_run:
                print("[dry-run] 会清空 employees 与 leave_requests 两张表")
            else:
                # ⚠️ 只删这两张业务表，绝不碰 users / documents / conversations
                await db.execute(delete(LeaveRequest))
                await db.execute(delete(Employee))
                await db.commit()
                print("已清空 employees 与 leave_requests（users / documents 未受影响）")

        # ---- 先算出"造完之后会有哪些员工" ----
        # ⚠️ 这一步不能省，否则 --dry-run 会少报：
        #    dry-run 下档案并没有真的写库，如果直接 list_all() 查，
        #    会得到"0 个员工 -> 0 条请假记录"，与真跑结果（148 条）不一致，
        #    那这个 dry-run 就失去了预览的意义。
        existing = {e.user_id: e for e in await emp_repo.list_all(limit=10_000)}
        planned = {
            u.id: build_employee_fields(u.id) for u in users if u.id not in existing
        }

        # (user_id, 部门, 年假额度) —— dry-run 与真跑都用这一份
        roster: list[tuple[int, str, int]] = [
            (e.user_id, e.department, e.annual_leave_total) for e in existing.values()
        ] + [
            (uid, f["department"], f["annual_leave_total"]) for uid, f in planned.items()
        ]

        # ---- 1. 写员工档案 ----
        if not dry_run:
            for fields in planned.values():
                await emp_repo.create(**fields)

        # ---- 2. 写请假记录 ----
        created_leave, skipped_leave = 0, 0
        for user_id, _dept, _quota in roster:
            if await leave_repo.count_for_user(user_id) > 0:
                skipped_leave += 1
                continue
            rows = build_leave_rows(user_id, year)
            if not dry_run:
                for row in rows:
                    await leave_repo.create(**row)
            created_leave += len(rows)

        verb = "将创建" if dry_run else "已创建"
        print(f"  员工档案：{verb} {len(planned)} 条，跳过（已存在）{len(existing)} 条")
        print(f"  请假记录：{verb} {created_leave} 条，跳过（已有记录）{skipped_leave} 人")

        if dry_run:
            print("\n[dry-run] 未写入任何数据。去掉 --dry-run 才会真正落库。")
            return 0

        # ---- 3. 自校验：直接用仓储算"已用 / 剩余"，确认聚合是对的 ----
        # 这一步顺带把 LeaveRepository.sum_approved_days 真实跑通一次。
        print(f"\n自校验（{year} 年度年假，前 5 人）：")
        print(f"  {'用户':>6}  {'部门':<10} {'额度':>4} {'已用':>4} {'剩余':>4}")
        for user_id, dept, quota in roster[:5]:
            used = await leave_repo.sum_approved_days(
                user_id, LeaveType.ANNUAL, year=year
            )
            print(f"  {user_id:>6}  {dept:<10} {quota:>4} {used:>4} {quota - used:>4}")

        # ⚠️ 这里用普通 for 循环累加，不能写 sum(await ... for ...)：
        #    异步生成器不是可迭代对象，sum() 会直接抛
        #    TypeError: 'async_generator' object is not iterable（实测踩到）
        total_leave = 0
        for user_id, _dept, _quota in roster:
            total_leave += await leave_repo.count_for_user(user_id)

        print(f"\n共 {len(roster)} 名员工、{total_leave} 条请假记录")
        print("⚠️ 提醒：这是**假数据**，演示时必须说明。")
        return 0


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(
        asyncio.run(seed(dry_run=args.dry_run, reset=args.reset, year=args.year))
    )
