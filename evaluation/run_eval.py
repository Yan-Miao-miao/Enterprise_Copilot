"""RAG 检索评测。

跑法（需要后端已在运行）：
    cd backend
    ..\\.venv\\Scripts\\python.exe ..\\evaluation\\run_eval.py

它做四件事：
    1. 把 evaluation/questions.json 里的语料上传到知识库（已有的会按 checksum 去重）
    2. 等所有文档 ready
    3. 逐题调用 /api/v1/search（带重排），比对命中的文档
    4. 打印报告，并把结果写进 evaluation/results/latest.json

为什么用 HTTP 打真实服务而不是在进程内跑：
    进程内跑要自己造数据库、打桩各层，测出来的就不是真东西了。
    而且后端平时就开着，直接打它最省事，也最接近真实使用。

为什么不写断言：
    这是**评测**不是单元测试 —— 它输出的是数字（命中率、名次），
    用来判断"改了检索之后有没有变好"。断言会把评测退化成"过/不过"，
    丢掉最有价值的信息：差了多少、差在哪。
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
BASE = "http://127.0.0.1:8000"

# 评测用的账号。特意用固定名字 —— 重复跑不会越建越多。
EVAL_USER = "evalrunner"
EVAL_PASS = "EvalPass123!"


# ---------------------------------------------------------------------------
# 语料准备
# ---------------------------------------------------------------------------
async def ensure_corpus(client: httpx.AsyncClient, headers: dict, corpus: list[dict]) -> None:
    print("=" * 78)
    print("1) 准备语料")
    print("=" * 78)
    for item in corpus:
        path = ROOT / item["path"]
        if not path.exists():
            print(f"   !! 找不到 {item['path']}")
            continue
        with path.open("rb") as f:
            resp = await client.post(
                "/api/v1/documents",
                headers=headers,
                files={"file": (path.name, f, "application/octet-stream")},
            )
        if resp.status_code == 201:
            mark = "新增"
        elif resp.status_code == 200:
            mark = "已存在（去重）"
        else:
            mark = f"失败 HTTP {resp.status_code} {resp.text[:100]}"
        print(f"   [{mark}] {path.name}")


async def wait_ready(client: httpx.AsyncClient, headers: dict, timeout: int = 300) -> list[dict]:
    print()
    print("=" * 78)
    print("2) 等待入库")
    print("=" * 78)
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        docs = (await client.get("/api/v1/documents?limit=100", headers=headers)).json()
        states = {d["status"] for d in docs}
        line = (f"   {len(docs)} 份文档  "
                f"ready={sum(1 for d in docs if d['status'] == 'ready')}  "
                f"处理中={sum(1 for d in docs if d['status'] in ('pending','parsing','embedding'))}  "
                f"failed={sum(1 for d in docs if d['status'] == 'failed')}")
        if line != last:
            print(line)
            last = line
        if not (states & {"pending", "parsing", "embedding"}):
            break
        await asyncio.sleep(2)

    total_chunks = sum(d["chunk_count"] for d in docs)
    print(f"   总计 {total_chunks} 个 chunk")
    for d in sorted(docs, key=lambda x: -x["chunk_count"]):
        flag = "  <<< 失败" if d["status"] == "failed" else ""
        print(f"     {d['chunk_count']:4} chunks  {d['status']:8}  {d['filename']}{flag}")
        if d["status"] == "failed":
            print(f"           {d['error_message']}")
    return docs


# ---------------------------------------------------------------------------
# 评测
# ---------------------------------------------------------------------------
async def search(client: httpx.AsyncClient, headers: dict, query: str, top_n: int) -> dict:
    resp = await client.post(
        "/api/v1/search",
        headers=headers,
        json={"query": query, "top_k": 20, "rerank": True, "top_n": top_n},
    )
    resp.raise_for_status()
    return resp.json()


def rank_of(filenames: list[str], target: str) -> int | None:
    """正确文档在结果里排第几（1-based）。没出现返回 None。"""
    for i, name in enumerate(filenames, 1):
        if name == target:
            return i
    return None


async def run_questions(client, headers, questions, top_n) -> dict:
    print()
    print("=" * 78)
    print(f"3) 逐题检索（top_n={top_n}）")
    print("=" * 78)

    answerable = [q for q in questions if q.get("expect_doc")]
    negatives = [q for q in questions if not q.get("expect_doc")]

    rows = []
    for q in answerable:
        data = await search(client, headers, q["q"], top_n)
        names = [h["filename"] for h in data["results"]]
        rank = rank_of(names, q["expect_doc"])
        rows.append({
            "id": q["id"], "q": q["q"], "expect": q["expect_doc"],
            "rank": rank, "top1": names[0] if names else None,
            "top_score": data["results"][0]["score"] if data["results"] else None,
            "hits": names,
        })

    # ---- 打印 ----
    print()
    print("   可答问题：")
    for r in rows:
        ok = r["rank"] is not None
        pos = f"第{r['rank']}位" if ok else "未命中"
        mark = "✅" if r["rank"] == 1 else ("🔸" if ok else "❌")
        print(f"   {mark} [{pos:>7}] {r['q']}")
        print(f"       期望 {r['expect']}")
        print(f"       实际 top1 {r['top1']}")
        if not ok:
            print(f"       检索到的: {r['hits']}")

    neg_rows = []
    if negatives:
        print()
        print("   负样本（知识库里没有这个问题）：")
        for q in negatives:
            data = await search(client, headers, q["q"], top_n)
            top = data["results"][0] if data["results"] else None
            neg_rows.append({
                "id": q["id"], "q": q["q"],
                "top_score": top["score"] if top else None,
                "top1": top["filename"] if top else None,
            })
            score = f"{top['score']:.6f}" if top else "无结果"
            print(f"   · {q['q']}")
            print(f"       最高分 {score}   top1 {top['filename'] if top else '-'}")

    # ---- 指标 ----
    n = len(rows)
    hit_at_n = sum(1 for r in rows if r["rank"] is not None)
    top1 = sum(1 for r in rows if r["rank"] == 1)
    mrr = sum(1.0 / r["rank"] for r in rows if r["rank"]) / n if n else 0

    summary = {
        "n_answerable": n,
        "hit_at_n": hit_at_n,
        "hit_rate": hit_at_n / n if n else 0,
        "top1": top1,
        "top1_rate": top1 / n if n else 0,
        "mrr": mrr,
        "top_n": top_n,
    }
    return {"summary": summary, "rows": rows, "negatives": neg_rows}


async def run_multiturn(client, headers, cases, top_n) -> list[dict]:
    """多轮指代：对照「完整问题」与「指代式追问」的检索表现。

    这一组不在命中率里 —— 它测的是**已知问题有多严重**：
    追问本身不含可检索信息（「那病假呢」），检索用的是原始问题，
    所以分数应该很低。先问一遍完整问题建立对照。
    """
    print()
    print("=" * 78)
    print("4) 多轮指代（已知问题，单独看）")
    print("=" * 78)
    out = []
    for c in cases:
        # 对照组：完整的问题
        full = await search(client, headers, c["context_question"], top_n)
        full_names = [h["filename"] for h in full["results"]]
        full_rank = rank_of(full_names, c["expect_doc"])
        full_score = full["results"][0]["score"] if full["results"] else None

        # 实验组：指代式追问
        fu = await search(client, headers, c["followup"], top_n)
        fu_names = [h["filename"] for h in fu["results"]]
        fu_rank = rank_of(fu_names, c["expect_doc"])
        fu_score = fu["results"][0]["score"] if fu["results"] else None

        print()
        print(f"   【{c['id']}】期望来源：{c['expect_doc']}")
        print(f"     完整问题 {c['context_question']!r}")
        print(f"        命中={'第%d位' % full_rank if full_rank else '未命中'}  "
              f"最高分={full_score:.6f}" if full_score is not None else "        无结果")
        print(f"     指代追问 {c['followup']!r}")
        print(f"        命中={'第%d位' % fu_rank if fu_rank else '未命中'}  "
              f"最高分={fu_score:.6f}" if fu_score is not None else "        无结果")
        if full_score and fu_score:
            ratio = fu_score / full_score if full_score else 0
            print(f"        追问分数只有完整问题的 {ratio:.1%}")

        out.append({
            "id": c["id"], "expect": c["expect_doc"],
            "full_question": c["context_question"], "full_rank": full_rank,
            "full_score": full_score,
            "followup": c["followup"], "followup_rank": fu_rank,
            "followup_score": fu_score,
        })
    return out


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--top-n", type=int, default=5, help="检索保留条数")
    parser.add_argument("--skip-upload", action="store_true", help="跳过上传，只用已有语料")
    args = parser.parse_args()

    cfg = json.loads(QUESTIONS_FILE.read_text(encoding="utf-8"))

    async with httpx.AsyncClient(base_url=BASE, timeout=180) as client:
        # 登录（不存在就先注册）
        await client.post("/api/v1/auth/register",
                          json={"username": EVAL_USER, "password": EVAL_PASS})
        resp = await client.post("/api/v1/auth/login",
                                 json={"username": EVAL_USER, "password": EVAL_PASS})
        if resp.status_code != 200:
            print("!! 登录失败:", resp.status_code, resp.text[:200])
            print("   后端在跑吗？", BASE)
            return 1
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        print(f"已登录 {EVAL_USER} @ {BASE}")

        if not args.skip_upload:
            await ensure_corpus(client, headers, cfg["corpus"])
        docs = await wait_ready(client, headers)
        if not docs:
            print("!! 知识库为空，无法评测")
            return 1

        result = await run_questions(client, headers, cfg["questions"], args.top_n)
        multiturn = await run_multiturn(
            client, headers, cfg["_多轮指代测试"]["cases"], args.top_n
        )

    s = result["summary"]
    print()
    print("=" * 78)
    print("基线指标")
    print("=" * 78)
    print(f"   可答问题      {s['n_answerable']} 个")
    print(f"   Hit@{s['top_n']}        {s['hit_at_n']}/{s['n_answerable']}"
          f"  ({s['hit_rate']:.1%})   ← 正确文档出现在前 {s['top_n']} 条里")
    print(f"   Top-1 准确率  {s['top1']}/{s['n_answerable']}"
          f"  ({s['top1_rate']:.1%})   ← 正确文档排第一")
    print(f"   MRR           {s['mrr']:.4f}            ← 名次倒数的均值，越接近 1 越好")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_file = RESULTS_DIR / f"eval-{stamp}.json"
    out_file.write_text(
        json.dumps({"summary": s, "rows": result["rows"],
                    "negatives": result["negatives"], "multiturn": multiturn},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print()
    print(f"   明细已写入 {out_file.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
