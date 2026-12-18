"""网址抓取：把「一条网页通知」变成「一份可入库的文本」。

============= 这个模块在整个系统里的位置 =============

    URL ──抓取──> HTML ──抽取──> 标题 + 正文 + 附件链接
                                      │
                                      ▼
                          写成 .md 文件 + Document 记录
                                      │
                                      ▼
                        现有 pipeline（解析→切分→向量化）

⚠️ **关键设计：抓到的东西一律落成文件，再走现有 pipeline。**

    为什么不直接把文本塞进向量库：
        那会造出第二条入库路径 —— 切分参数、文本清洗、稀疏向量编码
        全都要复制一遍。两条路径必然漂移，而漂移的表现是
        「上传的文件搜得到、网址抓的搜不到」，不报错。
        （项目已经因为「同一逻辑两处实现」吃过两次亏。）

    落成文件之后：`process_document` 一行不用改，retry / reindex 也照常可用。

============= 为什么用「适配器」而不是写死选择器 =============

实测那个高校站点用的是 ZCMS（URL 里能看到 `/zcms/catalog/...`），
国内相当一批高校/政府站点用同一套模板。所以：

    SiteAdapter  = 一个接口：supports(url) + extract(html, url)
    ZCMSAdapter  = 按 CMS 的 DOM 结构精确抽取
    GenericAdapter = 兜底：按「哪块文本最多」猜正文

新增一个站点 = 加一个适配器文件，不动主流程。

============= ⚠️ 安全：必须防 SSRF =============

这个接口让**用户**指定一个 URL 让**服务器**去请求。不设防的话：

    http://127.0.0.1:8000/api/v1/admin/users   -> 打自己的内网接口
    http://169.254.169.254/latest/meta-data/   -> 云厂商元数据（能拿到临时凭据）
    http://192.168.1.1/                        -> 内网设备

所以 `assert_url_is_safe()` 会解析域名并**拒绝私有/回环/链路本地地址**。
这是本模块最容易漏、后果最严重的一处，见该函数的说明。
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol
from urllib.parse import urljoin, urlparse

import lxml.html

from app.core.config import settings
from app.core.exceptions import AppError, DocumentParseError, FetchError, UnsafeUrlError
from app.core.logging import get_logger
from app.rag.parsers import clean_text

logger = get_logger(__name__)

# 附件扩展名 —— 与上传白名单保持一致。
# ⚠️ 用 settings.ALLOWED_EXTENSIONS 而不是另写一份：两处不一致的话，
#    抓下来的附件可能通不过上传校验，表现为「附件下载了但入库失败」。
ATTACHMENT_EXTENSIONS = tuple(
    ext for ext in settings.ALLOWED_EXTENSIONS
) or (".pdf", ".docx", ".txt", ".md")

# 抽取出的正文短于这个长度，就认为「没抽到东西」。
# 太短的正文进向量库没有意义，而且多半意味着选择器失效了 ——
# 静默入库的话，用户会得到一条「处理成功但永远检索不到」的记录。
MIN_TEXT_CHARS = 30

# ===========================================================================
# 「正文由 JavaScript 渲染」的页面（SPA）
# ===========================================================================
# ⚠️ 这是本模块**明确的边界**：抓取器只发一个 HTTP 请求、拿回服务端返回的
#    HTML，**不执行 JavaScript**。所以下面这类页面抓不到正文：
#
#        https://res.cupk.edu.cn/#/ic/home    （Vue SPA，实测）
#
#    服务端返回的 HTML 只有骨架：
#        <body><noscript>…without JavaScript enabled…</noscript>
#              <div id=app></div><script src=js/chunk-vendors….js></script>
#        </body>
#    正文全部由 JS 在浏览器里渲染出来。
#
# ⚠️ 为什么不引入无头浏览器（Playwright / Selenium）：
#    那要装浏览器内核（几百 MB）、在服务器上跑 Chromium、处理沙箱与资源占用，
#    是另一个量级的运维负担 —— 和项目一贯的取舍（D2：先跑通、不做边际收益低的事）
#    冲突。**更好的做法是把边界说清楚**，让用户知道该怎么办。
#
#    真要支持，正确的路径是"该站点提供一个数据接口"或"用户粘贴正文"，
#    而不是让抓取器去模拟浏览器。
_SPA_HINT = re.compile(
    r"(?:without\s+JavaScript|enable\s+JavaScript|requires?\s+JavaScript"
    r"|需要(?:启用|开启|支持)\s*JavaScript"
    r"|请(?:启用|开启)\s*(?:浏览器的?\s*)?JavaScript)",
    re.IGNORECASE,
)

# SPA 的典型挂载点 id（Vue / React / Next.js 等）
_SPA_MOUNT_IDS = ("app", "root", "__next", "__nuxt", "main")


def looks_like_spa(html: str) -> bool:
    """判断页面是不是「正文靠 JavaScript 渲染」的单页应用。

    ============= 为什么需要这个判断 =============

    不判断的话，用户得到的提示是「可能是纯图片页面或需要登录」——
    而真实原因是「这个页面要执行 JS 才有内容」。两者的**解决办法完全不同**：

        纯图片页面      -> 只能 OCR 或换来源（本项目不支持）
        需要登录        -> 用户换个可公开访问的链接
        需要 JS 渲染    -> 用户复制正文导入，或直接上传页面里的附件

    提示说错了，用户会白试一遍所有办法。

    ============= 两个判断信号 =============

    ① `<noscript>` 里明确写了「需要 JavaScript」
       这是最直接的信号 —— Vue CLI / Create React App 默认就会生成这句。

    ② 挂载点为空 + 有外部脚本
       即 `<div id="app"></div>`（没有任何子节点）配上一堆 `<script src=…>`。
       这是 SPA 骨架的典型形态。

    ⚠️ 只用来**改进错误提示**，不参与"要不要入库"的判断 ——
       如果页面是 SSR（服务端渲染），正文本来就有，正常入库即可。
       所以这个函数只在「抽不到正文」之后才被调用。
    """
    if _SPA_HINT.search(html or ""):
        return True

    try:
        doc = lxml.html.fromstring(html or "")
    except Exception:  # noqa: BLE001
        return False

    has_external_script = bool(doc.xpath("//script[@src]"))
    if not has_external_script:
        return False

    for mount_id in _SPA_MOUNT_IDS:
        nodes = doc.xpath(f"//*[@id='{mount_id}']")
        if not nodes:
            continue
        node = nodes[0]
        # 挂载点必须**空**才算证据：有内容的 div#app 说明已经渲染过了
        if not (node.text_content() or "").strip() and len(node) == 0:
            return True

    return False

# 站点模板报错文本的清理。
#
# ⚠️ 实测来源：目标站点的每个页面顶部都带一句
#     「header.template.html 第67行发生错误: 未指定栏目或指定的栏目不存在」
#   这是站点自己的模板 bug，会原样混进正文。不清的话它会被向量化，
#   然后任何包含「栏目」「模板」的查询都可能命中它。
_TEMPLATE_ERROR = re.compile(
    r"[\w.\-]+\.(?:html|htm|jsp|aspx?)\s*第\s*\d+\s*行发生错误[:：][^\n]*"
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FetchedResource:
    """一次 HTTP 抓取的结果（原始字节 + 内容类型）。"""

    url: str
    content: bytes
    content_type: str


@dataclass(frozen=True)
class Attachment:
    """正文里指向的一个附件。"""

    url: str
    filename: str


@dataclass(frozen=True)
class FetchedPage:
    """抽取好的一页通知。

    `text` 已经过 `clean_text`（CJK 兼容字符、控制字符、伪空格都清过）。
    """

    url: str
    title: str
    text: str
    # 发布日期。**可能为 None** —— 抽不到就不猜。
    #
    # ⚠️ 为什么宁可为 None 也不猜：日期猜错会静默影响「以最新为准」的判断，
    #    把旧通知当成新通知。留空至少是诚实的。
    published_at: date | None = None
    publisher: str | None = None
    attachments: list[Attachment] = field(default_factory=list)


# ---------------------------------------------------------------------------
# HTTP 抓取（可注入，测试不碰网络）
# ---------------------------------------------------------------------------
class Fetcher(Protocol):
    async def get(self, url: str) -> FetchedResource: ...


class HttpxFetcher:
    """用 httpx 抓取，带大小上限与超时。

    ⚠️ `trust_env=False`：本机启用了系统代理，而 httpx 会读它 ——
       实测「curl 能通、httpx 返回 502」正是这个原因
       （见 PROJECT_NOTES 的「两个本机特有的坑」）。
       这里显式关掉，行为才可预测。
    """

    def __init__(
        self,
        *,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.timeout = timeout or settings.INGEST_HTTP_TIMEOUT_SECONDS
        self.max_bytes = max_bytes or settings.INGEST_MAX_BYTES

    async def get(self, url: str) -> FetchedResource:
        import httpx

        assert_url_is_safe(url)
        try:
            async with httpx.AsyncClient(
                trust_env=False,
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": settings.INGEST_USER_AGENT},
            ) as client:
                resp = await client.get(url)
        except AppError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise FetchError(f"抓取失败：{type(exc).__name__}: {exc}") from exc

        if resp.status_code >= 400:
            raise FetchError(f"抓取失败：目标返回 HTTP {resp.status_code}")

        content = resp.content
        if len(content) > self.max_bytes:
            raise FetchError(
                f"目标内容过大（{len(content)} 字节，上限 {self.max_bytes}）"
            )
        return FetchedResource(
            url=str(resp.url),
            content=content,
            content_type=resp.headers.get("content-type", ""),
        )


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
# ⚠️ `FetchError` / `UnsafeUrlError` 定义在 core/exceptions.py，不在这里。
#    原因：core/error_handlers.py 要把它们登记到 HTTP 状态码映射表，
#    如果异常定义在 rag/ 里，就变成 core -> rag 的反向依赖。
#    （项目既有约定：业务异常统一在 core/exceptions.py，见该文件顶部。）


# ---------------------------------------------------------------------------
# SSRF 防护
# ---------------------------------------------------------------------------
def assert_url_is_safe(url: str) -> None:
    """拒绝明显不该被服务器请求的 URL。

    ============= 为什么这个函数必须存在 =============

    「用户给 URL、服务器去请求」是 SSRF 的教科书场景。不设防的话，
    用户可以借我们的服务器访问：

        http://127.0.0.1:3306/          内网服务端口探测
        http://169.254.169.254/...      云元数据（可换到临时凭据）
        http://10.0.0.5/admin           内网后台

    而我们的服务通常跑在能访问这些地址的位置上。

    ============= 为什么解析 DNS 而不是只匹配字符串 =============

    只挡 `127.0.0.1` 这样的字面量是不够的：
        · `http://localhost/`
        · `http://127.1/`（省略写法）
        · 把域名解析到 127.0.0.1 的 DNS 记录
    所以这里先解析出**所有** A/AAAA 记录，逐个判断是否属于私有网段。

    ⚠️ 这仍有残余风险（DNS rebinding：解析时是公网、请求时变内网）。
       彻底防住需要在建立连接后校验对端 IP。当前实现的取舍是：
       **挡住绝大多数误用与低成本的攻击**，并在文档里写明这个边界。
       真要严格，应该走独立的出网代理 + 白名单。
    """
    parsed = urlparse((url or "").strip())

    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError("只支持 http/https 网址")

    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("网址缺少主机名")

    # 端口也要限制：只允许默认端口与常见 web 端口，
    # 避免被当成内网端口扫描器（`http://host:6379/`）。
    if parsed.port is not None and parsed.port not in (80, 443, 8080, 8443):
        raise UnsafeUrlError("只支持 80/443/8080/8443 端口")

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise UnsafeUrlError(f"无法解析域名：{host}") from exc

    # ⚠️ **失败即拒绝**（fail closed）：解析结果为空，说明我们无法确认
    #    这个地址是安全的 —— 此时必须拒绝，不能"没查到问题就放行"。
    #
    #    实测：某些环境下 getaddrinfo 会返回**空列表而不抛异常**，
    #    照原样往下走的话循环一次都不跑 —— 等于**完全没有校验**。
    #    这个问题是 SSRF 测试在全量运行时间歇性失败才暴露出来的
    #    （单独跑那个文件时永远通过）。
    if not infos:
        raise UnsafeUrlError(f"无法解析域名：{host}")

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise UnsafeUrlError(f"该网址指向内网地址，不允许抓取：{host}")


# ---------------------------------------------------------------------------
# 抽取
# ---------------------------------------------------------------------------
# 需要整块丢弃的标签
_DROP_TAGS = ("script", "style", "noscript", "iframe", "nav", "header", "footer")

# ===========================================================================
# 「导航性质」的 class / id 关键词
# ===========================================================================
# ⚠️ 为什么必须有这个：实测一个就业网的通知页，正文字段叫 `detail-content`
#    （3191 字符），而页面底部还有一个 `next-article`（61 字符，内容是
#    「下一篇：关于使用XX平台的通知」）。
#
#    原来的启发式规则是 `contains(@class,'article')` —— `next-article`
#    也含 "article"，于是**先命中就返回**，把 61 字符的导航当成正文入库了。
#
#    后果极其隐蔽：文档状态 ready、chunk_count=1、界面显示"导入成功"，
#    但用户问什么都答不出来（模型原话：「只显示了标题，没有正文内容」）。
#    这是本项目最忌讳的一类失败 —— **不报错，只是不对**。
_NAV_CLASS_HINTS = (
    "next", "prev", "nav", "breadcrumb", "crumb", "sidebar", "aside",
    "related", "recommend", "pagination", "pager", "page-nav", "footer",
    "copyright", "share", "comment", "toolbar", "menu", "list", "ranking",
    "hot", "tags", "search",
)

# 面包屑的特征：含 `>` 或 `»` 这类层级分隔符
_BREADCRUMB = re.compile(r"[>»›]|首页\s*[:：]|当前位置")

# 「2026年10月26日 12:00」「浏览：353 次」这类**不是标题**，是元信息。
#
# ⚠️ 实测：`div.detail-title` 的第一行是标题，第二行是「2026年10月26日 12:00」，
#    第三行是「浏览：353 次」。取第一行能拿到标题，但某些站点的第一行
#    恰好是日期 —— 所以还要显式排除这种纯元信息。
_TITLE_NOISE = re.compile(
    r"^\s*(?:"
    r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*(?:\d{1,2}:\d{2})?"
    r"|(?:浏览|点击|阅读|访问)\s*[:：]?\s*\d+\s*次?"
    r")\s*$"
)

# 导航文案（用来在做不到精确排除时兜底判断）
_NAV_TEXT_HINTS = re.compile(
    r"^(?:上一篇|下一篇|返回(?:列表|首页|上一页)|相关阅读|推荐阅读|打印本页|关闭窗口)"
)


def _node_marks(node) -> str:
    """把节点的 class + id 拼成一个小写串，用于关键词匹配。"""
    return f"{node.get('class') or ''} {node.get('id') or ''}".lower()


def is_navigation_node(node) -> bool:
    """判断一个节点是不是导航/侧栏/页脚这类**非正文**区域。

    ⚠️ 只按 class/id 判断，不看内容 —— 因为调用它的地方要先用它**筛掉**
       候选，那时还没算文本长度。
    """
    marks = _node_marks(node)
    if not marks.strip():
        return False
    return any(hint in marks for hint in _NAV_CLASS_HINTS)


# 标题里常见的站点后缀分隔符
_TITLE_SEP = re.compile(r"\s*[-_|｜—–]\s*")

# 「发布日期：2026-10-22」这类。
#
# ⚠️ 这里踩过一个很典型的坑：第一版的正则里带了一个裸的 `时间` 选项，
#    结果在真实通知上把正文里的
#        「比赛时间：2026年10月24日」
#    当成了发布日期 —— 实测那条通知真正的发布日期是 2026-09-29。
#
#    这类错误**极其危险**：日期错了不会报错，只会让「资料冲突时以最新为准」
#    的判断跟着错，把旧通知当成新通知。所以这里只认**明确的发布语义**，
#    宁可抽不到（返回 None），也不猜。
_PUBLISHED = re.compile(
    r"(?:发布日期|发布时间|发表时间|发布于|发稿时间|信息发布时间)"
    r"\s*[:：]?\s*"
    r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})"
)

# 只有「带发布语义」的日期才算数。单独的 `_DATE_ONLY` **不用**来自动推断 ——
# 正文里的日期几乎都是事件日期（报名截止、比赛时间），不是发布日期。
_DATE_ONLY = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")


def _decode(html: bytes | str, content_type: str) -> str:
    """把网页字节解成 str，尊重页面自己声明的编码。

    ⚠️ 不能一律按 utf-8 解：国内不少站点仍是 GBK/GB2312，
       按 utf-8 解会得到满屏 `锟斤拷` —— 而且**不报错**，
       只是入库的内容全是乱码，检索永远查不到。
    """
    if isinstance(html, str):
        return html

    # 1) 响应头里的 charset 优先（服务器最清楚）
    m = re.search(r"charset=([\w\-]+)", content_type or "", re.I)
    declared = m.group(1) if m else None

    # 2) 退回到页面里的 <meta charset>
    if declared is None:
        head = html[:4096].decode("ascii", errors="ignore")
        m = re.search(r"charset\s*=\s*[\"']?([\w\-]+)", head, re.I)
        declared = m.group(1) if m else None

    for encoding in filter(None, (declared, "utf-8", "gbk")):
        try:
            return html.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue

    # 都失败时用替换字符兜底：宁可有个别乱码，也不要整页抓取失败。
    return html.decode("utf-8", errors="replace")


def _text_of(node) -> str:
    """取节点文本，并**把表格展开成一行一条**。

    ============= 为什么必须特殊处理表格 =============

    `text_content()` 会把所有单元格**首尾相连**地拼起来。实测一个
    「拟录取名单」页面（4 行 × 7 列），正文只剩 126 个字符：

        序号姓名申请专业代码申请专业名称总成绩推荐类型拟录取意见党思彤085404...

    这种文本进向量库几乎没有检索价值：既看不出哪一格是什么含义，
    也切不出有意义的片段。

    展开成 `序号 | 姓名 | 专业代码 | …` 之后，每一行都是自解释的，
    检索「085404 计算机技术 拟录取」才有可能命中。

    ⚠️ 这不是"把表格变成结构化数据"——那需要 xlsx 级别的处理，
       是另一件事。这里只做最低限度的事：**别把表格压成一行字**。

    ⚠️ 本函数会**改动传入的树**（清空 table 的子节点）。
       所以调用方必须先把附件链接收集完，再调用它 —— 否则表格里的
       附件链接会被一起清掉。两个适配器都遵守这个顺序。
    """
    for table in node.xpath(".//table"):
        lines: list[str] = []
        for tr in table.xpath(".//tr"):
            cells = [
                clean_text(td.text_content())
                for td in tr.xpath("./td|./th")
            ]
            if any(cells):
                lines.append(" | ".join(cells))
        # 把整张表替换成它的行文本
        table.text = "\n" + "\n".join(lines) + "\n"
        for child in list(table):
            table.remove(child)

    return clean_text(node.text_content())


def _pick_content_root(doc) -> object:
    """挑出正文所在的节点。

    ============= 为什么需要「猜」 =============

    通用适配器要面对任意站点，不可能为每个站写选择器。
    启发式规则是「**文字最多的那个候选块**」—— 导航栏、页脚、
    侧边栏的文字量远小于正文。

    ============= ⚠️ 两个必须记住的实现细节 =============

    **① 必须「先筛掉导航，再在所有候选里选最长」，不能「先命中就返回」。**

       实测一个就业网的通知页（career.cupk.edu.cn），页面上有：
           div.next-article     61 字符   ←「下一篇：关于使用XX平台的通知」
           div.detail-content  3191 字符  ← 真正的正文

       第一版是逐个 xpath 试，谁先命中且够长就用谁 ——
       `contains(@class,'article')` 先命中了 `next-article`，
       于是把 61 字符的导航当正文入库了。

       后果：文档 ready、chunk_count=1、界面「导入成功」，
       但用户问什么都答不出来（模型原话：「只显示了标题，没有正文内容」）。
       **不报错，只是不对** —— 最难排查的一类。

    **② 候选要排除导航性质的 class/id（next / prev / nav / sidebar …）。**

       光靠"选最长"还不够：有些页面的侧栏或相关推荐比正文还长
       （比如一个列表页）。排除导航能挡掉大部分误选。

    ⚠️ 这条规则在「正文很短、侧边栏很长」的页面上仍会选错。
       适配器机制就是为这种情况准备的：给该站点写一个精确的选择器。
    """
    candidates: list = []
    for xpath in (
        "//article",
        "//*[contains(@class,'article')]",
        "//*[contains(@class,'content')]",
        "//*[contains(@class,'detail')]",
        "//*[contains(@id,'content')]",
    ):
        candidates.extend(doc.xpath(xpath))

    # 去重（同一个节点可能被多个 xpath 命中）并排除导航
    seen: set[int] = set()
    usable = []
    for node in candidates:
        key = id(node)
        if key in seen:
            continue
        seen.add(key)
        if is_navigation_node(node):
            continue
        usable.append(node)

    if usable:
        # 只在「够长」的候选里挑，否则会把一个 26 字符的小标题块当成正文
        long_enough = [
            n for n in usable
            if len((n.text_content() or "").strip()) >= MIN_TEXT_CHARS
        ]
        if long_enough:
            # ============= 去掉「祖先」，留最具体的那个 =============
            #
            # ⚠️ 为什么不能直接选最长：实测那个就业网页面里
            #       div.view-detail     3801 字符  ← 包着标题区 + 正文 + 「下一篇」
            #       div.detail-content  3191 字符  ← 纯正文
            #    选最长会拿到 view-detail，于是「下一篇：关于使用XX平台的通知」
            #    这种**导航链接**也混进正文，成为检索噪声。
            #
            #    规则：如果某个候选的**后代也在候选里**，就丢掉这个祖先 ——
            #    后代总是更具体、更接近正文。
            keepers = []
            for node in long_enough:
                has_nested_candidate = any(
                    other is not node and node in other.iterancestors()
                    for other in long_enough
                )
                if not has_nested_candidate:
                    keepers.append(node)
            return max(keepers, key=lambda n: len(n.text_content() or ""))

    # 兜底：整个 body
    body = doc.find("body")
    return body if body is not None else doc


def _first_line(text: str) -> str:
    """取文本的第一个非空行。

    ⚠️ 标题节点里常常不止标题：实测 `div.detail-title` 里是
        「关于举办…的通知 / 2026年10月26日 12:00 / 浏览：353 次」，
       整段拿来做标题会让文件名变成一长串带日期的东西。
    """
    for line in (text or "").replace("\r", "\n").split("\n"):
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return ""


def _extract_title(doc, content_root) -> str:
    """取标题。

    ============= 优先级（从可靠到不可靠）=============

        ① 正文容器里的 h1 / h2
        ② 页面里 class/id 含 title 的元素
        ③ `<title>` 的**第一段**

    ⚠️ 第 ② 步里每个候选都要**只取第一行**：
       标题节点通常还包着日期、浏览量、编辑者，整段拿来当标题，
       文件名会变成「关于举办…的通知 2026年10月26日 12:00 浏览：353 次」。

    ⚠️ 为什么加第 ②：实测那个就业网的通知页**没有 h1/h2**，
       标题在一个 `div.detail-name`（class 含 "name"，不在 title 里）
       的父节点 `div.detail-title` 里，而 `<title>` 只有站点名
       （「中国石油大学(北京)克拉玛依校区」）。

    ⚠️ 为什么 `<title>` 取**第一段**而不是最长段：
       站点名可能比文章标题长（「中国石油大学(北京)克拉玛依校区」
       就有 16 个字）。取最长段会稳定地选错站点名。
       绝大多数站点把文章标题放在前面（`标题 - 站点名`）。
    """
    # ① 正文容器里的 h1 / h2
    for xpath in (".//h1", ".//h2"):
        nodes = content_root.xpath(xpath) if hasattr(content_root, "xpath") else []
        for n in nodes:
            t = clean_text(n.text_content())
            if t and len(t) >= 4:
                return t

    # ② class/id 含 title 的元素
    title_nodes = doc.xpath(
        "//*[contains(@class,'title') or contains(@id,'title')]"
    )
    best_candidate = ""
    for n in title_nodes:
        if is_navigation_node(n):
            continue
        # ⚠️ 只看第一行：后面常跟日期、浏览量
        candidate = _first_line(clean_text(n.text_content()))
        if not candidate or not (4 <= len(candidate) <= 200):
            continue
        # 面包屑（「> 通知公告 > 通知公告详细」）不是标题
        if _BREADCRUMB.search(candidate):
            continue
        # 导航文案（「下一篇」之类）不是标题
        if _NAV_TEXT_HINTS.search(candidate):
            continue
        # 纯日期/纯浏览量不是标题
        if _TITLE_NOISE.fullmatch(candidate):
            continue
        if len(candidate) > len(best_candidate):
            best_candidate = candidate
    if best_candidate:
        return best_candidate

    # ③ `<title>` 的第一段
    title_nodes = doc.xpath("//title")
    if title_nodes:
        raw = (title_nodes[0].text_content() or "").strip()
        parts = [p.strip() for p in _TITLE_SEP.split(raw) if p.strip()]
        if parts:
            return clean_text(parts[0])
    return ""


def _extract_published(text: str) -> date | None:
    """从文本里找**发布日期**。

    ⚠️ 只认带发布语义的标签（发布日期 / 发布时间 / 发布于 ……），
       并且只接受**绝对日期**。

       为什么不从正文里随便找一个日期：
           实测某条通知正文里全是事件日期（报名截止 2026-10-23、
           比赛时间 2026-10-24……），真正的发布日期 2026-09-29
           反而在正文之外。随便取一个日期会**静默地**把发布日期弄错，
           而「资料冲突时以最新为准」正是靠它判断的。

       抽不到就返回 None —— 留空是诚实的，猜错是危险的。
    """
    m = _PUBLISHED.search(text or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None  # 2026-13-45 这种畸形值，当作没抽到


def _extract_attachments(content_root, base_url: str) -> list[Attachment]:
    """收集正文里指向附件的链接。

    文件名优先用链接的 `title` 属性，其次用链接文字，最后才从 URL 猜 ——
    「从 URL 猜文件名」在本项目有前科（Sprint 2 把扩展名硬编码成 .txt）。
    """
    found: dict[str, Attachment] = {}
    nodes = content_root.xpath(".//a[@href]") if hasattr(content_root, "xpath") else []
    for a in nodes:
        href = (a.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "mailto:", "#")):
            continue
        absolute = urljoin(base_url, href)
        suffix = urlparse(absolute).path.lower()
        if not suffix.endswith(ATTACHMENT_EXTENSIONS):
            continue
        name = (
            (a.get("title") or "").strip()
            or (a.text_content() or "").strip()
            or absolute.rsplit("/", 1)[-1]
        )
        # 名字里不能带路径分隔符（它会被用作落盘文件名的一部分）
        name = re.sub(r"[\\/\x00]", "_", name)[:200]
        if not name:
            continue
        found.setdefault(absolute, Attachment(url=absolute, filename=name))
    return list(found.values())


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------
class SiteAdapter(Protocol):
    name: str

    def supports(self, url: str) -> bool: ...
    def extract(self, html: str, url: str) -> FetchedPage: ...


class GenericAdapter:
    """通用适配器：按「文字最多的块」猜正文。

    对结构规整的站点够用；对复杂布局会选错 —— 那时就该写专用适配器。
    """

    name = "generic"

    def supports(self, url: str) -> bool:
        return True

    def extract(self, html: str, url: str) -> FetchedPage:
        doc = lxml.html.fromstring(html)
        for tag in _DROP_TAGS:
            for node in doc.xpath(f"//{tag}"):
                node.drop_tree()

        root = _pick_content_root(doc)
        title = _extract_title(doc, root)
        # ⚠️ 顺序：附件先收集，再取文本 —— `_text_of` 会清空表格子节点，
        #    表格里的附件链接会被一起清掉。
        attachments = _extract_attachments(root, url)
        text = _text_of(root)
        return FetchedPage(
            url=url,
            title=title,
            text=text,
            # 发布日期常常在正文**之外**（标题下方那行元信息），
            # 所以正文里找不到时退到整页文本再找一次。
            # 标签是严格的，不会把事件日期误当成发布日期。
            published_at=(
                _extract_published(text)
                or _extract_published(clean_text(doc.text_content()))
            ),
            attachments=attachments,
        )


class ZCMSAdapter(GenericAdapter):
    """ZCMS 站点适配器（`/zcms/catalog/...`、详情页 `c-right-detail`）。

    ⚠️ 这里的选择器来自**实测的页面结构**，不是猜的：
          正文容器   div.c-right-detail__content
          标题       .c-right-detail__title-name
          元信息     .c-right-detail__sub-title（发布日期/编辑/来源/浏览）
          附件       <a href="/.../file/....pdf" title="附件1：...">
       换一套 CMS 就要另写一个适配器 —— 这正是把适配器做成接口的原因。
    """

    name = "zcms"

    # ============= 怎么认出「这是 ZCMS 站点」 =============
    #
    # ⚠️ 这里踩过一次：最初只匹配 URL 里的 `/zcms/`，**认不出来**。
    #    实测该站的 URL 形态是：
    #        列表页  /szxy/xyxw/                （不含 zcms）
    #        分页    /zcms/catalog/19744/pc/index_2.shtml   （含 zcms）
    #        详情页  /szxy/c/2026-09-29/538891.shtml        （不含 zcms！）
    #    也就是说**真正要抓的详情页**恰好没有那个标志。
    #    这个错误是被测试抓到的（test_zcms_url_picks_zcms_adapter）。
    #
    # 所以改成认「ZCMS 详情页的 URL 形态」：/<栏目>/c/YYYY-MM-DD/<数字>.shtml
    # 这是该 CMS 的固定生成规则，比域名更通用（同一批高校站点都长这样）。
    _DETAIL_URL = re.compile(r"/c/\d{4}-\d{2}-\d{2}/\d+\.s?html?$")

    # 命中这些特征就认为是 ZCMS
    _MARKERS = ("/zcms/", "c-right-detail", "c-main__right")

    def supports(self, url: str) -> bool:
        path = urlparse(url).path
        return "/zcms/" in path or bool(self._DETAIL_URL.search(path))

    def extract(self, html: str, url: str) -> FetchedPage:
        doc = lxml.html.fromstring(html)
        for tag in _DROP_TAGS:
            for node in doc.xpath(f"//{tag}"):
                node.drop_tree()

        root = None
        for xpath in (
            "//*[contains(@class,'c-right-detail__content')]",
            "//*[contains(@class,'c-main__right')]",
        ):
            nodes = doc.xpath(xpath)
            if nodes:
                root = max(nodes, key=lambda n: len(n.text_content() or ""))
                break

        # 结构对不上就退回通用逻辑 —— 适配器失效时不该整个抓取失败，
        # 而应该「尽力抽」，只是质量差一点。
        if root is None:
            logger.info("ZCMS 结构未命中，退回通用抽取", url=url)
            return super().extract(html, url)

        title_nodes = doc.xpath("//*[contains(@class,'c-right-detail__title-name')]")
        title = (
            clean_text(title_nodes[0].text_content())
            if title_nodes
            else _extract_title(doc, root)
        )

        # 发布日期所在的「元信息区」在不同模板里位置不一样：
        #   · 有的模板用 c-right-detail__sub-title
        #   · 实测另一种模板用 SecondList__msg（「发布日期：2026-09-29 编辑：…」）
        # 所以按候选依次找，最后才退回整页文本（标签仍是严格的）。
        meta_text = ""
        for xpath in (
            "//*[contains(@class,'c-right-detail__sub-title')]",
            "//*[contains(@class,'SecondList__msg')]",
            "//*[contains(@class,'c-right-detail__header')]",
        ):
            nodes = doc.xpath(xpath)
            if nodes:
                meta_text = clean_text(max(nodes, key=lambda n: len(n.text_content() or "")).text_content())
                if _extract_published(meta_text):
                    break

        # ⚠️ 顺序：附件先收集，再取文本 —— `_text_of` 会清空表格子节点，
        #    表格里的附件链接会被一起清掉。
        attachments = _extract_attachments(root, url)
        text = _text_of(root)
        published = _extract_published(meta_text) or _extract_published(
            clean_text(doc.text_content())
        )
        return FetchedPage(
            url=url,
            title=title,
            text=text,
            published_at=published,
            attachments=attachments,
        )


# 顺序有意义：**专用适配器排在通用之前**。
# 通用适配器的 supports() 永远返回 True，放前面会把所有站点都吃掉。
_ADAPTERS: list[SiteAdapter] = [ZCMSAdapter(), GenericAdapter()]


def get_adapter(url: str) -> SiteAdapter:
    for adapter in _ADAPTERS:
        if adapter.supports(url):
            return adapter
    return _ADAPTERS[-1]


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def strip_template_errors(text: str) -> str:
    """去掉站点模板报错文本（实测目标站点的每个页面都有）。"""
    return _TEMPLATE_ERROR.sub("", text or "").strip()


async def fetch_page(url: str, *, fetcher: Fetcher | None = None) -> FetchedPage:
    """抓取并抽取一个页面。

    Raises:
        UnsafeUrlError: URL 不安全（内网、非 http）。
        FetchError: 网络或目标站点问题。
        DocumentParseError: 页面抓到了但没有可用正文。
    """
    f = fetcher or HttpxFetcher()
    resource = await f.get(url)

    content_type = resource.content_type or ""
    if content_type and "html" not in content_type.lower():
        raise DocumentParseError(
            f"该网址不是网页（Content-Type: {content_type}）。"
            f"如果是文件，请直接上传。"
        )

    html = _decode(resource.content, content_type)
    page = get_adapter(url).extract(html, url)

    text = strip_template_errors(page.text)
    if len(text) < MIN_TEXT_CHARS:
        # ⚠️ 不返回空串：空串会一路静默走完（0 个 chunk、状态 ready），
        #    用户看到「处理成功」但永远检索不到。Sprint 2 决策 ⑤ 同一条规矩。
        #
        # ⚠️ 提示必须说准**为什么**抽不到 —— 三种原因的解决办法完全不同：
        #       需要 JS 渲染  -> 复制正文导入，或上传页面里的附件
        #       需要登录      -> 换一个可公开访问的链接
        #       纯图片/扫描件 -> 本项目不支持 OCR，只能换来源
        #    说错了用户会白试一遍所有办法（实测：SPA 页面被提示成
        #    "可能是纯图片页面或需要登录"，用户无从判断）。
        if looks_like_spa(html):
            raise DocumentParseError(
                "这个页面的正文是**用 JavaScript 渲染**出来的，抓取工具不执行 JS，"
                "所以读不到内容。\n\n"
                "可行的办法：\n"
                "· 把正文复制出来，用「上传文件」的方式导入\n"
                "· 如果页面里有附件（PDF/Word），直接上传附件\n"
                "· 如果这个站点有「打印版 / 纯文本版」链接，用那个链接再试"
            )
        raise DocumentParseError(
            "没能从这个网址提取到正文（可能是纯图片页面或需要登录）。"
            "可以改为把正文复制出来，用文件方式导入。"
        )

    if not page.title:
        # 标题缺失不该失败 —— 用 URL 末段兜底，至少列表里能认出来。
        page = FetchedPage(
            url=page.url,
            title=urlparse(url).path.rsplit("/", 1)[-1] or url,
            text=text,
            published_at=page.published_at,
            publisher=page.publisher,
            attachments=page.attachments,
        )
    elif text != page.text:
        page = FetchedPage(
            url=page.url,
            title=page.title,
            text=text,
            published_at=page.published_at,
            publisher=page.publisher,
            attachments=page.attachments,
        )

    logger.info(
        "网址抽取完成",
        url=url,
        adapter=get_adapter(url).name,
        title_len=len(page.title),
        text_len=len(page.text),
        attachments=len(page.attachments),
        published_at=str(page.published_at) if page.published_at else None,
    )
    return page
