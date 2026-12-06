from unittest.mock import AsyncMock

import httpx
import pytest

import rehearse


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["http://127.0.0.1:3333/auth/callback", "http://localhost:3333/wrong"])
async def test_managed_lifecycle_stops_on_callback_failure(monkeypatch, callback):
    requests = []

    async def respond(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/sandbox"):
            return httpx.Response(200, json={"sandboxId": "test-id"})
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"status": "running", "previewUrl": "http://127.0.0.1:3333"})
        assert request.url.path.endswith("/stop")
        return httpx.Response(200)

    exists = iter([True, False])
    monkeypatch.setattr(rehearse, "container_exists", lambda _: next(exists))
    registrar = AsyncMock()
    registrar._lookup.side_effect = [{"redirectUris": [callback]}, None]
    store = AsyncMock()
    store.get.return_value = {"provider": "docker", "session_id": "a" * 64}
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8187",
                                 transport=httpx.MockTransport(respond)) as api:
        if callback.endswith("/wrong"):
            with pytest.raises(AssertionError):
                await rehearse.lifecycle(api, registrar, store, "registry", "artifact")
        else:
            await rehearse.lifecycle(api, registrar, store, "registry", "artifact")
    assert requests[-1] == "/api/sandbox/test-id/stop"
    assert registrar._lookup.await_count == 2
