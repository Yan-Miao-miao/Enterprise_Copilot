from __future__ import annotations

from pathlib import Path
from typing import Protocol

from app.core.exceptions import DocumentParseError, UnsupportedFileTypeError
from app.core.logging import get_logger

logger = get_logger(__name__)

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
            return parse.parse(path)
    raise UnsupportedFileTypeError()