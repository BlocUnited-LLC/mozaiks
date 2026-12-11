import json
from unittest.mock import AsyncMock

import pytest
from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter

from isolated_preview import GATEWAY, LABEL, IsolatedPreviewAdapter

NET, SESSION = "a" * 64, "b" * 64
JOB = "reading-net-" + "c" * 32
IMAGE = "sha256:" + "d" * 64
PROFILE = {"LLM_PRIMARY_BASE_URL": "http://127.0.0.1:18763/v1"}
META = {"purpose": "artifact_preview"}
PEERS = {"identity": "e" * 64, "db": "f" * 64}
NETWORK = {"Id": NET, "Name": JOB, "Driver": "bridge", "Internal": True, "EnableIPv6": False,
           "Options": {GATEWAY: "isolated"}, "Labels": {LABEL: JOB},
           "Containers": {PEERS["identity"]: {"Name": JOB + "-identity", "IPv4Address": "172.28.0.2/16"},
                          PEERS["db"]: {"Name": JOB + "-db", "IPv4Address": "172.28.0.3/16"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("network", [None, {**NETWORK, "Internal": False},
                                      {**NETWORK, "EnableIPv6": True}, {**NETWORK, "Labels": {}}, {**NETWORK, "Containers": {}}])
async def test_rejects_untrusted_network_before_run(monkeypatch, network):
    result = (0, json.dumps([network]), "") if network else (1, "", "")
    backend = AsyncMock(return_value=result)
    monkeypatch.setattr(DockerSandboxAdapter, "_run", backend)
    adapter = IsolatedPreviewAdapter(network_id=NET, job=JOB, image=IMAGE, peer_ids=PEERS)
    with pytest.raises(RuntimeError, match="fixture network"):
        await adapter.create_session(metadata=META, envs=PROFILE)
    assert backend.await_count == 1


@pytest.mark.asyncio
async def test_allocates_and_stops_exact_owned_preview(monkeypatch):
    backend = AsyncMock(side_effect=[(0, json.dumps([NETWORK]), ""), (0, SESSION, ""), (0, "", ""), (0, "", "")])
    monkeypatch.setattr(DockerSandboxAdapter, "_run", backend)
    adapter = IsolatedPreviewAdapter(network_id=NET, job=JOB, image=IMAGE, peer_ids=PEERS)
    with pytest.raises(ValueError, match="trusted"):
        await adapter.create_session(metadata={**META, "network": "bridge"}, envs=PROFILE)
    backend.assert_not_awaited()
    assert (await adapter.create_session(metadata=META, envs=PROFILE)).session_id == SESSION
    args = backend.await_args.args[0]
    assert args[args.index("--network") + 1] == NET
    assert args[args.index("--dns") + 1] == "127.0.0.1"
    assert "db:172.28.0.3" in args and "identity:172.28.0.2" in args
    assert "-p" not in args
    assert await adapter.get_preview_url(session_id=SESSION, port=3000) == "http://reading-preview:3000"
    assert await adapter.terminate_session(session_id=NET) is False
    assert await adapter.terminate_session(session_id=SESSION)
    assert backend.await_args_list[-2].args[0] == ["docker", "stop", SESSION]
    assert backend.await_args.args[0][-1] == f"id={SESSION}"

@pytest.mark.asyncio
async def test_private_preview_origin_requires_browser_namespace_handoff():
    from mozaiksai.core.sandbox.keycloak_registration import KeycloakPreviewRegistrationError, _callback

    adapter = IsolatedPreviewAdapter(network_id=NET, job=JOB, image=IMAGE, peer_ids=PEERS)
    adapter.owned_sessions.add(SESSION)
    origin = await adapter.get_preview_url(session_id=SESSION, port=3000)
    with pytest.raises(KeycloakPreviewRegistrationError):
        _callback(origin, "/auth/callback")
    loopback, _ = _callback("http://127.0.0.1:3000", "/auth/callback")
    assert loopback == "http://127.0.0.1:3000"
