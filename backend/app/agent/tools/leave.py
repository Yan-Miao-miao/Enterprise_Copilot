"""Leave 工具：查询**当前登录用户自己**的请假记录与已用天数。

============= 为什么"已用天数"和"剩余"由代码算，不交给模型 =============

用户最常问的是「我今年还剩几天年假」。要回答它需要三步：
    1. 查额度（员工档案）
    2. 算已用（已批准的请假天数之和）
    3. 相减

如果工具只返回原始记录、让模型自己算，就有两个风险：
    ⚠️ 模型的算术不可靠（尤其是记录多、要按状态过滤时）
    ⚠️ 模型可能把 `pending` 也算进已用 —— 而那是**业务规则**，
       不该由它临场判断

所以第 2、3 步都在这里用代码做（`LeaveRepository.sum_approved_days`
在 SQL 层聚合），工具直接把结论给模型。**计算的归代码，表达的归模型。**

============= 参数里没有 user_id（3.4 规则 ①）=============

只有"假别/状态/年份"这种**不含身份**的过滤条件。
身份从 `ToolContext.user_id` 来，永远参与查询条件。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.agent.tools.base import (
    ToolContext,
    ToolResult,
    coerce_enum_arg,
    coerce_int_arg,
    truncate_tool_result,
)
from app.core.logging import get_logger
from app.models.leave_request import LeaveStatus, LeaveType
from app.repositories.employee_repository import EmployeeRepository
from app.repositories.leave_repository import LeaveRepository

logger = get_logger(__name__)

# 一次最多列多少条记录。查全量没意义（模型只需要看个大概），
# 而且结果会进模型上下文，不设上限就会撑爆它。
RECORD_LIMIT = 50

# 年份的合法范围。约束它有两个作用：挡住明显的幻觉值，
# 也让 SQL 的日期范围条件不至于离谱。
YEAR_MIN = 2000
YEAR_MAX = 2100

_TYPE_LABELS = {
    LeaveType.ANNUAL.value: "年假",
    LeaveType.SICK.value: "病假",
    LeaveType.PERSONAL.value: "事假",
    LeaveType.OTHER.value: "其他",
}
_STATUS_LABELS = {
    LeaveStatus.PENDING.value: "待审批",
    LeaveStatus.APPROVED.value: "已批准",
    LeaveStatus.REJECTED.value: "已驳回",
    LeaveStatus.CANCELLED.value: "已撤销",
}


class LeaveQueryTool:
    """查询自己的请假记录，并汇总各假别本年度的已用天数。"""

    name = "query_my_leave_records"

    description = (
        "查询**当前登录用户自己**的请假记录，以及各假别在指定年度的已用天数汇总。"
        "当用户问「我今年请了几天假」「我的请假记录」「我还剩几天年假」时使用。"
        "结果里已经包含**已用天数和剩余天数**（只统计已批准的申请），"
        "不需要你再自己计算。"
        "⚠️ 只能查当前用户自己的数据，无法查询他人。"
        "⚠️ 它只返回**你的记录**，不回答制度规定 ——"
        "「年假按司龄有几天」这类问题要用 search_knowledge_base。"
    )

    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "leave_type": {
                "type": "string",
                "enum": [t.value for t in LeaveType],
                "description": "只看某种假别。不传则返回全部假别。",
            },
            "status": {
                "type": "string",
                "enum": [s.value for s in LeaveStatus],
                "description": "只看某种状态的申请。不传则返回全部状态。",
            },
            "year": {
                "type": "integer",
                "minimum": YEAR_MIN,
                "maximum": YEAR_MAX,
                "description": "按哪一年统计（按请假**开始日期**归属）。不传则用今年。",
            },
        },
        # 同样拒绝模型自创参数
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        leave_repo: LeaveRepository,
        employee_repo: EmployeeRepository,
        today: date | None = None,
    ) -> None:
        self.leave_repo = leave_repo
        self.employee_repo = employee_repo
        # 可注入"今天"，让年份默认值的测试不依赖真实日期
        self._today = today

    def _current_year(self) -> int:
        return (self._today or date.today()).year

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        # ---------- 1. 参数校验（模型输出当不可信输入）----------
        leave_type, err = coerce_enum_arg(
            args.get("leave_type"),
            tuple(t.value for t in LeaveType),
            field_name="leave_type",
        )
        if err is not None:
            return ToolResult.failure(err, tool=self.name)

        status, err = coerce_enum_arg(
            args.get("status"),
            tuple(s.value for s in LeaveStatus),
            field_name="status",
        )
        if err is not None:
            return ToolResult.failure(err, tool=self.name)

        year, err = coerce_int_arg(
            args.get("year"), field_name="year", minimum=YEAR_MIN, maximum=YEAR_MAX
        )
        if err is not None:
            return ToolResult.failure(err, tool=self.name)
        if year is None:
            year = self._current_year()

        # ---------- 2. 查记录（⚠️ 永远带 ctx.user_id）----------
        # 多取一条用于判断"是否还有更多"，但不把它显示出来
        rows = await self.leave_repo.list_by_user(
            ctx.user_id,
            leave_type=leave_type,
            status=status,
            year=year,
            limit=RECORD_LIMIT + 1,
        )
        more = len(rows) > RECORD_LIMIT
        rows = rows[:RECORD_LIMIT]

        # ---------- 3. 汇总已用天数 ----------
        # 只统计"已批准"的 —— 这是业务规则，在 SQL 里做（见 LeaveRepository）
        if leave_type is not None:
            types_to_sum = [LeaveType(leave_type)]
        else:
            types_to_sum = list(LeaveType)

        used: dict[str, int] = {}
        for lt in types_to_sum:
            used[lt.value] = await self.leave_repo.sum_approved_days(
                ctx.user_id, lt, year=year
            )

        # ---------- 4. 额度（用于算剩余）----------
        employee = await self.employee_repo.get_by_user_id(ctx.user_id)

        # ---------- 5. 组装给模型看的文本 ----------
        parts = [f"【{year} 年度请假汇总】"]
        for lt in types_to_sum:
            used_days = used[lt.value]
            label = _TYPE_LABELS.get(lt.value, lt.value)
            if lt is LeaveType.ANNUAL:
                if employee is None:
                    parts.append(
                        f"- {label}：已用 {used_days} 天"
                        f"（额度未知——未找到你的员工档案，无法算出剩余）"
                    )
                else:
                    total = employee.annual_leave_total
                    parts.append(
                        f"- {label}：额度 {total} 天，已用 {used_days} 天，"
                        f"剩余 {total - used_days} 天"
                    )
            else:
                parts.append(f"- {label}：已用 {used_days} 天")

        parts.append(
            "（已用天数**只统计已批准**的申请；待审批 / 已驳回 / 已撤销都不计入。"
            "跨年请假按开始日期所属年份整体计入。）"
        )

        # ---------- 6. 记录列表 ----------
        parts.append("")
        if not rows:
            filters = []
            if leave_type is not None:
                filters.append(f"假别={_TYPE_LABELS.get(leave_type, leave_type)}")
            if status is not None:
                filters.append(f"状态={_STATUS_LABELS.get(status, status)}")
            suffix = f"（筛选条件：{'、'.join(filters)}）" if filters else ""
            parts.append(f"【请假记录】没有符合条件的记录。{suffix}")
        else:
            header = f"【请假记录】共 {len(rows)} 条"
            if more:
                header += f"（仅显示最早的 {RECORD_LIMIT} 条）"
            parts.append(header)
            for i, row in enumerate(rows, 1):
                label = _TYPE_LABELS.get(row.leave_type, row.leave_type)
                st = _STATUS_LABELS.get(row.status, row.status)
                reason = f"  事由：{row.reason}" if row.reason else ""
                parts.append(
                    f"{i}. {row.start_date.isoformat()} ~ {row.end_date.isoformat()}"
                    f"  {label} {row.days} 天  [{st}]{reason}"
                )

        content = truncate_tool_result("\n".join(parts))

        logger.info(
            "请假记录查询完成",
            user_id=ctx.user_id,
            year=year,
            records=len(rows),
            leave_type=leave_type,
            status=status,
        )

        return ToolResult(
            content=content,
            sources=[],
            meta={
                "tool": self.name,
                "year": year,
                "records": len(rows),
                "used_days": used,
                # 额度/剩余放在 meta 里便于排查（content 里也有）
                "annual_quota": (
                    employee.annual_leave_total if employee is not None else None
                ),
            },
        )
