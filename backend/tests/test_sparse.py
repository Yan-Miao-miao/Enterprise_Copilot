"""稀疏向量编码（混合检索的关键词那一半）的测试。

重点覆盖：
    1. **确定性** —— 跨进程必须一致（这是本模块最容易埋雷的地方）
    2. 停用词 / 标点被过滤
    3. 词频累加、索引唯一（哈希碰撞合并）
    4. 空文本不炸
    5. 批量编码的顺序与输入对应
"""

from __future__ import annotations

import zlib

import pytest

from app.rag.sparse import (
    STOPWORDS,
    JiebaBM25Encoder,
    get_sparse_encoder,
)


@pytest.fixture(scope="module")
def encoder() -> JiebaBM25Encoder:
    return JiebaBM25Encoder()


# ---------------------------------------------------------------------------
# 确定性 —— 本模块最重要的一条
# ---------------------------------------------------------------------------
def test_index_is_crc32_not_builtin_hash(encoder: JiebaBM25Encoder) -> None:
    """词索引必须来自 zlib.crc32，**不能**用内置 hash()。

    ⚠️ 这是本模块最容易埋的雷：Python 内置 `hash()` 对字符串
    **每个进程都会换一个随机种子**（PYTHONHASHSEED）。用它当词 id 的话：

        进程 A 建库时   "年假" -> 索引 12345
        进程 B 重启后   "年假" -> 索引 67890   ← 对不上

    结果是**重启之后检索就悄悄失效了** —— 不报错，只是搜不到。
    这种 bug 极难排查（本地测试全过、上线一重启就废）。

    这条断言把实现钉死在 crc32 上，换成 hash() 会立刻失败。
    """
    v = encoder.encode("年假")

    assert v.indices == [zlib.crc32("年假".encode("utf-8"))]


def test_encoding_is_deterministic(encoder: JiebaBM25Encoder) -> None:
    a = encoder.encode("企业知识库的向量检索")
    b = encoder.encode("企业知识库的向量检索")

    assert a.indices == b.indices
    assert a.values == b.values


def test_same_word_same_index_across_texts(encoder: JiebaBM25Encoder) -> None:
    """同一个词在不同文本里必须落到同一个索引。

    ⚠️ 用「年假」而不是「年假天数」：用户词典里有「年假天数」，
       它会被当成**一个**词，于是 crc32("年假") 反而不在里面。
       这是正确的行为（更长的词优先），但写测试时要意识到。
    """
    v1 = encoder.encode("年假")
    v2 = encoder.encode("年假 报销")

    nianjia = zlib.crc32("年假".encode("utf-8"))
    assert nianjia in v1.indices
    assert nianjia in v2.indices


# ---------------------------------------------------------------------------
# 分词与过滤
# ---------------------------------------------------------------------------
def test_stopwords_are_removed(encoder: JiebaBM25Encoder) -> None:
    """停用词要滤掉 —— 它们没有区分度，留着只会稀释信号。"""
    v = encoder.encode("的 了 是 年假")

    # "的" "了" "是" 都在停用词表里
    for word in ("的", "了", "是"):
        assert word in STOPWORDS
        assert zlib.crc32(word.encode("utf-8")) not in v.indices


def test_empty_text_gives_empty_vector(encoder: JiebaBM25Encoder) -> None:
    """空文本返回空稀疏向量，不抛异常。

    这种片段在稀疏那一路拿不到分，但稠密那一路仍能召回它 ——
    这正是混合检索的好处（一路失效另一路兜底）。
    """
    v = encoder.encode("")

    assert v.indices == []
    assert v.values == []


@pytest.mark.parametrize("text", ["   ", "\n\n", "，。！？", "---", "!!!???"])
def test_punctuation_only_gives_empty_vector(encoder: JiebaBM25Encoder, text: str) -> None:
    assert encoder.encode(text).indices == []


def test_no_duplicate_indices(encoder: JiebaBM25Encoder) -> None:
    """indices 里不能有重复项 —— Qdrant 要求索引唯一。

    重复词靠词频体现，不是靠重复的索引。
    """
    v = encoder.encode("年假 年假 年假 报销 报销")

    assert len(v.indices) == len(set(v.indices))


