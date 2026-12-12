"""The public workflow preflight validates data and ASTs without importing sources."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from mozaiksai.core.validation import (
    GeneratedWorkflowValidationRequest,
    validate_generated_workflow_bundle,
)


def _files(name="Support"):
    return {
        f"workflows/{name}/orchestrator.yaml": yaml.safe_dump({
            "schema_version": "mozaiks.orchestrator.v1", "workflow_name": name,
            "workflow_startup_mode": "AgentDriven", "initial_agent": "Helper",
        }),
        f"workflows/{name}/agents.yaml": "agents:\n  - name: Helper\n    structured_outputs_required: false\n    system_message: Answer the support request.\n",
        f"workflows/{name}/transition_graph.yaml": "transition_rules:\n  - source_agent: Helper\n    target_agent: terminate\n    transition_type: after_turn\n",
    }


def _check(files):
    return validate_generated_workflow_bundle(GeneratedWorkflowValidationRequest(files))


def _registry(*names):
    return {"version": 3, "workflows": [{"id": name, "startup_mode": "AgentDriven"} for name in names]}


def test_optional_runtime_defaults_and_absent_registry_are_valid():
    assert _check({}).passed
    assert _check(_files()).passed
    files = _files()
    files.pop("workflows/Support/transition_graph.yaml")
    assert _check(files).passed
    config = yaml.safe_load(files["workflows/Support/orchestrator.yaml"])
    config.pop("initial_agent")
    files["workflows/Support/orchestrator.yaml"] = yaml.safe_dump(config)
    assert _check(files).passed


@pytest.mark.parametrize("name", ["tools", "middleware", "ui_config", "a2a", "context_variables"])
@pytest.mark.parametrize("content", ["", "# Optional runtime defaults.\n"])
def test_present_empty_optional_sections_match_runtime_defaults(name, content):
    result = _check({**_files(), f"workflows/Support/{name}.yaml": content})
    assert result.passed, result.diagnostics


def test_canonical_pack_fixture_uses_real_parsers_and_static_tool_checks():
    from tests.test_agentgenerator_generate_and_download_collection import _minimal_workflow_files

    files = {f"workflows/Review/{row['filename']}": row["content"] for row in _minimal_workflow_files("Review", include_task_batches=True)}
    files["workflows/extended_orchestration/extension_registry.json"] = json.dumps(_registry("Review"))
    result = _check(files)
    assert result.passed, result.diagnostics


@pytest.mark.parametrize("path", [
    "app/app.json", "workflows/Support/.env", "workflows/Support/key.pem",
    "workflows/Support/unknown.yaml", "workflows/Support/backend.py",
    "workflows/_shared/tools.py", "workflows/Support/tools/../bad.py",
    "workflows/Support/tools\\bad.py", "workflows/Support/tools/CON.py",
    "workflows/.Hidden/orchestrator.yaml", "workflows/Extended_Orchestration/orchestrator.yaml",
])
def test_unknown_and_unsafe_files_are_not_dropped(path):
    result = _check({**_files(), path: "untrusted"})
    assert not result.passed
    assert result.diagnostics[0].code == "workflow_source_invalid"


@pytest.mark.parametrize("fault", ["missing_orchestrator", "name", "schema", "yaml", "transition", "model", "tool", "visual", "content_type", "collision"])
def test_contract_errors_return_canonical_diagnostics(fault):
    files = _files()
    if fault == "missing_orchestrator":
        del files["workflows/Support/orchestrator.yaml"]
    elif fault == "name":
        files["workflows/Support/orchestrator.yaml"] = files["workflows/Support/orchestrator.yaml"].replace("Support", "Foreign")
    elif fault == "schema":
        files["workflows/Support/orchestrator.yaml"] += "unknown: true\n"
    elif fault == "yaml":
        files["workflows/Support/agents.yaml"] = "agents: ["
    elif fault == "transition":
        files["workflows/Support/transition_graph.yaml"] = files["workflows/Support/transition_graph.yaml"].replace("terminate", "MissingAgent")
    elif fault == "model":
        files["workflows/Support/structured_outputs.yaml"] = "models: {}\nregistry:\n  Helper: MissingModel\n"
    elif fault == "tool":
        files["workflows/Support/tools.yaml"] = "tools:\n  - agent: Helper\n    file: missing.py\n    function: missing\n    tool_type: Agent_Tool\n"
    elif fault == "visual":
        files["workflows/Support/ui_config.yaml"] = "visual_agents: [MissingAgent]\n"
    elif fault == "content_type":
        files["workflows/Support/agents.yaml"] = b"not text"
    elif fault == "collision":
        files["workflows/Support/Agents.yaml"] = files["workflows/Support/agents.yaml"]
    result = _check(files)
    assert not result.passed
    assert all(issue.gate_id == "generated_workflow" and issue.severity == "error" for issue in result.diagnostics)


def test_candidate_init_is_parsed_but_never_imported(tmp_path):
    canary = tmp_path / "executed"
    files = _files()
    files["workflows/Support/__init__.py"] = f"from pathlib import Path\nPath({str(canary)!r}).write_text('executed')\nraise RuntimeError('never import me')\n"
    files["workflows/Support/tools/__init__.py"] = "# Package marker.\n"
    files["workflows/Support/ui/index.js"] = "export function register() {}\n"
    result = _check(files)
    assert result.passed, result.diagnostics
    assert not canary.exists()


def test_invalid_python_is_rejected_without_execution():
    files = {**_files(), "workflows/Support/__init__.py": "raise RuntimeError('never')\ninvalid syntax ("}
    result = _check(files)
    assert not result.passed
    assert any("not valid Python" in issue.message for issue in result.diagnostics)


@pytest.mark.parametrize("fault", ["unknown_source", "mode", "dependency", "input", "extends", "schema"])
def test_registry_and_input_reference_closure(fault):
    registry = _registry("Support")
    if fault == "unknown_source":
        registry = _registry("MissingWorkflow")
    elif fault == "mode":
        registry["workflows"][0]["startup_mode"] = "UserDriven"
    elif fault == "dependency":
        registry["workflows"][0]["dependencies"] = ["MissingWorkflow"]
    elif fault == "input":
        registry["workflows"][0]["inputs"] = [{"name": "missing", "workflow": "MissingWorkflow", "source": {"kind": "context", "context_key": "value"}}]
    elif fault == "extends":
        registry["extends"] = "untrusted/path"
    elif fault == "schema":
        registry["unexpected"] = True
    result = _check({**_files(), "workflows/extended_orchestration/extension_registry.json": json.dumps(registry)})
    assert not result.passed
    assert any(issue.code == "workflow_registry_invalid" for issue in result.diagnostics)


@pytest.mark.parametrize("extends", ["mozaiks.default_workflow_registry", " mozaiks.default_workflow_registry "])
def test_explicit_default_overlay_uses_trusted_data_without_candidate_imports(extends):
    registry = {**_registry("Support"), "extends": extends}
    result = _check({**_files(), "workflows/extended_orchestration/extension_registry.json": json.dumps(registry)})
    assert result.passed, result.diagnostics


@pytest.mark.parametrize("fault", [None, "not_persisted", "consumer_type", "consumer_authority"])
def test_cross_workflow_inputs_use_the_canonical_runtime_contract(fault):
    from tests.test_workflow_inputs import fixture

    registry, _, configs, _, _ = fixture()
    files = {}
    for name, config in configs.items():
        files.update(_files(name))
        files[f"workflows/{name}/context_variables.yaml"] = yaml.safe_dump(config["context_variables"])
    if fault == "not_persisted":
        configs["A"]["context_variables"]["definitions"]["result"]["persisted"] = False
    elif fault == "consumer_type":
        configs["C"]["context_variables"]["definitions"]["a_result"]["type"] = "string"
    elif fault == "consumer_authority":
        configs["C"]["context_variables"]["definitions"]["a_result"]["authorization"] = True
    for name, config in configs.items():
        files[f"workflows/{name}/context_variables.yaml"] = yaml.safe_dump(config["context_variables"])
    files["workflows/extended_orchestration/extension_registry.json"] = json.dumps(registry)
    result = _check(files)
    assert result.passed == (fault is None), result.diagnostics
    if fault:
        assert any(issue.code == "workflow_registry_invalid" for issue in result.diagnostics)


def test_yaml_diagnostic_names_the_owning_file():
    result = _check({**_files(), "workflows/Support/agents.yaml": "agents: ["})
    assert result.diagnostics[0].path == "workflows/Support/agents.yaml"


@pytest.mark.parametrize("remote", ["Helper", "MissingRoster"])
def test_a2a_agent_must_have_a_roster_entry(remote):
    files = _files()
    files["workflows/Support/a2a.yaml"] = yaml.safe_dump({"agents": [{"name": remote, "url": "http://127.0.0.1:1/agent"}]})
    if remote == "MissingRoster":
        files["workflows/Support/orchestrator.yaml"] = files["workflows/Support/orchestrator.yaml"].replace("initial_agent: Helper", "initial_agent: MissingRoster")
    result = _check(files)
    assert result.passed == (remote == "Helper"), result.diagnostics
    if remote == "MissingRoster":
        assert any("require declared roster" in issue.message for issue in result.diagnostics)


def test_runtime_context_contract_rejects_orphan_a2a_roster_reference():
    from mozaiksai.core.workflow.contract_validation import validate_workflow_context_contract

    with pytest.raises(ValueError, match="require declared roster"):
        validate_workflow_context_contract(workflow_name="Support", workflow_config={
            "agents": {"agents": {}}, "a2a": {"agents": [{"name": "MissingRoster", "enabled": True}]},
        })


def test_disabled_unused_a2a_entry_is_preserved():
    result = _check({**_files(), "workflows/Support/a2a.yaml": yaml.safe_dump({"agents": [
        {"name": "UnusedRemote", "enabled": False, "url": "http://127.0.0.1:1/agent"},
    ]})})
    assert result.passed, result.diagnostics


@pytest.mark.parametrize("wrapped", [False, True])
def test_flat_and_wrapped_rosters_allow_an_agent_named_agents(wrapped):
    from mozaiksai.core.workflow.contract_validation import validate_workflow_context_contract
    from mozaiksai.core.workflow.declarative.contracts import parse_agents_config

    parsed = parse_agents_config({"agents": [{"name": "agents", "system_message": "Answer requests.", "structured_outputs_required": False}]})
    validate_workflow_context_contract(workflow_name="Support", workflow_config={
        "agents": parsed if wrapped else parsed["agents"],
        "a2a": {"agents": [{"name": "agents", "url": "http://127.0.0.1:1/agent", "enabled": True}]},
    })


def test_existing_bundle_bounds_are_enforced(monkeypatch):
    from factory_app.workflows._shared import artifact_bundle

    monkeypatch.setattr(artifact_bundle, "APP_BUNDLE_MAX_FILE_BYTES", 32)
    assert not _check(_files()).passed
    monkeypatch.setattr(artifact_bundle, "APP_BUNDLE_MAX_FILE_BYTES", 8_000_000)
    monkeypatch.setattr(artifact_bundle, "APP_BUNDLE_MAX_FILES", 1)
    assert not _check(_files()).passed


def test_module_import_has_no_eager_factory_dependency():
    source = Path(__file__).parents[1] / "mozaiksai/core/validation/generated_workflow.py"
    import ast

    module = ast.parse(source.read_text(encoding="utf-8"))
    imports = [node for node in module.body if isinstance(node, ast.ImportFrom)]
    assert not any((node.module or "").startswith("factory_app") for node in imports)


def test_fresh_process_never_loads_environment_selected_workflow_code(tmp_path):
    root = tmp_path / "workflows"
    candidate = root / "Support"
    candidate.mkdir(parents=True)
    canary = tmp_path / "executed"
    files = _files()
    for path, content in files.items():
        (candidate / Path(path).name).write_text(content, encoding="utf-8")
    (candidate / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(canary)!r}).write_text('executed')\n", encoding="utf-8",
    )
    request_file = tmp_path / "files.json"
    request_file.write_text(json.dumps(files), encoding="utf-8")
    script = """
import importlib.abc
import json
import sys
class BlockRuntimeLoader(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in {'mozaiksai.core.workflow.workflow_manager', 'mozaiksai.core.workflow.llm_config'}:
            raise AssertionError('static validation imported runtime owner: ' + fullname)
sys.meta_path.insert(0, BlockRuntimeLoader())
from mozaiksai.core.validation import GeneratedWorkflowValidationRequest, validate_generated_workflow_bundle
assert not any(name.startswith('factory_app') for name in sys.modules)
with open(sys.argv[1], encoding='utf-8') as source:
    result = validate_generated_workflow_bundle(GeneratedWorkflowValidationRequest(json.load(source)))
assert result.passed, result.diagnostics
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(request_file)], capture_output=True, text=True, timeout=60,
        env={**os.environ, "MOZAIKS_WORKFLOWS_PATH": str(root)},
    )
    assert result.returncode == 0, result.stderr
    assert not canary.exists()
