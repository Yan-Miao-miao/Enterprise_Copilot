"""Embedding Provider 的测试。

全部用**假 client** 打桩，不调用真实 API。理由：
    1. CI 里没有 EMBEDDING_API_KEY，真实调用会让整个测试套件挂掉
    2. 「服务端只返回 31 条」「维度返回 768」这类场景，真实服务永远造不出来，
       但恰恰是最危险的一类 bug —— 必须能精确构造
    3. 不消耗额度、不依赖网络，测试才能跑得又快又稳

重点覆盖：
    1. 分批：按 batch_size 切片，请求次数正确
    2. 空列表 / None 早返回，且**不调 API**（实测真实 API 收到空列表会 400）
    3. 返回条数与请求不符 -> EmbeddingError（否则向量与文本错位且不报错）
    4. 维度不符 -> EmbeddingError
    5. index 乱序时按 index 重排
    6. 底层异常包装成 EmbeddingError；EmbeddingError 本身不被二次包装
"""

from __future__ import annotations

import pytest

import app.rag.embedder as embedder_module
from app.core.exceptions import EmbeddingError
from app.rag.embedder import (
    SiliconFlowEmbedder,
    close_embedder,
    get_embedder,
)

DIM = 4


# ---------------------------------------------------------------------------
# 假 client
# ---------------------------------------------------------------------------
class _Item:
    def __init__(self, index: int, embedding: list[float]) -> None:
        self.index = index
        self.embedding = embedding


class _Response:
    def __init__(self, data: list[_Item]) -> None:
        self.data = data


class _FakeEmbeddings:
    def __init__(self, client: "_FakeClient") -> None:
        self._client = client

    async def create(self, *, model: str, input: list[str]) -> _Response:
        self._client.calls.append({"model": model, "input": list(input)})
        return self._client.responder(list(input))


class _FakeClient:
    """模拟 AsyncOpenAI 的最小接口。

    只暴露 embedder 真正用到的东西：embeddings.create() 和 close()。
    """

    def __init__(self, responder) -> None:
        self.calls: list[dict] = []
        self.responder = responder
        self.closed = False
        self.embeddings = _FakeEmbeddings(self)

    async def close(self) -> None:
        self.closed = True


def _ok_responder(texts: list[str]) -> _Response:
    """默认行为：每条文本返回一个递增填充的向量。"""
    return _Response([_Item(i, [float(i)] * DIM) for i in range(len(texts))])


def _content_responder(texts: list[str]) -> _Response:
    """向量首元素 = 文本里的数字，用于验证「输出顺序与输入一致」。

    ⚠️ 为什么不能用 _ok_responder 验证顺序：
        它按**批内位置**生成值（第 0 条给 0.0、第 1 条给 1.0），
        所以每批都从 0.0 重新开始。跨批拼接后结果是
        [0,1, 0,1, 0] —— 看起来像"顺序错了"，其实是对的。
        必须让向量编码**文本内容**本身，才能验证整体顺序。
    """
    return _Response([
        _Item(i, [float(t[1:])] * DIM) for i, t in enumerate(texts)
    ])


@pytest.fixture
def make_embedder(monkeypatch: pytest.MonkeyPatch):
    """返回一个工厂：传入 responder，得到一个注入假 client 的 embedder。"""

    def _make(responder=_ok_responder, *, batch_size: int = 3, dimension: int = DIM):
        client = _FakeClient(responder)
        monkeypatch.setattr(embedder_module, "AsyncOpenAI", lambda **kw: client)
        e = SiliconFlowEmbedder()
        e.batch_size = batch_size
        e.dimension = dimension
        return e, client

    return _make


# ---------------------------------------------------------------------------
# 分批
# ---------------------------------------------------------------------------
async def test_batches_by_batch_size(make_embedder) -> None:
    """7 条文本、batch_size=3 -> 请求 3 次（3+3+1），返回 7 条。"""
    e, client = make_embedder(batch_size=3)

    result = await e.embed_documents([f"t{i}" for i in range(7)])

    assert len(result) == 7
    assert [len(c["input"]) for c in client.calls] == [3, 3, 1]


async def test_single_batch_when_under_size(make_embedder) -> None:
    e, client = make_embedder(batch_size=32)

    result = await e.embed_documents(["a", "b"])

    assert len(result) == 2
    assert len(client.calls) == 1


async def test_batch_order_matches_input(make_embedder) -> None:
    """各批拼接后的顺序必须与输入一致。

    分批最容易出的错是「把每批结果拼错位置」，那样整体顺序就乱了，
    而且长度看起来完全正常。
    """
    e, client = make_embedder(_content_responder, batch_size=2)

    result = await e.embed_documents([f"t{i}" for i in range(5)])

    assert [v[0] for v in result] == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert [len(c["input"]) for c in client.calls] == [2, 2, 1]


async def test_model_name_is_passed_through(make_embedder) -> None:
    e, client = make_embedder()

    await e.embed_documents(["a"])

    assert client.calls[0]["model"] == e.model


