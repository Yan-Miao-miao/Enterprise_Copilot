"""稀疏向量编码 —— Hybrid Search 的「关键词」那一半。

================= 为什么需要它 =================

向量检索强在**语义**（搜「怎么休假」能命中「请假流程」），但弱在**字面**：
搜一个专有名词、产品型号、内部编号（「AX-2000」「INC-20240315」），
向量模型可能把这些词当成噪声 —— 因为它们在训练语料里没见过。

企业知识库里恰恰充满了这类词。所以需要一路**按字面匹配**的检索来互补。

    BM25（本模块）  按词重合度打分，字面命中就高分
    稠密向量        按语义相似度打分
    RRF 融合        两路结果按**名次**融合（Qdrant 服务端做）

================= 中文的特殊难点：没有空格 =================

英文 BM25 直接按空格切词。中文 `"如何申请请假"` 切不出词来，必须先**分词**：

    jieba: "如何申请请假" -> ["如何", "申请", "请假"]

所以本模块依赖 jieba（纯 Python，约 19MB 主要是词典）。

⚠️ jieba 的默认词典覆盖大部分常用词，但**领域词会切错**。实测：

    年假     -> ['年', '假']        ← 核心业务词被切成单字
    重排序   -> ['重', '排序']
    AX-2000  -> ['AX', '-', '2000']  ← 产品型号被切碎

后果很实际：查「年假」切出 ['年','假']，而文档里的「2024 **年**」也有「年」
—— 单字 token 会带来误命中，区分度下降。

所以本模块做两件事补偿：
    1. `userdict.txt` —— 实测出来的领域词表（只收「切错了且重要」的词）
    2. 型号提取 —— 用正则把 `AX-2000` 这类"字母+数字"的型号整体捞出来

================= 和 Step 2.6 文本清洗的关系 =================

BM25 是**纯字面**匹配：文档里存的是 `⼀键`（康熙部首），用户搜的是 `一键`
（常用汉字），码位不同就**匹配不上**。Step 2.6 做的 CJK 兼容字符归一化
正是为这里铺的路 —— 当时不是为了让文本"看起来干净"。
"""

from __future__ import annotations

import re
import zlib
from collections import Counter
from pathlib import Path
from typing import Protocol

from qdrant_client import models as qm

from app.core.logging import get_logger

logger = get_logger(__name__)

# jieba 的初始化日志很吵（每次都会打印"Building prefix dict..."），
# 而且它加载词典要 1~2 秒。关掉日志，并靠模块级单例保证只初始化一次。
import jieba  # noqa: E402

jieba.setLogLevel(60)

# 领域词表：补上默认词典切错的词。见文件内的说明。
_USERDICT = Path(__file__).with_name("userdict.txt")
if _USERDICT.exists():
    # 用 count=1 之外的默认参数即可；重复调用是幂等的（jieba 内部有缓存）
    jieba.load_userdict(str(_USERDICT))
else:  # pragma: no cover - 打包漏文件时给一条明确线索
    logger.warning("用户词典不存在，领域词可能被切错", path=str(_USERDICT))

# ---------------------------------------------------------------------------
# 停用词
# ---------------------------------------------------------------------------
# 只收最没有区分度的一批。停用词表不是越长越好 ——
# 删太多会让"和"、"的"这类连接词之外的有用词也被误删，
# 反而降低召回。宁少勿滥。
STOPWORDS = frozenset({
    "的", "了", "是", "在", "和", "与", "或", "及", "而", "就", "都", "也",
    "有", "没有", "不", "很", "会", "能", "可以", "这个", "那个", "这些",
    "那些", "一个", "一些", "什么", "怎么", "为什么", "哪些", "如何",
    "我", "我们", "你", "你们", "他", "她", "它", "他们", "这", "那",
    "上", "下", "中", "里", "为", "被", "把", "对", "从", "到", "向",
    "并", "但", "但是", "如果", "因为", "所以", "以及", "还有", "吗",
    "呢", "吧", "啊", "呀", "哦", "嗯",
    # 空白与标点（分词后可能残留）
    " ", "\n", "\t", "，", "。", "、", "；", "：", "？", "！", "（", "）",
    "《", "》", "“", "”", "‘", "’", "—", "…", "-", "_", "/", "\\",
})

# 只由标点/空白组成的 token 也丢掉
_PUNCT_ONLY = re.compile(r"^[\s\W_]+$", re.UNICODE)

