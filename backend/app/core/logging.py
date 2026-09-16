"""结构化日志。

为什么不用 print：
1. print 无法分级（DEBUG/INFO/WARNING/ERROR），生产环境没法按级别过滤
2. print 输出的是给人看的纯文本，机器无法解析 —— 日志系统（ELK/Loki）需要 JSON
3. 一次请求会经过 api -> service -> repository -> rag 多层，纯文本无法把它们串起来
   所以我们用 request_id（一次请求的唯一编号）把同一次请求的所有日志关联起来

配置项来自 settings.LOG_FORMAT：
  console -> 彩色可读，本地开发用
  json    -> 结构化单行 JSON，线上部署用
"""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from app.core.config import settings


def setup_logging() -> None:
    """初始化日志系统。应在应用启动最开始调用一次。"""

    # --- 第一步：配置标准库 logging ---
    # structlog 会接管日志的「格式化」，但日志的「输出目的地」仍由标准库控制。
    # 所以必须同时配置两边，否则会出现日志重复输出或丢失的问题。
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, settings.LOG_LEVEL),
        # force=True 会先移除已有的 handler。
        # 必要性：uvicorn 启动时会先装自己的 handler，不强制清理会导致日志打印两遍。
        force=True,
    )

    # --- 第二步：选择渲染方式（本地彩色 / 线上 JSON）---
    if settings.LOG_FORMAT == "json":
        renderer: Any = structlog.processors.JSONRenderer(ensure_ascii=False)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=True)

    # --- 第三步：定义日志处理流水线 ---
    # structlog 的设计是「一系列 processor 依次处理日志事件字典」，
    # 每个 processor 往里加字段或做转换。顺序很重要。
    structlog.configure(
        processors=[
            # 把日志级别名变成小写（INFO -> info），便于 Loki 等系统按级别查询
            structlog.processors.add_log_level,
            # 注入时间戳，ISO 8601 格式，带时区
            structlog.processors.TimeStamper(fmt="iso", utc=False),
            # 把 logger.info("msg", user_id=1) 里的关键字参数提升为顶层字段
            structlog.processors.EventRenamer("event"),
            # 如果日志里带了异常信息，自动展开成可读的 traceback
            structlog.processors.format_exc_info,
            # 把调用处的文件名和行号加进来，排查问题时能直接定位代码
            structlog.processors.CallsiteParameterAdder(
                parameters=[
                    structlog.processors.CallsiteParameter.FILENAME,
                    structlog.processors.CallsiteParameter.LINENO,
                ]
            ),
            # 最后一步：渲染成字符串输出
            renderer,
        ],
        # CRITICAL：structlog 输出的日志仍然走标准库的 handler，
        # 这样 uvicorn、SQLAlchemy 等第三方库的日志也会用同一套格式，
        # 不会出现「一半结构化、一半纯文本」的混乱。
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """获取日志器。

    用法：
        logger = get_logger(__name__)
        logger.info("文档解析完成", doc_id=123, chunks=42)
        # console 模式输出：2025-01-01T12:00:00 INFO 文档解析完成 doc_id=123 chunks=42
        # json    模式输出：{"event":"文档解析完成","doc_id":123,"chunks":42,...}
    """
    return structlog.get_logger(name)


def bind_request_id(request_id: str) -> None:
    """把 request_id 绑定到当前日志上下文。

    调用后，该上下文内所有日志都会自动带上 request_id，
    从而把一次 HTTP 请求经过的所有层级串成一条链路。
    这比在每个函数的日志里手动传 request_id 干净得多。
    """
    structlog.contextvars.bind_contextvars(request_id=request_id)


def clear_request_context() -> None:
    """清空日志上下文。请求结束时必须调用，否则 request_id 会串到下一个请求。"""
    structlog.contextvars.clear_contextvars()