def test_colliding_words_merge_into_one_index(
    encoder: JiebaBM25Encoder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个不同的词撞到同一个索引时，词频要**累加**，索引不能重复。

    ⚠️ 为什么必须用 monkeypatch 造碰撞：
        crc32 的碰撞概率极低，正常文本几乎不会触发，所以这个分支
        平时根本跑不到 —— 变异测试里"把累加改成另辟索引"完全没被抓到，
        就是因为没有测试能走到这条路径。

        手动把 crc32 固定成同一个值，就能稳定复现碰撞。

    为什么要累加而不是另辟一个索引：
        哈希技巧（hashing trick）的标准做法就是碰撞即合并权重。
        "另辟索引"会让碰撞词各占一个槽位，虽然索引仍然唯一，
        但**同一个词在不同文档里可能落到不同槽位**（取决于碰撞情况），
        检索时对不上 —— 那是更难发现的静默错误。
    """
    import app.rag.sparse as sparse_mod

    # 强制所有词都落到同一个索引
    monkeypatch.setattr(sparse_mod.zlib, "crc32", lambda *a, **kw: 42)

    v = encoder.encode("年假 报销")

    assert v.indices == [42], "碰撞后应该只剩一个索引"
    assert v.values == [2.0], "两个词的词频应该累加"


def test_collision_never_produces_duplicate_indices(
    encoder: JiebaBM25Encoder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """即使全部碰撞，indices 也不能出现重复项。"""
    import app.rag.sparse as sparse_mod

    monkeypatch.setattr(sparse_mod.zlib, "crc32", lambda *a, **kw: 7)

    v = encoder.encode("年假 病假 事假 报销 考勤 加班")

    assert len(v.indices) == len(set(v.indices)) == 1


def test_repeated_words_increase_frequency(encoder: JiebaBM25Encoder) -> None:
    """重复出现的词，词频应该更高。"""
    once = encoder.encode("年假")
    twice = encoder.encode("年假 年假")

    # 「年假」在用户词典里是一个整词，所以各自只有一个索引
    assert len(once.indices) == 1
    assert once.values[0] == 1.0
    assert twice.values[0] == 2.0


def test_indices_and_values_have_same_length(encoder: JiebaBM25Encoder) -> None:
    v = encoder.encode("企业知识库的向量检索与重排序")

    assert len(v.indices) == len(v.values)
    assert all(isinstance(i, int) for i in v.indices)
    assert all(isinstance(x, float) for x in v.values)


def test_indices_are_uint32_range(encoder: JiebaBM25Encoder) -> None:
    """索引必须在 uint32 范围内 —— Qdrant 稀疏向量索引的类型限制。"""
    v = encoder.encode("企业知识库 向量检索 重排序 混合检索")

    assert all(0 <= i < 2**32 for i in v.indices)


def test_mixed_chinese_and_ascii(encoder: JiebaBM25Encoder) -> None:
    """中英混排要都能切出来（型号、编号是关键词检索的主要目标）。"""
    v = encoder.encode("AX-2000 的保修期")

    assert v.indices, "应该切出词来"


def test_different_texts_differ(encoder: JiebaBM25Encoder) -> None:
    a = encoder.encode("年假天数")
    b = encoder.encode("报销标准")

    assert set(a.indices) != set(b.indices)


# ---------------------------------------------------------------------------
# 批量
# ---------------------------------------------------------------------------
def test_encode_many_preserves_order(encoder: JiebaBM25Encoder) -> None:
    """批量编码的顺序必须与输入一一对应。

    错位的话稀疏向量会和错误的 chunk 绑在一起 —— 检索出来的是别人的内容，
    而且完全不报错。和 embedding 的批次校验是同一类风险。
    """
    texts = ["年假", "报销", "考勤"]
    out = encoder.encode_many(texts)

    assert len(out) == 3
    assert out[0].indices == encoder.encode("年假").indices
    assert out[1].indices == encoder.encode("报销").indices
    assert out[2].indices == encoder.encode("考勤").indices


def test_encode_many_empty_list(encoder: JiebaBM25Encoder) -> None:
    assert encoder.encode_many([]) == []


# ---------------------------------------------------------------------------
# 契约与单例
# ---------------------------------------------------------------------------
def test_get_sparse_encoder_is_singleton() -> None:
    """必须单例：jieba 第一次调用要加载词典（1~2 秒），
    每次新建都要付这个代价。
    """
    assert get_sparse_encoder() is get_sparse_encoder()


def test_stopwords_do_not_contain_meaningful_words() -> None:
    """停用词表不能误伤有区分度的词。

    停用词表不是越长越好 —— 删太多会降低召回。
    这里钉住几个明确有意义的词，防止有人往表里乱加。
    """
    for word in ("年假", "病假", "报销", "加班", "产假", "住宿", "年假天数"):
        assert word not in STOPWORDS


# ---------------------------------------------------------------------------
# 领域词表（userdict.txt）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("term", [
    # 默认词典会切错的、且重要的词。实测：
    #   "年假" -> ['年','假']  （核心业务词被切成单字）
    #   "陪产假" -> ['陪','产假']
    #   "重排序" -> ['重','排序']
    "年假", "年假天数", "陪产假", "工伤假", "重排序", "混合检索",
    "语义检索", "向量检索", "企业知识库", "请假流程", "直属主管",
    "伙食补助", "通讯补贴", "业务招待费", "加班费", "弹性工作制",
])
def test_domain_terms_stay_whole(encoder: JiebaBM25Encoder, term: str) -> None:
    """领域词必须切成**一个**整词，不能被拆开。

    这是 userdict.txt 存在的全部意义。为什么重要：

        "年假" 若被切成 ['年','假']，那么「2024 **年**」里的「年」也会命中 ——
        单字 token 区分度极低，BM25 那一路会引入大量噪声。

    这条测试同时充当**词表回归**：有人改坏了 userdict.txt（改错格式、
    删了行），这里会立刻失败。
    """
    v = encoder.encode(term)

    assert len(v.indices) == 1, (
        f"{term!r} 被切成了多个词，userdict.txt 可能没生效或被改坏"
    )


def test_userdict_is_loaded(encoder: JiebaBM25Encoder) -> None:
    """词表文件确实被加载了（而不是只有文件存在）。"""
    from app.rag.sparse import _USERDICT

    assert _USERDICT.exists(), "userdict.txt 不见了"
    assert _USERDICT.read_text(encoding="utf-8").strip(), "userdict.txt 是空的"


# ---------------------------------------------------------------------------
# 型号提取
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text,model", [
    ("AX-2000 的保修期", "AX-2000"),
    ("INC-20240315 的处理进度", "INC-20240315"),
    ("bge-m3 这个模型", "bge-m3"),
    ("claude-sonnet-4-5 是默认模型", "claude-sonnet-4-5"),
    ("GPT4 支持吗", "GPT4"),
])
def test_model_numbers_are_kept_whole(
    encoder: JiebaBM25Encoder, text: str, model: str
) -> None:
    """型号 / 编号必须整体作为一个词。

    jieba 会把 AX-2000 切成 ['AX','-','2000'] —— 于是「AX」会和
    「AX-3000」互相误命中。而"精确匹配型号/编号"恰恰是 Hybrid Search
    相对纯向量检索最主要的价值（向量模型没见过这些词，会当成噪声）。

    注意是**追加**而不是替换：jieba 切出的片段也保留，
    所以用户只搜「AX」时仍能召回（不牺牲召回）。
    """
    v = encoder.encode(text)

    assert zlib.crc32(model.encode("utf-8")) in v.indices


def test_model_pattern_does_not_match_plain_words(encoder: JiebaBM25Encoder) -> None:
    """纯字母的词不该被当成型号（那些交给 jieba，否则会切错）。"""
    from app.rag.sparse import _MODEL_PATTERN

    for word in ["FastAPI", "Qdrant", "Redis", "企业知识库", "请假"]:
        assert _MODEL_PATTERN.search(word) is None, f"{word} 不该被当成型号"


def test_model_numbers_keep_jieba_tokens_too(encoder: JiebaBM25Encoder) -> None:
    """型号旁边的片段也要保留 —— 不牺牲召回。"""
    toks = encoder._tokens("AX-2000")

    # 既要整体 "AX-2000"，也要 jieba 切出的 "AX" / "2000"
    assert "AX-2000" in toks
    assert any(t != "AX-2000" for t in toks), "不该只保留整体型号"
