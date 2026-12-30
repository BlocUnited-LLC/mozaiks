"""An accepted admin task must survive a renderer upgrade between processes."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.code_file_utils import task_batch_outputs
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow import task_batches

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / "factory_app/workflows"
SERVICES = ROOT / "factory_app/build_context/AppGenerator/templates/services"
ADMIN = ["services/admin_config.py", "services/routes/admin.py"]
CUSTOM = "modules/books/backend/api.py"


@pytest.fixture(scope="module")
def admitted():
    tasks = [
        {
            "task_id": name, "task_type": "api_surface", "initial_agent": "ControllerAgent",
            "owned_paths": paths, "depends_on": [], "capability_pack_id": None,
            "initial_message": "Build the reviewed files.",
        }
        for name, paths in (("admin", ADMIN), ("custom", [CUSTOM]))
    ]
    context = {"app_build_plan": {"build_tasks": tasks}, "app_task_batch_items": tasks}

    async def run(_runner, request):
        if request.task_id == "admin":
            output = {
                "mode": "app_backend_admin_surface",
                "app_backend_admin_config": {"schema_version": "mozaiks.admin.app_backend.v1", "panels": [{
                    "id": "plans", "label": "Plans", "section": "billing",
                    "renderer": "builtin", "builtin_panel": "subscriptions",
                }]},
                "code_files": [{"filename": name, "content": "BROKEN = True"} for name in ADMIN],
            }
        else:
            output = {
                "mode": "module_api_adapter", "app_backend_admin_config": None,
                "code_files": [{"filename": CUSTOM, "content": "def subtitle():\n    return 'First edition'\n"}],
            }
        return AG2TaskBatchRunnerResult(status=RunStatus.COMPLETED, output=output)

    async def checkpoint(updates):
        json.dumps(updates)

    with pytest.MonkeyPatch.context() as mp, patch.object(task_batches.AG2TaskBatchRunner, "run", run):
        mp.setenv("MOZAIKS_WORKFLOWS_PATH", str(WORKFLOWS))
        batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=WORKFLOWS).batches[0]
        asyncio.run(task_batches._execute_one_batch(
            workflow_name="AppGenerator", batch=batch, task_items=tasks, context_variables=context,
            agents={"ControllerAgent": object()}, chat_id=None, app_id="app", user_id="owner",
            fresh_agents_per_task=False, agents_factory=None, context_authority_policy=None, wf_logger=None,
            checkpoint=checkpoint, parent_channel_id="parent",
        ))
    results = context["app_task_batch_results"]
    assert not results.get("_failed"), results.get("_failed")
    files = {item["filename"]: item["content"] for item in results["admin"]["code_files"]}
    assert set(files) == set(ADMIN)
    assert all("BROKEN" not in content for content in files.values())
    assert "mozaiks.admin.app_backend.v1" in files[ADMIN[0]]
    assert "APIRouter" in files[ADMIN[1]]
    assert results["custom"]["code_files"] == [
        {"filename": CUSTOM, "content": "def subtitle():\n    return 'First edition'\n"}
    ]
    return json.dumps(context)


_REPLAY = """
import json, sys
from pathlib import Path
from factory_app.workflows.AppGenerator.tools import app_backend_admin_codegen as renderer
from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.code_file_utils import task_batch_outputs

source, templates, result = map(Path, sys.argv[1:4])
renderer.workflow_context_path = lambda *args: templates
ctx = json.loads(source.read_text(encoding="utf8"))
outputs = [payload for _, payload in task_batch_outputs(ctx)]
files = _merge_code_files(outputs, context_variables=ctx)
result.write_text(json.dumps({f["filename"]: f["content"] for f in files}), encoding="utf8")
if sys.argv[4] == "drift":
    try:
        _merge_code_files([ctx["app_task_batch_results"]["admin"]])
    except ValueError as exc:
        assert "Readmit" in str(exc)
    else:
        raise AssertionError("An unverified checkpoint silently re-rendered")
