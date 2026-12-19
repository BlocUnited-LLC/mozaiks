"""Private browser checks use a disposable issuer and the real app auth adapter."""

import asyncio
import base64
import json
import os
import time
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from mozaiksai.core.auth.adapters.base import AuthError
from mozaiksai.core.auth.adapters.jwt_adapter import GenericJWTAdapter
from mozaiksai.core.sandbox import preview_identity
from mozaiksai.core.semantics.archive import archive_digest
from tests.test_artifact_preview_sessions import _manager
from tests.test_sealed_candidate_preview import (
    APP_JSON,
    IDENTITY,
    IMAGE_ID,
    _archive,
    _SealedAdapter,
)

PRIVATE = APP_JSON.replace(b"false", b"true")
AUTH = (Path(__file__).parents[1] / "factory_app/app/config/auth.yaml").read_bytes()


def _modulus(key):
    return json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))["n"]


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


async def _boot(manager, modulus, app=PRIVATE, auth=AUTH):
    files = {"app/app.json": app}
    if auth:
        files["app/config/auth.yaml"] = auth
    archive = _archive(**files)
    return await manager.create_sealed_candidate(
        **IDENTITY, archive_bytes=archive, archive_sha256=archive_digest(archive),
        image_id=IMAGE_ID, validation_key=modulus,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("modulus", [
    "", "A" * 342, "_" * 342, "a" * 10000, "!" * 342, "'; exit 0", 123,
    base64.urlsafe_b64encode(bytes([254]) * 256).decode().rstrip("="),
])
async def test_invalid_modulus_rejected_before_allocation(modulus):
    manager = _manager(_SealedAdapter())
    manager._provider_resolver = lambda: pytest.fail("Invalid modulus reached provider")
    with pytest.raises(ValueError, match="verification key"):
        await _boot(manager, modulus)


@pytest.mark.asyncio
@pytest.mark.parametrize(("app", "auth"), [
    (APP_JSON, AUTH), (PRIVATE.replace(b"true", b"1"), AUTH), (b'{"appId":"preview-app"}', AUTH),
    (PRIVATE, None), (PRIVATE, b"{}"),
])
async def test_validation_key_requires_explicit_authenticated_app(signing_key, app, auth):
    manager = _manager(_SealedAdapter())
    manager._provider_resolver = lambda: pytest.fail("Missing private contract reached provider")
    with pytest.raises(ValueError, match="Sealed validation identities"):
        await _boot(manager, _modulus(signing_key), app, auth)


@pytest.mark.asyncio
async def test_private_boot_keeps_only_a_public_key_in_the_isolated_command(monkeypatch, signing_key):
    adapter = _SealedAdapter()
    manager = _manager(adapter)
    monkeypatch.setenv("MOZAIKS_PREVIEW_ENV_AUTH_ISSUER", "https://other.invalid")
    modulus = _modulus(signing_key)
    state = await _boot(manager, modulus)
    try:
        assert state.status == "running" and state.preview_url is None
        assert modulus not in str(await manager._store.get(state.sandbox_id))
        calls = [params for name, params in adapter.calls if name == "run_command" and params.get("background")]
        start, = calls
        assert start["command"] == (
            f"python -I -m mozaiksai.core.sandbox.preview_identity {modulus} > /tmp/mozaiks-sealed-start.log 2>&1"
        )
        for _, params in adapter.calls:
            assert not params.get("envs")
            if params is not start:
                assert modulus not in str(params)
            assert "other.invalid" not in str(params)
        with pytest.raises(ValueError, match="fresh sealed"):
            await _boot(manager, modulus)
    finally:
        await manager.stop(state.sandbox_id)


def test_local_public_keys_and_real_access_token_validation(tmp_path, signing_key, monkeypatch):
    (tmp_path / "app.json").write_bytes(PRIVATE)
    monkeypatch.setattr(preview_identity, "Path", lambda _: tmp_path)
    key = _modulus(signing_key)

    async def verify():
        adapter = GenericJWTAdapter()
        now = int(time.time())
        claims = {
            "sub": "reader", "iss": preview_identity.ISSUER, "aud": preview_identity.AUDIENCE,
            "iat": now, "exp": now + 60, "app_id": "preview-app", "tid": "org", "workspace_id": "shared",
        }

        def token(typ, payload):
            return jwt.encode(payload, signing_key, algorithm="RS256", headers={"kid": preview_identity.KEY_ID, "typ": typ})

        reader = await adapter.validate_token(token("at+jwt", claims))
        assert (reader.user_id, reader.app_id, reader.tenant_id, reader.workspace_id) == (
            "reader", "preview-app", "org", "shared",
        )
        with pytest.raises(AuthError):
            await adapter.validate_token(token("JWT", claims))
        with pytest.raises(AuthError):
            await adapter.validate_token(token("at+jwt", {**claims, "aud": preview_identity.CLIENT_ID}))

    def runtime(*, app_root, preview_url):
        assert app_root == tmp_path and preview_url == "http://127.0.0.1:3000"
        assert os.environ["AUTH_ENABLED"] == "true" and os.environ["AUTH_PROVIDER"] == "jwt"
        assert os.environ["VITE_OIDC_CLIENT_ID"] == preview_identity.CLIENT_ID
        assert not os.getenv("AUTH_ACCESS_TOKEN_TYPE_CLAIM") and not os.getenv("MOZAIKS_OIDC_DISCOVERY_URL")
        endpoint = urlsplit(os.environ["AUTH_JWKS_URL"])
        assert endpoint.hostname == "127.0.0.1" and endpoint.scheme == "http"
        client = HTTPConnection(endpoint.hostname, endpoint.port, timeout=3)
        try:
            client.request("GET", endpoint.path)
            response = client.getresponse()
            assert response.status == 200
            assert json.loads(response.read()) == {"keys": [{
                "kid": preview_identity.KEY_ID, "kty": "RSA", "use": "sig", "alg": "RS256", "e": "AQAB", "n": key,
            }]}
            client.request("GET", "/.well-known/openid-configuration")
            assert client.getresponse().status == 404
        finally:
            client.close()
        asyncio.run(verify())
        return 0

    monkeypatch.setattr(preview_identity.preview_runtime, "run_runtime", runtime)
    with patch.dict(os.environ, AUTH_ACCESS_TOKEN_TYPE_CLAIM="typ", MOZAIKS_OIDC_DISCOVERY_URL="https://other.invalid"):
        assert preview_identity.run(key) == 0
