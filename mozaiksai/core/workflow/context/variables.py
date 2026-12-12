# ==============================================================================
# FILE: mozaiksai/core/workflow/context/variables.py
# DESCRIPTION: Context variable loading for the Mozaiks runtime (agent-centric schema)
# ==============================================================================

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from logs.logging_config import get_workflow_logger

from .adapter import create_context_container
from .authority import (
    RUNTIME_SYSTEM_WRITER,
    ContextAuthorityClass,
    build_context_authority_policy,
    task_batch_written_context_keys,
)
from .data_entity import DataEntityManager
from .db_adapters import get_db_adapter
from .frozen import detach
from .schema import (
    ContextVariableDefinition,
    ContextVariablesPlan,
    load_context_variables_config,
)

business_logger = get_workflow_logger("context_variables")

_TRUE_FLAG_VALUES = {"1", "true", "yes", "on"}
TRUNCATE_CHARS = int(os.getenv("CONTEXT_SCHEMA_TRUNCATE_CHARS", "4000") or 4000)
_FILE_CONTEXT_ALLOW_OUTSIDE_ROOT = os.getenv("CONTEXT_FILE_ALLOW_OUTSIDE_ROOT", "false").strip().lower() in _TRUE_FLAG_VALUES
_DATA_REFERENCE_FALLBACKS_ENV = "MOZAIKS_CONTEXT_FALLBACKS_FILE"


def _find_repo_root() -> Path:
    """Best-effort repo root discovery.

    We avoid trusting Path.cwd() because runtimes can launch from arbitrary working dirs.
    This searches upward from this module for common repo markers.
    """

    try:
        here = Path(__file__).resolve()
    except Exception:  # pragma: no cover
        return Path.cwd().resolve()

    for parent in [here] + list(here.parents):
        try:
            if (parent / "workflows").is_dir() and (parent / "core").is_dir() and (parent / "requirements.txt").exists():
                return parent
        except Exception:
            continue

    # Fallback
    return Path.cwd().resolve()


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate_resolved = candidate.resolve()
        root_resolved = root.resolve()
    except Exception:
        return False
    return candidate_resolved == root_resolved or root_resolved in candidate_resolved.parents


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _context_to_dict(container: Any) -> dict[str, Any]:
    if hasattr(container, "snapshot") and callable(getattr(container, "snapshot", None)):
        try:
            snap = container.snapshot()
            if isinstance(snap, dict):
                return snap
        except Exception:  # pragma: no cover
            pass
    try:
        if hasattr(container, "to_dict"):
            data = container.to_dict()
            return dict(data) if isinstance(data, dict) else {}
    except Exception:  # pragma: no cover
        pass
    if isinstance(container, dict):
        return dict(container)
    return {}


def _coerce_value(definition: ContextVariableDefinition | None, raw_value: Any) -> Any:
    if definition is None:
        return raw_value
    if raw_value is None:
        return None
    dtype = (definition.type or "").lower()
    if dtype in {"boolean", "bool"}:
        if isinstance(raw_value, str):
            return raw_value.strip().lower() in _TRUE_FLAG_VALUES
        return bool(raw_value)
    if dtype in {"integer", "int"}:
        try:
            return int(raw_value)
        except Exception:
            return raw_value
    return raw_value


def _resolve_config(definition: ContextVariableDefinition) -> Any:
    source = definition.source
    env_var = source.env_var
    value = os.getenv(env_var) if env_var else source.default
    if value is None and source.required:
        raise ValueError(f"Required config variable '{env_var}' is not set")
    return _coerce_value(definition, value)


def _resolve_state_default(definition: ContextVariableDefinition) -> Any:
    return _coerce_value(definition, definition.source.default)


