from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from mozaiksai.control_plane.app_context import AppContextGraphLookupResult, AppContextSummary
from mozaiksai.core.app_context.refresh import (
    BROWNFIELD_DISCOVERY_REFRESH_SEQUENCE,
    ContextRefreshPlan,
)
from mozaiksai.core.auth import UserPrincipal
from mozaiksai.core.auth.adapters import registry as auth_registry
from mozaiksai.core.auth.adapters.jwt_adapter import GenericJWTAdapter, JWTAdapterConfig
from mozaiksai.core.auth.config import clear_auth_config_cache


@pytest.fixture
def studio_client(monkeypatch):
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PROVIDER", "jwt")
    monkeypatch.setenv("AUTH_AUDIENCE", "studio-ownership-test")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")

    from mozaiksai.hosts import studio

    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    jwk.update({"kid": "studio-ownership-test", "alg": "RS256", "use": "sig"})
    adapter = GenericJWTAdapter(config=JWTAdapterConfig(
        jwks_url="https://auth.test/jwks",
        issuer="https://auth.test",
        audience="studio-ownership-test",
    ))
    monkeypatch.setattr(adapter, "_get_jwks_client_async", AsyncMock(return_value=SimpleNamespace(
        get_signing_key=AsyncMock(return_value=jwk),
    )))
    monkeypatch.setattr("mozaiksai.core.auth.dependencies.get_auth_adapter", lambda: adapter)

    class Registry:
        def __init__(self):
            self.lookups = []

        async def get_app_record(self, *, app_id: str, owner_user_id: str):
            self.lookups.append((app_id, owner_user_id))
            owned = (app_id, owner_user_id) in {
                ("alice-app", "alice"),
                ("bob-app", "bob"),
            }
            record = {"app_id": app_id, "owner_user_id": owner_user_id} if owned else None
            return {"app": record}

    registry = Registry()
    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: registry)

    def headers(user_id: str, app_id: str | None = None) -> dict[str, str]:
        now = datetime.now(UTC)
        claims = {
            "sub": user_id,
            "iss": "https://auth.test",
            "aud": "studio-ownership-test",
            "iat": now,
            "exp": now + timedelta(minutes=5),
        }
        if app_id:
            claims["app_id"] = app_id
        token = jwt.encode(
            claims,
            signing_key,
            algorithm="RS256",
            headers={"kid": "studio-ownership-test", "typ": "at+jwt"},
        )
        return {"Authorization": f"Bearer {token}"}

    return studio, TestClient(studio.app, raise_server_exceptions=False), headers, registry


def _selected_app_routes(app_id: str):
    connector = "/api/studio/integrations/connectors"
    context = f"/api/studio/apps/{app_id}/context"
    query = f"?app_id={app_id}"
    plan = ContextRefreshPlan(
        app_id=app_id,
        target_source_refs=[],
        workflow_sequence=BROWNFIELD_DISCOVERY_REFRESH_SEQUENCE,
        mutation_allowed=False,
    ).model_dump(mode="json")
    return [
        ("GET", "/api/studio/dashboard" + query, None),
        ("GET", "/api/studio/integrations" + query, None),
        ("GET", connector + query, None),
        ("POST", connector + query, {"service": "analytics_provider"}),
        ("PATCH", connector + "/analytics_provider" + query, {"notes": "updated"}),
        ("POST", connector + "/analytics_provider/health-check" + query, None),
        ("DELETE", connector + "/analytics_provider" + query, None),
        ("GET", context, None),
        ("POST", context + "/app-intelligence/index", {
            "source_kind": "git_repository", "repo_url": "https://github.com/example/app",
        }),
        ("POST", context + "/source-import", {
            "source_kind": "git_repository", "repo_url": "https://github.com/example/app",
        }),
        ("GET", context + "/app-intelligence/index/latest", None),
        ("GET", context + "/app-intelligence/index/job-1", None),
        ("POST", context + "/validation/run", {"confirm_execution": True}),
        ("POST", context + "/refresh-plan", {"reason": "refresh"}),
        ("POST", context + "/refresh-launch", {"plan": plan, "confirm_launch": True}),
        ("POST", context + "/refresh-complete", {"plan": plan}),
        ("POST", context + "/override", {
            "request_id": "req-1",
            "original_policy_decision": "block_requires_context_refresh",
            "override_decision": "allow_with_warning",
            "reason": "reviewed",
            "reviewer": "bob",
        }),
    ]


