# ==============================================================================
# FILE: mozaiksai/core/workflow/outputs/structured.py
# DESCRIPTION: Clean, simplified structured output models for AG2 workflows
# ==============================================================================

import logging
import types as _types
from collections.abc import Mapping
from enum import Enum
from typing import Any, Literal, Optional, Union, get_args, get_origin

_UNION_ORIGINS = (Union, _types.UnionType) if hasattr(_types, "UnionType") else (Union,)

from pydantic import BaseModel, ConfigDict, Field, create_model

# Workflow-specific model cache
_workflow_models: dict[str, dict[str, type[BaseModel]]] = {}
_workflow_registries: dict[str, dict[str, type[BaseModel]]] = {}
# Cache of workflow -> set(agent_names) that have structured output models
_workflow_structured_agents: dict[str, set[str]] = {}
_provider_response_model_cache: dict[type[BaseModel], type[BaseModel]] = {}
_task_response_models: dict[type[BaseModel], dict[tuple[str | None, ...], type[BaseModel]]] = {}
logger = logging.getLogger(__name__)

# Type mapping for consistent field resolution
TYPE_MAP = {
    'str': str,
    'string': str,
    'int': int,
    'integer': int,
    'bool': bool,
    'optional_str': Optional[str],  # noqa: UP045
    'Optional[str]': Optional[str],  # noqa: UP045
    'list': list,
    'List': list,
    'dict': dict[str, Any],
    'Dict': dict[str, Any],
    'float': float,
}


def _build_literal_enum(name: str, values: list[Any]) -> type[Enum]:
    # The enum class name enters the compiled model's JSON schema and
    # therefore canonical structured-output identity. Python hash() is
    # process-salted, so the name must be content-derived: a bounded prefix
    # of the sha256 over deterministic value content. Distinct finite JSON
    # scalar sets have no declaration-order meaning. Equality aliases retain
    # their order: Python Enum uses the first equal member's exact value/type.
    # Other runtime literal domains retain their existing compiler behavior.
    import hashlib as _hashlib
    import json as _json
    import math as _math

    scalar_set = all(
        type(value) in (type(None), bool, int, float, str)
        and (type(value) is not float or _math.isfinite(value))
        for value in values
    )
    if scalar_set and len(set(values)) == len(values):
        values = sorted(
            values,
            key=lambda value: _json.dumps(
                value, ensure_ascii=True, separators=(",", ":"), allow_nan=False,
            ),
        )

    content = _json.dumps(
        values, ensure_ascii=False, separators=(",", ":"), default=repr
    )
    digest_prefix = _hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    enum_name = f"{name}Enum_{digest_prefix}"
    enum_members = {f"VALUE_{i}": value for i, value in enumerate(values)}
    return Enum(enum_name, enum_members)  # type: ignore[return-value]


def _resolve_named_type(
    type_name: str,
    available_models: Mapping[str, type],
    alias_defs: dict[str, dict[str, Any]],
    alias_cache: dict[str, Any],
    stack: set[str] | None = None,
) -> Any:
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("Empty type reference")

    if normalized in TYPE_MAP:
        return TYPE_MAP[normalized]
    if normalized in available_models:
        return available_models[normalized]
    if normalized not in alias_defs:
        raise ValueError(f"Unknown type reference: {normalized}")

    if normalized in alias_cache:
        return alias_cache[normalized]

    stack = set(stack or set())
    if normalized in stack:
        raise ValueError(f"Circular type alias reference: {normalized}")
    stack.add(normalized)

    alias_def = alias_defs[normalized]
    alias_type = str(alias_def.get("type", "")).strip()

    if alias_type == "literal":
        values = alias_def.get("values") or []
        if not values:
            raise ValueError(f"Literal alias '{normalized}' requires non-empty values")
        resolved = _build_literal_enum(normalized, values)
    elif alias_type == "union":
        variants = alias_def.get("variants") or []
        if not isinstance(variants, list) or not variants:
            raise ValueError(f"Union alias '{normalized}' requires non-empty variants")
        resolved_types = []
        optional_variant = False
        for variant in variants:
            variant_key = str(variant or "").strip()
            if variant_key.lower() in {"null", "none"}:
                optional_variant = True
                continue
            resolved_types.append(
                _resolve_named_type(
                    variant_key,
                    available_models,
                    alias_defs,
                    alias_cache,
                    stack,
                )
            )
        if not resolved_types:
            raise ValueError(f"Union alias '{normalized}' must include at least one non-null variant")
        unique_types = []
        for resolved_type in resolved_types:
            if resolved_type not in unique_types:
                unique_types.append(resolved_type)
        base_type = unique_types[0] if len(unique_types) == 1 else Union[tuple(unique_types)]  # type: ignore[misc]  # noqa: UP007
        resolved = Optional[base_type] if optional_variant else base_type  # type: ignore[arg-type]  # noqa: UP045
    else:
        raise ValueError(f"Unsupported alias type: {alias_type}")

    alias_cache[normalized] = resolved
    stack.remove(normalized)
    return resolved


