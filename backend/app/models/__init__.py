"""ORM 模型统一导出。

为什么要这个文件：
所有模型都必须被 import 过，才会注册到 Base.metadata，进而被 create_all 建表。
如果让 app/core/db.py 逐个导入具体模块，每加一个模型就要改一处。
用这个 __init__ 做统一出口，新增模型时只需在这里补一行。

📌 新增模型时，除了定义模型文件，务必在这里导出。
"""

from app.models.user import User
from app.models.document import DocumentStatus, Document
from app.models.conversation import Conversation, Message, MessageRole

__all__ = [
    "User",
    "DocumentStatus",
    "Document",
    "Conversation",
    "Message",
    "MessageRole",
]
