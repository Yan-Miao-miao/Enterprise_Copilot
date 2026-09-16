"""健康检查接口的测试。"""

from __future__ import annotations

from httpx import AsyncClient


async def test_health_returns_ok(client: AsyncClient) -> None:
    """存活探针应返回 200 且 status=ok。"""
    resp = await client.get("/api/v1/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["app_name"] == "Enterprise Copilot"
    assert "version" in body


async def test_ready_checks_database(client: AsyncClient) -> None:
    """就绪探针应确认数据库可用。"""
    resp = await client.get("/api/v1/ready")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"] == "ok"


async def test_request_id_header_is_returned(client: AsyncClient) -> None:
    """每个响应都应带上 X-Request-ID，便于按请求追查日志。"""
    resp = await client.get("/api/v1/health")

    assert "X-Request-ID" in resp.headers
    assert len(resp.headers["X-Request-ID"]) == 16


async def test_request_id_from_upstream_is_reused(client: AsyncClient) -> None:
    """上游传了 X-Request-ID 时应复用，保证全链路同一个编号。"""
    resp = await client.get("/api/v1/health", headers={"X-Request-ID": "abc123def456"})

    assert resp.headers["X-Request-ID"] == "abc123def456"


async def test_openapi_schema_is_generated(client: AsyncClient) -> None:
    """OpenAPI 文档应能生成，且包含我们定义的两个探针接口。"""
    resp = await client.get("/openapi.json")

    assert resp.status_code == 200
    paths = resp.json()["paths"]
    assert "/api/v1/health" in paths
    assert "/api/v1/ready" in paths