def _inline_schema_refs(node: Any, defs: dict[str, Any], stack: set[str] | None = None) -> Any:
    if stack is None:
        stack = set()

    if isinstance(node, dict):
        ref = node.get('$ref')
        if isinstance(ref, str) and ref.startswith('#/$defs/'):
            key = ref.split('/')[-1]
            if key in stack:
                return {k: _inline_schema_refs(v, defs, stack) for k, v in node.items() if k != '$ref'}
            if key in defs:
                stack.add(key)
                resolved = _inline_schema_refs(defs[key], defs, stack)
                stack.remove(key)
                remainder = {k: _inline_schema_refs(v, defs, stack) for k, v in node.items() if k != '$ref'}
                if remainder:
                    merged = dict(resolved)
                    merged.update(remainder)
                    return merged
                return resolved
        return {k: _inline_schema_refs(v, defs, stack) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline_schema_refs(item, defs, stack) for item in node]
    return node


def _add_additional_properties(schema: Any) -> Any:
    """Recursively normalize object schemas for OpenAI strict structured outputs."""
    if isinstance(schema, dict):
        # OpenAI strict structured outputs require every object schema to:
        # 1. set additionalProperties explicitly
        # 2. provide a required array that includes every declared property
        if schema.get('type') == 'object':
            if schema.get('additionalProperties') is True or 'additionalProperties' not in schema:
                schema['additionalProperties'] = False
            properties = schema.get('properties')
            if isinstance(properties, dict):
                schema['required'] = list(properties.keys())
            elif 'required' not in schema:
                schema['required'] = []

        # Recursively process all nested schemas
        return {k: _add_additional_properties(v) for k, v in schema.items()}
    elif isinstance(schema, list):
        return [_add_additional_properties(item) for item in schema]
    return schema


def _patch_model_schema(model_cls: type[BaseModel]) -> None:
    """Ensure JSON schema expands nested refs for OpenAI structured outputs."""

    if getattr(model_cls, "__mozaiks_schema_patched", False):
        return

    def _model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        schema = BaseModel.model_json_schema.__func__(cls, *args, **kwargs)  # type: ignore[attr-defined]
        defs = schema.pop('$defs', None)
        if isinstance(defs, dict) and defs:
            schema = _inline_schema_refs(schema, defs)
        # Add additionalProperties: false to all object types for OpenAI strict mode
        schema = _add_additional_properties(schema)
        return schema

    model_cls.model_json_schema = classmethod(_model_json_schema)  # type: ignore[assignment]
    setattr(model_cls, "__mozaiks_schema_patched", True)


def _is_pydantic_model(value: Any) -> bool:
    try:
        return isinstance(value, type) and issubclass(value, BaseModel)
    except Exception:
        return False


