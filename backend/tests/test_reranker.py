"""Reranker 的测试。

全部打桩，不打真实 rerank API。

重点覆盖：
    1. index 正确回查（接口**不返回原文**，只给 index —— 最容易踩的坑）
    2. 空 documents 必须提前返回（实测空列表调接口会 400）
    3. 非 200 / 网络错误 / 响应结构异常 -> RerankError
    4. index 越界防护（分数错位是最难发现的一类 bug）
    5. top_n 只在非 None 时才放进请求体
"""

from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.core.exceptions import RerankError
from app.rag.reranker import (
    RerankResult,
    SiliconFlowReranker,
    close_reranker,
    get_reranker,
)


# ---------------------------------------------------------------------------
# 打桩：替掉 httpx.AsyncClient
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (str(payload) if payload is not None else "")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeHTTPClient:
    """记录发出去的请求，返回预置响应。"""

    def __init__(self, response: FakeResponse | Exception) -> None:
        self.response = response
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    async def post(self, url: str, json: dict):
        self.calls.append((url, json))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    async def aclose(self) -> None:
        self.closed = True


def make_reranker(response) -> tuple[SiliconFlowReranker, FakeHTTPClient]:
    r = SiliconFlowReranker()
    fake = FakeHTTPClient(response)
    r._client = fake
    return r, fake


def ok(results: list[dict]) -> FakeResponse:
    return FakeResponse(200, {"id": "x", "results": results, "meta": {}})


DOCS = ["请假流程说明", "食堂菜单", "会议室预订", "年假天数是 5 天"]


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------
async def test_returns_index_and_score() -> None:
    r, _ = make_reranker(ok([
        {"index": 0, "document": None, "relevance_score": 0.983},
        {"index": 3, "document": None, "relevance_score": 0.027},
    ]))

    got = await r.rerank("请假要提前几天", DOCS, top_n=2)

    assert got == [RerankResult(index=0, score=0.983), RerankResult(index=3, score=0.027)]


async def test_document_field_is_null_so_index_is_the_only_link() -> None:
    """接口**不返回原文**，只能靠 index 回查。

    实测响应里 `document` 字段是 null。如果误以为它带原文，
    就会拿到 None 当正文 —— 而且不报错，只是内容全空。
    """
    r, _ = make_reranker(ok([{"index": 2, "document": None, "relevance_score": 0.5}]))

    got = await r.rerank("q", DOCS)

    assert got[0].index == 2
    assert DOCS[got[0].index] == "会议室预订"


async def test_preserves_upstream_order() -> None:
    """保持上游返回的顺序（接口已按分数降序），不重排。"""
    r, _ = make_reranker(ok([
        {"index": 3, "relevance_score": 0.9},
        {"index": 1, "relevance_score": 0.5},
        {"index": 0, "relevance_score": 0.1},
    ]))

    got = await r.rerank("q", DOCS)

    assert [x.index for x in got] == [3, 1, 0]


async def test_empty_results_is_ok() -> None:
    r, _ = make_reranker(ok([]))

    assert await r.rerank("q", DOCS) == []


# ---------------------------------------------------------------------------
# 空 documents
# ---------------------------------------------------------------------------
async def test_empty_documents_does_not_call_api() -> None:
    """空候选必须在本地返回，不能调接口。

    回归防护：实测空 documents 会返回
        HTTP 400 {"code":20015,"message":"List should have at least 1 item..."}
    这个场景很真实：知识库为空，或检索没召回任何东西。
    """
    r, fake = make_reranker(ok([]))

    got = await r.rerank("q", [])

    assert got == []
    assert fake.calls == [], "空候选不该发请求（会 400）"


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------
async def test_request_body_shape() -> None:
    r, fake = make_reranker(ok([]))

    await r.rerank("请假", DOCS, top_n=2)

    url, body = fake.calls[0]
    assert url == settings.RERANK_BASE_URL.rstrip("/") + "/rerank"
    assert body["model"] == settings.RERANK_MODEL
    assert body["query"] == "请假"
    assert body["documents"] == DOCS
    assert body["top_n"] == 2


async def test_top_n_omitted_when_none() -> None:
    """top_n 为 None 时**不要**放进请求体。

    传 null 和"不传"对上游含义不同（一个是显式 null，一个是默认值）。
    """
    r, fake = make_reranker(ok([]))

    await r.rerank("q", DOCS)

    assert "top_n" not in fake.calls[0][1]


