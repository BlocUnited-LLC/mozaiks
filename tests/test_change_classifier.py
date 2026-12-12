from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mozaiksai.control_plane import (
    ChangeClassifierResult,
    ControlPlaneCapabilityConfig,
    ControlPlaneCheckpointManifest,
    ControlPlaneConfig,
    ControlPlaneManifest,
    ControlPlanePromptDefinition,
    ControlPlanePromptsManifest,
    ControlPlaneToolContext,
    ControlPlaneToolDefinition,
    ControlPlaneToolResult,
    ControlPlaneToolsManifest,
    LLMChangeClassifier,
    LoadedControlPlanePack,
)

# ---------------------------------------------------------------------------
# Fake AG2 agent infrastructure
# ---------------------------------------------------------------------------

class _FakeReply:
    def __init__(self, result: Any) -> None:
        self._result = result
        self.body = result.model_dump_json() if hasattr(result, "model_dump_json") else str(result)

    async def content(self, *, retries: int = 0) -> Any:
        return self._result


class _FakeAgent:
    """Records ask() calls and returns a preset ChangeClassifierResult."""

    def __init__(self, system_prompt: str, llm_config: dict[str, Any]) -> None:
        self.system_prompt = system_prompt
        self.llm_config = llm_config
        self.calls: list[dict] = []

    async def ask(self, user_prompt: str, **kwargs: Any) -> _FakeReply:
        self.calls.append({"user_prompt": user_prompt, **kwargs})
        return _FakeReply(
            ChangeClassifierResult(
                change_class="feature",
                rationale="Adds a new capability.",
                confidence=0.8,
                signals=["new_capability"],
            )
        )


class _FakeToolExecutor:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute_tool(self, call, *, context=None):
        assert isinstance(context, ControlPlaneToolContext)
        self.calls.append({"call": call, "context": context})
        return ControlPlaneToolResult(success=True, output={"tool_id": call.tool_id, "app_id": context.app_id})


def _enabled_refinement_policy() -> ControlPlaneConfig:
    return ControlPlaneConfig(
        enabled=True,
        llm_profiles={"classifier": {"llm_config": {"model": "gpt-5-mini", "temperature": 0.0}}},
        classifier=ControlPlaneCapabilityConfig(enabled=True, llm_profile="classifier"),
    )


def _pack() -> LoadedControlPlanePack:
    return LoadedControlPlanePack(
        path=Path("factory_app/refinement_harness"),
        manifest=ControlPlaneManifest(
            schema_version="mozaiks.refinement_harness.v1",
            checkpoints=[
                ControlPlaneCheckpointManifest(
                    event="request_submitted",
                    prompt_id="change_classifier_system",
                    tool_ids=["get_revision_context", "get_build_record_summary"],
                ),
            ],
        ),
        prompts=ControlPlanePromptsManifest(
            schema_version="mozaiks.refinement_harness.v1.prompts",
            prompts=[
                ControlPlanePromptDefinition(
                    id="change_classifier_system",
                    content="system prompt from pack",
                )
            ],
        ),
        tools=ControlPlaneToolsManifest(
            schema_version="mozaiks.refinement_harness.tools.v1",
            tools=[
                ControlPlaneToolDefinition(
                    id="get_revision_context",
                    kind="context_tool",
                    description="Load revision context",
                    entrypoint="example.tools:get_revision_context",
                    available_to=["request_submitted"],
                ),
                ControlPlaneToolDefinition(
                    id="get_build_record_summary",
                    kind="context_tool",
                    description="Load build record state",
                    entrypoint="example.tools:get_build_record_summary",
                    available_to=["request_submitted"],
                ),
            ],
        ),
    )