"""


@pytest.mark.parametrize("changed", [None, "admin_config.py.j2", "routes/admin.py"])
def test_fresh_process_assembles_only_admitted_bytes(tmp_path, admitted, changed):
    saved = tmp_path / "accepted.json"
    saved.write_text(admitted, encoding="utf8")
    for relative in ("admin_config.py.j2", "routes/admin.py"):
        target = tmp_path / relative
        target.parent.mkdir(exist_ok=True)
        target.write_bytes((SERVICES / relative).read_bytes() + (b"#" if changed == relative else b""))
    result = tmp_path / "assembled.json"
    subprocess.run(
        [sys.executable, "-B", "-c", _REPLAY, str(saved), str(tmp_path), str(result), "drift" if changed else "same"],
        cwd=ROOT, check=True, timeout=60,
    )
    files = json.loads(result.read_text(encoding="utf8"))
    accepted = json.loads(admitted)["app_task_batch_results"]
    for owner in ("admin", "custom"):
        for item in accepted[owner]["code_files"]:
            assert files[item["filename"]] == item["content"]


@pytest.mark.parametrize("change", ["metadata", "digest", "raw", "typed", "owner", "pending", "failed", "mode"])
def test_admin_replay_requires_original_accepted_evidence(admitted, change):
    ctx = json.loads(admitted)
    results = ctx["app_task_batch_results"]
    output = results["admin"]
    if change == "metadata":
        del results["_meta"]
    elif change == "digest":
        results["_meta"]["accepted_output_digests"] = []
    elif change == "raw":
        output["code_files"][0]["content"] = "BROKEN = True"
    elif change == "typed":
        output["app_backend_admin_config"]["panels"].append({"id": "tampered"})
    elif change == "owner":
        output["_worker_agent"] = "UnrelatedAgent"
    elif change == "pending":
        results["_meta"]["pending_tasks"] = ["admin"]
    elif change == "failed":
        results["_failed"] = {"admin": {"attempts": 1}}
    else:
        del output["mode"], output["app_backend_admin_config"]
    with pytest.raises(ValueError, match="readmission"):
        task_batch_outputs(ctx)


@pytest.mark.parametrize("invalid", ["missing", "duplicate", "foreign"])
def test_digest_alone_cannot_authorize_malformed_file_set(admitted, invalid):
    ctx = json.loads(admitted)
    results = ctx["app_task_batch_results"]
    files = results["admin"]["code_files"]
    if invalid == "missing":
        files.pop()
    elif invalid == "duplicate":
        files.append(files[0])
    else:
        files.extend(results["custom"]["code_files"])
    results["_meta"]["accepted_output_digests"]["admin"] = task_batches.task_evidence_digest(results["admin"])
    with pytest.raises(ValueError, match="readmission"):
        task_batch_outputs(ctx)


def test_partial_recovery_keeps_accepted_admin_and_does_not_mutate_evidence(admitted):
    ctx = json.loads(admitted)
    results = ctx["app_task_batch_results"]
    del results["custom"]
    results["_meta"].update(status="partial", completed_tasks=["admin"], failed_tasks=["custom"])
    results["_failed"] = {"custom": {"attempts": 1}}
    del results["_meta"]["accepted_output_digests"]["custom"]
    before = json.dumps(ctx)
    sections = set()
    [(key, projected)] = task_batch_outputs(ctx, admin_sections=sections)
    assert sections == {"billing"}
    assert key == "admin"
    assert projected["code_files"] == results["admin"]["code_files"]
    assert "app_backend_admin_config" not in projected
    assert json.dumps(ctx) == before


@pytest.mark.parametrize("wrapped", [False, True])
def test_detached_checkpoint_cannot_substitute_raw_files_for_typed_authority(admitted, wrapped):
    output = json.loads(admitted)["app_task_batch_results"]["admin"]
    del output["mode"], output["app_backend_admin_config"]
    output["code_files"][0]["content"] = "BROKEN = True"
    with pytest.raises(ValueError, match="Readmit"):
        _merge_code_files([{"ControllerOutput": output} if wrapped else output])


def test_fresh_controller_envelope_still_prefers_typed_source(admitted):
    task = json.loads(admitted)["app_task_batch_results"]["admin"]
    fresh = {field: task[field] for field in ("mode", "app_backend_admin_config", "code_files")}
    fresh["code_files"][0]["content"] = "BROKEN = True"
    files = _merge_code_files([{"ControllerOutput": fresh}])
    assert all("BROKEN" not in item["content"] for item in files)
    assert {item["filename"] for item in files} == set(ADMIN)