def test_selected_app_routes_require_registry_owner_with_signed_tokens(studio_client, monkeypatch) -> None:
    studio, client, headers, registry = studio_client
    routes = _selected_app_routes("alice-app")
    assert len(routes) == 17
    health_check = AsyncMock()
    monkeypatch.setattr(studio, "run_connector_health_check", health_check)

    for method, path, body in routes:
        other = client.request(method, path, headers=headers("bob"), json=body)
        assert other.status_code == 404, (method, path, other.text)

        bound_to_target = client.request(
            method, path, headers=headers("bob", "alice-app"), json=body,
        )
        assert bound_to_target.status_code == 404, (method, path, bound_to_target.text)

        bound_elsewhere = client.request(
            method, path, headers=headers("bob", "bob-app"), json=body,
        )
        assert bound_elsewhere.status_code == 403, (method, path, bound_elsewhere.text)

    assert registry.lookups == [("alice-app", "bob")] * (2 * len(routes))
    health_check.assert_not_awaited()


def test_owned_app_reaches_every_selected_route_with_signed_token(studio_client, monkeypatch) -> None:
    studio, client, headers, registry = studio_client
    app_id = "alice-app"
    routes = _selected_app_routes(app_id)

    class ConnectorStore:
        SCOPE_APP = "app"

        async def get(self, **kwargs):
            return {"service": kwargs["service"], "health": {}}

        async def upsert(self, **kwargs):
            return {"service": kwargs["service"], "health": {}}

    summary = AppContextSummary(app_id=app_id, available=False)

    def dumped(*args, **kwargs):
        return SimpleNamespace(model_dump=lambda **_: {"app_id": app_id})

    monkeypatch.setattr(studio, "ConnectorStore", ConnectorStore)
    monkeypatch.setattr(studio, "build_integrations_summary", AsyncMock(return_value={"app_id": app_id}))
    monkeypatch.setattr(studio, "list_connectors", AsyncMock(return_value=[]))
    monkeypatch.setattr(studio, "patch_connector", AsyncMock(return_value={"service": "analytics_provider", "health": {}}))
    monkeypatch.setattr(studio, "run_connector_health_check", AsyncMock(return_value={"status": "healthy"}))
    monkeypatch.setattr(studio, "delete_connector", AsyncMock(return_value={"deleted": True}))
    monkeypatch.setattr(studio, "get_artifact_store", lambda: object())
    monkeypatch.setattr(studio, "get_current_app_context_summary", AsyncMock(return_value=summary))
    monkeypatch.setattr(studio, "get_current_app_context_graph", AsyncMock(return_value=AppContextGraphLookupResult(graph=None)))
    monkeypatch.setattr(studio, "get_latest_app_intelligence_index_job", AsyncMock(return_value=None))
    monkeypatch.setattr(studio, "get_app_intelligence_index_job", AsyncMock(return_value=object()))
    monkeypatch.setattr(studio, "public_app_intelligence_index_job", lambda job: {"job_id": "job-1"} if job else None)
    monkeypatch.setattr(studio, "_start_studio_app_intelligence_index_job", AsyncMock(return_value={"app_id": app_id, "accepted": True}))
    monkeypatch.setattr(studio, "run_current_app_source_validation", AsyncMock(side_effect=dumped))
    monkeypatch.setattr(studio, "build_context_refresh_request", dumped)
    monkeypatch.setattr(studio, "build_context_refresh_plan", dumped)
    monkeypatch.setattr(studio, "get_session_router", lambda: object())
    monkeypatch.setattr(studio, "launch_context_refresh_plan", AsyncMock(side_effect=dumped))
    monkeypatch.setattr(studio, "complete_context_refresh", AsyncMock(side_effect=dumped))

    for method, path, body in routes:
        for bound_app_id in (None, app_id):
            response = client.request(method, path, headers=headers("alice", bound_app_id), json=body)
            expected = 202 if path.endswith(("/app-intelligence/index", "/source-import")) else 200
            assert response.status_code == expected, (method, path, bound_app_id, response.text)

    assert registry.lookups == [(app_id, "alice")] * (2 * len(routes))


