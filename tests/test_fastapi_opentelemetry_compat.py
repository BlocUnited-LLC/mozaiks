"""A FastAPI app must serve a request with the OpenTelemetry the runtime installs.

OpenTelemetry 1.46.0 made ``get_logger``'s ``version`` and ``logger_provider``
arguments keyword-only, and FastAPI 0.165.0 and 0.165.1 pass them positionally,
so every request raised a TypeError. FastAPI 0.165.2 passes keywords, so
pyproject.toml and requirements.txt require it and no longer cap OpenTelemetry;
this test fails if a resolved pair breaks request handling again.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_fastapi_serves_a_request_with_the_installed_opentelemetry() -> None:
    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
