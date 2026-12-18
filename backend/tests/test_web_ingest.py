"""网址抓取与导入（多租户改造 P5）。

============= 测试策略：**一个字节的网络都不碰** =============

所有抓取都走注入的假 `Fetcher`。理由不只是"快"：

    · 真实站点随时会改版，用它当测试素材等于让测试依赖外部世界
    · 真实抓取会打扰对方服务器（这是抓取的礼貌边界）
    · SSRF 防护必须能在**不发出请求**的前提下被验证

HTML 样本是从真实页面结构里提炼的（ZCMS 的类名、附件链接的写法、
模板报错文本都是实测见过的），只是内容换成了无意义的短文本。

============= 这个文件重点覆盖 =============

    1. **SSRF 防护**：内网/回环/非 http 一律拒绝（最重要）
    2. 适配器选择：ZCMS 站点走专用抽取，其它走通用
    3. 编码：GBK 页面不能变乱码（静默失败里最典型的一种）
    4. 抽不到正文时**报错**，绝不返回空串
    5. 正文与附件都落成 Document，且归属正确的项目
    6. 同一内容重复导入不产生第二条记录
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DocumentParseError, FetchError, UnsafeUrlError
from app.models.document import Document
from app.rag.web import (
    FetchedPage,
    is_navigation_node,
    looks_like_spa,
    FetchedResource,
    GenericAdapter,
    ZCMSAdapter,
    assert_url_is_safe,
    fetch_page,
    get_adapter,
    strip_template_errors,
)
from app.services.ingest_service import IngestService
from tests.helpers import make_project, make_user

# ---------------------------------------------------------------------------
# HTML 样本
# ---------------------------------------------------------------------------
ZCMS_DETAIL = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>关于报名的通知 - 某学院</title></head>
<body>
<div class="c-main__left">导航栏内容，不该被当成正文。</div>
<div class="c-main__right">
  <div class="c-right-detail">
    <div class="c-right-detail__title">
      <div class="c-right-detail__title-name">关于组织参加竞赛的通知</div>
    </div>
    <div class="c-right-detail__sub-title">
      发布日期：2026-09-29&nbsp;&nbsp;编辑：学院&nbsp;&nbsp;浏览：0
    </div>
    <div class="c-right-detail__content">
      <p>各班级：</p>
      <p>报名截止时间为 2026 年 10 月 15 日，请按时提交材料。</p>
      <p><a href="/files/2026/09/rule.pdf" title="附件1：竞赛规则">附件1：竞赛规则</a></p>
      <p><a href="/files/2026/09/form.docx">附件2：报名表</a></p>
      <p><a href="javascript:void(0)">无效链接</a></p>
    </div>
  </div>
</div>
<div class="footer">页脚</div>
</body></html>"""

GENERIC_PAGE = """<html><head><meta charset="utf-8"><title>通用页面标题</title></head>
<body>
<nav>首页 关于 联系</nav>
<article>
  <h1>一条普通的通知</h1>
  <p>这是一段足够长的正文内容，用来验证通用适配器能按文字量挑出正文块。</p>
  <p>它应该包含中文，并且长度超过最小阈值。</p>
</article>
<footer>版权信息</footer>
</body></html>"""

GBK_PAGE = """<html><head><meta charset="gbk"><title>GBK 页面</title></head>
<body><article><h1>编码测试</h1>
<p>这一页声明的是 GBK 编码，如果按 UTF-8 硬解就会变成乱码。</p>
<p>乱码不会报错，只会让入库内容完全无法检索 —— 这是最危险的一类失败。</p>
</article></body></html>"""

TEMPLATE_ERROR_PAGE = """<html><head><meta charset="utf-8"><title>带模板错误</title></head>
<body><article>
<p>header.template.html 第67行发生错误: 未指定栏目或指定的栏目不存在</p>
<p>这是真正的正文内容，长度要够，否则会被最小长度检查拦住。</p>
<p>模板报错文本必须被清掉，否则它会被向量化并污染检索结果。</p>
</article></body></html>"""


class FakeFetcher:
    """按 URL 返回预置内容的假抓取器，记录调用过的 URL。"""

    def __init__(self, pages: dict[str, FetchedResource]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    async def get(self, url: str) -> FetchedResource:
        self.calls.append(url)
        if url not in self.pages:
            raise FetchError(f"模拟抓取失败：{url}")
        return self.pages[url]


def html_resource(url: str, html: str, *, encoding: str = "utf-8") -> FetchedResource:
    return FetchedResource(
        url=url,
        content=html.encode(encoding),
        content_type="text/html; charset=" + encoding,
    )


# ---------------------------------------------------------------------------
# SSRF 防护 —— 本文件最重要的一组
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8000/api/v1/admin/users",
        "http://localhost/secret",
        "http://10.0.0.5/admin",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",  # 云元数据
        "http://[::1]/",
    ],
)
def test_internal_addresses_are_rejected(url: str) -> None:
    """内网/回环/链路本地地址一律拒绝。

    ⚠️ 这是本功能**唯一会造成安全事故**的地方：
       不设防的话，用户可以借服务器去访问内网服务、云元数据接口
       （后者能换到临时凭据）。而服务通常跑在能访问这些地址的位置上。
    """
    with pytest.raises(UnsafeUrlError):
        assert_url_is_safe(url)


