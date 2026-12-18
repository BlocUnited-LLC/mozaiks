from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from pathlib import PurePosixPath
from typing import Any

import yaml
from jsonschema import Draft7Validator
from jsonschema.exceptions import SchemaError

from mozaiksai.core.runtime.app.module_loader import validate_action_timeout
from mozaiksai.core.runtime.app.provenance import (
    build_default_app_provenance,
    dump_app_provenance_yaml,
)
from mozaiksai.core.runtime.persistence.intent_loader import (
    iter_data_contract_collections,
    validate_complete_data_contract_ownership,
)
from mozaiksai.core.semantics.closed_contract_schema import import_closed_contract_schema

from .module_action_inventory import SHARED_PACK_OUTPUT_PATHS
from .persistence_artifacts import (
    managed_data_owners,
    materialize_data_migrations,
    normalize_data_contract_indexes,
)
from .subscription_data_contract import ensure_subscription_assignment_stores

logger = logging.getLogger(__name__)

_MODULE_CONTRACT_FILENAMES = {
    "admin.yaml",
    "events.yaml",
    "fixtures.yaml",
    "notifications.yaml",
    "profile.yaml",
    "relationships.yaml",
    "reactions.yaml",
    "settings.yaml",
}

_MODULE_CONTRACT_OUTPUT_PATHS = {
    "module_yaml": "module.yaml",
    "events_yaml": "contracts/events.yaml",
    "fixtures_yaml": "contracts/fixtures.yaml",
    "reactions_yaml": "contracts/reactions.yaml",
    "notifications_yaml": "contracts/notifications.yaml",
    "settings_yaml": "contracts/settings.yaml",
    "admin_yaml": "contracts/admin.yaml",
    "profile_yaml": "contracts/profile.yaml",
    "relationships_yaml": "contracts/relationships.yaml",
    "runtime_extensions_yaml": "runtime_extensions.yaml",
}

_AUTH_STRATEGIES_REQUIRING_LOGIN = frozenset({"basic-login", "role-based", "third-party"})
_AUTH_STRATEGIES = frozenset({"public", *_AUTH_STRATEGIES_REQUIRING_LOGIN})


def auth_required_from_strategy(
    value: Any, *, roles: Any = None, field: str = "manifest.auth_strategy"
) -> bool:
    """Validate the generated-app auth taxonomy before deriving authRequired."""
    if value is not None and (not isinstance(value, str) or value not in _AUTH_STRATEGIES):
        raise ValueError(
            f"{field} must be public, basic-login, role-based, third-party, or null"
        )
    auth_required = value in _AUTH_STRATEGIES_REQUIRING_LOGIN
    if not auth_required and roles:
        raise ValueError(f"{field} cannot be public or null when roles are declared")
    if value == "role-based" and not roles:
        raise ValueError(f"{field} requires at least one role for role-based auth")
    return auth_required


