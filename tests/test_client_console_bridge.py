from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _enable_client_console_bridge(monkeypatch):
    monkeypatch.setenv("CLIENT_CONSOLE_BRIDGE_ENABLED", "true")


@pytest.fixture
def runtime_client(monkeypatch):
    import mozaiksai.hosts.runtime as runtime

    async def _noop_startup():
        return None

    async def _noop_shutdown():
        return None

    monkeypatch.setattr(runtime, "_runtime_startup", _noop_startup)
    monkeypatch.setattr(runtime, "_runtime_shutdown", _noop_shutdown)
    with TestClient(runtime.app) as client:
        yield client


def test_client_console_bridge_ingests_logs(runtime_client, caplog):
    payload = {
        "source": "browser_console",
        "reason": "manual",
        "metadata": {
            "app_id": "demo-app",
            "chat_id": "chat-123",
            "workflow_name": "ExistingAppDiscovery",
            "pathname": "/chat",
        },
        "entries": [
            {
                "level": "info",
                "method": "info",
                "message": "artifact_loading_started",
                "args": ["artifact", {"component": "AppIntelligenceOverviewCard"}],
                "timestamp": "2026-08-02T11:15:00.000Z",
                "app_id": "demo-app",
                "chat_id": "chat-123",
                "workflow_name": "ExistingAppDiscovery",
                "pathname": "/chat",
            }
        ],
    }

    with caplog.at_level(logging.INFO):
        response = runtime_client.post("/api/debug/client-console", json=payload)

    assert response.status_code == 200
    assert response.json() == {"status": "accepted", "entries": 1}
    assert any(
        record.name == "mozaiks.workflow.frontend.browser_console"
        and "artifact_loading_started" in record.getMessage()
        for record in caplog.records
    )


def _set_console_flag_environment(monkeypatch, environment, raw):
    if environment is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", environment)
    if raw is None:
        monkeypatch.delenv("CLIENT_CONSOLE_BRIDGE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("CLIENT_CONSOLE_BRIDGE_ENABLED", raw)


@pytest.mark.parametrize("raw", [None, "", " \t "], ids=["unset", "empty", "blank"])
@pytest.mark.parametrize(
    ("environment", "expected"),
    [(None, True), ("development", True), ("production", False), ("PRODUCTION", False)],
    ids=["default-development", "development", "production", "uppercase-production"],
)
def test_client_console_bridge_default_flag(monkeypatch, environment, raw, expected):
    from mozaiksai.core.client_console import client_console_bridge_enabled

    _set_console_flag_environment(monkeypatch, environment, raw)

    assert client_console_bridge_enabled() is expected


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        (" TrUe ", True),
        ("YES", True),
        ("On", True),
        ("0", False),
        (" false ", False),
        ("NO", False),
        ("oFf", False),
        ("unexpected", False),
    ],
)
def test_client_console_bridge_explicit_flag(monkeypatch, environment, raw, expected):
    from mozaiksai.core.client_console import client_console_bridge_enabled

    _set_console_flag_environment(monkeypatch, environment, raw)

    assert client_console_bridge_enabled() is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["platform", "studio", "user"])