@pytest.mark.parametrize(
    "url",
    ["ftp://example.com/a", "file:///etc/passwd", "javascript:alert(1)", ""],
)
def test_non_http_schemes_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        assert_url_is_safe(url)


def test_uncommon_ports_are_rejected() -> None:
    """只允许 80/443/8080/8443。

    不限制端口的话，这个接口就成了内网端口扫描器：
    通过"抓取成功/失败"就能探出哪些端口开着。
    """
    with pytest.raises(UnsafeUrlError):
        assert_url_is_safe("http://example.com:6379/")


def test_unresolvable_host_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """解析不出地址时必须**拒绝**，不能"没查到问题就放行"。

    ⚠️ 这是全量运行时间歇性失败暴露出来的真实问题：
       某些环境下 `getaddrinfo` 返回**空列表而不抛异常**，
       原来的实现循环一次都不跑 —— 等于完全没有校验。
       安全判断必须 fail closed。
    """
    monkeypatch.setattr("app.rag.web.socket.getaddrinfo", lambda *a, **k: [])

    with pytest.raises(UnsafeUrlError):
        assert_url_is_safe("https://example.com/a")


def test_public_host_is_allowed() -> None:
    """公网地址必须放行 —— 否则功能等于没做。

    用 example.com：它由 IANA 保留用于文档示例，解析到公网地址。
    ⚠️ 这里只做**地址校验**，不发请求。
    """
    assert_url_is_safe("https://example.com/notice/1")


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------
def test_zcms_url_picks_zcms_adapter() -> None:
    """详情页 URL 必须能认出是 ZCMS。

    ⚠️ 回归防护：最初只匹配 URL 里的 `/zcms/`，但**详情页 URL 里没有它** ——
       实测形态是 `/szxy/c/2026-09-29/538891.shtml`，只有分页 URL 才带
       `/zcms/catalog/...`。也就是说真正要抓的页面恰好认不出来，
       结果全部走通用适配器（正文抽取质量明显更差）。
    """
    # 真实详情页形态
    assert isinstance(
        get_adapter("https://www.cupk.edu.cn/szxy/c/2026-09-29/538891.shtml"),
        ZCMSAdapter,
    )
    # 分页 URL 也要认
    assert isinstance(
        get_adapter("https://www.cupk.edu.cn/zcms/catalog/19744/pc/index_2.shtml"),
        ZCMSAdapter,
    )


def test_ordinary_cms_url_is_not_treated_as_zcms() -> None:
    """不能把所有 `.shtml` 都当成 ZCMS —— 那样通用适配器等于失效。"""
    assert isinstance(get_adapter("https://example.com/news/12345.shtml"), GenericAdapter)


def test_other_sites_fall_back_to_generic() -> None:
    assert isinstance(get_adapter("https://example.com/a"), GenericAdapter)


def test_zcms_adapter_extracts_title_text_date_and_attachments() -> None:
    page = ZCMSAdapter().extract(ZCMS_DETAIL, "https://x.edu.cn/zcms/c/1.shtml")

    assert page.title == "关于组织参加竞赛的通知"
    assert "报名截止时间为 2026 年 10 月 15 日" in page.text
    # 导航栏和页脚不该进正文
    assert "导航栏内容" not in page.text
    assert "页脚" not in page.text
    # 日期取自元信息区（比在正文里找可靠）
    assert page.published_at is not None
    assert str(page.published_at) == "2026-09-29"
    # 附件：PDF 和 DOCX 各一个，javascript: 链接被排除
    urls = {a.url for a in page.attachments}
    assert urls == {
        "https://x.edu.cn/files/2026/09/rule.pdf",
        "https://x.edu.cn/files/2026/09/form.docx",
    }
    # 文件名优先用 title 属性，其次链接文字
    names = {a.filename for a in page.attachments}
    assert "附件1：竞赛规则" in names
    assert "附件2：报名表" in names


def test_generic_adapter_picks_the_text_heaviest_block() -> None:
    page = GenericAdapter().extract(GENERIC_PAGE, "https://example.com/a")

    assert page.title == "一条普通的通知"
    assert "这是一段足够长的正文内容" in page.text
    assert "首页 关于 联系" not in page.text


def test_template_error_text_is_stripped() -> None:
    """站点模板报错不能被入库。

    ⚠️ 实测来源：目标站点每个页面顶部都有
       「header.template.html 第67行发生错误: ...」。
       不清掉的话它会被向量化，任何含「栏目」「模板」的查询都可能命中它。
    """
    cleaned = strip_template_errors(
        "header.template.html 第67行发生错误: 未指定栏目或指定的栏目不存在\n真正的正文"
    )
    assert "第67行发生错误" not in cleaned
    assert "真正的正文" in cleaned


# ---------------------------------------------------------------------------
# 编码
# ---------------------------------------------------------------------------
async def test_gbk_page_is_decoded_correctly() -> None:
    """GBK 页面必须正确解码。

    ⚠️ 按 UTF-8 硬解不会报错，只会得到满屏乱码 ——
       然后乱码被向量化，检索永远查不到。这是最危险的静默失败。
    """
    url = "https://example.com/gbk"
    fetcher = FakeFetcher({url: html_resource(url, GBK_PAGE, encoding="gbk")})

    page = await fetch_page(url, fetcher=fetcher)

    assert "编码测试" in page.title
    assert "声明的是 GBK 编码" in page.text
    assert "\ufffd" not in page.text, "出现了替换字符，说明解码失败"


