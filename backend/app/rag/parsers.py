from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Protocol

from app.core.exceptions import DocumentParseError, UnsupportedFileTypeError
from app.core.logging import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# 文本清洗
# ---------------------------------------------------------------------------
# 这些区间里的字符视觉上与常用汉字**完全相同**，但码位不同。
# 例如 康熙部首 '⼀'(U+2F00) 与 '一'(U+4E00) 长得一样。
# 不做归一化的话，用户搜「一键」匹配不到文档里的「⼀键」。
_CJK_COMPAT_RANGES = (
    (0x2E80, 0x2EFF),   # CJK 部首补充
    (0x2F00, 0x2FDF),   # 康熙部首
    (0xF900, 0xFAFF),   # CJK 兼容表意文字
)

# 要清掉的控制字符，保留 \n \r \t
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(text: str) -> str:
    """统一整理解析出来的文本。

    做三件事：
        1. 归一化 CJK 兼容字符（康熙部首等）
        2. 清掉控制字符
        3. 压掉多余空白

    ⚠️ 为什么只对特定区间做 NFKC，不对全文做：
        实测全文 NFKC 会把中文全角标点也转成半角 ——
            '，。：；（）？！' -> ',。:;()?!'
        这是破坏性的（中文排版就该用全角标点）。
        所以只对「视觉相同、码位不同」的那几个区间逐个字符归一化。

    ⚠️ 为什么要清控制字符：
        pypdf 在部分 PDF 里拿 \\x01 当**空格**用。实测一份 10 页中文 PDF，
        \\x01 出现 304 次、占正文 9.19% —— 这些字符会被一起向量化，
        既污染向量，又让正文粘成 "Claude\\x01Code\\x01终端部署" 这种样子。
        换成空格后，词间空格也顺带恢复了。

    为什么放在解析层而不是切分层：
        这是「文本抽取的产物质量问题」，属于解析器的职责；
        切分只该关心怎么按长度切。
    """
    # 1) 定点归一化 CJK 兼容字符
    normalized = "".join(
        unicodedata.normalize("NFKC", ch)
        if any(lo <= ord(ch) <= hi for lo, hi in _CJK_COMPAT_RANGES)
        else ch
        for ch in text
    )

    # 2) 控制字符 -> 空格（直接删会让相邻词粘在一起）
    cleaned = _CONTROL_CHARS.sub(" ", normalized)

    # 3) 压掉多余空白
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


class DocumentParser(Protocol):
    def supports(self, extension: str) -> bool:
        ...

    def parse(self, path: Path) -> str:
        ...

class TextParser:
    EXTENSIONS = (".txt", ".md")
    def supports(self, extension: str) -> bool:
        return extension in self.EXTENSIONS

    def parse(self, path: Path) -> str:
        raw = path.read_bytes()
        for encoding in ("utf-8", "gbk"):
            try:
                text = raw.decode(encoding)
            except UnicodeDecodeError:
                continue
            text = text.strip()
            if not text:
                raise DocumentParseError(f"文件内容为空: {path}")
            
            logger.debug("文档解码成功", path=str(path), encoding=encoding)
            return text

        raise DocumentParseError(f"无法识别文件编码（已尝试 utf-8、gbk）: {path}")

class PdfParser:
    EXTENSIONS = (".pdf",)

    def supports(self, extension: str) -> bool:
        return extension in self.EXTENSIONS

    def parse(self, path: Path) -> str:
        from pypdf import PdfReader

        try:
            reader = PdfReader(str(path))
            pages = [page.extract_text() or "" for page in reader.pages]
        except Exception as e:
            raise DocumentParseError(f"PDF 解析失败: {path}") from e

        text = "\n".join(pages).strip()

        if not text:
            raise DocumentParseError(f"PDF 中没有可提取的文本，可能是扫描件（图片 PDF，无文本层）: {path}")

        logger.debug("PDF解析成功", path=str(path), pages=len(pages))
        return text

class DocxParser:
    EXTENSIONS = (".docx",)

    def supports(self, extension: str) -> bool:
        return extension in self.EXTENSIONS

    def parse(self, path: Path) -> str:
        import docx
        try:
            doc = docx.Document(str(path))
            parts: list[str] = []

            parts.extend(p.text for p in doc.paragraphs)

            for table in doc.tables:
                for row in table.rows:
                    for cell in row.cells:
                        if cell.text:
                            parts.append(cell.text)
        except Exception as e:
            raise DocumentParseError(f"DOCX 解析失败: {path}") from e

        text = "\n".join(parts).strip()

        if not text:
            raise DocumentParseError(f"DOCX 中没有可提取的文本: {path}")

        logger.debug("DOCX 解析成功", path=str(path), paragraphs=len(doc.paragraphs), tables=len(doc.tables))

        return text

_PARSERS: list[DocumentParser] = [
    PdfParser(),
    DocxParser(),
    TextParser(),
]

def parse_document(path: Path) -> str:
    extension = path.suffix.lower()
    for parse in _PARSERS:
        if parse.supports(extension):
            # 统一入口做清洗 —— 三个解析器行为一致，不会出现
            # 「PDF 洗了、TXT 没洗」这种差异
            return clean_text(parse.parse(path))
    raise UnsupportedFileTypeError()