@pytest.mark.asyncio
async def test_change_classifier_uses_refinement_policy_llm_config() -> None:
    tool_executor = _FakeToolExecutor()
    created: list[_FakeAgent] = []

    def capturing_factory(system_prompt: str, llm_config: dict, *, middleware: list) -> _FakeAgent:
        a = _FakeAgent(system_prompt, llm_config)
        created.append(a)
        return a

    classifier = LLMChangeClassifier(
        agent_factory=capturing_factory,
        config_loader=_enabled_refinement_policy,
        pack_loader=_pack,
        tool_executor=tool_executor,
    )

    result = await classifier.classify(
        build_family="app_bundle",
        build_key="app_bundle",
        raw_user_request="Add exports for reporting",
        app_id="app_1", user_id="user_1",
        extra={
            "files_manifest": [{"path": f"private-source-path-{i}", "sha256": "a" * 64} for i in range(5_000)],
            "settings_selection": {"kind": "subscription"},
        },
    )

    assert isinstance(result, ChangeClassifierResult)
    assert result.change_class == "feature"
    assert result.rationale == "Adds a new capability."
    assert result.confidence == 0.8
    assert result.signals == ["new_capability"]

    assert len(created) == 1
    assert created[0].system_prompt == "system prompt from pack"
    assert created[0].llm_config == {"model": "gpt-5-mini", "temperature": 0.0}

    assert len(created[0].calls) == 1
    assert "refinement_context_json:" in created[0].calls[0]["user_prompt"]
    assert '"get_revision_context"' in created[0].calls[0]["user_prompt"]
    prompt = created[0].calls[0]["user_prompt"]
    assert "Add exports for reporting" in prompt and "selected_settings_kind: subscription" in prompt
    assert "private-source-path" not in prompt and len(prompt.encode()) < 2_000

    assert len(tool_executor.calls) == 2
    assert tool_executor.calls[0]["context"].build_family == "app_bundle"
    assert tool_executor.calls[0]["context"].build_key == "app_bundle"
    assert len(tool_executor.calls[0]["context"].extra["files_manifest"]) == 5_000


@pytest.mark.asyncio
async def test_change_classifier_requires_enabled_refinement_engine() -> None:
    classifier = LLMChangeClassifier(
        agent_factory=lambda sp, lc, *, middleware: _FakeAgent(sp, lc),
        config_loader=lambda: ControlPlaneConfig(enabled=False),
        pack_loader=_pack,
        tool_executor=_FakeToolExecutor(),
    )

    with pytest.raises(RuntimeError, match="Refinement Engine is disabled"):
        await classifier.classify(
            build_family="app_bundle",
            raw_user_request="Add exports for reporting",
            app_id="app_1", user_id="user_1",
        )


@pytest.mark.parametrize("intent", [None, "theme_color_patch", "visual_redesign", "new_logo"])
def test_classifier_branding_intent_round_trips_through_persisted_contract(intent) -> None:
    from mozaiksai.core.artifacts.models import ChangeIntentDoc

    result = ChangeClassifierResult(
        change_class="design", branding_intent=intent, rationale="Requested brand change.",
        confidence=0.9, signals=[],
    )
    assert ChangeClassifierResult.model_validate_json(result.model_dump_json()).branding_intent == intent
    document = ChangeIntentDoc.model_validate(result.model_dump(exclude={"existing_presentation_only"}))
    assert ChangeIntentDoc.model_validate_json(document.model_dump_json()).branding_intent == intent


def test_branding_intent_omission_and_unknown_values_have_explicit_contracts() -> None:
    from pydantic import ValidationError

    from mozaiksai.core.artifacts.models import ChangeIntentDoc

    payload = {"change_class": "patch", "rationale": "Fix typo.", "confidence": 1.0, "signals": []}
    assert ChangeClassifierResult.model_validate(payload).branding_intent is None
    assert ChangeIntentDoc.model_validate(payload).branding_intent is None
    for model in (ChangeClassifierResult, ChangeIntentDoc):
        with pytest.raises(ValidationError, match="branding_intent"):
            model.model_validate({**payload, "branding_intent": "ThemeCapture"})
