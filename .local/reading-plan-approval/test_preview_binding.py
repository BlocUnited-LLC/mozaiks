"""Preview binding preflight for the disposable scripted-model fixture."""
from urllib.parse import urlsplit

import pytest

from mozaiksai.core.sandbox.preview_sessions import preview_resource_environment
from mozaiksai.core.workflow.llm_config import _load_raw_config_list

ENDPOINT = "http://127.0.0.1:18763/v1"
PROFILE = {
    "MOZAIKS_LLM_CONFIG_SKIP_MONGO": "1",
    "LLM_PRIMARY_API_TYPE": "openai",
    "LLM_PRIMARY_MODEL": "gpt-6-luna",
    "LLM_PRIMARY_API_KEY": "reading-approval-synthetic",
    "LLM_PRIMARY_BASE_URL": ENDPOINT,
    "LLM_USE_RESPONSES_API": "false",
    "LLM_FALLBACK_ENABLED": "false",
}


def assert_scripted_profile(config):
    if len(config) != 1:
        raise ValueError("reading_preview_route_count")
    route, = config
    url = urlsplit(route.get("base_url") or "")
    if (url.geturl() != ENDPOINT or route.get("api_key") != PROFILE["LLM_PRIMARY_API_KEY"]
            or route.get("api_type") != "openai" or route.get("model") != "gpt-6-luna"
            or route.get("use_responses_api") is not False):
        raise ValueError("reading_preview_route_mismatch")


@pytest.mark.asyncio
async def test_preview_resolves_only_scripted_route(monkeypatch):
    for name, value in PROFILE.items():
        monkeypatch.setenv("MOZAIKS_PREVIEW_ENV_" + name, value)
    forwarded = preview_resource_environment()
    for name, value in PROFILE.items():
        assert forwarded[name] == value
        monkeypatch.setenv(name, value)
    routes = await _load_raw_config_list(force=True)
    assert_scripted_profile(routes)
    with pytest.raises(ValueError, match="route_mismatch"):
        assert_scripted_profile([{**routes[0], "base_url": "https://example.invalid/v1"}])
    with pytest.raises(ValueError, match="route_count"):
        assert_scripted_profile([*routes, *routes])


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="Pinned artifact preview has no isolated browser-capable network allocation")
async def test_scripted_artifact_preview_requires_network_isolation(monkeypatch):
    from unittest.mock import AsyncMock
    from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter

    monkeypatch.delenv("SANDBOX_PREVIEW_PORT", raising=False)
    adapter = DockerSandboxAdapter()
    docker_args = AsyncMock(return_value=(0, "fixture-container\n", ""))
    monkeypatch.setattr(adapter, "_run", docker_args)
    await adapter.create_session(
        template="sha256:" + "a" * 64,
        envs=PROFILE,
        metadata={"purpose": "artifact_preview", "manager_sandbox_id": "fixture-reading-plan"},
    )
    args = docker_args.await_args.args[0]
    assert "127.0.0.1:0:3000" in args
    assert f"LLM_PRIMARY_BASE_URL={ENDPOINT}" in args
    assert "--network" in args, "artifact_preview_uses_default_bridge"