def _strictify_response_annotation(annotation: Any) -> Any:
    origin = get_origin(annotation)

    if _is_pydantic_model(annotation):
        return get_provider_response_model(annotation)

    try:
        if isinstance(annotation, type) and issubclass(annotation, Enum):
            values = tuple(member.value for member in annotation)
            if values:
                return Literal[values]  # type: ignore[valid-type]
    except Exception:
        pass

    if origin in (list, list):
        args = get_args(annotation)
        if not args:
            return annotation
        return list[_strictify_response_annotation(args[0])]  # type: ignore[valid-type]

    if origin in (set, set):
        args = get_args(annotation)
        if not args:
            return annotation
        return set[_strictify_response_annotation(args[0])]  # type: ignore[valid-type]

    if origin in (tuple, tuple):
        args = get_args(annotation)
        if not args:
            return annotation
        return tuple[tuple(_strictify_response_annotation(arg) for arg in args)]  # type: ignore[misc]

    if origin in _UNION_ORIGINS:
        strict_args = tuple(_strictify_response_annotation(arg) for arg in get_args(annotation))
        return Union[strict_args]  # type: ignore[misc]  # noqa: UP007

    return annotation


def _omit_generated_field_titles(schema: dict[str, Any]) -> None:
    """Drop only the label Pydantic derives from a strict wire field's own name."""
    for name, field in schema.get("properties", {}).items():
        if field.get("title") == name.title().replace("_", " ").strip():
            del field["title"]


def task_response_model(
    canonical: type[BaseModel], *, mode: str | None = None, inactive: str | None = None,
    required_nulls: tuple[str, ...] = (), omit_list: str | None = None, compact_files: str | None = None,
) -> type[BaseModel]:
    """Narrow a worker response to its assigned mode or owned fields."""
    key = (mode, inactive, omit_list, compact_files, *required_nulls)
    models = _task_response_models.setdefault(canonical, {})
    cached = models.get(key)
    if cached is not None:
        return cached
    fields = {name: (field.annotation, field) for name, field in canonical.model_fields.items()}
    for name in required_nulls or ((inactive,) if inactive else ()):
        if canonical.model_fields[name].default is not None:
            raise ValueError(f"{canonical.__name__}.{name} no longer defaults to null")
    if omit_list is not None:
        field = canonical.model_fields[omit_list]
        if mode is not None or inactive is not None or omit_list in required_nulls:
            raise ValueError("List omission cannot select a mode or require the omitted field")
        if not field.is_required() or get_origin(field.annotation) is not list or canonical.model_config.get("extra") != "forbid":
            raise ValueError(f"{canonical.__name__}.{omit_list} must be a required list on a closed model")
        del fields[omit_list]
    # Both constraints belong to one cached model under the canonical owner.
    if compact_files:
        if mode or inactive or omit_list or required_nulls:
            raise ValueError("File projection requires a standalone response")
        field = canonical.model_fields[compact_files]
        item, = get_args(field.annotation)
        if get_origin(field.annotation) is not list or item.model_config.get("extra") != "forbid":
            raise ValueError("File projection requires a closed list item")
        # Keep the complete item available for authored metadata. Cache only
        # schema shapes, never a particular assignment's paths or defaults.
        projections = _task_response_models.setdefault(item, {})
        if ("source",) not in projections:
            # Give the two strict object alternatives distinct leading keys.
            source_fields = {k: (item.model_fields[k].annotation, item.model_fields[k]) for k in ("content", "path")}
            projections[("source",)] = create_model(
                f"{item.__name__}Source", __config__=item.model_config, **source_fields,
            )
        source = projections[("source",)]
        fields[compact_files] = (list[source | item], field)  # type: ignore[valid-type]
    elif required_nulls:
        if mode is not None or inactive is not None:
            raise ValueError("Explicit null projection cannot also select a worker mode")
        for name in required_nulls:
            fields[name] = (type(None), Field(...))
    elif omit_list is None:
        field = canonical.model_fields["mode"]
        allowed = field.annotation
        if not isinstance(allowed, type) or not issubclass(allowed, Enum) or mode not in {v.value for v in allowed}:
            raise ValueError(f"Undeclared {canonical.__name__} mode {mode}")
        fields["mode"] = (_build_literal_enum("Literal", [mode]), field)
        if inactive:
            del fields[inactive]
    model: type[BaseModel] = create_model(canonical.__name__, __config__=canonical.model_config, **fields)  # type: ignore[call-overload]
    models[key] = model
    return model


