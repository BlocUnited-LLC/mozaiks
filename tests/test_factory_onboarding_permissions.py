"""Canonical Factory self-onboarding through JWT HTTP dispatch and persistence guards.

The storage driver is isolated memory; authentication, router, module, ownership
guard, service and repository are production code. No provider or Mongo service.
"""
from __future__ import annotations

import json
import sys
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

from factory_app.app.modules.user_onboarding.backend.policy import factory_onboarding_scope
from mozaiksai.core.auth.adapters import registry as auth_registry
from mozaiksai.core.auth.adapters.jwt_adapter import GenericJWTAdapter, JWTAdapterConfig
from mozaiksai.core.auth.config import clear_auth_config_cache
from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.runtime.app.module_loader import ModuleLoader
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.runtime.persistence import PersistencePrincipal
from mozaiksai.core.runtime.persistence.intent_loader import load_data_contract
from mozaiksai.hosts.routers import modules
from mozaiksai.resources import resolve_factory_app_root

FACTORY = resolve_factory_app_root() / "app"
APP_ID = json.loads((FACTORY / "app.json").read_text())["appId"]


def _equalities(query):
    return {key: value for key, value in query.items() if not key.startswith("$")} | {
        key: value for part in query.get("$and", []) for key, value in _equalities(part).items()
    }


class _Records:
    def __init__(self):
        self.rows = []

    async def find_one(self, query, projection=None, **_):
        terms = _equalities(query)
        return deepcopy(next((row for row in self.rows if all(row.get(k) == v for k, v in terms.items())), None))

    async def update_one(self, query, update, *, upsert=False, **_):
        terms = _equalities(query)
        row = next((row for row in self.rows if all(row.get(k) == v for k, v in terms.items())), None)
        if row is None and upsert:
            row = deepcopy(terms)
            row.update(deepcopy(update.get("$setOnInsert", {})))
            self.rows.append(row)
        if row is not None:
            row.update(deepcopy(update.get("$set", {})))
        return SimpleNamespace(matched_count=int(row is not None))


class _Database:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, _Records())


class _MemoryClient:
    def __init__(self):
        self.databases = {}

    def __getitem__(self, name):
        return self.databases.setdefault(name, _Database())

    def rows(self):
        return deepcopy([row for db in self.databases.values() for col in db.collections.values() for row in col.rows])


class _Audit:
    async def log_module_action(self, **_):
        pass


