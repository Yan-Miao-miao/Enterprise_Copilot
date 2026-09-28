from __future__ import annotations

import hashlib
from uuid import uuid4
from datetime import datetime, timezone
from pathlib import Path
import os

from app.core.config import settings
from app.core.exceptions import FileTooLargeError, InvalidFileError, UnsupportedFileTypeError


CHUNK_READ_SIZE = 64 * 1024      # 64KB

# 上传根目录（绝对路径）
UPLOAD_ROOT = settings.resolved_upload_dir

def _safe_extension(filename: str) -> str:
    """提取并校验扩展名，返回小写带点的扩展名。"""
    suffix = Path(filename).suffix
    if suffix.lower() not in settings.ALLOWED_EXTENSIONS:
        allowed = "、".join(settings.ALLOWED_EXTENSIONS)
        raise UnsupportedFileTypeError(f"不支持该文件类型，允许：{allowed}")
    # 必须返回小写：否则 report.PDF 会存成 <uuid>.PDF，
    # 与白名单里的小写形式不一致，后续按扩展名分派解析器时会匹配不上。
    return suffix.lower()

def validate_upload(filename: str | None, size: int) -> str:
    """校验上传文件是否可接受，返回归一化后的扩展名。

    注意：本函数刻意不接收 content_type —— 它来自 multipart 请求头，
    完全由客户端控制，不能作为安全依据。真正的类型验证靠解析文件内容。
    """
    if filename is None or not filename.strip():
        raise InvalidFileError("文件名不能为空")

    if "\x00" in filename:
        # 底层 C API 遇到 NUL 会截断字符串，可能让 "evil.txt\x00.pdf"
        # 在某个环节被当成 "evil.txt"
        raise InvalidFileError("文件名含非法字符")

    if size <= 0:
        raise InvalidFileError("文件内容为空")

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if size > max_bytes:
        raise FileTooLargeError(
            f"文件过大，最大允许 {settings.MAX_UPLOAD_SIZE_MB} MB"
        )

    return _safe_extension(filename)

def generate_stored_path(extension: str) -> tuple[str, Path]:
    """生成落盘路径，返回 (相对 UPLOAD_DIR 的路径, 绝对路径)。

    文件名一律用 uuid4 生成，绝不用用户提供的文件名 ——
    否则 " ../../app/core/config.py" 能覆盖源码，
    两个用户传同名文件还会互相覆盖。
    """
    filename = f"{uuid4().hex}{extension}"

    now = datetime.now(timezone.utc)
    rel_dir = Path(f"{now.year:04d}") / f"{now.month:02d}"

    rel_path = rel_dir / filename
    # ⚠️ 必须基于 UPLOAD_ROOT（绝对路径），不能基于 settings.UPLOAD_DIR。
    #    后者是字符串 './data/uploads'，str / Path 会走 PurePath.__rtruediv__，
    #    得到的仍是**相对路径** —— 文件会写到「当前工作目录」下，
    #    从项目根目录启动和从 backend/ 启动会写到两个不同地方。
    abs_path = UPLOAD_ROOT / rel_path

    # 防御纵深：即使 uuid 生成的名字不可能越界，也要断言。
    # 将来若有人改成「按原文件名生成路径」，这里就是最后一道防线。
    resolved = abs_path.resolve()
    if not resolved.is_relative_to(UPLOAD_ROOT):
        raise ValueError(f"生成的路径越出上传目录：{resolved}")

    abs_path.parent.mkdir(parents=True, exist_ok=True)

    # 相对路径统一用正斜杠存库，保证 Windows / Linux 表现一致
    return rel_path.as_posix(), abs_path

def compute_checksum(path: Path) -> str:
    """计算文件 SHA-256，返回 64 位十六进制字符串。"""
    sha256 = hashlib.sha256()
    # 必须是 "rb"：'ra' 不是合法模式，会抛
    # ValueError: must have exactly one of create/read/write/append mode
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK_READ_SIZE):
            sha256.update(chunk)

    return sha256.hexdigest()

def resolve_stored_path(rel_path: str) -> Path:
    root = UPLOAD_ROOT.resolve()

    candidate = (root / rel_path).resolve()

    if not candidate.is_relative_to(root):
        raise ValueError(
            f"stored_path 越界: {rel_path!r} 解析后为 {candidate}, "
            f"不在上传根目录 {root} 之内"
        )
    return candidate

def delete_stored_file(rel_path: str) -> bool:
    abs_path = resolve_stored_path(rel_path)

    try:
        os.remove(abs_path)
        return True
    except FileNotFoundError:
        return False
    except IsADirectoryError:
        raise