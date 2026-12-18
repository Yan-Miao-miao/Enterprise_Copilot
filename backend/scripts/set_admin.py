"""把某个用户设成管理员 —— 解决「第一个管理员从哪来」这个死锁。

============= 为什么必须有这个脚本 =============

注册接口不允许指定角色（`UserCreate` 里没有 role 字段），所以所有人
注册出来都是 `employee`。而管理接口又要求 admin 权限 ——
**没有任何办法从系统内部产生第一个管理员**。

这是所有 RBAC 系统的共同问题（"鸡生蛋"）。标准做法是留一条
**只在服务器上执行**的引导路径，而不是给接口开个后门
（后门一旦存在，就是永久的提权入口）。

============= 为什么用脚本而不是一条 SQL =============

一条 `UPDATE users SET role='admin'` 也能做到，但：

    1. 它会绕过角色白名单校验 —— 手打 `'Admin'` 就会静默失权
       （这正是 P6 要修的问题，不能又开一个口子）
    2. 脚本会**列出改动前后**的角色，执行者能确认改对了
    3. 脚本会检查"系统里还有没有别的管理员"，避免误判

============= 用法 =============

    cd backend
    ..\\.venv\\Scripts\\python.exe scripts\\set_admin.py --username 你的账号
    ..\\.venv\\Scripts\\python.exe scripts\\set_admin.py --username 某人 --role superadmin
    ..\\.venv\\Scripts\\python.exe scripts\\set_admin.py --list

⚠️ 这个脚本**不需要**任何权限校验 —— 能登进服务器跑 Python 的人，
   本来就有数据库权限。所以它不该被部署成接口。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from app.core.db import AsyncSessionLocal, engine  # noqa: E402
from app.core.roles import ALL_ROLES, ADMIN_ROLES, normalize_role  # noqa: E402
from app.models.user import User  # noqa: E402
from app.repositories.user_repository import UserRepository  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description="把用户设成管理员（引导用）")
    parser.add_argument("--username", help="目标用户名")
    parser.add_argument(
        "--role",
        default="admin",
        help=f"要设置的角色，默认 admin。可选：{', '.join(ALL_ROLES)}",
    )
    parser.add_argument("--list", action="store_true", help="只列出当前的管理员")
    args = parser.parse_args()

    async with AsyncSessionLocal() as db:
        repo = UserRepository(db)

        if args.list or not args.username:
            admins = list(
                (await db.execute(
                    select(User).where(User.role.in_(ADMIN_ROLES)).order_by(User.id)
                )).scalars().all()
            )
            total = (await db.execute(select(User))).scalars().all()
            print(f"用户总数: {len(total)}")
            print(f"管理员数: {len(admins)}")
            for u in admins:
                state = "启用" if u.is_active else "**已停用**"
                print(f"  id={u.id:3} {u.username:24} {u.role:11} {state}")
            if not admins:
                print()
                print("⚠️ 当前没有任何管理员 —— 管理接口谁都进不去。")
                print("   用 --username <你的账号> 设一个。")
            # ⚠️ 这里**不能直接 return** —— 会跳过引擎释放，
            #    于是 aiomysql 的连接在事件循环关闭后才被回收，
            #    打出一大段 `RuntimeError: Event loop is closed` 的假故障。
            #    统一走到函数末尾释放。
            code = 0
        else:
            code = await _apply_role(repo, args.username, args.role)

    await engine.dispose()
    return code


async def _apply_role(repo: UserRepository, username: str, raw_role: str) -> int:
    """设置角色。返回退出码。"""
    # ⚠️ 走 normalize_role，和接口用同一套校验。
    #    直接写字符串的话，手打 'Admin' 会静默失权。
    try:
        role = normalize_role(raw_role)
    except Exception as exc:  # noqa: BLE001
        print(f"角色不合法：{exc}")
        return 2

    user = await repo.get_by_username(username)
    if user is None:
        print(f"找不到用户：{username}")
        print("（先在前端注册，或者确认用户名拼写）")
        return 2

    if user.role == role:
        print(f"{user.username} 已经是 {role}，无需改动。")
        return 0

    old_role = user.role
    await repo.set_role(user.id, role)

    print(f"已设置：{user.username}")
    print(f"  角色: {old_role} -> {role}")
    print(f"  启用: {user.is_active}")

    if not user.is_active:
        # 停用状态下设成管理员没有意义 —— 明确提醒，但不自动改
        # （自动启用会让执行者以为自己只改了角色）
        print()
        print("⚠️ 该账号目前是**停用**状态，设成管理员也登不进去。")
        print("   启用请用管理接口 PATCH /admin/users/{id}/active")

    remaining = await repo.count_active_admins()
    print(f"  当前可用管理员数: {remaining}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
