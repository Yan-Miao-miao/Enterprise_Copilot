from __future__ import annotations
from dataclasses import dataclass
from app.core.config import settings

@dataclass(frozen=True)
class Chunk:
    '''一个切分单元'''
    document_id: int
    index: int
    text: str
    

def split_text(text: str, *, size: int, overlap: int) -> list[str]:
    '''把text切成若干块，返回纯文本列表'''
    if size <= 0:
        raise ValueError(f"size 必须为正数，当前为 {size}")
    if overlap < 0:
        raise ValueError(f"overlap 不能为负数，当前为 {overlap}")
    if overlap >= size:
        raise ValueError(f"overlap({overlap}) 必须小于 size({size})")

    text = text.strip()
    chunks: list[str] = []

    step = size - overlap
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start += step

    return chunks

def build_chunks(
        document_id: int,
        text: str,
        *,
        size: int | None = None,
        overlap: int | None = None,
) -> list[Chunk]:
    size = size if size is not None else settings.CHUNK_SIZE
    overlap = overlap if overlap is not None else settings.CHUNK_OVERLAP

    texts = split_text(text, size=size, overlap=overlap)
    return [Chunk(document_id=document_id, index=i, text=t)
            for i,t in enumerate(texts)]