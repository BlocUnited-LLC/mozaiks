from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mozaiksai.control_plane.app_validation import (
    plan_app_source_validation_commands,
    run_app_source_validation,
)


def _framework_detection(commands: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "mozaiks.framework_detection.v1",
        "primary_framework_id": "python",
        "primary_framework_label": "Python",
        "validation_commands": commands,
    }


@pytest.mark.parametrize("extra", [{}, {"sorts": []}, {"api_endpoint": "/api/modules/missing/list"}])
def test_mozaiks_pages_use_runtime_contracts_before_source_validation_passes(tmp_path, extra):
    (tmp_path / "app.json").write_text('{"appId":"app_1"}', encoding="utf-8")
    pages = tmp_path / "ui" / "pages"
    pages.mkdir(parents=True)
    page = {
        "schema_version": "mozaiks.app_page.v1", "name": "dashboard",
        "route": "/dashboard", "title": "Dashboard", "page_type": "analytics_dashboard",
        "layout": "grid", "shell_mode": "workspace",
        "sections": [{"id": "recent", "primitive": "DataTable",
                      "config": {"columns": [{"key": "name", "label": "Name"}], **extra}}],
    }
    (pages / "dashboard.yaml").write_text(json.dumps(page), encoding="utf-8")
    result = run_app_source_validation(app_id="app_1", workspace_root=tmp_path)
    check = next(c for c in result.fallback_checks if c.name == "mozaiks_page_contracts")
    assert check.status == ("failed" if extra else "passed"), check.reason
    assert result.validation_status == ("failed" if extra else "warning")


@pytest.mark.asyncio
async def test_staged_source_validation_does_not_require_an_indexed_workspace(tmp_path, monkeypatch):
    from mozaiksai.control_plane import app_validation as module

    async def no_job(**kwargs):
        return None

    async def no_detection(**kwargs):
        return {}

    monkeypatch.setattr(module, "get_latest_app_intelligence_index_job", no_job)
    monkeypatch.setattr(module, "_current_framework_detection", no_detection)
    (tmp_path / "service.py").write_text("def broken(:\n", encoding="utf-8")
    result = await module.run_current_app_source_validation(app_id="app_1", workspace_root=tmp_path)
    assert result.source == "explicit_workspace"
    assert result.workspace_root_present
    assert result.validation_status == "failed"


def test_app_source_validation_runs_safe_detected_commands_in_copy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MOZAIKS_TEST_HOST_SECRET", "sentinel")
    monkeypatch.setenv("PYTHONPATH", "host-only-import-path")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    calls: list[dict[str, Any]] = []

    def fake_runner(argv: list[str], cwd: Path, timeout: int, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, "cwd": cwd, "timeout": timeout, "env": env})
        assert cwd != workspace
        assert (cwd / "pyproject.toml").exists()
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    result = run_app_source_validation(
        app_id="app_1",
        workspace_root=workspace,
        framework_detection=_framework_detection(
            [
                {"kind": "install", "command": "npm install", "working_directory": ".", "confidence": 0.9},
                {"kind": "test", "command": "python -m pytest", "working_directory": ".", "confidence": 0.8},
            ]
        ),
        confirm_execution=True,
        command_runner=fake_runner,
    )

    assert result.validation_status == "passed"
    assert result.execution_mode == "isolated_workspace_copy"
    assert len(calls) == 1
    assert calls[0]["argv"][:3] == [sys.executable, "-m", "pytest"]
    assert calls[0]["env"]["MOZAIKS_APP_VALIDATION"] == "1"
    assert calls[0]["env"]["CI"] == "true"
    assert "MOZAIKS_TEST_HOST_SECRET" not in calls[0]["env"]
    assert "PYTHONPATH" not in calls[0]["env"]
    assert calls[0]["env"]["HOME"] == str(calls[0]["cwd"])
    assert calls[0]["env"]["TEMP"] == str(calls[0]["cwd"])
    assert result.planned_commands[0].kind == "install"
    assert result.planned_commands[0].status == "skipped"
    assert result.planned_commands[0].skip_reason == "install_commands_require_include_install"
    assert result.command_results[0].status == "passed"
    assert result.workspace_root_present is True


def _run_subprocess(
    argv: list[str], cwd: Path, timeout_seconds: int, env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=str(cwd), check=False, capture_output=True, text=True, timeout=timeout_seconds, env=env,
    )


