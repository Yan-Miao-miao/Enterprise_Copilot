"""健康检查相关的响应模型。

为什么要定义 schema 而不是直接返回 dict：
1. FastAPI 会用这些模型自动生成 OpenAPI 文档（/docs 页面里的字段说明）
2. 响应会被自动校验和序列化，字段写错会在开发期就暴露
3. 前端可以据此生成 TypeScript 类型，实现前后端契约一致
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """存活探针响应。"""

    status: str = Field(description="服务状态，固定为 ok")
    app_name: str = Field(description="应用名称")
    env: str = Field(description="运行环境：local/dev/staging/prod")
    version: str = Field(description="应用版本号")

    model_config = {
        "json_schema_extra": {
            "example": {
                "status": "ok",
                "app_name": "Enterprise Copilot",
                "env": "local",
                "version": "0.1.0",
            }
        }
    }


class ReadyResponse(BaseModel):
    """就绪探针响应。

    checks 记录每个外部依赖的检查结果，便于排查「哪个依赖挂了」。
    """

    status: str = Field(description="ok 表示全部依赖正常；degraded 表示有依赖异常")
    checks: dict[str, str] = Field(description="各依赖的检查结果，如 {'database': 'ok'}")
