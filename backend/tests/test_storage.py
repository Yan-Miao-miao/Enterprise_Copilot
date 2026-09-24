"""文件存储工具的测试。

这个文件的重点是**安全**：storage.py 处理的输入全部来自客户端，
全部不可信。所以这里的测试不只是「功能对不对」，
更是「恶意输入能不能突破边界」。

重点覆盖：
    1. 路径穿越：各种形式的 ../ 和绝对路径都不能逃出上传目录
    2. 扩展名白名单：拒绝可执行类型、双扩展名绕过；大写正常接受
    3. 大小与文件名边界：0 字节、超限、空名、NUL 字节
    4. 落盘路径：必须是绝对路径且在上传目录内，与当前工作目录无关
    5. 校验和：分块读取在跨块边界时仍正确
    6. 异常到 HTTP 状态码的映射（防止文件错误被当成认证失败）
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.core import storage
from app.core.config import settings
from app.core.exceptions import (
    AppError,
    DocumentNotFoundError,
    FileTooLargeError,
    InvalidFileError,
    UnsupportedFileTypeError,
)
from app.core.error_handlers import EXCEPTION_STATUS_MAP
from app.core.storage import (
    CHUNK_READ_SIZE,
    UPLOAD_ROOT,
    compute_checksum,
    generate_stored_path,
    validate_upload,
)

MAX_BYTES = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024


@pytest.fixture
def upload_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把上传根目录重定向到临时目录，避免测试往真实目录写文件。"""
    monkeypatch.setattr(storage, "UPLOAD_ROOT", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# 落盘路径：必须与当前工作目录无关（回归防护）
# ---------------------------------------------------------------------------
def test_upload_root_is_absolute() -> None:
    """上传根目录必须是绝对路径。

    回归防护：曾经用 settings.UPLOAD_DIR（字符串 './data/uploads'）去拼路径。
    `str / Path` 不报错 —— 它走 PurePath.__rtruediv__，得到**相对路径**，
    于是文件写到「当前工作目录」下：从项目根目录启动和从 backend/ 启动
    会写到两个不同地方，而且没有任何报错。
    """
    assert UPLOAD_ROOT.is_absolute()
    assert UPLOAD_ROOT == settings.resolved_upload_dir
    assert str(UPLOAD_ROOT).replace("\\", "/").endswith("/backend/data/uploads")


def test_generated_path_is_absolute_and_inside_root(upload_root: Path) -> None:
    """生成的绝对路径必须真的是绝对的，且落在上传根目录内。"""
    _rel, abs_path = generate_stored_path(".pdf")

    assert abs_path.is_absolute()
    assert abs_path.resolve().is_relative_to(upload_root.resolve())


def test_generated_path_does_not_depend_on_cwd(
    upload_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改变当前工作目录，落盘位置不能变。

    这是上一条 bug 的直接表现：原先从不同 cwd 启动会写到不同地方。
    """
    _rel, before = generate_stored_path(".pdf")

    other_dir = upload_root.parent / "elsewhere"
    other_dir.mkdir(exist_ok=True)
    monkeypatch.chdir(other_dir)
    _rel2, after = generate_stored_path(".pdf")

    assert before.parent.parent.parent == after.parent.parent.parent


def test_generated_path_is_unique_each_call(upload_root: Path) -> None:
    """两次调用必须得到不同路径，否则会互相覆盖。"""
    rel1, _ = generate_stored_path(".pdf")
    rel2, _ = generate_stored_path(".pdf")

    assert rel1 != rel2


def test_generated_path_creates_parent_dirs(upload_root: Path) -> None:
    """年/月 子目录应被自动创建。"""
    _rel, abs_path = generate_stored_path(".pdf")

    assert abs_path.parent.is_dir()


def test_relative_path_uses_forward_slashes(upload_root: Path) -> None:
    """相对路径统一用正斜杠，保证 Windows / Linux 表现一致。"""
    rel, _abs = generate_stored_path(".pdf")

    assert "\\" not in rel
    assert rel.count("/") == 2  # 年/月/文件名
    assert rel.endswith(".pdf")


def test_generated_path_keeps_extension(upload_root: Path) -> None:
    rel, abs_path = generate_stored_path(".docx")

    assert rel.endswith(".docx")
    assert abs_path.name.endswith(".docx")


# ---------------------------------------------------------------------------
# 路径穿越
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "evil_filename",
    [
        "../../etc/passwd.txt",
        "../../../app/core/config.txt",
        "/etc/passwd.txt",
        "C:\\Windows\\System32\\evil.txt",
        "..\\..\\windows\\evil.txt",
        "sub/dir/nested.pdf",
        "....//....//evil.txt",
    ],
)
def test_traversal_filename_never_escapes_upload_root(
    upload_root: Path, evil_filename: str
) -> None:
    """带路径成分的文件名，生成的落盘路径仍必须在上传目录内。

    注意这些名字的扩展名是合法的（.txt / .pdf），所以会**通过**校验 ——
    安全性不依赖「拒绝恶意文件名」，而是依赖「根本不使用用户的文件名」。
    这个区别很重要：黑名单式地过滤 ../ 永远会被新的绕过方式击穿。
    """
    extension = validate_upload(evil_filename, 100)
    rel, abs_path = generate_stored_path(extension)

    resolved = abs_path.resolve()
    assert resolved.is_relative_to(upload_root.resolve()), f"逃出上传目录: {resolved}"
    # 文件名必须是 uuid，不能残留用户提供的任何部分
    assert ".." not in rel
    assert "etc" not in rel
    assert "windows" not in rel.lower()


@pytest.mark.parametrize(
    "evil_filename",
    ["../../evil.exe", "..\\..\\cmd.exe", "/bin/sh", "payload.php"],
)
def test_dangerous_extension_is_rejected(evil_filename: str) -> None:
    """可执行类型直接拒绝，不给进入存储层的机会。"""
    with pytest.raises(UnsupportedFileTypeError):
        validate_upload(evil_filename, 100)


def test_out_of_root_path_is_rejected(
    upload_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """防御纵深断言必须真的能触发。

    为什么需要这个测试：`generate_stored_path` 里的越界检查
    （`is_relative_to(UPLOAD_ROOT)`）在正常代码路径下**永远不会触发** ——
    文件名是 uuid 生成的，不可能越界。但「永远不会触发的断言」
    也意味着「删掉它不会有任何测试失败」，于是它可能在重构中被顺手删掉，
    等到某天有人改成按原文件名生成路径时，最后一道防线已经没了。

    所以这里把 uuid4 换成一个返回 `../../../evil` 的假对象，
    强制走到越界分支，证明断言确实在起作用。
    """

    class _EvilUuid:
        hex = "../../../evil"

    monkeypatch.setattr(storage, "uuid4", lambda: _EvilUuid())

    with pytest.raises(ValueError, match="越出上传目录"):
        generate_stored_path(".pdf")


# ---------------------------------------------------------------------------
# 扩展名白名单
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ext", [".pdf", ".docx", ".txt", ".md"])
def test_allowed_extensions_are_accepted(ext: str) -> None:
    assert validate_upload(f"report{ext}", 100) == ext


@pytest.mark.parametrize(
    "filename",
    ["report.exe", "report.sh", "report.bat", "report.php", "report.jsp", "report.svg"],
)
def test_unlisted_extensions_are_rejected(filename: str) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        validate_upload(filename, 100)


@pytest.mark.parametrize(
    "filename",
    [
        "report.pdf.exe",  # 双扩展名：suffix 取最后的 .exe
        "report.txt.sh",
        "archive.tar.gz",
    ],
)
def test_double_extension_cannot_bypass_whitelist(filename: str) -> None:
    """`report.pdf.exe` 这种绕过必须被拦下。

    如果用 filename.endswith(".pdf") 判断，这类文件名就混进来了。
    用 Path().suffix 取的是**最后一段**扩展名，所以能正确拒绝。
    """
    with pytest.raises(UnsupportedFileTypeError):
        validate_upload(filename, 100)


def test_uppercase_extension_is_accepted_and_normalized() -> None:
    """大写扩展名要能通过，且返回值必须归一化为小写。

    若返回 '.PDF'，落盘文件名会变成 <uuid>.PDF —— 与白名单里的小写
    形式不一致，后续按扩展名分派解析器时会匹配不上。
    """
    assert validate_upload("REPORT.PDF", 100) == ".pdf"
    assert validate_upload("Report.Docx", 100) == ".docx"


@pytest.mark.parametrize("filename", ["report", "report.", ".bashrc", "   .   "])
def test_missing_extension_is_rejected(filename: str) -> None:
    """无扩展名、只有点、点开头的隐藏文件，都要拒绝。"""
    with pytest.raises(UnsupportedFileTypeError):
        validate_upload(filename, 100)


def test_whitelist_comes_from_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """白名单必须读配置，不能硬编码。

    硬编码的话，改 .env 里的 ALLOWED_EXTENSIONS 不会生效 ——
    配置看起来改了、实际没作用，是最难排查的一类问题。
    """
    monkeypatch.setattr(settings, "ALLOWED_EXTENSIONS", [".csv"])

    assert validate_upload("data.csv", 100) == ".csv"
    with pytest.raises(UnsupportedFileTypeError):
        validate_upload("report.pdf", 100)


# ---------------------------------------------------------------------------
# 文件名与大小边界
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", [None, "", "   ", "\t\n"])
def test_empty_filename_is_rejected(filename: str | None) -> None:
    with pytest.raises(InvalidFileError):
        validate_upload(filename, 100)


def test_null_byte_in_filename_is_rejected() -> None:
    """NUL 字节会让底层 C API 截断字符串。

    "evil.txt\\x00.pdf" 在某个环节可能被当成 "evil.txt" ——
    校验用一套名字、实际使用另一套名字，这是典型的绕过手法。
    """
    with pytest.raises(InvalidFileError):
        validate_upload("evil.txt\x00.pdf", 100)


@pytest.mark.parametrize("size", [0, -1])
def test_non_positive_size_is_rejected(size: int) -> None:
    with pytest.raises(InvalidFileError):
        validate_upload("report.pdf", size)


def test_size_exactly_at_limit_is_accepted() -> None:
    """边界值：恰好等于上限应接受（不能写成 >= ）。"""
    assert validate_upload("report.pdf", MAX_BYTES) == ".pdf"


def test_size_over_limit_is_rejected() -> None:
    with pytest.raises(FileTooLargeError):
        validate_upload("report.pdf", MAX_BYTES + 1)


def test_size_limit_message_mentions_the_limit() -> None:
    """错误信息要给出具体上限，否则用户不知道该压缩到多少。"""
    with pytest.raises(FileTooLargeError) as exc_info:
        validate_upload("report.pdf", MAX_BYTES + 1)

    assert str(settings.MAX_UPLOAD_SIZE_MB) in str(exc_info.value)


# ---------------------------------------------------------------------------
# 校验和
# ---------------------------------------------------------------------------
def test_checksum_of_known_content(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"hello")

    assert compute_checksum(f) == hashlib.sha256(b"hello").hexdigest()


def test_checksum_of_empty_file(tmp_path: Path) -> None:
    """空文件的 SHA-256 是固定值 —— 顺便验证空文件不会报错。"""
    f = tmp_path / "empty.txt"
    f.write_bytes(b"")

    assert compute_checksum(f) == hashlib.sha256(b"").hexdigest()


def test_checksum_format(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"content")

    digest = compute_checksum(f)

    assert len(digest) == 64
    assert all(c in "0123456789abcdef" for c in digest)


def test_same_content_gives_same_checksum(tmp_path: Path) -> None:
    """去重的基础：同内容必须同哈希。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_bytes(b"identical")
    b.write_bytes(b"identical")

    assert compute_checksum(a) == compute_checksum(b)


def test_different_content_gives_different_checksum(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_bytes(b"one")
    b.write_bytes(b"two")

    assert compute_checksum(a) != compute_checksum(b)


def test_checksum_with_multiple_of_chunk_size(tmp_path: Path) -> None:
    """大小恰好是分块整数倍时不能算错（边界容易差一块）。"""
    data = b"x" * (CHUNK_READ_SIZE * 3)
    f = tmp_path / "exact.bin"
    f.write_bytes(data)

    assert compute_checksum(f) == hashlib.sha256(data).hexdigest()


def test_checksum_across_chunk_boundary(tmp_path: Path) -> None:
    """跨分块边界的大文件必须算对。

    回归防护：曾经用 open(path, "ra") —— 'ra' 不是合法模式，
    直接抛 ValueError。这个测试确保分块读取能真正跑通。
    """
    data = bytes(range(256)) * 1000  # 256000 字节，约 4 个分块
    f = tmp_path / "big.bin"
    f.write_bytes(data)

    assert len(data) > CHUNK_READ_SIZE
    assert compute_checksum(f) == hashlib.sha256(data).hexdigest()


def test_checksum_does_not_load_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """确保是分块读，而不是一次性读进内存。

    用一个「记录最大单次读取量」的假文件对象来验证。
    """
    import builtins

    class _SpyReader:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self._pos = 0
            self.max_requested = 0

        def read(self, size: int = -1) -> bytes:
            self.max_requested = max(self.max_requested, size)
            chunk = self._payload[self._pos : self._pos + size]
            self._pos += len(chunk)
            return chunk

        def __enter__(self) -> _SpyReader:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    spy = _SpyReader(b"y" * (CHUNK_READ_SIZE * 5))

    def fake_open(path: object, mode: str = "r", *args: object, **kwargs: object):
        assert mode == "rb", f"必须以二进制模式打开，实际是 {mode!r}"
        return spy

    # 用 monkeypatch 而不是手工 try/finally：它保证测试失败时也会还原，
    # 不会污染同进程里的其他测试
    monkeypatch.setattr(builtins, "open", fake_open)

    compute_checksum(tmp_path / "ignored")

    assert spy.max_requested <= CHUNK_READ_SIZE, "读取块过大，说明没有分块"


# ---------------------------------------------------------------------------
# 异常 → HTTP 状态码映射
# ---------------------------------------------------------------------------
def test_invalid_file_maps_to_400_not_401() -> None:
    """文件不合法必须映射成 400。

    回归防护：这些错误曾经抛 InvalidCredentialsError，而它映射到 401。
    后果：用户传了个空文件名，前端收到 401 会以为登录态失效，
    进而去刷新 token 甚至把用户登出 —— 一次输入错误被当成认证失败。
    """
    assert EXCEPTION_STATUS_MAP[InvalidFileError] == 400


def test_file_error_status_codes() -> None:
    assert EXCEPTION_STATUS_MAP[UnsupportedFileTypeError] == 415
    assert EXCEPTION_STATUS_MAP[FileTooLargeError] == 413
    assert EXCEPTION_STATUS_MAP[DocumentNotFoundError] == 404


@pytest.mark.parametrize(
    "exc",
    [
        UnsupportedFileTypeError(),
        FileTooLargeError(),
        InvalidFileError(),
        DocumentNotFoundError(),
    ],
)
def test_file_errors_are_never_auth_errors(exc: AppError) -> None:
    """所有的文件类异常都不能映射成 401/403（那是认证与授权的语义）。"""
    assert EXCEPTION_STATUS_MAP[type(exc)] not in (401, 403), (
        f"{type(exc).__name__} 被映射成认证错误，会让前端误判登录态"
    )