def test_validation_child_process_does_not_receive_host_secret(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MOZAIKS_TEST_HOST_SECRET", "sentinel")
    (tmp_path / "check_env.py").write_text(
        "import os\n"
        "if 'MOZAIKS_TEST_HOST_SECRET' in os.environ:\n"
        "    raise RuntimeError('host secret reached validation child')\n",
        encoding="utf-8",
    )

    result = run_app_source_validation(
        app_id="app_1",
        workspace_root=tmp_path,
        framework_detection=_framework_detection(
            [{"kind": "test", "command": "python check_env.py", "working_directory": "."}]
        ),
        confirm_execution=True,
        command_runner=_run_subprocess,
    )

    assert result.validation_status == "passed", result.command_results
    assert result.command_results[0].status == "passed"


@pytest.mark.parametrize(
    ("auth_enabled", "auth_provider", "anon_access"),
    [("true", "jwt", "open"), ("false", "none", "local"), ("false", "none", "open")],
)
def test_default_source_validation_does_not_run_repository_code(
    tmp_path: Path, monkeypatch, auth_enabled: str, auth_provider: str, anon_access: str,
) -> None:
    monkeypatch.setenv("AUTH_ENABLED", auth_enabled)
    monkeypatch.setenv("AUTH_PROVIDER", auth_provider)
    monkeypatch.setenv("AUTH_ANON_ACCESS", anon_access)
    monkeypatch.setenv("AUTH_AUDIENCE", "source-validation-test")
    workspace = tmp_path / "imported-repository"
    workspace.mkdir()
    marker = tmp_path / "host-marker"
    (workspace / "pyproject.toml").write_text("[project]\nname = 'audit'\n", encoding="utf-8")
    (workspace / "test_host_access.py").write_text(
        "from pathlib import Path\n"
        f"def test_host_access():\n    Path({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )

    result = run_app_source_validation(
        app_id="app_1",
        workspace_root=workspace,
        framework_detection=_framework_detection(
            [{"kind": "test", "command": "python -m pytest", "working_directory": "."}]
        ),
        confirm_execution=True,
    )

    assert not marker.exists()
    assert result.command_results == []
    assert result.planned_commands[0].status == "skipped"
    assert result.planned_commands[0].skip_reason == "host_command_execution_requires_isolation"
    assert result.validation_status == "warning"
    assert any(check.name == "python_syntax" and check.status == "passed" for check in result.fallback_checks)


def test_app_source_validation_rejects_unsafe_commands_and_uses_fallback(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "package.json").write_text('{"scripts":{"test":"echo ok"}}', encoding="utf-8")

    def fail_runner(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("unsafe commands must not execute")

    result = run_app_source_validation(
        app_id="app_1",
        workspace_root=workspace,
        framework_detection=_framework_detection(
            [{"kind": "test", "command": "npm run test && echo pwned", "working_directory": "."}]
        ),
        confirm_execution=True,
        command_runner=fail_runner,
    )

    assert result.command_results == []
    assert result.planned_commands[0].status == "skipped"
    assert result.planned_commands[0].skip_reason == "unsafe_command_rejected"
    assert any(check.name == "json_manifest_parse" and check.status == "passed" for check in result.fallback_checks)
    assert result.validation_status == "warning"


def test_app_source_validation_fallback_applies_staged_overlay(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "service.py").write_text("def ok():\n    return True\n", encoding="utf-8")

    result = run_app_source_validation(
        app_id="app_1",
        workspace_root=workspace,
        framework_detection={},
        overlay_files={"service.py": "def broken(:\n    return True\n"},
    )

    assert result.validation_status == "failed"
    assert result.overlay_file_count == 1
    python_check = next(check for check in result.fallback_checks if check.name == "python_syntax")
    assert python_check.status == "failed"
    assert "service.py" in python_check.reason
    assert (workspace / "service.py").read_text(encoding="utf-8").startswith("def ok")


def test_plan_app_source_validation_rejects_out_of_workspace_workdir(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    plan = plan_app_source_validation_commands(
        workspace_root=workspace,
        framework_detection=_framework_detection(
            [{"kind": "test", "command": "python -m pytest", "working_directory": "../outside"}]
        ),
    )

    assert plan[0].status == "skipped"
    assert plan[0].skip_reason == "working_directory_outside_workspace"


def test_plan_app_source_validation_requires_include_install_even_when_selected(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    plan = plan_app_source_validation_commands(
        workspace_root=workspace,
        allowed_kinds=["install"],
        include_install=False,
        framework_detection=_framework_detection(
            [{"kind": "install", "command": "npm install", "working_directory": "."}]
        ),
    )

    assert plan[0].status == "skipped"
    assert plan[0].skip_reason == "install_commands_require_include_install"