# 型号 / 编号的形态：以字母开头、**含至少一个数字**，中间可以有 - _ .
#     命中：AX-2000、INC-20240315、bge-m3、claude-sonnet-4-5、GPT4、v1.2
#     不命中：纯中文、纯字母的词（FastAPI、Qdrant —— 那些交给 jieba）
#
# ⚠️ 中间那段必须是 `[-_.]?` 的**任意次**而不是只允许一段：
#    第一版写成 `[A-Za-z][A-Za-z0-9]*[-_.]?\d...`，结果 `bge-m3` 匹配不上
#    （数字前面隔着 `-` 和 `m` 两段），只捞到了尾巴上的 `m3`。
#
# 为什么需要它：jieba 会把 AX-2000 切成 ['AX','-','2000'] ——
# 于是「AX」会和「AX-3000」互相误命中。把整个型号作为一个词捞出来，
# 才能做到"精确匹配型号"这个 Hybrid Search 最主要的用途。
_MODEL_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9._-]*\d[A-Za-z0-9._-]*")


class SparseEncoder(Protocol):
    """稀疏向量编码接口。

    和 EmbeddingProvider / Reranker 一样抽成 Protocol：
    将来换成自建词表、或者换成 Qdrant 内置的 fastembed BM25，
    调用方（pipeline / retriever）一行都不用改。
    """

    def encode(self, text: str) -> qm.SparseVector:
        """把文本编码成稀疏向量（词 id -> 词频）。"""
        ...

    def encode_many(self, texts: list[str]) -> list[qm.SparseVector]:
        """批量编码。"""
        ...


class JiebaBM25Encoder:
    """jieba 分词 + 词频，交给 Qdrant 的 IDF 修饰符算 BM25。

    ⚠️ 为什么用 zlib.crc32 而不是内置的 hash()：
        内置 `hash()` 对字符串**每个进程都会换一个随机种子**
        （PYTHONHASHSEED）。用它当词 id 的话：

            进程 A 处理文档时 "年假" -> 索引 12345
            进程 B 重启后查询时 "年假" -> 索引 67890   ← 对不上！

        结果是**重启之后检索就悄悄失效了** —— 不报错，只是搜不到。
        crc32 是确定性的，跨进程、跨机器都一致。

    ⚠️ 为什么值是「词频」而不是别的：
        Qdrant 的 `Modifier.IDF` 会用集合统计信息再乘一个 IDF。
        两者合起来才接近 BM25 的 TF-IDF 语义。
        而且 RRF 融合只看**名次**，不看具体分数 —— 所以词频的具体
        缩放方式影响很小，没必要过度设计。
    """

    # crc32 的值域是 uint32（0 ~ 2^32-1），正好是 Qdrant 稀疏索引的类型。
    # 常见词表规模（几万个词）在这个空间里碰撞概率可以忽略。

    def _tokens(self, text: str) -> list[str]:
        if not text:
            return []

        out: list[str] = []

        # 先捞型号：把「AX-2000」整体作为一个词。
        # 注意是**追加**而不是替换 —— jieba 切出来的 ['AX','2000'] 也保留，
        # 这样用户只搜「AX」时仍能命中（召回不被削弱），
        # 而完整型号能得到一个高权重的精确匹配项（精度提升）。
        for m in _MODEL_PATTERN.findall(text):
            out.append(m)

        for word in jieba.cut(text):
            word = word.strip()
            if not word or word in STOPWORDS:
                continue
            # 纯标点/空白丢掉；单个字符的中文保留（"年""假"这类可能有意义），
            # 单个字符的英文/数字也保留（型号里的字母）。
            if _PUNCT_ONLY.match(word):
                continue
            out.append(word)
        return out

    def encode(self, text: str) -> qm.SparseVector:
        tokens = self._tokens(text)
        if not tokens:
            # 空稀疏向量：Qdrant 接受 indices=[] / values=[]。
            # 这种片段在稀疏那一路拿不到分，但稠密那一路仍然能召回它 ——
            # 这正是混合检索的好处（一路失效另一路兜底）。
            return qm.SparseVector(indices=[], values=[])

        counts = Counter(tokens)
        # 同一个词可能因为哈希碰撞落到同一个索引上 —— 用 dict 合并，
        # 而不是让 indices 里出现重复项（Qdrant 要求索引唯一）。
        merged: dict[int, float] = {}
        for word, freq in counts.items():
            idx = zlib.crc32(word.encode("utf-8"))
            merged[idx] = merged.get(idx, 0.0) + float(freq)

        return qm.SparseVector(
            indices=list(merged.keys()),
            values=list(merged.values()),
        )

    def encode_many(self, texts: list[str]) -> list[qm.SparseVector]:
        return [self.encode(t) for t in texts]


_encoder: JiebaBM25Encoder | None = None


def get_sparse_encoder() -> JiebaBM25Encoder:
    """获取全局唯一的稀疏编码器。

    单例的理由：jieba 第一次调用要加载词典（1~2 秒），
    每次新建都付这个代价太浪费。
    """
    global _encoder
    if _encoder is None:
        _encoder = JiebaBM25Encoder()
    return _encoder
