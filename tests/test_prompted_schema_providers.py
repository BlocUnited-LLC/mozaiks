"""An agent declares the providers whose native schema compiler rejects its structured output.

The 2026-12-04 live traversal on Gemini 3.8 Flash (the platform default) failed at
AppGenerator's first planning turn: Gemini rejected AppPlanAgent's native schema as
"too many states for serving". Of 51 Factory schemas, exactly four AppGenerator ones
(56 to 104 KB) were rejected; every other one (up to 28 KB) compiled. A global
prompted mode stalled DesignDocs, so the choice is per agent and per provider.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from ag2.response import PromptedSchema
from pydantic import ValidationError

from mozaiksai.core.workflow.declarative.contracts import AgentSpec
from mozaiksai.core.workflow.outputs.structured import get_provider_response_model

ROOT = Path(__file__).resolve().parents[1]
GEMINI_REJECTED = {"AppPlanAgent", "AppSchemaAgent", "ConfigMiddlewareAgent", "ControllerAgent"}


def _agent(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "structured_outputs_required": True,
        "prompt_sections": [{"heading": "[ROLE]", "content": "Answer with the declared model."}],
        **extra,
    }


class _Manager:
    def get_config(self, workflow_name: str) -> dict[str, Any]:
        return {"agents": [
            _agent("LargeSchemaAgent", prompted_schema_providers=["google"]),
            _agent("SmallSchemaAgent"),
        ]}

    def get_auto_tool_agents(self, workflow_name: str) -> set[str]:
        return set()

    def resolve_workflow_path(self, workflow_name: str) -> None:
        return None


@pytest.fixture
def contract(monkeypatch):
    from mozaiksai.core.workflow.outputs.structured import get_structured_outputs_for_workflow

    monkeypatch.delenv("LLM_STRUCTURED_OUTPUT_MODE", raising=False)
    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(ROOT / "factory_app/workflows"))
    return get_structured_outputs_for_workflow("SubscriptionContractDesigner")["ContractDesignerAgent"]


async def _agents(monkeypatch, contract, api_type: str) -> dict[str, Any]:
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.agents import tools as agent_tools
    from mozaiksai.core.workflow.outputs import structured

    async def _llm(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        return None, {"config_list": [{"model": "test-model", "api_type": api_type, "api_key": "test-key"}]}

    monkeypatch.setattr(factory, "workflow_manager", _Manager())
    monkeypatch.setattr(factory, "load_a2a_agent_specs", lambda _config: {})
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow",
                        lambda _workflow: {"LargeSchemaAgent": contract, "SmallSchemaAgent": contract})
    monkeypatch.setattr(llm_config, "get_llm_config", _llm)
    monkeypatch.setattr(structured, "get_llm_for_workflow", _llm)
    monkeypatch.setattr(agent_tools, "load_agent_tool_functions", lambda _workflow: {})
    return await factory.create_agents("SchemaTransportProbe", context_variables={})


@pytest.mark.asyncio
async def test_a_declared_provider_uses_prompted_transport_for_the_agent_and_its_workers(monkeypatch, contract):
    agents = await _agents(monkeypatch, contract, "google")
    large, small = agents["LargeSchemaAgent"], agents["SmallSchemaAgent"]

    assert isinstance(large._response_schema, PromptedSchema)
    assert isinstance(large._mozaiks_prepare_response_schema(structured_model_cls=contract), PromptedSchema)
    assert not isinstance(small._response_schema, PromptedSchema)
    # Native Gemini gets the every-key-required wire projection, as OpenAI does.
    assert small._mozaiks_prepare_response_schema(structured_model_cls=contract) is get_provider_response_model(contract)


@pytest.mark.asyncio
async def test_other_providers_keep_the_native_schema(monkeypatch, contract):
    agents = await _agents(monkeypatch, contract, "openai")
    for name in ("LargeSchemaAgent", "SmallSchemaAgent"):
        assert not isinstance(agents[name]._response_schema, PromptedSchema)
        assert not isinstance(agents[name]._mozaiks_prepare_response_schema(structured_model_cls=contract), PromptedSchema)


def test_the_contract_accepts_only_known_providers():
    assert AgentSpec.model_validate(_agent("A", prompted_schema_providers=["google"])).prompted_schema_providers == ["google"]
    assert AgentSpec.model_validate(_agent("A")).prompted_schema_providers == []
    with pytest.raises(ValidationError):
        AgentSpec.model_validate(_agent("A", prompted_schema_providers=["gemini"]))


def test_appgenerator_declares_gemini_for_exactly_the_schemas_it_rejected():
    config = yaml.safe_load((ROOT / "factory_app/workflows/AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    declared = {
        agent["name"] for agent in config["agents"]
        if "google" in (agent.get("prompted_schema_providers") or [])
    }
    assert declared == GEMINI_REJECTED