def safe_relpath(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    path = raw.replace("\\", "/").strip()
    if not path or path.startswith("/"):
        return None
    pure_path = PurePosixPath(path)
    if pure_path.is_absolute():
        return None
    if any(part == ".." for part in pure_path.parts):
        return None
    return str(pure_path)


def _unwrap_output_envelope(payload: Any) -> Any:
    if not isinstance(payload, dict) or len(payload) != 1:
        return payload
    key, value = next(iter(payload.items()))
    if isinstance(key, str) and key.endswith("Output") and isinstance(value, dict):
        return value
    return payload


def _canonical_generated_path(path: str) -> str:
    pure_path = PurePosixPath(path)
    parts = pure_path.parts
    if (
        len(parts) == 3
        and parts[0] == "modules"
        and parts[2] in _MODULE_CONTRACT_FILENAMES
    ):
        return str(PurePosixPath(parts[0], parts[1], "contracts", parts[2]))
    return str(pure_path)


def _page_file_stem(page: dict[str, Any]) -> str:
    route = str(page.get("route") or "").strip()
    if route and route != "/":
        candidate = route.strip("/").split("/")[-1]
    else:
        candidate = str(page.get("name") or page.get("id") or "page").strip()
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", candidate).strip("_").lower()
    return normalized or "page"


def planned_page_path(page: dict[str, Any]) -> str:
    """Materialized file identity for a page's approved rendering surface."""
    stem = _page_file_stem(page)
    if page.get("ui_surface") == "custom_react_page":
        return f"ui/pages/custom/{stem}.jsx"
    return f"ui/pages/{stem}.yaml"


def page_path_collisions(pages: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Page files that more than one page materializes to, with those pages' routes.

    A page file is named from the last segment of its route, so ``/shifts``
    and ``/manage/shifts`` are the same file (mozaiks#1198 run 50).
    """
    routes: dict[str, list[str]] = {}
    for page in pages:
        routes.setdefault(planned_page_path(page), []).append(str(page.get("route") or page.get("name") or ""))
    return {path: found for path, found in routes.items() if len(found) > 1}


def describe_page_path_collisions(collisions: dict[str, list[str]]) -> str:
    return "; ".join(f"{' and '.join(routes)} both become {path}" for path, routes in sorted(collisions.items()))


def _build_custom_route_manifest_json(custom_route_bundle: dict[str, Any]) -> dict[str, Any]:
    from .page_plan_utils import _normalize_custom_route_bundle

    custom_route_bundle = _normalize_custom_route_bundle(custom_route_bundle)
    return {"pages": list(custom_route_bundle.get("route_manifest") or [])}


def validate_custom_page_files(custom_route_bundle: dict[str, Any]) -> None:
    """Keep authored page files behind the deterministic route/registry owner."""
    routes = custom_route_bundle.get("route_manifest")
    page_files = custom_route_bundle.get("page_files")
    if not isinstance(routes, list) or not routes:
        raise ValueError("custom_route_bundle.route_manifest must be a non-empty list")
    if not isinstance(page_files, list) or not page_files:
        raise ValueError("custom_route_bundle.page_files must be a non-empty list")
    route_by_id = {entry.get("id"): entry for entry in routes if isinstance(entry, dict)}
    file_paths: set[str] = set()
    for index, entry in enumerate(page_files):
        path = f"custom_route_bundle.page_files[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{path} must be an object")
        file_path = entry.get("path")
        if not isinstance(file_path, str) or not file_path.strip():
            raise ValueError(f"{path}.path is required")
        normalized = file_path.replace("\\", "/")
        if safe_relpath(normalized) != normalized or not normalized.startswith("ui/pages/custom/"):
            raise ValueError(
                f"{path}.path must live under ui/pages/custom/: {file_path!r}. "
                "ui/index.js and ui/route_manifest.json are generated from the typed route/page pair; "
                "omit those files from page_files and preserve the approved custom page source and route."
            )
        if PurePosixPath(normalized).suffix != ".jsx":
            raise ValueError(f"{path}.path must end with one of ['.jsx']")
        if normalized in file_paths:
            raise ValueError(f"{path}.path must be unique")
        route_id = entry.get("route_id")
        if route_id not in route_by_id:
            raise ValueError(
                f"{path}.route_id '{route_id}' must reference a declared "
                "custom_route_bundle.route_manifest[*].id so the route path, component key, "
                "custom page file, and ui/index.js registration can be generated together"
            )
        for field in ("component_name", "registry_key", "purpose", "content"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{path}.{field} is required")
        registry_key = entry["registry_key"]
        owning_route = route_by_id[route_id]
        owning_component = owning_route.get("component")
        owning_path = owning_route.get("path")
        if registry_key != owning_component:
            raise ValueError(
                f"{path}.registry_key '{registry_key}' must match route_manifest component "
                f"'{owning_component}' for route path '{owning_path}'. Expected fix: make "
                "route_manifest[*].component, page_files[*].registry_key, and the generated "
                "ui/index.js registerComponent key identical."
            )
        refs = entry.get("contract_refs")
        if refs is not None:
            if not isinstance(refs, list):
                raise ValueError(f"{path}.contract_refs must be a list of strings")
            for ref_index, ref in enumerate(refs):
                if not isinstance(ref, str) or not ref.strip():
                    raise ValueError(f"{path}.contract_refs[{ref_index}] must be a non-empty string")
        file_paths.add(normalized)


def _build_custom_ui_index(custom_route_bundle: dict[str, Any]) -> str:
    validate_custom_page_files(custom_route_bundle)
    page_files = list(custom_route_bundle.get("page_files") or [])

    imports: list[str] = []
    registrations: list[str] = []
    registry_keys: list[str] = []
    for entry in page_files:
        file_path = str(entry["path"]).replace("\\", "/")
        rel_path = file_path[len("ui/") :]
        module_path = "./" + rel_path[:-4] if rel_path.endswith(".jsx") else "./" + rel_path[:-3]
        component_name = entry["component_name"]
        registry_key = entry["registry_key"]
        registry_keys.append(registry_key)
        purpose = str(entry.get("purpose") or "").replace("\\", "\\\\").replace("'", "\\'")
        imports.append(f"import {component_name} from '{module_path}';")
        registrations.append(
            "  registerComponent("
            f"'{registry_key}', {component_name}, "
            "{\n"
            f"    description: '{purpose}',\n"
            "  }\n"
            "  );"
        )

    lines = imports + [
        "",
        "export function register(registerComponent) {",
        "  if (typeof registerComponent !== 'function') return;",
        f"  console.info('[mozaiks/app-ui] Registering custom route components: {', '.join(registry_keys)}');",
        *registrations,
        "}",
        "",
    ]
    return "\n".join(lines)


def _materialize_page_frame_import(source: str) -> str:
    """Supply the public custom-page frame only when JSX is its sole use."""
    if "PageFrame" not in source:
        return source
    from mozaiksai.core.app_context.context_graph import _tree_sitter_parser

    parser = _tree_sitter_parser("javascript")
    if parser is None:
        return source
    raw = source.encode()
    root = parser.parse(raw).root_node
    if root.has_error:
        return source

    # A non-tag occurrence anywhere may bind or reference a different value.
    # Decline ambiguous scopes instead of trying to resolve JavaScript names.
    used = False
    named_imports = None
    pending = [root]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        if node.type == "named_imports":
            module = node.parent.parent.child_by_field_name("source")
            if module and module.text[1:-1] == b"@mozaiks/chat-ui":
                named_imports = node
        if node.type not in {"identifier", "shorthand_property_identifier_pattern", "shorthand_property_identifier"}:
            continue
        if b"\\" in node.text:  # Unicode escapes can spell the same binding.
            return source
        if node.text == b"PageFrame":
            if node.parent.type not in {"jsx_opening_element", "jsx_self_closing_element", "jsx_closing_element"}:
                return source
            used = True
    if not used:
        return source
    if named_imports is not None:
        at = named_imports.start_byte + 1
        return (raw[:at] + b" PageFrame," + raw[at:]).decode()

    # Preserve the hashbang and directive prologue, including 'use client'.
    for statement in root.named_children:
        if statement.type in {"hash_bang_line", "comment"}:
            continue
        if statement.type == "expression_statement" and statement.named_children[0].type == "string":
            continue
        at = statement.start_byte
        newline = b"\r\n" if b"\r\n" in raw else b"\n"
        return (raw[:at] + b"import { PageFrame } from '@mozaiks/chat-ui';" + newline + raw[at:]).decode()
    return source


def _custom_route_bundle_code_files(custom_route_bundle: Any) -> list[dict[str, str]]:
    if not isinstance(custom_route_bundle, dict):
        return []
    files: list[dict[str, str]] = [
        {
            "filename": "ui/route_manifest.json",
            "content": json.dumps(
                _build_custom_route_manifest_json(custom_route_bundle),
                indent=2,
                ensure_ascii=False,
            ),
        },
        {
            "filename": "ui/index.js",
            "content": _build_custom_ui_index(custom_route_bundle),
        },
    ]
    for entry in custom_route_bundle.get("page_files") or []:
        if not isinstance(entry, dict):
            continue
        files.append(
            {
                "filename": str(entry.get("path") or "").replace("\\", "/"),
                "content": _materialize_page_frame_import(entry["content"]),
            }
        )
    return files


def _materialize_app_schema_file_map(
    payload: dict[str, Any],
    *,
    build_timestamp: str | None = None,
) -> dict[str, str]:
    manifest = payload.get("manifest")
    pages = payload.get("pages")
    if "manifest" not in payload or not isinstance(pages, list):
        return {}
    if manifest is not None and not isinstance(manifest, dict):
        raise ValueError("AppSchemaOutput.manifest must be an object or null")

    file_map: dict[str, str] = {}
    # Scoped page workers leave app identity and provenance to their existing owner.
    if manifest is not None:
        default_route = manifest.get("default_route") or "/"
        auth_required = auth_required_from_strategy(
            manifest.get("auth_strategy"), roles=manifest.get("roles")
        )
        app_json = {  # type: ignore[var-annotated]
            "appName": manifest.get("app_name") or manifest.get("name") or "Generated App",
            "startup": {"landing_spot": default_route},
            "targets": {"web": True, "mobile": False},
            "authRequired": auth_required,
            "admins": [],
        }
        for field in ("description", "tagline", "value_proposition"):
            if isinstance(manifest.get(field), str) and manifest[field].strip():
                app_json[field] = manifest[field].strip()
        file_map["app.json"] = json.dumps(app_json, indent=2, ensure_ascii=False)
        file_map["provenance.yaml"] = dump_app_provenance_yaml(
            build_default_app_provenance(
                app_kind="generated",
                created_mode="factory",
                workflow="AppGenerator",
                timestamp=build_timestamp,
            )
        )

    from .page_plan_utils import normalize_page_schema

    for page in pages:
        if not isinstance(page, dict):
            continue
        page = normalize_page_schema(page)
        file_map[f"ui/pages/{_page_file_stem(page)}.yaml"] = yaml.dump(
            page,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )

    optional_json_outputs = {
        "theme_config_patch": "brand/theme_config.json",
        "shell_config": "config/shell.json",
        "asset_manifest": "config/asset_manifest.json",
    }
    for key, path in optional_json_outputs.items():
        value = payload.get(key)
        if isinstance(value, dict):
            file_map[path] = json.dumps(value, indent=2, ensure_ascii=False)

    for entry in _custom_route_bundle_code_files(payload.get("custom_route_bundle")):
        safe = safe_relpath(entry["filename"])
        if safe is None:
            raise ValueError("Custom route file must be an app-relative path")
        file_map[safe] = entry["content"]

    return file_map


def compile_data_contract(
    data_contract: dict[str, Any], *, subscription_contract: dict[str, Any] | None = None,
    context_variables: Any = None,
    pack_data_contracts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile approved design and verified pack collection contributions.

    The factory resolver supplies pack contributions. A contribution may add an
    owner or agree exactly with an already admitted owner; it cannot overwrite
    an app's collection, policies, aliases, or unrelated data contract metadata.
    """
    contract = normalize_data_contract_indexes(data_contract)
    contributed_surfaces = []
    for contribution in pack_data_contracts or []:
        if set(contribution) - {"version", "surfaces", "shared_collections"} or contribution.get("shared_collections"):
            raise ValueError("Pack data contributions must declare module-owned collection surfaces only")
        contribution = normalize_data_contract_indexes(contribution)
        validate_complete_data_contract_ownership(contribution)
        identities = [surface.get("surface_id") for surface in contribution.get("surfaces") or []]
        if len(identities) != len(set(identities)):
            raise ValueError("Pack data contribution has duplicate surface owners")
        for surface in contribution.get("surfaces") or []:
            if surface.get("surface_kind") != "module":
                raise ValueError("Pack data contributions require module owners")
            contributed_surfaces.append(surface)
    surfaces = contract.setdefault("surfaces", [])
    for surface in sorted(contributed_surfaces, key=lambda row: row["surface_id"]):
        existing = [row for row in surfaces if row.get("surface_id") == surface["surface_id"]]
        if existing and (len(existing) != 1 or existing[0] != surface):
            raise ValueError(f"Conflicting pack data contribution for {surface['surface_id']!r}")
        if not existing:
            surfaces.append(deepcopy(surface))
    managed_owners = managed_data_owners(context_variables)
    for surface in contract.get("surfaces") or []:
        if surface.get("surface_id") in managed_owners and surface.get("collections"):
            raise ValueError(f"Managed facade {surface['surface_id']!r} cannot own app collections")
    for collection in contract.get("shared_collections") or []:
        if (collection.get("ownership") or {}).get("surface_id") in managed_owners:
            raise ValueError(f"Managed facade cannot own app collection {collection.get('name')!r}")
    return ensure_subscription_assignment_stores(contract, subscription_contract)


def materialize_data_contract(
    files: dict[str, str], *, data_contract: Any, owned_paths: list[str] | None = None,
    subscription_contract: dict[str, Any] | None = None, context_variables: Any = None,
) -> dict[str, str]:
    """Compile persistence artifacts within the caller's file ownership."""
    files = materialize_data_migrations(files, managed_owners=managed_data_owners(context_variables))
    path = "data/contract.json"
    if owned_paths is not None and path not in owned_paths:
        return files
    if data_contract is None:
        assignment_contract = ensure_subscription_assignment_stores(
            {"version": "1", "surfaces": [], "shared_collections": []}, subscription_contract,
        )
        if assignment_contract.get("aliases"):
            data_contract = assignment_contract
    if data_contract is None:
        if path in files:
            raise ValueError("data/contract.json requires the approved DesignDocs data_contract")
        return files
    if not isinstance(data_contract, dict):
        raise ValueError("The approved DesignDocs data_contract must be an object")
    data_contract = compile_data_contract(
        data_contract, subscription_contract=subscription_contract, context_variables=context_variables,
    )
    validate_complete_data_contract_ownership(data_contract)
    return {**files, path: json.dumps(data_contract, indent=2, ensure_ascii=False)}


def data_contract_requires_auth(data_contract: Any) -> bool:
    """Owned collections require an authenticated app, regardless of model intent."""
    if data_contract is None:
        return False
    return any(
        collection.get("tenancy") in {"per_user", "per_workspace"}
        for _, _, collection in iter_data_contract_collections(data_contract, require_complete_ownership=False)
    )


def app_has_no_sign_in(app_build_plan: Any, data_contract: Any, access_policy: Any = None) -> bool:
    """Whether the approved inputs leave the app without sign-in (app.json.authRequired false).

    Mirrors the auth scaffold's final decision: an auth strategy that needs
    login, an auth_mode, an owned collection or a role in the reviewed access
    policy each give the app sign-in. An empty plan, an invalid strategy or an
    unreadable access policy is never taken as "no sign-in".
    """
    plan = app_build_plan
    if not isinstance(plan, Mapping) or not plan or plan.get("auth_mode") is not None:
        return False
    try:
        if auth_required_from_strategy(
            plan.get("auth_strategy"), roles=plan.get("roles"), field="app_build_plan.auth_strategy",
        ):
            return False
    except ValueError:
        return False
    if access_policy is not None and (not isinstance(access_policy, Mapping) or access_policy.get("roles")):
        return False
    return not data_contract_requires_auth(data_contract)


def materialize_collection_auth(
    files: dict[str, str], *, data_contract: Any = None,
) -> dict[str, str]:
    """Apply ownership-derived auth only when materializing the app manifest."""
    if "app.json" not in files:
        return files
    if data_contract is None and "data/contract.json" in files:
        data_contract = json.loads(files["data/contract.json"])
    if not data_contract_requires_auth(data_contract):
        return files
    manifest = json.loads(files["app.json"])
    if not isinstance(manifest, dict):
        raise ValueError("app.json must be an object")
    if manifest.get("authRequired") is True:
        return files
    manifest["authRequired"] = True
    return {**files, "app.json": json.dumps(manifest, indent=2, ensure_ascii=False)}


def materialize_public_page_auth(
    files: dict[str, str], *, preserved_paths: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Write ``meta.requiresAuth: false`` on the pages of an app without sign-in that leave it out or null.

    A page requires sign-in unless it says otherwise, and an app without sign-in
    offers no way to sign in, so such a page could never open (live run 20,
    2026-12-04: a blank preview that validation passed). Making it public is the
    only outcome the auth contract leaves. Any other explicit value stays for
    review to refuse: the shell opens a page without sign-in only when it is
    exactly ``false``. ``preserved_paths`` keep their bytes: pages a
    selected pack ships from verified templates, and pages a revision carries
    unchanged from its baseline. Run after :func:`materialize_collection_auth`.
    """
    raw_manifest = files.get("app.json")
    if not raw_manifest:
        return files
    try:
        manifest = json.loads(raw_manifest)
    except ValueError:
        return files  # The auth contract scanner reports a malformed app.json.
    if not isinstance(manifest, dict) or manifest.get("authRequired") is True:
        return files
    updated = dict(files)
    for path, content in files.items():
        parts = PurePosixPath(path).parts
        if len(parts) != 3 or parts[:2] != ("ui", "pages") or not path.endswith(".yaml") or path in preserved_paths:
            continue
        try:
            page = yaml.safe_load(content)
        except Exception:  # PyYAML constructors raise arbitrary errors on malformed values and tags.
            continue  # The page schema scanner reports it.
        if not isinstance(page, dict):
            continue
        meta = page.get("meta")
        if meta is None:
            meta = page["meta"] = {}
        if not isinstance(meta, dict) or meta.get("requiresAuth") is not None:
            continue
        meta["requiresAuth"] = False
        updated[path] = yaml.safe_dump(page, sort_keys=False, allow_unicode=True)
        logger.info("[pages] %s: app has no sign-in, so the page is public (meta.requiresAuth: false)", path)
    return updated


def _schema_members(properties: Any, *, closed_request: bool, leaf: bool) -> dict[str, Any]:
    if not isinstance(properties, list):
        raise ValueError("Schema contract properties must be a finite typed list")
    rendered: dict[str, Any] = {"type": "object", "properties": {}}
    if closed_request:
        rendered["additionalProperties"] = False
    required: list[str] = []
    for prop in properties:
        if not isinstance(prop, dict):
            raise ValueError("Schema contract properties must be typed objects")
        name = prop.get("name")
        if not isinstance(name, str) or not name or name in rendered["properties"]:
            raise ValueError("Schema contract property names must be nonempty and unique")
        try:
            rendered["properties"][name] = _schema_property(prop, closed_request=closed_request, leaf=leaf)
        except ValueError as exc:
            # A rejection without the field's path left the generator nothing to repair:
            # a live module_contract task resubmitted the same schema until it failed.
            text = str(exc)
            if text.startswith("property '"):
                inner, _, detail = text[len("property '"):].partition("': ")
                raise ValueError(f"property '{name}.{inner}': {detail}") from exc
            raise ValueError(f"property {name!r}: {text}") from exc
        if prop.get("required") is True:
            required.append(name)
    if required:
        rendered["required"] = required
    return rendered


def _schema_property(prop: dict[str, Any], *, closed_request: bool, leaf: bool) -> dict[str, Any]:
    allowed = {"name", "type", "description", "required", "enum_values", "items_type", "nullable"}
    if not leaf:
        allowed.update({"properties", "items_properties"})
    # The generator's typed output always carries these list fields; an empty list
    # declares nothing (mozaiks#1005 run 8 resubmitted [] after being told to clear it).
    unexpected = {key for key in set(prop) - allowed if prop[key] not in (None, [])}
    if unexpected:
        raise ValueError(f"Unsupported {'terminal ' if leaf else ''}schema property fields: {sorted(unexpected)!r}")
    kind = prop.get("type")
    scalar_types = {"string", "integer", "number", "boolean", "null"}
    if not isinstance(kind, str) or kind not in scalar_types | {"array", "object"} or (leaf and kind == "object"):
        raise ValueError("Schema property requires a supported finite type; terminal members cannot contain objects")
    nullable = prop.get("nullable", False)
    if type(nullable) is not bool:
        raise ValueError("nullable must be a boolean")
    if nullable and closed_request:
        raise ValueError(
            "request schemas (input_schema) cannot be nullable; set nullable to false and use "
            "required: false for a value the caller may omit"
        )
    if nullable and kind == "null":
        raise ValueError("a 'null' type property cannot also be nullable; set nullable to false")
    if "required" in prop and type(prop["required"]) is not bool:
        raise ValueError("Schema property required must be a boolean")
    properties = prop.get("properties")
    items_properties = prop.get("items_properties")
    items_type = prop.get("items_type")
    if kind != "object" and properties:
        raise ValueError(
            f"type {kind!r} cannot declare properties; use type 'object' for nested fields "
            "(or type 'array' with items_type 'object' and items_properties for rows), or remove properties"
        )
    if kind != "array" and (items_type is not None or items_properties):
        raise ValueError(
            f"type {kind!r} cannot declare items_type or items_properties; set both to null, "
            "or use type 'array' for a list"
        )
    rendered: dict[str, Any] = {"type": kind}
    if kind == "object":
        if not properties:
            raise ValueError("Object properties require nonempty declared terminal properties; descriptions do not declare fields")
        rendered = _schema_members(properties, closed_request=closed_request, leaf=True)
    elif kind == "array":
        if items_type == "object" and not leaf:
            if not items_properties:
                raise ValueError("Object-array items require nonempty items_properties; declare exact row fields before page generation")
            rendered["items"] = _schema_members(items_properties, closed_request=closed_request, leaf=True)
        elif isinstance(items_type, str) and items_type in scalar_types:
            if items_properties:
                raise ValueError("Only object-array items may declare items_properties")
            rendered["items"] = {"type": items_type}
        else:
            raise ValueError("Array items require a supported scalar type or declared terminal object members")
    if nullable:
        rendered["type"] = [kind, "null"]
    enum_values = prop.get("enum_values")
    if enum_values:
        if kind != "string" or not isinstance(enum_values, list) or any(type(value) is not str for value in enum_values):
            raise ValueError("enum_values must be a finite list of strings on a string property")
        rendered["enum"] = [*enum_values, *([None] if nullable else [])]
    if not closed_request and prop.get("description") is not None:
        rendered["description"] = prop["description"]
    return rendered


def _materialize_schema_contract(
    schema: dict[str, Any], *, closed_request: bool = False, where: str | None = None,
) -> dict[str, Any]:
    """Compile the finite generator schema into the runtime's JSON Schema shape.

    ``where`` names the schema's owner, for example ``tools/create_tool.input_schema``.
    A rejection without it gave the generator no location to repair (mozaiks#1005,
    runs 5 and 6), so every caller that compiles generated schemas passes it.
    """
    try:
        return _compile_schema_contract(schema, closed_request=closed_request)
    except ValueError as exc:
        if where:
            raise ValueError(f"{where}: {exc}") from exc
        raise


def _compile_schema_contract(schema: dict[str, Any], *, closed_request: bool) -> dict[str, Any]:
    if "items_type" not in schema and not isinstance(schema.get("properties"), list):
        return schema
    if "required" in schema:
        raise ValueError(
            "Typed schema contracts must not declare a top-level required list; "
            "set each property's required flag instead"
        )
    unexpected = set(schema) - {"type", "description", "properties", "items_type", "items_properties"}
    if unexpected:
        raise ValueError(f"Unsupported typed schema contract fields: {sorted(unexpected)!r}")
    result: dict[str, Any] = {"type": schema["type"]}
    if not closed_request and schema.get("description") is not None:
        result["description"] = schema["description"]
    properties = schema.get("properties") or []
    if schema["type"] != "object" and properties:
        raise ValueError(
            f"a {schema['type']!r} schema cannot declare properties; use type 'object' for fields, "
            "or type 'array' with items_type 'object' and items_properties for rows"
        )
    if schema["type"] == "array":
        result = _schema_property({
            "name": "items", "type": "array", "description": schema.get("description"),
            "items_type": schema.get("items_type"), "items_properties": schema.get("items_properties"),
        }, closed_request=closed_request, leaf=False)
    elif schema.get("items_type") is not None or schema.get("items_properties"):
        raise ValueError(
            f"a {schema['type']!r} schema cannot declare items_type or items_properties; set both to "
            "null, or use type 'array' for a list"
        )
    if schema["type"] == "object":
        result.update(_schema_members(properties, closed_request=closed_request, leaf=False))
    try:
        Draft7Validator.check_schema(result)
    except SchemaError as exc:
        raise ValueError(f"Invalid generated JSON Schema: {exc.message}") from exc
    if closed_request:
        import_closed_contract_schema(result)
    return result


def normalize_generated_reaction_filters(manifest: dict[str, Any]) -> None:
    """An old typed output may spell an unconditional reaction as an empty list."""
    for reaction in manifest.get("reactions") or []:
        if not isinstance(reaction, dict):
            continue
        filters = reaction.get("filters")
        if filters == []:
            del reaction["filters"]
        elif filters is not None and filters != {}:
            raise ValueError(
                f"Reaction {reaction.get('id')!r} declares filters the event router cannot enforce. "
                "Use a reviewed event emitted only when the condition holds."
            )


def _materialize_module_contract_file_map(payload: dict[str, Any]) -> dict[str, str]:
    bundle = payload.get("module_contract")
    if not isinstance(bundle, dict):
        return {}
    module_id = str(bundle.get("module_id") or "").strip()
    if not module_id:
        return {}

    prefix = PurePosixPath("modules", module_id)
    file_map: dict[str, str] = {}
    for key, relative_path in _MODULE_CONTRACT_OUTPUT_PATHS.items():
        path = prefix / relative_path
        value = bundle.get(key)
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            value = deepcopy(value)
            if key == "module_yaml" and isinstance(value, dict):
                schema_errors: list[str] = []
                for action in value.get("actions") or []:
                    if "timeout_seconds" in action:
                        validate_action_timeout(action["timeout_seconds"])
                    for schema_key in ("input_schema", "output_schema"):
                        if isinstance(action.get(schema_key), dict):
                            try:
                                action[schema_key] = _materialize_schema_contract(
                                    action[schema_key], closed_request=schema_key == "input_schema",
                                    where=f"{module_id}/{action.get('id', '<unnamed>')}.{schema_key}",
                                )
                            except ValueError as exc:
                                schema_errors.append(str(exc))
                for capability in value.get("capabilities") or []:
                    if isinstance(capability.get("input_schema"), dict):
                        try:
                            capability["input_schema"] = _materialize_schema_contract(
                                capability["input_schema"], closed_request=True,
                                where=f"{module_id} capability {capability.get('capability_id', '<unnamed>')}.input_schema",
                            )
                        except ValueError as exc:
                            schema_errors.append(str(exc))
                if schema_errors:
                    raise ValueError("Invalid module action schemas: " + "; ".join(schema_errors))
            elif key == "reactions_yaml" and isinstance(value, dict):
                normalize_generated_reaction_filters(value)
            elif key == "events_yaml" and isinstance(value, dict):
                event_errors: list[str] = []
                for event in value.get("events") or []:
                    if isinstance(event.get("payload_schema"), dict):
                        try:
                            event["payload_schema"] = _materialize_schema_contract(
                                event["payload_schema"],
                                where=f"{module_id} event {event.get('type', '<unnamed>')}.payload_schema",
                            )
                        except ValueError as exc:
                            event_errors.append(str(exc))
                if event_errors:
                    raise ValueError("Invalid module event schemas: " + "; ".join(event_errors))
            elif key == "fixtures_yaml":
                from .module_smoke_fixtures import parse_module_smoke_fixtures

                value = parse_module_smoke_fixtures(value).model_dump(exclude_none=True)
            elif key == "policy_hooks_yaml" and isinstance(value, dict):
                hook_errors: list[str] = []
                for hook in value.get("hooks") or []:
                    for schema_key in ("input_schema", "output_schema"):
                        if isinstance(hook.get(schema_key), dict):
                            try:
                                hook[schema_key] = _materialize_schema_contract(
                                    hook[schema_key],
                                    where=f"{module_id} policy hook {hook.get('id', '<unnamed>')}.{schema_key}",
                                )
                            except ValueError as exc:
                                hook_errors.append(str(exc))
                if hook_errors:
                    raise ValueError("Invalid module policy hook schemas: " + "; ".join(hook_errors))
            elif key == "admin_yaml" and isinstance(value, dict):
                # Admin panels share generated page sections and bind only to
                # actions in the owning module's closed contract.
                from .page_plan_utils import compile_page_data_sources, module_action_index

                compile_page_data_sources(value, module_action_index(file_map), reject_api_endpoints=True)
            file_map[str(path)] = yaml.safe_dump(
                value,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )
        else:
            file_map[str(path)] = str(value)

    return file_map


def _is_empty_contract(content: str) -> bool:
    """Whether a raw contract file declares nothing beyond its schema_version."""
    try:
        document = yaml.safe_load(content)
    except yaml.YAMLError:
        return False
    if document in (None, [], {}):
        return True
    return isinstance(document, dict) and not any(
        value for key, value in document.items() if key != "schema_version"
    )


def _normalize_code_file_entries(raw_entries: Any) -> dict[str, str]:
    file_map: dict[str, str] = {}
    if not isinstance(raw_entries, list):
        return file_map

    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        filename = item.get("filename") or item.get("path")
        content = item.get("content")
        if content is None:
            content = item.get("filecontent")
        if not filename or content is None:
            continue
        safe = safe_relpath(str(filename))
        if not safe:
            continue
        file_map[_canonical_generated_path(safe)] = str(content)
    return file_map


def extract_code_file_map_from_payload(
    payload: Any,
    *,
    build_timestamp: str | None = None,
) -> dict[str, str]:
    """Resolve deterministic code files from a structured agent payload.

    Handles the generic file lanes used across all generator workflows.
    AppGenerator-specific expansions (e.g. app_backend_admin_config codegen)
    live in factory_app/workflows/AppGenerator/tools/code_file_utils.py.
    """

    payload = _unwrap_output_envelope(payload)
    if not isinstance(payload, dict):
        return {}

    file_map = _normalize_code_file_entries(payload.get("code_files"))
    lifecycle = payload.get("_ag2_task_lifecycle")
    if isinstance(lifecycle, dict) and lifecycle.get("status") == "operator_supplied" and lifecycle.get("build_timestamp"):
        if build_timestamp is not None and build_timestamp != lifecycle["build_timestamp"]:
            raise ValueError("Recovered page build timestamp changed")
        build_timestamp = lifecycle["build_timestamp"]
    file_map.update(
        _materialize_app_schema_file_map(
            payload,
            build_timestamp=build_timestamp,
        )
    )
    file_map.update(_materialize_module_contract_file_map(payload))

    foundation = payload.get("service_foundation_bundle")
    for entries in (
        payload.get("python_files"),
        payload.get("database_files"),
        payload.get("model_files"),
        foundation.get("files") if isinstance(foundation, dict) else None,
        payload.get("js_files"),
    ):
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            safe = safe_relpath(str(item.get("path") or ""))
            content = item.get("content")
            if safe and content is not None:
                file_map[_canonical_generated_path(safe)] = str(content)

    registration_barrel = payload.get("registration_barrel")
    if registration_barrel is not None:
        safe = safe_relpath("ui/index.js")
        if safe:
            file_map[_canonical_generated_path(safe)] = str(registration_barrel)

    bundle = payload.get("module_contract")
    if isinstance(bundle, dict) and bundle.get("module_id"):
        prefix = PurePosixPath("modules", str(bundle["module_id"]).strip())
        for key, relative_path in _MODULE_CONTRACT_OUTPUT_PATHS.items():
            path = str(prefix / relative_path)
            # An absent key is treated as null. The strict structured output
            # always carries every key, so only a hand-built bundle can omit
            # one, and a raw companion file must not slip past on that alone.
            if bundle.get(key) is not None or path not in file_map:
                continue
            # Not a consistency nicety. Typed fields are materialized above -
            # action schemas compiled, event entries normalized - and a raw
            # file in code_files bypasses every bit of that. A raw file never
            # ships: the typed field is the side that wins.
            if key == "module_yaml":
                # module.yaml is the one required output, so a null field here
                # determines nothing and the raw file cannot stand in for it.
                raise ValueError(
                    f"module_contract.module_yaml is null but raw output emits {path}. "
                    "module.yaml is required and is emitted only through module_contract.module_yaml; "
                    "set it there, since a raw contract file skips schema materialization."
                )
            # A null companion field with a raw file that declares nothing is
            # determined: the module declares none, so code removes the empty
            # duplicate instead of failing the task on it. Both recorded live
            # rejections were this shape (events: [] / reactions: [] while the
            # worker followed a guard that listed the owned companion files).
            # A raw file that carries content is a contract the model meant to
            # declare: dropping it would lose a reaction, a notification rule or
            # a runtime router silently, so it is still rejected with the fix.
            if not _is_empty_contract(file_map[path]):
                raise ValueError(
                    f"module_contract.{key} is null but raw output emits {path} with content. "
                    f"Put that contract in module_contract.{key}; a raw contract file skips schema "
                    f"materialization and never ships. If the module declares none, leave "
                    f"module_contract.{key} null and omit {relative_path} from code_files."
                )
            del file_map[path]
            logger.info(
                "MODULE_CONTRACT_RAW_COMPANION_DROPPED: path=%s; module_contract.%s is null and the raw "
                "file declares nothing, so the module declares none",
                path, key,
            )

    return materialize_collection_auth(file_map, data_contract=payload.get("data_contract"))


def extract_code_file_entries_from_payload(
    payload: Any,
    *,
    build_timestamp: str | None = None,
) -> list[dict[str, str]]:
    file_map = extract_code_file_map_from_payload(
        payload,
        build_timestamp=build_timestamp,
    )
    return [{"filename": name, "content": content} for name, content in sorted(file_map.items())]


_FILE_ENTRY_LANES = ("code_files", "python_files", "database_files", "model_files", "js_files")
_APP_SCHEMA_JSON_OUTPUTS = {
    "journeys": "config/journeys.json",
    "theme_config_patch": "brand/theme_config.json",
    "shell_config": "config/shell.json",
    "asset_manifest": "config/asset_manifest.json",
}


def discard_pack_owned_outputs(payload: Any, pack_paths: frozenset[str]) -> tuple[Any, list[str]]:
    """Remove every representation of a pack-owned path from a worker payload.

    Selected packs write these paths from their templates, so a worker's copy
    is never validated or assembled: file entries, typed pages, typed module
    contract fields and the other typed app-schema outputs that would
    materialize at one of these paths are dropped, and so is a request to
    delete one. Returns the payload without them and the sorted dropped paths.
    """
    # These are app-wide registries. Assembly composes their declarations with
    # verified pack contributions instead of replacing the worker's root file.
    pack_paths = pack_paths - SHARED_PACK_OUTPUT_PATHS
    unwrapped = _unwrap_output_envelope(payload)
    if not pack_paths or not isinstance(unwrapped, dict):
        return payload, []
    result = deepcopy(unwrapped)
    dropped: set[str] = set()

    def pack_owned(raw: Any) -> str | None:
        safe = safe_relpath(str(raw or ""))
        path = _canonical_generated_path(safe) if safe else None
        return path if path in pack_paths else None

    def keep_entries(entries: Any, *name_keys: str) -> Any:
        if not isinstance(entries, list):
            return entries
        kept = []
        for item in entries:
            if isinstance(item, str):
                raw: Any = item
            elif isinstance(item, dict):
                raw = next((item[key] for key in name_keys if item.get(key)), None)
            else:
                raw = None
            path = pack_owned(raw)
            if path:
                dropped.add(path)
                continue
            kept.append(item)
        return kept

    for lane in _FILE_ENTRY_LANES:
        if lane in result:
            result[lane] = keep_entries(result[lane], "filename", "path")
    foundation = result.get("service_foundation_bundle")
    if isinstance(foundation, dict) and "files" in foundation:
        foundation["files"] = keep_entries(foundation["files"], "path")
    if isinstance(result.get("pages"), list):
        kept_pages = []
        for page in result["pages"]:
            path = f"ui/pages/{_page_file_stem(page)}.yaml" if isinstance(page, dict) else None
            if path in pack_paths:
                dropped.add(path)
                continue
            kept_pages.append(page)
        result["pages"] = kept_pages
    for key, path in _APP_SCHEMA_JSON_OUTPUTS.items():
        if path in pack_paths and result.get(key) is not None:
            result[key] = None
            dropped.add(path)
    routes = result.get("custom_route_bundle")
    if isinstance(routes, dict):
        page_files = routes.get("page_files")
        if isinstance(page_files, list) and any(
            isinstance(entry, dict) and pack_owned(entry.get("path")) for entry in page_files
        ):
            # Derive the shared registrations before removing an exclusive
            # implementation; the verified template supplies that file later.
            rendered = keep_entries(_custom_route_bundle_code_files(routes), "filename")
            result["code_files"] = [*(result.get("code_files") or []), *rendered]
            result["custom_route_bundle"] = None
    bundle = result.get("module_contract")
    if isinstance(bundle, dict) and str(bundle.get("module_id") or "").strip():
        prefix = PurePosixPath("modules", str(bundle["module_id"]).strip())
        for key, relative_path in _MODULE_CONTRACT_OUTPUT_PATHS.items():
            path = str(prefix / relative_path)
            if path in pack_paths and bundle.get(key) is not None:
                bundle[key] = None
                dropped.add(path)
    if "deleted_files" in result:
        result["deleted_files"] = keep_entries(result["deleted_files"], "filename", "path")
    if not dropped:
        return payload, []
    if unwrapped is not payload:
        key = next(iter(payload))
        return {key: result}, sorted(dropped)
    return result, sorted(dropped)


def extract_deleted_file_paths_from_payload(payload: Any) -> list[str]:
    """Resolve deleted generated file paths from a structured output payload."""
    payload = _unwrap_output_envelope(payload)
    if not isinstance(payload, dict):
        return []
    raw_deleted = payload.get("deleted_files")
    if not isinstance(raw_deleted, list):
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for item in raw_deleted:
        if isinstance(item, str):
            raw_path = item
        elif isinstance(item, dict):
            raw_path = str(item.get("filename") or item.get("path") or "")
        else:
            continue
        safe = safe_relpath(raw_path)
        if not safe or safe in seen:
            continue
        seen.add(safe)
        paths.append(safe)
    return paths


__all__ = [
    "discard_pack_owned_outputs",
    "extract_code_file_entries_from_payload",
    "extract_code_file_map_from_payload",
    "extract_deleted_file_paths_from_payload",
    "safe_relpath",
]