def get_provider_response_model(model_cls: type[BaseModel]) -> type[BaseModel]:
    """Build/cache the OpenAI wire model without changing its acceptance model.

    Required-field strengthening and schema ref/object formatting belong only
    to this separately compiled provider projection. Workflow model caches
    retain the unpatched acceptance classes regardless of invocation order.
    """
    cached = _provider_response_model_cache.get(model_cls)
    if cached is not None:
        return cached

    fields: dict[str, tuple[Any, Any]] = {}
    for field_name, field_info in getattr(model_cls, "model_fields", {}).items():
        raw_annotation = getattr(field_info, "annotation", Any)
        field_annotation = _strictify_response_annotation(raw_annotation)
        field_kwargs: dict[str, Any] = {}
        description = getattr(field_info, "description", None)
        if (
            isinstance(description, str)
            and description.strip()
            and not _is_pydantic_model(field_annotation)
        ):
            field_kwargs["description"] = description
        fields[field_name] = (field_annotation, Field(..., **field_kwargs))

    # The wire projection's advertised JSON schema already declares
    # additionalProperties: false at every object level; its local parse must
    # honor the same claim. Otherwise a permissive provider-side parse becomes
    # the first lossy normalization: extras are stripped before the exact
    # runtime acceptance model ever sees the original candidate.
    # AG2 builds the request through TypeAdapter, bypassing model_json_schema.
    # Keep the model title for AG2's response name and every authored description.
    config = ConfigDict(extra="forbid", json_schema_extra=_omit_generated_field_titles)
    strict_model = create_model(model_cls.__name__, __config__=config, **fields)  # type: ignore[call-overload]
    _patch_model_schema(strict_model)
    _provider_response_model_cache[model_cls] = strict_model
    return strict_model


def _find_open_ended_type_path(
    annotation: Any,
    *,
    path: str,
    visited_models: set[type[BaseModel]] | None = None,
) -> str | None:
    """Return the first path with an untyped value or open-ended object."""
    visited_models = visited_models or set()

    origin = get_origin(annotation)
    if annotation is Any or annotation in (dict, list, set, tuple) or origin is dict:
        return path

    if origin in (list, set, tuple):
        args = get_args(annotation)
        if not args:
            return path
        for arg in args:
            found = _find_open_ended_type_path(
                arg,
                path=f"{path}[]",
                visited_models=visited_models,
            )
            if found:
                return found
        return None

    if origin in _UNION_ORIGINS:
        for arg in get_args(annotation):
            if arg is type(None):
                continue
            found = _find_open_ended_type_path(
                arg,
                path=path,
                visited_models=visited_models,
            )
            if found:
                return found
        return None

    if _is_pydantic_model(annotation):
        model_cls = annotation
        if model_cls in visited_models:
            return None
        visited_models.add(model_cls)
        try:
            model_fields = getattr(model_cls, "model_fields", {})
        except Exception:
            model_fields = {}
        for field_name, field_info in model_fields.items():
            field_annotation = getattr(field_info, "annotation", None)
            found = _find_open_ended_type_path(
                field_annotation,
                path=f"{path}.{field_name}",
                visited_models=visited_models,
            )
            if found:
                return found
        return None

    return None


def supports_provider_response_format(model_cls: type[BaseModel]) -> tuple[bool, str | None]:
    """Return whether a model is safe for provider-enforced strict response_format.

    Open-ended objects, untyped arrays, and Any values must not be sent as
    provider response_format schemas. Runtime-side parsing may still use them.
    """
    offending_path = _find_open_ended_type_path(model_cls, path=model_cls.__name__)
    if offending_path:
        return False, offending_path
    return True, None


def _build_field(field_kwargs: dict[str, Any]) -> Any:
    if 'default' in field_kwargs:
        default = field_kwargs.pop('default')
        return Field(default, **field_kwargs)
    return Field(..., **field_kwargs)