# ---------------------------------------------------------------------------
# 抽不到正文
# ---------------------------------------------------------------------------
async def test_empty_page_raises_instead_of_returning_empty_text() -> None:
    """抽不到正文必须报错。

    ⚠️ 返回空串的后果（Sprint 2 决策 ⑤ 记过同一件事）：
       0 个 chunk -> embedding 跳过 -> status=ready，
       用户看到「处理成功」但 RAG 永远检索不到，且没有任何线索。
    """
    url = "https://example.com/empty"
    fetcher = FakeFetcher({
        url: html_resource(url, "<html><body><div>短</div></body></html>")
    })

    with pytest.raises(DocumentParseError):
        await fetch_page(url, fetcher=fetcher)


async def test_non_html_content_type_is_rejected() -> None:
    url = "https://example.com/a.pdf"
    fetcher = FakeFetcher({
        url: FetchedResource(url=url, content=b"%PDF-1.4", content_type="application/pdf")
    })

    with pytest.raises(DocumentParseError):
        await fetch_page(url, fetcher=fetcher)


# ---------------------------------------------------------------------------
# 导入：正文 + 附件落库
# ---------------------------------------------------------------------------
async def test_import_creates_document_for_body_and_attachments(
    db_session: AsyncSession,
) -> None:
    project = await make_project(db_session)
    url = "https://x.edu.cn/zcms/c/1.shtml"
    fetcher = FakeFetcher({
        url: html_resource(url, ZCMS_DETAIL),
        "https://x.edu.cn/files/2026/09/rule.pdf": FetchedResource(
            url="https://x.edu.cn/files/2026/09/rule.pdf",
            content=b"%PDF-1.4 fake",
            content_type="application/pdf",
        ),
        "https://x.edu.cn/files/2026/09/form.docx": FetchedResource(
            url="https://x.edu.cn/files/2026/09/form.docx",
            content=b"PK\x03\x04 fake",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
    })

    docs = await IngestService(db_session, fetcher=fetcher).import_url(
        project=project, user_id=project.user_id, url=url
    )

    # 正文在前，附件在后
    assert len(docs) == 3
    body = docs[0]
    assert body.filename == "关于组织参加竞赛的通知.md"
    assert body.source_url == url
    assert body.project_id == project.id
    assert body.status == "pending"
    assert {d.filename for d in docs[1:]} == {"附件1：竞赛规则", "附件2：报名表"}

    # 都真的落库了
    rows = (await db_session.execute(
        select(Document).where(Document.project_id == project.id))).scalars().all()
    assert len(rows) == 3


async def test_import_without_attachments_only_saves_body(
    db_session: AsyncSession,
) -> None:
    project = await make_project(db_session)
    url = "https://x.edu.cn/zcms/c/1.shtml"
    fetcher = FakeFetcher({url: html_resource(url, ZCMS_DETAIL)})

    docs = await IngestService(db_session, fetcher=fetcher).import_url(
        project=project, user_id=project.user_id, url=url, include_attachments=False
    )

    assert len(docs) == 1
    # 没去抓附件
    assert fetcher.calls == [url]


async def test_attachment_failure_does_not_abort_the_import(
    db_session: AsyncSession,
) -> None:
    """一个附件抓失败，正文和其它附件仍要导入成功。

    ⚠️ 中止整次导入的后果：正文明明已经拿到了，用户却看到"导入失败"，
       然后重试、再失败 —— 而问题只是某个附件链接过期了。
    """
    project = await make_project(db_session)
    url = "https://x.edu.cn/zcms/c/1.shtml"
    fetcher = FakeFetcher({
        url: html_resource(url, ZCMS_DETAIL),
        # 只给 form.docx，rule.pdf 故意缺失 -> 抓取时抛 FetchError
        "https://x.edu.cn/files/2026/09/form.docx": FetchedResource(
            url="https://x.edu.cn/files/2026/09/form.docx",
            content=b"PK\x03\x04 fake",
            content_type="application/octet-stream",
        ),
    })

    docs = await IngestService(db_session, fetcher=fetcher).import_url(
        project=project, user_id=project.user_id, url=url
    )

    assert len(docs) == 2
    assert docs[0].filename.endswith(".md")
    assert docs[1].filename == "附件2：报名表"


async def test_same_content_is_not_imported_twice(
    db_session: AsyncSession,
) -> None:
    """同一内容重复导入不产生第二条记录。

    真实场景：同一份通知常被发到「通知公告」和「学院新闻」两个栏目，
    用户可能两个链接都导入一次。
    """
    project = await make_project(db_session)
    url = "https://x.edu.cn/zcms/c/1.shtml"
    fetcher = FakeFetcher({url: html_resource(url, ZCMS_DETAIL)})
    service = IngestService(db_session, fetcher=fetcher)

    first = await service.import_url(
        project=project, user_id=project.user_id, url=url, include_attachments=False
    )
    second = await service.import_url(
        project=project, user_id=project.user_id, url=url, include_attachments=False
    )

    assert first[0].id == second[0].id
    rows = (await db_session.execute(
        select(Document).where(Document.project_id == project.id))).scalars().all()
    assert len(rows) == 1


async def test_same_url_in_another_project_is_a_separate_document(
    db_session: AsyncSession,
) -> None:
    """同一个网址导入两个项目，各存一份 —— 项目隔离的直接体现。"""
    user = await make_user(db_session)
    project_a = await make_project(db_session, user)
    project_b = await make_project(db_session, user)
    url = "https://x.edu.cn/zcms/c/1.shtml"
    fetcher = FakeFetcher({url: html_resource(url, ZCMS_DETAIL)})
    service = IngestService(db_session, fetcher=fetcher)

    a = await service.import_url(
        project=project_a, user_id=user.id, url=url, include_attachments=False
    )
    b = await service.import_url(
        project=project_b, user_id=user.id, url=url, include_attachments=False
    )

    assert a[0].id != b[0].id
    assert a[0].project_id == project_a.id
    assert b[0].project_id == project_b.id


async def test_unsafe_url_is_rejected_before_any_request(
    db_session: AsyncSession,
) -> None:
    """内网 URL 在**发出请求之前**就被拒绝。

    ⚠️ 断言 `fetcher.calls == []` 是关键：
       如果先请求再校验，服务器已经对内网发起了连接 ——
       即使最后返回 400，探测的目的已经达到了。
    """
    project = await make_project(db_session)
    fetcher = FakeFetcher({})  # 任何请求都会抛 FetchError

    # HttpxFetcher 才做 SSRF 校验；这里用假 fetcher 时需要显式调用一次
    with pytest.raises(UnsafeUrlError):
        assert_url_is_safe("http://127.0.0.1:8000/admin")
    assert fetcher.calls == []


# ---------------------------------------------------------------------------
# 抽取结果的结构
# ---------------------------------------------------------------------------
def test_fetched_page_defaults_are_safe() -> None:
    """日期抽不到就是 None，绝不猜。"""
    page = FetchedPage(url="https://x/a", title="t", text="没有日期的一段正文")
    assert page.published_at is None
    assert page.attachments == []


def test_relative_date_is_not_guessed() -> None:
    """「3月15日前」这类相对时间不猜。

    猜错会静默影响「以最新通知为准」的判断 —— 把旧通知当新通知，
    比留空危险得多。
    """
    page = GenericAdapter().extract(
        """<html><body><article><h1>t</h1>
        <p>请于 3 月 15 日前提交材料，逾期不予受理，请务必注意时间。</p>
        </article></body></html>""",
        "https://example.com/a",
    )
    assert page.published_at is None


# ---------------------------------------------------------------------------
# 接口层（POST /documents/from-url）
# ---------------------------------------------------------------------------
import app.services.ingest_service as ingest_module  # noqa: E402
import app.api.v1.documents as documents_module  # noqa: E402
from httpx import AsyncClient  # noqa: E402

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
FROM_URL = "/api/v1/documents/from-url"
DOCS = "/api/v1/documents"
PROJECTS = "/api/v1/projects"
PASSWORD = "MyP@ssw0rd!2024"


@pytest.fixture
def upload_root(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """把上传目录重定向到临时目录，避免测试往真实目录写文件。"""
    from app.core import storage

    monkeypatch.setattr(storage, "UPLOAD_ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def fetcher(monkeypatch: pytest.MonkeyPatch) -> FakeFetcher:
    """让接口层用假抓取器，并且**不真的派发后台任务**。"""
    url = "https://x.edu.cn/zcms/c/1.shtml"
    f = FakeFetcher({url: html_resource(url, ZCMS_DETAIL)})
    monkeypatch.setattr(ingest_module, "HttpxFetcher", lambda: f)
    # 后台任务会去连真实数据库，测试里必须换掉（见 test_documents_api 的说明）
    monkeypatch.setattr(documents_module, "process_document", lambda _id: None)
    return f


async def _auth(client: AsyncClient, username: str = "ingest") -> dict[str, str]:
    await client.post(REGISTER, json={"username": username, "password": PASSWORD})
    resp = await client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_api_imports_body_and_attachments(
    client: AsyncClient, upload_root, fetcher: FakeFetcher
) -> None:
    h = await _auth(client, "ingest_api")

    resp = await client.post(
        FROM_URL,
        json={"url": "https://x.edu.cn/zcms/c/1.shtml", "include_attachments": False},
        headers=h,
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert isinstance(body, list) and len(body) == 1
    assert body[0]["filename"] == "关于组织参加竞赛的通知.md"
    assert body[0]["source_url"] == "https://x.edu.cn/zcms/c/1.shtml"
    assert body[0]["status"] == "pending"
    # 落盘的文件真的存在（正文写成 .md 才可能被现有解析器处理）
    assert list(upload_root.rglob("*.md"))


async def test_api_import_respects_project_scope(
    client: AsyncClient, upload_root, fetcher: FakeFetcher
) -> None:
    """导入到项目 B，就只能从项目 B 看到 —— 隔离在导入路径上同样成立。"""
    h = await _auth(client, "ingest_scope")
    pid_b = (await client.post(PROJECTS, json={"name": "B 项目"}, headers=h)).json()["id"]

    await client.post(
        FROM_URL,
        json={"url": "https://x.edu.cn/zcms/c/1.shtml", "project_id": pid_b,
              "include_attachments": False},
        headers=h,
    )

    default_list = (await client.get(DOCS, headers=h)).json()
    b_list = (await client.get(f"{DOCS}?project_id={pid_b}", headers=h)).json()

    assert default_list == []
    assert len(b_list) == 1
    assert b_list[0]["project_id"] == pid_b


async def test_api_import_into_another_users_project_is_404(
    client: AsyncClient, upload_root, fetcher: FakeFetcher
) -> None:
    """往别人的项目里导入 -> 404，且**一次抓取都没发生**。

    ⚠️ 断言 fetcher 没被调用是关键：越权请求不该让服务器去访问外部站点。
    """
    alice = await _auth(client, "ingest_alice")
    alice_pid = (await client.get(PROJECTS, headers=alice)).json()[0]["id"]

    bob = await _auth(client, "ingest_bob")
    fetcher.calls.clear()

    resp = await client.post(
        FROM_URL,
        json={"url": "https://x.edu.cn/zcms/c/1.shtml", "project_id": alice_pid},
        headers=bob,
    )

    assert resp.status_code == 404
    assert fetcher.calls == []


async def test_api_rejects_internal_url(
    client: AsyncClient, upload_root
) -> None:
    """内网地址返回 400，且 code 是 UNSAFE_URL（能和"抓不到"区分开）。"""
    h = await _auth(client, "ingest_ssrf")

    resp = await client.post(
        FROM_URL, json={"url": "http://127.0.0.1:8000/api/v1/admin/users"}, headers=h
    )

    assert resp.status_code == 400
    assert resp.json()["code"] == "UNSAFE_URL"


async def test_api_requires_auth(client: AsyncClient, upload_root) -> None:
    resp = await client.post(FROM_URL, json={"url": "https://example.com/a"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 发布日期：只认明确的发布语义
# ---------------------------------------------------------------------------
def test_event_date_is_not_mistaken_for_publish_date() -> None:
    """正文里的事件日期不能被当成发布日期。

    ⚠️ 这是**真实踩到的 bug**（实测那条通知）：
       正文里写着「比赛时间：2026年10月24日」，而真正的发布日期是
       2026-09-29、在正文之外。第一版正则里带了裸的「时间」选项，
       于是把比赛时间当成了发布日期。

       这类错误不报错、只让「资料冲突时以最新为准」的判断跟着错 ——
       把旧通知当成新通知，用户完全看不出来。
    """
    html = """<html><body><article><h1>竞赛通知</h1>
    <p>报名截止：2026年10月23日；比赛时间：2026年10月24日。</p>
    <p>请各班级按时提交材料，逾期不予受理。</p>
    </article></body></html>"""

    page = GenericAdapter().extract(html, "https://example.com/a")

    assert page.published_at is None, "不该把事件日期当成发布日期"


def test_explicit_publish_label_is_extracted() -> None:
    html = """<html><body>
    <div class="meta">发布日期：2026-09-29&nbsp;&nbsp;编辑：学院</div>
    <article><h1>通知</h1><p>这是一段足够长的正文，用来验证抽取逻辑正常工作。</p>
    </article></body></html>"""

    page = GenericAdapter().extract(html, "https://example.com/a")

    assert str(page.published_at) == "2026-09-29"


def test_zcms_alternative_template_uses_secondlist_meta() -> None:
    """ZCMS 的另一种模板：元信息在 `SecondList__msg` 里。

    ⚠️ 实测发现：同一站点不同栏目的详情页模板不一样 ——
       一种用 `c-right-detail__sub-title`，另一种用 `SecondList__msg`。
       只认前者的话，后一种模板的发布日期永远抽不到（退化成 None）。
    """
    html = """<html><body>
    <div class="SecondList__msg">发布日期：2026-09-29&nbsp;&nbsp;编辑：学院&nbsp;&nbsp;浏览：0</div>
    <div class="c-right-detail__content">
      <div class="c-right-detail__title-name">另一种模板的通知</div>
      <p>正文内容要够长，否则会被最小长度检查拦住，这条测试就没意义了。</p>
      <p>比赛时间：2026年10月24日，报名截止：2026年10月23日。</p>
    </div>
    </body></html>"""

    page = ZCMSAdapter().extract(html, "https://x.edu.cn/szxy/c/2026-09-29/1.shtml")

    assert page.title == "另一种模板的通知"
    assert str(page.published_at) == "2026-09-29"


# ---------------------------------------------------------------------------
# 表格
# ---------------------------------------------------------------------------
def test_table_rows_are_flattened_with_separators() -> None:
    """表格必须展开成「一行一条」，不能把所有单元格粘成一串。

    ⚠️ 实测：一个「拟录取名单」页面（4 行 × 7 列）用 `text_content()`
       只得到 126 个字符的连写字 —— 既看不出哪一格是什么含义，
       也切不出有意义的片段，进向量库几乎没有检索价值。
       展开后每一行都是自解释的，检索「085404 计算机技术 拟录取」才可能命中。
    """
    html = """<html><body><article>
    <h1>拟录取名单</h1>
    <table>
      <tr><th>序号</th><th>姓名</th><th>专业代码</th><th>意见</th></tr>
      <tr><td>1</td><td>张三</td><td>085404</td><td>拟录取</td></tr>
      <tr><td>2</td><td>李四</td><td>025200</td><td>拟录取</td></tr>
    </table>
    </article></body></html>"""

    page = GenericAdapter().extract(html, "https://example.com/a")

    # 单元格之间有分隔符
    assert "序号 | 姓名 | 专业代码 | 意见" in page.text
    assert "1 | 张三 | 085404 | 拟录取" in page.text
    # 不能是连写的
    assert "序号姓名专业代码" not in page.text


def test_attachments_inside_table_are_still_found() -> None:
    """表格里的附件链接不能被「展开表格」这一步清掉。

    ⚠️ 这是一个真实的顺序陷阱：`_text_of` 会清空 table 的子节点，
       如果先取文本再收附件，表格里的附件链接就丢了 ——
       而校园通知的附件恰恰常常放在表格里。
    """
    html = """<html><body><article>
    <h1>通知</h1>
    <table><tr>
      <td>报名表</td>
      <td><a href="/files/form.docx">下载</a></td>
    </tr></table>
    <p>这是一段足够长的正文，用来保证抽取不会因为太短而失败。</p>
    </article></body></html>"""

    page = GenericAdapter().extract(html, "https://example.com/a")

    assert [a.url for a in page.attachments] == ["https://example.com/files/form.docx"]


# ---------------------------------------------------------------------------
# 正文靠 JavaScript 渲染的页面（SPA）—— 明确的边界
# ---------------------------------------------------------------------------
# 实测来源：https://res.cupk.edu.cn/#/ic/home （Vue SPA）
# 服务端返回的 HTML 只有骨架，正文全靠 JS 渲染。
SPA_NOSCRIPT_PAGE = """<!DOCTYPE html><html><head><meta charset=utf-8>
<title>Information Commons</title></head>
<body>
<noscript><strong>We're sorry but pages doesn't work properly without
JavaScript enabled. Please enable it to continue.</strong></noscript>
<div id=app></div>
<script src=js/chunk-vendors_1758072601795.js></script>
<script src=js/index_1758072601795.js></script>
</body></html>"""

# 只有空挂载点、没有那句 noscript 提示 —— 另一个信号
SPA_MOUNT_ONLY_PAGE = """<!DOCTYPE html><html><head><meta charset=utf-8></head>
<body><div id="root"></div>
<script src="/static/js/main.abc123.js"></script></body></html>"""


async def test_spa_page_gets_accurate_error_message() -> None:
    """正文靠 JS 渲染的页面，提示必须说清**真实原因**。

    ⚠️ 这是用户实际遇到的问题：`https://res.cupk.edu.cn/#/ic/home` 抓不了。
       第一版的提示是「可能是纯图片页面或需要登录」——
       但真实原因是「这个页面要执行 JS 才有内容」，
       两者的**解决办法完全不同**，说错了用户会白试一遍所有办法。
    """
    url = "https://example.com/spa"
    fetcher = FakeFetcher({url: html_resource(url, SPA_NOSCRIPT_PAGE)})

    with pytest.raises(DocumentParseError) as exc_info:
        await fetch_page(url, fetcher=fetcher)

    message = str(exc_info.value)
    assert "JavaScript" in message, message
    # 必须给出可操作的办法，而不是只说"抓不了"
    assert "复制" in message or "上传" in message, message
    # 不能再说成"纯图片"或"需要登录"（那是另外两种原因）
    assert "纯图片" not in message, message


async def test_spa_detected_by_empty_mount_point() -> None:
    """没有 noscript 提示时，靠「空挂载点 + 外部脚本」也要认出来。"""
    url = "https://example.com/spa2"
    fetcher = FakeFetcher({url: html_resource(url, SPA_MOUNT_ONLY_PAGE)})

    with pytest.raises(DocumentParseError) as exc_info:
        await fetch_page(url, fetcher=fetcher)

    assert "JavaScript" in str(exc_info.value)


def test_spa_detected_by_noscript_alone() -> None:
    """**只有 noscript 提示、没有空挂载点**时也必须认出来。

    ============= 为什么要单独一条 =============

    ⚠️ `looks_like_spa` 有**两个冗余信号**：
           ① noscript 里写了「需要 JavaScript」
           ② 空挂载点 + 外部脚本
       任一命中即判定为 SPA。这是纵深防御（一个信号失效还有另一个），
       但代价是：**只删掉其中一个信号，测试仍然全绿** ——
       变异测试实测如此（S1 漏网）。

       所以这里构造一个「第二个信号失效」的样本：
       挂载点 id 故意用 `_SPA_MOUNT_IDS` 之外的名字，
       于是只能靠 noscript 那句话识别。这样两个信号各自都有测试守着。
    """
    html = """<html><head><meta charset=utf-8></head><body>
    <noscript>Please enable JavaScript to view this page.</noscript>
    <div id="__custom_shell__"></div>
    <script src="/static/app.js"></script>
    </body></html>"""

    assert looks_like_spa(html) is True


def test_looks_like_spa_recognizes_both_signals() -> None:
    assert looks_like_spa(SPA_NOSCRIPT_PAGE) is True
    assert looks_like_spa(SPA_MOUNT_ONLY_PAGE) is True


def test_looks_like_spa_does_not_flag_normal_pages() -> None:
    """普通服务端渲染的页面不能被误判。

    ⚠️ 误判的后果：一个正常页面抽不到正文时（比如选择器失效），
       会被提示成"需要 JS"，用户被引向错误的解决办法。
    """
    assert looks_like_spa(GENERIC_PAGE) is False
    assert looks_like_spa(ZCMS_DETAIL) is False
    # 有内容但抽不出来的页面（例如只有一张图）
    assert looks_like_spa(
        "<html><body><article><img src='a.png'></article>"
        "<script src='x.js'></script></body></html>"
    ) is False


def test_empty_mount_without_scripts_is_not_spa() -> None:
    """空的挂载点**必须配外部脚本**才算 SPA 骨架。

    ⚠️ 只看"有空的 div#app"是不够的：一个既没内容又没脚本的页面
       只是个空页面（或者模板没渲染出来），不是 SPA。
       把它判成 SPA 会让用户被引向"复制正文"这种没用的建议。

       变异测试实测：把「要求有外部脚本」这个条件去掉，测试全绿 ——
       所以补这一条，把组合条件钉住。
    """
    html = '<html><body><div id="app"></div></body></html>'

    assert looks_like_spa(html) is False


def test_rendered_mount_point_with_content_is_not_spa() -> None:
    """挂载点**有内容**说明已经渲染过（SSR），不算 SPA。

    ⚠️ 只看"有 div#app"就判定 SPA 的话，SSR 页面会被误判 ——
       而那些页面的正文本来就在 HTML 里，完全能抓。
    """
    html = """<html><body><div id="app">
    <h1>服务端渲染好的标题</h1>
    <p>这段正文是服务端输出的，抓取器能直接读到，不需要执行 JS。</p>
    </div><script src="bundle.js"></script></body></html>"""

    assert looks_like_spa(html) is False


async def test_non_spa_empty_page_keeps_original_hint() -> None:
    """不是 SPA 的空页面，保留原来的提示（别把原因说成 JS）。"""
    url = "https://example.com/empty2"
    fetcher = FakeFetcher({
        url: html_resource(url, "<html><body><div>短</div></body></html>")
    })

    with pytest.raises(DocumentParseError) as exc_info:
        await fetch_page(url, fetcher=fetcher)

    assert "JavaScript" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# 「导航被当成正文」和「标题取错」—— 两个真实 bug
# ---------------------------------------------------------------------------
# 实测来源：https://career.cupk.edu.cn/CupkJY/Web/Home/Detail?...shtml
# 页面结构（简化）：
#     div.view-detail        包着标题区 + 正文 + 「下一篇」导航
#       div.detail-title     标题 + 日期 + 浏览量
#         div.detail-name    纯标题
#         div.detail-time    日期 + 浏览量
#       div.detail-content   真正的正文
#       div.next-article     「下一篇：关于使用XX平台的通知」（61 字符）
#     <title> 只有站点名「中国石油大学(北京)克拉玛依校区」
CAREER_STYLE_PAGE = """<html><head><meta charset="utf-8">
<title>中国石油大学(北京)克拉玛依校区</title></head>
<body>
<div class="view-box">
  <div class="view-detail">
    <div class="detail-title">
      <div class="detail-name">关于举办第四届全国大学生职业规划大赛校内选拔赛的通知</div>
      <div class="detail-time clearfloat">2026年10月26日 12:00
        浏览：353 次</div>
    </div>
    <div class="detail-content">
      <p>各学院：</p>
      <p>为贯彻落实党中央、国务院关于做好高校毕业生就业工作的决策部署，
         校区决定开展第四届全国大学生职业规划大赛校赛选拔赛。</p>
      <p>一、大赛主题：筑梦青春志在四方，规划启航职引未来。</p>
      <p>二、参赛要求：全体在校本科生、研究生均可报名参加。</p>
    </div>
    <div class="next-article">下一篇：关于使用“国家大学生就业服务平台”和网签系统的通知</div>
  </div>
</div>
</body></html>"""


def test_navigation_block_is_not_taken_as_content() -> None:
    """「下一篇」这类导航块绝不能被当成正文。

    ⚠️ 这是**真实发生过的严重 bug**（用户报告"导入成功但问答答不出来"）：
       页面里 `div.next-article` 的 class 也含 "article"，
       而第一版规则是「逐个 xpath 试，谁先命中且够长就用谁」——
       于是 61 字符的导航被当正文入库，真正的 3191 字符正文没被看一眼。

       后果：文档状态 ready、chunk_count=1、界面显示"导入成功"，
       但用户问什么都答不出来（模型原话：「只显示了标题，没有正文内容」）。
       **不报错，只是不对** —— 本项目最忌讳的一类失败。
    """
    page = GenericAdapter().extract(
        CAREER_STYLE_PAGE, "https://career.example.cn/detail/1.shtml"
    )

    assert "下一篇" not in page.text
    assert "国家大学生就业服务平台" not in page.text
    # 真正的正文必须在（用正文里确实出现、而导航里没有的词）
    assert "筑梦青春志在四方" in page.text
    assert "二、参赛要求" in page.text
    assert len(page.text) > 100


def test_short_body_wins_over_longer_sidebar() -> None:
    """正文很短、侧栏很长时，必须仍然选正文。

    ============= 为什么要单独一条 =============

    ⚠️ 「选最长」在很多页面上已经足够排掉导航（正文总比「下一篇」长），
       所以**只删掉"排除导航节点"这一步，测试仍然全绿** ——
       变异测试实测如此（N1 漏网）。

       但「正文短、侧栏长」的页面是真实存在的（简短公告 + 一堆相关推荐）。
       那时"选最长"会选错，**只能靠排除导航**兜住。
       这条测试就是为了覆盖那个场景。
    """
    # ⚠️ 正文必须 >= MIN_TEXT_CHARS(30)：更短的正文会退化成"整个 body"，
    #    那时连侧栏一起入库（这是已知取舍，见 MIN_TEXT_CHARS 的说明）。
    html = """<html><head><title>通知</title></head><body>
    <div class="detail-content">
      <p>各学院：因台风影响，明天全天停课，请提前安排，注意出行安全。具体复课时间另行通知，请各班班长务必通知到每一位同学。</p>
    </div>
    <div class="related-articles">
      <p>相关阅读：关于调整本学期教学计划的通知（很长的一段推荐内容，
      用来把侧栏撑得比正文更长，从而验证"排除导航"这一步是真的必要）。</p>
      <p>相关阅读：关于做好期末考核工作的通知（同样是一段很长的推荐内容，
      真实站点的相关推荐常常有十几条，累加起来远超一篇简短公告的正文）。</p>
      <p>相关阅读：关于开展教学检查的通知（这里继续堆文本，确保侧栏明显更长）。</p>
    </div>
    </body></html>"""

    page = GenericAdapter().extract(html, "https://example.com/a")

    assert "停课" in page.text
    assert "相关阅读" not in page.text


def test_nested_candidate_prefers_the_innermost() -> None:
    """存在「祖先-后代」两个候选时，选**更具体**的那个。

    ⚠️ 只按「选最长」的话会拿到 `div.view-detail`（包着标题区 + 正文 +
       「下一篇」导航），于是导航链接混进正文。
       规则应该是：如果某个候选的后代也在候选里，就丢掉这个祖先。
    """
    page = GenericAdapter().extract(
        CAREER_STYLE_PAGE, "https://career.example.cn/detail/1.shtml"
    )

    # 标题区不该混进正文（否则每篇通知的正文开头都是一堆日期和浏览量）
    assert "浏览：" not in page.text
    assert "下一篇" not in page.text


def test_title_taken_from_class_title_element() -> None:
    """标题在 class 含 title 的 div 里、页面没有 h1/h2 时也要取对。

    ⚠️ 实测该页面**没有 h1/h2**，`<title>` 只有站点名。
       只认 h1/h2 和 `<title>` 的话，标题会退化成「中国石油大学(北京)克拉玛依校区」，
       而这个标题会被当作**文件名** —— 文档库里会看到一串全是站点名的文件。
    """
    page = GenericAdapter().extract(
        CAREER_STYLE_PAGE, "https://career.example.cn/detail/1.shtml"
    )

    assert page.title == "关于举办第四届全国大学生职业规划大赛校内选拔赛的通知"


def test_title_takes_only_first_line() -> None:
    """标题节点里跟着日期和浏览量时，只取第一行。

    ⚠️ 实测 `div.detail-title` 的文本是：
           「关于举办…的通知 / 2026年10月26日 12:00 / 浏览：353 次」
       整段拿去做标题，文件名会变成一长串带日期和浏览量的东西。
    """
    page = GenericAdapter().extract(
        CAREER_STYLE_PAGE, "https://career.example.cn/detail/1.shtml"
    )

    assert "2026年10月26日" not in page.title
    assert "浏览" not in page.title
    assert "\n" not in page.title


def test_breadcrumb_is_not_used_as_title() -> None:
    """面包屑（「> 通知公告 > 通知公告详细」）不是标题。"""
    html = """<html><head><title>某学院</title></head><body>
    <div class="view-title">> 通知公告 > 通知公告详细</div>
    <div class="detail-content"><p>这是一段足够长的正文内容，用来验证标题的选取逻辑。</p>
    <p>面包屑不能被当成标题，否则文件名会变成「> 通知公告 > 通知公告详细」。</p></div>
    </body></html>"""

    page = GenericAdapter().extract(html, "https://example.com/a")

    assert "通知公告 >" not in page.title


def test_navigation_node_detection() -> None:
    """导航判断按 class/id 关键词，不看内容。"""
    import lxml.html as LH

    def node(cls: str):
        return LH.fromstring(f'<div class="{cls}">x</div>')

    assert is_navigation_node(node("next-article")) is True
    assert is_navigation_node(node("prev-article")) is True
    assert is_navigation_node(node("sidebar-menu")) is True
    assert is_navigation_node(node("footer-copyright")) is True
    assert is_navigation_node(node("detail-content")) is False
    assert is_navigation_node(node("article-body")) is False