def _resolve_file_source(definition: ContextVariableDefinition) -> Any:
    source = definition.source
    path = (source.path or "").strip()
    if not path:
        if source.required:
            raise ValueError("File context variable is required but 'path' is missing")
        return _coerce_value(definition, source.default)

    repo_root = _find_repo_root()
    p = Path(path)
    if not p.is_absolute():
        p = repo_root / p

    # Resolve symlinks/.. and enforce root boundary unless explicitly allowed.
    try:
        resolved = p.resolve()
    except Exception as err:
        if source.required:
            raise ValueError(f"Invalid file context variable path: {p}") from err
        business_logger.warning("Invalid file context variable path '%s': %s", str(p), err)
        return _coerce_value(definition, source.default)

    if not _is_within_root(resolved, repo_root) and not _FILE_CONTEXT_ALLOW_OUTSIDE_ROOT:
        msg = f"Refusing to load file context outside repo root (set CONTEXT_FILE_ALLOW_OUTSIDE_ROOT=true to override): {resolved}"
        if source.required:
            raise ValueError(msg)
        business_logger.warning(msg)
        return _coerce_value(definition, source.default)

    # Very small denylist for common secret files.
    blocked_names = {".env", ".env.local", ".env.production", ".env.development"}
    blocked_suffixes = {".pem", ".key", ".pfx", ".p12"}
    if resolved.name.lower() in blocked_names or resolved.suffix.lower() in blocked_suffixes:
        msg = f"Refusing to load likely-secret file via context variable: {resolved}"
        if source.required:
            raise ValueError(msg)
        business_logger.warning(msg)
        return _coerce_value(definition, source.default)

    if not resolved.exists():
        if source.required:
            raise ValueError(f"Required file context variable not found: {resolved}")
        return _coerce_value(definition, source.default)

    encoding = source.encoding or "utf-8"
    raw = resolved.read_text(encoding=encoding)
    fmt = (source.format or "json").lower()
    if fmt == "text":
        return _coerce_value(definition, raw)
    if fmt == "yaml":
        import yaml

        return _coerce_value(definition, yaml.safe_load(raw))
    # default json
    return _coerce_value(definition, json.loads(raw))


def _load_data_reference_fallbacks() -> dict[str, Any]:
    """Load optional data_reference fallback values from a JSON file.

    File path is configured through MOZAIKS_CONTEXT_FALLBACKS_FILE.
    Expected shape:
    {
      "global": { "var_name": <value> },
      "workflows": {
        "WorkflowName": { "var_name": <value> }
      }
    }

    For convenience, a flat object without `global/workflows` is treated as
    global fallbacks.
    """

    raw_path = (os.getenv(_DATA_REFERENCE_FALLBACKS_ENV) or "").strip()
    if not raw_path:
        return {}

    repo_root = _find_repo_root()
    path = Path(raw_path)
    if not path.is_absolute():
        path = repo_root / path

    try:
        resolved = path.resolve()
    except Exception as err:
        business_logger.warning("Invalid %s path '%s': %s", _DATA_REFERENCE_FALLBACKS_ENV, str(path), err)
        return {}

    if not _is_within_root(resolved, repo_root) and not _FILE_CONTEXT_ALLOW_OUTSIDE_ROOT:
        business_logger.warning(
            "Refusing to load context fallback file outside repo root (set CONTEXT_FILE_ALLOW_OUTSIDE_ROOT=true to override): %s",
            resolved,
        )
        return {}

    if not resolved.exists():
        business_logger.warning("Context fallback file does not exist: %s", resolved)
        return {}

    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except Exception as err:
        business_logger.warning("Failed parsing context fallback file %s: %s", resolved, err)
        return {}

    if not isinstance(payload, dict):
        business_logger.warning("Context fallback file must contain a JSON object: %s", resolved)
        return {}

    business_logger.debug("Loaded context fallback file: %s", resolved)
    return payload