def resolve_field_type(
    field_def: dict[str, Any],
    available_models: Mapping[str, type],
    alias_defs: dict[str, dict[str, Any]] | None = None,
    alias_cache: dict[str, Any] | None = None,
) -> tuple[Any, Any]:
    alias_defs = alias_defs or {}
    alias_cache = alias_cache or {}
    field_type_str = str(field_def.get('type', '')).strip()
    field_kwargs: dict[str, Any] = {}
    if 'description' in field_def:
        field_kwargs['description'] = field_def['description']
    if 'default' in field_def:
        field_kwargs['default'] = field_def['default']
    if field_type_str == 'optional_dict':
        if 'default' not in field_kwargs:
            field_kwargs['default'] = None
        return Optional[dict[str, Any]], _build_field(field_kwargs)  # type: ignore[return-value]  # noqa: UP045
    # Primitive
    if field_type_str in {'list', 'optional_list'}:
        items_type = field_def.get('items')
        if not items_type:
            raise ValueError("List type requires 'items'")
        if isinstance(items_type, str):
            item_type = _resolve_named_type(items_type, available_models, alias_defs, alias_cache)
            base = list[item_type]  # type: ignore[valid-type]
        else:
            raise ValueError("Unsupported list items spec")
        if field_type_str == 'optional_list':
            if 'default' not in field_kwargs:
                field_kwargs['default'] = None
            return Optional[base], _build_field(field_kwargs)  # type: ignore[return-value]  # noqa: UP045
        return base, _build_field(field_kwargs)  # type: ignore[return-value]
    if field_type_str in TYPE_MAP:
        if field_type_str in ('optional_str', 'Optional[str]') and 'default' not in field_kwargs:
            field_kwargs['default'] = None
        return TYPE_MAP[field_type_str], _build_field(field_kwargs)
    # Literal -> Enum
    if field_type_str == 'literal':
        values = field_def.get('values') or []
        if not values:
            raise ValueError("Literal type requires 'values'")
        LiteralEnum = _build_literal_enum("Literal", values)
        return LiteralEnum, _build_field(field_kwargs)
    # list type
    # dict primitive support (already mapped in TYPE_MAP earlier, but handle explicit 'dict' path if missed)
    if field_type_str == 'dict':
        return dict[str, Any], _build_field(field_kwargs)  # type: ignore
    if field_type_str == 'union':
        variants = field_def.get('variants') or []
        if not isinstance(variants, list) or not variants:
            raise ValueError("Union type requires 'variants'")
        resolved_types = []
        optional_variant = False
        for variant in variants:
            if isinstance(variant, str):
                variant_key = variant.strip()
                if variant_key.lower() in ('null', 'none'):
                    optional_variant = True
                    continue
                resolved_types.append(
                    _resolve_named_type(variant_key, available_models, alias_defs, alias_cache)
                )
                continue
            raise ValueError(f"Unknown union variant: {variant}")
        if not resolved_types:
            raise ValueError("Union type must include at least one non-null variant")
        unique_types = []
        for rtype in resolved_types:
            if rtype not in unique_types:
                unique_types.append(rtype)
        base_type = unique_types[0] if len(unique_types) == 1 else Union[tuple(unique_types)]  # type: ignore[misc]  # noqa: UP007
        if optional_variant:
            base_type = Optional[base_type]  # type: ignore[assignment]  # noqa: UP045
            if 'default' not in field_kwargs:
                field_kwargs['default'] = None
        return base_type, _build_field(field_kwargs)
    # direct model ref
    if field_type_str in available_models or field_type_str in alias_defs:
        return _resolve_named_type(field_type_str, available_models, alias_defs, alias_cache), _build_field(field_kwargs)
    # list[Model]
    if field_type_str.startswith('list[') and field_type_str.endswith(']'):
        inner = field_type_str[5:-1].strip()
        inner_type = _resolve_named_type(inner, available_models, alias_defs, alias_cache)
        return list[inner_type], _build_field(field_kwargs)  # type: ignore
    raise ValueError(f"Unknown field type: {field_type_str}")

