"""生成后端类图（docs/diagrams/class-diagram.svg）。

============= 为什么要"生成"而不是手画 =============

这张图原本是手工维护的 SVG，约定"每完成一个 Sprint 同步更新"——
结果它**在 Sprint 1 之后就没再更新过**，Sprint 2/3/4 的类一个都没进去，
标题还停在「Sprint 1 结束时状态」。

手工维护 SVG 的问题不是麻烦，而是：
    - 类是几百个坐标和文本节点，改一处要动十几行，**看不出改了什么**
    - 没有"漏了哪个类"的检查手段 —— 只能靠人记得
    - 于是它总是滞后，而滞后的图比没有图更危险（会误导人）

所以改成：**规格（本文件里的 CLASSES / RELATIONS）是唯一事实来源，
SVG 是产物**。更新图 = 改规格 + 跑一次命令。

用法：
    cd backend
    ..\\.venv\\Scripts\\python.exe ..\\scripts\\gen_class_diagram.py
    # 只看会生成什么、不写文件：
    ..\\.venv\\Scripts\\python.exe ..\\scripts\\gen_class_diagram.py --check
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "diagrams" / "class-diagram.svg"

# 布局常量
COL_W = 300          # 列宽
COL_GAP = 44         # 列间距
BOX_PAD = 10         # 盒内边距
METHOD_H = 17        # 每个方法占的高度
HEAD_H = 52          # 盒头（类名 + 构造型）高度
TOP = 150            # 第一列盒子的起始 y
BAND_GAP = 26        # 底线带宽与上面的间距


# ---------------------------------------------------------------------------
# 规格：类
# ---------------------------------------------------------------------------
@dataclass
class Cls:
    name: str
    col: int                       # 属于哪一列（见 COLUMNS）
    stereo: str = ""               # 构造型，如 <<Protocol>> / <<ORM>>
    methods: list[str] = field(default_factory=list)
    note: str = ""                 # 一行说明（画在图里，帮助读图）


@dataclass
class Rel:
    src: str
    dst: str
    kind: str = "dep"              # dep / orm / inh
    label: str = ""


COLUMNS = [
    ("接口层 · api/", "HTTP 细节：状态码、请求解析。不含业务逻辑"),
    ("服务层 · services/", "业务编排：会话流程 + 两种问答模式"),
    ("RAG 层 · rag/", "检索增强：解析 → 切分 → 向量化 → 检索 → 生成"),
    ("Agent 层 · agent/", "工具调用：模型自己决定查什么（Sprint 4）"),
    ("数据层 · repositories/ + models/", "数据存取与 ORM 模型"),
    # Sprint 5 新增：把"进程内/本地文件"换成真实中间件
    ("基础设施 · Sprint 5", "中间件与横切关注点：限流 / 吊销 / 异步任务 / 指标 / 重试"),
]

CLASSES: list[Cls] = [
    # ---------------- 接口层 ----------------
    Cls("chat 路由", 0, "<<FastAPI Router>>",
        ["POST /chat（rag | agent）", "POST /chat/stream（SSE）",
         "GET/DELETE /conversations"],
        note="mode 决定走哪条流水线"),
    Cls("documents 路由", 0, "<<FastAPI Router>>",
        ["POST /documents", "POST /documents/from-url（P5）",
         "GET/DELETE /documents/{id}", "POST …/retry"],
        note="上传后交给 BackgroundTasks；所有端点都带项目作用域"),
    Cls("projects 路由", 0, "<<FastAPI Router>>",
        ["POST/GET /projects", "GET/PATCH/DELETE /projects/{id}"],
        note="越权与不存在一律 404（不泄漏 id 有效性）"),
    Cls("admin 路由", 0, "<<FastAPI Router>>",
        ["GET /admin/users（分页+搜索）", "GET /admin/stats（只有数字）",
         "PATCH …/role · …/active"],
        note="403 无权限 vs 409 违反业务规则，严格区分"),
    Cls("auth / admin 路由", 0, "<<FastAPI Router>>",
        ["register / login / me / refresh", "GET /admin/users"]),
    Cls("deps.py", 0, "<<依赖注入>>",
        ["get_current_user", "require_role", "load_user_from_token"],
        note="401 与 403 严格区分"),

    # ---------------- 服务层 ----------------
    Cls("ConversationFlow", 1, "",
        ["resolve（含归属校验）", "history（写本轮之前读）",
         "save_turn / save_user_message", "list / get / delete"],
        note="rag 与 agent 共用 —— 归属校验只有一处"),
    Cls("ChatService", 1, "",
        ["ask", "prepare + answer_stream", "改写→检索→生成"],
        note="Sprint 3 的固定流水线"),
    Cls("AgentService", 1, "",
        ["ask(on_progress=…)"],
        note="注入 ToolContext(user_id, project_id) 后跑图"),
    Cls("ProjectService", 1, "",
        ["resolve(user, project_id) ← 越权唯一入口",
         "create / list_with_counts / rename",
         "delete：向量→文件→记录→会话"],
        note="多租户：资料与对话都挂在项目下"),
    Cls("IngestService", 1, "",
        ["import_url(project, url)",
         "抓正文 → 落成 .md → 走现有 pipeline",
         "附件各建一条 Document"],
        note="P5：不造第二条入库路径"),
    Cls("AdminService", 1, "",
        ["change_role / change_active",
         "stats()：只有数字，无内容",
         "三道防线：不改自己 / 不越级 / 不留空"],
        note="P6：改权限前先校验，且提交前检查"),

    # ---------------- RAG 层 ----------------
    Cls("Retriever", 2, "",
        ["retrieve(query, project_id, top_k, …)"],
        note="召回 20 → 精排 5；project_id **必填**"),
    Cls("EmbeddingProvider", 2, "<<Protocol>>",
        ["embed_documents", "embed_query"]),
    Cls("VectorStore", 2, "<<Protocol>>",
        ["ensure_collection / upsert(project_id)", "search(project_id) ← 必填",
         "delete_by_document / delete_by_project"],
        note="Qdrant 容器；payload 带 project_id"),
    Cls("web.py（网址抓取）", 2, "",
        ["assert_url_is_safe（SSRF：拒内网/回环）",
         "SiteAdapter：ZCMS / Generic",
         "looks_like_spa（正文靠 JS 渲染的页面）",
         "_pick_content_root：筛导航 + 选最深候选",
         "fetch_page → FetchedPage"],
        note="P5/P7/P8：适配器可扩展；不执行 JS；抽不到正文就报错"),
    Cls("Reranker", 2, "<<Protocol>>", ["rerank"]),
    Cls("SparseEncoder", 2, "",
        ["encode"], note="jieba + BM25，词索引用 crc32"),
    Cls("QueryRewriter", 2, "<<Protocol>>",
        ["rewrite(question, history)"],
        note="追问补全；工具内部也复用它"),
    Cls("prompt.py", 2, "", ["build_messages", "format_context", "is_refusal"],
        note="纯函数，便于 diff"),
    Cls("pipeline / parsers / chunker", 2, "",
        ["process_document(document_id)", "解析 → 切分 → 向量化"],
        note="后台任务入口；只传 id"),
    Cls("sse.py", 2, "",
        ["meta / delta / tool_call / tool_result", "done / error"],
        note="前后端事件契约"),

    # ---------------- Agent 层 ----------------
    Cls("AgentTool", 3, "<<Protocol>>",
        ["name / description / parameters", "run(args, ctx)"],
        note="ⓐ 不 import 任何框架"),
    Cls("KnowledgeTool", 3, "",
        ["run"], note="包现有 Retriever（含追问改写）"),
    Cls("EmployeeTool", 3, "",
        ["run"], note="零参数：模型无处填 user_id"),
    Cls("LeaveQueryTool", 3, "",
        ["run"], note="已用/剩余在代码里算"),
    Cls("registry.build_tools", 3, "",
        ["build_tools(db, retriever, rewriter)", "tool_schemas", "find_tool"]),
    Cls("graph.run_agent", 3, "",
        ["decide → tools → decide", "step 上限 / truncated", "on_progress 回调"],
        note="LangGraph StateGraph"),
    Cls("adapter.py", 3, "",
        ["build_chat_model", "history_to_messages"],
        note="ⓑ 唯一 import 框架的地方（与 graph 一起）"),

    # ---------------- 数据层 ----------------
    Cls("UserRepository", 4, "<<Repository>>", ["get_by_username / get_by_id"]),
    Cls("ProjectRepository", 4, "<<Repository>>",
        ["get_owned(project_id, user_id)", "get_default（最早创建的那个）"],
        note="归属判断只有这一处"),
    Cls("DocumentRepository", 4, "<<Repository>>",
        ["get_by_checksum(project_id, …)", "get_owned（JOIN projects）",
         "list_by_project", "update_status / delete"]),
    Cls("ConversationRepository", 4, "<<Repository>>",
        ["list_by_project", "delete_by_project（先消息后会话）",
         "add_message(sources, tool_calls)"]),
    Cls("EmployeeRepository", 4, "<<Repository>>", ["get_by_user_id"]),
    Cls("LeaveRepository", 4, "<<Repository>>",
        ["sum_approved_days", "list_by_user"], note="聚合在 SQL 层"),
    Cls("User", 4, "<<ORM>>", ["username / role / is_active"]),
    Cls("Project", 4, "<<ORM>>",
        ["user_id（owner）", "name"], note="隔离边界：资料与对话都挂在它下面"),
    Cls("Document", 4, "<<ORM>>",
        ["project_id（隔离边界）", "status（状态机）",
         "(project_id, checksum) 联合唯一", "source_url（网址来源）"]),
    Cls("Conversation / Message", 4, "<<ORM>>",
        ["project_id（会话也隔离）", "sources（引用快照）",
         "tool_calls（工具轨迹）"]),
    Cls("Employee", 4, "<<ORM>>", ["user_id（unique，1:1）", "annual_leave_total"]),
    Cls("LeaveRequest", 4, "<<ORM>>", ["status / leave_type", "days"]),

    # ---------------- 基础设施（Sprint 5）----------------
    Cls("redis.py", 5, "",
        ["get_redis() -> Redis | None", "close_redis()"],
        note="⚠️ 未启用返回 None → 调用方必须判断（降级=放行）"),
    Cls("rate_limit.py", 5, "",
        ["count_hit：SET NX EX + INCR", "enforce → 429 + Retry-After"],
        note="固定窗口；login 按 IP、chat 按用户"),
    Cls("token_store.py", 5, "",
        ["blacklist_token / is_blacklisted", "revoke_user_sessions（家族）"],
        note="TTL = token 剩余有效期；重放 → 吊销整个家族"),
    Cls("retry.py", 5, "",
        ["retry_async(..., retry_if=谓词)", "指数退避 × 抖动"],
        note="只给 embedding / rerank 用；LLM 不重试"),
    Cls("celery_app.py + tasks/", 5, "",
        ["process_document_task.delay(id)", "常驻事件循环 + 退避重试"],
        note="任务只是一层壳：仍调 pipeline.process_document"),
    Cls("metrics.py", 5, "",
        ["observe_http / observe_upstream", "9 个指标（含 LLM/rerank 计数）"],
        note="⚠️ path 用路由模板，不能用真实路径（基数）"),
    Cls("alembic/", 5, "",
        ["baseline + alembic check", "基线对空库生成"],
        note="库结构的管理者；create_all 只留给测试"),
]

# 底线带：core/ —— 所有层都依赖它
CORE_BAND = Cls("core/", 0, "",
                ["config.py（pydantic-settings + 启动自检）",
                 "db.py（AwareDateTime / Base / 引擎）",
                 "security.py（bcrypt / JWT + jti / iat）",
                 "exceptions.py + error_handlers.py",
                 "roles.py（角色白名单 + 等级，管理越权的唯一来源）",
                 "logging.py（structlog + request_id）",
                 "storage.py（上传落盘）"],
                note="配置、数据库、安全、异常、日志、文件 —— 上面每一层都依赖它")


RELATIONS: list[Rel] = [
    # 接口 → 服务
    Rel("chat 路由", "ChatService", "dep", "mode=rag"),
    Rel("chat 路由", "AgentService", "dep", "mode=agent"),
    Rel("chat 路由", "ConversationFlow", "dep", "会话增删查"),
    Rel("deps.py", "UserRepository", "dep", "查用户 + is_active"),
    # 多租户（P1–P5）：项目作用域在**进业务之前**解析
    Rel("projects 路由", "ProjectService"),
    Rel("documents 路由", "ProjectService", "dep", "解析项目作用域"),
    Rel("chat 路由", "ProjectService", "dep", "解析项目作用域（含流式）"),
    Rel("documents 路由", "IngestService", "dep", "POST /documents/from-url"),
    Rel("IngestService", "web.py（网址抓取）", "dep", "抓取 + 抽取"),
    Rel("IngestService", "DocumentRepository", "dep", "落盘后建记录"),
    Rel("ProjectService", "ProjectRepository"),
    Rel("ProjectService", "DocumentRepository", "dep", "删项目时清理资料"),
    Rel("ProjectService", "ConversationRepository", "dep", "删项目时清理会话"),
    Rel("ProjectService", "VectorStore", "dep", "delete_by_project"),
    # 管理员（P6）
    Rel("admin 路由", "AdminService"),
    Rel("AdminService", "UserRepository", "dep", "改角色 / 停用 / 统计"),
    # 服务 → 各层
    Rel("ChatService", "ConversationFlow"),
    Rel("AgentService", "ConversationFlow"),
    Rel("ChatService", "Retriever"),
    Rel("ChatService", "QueryRewriter"),
    Rel("ChatService", "prompt.py"),
    Rel("AgentService", "graph.run_agent"),
    Rel("AgentService", "registry.build_tools"),
    # RAG 内部
    Rel("Retriever", "EmbeddingProvider"),
    Rel("Retriever", "VectorStore"),
    Rel("Retriever", "Reranker"),
    Rel("Retriever", "SparseEncoder"),
    Rel("pipeline / parsers / chunker", "EmbeddingProvider"),
    Rel("pipeline / parsers / chunker", "VectorStore"),
    # Agent 内部
    Rel("graph.run_agent", "AgentTool"),
    Rel("graph.run_agent", "adapter.py"),
    Rel("registry.build_tools", "KnowledgeTool"),
    Rel("registry.build_tools", "EmployeeTool"),
    Rel("registry.build_tools", "LeaveQueryTool"),
    Rel("KnowledgeTool", "Retriever"),
    Rel("EmployeeTool", "EmployeeRepository"),
    Rel("LeaveQueryTool", "LeaveRepository"),
    Rel("LeaveQueryTool", "EmployeeRepository", "dep", "取额度算剩余"),
    # 数据层
    Rel("UserRepository", "User", "orm"),
    Rel("ProjectRepository", "Project", "orm"),
    Rel("DocumentRepository", "Document", "orm"),
    Rel("ConversationRepository", "Conversation / Message", "orm"),
    Rel("EmployeeRepository", "Employee", "orm"),
    Rel("LeaveRepository", "LeaveRequest", "orm"),
    # 多租户：三个业务表都通过 project_id 挂到 Project 上
    Rel("Document", "Project", "orm", "project_id"),
    Rel("Conversation / Message", "Project", "orm", "project_id"),

    # 基础设施（Sprint 5）
    Rel("deps.py", "rate_limit.py", "dep", "login / chat 限流"),
    Rel("deps.py", "token_store.py", "dep", "吊销检查（/logout 生效处）"),
    Rel("chat 路由", "rate_limit.py", "dep", "依赖阶段拦截"),
    Rel("auth / admin 路由", "token_store.py", "dep", "rotation / 重放 / logout"),
    Rel("rate_limit.py", "redis.py"),
    Rel("token_store.py", "redis.py"),
    Rel("AgentTool", "metrics.py", "dep", "工具调用计数"),
    Rel("graph.run_agent", "metrics.py", "dep", "工具调用计数"),
    Rel("documents 路由", "celery_app.py + tasks/", "dep", "TASK_BACKEND=celery"),
    Rel("celery_app.py + tasks/", "pipeline / parsers / chunker", "dep", "仍调 process_document"),
    Rel("retry.py", "EmbeddingProvider", "dep", "包住上游调用"),
    Rel("retry.py", "Reranker", "dep", "包住上游调用"),
    Rel("celery_app.py + tasks/", "Conversation / Message", "dep", "自己开 session"),
]

STYLE = """  <style>
    .cls    { fill: #ffffff; stroke: #334155; stroke-width: 1.6; }
    .band   { fill: #f8fafc; stroke: #cbd5e1; stroke-width: 1.4; }
    .core   { fill: #fff7ed; stroke: #fdba74; stroke-width: 1.6; }
    .name   { font-size: 14px; font-weight: 700; fill: #0f172a; }
    .stereo { font-size: 10.5px; fill: #64748b; }
    .meth   { font-size: 11.5px; fill: #0f172a; }
    .cnote  { font-size: 11px; fill: #64748b; }
    .note   { font-size: 10.5px; fill: #94a3b8; }
    .sep    { stroke: #cbd5e1; stroke-width: 1; }
    .dep    { stroke: #64748b; stroke-width: 1.4; fill: none; }
    .orm    { stroke: #ea580c; stroke-width: 1.6; fill: none; }
    .corel  { stroke: #fdba74; stroke-width: 1.4; fill: none; stroke-dasharray: 6 4; }
    .lbl    { font-size: 10.5px; fill: #475569; }
    .grpT   { font-size: 12px; font-weight: 700; fill: #94a3b8; letter-spacing: 1.2px; }
    .title  { font-size: 25px; font-weight: 700; fill: #0f172a; }
    .sub    { font-size: 13.5px; fill: #64748b; }
    .sub2   { font-size: 12px; fill: #94a3b8; }
  </style>
"""

MARKERS = """  <defs>
    <marker id="a-dep" viewBox="0 0 12 12" refX="11" refY="6" markerWidth="9" markerHeight="9"
            orient="auto"><path d="M1,1 L11,6 L1,11 z" fill="#64748b"/></marker>
    <marker id="a-orm" viewBox="0 0 14 14" refX="13" refY="7" markerWidth="12" markerHeight="12"
            orient="auto"><path d="M1,1 L13,7 L1,13 z" fill="#ffffff" stroke="#ea580c"
            stroke-width="1.6"/></marker>
  </defs>
"""


def esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def box_height(cls: Cls) -> int:
    n = len(cls.methods) + (1 if cls.note else 0)
    return HEAD_H + n * METHOD_H


def layout() -> tuple[dict[str, tuple[int, int, int, int]], int]:
    """算出每个盒子的 (x, y, w, h)。返回 (位置表, 画布高度)。"""
    pos: dict[str, tuple[int, int, int, int]] = {}
    for col_idx, (_, _) in enumerate(COLUMNS):
        x = 40 + col_idx * (COL_W + COL_GAP)
        y = TOP
        for cls in [c for c in CLASSES if c.col == col_idx]:
            h = box_height(cls)
            pos[cls.name] = (x, y, COL_W, h)
            y += h + 14
    max_y = max(y for _, y, _, _ in pos.values())
    return pos, max_y + BAND_GAP


def render() -> str:
    pos, band_top = layout()
    band_h = box_height(CORE_BAND) + 18
    width = 40 + len(COLUMNS) * (COL_W + COL_GAP)
    height = band_top + band_h + 30

    out: list[str] = []
    out.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}"\n'
        f"     font-family=\"'Segoe UI','Microsoft YaHei',system-ui,-apple-system,sans-serif\">"
    )
    out.append(STYLE)
    out.append(MARKERS)
    out.append(f'  <rect width="{width}" height="{height}" fill="#ffffff"/>')

    out.append('  <text class="title" x="40" y="46">Enterprise Copilot — 后端类图</text>')
    out.append(
        '  <text class="sub" x="40" y="72">Sprint 0–5 + 多租户（P1–P5）+ 管理员（P6）+ 抓取修复（P7–P8）· '
        "由 scripts/gen_class_diagram.py 生成（改规矩：改脚本里的规格，不要手改 SVG）</text>"
    )
    out.append(
        '  <text class="sub2" x="40" y="94">灰实线 = 依赖 / 调用　橙实线 = 持久化映射（ORM）　'
        '橙色虚线 = 全部依赖 core　ⓐ 工具层不依赖任何框架　ⓑ 只有 agent/adapter.py 与 '
        "agent/graph.py import langchain / langgraph</text>"
    )

    # 列标题
    for col_idx, (title, desc) in enumerate(COLUMNS):
        x = 40 + col_idx * (COL_W + COL_GAP)
        out.append(
            f'  <text class="grpT" x="{x}" y="{TOP - 34}">{esc(title)}</text>'
        )
        out.append(
            f'  <text class="note" x="{x}" y="{TOP - 18}">{esc(desc)}</text>'
        )

    # 关系（先画线，后画盒子，线就不会压在盒子上）
    for rel in RELATIONS:
        if rel.src not in pos or rel.dst not in pos:
            print(f"  !! 关系两端有名字找不到，已跳过: {rel.src} -> {rel.dst}")
            continue
        sx, sy, sw, sh = pos[rel.src]
        dx, dy, dw, dh = pos[rel.dst]
        x1, y1 = sx + sw, sy + sh // 2
        x2, y2 = dx, dy + dh // 2
        if x2 > x1:  # 右 -> 左：三段折线
            mid = (x1 + x2) // 2
            d = f"M {x1} {y1} H {mid} V {y2} H {x2}"
        else:        # 同列或回指：绕到右边再进
            mid = max(sx + sw, dx + dw) + 22
            d = f"M {x1} {y1} H {mid} V {y2} H {x2}"
        cls_name = "dep" if rel.kind == "dep" else rel.kind
        marker = "a-dep" if rel.kind == "dep" else "a-orm"
        out.append(
            f'  <path class="{cls_name}" d="{d}" marker-end="url(#{marker})"/>'
        )
        if rel.label:
            out.append(
                f'  <text class="lbl" x="{(x1 + x2) // 2}" y="{(y1 + y2) // 2 - 4}" '
                f'text-anchor="middle">{esc(rel.label)}</text>'
            )

    # 类盒子
    for cls in CLASSES:
        x, y, w, h = pos[cls.name]
        out.append(
            f'  <rect class="cls" x="{x}" y="{y}" width="{w}" height="{h}" rx="8"/>'
        )
        out.append(f'  <text class="name" x="{x + BOX_PAD}" y="{y + 22}">{esc(cls.name)}</text>')
        if cls.stereo:
            out.append(
                f'  <text class="stereo" x="{x + BOX_PAD}" y="{y + 38}">{esc(cls.stereo)}</text>'
            )
        out.append(
            f'  <line class="sep" x1="{x}" y1="{y + HEAD_H - 6}" '
            f'x2="{x + w}" y2="{y + HEAD_H - 6}"/>'
        )
        ty = y + HEAD_H + 11
        for m in cls.methods:
            out.append(f'  <text class="meth" x="{x + BOX_PAD}" y="{ty}">{esc(m)}</text>')
            ty += METHOD_H
        if cls.note:
            out.append(f'  <text class="cnote" x="{x + BOX_PAD}" y="{ty}">{esc(cls.note)}</text>')

    # 底线带 core/
    bx, by = 40, band_top
    bw = width - 80
    bh = band_h - 18
    out.append(f'  <rect class="core" x="{bx}" y="{by}" width="{bw}" height="{bh}" rx="10"/>')
    out.append(f'  <text class="name" x="{bx + 14}" y="{by + 24}">core/ {esc(CORE_BAND.note)}</text>')
    bx2 = bx + 14
    for m in CORE_BAND.methods:
        out.append(f'  <text class="meth" x="{bx2}" y="{by + 48}">{esc(m)}</text>')
        bx2 += 300
    # 所有列都依赖 core：画一条虚线示意（逐类画会糊成一片）
    for col_idx in range(len(COLUMNS)):
        x = 40 + col_idx * (COL_W + COL_GAP) + COL_W // 2
        out.append(
            f'  <path class="corel" d="M {x} {by - 4} V {by - 22}" '
            f'marker-end="url(#a-dep)" opacity="0.55"/>'
        )

    out.append("</svg>")
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="生成后端类图 SVG")
    parser.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = parser.parse_args()

    names = {c.name for c in CLASSES}
    missing = [r for r in RELATIONS if r.src not in names or r.dst not in names]
    if missing:
        print("!! 关系里引用了不存在的类：")
        for r in missing:
            print(f"   {r.src} -> {r.dst}")
        return 1

    svg = render()
    if args.check:
        print(f"[check] 规格合法：{len(CLASSES)} 个类 / {len(RELATIONS)} 条关系")
        print(f"[check] 预计输出 {len(svg)} 字节（未写文件）")
        return 0

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(svg, encoding="utf-8", newline="")
    print(f"已生成 {OUT.relative_to(ROOT)}")
    print(f"  {len(CLASSES)} 个类 / {len(RELATIONS)} 条关系 / {len(svg)} 字节")
    return 0


if __name__ == "__main__":
    sys.exit(main())