@pytest.fixture
def runtime(monkeypatch):
    paths, imported = list(sys.path), dict(sys.modules)
    for name in auth_registry._ALL_AUTH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "ENV": "test", "ENVIRONMENT": "test", "AUTH_ENABLED": "true", "AUTH_PROVIDER": "jwt",
        "AUTH_ISSUER": "https://auth.test", "AUTH_AUDIENCE": "studio-api",
        "AUTH_JWKS_URL": "https://auth.test/jwks",
    }.items():
        monkeypatch.setenv(name, value)
    clear_auth_config_cache()
    auth_registry.reset_auth_adapter()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "deterministic-fixture-key-id", "alg": "RS256", "use": "sig"})
    adapter = GenericJWTAdapter(config=JWTAdapterConfig(
        jwks_url="https://auth.test/jwks", issuer="https://auth.test", audience="studio-api",
    ))
    monkeypatch.setattr(adapter, "_get_jwks_client_async", AsyncMock(return_value=SimpleNamespace(
        get_signing_key=AsyncMock(return_value=jwk),
    )))
    monkeypatch.setattr("mozaiksai.core.auth.dependencies.get_auth_adapter", lambda: adapter)

    from mozaiksai.hosts.studio import register_studio_platform_hooks

    hooks = PlatformHookRegistry()
    hooks._loaded = True
    register_studio_platform_hooks(hooks)
    storage = _MemoryClient()
    loaded = ModuleLoader(str(FACTORY)).load("user_onboarding")
    executor = ModuleExecutor(
        platform_hooks=hooks, audit_logger=_Audit(), data_contract=load_data_contract(FACTORY),
        persistence_client=storage, persistence_database="isolated-onboarding",
    )
    executor.register_loaded_module(loaded)
    app = FastAPI()
    app.state.loaded_app_id, app.state.loaded_app_root = APP_ID, FACTORY
    app.state.executor_registry = SimpleNamespace(module_executor=executor)
    app.state.module_action_surfaces = {loaded.name: loaded.action_api_surface_map}
    app.include_router(modules.router)
    app.dependency_overrides[modules.module_dispatch_environment] = lambda: modules.ModuleDispatchEnvironment(
        authentication_enabled=True, platform_hooks=hooks, record_invocation=lambda **_: None,
        persistence_principal=PersistencePrincipal.from_authenticated_user,
    )

    def headers(user="alice", **overrides):
        claims = {
            "sub": user, "iss": "https://auth.test", "aud": "studio-api",
            "exp": int(time.time()) + 300, "app_id": APP_ID, "scope": "openid", **overrides,
        }
        return {"Authorization": "Bearer " + jwt.encode(
            claims, key, algorithm="RS256", headers={"kid": jwk["kid"], "typ": "at+jwt"},
        )}

    try:
        yield app, storage, headers, hooks
    finally:
        clear_auth_config_cache()
        auth_registry.reset_auth_adapter()
        sys.path[:] = paths
        for name in list(sys.modules):
            if name in {"services", "modules"} or name.startswith(("services.", "modules.", "mozaiks_runtime_module_")):
                if name in imported:
                    sys.modules[name] = imported[name]
                else:
                    sys.modules.pop(name, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("roles", [[], ["user"]])
async def test_signed_ordinary_user_first_read_write_and_isolation(runtime, roles):
    app, storage, headers, _ = runtime
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        async def call(action="get_onboarding_status", *, user="alice", params=None):
            return await client.post(f"/api/modules/user_onboarding/{action}",
                                     json={"params": params or {}}, headers=headers(user, roles=roles))

        assert storage.rows() == []
        first = await call()
        assert first.status_code == 200
        assert first.json()["progress"] == 0 and first.json()["completed_at"] is None
        assert len(storage.rows()) == 1 and storage.rows()[0]["user_id"] == "alice"
        assert storage.rows()[0]["app_id"] == APP_ID
        assert (await call()).json() == first.json()
        completed = await call("complete_step", params={"step_id": "create_app"})
        assert completed.status_code == 200 and completed.json()["progress"] == 33
        assert (await call("dismiss_onboarding")).status_code == 200
        own = (await call()).json()
        assert own["dismissed"] is True and own["completed_at"] is None
        other = await call(user="bob")
        assert other.status_code == 200 and other.json()["progress"] == 0
        assert other.json()["dismissed"] is False
        assert (await call()).json() == own
        assert {row["user_id"] for row in storage.rows()} == {"alice", "bob"}


@pytest.mark.asyncio
async def test_unsigned_foreign_scope_and_invalid_token_never_write(runtime):
    app, storage, headers, _ = runtime
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        endpoint = "/api/modules/user_onboarding/get_onboarding_status"
        for action, params in [
            ("get_onboarding_status", {}), ("complete_step", {"step_id": "create_app"}),
            ("dismiss_onboarding", {}),
        ]:
            response = await client.post(f"/api/modules/user_onboarding/{action}", json={"params": params})
            assert response.status_code == 403
            assert storage.rows() == []
        for query, body, auth in [
            ("?user_id=bob", {}, headers()),
            ("?app_id=other-app", {}, headers()),
            ("", {"context": {"user_id": "bob"}}, headers()),
            ("", {"user_id": "bob"}, headers()),
            ("?tenant_id=other-tenant", {}, headers(tenant_id="own-tenant")),
            ("?workspace_id=other-workspace", {}, headers(workspace_id="own-workspace")),
            ("", {}, headers(app_id="other-app")),
            ("", {}, {"Authorization": "Bearer invalid.test.fixture"}),
        ]:
            response = await client.post(endpoint + query, json=body, headers=auth)
            assert response.status_code in {401, 403}
            assert storage.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("active_root", [None, FACTORY.parent / "copied-app", FACTORY.parent / "hosted-app"])
async def test_other_hosts_do_not_inherit_factory_grants(runtime, active_root):
    app, storage, headers, _ = runtime
    app.state.loaded_app_root = active_root
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await client.post("/api/modules/user_onboarding/get_onboarding_status", json={}, headers=headers())
        assert response.status_code == 403
        assert storage.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_kind", ["module_scope_resolver", "module_permission_resolver"])
async def test_later_host_narrowing_remains_authoritative(runtime, hook_kind):
    app, storage, headers, hooks = runtime
    hooks.register_bundle({hook_kind: lambda **_: {"permissions": []} if hook_kind == "module_scope_resolver" else []},
                          source="test.deployer")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await client.post("/api/modules/user_onboarding/get_onboarding_status", json={}, headers=headers())
        assert response.status_code == 403
        assert storage.rows() == []


def _principal(**overrides):
    return UserPrincipal(
        user_id="alice", email=None, name=None, roles=[], scopes=["openid"], raw_claims={},
        **{"auth_provenance": "token_validated", "app_id": APP_ID, **overrides},
    )


def _policy(principal=None, *, root=FACTORY, action="get_onboarding_status", module="user_onboarding", scope=None):
    return factory_onboarding_scope(
        principal=principal, module_name=module, action_name=action,
        requested_scope=scope or {"app_id": APP_ID, "user_id": "alice"},
        request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(loaded_app_root=root, loaded_app_id=APP_ID))),
        default_permissions=["openid"],
    )


@pytest.mark.parametrize("action, permission", [
    ("get_onboarding_status", "onboarding.read"), ("complete_step", "onboarding.manage"),
    ("dismiss_onboarding", "onboarding.manage"),
])
def test_exact_action_grant_does_not_change_principal(action, permission):
    principal = _principal()
    before = deepcopy(vars(principal))
    assert _policy(principal, action=action) == {"permissions": ["openid", permission]}
    assert vars(principal) == before


@pytest.mark.parametrize("root", [None, str(FACTORY), FACTORY.parent / "copied-app", FACTORY.parent / "hosted-app"])
def test_other_active_roots_have_no_implicit_grant(root):
    assert _policy(_principal(), root=root) is None


@pytest.mark.parametrize("principal", [
    None, _principal(auth_provenance="anonymous"), _principal(auth_provenance="local_development"),
    SimpleNamespace(is_authenticated=True, user_id="alice"),
])
def test_only_real_authenticated_principal_gets_a_grant(principal):
    assert _policy(principal) is None


def test_unrelated_actions_and_foreign_self_scope_are_not_promoted():
    principal = _principal()
    assert _policy(principal, action="other_action") is None
    assert _policy(principal, module="other_module") is None
    with pytest.raises(PermissionError):
        _policy(principal, scope={"app_id": APP_ID, "user_id": "bob"})
    with pytest.raises(PermissionError):
        _policy(principal, scope={"app_id": "other-app", "user_id": "alice"})
