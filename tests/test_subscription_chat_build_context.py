"""A workspace build context can shape the subscription designer's prompt.

The canonical subscription workflow (``SubscriptionContractDesigner``) runs in
the build journey and in the Customer plans chat. A product workspace that
hosts apps (for example one with its own payment terms) supplies that context
the same way it does for the other Factory workflows: a
``build_context/{name}/context.yaml`` that applies to the workflow and declares
a catalog projection. These tests load the workflow's own middleware
declarations through the runtime loader, so they fail if the declaration is
removed or no longer resolves.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mozaiksai.core.workflow.context.projection import inject_build_context_projections
from mozaiksai.core.workflow.execution.middleware import (
    _resolve_import,
    load_prompt_middleware_entries,
)

WORKFLOWS = Path(__file__).resolve().parents[1] / "factory_app" / "workflows"
WORKFLOW = "SubscriptionContractDesigner"
AGENT = "ContractDesignerAgent"


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _workspace_context(root: Path, *, applies_to: str) -> None:
    context = root / "CommerceTerms"
    _write_yaml(context / "context.yaml", {
        "context_id": "commerce_terms",
        "applies_to_workflows": [applies_to],
        "assets": [{"path": "terms.yaml", "kind": "catalog", "projections": [{
            "id": "commerce_terms", "records": "terms", "recipients": [AGENT],
            "render": "summary", "marker": "HOSTED_COMMERCE_TERMS", "heading": "Hosted commerce terms",
        }]}],
    })
    _write_yaml(context / "terms.yaml", {"terms": [
        {"id": "payment_provider", "label": "Every plan is sold through the host's payment provider"},
    ]})


class _DesignerAgent:
    name = AGENT

    def __init__(self, build_context_root: Path) -> None:
        self._system_message = "Design the app's plans."
        self.context_variables = {"workflow_name": WORKFLOW, "build_context_root": str(build_context_root)}


def _designer_middleware() -> list:
    entries = [
        entry for entry in load_prompt_middleware_entries(WORKFLOW, base_path=str(WORKFLOWS))
        if entry.get("agent") in (AGENT, "all")
    ]
    resolved = [_resolve_import(WORKFLOW, entry.get("filename"), entry["function"], WORKFLOWS / WORKFLOW)[0]
                for entry in entries]
    assert all(resolved), "every declared designer middleware must resolve"
    return resolved


def test_the_designer_declares_the_shared_build_context_projection() -> None:
    assert inject_build_context_projections in _designer_middleware()


@pytest.mark.parametrize(("applies_to", "reaches_designer"), [(WORKFLOW, True), ("AppGenerator", False)])
def test_a_workspace_catalog_reaches_the_designer_only_when_it_applies_to_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, applies_to: str, reaches_designer: bool,
) -> None:
    root = tmp_path / "workspace" / "build_context"
    _workspace_context(root, applies_to=applies_to)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MOZAIKS_BUILD_CONTEXT_PATH", raising=False)
    monkeypatch.delenv("MOZAIKS_APP_WORKSPACE_PATH", raising=False)
    agent = _DesignerAgent(root)

    projection = next(fn for fn in _designer_middleware() if fn is inject_build_context_projections)
    projection(agent, [])

    assert agent._system_message.startswith("Design the app's plans.")
    assert ("Every plan is sold through the host's payment provider" in agent._system_message) is reaches_designer