def _lookup_data_reference_fallback(
    fallbacks: dict[str, Any],
    workflow_name: str,
    variable_name: str,
) -> Any:
    """Return fallback value for a data_reference variable or None."""

    if not fallbacks or not variable_name:
        return None

    def _find_workflow_scope(workflows: Any, wf_name: str) -> dict[str, Any]:
        if not isinstance(workflows, dict):
            return {}
        for key, value in workflows.items():
            if isinstance(key, str) and key.strip().lower() == wf_name.strip().lower() and isinstance(value, dict):
                return value
        return {}

    workflows_scope = _find_workflow_scope(fallbacks.get("workflows"), workflow_name)
    if variable_name in workflows_scope:
        return workflows_scope.get(variable_name)

    global_scope = fallbacks.get("global")
    if isinstance(global_scope, dict) and variable_name in global_scope:
        return global_scope.get(variable_name)

    # Convenience mode: root object behaves as global map when no wrapper is used.
    if "global" not in fallbacks and "workflows" not in fallbacks and variable_name in fallbacks:
        return fallbacks.get(variable_name)

    return None


def _create_minimal_context(workflow_name: str, app_id: str | None):
    context = create_context_container()
    if app_id:
        context.set("app_id", app_id)
    if workflow_name:
        context.set("workflow_name", workflow_name)
    business_logger.debug(
        "Created minimal context",
        extra={
            "app_id": app_id,
            "workflow_name": workflow_name,
            "environment": os.getenv("ENVIRONMENT", "unknown"),
        },
    )
    return context


def _database_defaults(raw_section: dict[str, Any]) -> str | None:
    defaults = None
    if isinstance(raw_section, dict):
        defaults = raw_section.get("default_database_name")
        defaults = defaults or raw_section.get("default_database")
    return defaults


def _resolve_template_value(template: Any, context: Any, app_id: str) -> Any:
    if not isinstance(template, str) or not template.startswith("{{") or not template.endswith("}}"):
        return template
    inner = template[2:-2].strip()
    if not inner:
        return template

    # runtime scoped value (e.g., {{runtime.app_id}})
    if inner.startswith("runtime."):
        key = inner.split(".", 1)[1]
        if key == "app_id":
            return app_id
        try:
            return context.get(key)  # type: ignore[attr-defined]
        except Exception:
            return getattr(context, key, None)

    parts = inner.split(".")
    base_name = parts[0]
    try:
        base_value = context.get(base_name)  # type: ignore[attr-defined]
    except Exception:
        base_value = getattr(context, base_name, None)
    for part in parts[1:]:
        if isinstance(base_value, Mapping):
            base_value = base_value.get(part)
        else:
            base_value = getattr(base_value, part, None)
    return base_value


def _materialize_query_template(
    template: dict[str, Any] | None,
    context: Any,
    app_id: str,
) -> dict[str, Any]:
    if not template:
        return {"app_id": app_id}
    resolved: dict[str, Any] = {}
    for key, value in template.items():
        resolved[key] = _resolve_template_value(value, context, app_id)
    return resolved


def _active_snapshot(source: Any, context: Any) -> bool:
    return (source.snapshot is not None
            and source.snapshot.context_key in getattr(context, "_mozaiks_snapshot_roots", frozenset())
            and context.get(source.snapshot.context_key) is not None)


def _snapshot_reference_value(source: Any, context: Any) -> Any:
    reference = source.snapshot
    if reference.context_key not in getattr(context, "_mozaiks_snapshot_roots", frozenset()):
        raise ValueError("A context snapshot must come from an admitted router-owned input")
    value = detach(context.get(reference.context_key))
    for part in reference.path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            raise ValueError(f"The saved context snapshot has no projection {reference.path!r}")
        value = value[part]
    return detach(value)


