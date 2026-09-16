"""连通性验证脚本：确认两个模型服务都能正常调用。

运行方式（在 backend/ 目录下）：
    python ../scripts/check_models.py

它会依次验证：
    1. DeepSeek 对话模型     -> 能返回文本
    2. 硅基流动 Embedding    -> 能把文本变成 1024 维向量
    3. 硅基流动 Rerank       -> 能对候选文档重排序

为什么单独写这个脚本，而不是直接写进应用里：
外部 API 是最容易出问题的地方（密钥错、余额不足、模型名改版、网络不通）。
先用一个独立的、零依赖的脚本验证连通性，可以把「环境问题」和
「业务代码问题」彻底分开 —— 否则你会花几小时 debug 业务逻辑，
最后发现只是密钥填错了。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# 让脚本能 import app.*
BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from openai import AsyncOpenAI  # noqa: E402
import httpx  # noqa: E402

from app.core.config import settings  # noqa: E402


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def fail(msg: str) -> None:
    print(f"  [FAIL] {msg}")


def info(msg: str) -> None:
    print(f"         {msg}")


# ---------------------------------------------------------------------------
# 1. DeepSeek 对话模型
# ---------------------------------------------------------------------------
async def check_llm() -> bool:
    print("\n[1/3] DeepSeek 对话模型")
    info(f"base_url = {settings.LLM_BASE_URL}")
    info(f"model    = {settings.LLM_MODEL}")

    if not settings.LLM_API_KEY:
        fail("LLM_API_KEY 未配置")
        return False

    # DeepSeek 兼容 OpenAI 协议，所以直接复用 openai SDK，只改 base_url。
    # 这就是「用 OpenAI 兼容层做供应商抽象」的好处：换供应商不改调用代码。
    client = AsyncOpenAI(
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        timeout=settings.LLM_TIMEOUT,
    )

    try:
        resp = await client.chat.completions.create(
            model=settings.LLM_MODEL,
            messages=[
                {"role": "system", "content": "你是企业知识助手，回答务必简洁。"},
                {"role": "user", "content": "用一句话说明什么是 RAG。"},
            ],
            temperature=settings.LLM_TEMPERATURE,
            max_tokens=200,
        )
    except Exception as exc:  # noqa: BLE001
        fail(f"调用失败：{exc.__class__.__name__}: {exc}")
        return False
    finally:
        await client.close()

    content = resp.choices[0].message.content or ""
    ok(f"收到回复（{len(content)} 字符）")
    info(f"内容：{content.strip()}")
    if resp.usage:
        info(
            f"用量：prompt={resp.usage.prompt_tokens} "
            f"completion={resp.usage.completion_tokens} "
            f"total={resp.usage.total_tokens} tokens"
        )
    return True


# ---------------------------------------------------------------------------
# 2. 硅基流动 Embedding
# ---------------------------------------------------------------------------
async def check_embedding() -> bool:
    print("\n[2/3] 硅基流动 Embedding 模型")
    info(f"base_url = {settings.EMBEDDING_BASE_URL}")
    info(f"model    = {settings.EMBEDDING_MODEL}")

    if not settings.EMBEDDING_API_KEY:
        fail("EMBEDDING_API_KEY 未配置")
        return False

    client = AsyncOpenAI(
        api_key=settings.EMBEDDING_API_KEY,
        base_url=settings.EMBEDDING_BASE_URL,
        timeout=60,
    )

    texts = [
        "员工请假需要提前一天提交申请。",
        "年假申请流程是什么？",  # 与上一句语义相关
        "公司食堂今天供应红烧肉。",  # 与上两句无关
    ]

    try:
        resp = await client.embeddings.create(model=settings.EMBEDDING_MODEL, input=texts)
    except Exception as exc:  # noqa: BLE001
        fail(f"调用失败：{exc.__class__.__name__}: {exc}")
        return False
    finally:
        await client.close()

    vectors = [item.embedding for item in resp.data]
    dim = len(vectors[0])

    ok(f"成功向量化 {len(vectors)} 条文本")
    info(f"向量维度 = {dim}（配置中声明为 {settings.EMBEDDING_DIMENSION}）")

    if dim != settings.EMBEDDING_DIMENSION:
        fail(
            f"维度不匹配！.env 里 EMBEDDING_DIMENSION={settings.EMBEDDING_DIMENSION}，"
            f"实际模型输出 {dim}。Sprint 2 建向量库时会因此失败，请改正。"
        )
        return False
    ok("维度与配置一致")

    # 顺手验证语义相似度是否符合直觉 —— 这是向量检索能工作的前提
    def cosine(a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        na = sum(x * x for x in a) ** 0.5
        nb = sum(y * y for y in b) ** 0.5
        return dot / (na * nb)

    sim_related = cosine(vectors[0], vectors[1])
    sim_unrelated = cosine(vectors[0], vectors[2])
    info(f"相似度「请假规则」vs「年假流程」= {sim_related:.4f}  (应较高)")
    info(f"相似度「请假规则」vs「食堂菜品」= {sim_unrelated:.4f}  (应较低)")

    if sim_related > sim_unrelated:
        ok("语义相似度符合预期，向量检索可用")
    else:
        fail("语义相似度异常，向量模型可能不适合中文，需检查模型选择")
        return False
    return True


# ---------------------------------------------------------------------------
# 3. 硅基流动 Rerank
# ---------------------------------------------------------------------------
async def check_rerank() -> bool:
    print("\n[3/3] 硅基流动 Rerank 模型")
    info(f"model = {settings.RERANK_MODEL}")

    key = settings.RERANK_API_KEY or settings.EMBEDDING_API_KEY
    if not key:
        fail("RERANK_API_KEY 未配置")
        return False

    # Rerank 不是 OpenAI 标准接口，硅基流动用自己的 /rerank 端点，
    # 所以这里直接用 httpx 发请求，而不是 openai SDK。
    # 这也是为什么 RAG 层要做 Provider 抽象 —— 各家的非标准接口都得单独适配。
    url = f"{settings.RERANK_BASE_URL.rstrip('/')}/rerank"
    payload = {
        "model": settings.RERANK_MODEL,
        "query": "请假流程是什么？",
        "documents": [
            "员工请假需提前一天在系统提交申请，由直属主管审批。",  # 最相关
            "报销需要提供发票原件和审批单。",  # 不相关
            "年假天数根据工龄计算，满一年享5天。",  # 部分相关
        ],
        "top_n": 3,
        "return_documents": True,
    }

    try:
        async with httpx.AsyncClient(timeout=60) as http:
            resp = await http.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {key}"},
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:  # noqa: BLE001
        fail(f"调用失败：{exc.__class__.__name__}: {exc}")
        return False

    results = data.get("results", [])
    if not results:
        fail(f"返回结果为空，原始响应：{data}")
        return False

    ok(f"返回 {len(results)} 条排序结果")
    for i, item in enumerate(results, 1):
        score = item.get("relevance_score", 0)
        doc = (item.get("document") or {}).get("text", "")
        info(f"  #{i} 分数={score:.4f}  {doc[:34]}...")

    # 相关性判断：排第一的应该是「请假流程」那条
    top_doc = (results[0].get("document") or {}).get("text", "")
    if "请假" in top_doc:
        ok("重排序结果正确，最相关的文档排在首位")
        return True

    fail("重排序结果不符合预期，最相关的文档没有排首位")
    return False


async def main() -> int:
    print("=" * 68)
    print("  Enterprise Copilot - 模型服务连通性检查")
    print("=" * 68)

    results = {
        "DeepSeek 对话": await check_llm(),
        "硅基流动 Embedding": await check_embedding(),
        "硅基流动 Rerank": await check_rerank(),
    }

    print("\n" + "=" * 68)
    print("  检查结果汇总")
    print("=" * 68)
    for name, passed in results.items():
        print(f"  {'[OK]  ' if passed else '[FAIL]'} {name}")

    all_passed = all(results.values())
    print()
    if all_passed:
        print("  全部通过，Sprint 0 的环境准备已完成。")
    else:
        print("  存在失败项，请根据上面的错误信息修复 backend/.env 后重试。")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