def test_static_dashboard_does_not_authorize_implicit_app_integrations(studio_client, monkeypatch) -> None:
    studio, client, headers, registry = studio_client
    monkeypatch.setattr(studio.platform_app, "_resolve_default_app_id", lambda: "alice-app")
    monkeypatch.setattr(studio, "build_integrations_summary", AsyncMock(return_value={"app_id": "alice-app"}))
    monkeypatch.setattr(studio, "list_connectors", AsyncMock(return_value=[]))

    owned = client.get("/api/studio/integrations?app_id=alice-app", headers=headers("alice"))
    assert owned.status_code == 200
    assert ("alice-app", "alice") in registry.lookups

    default_dashboard = client.get("/api/studio/dashboard", headers=headers("bob"))
    default_integrations = client.get("/api/studio/integrations", headers=headers("bob"))
    default_connectors = client.get("/api/studio/integrations/connectors", headers=headers("bob"))
    assert [response.status_code for response in (
        default_dashboard, default_integrations, default_connectors,
    )] == [200, 404, 404]
    assert registry.lookups == [("alice-app", "alice"), ("alice-app", "bob"), ("alice-app", "bob")]
    studio.build_integrations_summary.assert_awaited_once_with(app_id="alice-app")
    studio.list_connectors.assert_not_awaited()

    claimed_without_selector = client.get("/api/studio/dashboard", headers=headers("bob", "alice-app"))
    assert claimed_without_selector.status_code == 404
    assert registry.lookups[-1] == ("alice-app", "bob")

    assert client.get("/api/studio/integrations", headers=headers("alice")).status_code == 200
    assert client.get("/api/studio/integrations/connectors", headers=headers("alice")).status_code == 200


def test_implicit_default_connector_routes_reject_non_owner_before_side_effects(studio_client, monkeypatch) -> None:
    studio, client, headers, registry = studio_client
    monkeypatch.setattr(studio.platform_app, "_resolve_default_app_id", lambda: "alice-app")
    methods = {
        "list_connectors": AsyncMock(return_value=[]),
        "save_connector": AsyncMock(),
        "patch_connector": AsyncMock(),
        "run_connector_health_check": AsyncMock(),
        "delete_connector": AsyncMock(),
    }
    for name, mock in methods.items():
        monkeypatch.setattr(studio, name, mock)

    connector = "/api/studio/integrations/connectors"
    routes = [
        ("GET", connector, None),
        ("POST", connector, {"service": "analytics_provider", "secret_value": "synthetic-secret"}),
        ("PATCH", connector + "/analytics_provider", {"notes": "overwritten"}),
        ("POST", connector + "/analytics_provider/health-check", None),
        ("DELETE", connector + "/analytics_provider", None),
    ]
    for method, path, body in routes:
        response = client.request(method, path, headers=headers("bob"), json=body)
        assert response.status_code == 404, (method, path, response.text)

    assert registry.lookups == [("alice-app", "bob")] * len(routes)
    for mock in methods.values():
        mock.assert_not_awaited()


def test_local_development_uses_the_single_developer_as_registry_owner(monkeypatch) -> None:
    from mozaiksai.hosts import studio

    for name in auth_registry._ALL_AUTH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("AUTH_ANON_ACCESS", "local")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setattr(studio.platform_app, "_DEFAULT_PROFILE_USER_ID", "demo-user")
    clear_auth_config_cache()
    auth_registry.reset_auth_adapter()

    class Registry:
        def __init__(self):
            self.lookups = []

        async def get_app_record(self, *, app_id: str, owner_user_id: str):
            self.lookups.append((app_id, owner_user_id))
            record = {"app_id": app_id} if (app_id, owner_user_id) == ("owned-app", "demo-user") else None
            return {"app": record}

    registry = Registry()
    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: registry)
    client = TestClient(
        studio.app, raise_server_exceptions=False,
        client=("127.0.0.1", 50000), base_url="http://localhost:8000",
    )
    try:
        owned = client.get("/api/studio/dashboard?app_id=owned-app")
        foreign = client.get("/api/studio/dashboard?app_id=foreign-app")
        assert (owned.status_code, foreign.status_code) == (200, 404)
        assert registry.lookups == [("owned-app", "demo-user"), ("foreign-app", "demo-user")]
    finally:
        clear_auth_config_cache()
        auth_registry.reset_auth_adapter()


