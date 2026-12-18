"""文档解析器的测试。

重点覆盖：
    1. 三种格式的正常抽取（PDF / DOCX / 纯文本）
    2. DOCX 的**表格内容不能丢** —— 表格文字不在 paragraphs 里
    3. 抽不出文本必须抛错，绝不能返回空串（扫描件 PDF、空文件）
    4. 编码兜底：UTF-8 优先、GBK 兼容，且不能用 errors="replace" 掩盖乱码
    5. 损坏文件抛可理解的异常，而不是崩溃

为什么第 3 条最关键：
    实测无文本层的 PDF，extract_text() 返回 '' 且**不报错**。
    若直接返回空串，后面会一路静默走完：
        切分 -> 0 个 chunk -> embedding 跳过 -> status=READY
    用户看到「处理成功」，但 RAG 永远检索不到这个文档。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.exceptions import DocumentParseError, UnsupportedFileTypeError
from app.rag.parsers import (
    DocxParser,
    PdfParser,
    TextParser,
    clean_text,
    parse_document,
)

# ---------------------------------------------------------------------------
# 测试文件构造工具
# ---------------------------------------------------------------------------
def _build_pdf(page_texts: list[str], *, draw_only: bool = False) -> bytes:
    """手工构造最小合法 PDF。

    为什么不用 reportlab 之类：不想为测试引入额外依赖，
    而 PDF 的最小结构（Catalog / Pages / Page / Contents / Font + xref）
    是可以直接拼出来的。

    draw_only=True 时页面只画一个方块、不含文字 —— 用来模拟扫描件
    （图片 PDF，没有文本层）。
    """
    n = len(page_texts)
    font_obj = 3 + 2 * n
    page_objs = [3 + 2 * i for i in range(n)]
    content_objs = [4 + 2 * i for i in range(n)]

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(f"{o} 0 R".encode() for o in page_objs)
        + b"] /Count "
        + str(n).encode()
        + b" >>",
    ]

    for i, text in enumerate(page_texts):
        if draw_only:
            stream = b"q 100 0 0 100 72 700 cm Q"
            resources = b"<< >>"
        else:
            stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode("latin-1")
            resources = b"<< /Font << /F1 " + str(font_obj).encode() + b" 0 R >> >>"
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents "
            + str(content_objs[i]).encode()
            + b" 0 R /Resources "
            + resources
            + b" >>"
        )
        objects.append(
            b"<< /Length "
            + str(len(stream)).encode()
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        )

    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + obj + b"\nendobj\n"

    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _write_docx(
    tmp_path: Path,
    name: str = "doc.docx",
    *,
    paragraphs: list[str] | None = None,
    table: list[list[str]] | None = None,
) -> Path:
    import docx

    d = docx.Document()
    for text in paragraphs or []:
        d.add_paragraph(text)
    if table:
        t = d.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, cell in enumerate(row):
                t.cell(r, c).text = cell
    path = tmp_path / name
    d.save(str(path))
    return path


# ---------------------------------------------------------------------------
# 扩展名认领
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("parser_cls", "extension"),
    [
        (PdfParser, ".pdf"),
        (DocxParser, ".docx"),
        (TextParser, ".txt"),
        (TextParser, ".md"),
    ],
)
def test_parser_supports_its_extension(parser_cls: type, extension: str) -> None:
    assert parser_cls().supports(extension) is True


@pytest.mark.parametrize(
    ("parser_cls", "extension"),
    [
        (PdfParser, ".docx"),
        (DocxParser, ".docs"),   # 回归防护：曾经把 .docx 拼成 .docs
        (DocxParser, ".doc"),
        (TextParser, ".pdf"),
        (TextParser, ".exe"),
    ],
)
def test_parser_rejects_other_extensions(parser_cls: type, extension: str) -> None:
    assert parser_cls().supports(extension) is False


def test_docx_extension_is_exactly_docx() -> None:
    """`.docx` 必须被 DocxParser 认领。

    回归防护：曾经写成 `EXTENSIONS = (".docs",)`，导致**所有 DOCX
    上传都被 415 拒绝**，而解析逻辑本身是对的。
    """
    assert DocxParser().supports(".docx") is True
    assert ".docx" in DocxParser.EXTENSIONS


# ---------------------------------------------------------------------------
# 纯文本：编码
# ---------------------------------------------------------------------------
def test_utf8_text_is_read(tmp_path: Path) -> None:
    p = _write(tmp_path, "a.txt", "中文测试内容".encode("utf-8"))

    assert parse_document(p) == "中文测试内容"


def test_gbk_text_is_read(tmp_path: Path) -> None:
    """GBK 是中文环境最常见的非 UTF-8 编码，必须支持。"""
    p = _write(tmp_path, "a.txt", "中文测试内容".encode("gbk"))

    assert parse_document(p) == "中文测试内容"


def test_gbk_fallback_works_for_words_valid_as_both(tmp_path: Path) -> None:
    """GBK 文件也要能正确解出「UTF-8 字节恰好合法 GBK」的词。

    这是上一条的镜像：utf-8 严格解码会失败 -> 回退 gbk -> 正确解出。
    """
    content = "测试文档"
    p = _write(tmp_path, "a.txt", content.encode("gbk"))

    assert parse_document(p) == content


def test_utf8_is_tried_before_gbk(tmp_path: Path) -> None:
    """UTF-8 必须优先尝试，否则正常文件会变乱码。

    ⚠️ 选词很关键：只有**UTF-8 字节同时是合法 GBK** 的字符串才能验证顺序。
    实测 32 个常见中文词里有 25 个、1024 个两字组合里有 625 个都属于这类，
    例如：
        '测试文档'.encode('utf-8').decode('gbk') -> '娴嬭瘯鏂囨。'   # 不报错！
    这类输入下若先试 gbk，会**静默**得到乱码而完全看不出问题。

    反之，像 '中文测试内容' 这种 UTF-8 字节恰好非法 GBK 的字符串，
    gbk 严格解码会抛 UnicodeDecodeError 然后自然回退到 utf-8 ——
    用它写测试是测不出顺序的（曾经就是这么漏掉的）。
    """
    content = "测试文档"
    # 先确认这个测试词确实能区分顺序，否则测试本身失效
    assert content.encode("utf-8").decode("gbk") != content, (
        "选词不当：该字符串的 UTF-8 字节不是合法 GBK，测不出编码顺序"
    )

    p = _write(tmp_path, "a.txt", content.encode("utf-8"))
    result = parse_document(p)

    assert result == content
    assert "娴" not in result, "UTF-8 文件被当成 GBK 解码了"


def test_no_replacement_characters_in_output(tmp_path: Path) -> None:
    """输出中不能出现替换字符 '�'。

    回归防护：若用 errors="replace" 兜底，坏字节会变成 '�'，
    文件照样入库、照样被向量化，但内容是坏的 —— 而且完全看不出来。
    正确做法是报错让用户换个文件。
    """
    p = _write(tmp_path, "a.txt", "中文测试内容".encode("gbk"))

    result = parse_document(p)

    assert "\ufffd" not in result


def test_unrecognized_encoding_raises(tmp_path: Path) -> None:
    """既不是 UTF-8 也不是 GBK 的字节序列必须报错。"""
    # 0x81 0x40 在 GBK 里是合法字符，所以换用真正非法的序列
    p = _write(tmp_path, "a.txt", b"\xff\xfe\x00\x00\xff\xff\xff")

    with pytest.raises(DocumentParseError, match="编码"):
        parse_document(p)


def test_text_is_stripped(tmp_path: Path) -> None:
    p = _write(tmp_path, "a.txt", "  内容  \n\n".encode("utf-8"))

    assert parse_document(p) == "内容"


# ---------------------------------------------------------------------------
# 纯文本：空内容
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("content", [b"", b"   ", b"\n\n\n", b"  \r\n\t  \r\n"])
def test_blank_text_raises(tmp_path: Path, content: bytes) -> None:
    """空 / 纯空白文本必须报错，不能返回空串。

    回归防护：TextParser 曾经 strip 后直接 return，空白文件返回 ''。
    那会让文档一路走到 status=READY 却没有任何 chunk。
    """
    p = _write(tmp_path, "a.txt", content)

    with pytest.raises(DocumentParseError, match="为空"):
        parse_document(p)


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------
def test_markdown_is_parsed_as_plain_text(tmp_path: Path) -> None:
    """Markdown 不做语法解析，原样当文本返回。"""
    p = _write(tmp_path, "a.md", "# 标题\n\n正文内容".encode("utf-8"))

    result = parse_document(p)

    assert "# 标题" in result
    assert "正文内容" in result


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def test_pdf_text_is_extracted(tmp_path: Path) -> None:
    p = _write(tmp_path, "a.pdf", _build_pdf(["Hello PDF World"]))

    assert parse_document(p) == "Hello PDF World"


def test_multi_page_pdf_joins_all_pages(tmp_path: Path) -> None:
    """多页 PDF 必须逐页抽取并拼接，不能只取第一页。"""
    p = _write(tmp_path, "a.pdf", _build_pdf(["Page One", "Page Two", "Page Three"]))

    result = parse_document(p)

    assert "Page One" in result
    assert "Page Two" in result
    assert "Page Three" in result


def test_scanned_pdf_without_text_layer_raises(tmp_path: Path) -> None:
    """没有文本层的 PDF（扫描件）必须报错，且提示可能是扫描件。

    回归防护：实测 extract_text() 对它返回 '' 且不报错。若不拦，
    文档会静默走到 READY 但检索不到任何内容。
    """
    p = _write(tmp_path, "scan.pdf", _build_pdf([""], draw_only=True))

    with pytest.raises(DocumentParseError, match="扫描件"):
        parse_document(p)


def test_broken_pdf_raises(tmp_path: Path) -> None:
    """损坏文件必须抛 DocumentParseError，而不是让 pypdf 的异常冒泡。

    实测：pypdf 在**构造 PdfReader 时**就抛 PdfStreamError，
    不是在 extract_text 时 —— 所以构造也要包在 try 里。
    """
    p = _write(tmp_path, "broken.pdf", b"%PDF-1.4\nthis is not a real pdf")

    with pytest.raises(DocumentParseError):
        parse_document(p)


def test_truncated_pdf_raises(tmp_path: Path) -> None:
    p = _write(tmp_path, "trunc.pdf", _build_pdf(["Hello"])[:120])

    with pytest.raises(DocumentParseError):
        parse_document(p)


def test_empty_file_with_pdf_extension_raises(tmp_path: Path) -> None:
    p = _write(tmp_path, "empty.pdf", b"")

    with pytest.raises(DocumentParseError):
        parse_document(p)


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------
def test_docx_paragraphs_are_extracted(tmp_path: Path) -> None:
    p = _write_docx(tmp_path, paragraphs=["第一段中文内容", "Second paragraph"])

    result = parse_document(p)

    assert "第一段中文内容" in result
    assert "Second paragraph" in result


def test_docx_table_content_is_not_lost(tmp_path: Path) -> None:
    """表格内容必须被抽取 —— 这是最容易漏的地方。

    表格文字**不在** doc.paragraphs 里，只读段落会静默丢掉全部表格内容。
    而企业文档（制度、报表、花名册）大量内容是表格。
    """
    p = _write_docx(
        tmp_path,
        paragraphs=["文档标题"],
        table=[["姓名", "部门"], ["张三", "技术部"], ["李四", "市场部"]],
    )

    result = parse_document(p)

    assert "文档标题" in result
    for cell in ["姓名", "部门", "张三", "技术部", "李四", "市场部"]:
        assert cell in result, f"表格内容丢失: {cell}"


def test_docx_with_only_a_table_is_parsed(tmp_path: Path) -> None:
    """只有表格、没有段落的文档也要能抽出内容。

    若实现里只读 paragraphs，这种文档会返回空串。
    """
    p = _write_docx(tmp_path, table=[["唯一内容"]])

    assert "唯一内容" in parse_document(p)


def test_empty_docx_raises(tmp_path: Path) -> None:
    p = _write_docx(tmp_path)

    with pytest.raises(DocumentParseError):
        parse_document(p)


def test_broken_docx_raises(tmp_path: Path) -> None:
    """不是 zip 的 .docx 必须抛 DocumentParseError。"""
    p = _write(tmp_path, "broken.docx", b"this is definitely not a docx")

    with pytest.raises(DocumentParseError):
        parse_document(p)


def test_empty_file_with_docx_extension_raises(tmp_path: Path) -> None:
    p = _write(tmp_path, "empty.docx", b"")

    with pytest.raises(DocumentParseError):
        parse_document(p)


# ---------------------------------------------------------------------------
# parse_document 统一入口
# ---------------------------------------------------------------------------
def test_unknown_extension_raises_unsupported(tmp_path: Path) -> None:
    p = _write(tmp_path, "a.exe", b"MZ")

    with pytest.raises(UnsupportedFileTypeError):
        parse_document(p)


def test_extension_matching_is_case_insensitive(tmp_path: Path) -> None:
    """`.TXT` 大写也要能解析 —— 用户从 Windows 传来的文件常是大写。"""
    p = _write(tmp_path, "A.TXT", "内容".encode("utf-8"))

    assert parse_document(p) == "内容"


def test_no_extension_raises_unsupported(tmp_path: Path) -> None:
    p = _write(tmp_path, "noext", b"data")

    with pytest.raises(UnsupportedFileTypeError):
        parse_document(p)


def test_every_parser_raises_on_empty_content(tmp_path: Path) -> None:
    """三种格式的空文件必须行为一致：都抛 DocumentParseError。

    回归防护：TextParser 曾经是唯一一个不检查空内容的解析器 ——
    空白 txt 返回 ''，而空白 pdf / docx 抛错。行为不一致会让
    pipeline 的状态流转变得不可预测。
    """
    cases = {
        "empty.txt": b"",
        "empty.pdf": _build_pdf([""], draw_only=True),
        "empty.docx": b"",
    }
    for name, data in cases.items():
        p = _write(tmp_path, name, data)
        with pytest.raises(DocumentParseError, match="."):
            parse_document(p)

# ---------------------------------------------------------------------------
# 文本清洗（真实 PDF 实测后补的）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\u2f00\u952e", "\u4e00\u952e"),        # 康熙部首「⼀」-> 常用「一」
        ("\u2f45\u5f0f", "\u65b9\u5f0f"),        # 「⽅」-> 「方」
        ("\u2f8f", "\u884c"),                    # 「⾏」-> 「行」
        ("\u2f64\u6237", "\u7528\u6237"),        # 「⽤」-> 「用」
    ],
)
def test_kangxi_radicals_are_normalized(raw: str, expected: str) -> None:
    """康熙部首等 CJK 兼容字符要归一化成常用汉字。

    这些字符**视觉上与常用汉字完全相同**，但码位不同
    （康熙部首 U+2F00 区 vs 常用汉字 U+4E00 区）。
    不归一化的话，用户搜「一键」匹配不到文档里的「⼀键」。

    实测某份 10 页中文 PDF 里这类字符有 83 个。
    """
    assert clean_text(raw) == expected


@pytest.mark.parametrize("punct", ["，", "。", "：", "；", "（", "）", "？", "！", "、", "“", "”"])
def test_fullwidth_punctuation_is_preserved(punct: str) -> None:
    """中文全角标点**不能**被改动。

    回归防护：不能对全文做 NFKC —— 实测它会把
        '，。：；（）？！' 变成 ',。:;()?!'
    这是破坏性的，中文排版就该用全角标点。
    所以只对「视觉相同、码位不同」的 CJK 兼容区逐个字符归一化。
    """
    assert clean_text(f"内容{punct}结尾") == f"内容{punct}结尾"


@pytest.mark.parametrize("ch", ["\x00", "\x01", "\x07", "\x1f", "\x7f"])
def test_control_characters_are_removed(ch: str) -> None:
    """控制字符必须清掉。

    实测 pypdf 在部分 PDF 里拿 \\x01 当空格用：一份 10 页中文 PDF 有
    304 个、占正文 9.19%。它们会被一起向量化，污染向量。
    """
    assert clean_text(f"前{ch}后") == "前 后"


def test_control_chars_become_space_not_deleted() -> None:
    """控制字符要换成空格，不能直接删。

    直接删会让相邻词粘在一起（'Claude\\x01Code' -> 'ClaudeCode'），
    换成空格才能恢复词间分隔。
    """
    assert clean_text("Claude\x01Code") == "Claude Code"


def test_newlines_are_preserved() -> None:
    """换行必须保留 —— 它是段落边界，切分时要靠它分段。"""
    assert "\n" in clean_text("第一段\n第二段")


def test_tabs_and_newlines_are_not_control_stripped() -> None:
    assert clean_text("a\tb\nc") == "a\tb\nc"


def test_excessive_blank_lines_are_collapsed() -> None:
    assert clean_text("a\n\n\n\n\nb") == "a\n\nb"


def test_repeated_spaces_are_collapsed() -> None:
    assert clean_text("a     b") == "a b"


def test_clean_text_strips_edges() -> None:
    assert clean_text("   abc   ") == "abc"


def test_parse_document_applies_clean_text(tmp_path: Path) -> None:
    """三个解析器走统一入口时都要经过清洗（行为一致）。

    否则会出现「PDF 洗了、TXT 没洗」这种差异。
    """
    p = _write(tmp_path, "a.txt", "Claude\x01Code \u2f00\u952e".encode("utf-8"))

    assert parse_document(p) == "Claude Code \u4e00\u952e"


# ---------------------------------------------------------------------------
# 伪空格（&nbsp; / 全角空格）
# ---------------------------------------------------------------------------
def test_nbsp_is_normalized_to_plain_space() -> None:
    """U+00A0 必须被换成普通空格。

    ⚠️ 实测来源：某高校通知页 2934 个字符里有 56 个 U+00A0（1.9%），
       清洗后**一个都没少** —— 因为 `re.sub(r"[ \\t]{2,}", " ")` 匹配不到它
       （它既不是空格也不是 tab）。Word 文档里的非断行空格同理。

    影响要说准确：jieba 把 U+00A0 当分隔符（实测两种写法的稀疏编码完全一致），
    所以**关键词检索不会坏**。真正的代价是 embedding 文本里混入异常字符、
    引用原文展示时出现奇怪空白 —— 属于「不报错、只是脏」。
    """
    cleaned = clean_text("报名\xa0\xa0\xa0起止时间\xa0：\xa02026 年")

    assert "\xa0" not in cleaned
    assert cleaned == "报名 起止时间 ： 2026 年"


def test_full_width_space_is_normalized() -> None:
    """U+3000（全角空格）同样换成普通空格。"""
    cleaned = clean_text("第一条\u3000\u3000年假规定")

    assert "\u3000" not in cleaned
    assert cleaned == "第一条 年假规定"
