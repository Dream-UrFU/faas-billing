from httpx import AsyncClient


async def test_healthz(client: AsyncClient) -> None:
    response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"]


async def test_readyz_when_dependencies_answer(client: AsyncClient) -> None:
    response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"postgres": "ok", "nats": "ok"}}


async def test_readyz_when_nats_is_down(
    client: AsyncClient, probe_results: dict[str, bool | Exception]
) -> None:
    probe_results["nats"] = False

    response = await client.get("/readyz")

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "unavailable"
    assert "nats" in error["message"]
    assert "postgres" not in error["message"]


async def test_readyz_when_probe_raises(
    client: AsyncClient, probe_results: dict[str, bool | Exception]
) -> None:
    probe_results["postgres"] = ConnectionRefusedError("connection refused")

    response = await client.get("/readyz")

    assert response.status_code == 503
    assert "postgres" in response.json()["error"]["message"]


async def test_docs_and_openapi(client: AsyncClient) -> None:
    docs = await client.get("/docs")
    spec = await client.get("/openapi.json")

    assert docs.status_code == 200
    assert "text/html" in docs.headers["content-type"]
    assert spec.status_code == 200
    assert spec.json()["info"]["title"] == "FaaS-биллинг"


async def test_metrics(client: AsyncClient) -> None:
    await client.get("/healthz")

    response = await client.get("/metrics")

    assert response.status_code == 200
    assert "http_request_duration_seconds" in response.text


async def test_cors_allows_configured_origin(client: AsyncClient) -> None:
    response = await client.options(
        "/healthz",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )

    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


async def test_cors_rejects_unknown_origin(client: AsyncClient) -> None:
    response = await client.options(
        "/healthz",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )

    assert "access-control-allow-origin" not in response.headers
