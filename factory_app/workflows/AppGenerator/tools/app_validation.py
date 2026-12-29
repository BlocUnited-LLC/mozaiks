"""
App validation tool for generated applications.

This tool can:
- resolve generated files from an explicit `files` mapping or the current admitted artifacts
- validate the generated app with an explicit strategy: `e2b`, `docker`, or `skip`
- run build/test commands
- optionally start a preview server (e2b and docker strategies expose a URL)
"""


import ast
import asyncio
import builtins
import hashlib
import json
import logging
import os
import posixpath
import re
import shlex
import tempfile
import zipfile

logger = logging.getLogger(__name__)
from collections.abc import Iterable, Mapping
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from anyio import CancelScope

from factory_app.workflows._shared.theme_background import read_theme_background_assets
from factory_app.workflows._shared.workflow_integration import (
    hydrate_workflow_integration_context_from_latest_artifact,
    workflow_binding_module,
    workflow_integration_metadata_from_context,
    workflow_integration_source_error,
    workflow_integration_source_pin,
)
from factory_app.workflows.AppGenerator.tools import app_runtime_smoke
from factory_app.workflows.AppGenerator.tools.code_file_utils import (
    admitted_app_file_map,
    load_revision_baseline,
)
from factory_app.workflows.AppGenerator.tools.hydrate_app_revision_context import (
    missing_revision_module_actions,
    revision_asset_evidence,
    revision_baseline_required,
)
from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import (
    save_auth_scaffold,
)
from factory_app.workflows.AppGenerator.tools.repair_policy import (
    prepare_bundle_repair as _prepare_bundle_repair,
)
from factory_app.workflows.AppGenerator.tools.repair_policy import (
    prepare_task_recovery,
)
from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
    ManagedCapabilityTemplateError,
    resolve_declared_pack_output_paths,
)
from factory_app.workflows.AppGenerator.tools.task_integrity import (
    artifact_snapshot_digest,
    planned_artifact_diagnostics,
)
from factory_app.workflows.AppGenerator.tools.workflow_result_writes import workflow_result_files
from logs.logging_config import get_workflow_logger
from mozaiksai.core.artifacts.content_store import ContentNotFoundError
from mozaiksai.core.runtime.app.auth_contract import AppAuthContractError
from mozaiksai.core.runtime.app.module_loader import is_handler_method_name, module_diagnostic_path
from mozaiksai.core.runtime.persistence.collection_writes import (
    EXPECTED_UPDATED_AT,
    checked_version_target,
)
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
    resolve_app_validation_strategy,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    ModuleActionIndex,
    pack_owned_output_paths,
)
from mozaiksai.core.workflow.generator_support.module_authored_code import (
    RECORD_PRECONDITION_HINT,
    action_input_keys,
    reads_record_precondition,
    service_entrypoints,
)
from mozaiksai.core.workflow.generator_support.module_entitlement_gates import (
    resolve_subscription_contract,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    custom_change_failures,
    disabled_update_helpers,
)

# Set on a validation result that failed because the validation environment
# (sandbox provider) was unavailable, not because of the app.
INFRASTRUCTURE_FAILURE = "infrastructure_failure"


def _base_result(*, strategy: str, status: str) -> dict[str, Any]:
    return {
        "success": status == "passed",
        "validation_strategy": strategy,
        "validation_status": status,
        "strategy_reason": "",
        "build_output": "",
        "errors": [],
        "warnings": [],
        "preview_url": None,
        "test_results": None,
        "parsed_errors": [],
    }


def _safe_relpath(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    path = raw.replace("\\", "/").strip()
    if not path or path.startswith("/"):
        return None
    p = PurePosixPath(path)
    if p.is_absolute():
        return None
    if any(part in {".."} for part in p.parts) or ":" in path or "\x00" in path or str(p) == ".":
        return None
    return str(p)


def _is_safe_build_command(command: str) -> bool:
    """Reject shell syntax outside the bounded sandbox build commands.

    Blocks shell metacharacters that enable command chaining or substitution:
    ``;``, ``&&``, ``||``, ``|``, backtick, ``$(…)``, and output redirection
    (``>`` / ``<``).  Also rejects commands that contain null bytes.

    A package script can still execute arbitrary code; all candidate commands
    run only inside the selected disposable sandbox.
    """
    if not command or "\x00" in command:
        return False
    # Reject shell metacharacters used for chaining, substitution, or redirection
    _SHELL_METACHAR_RE = re.compile(r"[;|&`$><]")
    return not _SHELL_METACHAR_RE.search(command)


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "passed", "ready"}
    return bool(value)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _append_command_output(result: dict[str, Any], *, command: str, stdout: str, stderr: str) -> None:
    result["build_output"] += f"\n=== {command} ===\n"
    result["build_output"] += stdout or ""
    if stderr:
        result["build_output"] += "\n" + stderr


def _read_package_scripts_from_text(package_text: str) -> dict[str, Any]:
    try:
        pkg = json.loads(package_text) if isinstance(package_text, str) else {}
    except Exception:
        pkg = {}
    scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
    return scripts if isinstance(scripts, dict) else {}


def _strip_ansi(value: str) -> str:
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)