# ---------------------------------------------------------------------------
# 空输入
# ---------------------------------------------------------------------------
async def test_empty_list_returns_empty_without_calling_api(make_embedder) -> None:
    """空列表必须早返回，且**一次 API 都不调**。

    实测：真实 API 收到空列表会返回
        400 {'code': 20015, 'message': 'The parameter is invalid.'}
    所以这个早返回不是优化，是必需 —— 否则空文档会炸在 embedding 这一步。
    """
    e, client = make_embedder()

    assert await e.embed_documents([]) == []
    assert client.calls == [], "空列表不应发起 API 调用"


async def test_none_returns_empty(make_embedder) -> None:
    e, client = make_embedder()

    assert await e.embed_documents(None) == []
    assert client.calls == []


# ---------------------------------------------------------------------------
# 条数校验
# ---------------------------------------------------------------------------
async def test_response_count_mismatch_raises(make_embedder) -> None:
    """服务端返回条数少于请求条数时必须报错。

    这是最危险的一类故障：若静默接受，占位就会错开 ——
    向量库里 chunk N 的向量对应的是 chunk N+1 的文本，
    检索结果「看起来相关但不太对」，而且完全不报错。
    """

    def short_responder(texts: list[str]) -> _Response:
        return _Response([_Item(i, [0.0] * DIM) for i in range(len(texts) - 1)])

    e, _ = make_embedder(short_responder, batch_size=5)

    with pytest.raises(EmbeddingError, match="条数"):
        await e.embed_documents([f"t{i}" for i in range(5)])


async def test_response_count_mismatch_reports_batch_start(make_embedder) -> None:
    """错误信息要带批次起点，否则不知道是哪一批出的问题。"""
    calls = {"n": 0}

    def responder(texts: list[str]) -> _Response:
        calls["n"] += 1
        # 第二批少返回一条
        n = len(texts) if calls["n"] == 1 else len(texts) - 1
        return _Response([_Item(i, [0.0] * DIM) for i in range(n)])

    e, _ = make_embedder(responder, batch_size=3)

    with pytest.raises(EmbeddingError, match="起点"):
        await e.embed_documents([f"t{i}" for i in range(6)])


async def test_extra_items_also_raise(make_embedder) -> None:
    """多返回也要报错 —— 说明服务端行为异常，不能照单全收。"""

    def long_responder(texts: list[str]) -> _Response:
        return _Response([_Item(i, [0.0] * DIM) for i in range(len(texts) + 1)])

    e, _ = make_embedder(long_responder)

    with pytest.raises(EmbeddingError, match="条数"):
        await e.embed_documents(["a"])


# ---------------------------------------------------------------------------
# 维度校验
# ---------------------------------------------------------------------------
async def test_wrong_dimension_raises(make_embedder) -> None:
    """维度不符必须报错。

    维度错配不会立刻炸：若向量库 collection 也建错了，错误会被完全掩盖，
    只表现为「检索效果莫名变差」。所以必须在写入之前拦住。
    """

    def wrong_dim(texts: list[str]) -> _Response:
        return _Response([_Item(i, [0.0] * (DIM + 3)) for i in range(len(texts))])

    e, _ = make_embedder(wrong_dim)

    with pytest.raises(EmbeddingError, match="维度"):
        await e.embed_documents(["a"])


async def test_wrong_dimension_message_contains_both_values(make_embedder) -> None:
    def wrong_dim(texts: list[str]) -> _Response:
        return _Response([_Item(i, [0.0] * 7) for i in range(len(texts))])

    e, _ = make_embedder(wrong_dim, dimension=4)

    with pytest.raises(EmbeddingError) as exc_info:
        await e.embed_documents(["a"])

    message = str(exc_info.value)
    assert "4" in message and "7" in message, f"应同时给出期望与实际: {message}"


# ---------------------------------------------------------------------------
# index 乱序
# ---------------------------------------------------------------------------
async def test_out_of_order_index_is_reordered(make_embedder) -> None:
    """index 乱序时必须按 index 重排，而不是依赖列表顺序。

    实测本服务的 index 严格递增，但 OpenAI 兼容协议保留这个字段
    正是为了应对乱序返回的服务商。排序零成本，防的是整类错误。
    """

    def reversed_responder(texts: list[str]) -> _Response:
        items = [
            _Item(i, [float(t[1:])] * DIM) for i, t in enumerate(texts)
        ]
        return _Response(list(reversed(items)))   # index 倒序返回

    e, _ = make_embedder(reversed_responder)

    result = await e.embed_documents([f"t{i}" for i in range(3)])

    assert [v[0] for v in result] == [0.0, 1.0, 2.0], "没有按 index 重排，向量与文本错位"


async def test_shuffled_index_is_reordered(make_embedder) -> None:
    def shuffled_responder(texts: list[str]) -> _Response:
        items = [
            _Item(i, [float(t[1:])] * DIM) for i, t in enumerate(texts)
        ]
        return _Response([items[2], items[0], items[1]])

    e, _ = make_embedder(shuffled_responder, batch_size=32)

    result = await e.embed_documents(["t0", "t1", "t2"])

    assert [v[0] for v in result] == [0.0, 1.0, 2.0]


