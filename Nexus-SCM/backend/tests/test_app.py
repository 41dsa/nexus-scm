import asyncio

import httpx
from app.main import create_app


def _get(path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, headers=headers)

    return asyncio.run(run())


def test_health_and_trace_header() -> None:
    response = _get("/api/health", headers={"X-Trace-Id": "tr-test-001"})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Trace-Id"] == "tr-test-001"


def test_unknown_route_uses_problem_envelope() -> None:
    response = _get("/api/not-a-route")
    assert response.status_code == 404
    body = response.json()
    assert set(body) == {"code", "message", "trace", "retryable"}
    assert body["code"] == "NOT_VISIBLE"
    assert body["retryable"] is False