def test_build_dashboard_link_validates_signed_identity_and_saved_target(studio_client, monkeypatch):
    studio, client, headers, registry = studio_client
    binding = {
        "build_registry_id": "alice-registry", "target_app_id": "alice-app",
        "build_id": "alice-build", "phase": "genesis",
    }

    async def owned_binding(*, app_id, owner_user_id, chat_id):
        if (app_id, owner_user_id, chat_id) != ("factory", "alice", "alice-chat"):
            return None
        return binding

    async def owned_record(*, build_registry_id, owner_user_id):
        if (build_registry_id, owner_user_id) != ("alice-registry", "alice"):
            return {"app": None}
        return {"app": {"app_id": "alice-app", "chat_app_id": "factory"}}

    monkeypatch.setattr(registry, "repo", SimpleNamespace(get_owned_chat_binding=owned_binding, get_owned_document_session=AsyncMock(return_value=None)), raising=False)
    monkeypatch.setattr(registry, "get_app_record", owned_record)
    monkeypatch.setattr(studio, "resolve_app_root", lambda: Path(__file__).resolve().parents[1] / "factory_app/app")
    path = "/api/studio/build/dashboard-link?chat_id=alice-chat&app_id=bob-app"
    response = client.get(path, headers=headers("alice", "factory"))
    assert response.status_code == 200
    assert response.json() == {"path": "/apps/alice-app/overview"}
    for user in ("joined-member", "bob"):
        response = client.get(path, headers=headers(user, "factory"))
        assert response.status_code == 404
        assert "alice-app" not in response.text
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401


def test_host_bound_signed_builder_can_read_shared_dashboard_manifest(studio_client, monkeypatch):
    studio, client, headers, registry = studio_client
    monkeypatch.setattr(studio.app.state, "loaded_app_id", "factory", raising=False)
    response = client.get("/api/studio/dashboard", headers=headers("builder", "factory"))
    assert response.status_code == 200
    assert registry.lookups == []
    response = client.get("/api/studio/dashboard?app_id=alice-app", headers=headers("builder", "factory"))
    assert response.status_code == 403


def test_selected_dashboard_connectors_check_ownership_before_every_operation(studio_client, monkeypatch):
    studio, client, headers, registry = studio_client
    host = "studio-test"
    monkeypatch.setattr(studio.app.state, "loaded_app_id", host, raising=False)
    calls = {}

    async def get_app(*, app_id, owner_user_id):
        if app_id != f"{owner_user_id}-app":
            return {"app": None}
        return {"app": {
            "app_id": app_id, "owner_user_id": owner_user_id, "chat_app_id": host,
            "build_registry_id": f"reg-{owner_user_id}",
        }}

    monkeypatch.setattr(registry, "get_app_record", get_app)
    for name in ("list_connectors", "patch_connector", "run_connector_health_check", "delete_connector"):
        calls[name] = AsyncMock()
        monkeypatch.setattr(studio, name, calls[name])

    base = "/api/studio/integrations/connectors"
    selection = {"dashboard_app_id": "alice-app"}
    routes = [
        ("GET", base, None), ("POST", base, {"service": "example"}),
        ("PATCH", base + "/example", {"notes": "updated"}),
        ("POST", base + "/example/health-check", None), ("DELETE", base + "/example", None),
    ]
    for method, path, data in routes:
        foreign = client.request(method, path, params=selection, json=data, headers=headers("bob", host))
        assert foreign.status_code == 404, (method, path, foreign.text)
        anonymous = client.request(method, path, params=selection, json=data)
        assert anonymous.status_code == 401
        ambiguous = client.request(method, path, params={**selection, "app_id": host},
                                   headers=headers("alice", host), json=data)
        assert ambiguous.status_code == 400
    for call in calls.values():
        call.assert_not_awaited()

    from factory_app.app.modules.workspace_integrations.backend.repo import (
        IntegrationDeclarationsRepo,
    )

    declarations = AsyncMock(return_value=[
        {"service": "example", "optional": True, "removable": True, "workspace_status": "configured",
         "required_fields": [{"password": "sensitive-placeholder"}]},
        {"service": "removed", "removed": True},
    ])
    monkeypatch.setattr(IntegrationDeclarationsRepo, "__init__", lambda self: None)
    monkeypatch.setattr(IntegrationDeclarationsRepo, "get_for_app", declarations)
    monkeypatch.setattr(studio, "get_connector_backend_summary", AsyncMock(return_value={
        "configured": True, "vault_name": "sensitive-placeholder",
    }))
    calls["list_connectors"].return_value = [{
        "service": "example", "ready": True, "secret_available": True,
        "secret_name": "sensitive-placeholder", "public_config": {"key": "sensitive-placeholder"},
    }]

    selected = client.get(base, params=selection, headers=headers("alice", host))
    assert selected.status_code == 200, selected.text
    assert "sensitive-placeholder" not in selected.text and "workspace_status" not in selected.text
    body = selected.json()
    assert body["app_id"] == "alice-app"
    assert body["connectors"] == [{"service": "example", "secret_available": True, "ready": True, "health": {}}]
    assert body["credential_storage_available"] is True
    assert len(body["declarations"]) == 1 and body["declarations"][0]["removable"] is False
    assert body["declarations"][0]["service"] == "example"
    assert all(set(entry) == {"id", "name", "category"} for entry in body["catalog"])
    declarations.assert_awaited_once_with(app_id="alice-app")
    calls["list_connectors"].assert_awaited_once_with(scope="app", scope_id="alice-app")

    monkeypatch.setattr(studio, "save_connector", AsyncMock(return_value={
        "success": False, "error": "sensitive-placeholder",
    }))
    for method, path in [("POST", base), ("PATCH", base + "/example")]:
        monkeypatch.setattr(studio.ConnectorStore, "get", AsyncMock(return_value={"service": "example"}))
        data = {"secret_value": "disposable-placeholder"}
        if method == "POST":
            data["service"] = "example"
        failed = client.request(method, path, params=selection, headers=headers("alice", host), json=data)
        assert failed.status_code == 503, failed.text
        assert "sensitive-placeholder" not in failed.text and "disposable-placeholder" not in failed.text
    calls["patch_connector"].assert_not_awaited()


