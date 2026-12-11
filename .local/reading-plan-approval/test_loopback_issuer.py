"""Check the shared loopback issuer contract without starting a namespace."""
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest

from mozaiksai.core.sandbox import keycloak_registration as registration
from tests.test_keycloak_preview_registration import KeycloakStub, SECRET

ORIGIN = "http://127.0.0.1:18182"
ISSUER = ORIGIN + "/realms/studio"
PREVIEW = "http://127.0.0.1:3000"


@pytest.mark.asyncio
async def test_canonical_issuer_survives_registrar_and_preview_handoff(monkeypatch):
    monkeypatch.setenv("ENV", "test")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    realm = KeycloakStub()
    original = httpx.AsyncClient
    discovery = ISSUER + "/.well-known/openid-configuration"

    def fixture_peer(request):
        assert (request.url.scheme, request.url.host, request.url.port) == ("http", "127.0.0.1", 18182)
        assert request.headers["Host"] == "127.0.0.1:18182"
        if str(request.url) == discovery:
            return httpx.Response(200, json={"issuer": ISSUER})
        return realm.handle(request)

    def isolated_client(**kwargs):
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        return original(transport=httpx.MockTransport(fixture_peer), **kwargs)

    monkeypatch.setattr(registration.httpx, "AsyncClient", isolated_client)
    registrar = registration.KeycloakPreviewRegistrar(server_url=ORIGIN, realm="studio",
        client_id="preview-registrar", client_secret=SECRET)
    session_id = uuid4().hex
    config = await registrar.register(sandbox_id=session_id, target_app_id="reading-fixture",
                                      preview_url=PREVIEW, callback_path="/auth/callback")
    try:
        assert config["VITE_OIDC_AUTHORITY"] == config["AUTH_ISSUER"] == registrar.issuer == ISSUER
        assert urlsplit(config["AUTH_JWKS_URL"]).netloc == "127.0.0.1:18182"
        assert realm.created[0]["redirectUris"] == [PREVIEW + "/auth/callback"]
        assert SECRET not in config.values()
        async with isolated_client(follow_redirects=False, trust_env=False) as browser:
            response = await browser.get(config["VITE_OIDC_AUTHORITY"] + "/.well-known/openid-configuration")
            assert response.json()["issuer"] == config["AUTH_ISSUER"]
    finally:
        await registrar.remove(sandbox_id=session_id)
    assert not realm.clients
