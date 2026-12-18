"""ORM 模型统一导出。

为什么要这个文件：
所有模型都必须被 import 过，才会注册到 Base.metadata，进而被 create_all 建表。
如果让 app/core/db.py 逐个导入具体模块，每加一个模型就要改一处。
用这个 __init__ 做统一出口，新增模型时只需在这里补一行。

📌 新增模型时，除了定义模型文件，务必在这里导出。

⚠️ 补充说明（Sprint 4 Step 4.2 核实）：
    core/db.py 的 init_db() 里那行 `from app.models import user, document`
    并**没有**列出 conversation，但 conversations 表照样被建出来了 ——
    因为导入 app.models 这个包会执行本文件，而本文件导入了全部模型。
    所以**真正决定建表的是这里**。init_db 里那行只是起显眼作用。
"""

from app.models.user import User
from app.models.project import Project
from app.models.document import DocumentStatus, Document
from app.models.conversation import Conversation, Message, MessageRole
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest, LeaveStatus, LeaveType

__all__ = [
    "User",
    "Project",
    "DocumentStatus",
    "Document",
    "Conversation",
    "Message",
    "MessageRole",
    "Employee",
    "LeaveRequest",
    "LeaveStatus",
    "LeaveType",
]