@pytest.mark.parametrize("service", ["", "   ", "."])
def test_connector_creation_requires_an_addressable_service(studio_client, monkeypatch, service):
    studio, client, headers, _ = studio_client
    monkeypatch.setattr(studio.app.state, "loaded_app_id", "alice-app", raising=False)
    patch = AsyncMock()
    save = AsyncMock()
    monkeypatch.setattr(studio, "patch_connector", patch)
    monkeypatch.setattr(studio, "save_connector", save)
    for selector in ("app_id", "dashboard_app_id"):
        response = client.post(
            "/api/studio/integrations/connectors",
            params={selector: "alice-app"},
            headers=headers("alice", "alice-app"),
            json={"service": service, "secret_value": "disposable-placeholder"},
        )
        assert response.status_code == 400
    patch.assert_not_awaited()
    save.assert_not_awaited()


@pytest.fixture
def dashboard_portal(monkeypatch):
    from mozaiksai.hosts import studio

    state = {"user": "alice", "host": "studio"}
    record = {"owner_user_id": "alice", "chat_app_id": "studio", "app_id": "notes",
              "build_registry_id": "reg-notes", "name": "Notes"}
    binding = {"dashboard_app_id": "hosted-notes", "target_app_id": "notes", "build_registry_id": "reg-notes"}

    async def get_record(*, owner_user_id, app_id=None, build_registry_id=None):
        owned = owner_user_id == record["owner_user_id"]
        matches = (app_id == record["app_id"] or build_registry_id == record["build_registry_id"])
        return {"app": record if owned and matches else None}

    async def get_bindings(*, host_app_id, owner_user_id, dashboard_app_id=None, build_registry_ids=None):
        selected = dashboard_app_id == "hosted-notes" or (build_registry_ids and "reg-notes" in build_registry_ids)
        return [binding] if host_app_id == "studio" and owner_user_id == "alice" and selected else []

    async def list_apps(*, owner_user_id):
        if owner_user_id != "alice":
            return {"apps": []}
        return {"apps": [record, {**record, "app_id": "old-app", "build_registry_id": "old-reg"}]}

    async def portfolio(apps, window):
        return {"apps": apps}

    def principal():
        return UserPrincipal(user_id=state["user"], roles=["user"], app_id=state["host"],
                             email=None, name=None, scopes=[], raw_claims={}, auth_provenance="token_validated")

    registry = SimpleNamespace(get_app_record=get_record, list_apps=list_apps)
    analytics = SimpleNamespace(app_analytics=AsyncMock(return_value={"metrics": {}}),
                                metric_detail=AsyncMock(return_value={"value": {}}), portfolio=portfolio)
    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: registry)
    monkeypatch.setattr(studio, "_get_owner_analytics_service", lambda: analytics)
    monkeypatch.setattr(studio.app.state, "loaded_app_id", "studio", raising=False)
    monkeypatch.setattr(studio.app.state, "list_studio_app_bindings", get_bindings, raising=False)
    monkeypatch.setitem(studio.app.dependency_overrides, studio.require_studio_user, principal)
    return SimpleNamespace(client=TestClient(studio.app), state=state, binding=binding, record=record,
                           analytics=analytics, app=studio.app)