# ---------------------------------------------------------------------------
# 异常处理
# ---------------------------------------------------------------------------
async def test_network_error_is_wrapped(make_embedder) -> None:
    """底层异常要包成 EmbeddingError，方便 pipeline 统一处理。"""

    def boom(texts: list[str]):
        raise ConnectionError("connection reset")

    e, _ = make_embedder(boom)

    with pytest.raises(EmbeddingError) as exc_info:
        await e.embed_documents(["a"])

    assert isinstance(exc_info.value.__cause__, ConnectionError)


async def test_embedding_error_is_not_double_wrapped(make_embedder) -> None:
    """已经是 EmbeddingError 的要原样抛出。

    否则条数/维度这类明确的信息会被「embed_documents 失败」这种
    笼统消息覆盖掉，排查时看不到真正原因。
    """

    def short_responder(texts: list[str]) -> _Response:
        return _Response([])

    e, _ = make_embedder(short_responder)

    with pytest.raises(EmbeddingError, match="条数"):
        await e.embed_documents(["a"])


async def test_error_message_contains_total_count(make_embedder) -> None:
    """失败信息带上总数与 batch_size，便于判断影响范围。"""

    def boom(texts: list[str]):
        raise TimeoutError("timeout")

    e, _ = make_embedder(boom, batch_size=8)

    with pytest.raises(EmbeddingError) as exc_info:
        await e.embed_documents([f"t{i}" for i in range(20)])

    message = str(exc_info.value)
    assert "20" in message and "8" in message, f"{message}"


# ---------------------------------------------------------------------------
# embed_query
# ---------------------------------------------------------------------------
async def test_embed_query_returns_single_vector(make_embedder) -> None:
    """embed_query 必须返回 list[float]，不是协程也不是嵌套列表。

    回归防护：曾经漏写 await，导致返回 coroutine 对象，
    报 TypeError: 'coroutine' object is not subscriptable ——
    而且伴随 RuntimeWarning: coroutine ... was never awaited，
    说明 API 调用一次都没发出去。
    """
    e, client = make_embedder()

    vec = await e.embed_query("查询文本")

    assert isinstance(vec, list)
    assert len(vec) == DIM
    assert all(isinstance(x, float) for x in vec)
    assert len(client.calls) == 1


async def test_embed_query_passes_text_through(make_embedder) -> None:
    e, client = make_embedder()

    await e.embed_query("具体查询内容")

    assert client.calls[0]["input"] == ["具体查询内容"]


# ---------------------------------------------------------------------------
# 生命周期
# ---------------------------------------------------------------------------
async def test_close_closes_underlying_client(make_embedder) -> None:
    """close() 必须真正关闭底层 client（释放连接池）。

    回归防护：类曾经没有 close() 方法，而 close_embedder() 会调用它 ——
    结果是 AttributeError。
    """
    e, client = make_embedder()

    await e.close()

    assert client.closed is True


async def test_get_embedder_is_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_embedder 返回同一个实例（连接池不该反复新建）。"""
    monkeypatch.setattr(embedder_module, "AsyncOpenAI", lambda **kw: _FakeClient(_ok_responder))

    first = get_embedder()
    second = get_embedder()

    assert first is second
    await close_embedder()


async def test_close_embedder_resets_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedder_module, "AsyncOpenAI", lambda **kw: _FakeClient(_ok_responder))
    first = get_embedder()

    await close_embedder()
    second = get_embedder()

    assert first is not second
    await close_embedder()


async def test_close_embedder_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """重复关闭不应报错（应用关闭流程可能被触发多次）。"""
    monkeypatch.setattr(embedder_module, "AsyncOpenAI", lambda **kw: _FakeClient(_ok_responder))
    get_embedder()

    await close_embedder()
    await close_embedder()   # 不应抛异常


# ---------------------------------------------------------------------------
# 接口一致性
# ---------------------------------------------------------------------------
def test_protocol_and_implementation_agree() -> None:
    """Protocol 声明的方法，实现类必须都有，且名字一致。

    回归防护：曾经 Protocol 写 `embed_documnets`（拼错）、
    实现写 `embed_document`（少了 s）—— 两个都不对且互不匹配，
    Protocol 作为契约完全失效。
    """
    protocol_methods = {
        n for n in dir(embedder_module.EmbeddingProvider) if not n.startswith("_")
    }
    impl_methods = {
        n for n in dir(SiliconFlowEmbedder) if not n.startswith("_")
    }

    missing = protocol_methods - impl_methods
    assert missing == set(), f"实现类缺少 Protocol 声明的方法: {missing}"


def test_public_functions_are_module_level() -> None:
    """get_embedder / close_embedder 必须是模块级函数。

    回归防护：曾经因为缩进在类里，导致
        ImportError: cannot import name 'get_embedder' from 'app.rag.embedder'
    """
    assert callable(getattr(embedder_module, "get_embedder", None))
    assert callable(getattr(embedder_module, "close_embedder", None))
    # 不应同时出现在类上（说明被误写成类成员）
    assert "get_embedder" not in SiliconFlowEmbedder.__dict__
    assert "close_embedder" not in SiliconFlowEmbedder.__dict__
