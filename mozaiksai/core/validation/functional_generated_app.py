from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml

from mozaiksai.core.runtime.app.auth_contract import APP_AUTH_COMPONENTS
from mozaiksai.core.runtime.app.page_schema import PageSchemaValidationError, validate_page_schema
from mozaiksai.core.runtime.app.paths import APP_JOURNEY_CATALOG_PATH, page_schema_sources
from mozaiksai.core.workflow.generator_support.ui_registry_composition import SHELL_ROUTE_COMPONENTS


@dataclass(frozen=True)
class FunctionalGeneratedAppDiagnostic:
    code: str
    message: str
    path: str | None = None
    severity: Literal["error", "warning"] = "error"


_MODULE_ENDPOINT_RE = re.compile(r"^/api/modules/([^/?#]+)/([^/?#]+)$")
_MODULE_ENDPOINT_ANYWHERE_RE = re.compile(r"/api/modules/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
_MODULE_ACTION_CALL_RE = re.compile(
    r"\bmoduleAction\s*\(\s*['\"](?P<module>[A-Za-z0-9_.-]+)['\"]\s*,\s*['\"](?P<action>[A-Za-z0-9_.-]+)['\"]"
)
_REGISTER_COMPONENT_RE = re.compile(
    r"\bregisterComponent\s*\(\s*['\"](?P<name>[A-Za-z_$][\w$.-]*)['\"]"
)
_PLACEHOLDER_RE = re.compile(
    r"\bNotImplementedError\b|\b[A-Z0-9_]*NOT_IMPLEMENTED[A-Z0-9_]*\b|\bstatus_code\s*=\s*501\b|\bHTTP_501_",
    re.IGNORECASE,
)

# The shell's routable core pages (shared with UI registry composition), the platform portal pages and the
# auth pages: a route may target one without a ui/index.js registration.
_BUILT_IN_ROUTE_COMPONENTS = SHELL_ROUTE_COMPONENTS | {"DashboardPortalPage", "AdminPortal"} | APP_AUTH_COMPONENTS


def _javascript_lexical_view(source: str) -> tuple[str, frozenset[int]]:
    """Blank JS comments and identify offsets that are executable code."""
    out: list[str] = []
    code_offsets: set[int] = set()
    index = 0
    contexts: list[dict[str, Any]] = [{"kind": "code", "template_depth": None}]
    while index < len(source):
        char = source[index]
        following = source[index + 1] if index + 1 < len(source) else ""
        context = contexts[-1]
        kind = context["kind"]
        if kind == "string":
            out.append(char)
            if char == "\\" and index + 1 < len(source):
                index += 1
                out.append(source[index])
            elif char == context["quote"]:
                contexts.pop()
            index += 1
            continue
        if kind == "template":
            out.append(char)
            if char == "\\" and index + 1 < len(source):
                index += 1
                out.append(source[index])
            elif char == "`":
                contexts.pop()
            elif char == "$" and following == "{":
                index += 1
                out.append(source[index])
                contexts.append({"kind": "code", "template_depth": 1})
            index += 1
            continue
        code_offsets.add(index)
        if char == "/" and following == "/":
            out.extend((" ", " "))
            index += 2
            while index < len(source) and source[index] not in {"\r", "\n"}:
                out.append(" ")
                index += 1
            continue
        if char == "/" and following == "*":
            out.extend((" ", " "))
            index += 2
            while index < len(source):
                char = source[index]
                following = source[index + 1] if index + 1 < len(source) else ""
                if char == "*" and following == "/":
                    out.extend((" ", " "))
                    index += 2
                    break
                out.append(char if char in {"\r", "\n"} else " ")
                index += 1
            continue
        if char in {"'", '"'}:
            out.append(char)
            contexts.append({"kind": "string", "quote": char})
            index += 1
            continue
        if char == "`":
            out.append(char)
            contexts.append({"kind": "template"})
            index += 1
            continue
        template_depth = context["template_depth"]
        if template_depth is not None:
            if char == "{":
                context["template_depth"] = template_depth + 1
            elif char == "}":
                context["template_depth"] = template_depth - 1
                if context["template_depth"] == 0:
                    contexts.pop()
        out.append(char)
        index += 1
    return "".join(out), frozenset(code_offsets)


def _safe_path(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    normalized = raw.replace("\\", "/").strip()
    try:
        path = PurePosixPath(normalized)
    except Exception:
        return ""
    if path.is_absolute() or any(part == ".." for part in path.parts):
        return ""
    return str(path)


def _safe_files(files: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_path, content in (files or {}).items():
        path = _safe_path(raw_path)
        if path:
            out[path] = str(content)
    return out


def _diag(
    code: str,
    message: str,
    *,
    path: str | None = None,
    severity: Literal["error", "warning"] = "error",
) -> FunctionalGeneratedAppDiagnostic:
    return FunctionalGeneratedAppDiagnostic(code=code, message=message, path=path, severity=severity)


def _load_json(path: str, content: str, diagnostics: list[FunctionalGeneratedAppDiagnostic]) -> Any:
    try:
        return json.loads(content)
    except Exception as exc:
        diagnostics.append(_diag("INVALID_JSON", f"{path} must be valid JSON: {exc}", path=path))
        return None


def _load_yaml(path: str, content: str, diagnostics: list[FunctionalGeneratedAppDiagnostic]) -> Any:
    try:
        return yaml.safe_load(content) or {}
    except Exception as exc:
        diagnostics.append(_diag("INVALID_YAML", f"{path} must be valid YAML: {exc}", path=path))
        return None


def _validate_result_writes(files: dict[str, str], diagnostics: list[FunctionalGeneratedAppDiagnostic]) -> None:
    from mozaiksai.core.runtime.app.module_loader import (
        ModuleDefinition,
        ModuleEventsManifest,
        ModuleReactionsManifest,
        validate_module_result_writes,
    )

    for path, content in files.items():
        parts = PurePosixPath(path).parts
        if len(parts) != 4 or parts[0] != "modules" or parts[2:] != ("contracts", "reactions.yaml"):
            continue
        raw = _load_yaml(path, content, diagnostics)
        rows = raw.get("reactions") if isinstance(raw, dict) else None
        if not isinstance(rows, list) or not any(
            isinstance(r, dict) and isinstance(r.get("target"), dict) and r["target"].get("result_write") is not None
            for r in rows
        ):
            continue
        module_dir = f"modules/{parts[1]}"
        try:
            definition = ModuleDefinition.model_validate(yaml.safe_load(files.get(f"{module_dir}/module.yaml", "")))
            if definition.name != parts[1]:
                raise ValueError("module.id must match its folder")
            events = ModuleEventsManifest.model_validate(yaml.safe_load(files.get(f"{module_dir}/contracts/events.yaml", "")))
            reactions = ModuleReactionsManifest.model_validate(raw)
            contract = json.loads(files.get("data/contract.json", "null"))
            if not isinstance(contract, dict):
                raise ValueError("result_write requires data/contract.json")
            validate_module_result_writes(definition, reactions, events, contract)
        except (ValueError, yaml.YAMLError) as exc:
            diagnostics.append(_diag("INVALID_RESULT_WRITE", str(exc), path=path))


def _module_action_registry(
    files: dict[str, str],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> dict[str, dict[str, Any]]:
    actions: dict[str, dict[str, Any]] = {}
    for path, content in sorted(files.items()):
        parts = PurePosixPath(path).parts
        if len(parts) != 3 or parts[0] != "modules" or parts[2] != "module.yaml":
            continue
        parsed = _load_yaml(path, content, diagnostics)
        if not isinstance(parsed, dict):
            continue
        module_block = parsed.get("module") if isinstance(parsed.get("module"), dict) else parsed
        module_id = str(module_block.get("id") if isinstance(module_block, dict) else "").strip() or parts[1]
        handler = str(module_block.get("handler") if isinstance(module_block, dict) else "").strip()
        if not module_id:
            diagnostics.append(_diag("MISSING_MODULE_ID", f"{path} must declare module.id.", path=path))
            continue
        for index, action in enumerate(parsed.get("actions") or []):
            if not isinstance(action, dict):
                diagnostics.append(
                    _diag("INVALID_MODULE_ACTION", f"{path} actions[{index}] must be an object.", path=path)
                )
                continue
            action_id = str(action.get("id") or "").strip()
            if not action_id:
                diagnostics.append(
                    _diag("MISSING_MODULE_ACTION_ID", f"{path} actions[{index}] must declare id.", path=path)
                )
                continue
            actions[f"{module_id}/{action_id}"] = {
                "module_id": module_id,
                "action_id": action_id,
                "handler": handler,
                "handler_method": str(action.get("handler_method") or "").strip(),
                "module_yaml": path,
            }
    return actions


def _validate_collection_writes(files: dict[str, str], diagnostics: list[FunctionalGeneratedAppDiagnostic]) -> None:
    from mozaiksai.core.runtime.app.module_loader import (
        ModuleDefinition,
        validate_collection_write_actions,
    )
    from mozaiksai.core.runtime.persistence.collection_writes import canonical_write_fields
    from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections

    path = "data/contract.json"
    if path not in files:
        return
    try:
        contract = json.loads(files[path])
        if not isinstance(contract, dict):
            return
        owners = {owner for owner, _, collection in iter_data_contract_collections(contract, require_complete_ownership=False)
                  if canonical_write_fields(collection) is not None}
        for owner in sorted(owners):
            path = f"modules/{owner}/module.yaml"
            if path not in files:
                raise ValueError(f"Collection writes require their owning module {owner!r}")
            definition = ModuleDefinition.model_validate(yaml.safe_load(files[path]))
            if definition.name != owner:
                raise ValueError("module.id must match the collection owner")
            validate_collection_write_actions(definition, contract)
    except (ValueError, yaml.YAMLError) as exc:
        diagnostics.append(_diag("INVALID_COLLECTION_WRITES", str(exc), path=path))


def _validate_action_handlers(
    files: dict[str, str],
    actions: dict[str, dict[str, Any]],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> None:
    parsed_handlers: dict[str, ast.Module] = {}

    def parse_backend(path: str) -> ast.Module | None:
        tree = parsed_handlers.get(path)
        if tree is not None:
            return tree
        if path not in files:
            return None
        try:
            tree = ast.parse(files[path])
            parsed_handlers[path] = tree
            return tree
        except SyntaxError as exc:
            diagnostics.append(_diag("INVALID_PYTHON", f"{path} must parse as Python: {exc}", path=path))
            return None

    def class_methods(module_id: str, class_name: str, *, seen: set[str] | None = None) -> set[str] | None:
        seen = seen or set()
        if class_name in seen:
            return set()
        seen.add(class_name)
        methods: set[str] = set()
        class_node: ast.ClassDef | None = None
        for path in sorted(files):
            if not path.startswith(f"modules/{module_id}/backend/") or not path.endswith(".py"):
                continue
            tree = parse_backend(path)
            if tree is None:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name == class_name:
                    class_node = node
                    break
            if class_node is not None:
                break
        if class_node is None:
            return None
        methods.update(
            node.name
            for node in class_node.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
        for base in class_node.bases:
            base_name = ""
            if isinstance(base, ast.Name):
                base_name = base.id
            elif isinstance(base, ast.Attribute):
                base_name = base.attr
            if not base_name:
                continue
            inherited = class_methods(module_id, base_name, seen=seen)
            if inherited:
                methods.update(inherited)
        return methods

    for action in actions.values():
        handler = action["handler"]
        module_id = action["module_id"]
        action_id = action["action_id"]
        handler_method = action["handler_method"]
        module_yaml = action["module_yaml"]
        if not handler or ":" not in handler:
            diagnostics.append(
                _diag(
                    "MISSING_MODULE_HANDLER",
                    f"{module_yaml} action {action_id!r} cannot resolve because module.handler is missing or invalid.",
                    path=module_yaml,
                )
            )
            continue
        if not handler_method:
            diagnostics.append(
                _diag(
                    "MISSING_MODULE_HANDLER_METHOD",
                    f"{module_yaml} action {action_id!r} must declare handler_method.",
                    path=module_yaml,
                )
            )
            continue
        handler_module, class_name = [part.strip() for part in handler.split(":", 1)]
        handler_path = f"modules/{module_id}/{handler_module.replace('.', '/')}.py"
        if handler_path not in files:
            diagnostics.append(
                _diag(
                    "MISSING_MODULE_HANDLER",
                    f"{module_yaml} action {action_id!r} declares handler {handler!r}, but {handler_path} is missing.",
                    path=handler_path,
                )
            )
            continue
        methods = class_methods(module_id, class_name)
        if methods is None:
            diagnostics.append(
                _diag(
                    "MISSING_MODULE_HANDLER",
                    f"{handler_path} does not define handler class {class_name!r}.",
                    path=handler_path,
                )
            )
            continue
        if handler_method not in methods:
            diagnostics.append(
                _diag(
                    "MISSING_MODULE_ACTION",
                    (
                        f"{module_yaml} action {action_id!r} declares handler_method "
                        f"{handler_method!r}, but {handler_path} class {class_name!r} does not implement it."
                    ),
                    path=handler_path,
                )
            )


def module_handler_diagnostics(files: dict[str, str], module_id: str) -> list[FunctionalGeneratedAppDiagnostic]:
    """Check the implemented handlers against the effective manifest for this module."""
    manifest = f"modules/{module_id}/module.yaml"
    if manifest not in files:
        raise ValueError(f"Missing module contract for handler validation: {manifest}")
    diagnostics: list[FunctionalGeneratedAppDiagnostic] = []
    actions = _module_action_registry({manifest: files[manifest]}, diagnostics)
    _validate_action_handlers(files, actions, diagnostics)
    return diagnostics


def _route_manifest_pages(
    files: dict[str, str],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> list[dict[str, Any]]:
    content = files.get("ui/route_manifest.json")
    if content is None:
        return []
    parsed = _load_json("ui/route_manifest.json", content, diagnostics)
    if not isinstance(parsed, dict):
        return []
    pages = parsed.get("pages")
    if not isinstance(pages, list):
        diagnostics.append(
            _diag("INVALID_ROUTE_MANIFEST", "ui/route_manifest.json pages must be a list.", path="ui/route_manifest.json")
        )
        return []
    return [page for page in pages if isinstance(page, dict)]


def _page_schema_index(
    files: dict[str, str],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> set[str]:
    schemas: set[str] = set()
    for path, content in sorted(files.items()):
        pure = PurePosixPath(path)
        if len(pure.parts) < 3 or pure.parts[:2] != ("ui", "pages"):
            continue
        if pure.suffix.lower() not in {".yaml", ".yml", ".json"}:
            continue
        if "custom" in pure.parts:
            continue
        schemas.add(pure.stem)
        parsed = _load_yaml(path, content, diagnostics) if pure.suffix.lower() in {".yaml", ".yml"} else _load_json(path, content, diagnostics)
        if isinstance(parsed, dict):
            for key in ("id", "name", "page_id", "pageId"):
                value = str(parsed.get(key) or "").strip()
                if value:
                    schemas.add(value)
                    schemas.add(value.lower().replace(" ", "_").replace("-", "_"))
    return schemas


def _registered_components(files: dict[str, str]) -> set[str]:
    registered: set[str] = set()
    for path, content in files.items():
        if path in {"index.js", "index.jsx", "ui/index.js"} or path.endswith("/index.js") or path.endswith("/index.jsx"):
            registered.update(match.group("name") for match in _REGISTER_COMPONENT_RE.finditer(content))
    return registered


def _validate_journey_routes(
    files: dict[str, str],
    pages: list[dict[str, Any]],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> None:
    path = APP_JOURNEY_CATALOG_PATH
    content = files.get(path)
    if content is None:
        return
    from mozaiksai.core.app_context.journeys import AppJourneyCatalog

    try:
        catalog = AppJourneyCatalog.from_document(content)
    except ValueError:
        diagnostics.append(_diag("INVALID_JOURNEY_CATALOG", "Invalid app journey declaration.", path=path))
        return
    routes = {
        route for page in pages
        if isinstance(route := page.get("path") or page.get("route"), str)
    }
    # The shell also mounts schema pages without explicit manifest entries.
    if any(row.start_route and row.start_route not in routes for row in catalog.journeys):
        for name, paths in page_schema_sources(files).items():
            if len(paths) != 1:
                continue
            filename = paths[0]
            data = _load_yaml(filename, files[filename], diagnostics)
            if isinstance(data, dict):
                try:
                    routes.add(validate_page_schema(data, expected_name=name).route)
                except PageSchemaValidationError:
                    continue
    for journey in catalog.journeys:
        if journey.start_route and journey.start_route not in routes:
            diagnostics.append(_diag(
                "MISSING_JOURNEY_ROUTE",
                f"Journey {journey.journey_id!r} start route {journey.start_route!r} is absent from the route manifest and schema pages.",
                path=path,
            ))


def _validate_routes(
    files: dict[str, str],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
    inherited_components: frozenset[str] = frozenset(),
) -> None:
    pages = _route_manifest_pages(files, diagnostics)
    _validate_journey_routes(files, pages, diagnostics)
    if not pages:
        return
    schemas = _page_schema_index(files, diagnostics)
    registered = _registered_components(files) | inherited_components
    custom_files = {
        PurePosixPath(path).stem
        for path in files
        if path.startswith("ui/pages/custom/") and PurePosixPath(path).suffix.lower() in {".js", ".jsx", ".ts", ".tsx"}
    }
    for index, page in enumerate(pages):
        path = str(page.get("path") or page.get("route") or "").strip()
        component = str(page.get("component") or "").strip()
        route_label = f"ui/route_manifest.json pages[{index}]"
        if not path or not path.startswith("/"):
            diagnostics.append(
                _diag("INVALID_ROUTE", f"{route_label} must declare an app-relative path.", path="ui/route_manifest.json")
            )
        if not component:
            diagnostics.append(
                _diag("MISSING_ROUTE_COMPONENT", f"{route_label} path {path!r} must declare component.", path="ui/route_manifest.json")
            )
            continue
        if component == "SchemaPage":
            schema = str(page.get("schema") or page.get("page") or page.get("name") or "").strip()
            if not schema:
                diagnostics.append(
                    _diag(
                        "MISSING_SCHEMA_PAGE",
                        f"{route_label} path {path!r} uses SchemaPage but does not declare schema.",
                        path="ui/route_manifest.json",
                    )
                )
                continue
            normalized = schema.lower().replace(" ", "_").replace("-", "_")
            if schema not in schemas and normalized not in schemas:
                diagnostics.append(
                    _diag(
                        "MISSING_SCHEMA_PAGE",
                        f"{route_label} path {path!r} uses SchemaPage schema {schema!r}, but no matching ui/pages schema file exists.",
                        path="ui/route_manifest.json",
                    )
                )
            continue
        if component in _BUILT_IN_ROUTE_COMPONENTS or component in inherited_components:
            continue
        if component not in registered:
            diagnostics.append(
                _diag(
                    "MISSING_ROUTE_COMPONENT",
                    f"{route_label} path {path!r} references component {component!r}, but ui/index.js does not register it.",
                    path="ui/route_manifest.json",
                )
            )
        elif component not in custom_files and not any(
            re.search(rf"\b{re.escape(component)}\b", content)
            for route_path, content in files.items()
            if route_path == "ui/index.js" or route_path.endswith("/index.js") or route_path.endswith("/index.jsx")
        ):
            diagnostics.append(
                _diag(
                    "MISSING_ROUTE_COMPONENT",
                    f"{route_label} path {path!r} registers component {component!r}, but no generated component source is evident.",
                    path="ui/route_manifest.json",
                )
            )


def _walk_values(value: Any) -> list[Any]:
    out: list[Any] = []
    if isinstance(value, dict):
        for child in value.values():
            out.extend(_walk_values(child))
    elif isinstance(value, list):
        for child in value:
            out.extend(_walk_values(child))
    else:
        out.append(value)
    return out


def _walk_dicts(value: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(value, dict):
        out.append(value)
        for child in value.values():
            out.extend(_walk_dicts(child))
    elif isinstance(value, list):
        for child in value:
            out.extend(_walk_dicts(child))
    return out


def _collect_module_refs(
    files: dict[str, str],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> list[tuple[str, str, str, str]]:
    refs: list[tuple[str, str, str, str]] = []
    for path, content in sorted(files.items()):
        pure = PurePosixPath(path)
        if pure.suffix.lower() in {".yaml", ".yml", ".json"}:
            if path.endswith("module.yaml"):
                continue
            parsed = _load_yaml(path, content, diagnostics) if pure.suffix.lower() in {".yaml", ".yml"} else _load_json(path, content, diagnostics)
            if parsed is None:
                continue
            for item in _walk_dicts(parsed):
                module_id = str(item.get("module_id") or item.get("module") or "").strip()
                action_id = str(item.get("action_id") or item.get("action") or "").strip()
                if module_id and action_id:
                    refs.append((path, module_id, action_id, "module/action reference"))
            for value in _walk_values(parsed):
                if not isinstance(value, str):
                    continue
                parsed_url = urlsplit(value.strip())
                if parsed_url.query or parsed_url.fragment:
                    if value.strip().startswith("/api/modules/"):
                        diagnostics.append(
                            _diag(
                                "INVALID_MODULE_ENDPOINT",
                                f"{path} references module endpoint {value!r} with query string or fragment.",
                                path=path,
                            )
                        )
                    continue
                match = _MODULE_ENDPOINT_RE.match(parsed_url.path)
                if match:
                    refs.append((path, match.group(1), match.group(2), value.strip()))
            continue
        if pure.suffix.lower() in {".js", ".jsx", ".ts", ".tsx"}:
            searchable_content, code_offsets = _javascript_lexical_view(content)
            for match in _MODULE_ACTION_CALL_RE.finditer(searchable_content):
                if match.start() in code_offsets:
                    refs.append((path, match.group("module"), match.group("action"), "moduleAction(...)"))
            for match in _MODULE_ENDPOINT_ANYWHERE_RE.finditer(searchable_content):
                refs.append((path, match.group(1), match.group(2), match.group(0)))
    return refs


def _validate_module_refs(
    actions: dict[str, dict[str, Any]],
    refs: list[tuple[str, str, str, str]],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> None:
    for path, module_id, action_id, source in refs:
        key = f"{module_id}/{action_id}"
        if key not in actions:
            diagnostics.append(
                _diag(
                    "MISSING_MODULE_ACTION",
                    f"{path} references {source!r}, but module action {key!r} is not declared.",
                    path=path,
                )
            )


def _selected_capability_ids(capability_packs: list[dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for pack in capability_packs or []:
        if not isinstance(pack, dict):
            continue
        for key in ("id", "capability_pack_id", "pack_id", "capability_id", "module_id"):
            value = str(pack.get(key) or "").strip()
            if value:
                ids.add(value)
    return ids


def _validate_mozaikspay_facade(
    files: dict[str, str],
    actions: dict[str, dict[str, Any]],
    capability_packs: list[dict[str, Any]],
    diagnostics: list[FunctionalGeneratedAppDiagnostic],
) -> None:
    selected = _selected_capability_ids(capability_packs)
    if "mozaikspay" not in selected:
        return
    required_files = {
        "services/integrations/mozaikspay_client.py": "generated MozaiksPay-compatible client",
        "modules/billing_portal/module.yaml": "app-owned billing_portal facade module",
    }
    for path, label in required_files.items():
        if path not in files:
            diagnostics.append(
                _diag(
                    "CAPABILITY_FACADE_MISSING",
                    f"mozaikspay capability requires {label} at {path}.",
                    path=path,
                )
            )
    for action_id in ("list_plans", "get_subscription_status", "open_billing_portal"):
        if f"billing_portal/{action_id}" not in actions:
            diagnostics.append(
                _diag(
                    "CAPABILITY_FACADE_MISSING",
                    f"mozaikspay capability requires billing_portal action {action_id!r}.",
                    path="modules/billing_portal/module.yaml",
                )
            )


def scan_placeholder_implementations(files: dict[str, str]) -> list[FunctionalGeneratedAppDiagnostic]:
    """Find unfinished implementations in generated app and workflow source."""
    diagnostics: list[FunctionalGeneratedAppDiagnostic] = []
    for path, content in sorted(files.items()):
        pure = PurePosixPath(path)
        if pure.suffix.lower() not in {".py", ".js", ".jsx", ".ts", ".tsx", ".yaml", ".yml"}:
            continue
        if not (
            path.startswith("modules/")
            or path.startswith("services/")
            or path.startswith("ui/pages/")
            or path.startswith("workflows/")
        ):
            continue
        match = _PLACEHOLDER_RE.search(content)
        if match:
            diagnostics.append(
                _diag(
                    "PLACEHOLDER_IMPLEMENTATION",
                    f"{path} contains placeholder/not-implemented marker {match.group(0)!r}.",
                    path=path,
                )
            )
    return diagnostics


def scan_functional_generated_app(
    files: dict[str, str],
    *,
    capability_packs: list[dict[str, Any]] | None = None,
    inherited_components: frozenset[str] = frozenset(),
    check_placeholders: bool = True,
) -> list[FunctionalGeneratedAppDiagnostic]:
    """Validate cross-artifact functional coherence for a canonical app bundle.

    This intentionally stays deterministic and contract-driven. It checks
    canonical manifests and generated source references, but does not attempt to
    understand arbitrary Python or JavaScript control flow.
    """

    safe_files = _safe_files(files)
    diagnostics: list[FunctionalGeneratedAppDiagnostic] = []
    actions = _module_action_registry(safe_files, diagnostics)
    _validate_collection_writes(safe_files, diagnostics)
    _validate_result_writes(safe_files, diagnostics)
    _validate_action_handlers(safe_files, actions, diagnostics)
    _validate_routes(safe_files, diagnostics, inherited_components)
    refs = _collect_module_refs(safe_files, diagnostics)
    _validate_module_refs(actions, refs, diagnostics)
    _validate_mozaikspay_facade(safe_files, actions, capability_packs or [], diagnostics)
    if check_placeholders:
        diagnostics.extend(scan_placeholder_implementations(safe_files))
    return diagnostics


__all__ = [
    "FunctionalGeneratedAppDiagnostic",
    "scan_functional_generated_app",
    "scan_placeholder_implementations",
]