@pytest.mark.parametrize("endpoint,method", [("", "app_analytics"), ("/metrics/mrr", "metric_detail")])
def test_dashboard_and_native_analytics_read_the_same_owned_target(dashboard_portal, endpoint, method):
    p = dashboard_portal
    url = "/api/studio/analytics/apps/"
    assert p.client.get(url + "hosted-notes" + endpoint, params={"reference": "dashboard"}).status_code == 200
    assert p.client.get(url + "notes" + endpoint).status_code == 200
    calls = getattr(p.analytics, method).await_args_list
    assert [call.args[0]["app_id"] if method == "app_analytics" else call.kwargs["app"]["app_id"]
            for call in calls] == ["notes", "notes"]
    assert p.client.get(url + "notes" + endpoint, params={"reference": "dashboard"}).status_code == 404
    p.state["user"] = "bob"
    assert p.client.get(url + "hosted-notes" + endpoint, params={"reference": "dashboard"}).status_code == 404
    assert p.client.get(url + "notes" + endpoint).status_code == 404
    assert getattr(p.analytics, method).await_count == 2


def test_portfolio_keeps_metrics_but_only_links_verified_host_bindings(dashboard_portal):
    p = dashboard_portal
    response = p.client.get("/api/studio/analytics/portfolio")
    assert response.status_code == 200
    assert [(r["app_id"], r["dashboard_app_id"]) for r in response.json()["apps"]] == [
        ("notes", "hosted-notes"), ("old-app", None),
    ]
    p.state["user"] = "bob"
    assert p.client.get("/api/studio/analytics/portfolio").json()["apps"] == []


@pytest.mark.parametrize("field,value", [("build_registry_id", "wrong"), ("target_app_id", "wrong"),
                                         ("dashboard_app_id", "other"), ("target_app_id", "../bad")])
def test_disagreement_between_registries_fails_closed(dashboard_portal, field, value):
    p = dashboard_portal
    p.binding[field] = value
    assert p.client.get("/api/studio/analytics/apps/hosted-notes?reference=dashboard").status_code == 404
    p.analytics.app_analytics.assert_not_awaited()


def test_foreign_host_is_denied_even_for_same_subject(dashboard_portal):
    p = dashboard_portal
    p.state["host"] = "foreign"
    assert p.client.get("/api/studio/analytics/apps/hosted-notes?reference=dashboard").status_code == 403
    p.state["host"] = "studio"
    p.record["chat_app_id"] = "foreign"
    assert p.client.get("/api/studio/analytics/apps/hosted-notes?reference=dashboard").status_code == 404
    p.analytics.app_analytics.assert_not_awaited()


def test_stock_saved_app_needs_no_host_projection(dashboard_portal, monkeypatch):
    p = dashboard_portal
    monkeypatch.delattr(p.app.state, "list_studio_app_bindings")
    assert p.client.get("/api/studio/analytics/apps/notes?reference=dashboard").status_code == 200
    assert p.client.get("/api/studio/analytics/portfolio").json()["apps"][0]["dashboard_app_id"] == "notes"


def test_outbound_only_host_cannot_treat_a_route_as_a_factory_target(dashboard_portal, monkeypatch):
    p = dashboard_portal
    monkeypatch.delattr(p.app.state, "list_studio_app_bindings")
    monkeypatch.setattr(p.app.state, "resolve_studio_dashboard_app_id", AsyncMock(), raising=False)
    assert p.client.get("/api/studio/analytics/apps/notes?reference=dashboard").status_code == 404
    assert p.client.get("/api/studio/analytics/portfolio").json()["apps"][0]["dashboard_app_id"] is None
    assert p.client.get("/api/studio/analytics/apps/notes").status_code == 200


def test_ambiguous_registration_withholds_the_link_and_denies_selection(dashboard_portal, monkeypatch):
    p = dashboard_portal
    monkeypatch.setattr(p.app.state, "list_studio_app_bindings", AsyncMock(return_value=[p.binding, p.binding]))
    assert p.client.get("/api/studio/analytics/apps/hosted-notes?reference=dashboard").status_code == 404
    assert p.client.get("/api/studio/analytics/portfolio").json()["apps"][0]["dashboard_app_id"] is None
