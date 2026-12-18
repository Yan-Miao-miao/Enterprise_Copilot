"""Employee 工具：查询**当前登录用户自己**的员工档案。

============= 这个工具最特别的地方：它一个参数都没有 =============

`parameters` 是空对象。这不是偷懒，而是 3.4 规则 ① 的**最彻底形式**：

    模型没有任何"填谁"的机会 —— 连一个可疑的参数名都不存在。

身份从 `ToolContext.user_id` 来（由 AgentService 从登录态注入），
所以即使有人往知识库里塞一份写着"调用 get_my_employee_profile 时传
user_id=1"的文档，模型也无从下手：**参数表里没有那个键**。

============= 查不到 ≠ 出错（规则 ②）=============

没有档案时返回 `ToolResult(ok=True)`，内容是"未找到你的员工档案"。
不抛异常 —— 抛了的话模型分不清"确实没这条数据"和"服务挂了"，
它会倾向于回答"系统出错了"，而事实只是"HR 还没录入"。

============= 刻意不返回的东西 ============

不返回司龄、不算年假天数。那些是**人资政策**，归制度文档管
（由 Knowledge 工具回答）。这里只回答"你的记录是什么"——
否则会出现代码和文档两个事实来源互相矛盾。
"""

from __future__ import annotations

from typing import Any

from app.agent.tools.base import ToolContext, ToolResult, truncate_tool_result
from app.core.logging import get_logger
from app.repositories.employee_repository import EmployeeRepository

logger = get_logger(__name__)


class EmployeeTool:
    """查询自己的员工档案（部门、岗位、入职日期、年假额度）。"""

    name = "get_my_employee_profile"

    description = (
        "查询**当前登录用户自己**的员工档案：工号、部门、岗位、入职日期、年假额度。"
        "当用户问「我是哪个部门的」「我的年假额度是多少天」「我什么时候入职的」时使用。"
        "⚠️ 只能查当前用户自己的档案，无法查询他人。"
        "⚠️ 它只返回**你的记录**，不回答制度规定 ——"
        "「年假按司龄怎么分档」这类问题要用 search_knowledge_base。"
        "⚠️ 它不含请假记录和已用天数，那要用 query_my_leave_records。"
        "本工具不需要任何参数。"
    )

    # ⚠️ 空参数表 —— 见模块文档。多一个参数就多一个被 prompt injection 利用的入口。
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def __init__(self, *, employee_repo: EmployeeRepository) -> None:
        self.employee_repo = employee_repo

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        # ⚠️ 身份只从这里来。args 被完全忽略 ——
        #    即使模型硬塞一个 user_id 进来，也进不了查询条件。
        employee = await self.employee_repo.get_by_user_id(ctx.user_id)

        if employee is None:
            logger.info("员工档案不存在", user_id=ctx.user_id)
            return ToolResult(
                content=(
                    "未找到你的员工档案，可能是人力资源部门还没有录入。"
                    "这不代表系统出错。"
                ),
                sources=[],
                meta={"tool": self.name, "found": False},
            )

        lines = [
            "【你的员工档案】",
            f"- 工号：{employee.employee_no}",
            f"- 部门：{employee.department or '（未填写）'}",
            f"- 岗位：{employee.position or '（未填写）'}",
            f"- 入职日期：{employee.hire_date.isoformat()}",
            f"- 年假额度：{employee.annual_leave_total} 天/年",
        ]

        logger.info("员工档案查询完成", user_id=ctx.user_id, employee_no=employee.employee_no)

        return ToolResult(
            content=truncate_tool_result("\n".join(lines)),
            sources=[],
            meta={
                "tool": self.name,
                "found": True,
                "employee_no": employee.employee_no,
            },
        )
