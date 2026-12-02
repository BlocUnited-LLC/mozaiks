"""UI generation receives actual caller inputs, excluding runtime authority."""

from pathlib import Path
from types import SimpleNamespace

import yaml

from factory_app.workflows._shared.workflow_integration import (
    extract_workflow_integration_metadata_from_bundle_entries,
)
from factory_app.workflows.AppGenerator.tools.hook_workflow_integration_contract import (
    inject_workflow_integration_contract,
)


def test_ui_prompt_launch_inputs_come_from_workflow_authority_contract():
    definitions = {
        "document_id": {"type": "string", "source": {"type": "state", "default": None}},
        "artifact_version_id": {"type": "string", "source": {"type": "state", "default": None}},
        "private_token": {"type": "string", "source": {"type": "config", "env_var": "PRIVATE_TOKEN"}},
        "run_build_binding": {"type": "object", "source": {"type": "state", "default": None}},
        "route_receipt": {"type": "object", "authority_class": "closed_writer_routing_state", "writer_ids": ["transition_router"], "source": {"type": "state", "default": None}},
    }
    metadata = extract_workflow_integration_metadata_from_bundle_entries([{
        "workflow_name": "DocumentReview", "files": [
            {"filename": "orchestrator.yaml", "content": "workflow_name: DocumentReview\nworkflow_startup_mode: UserDriven\n"},
            {"filename": "context_variables.yaml", "content": yaml.safe_dump({"definitions": definitions})},
        ],
    }])
    inputs = metadata["workflows"][0]["launch_context_variables"]
    assert inputs == {"document_id": "string", "artifact_version_id": "string"}
    metadata["source_artifact_version_id"] = "workflow_record"
    agent = SimpleNamespace(name="AppSchemaAgent", context_variables={"workflow_integration_metadata": metadata}, system_message="Page author")
    agent.update_system_message = lambda text: setattr(agent, "system_message", text)
    inject_workflow_integration_contract(agent, [])
    assert '"document_id": "string"' in agent.system_message
    assert "private_token" not in agent.system_message
    assert "route_receipt" not in agent.system_message


def test_page_authors_and_quality_review_receive_the_contract_in_actual_workflow_middleware():
    root = Path(__file__).resolve().parents[1] / "factory_app/workflows/AppGenerator"
    middleware = yaml.safe_load((root / "middleware.yaml").read_text(encoding="utf-8"))
    bindings = {item["agent"] for item in middleware["prompt_middleware"]
                if item.get("function") == "inject_workflow_integration_contract"
                and item.get("filename") == "hook_workflow_integration_contract.py"}
    assert {"AppSchemaAgent", "FrontendStubAgent", "AppUIQualityAgent"} <= bindings
