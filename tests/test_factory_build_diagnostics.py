import pytest

from factory_app.workflows.AppGenerator.tools import app_validation
from factory_app.workflows.AppGenerator.tools.build_diagnostics import build_failure_diagnostics
from mozaiksai.core.sandbox.preview_sessions import (
    sandbox_resource_environment,
    sandbox_workspace_root,
)

PYTHON = "modules/notes/backend/service.py"
PAGE = "ui/pages/custom/focus.jsx"
FILES = {"app.json": "{}", PYTHON: "def bad(:", PAGE: "const x = (;"}
COMPILE_ERROR = (
    f"*** Error compiling './app/{PYTHON}'...\n"
    f'  File "./app/{PYTHON}", line 1\n'
    "    def bad(:\n"
    "            ^\n"
    "SyntaxError: invalid syntax\n"
)
VITE_ERROR = (
    "Build failed with 1 error:\n\n"
    "\x1b[31m[builtin:vite-transform] \x1b[0mUnexpected token\n"
    f"   ╭─[ ../../../workspace/app/{PAGE}:1:12 ]\n"
    " 1 │ const x = (;\n"
)


def _failure(detail, *, vite=False, provider="docker", previous=""):
    result = app_validation._base_result(strategy=provider, status="failed")
    result.update(sandbox_provider=provider, sandbox_terminated=True)
    root = sandbox_workspace_root(provider)
    shell = sandbox_resource_environment()["MOZAIKS_WEB_SHELL_PATH"]
    (compile_cmd, _), (vite_cmd, _) = app_validation._canonical_build_steps(root, shell)
    if vite:
        app_validation._append_command_output(result, command=compile_cmd, stdout=previous, stderr="")
    cmd = vite_cmd if vite else compile_cmd
    app_validation._append_command_output(
        result, command=cmd, stdout="transforming...\n" if vite else detail, stderr=detail if vite else "",
    )
    result["errors"] = [f"{cmd} failed: {detail}"]
    return result


def test_compileall_attributes_syntax_error_without_sending_code_or_logs():
    assert build_failure_diagnostics(_failure(COMPILE_ERROR), FILES) == [
        {"path": PYTHON, "error": f"{PYTHON}: Python syntax error at line 1"},
    ]


def test_compileall_binds_short_indentation_error_to_compile_header():
    detail = (
        f"*** Error compiling './app/{PYTHON}'...\n"
        "Sorry: IndentationError: unexpected indent (service.py, line 1)\n"
    )
    assert build_failure_diagnostics(_failure(detail), FILES)[0]["path"] == PYTHON
    assert not build_failure_diagnostics(_failure(detail.replace("(service.py", "(foreign.py")), FILES)


def test_vite_uses_failed_transform_only_and_redacts_source():
    result = _failure(VITE_ERROR, vite=True, previous=COMPILE_ERROR)
    assert build_failure_diagnostics(result, FILES) == [
        {"path": PAGE, "error": f"{PAGE}: Vite transform error at line 1"},
    ]


def test_absolute_transform_location_respects_configured_e2b_root(monkeypatch):
    monkeypatch.setenv("SANDBOX_WORKDIR", "/home/user/source")
    detail = VITE_ERROR.replace("../../../workspace", "/home/user/source").replace(
        "builtin:vite-transform", "PARSE_ERROR",
    )
    result = _failure(detail, vite=True, provider="e2b")
    assert build_failure_diagnostics(result, FILES)[0]["path"] == PAGE
    assert not build_failure_diagnostics(_failure(detail, vite=True), FILES)
    monkeypatch.setenv("SANDBOX_WORKDIR", "bad/../root")
    assert not build_failure_diagnostics(result, FILES)


@pytest.mark.parametrize("change", [
    {"infrastructure_failure": True}, {"validation_strategy": "skip"},
    {"sandbox_provider": "e2b"}, {"sandbox_terminated": False},
    {"success": True}, {"validation_status": "passed"},
    {"parsed_errors": [{"file": PAGE}]}, {"build_output_truncated": True},
    {"errors": ["Browser check failed"]}, {"build_output": ""},
])
def test_non_build_or_stale_evidence_cannot_select_repair(change):
    assert not build_failure_diagnostics({**_failure(COMPILE_ERROR), **change}, FILES)


@pytest.mark.parametrize("detail", [
    COMPILE_ERROR.replace("./app/", "./other/app/"),
    COMPILE_ERROR.replace("./app/", "./app/ui/../"),
    COMPILE_ERROR.replace("service.py", "missing.py"),
    COMPILE_ERROR.replace("service.py", "other.py", 1),
    COMPILE_ERROR + COMPILE_ERROR.replace("service.py", "other.py"),
    "Traceback (most recent call last):\n" + COMPILE_ERROR,
    "PermissionError: denied\n",
    VITE_ERROR,
])
def test_unknown_or_ambiguous_compile_location_is_blocked(detail):
    assert not build_failure_diagnostics(_failure(detail), FILES)


@pytest.mark.parametrize("detail", [
    VITE_ERROR.replace("../../../workspace/app/", "app/"),
    VITE_ERROR.replace("../../../workspace/app/", "/foreign/app/"),
    VITE_ERROR.replace("../../../workspace/app/", "/workspace/app-other/"),
    VITE_ERROR.replace("focus.jsx", "unknown.jsx"),
    VITE_ERROR.replace("builtin:vite-transform", "warning"),
    VITE_ERROR + VITE_ERROR.replace("focus.jsx", "other.jsx"),
    VITE_ERROR + "   ╭─[ /workspace/app/ui/another.jsx:1:12 ]\n",
    "Build failed.\n",
    COMPILE_ERROR,
])
def test_wrong_vite_frame_does_not_fall_back_to_earlier_output(detail):
    assert not build_failure_diagnostics(_failure(detail, vite=True, previous=VITE_ERROR), FILES)


def test_stale_output_or_ambiguous_staged_file_is_blocked():
    validation = _failure(VITE_ERROR, vite=True)
    assert not build_failure_diagnostics(validation, {**FILES, f"app/{PAGE}": ""})
    validation["build_output"] += "\n=== npm run test ===\n" + VITE_ERROR
    assert not build_failure_diagnostics(validation, FILES)
    validation["build_output"] = _failure(COMPILE_ERROR)["build_output"]
    assert not build_failure_diagnostics(validation, FILES)