def parse_build_errors(
    build_output: str, *, app_root: str | None = None, cwd: str | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(build_output, str) or not build_output:
        return []

    build_output = _strip_ansi(build_output)
    errors: list[dict[str, Any]] = []

    ts_pattern = r"([^\s]+):(\d+):(\d+)\s*[-–]\s*error\s+\w+:\s*(.+)"
    for match in re.finditer(ts_pattern, build_output):
        errors.append(
            {
                "file": match.group(1),
                "line": int(match.group(2)),
                "column": int(match.group(3)),
                "message": match.group(4).strip(),
            }
        )

    webpack_pattern = r"ERROR in ([^\s]+)\s*\n.*?(\d+):(\d+)\s*(.+)"
    for match in re.finditer(webpack_pattern, build_output, re.MULTILINE | re.DOTALL):
        errors.append(
            {
                "file": match.group(1),
                "line": int(match.group(2)),
                "column": int(match.group(3)),
                "message": match.group(4).strip(),
            }
        )

    vite_patterns = (
        r"\[UNRESOLVED_IMPORT\]\s+(Could not resolve .+?) in ([^\r\n]+)",
        r'(?:\[vite\]: )?(Rollup failed to resolve import .+?) from "([^"\r\n]+)"',
        r'((?:Could not resolve|Could not load) .+?) from "([^"\r\n]+)"',
    )
    for pattern in vite_patterns:
        for match in re.finditer(pattern, build_output):
            item = {"file": match.group(2).strip(), "message": match.group(1).strip()}
            if item not in errors:
                errors.append(item)

    # Vite/Rolldown names the exporting file in the headline, but the source
    # location identifies the importer that must correct its binding.
    missing_export = r"\[MISSING_EXPORT\]\s+([^\r\n]+)\r?\n[^\r\n]*\[\s*(.+):(\d+):(\d+)\s*\]"
    for match in re.finditer(missing_export, build_output):
        errors.append({
            "file": match.group(2).strip(), "line": int(match.group(3)),
            "column": int(match.group(4)), "message": match.group(1).strip(),
        })

    if app_root is not None and cwd is not None:
        root = posixpath.normpath(app_root.replace("\\", "/")).rstrip("/") + "/"
        for error in errors:
            filename = str(error["file"]).replace("\\", "/")
            absolute = filename.startswith("/") or re.match(r"^[A-Za-z]:/", filename)
            resolved = posixpath.normpath(filename if absolute else posixpath.join(cwd.replace("\\", "/"), filename))
            # Only the actual staged app root can produce a canonical repair path.
            # Similar suffixes outside that root remain unowned diagnostics.
            error["file"] = resolved[len(root):] if resolved.startswith(root) else resolved
    return errors


async def _resolve_files(
    *,
    files: dict[str, str] | None,
    context_variables: Any | None,
    wf_logger,
) -> tuple[dict[str, str], str | None, str | None]:
    if files is not None:
        return (
            _safe_files_map(files),
            _context_get(context_variables, "chat_id"),
            _context_get(context_variables, "app_id"),
        )
    return (
        admitted_app_file_map(context_variables, revision_baseline=await load_revision_baseline(context_variables)),
        _context_get(context_variables, "chat_id"),
        _context_get(context_variables, "app_id"),
    )


def _write_files_to_dir(root: Path, files_map: dict[str, str]) -> None:
    for rel_path, content in files_map.items():
        safe = _safe_relpath(rel_path)
        if not safe:
            continue
        out_path = root / safe
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(str(content), encoding="utf-8", newline="")


def _normalize_module_yaml(path: str, content: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    failed: list[dict[str, Any]] = []
    try:
        parsed = yaml.safe_load(content) or {}
    except Exception as exc:
        return None, [
            {
                "test": "module_yaml_parse",
                "path": path,
                "error": f"{path} could not be parsed as YAML: {exc}",
                "fix_suggestion": "Emit valid YAML for the canonical modules/{module_id}/module.yaml contract.",
            }
        ]

    if not isinstance(parsed, dict):
        return None, [
            {
                "test": "module_yaml_shape",
                "path": path,
                "error": f"{path} must contain a YAML object.",
                "fix_suggestion": "Emit module.yaml as a mapping with schema_version, module, actions, and capabilities.",
            }
        ]

    module_block = parsed.get("module") if isinstance(parsed.get("module"), dict) else parsed
    parts = PurePosixPath(path).parts
    folder_module_id = parts[1] if len(parts) > 1 and parts[0] == "modules" else ""
    module_id = str(module_block.get("id") or folder_module_id).strip()
    handler = str(module_block.get("handler") or parsed.get("handler") or "").strip()
    actions = parsed.get("actions") or []
    if not isinstance(actions, list):
        actions = []

    return {
        "path": path,
        "module_id": module_id,
        "handler": handler,
        "actions": actions,
    }, failed


def _iter_module_yamls(files: dict[str, str]) -> Iterable[tuple[str, str]]:
    for path, content in sorted(files.items()):
        parts = PurePosixPath(path).parts
        if len(parts) == 3 and parts[0] == "modules" and parts[2] == "module.yaml":
            yield path, content


def _iter_backend_python(files: dict[str, str]) -> Iterable[tuple[str, str]]:
    for path, content in sorted(files.items()):
        parts = PurePosixPath(path).parts
        if len(parts) >= 4 and parts[0] == "modules" and parts[2] == "backend" and path.endswith(".py"):
            yield path, content


def _parse_python(path: str, content: str) -> tuple[ast.Module | None, dict[str, Any] | None]:
    try:
        return ast.parse(content, filename=path), None
    except SyntaxError as exc:
        return None, {
            "test": "backend_python_syntax",
            "path": path,
            "error": f"{path}:{exc.lineno or 0}: Python syntax error: {exc.msg}",
            "fix_suggestion": "Emit syntactically valid Python for generated module backend files.",
        }


def _defined_module_names(tree: ast.Module) -> set[str]:
    names: set[str] = set(dir(builtins))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _module_level_name_warnings(path: str, tree: ast.Module) -> list[dict[str, Any]]:
    defined = _defined_module_names(tree)
    failed: list[dict[str, Any]] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id not in defined:
                failed.append(
                    {
                        "test": "backend_python_unresolved_class_base",
                        "path": path,
                        "error": (
                            f"{path}:{node.lineno}: class {node.name!r} inherits from "
                            f"{base.id!r}, but that name is not imported or defined."
                        ),
                        "fix_suggestion": (
                            f"Import or define {base.id!r} before using it as a class base, "
                            "or remove the unsupported inheritance."
                        ),
                    }
                )
    return failed


def _backend_pass_statement_failures(path: str, tree: ast.Module) -> list[dict[str, Any]]:
    failed: list[dict[str, Any]] = []
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    for node in ast.walk(tree):
        if not isinstance(node, ast.Pass):
            continue
        parent = parents.get(node)
        while parent is not None and not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            parent = parents.get(parent)
        if parent is None:
            continue
        failed.append(
            {
                "test": "backend_python_pass_statement",
                "path": path,
                "error": (
                    f"{path}:{node.lineno}: function {parent.name!r} contains `pass`; "
                    "generated module runtime code must execute real logic or return an honest value."
                ),
                "fix_suggestion": (
                    "Replace `pass` with repo-backed behavior, an explicit permission check, "
                    "or a concrete empty result. In an `except` block, let the error raise or "
                    "handle the specific expected error explicitly instead of swallowing it."
                ),
            }
        )
    return failed


def _class_method_nodes(
    tree: ast.Module,
    class_name: str,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef] | None:
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != class_name:
            continue
        return {
            child.name: child
            for child in node.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
    return None


def _resolve_handler_methods(
    handler_tree: ast.Module,
    class_name: str,
    module_id: str,
    parsed_backend: dict[str, ast.Module],
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef] | None:
    """Return method nodes for class_name, merging inherited methods from base
    classes declared in the same module's backend directory.

    Supports the base_handler.py + handler.py split pattern where the workspace
    subclass is a thin override layer and all canonical methods live in the OSS
    base handler.  Returns None only when the class itself is not found.
    """
    own = _class_method_nodes(handler_tree, class_name)
    if own is None:
        return None

    # Collect simple base-class names from the class AST definition.
    base_names: list[str] = []
    for node in handler_tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for base in node.bases:
                if isinstance(base, ast.Name):
                    base_names.append(base.id)
            break

    if not base_names:
        return own

    # Look for base class methods in any backend file within the same module.
    backend_prefix = f"modules/{module_id}/backend/"
    inherited: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for base_name in base_names:
        for path, tree in parsed_backend.items():
            if not path.startswith(backend_prefix):
                continue
            base_methods = _class_method_nodes(tree, base_name)
            if base_methods is not None:
                for method_name, method_node in base_methods.items():
                    inherited.setdefault(method_name, method_node)

    # Own methods take precedence over inherited ones.
    inherited.update(own)
    return inherited


def _input_schema_required_fields(action: dict[str, Any]) -> set[str]:
    input_schema = action.get("input_schema")
    if not isinstance(input_schema, dict):
        return set()
    required = input_schema.get("required") or []
    if not isinstance(required, list):
        return set()
    return {str(item).strip() for item in required if str(item).strip()}


def _input_schema_declared_fields(action: dict[str, Any]) -> set[str]:
    input_schema = action.get("input_schema")
    if not isinstance(input_schema, dict):
        return set()
    declared = set(_input_schema_required_fields(action))
    properties = input_schema.get("properties")
    if isinstance(properties, dict):
        declared.update(str(key).strip() for key in properties if str(key).strip())
    elif isinstance(properties, list):
        for item in properties:
            if isinstance(item, dict) and item.get("name"):
                declared.add(str(item["name"]).strip())
    return {field for field in declared if field}


def _validate_handler_signature(
    *,
    method_node: ast.FunctionDef | ast.AsyncFunctionDef,
    action: dict[str, Any],
    handler_path: str,
    class_name: str,
    action_id: str,
    guarded: bool,
) -> list[dict[str, Any]]:
    failed: list[dict[str, Any]] = []
    positional = list(method_node.args.posonlyargs) + list(method_node.args.args)
    if positional and positional[0].arg in {"self", "cls"}:
        action_args = positional[1:]
    else:
        action_args = positional

    if not action_args:
        failed.append(
            {
                "test": "module_handler_context_parameter",
                "path": handler_path,
                "error": (
                    f"{handler_path} class {class_name!r} method {method_node.name!r} "
                    "must accept runtime context as the first parameter after self."
                ),
                "fix_suggestion": (
                    f"Use `async def {method_node.name}(self, ctx, **params)` or "
                    f"`async def {method_node.name}(self, ctx, ...)`."
                ),
            }
        )
        return failed

    context_arg = action_args[0].arg
    if context_arg not in {"ctx", "context"}:
        failed.append(
            {
                "test": "module_handler_context_parameter",
                "path": handler_path,
                "error": (
                    f"{handler_path} class {class_name!r} method {method_node.name!r} "
                    f"uses {context_arg!r} as the first runtime argument, but the "
                    "module executor passes ModuleContext there."
                ),
                "fix_suggestion": (
                    f"Make the first parameter after self `ctx` or `context` for action {action_id!r}."
                ),
            }
        )

    accepted = {arg.arg for arg in action_args[1:]}
    accepted.update(arg.arg for arg in method_node.args.kwonlyargs)
    required = _input_schema_required_fields(action)
    if guarded and reads_record_precondition(method_node, action_input_keys(method_node, _input_schema_declared_fields(action))):
        failed.append({
            "test": "module_handler_record_version", "path": handler_path,
            "error": f"{action_id}: runtime consumes {EXPECTED_UPDATED_AT} before dispatch.",
            "fix_suggestion": "Remove the version parameter from the handler. Keep the record ID and business fields.",
        })
    if method_node.args.kwarg is not None:
        return failed
    missing_required = sorted(required - accepted - ({EXPECTED_UPDATED_AT} if guarded else set()))
    if missing_required:
        failed.append(
            {
                "test": "module_handler_required_input_parameters",
                "path": handler_path,
                "error": (
                    f"{handler_path} class {class_name!r} method {method_node.name!r} "
                    f"does not accept required input field(s) {missing_required} "
                    f"for action {action_id!r} and has no **params catch-all."
                ),
                "fix_suggestion": (
                    f"Add `**params` to {method_node.name} or add named parameters "
                    "matching module.yaml input_schema.required."
                ),
            }
        )

    return failed


def validate_module_implementation_contract(files: dict[str, str]) -> dict[str, Any]:
    """Validate assembled module contracts against generated backend code.

    This is the final deterministic app validation boundary. Agent-local quality
    gates can miss task-batch drift; this check validates the assembled
    ``generated_files`` bundle that DownloadAgent would otherwise package.
    """

    failed_tests: list[dict[str, Any]] = []
    warnings: list[str] = []
    module_reports: list[dict[str, Any]] = []
    guarded_actions: set[tuple[str, str]] = set()
    page_actions: ModuleActionIndex = {}
    parsed_backend: dict[str, ast.Module] = {}

    # A partial manifest check can use the declared request alone. On a complete
    # bundle, a namesake business input on an unrelated module stays available.
    collections: dict[str, list[dict[str, Any]]] = {}
    if "data/contract.json" in files:
        try:
            contract = json.loads(files["data/contract.json"])
            if not isinstance(contract, dict):
                raise ValueError("Expected an object")
            for owner, kind, row in iter_data_contract_collections(contract):
                if kind == "module":
                    collections.setdefault(owner, []).append(row)
        except ValueError as exc:
            failed_tests.append({"test": "module_data_contract", "path": "data/contract.json", "error": str(exc)})

    for path, content in _iter_backend_python(files):
        tree, failure = _parse_python(path, content)
        if failure:
            failed_tests.append(failure)
            continue
        if tree is None:
            continue
        parsed_backend[path] = tree
        failed_tests.extend(_module_level_name_warnings(path, tree))
        failed_tests.extend(_backend_pass_statement_failures(path, tree))

    for module_yaml_path, module_yaml_content in _iter_module_yamls(files):
        module_info, failures = _normalize_module_yaml(module_yaml_path, module_yaml_content)
        failed_tests.extend(failures)
        if not module_info:
            continue

        module_id = str(module_info["module_id"])
        handler = str(module_info["handler"])
        actions = list(module_info["actions"])
        module_report = {
            "module_id": module_id,
            "module_yaml": module_yaml_path,
            "handler": handler,
            "action_count": len(actions),
            "missing_handler_methods": [],
        }

        if not module_id or module_id != PurePosixPath(module_yaml_path).parts[1]:
            failed_tests.append(
                {
                    "test": "module_id_required",
                    "path": module_yaml_path,
                    "error": f"{module_yaml_path} must declare module.id matching its folder.",
                    "fix_suggestion": "Set module.id to the modules/{module_id} folder name.",
                }
            )
            module_reports.append(module_report)
            continue

        if not handler or ":" not in handler:
            failed_tests.append(
                {
                    "test": "module_handler_required",
                    "path": module_yaml_path,
                    "error": f"{module_yaml_path} must declare module.handler as backend.path:ClassName.",
                    "fix_suggestion": "Use the canonical handler entrypoint, for example backend.handler:TicketsModule.",
                }
            )
            module_reports.append(module_report)
            continue

        handler_module, class_name = [part.strip() for part in handler.split(":", 1)]
        handler_path = module_diagnostic_path(module_id, handler_module.replace(".", "/") + ".py")
        if not handler_module.startswith("backend.") or not class_name or not handler_path:
            failed_tests.append(
                {
                    "test": "module_handler_entrypoint",
                    "path": module_yaml_path,
                    "error": f"{module_yaml_path} handler {handler!r} must be module-local backend.*:ClassName.",
                    "fix_suggestion": "Point module.handler at a class in modules/{module_id}/backend/handler.py.",
                }
            )
            module_reports.append(module_report)
            continue

        handler_tree = parsed_backend.get(handler_path)
        if handler_tree is None:
            if handler_path in files:
                # The syntax diagnostic already identifies the implementation that failed to parse.
                module_reports.append(module_report)
                continue
            failed_tests.append(
                {
                    "test": "module_handler_file_exists",
                    "path": handler_path,
                    "error": f"{module_yaml_path} declares handler {handler!r}, but {handler_path} was not generated.",
                    "fix_suggestion": f"Generate {handler_path} with class {class_name} and every declared action handler method.",
                }
            )
            module_reports.append(module_report)
            continue

        methods = _resolve_handler_methods(handler_tree, class_name, module_id, parsed_backend)
        if methods is None:
            failed_tests.append(
                {
                    "test": "module_handler_class_exists",
                    "path": handler_path,
                    "error": f"{handler_path} does not define handler class {class_name!r}.",
                    "fix_suggestion": f"Define class {class_name} in {handler_path}.",
                }
            )
            module_reports.append(module_report)
            continue

        try:
            disabled = disabled_update_helpers(collections.get(module_id, []))
        except (KeyError, ValueError) as exc:
            failed_tests.append({"test": "module_data_contract", "path": "data/contract.json", "error": str(exc)})
        else:
            for filename in ("handler.py", "base_handler.py", "service.py", "repo.py"):
                backend_path = f"modules/{module_id}/backend/{filename}"
                if backend_path in parsed_backend:
                    failed_tests.extend(custom_change_failures(backend_path, parsed_backend[backend_path], disabled))

        service_path = f"modules/{module_id}/backend/service.py"
        service_tree = parsed_backend.get(service_path)
        services = service_entrypoints(service_tree) if service_tree is not None else {}
        for index, action in enumerate(actions):
            if not isinstance(action, dict):
                failed_tests.append(
                    {
                        "test": "module_action_shape",
                        "path": module_yaml_path,
                        "error": f"{module_yaml_path} actions[{index}] must be a mapping.",
                        "fix_suggestion": "Emit every module action as a mapping with id and handler_method.",
                    }
                )
                continue
            action_id = str(action.get("id") or "").strip() or f"actions[{index}]"
            page_actions.setdefault(module_id, {})[action_id] = action
            required_fields = _input_schema_required_fields(action)
            try:
                guarded = EXPECTED_UPDATED_AT in required_fields and (
                    "data/contract.json" not in files
                    or checked_version_target(collections.get(module_id, []), required_fields) is not None
                )
            except ValueError as exc:
                guarded = False
                failed_tests.append({
                    "test": "module_record_version_target", "path": module_yaml_path,
                    "error": f"{action_id}: {exc}",
                    "fix_suggestion": "Bind the request to the collection's declared immutable record ID and version.",
                })
            if guarded:
                guarded_actions.add((module_id, action_id))
            handler_method = str(action.get("handler_method") or "").strip()
            if not handler_method:
                failed_tests.append(
                    {
                        "test": "module_action_handler_method_required",
                        "path": module_yaml_path,
                        "error": f"{module_yaml_path} action {action_id!r} is missing handler_method.",
                        "fix_suggestion": "Set handler_method to the method implemented on the module handler class.",
                    }
                )
                continue
            if not is_handler_method_name(handler_method):
                failed_tests.append({
                    "test": "module_action_handler_method_invalid",
                    "path": module_yaml_path,
                    "error": (
                        f"{module_yaml_path} action {action_id!r} declares invalid "
                        f"handler_method {handler_method!r}."
                    ),
                    "fix_suggestion": "Set handler_method to a valid Python method name on the handler class.",
                })
                continue
            method_node = methods.get(handler_method)
            if method_node is None:
                module_report["missing_handler_methods"].append(handler_method)
                failed_tests.append(
                    {
                        "test": "module_action_handler_method_missing",
                        "path": handler_path,
                        "error": (
                            f"{module_yaml_path} action {action_id!r} declares "
                            f"handler_method {handler_method!r}, but class {class_name!r} "
                            f"does not implement it."
                        ),
                        "fix_suggestion": (
                            f"Add async def {handler_method}(self, ctx, **params) to "
                            f"{handler_path} and delegate to the service layer."
                        ),
                    }
                )
                continue

            failed_tests.extend(
                _validate_handler_signature(
                    method_node=method_node,
                    action=action,
                    handler_path=handler_path,
                    class_name=class_name,
                    action_id=action_id,
                    guarded=guarded,
                )
            )

            service_method = services.get(handler_method)
            if service_method is None:
                continue
            declared_fields = _input_schema_declared_fields(action)
            keys = action_input_keys(service_method, declared_fields, handler=method_node)
            if guarded and reads_record_precondition(service_method, keys):
                failed_tests.append({
                    "test": "module_service_record_version", "path": service_path,
                    "error": f"{service_path}:{service_method.lineno}: {handler_method} consumes the "
                             f"runtime-owned {EXPECTED_UPDATED_AT} for action {action_id!r}.",
                    "fix_suggestion": RECORD_PRECONDITION_HINT,
                })
            if required_fields and "payload" not in declared_fields and "payload" in keys:
                failed_tests.append({
                    "test": "module_service_synthetic_payload_wrapper",
                    "path": service_path,
                    "error": f"Service method {handler_method!r} reads a payload wrapper but action "
                             f"{action_id!r} declares {sorted(required_fields)} and no payload field.",
                    "fix_suggestion": "Consume the declared input fields directly from **params.",
                })
                keys.discard("payload")
            undeclared_keys = sorted(keys - declared_fields)
            if declared_fields and undeclared_keys:
                failed_tests.append({
                    "test": "module_service_undeclared_params_key",
                    "path": service_path,
                    "error": f"Service method {handler_method!r} reads undeclared params key(s) "
                             f"{undeclared_keys} for action {action_id!r}. Declared input field(s): "
                             f"{sorted(declared_fields)}.",
                    "fix_suggestion": "Read only fields declared by module.yaml input_schema, "
                                      "or update the action schema to declare the keys the service expects.",
                })

        module_reports.append(module_report)

    if page_actions or any(path.startswith("ui/pages/custom/") for path in files):
        from factory_app.workflows.AppGenerator.tools.page_record_versions import check_record_calls

        failed_tests.extend(check_record_calls(files, page_actions, guarded=guarded_actions))
    if not module_reports:
        warnings.append("No generated modules/*/module.yaml files found; module implementation validation was advisory.")

    passed = not failed_tests
    check = {
        "id": "module_implementation_contract",
        "passed": passed,
        "message": (
            "All generated module actions resolve to implemented handler methods."
            if passed
            else f"{len(failed_tests)} generated module implementation issue(s) found."
        ),
        "details": {
            "module_count": len(module_reports),
            "backend_python_file_count": len(parsed_backend),
            "failed_test_count": len(failed_tests),
            "modules": module_reports,
        },
    }

    return {
        "contract_version": "1.0",
        "passed": passed,
        "checks": [check],
        "modules": module_reports,
        "failed_tests": failed_tests,
        "warnings": warnings,
    }


def _canonical_workspace_files(files: Mapping[str, str | bytes]) -> dict[str, str | bytes]:
    from mozaiksai.core.runtime.app.paths import app_bundle_workspace_path

    staged: dict[str, str | bytes] = {}
    for path, content in files.items():
        if not _safe_relpath(path):
            raise ValueError("Invalid app validation file path")
        destination = app_bundle_workspace_path(path)
        if destination in staged:
            raise ValueError("Conflicting app validation file destinations")
        staged[destination] = content
    return staged


def _canonical_build_steps(root: str, shell: str) -> list[tuple[str, str]]:
    return [
        (shlex.join(["python", "-m", "compileall", "-q", "."]), root),
        (shlex.join(["node", f"{shell}/node_modules/vite/bin/vite.js", "build", "--outDir", f"{root}/build"]), shell),
    ]


def _canonical_build_environment(root: str) -> dict[str, str]:
    return {
        "PLATFORM_PATH": f"{root}/app",
        "MOZAIKS_APP_WORKSPACE_PATH": root,
        "MOZAIKS_WORKFLOWS_PATH": f"{root}/workflows",
        "MOZAIKS_HOST": "platform",
        "VITE_MOZAIKS_HOST": "platform",
        "PYTHON_DOTENV_DISABLED": "1",
        "CI": "1",
    }


_MAX_APP_BUILD_TIMEOUT_SECONDS = 120


def _bounded_validation_timeout(timeout_seconds: int) -> int:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
        raise ValueError("App build timeout must be a positive integer")
    return min(timeout_seconds, _MAX_APP_BUILD_TIMEOUT_SECONDS)


async def _run_sandbox_validation(
    *,
    strategy: str,
    resolved_files: Mapping[str, str | bytes],
    commands: list[str],
    start_dev_server: bool,
    timeout_seconds: int,
    session_metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run build validation through a SandboxPort adapter (e2b or docker).

    The session is tagged with app/chat identity metadata so orphaned
    provider sandboxes can be reconciled to their app, and the session
    identity is recorded on the result so the run that produced a validation
    outcome is durable evidence rather than an ephemeral local variable.
    """
    from mozaiksai.core.adapters import DockerSandboxAdapter, get_sandbox_adapter
    from mozaiksai.core.sandbox.preview_sessions import (
        sandbox_resource_environment,
        sandbox_workspace_root,
    )

    try:
        timeout_seconds = _bounded_validation_timeout(timeout_seconds)
    except ValueError as exc:
        return {**_base_result(strategy=strategy, status="failed"), "errors": [str(exc)]}

    image_id: str | None = None
    try:
        if strategy == "docker":
            image_id = await asyncio.to_thread(app_runtime_smoke._preflight_generated_image)
            adapter = DockerSandboxAdapter(image=image_id)
        else:
            adapter = get_sandbox_adapter(strategy)
    except Exception as exc:
        logger.error("sandbox_adapter_unavailable strategy=%s exception=%s", strategy, type(exc).__name__)
        return {
            **_base_result(strategy=strategy, status="failed"),
            "errors": ["Validation infrastructure unavailable."],
            INFRASTRUCTURE_FAILURE: True,
        }

    result = _base_result(strategy=strategy, status="passed")
    if image_id is not None:
        result["sandbox_image_id"] = image_id
    session_id: str | None = None
    try:
        canonical = "app.json" in resolved_files
        root = sandbox_workspace_root(strategy) if canonical else None
        staged = _canonical_workspace_files(resolved_files) if canonical else resolved_files
        resource_env = sandbox_resource_environment() if canonical else {}
        build_env = _canonical_build_environment(root) if root is not None else {}
        steps = (
            _canonical_build_steps(root, resource_env["MOZAIKS_WEB_SHELL_PATH"])
            if root is not None else [(cmd, None) for cmd in commands]
        )
        if strategy == "e2b" and os.getenv("E2B_TIMEOUT"):
            configured_timeout = int(os.environ["E2B_TIMEOUT"])
            if configured_timeout <= 0:
                raise ValueError("E2B_TIMEOUT must be positive")
            timeout_seconds = min(timeout_seconds, configured_timeout)
        session = await adapter.create_session(
            timeout_seconds=timeout_seconds,
            metadata={**(session_metadata or {}), "purpose": "app_validation"},
            **({"envs": {**resource_env, **build_env}} if canonical else {}),
        )
        session_id = session.session_id
        result["sandbox_session_id"] = session_id
        result["sandbox_provider"] = session.provider

        await adapter.write_files(session_id=session_id, files=staged, **({"cwd": root} if root is not None else {}))

        for cmd, cwd in steps:
            if not _is_safe_build_command(cmd):
                if canonical:
                    raise ValueError("Invalid canonical build command configuration")
                result["warnings"].append(
                    f"Skipped unsafe validation command (contains shell metacharacters): {cmd!r}"
                )
                continue
            run_result = await adapter.run_command(
                session_id=session_id,
                command=cmd,
                timeout_seconds=float(timeout_seconds),
                **({"cwd": cwd, "envs": build_env} if cwd is not None else {}),
            )
            _append_command_output(
                result,
                command=cmd,
                stdout=run_result.stdout,
                stderr=run_result.stderr,
            )
            if not run_result.success:
                result["success"] = False
                result["validation_status"] = "failed"
                result["errors"].append(
                    f"{cmd} failed: {run_result.stderr or run_result.stdout}"
                )
                break
            if run_result.stderr and "warning" in run_result.stderr.lower():
                result["warnings"].append(run_result.stderr)

        result["parsed_errors"] = parse_build_errors(
            result.get("build_output", ""),
            app_root=f"{root}/app" if canonical and root is not None else None,
            cwd=cwd if canonical else None,
        )

        if not canonical and result["validation_status"] == "passed":
            try:
                pkg_content = await adapter.read_file(session_id=session_id, path="package.json")
                scripts = _read_package_scripts_from_text(str(pkg_content))
                if "test" in scripts:
                    test_run = await adapter.run_command(
                        session_id=session_id,
                        command="npm test -- --watchAll=false",
                        timeout_seconds=float(timeout_seconds),
                    )
                    result["test_results"] = test_run.stdout
                    if not test_run.success:
                        result["warnings"].append(f"Tests failed: {test_run.stderr or ''}")
            except Exception:
                pass

        if not canonical and result["validation_status"] == "passed" and start_dev_server:
            try:
                preview_port = int(os.getenv("SANDBOX_PREVIEW_PORT", "3000"))
                try:
                    pkg_content = await adapter.read_file(session_id=session_id, path="package.json")
                    scripts = _read_package_scripts_from_text(str(pkg_content))
                except Exception:
                    scripts = {}

                if "dev" in scripts:
                    server_cmd = f"npm run dev -- --host 0.0.0.0 --port {preview_port}"
                elif "start" in scripts:
                    server_cmd = f"HOST=0.0.0.0 PORT={preview_port} npm start"
                else:
                    server_cmd = f"npm run dev -- --host 0.0.0.0 --port {preview_port}"

                await adapter.run_command(
                    session_id=session_id,
                    command=server_cmd,
                    background=True,
                    timeout_seconds=float(timeout_seconds),
                )
                await asyncio.sleep(3)

                preview_url = await adapter.get_preview_url(
                    session_id=session_id, port=preview_port
                )
                if preview_url:
                    result["preview_url"] = preview_url
            except Exception as server_err:
                result["warnings"].append(f"Dev server not started: {server_err}")

        return result
    except Exception as exc:
        logger.warning("sandbox_validation_failed strategy=%s exception=%s", strategy, type(exc).__name__)
        result.update(
            success=False, validation_status="failed", errors=["Sandbox validation failed."], preview_url=None,
            **{INFRASTRUCTURE_FAILURE: True},
        )
        return result
    finally:
        if session_id is not None:
            # Request cancellation must not interrupt provider teardown.
            with CancelScope(shield=True):
                try:
                    result["sandbox_terminated"] = bool(await adapter.terminate_session(session_id=session_id))
                except Exception as exc:
                    logger.error("sandbox_cleanup_failed session=%s exception=%s", session_id, type(exc).__name__)
                    result["sandbox_terminated"] = False
            result["preview_url"] = None
            if not result["sandbox_terminated"]:
                result.update(success=False, validation_status="failed", **{INFRASTRUCTURE_FAILURE: True})
                result["errors"].append("Sandbox cleanup could not be confirmed; retry cleanup using the recorded session ID.")


def _trim_validation_result(result: dict[str, Any]) -> dict[str, Any]:
    app_validation_result = dict(result)
    build_out = app_validation_result.get("build_output")
    try:
        max_chars = int(os.getenv("APP_VALIDATION_BUILD_OUTPUT_MAX_CHARS", "20000"))
    except Exception:
        max_chars = 20000
    if isinstance(build_out, str):
        if max_chars <= 0:
            app_validation_result.pop("build_output", None)
        elif len(build_out) > max_chars:
            app_validation_result["build_output"] = build_out[-max_chars:]
            app_validation_result["build_output_truncated"] = True
    else:
        app_validation_result.pop("build_output", None)
    return app_validation_result


def _persist_validation_context(*, context_variables: Any | None, result: dict[str, Any]) -> None:
    if context_variables is None or not hasattr(context_variables, "set"):
        return
    try:
        context_variables.set("app_validation_status", result.get("validation_status"))
        context_variables.set("app_validation_strategy_used", result.get("validation_strategy"))
        context_variables.set("app_validation_preview_url", result.get("preview_url"))
        context_variables.set("app_validation_result", _trim_validation_result(result))
    except Exception:
        pass


def _context_set(context_variables: Any | None, key: str, value: Any) -> None:
    if context_variables is None:
        return
    if isinstance(context_variables, dict):
        context_variables[key] = value
        return
    if not hasattr(context_variables, "set"):
        return
    context_variables.set(key, value)


def _context_get(context_variables: Any | None, key: str, default: Any = None) -> Any:
    if context_variables is None:
        return default
    if isinstance(context_variables, dict):
        return detach(context_variables.get(key, default))
    if not hasattr(context_variables, "get"):
        return default
    try:
        return detach(context_variables.get(key, default))
    except Exception:
        return default


def _capability_packs_from_context(context_variables: Any | None) -> list[dict[str, Any]]:
    if context_variables is None or not hasattr(context_variables, "get"):
        return []
    try:
        app_build_plan = detach(context_variables.get("app_build_plan"))
    except Exception:
        app_build_plan = None
    if not isinstance(app_build_plan, dict):
        return []
    packs = app_build_plan.get("capability_packs")
    if not isinstance(packs, list):
        return []
    return [pack for pack in packs if isinstance(pack, dict)]


def _requires_deployment_artifacts(
    generated_files: dict[str, str],
    context_variables: Any | None,
) -> bool:
    deployment_profile = (
        _context_get(context_variables, "deployment_profile", None)
        or _context_get(context_variables, "deploymentProfile", None)
    )
    if str(deployment_profile or "").strip():
        return True
    app_build_plan = _context_get(context_variables, "app_build_plan", None)
    if isinstance(app_build_plan, dict) and str(app_build_plan.get("deployment_profile") or "").strip():
        return True
    deployment_context_keys = (
        "require_deployment_artifacts",
        "includeDockerfiles",
        "include_dockerfiles",
        "includeDeploymentArtifacts",
        "include_deployment_artifacts",
        "include_deployment_workflow",
        "include_workflow",
        "include_compose",
    )
    if any(_is_truthy(_context_get(context_variables, key, False)) for key in deployment_context_keys):
        return True
    deployment_paths = {
        "Dockerfile",
        "docker-compose.yml",
        "deployment.manifest.json",
        ".github/workflows/readiness.yml",
        ".github/workflows/deploy.yml",
    }
    return bool(deployment_paths & set(generated_files))


def _safe_files_map(files: dict[str, str] | None) -> dict[str, str]:
    if not isinstance(files, dict):
        return {}
    safe_files: dict[str, str] = {}
    for raw_path, content in files.items():
        safe = _safe_relpath(str(raw_path))
        if safe:
            safe_files[safe] = str(content)
    return safe_files


def _check_result(
    *,
    check_id: str,
    passed: bool,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "passed": bool(passed),
        "message": message,
        "details": details or {},
    }


def _result_check(result: dict[str, Any], *, default_id: str, default_message: str) -> dict[str, Any]:
    checks = result.get("checks")
    if isinstance(checks, list) and checks and isinstance(checks[0], dict):
        check = dict(checks[0])
        if result.get("status") in {"skipped", "pending"}:
            check["details"] = {**check.get("details", {}), "blocking": True}
        return check
    return _check_result(
        check_id=default_id,
        passed=bool(result.get("passed")),
        message=default_message,
    )


def _acceptance_readiness(subresults: dict[str, dict[str, Any]]) -> tuple[str, dict[str, list[str]]]:
    """Aggregate required gates, preserving checks that have not run.

    Each gate determines applicability from the app contracts before execution;
    a successful not-applicable check can pass. A skipped applicable gate cannot.
    """
    skipped = sorted(name for name, result in subresults.items() if result.get("status") in {"skipped", "pending"})
    completed = sorted(
        name for name, result in subresults.items()
        if result.get("status") in {None, "passed", "success"} and result.get("passed") is True
    )
    failed = sorted(name for name in subresults if name not in skipped and name not in completed)
    status = "failed" if failed else "pending" if skipped or not completed else "passed"
    return status, {"completed": completed, "failed": failed, "skipped": skipped}


def _runtime_quality_result(generated_files: dict[str, str]) -> dict[str, Any]:
    from .module_runtime_quality import audit_module_runtime_quality

    runtime_quality_warnings = audit_module_runtime_quality(
        [
            {"filename": path, "content": content}
            for path, content in sorted(generated_files.items())
        ]
    )
    return {
        "contract_version": "1.0",
        "passed": not runtime_quality_warnings,
        "warnings": runtime_quality_warnings,
        "checks": [
            {
                "id": "module_runtime_quality",
                "passed": not runtime_quality_warnings,
                "message": (
                    "Generated module runtime code contains no placeholder runtime logic."
                    if not runtime_quality_warnings
                    else f"{len(runtime_quality_warnings)} generated module runtime quality issue(s) found."
                ),
                "details": {
                    "warning_count": len(runtime_quality_warnings),
                },
            }
        ],
    }


async def _app_runtime_load_result(generated_files: dict[str, str]) -> dict[str, Any]:
    """Get nonauthoritative AppLoader repair diagnostics from a contained worker."""
    return await app_runtime_smoke.run_contained_generated_app_runtime_load(generated_files)


def require_contained_imported_smoke_runner():
    """Fail before imported source is staged when the contained runner is absent."""
    runner = getattr(app_runtime_smoke, "run_contained_imported_app_runtime_smoke", None)
    if not callable(runner):
        raise ValueError("Contained imported-source runtime smoke is unavailable")
    return runner


# App output contributes to smoke.output, so that check cannot suppress repair.
_SMOKE_INFRASTRUCTURE_CHECKS = frozenset({"smoke.environment", "smoke.container", "smoke.cleanup"})
_UNVERIFIED_SMOKE_CHECKS = _SMOKE_INFRASTRUCTURE_CHECKS | {"smoke.observer", "smoke.error"}


def _smoke_has_check(smoke: dict[str, Any], checks: frozenset[str]) -> bool:
    return any(item.get("check") in checks for item in smoke.get("failed_tests", []))


async def _app_runtime_smoke_result(
    generated_files: dict[str, str], *, binary_assets: dict[str, bytes] | None = None,
    contained_imported_source: bool = False,
) -> dict[str, Any]:
    """Boot the bundle in the runtime smoke's child process; generated code never runs here."""
    if not contained_imported_source and not binary_assets:
        return await app_runtime_smoke.run_contained_generated_app_runtime_smoke(generated_files)
    contained_runner = require_contained_imported_smoke_runner() if contained_imported_source else None
    with tempfile.TemporaryDirectory(prefix="mozaiks-app-runtime-smoke-", ignore_cleanup_errors=True) as tmp:
        app_root = Path(tmp) / "app"
        _write_files_to_dir(app_root, generated_files)
        for rel_path, content in (binary_assets or {}).items():
            safe = _safe_relpath(rel_path)
            if not safe or safe in generated_files:
                raise ValueError("Runtime smoke binary asset path is invalid or overlaps text source")
            out_path = app_root / safe
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(content)
        if contained_imported_source:
            source_digests = {
                path: hashlib.sha256(content.encode("utf-8")).hexdigest()
                for path, content in generated_files.items()
            }
            source_digests.update({
                path: hashlib.sha256(content).hexdigest()
                for path, content in (binary_assets or {}).items()
            })
            return await contained_runner(app_root, expected_source_sha256=source_digests)
        return await app_runtime_smoke.run_app_runtime_smoke(
            app_root, mongo_uri=app_runtime_smoke.resolve_smoke_mongo_uri(),
        )


def _runtime_load_from_observer_smoke(smoke: dict[str, Any]) -> dict[str, Any]:
    """Use the separate observer's HTTP readiness result for imported source."""
    raw_outcomes = smoke.get("results")
    outcomes = [item for item in raw_outcomes if isinstance(item, dict)
                and item.get("check") == "boot.http_ready"] if isinstance(raw_outcomes, list) else []
    failed = [item for item in outcomes if item.get("status") == "failed"]
    passed = (
        smoke.get("status") == "passed" and smoke.get("passed") is True
        and len(outcomes) == 1 and not failed and outcomes[0].get("status") == "passed"
        and smoke.get("observed_boot") == {"check": "boot.http_ready", "status": "passed"}
        and smoke.get("observer_origin") == "trusted_external_probe_v1"
    )
    skipped = smoke.get("status") == "skipped"
    status = "skipped" if skipped else "passed" if passed else "failed"
    return {
        "contract_version": "1.0",
        "status": status,
        "passed": None if skipped else passed,
        "skipped_reason": smoke.get("skipped_reason") if skipped else None,
        "checks": [{
            "id": "app_runtime_load", "status": status,
            "passed": None if skipped else passed,
            "message": "The separate runtime observer checked loopback app readiness.",
            "details": {"blocking": not passed, "outcomes": outcomes},
        }],
        "failed_tests": [] if skipped or passed else [{
            "test": "app_runtime_load", "error": (
                "; ".join(str(item.get("message") or "") for item in failed)
                or "The external observer did not confirm app HTTP readiness."
            ),
        }],
        "warnings": [],
    }


async def _agent_backend_integration_result(context_variables: Any | None) -> dict[str, Any]:
    if _context_has_agent_backend(context_variables):
        from .integration_tests import run_integration_tests

        return await run_integration_tests(
            files={},
            context_variables=context_variables,
        )
    return {
        "contract_version": "1.0",
        "passed": True,
        "checks": [
            {
                "id": "agent_backend_integration_not_required",
                "passed": True,
                "message": "No agent backend context is present for this app build.",
                "details": {"blocking": False, "severity": "info"},
            }
        ],
        "warnings": [],
        "failed_tests": [],
    }


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _load_yaml_mapping_for_gate(path: str, content: str, failed_tests: list[dict[str, Any]]) -> dict[str, Any] | None:
    try:
        parsed = yaml.safe_load(content) or {}
    except Exception as exc:
        failed_tests.append(
            {
                "test": "workflow_integration_yaml_parse",
                "path": path,
                "error": f"{path} could not be parsed as YAML: {exc}",
                "fix_suggestion": "Emit valid YAML for workflow integration module contracts.",
            }
        )
        return None
    if not isinstance(parsed, dict):
        failed_tests.append(
            {
                "test": "workflow_integration_yaml_shape",
                "path": path,
                "error": f"{path} must contain a YAML object.",
                "fix_suggestion": "Emit workflow integration contracts as mappings.",
            }
        )
        return None
    return parsed


def _collect_workflow_integration_wiring(files: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    failed_tests: list[dict[str, Any]] = []
    wiring: dict[str, Any] = {
        "workflow_capabilities": [],
        "declared_events": set(),
        "action_emits": set(),
        "capability_reactions": set(),
    }

    for path, content in sorted(files.items()):
        parts = PurePosixPath(path).parts
        if len(parts) == 3 and parts[0] == "modules" and parts[2] == "module.yaml":
            parsed = _load_yaml_mapping_for_gate(path, content, failed_tests)
            if parsed is None:
                continue
            module_id = str((parsed.get("module") or {}).get("id") or parts[1]).strip()
            for action in parsed.get("actions") or []:
                if not isinstance(action, dict):
                    continue
                for event_type in _as_string_list(action.get("emits")):
                    wiring["action_emits"].add(event_type)
            for capability in parsed.get("capabilities") or []:
                if not isinstance(capability, dict) or capability.get("kind") != "workflow":
                    continue
                capability_id = str(capability.get("capability_id") or "").strip()
                target = str(capability.get("target") or "").strip()
                if capability_id:
                    wiring["workflow_capabilities"].append(
                        {
                            "module_id": module_id,
                            "path": path,
                            "capability_id": capability_id,
                            "target": target,
                        }
                    )
        elif len(parts) == 4 and parts[0] == "modules" and parts[2] == "contracts" and parts[3] == "events.yaml":
            parsed = _load_yaml_mapping_for_gate(path, content, failed_tests)
            if parsed is None:
                continue
            for event in parsed.get("events") or []:
                if isinstance(event, dict) and str(event.get("type") or "").strip():
                    wiring["declared_events"].add(str(event["type"]).strip())
        elif len(parts) == 4 and parts[0] == "modules" and parts[2] == "contracts" and parts[3] == "reactions.yaml":
            parsed = _load_yaml_mapping_for_gate(path, content, failed_tests)
            if parsed is None:
                continue
            for reaction in parsed.get("reactions") or []:
                if not isinstance(reaction, dict):
                    continue
                event_type = str(reaction.get("event_type") or "").strip()
                target = reaction.get("target")
                if not event_type or not isinstance(target, dict):
                    continue
                if target.get("kind") == "capability" and str(target.get("capability_id") or "").strip():
                    wiring["capability_reactions"].add((event_type, str(target["capability_id"]).strip()))

    return wiring, failed_tests


def validate_workflow_integration_contract(
    generated_files: dict[str, str],
    context_variables: Any | None,
) -> dict[str, Any]:
    metadata = workflow_integration_metadata_from_context(context_variables)
    workflow_ref = workflow_integration_source_pin(context_variables)
    message = workflow_integration_source_error(context_variables)
    if not message and workflow_ref and (metadata or {}).get("source_artifact_version_id") != workflow_ref:
        message = f"Workflow integration metadata must come from the pinned workflow bundle {workflow_ref!r}."
    if message:
        return {
            "contract_version": "1.0",
            "passed": False,
            "checks": [_check_result(check_id="workflow_integration_source", passed=False, message=message)],
            "failed_tests": [{
                "test": "workflow_integration_source",
                "path": "workflow_integration_metadata",
                "error": message,
                "fix_suggestion": "Hydrate the pinned workflow bundle before validating this app build.",
            }],
            "warnings": [],
        }
    try:
        result_changes = workflow_result_files(generated_files, metadata)
        if result_changes:
            raise ValueError(f"Missing compiled workflow result bindings in {sorted(result_changes)}")
    except (ValueError, yaml.YAMLError) as exc:
        return {
            "contract_version": "1.0",
            "passed": False,
            "checks": [_check_result(check_id="workflow_result_write", passed=False, message=str(exc))],
            "failed_tests": [{"test": "workflow_result_write", "error": str(exc),
                              "fix_suggestion": "Reconcile the module and its result action with the pinned workflow plan."}],
            "warnings": [],
        }
    if not metadata:
        return {
            "contract_version": "1.0",
            "passed": True,
            "checks": [
                _check_result(
                    check_id="workflow_integration_not_required",
                    passed=True,
                    message="No workflow_bundle integration metadata is present for this app build.",
                    details={"blocking": False, "severity": "info"},
                )
            ],
            "failed_tests": [],
            "warnings": [],
            "workflow_count": 0,
        }

    from factory_app.workflows.AppGenerator.tools.page_workflow import validate_page_workflows

    wiring, failed_tests = _collect_workflow_integration_wiring(generated_files)
    failed_tests.extend(validate_page_workflows(generated_files, metadata["workflows"]))
    workflow_capabilities = wiring["workflow_capabilities"]
    declared_events = wiring["declared_events"]
    action_emits = wiring["action_emits"]
    capability_reactions = wiring["capability_reactions"]
    expected_workflow_pairs: set[tuple[str, str]] = set()
    expected_reactions: set[tuple[str, str]] = set()
    declared_workflow_capability_ids = {
        capability["capability_id"]
        for capability in workflow_capabilities
        if str(capability.get("capability_id") or "").strip()
    }
    plan = _context_get(context_variables, "app_build_plan")

    def assigned_module_path(capability_id: str, workflow_name: str, relative: str) -> str:
        """The file of the module assigned a workflow binding, else a glob.

        A module already declaring the capability owns the binding; with none,
        the plan's one producer of its trigger events does. The contract prompt
        applies the same rule, so the module told to declare the binding is the
        one a repair reaches. A glob has no single owner, so repair cannot reach
        it (mozaiks#1198 run 45: the producing module left the binding out, and
        the build ended with nothing to repair).
        """
        declarers = {
            PurePosixPath(capability["path"]).parts[1]
            for capability in workflow_capabilities
            if capability["capability_id"] == capability_id and capability["target"] == workflow_name
        }
        module = workflow_binding_module(plan, capability_id, declarers)
        if module and f"modules/{module}/module.yaml" in generated_files:
            return f"modules/{module}/{relative}"
        return f"modules/*/{relative}"

    for workflow in metadata.get("workflows") or []:
        if not isinstance(workflow, dict):
            continue
        workflow_name = str(workflow.get("workflow_name") or "").strip()
        capability_id = str(workflow.get("capability_id") or "").strip()
        if not workflow_name or not capability_id:
            continue
        expected_workflow_pairs.add((capability_id, workflow_name))
        for trigger_event in workflow.get("trigger_events") or []:
            if not isinstance(trigger_event, dict):
                continue
            event_type = str(trigger_event.get("event_type") or "").strip()
            if event_type:
                if (event_type, capability_id) in expected_reactions:
                    failed_tests.append({
                        "test": "workflow_trigger_duplicate_binding",
                        "path": "workflow_integration_metadata",
                        "error": f"Multiple triggers claim event {event_type!r} and capability {capability_id!r}.",
                        "fix_suggestion": "Declare a unique event and capability pair for each workflow trigger.",
                    })
                expected_reactions.add((event_type, capability_id))

    for capability in workflow_capabilities:
        capability_id = str(capability.get("capability_id") or "").strip()
        target = str(capability.get("target") or "").strip()
        if not capability_id or not target:
            continue
        if (capability_id, target) not in expected_workflow_pairs:
            failed_tests.append(
                {
                    "test": "workflow_capability_not_in_metadata",
                    "path": capability.get("path") or "modules/*/module.yaml",
                    "error": (
                        f"Workflow capability {capability_id!r} targets {target!r}, but that "
                        "capability/target pair is not present in AgentGenerator workflow metadata."
                    ),
                    "fix_suggestion": (
                        "Remove invented workflow capabilities, or regenerate from the current "
                        "AgentGenerator workflow_integration_metadata."
                    ),
                }
            )

    for workflow in metadata.get("workflows") or []:
        if not isinstance(workflow, dict):
            continue
        workflow_name = str(workflow.get("workflow_name") or "").strip()
        capability_id = str(workflow.get("capability_id") or "").strip()
        if not workflow_name or not capability_id:
            continue
        page_owner = (workflow.get("page_input") or {}).get("module_id")
        matching_capability = next(
            (
                capability
                for capability in workflow_capabilities
                if capability["capability_id"] == capability_id
                and capability["target"] == workflow_name
                and (not page_owner or capability["module_id"] == page_owner)
            ),
            None,
        )
        if matching_capability is None:
            failed_tests.append(
                {
                    "test": "workflow_capability_declared",
                    "path": (f"modules/{page_owner}/module.yaml" if page_owner
                             else assigned_module_path(capability_id, workflow_name, "module.yaml")),
                    "error": (
                        f"Workflow {workflow_name!r} must be declared as a module workflow capability "
                        f"with capability_id {capability_id!r}."
                    ),
                    "fix_suggestion": (
                        "Add a capabilities[] entry with kind: workflow, "
                        f"capability_id: {capability_id}, and target: {workflow_name}."
                    ),
                }
            )
        for trigger_event in workflow.get("trigger_events") or []:
            if not isinstance(trigger_event, dict):
                continue
            event_type = str(trigger_event.get("event_type") or "").strip()
            if not event_type:
                continue
            trigger_capability_id = str(trigger_event.get("capability_id") or "").strip()
            if trigger_capability_id and trigger_capability_id != capability_id:
                failed_tests.append(
                    {
                        "test": "workflow_trigger_capability_id_mismatch",
                        "path": "workflow_integration_metadata",
                        "error": (
                            f"Workflow trigger event {event_type!r} declares capability_id "
                            f"{trigger_capability_id!r}, but workflow {workflow_name!r} uses "
                            f"capability_id {capability_id!r}."
                        ),
                        "fix_suggestion": (
                            "Keep trigger_events[].capability_id aligned with the workflow "
                            "capability_id from AgentGenerator metadata before AppGenerator wiring."
                        ),
                    }
                )
            app_domain_event = event_type.startswith("domain.")
            if not app_domain_event:
                failed_tests.append({
                    "test": "workflow_trigger_external_producer_unverified",
                    "path": "workflow_integration_metadata",
                    "error": (
                        f"Workflow {workflow_name!r} subscribes to {event_type!r}, but the "
                        "generated app contract cannot verify its external publisher."
                    ),
                    "fix_suggestion": (
                        "Verify delivery through the owning host integration. A local module "
                        "declaration or emit cannot establish external event delivery."
                    ),
                })
            if app_domain_event and event_type not in declared_events:
                failed_tests.append(
                    {
                        "test": "workflow_trigger_event_declared",
                        "path": "modules/*/contracts/events.yaml",
                        "error": (
                            f"Workflow trigger event {event_type!r} is not declared in contracts/events.yaml."
                        ),
                        "fix_suggestion": (
                            "Declare the domain event in the publishing module's "
                            "contracts/events.yaml."
                        ),
                    }
                )
            if app_domain_event and event_type not in action_emits:
                failed_tests.append(
                    {
                        "test": "workflow_trigger_event_emitted",
                        "path": "modules/*/module.yaml",
                        "error": (
                            f"Workflow trigger event {event_type!r} is not emitted by any module action."
                        ),
                        "fix_suggestion": (
                            "Add the event type to the emits[] list on the action that commits "
                            "the triggering domain fact."
                        ),
                    }
                )
            if (event_type, capability_id) not in capability_reactions:
                # The module contract assigned the workflow binding owns the
                # reaction. Naming that file lets repair reach it; a glob has no
                # single owner and blocked live runs 39 and 45.
                failed_tests.append(
                    {
                        "test": "workflow_trigger_reaction_declared",
                        "path": assigned_module_path(capability_id, workflow_name, "contracts/reactions.yaml"),
                        "error": (
                            f"Workflow trigger event {event_type!r} is not routed to capability "
                            f"{capability_id!r} by contracts/reactions.yaml."
                        ),
                        "fix_suggestion": (
                            "Add a reactions[] entry with event_type, target.kind: capability, "
                            f"and target.capability_id: {capability_id}."
                        ),
                    }
                )

    for event_type, capability_id in sorted(capability_reactions - expected_reactions):
        if capability_id in declared_workflow_capability_ids:
            failed_tests.append(
                {
                    "test": "workflow_trigger_ambiguous_workflow_reaction",
                    "path": "modules/*/contracts/reactions.yaml",
                    "error": (
                        f"Event {event_type!r} routes to workflow capability {capability_id!r} "
                        "without a matching trigger in the generated workflow bundle."
                    ),
                    "fix_suggestion": (
                        "Use the event and capability pair declared in workflow_integration_metadata."
                    ),
                }
            )

    passed = not failed_tests
    return {
        "contract_version": "1.0",
        "passed": passed,
        "checks": [
            _check_result(
                check_id="workflow_integration_contract",
                passed=passed,
                message=(
                    "Generated app bundle wires AgentGenerator workflow metadata through module capabilities, events, and reactions."
                    if passed
                    else f"{len(failed_tests)} workflow integration issue(s) found."
                ),
                details={
                    "workflow_count": len(metadata.get("workflows") or []),
                    "workflow_capability_count": len(workflow_capabilities),
                    "failed_test_count": len(failed_tests),
                },
            )
        ],
        "failed_tests": failed_tests,
        "warnings": [],
        "metadata": metadata,
    }


def _template_owned_paths(context_variables: Any) -> frozenset[str]:
    """Paths the selected packs' templates own, resolved the way assembly resolves packs."""
    if context_variables is None:
        return frozenset()
    paths = set(pack_owned_output_paths(context_variables))
    from factory_app.workflows._shared.pack_selection import selected_pack_rows

    packs = selected_pack_rows(context_variables)
    try:
        paths |= resolve_declared_pack_output_paths(
            [pack for pack in packs if isinstance(pack, dict)], context_variables=context_variables,
            owner="templates",
        )
    except ManagedCapabilityTemplateError:
        pass  # The bundle scanner reports an unusable pack contract.
    return frozenset(paths)


def _planned_page_owner_path(module_id: str, context_variables: Any, template_paths: frozenset[str]) -> str | None:
    """Fall back to the plan: the page task owning the module's listing page, else any page task's page."""
    from mozaiksai.core.workflow.generator_support.code_files import _page_file_stem
    from mozaiksai.core.workflow.generator_support.page_plan_utils import _page_stem_from_path

    plan = detach(context_variables.get("app_build_plan")) if context_variables is not None else None
    if not isinstance(plan, dict):
        return None
    tasks = [task for task in plan.get("build_tasks") or [] if isinstance(task, dict) and task.get("task_type") == "page_bundle"]
    owned = [
        safe for task in tasks for raw in task.get("owned_paths") or []
        if (safe := _safe_relpath(str(raw))) and safe.startswith("ui/pages/") and safe not in template_paths
    ]
    if not owned:
        return None
    listing_stems = {
        _page_stem_from_path(f"ui/pages/{_page_file_stem(page)}.yaml")
        for page in plan.get("pages") or [] if isinstance(page, dict)
        for hint in page.get("sections_hint") or [] if isinstance(hint, dict)
        if isinstance(hint.get("data_source"), dict) and hint["data_source"].get("module_id") == module_id
    }
    listing = [path for path in owned if _page_stem_from_path(path) in listing_stems]
    return (listing or owned)[0]


def _gated_action_owner_page(
    action_key: str, page_paths: dict[str, str], generated_files: dict[str, str], template_paths: frozenset[str],
    context_variables: Any = None,
) -> str | None:
    """Name the authored page that should expose the action.

    The route manifest is scaffold output no task owns, and a pack template
    page is replaced at assembly, so neither can carry a repairable diagnostic.
    Prefer an authored page that already reads the action's module; with no
    authored page in the bundle, the approved plan's page task still owns the
    diagnostic, through the page that lists the module or any page it owns.
    """
    module_id = action_key.split("/", 1)[0]
    authored = sorted(path for path in page_paths.values() if path not in template_paths)
    referencing = [path for path in authored if f"/api/modules/{module_id}/" in generated_files.get(path, "")]
    return (referencing or authored or [None])[0] or _planned_page_owner_path(module_id, context_variables, template_paths)


def _custom_route_page_paths(context_variables: Any) -> dict[str, str]:
    """Approved custom route paths mapped to the page file a page task owns."""
    from mozaiksai.core.workflow.generator_support.code_files import planned_page_path

    plan = _context_get(context_variables, "app_build_plan")
    pages = plan.get("pages") if isinstance(plan, dict) else None
    return {
        str(page["route"]): planned_page_path(page)
        for page in (pages if isinstance(pages, list) else [])
        if isinstance(page, dict) and page.get("ui_surface") == "custom_react_page" and page.get("route")
    }


def _wiring_repair_errors(
    wiring_result: dict[str, Any], generated_files: dict[str, str], context_variables: Any = None,
) -> list[str]:
    """Route unresolved endpoints and page contracts to their existing page owner.

    A wiring failure already blocks acceptance, but it was never handed to
    _prepare_bundle_repair, so the build failed without attempting a fix. The
    repair loop already routes ui/pages/* to AppSchemaAgent, is bounded by
    max_attempts, and stops on a repeated failure fingerprint - the errors just
    never arrived.

    Each message names the declared actions. A page agent told only "unknown
    action" would guess again, which is how /api/habits and a delete_habit that
    was never declared reached a bundle whose module contract was right there.
    """
    from mozaiksai.core.workflow.generator_support.page_plan_utils import (
        module_action_index,
    )

    if wiring_result.get("passed"):
        return []
    orphaned = wiring_result.get("orphaned_pages") or []

    page_paths: dict[str, str] = {}
    for path, content in sorted(generated_files.items()):
        if path.startswith("ui/pages/") and path.endswith((".yaml", ".yml")):
            try:
                page = yaml.safe_load(content)
            except yaml.YAMLError:
                continue  # The bundle scanner owns malformed page diagnostics.
            if isinstance(page, dict):
                page_paths[str(page.get("name") or Path(path).stem)] = path

    index = module_action_index(generated_files)
    declared = sorted(
        f"/api/modules/{module_id}/{action}"
        for module_id, actions in index.items()
        for action in actions
    )
    available = ", ".join(declared) if declared else "none declared"

    errors: list[str] = []
    for item in orphaned:
        page = str(item.get("page") or "").strip()
        if not page:
            continue
        section = str(item.get("section") or "").strip()
        where = f" section {section!r}" if section else ""
        errors.append(
            f"{page_paths.get(page, f'ui/pages/{page}.yaml')}:{where} endpoint {item.get('endpoint')!r} "
            f"references no declared module action. Declared actions: {available}. "
            "Bind the section to one of them, or remove the section if the app "
            "does not need it. Do not invent an action id."
        )
    template_paths = _template_owned_paths(context_variables)
    for failure in wiring_result.get("failed_tests") or []:
        kind = failure.get("test")
        if kind not in {
            "wiring_page_input", "wiring_page_output", "wiring_page_workflow", "wiring_unreachable_gated_action",
            "wiring_unreachable_canonical_write", "wiring_ask_context",
        }:
            continue
        if kind == "wiring_unreachable_gated_action":
            # The page bundle owns placement across its pages; do not route this
            # to the module owner or remove the gate to silence the diagnostic.
            path = _gated_action_owner_page(
                str(failure.get("action") or ""), page_paths, generated_files, template_paths, context_variables,
            )
        elif kind == "wiring_unreachable_canonical_write":
            # The authored page that lists the collection carries it; a pack template
            # page cannot be repaired, so then it goes where a gated action would.
            listing = [page_paths.get(str(name)) for name in failure.get("pages") or [failure.get("page")]]
            authored = [candidate for candidate in listing if candidate and candidate not in template_paths]
            path = authored[0] if authored else _gated_action_owner_page(
                str(failure.get("action") or ""), page_paths, generated_files, template_paths, context_variables,
            )
        elif kind == "wiring_ask_context" and failure.get("source") == "route":
            # A route manifest entry is named by its route path, never looked up
            # among schema-page names: the custom page its plan approves for
            # that route is the file a page task owns. Without one it stays unowned.
            path = _custom_route_page_paths(context_variables).get(str(failure.get("page") or ""))
        else:
            path = page_paths.get(str(failure.get("page") or ""))
        # With no authored page to carry it, the diagnostic is still recorded;
        # repair policy marks it unowned rather than blocking with no reason.
        prefix = f"{path}: " if path else ""
        errors.append(f"{prefix}{failure['error']} {failure.get('fix_suggestion', '')}")
    return errors


def _assembly_failure(context_variables: Any | None, *, prepare_recovery: bool = False) -> dict[str, Any] | None:
    """Reject a retained bundle until its failed assembly is repaired and rerun."""
    if _context_get(context_variables, "app_assembly_status") != "failed":
        return None
    error = str(_context_get(context_variables, "app_assembly_error") or "App assembly failed.")
    result = {
        "contract_version": "1.0",
        "success": False,
        "status": "failed",
        "passed": False,
        "error": error,
        "failed_tests": [{"gate": "assembly", "test": "app_assembly", "error": error}],
        "validation_evidence": {"completed": [], "failed": ["assembly"]},
    }
    if prepare_recovery:
        recovery_request = prepare_task_recovery(context_variables)
        diagnostic = _context_get(context_variables, "app_assembly_diagnostic") or {"error": error}
        result["bundle_repair"] = _prepare_bundle_repair(
            {"passed": False, "diagnostics": [diagnostic]}, context_variables,
            select_repairs=recovery_request is None,
        )
        result["task_recovery_request"] = recovery_request
    _context_set(context_variables, "integration_tests_passed", False)
    _context_set(context_variables, "integration_test_result", result)
    _context_set(context_variables, "app_validation_status", "failed")
    _context_set(context_variables, "app_bundle_acceptance_status", "failed")
    _context_set(context_variables, "app_bundle_acceptance_result", result)
    _context_set(context_variables, "app_bundle_validation_evidence", result["validation_evidence"])
    return result


async def run_authored_app_source_acceptance_gate(
    *,
    files: dict[str, str],
    inherited_ui_root: Path,
    runtime_binary_assets: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    """Validate an imported app root under an explicit authored-source contract.

    The source is parsed here but executed only by the contained runtime smoke.
    This contract does not claim generated-output policy, workspace-root
    workflows, provider readiness, or deployed behavior.
    """
    from mozaiksai.core.validation.workspace import (
        registered_ui_components,
        validate_authored_app_file_map,
    )

    binary_assets = runtime_binary_assets or {}
    if not files or not isinstance(files.get("app.json"), str) or set(files) & set(binary_assets):
        raise ValueError("Authored app root is missing app.json or has overlapping source paths")
    inherited = registered_ui_components(inherited_ui_root)
    diagnostics = validate_authored_app_file_map(files, inherited_components=inherited)
    errors = [item for item in diagnostics if item.severity == "error"]
    source_digests = {
        path: hashlib.sha256(content.encode("utf-8") if isinstance(content, str) else content).hexdigest()
        for path, content in {**files, **binary_assets}.items()
    }
    snapshot_digest = hashlib.sha256(json.dumps(
        source_digests, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    inherited_ui_registry_sha256 = hashlib.sha256(json.dumps(
        sorted(inherited), separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    static_check = {
        "id": "authored_app_contracts", "passed": not errors,
        "diagnostics": [
            {"code": item.code, "path": item.path, "message": item.message, "severity": item.severity}
            for item in diagnostics
        ],
    }
    result: dict[str, Any] = {
        "validation_contract": "authored_app_root_acceptance_v2",
        "validation_scope": "app_root_only",
        "excluded_observer_checks": ["event_rejection"],
        "inherited_ui_registry_sha256": inherited_ui_registry_sha256,
        "snapshot_digest": snapshot_digest,
        "checks": [static_check],
    }
    if errors:
        return {**result, "status": "failed", "passed": False}

    smoke = await _app_runtime_smoke_result(
        files, binary_assets=binary_assets, contained_imported_source=True,
    )
    runtime_load = _runtime_load_from_observer_smoke(smoke)
    result["app_runtime_load"] = runtime_load
    result["app_runtime_smoke"] = smoke
    result["checks"].extend([
        {"id": "app_runtime_load", "passed": runtime_load.get("passed") is True},
        {"id": "app_runtime_smoke", "passed": smoke.get("passed") is True},
    ])
    passed = all(check["passed"] for check in result["checks"])
    return {**result, "status": "passed" if passed else "failed", "passed": passed}


async def run_app_bundle_acceptance_gate(
    *,
    files: dict[str, str] | None = None,
    context_variables: Any | None = None,
    capability_packs: list[dict[str, Any]] | None = None,
    contained_imported_source: bool = False,
    runtime_binary_assets: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    """Run the deterministic app-bundle acceptance gate.

    This is the no-live-call boundary before an app bundle can be exported,
    registered as validated, or promoted.
    """

    assembly_failure = _assembly_failure(context_variables)
    if assembly_failure is not None:
        return assembly_failure

    explicit_files = _safe_files_map(files)
    if files is not None:
        generated_files = explicit_files
    else:
        generated_files = admitted_app_file_map(
            context_variables, revision_baseline=await load_revision_baseline(context_variables),
        )
    required_bundle_errors: list[str] = []
    binary_assets = dict(runtime_binary_assets or {})
    if runtime_binary_assets is None:
        try:
            binary_assets = await read_theme_background_assets(context_variables, generated_files)
        except (OSError, ValueError, ContentNotFoundError) as exc:
            required_bundle_errors.append(f"Captured theme assets are unavailable: {exc}")
    if set(binary_assets) & set(generated_files) or any(
        not isinstance(content, bytes) for content in binary_assets.values()
    ):
        raise ValueError("Runtime binary assets must be bytes and cannot overlap text source")
    runtime_files: dict[str, str | bytes] = {**generated_files, **binary_assets}
    if binary_assets:
        # The same bounded identity check runs before either contained worker.
        app_runtime_smoke._generated_source_digests(runtime_files)
    selected_capability_packs = (
        [pack for pack in capability_packs if isinstance(pack, dict)]
        if isinstance(capability_packs, list)
        else _capability_packs_from_context(context_variables)
    )

    _context_set(context_variables, "generated_files", generated_files)

    from mozaiksai.core.validation.functional_generated_app import (
        scan_functional_generated_app,
    )

    from .generated_bundle_scanner import scan_generated_bundle
    from .validate_wiring import validate_wiring

    if revision_baseline_required(context_variables):
        _context_set(context_variables, "revision_asset_evidence", None)
        try:
            _, source_evidence = await revision_asset_evidence(context_variables, generated_files)
            _context_set(
                context_variables, "revision_source_artifact_version_id",
                source_evidence["source_artifact_version_id"],
            )
            _context_set(context_variables, "revision_asset_evidence", source_evidence)
        except (OSError, ValueError, zipfile.BadZipFile, ContentNotFoundError) as exc:
            required_bundle_errors.append(f"Revision source assets are unavailable: {exc}")
        else:
            # Export and revalidation can call the gate without the before-chat hooks.
            try:
                await hydrate_workflow_integration_context_from_latest_artifact(context_variables)
            except (OSError, ValueError, RuntimeError) as exc:
                required_bundle_errors.append(f"Revision workflow inputs are unavailable: {exc}")
    for module, actions in missing_revision_module_actions(context_variables, generated_files).items():
        required_bundle_errors.append(f"modules/{module}/module.yaml: missing reviewed actions {actions}")
    if not generated_files:
        required_bundle_errors.append("No generated files were available for app-bundle acceptance.")
    if "app.json" not in generated_files:
        required_bundle_errors.append("Generated app bundles must include app.json.")

    resolved_capability_packs: list[dict[str, str]] = []
    from factory_app.workflows._shared.pack_selection import (
        PhysicalPackContext,
        validate_reviewed_pack_choices,
    )

    if context_variables is not None and context_variables.get("run_build_binding"):
        validate_reviewed_pack_choices(context_variables, selected_capability_packs)
    scanner_errors = scan_generated_bundle(
        generated_files,
        capability_packs=selected_capability_packs,
        planned_data_contract=_context_get(context_variables, "data_contract"),
        subscription_contract=resolve_subscription_contract(context_variables),
        context_variables=PhysicalPackContext(context_variables) if context_variables is not None else None,
        require_deployment_artifacts=_requires_deployment_artifacts(
            generated_files,
            context_variables,
        ),
        resolved_capability_packs=resolved_capability_packs,
    )
    planned_diagnostics = planned_artifact_diagnostics(context_variables, generated_files)
    all_scan_errors = [*required_bundle_errors, *scanner_errors]
    bundle_scan_result = {
        "contract_version": "1.0",
        "passed": not all_scan_errors,
        "errors": all_scan_errors,
        "checks": [
            _check_result(
                check_id="generated_bundle_scan",
                passed=not all_scan_errors,
                message=(
                    "Generated app bundle passed canonical path, data, secret, and managed-capability boundary scanning."
                    if not all_scan_errors
                    else "Generated app bundle failed canonical scanner checks."
                ),
                details={
                    "error_count": len(all_scan_errors),
                    "errors": all_scan_errors,
                },
            )
        ],
    }

    agent_integration_result = await _agent_backend_integration_result(context_variables)
    # Wiring must inspect the accepted snapshot, not stale pages or a context write-back.
    wiring_result = await validate_wiring(context_variables={
        "generated_files": generated_files,
        "workflow_integration_metadata": _context_get(context_variables, "workflow_integration_metadata"),
    })
    _context_set(context_variables, "wiring_validation_passed", wiring_result["passed"])
    _context_set(context_variables, "wiring_validation_result", wiring_result)
    module_implementation_result = validate_module_implementation_contract(generated_files)
    runtime_quality_result = _runtime_quality_result(generated_files)
    # The functional checks see the packs the scanner resolved and verified, never the raw selection rows.
    functional_diagnostics = scan_functional_generated_app(
        generated_files,
        capability_packs=[{"id": identity["pack_id"], **identity} for identity in resolved_capability_packs],
    )
    functional_errors = [item for item in functional_diagnostics if item.severity == "error"]
    functional_result = {
        "contract_version": "1.0",
        "passed": not functional_errors,
        "checks": [
            _check_result(
                check_id="generated_app_functional_completeness",
                passed=not functional_errors,
                message=(
                    "Generated app routes, module references, capability facades, and expected handlers are functionally coherent."
                    if not functional_errors
                    else f"{len(functional_errors)} generated app functional completeness issue(s) found."
                ),
                details={
                    "diagnostic_count": len(functional_diagnostics),
                    "error_count": len(functional_errors),
                    "diagnostics": [
                        {
                            "code": item.code,
                            "message": item.message,
                            "path": item.path,
                            "severity": item.severity,
                        }
                        for item in functional_diagnostics
                    ],
                },
            )
        ],
        "failed_tests": [
            {
                "test": item.code,
                "path": item.path,
                "error": item.message,
                "fix_suggestion": (
                    "Regenerate or repair the canonical app artifact so declared "
                    "routes, module actions, workflow/tool references, capability "
                    "facades, and implementation files resolve before export."
                ),
            }
            for item in functional_errors
        ],
        "warnings": [
            item.message for item in functional_diagnostics if item.severity == "warning"
        ],
        "diagnostics": [
            {
                "code": item.code,
                "message": item.message,
                "path": item.path,
                "severity": item.severity,
            }
            for item in functional_diagnostics
        ],
    }
    workflow_integration_result = validate_workflow_integration_contract(
        generated_files,
        context_variables,
    )
    if binary_assets:
        app_runtime_load_result = await app_runtime_smoke.run_contained_generated_app_runtime_load(runtime_files)
        runtime_smoke_result = await app_runtime_smoke.run_contained_generated_app_runtime_smoke(runtime_files)
    else:
        app_runtime_load_result = await _app_runtime_load_result(generated_files)
        runtime_smoke_result = await _app_runtime_smoke_result(generated_files)
    runtime_smoke_result = app_runtime_smoke.apply_generated_acceptance_scope(
        runtime_smoke_result, runtime_files,
        os.environ.get("MOZAIKS_APP_RUNTIME_IMAGE_ID", "").strip(),
    )
    load_worker_verified = (
        app_runtime_load_result.get("worker_containment_verified") is True
        and app_runtime_load_result.get("validator_image_id") == runtime_smoke_result.get("validator_image_id")
        and app_runtime_load_result.get("source_content_sha256") == runtime_smoke_result.get("source_content_sha256")
        and bool(app_runtime_load_result.get("validator_image_id"))
        and bool(app_runtime_load_result.get("source_content_sha256"))
    )
    load_worker_result = {
        "contract_version": "1.0",
        "status": "passed" if load_worker_verified else "skipped",
        "passed": load_worker_verified if load_worker_verified else None,
        "skipped_reason": (
            None if load_worker_verified else
            app_runtime_load_result.get("skipped_reason") or
            "contained AppLoader worker source, image, or cleanup was not verified"
        ),
        "checks": [{
            "id": "app_runtime_load_worker",
            "status": "passed" if load_worker_verified else "skipped",
            "passed": load_worker_verified if load_worker_verified else None,
            "message": (
                "Contained AppLoader worker completed and was removed."
                if load_worker_verified else "Contained AppLoader worker could not be verified."
            ),
            "details": {"blocking": not load_worker_verified},
        }],
        "failed_tests": [],
    }

    completeness_result = {
        "passed": not planned_diagnostics,
        "diagnostics": planned_diagnostics,
        "failed_tests": [{"test": item["code"], **item} for item in planned_diagnostics],
    }
    schema_quality_passed = (
        not _is_truthy(_context_get(context_variables, "app_schema_ready"))
        or _context_get(context_variables, "app_ui_quality_status") == "passed"
    )
    schema_task = _context_get(context_variables, "current_build_task", {}) or {}
    schema_quality_result = {
        "passed": schema_quality_passed,
        "failed_tests": [] if schema_quality_passed else [{
            "test": "app_schema_quality",
            "path": next((path for path in schema_task.get("owned_paths", []) if path.startswith("ui/pages/")), "app.json"),
            "error": "Schema quality has not passed: " + "; ".join(
                str(warning) for warning in _context_get(context_variables, "app_ui_quality_warnings", []) or []
            ),
        }],
    }
    subresults = {
        "planned_completeness": completeness_result,
        "schema_quality": schema_quality_result,
        "bundle_scan": bundle_scan_result,
        "agent_backend": agent_integration_result,
        "module_wiring": wiring_result,
        "module_implementation": module_implementation_result,
        "module_runtime_quality": runtime_quality_result,
        "functional_completeness": functional_result,
        "workflow_integration": workflow_integration_result,
        "app_runtime_load": app_runtime_load_result,
        "app_runtime_load_worker": load_worker_result,
        "app_runtime_smoke": runtime_smoke_result,
    }
    # Candidate Python executes in the loader worker and can forge its JSON.
    # Only the host-confirmed worker boundary and external smoke are evidence.
    required_subresults = {name: value for name, value in subresults.items() if name != "app_runtime_load"}
    acceptance_status, validation_evidence = _acceptance_readiness(required_subresults)
    skipped = validation_evidence["skipped"]
    skipped_checks = [
        {"id": name, "reason": required_subresults[name].get("skipped_reason") or "skipped"} for name in skipped
    ]
    acceptance_passed = acceptance_status == "passed"

    failed_tests: list[dict[str, Any]] = []
    warnings: list[str] = []
    for name, result in subresults.items():
        for item in result.get("failed_tests") or []:
            if isinstance(item, dict):
                failed_tests.append({"gate": name, **item})
        for warning in result.get("warnings") or []:
            warnings.append(f"{name}: {warning}")
        if name == "bundle_scan":
            for error in result.get("errors") or []:
                failed_tests.append(
                    {
                        "gate": name,
                        "test": "generated_bundle_scan",
                        "error": str(error),
                        "fix_suggestion": (
                            "Regenerate the app bundle using only canonical app files "
                            "and declared module/page/data contracts."
                        ),
                    }
                )

    loader_diagnostic_check = _result_check(
        app_runtime_load_result, default_id="app_runtime_load",
        default_message="AppLoader repair diagnostic completed.",
    )
    loader_diagnostic_check["details"] = {
        **loader_diagnostic_check.get("details", {}), "blocking": False,
    }
    result = {
        "contract_version": "1.0",
        "status": acceptance_status,
        "passed": acceptance_passed,
        "checks": [
            _result_check(completeness_result, default_id="planned_completeness", default_message="Approved plan completeness checked."),
            _result_check(schema_quality_result, default_id="schema_quality", default_message="Schema quality checked."),
            _result_check(bundle_scan_result, default_id="generated_bundle_scan", default_message="Generated bundle scan completed."),
            _result_check(agent_integration_result, default_id="agent_backend", default_message="Agent backend integration check completed."),
            _result_check(wiring_result, default_id="module_wiring", default_message="Module wiring check completed."),
            _result_check(module_implementation_result, default_id="module_implementation", default_message="Module implementation check completed."),
            _result_check(runtime_quality_result, default_id="module_runtime_quality", default_message="Module runtime quality check completed."),
            _result_check(functional_result, default_id="functional_completeness", default_message="Functional completeness check completed."),
            _result_check(workflow_integration_result, default_id="workflow_integration", default_message="Workflow integration check completed."),
            loader_diagnostic_check,
            _result_check(load_worker_result, default_id="app_runtime_load_worker", default_message="Contained AppLoader worker checked."),
            _result_check(runtime_smoke_result, default_id="app_runtime_smoke", default_message="App runtime smoke completed."),
        ],
        "validation_evidence": validation_evidence,
        "skipped_checks": skipped_checks,
        "failed_tests": failed_tests,
        "warnings": warnings,
        # The identities the bundle was verified against; the recorded build pins workspace packs to them.
        "resolved_capability_packs": resolved_capability_packs,
        **subresults,
    }
    smoke_unverified = _smoke_has_check(runtime_smoke_result, _UNVERIFIED_SMOKE_CHECKS)
    repair_diagnostics = [
        *planned_diagnostics,
        *[{"error": error} for error in all_scan_errors],
        *[{"error": error} for error in _wiring_repair_errors(wiring_result, generated_files, context_variables)],
        *[{"error": error} for error in runtime_quality_result.get("warnings", [])],
        *[
            {**item, "error": f"{item.get('test', 'validation')}: {item['error']}"}
            for check in (module_implementation_result, app_runtime_load_result, functional_result, workflow_integration_result, schema_quality_result)
            for item in check.get("failed_tests", [])
        ],
        *[
            {**item, "error": f"app_runtime_smoke: {item['error']}"}
            for item in runtime_smoke_result.get("failed_tests", [])
            if item.get("check") not in _UNVERIFIED_SMOKE_CHECKS
            and not (item.get("check") == "boot.app_load" and not app_runtime_load_result.get("passed"))
        ],
    ]
    recovery_request = None if smoke_unverified else prepare_task_recovery(context_variables)
    result[INFRASTRUCTURE_FAILURE] = _smoke_has_check(runtime_smoke_result, _SMOKE_INFRASTRUCTURE_CHECKS)
    bundle_repair = _prepare_bundle_repair(
        {"passed": acceptance_passed, "diagnostics": repair_diagnostics},
        context_variables, select_repairs=not smoke_unverified and recovery_request is None and not acceptance_passed,
    )
    result["bundle_repair"] = bundle_repair
    result["task_recovery_request"] = recovery_request
    if acceptance_passed:
        result["snapshot_digest"] = artifact_snapshot_digest(
            context_variables, generated_files, binary_assets=binary_assets,
        )

    _context_set(context_variables, "bundle_scan_passed", bundle_scan_result["passed"])
    _context_set(context_variables, "bundle_scan_result", bundle_scan_result)
    _context_set(context_variables, "wiring_validation_passed", wiring_result.get("passed"))
    _context_set(context_variables, "wiring_validation_result", wiring_result)
    _context_set(context_variables, "module_implementation_validation_passed", module_implementation_result.get("passed"))
    _context_set(context_variables, "module_implementation_validation_result", module_implementation_result)
    _context_set(context_variables, "module_runtime_quality_status", "passed" if runtime_quality_result["passed"] else "blocked")
    _context_set(context_variables, "module_runtime_quality_warnings", runtime_quality_result.get("warnings") or [])
    _context_set(context_variables, "module_runtime_quality_result", runtime_quality_result)
    _context_set(context_variables, "generated_app_functional_completeness_passed", functional_result.get("passed"))
    _context_set(context_variables, "generated_app_functional_completeness_result", functional_result)
    _context_set(context_variables, "workflow_integration_validation_passed", workflow_integration_result.get("passed"))
    _context_set(context_variables, "workflow_integration_validation_result", workflow_integration_result)
    _context_set(context_variables, "app_runtime_load_passed", app_runtime_load_result.get("passed"))
    _context_set(context_variables, "app_runtime_load_result", app_runtime_load_result)
    _context_set(context_variables, "app_runtime_smoke_result", runtime_smoke_result)
    _context_set(context_variables, "integration_tests_passed", acceptance_passed)
    _context_set(context_variables, "integration_test_result", {
        **subresults,
        "bundle_repair": bundle_repair,
        "skipped_checks": skipped_checks,
        "passed": acceptance_passed,
    })
    _context_set(context_variables, "app_bundle_acceptance_status", result["status"])
    _context_set(context_variables, "app_bundle_acceptance_result", result)
    _context_set(context_variables, "app_bundle_validation_evidence", result["validation_evidence"])

    return result


async def validate_app_build(
    files: dict[str, str],
    commands: list[str] | None = None,
    start_dev_server: bool = True,
    timeout_seconds: int = 120,
    validation_strategy: str | None = None,
    context_variables: Any | None = None,
    runtime_binary_assets: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    workflow_name = "AppGenerator"
    chat_id = None
    app_id = None
    try:
        if context_variables is not None and hasattr(context_variables, "get"):
            workflow_name = context_variables.get("workflow_name") or workflow_name
            chat_id = context_variables.get("chat_id")
            app_id = context_variables.get("app_id")
    except Exception:
        pass

    wf_logger = get_workflow_logger(workflow_name=workflow_name, chat_id=chat_id, app_id=app_id)
    try:
        timeout_seconds = _bounded_validation_timeout(timeout_seconds)
    except ValueError as exc:
        result = {**_base_result(strategy="skip", status="failed"), "errors": [str(exc)]}
        _persist_validation_context(context_variables=context_variables, result=result)
        return result

    resolved_files, chat_id, app_id = await _resolve_files(
        files=files,
        context_variables=context_variables,
        wf_logger=wf_logger,
    )
    if not resolved_files:
        result = {
            **_base_result(strategy="skip", status="failed"),
            "errors": ["No files provided/resolved for app validation"],
        }
        _persist_validation_context(context_variables=context_variables, result=result)
        return result

    if commands is None:
        commands = ["npm install", "npm run build"]

    try:
        strategy, strategy_reason = resolve_app_validation_strategy(
            requested=validation_strategy,
            context_value=(
                context_variables.get("app_validation_strategy")
                if context_variables is not None and hasattr(context_variables, "get")
                else None
            ),
        )
    except Exception as exc:
        result = {
            **_base_result(strategy="skip", status="failed"),
            "errors": [str(exc)],
        }
        _persist_validation_context(context_variables=context_variables, result=result)
        return result

    if strategy == "skip":
        result = _base_result(strategy="skip", status="skipped")
        result["strategy_reason"] = strategy_reason
        result["warnings"].append(f"App validation did not execute: {strategy_reason}.")
        _persist_validation_context(context_variables=context_variables, result=result)
        return result

    # e2b and docker both route through the SandboxPort abstraction
    staged_files: dict[str, str | bytes] = dict(resolved_files)
    if runtime_binary_assets:
        if set(runtime_binary_assets) & set(resolved_files) or any(
            not isinstance(content, bytes) for content in runtime_binary_assets.values()
        ):
            raise ValueError("Build binary assets must be bytes and cannot overlap text source")
        staged_files.update(runtime_binary_assets)
        app_runtime_smoke._generated_source_digests(staged_files)
    result = await _run_sandbox_validation(
        strategy=strategy,
        resolved_files=staged_files,
        commands=list(commands),
        start_dev_server=bool(start_dev_server),
        timeout_seconds=timeout_seconds,
        session_metadata={
            "purpose": "app_validation",
            **({"app_id": str(app_id)} if app_id else {}),
            **({"chat_id": str(chat_id)} if chat_id else {}),
        },
    )
    result["strategy_reason"] = strategy_reason
    _persist_validation_context(context_variables=context_variables, result=result)
    return result


def _context_has_agent_backend(context_variables: Any | None) -> bool:
    if context_variables is None or not hasattr(context_variables, "get"):
        return False
    for key in (
        "agent_websocket_url",
        "agent_api_url",
        "agent_repo_url",
        "available_agents",
        "available_tools",
    ):
        try:
            value = detach(context_variables.get(key))
        except Exception:
            value = None
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, (list, dict)) and value:
            return True
    return False


_FAILURE_MESSAGE_ERROR_LIMIT = 10
_FAILURE_MESSAGE_ERROR_CHARS = 300


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def validation_files_digest(files: dict[str, str]) -> str:
    """Identity of the materialized files that reached the validation boundary."""
    return _digest(files)


def _host_temp_paths() -> re.Pattern[str]:
    """Match paths under this host's temp directory, in either separator style."""
    roots = {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}
    forms = {
        form.rstrip("\\/")
        for root in roots
        for form in (root, root.replace("\\", "/"), root.replace("/", "\\"))
    }
    alternation = "|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True) if form)
    return re.compile(rf"(?:{alternation})(?:[\\/][^\s'\"<>|]*)?", re.IGNORECASE if os.name == "nt" else 0)


def _scrubbed_error(error: Any) -> str:
    """One line, with this host's temp paths removed: per-run noise, not app content."""
    return " ".join(_host_temp_paths().sub("<temp>", _strip_ansi(str(error))).split())


def _readable_error(error: Any) -> str:
    text = _scrubbed_error(error)
    if len(text) <= _FAILURE_MESSAGE_ERROR_CHARS:
        return text
    return text[: _FAILURE_MESSAGE_ERROR_CHARS - 3].rstrip() + "..."


def _blocking_errors(acceptance: dict[str, Any], validation: dict[str, Any] | None) -> list[str]:
    """Keep the original cause alongside ownership and validation diagnostics."""
    repair = (validation or {}).get("bundle_repair") or acceptance.get("bundle_repair") or {}
    diagnostics = repair.get("diagnostics") or []
    errors = [acceptance["error"]] if acceptance.get("error") else []
    errors.extend(item.get("error") for item in diagnostics if isinstance(item, dict))
    if not any(errors):
        errors = list((validation or {}).get("errors") or [])
    if not any(errors):
        errors = [
            f"{item['id']}: {item['reason']}"
            for item in acceptance.get("skipped_checks", [])
        ]
    if not any(errors) and (validation or {}).get("validation_status") in {"pending", "skipped"}:
        errors = ["Required build validation did not complete."]
    return list(dict.fromkeys(_readable_error(error) for error in errors if error))


def _build_failure_message(
    errors: list[str], *, no_progress: bool, infrastructure: bool, unverified: bool,
) -> str:
    if infrastructure:
        headline = (
            "The app build is unverified: the validation environment was unavailable. "
            "Restore the validation environment and run validation again before "
            "exporting or promoting this app."
        )
        label = "Validation environment errors:"
    elif unverified:
        headline = (
            "The app build is unverified: required validation did not complete. "
            "Run the required validation before exporting or promoting this app."
        )
        label = "Incomplete validation:"
    else:
        headline = (
            "The app build cannot continue: validation ran again on an unchanged bundle "
            "and failed the same way."
            if no_progress
            else "The app build cannot continue: the available automatic repair steps could not resolve the validation errors."
        )
        label = "Blocking errors:"
    if not errors:
        return headline
    shown = errors[:_FAILURE_MESSAGE_ERROR_LIMIT]
    lines = [headline, label, *(f"- {error}" for error in shown)]
    if len(errors) > len(shown):
        lines.append(f"- and {len(errors) - len(shown)} more")
    return "\n".join(lines)


def _diagnostic_id(value: Any) -> str | None:
    """Correlate generated identifiers without logging their potentially private text."""
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


def _task_failure_diagnostic(task_id: Any, failure: Any) -> dict[str, Any] | None:
    if not isinstance(failure, dict):
        return None
    kinds = {"output_rejected", "dependency_blocked", "execution_failed", "interrupted"}
    kind = failure.get("failure_kind")
    kind = kind if isinstance(kind, str) and kind in kinds else "unknown"
    error = failure.get("error")[:4096] if isinstance(failure.get("error"), str) else ""
    attempts = failure.get("attempts")
    attempts = attempts if type(attempts) is int and 0 <= attempts <= 1000 else None
    diagnostic: dict[str, Any] = {
        "task_id_hash": _diagnostic_id(task_id),
        "worker_id_hash": _diagnostic_id(failure.get("worker_agent")),
        "failure_kind": kind,
        "attempts": attempts,
    }
    blocked_by = failure.get("blocked_by")
    if isinstance(blocked_by, list):
        diagnostic["blocked_by_hashes"] = [
            digest for item in blocked_by[:32] if (digest := _diagnostic_id(item)) is not None
        ]
        diagnostic["blocked_by_count"] = len(blocked_by)
    if "request schemas (input_schema) cannot be nullable" in error:
        diagnostic.update(reason="nullable_request_property", location="input_schema")
    elif "does not admit the observer default" in error:
        diagnostic.update(reason="missing_read_fixture", location="module_contract.fixtures_yaml")
    elif kind == "dependency_blocked":
        diagnostic["reason"] = "dependency_failed"
    else:
        diagnostic["reason"] = "unclassified"
    # Provider exception text may include request data. Extract only a numeric
    # status when the failure identifies an HTTP/provider error.
    status = re.search(
        r"\b(?:HTTP\s+(?:status|error)\s*[:=]?\s*|(?:ClientError|ServerError)\s*[:=]\s*)"
        r"(400|401|403|404|408|429|5\d\d)\b",
        error, re.IGNORECASE,
    )
    if status:
        diagnostic["provider_status"] = int(status.group(1))
    return diagnostic


def _log_validation_outcome(
    context_variables: Any | None, *, passed: bool, ends_run: bool,
    recovery_requested: bool, repair_selected: bool, acceptance: dict[str, Any],
    validation: dict[str, Any] | None,
) -> None:
    """Emit bounded diagnostics without raw model output, errors, or prompts."""
    batch = _context_get(context_variables, "app_task_batch_results", {})
    failed = batch.get("_failed", {}) if isinstance(batch, dict) else {}
    failed = failed if isinstance(failed, dict) else {}
    meta = batch.get("_meta", {}) if isinstance(batch, dict) else {}
    history = meta.get("failure_history", {}) if isinstance(meta, dict) else {}
    history = history if isinstance(history, dict) else {}
    tasks = []
    for task_id, failure in islice(failed.items(), 32):
        diagnostic = _task_failure_diagnostic(task_id, failure)
        if diagnostic is None:
            continue
        earlier = history.get(task_id, [])
        if isinstance(earlier, list) and diagnostic["attempts"] is not None:
            prior = []
            for item in earlier[:8]:
                previous = _task_failure_diagnostic(task_id, item)
                if previous is not None and previous["attempts"] is not None and previous["attempts"] < diagnostic["attempts"]:
                    prior.append(previous)
            if prior:
                diagnostic["previous_attempts"] = prior
        tasks.append(diagnostic)
    outcome = "passed" if passed else (
        "failed" if ends_run else "recovery_requested" if recovery_requested
        else "repair_selected" if repair_selected else "pending"
    )
    evidence = acceptance.get("validation_evidence")
    known_gates = {
        "assembly", "planned_completeness", "schema_quality", "bundle_scan", "agent_backend",
        "module_wiring", "module_implementation", "module_runtime_quality", "functional_completeness",
        "workflow_integration", "app_runtime_load", "app_runtime_load_worker", "app_runtime_smoke",
    }
    def gate_names(key: str) -> list[str]:
        names = evidence.get(key, []) if isinstance(evidence, dict) else []
        return sorted({name for name in names[:64] if isinstance(name, str) and name in known_gates}) if isinstance(names, list) else []

    acceptance_status = acceptance.get("status")
    acceptance_status = acceptance_status if isinstance(acceptance_status, str) and acceptance_status in {"passed", "failed", "pending", "skipped"} else None
    status = (validation or {}).get("validation_status")
    status = status if isinstance(status, str) and status in {"passed", "failed", "pending", "skipped"} else None
    infrastructure = (True if acceptance.get(INFRASTRUCTURE_FAILURE) is True
                      else (validation or {}).get(INFRASTRUCTURE_FAILURE))
    infrastructure = infrastructure if type(infrastructure) is bool else None
    report = {
        "stage": "app_validation",
        "unverified_smoke_checks": sorted({
            item["check"] for item in (acceptance.get("app_runtime_smoke") or {}).get("failed_tests", [])
            if item.get("check") in _UNVERIFIED_SMOKE_CHECKS
        }),
        "chat_id_hash": _diagnostic_id(_context_get(context_variables, "chat_id")),
        "outcome": outcome,
        "failed_task_count": len(failed),
        "acceptance_status": acceptance_status,
        "failed_gates": gate_names("failed"),
        "skipped_gates": gate_names("skipped"),
        "validation_status": status,
        "infrastructure_failure": infrastructure,
        "tasks": tasks,
    }
    logger.log(
        logging.INFO if passed else logging.WARNING,
        "APP_GENERATOR_VALIDATION %s", json.dumps(report, sort_keys=True, separators=(",", ":")),
    )


def _record_validation_outcome(
    context_variables: Any | None,
    *,
    files: dict[str, str],
    acceptance: dict[str, Any],
    validation: dict[str, Any] | None,
    passed: bool,
) -> None:
    """Decide whether the run can still progress after this validation.

    A failed validation of the same bundle with the same outcome as the one
    before it cannot change on its own, and a blocked repair has no owner left
    to act. When this outcome ends the run, the gate also writes the message
    that names the blocking errors; otherwise it clears it.
    """
    repair = (validation or {}).get("bundle_repair") or acceptance.get("bundle_repair") or {}
    recovery_request = acceptance.get("task_recovery_request")
    fingerprint = {
        "bundle": validation_files_digest(files),
        "outcome": _digest({
            "status": acceptance.get("status"),
            "evidence": acceptance.get("validation_evidence"),
            "validation_status": (validation or {}).get("validation_status"),
            "validation_errors": sorted(_scrubbed_error(error) for error in (validation or {}).get("errors") or []),
            "repair": {
                **{key: repair.get(key) for key in ("status", "target_agent", "attempt", "no_progress")},
                "errors": [_scrubbed_error(error) for error in repair.get("errors") or []],
            },
            "recovery_request": (recovery_request or {}).get("request_id"),
        }),
    }
    no_progress = not passed and _context_get(context_variables, "app_validation_fingerprint") == fingerprint
    _context_set(context_variables, "app_validation_fingerprint", fingerprint)
    _context_set(context_variables, "app_validation_no_progress", no_progress)
    # Recovery and a selected repair change the bundle before the next check,
    # so only an outcome with neither ends the run (transition_graph.yaml).
    unverified = not passed and (
        acceptance.get("status") == "pending"
        or _smoke_has_check(acceptance.get("app_runtime_smoke") or {}, _UNVERIFIED_SMOKE_CHECKS)
        or (acceptance.get("passed") is True and (validation or {}).get("validation_status") in {"pending", "skipped"})
    )
    infrastructure = not passed and bool(
        acceptance.get(INFRASTRUCTURE_FAILURE) or (validation or {}).get(INFRASTRUCTURE_FAILURE)
    )
    ends_run = not passed and repair.get("target_agent") is None and recovery_request is None
    _context_set(context_variables, "app_validation_ends_run", ends_run)
    _context_set(
        context_variables,
        "app_build_failure_message",
        _build_failure_message(
            _blocking_errors(acceptance, validation),
            no_progress=no_progress,
            infrastructure=infrastructure,
            unverified=unverified,
        )
        if ends_run
        else None,
    )
    try:
        _log_validation_outcome(
            context_variables, passed=passed, ends_run=ends_run,
            recovery_requested=recovery_request is not None,
            repair_selected=repair.get("target_agent") is not None,
            acceptance=acceptance, validation=validation,
        )
    except Exception:
        # Diagnostics must never replace the validation result or leak a payload
        # through an exception raised while preparing or emitting the record.
        try:
            logger.warning("APP_GENERATOR_VALIDATION diagnostic_unavailable")
        except Exception:
            pass


async def validate_app_bundle_from_request(
    AppValidationRequest: dict[str, Any],
    agent_message: str | None = None,
    context_variables: Any | None = None,
) -> dict[str, Any]:
    """Auto-run deterministic app validation from AppValidationAgent's request.

    AppValidationAgent should not call validation tools directly. It emits a strict
    request, then this auto tool owns the runtime checks and persists the resulting
    gate fields into context_variables for routing.
    """

    if _context_get(context_variables, "app_assembly_status") == "failed":
        active_repair = (_context_get(context_variables, "bundle_repair_result", {}) or {}).get("active") or {}
        if active_repair.get("status") == "responded":
            # A bounded, admitted repair changes assembly inputs. Recompile its
            # overlay before any gate can inspect the retained previous bundle.
            from .assemble_app_tasks import assemble_app_tasks

            await assemble_app_tasks(context_variables=context_variables)
    assembly_failure = _assembly_failure(context_variables, prepare_recovery=True)
    if assembly_failure is not None:
        _record_validation_outcome(
            context_variables,
            files=_context_get(context_variables, "generated_files", {}) or {},
            acceptance=assembly_failure,
            validation=None,
            passed=False,
        )
        return assembly_failure

    request = AppValidationRequest if isinstance(AppValidationRequest, dict) else {}
    # A repair copy of a pack-composed UI root composes against the bound revision
    # source read from its verified record, never only this process's memory of it.
    revision_baseline = await load_revision_baseline(context_variables)
    if "app.json" in admitted_app_file_map(context_variables, revision_baseline=revision_baseline):
        try:
            await save_auth_scaffold(context_variables, revision_baseline=revision_baseline)
        except (AppAuthContractError, json.JSONDecodeError):
            # Keep invalid artifacts intact for the gate's diagnostics and repair routing.
            pass
        if revision_baseline is None:
            # The scaffold may have saved the first overlay copy of a pack-composed root.
            revision_baseline = await load_revision_baseline(context_variables)
    # Validate one materialized snapshot and commit it after asynchronous checks.
    # The shared bridge can be hydrated by other AG2 packet observers while we await.
    materialized_files = admitted_app_file_map(context_variables, revision_baseline=revision_baseline)
    return await validate_materialized_app_bundle(
        materialized_files, request=request, context_variables=context_variables, agent_message=agent_message,
    )


async def validate_materialized_app_bundle(
    materialized_files: dict[str, str], *, request: dict[str, Any], context_variables: Any,
    agent_message: str | None = None,
) -> dict[str, Any]:
    """Run all Factory validation gates on an already materialized snapshot."""
    commands = request.get("commands")
    if not isinstance(commands, list):
        commands = None
    materialized_overlay = _context_get(context_variables, "code_files", [])
    materialized_deletions = _context_get(context_variables, "deleted_files", [])
    acceptance_result = await run_app_bundle_acceptance_gate(
        files=materialized_files, context_variables=context_variables,
    )
    if acceptance_result["passed"]:
        theme_assets = await read_theme_background_assets(context_variables, materialized_files)
        validation = await validate_app_build(
            files=materialized_files, commands=commands,
            start_dev_server=bool(request.get("start_dev_server", True)),
            timeout_seconds=request.get("timeout_seconds", 120),
            validation_strategy=request.get("validation_strategy"), context_variables=context_variables,
            **({"runtime_binary_assets": theme_assets} if theme_assets else {}),
        )
    else:
        validation = _base_result(strategy="skip", status="pending")
        validation["success"] = False
        validation["strategy_reason"] = "Deterministic acceptance must pass before validation-environment execution."
        _persist_validation_context(context_variables=context_variables, result=validation)
    _context_set(context_variables, "generated_files", materialized_files)
    _context_set(context_variables, "code_files", materialized_overlay)
    _context_set(context_variables, "deleted_files", materialized_deletions)
    agent_integration_result = acceptance_result["agent_backend"]
    wiring_result = acceptance_result["module_wiring"]
    module_implementation_result = acceptance_result["module_implementation"]
    runtime_quality_result = acceptance_result["module_runtime_quality"]
    functional_result = acceptance_result["functional_completeness"]
    workflow_integration_result = acceptance_result["workflow_integration"]
    app_runtime_load_result = acceptance_result["app_runtime_load"]
    runtime_smoke_result = acceptance_result["app_runtime_smoke"]
    bundle_repair = acceptance_result.get("bundle_repair")
    if acceptance_result.get("passed") and validation.get("validation_status") == "failed":
        diagnostics = [
            {"path": item["file"], "error": f"{item['file']}: {item['message']}"}
            for item in validation.get("parsed_errors") or []
            if not validation.get(INFRASTRUCTURE_FAILURE) and isinstance(item, dict) and item.get("file") and item.get("message")
        ]
        if not diagnostics:
            diagnostics = [{"error": _scrubbed_error(error)} for error in validation.get("errors") or []]
        bundle_repair = _prepare_bundle_repair(
            {"passed": False, "diagnostics": diagnostics}, context_variables,
            select_repairs=not validation.get(INFRASTRUCTURE_FAILURE),
        )
        validation["bundle_repair"] = bundle_repair
        _persist_validation_context(context_variables=context_variables, result=validation)
    validation_passed = str(validation.get("validation_status") or "").strip().lower() == "passed"
    combined_passed = bool(validation_passed and acceptance_result.get("passed"))
    _context_set(context_variables, "integration_tests_passed", combined_passed)
    integration_test_result = {
        "bundle_scan": acceptance_result["bundle_scan"],
        "agent_backend": agent_integration_result,
        "module_wiring": wiring_result,
        "module_implementation": module_implementation_result,
        "module_runtime_quality": runtime_quality_result,
        "functional_completeness": functional_result,
        "workflow_integration": workflow_integration_result,
        "app_runtime_load": app_runtime_load_result,
        "app_runtime_load_worker": acceptance_result["app_runtime_load_worker"],
        "app_runtime_smoke": runtime_smoke_result,
        "bundle_repair": bundle_repair,
        "skipped_checks": acceptance_result["skipped_checks"],
        "passed": combined_passed,
    }
    _context_set(context_variables, "integration_test_result", integration_test_result)
    _record_validation_outcome(
        context_variables,
        files=materialized_files,
        acceptance=acceptance_result,
        validation=validation,
        passed=combined_passed,
    )

    return {
        "status": "success" if combined_passed else "failed",
        "message": agent_message or "App validation and integration gates completed.",
        "app_validation_result": validation,
        "app_bundle_acceptance_result": acceptance_result,
        "bundle_scan_result": acceptance_result["bundle_scan"],
        "agent_backend_integration_result": agent_integration_result,
        "wiring_validation_result": wiring_result,
        "module_implementation_validation_result": module_implementation_result,
        "module_runtime_quality_result": runtime_quality_result,
        "generated_app_functional_completeness_result": functional_result,
        "workflow_integration_validation_result": workflow_integration_result,
        "app_runtime_load_result": app_runtime_load_result,
        "app_runtime_load_worker_result": acceptance_result["app_runtime_load_worker"],
        "app_runtime_smoke_result": runtime_smoke_result,
        "bundle_repair": bundle_repair,
        "integration_tests_passed": combined_passed,
    }


__all__ = [
    "_is_safe_build_command",
    "parse_build_errors",
    "run_app_bundle_acceptance_gate",
    "validate_module_implementation_contract",
    "validate_workflow_integration_contract",
    "validate_app_build",
    "validate_app_bundle_from_request",
]

