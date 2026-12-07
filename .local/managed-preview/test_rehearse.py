from unittest.mock import AsyncMock

import httpx
import pytest

import rehearse


@pytest.mark.asyncio
@pytest.mark.parametrize(("callback", "browser_error"), [
    ("http://127.0.0.1:3333/auth/callback", False),
    ("http://localhost:3333/wrong", False),
    ("http://127.0.0.1:3333/auth/callback", True),
])
async def test_managed_lifecycle_stops_on_callback_failure(monkeypatch, callback, browser_error):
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
    registrar._lookup.side_effect = [{"redirectUris": [callback], "clientId": "fixture-client"}, None]
    store = AsyncMock()
    store.get.return_value = {"provider": "docker", "session_id": "a" * 64}
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8187",
                                 transport=httpx.MockTransport(respond)) as api:
        if browser_error:
            browser = AsyncMock(side_effect=RuntimeError("fixture browser failed"))
            with pytest.raises(RuntimeError, match="fixture browser failed"):
                await rehearse.lifecycle(api, registrar, store, "registry", "artifact", browser)
            browser.assert_awaited_once_with("http://127.0.0.1:3333", "test-id", "fixture-client")
        elif callback.endswith("/wrong"):
            with pytest.raises(AssertionError):
                await rehearse.lifecycle(api, registrar, store, "registry", "artifact")
        else:
            await rehearse.lifecycle(api, registrar, store, "registry", "artifact")
    assert requests[-1] == "/api/sandbox/test-id/stop"
    assert registrar._lookup.await_count == 2


@pytest.mark.parametrize("name", ["fixture_scripted_replay", "fixture_admitted_manifest",
                                 "fixture_artifact_seed", "preview_allocation",
                                 "preview_start", "preview_callback", "member_browser_assertions"])
def test_phase_receipt_excludes_exception_payload(name, capsys):
    with pytest.raises(AssertionError):
        with rehearse.phase(name):
            raise AssertionError("sensitive injected response body")
    assert capsys.readouterr().out.strip() == (
        '{"phase": "' + name + '", "status": "failed", "failure_type": "AssertionError"}'
    )
