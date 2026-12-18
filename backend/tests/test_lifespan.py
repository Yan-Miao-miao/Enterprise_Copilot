"""应用 lifespan 的测试。

============= 为什么单独一个文件 =============

`main.py` 里记着一次事故：

    「这三个单例之前定义了 close_* 却从没被调用过 —— 后果是 Qdrant 本地模式的
      存储目录锁不被释放（下次启动可能撞 "Storage folder ... already accessed
      by another instance"），以及 httpx 连接池泄漏。」

**那次事故的根本原因是：没有任何测试跑过 lifespan 的关闭段。**
所有测试用的是 httpx 的 ASGITransport，它**不执行 lifespan** ——
于是"关闭钩子被删掉/改名/漏加"这类改动可以完全无声地通过全部测试。

这个文件补上那个缺口。它不测具体某个 close 的实现，
只测**"每个 close_* 是否真的被调用"** —— 那才是当年出问题的地方。
"""

from __future__ import annotations

import pytest

import app.main as main_module

# 关闭段应当调用的全部钩子（新增资源时**必须**往这里加，
# 否则新资源的 close 漏调用就不会有人发现 —— 正是当年的事故）
CLOSE_HOOKS = [
    "close_llm",
    "close_chat_model",
    "close_reranker",
    "close_embedder",
    "close_vector_store",
    "close_redis",
    "close_db",
]


@pytest.fixture
def lifespan_deps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """替换掉会碰真实资源的启动/关闭动作，返回"被调用记录"。

    - 记下每个 close 钩子的调用（这是本文件要验证的东西）
    - `init_db` / `validate_for_startup` 换成空操作：
      真实 lifespan 会 `init_db()`，那会往**开发者的 data/app.db** 上跑
      `create_all`。测试不该碰真实数据 —— 与 conftest 里隔离向量库同一个理由。
    """
    called: list[str] = []

    def recorder(label: str):
        async def _hook(*args, **kwargs):
            called.append(label)

        return _hook

    for name in CLOSE_HOOKS:
        monkeypatch.setattr(main_module, name, recorder(name))

    async def _noop() -> None:
        return None

    monkeypatch.setattr(main_module, "init_db", _noop)
    # ⚠️ 打在**类**上而不是实例上：pydantic v2 的模型禁止给实例设非字段属性
    #    （`ValueError: "Settings" object has no field ...`）。
    monkeypatch.setattr(
        type(main_module.settings), "validate_for_startup", lambda self: None
    )

    return called


async def test_shutdown_calls_every_close_hook(lifespan_deps: list[str]) -> None:
    """⚠️ 每一个 close_* 都必须被调用。

    这条测试的存在理由就是当年那次事故：定义了却从不调用，
    只在"重启服务时撞锁"或"连接数慢慢涨"时才暴露。

    ⚠️ `main.py` 里的 lifespan 是 `@asynccontextmanager` 装饰过的，
       所以这里用 `async with`：进入 = 启动，退出 = 关闭。
       （直接用 `__anext__()` 会报 `_AsyncGeneratorContextManager
       has no attribute '__anext__'` —— 实测踩到。）
    """
    async with main_module.lifespan(main_module.app):
        # 进入上下文 = 启动完成
        assert lifespan_deps == [], f"启动阶段不该关闭任何东西，实际: {lifespan_deps}"

    missing = [name for name in CLOSE_HOOKS if name not in lifespan_deps]
    assert not missing, f"这些 close 钩子没被调用（资源会泄漏）: {missing}"


async def test_database_is_closed_last(lifespan_deps: list[str]) -> None:
    """数据库必须**最后**关。

    注释里写明的顺序约定：先释放业务资源（它们可能还在用数据库连接），
    最后关数据库。反过来的话，业务资源会在数据库已经关掉之后
    才去做清理动作。
    """
    async with main_module.lifespan(main_module.app):
        pass

    assert lifespan_deps, "关闭段什么都没调用"
    assert lifespan_deps[-1] == "close_db", f"实际关闭顺序: {lifespan_deps}"


async def test_redis_is_closed_before_database(lifespan_deps: list[str]) -> None:
    """Redis 应当在数据库之前关闭。

    这条是 Step 5.2 新增的：Redis 的关闭不依赖数据库，
    但把它放在 `close_db()` 之后意味着"数据库已经关了还在收尾"，
    与上面那条顺序约定自相矛盾。
    """
    async with main_module.lifespan(main_module.app):
        pass

    assert lifespan_deps.index("close_redis") < lifespan_deps.index("close_db")
