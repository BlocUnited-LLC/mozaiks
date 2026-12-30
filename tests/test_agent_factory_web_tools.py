from __future__ import annotations

import inspect
from typing import Any

import pytest


class _FakeManager:
    def __init__(self, *, search: bool, fetch: bool) -> None:
        self.search = search
        self.fetch = fetch

    def get_config(self, workflow_name: str) -> dict[str, Any]:
        return {
            "agents": [
                {
                    "name": "ResearchAgent",
                    "structured_outputs_required": False,
                    "prompt_sections": [
                        {"heading": "[ROLE]", "content": "Research the app."}
                    ],
                    "web_search": self.search,
                    "web_fetch": self.fetch,
                }
            ]
        }

    def get_auto_tool_agents(self, workflow_name: str) -> set[str]:
        return set()

    def resolve_workflow_path(self, workflow_name: str) -> None:
        return None


def _tool_names(agent: Any) -> list[str]:
    return [str(getattr(tool, "name", "")) for tool in getattr(agent, "tools", ())]


@pytest.fixture
def web_agent(monkeypatch: pytest.MonkeyPatch):
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools
    from mozaiksai.core.workflow.outputs import structured

    monkeypatch.delenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", raising=False)
    monkeypatch.delenv("MOZAIKS_JOURNEY_GATEWAY_BASE_URL", raising=False)
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda _config: {})
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _workflow: {})
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda _workflow: {})

    async def create(*, api_type="openai", search=True, fetch=True, **options):
        monkeypatch.setattr(factory, "workflow_manager", _FakeManager(search=search, fetch=fetch))

        async def fake_config(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
            model = "gemini-3.8-flash" if api_type == "google" else "gpt-6-luna"
            entry = {"model": model, "api_type": api_type, "api_key": "test-key"}
            return None, {"config_list": [entry], **options}

        monkeypatch.setattr(llm_config, "get_llm_config", fake_config)
        monkeypatch.setattr(structured, "get_llm_for_workflow", fake_config)
        agents = await factory.create_agents("ValueEngine", context_variables={})
        return agents["ResearchAgent"]

    return create


@pytest.mark.parametrize("model", ["gpt-5-search-api", "gpt-5-search-api-2025-10-14",
                                   "gpt-4o-mini-search-preview", "gpt-4o-search-preview-2025-03-11"])
def test_dedicated_search_models_cannot_bypass_web_tool_policy(model, monkeypatch):
    from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
    from mozaiksai.core.session.studio_models import studio_model_spec

    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_MODEL", model)
    with pytest.raises(ValueError, match="web search"):
        studio_model_spec("openai")

    monkeypatch.setenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", "1")
    with pytest.raises(ValueError, match="web search"):
        llm_config_to_ag2_config({"config_list": [{"api_type": "openai", "model": model, "api_key": "test-key"}]})


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, "0", "invalid"])
async def test_paid_search_needs_operator_consent(web_agent, monkeypatch, setting):
    if setting is not None:
        monkeypatch.setenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", setting)
    agent = await web_agent(use_responses_api=True, ag2_native_web_tools=True)
    assert _tool_names(agent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"use_responses_api": False, "responses_api": True},
                                     {"use_responses_api": True, "ag2_native_web_tools": False}])
async def test_search_opt_in_preserves_route_and_explicit_denials(web_agent, monkeypatch, options):
    monkeypatch.setenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", "1")
    assert _tool_names(await web_agent(**options)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "fetch"), [("use_responses_api", True), ("responses_api", False)])
async def test_authorized_openai_responses_tools_pass_real_mapper(web_agent, monkeypatch, flag, fetch):
    from ag2.config.openai.mappers import tool_to_responses_api

    monkeypatch.setenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", "1")
    agent = await web_agent(fetch=fetch, **{flag: True})
    assert _tool_names(agent) == ["web_search"]
    for tool in agent.tools:
        schemas = tool.schemas(None)
        if inspect.isawaitable(schemas):
            schemas = await schemas
        assert schemas
        for schema in schemas:
            tool_to_responses_api(schema)


@pytest.mark.asyncio
async def test_fetch_never_enables_search(web_agent, monkeypatch):
    monkeypatch.setenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH", "1")
    assert _tool_names(await web_agent(use_responses_api=True, search=False)) == []


@pytest.mark.asyncio
async def test_create_agents_keeps_both_web_tools_for_providers_that_host_them(web_agent):
    agent = await web_agent(api_type="google", ag2_native_web_tools=True)
    assert _tool_names(agent) == ["web_search", "web_fetch"]
