"""角色定义与等级 —— 权限判断的唯一来源。

============= 为什么单独一个文件 =============

改造前 `role` 是一个**任意字符串**（`String(20)`），往库里写 `'Admin'`（大写）
不会报错，只是**静默失去所有权限** —— 因为 `require_role` 做的是
精确字符串比较。这类错误没有任何提示，排查起来极其费时。

所以现在：
    · 角色集合定义在这里，写入前必须校验（见 `normalize_role`）
    · 等级关系也定义在这里（见 `ROLE_ORDER`），不许在接口里写死比较

============= 等级规则（管理接口的越权防线）=============

    employee(0) < admin(1) < superadmin(2)

管理操作遵守两条：

    ① 不能修改**自己** —— 防止一次误操作把自己降级/禁用，导致没人能管
    ② 目标的当前等级必须**严格低于**操作者

第 ② 条的后果要说清楚（这是有意的取舍）：
    · superadmin 能管 admin 和 employee，但**管不了另一个 superadmin**
    · admin 只能管 employee，**管不了另一个 admin**
    · 因此「admin 把人提成 admin」之后就收不回来了，需要 superadmin 处理

    为什么接受这个不便：同级互改意味着两个 admin 可以互相降级/禁用，
    那是比"提上去收不回来"严重得多的问题 —— 前者会让系统陷入
    「谁最后点得快谁说了算」，后者只需要一个更高权限的账号来收拾。

⚠️ 这是**显式列出**而不是等级继承的实现方式（和 `require_role` 的既有
   风格一致：接口上写清楚谁能进，而不是靠一套隐含的等级推导）。
"""

from __future__ import annotations

from enum import StrEnum

# ⚠️ 异常定义在 `core/exceptions.py`（项目约定：所有业务异常集中在那里，
#    这样 `error_handlers.py` 才能靠 inspect 全量检查有没有漏登记）。
#    这里只是**引用**，不重复定义。
from app.core.exceptions import AdminOperationError, InvalidRoleError


class UserRole(StrEnum):
    EMPLOYEE = "employee"
    ADMIN = "admin"
    SUPERADMIN = "superadmin"


#: 所有合法角色。白名单 —— 不在里面的值一律拒绝写入。
ALL_ROLES: tuple[str, ...] = tuple(r.value for r in UserRole)

#: 角色等级。数字大 = 权限高。
#:
#: ⚠️ 只用于**管理接口的越权判断**（谁能改谁）。
#:    业务接口的权限判断仍然走 `require_role("admin", "superadmin")`
#:    这种显式列出 —— 两种写法各有用途，不要互相替代。
ROLE_ORDER: dict[str, int] = {
    UserRole.EMPLOYEE.value: 0,
    UserRole.ADMIN.value: 1,
    UserRole.SUPERADMIN.value: 2,
}

#: 拥有「管理」权限的角色（能进 /admin/* 接口）。
ADMIN_ROLES: tuple[str, ...] = (UserRole.ADMIN.value, UserRole.SUPERADMIN.value)


def normalize_role(raw: object) -> str:
    """校验并规范化角色名。不合法就抛 `InvalidRoleError`。

    ⚠️ 大小写不敏感是有意的：`'Admin'` 和 `'admin'` 在用户心里是同一个东西，
       直接拒绝会让人困惑。但**规范化后**才入库，所以库里永远是干净的小写。

    ⚠️ 不 strip 之外不做任何"猜测"：`'administrator'` 不会被猜成 admin。
       猜错的代价是给了不该给的权限，比报错严重得多。
    """
    if not isinstance(raw, str):
        raise InvalidRoleError(f"角色必须是字符串，收到 {type(raw).__name__}")

    normalized = raw.strip().lower()
    if normalized not in ALL_ROLES:
        raise InvalidRoleError(
            f"角色不合法：{raw!r}。只能是以下之一：{', '.join(ALL_ROLES)}"
        )
    return normalized


def role_level(role: str) -> int:
    """取角色等级。未知角色按最低级处理（fail safe）。

    ⚠️ 用 `.get(role, 0)` 而不是 `ROLE_ORDER[role]`：
       库里万一存了脏数据（历史遗留、手工 SQL），不该让整个接口 500。
       按最低权限处理，与 `get_current_user` 的 fail-safe 思路一致。
    """
    return ROLE_ORDER.get(role, 0)