def build_models_from_config(
    models_config: dict[str, Any], *, exact_model_ids: frozenset[str] = frozenset(),
) -> dict[str, type[BaseModel]]:
    """Compile provider-neutral acceptance models from workflow declarations.

    Declared defaults and optional fields remain truthful in the model and
    its ordinary Pydantic schema. Provider response-format preparation is
    performed separately by ``get_provider_response_model``. Explicit exact
    model identities configure acceptance closure at construction, before any
    dependent model captures the child's validation/schema definition.
    """
    if not models_config:
        return {}
    models: dict[str, type[BaseModel]] = {}
    alias_defs: dict[str, dict[str, Any]] = {
        name: mdef
        for name, mdef in models_config.items()
        if isinstance(mdef, dict) and mdef.get("type") in {"literal", "union"}
    }
    alias_cache: dict[str, Any] = {}
    pending: list[tuple[str, dict[str, Any]]] = []
    # first pass
    for name, mdef in models_config.items():
        if mdef.get('type') != 'model':
            continue
        fields: dict[str, tuple[Any, Any]] = {}
        unresolved = False
        for fname, fdef in (mdef.get('fields') or {}).items():
            try:
                ftype, fld = resolve_field_type(fdef, models, alias_defs, alias_cache)
                fields[fname] = (ftype, fld)
            except ValueError:
                unresolved = True
                break
        if unresolved:
            pending.append((name, mdef))
        else:
            model_cls = create_model(
                name,
                __config__=ConfigDict(extra="forbid") if name in exact_model_ids else None,
                **fields,
            )  # type: ignore[call-overload]
            models[name] = model_cls
    # iterative resolution
    for _ in range(len(pending)):
        remaining: list[tuple[str, dict[str, Any]]] = []
        for name, mdef in pending:
            fields: dict[str, tuple[Any, Any]] = {}
            unresolved = False
            for fname, fdef in (mdef.get('fields') or {}).items():
                try:
                    ftype, fld = resolve_field_type(fdef, models, alias_defs, alias_cache)
                    fields[fname] = (ftype, fld)
                except ValueError:
                    unresolved = True
                    break
            if unresolved:
                remaining.append((name, mdef))
            else:
                model_cls = create_model(
                    name,
                    __config__=ConfigDict(extra="forbid") if name in exact_model_ids else None,
                    **fields,
                )  # type: ignore[call-overload]
                models[name] = model_cls
        pending = remaining
        if not pending:
            break
    if pending:
        raise ValueError(f"Unresolved model dependencies: {[n for n,_ in pending]}")
    return models

def load_workflow_structured_outputs(workflow_name: str) -> tuple[dict[str, type[BaseModel]], dict[str, type[BaseModel]]]:
    """Load structured outputs configuration for a workflow."""
    from ..workflow_manager import workflow_manager

    if workflow_name in _workflow_models:
        # Ensure structured agents cache is initialized before returning cached models.
        if workflow_name not in _workflow_structured_agents:
            _workflow_structured_agents[workflow_name] = set(_workflow_registries.get(workflow_name, {}).keys())
        return _workflow_models[workflow_name], _workflow_registries[workflow_name]
    
    # Load workflow configuration
    workflow_config = workflow_manager.get_config(workflow_name)
    if not workflow_config:
        raise ValueError(f"No configuration found for workflow: {workflow_name}")
    
    structured_config = workflow_config.get('structured_outputs', {})
    
    models_config = structured_config.get('models', {})
    registry_config = structured_config.get('registry', {})
    
    if not models_config:
        # No structured outputs defined - this is valid
        _workflow_models[workflow_name] = {}
        _workflow_registries[workflow_name] = {}
        _workflow_structured_agents[workflow_name] = set()
        return {}, {}
    
    # Build models from json config. Runtime acceptance is EXACT: every
    # declared model id compiles with closed-object acceptance so unknown
    # candidate fields reject instead of being silently discarded. Nested
    # named models become exact before any parent captures their definition
    # (build_models_from_config applies closure at construction).
    models = build_models_from_config(
        models_config, exact_model_ids=frozenset(models_config)
    )
    
    # Build registry mapping agent names to models
    registry = {}
    for agent_name, model_name in registry_config.items():
        if model_name is None:
            continue
        if model_name not in models:
            raise ValueError(f"Registry references unknown model '{model_name}' for agent '{agent_name}'")
        registry[agent_name] = models[model_name]
    
    # Cache results
    _workflow_models[workflow_name] = models
    _workflow_registries[workflow_name] = registry
    _workflow_structured_agents[workflow_name] = set(registry.keys())
    
    return models, registry