@pytest.mark.parametrize(
    ("environment", "raw", "expected"),
    [
        ("production", None, False),
        ("development", None, True),
        ("production", " ON ", True),
        ("development", "FaLsE", False),
    ],
    ids=["production-default", "development-default", "explicit-on", "explicit-off"],
)
async def test_shell_console_bridge_flag_is_server_owned(
    monkeypatch, tmp_path, surface, environment, raw, expected
):
    from mozaiksai.core.client_console import client_console_bridge_enabled
    from mozaiksai.hosts import shell_config

    app_root = tmp_path / "app"
    (app_root / "config").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({
            "appId": "console-test-app",
            "appName": "Console fixture",
            "client_console_bridge_enabled": not expected,
        }),
        encoding="utf-8",
    )
    shell_path = app_root / "config" / "shell.json"
    shell_path.write_text(
        json.dumps({
            "header": {"show": False},
            "client_console_bridge_enabled": not expected,
        }),
        encoding="utf-8",
    )
    (app_root / "config" / "ai.json").write_text("{}", encoding="utf-8")

    async def _auth_projection(_contract, *, client_scope=None):
        return {"runtime": {"enabled": False}}

    monkeypatch.setattr(shell_config, "resolve_app_root", lambda: app_root)
    monkeypatch.setattr(shell_config, "resolve_active_app_root", lambda: app_root)
    monkeypatch.setattr(shell_config, "resolve_factory_app_root", lambda: None)
    monkeypatch.setattr(shell_config, "_resolve_app_manifest_path", lambda: app_root / "app.json")
    monkeypatch.setattr(shell_config, "_resolve_shell_config_path", lambda: shell_path)
    monkeypatch.setattr(shell_config, "build_app_auth_projection", _auth_projection)
    monkeypatch.setattr(shell_config, "resolve_runtime_ai_config", lambda config, **_kwargs: config)
    for loader in (
        "_load_ui_route_manifest_pages",
        "_load_page_schema_routes",
        "_load_workflow_entrypoint_pages",
    ):
        monkeypatch.setattr(shell_config, loader, lambda _root: [])
    _set_console_flag_environment(monkeypatch, environment, raw)

    result = await shell_config.build_shell_config(surface=surface)

    assert result["appId"] == "console-test-app"
    assert result["header"] == {"show": False}
    assert result["surface"] == surface
    assert result["client_console_bridge_enabled"] is expected
    assert result["client_console_bridge_enabled"] is client_console_bridge_enabled()


@pytest.mark.parametrize(
    ("environment", "raw"),
    [("production", " TrUe "), ("development", None)],
    ids=["production-explicit-on", "development-default"],
)
def test_client_console_bridge_enabled_ingest_matches_flag(
    runtime_client, monkeypatch, caplog, environment, raw
):
    from mozaiksai.core.client_console import client_console_bridge_enabled

    _set_console_flag_environment(monkeypatch, environment, raw)
    assert client_console_bridge_enabled() is True
    payload = {
        "source": "browser_console",
        "entries": [{"level": "info", "message": "enabled_server_flag"}],
    }

    with caplog.at_level(logging.INFO):
        response = runtime_client.post("/api/debug/client-console", json=payload)

    assert response.status_code == 200
    assert response.json() == {"status": "accepted", "entries": 1}
    assert sum(
        record.name == "mozaiks.workflow.frontend.browser_console"
        and "enabled_server_flag" in record.getMessage()
        for record in caplog.records
    ) == 1


@pytest.mark.parametrize(
    "body",
    [b"not-json", b'{"entries":[{"message":"must-not-be-logged"}]}'],
    ids=["malformed-json", "valid-console-entry"],
)
def test_client_console_bridge_disabled_before_reading_or_logging(
    runtime_client, monkeypatch, caplog, body
):
    import mozaiksai.hosts.runtime as runtime
    from mozaiksai.core.client_console import client_console_bridge_enabled

    _set_console_flag_environment(monkeypatch, "development", "false")
    assert client_console_bridge_enabled() is False
    parse_calls = []
    logger_calls = []

    async def _unexpected_json(_request):
        parse_calls.append(True)
        raise AssertionError("Disabled console endpoint must not parse the body")

    def _unexpected_logger(*_args, **_kwargs):
        logger_calls.append(True)
        raise AssertionError("Disabled console endpoint must not create a workflow logger")

    monkeypatch.setattr(runtime.Request, "json", _unexpected_json)
    monkeypatch.setattr(runtime, "get_workflow_logger", _unexpected_logger)

    with caplog.at_level(logging.INFO):
        response = runtime_client.post(
            "/api/debug/client-console", content=body, headers={"content-type": "application/json"}
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "Client console bridge disabled"}
    assert parse_calls == []
    assert logger_calls == []
    assert not any(
        record.name == "mozaiks.workflow.frontend.browser_console" for record in caplog.records
    )