async def _load_data_reference_value(
    name: str,
    definition: ContextVariableDefinition,
    *,
    default_database_name: str | None,
    app_id: str,
    context: Any,
) -> Any:
    source = definition.source
    if source.snapshot is not None and source.required and not _active_snapshot(source, context):
        raise ValueError(f"Required snapshot for '{name}' is missing its admitted router-owned input")
    if _active_snapshot(source, context):
        return _coerce_value(definition, _snapshot_reference_value(source, context))
    
    adapter = get_db_adapter(source)
    if not adapter:
        if definition.authorization:
            raise ValueError(f"Authorization data reference {name!r} has no database adapter")
        business_logger.warning(
            "Skipping data_reference variable %s (no suitable db adapter found)", name
        )
        return None

    try:
        query = _materialize_query_template(source.query_template, context, app_id)
        projection = {field: 1 for field in (source.fields or [])} or None
        
        business_logger.debug("[DATA_REFERENCE] Resolved query for '%s': query=%s, projection=%s, app_id=%s", name, query, projection, app_id)
        
        doc = await adapter.fetch_one(source, query, projection)

        if doc is None:
            if source.default is not None:
                return _coerce_value(definition, source.default)
            return None

        if isinstance(doc, dict) and "_id" in doc and "_id" not in (source.fields or []):
            doc = {k: v for k, v in doc.items() if k != "_id"}

        # If only one field was requested, extract it directly.
        if source.fields and len(source.fields) == 1:
            field_value = doc.get(source.fields[0])
            business_logger.debug("Extracted single field '%s' from document: value=%s", source.fields[0], '<present>' if field_value else '<missing>')
            coerced = _coerce_value(definition, field_value)
            business_logger.debug("After coercion for '%s': type=%s, length=%s", name, type(coerced).__name__, len(str(coerced)) if coerced else 0)
            return coerced

        business_logger.debug("Returning full document for '%s': keys=%s", name, list(doc.keys()) if isinstance(doc, dict) else 'not_dict')
        return _coerce_value(definition, doc)
    except Exception as err:
        business_logger.error("Failed loading data_reference '%s': %s", name, err, exc_info=True)
        if definition.authorization:
            raise
        return None


def _create_data_entity_manager(
    name: str,
    definition: ContextVariableDefinition,
    *,
    default_database_name: str | None,
) -> DataEntityManager | None:
    source = definition.source
    db_name = source.database_name or default_database_name
    collection = source.collection
    if not db_name or not collection:
        business_logger.warning(
            "Skipping data_entity %s (database_name=%s, collection=%s)",
            name,
            db_name,
            collection,
        )
        return None

    try:
        manager = DataEntityManager(
            database_name=db_name,
            collection=collection,
            schema=source.entity_schema,
            indexes=source.indexes,
            write_strategy=source.write_strategy or "immediate",
            search_by=source.search_by,
        )
        return manager
    except Exception as err:
        business_logger.error("Failed creating DataEntityManager for %s: %s", name, err, exc_info=True)
    return None


# ---------------------------------------------------------------------------
# Workflow config loading
# ---------------------------------------------------------------------------

def _load_workflow_plan(workflow_name: str) -> tuple[ContextVariablesPlan, dict[str, Any]]:
    raw_section: dict[str, Any] = {}
    try:
        from ..workflow_manager import get_workflow_manager

        workflow_manager = get_workflow_manager()
        workflow_config = workflow_manager.get_config(workflow_name) or {}
        context_section = workflow_config.get("context_variables") or {}
        if isinstance(context_section, dict):
            raw_section = context_section
    except Exception as err:  # pragma: no cover
        business_logger.warning("Unable to load context config for %s: %s", workflow_name, err)

    plan = load_context_variables_config(raw_section)
    return plan, raw_section


def _task_batch_context_keys(workflow_name: str) -> set[str]:
    try:
        from ..workflow_manager import get_workflow_manager

        workflow_manager = get_workflow_manager()
        workflow_path = workflow_manager.resolve_workflow_path(workflow_name)
        if workflow_path is None:
            return set()
        task_batches_path = workflow_path / "extended_orchestration" / "task_batches.yaml"
        if not task_batches_path.exists():
            return set()
        import yaml

        from ..task_batches import parse_task_batches_config

        raw = yaml.safe_load(task_batches_path.read_text(encoding="utf-8")) or {}
        return task_batch_written_context_keys(parse_task_batches_config(raw))
    except Exception:
        return set()


