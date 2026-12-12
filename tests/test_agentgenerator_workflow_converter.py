from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_workflow_converter_module():
    workspace = Path(__file__).resolve().parents[1]
    file_path = workspace / "factory_app" / "workflows" / "AgentGenerator" / "tools" / "workflow_converter.py"
    module_name = "tests.workflow_converter_direct"
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


workflow_converter = _load_workflow_converter_module()


def test_promote_generated_workflow_copies_to_active_workflows_root(tmp_path: Path) -> None:
    source = tmp_path / "generated" / "workflows" / "app-1" / "build-1" / "ReviewWorkflow"
    target_root = tmp_path / "active" / "workflows"
    (source / "tools").mkdir(parents=True)
    (source / "orchestrator.yaml").write_text("workflow_name: ReviewWorkflow\n", encoding="utf-8")
    (source / "tools" / "review.py").write_text("def review():\n    return None\n", encoding="utf-8")

    result = workflow_converter.promote_generated_workflow(source, target_root)

    target = target_root / "ReviewWorkflow"
    assert result["status"] == "success"
    assert result["target_dir"] == str(target.resolve())
    assert (target / "orchestrator.yaml").exists()
    assert (target / "tools" / "review.py").exists()

