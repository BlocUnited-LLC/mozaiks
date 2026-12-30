"""
Tests for hook_workflow_archetypes_context.py and the middleware.yaml registrations
that close Gap #7 (archetype library gap for WorkflowBundleBuilderAgent).

Verifies:
- middleware.yaml registers hook_workflow_archetypes_context.py for WorkflowBundleBuilderAgent
- middleware.yaml registers hook_ai_pack_archetype_context.py for WorkflowBundleBuilderAgent
- inject_workflow_archetypes_context fires for AI-native capability_ids
- Injected section header contains archetype name
- Canonical agent sequence and hard_constraints appear in injected content
- No-op for non-AI-native workflows
- No-op for non-WorkflowBundleBuilderAgent agents
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_AGENTGEN_DIR = (
    Path(__file__).parent.parent
    / "factory_app"
    / "workflows"
    / "AgentGenerator"
)
_HOOKS_YAML = _AGENTGEN_DIR / "middleware.yaml"
_APPGEN_CATALOG_DIR = (
    Path(__file__).parent.parent
    / "factory_app"
    / "build_context"
    / "AppGenerator"
)
_WORKFLOW_ARCHETYPES_YAML = _APPGEN_CATALOG_DIR / "workflow_archetypes.yaml"


def _worker_context(capability_id: str | None, *, name: str | None = None) -> dict[str, Any]:
    """The context a WorkflowBundleBuilderAgent task worker actually has.

    current_task is a WorkflowInPack item (extra="forbid", no capability_id); the
    capability id is on the declared workflow surface in design_surface_map, and
    PatternAgent names the workflow `_to_pascal(capability_id)`.
    """
    workflow_name = name or "".join(part.capitalize() for part in str(capability_id).split("-"))
    surfaces = []
    if capability_id:
        surfaces.append({"surface_id": capability_id.replace("-", "_"), "surface_kind": "workflow",
                         "workflow_triggers": [capability_id]})
    return {
        "current_task": {"name": workflow_name, "role": "primary", "description": "d", "pattern_id": 3,
                         "pattern_name": "Feedback Loop", "initial_agent": "WorkflowBundleBuilderAgent",
                         "initial_message": f"workflow_name={workflow_name}"},
        "design_surface_map": {"surfaces": surfaces},
    }


class _FakeAgent:
    def __init__(self, name: str, context_variables: dict[str, Any] | None = None):
        self.name = name
        self.system_message = "Base prompt."
        self.context_variables = context_variables or {}

    def update_system_message(self, msg: str) -> None:
        self.system_message = msg


def _run_hook(agent: _FakeAgent) -> None:
    from factory_app.workflows.AgentGenerator.tools.hook_workflow_archetypes_context import (
        inject_workflow_archetypes_context,
    )
    inject_workflow_archetypes_context(agent, [])


# ---------------------------------------------------------------------------
# middleware.yaml registration checks
# ---------------------------------------------------------------------------

class TestHooksYamlRegistration:
    def _hooks(self):
        with _HOOKS_YAML.open(encoding="utf-8") as f:
            return yaml.safe_load(f).get("prompt_middleware", [])

    def test_hook_workflow_archetypes_registered_for_workflowbundlebuilderagent(self):
        hooks = self._hooks()
        match = [
            h for h in hooks
            if h.get("agent") == "WorkflowBundleBuilderAgent"
            and "hook_workflow_archetypes_context" in str(h.get("filename", ""))
        ]
        assert match, (
            "middleware.yaml must register hook_workflow_archetypes_context.py "
            "for WorkflowBundleBuilderAgent"
        )

    def test_hook_ai_pack_archetype_registered_for_workflowbundlebuilderagent(self):
        hooks = self._hooks()
        match = [
            h for h in hooks
            if h.get("agent") == "WorkflowBundleBuilderAgent"
            and "hook_ai_pack_archetype_context" in str(h.get("filename", ""))
        ]
        assert match, (
            "middleware.yaml must register hook_ai_pack_archetype_context.py "
            "for WorkflowBundleBuilderAgent to fire the [AI PACK CALLBACK CONTRACT] injection"
        )


# ---------------------------------------------------------------------------
# Functional injection tests
# ---------------------------------------------------------------------------

def test_planner_sees_both_features_but_only_assigned_trigger_guides_worker():
    from factory_app.workflows.AgentGenerator.tools.hook_ai_pack_archetype_context import (
        inject_ai_pack_archetype_context,
    )

    context = _worker_context("proposals-review-workflow")
    surfaces = context["design_surface_map"]["surfaces"]
    surfaces.extend(_worker_context("invoices-extraction-workflow")["design_surface_map"]["surfaces"])
    planner = _FakeAgent("PatternAgent", context)
    inject_ai_pack_archetype_context(planner, [])
    assert "proposals-review-workflow" in planner.system_message
    assert "invoices-extraction-workflow" in planner.system_message

    def render():
        worker = _FakeAgent("WorkflowBundleBuilderAgent", context)
        inject_ai_pack_archetype_context(worker, [])
        _run_hook(worker)
        return worker.system_message

    context["current_task"]["design_surface_id"] = surfaces[0]["surface_id"]
    prompt = render()
    assert "proposals-review-workflow" in prompt and "ai_review" in prompt
    assert "invoices-extraction-workflow" not in prompt and "ai_extraction" not in prompt
    assert "result_write_plans" in prompt and "record_review_result" not in prompt

    # An explicit surface mismatch or ambiguous name must never impose a sibling's roster.
    context["current_task"]["design_surface_id"] = surfaces[1]["surface_id"]
    prompt = render()
    assert "[WORKFLOW ARCHETYPE]" not in prompt and "Assigned workflow trigger" not in prompt
    assert "result_write_plans" in prompt
    context["current_task"]["design_surface_id"] = None
    surfaces[1]["workflow_triggers"].append("proposals-review-workflow")
    assert "[WORKFLOW ARCHETYPE]" not in render()
    context["current_task"]["name"] = "CustomProposalCoach"
    assert "Assigned workflow trigger" not in render()


class TestInjectWorkflowArchetypesContext:
    def test_injects_for_review_workflow(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context("proposals-review-workflow"),
        )
        _run_hook(agent)
        assert "[WORKFLOW ARCHETYPE]" in agent.system_message
        assert "ai_review" in agent.system_message

    def test_injects_for_analysis_workflow(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context("documents-analysis-workflow"),
        )
        _run_hook(agent)
        assert "[WORKFLOW ARCHETYPE]" in agent.system_message
        assert "ai_analysis" in agent.system_message

    def test_injects_for_extraction_workflow(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context("invoices-extraction-workflow"),
        )
        _run_hook(agent)
        assert "[WORKFLOW ARCHETYPE]" in agent.system_message
        assert "ai_extraction" in agent.system_message

    def test_injected_content_includes_canonical_agent_sequence(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context("proposals-review-workflow"),
        )
        _run_hook(agent)
        msg = agent.system_message
        # ai_review canonical sequence: IntakeAgent, ReviewerAgent, ResultAgent
        assert "IntakeAgent" in msg
        assert "ReviewerAgent" in msg
        assert "ResultAgent" in msg

    def test_injected_content_includes_hard_constraints(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context("proposals-review-workflow"),
        )
        _run_hook(agent)
        assert "HARD CONSTRAINTS" in agent.system_message
        assert "BackendOnly" in agent.system_message

    def test_noop_for_non_ai_native_workflow(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context(None, name="RecommendationEngine"),
        )
        _run_hook(agent)
        assert "[WORKFLOW ARCHETYPE]" not in agent.system_message

    def test_noop_for_other_agent(self):
        agent = _FakeAgent(
            "PatternAgent",
            _worker_context("proposals-review-workflow"),
        )
        _run_hook(agent)
        assert "[WORKFLOW ARCHETYPE]" not in agent.system_message

    def test_noop_when_no_current_task(self):
        agent = _FakeAgent("WorkflowBundleBuilderAgent", {})
        _run_hook(agent)
        assert "[WORKFLOW ARCHETYPE]" not in agent.system_message

    def test_preserves_existing_system_message(self):
        agent = _FakeAgent(
            "WorkflowBundleBuilderAgent",
            _worker_context("docs-analysis-workflow"),
        )
        _run_hook(agent)
        assert "Base prompt." in agent.system_message
        assert "[WORKFLOW ARCHETYPE]" in agent.system_message


# ---------------------------------------------------------------------------
# workflow_archetypes.yaml content checks (ai_review / ai_analysis / ai_extraction)
# ---------------------------------------------------------------------------

class TestWorkflowArchetypesYamlAiNativePacks:
    def _archetypes(self) -> dict:
        with _WORKFLOW_ARCHETYPES_YAML.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data.get("archetypes", {})

    def test_ai_review_archetype_declared(self):
        assert "ai_review" in self._archetypes()

    def test_ai_analysis_archetype_declared(self):
        assert "ai_analysis" in self._archetypes()

    def test_ai_extraction_archetype_declared(self):
        assert "ai_extraction" in self._archetypes()

    def test_ai_review_has_canonical_agent_sequence(self):
        seq = self._archetypes()["ai_review"].get("canonical_agent_sequence") or []
        names = [k for entry in seq if isinstance(entry, dict) for k in entry]
        assert "ResultAgent" in names, "ai_review must include ResultAgent in canonical sequence"

    def test_ai_extraction_requires_task_batches(self):
        assert self._archetypes()["ai_extraction"].get("task_batches_required") is True