# ---------------------------------------------------------------------------
# Schema utilities shared by context loading and inspection paths
# ---------------------------------------------------------------------------

async def _get_all_collections_first_docs(database_name: str) -> dict[str, Any]:
    from mozaiksai.core.core_config import get_mongo_client  # local import

    result: dict[str, Any] = {}
    try:
        client = get_mongo_client()
        db = client[database_name]
        try:
            names = await db.list_collection_names()
        except Exception as err:  # pragma: no cover
            business_logger.error("list_collection_names failed for %s: %s", database_name, err, exc_info=True)
            return result
        for cname in names:
            try:
                doc = await db[cname].find_one()
                if not doc:
                    result[cname] = {"_note": "empty_collection"}
                else:
                    cleaned = {k: v for k, v in doc.items() if k != "_id"}
                    result[cname] = cleaned
            except Exception as ce:
                result[cname] = {"_error": str(ce)}
    except Exception as outer:
        business_logger.error("Failed collecting first docs for %s: %s", database_name, outer, exc_info=True)
    return result


async def _get_database_schema_async(database_name: str) -> dict[str, Any]:
    schema_info: dict[str, Any] = {}

    try:
        from mozaiksai.core.core_config import get_mongo_client

        client = get_mongo_client()
        db = client[database_name]
        collection_names = await db.list_collection_names()

        schema_lines: list[str] = []
        schema_lines.append(f"DATABASE: {database_name}")
        schema_lines.append(f"TOTAL COLLECTIONS: {len(collection_names)}")
        schema_lines.append("")

        app_collections: list[str] = []
        collection_schemas: dict[str, dict[str, str]] = {}

        for collection_name in collection_names:
            try:
                collection = db[collection_name]
                sample_doc = await collection.find_one()
                if not sample_doc:
                    collection_schemas[collection_name] = {"note": "No sample data available"}
                    continue

                field_types: dict[str, str] = {}
                for field_name, value in sample_doc.items():
                    if field_name == "_id":
                        continue
                    field_type = type(value).__name__
                    if field_type == "ObjectId":
                        field_type = "ObjectId"
                    field_types[field_name] = field_type
                collection_schemas[collection_name] = field_types

                if "app_id" in sample_doc:
                    app_collections.append(collection_name)
            except Exception as err:
                business_logger.debug("Could not analyze %s: %s", collection_name, err)
                collection_schemas[collection_name] = {"error": f"Analysis failed: {err}"}

        for collection_name, fields in collection_schemas.items():
            note = fields.get("note") if isinstance(fields, dict) else None
            error = fields.get("error") if isinstance(fields, dict) else None
            if note or error:
                continue
            is_app = " [app-specific]" if collection_name in app_collections else ""
            schema_lines.append(f"{collection_name.upper()}{is_app}:")
            schema_lines.append("  Fields:")
            for field_name, field_type in fields.items():
                schema_lines.append(f"    - {field_name}: {field_type}")
            schema_lines.append("")

        schema_info["schema_overview"] = "\n".join(schema_lines)
        business_logger.debug(
            "Schema loaded",
            extra={
                "database": database_name,
                "collections": len(collection_names),
                "app_collections": len(app_collections),
            },
        )
    except Exception as err:
        business_logger.error("Database schema loading failed: %s", err, exc_info=True)
        schema_info["error"] = f"Could not load schema: {err}"

    return schema_info


# ---------------------------------------------------------------------------
# Main loader
# ---------------------------------------------------------------------------

