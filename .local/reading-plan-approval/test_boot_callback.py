import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mozaiksai.core.sandbox.keycloak_registration import KeycloakPreviewRegistrationError, KeycloakPreviewRegistrar

from boot_callback import ISSUER, allocate_and_launch, check_registrar


def test_managed_registrar_cannot_use_current_fixture_browser_issuer():
    with pytest.raises(KeycloakPreviewRegistrationError, match="HTTPS or local development HTTP"):
        KeycloakPreviewRegistrar(server_url="http://identity:8080", realm="native-fixture",
                                 client_id="fixture", client_secret="synthetic-only")
    local = KeycloakPreviewRegistrar(server_url="http://127.0.0.1:8188", realm="native-fixture",
                                     client_id="fixture", client_secret="synthetic-only")
    assert local.issuer != ISSUER
    with pytest.raises(ValueError, match="must_match"):
        check_registrar(local)


@pytest.mark.asyncio
@pytest.mark.parametrize("egress_denied", [False, True])
async def test_handoff_calls_guarded_launcher_and_always_cleans(tmp_path, egress_denied):
    receipt = {"artifactId": "draft", "appId": "app", "buildRegistryId": "registry", "ownerSubject": "owner"}
    actor = {"username": "fixture-owner", "password": "synthetic", "subject": "owner", "private": "drop"}
    inventory = {"job": "job", "networkId": "net", "identityId": "keycloak", "browserImage": "browser"}
    manager = SimpleNamespace(
        create_or_reuse=AsyncMock(return_value=SimpleNamespace(sandbox_id="sandbox")),
        sync=AsyncMock(), start=AsyncMock(return_value=SimpleNamespace(
            status="running", preview_url="http://127.0.0.1:3000")),
        stop=AsyncMock(),
    )
    store = SimpleNamespace(get=AsyncMock(return_value={"sandbox_id": "sandbox"}))
    invoked = []

    async def launch(root):
        invoked.append(True)
        assert json.loads((root / "reading-callback-job.json").read_text()) == inventory
        assert "private" not in json.loads((root / "reading-callback-actor.json").read_text())
        if egress_denied:
            raise RuntimeError("egress guard refused")

    async def run():
        await allocate_and_launch(tmp_path, receipt=receipt, inventory=inventory, actor=actor,
            manager=manager, store=store, resolve_files=AsyncMock(return_value=("app", {"app.json": "{}"})),
            launch=launch)

    if egress_denied:
        with pytest.raises(RuntimeError, match="egress guard"):
            await run()
    else:
        await run()
    assert invoked == [True]
    manager.sync.assert_awaited_once()
    manager.stop.assert_awaited_once_with("sandbox")
    assert not list(tmp_path.iterdir())
