"""端到端冒烟：验证当前这套环境真的能跑通（Sprint 5 收尾用）。

    cd backend
    ..\\.venv\\Scripts\\python.exe scripts\\smoke_e2e.py

============= 为什么要单独一个脚本 =============

测试套件跑绿**不等于**"部署起来的这套东西能用"：

    - 测试用内存 SQLite + 假的上游，**不碰**真实的 MySQL / Qdrant / Redis
    - 测试用 ASGITransport，**不起**真实 HTTP 服务
    - 测试不验证前端能不能构建/访问

所以收尾时需要一个"对着真服务打"的冒烟脚本。它不是测试的替代品，
而是补上"测试故意隔离掉的那一层"。

⚠️ 会花钱：`/chat` 会触发 1 次 rerank + 1 次 LLM（约 ¥0.02）。
   所以**默认不跑问答**，要跑得显式加 `--with-chat`。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

BACKEND = "http://127.0.0.1:8000"

# ⚠️ 前端**故意用 localhost** 而不是 127.0.0.1：
#    vite 默认只绑 `localhost`，而在这台机器上 `localhost` 解析到 **IPv6 的 ::1**。
#    实测：`[::1]:5173` -> 200，而 `127.0.0.1:5173` 连不上。
#    （uvicorn 绑的是 127.0.0.1，所以后端用 IPv4 是对的 —— 两边不一样。）
FRONTEND = "http://localhost:5173"

# ⚠️⚠️ `trust_env=False` 是**必须的**，不是优化：
#
#    这台机器上启用了系统代理（注册表里 `ProxyEnable=1`，
#    `ProxyServer=127.0.0.1:7890`，Clash 一类）。httpx **会读它**，
#    而 bypass 列表里只有 `127.*` 命中、**`localhost` 不命中** ——
#    于是对 `localhost:5173` 的请求被送到那个代理，代理连不上 vite，
#    返回 **502 且响应体为 0 字节**。
#
#    而这个现象很有欺骗性：
#        curl.exe            不读注册表代理 -> 200 正常
#        Invoke-WebRequest   尊重 ProxyOverride（含 localhost）-> 200 正常
#        httpx               走了代理 -> 502
#    三个工具三种结果，很容易误判成"vite 坏了"。
#
#    这个脚本测的是**本机服务**，本来就不该走代理。
TRUST_ENV = False

USERNAME = "evalrunner"
PASSWORD = "EvalPass123!"


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-chat", action="store_true", help="也跑一次真实问答（会花钱）")
    parser.add_argument("--base", default=BACKEND)
    args = parser.parse_args()

    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(f"  {'OK  ' if ok else '!!  '} {label:26} {detail}")
        if not ok:
            failures.append(label)

    async with httpx.AsyncClient(
        base_url=args.base, timeout=180, trust_env=TRUST_ENV
    ) as c:
        # --- 存活（不查外部依赖）---
        try:
            r = await c.get("/api/v1/health")
            check("/health", r.status_code == 200, f"{r.status_code} {r.json().get('status')}")
        except Exception as exc:  # noqa: BLE001
            check("/health", False, f"连不上：{type(exc).__name__}")
            print("\n  后端没在跑？先启动：uvicorn app.main:app --port 8000")
            return 1

        # --- 登录 ---
        r = await c.post(
            "/api/v1/auth/login", json={"username": USERNAME, "password": PASSWORD}
        )
        if r.status_code != 200:
            check("登录", False, f"{r.status_code} {r.text[:160]}")
            return 1
        body = r.json()
        check("登录", True, f"拿到 access + refresh")

        headers = {"Authorization": f"Bearer {body['access_token']}"}

        # --- 刷新（rotation 生效说明 Redis 那条链路通）---
        r = await c.post(
            "/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]}
        )
        check(
            "refresh（rotation）",
            r.status_code == 200 and "refresh_token" in r.json(),
            f"{r.status_code}，返回了新 refresh_token",
        )

        # --- 就绪（查所有外部依赖）---
        r = await c.get("/api/v1/ready", headers=headers)
        checks = r.json().get("checks", {}) if r.status_code == 200 else {}
        print(f"      /ready 明细: {checks}")
        check(
            "database 正常",
            checks.get("database") == "ok",
            str(checks.get("database")),
        )
        # ⚠️ redis 未启用是**预期的**（默认配置）—— 只报告不判失败，
        #    但要把"限流与吊销不生效"这句话显式打出来。
        redis_state = str(checks.get("redis"))
        if redis_state.startswith("disabled"):
            print(f"      提示：Redis {redis_state}")

        # --- 业务数据 ---
        r = await c.get("/api/v1/documents", headers=headers)
        docs = r.json() if r.status_code == 200 else []
        check("/documents", r.status_code == 200, f"{len(docs)} 份")

        r = await c.get("/api/v1/conversations", headers=headers)
        check("/conversations", r.status_code == 200, f"{len(r.json())} 个会话")

        # --- 越权：admin 端点对普通用户应当 403 ---
        r = await c.get("/api/v1/admin/users", headers=headers)
        check(
            "/admin/users 越权拦截",
            r.status_code in (401, 403),
            f"{r.status_code}（evalrunner 是 employee，应被拒）",
        )

        # --- /metrics ---
        r = await c.get("/api/v1/metrics")
        has_money = "llm_calls_total" in r.text and "rerank_calls_total" in r.text
        check("/metrics 可抓取", r.status_code == 200 and has_money, "含 LLM/rerank 计数")

        # --- 真实问答（可选）---
        if args.with_chat:
            print()
            print("  真实问答（rag 模式，约 ¥0.02）…")
            r = await c.post(
                "/api/v1/chat",
                json={"question": "年假天数是怎么按司龄划分的？", "mode": "rag"},
                headers=headers,
            )
            if r.status_code != 200:
                check("/chat", False, f"{r.status_code} {r.text[:200]}")
            else:
                b = r.json()
                names = [s["filename"] for s in b["sources"]]
                check("/chat", True, f"mode={b['mode']} 引用 {len(names)} 条")
                for n in names[:3]:
                    print(f"        引用: {n}")
                answer = (b["answer"] or "").replace("\n", " ")
                print(f"        答案: {answer[:160]}")
                check("答案里有内容", bool(answer.strip()))

    # --- 前端 ---
    print()
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=TRUST_ENV) as c:
            r = await c.get(FRONTEND + "/")
            check("前端（vite dev）", r.status_code == 200, f"{len(r.content)} 字节 HTML")
    except Exception as exc:  # noqa: BLE001
        check("前端（vite dev）", False, f"{type(exc).__name__}（npm run dev 起了吗）")

    print()
    if failures:
        print(f"  失败 {len(failures)} 项: {failures}")
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