async def _load_context_async(
    workflow_name: str,
    app_id: str | None,
    *,
    runtime_context: dict[str, Any] | None = None,
    persisted_context: dict[str, Any] | None = None,
):
    business_logger.debug("Loading context for workflow=%s", workflow_name)
    context = _create_minimal_context(workflow_name, app_id)
    internal_app_id = app_id or ""

    plan, raw_context_section = _load_workflow_plan(workflow_name)
    definitions = plan.definitions or {}
    try:
        from ..workflow_manager import get_workflow_manager

        workflow_manager = get_workflow_manager()
        workflow_config = workflow_manager.get_config(workflow_name) or {}
        transition_rules = (workflow_config.get("transition_graph") or {}).get("transition_rules") or []
    except Exception:
        transition_rules = []
    authority_policy = build_context_authority_policy(
        workflow_name=workflow_name,
        definitions=definitions,
        transition_rules=transition_rules,
        task_batch_context_keys=_task_batch_context_keys(workflow_name),
    )

    # Optional schema overview (gated by env)
    schema_capability_enabled = False
    schema_capability_db: str | None = None
    if isinstance(raw_context_section, dict):
        try:
            include_schema = os.getenv("CONTEXT_INCLUDE_SCHEMA", "false").lower() in _TRUE_FLAG_VALUES
            if include_schema:
                db_name = os.getenv("CONTEXT_SCHEMA_DB")
                if not db_name:
                    schema_cfg = raw_context_section.get("schema_overview")
                    if isinstance(schema_cfg, dict):
                        db_name = schema_cfg.get("database_name")
                if db_name:
                    schema_capability_db = db_name
                    overview_info = await _get_database_schema_async(db_name)
                    overview_text = overview_info.get("schema_overview")
                    if overview_text:
                        schema_capability_enabled = True
                        if len(overview_text) > TRUNCATE_CHARS:
                            overview_text = f"{overview_text[:TRUNCATE_CHARS]}... [truncated {len(overview_text) - TRUNCATE_CHARS} chars]"
                        context.set("schema_overview", overview_text)
                    try:
                        first_docs = await _get_all_collections_first_docs(db_name)
                        context.set("collections_first_docs_full", first_docs)
                    except Exception as doc_err:
                        business_logger.debug("collections_first_docs_full attachment failed: %s", doc_err)
        except Exception as schema_err:  # pragma: no cover
            business_logger.debug("Schema overview skipped: %s", schema_err)

    context.set("database_schema_available", schema_capability_enabled)
    context.set("database_schema_db", schema_capability_db)
    context._mozaiks_context_authority_policy = authority_policy
    context._mozaiks_context_writer_id = RUNTIME_SYSTEM_WRITER

    # Resolve server-owned inputs first, independent of YAML declaration order.
    # Artifact queries may depend on them; absence must never broaden a query.
    for name, definition in definitions.items():
        if definition.source.type != "runtime":
            continue
        value = (runtime_context or {}).get(name)
        if value is None and definition.source.required:
            raise ValueError(f"Required runtime context '{name}' is missing for '{workflow_name}'")
        context.set(name, value)

    snapshot_roots = {definition.source.snapshot.context_key for definition in definitions.values()
                      if definition.source.snapshot is not None}
    admitted_snapshot_roots: set[str] = set()
    snapshot_inputs = persisted_context or {}
    for name in snapshot_roots:
        snapshot_definition = definitions.get(name)
        if (snapshot_definition is None or snapshot_definition.source.type != "state"
                or snapshot_definition.authority_class != ContextAuthorityClass.CLOSED_WRITER_ROUTING_STATE
                or snapshot_definition.persisted is not True or snapshot_definition.writer_ids != ["transition_router"]):
            raise ValueError(f"Snapshot root {name!r} must be persisted state owned exclusively by the transition router")
        if name in snapshot_inputs:
            value = snapshot_inputs[name]
            authority_policy.require_replayable_value(name, value, operation="snapshot_load")
            context.set(name, detach(value))
            admitted_snapshot_roots.add(name)
    context._mozaiks_snapshot_roots = frozenset(admitted_snapshot_roots)

    default_db = _database_defaults(raw_context_section)
    fallbacks = _load_data_reference_fallbacks()
    data_entity_managers: list[DataEntityManager] = []

    for name, definition in definitions.items():
        source = definition.source
        source_type = source.type

        if source_type == "runtime":
            continue
        if source_type == "config":
            value = _resolve_config(definition)
            context.set(name, value)
            business_logger.debug("Loaded config variable %s", name)
        elif source_type == "data_reference":
            business_logger.debug("[DATA_REFERENCE] Loading '%s' for app_id=%s", name, internal_app_id)
            value = await _load_data_reference_value(
                name,
                definition,
                default_database_name=default_db,
                app_id=internal_app_id,
                context=context,
            )
            if value is None and not _active_snapshot(source, context):
                fallback_value = _lookup_data_reference_fallback(fallbacks, workflow_name, name)
                if fallback_value is not None:
                    value = _coerce_value(definition, fallback_value)
                    business_logger.debug(
                        "[DATA_REFERENCE] Using configured fallback for '%s' in workflow '%s'",
                        name,
                        workflow_name,
                    )
            context.set(name, value)
            business_logger.debug("[DATA_REFERENCE] Loaded '%s' - type=%s, value_preview=%s", name, type(value).__name__, str(value)[:100] if value else 'None')
            business_logger.debug("Loaded data_reference %s", name)
        elif source_type == "data_entity":
            manager = _create_data_entity_manager(
                name,
                definition,
                default_database_name=default_db,
            )
            if manager:
                data_entity_managers.append(manager)
                context.set(name, {"kind": "data_entity", "name": name})
                business_logger.debug("Initialized data_entity manager for %s", name)
        elif source_type == "computed":
            context.set(name, None)
            business_logger.debug("Registered computed variable %s (on-demand)", name)
        elif source_type == "state":
            if name in snapshot_roots and name in (persisted_context or {}):
                continue
            value = _resolve_state_default(definition)
            context.set(name, value)
            trigger_count = len(getattr(source, "triggers", []) or [])
            business_logger.debug(
                "Initialized state variable %s with default=%s, triggers=%d",
                name,
                value,
                trigger_count,
            )
        elif source_type == "external":
            context.set(name, None)
            business_logger.debug("Registered external variable %s (fetched by tools)", name)
        elif source_type == "build_context":
            context.set(name, None)
            business_logger.debug("Registered build_context variable %s (projected at launch)", name)
        elif source_type == "file":
            try:
                value = _resolve_file_source(definition)
            except Exception as err:
                business_logger.error("Failed loading file variable %s: %s", name, err)
                value = None
            context.set(name, value)
            business_logger.debug("Loaded file variable %s", name)
        else:
            business_logger.debug("Unsupported source type for %s: %s", name, source_type)

    if data_entity_managers:
        context._mozaiks_data_entity_managers = data_entity_managers

    # Expose definitions for downstream context consumers.
    if definitions:
        context._mozaiks_context_definitions = definitions
    context._mozaiks_context_authority_policy = authority_policy

    # Log context summary
    try:
        keys = [k for k in context.keys() if k != "app_id"]  # type: ignore[attr-defined]
    except Exception:
        keys = list(_context_to_dict(context).keys())
    business_logger.debug(
        "Context loaded",
        extra={
            "workflow": workflow_name,
            "variable_count": len(keys),
            "variables": keys,
        },
    )
    for key in keys:
        try:
            business_logger.debug("    %s => %s", key, context.get(key))
        except Exception:
            pass

    if internal_app_id and not (hasattr(context, "contains") and context.contains("app_id")):
        context.set("app_id", internal_app_id)

    return context


__all__ = ["_create_minimal_context", "_load_context_async"]



