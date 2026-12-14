from __future__ import annotations

from typing import Any

import pytest


class _FakeManager:
    def get_config(self, workflow_name: str) -> dict[str, Any]:
        return {
            "agents": [
                {
                    "name": "ResearchAgent",
                    "structured_outputs_required": False,
                    "prompt_sections": [
                        {"heading": "[ROLE]", "content": "Research the app."}
                    ],
                    "web_search": True,
                    "web_fetch": True,
                }
            ]
        }

    def get_auto_tool_agents(self, workflow_name: str) -> set[str]:
        return set()

    def resolve_workflow_path(self, workflow_name: str) -> None:
        return None


def _tool_names(agent: Any) -> list[str]:
    return [str(getattr(tool, "name", "")) for tool in getattr(agent, "tools", ())]


@pytest.mark.asyncio
async def test_create_agents_skips_native_web_tools_for_openai_chat_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools
    from mozaiksai.core.workflow.outputs import structured

    async def _fake_llm_config(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        return None, {
            "config_list": [
                {"model": "gpt-4o-mini", "api_type": "openai", "api_key": "test-key"}
            ]
        }

    monkeypatch.setattr(factory, "workflow_manager", _FakeManager())
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda _config: {})
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _workflow: {})
    monkeypatch.setattr(llm_config, "get_llm_config", _fake_llm_config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", _fake_llm_config)
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda _workflow: {})

    agents = await factory.create_agents("ValueEngine", context_variables={})

    assert _tool_names(agents["ResearchAgent"]) == []


@pytest.mark.asyncio
async def test_create_agents_attaches_native_web_tools_for_openai_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools
    from mozaiksai.core.workflow.outputs import structured

    async def _fake_llm_config(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        return None, {
            "config_list": [
                {"model": "gpt-4o-mini", "api_type": "openai", "api_key": "test-key"}
            ],
            "use_responses_api": True,
        }

    monkeypatch.setattr(factory, "workflow_manager", _FakeManager())
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda _config: {})
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _workflow: {})
    monkeypatch.setattr(llm_config, "get_llm_config", _fake_llm_config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", _fake_llm_config)
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda _workflow: {})

    agents = await factory.create_agents("ValueEngine", context_variables={})

    # The Responses API hosts web search but no fetch tool; its search opens pages.
    assert _tool_names(agents["ResearchAgent"]) == ["web_search"]


@pytest.mark.asyncio
async def test_openai_responses_web_tools_are_accepted_by_ag2_responses_mapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live build 2026-12-14: an attached WebFetchTool made every GPT-6 Luna build
    fail at ValueEngine's first research call with UnsupportedToolError."""
    import inspect

    from ag2.config.openai.mappers import tool_to_responses_api

    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools
    from mozaiksai.core.workflow.outputs import structured

    async def _fake_llm_config(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        return None, {
            "config_list": [
                {"model": "gpt-6-luna", "api_type": "openai", "api_key": "test-key"}
            ],
            "use_responses_api": True,
        }

    monkeypatch.setattr(factory, "workflow_manager", _FakeManager())
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda _config: {})
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _workflow: {})
    monkeypatch.setattr(llm_config, "get_llm_config", _fake_llm_config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", _fake_llm_config)
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda _workflow: {})

    agents = await factory.create_agents("ValueEngine", context_variables={})

    native = [tool for tool in agents["ResearchAgent"].tools if hasattr(tool, "schemas")]
    assert native
    for tool in native:
        schemas = tool.schemas(None)
        if inspect.isawaitable(schemas):
            schemas = await schemas
        for schema in schemas:
            tool_to_responses_api(schema)  # raises UnsupportedToolError if the route cannot carry it


@pytest.mark.asyncio
async def test_create_agents_keeps_both_web_tools_for_providers_that_host_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools
    from mozaiksai.core.workflow.outputs import structured

    async def _fake_llm_config(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        return None, {
            "config_list": [
                {"model": "gemini-3.8-flash", "api_type": "google", "api_key": "test-key"}
            ],
            "ag2_native_web_tools": True,
        }

    monkeypatch.setattr(factory, "workflow_manager", _FakeManager())
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda _config: {})
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _workflow: {})
    monkeypatch.setattr(llm_config, "get_llm_config", _fake_llm_config)
    monkeypatch.setattr(structured, "get_llm_for_workflow", _fake_llm_config)
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda _workflow: {})

    agents = await factory.create_agents("ValueEngine", context_variables={})

    assert _tool_names(agents["ResearchAgent"]) == ["web_search", "web_fetch"]
