"""Canonical artifact preview lifecycle and HTTP/WebSocket owner boundaries."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mozaiksai.core.auth import UserPrincipal, require_user_scope
from mozaiksai.core.ports.sandbox import SandboxRunResult, SandboxSessionInfo
from mozaiksai.core.sandbox import preview_sessions
from mozaiksai.core.sandbox.preview_sessions import (
    ArtifactPreviewSessionManager,
    PreviewCapacityError,
    _safe_relpath,
    is_valid_artifact_id,
    is_valid_sandbox_id,
    preview_sessions_lifespan,
    resolve_preview_provider,
)
from mozaiksai.core.sandbox.preview_store import (
    MongoPreviewStore,
    PreviewLeaseLostError,
    PreviewOperationBusy,
    PreviewRecoveryRequired,
)
from mozaiksai.core.semantics.archive import (
    ArchiveEntry,
    archive_digest,
    build_deterministic_archive,
)
from mozaiksai.hosts.routers.sandbox import create_sandbox_router
from tests.helpers.preview_mongo import FakePreviewDatabase

IDENTITY = dict(app_id="factory", user_id="tester", target_app_id="preview-app", build_registry_id="appreg-a")
MANIFEST = '{"appId":"preview-app","appName":"Preview","authRequired":false}'


class FakeSandboxAdapter:
    def __init__(self, *, preview_url="https://preview.example"):
        self.calls = []
        self.preview_url = preview_url
        self.install_result = SandboxRunResult(success=True, exit_code=0)
        self.background_result = SandboxRunResult(success=True, exit_code=0)
        self.command_results = {}

    async def create_session(self, **kwargs):
        self.calls.append(("create_session", kwargs))
        return SandboxSessionInfo(session_id=f"sess-{len(self.calls)}", provider="docker")

    async def write_files(self, **kwargs):
        self.calls.append(("write_files", kwargs))
        return {"written": list(kwargs["files"]), "count": len(kwargs["files"])}

    async def run_command(self, **kwargs):
        self.calls.append(("run_command", kwargs))
        for fragment, result in self.command_results.items():
            if fragment in kwargs["command"]:
                return result
        return self.background_result if kwargs.get("background") else self.install_result

    async def get_preview_url(self, **kwargs):
        self.calls.append(("get_preview_url", kwargs))
        return self.preview_url

    async def terminate_session(self, **kwargs):
        self.calls.append(("terminate_session", kwargs))
        return True


def _store(db=None):
    return MongoPreviewStore(db if db is not None else FakePreviewDatabase(), now=lambda: preview_sessions._utcnow())


def _manager(adapter, *, store=None, provider="docker"):
    manager = ArtifactPreviewSessionManager(
        provider_resolver=lambda: (provider, adapter),
        store=store if store is not None else _store(),
    )
    manager._queue_seconds = 0.05
    manager._poll_seconds = 0.001
    manager._broadcast = AsyncMock()
    return manager


async def _create(manager, artifact_id="artifact-a", **identity):
    return await manager.create_or_reuse(artifact_id, **{**IDENTITY, **identity})


async def _sync_manifest(manager, state, **files):
    await manager.sync(state.sandbox_id, [{"path": key, "content": value} for key, value in {"app.json": MANIFEST, **files}.items()], [])


async def _read(manager, state):
    return await manager.require_owner(state.sandbox_id, app_id=state.app_id, user_id=state.user_id)


def _metadata(state):
    return state.manifest, sorted(state.paths), state.has_requirements


@pytest.fixture
def managed_keycloak_preview(monkeypatch):
    adapter = FakeSandboxAdapter(preview_url="http://127.0.0.1:45678")
    manager = _manager(adapter)
    auth_yaml = (Path(__file__).parents[1] / "factory_app/app/config/auth.yaml").read_text(encoding="utf-8")
    auth_yaml = auth_yaml.replace("callback: /auth/callback", "callback: /session/oidc/return")
    adapter.read_file = AsyncMock(return_value=auth_yaml)
    public_env = {
        "AUTH_ENABLED": "true", "AUTH_PROVIDER": "jwt",
        "AUTH_ISSUER": "http://localhost:8080/realms/studio",
        "AUTH_AUDIENCE": "preview-api", "AUTH_ACCESS_TOKEN_TYPE_CLAIM": "typ",
        "AUTH_ACCESS_TOKEN_TYPE_VALUE": "Bearer",
        "VITE_OIDC_AUTHORITY": "http://localhost:8080/realms/studio",
        "VITE_OIDC_CLIENT_ID": "preview-browser",
    }
    registrar = SimpleNamespace(issuer=public_env["AUTH_ISSUER"])

    async def register(**kwargs):
        record = await manager._store.get(kwargs["sandbox_id"])
        assert record["keycloak_issuer"] == registrar.issuer
        assert record["operation"]["kind"] == "start"
        adapter.calls.append(("register", kwargs))
        return dict(public_env)

    async def remove(**kwargs):
        record = await manager._store.get(kwargs["sandbox_id"])
        assert record["keycloak_issuer"] == registrar.issuer
        assert record["operation"]["kind"] in {"start", "stop", "status"}
        adapter.calls.append(("remove", kwargs))

    registrar.register = AsyncMock(side_effect=register)
    registrar.remove = AsyncMock(side_effect=remove)
    resolver = Mock(return_value=registrar)
    monkeypatch.setattr(preview_sessions, "resolve_keycloak_preview_registrar", resolver)
    monkeypatch.setenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID", "preview-registrar")
    monkeypatch.setenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET", "host-only-registrar-secret")
    monkeypatch.setenv("KEYCLOAK_CLIENT_SECRET", "host-only-studio-secret")
    return SimpleNamespace(
        manager=manager, adapter=adapter, registrar=registrar,
        resolver=resolver, auth_yaml=auth_yaml, public_env=public_env,
    )


async def _sync_managed_auth(preview, state, *, auth_required=True):
    manifest = {"appId": "preview-app", "appName": "Preview"}
    if auth_required is not None:
        manifest["authRequired"] = auth_required
    await _sync_manifest(preview.manager, state, **{
        "app.json": json.dumps(manifest), "config/auth.yaml": preview.auth_yaml,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_required", [True, None], ids=["explicit-auth", "default-auth"])
async def test_managed_keycloak_registers_canonical_callback_before_launch(managed_keycloak_preview, auth_required):
    preview = managed_keycloak_preview
    state = await _create(preview.manager)
    await _sync_managed_auth(preview, state, auth_required=auth_required)

    running = await preview.manager.start(state.sandbox_id)

    assert running.status == "running"
    preview.adapter.read_file.assert_awaited_once_with(
        session_id=state.session_id, path="/workspace/app/config/auth.yaml",
    )
    preview.registrar.register.assert_awaited_once_with(
        sandbox_id=state.sandbox_id, target_app_id="preview-app",
        preview_url="http://127.0.0.1:45678", callback_path="/session/oidc/return",
    )
    calls = preview.adapter.calls
    launched = next(kwargs for kind, kwargs in calls if kind == "run_command" and kwargs.get("background"))
    assert launched["envs"] == {**preview.public_env, "__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS": "127.0.0.1"}
    assert [kind for kind, _ in calls].index("get_preview_url") < [kind for kind, _ in calls].index("register")
    assert calls.index(("register", preview.registrar.register.call_args.kwargs)) < calls.index(("run_command", launched))
    saved = await preview.manager._store.get(state.sandbox_id)
    assert saved["keycloak_issuer"] == preview.registrar.issuer
    assert "host-only-" not in repr(calls) + repr(saved) + repr(preview.manager._broadcast.call_args_list)

    await preview.manager.stop(state.sandbox_id)

    preview.registrar.remove.assert_awaited_once_with(sandbox_id=state.sandbox_id)
    assert [kind for kind, _ in calls][-2:] == ["remove", "terminate_session"]
    assert await preview.manager._store.get(state.sandbox_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["public", "manual_oidc", "e2b"])
async def test_unmanaged_previews_skip_keycloak_registration(managed_keycloak_preview, monkeypatch, mode):
    preview = managed_keycloak_preview
    if mode == "manual_oidc":
        preview.resolver.return_value = None
        monkeypatch.delenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID")
        monkeypatch.delenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET")
    elif mode == "e2b":
        preview.manager = _manager(preview.adapter, provider="e2b")
    state = await _create(preview.manager)
    await _sync_managed_auth(preview, state, auth_required=mode != "public")

    assert (await preview.manager.start(state.sandbox_id)).status == "running"
    await preview.manager.stop(state.sandbox_id)

    preview.adapter.read_file.assert_not_awaited()
    preview.registrar.register.assert_not_awaited()
    preview.registrar.remove.assert_not_awaited()
    if mode != "manual_oidc":
        preview.resolver.assert_not_called()
    launched = next(kwargs for kind, kwargs in preview.adapter.calls if kind == "run_command" and kwargs.get("background"))
    assert launched["envs"] == {"__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS": "127.0.0.1"}
    if mode in {"manual_oidc", "e2b"}:
        assert state.keycloak_cleanup_grace is False
        created = next(kwargs for kind, kwargs in preview.adapter.calls if kind == "create_session")
        assert created["timeout_seconds"] == preview.manager._ttl_minutes * 60
        assert not launched["command"].startswith("timeout ")


@pytest.mark.asyncio
async def test_managed_keycloak_grace_holds_port_without_extending_runtime(managed_keycloak_preview, monkeypatch):
    preview = managed_keycloak_preview
    allocation_time = preview_sessions._utcnow()
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: allocation_time)
    state = await _create(preview.manager)
    ttl = preview.manager._ttl_minutes * 60
    created = next(kwargs for kind, kwargs in preview.adapter.calls if kind == "create_session")
    assert created["timeout_seconds"] == ttl + 120
    assert 0 < (state.expires_at - state.created_at).total_seconds() <= ttl
    assert state.keycloak_cleanup_grace is True
    assert (await preview.manager._store.get(state.sandbox_id))["keycloak_cleanup_grace"] is True
    await _sync_managed_auth(preview, state)
    start_time = state.expires_at - timedelta(seconds=ttl - 30)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: start_time)

    running = await preview.manager.start(state.sandbox_id)

    launched = next(kwargs for kind, kwargs in preview.adapter.calls if kind == "run_command" and kwargs.get("background"))
    assert launched["command"].startswith(
        f"timeout --kill-after=10s {ttl - 30}s python -m mozaiksai.core.sandbox.preview_runtime start "
    )
    assert running.expires_at == state.expires_at

    # Neither the grace marker nor a claimed provider teardown may bypass the
    # durable registration receipt when the cleanup lease tries to release it.
    async with preview.manager._operation(state.sandbox_id, "stop") as (_, token):
        with pytest.raises(PreviewRecoveryRequired, match="Keycloak preview client cleanup"):
            await preview.manager._store.release(state.sandbox_id, operation_token=token, provider_absent=True)
    assert (await preview.manager._store.get(state.sandbox_id))["keycloak_issuer"] == preview.registrar.issuer
    await preview.manager.stop(state.sandbox_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation_outage", [False, True])
async def test_managed_keycloak_expiry_revokes_before_port_cleanup(managed_keycloak_preview, monkeypatch, revocation_outage):
    preview = managed_keycloak_preview
    state = await _create(preview.manager)
    await _sync_managed_auth(preview, state)
    await preview.manager.start(state.sandbox_id)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: state.expires_at + timedelta(seconds=1))
    remove = preview.registrar.remove.side_effect
    if revocation_outage:
        preview.registrar.remove.side_effect = preview_sessions.KeycloakPreviewRegistrationError("Keycloak cleanup unavailable")

    await preview.manager.cleanup()

    if revocation_outage:
        saved = await preview.manager._store.get(state.sandbox_id)
        assert saved["keycloak_issuer"] == preview.registrar.issuer
        assert saved["keycloak_cleanup_grace"] is True
        assert saved["session_id"] == state.session_id
        assert not any(kind == "terminate_session" for kind, _ in preview.adapter.calls)
        preview.registrar.remove.side_effect = remove
        await preview.manager.cleanup()
    assert await preview.manager._store.get(state.sandbox_id) is None
    assert [kind for kind, _ in preview.adapter.calls][-2:] == ["remove", "terminate_session"]


@pytest.mark.asyncio
async def test_managed_keycloak_requires_new_allocation_after_registration_enabled(managed_keycloak_preview, monkeypatch):
    preview = managed_keycloak_preview
    monkeypatch.delenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID")
    monkeypatch.delenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET")
    state = await _create(preview.manager)
    assert state.keycloak_cleanup_grace is False
    await _sync_managed_auth(preview, state)
    monkeypatch.setenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID", "preview-registrar")
    monkeypatch.setenv("MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET", "host-only-registrar-secret")

    result = await preview.manager.start(state.sandbox_id)

    assert result.status == "error" and result.session_id is None
    assert result.last_error == "Start a new preview after configuring Keycloak registration"
    preview.registrar.register.assert_not_awaited()
    preview.adapter.read_file.assert_not_awaited()
    assert not any(kwargs.get("background") for kind, kwargs in preview.adapter.calls if kind == "run_command")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["registration", "launch", "health"])
async def test_managed_keycloak_start_failure_revokes_before_releasing_port(managed_keycloak_preview, failure):
    preview = managed_keycloak_preview
    state = await _create(preview.manager)
    await _sync_managed_auth(preview, state)
    if failure == "registration":
        preview.registrar.register.side_effect = ConnectionError("private-provider-response")
    elif failure == "launch":
        preview.adapter.background_result = SandboxRunResult(success=False, exit_code=1, stderr="private-provider-response")
    else:
        preview.adapter.command_results[" check "] = SandboxRunResult(success=False, exit_code=1, stderr="private-provider-response")

    result = await preview.manager.start(state.sandbox_id)

    assert result.status == "error"
    assert result.session_id is None and result.keycloak_issuer is None
    assert result.preview_url is None
    assert "private-provider-response" not in result.last_error
    preview.registrar.remove.assert_awaited_once_with(sandbox_id=state.sandbox_id)
    assert [kind for kind, _ in preview.adapter.calls][-2:] == ["remove", "terminate_session"]
    saved = await preview.manager._store.get(state.sandbox_id)
    assert saved["keycloak_issuer"] is None and saved["session_id"] is None


@pytest.mark.asyncio
async def test_managed_keycloak_cancelled_registration_revokes_under_start_lease(managed_keycloak_preview):
    preview = managed_keycloak_preview
    state = await _create(preview.manager)
    await _sync_managed_auth(preview, state)
    entered = asyncio.Event()

    async def pending_registration(**_kwargs):
        entered.set()
        await asyncio.Future()

    preview.registrar.register.side_effect = pending_registration
    task = asyncio.create_task(preview.manager.start(state.sandbox_id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    preview.registrar.remove.assert_awaited_once_with(sandbox_id=state.sandbox_id)
    saved = await preview.manager._store.get(state.sandbox_id)
    assert saved["status"] == "error" and "cancelled" in saved["last_error"]
    assert saved["session_id"] is None and saved["keycloak_issuer"] is None
    assert saved["operation"] is None
    assert not any(kwargs.get("background") for kind, kwargs in preview.adapter.calls if kind == "run_command")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["stop", "launch"])
async def test_managed_keycloak_revocation_debt_holds_port_until_recovery(managed_keycloak_preview, failure):
    preview = managed_keycloak_preview
    preview.manager._max_sessions = 1
    state = await _create(preview.manager)
    await _sync_managed_auth(preview, state)
    revoke = preview.registrar.remove.side_effect
    if failure == "launch":
        preview.adapter.background_result = SandboxRunResult(success=False, exit_code=1)
        preview.registrar.remove.side_effect = preview_sessions.KeycloakPreviewRegistrationError("Keycloak cleanup unavailable")
        assert (await preview.manager.start(state.sandbox_id)).status == "error"
    else:
        await preview.manager.start(state.sandbox_id)
        preview.registrar.remove.side_effect = preview_sessions.KeycloakPreviewRegistrationError("Keycloak cleanup unavailable")
        with pytest.raises(preview_sessions.KeycloakPreviewRegistrationError, match="cleanup unavailable"):
            await preview.manager.stop(state.sandbox_id)

    # A fresh worker must recover the persisted debt; a failed revocation may
    # not free the loopback port for a different preview callback.
    restarted = _manager(preview.adapter, store=_store(preview.manager._store._db))
    restarted._max_sessions = 1
    debt = await restarted._store.get(state.sandbox_id)
    assert debt["keycloak_issuer"] == preview.registrar.issuer
    assert debt["session_id"] == state.session_id and debt["status"] == "error"
    assert debt["operation"] is None
    assert not any(kind == "terminate_session" for kind, _ in preview.adapter.calls)
    with pytest.raises(PreviewCapacityError):
        await _create(restarted, "different-artifact", user_id="other-owner")
    assert not any(kind == "terminate_session" for kind, _ in preview.adapter.calls)

    preview.registrar.remove.side_effect = revoke
    await restarted.cleanup()

    assert await restarted._store.get(state.sandbox_id) is None
    assert [kwargs["session_id"] for kind, kwargs in preview.adapter.calls if kind == "terminate_session"] == [state.session_id]
    assert (await _create(restarted, "different-artifact", user_id="other-owner")).session_id


def test_id_validators():
    assert is_valid_artifact_id("app_1-abc")
    assert not is_valid_artifact_id("bad id!")
    assert not is_valid_artifact_id("")
    assert is_valid_sandbox_id("a" * 128)
    assert not is_valid_sandbox_id("a" * 129)


def test_preview_provider_defaults_to_docker_even_when_e2b_key_exists(monkeypatch):
    import mozaiksai.core.adapters.docker_sandbox as docker_sandbox

    adapter = object()
    monkeypatch.setattr(docker_sandbox, "docker_available", lambda: True)
    monkeypatch.setattr(docker_sandbox, "get_docker_sandbox", lambda: adapter)

    provider, resolved = resolve_preview_provider({"E2B_API_KEY": "configured"})

    assert provider == "docker"
    assert resolved is adapter


def test_preview_provider_requires_explicit_e2b_selection(monkeypatch):
    import mozaiksai.core.adapters.e2b_sandbox as e2b_sandbox

    adapter = object()
    monkeypatch.setattr(e2b_sandbox, "get_e2b_sandbox", lambda: adapter)

    provider, resolved = resolve_preview_provider(
        {"E2B_API_KEY": "configured", "MOZAIKS_PREVIEW_PROVIDER": "e2b"}
    )

    assert provider == "e2b"
    assert resolved is adapter


def test_explicit_e2b_selection_requires_api_key():
    with pytest.raises(RuntimeError, match="E2B_API_KEY"):
        resolve_preview_provider({"MOZAIKS_PREVIEW_PROVIDER": "e2b"})


def test_preview_provider_rejects_unknown_explicit_value():
    with pytest.raises(ValueError, match="Unsupported preview provider"):
        resolve_preview_provider({"MOZAIKS_PREVIEW_PROVIDER": "modal"})


@pytest.mark.asyncio
async def test_restarted_preview_uses_stored_e2b_provider_after_selection_changes(monkeypatch):
    import mozaiksai.core.adapters.docker_sandbox as docker_sandbox
    import mozaiksai.core.adapters.e2b_sandbox as e2b_sandbox

    e2b = FakeSandboxAdapter()
    docker = FakeSandboxAdapter()
    monkeypatch.setattr(e2b_sandbox, "get_e2b_sandbox", lambda: e2b)
    monkeypatch.setattr(docker_sandbox, "docker_available", lambda: True)
    monkeypatch.setattr(docker_sandbox, "get_docker_sandbox", lambda: docker)
    monkeypatch.setenv("E2B_API_KEY", "test-key")
    monkeypatch.setenv("MOZAIKS_PREVIEW_PROVIDER", "e2b")

    database = FakePreviewDatabase()
    first = ArtifactPreviewSessionManager(store=_store(database))
    state = await _create(first)
    await _sync_manifest(first, state)
    monkeypatch.setenv("MOZAIKS_PREVIEW_PROVIDER", "docker")

    restarted = ArtifactPreviewSessionManager(store=_store(database))
    await restarted.sync(state.sandbox_id, [{"path": "app.json", "content": MANIFEST}], [])
    assert any(name == "write_files" for name, _ in e2b.calls)
    assert docker.calls == []

    # A lost E2B credential cannot release the old reservation or stop a
    # different provider. Cleanup can retry once the credential returns.
    monkeypatch.delenv("E2B_API_KEY")
    await restarted.cleanup(expired_only=False)
    assert await restarted._store.get(state.sandbox_id) is not None
    assert docker.calls == []
    monkeypatch.setenv("E2B_API_KEY", "test-key")
    await restarted.cleanup(expired_only=False)
    assert await restarted._store.get(state.sandbox_id) is None
    assert [name for name, _ in e2b.calls].count("terminate_session") == 1

    await _create(restarted, "next-artifact")
    assert [name for name, _ in docker.calls].count("create_session") == 1


@pytest.mark.parametrize("path", ["/etc/passwd", "C:/outside", "../outside", "a/../../outside", "", ".", "a\x00b"])
def test_safe_relpath_rejects_unsafe_paths(path):
    assert _safe_relpath(path) is None


def test_safe_relpath_normalizes_relative_separator():
    assert _safe_relpath("src\\App.jsx") == "src/App.jsx"


@pytest.mark.asyncio
async def test_reuse_is_per_owner_host_and_artifact():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    first = await _create(manager)
    assert (await _create(manager)).sandbox_id == first.sandbox_id
    assert (await _create(manager, user_id="someone-else")).sandbox_id != first.sandbox_id
    assert (await _create(manager, app_id="another-host")).sandbox_id != first.sandbox_id
    assert (await _create(manager, "artifact-b")).sandbox_id != first.sandbox_id
    assert len([call for call in adapter.calls if call[0] == "create_session"]) == 4


@pytest.mark.asyncio
async def test_two_workers_reuse_the_same_durable_preview():
    adapter = FakeSandboxAdapter()
    database = FakePreviewDatabase()
    first = _manager(adapter, store=_store(database))
    second = _manager(adapter, store=_store(database))

    states = await asyncio.gather(_create(first), _create(second))

    assert states[0].sandbox_id == states[1].sandbox_id
    assert states[0].session_id == states[1].session_id
    assert len([call for call in adapter.calls if call[0] == "create_session"]) == 1
    await _sync_manifest(first, states[0])
    running = await second.start(states[1].sandbox_id)
    assert running.status == "running"
    assert (await first.status(running.sandbox_id)).preview_url == running.preview_url


@pytest.mark.asyncio
async def test_recover_build_keeps_all_versions_across_worker_restart_without_provider_access(monkeypatch):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    first = await _create(manager, "artifact-old")
    await _sync_manifest(manager, first)
    await manager.start(first.sandbox_id)
    second = await _create(manager, "artifact-new")
    before = list(adapter.calls)
    restarted = _manager(adapter, store=manager._store)
    restarted._max_owner_sessions = 1  # A lower quota must not hide existing handles.
    monkeypatch.setattr(restarted, "_provider_resolver", lambda: pytest.fail("Recovery contacted provider"))
    monkeypatch.setattr(restarted, "status", AsyncMock(side_effect=AssertionError("Recovery probed health")))

    recovered = await restarted.list_for_build(**IDENTITY)

    assert [item.sandbox_id for item in recovered] == [second.sandbox_id, first.sandbox_id]
    assert [item.artifact_id for item in recovered] == ["artifact-new", "artifact-old"]
    assert recovered[1].status == "running"
    assert recovered[1].preview_url == "https://preview.example"
    assert adapter.calls == before


@pytest.mark.asyncio
async def test_recover_owner_finds_other_builds_after_chat_remount_without_leaking_other_owners():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    first = await _create(manager)
    second = await _create(manager, "artifact-b", build_registry_id="appreg-b")
    await _create(manager, "artifact-c", user_id="someone-else")
    await _create(manager, "artifact-d", app_id="another-host")
    before = list(adapter.calls)

    recovered = await manager.list_for_owner(app_id="factory", user_id="tester")

    assert {state.sandbox_id for state in recovered} == {first.sandbox_id, second.sandbox_id}
    assert {state.build_registry_id for state in recovered} == {"appreg-a", "appreg-b"}
    assert adapter.calls == before


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["app_id", "user_id", "target_app_id", "build_registry_id"])
async def test_recover_build_excludes_foreign_scope_before_status_or_cleanup(monkeypatch, field):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: state.expires_at + timedelta(seconds=1))
    before = list(adapter.calls)

    assert await manager.list_for_build(**{**IDENTITY, field: "foreign"}) == []

    assert adapter.calls == before
    assert await manager._store.get(state.sandbox_id) is not None


@pytest.mark.asyncio
async def test_recover_build_retains_failed_cleanup_and_expired_handles(monkeypatch):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state)
    await manager.start(state.sandbox_id)
    adapter.terminate_session = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError):
        await manager.stop(state.sandbox_id)

    recovered = await manager.list_for_build(**IDENTITY)
    assert len(recovered) == 1 and recovered[0].sandbox_id == state.sandbox_id
    assert recovered[0].status == "error" and recovered[0].preview_url is None
    assert "cleanup" in recovered[0].last_error.lower()
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: state.expires_at + timedelta(seconds=1))
    expired = await manager.list_for_build(**IDENTITY)
    assert expired[0].sandbox_id == state.sandbox_id
    assert expired[0].status == "error" and expired[0].preview_url is None
    assert "expired" in expired[0].last_error.lower()
    assert await manager._store.get(state.sandbox_id) is not None
    adapter.terminate_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_workers_share_one_health_check_per_interval(monkeypatch):
    adapter = FakeSandboxAdapter()
    database = FakePreviewDatabase()
    workers = [_manager(adapter, store=_store(database)) for _ in range(4)]
    state = await _create(workers[0])
    await _sync_manifest(workers[0], state)
    await workers[0].start(state.sandbox_id)
    before = len(adapter.calls)
    await asyncio.gather(*(worker.status(state.sandbox_id) for worker in workers))
    assert len(adapter.calls) == before

    later = preview_sessions._utcnow() + timedelta(seconds=11)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: later)
    results = await asyncio.gather(*(worker.status(state.sandbox_id) for worker in workers))

    assert all(result.status == "running" for result in results)
    checks = [kwargs for kind, kwargs in adapter.calls[before:] if kind == "run_command"]
    assert len(checks) == 1
    assert "preview_runtime check" in checks[0]["command"]


@pytest.mark.asyncio
async def test_websocket_observes_other_worker_status_and_stop_without_provider_polling():
    adapter = FakeSandboxAdapter()
    database = FakePreviewDatabase()
    observer = _manager(adapter, store=_store(database))
    worker = _manager(adapter, store=_store(database))
    # Use the production broadcaster for the worker holding the connection.
    del observer._broadcast
    state = await _create(worker)
    socket = AsyncMock()
    await observer.register_ws(state.sandbox_id, socket)
    assert socket.send_json.await_args.args[0]["status"] == "starting"
    await _sync_manifest(worker, state)
    running = await worker.start(state.sandbox_id)
    before = list(adapter.calls)

    await observer.refresh_websockets()

    assert socket.send_json.await_args.args[0] == {
        "type": "status", "status": "running", "previewUrl": running.preview_url, "lastError": None,
    }
    assert adapter.calls == before
    await worker.stop(state.sandbox_id)
    before = list(adapter.calls)
    await observer.refresh_websockets()
    assert socket.send_json.await_args.args[0]["status"] == "error"
    assert socket.send_json.await_args.args[0]["previewUrl"] is None
    socket.close.assert_awaited_once()
    assert state.sandbox_id not in observer._ws_clients
    assert adapter.calls == before


@pytest.mark.asyncio
async def test_returned_snapshots_do_not_mutate_or_override_persisted_metadata():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    initial = await _create(manager)
    await _sync_manifest(manager, initial, **{"brand/logo.png": b"\x89PNG\x00"})
    running = await manager.start(initial.sandbox_id)

    assert initial.status == "starting" and initial.preview_url is None
    assert _metadata(initial) == (None, [], False)
    assert running.status == "running"
    assert _metadata(running) == (MANIFEST, ["app.json", "brand/logo.png"], False)
    stored = await manager._store.get(initial.sandbox_id)
    assert "last_files" not in stored
    running.paths.append("unpersisted.txt")
    running.status = "error"
    current = await _read(manager, initial)
    assert current.status == "running"
    assert "unpersisted.txt" not in current.paths


@pytest.mark.asyncio
async def test_only_explicit_preview_environment_is_forwarded(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-secret")
    monkeypatch.setenv("MONGO_URI", "host-database")
    monkeypatch.setenv("MOZAIKS_PREVIEW_ENV_VITE_OIDC_AUTHORITY", "http://local-idp")
    monkeypatch.setenv("MOZAIKS_PREVIEW_ENV_VITE_MOZAIKS_PREVIEW", "false")
    adapter = FakeSandboxAdapter()
    await _create(_manager(adapter))
    env = adapter.calls[0][1]["envs"]
    assert env["MOZAIKS_WEB_SHELL_PATH"] == "/opt/mozaiks/web_shell"
    assert env["MOZAIKS_CHAT_UI_PATH"] == "/opt/mozaiks/chat-ui"
    assert env["MOZAIKS_FACTORY_APP_PATH"] == "/opt/mozaiks/factory_app"
    assert env["VITE_OIDC_AUTHORITY"] == "http://local-idp"
    assert env["VITE_MOZAIKS_PREVIEW"] == "true"
    assert "OPENAI_API_KEY" not in env
    assert "MONGO_URI" not in env


@pytest.fixture
def keycloak_preview_environment(monkeypatch):
    issuer = "https://identity.example/realms/studio"
    preview = {
        "AUTH_PROVIDER": "jwt", "AUTH_ISSUER": issuer,
        "AUTH_JWKS_URL": issuer + "/protocol/openid-connect/certs",
        "AUTH_AUDIENCE": "preview-api", "VITE_OIDC_AUTHORITY": issuer,
        "VITE_OIDC_CLIENT_ID": "preview-browser",
    }
    host = {
        "AUTH_ENABLED": "true", "AUTH_PROVIDER": "keycloak",
        "KEYCLOAK_URL": "https://identity.example", "KEYCLOAK_REALM": "studio",
        "KEYCLOAK_CLIENT_ID": "studio-api", "KEYCLOAK_CLIENT_SECRET": "private-studio-client",
        "OPENAI_API_KEY": "private-studio-provider", "MONGO_URI": "private-studio-database",
        "INTERNAL_API_KEY": "private-studio-internal",
        **{"MOZAIKS_PREVIEW_ENV_" + name: value for name, value in preview.items()},
    }
    monkeypatch.setattr(preview_sessions.os, "environ", host)
    return host, preview


@pytest.mark.asyncio
async def test_interactive_preview_adds_same_issuer_keycloak_access_marker_without_studio_secrets(keycloak_preview_environment):
    host, configured = keycloak_preview_environment
    adapter = FakeSandboxAdapter()
    await _create(_manager(adapter))
    env = adapter.calls[0][1]["envs"]
    assert env["AUTH_ACCESS_TOKEN_TYPE_CLAIM"] == "typ"
    assert env["AUTH_ACCESS_TOKEN_TYPE_VALUE"] == "Bearer"
    assert {name: env[name] for name in configured} == configured
    assert env["AUTH_AUDIENCE"] != host["KEYCLOAK_CLIENT_ID"]
    assert env["AUTH_AUDIENCE"] != env["VITE_OIDC_CLIENT_ID"]
    assert not {"KEYCLOAK_CLIENT_SECRET", "OPENAI_API_KEY", "MONGO_URI", "INTERNAL_API_KEY"} & env.keys()
    assert not any(value.startswith("private-studio-") for value in env.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [
    {"MOZAIKS_PREVIEW_ENV_AUTH_ISSUER": "https://other.example/realms/studio"},
    {"MOZAIKS_PREVIEW_ENV_VITE_OIDC_AUTHORITY": "https://other.example/realms/studio"},
    {"AUTH_PROVIDER": "jwt", "AUTH_ISSUER": "https://identity.example/realms/studio",
     "AUTH_JWKS_URL": "https://identity.example/certs", "AUTH_AUDIENCE": "studio-api"},
    {"KEYCLOAK_CLIENT_ID": ""},
    {"MOZAIKS_PREVIEW_ENV_AUTH_PROVIDER": "keycloak"},
    {"MOZAIKS_PREVIEW_ENV_AUTH_AUDIENCE": "studio-api"},
    {"MOZAIKS_PREVIEW_ENV_AUTH_AUDIENCE": "preview-browser"},
    {"MOZAIKS_PREVIEW_ENV_AUTH_AUDIENCE": ""},
    {"MOZAIKS_PREVIEW_ENV_VITE_OIDC_CLIENT_ID": ""},
], ids=[
    "other_backend_issuer", "other_browser_issuer", "studio_not_keycloak", "studio_missing_audience",
    "preview_not_jwt", "studio_audience_reused", "browser_audience_reused", "missing_audience", "missing_browser_client",
])
async def test_preview_does_not_infer_keycloak_marker_without_matching_identity_boundary(keycloak_preview_environment, changed):
    host, _ = keycloak_preview_environment
    host.update(changed)
    adapter = FakeSandboxAdapter()
    await _create(_manager(adapter))
    env = adapter.calls[0][1]["envs"]
    assert "AUTH_ACCESS_TOKEN_TYPE_CLAIM" not in env
    assert "AUTH_ACCESS_TOKEN_TYPE_VALUE" not in env


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [
    {"AUTH_ACCESS_TOKEN_TYPE_CLAIM": "token_use", "AUTH_ACCESS_TOKEN_TYPE_VALUE": "access"},
    {"AUTH_ACCESS_TOKEN_TYPE_CLAIM": "token_use"},
    {"AUTH_ACCESS_TOKEN_TYPE_VALUE": "access"},
    {"AUTH_ACCESS_TOKEN_TYPE_CLAIM": ""},
    {"AUTH_ACCESS_TOKEN_TYPE_VALUE": ""},
], ids=["explicit_pair", "claim_only", "value_only", "empty_claim", "empty_value"])
async def test_preview_preserves_explicit_access_marker_configuration(keycloak_preview_environment, configured):
    host, _ = keycloak_preview_environment
    host.update({"MOZAIKS_PREVIEW_ENV_" + name: value for name, value in configured.items()})
    adapter = FakeSandboxAdapter()
    await _create(_manager(adapter))
    env = adapter.calls[0][1]["envs"]
    assert {name: env[name] for name in ("AUTH_ACCESS_TOKEN_TYPE_CLAIM", "AUTH_ACCESS_TOKEN_TYPE_VALUE") if name in env} == configured


@pytest.mark.asyncio
async def test_sync_rejects_invalid_paths_before_any_write():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    with pytest.raises(ValueError, match="Invalid preview"):
        await _sync_manifest(manager, state, **{"../escape.js": "bad"})
    assert not any(call[0] == "write_files" for call in adapter.calls)


@pytest.mark.asyncio
async def test_sync_checks_build_target_before_any_write():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    with pytest.raises(ValueError, match="appId"):
        await _sync_manifest(manager, state, **{"app.json": '{"appId":"foreign-app"}'})
    assert not any(call[0] == "write_files" for call in adapter.calls)


@pytest.mark.asyncio
async def test_sync_uses_the_same_workspace_layout_as_promotion():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state, **{
        "workflows/Inbox/orchestrator.yaml": "name: Inbox", "requirements.txt": "httpx",
        "brand/icon.png": b"\x89PNG\x00",
    })
    written = next(data for kind, data in adapter.calls if kind == "write_files")
    assert written["cwd"] == "/workspace"
    assert written["files"]["app/app.json"] == MANIFEST
    assert written["files"]["app/brand/icon.png"] == b"\x89PNG\x00"
    assert written["files"]["workflows/Inbox/orchestrator.yaml"] == "name: Inbox"
    assert written["files"]["requirements.txt"] == "httpx"


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,expected", [("httpx\n", "httpx\n"), ("", "")])
async def test_preview_never_installs_the_bundle_runtime_pin(extra, expected):
    # The preview image is the runtime; installing the archive pin would rebuild it.
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    pin = "mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/" + "f" * 40 + ".zip"
    await _sync_manifest(manager, state, **{"requirements.txt": f"{pin}\n{extra}"})
    written = next(data for kind, data in adapter.calls if kind == "write_files")
    assert written["files"]["requirements.txt"] == expected
    assert _metadata(await _read(manager, state))[2] is bool(expected)
    await manager.start(state.sandbox_id)
    installs = [data for kind, data in adapter.calls if kind == "run_command" and "pip install" in data["command"]]
    assert len(installs) == (1 if expected else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime,expected", [
    ("mozaiks[azure] @ {archive}", "mozaiks[azure]\nhttpx\n"),
    ("mozaiks[gemini, Azure] @ {archive}", "mozaiks[azure,gemini]\nhttpx\n"),
    # Every runtime line contributes its extras; one bare line asks for them all.
    ("mozaiks[azure] @ {archive}\nmozaiks[anthropic]==0.2.0", "mozaiks[anthropic,azure]\nhttpx\n"),
])
async def test_preview_keeps_the_runtime_extras_without_reinstalling_the_runtime(runtime, expected):
    # The preview image installs only base Mozaiks. A bare `mozaiks[azure]`
    # under the image's freeze constraints keeps the installed runtime and adds
    # the dependencies the extra declares (azure-identity, azure-keyvault-secrets).
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    archive = "https://github.com/BlocUnited-LLC/mozaiks/archive/" + "f" * 40 + ".zip"
    await _sync_manifest(manager, state, **{"requirements.txt": runtime.format(archive=archive) + "\nhttpx\n"})
    written = next(data for kind, data in adapter.calls if kind == "write_files")["files"]["requirements.txt"]
    assert written == expected
    assert "://" not in written and "@" not in written
    assert _metadata(await _read(manager, state))[2] is True
    await manager.start(state.sandbox_id)
    installs = [data for kind, data in adapter.calls if kind == "run_command" and "pip install" in data["command"]]
    assert len(installs) == 1
    assert "-c /opt/mozaiks/preview-constraints.txt" in installs[0]["command"]


@pytest.mark.asyncio
async def test_sync_quotes_deleted_paths_and_updates_snapshot():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state, **{"$(touch stolen).js": "old"})
    await manager.sync(state.sandbox_id, [], ["$(touch stolen).js"])
    commands = [data["command"] for kind, data in adapter.calls if kind == "run_command"]
    assert commands == ["rm -f -- 'app/$(touch stolen).js'"]
    assert _metadata(await _read(manager, state)) == (MANIFEST, ["app.json"], False)


@pytest.mark.asyncio
async def test_sync_failure_clears_live_url_and_recreates_session():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state)
    await manager.start(state.sandbox_id)
    adapter.write_files = AsyncMock(side_effect=RuntimeError("disk error"))
    with pytest.raises(RuntimeError):
        await _sync_manifest(manager, state)
    current = await _read(manager, state)
    assert current.status == "error" and current.preview_url is None
    assert (await _create(manager)).sandbox_id != state.sandbox_id


@pytest.mark.asyncio
async def test_start_uses_canonical_runtime_and_real_health_check():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state, **{"requirements.txt": "httpx"})
    result = await manager.start(state.sandbox_id)
    assert result.status == "running"
    assert result.preview_url == "https://preview.example"
    commands = [data["command"] for kind, data in adapter.calls if kind == "run_command"]
    assert commands[0].endswith("preview_runtime stop")
    assert "preview-constraints.txt" in commands[1]
    assert "preview_runtime start --app-root /workspace/app" in commands[2]
    launch = next(data for kind, data in adapter.calls if kind == "run_command" and "preview_runtime start" in data["command"])
    assert launch["envs"] == {"__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS": "preview.example"}
    assert commands[3].endswith("preview_runtime check --port 3000 --app-root /workspace/app")


@pytest.mark.parametrize("fragment,message", [("pip install", "dependency"), ("preview_runtime start", "process"), ("preview_runtime check", "health check failed")])
@pytest.mark.asyncio
async def test_failed_runtime_stage_never_reports_a_preview(fragment, message):
    adapter = FakeSandboxAdapter()
    adapter.command_results[fragment] = SandboxRunResult(success=False, exit_code=1, stderr="secret-must-not-be-returned")
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state, **{"requirements.txt": "httpx"})
    result = await manager.start(state.sandbox_id)
    assert result.status == "error" and result.preview_url is None
    assert message in result.last_error
    assert "secret" not in result.last_error


@pytest.mark.asyncio
async def test_a_reported_configuration_error_fails_start_at_once_with_its_message():
    """The 2026-12-04 live run waited 131 s, then said only that nothing became healthy, although the
    runtime had already stopped on a missing preview OIDC setting."""
    adapter = FakeSandboxAdapter()
    adapter.command_results["preview_runtime check"] = SandboxRunResult(
        success=False, exit_code=3, stdout="Configure preview VITE_OIDC_AUTHORITY\nfor this authenticated app\n",
        stderr="secret-must-not-be-returned",
    )
    manager = _manager(adapter)
    manager._startup_timeout_seconds = 300
    state = await _create(manager)
    await _sync_manifest(manager, state)
    result = await manager.start(state.sandbox_id)
    assert result.status == "error" and result.preview_url is None
    assert result.last_error == (
        "Preview runtime could not start: Configure preview VITE_OIDC_AUTHORITY for this authenticated app"
    )
    checks = [call for name, call in adapter.calls if name == "run_command" and "preview_runtime check" in call["command"]]
    assert len(checks) == 1


@pytest.mark.asyncio
async def test_cold_checks_share_remaining_time_and_retry_only_pending(monkeypatch):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    manager._startup_timeout_seconds = 120
    state = await _create(manager)
    await _sync_manifest(manager, state)
    clock = 0.0
    budgets = []
    original = adapter.run_command

    async def command(**kwargs):
        nonlocal clock
        if "preview_runtime check" not in kwargs["command"]:
            return await original(**kwargs)
        budgets.append(kwargs["timeout_seconds"])
        clock += 15  # One cold probe takes longer than the old ten-second cap.
        if len(budgets) == 1:
            return SandboxRunResult(success=False, exit_code=4)
        return SandboxRunResult(success=True)

    monkeypatch.setattr(adapter, "run_command", command)
    monkeypatch.setattr(preview_sessions, "time", SimpleNamespace(monotonic=lambda: clock))
    result = await manager.start(state.sandbox_id)
    assert result.status == "running"
    assert budgets == [120, 105]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, "sandbox_error", "sandbox_timeout", "unconfirmed remote execution"])
async def test_failed_probe_cannot_launch_another_check(error):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    manager._startup_timeout_seconds = 1
    state = await _create(manager)
    await _sync_manifest(manager, state)
    adapter.command_results["preview_runtime check"] = SandboxRunResult(success=False, exit_code=1, error=error)
    result = await manager.start(state.sandbox_id)
    assert result.status == "error" and result.preview_url is None and result.session_id is None
    assert sum("preview_runtime check" in call.get("command", "") for _, call in adapter.calls) == 1
    assert adapter.calls[-1][0] == "terminate_session"


@pytest.mark.asyncio
async def test_probe_timeout_cancels_unresponsive_command_and_cleans_up(monkeypatch):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    manager._startup_timeout_seconds = 0.1
    state = await _create(manager)
    await _sync_manifest(manager, state)
    original = adapter.run_command
    cancelled = []

    async def command(**kwargs):
        if "preview_runtime check" not in kwargs["command"]:
            return await original(**kwargs)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(kwargs["session_id"])
            raise

    monkeypatch.setattr(adapter, "run_command", command)
    result = await asyncio.wait_for(manager.start(state.sandbox_id), timeout=5)
    assert result.status == "error" and result.preview_url is None and result.session_id is None
    assert len(cancelled) == 1
    assert adapter.calls[-1][0] == "terminate_session"


@pytest.mark.asyncio
async def test_missing_manifest_fails_start():
    manager = _manager(FakeSandboxAdapter())
    state = await _create(manager)
    result = await manager.start(state.sandbox_id)
    assert result.status == "error"
    assert "app.json" in result.last_error


@pytest.mark.asyncio
async def test_dead_runtime_clears_an_existing_url(monkeypatch):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    await _sync_manifest(manager, state)
    await manager.start(state.sandbox_id)
    adapter.install_result = SandboxRunResult(success=False, exit_code=1)
    later = preview_sessions._utcnow() + timedelta(seconds=11)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: later)
    current = await manager.status(state.sandbox_id)
    assert current.status == "error"
    assert current.preview_url is None


@pytest.mark.asyncio
async def test_expiry_is_absolute_even_after_status_polling(monkeypatch):
    manager = _manager(FakeSandboxAdapter())
    state = await _create(manager)
    before_deadline = state.expires_at - timedelta(seconds=1)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: before_deadline)
    current = await manager.status(state.sandbox_id)
    assert current.expires_at == state.expires_at
    after_deadline = state.expires_at + timedelta(seconds=1)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: after_deadline)
    with pytest.raises(KeyError, match="expired"):
        await manager.status(state.sandbox_id)
    assert await manager._store.get(state.sandbox_id) is None


@pytest.mark.asyncio
async def test_unknown_owner_cannot_even_expire_someone_elses_container(monkeypatch):
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    after_deadline = state.expires_at + timedelta(seconds=1)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: after_deadline)
    with pytest.raises(KeyError):
        await manager.require_owner(state.sandbox_id, app_id="factory", user_id="outsider")
    assert not any(kind == "terminate_session" for kind, _ in adapter.calls)
    assert await manager._store.get(state.sandbox_id) is not None


@pytest.mark.asyncio
async def test_unknown_create_outcome_holds_capacity_until_provider_deadline(monkeypatch):
    monkeypatch.setenv("SANDBOX_MAX_SESSIONS", "1")
    adapter = FakeSandboxAdapter()
    original = adapter.create_session
    adapter.create_session = AsyncMock(side_effect=RuntimeError("unavailable"))
    manager = _manager(adapter)
    with pytest.raises(RuntimeError):
        await _create(manager)
    with pytest.raises(PreviewCapacityError):
        await _create(manager, user_id="other-owner")
    pending = await manager._store.list()
    assert len(pending) == 1
    assert pending[0]["phase"] == "provisioning"
    assert pending[0]["session_id"] is None
    with pytest.raises(RuntimeError):
        await _create(manager)
    adapter.create_session.assert_awaited_once()
    adapter.create_session = original
    after_deadline = pending[0]["expires_at"] + timedelta(seconds=1)
    monkeypatch.setattr(preview_sessions, "_utcnow", lambda: after_deadline)
    assert (await _create(manager)).session_id
    assert await manager._store.get(pending[0]["sandbox_id"]) is None


@pytest.mark.asyncio
async def test_stop_cleans_up_even_when_websocket_is_already_closed():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    socket = AsyncMock()
    socket.close.side_effect = RuntimeError("closed")
    manager._ws_clients[state.sandbox_id] = {socket}
    await manager.stop(state.sandbox_id)
    with pytest.raises(KeyError):
        await _read(manager, state)
    assert state.sandbox_id not in manager._ws_clients
    assert any(kind == "terminate_session" for kind, _ in adapter.calls)


@pytest.mark.asyncio
async def test_owner_and_host_limits_allow_reuse_and_release_capacity(monkeypatch):
    monkeypatch.setenv("SANDBOX_MAX_SESSIONS", "2")
    monkeypatch.setenv("SANDBOX_MAX_OWNER_SESSIONS", "1")
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    assert (await _create(manager)).sandbox_id == state.sandbox_id
    before = len(adapter.calls)
    with pytest.raises(PreviewCapacityError):
        await _create(manager, "other-artifact")
    assert len(adapter.calls) == before
    second = await _create(manager, user_id="second")
    with pytest.raises(PreviewCapacityError):
        await _create(manager, user_id="third")
    await manager.stop(second.sandbox_id)
    assert (await _create(manager, user_id="third")).session_id


@pytest.mark.asyncio
async def test_concurrent_creations_never_exceed_configured_capacity(monkeypatch):
    monkeypatch.setenv("SANDBOX_MAX_SESSIONS", "1")
    adapter = FakeSandboxAdapter()
    database = FakePreviewDatabase()
    workers = [_manager(adapter, store=_store(database)) for _ in range(4)]
    results = await asyncio.gather(*(_create(manager, user_id=str(i)) for i, manager in enumerate(workers)), return_exceptions=True)
    assert sum(isinstance(item, PreviewCapacityError) for item in results) == 3
    assert len([call for call in adapter.calls if call[0] == "create_session"]) == 1


@pytest.mark.asyncio
async def test_shared_capacity_waits_for_another_worker_to_release_a_session(monkeypatch):
    monkeypatch.setenv("SANDBOX_MAX_SESSIONS", "1")
    adapter = FakeSandboxAdapter()
    database = FakePreviewDatabase()
    first = _manager(adapter, store=_store(database))
    second = _manager(adapter, store=_store(database))
    second._queue_seconds = 1
    active = await _create(first)
    waiting = asyncio.create_task(_create(second, user_id="another-user"))
    try:
        async with asyncio.timeout(1):
            while len(await first._store.list()) < 2:
                await asyncio.sleep(0)
        assert not waiting.done()
        assert len([call for call in adapter.calls if call[0] == "create_session"]) == 1
        await first.stop(active.sandbox_id)
        admitted = await waiting
        assert admitted.session_id and admitted.sandbox_id != active.sandbox_id
        assert len([call for call in adapter.calls if call[0] == "create_session"]) == 2
    finally:
        if not waiting.done():
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting


@pytest.mark.asyncio
async def test_cleanup_expires_previews_but_shutdown_preserves_live_session(monkeypatch):
    adapter = FakeSandboxAdapter()
    store = _store()
    manager = _manager(adapter, store=store)
    monkeypatch.setattr(preview_sessions, "_manager", manager)
    async with preview_sessions_lifespan(None):
        expired = await _create(manager)
        after_deadline = expired.expires_at + timedelta(seconds=1)
        monkeypatch.setattr(preview_sessions, "_utcnow", lambda: after_deadline)
        await manager.cleanup()
        assert await store.get(expired.sandbox_id) is None
        live = await _create(manager)
        await _sync_manifest(manager, live)
        await manager.start(live.sandbox_id)
    restarted = _manager(adapter, store=_store(store._db))
    assert (await _create(restarted)).sandbox_id == live.sandbox_id
    assert (await restarted.status(live.sandbox_id)).status == "running"
    terminated = [kwargs["session_id"] for kind, kwargs in adapter.calls if kind == "terminate_session"]
    assert terminated == [expired.session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile,expected", [
    (None, ["entered", "exited"]),
    ("host", ["entered", "exited"]),
    ("worker", []),
])
async def test_studio_preview_maintenance_runs_only_in_host_profile(monkeypatch, profile, expected):
    from mozaiksai.hosts import studio

    events = []

    @asynccontextmanager
    async def preview_lifespan(_app):
        events.append("entered")
        try:
            yield
        finally:
            events.append("exited")

    if profile is None:
        monkeypatch.delenv("MOZAIKS_STARTUP_SERVICE_PROFILE", raising=False)
    else:
        monkeypatch.setenv("MOZAIKS_STARTUP_SERVICE_PROFILE", profile)
    monkeypatch.setattr(studio, "preview_sessions_lifespan", preview_lifespan)
    async with studio._studio_preview_sessions_lifespan(None):
        assert events == ([] if profile == "worker" else ["entered"])
    assert events == expected


@pytest.mark.asyncio
async def test_failure_terminates_sandbox_without_hiding_cleanup_outages():
    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    state = await _create(manager)
    result = await manager.start(state.sandbox_id)
    assert result.session_id is None
    assert any(kind == "terminate_session" for kind, _ in adapter.calls)
    other = await _create(manager)
    adapter.terminate_session = AsyncMock(side_effect=ConnectionError())
    result = await manager.start(other.sandbox_id)
    assert result.session_id is not None
    assert (await _read(manager, other)).session_id == other.session_id


@pytest.fixture
def api_client(monkeypatch):
    import mozaiksai.core.sandbox.preview_sessions as sessions
    from mozaiksai.core.auth.websocket_auth import WebSocketUser

    adapter = FakeSandboxAdapter()
    manager = _manager(adapter)
    monkeypatch.setattr(sessions, "_manager", manager)
    principal = UserPrincipal(user_id="tester", app_id="factory", email=None, name=None, roles=[], scopes=[], raw_claims={})

    async def resolve_artifact(user, artifact_id, registry_id):
        if (user.app_id, user.user_id, artifact_id, registry_id) != ("factory", "tester", "artifact-a", "appreg-a"):
            raise HTTPException(status_code=404, detail="Artifact not found")
        return "preview-app", {"app.json": MANIFEST}

    async def resolve_build(user, registry_id):
        if (user.app_id, user.user_id, registry_id) != ("factory", "tester", "appreg-a"):
            raise HTTPException(status_code=404, detail="Build target not found")
        return "preview-app"

    async def websocket_auth(_socket):
        return WebSocketUser(user_id=principal.user_id, app_id=principal.app_id, email=None, name=None, roles=[], scopes=[], raw_claims={}, provider="test")

    monkeypatch.setattr("mozaiksai.hosts.routers.sandbox.authenticate_websocket", websocket_auth)
    app = FastAPI()
    app.include_router(create_sandbox_router(
        resolve_scope=lambda user: (user.app_id, user.user_id), resolve_build=resolve_build,
        resolve_artifact=resolve_artifact,
    ))
    app.dependency_overrides[require_user_scope] = lambda: principal
    with TestClient(app) as client:
        yield client, adapter, principal


CREATE_URL = "/api/artifacts/artifact-a/sandbox?build_registry_id=appreg-a"
RECOVER_URL = "/api/sandbox?build_registry_id=appreg-a"


@pytest.mark.asyncio
async def test_generic_router_hides_sealed_sessions_even_from_same_owner(api_client, keycloak_preview_environment, monkeypatch):
    client, adapter, _ = api_client
    manager = preview_sessions._manager
    registrar = Mock(side_effect=AssertionError("Sealed candidates cannot use the preview registrar"))
    monkeypatch.setattr(preview_sessions, "resolve_keycloak_preview_registrar", registrar)
    adapter.stage_sealed_files = AsyncMock()
    archive = build_deterministic_archive([
        ArchiveEntry(path="app/app.json", content=MANIFEST.encode()),
        ArchiveEntry(path="requirements.txt", content=b"mozaiksai==0.2.0\n"),
    ])
    state = await manager.create_sealed_candidate(
        "candidate-a", app_id="factory", user_id="tester", target_app_id="preview-app",
        build_registry_id="appreg-a", archive_bytes=archive,
        archive_sha256=archive_digest(archive), image_id="sha256:" + "a" * 64,
    )
    created = next(kwargs for name, kwargs in adapter.calls if name == "create_session")
    assert created["envs"] == {}
    assert client.get(RECOVER_URL).json() == {"sessions": []}
    assert client.get(f"/api/sandbox/{state.sandbox_id}/status").status_code == 404
    assert client.post(f"/api/sandbox/{state.sandbox_id}/sync", json={"files": [], "deleted": []}).status_code == 404
    assert client.post(f"/api/sandbox/{state.sandbox_id}/start").status_code == 404
    assert client.post(f"/api/sandbox/{state.sandbox_id}/stop").status_code == 404
    await manager.stop(state.sandbox_id)
    registrar.assert_not_called()


def test_router_recovers_actual_identity_and_safe_dto_without_provider_calls(api_client):
    client, adapter, _ = api_client
    assert client.get(RECOVER_URL).json() == {"sessions": []}
    assert adapter.calls == []
    sid = client.post(CREATE_URL).json()["sandboxId"]
    client.post(f"/api/sandbox/{sid}/start")
    before = list(adapter.calls)

    response = client.get(RECOVER_URL)

    assert response.status_code == 200
    assert response.json() == {"sessions": [{
        "sandboxId": sid, "artifactId": "artifact-a", "buildRegistryId": "appreg-a",
        "status": "running", "previewUrl": "https://preview.example", "lastError": None,
    }]}
    assert client.get("/api/sandbox").json() == response.json()
    assert adapter.calls == before
    assert client.post(f"/api/sandbox/{sid}/stop").status_code == 200
    assert client.get(RECOVER_URL).json() == {"sessions": []}


def test_router_requires_owned_registry_before_reading_sessions(api_client, monkeypatch):
    client, adapter, _ = api_client
    listing = AsyncMock(side_effect=AssertionError("Foreign registry read preview ledger"))
    monkeypatch.setattr(preview_sessions._manager, "list_for_build", listing)
    assert client.get("/api/sandbox").json() == {"sessions": []}
    assert client.get("/api/sandbox?build_registry_id=foreign").status_code == 404
    listing.assert_not_awaited()
    assert not adapter.calls


def test_router_recovery_failure_never_becomes_empty_success_or_leaks_details(api_client, monkeypatch):
    client, adapter, _ = api_client
    monkeypatch.setattr(preview_sessions._manager, "list_for_build", AsyncMock(
        side_effect=RuntimeError("private-database-credential"),
    ))
    response = client.get(RECOVER_URL)
    assert response.status_code == 503
    assert response.json() == {"detail": "Preview recovery unavailable; try again shortly"}
    monkeypatch.setattr(preview_sessions._manager, "list_for_owner", AsyncMock(
        side_effect=RuntimeError("private-database-credential"),
    ))
    response = client.get("/api/sandbox")
    assert response.status_code == 503
    assert response.json() == {"detail": "Preview recovery unavailable; try again shortly"}
    assert not adapter.calls


def test_router_create_sync_start_status_stop(api_client):
    client, adapter, _ = api_client
    created = client.post(CREATE_URL)
    assert created.status_code == 200, created.text
    sid = created.json()["sandboxId"]
    assert any(kind == "write_files" for kind, _ in adapter.calls)
    assert client.post(f"/api/sandbox/{sid}/sync", json={"files": [], "deleted": []}).status_code == 200
    assert client.post(f"/api/sandbox/{sid}/start").json()["status"] == "running"
    assert client.get(f"/api/sandbox/{sid}/status").json()["previewUrl"] == "https://preview.example"
    assert client.post(f"/api/sandbox/{sid}/stop").status_code == 200
    assert client.get(f"/api/sandbox/{sid}/status").status_code == 404


def test_router_requires_persisted_owned_artifact_before_allocating(api_client):
    client, adapter, _ = api_client
    assert client.post("/api/artifacts/artifact-a/sandbox").status_code == 422
    assert client.post("/api/artifacts/invented/sandbox?build_registry_id=appreg-a").status_code == 404
    assert client.post("/api/artifacts/artifact-a/sandbox?build_registry_id=foreign").status_code == 404
    assert not adapter.calls


@pytest.mark.parametrize("field,value", [("user_id", "outsider"), ("app_id", "foreign-host")])
def test_all_http_operations_enforce_owner(api_client, field, value):
    client, adapter, principal = api_client
    sid = client.post(CREATE_URL).json()["sandboxId"]
    setattr(principal, field, value)
    count = len(adapter.calls)
    for path in ("start", "stop", "sync"):
        assert client.post(f"/api/sandbox/{sid}/{path}", json={"files": [], "deleted": []}).status_code == 404
    assert client.get(f"/api/sandbox/{sid}/status").status_code == 404
    assert client.get(RECOVER_URL).status_code == 404
    assert client.get("/api/sandbox").json() == {"sessions": []}
    assert len(adapter.calls) == count


def test_websocket_owner_receives_status_foreign_owner_is_rejected(api_client):
    client, _, principal = api_client
    sid = client.post(CREATE_URL).json()["sandboxId"]
    with client.websocket_connect(f"/ws/sandbox/{sid}") as socket:
        assert socket.receive_json()["status"] == "starting"
    principal.user_id = "outsider"
    with pytest.raises(WebSocketDisconnect) as raised, client.websocket_connect(f"/ws/sandbox/{sid}"):
        pass
    assert raised.value.code == 1008


def test_router_invalid_paths_and_identifiers(api_client):
    client, _, _ = api_client
    assert client.post("/api/artifacts/bad%20id!/sandbox?build_registry_id=appreg-a").status_code == 400
    assert client.get(f"/api/sandbox/{'a' * 129}/status").status_code == 400
    sid = client.post(CREATE_URL).json()["sandboxId"]
    assert client.post(f"/api/sandbox/{sid}/sync", json={"deleted": ["../outside"]}).status_code == 422


def test_provider_failure_is_503_without_raw_error(api_client):
    client, adapter, _ = api_client
    adapter.create_session = AsyncMock(side_effect=RuntimeError("secret-value"))
    response = client.post(CREATE_URL)
    assert response.status_code == 503
    assert "secret-value" not in response.text


def test_capacity_exhaustion_returns_429_without_allocating(api_client):
    import mozaiksai.core.sandbox.preview_sessions as sessions

    client, adapter, _ = api_client
    sessions._manager.create_or_reuse = AsyncMock(side_effect=PreviewCapacityError("Preview capacity reached"))
    response = client.post(CREATE_URL)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "15"
    assert not adapter.calls


@pytest.mark.parametrize("operation", ["create", "sync", "start", "status", "stop"])
@pytest.mark.parametrize("failure", [PreviewOperationBusy, PreviewLeaseLostError, PreviewRecoveryRequired])
def test_coordination_conflicts_are_retryable_http_409(api_client, monkeypatch, operation, failure):
    client, adapter, _ = api_client
    sid = client.post(CREATE_URL).json()["sandboxId"]
    before = list(adapter.calls)
    name = "create_or_reuse" if operation == "create" else operation
    monkeypatch.setattr(preview_sessions._manager, name, AsyncMock(side_effect=failure("Preview operation unavailable")))

    if operation == "create":
        response = client.post(CREATE_URL)
    elif operation == "status":
        response = client.get(f"/api/sandbox/{sid}/status")
    else:
        response = client.post(f"/api/sandbox/{sid}/{operation}", json={"files": [], "deleted": []})

    assert response.status_code == 409, response.text
    assert response.headers["Retry-After"] == "2"
    assert adapter.calls == before


@pytest.mark.parametrize("operation", ["create", "owner", "sync", "start", "status", "stop"])
def test_database_failures_are_sanitized_http_503(api_client, monkeypatch, operation):
    from pymongo.errors import ServerSelectionTimeoutError

    client, adapter, _ = api_client
    sid = client.post(CREATE_URL).json()["sandboxId"]
    before = list(adapter.calls)
    name = {"create": "create_or_reuse", "owner": "require_owner"}.get(operation, operation)
    monkeypatch.setattr(preview_sessions._manager, name, AsyncMock(
        side_effect=ServerSelectionTimeoutError("database-credential-must-stay-private"),
    ))

    if operation == "create":
        response = client.post(CREATE_URL)
    elif operation in {"owner", "status"}:
        response = client.get(f"/api/sandbox/{sid}/status")
    else:
        response = client.post(f"/api/sandbox/{sid}/{operation}", json={"files": [], "deleted": []})

    assert response.status_code == 503, response.text
    assert "credential" not in response.text
    assert adapter.calls == before
