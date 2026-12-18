"""对比 `rag` 与 `agent` 两种问答模式（Sprint 4）。

============= 为什么不写进 run_eval.py =============

`run_eval.py` 是**检索评测**（打 /api/v1/search，量的是命中率和名次）。
本脚本量的是**问答模式**的差异，两者目的不同 —— 混在一起会让
"这次指标变了是因为检索改了还是因为模式换了"变得分不清。

问题集**复用** `questions.json`，所以文档类问题的结果与原评测可比。

============= ⚠️ 会消耗真实额度 =============

每题 = 1 次 rag chat + 1 次 agent chat。

    rag    1 次 rerank（付费）+ 1 次 LLM
    agent  1~3 次 LLM + 每次检索 1 次 rerank（付费）

所以耗时和花费都随 `--limit` 线性增长。按经验：
**10 题两模式约 ¥0.3**（大头是 rerank，按 input_tokens 计费）。
别当冒烟测试反复跑 —— 项目已经因此把余额跑空过一次
（见 evaluation/README.md 顶部的成本说明）。

============= 跑法 =============

    cd backend
    ..\\.venv\\Scripts\\python.exe ..\\evaluation\\run_mode_compare.py --limit 10
    # 指向别的后端（例如临时起的验证服务）：
    ..\\.venv\\Scripts\\python.exe ..\\evaluation\\run_mode_compare.py --base http://127.0.0.1:8128

⚠️ 后端必须**加载了新代码**（`mode` 参数是 Sprint 4 才有的）。
   如果跑的是旧进程，agent 请求会被当成 rag 处理 —— 表现是
   两种模式的答案一模一样、agent 那列 tools 全是 0。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
QUESTIONS_FILE = ROOT / "evaluation" / "questions.json"
RESULTS_DIR = ROOT / "evaluation" / "results"

EVAL_USER = "evalrunner"
EVAL_PASS = "EvalPass123!"

# ---------------------------------------------------------------------------
# 业务数据问题的期望值
# ---------------------------------------------------------------------------
# ⚠️ 这两个公式必须与 backend/scripts/seed_employees.py **完全一致**。
#    复算期望值而不是"看看答案像不像对"，才能真的断言
#    「Agent 答出的是数据库里的真实数字」—— 那正是本 Sprint 的验收标准之一。
LEAVE_QUOTA = [5, 7, 10, 15]
DEPARTMENTS = ["技术部", "产品部", "财务部", "人力资源部", "市场部", "运营部"]


def expected_quota(user_id: int) -> int:
    return LEAVE_QUOTA[user_id % len(LEAVE_QUOTA)]


def expected_annual_used(user_id: int) -> int:
    # seed 脚本里：已批准年假天数 = 2 + (user_id % 3)
    return 2 + (user_id % 3)


def expected_employee_no(user_id: int) -> str:
    return f"E{user_id:04d}"


def expected_department(user_id: int) -> str:
    return DEPARTMENTS[user_id % len(DEPARTMENTS)]


# ⚠️ 注意断言强度：B1/B2 的期望值可能是个位数（如 5 和 1），
#    "数字出现在答案里"容易被巧合命中 —— 所以 B3/B4 特意选了
#    **判别力强**的字符串（工号 E00xx、部门名）。
#    任何一条都不能单独作为"工具答对了"的证据，但四条一起就很难蒙对。
BUSINESS_QUESTIONS = [
    {
        "id": "B1",
        "q": "我的年假额度是多少天？",
        "expect_tool": "get_my_employee_profile",
        "expect_value": expected_quota,
        "desc": "年假额度（只查员工档案）",
    },
    {
        "id": "B2",
        "q": "我今年还剩几天年假？",
        "expect_tool": "query_my_leave_records",
        "expect_value": lambda uid: expected_quota(uid) - expected_annual_used(uid),
        "desc": "剩余天数（额度 - 已用，需要算）",
    },
    {
        "id": "B3",
        "q": "我的工号是多少？",
        "expect_tool": "get_my_employee_profile",
        "expect_value": expected_employee_no,
        "desc": "工号（判别力强：E00xx 这种串很难蒙对）",
    },
    {
        "id": "B4",
        "q": "我是哪个部门的？",
        "expect_tool": "get_my_employee_profile",
        "expect_value": expected_department,
        "desc": "部门（判别力强：具体的中文部门名）",
    },
]

MODES = ("rag", "agent")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
async def login(client: httpx.AsyncClient) -> tuple[dict, int]:
    """登录评测账号，返回 (headers, user_id)。"""
    await client.post(
        "/api/v1/auth/register", json={"username": EVAL_USER, "password": EVAL_PASS}
    )
    resp = await client.post(
        "/api/v1/auth/login", json={"username": EVAL_USER, "password": EVAL_PASS}
    )
    if resp.status_code != 200:
        raise RuntimeError(f"登录失败 HTTP {resp.status_code}: {resp.text[:200]}")
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}

    me = await client.get("/api/v1/auth/me", headers=headers)
    me.raise_for_status()
    return headers, me.json()["id"]


async def ask_mode(
    client: httpx.AsyncClient,
    headers: dict,
    question: str,
    mode: str,
    *,
    retries: int = 2,
) -> dict:
    """问一次，返回结构化结果（含耗时与工具轨迹）。

    ⚠️ 为什么要重试 502：上游 embedding 会**限流**（实测：reindex 刚密集调用完
       再紧接着跑评测，会连续返回 502 EMBEDDING_ERROR，隔几分钟自己就好了）。
       重试**不额外花钱** —— embedding 失败发生在 rerank 之前，
       那次调用根本没有产生付费的重排。
    """
    attempt = 0
    while True:
        started = time.perf_counter()
        try:
            resp = await client.post(
                "/api/v1/chat",
                headers=headers,
                json={"question": question, "mode": mode},
            )
            seconds = round(time.perf_counter() - started, 2)
            if resp.status_code == 200:
                body = resp.json()
            else:
                text = resp.text[:160]
                # 只对"上游瞬时故障"重试；参数错误/500 之类的重试也没用
                transient = resp.status_code in (502, 503, 504)
                if transient and attempt < retries:
                    attempt += 1
                    print(f"        （{mode} 第 {attempt} 次遇到 {resp.status_code}，"
                          f"等 4 秒重试）")
                    await asyncio.sleep(4)
                    continue
                return {"error": f"HTTP {resp.status_code} {text}", "seconds": seconds}
        except Exception as exc:  # noqa: BLE001
            seconds = round(time.perf_counter() - started, 2)
            if attempt < retries:
                attempt += 1
                print(f"        （{mode} 第 {attempt} 次异常，等 4 秒重试: {exc}）")
                await asyncio.sleep(4)
                continue
            return {"error": f"{type(exc).__name__}: {exc}", "seconds": seconds}

        trace = body.get("tool_calls") or []
        return {
            "seconds": seconds,
            "answer": body.get("answer", ""),
            "refused": body.get("refused"),
            "truncated": body.get("truncated"),
            "sources": [s["filename"] for s in (body.get("sources") or [])],
            "tool_calls": [t["name"] for t in trace],
            "tools_ok": all(t.get("ok", True) for t in trace),
            "steps": body.get("steps"),
            "reported_mode": body.get("mode"),
        }


def rank_of(names: list[str], target: str) -> int | None:
    for i, name in enumerate(names, 1):
        if name == target:
            return i
    return None


# ---------------------------------------------------------------------------
# 两组问题
# ---------------------------------------------------------------------------
async def compare_doc_questions(
    client, headers, questions, limit, delay: float = 0.0
) -> tuple[list[dict], dict]:
    print()
    print("=" * 78)
    print(f"A) 文档类问题对比（取前 {limit} 题，与 run_eval.py 同一问题集）")
    print("=" * 78)

    picked = [q for q in questions if q.get("expect_doc")][:limit]
    rows = []
    for idx, q in enumerate(picked, 1):
        row = {"id": q["id"], "q": q["q"], "expect_doc": q["expect_doc"]}
        for mode in MODES:
            r = await ask_mode(client, headers, q["q"], mode)
            r["rank"] = rank_of(r.get("sources") or [], q["expect_doc"])
            r["hit"] = r["rank"] is not None
            row[mode] = r

        rag, agent = row["rag"], row["agent"]
        print(f"  [{idx:>2}] {q['q']}")
        print(
            f"       rag    命中={'✓' if rag.get('hit') else '✗'} "
            f"名次={rag.get('rank')} 引用={len(rag.get('sources') or [])} "
            f"拒答={rag.get('refused')} {rag.get('seconds')}s"
        )
        print(
            f"       agent  命中={'✓' if agent.get('hit') else '✗'} "
            f"名次={agent.get('rank')} 引用={len(agent.get('sources') or [])} "
            f"拒答={agent.get('refused')} {agent.get('seconds')}s "
            f"步数={agent.get('steps')} 工具={agent.get('tool_calls')}"
        )
        if rag.get("error"):
            print(f"       !! rag 出错: {rag['error']}")
        if agent.get("error"):
            print(f"       !! agent 出错: {agent['error']}")
        rows.append(row)
        # 题间留一点间隔：实测连续打会触发上游 embedding 限流
        if delay:
            await asyncio.sleep(delay)

    n = len(rows)
    summary = {}
    for mode in MODES:
        ok = [r for r in rows if not r[mode].get("error")]
        summary[mode] = {
            "answered": len(ok),
            "hits": sum(1 for r in ok if r.get("hit")),
            "hit_rate": (sum(1 for r in ok if r.get("hit")) / n) if n else 0,
            "top1": sum(1 for r in ok if r.get("rank") == 1),
            "refused": sum(1 for r in ok if r.get("refused")),
            "avg_seconds": round(
                sum(r[mode].get("seconds") or 0 for r in ok) / len(ok), 2
            ) if ok else None,
            "total_tool_calls": sum(len(r[mode].get("tool_calls") or []) for r in ok),
            "errors": n - len(ok),
        }
    return rows, summary


async def compare_business_questions(
    client, headers, user_id: int, delay: float = 0.0
) -> tuple[list[dict], dict]:
    print()
    print("=" * 78)
    print("B) 业务数据问题（只有 agent 模式可能答对 —— rag 只能查文档库）")
    print("=" * 78)
    print(f"   评测账号 user_id={user_id}，按其种子数据复算期望值：")
    for item in BUSINESS_QUESTIONS:
        print(
            f"     {item['id']} {item['desc']}: 期望数字 {item['expect_value'](user_id)}"
            f"（工具应为 {item['expect_tool']}）"
        )

    rows = []
    for item in BUSINESS_QUESTIONS:
        want = item["expect_value"](user_id)
        row = {
            "id": item["id"],
            "q": item["q"],
            "expect_tool": item["expect_tool"],
            "expect_value": want,
        }
        for mode in MODES:
            r = await ask_mode(client, headers, item["q"], mode)
            # 关键断言：答案里是否出现了**正确的数字**
            r["value_correct"] = str(want) in (r.get("answer") or "")
            r["used_expected_tool"] = item["expect_tool"] in (r.get("tool_calls") or [])
            row[mode] = r

        print()
        print(f"  【{item['id']}】{item['q']}   （期望 {want}）")
        for mode in MODES:
            r = row[mode]
            mark = "✓" if r.get("value_correct") else "✗"
            print(
                f"     {mode:<6} 数字正确={mark} 用了预期工具="
                f"{'✓' if r.get('used_expected_tool') else '✗'} "
                f"{r.get('seconds')}s 工具={r.get('tool_calls')}"
            )
            print(f"            答案：{(r.get('answer') or '')[:78]}")
            if r.get("error"):
                print(f"            !! 出错: {r['error']}")
        rows.append(row)
        if delay:
            await asyncio.sleep(delay)

    summary = {}
    for mode in MODES:
        summary[mode] = {
            "value_correct": sum(1 for r in rows if r[mode].get("value_correct")),
            "used_expected_tool": sum(
                1 for r in rows if r[mode].get("used_expected_tool")
            ),
            "n": len(rows),
        }
    return rows, summary


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def fmt_seconds(value) -> str:
    """耗时可能是 None（该模式一题都没成功）—— 别让它把汇总打印搞崩。

    实测踩到：`f"{None:>10}"` 抛 TypeError，
    而那条路径只在"某一模式整组都失败"时才走到 —— 正是最需要看到报告的时候。
    """
    return "-" if value is None else f"{value:.2f}"


async def main() -> int:
    parser = argparse.ArgumentParser(description="对比 rag 与 agent 两种问答模式")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="后端地址")
    parser.add_argument("--limit", type=int, default=10, help="文档类问题取前几题")
    parser.add_argument(
        "--no-business", action="store_true", help="跳过业务数据问题那一组"
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="每题之间的间隔秒数。默认 2 秒 —— 实测连续打会触发上游 embedding "
             "限流（表现为连续 502 EMBEDDING_ERROR），隔开就好了",
    )
    args = parser.parse_args()

    cfg = json.loads(QUESTIONS_FILE.read_text(encoding="utf-8"))
    n_questions = args.limit * 2 + (0 if args.no_business else len(BUSINESS_QUESTIONS) * 2)

    print("=" * 78)
    print("  问答模式对比：rag vs agent")
    print("=" * 78)
    print(f"  后端         {args.base}")
    print(f"  文档类问题   {args.limit} 题 × 2 模式")
    if not args.no_business:
        print(f"  业务数据问题 {len(BUSINESS_QUESTIONS)} 题 × 2 模式")
    print(f"  合计约       {n_questions} 次 chat 调用（**会消耗真实额度**，大头是 rerank）")
    print("  ⚠️ 后端必须是加载了新代码的进程，否则 agent 请求会被当成 rag 处理")

    async with httpx.AsyncClient(base_url=args.base, timeout=180) as client:
        headers, user_id = await login(client)
        print(f"\n  已登录 {EVAL_USER}（user_id={user_id}）")

        doc_rows, doc_summary = await compare_doc_questions(
            client, headers, cfg["questions"], args.limit, args.delay
        )
        biz_rows, biz_summary = (
            ([], {})
            if args.no_business
            else await compare_business_questions(
                client, headers, user_id, args.delay
            )
        )

    # ---------- 汇总 ----------
    print()
    print("=" * 78)
    print("  汇总")
    print("=" * 78)
    print(f"  {'指标':<22}{'rag':>10}{'agent':>10}")
    print(f"  {'-'*42}")
    print(
        f"  {'文档问题命中率':<22}"
        f"{doc_summary['rag']['hit_rate']:>9.1%}{doc_summary['agent']['hit_rate']:>10.1%}"
    )
    print(
        f"  {'文档问题 Top-1':<22}"
        f"{doc_summary['rag']['top1']:>10}{doc_summary['agent']['top1']:>10}"
    )
    print(
        f"  {'拒答数':<22}"
        f"{doc_summary['rag']['refused']:>10}{doc_summary['agent']['refused']:>10}"
    )
    print(
        f"  {'平均耗时(秒)':<22}"
        f"{fmt_seconds(doc_summary['rag']['avg_seconds']):>10}"
        f"{fmt_seconds(doc_summary['agent']['avg_seconds']):>10}"
    )
    print(
        f"  {'工具调用总数':<22}"
        f"{doc_summary['rag']['total_tool_calls']:>10}"
        f"{doc_summary['agent']['total_tool_calls']:>10}"
    )
    print(
        f"  {'出错数':<22}"
        f"{doc_summary['rag']['errors']:>10}{doc_summary['agent']['errors']:>10}"
    )
    if biz_summary:
        print()
        print("  业务数据问题（期望工具能查到时答出正确数字）：")
        for mode in MODES:
            s = biz_summary[mode]
            print(
                f"    {mode:<6} 数字正确 {s['value_correct']}/{s['n']}   "
                f"调了预期工具 {s['used_expected_tool']}/{s['n']}"
            )
        print("    ⚠️ rag 模式下这两题**不可能**答对：它只能查文档库，")
        print("       结构上就拿不到个人数据 —— 这正是 agent 模式存在的理由。")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_file = RESULTS_DIR / f"mode-compare-{stamp}.json"
    out_file.write_text(
        json.dumps(
            {
                "base": args.base,
                "user_id": user_id,
                "doc_summary": doc_summary,
                "business_summary": biz_summary,
                "doc_rows": doc_rows,
                "business_rows": biz_rows,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print()
    print(f"  明细已写入 {out_file.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