async def test_url_keeps_v1_prefix() -> None:
    """URL 必须保留 /v1。

    回归防护：httpx 的 base_url=".../v1" 配相对路径 "/rerank" 会按
    RFC 3986 把路径整段替换，变成 ".../rerank"（丢掉 /v1）→ 404。
    所以这里显式拼完整 URL。
    """
    r, fake = make_reranker(ok([]))

    await r.rerank("q", DOCS)

    assert "/v1/rerank" in fake.calls[0][0]


# ---------------------------------------------------------------------------
# 错误处理
# ---------------------------------------------------------------------------
async def test_non_200_raises_rerank_error() -> None:
    r, _ = make_reranker(FakeResponse(402, {"code": 30001, "message": "balance"}))

    with pytest.raises(RerankError, match="402"):
        await r.rerank("q", DOCS)


async def test_network_error_is_wrapped() -> None:
    r, _ = make_reranker(httpx.ConnectTimeout("timed out"))

    with pytest.raises(RerankError) as exc:
        await r.rerank("q", DOCS)

    assert isinstance(exc.value.__cause__, httpx.HTTPError), "原始异常被丢掉了"


async def test_bad_json_raises_rerank_error() -> None:
    r, _ = make_reranker(FakeResponse(200, ValueError("not json")))

    with pytest.raises(RerankError, match="JSON"):
        await r.rerank("q", DOCS)


async def test_rerank_error_has_its_own_code() -> None:
    """重排要有独立 code —— 和向量化区分开，两者排查方向不同。"""
    r, _ = make_reranker(FakeResponse(500, {}))

    with pytest.raises(RerankError) as exc:
        await r.rerank("q", DOCS)

    assert exc.value.code == "RERANK_ERROR"


# ---------------------------------------------------------------------------
# index 越界防护
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_index", [len(DOCS), 99, -1])
async def test_out_of_range_index_is_skipped(bad_index: int) -> None:
    """越界 index 必须跳过。

    否则上层会拿它去索引候选列表 —— 轻则 IndexError 崩掉，
    重则把**分数安到另一个候选头上**。"分数错位"是最难发现的一类 bug：
    结果看起来完全正常，只是排序莫名其妙。
    """
    r, _ = make_reranker(ok([
        {"index": 0, "relevance_score": 0.9},
        {"index": bad_index, "relevance_score": 0.8},
    ]))

    got = await r.rerank("q", DOCS)

    assert [x.index for x in got] == [0]


@pytest.mark.parametrize("bad_index", [None, "0", 1.5, True])
async def test_non_int_index_is_skipped(bad_index) -> None:
    """非整数 index 也跳过。

    注意 True 是 int 的子类，`isinstance(True, int)` 为真 —— 但语义上
    它不该被当成下标 1。这里用 `isinstance(index, int)` 会放过 True，
    所以额外排除 bool。
    """
    r, _ = make_reranker(ok([{"index": bad_index, "relevance_score": 0.9}]))

    got = await r.rerank("q", DOCS)

    assert got == []


async def test_missing_score_defaults_to_zero() -> None:
    r, _ = make_reranker(ok([{"index": 0}]))

    assert (await r.rerank("q", DOCS))[0].score == 0.0


async def test_missing_results_key_is_ok() -> None:
    r, _ = make_reranker(FakeResponse(200, {"id": "x"}))

    assert await r.rerank("q", DOCS) == []


# ---------------------------------------------------------------------------
# 生命周期
# ---------------------------------------------------------------------------
async def test_close_closes_http_client() -> None:
    r, fake = make_reranker(ok([]))

    await r.close()

    assert fake.closed is True


async def test_get_reranker_is_singleton() -> None:
    """必须是单例：httpx 客户端内部维护连接池，
    每次新建会反复握手，且旧 client 不关会泄漏连接。
    """
    first = get_reranker()
    second = get_reranker()

    assert first is second
    await close_reranker()


async def test_close_reranker_resets_singleton() -> None:
    first = get_reranker()

    await close_reranker()
    second = get_reranker()

    assert first is not second
    await close_reranker()


def test_implementation_satisfies_protocol() -> None:
    from app.rag.reranker import Reranker

    protocol = {n for n in dir(Reranker) if not n.startswith("_")}
    impl = {n for n in dir(SiliconFlowReranker) if not n.startswith("_")}

    assert protocol - impl == set()


# ---------------------------------------------------------------------------
# 注册状态
# ---------------------------------------------------------------------------
def test_rerank_error_is_registered_as_502() -> None:
    from fastapi import status

    from app.core.error_handlers import EXCEPTION_STATUS_MAP

    assert EXCEPTION_STATUS_MAP[RerankError] == status.HTTP_502_BAD_GATEWAY