def invalidate_workflow_structured_outputs(workflow_name: str) -> None:
    """Drop all compiled structured-output state for one workflow.

    The workflow manager calls this whenever it reloads or unloads a
    workflow's configuration so compiled Pydantic models never outlive the
    config they were built from. Cache keys preserve the raw casing callers
    passed to load_workflow_structured_outputs, while the manager normalizes
    names to lowercase, so matching here is case-insensitive.
    """
    normalized = str(workflow_name or "").strip().lower()
    if not normalized:
        return
    stale_keys = {key for key in _workflow_models if key.lower() == normalized}
    for key in stale_keys:
        for model_cls in _workflow_models[key].values():
            _provider_response_model_cache.pop(model_cls, None)
            for projection in _task_response_models.pop(model_cls, {}).values():
                _provider_response_model_cache.pop(projection, None)
    for cache in (_workflow_models, _workflow_registries, _workflow_structured_agents):
        for key in [k for k in cache if k.lower() == normalized]:
            del cache[key]


def invalidate_all_workflow_structured_outputs() -> None:
    """Drop all compiled structured-output state for every workflow."""
    _workflow_models.clear()
    _workflow_registries.clear()
    _workflow_structured_agents.clear()
    _provider_response_model_cache.clear()
    _task_response_models.clear()


def get_structured_outputs_for_workflow(workflow_name: str) -> dict[str, type]:
    """Get structured outputs registry for a specific workflow."""
    _, registry = load_workflow_structured_outputs(workflow_name)
    return registry

# ---------------------------------------------------------------------------
# NEW HELPER TAG / INTROSPECTION FUNCTIONS
# ---------------------------------------------------------------------------
def agent_has_structured_output(workflow_name: str, agent_name: str) -> bool:
    """Boolean helper to check if an agent is registered for structured outputs."""
    load_workflow_structured_outputs(workflow_name)
    return agent_name in _workflow_structured_agents.get(workflow_name, set())

def get_structured_output_model_fields(workflow_name: str, agent_name: str) -> dict[str, str]:
    """Return a mapping of field_name -> python_type_name for an agent's model.

    Useful for embedding lightweight schema hints in events or persistence so
    the frontend can render structured outputs without needing full Pydantic
    model objects.
    """
    registry = get_structured_outputs_for_workflow(workflow_name)
    model_cls = registry.get(agent_name)
    if not model_cls:
        return {}
    try:
        # Pydantic v2: model_fields contains field info
        return {fname: getattr(finfo.annotation, '__name__', str(finfo.annotation)) for fname, finfo in getattr(model_cls, 'model_fields', {}).items()}  # type: ignore[attr-defined]
    except Exception:
        try:  # fallback for models without pydantic v2 field metadata
            return {fname: type(getattr(model_cls, fname)).__name__ for fname in dir(model_cls) if not fname.startswith('_')}
        except Exception:
            return {}


async def get_llm_for_workflow(
    workflow_name: str,
    flow: str = "base",
    agent_name: str | None = None,
    *,
    extra_config: dict | None = None,
) -> tuple:
    """Create LLM config for an agent with optional structured response model."""
    from ..llm_config import get_llm_config
    
    try:
        structured_registry = get_structured_outputs_for_workflow(workflow_name)
        lookup_key = agent_name or flow
        
        if lookup_key in structured_registry:
            model_cls = structured_registry[lookup_key]
            supports_strict, offending_path = supports_provider_response_format(model_cls)
            if supports_strict:
                return await get_llm_config(
                    response_format=get_provider_response_model(model_cls),
                    extra_config=extra_config,
                )

            logger.warning(
                "[STRUCTURED_OUTPUTS] Provider strict response_format disabled for %s/%s (%s uses an untyped value or open-ended object)",
                workflow_name,
                lookup_key,
                offending_path,
            )
            return await get_llm_config(extra_config=extra_config)
    except (ValueError, FileNotFoundError):
        pass
    
    # Fallback to plain LLM config
    return await get_llm_config(extra_config=extra_config)
