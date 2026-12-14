"""Close generated page reads against the declared module action response."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, TypeGuard

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError


def schema_at_path(schema: Any, path: Any) -> dict[str, Any] | None:
    """Resolve the object paths supported by page value/data key bindings."""
    if not isinstance(path, str) or not path:
        return None
    for key in path.split("."):
        if not isinstance(schema, dict):
            return None
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            return None
        schema = properties.get(key)
    return schema if isinstance(schema, dict) else None


def schema_field_paths(schema: Any, prefix: str = "") -> list[str]:
    """Enumerate declared response paths without guessing fields or resolving refs."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return []
    paths: list[str] = []
    for key, child in sorted(properties.items()):
        path = f"{prefix}.{key}" if prefix else str(key)
        paths.append(path)
        paths.extend(schema_field_paths(child, path))
    return paths


def contract_key_for_endpoint(endpoint: Any) -> str | None:
    """Return ``module/action`` for a compiled module endpoint, else None."""
    if isinstance(endpoint, str) and endpoint.startswith("/api/modules/"):
        return endpoint.removeprefix("/api/modules/")
    return None


def iter_data_bound_sections(document: Any) -> Iterator[tuple[dict[str, Any], str | None, str]]:
    """Yield every section with the data contract it reads, inherited from containers.

    A section that names its own ``api_endpoint`` binds to that contract; a
    section without one inherits its container's. A non-module endpoint binds
    to nothing. The location string names the page and section ids.
    """

    def visit(sections: Any, location: str, inherited_key: str | None) -> Iterator[tuple[dict[str, Any], str | None, str]]:
        for section in sections if isinstance(sections, list) else []:
            if not isinstance(section, dict) or not isinstance(section.get("config"), dict):
                continue
            config = section["config"]
            section_location = f"{location}/{section.get('id') or '<no-id>'}"
            contract_key = inherited_key
            if isinstance(config.get("api_endpoint"), str):
                contract_key = contract_key_for_endpoint(config["api_endpoint"])
            yield section, contract_key, section_location
            yield from visit(config.get("children"), section_location, contract_key)

    if isinstance(document, dict):
        yield from visit(document.get("sections"), str(document.get("name") or "page"), None)


def section_metrics(section: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """Return the metric items a section renders with their location suffixes."""
    config = section.get("config")
    if not isinstance(config, dict):
        return []
    primitive = section.get("primitive")
    if primitive == "SummaryStrip":
        return [
            (metric, f".items[{index}]")
            for index, metric in enumerate(config.get("items") or [])
            if isinstance(metric, dict)
        ]
    if primitive == "Metric":
        return [(config, "")]
    return []


def schema_declares_array(schema: Any) -> TypeGuard[dict[str, Any]]:
    """Recognize the array types emitted by the canonical output materializer."""
    return isinstance(schema, dict) and schema.get("type") in (
        "array", ["array", "null"], ["null", "array"],
    )


def page_data_binding_errors(document: Any, contracts: dict[str, dict[str, Any]]) -> list[str]:
    """Validate compiled Metric/SummaryStrip and table fields, including inherited data."""
    failures: list[str] = []

    def fail(location: str, key: Any, contract_key: str, schema: Any, requirement: str) -> None:
        valid = ", ".join(schema_field_paths(schema)) or "(none declared)"
        failures.append(
            f"{location}: '{key}' {requirement} in '{contract_key}' output_schema. Valid fields: {valid}."
        )

    for section, contract_key, section_location in iter_data_bound_sections(document):
        action = contracts.get(contract_key or "")
        if action is None or not contract_key:
            continue
        config = section["config"]
        outputs = action.get("output_schema")
        for metric, suffix in section_metrics(section):
            metric_location = f"{section_location}{suffix}"
            if not metric.get("value_key") and metric.get("value") is None:
                fail(f"{metric_location}.value_key", metric.get("value_key"), contract_key, outputs,
                     "must select a declared response field when no static value is supplied")
            for field in ("value_key", "detail_key", "trend_key"):
                key = metric.get(field)
                if key is not None and schema_at_path(outputs, key) is None:
                    fail(f"{metric_location}.{field}", key, contract_key, outputs, "is not declared")
        if section.get("primitive") in {"DataTable", "ResourceTable"}:
            key = config.get("data_key")
            rows = schema_at_path(outputs, key) if key else outputs
            if not schema_declares_array(rows):
                fail(f"{section_location}.data_key", key, contract_key, outputs, "must select a declared array")
            else:
                item_schema = rows.get("items")
                properties = item_schema.get("properties", {}) if isinstance(item_schema, dict) else {}
                for column in config.get("columns") or []:
                    column_key = column.get("key") if isinstance(column, dict) else column
                    if column_key not in properties:
                        valid = ", ".join(sorted(properties)) or "(none declared)"
                        failures.append(
                            f"{section_location}.columns: '{column_key}' is not a declared row field in "
                            f"'{contract_key}' output_schema. Valid fields: {valid}."
                        )
            if config.get("total_key") is not None:
                total = schema_at_path(outputs, config["total_key"])
                if total is None or total.get("type") != "integer":
                    fail(f"{section_location}.total_key", config["total_key"], contract_key, outputs,
                         "must select a declared integer")
    return failures


def _has_schema_reference(value: Any) -> bool:
    if isinstance(value, dict):
        return any(key in value for key in ("$ref", "$dynamicRef", "$recursiveRef")) or any(
            _has_schema_reference(item) for item in value.values()
        )
    return isinstance(value, list) and any(_has_schema_reference(item) for item in value)


def _required_output_type(schema: Any, key_path: Any, expected: str) -> bool:
    if not isinstance(key_path, str) or not key_path:
        return False
    for key in key_path.split("."):
        if not isinstance(schema, dict) or schema.get("type") != "object":
            return False
        properties = schema.get("properties")
        if not isinstance(properties, dict) or key not in (schema.get("required") or []):
            return False
        schema = properties.get(key)
    if not isinstance(schema, dict) or schema.get("type") != expected:
        return False
    if expected == "array":
        items = schema.get("items")
        return isinstance(items, dict) and items.get("type") == "object"
    return True


# Every request a server-paged table sends, even with its search box off.
TABLE_QUERY_INPUTS = (("page", "integer"), ("page_size", "integer"), ("search", "string"))


TABLE_PRIMITIVES = frozenset({"DataTable", "ResourceTable"})


def planned_table_bindings(app_build_plan: Any) -> frozenset[tuple[str, str]]:
    """Declarative table bindings. Custom React pages can retain hints but supply their own query."""
    pages = app_build_plan.get("pages") if isinstance(app_build_plan, dict) else None
    return frozenset(
        (source["module_id"], source["action_id"])
        for page in pages or [] if isinstance(page, dict) and page.get("ui_surface") != "custom_react_page"
        for section in page.get("sections_hint") or []
        if isinstance(section, dict) and section.get("primitive") in TABLE_PRIMITIVES
        and isinstance(source := section.get("data_source"), dict)
        and isinstance(source.get("module_id"), str) and isinstance(source.get("action_id"), str)
    )


def _required_properties(schema: Any) -> dict[str, Any]:
    """Required properties by name, from JSON Schema or the contract task's typed {name, type, required} rows."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(properties, list):
        return {
            row["name"]: row for row in properties
            if isinstance(row, dict) and isinstance(row.get("name"), str) and row.get("required") is True
        }
    if not isinstance(properties, dict) or not isinstance(required := schema.get("required"), list):
        return {}
    # JSON Schema can require a name even without a corresponding properties entry.
    return {name: properties.get(name) for name in required if isinstance(name, str)}


def _table_required_input_error(schema: dict[str, Any]) -> str | None:
    extra = _required_properties(schema).keys() - {name for name, _ in TABLE_QUERY_INPUTS}
    if not extra:
        return None
    return (
        f"Server-paged tables cannot supply required inputs: {', '.join(sorted(extra))}. "
        "They send only page, page_size and search. Preserve approved filters and access restrictions. "
        "If these inputs are required by design, repair the approved plan before changing the binding."
    )


def _named_properties(schema: Any) -> dict[str, Any]:
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(properties, list):
        return {row["name"]: row for row in properties if isinstance(row, dict) and isinstance(row.get("name"), str)}
    return properties if isinstance(properties, dict) else {}


def _returns_rows_and_total(schema: Any, depth: int = 0) -> bool:
    """A response object requiring a row array beside an integer total, at most three levels down.

    This is the envelope ``_declares_paged_rows`` recognizes; the table's data_key
    is not chosen yet when the module contract is written.
    """
    required = _required_properties(schema)
    total = required.get("total")
    if isinstance(total, dict) and total.get("type") == "integer" and any(
        isinstance(row, dict) and row.get("type") == "array" for name, row in required.items() if name != "total"
    ):
        return True
    return depth < 3 and any(
        isinstance(row, dict) and row.get("type") == "object" and _returns_rows_and_total(row, depth + 1)
        for row in required.values()
    )


def paged_read_query_error(action: Any) -> str | None:
    """A table-bound paged list read must accept the whole query a server-paged table sends.

    Call it only for actions the approved plan binds to a table section
    (``planned_table_bindings``). Page review requires a server-paged table for
    integer page and page_size inputs with a required row array and integer total,
    and that table always sends search. Run 35 (#1198) planned "My Reservations"
    as a DataTable over list_my_reservations, declared without search; the page
    task had no binding left and the build failed after four attempts. The module
    contract task owns the action, so the contract is refused there instead.
    """
    if not isinstance(action, dict):
        return None
    inputs = _named_properties(action.get("input_schema"))
    if any(not isinstance(inputs.get(name), dict) or inputs[name].get("type") != "integer"
           for name in ("page", "page_size")):
        return None
    if not _returns_rows_and_total(action.get("output_schema")):
        return None
    if error := _table_required_input_error(action["input_schema"]):
        return error
    search = inputs.get("search")
    if isinstance(search, dict) and search.get("type") == "string":
        return None
    return (
        "the approved plan shows it in a table, and it takes integer page and page_size and returns rows "
        "with a total, so page review requires a server-paged table, which always sends page, page_size "
        "and search (string). Declare search (string) in input_schema.properties; the service may ignore "
        "it when the read has nothing to search."
    )


def _server_table_contract_error(config: dict[str, Any], action: dict[str, Any]) -> str | None:
    surface = action.get("api_surface")
    if surface is not None and not isinstance(surface, str):
        return "Server paging requires a valid module action surface."
    if surface in {"internal", "admin_internal"}:
        return "Server paging cannot bind an internal-only module action."
    inputs, outputs = action.get("input_schema"), action.get("output_schema")
    if not isinstance(inputs, dict) or not isinstance(outputs, dict):
        return "Server paging requires the generated action's input and output schemas."
    try:
        if _has_schema_reference(inputs) or _has_schema_reference(outputs):
            return "Server paging requires inline query and response schemas; schema references are unsupported."
        Draft202012Validator.check_schema(inputs)
        Draft202012Validator.check_schema(outputs)
        properties = inputs.get("properties", {})
        for field, expected in TABLE_QUERY_INPUTS:
            declaration = properties.get(field, {})
            if declaration.get("type") != expected:
                return f"Server paging requires an explicit {expected} input named {field}."
        if error := _table_required_input_error(inputs):
            return error
        validator = Draft202012Validator(inputs)
        queries = [(1, ""), (2, "")]
        # The renderer shows the search box unless the table turns it off
        # (SectionRenderer: `search: config.search ?? true`), so an omitted
        # search sends typed text too.
        if config.get("search") is not False:
            queries.append((1, "a"))
        for page, search in queries:
            if not validator.is_valid({"page": page, "page_size": config.get("page_size"), "search": search}):
                return "The action schema rejects the table's initial, next-page or enabled text-search query."
        for field, expected in (("data_key", "array"), ("total_key", "integer")):
            if not _required_output_type(outputs, config.get(field), expected):
                suffix = " with explicitly typed object items" if expected == "array" else ""
                valid = ", ".join(schema_field_paths(outputs)) or "(none declared)"
                return f"Server paging {field} must resolve to a required {expected} response field{suffix}. Valid fields: {valid}."
    except (SchemaError, TypeError, ValueError, RecursionError, AttributeError):
        return "Server paging requires valid, inline action schemas."
    return None


def _declares_paged_rows(config: dict[str, Any], action: dict[str, Any]) -> bool:
    """Recognize explicit page inputs and a canonical rows/total envelope."""
    inputs = action.get("input_schema")
    properties = inputs.get("properties") if isinstance(inputs, dict) else None
    if not isinstance(properties, dict) or any(
        not isinstance(properties.get(name), dict) or properties[name].get("type") != "integer"
        for name in ("page", "page_size")
    ):
        return False
    outputs = action.get("output_schema")
    row_path = config.get("data_key")
    if not isinstance(row_path, str):
        return False
    rows = schema_at_path(outputs, row_path)
    if not schema_declares_array(rows):
        return False
    total_path = config.get("total_key") or (
        row_path.rsplit(".", 1)[0] + ".total" if "." in row_path else "total"
    )
    return _required_output_type(outputs, total_path, "integer")


def determined_server_paging(config: dict[str, Any], action: dict[str, Any], *, default_page_size: int) -> dict[str, Any]:
    """The paging keys a DataTable must gain when its read admits nothing but server paging.

    Client controls cannot reach later pages of a read that declares paged
    rows, so ``page_query_binding_errors`` refuses every other mode. When
    server mode, pagination, the canonical total key and an omitted page size
    together make a table that same check admits, the keys that differ are
    returned. Otherwise nothing is, and the check still names the gap: an
    optional or nullable envelope, a missing query input, or an explicit page
    size the read or the 1-100 bound rejects is a decision this fill does not
    make.
    """
    row_path = config.get("data_key")
    outputs = action.get("output_schema")
    total_key = config.get("total_key")
    if not isinstance(row_path, str):
        return {}
    if not (isinstance(total_key, str) and _required_output_type(outputs, total_key, "integer")):
        total_key = row_path.rsplit(".", 1)[0] + ".total" if "." in row_path else "total"
    page_size = default_page_size if config.get("page_size") is None else config["page_size"]
    candidate = {**config, "pagination_mode": "server", "pagination": True, "page_size": page_size, "total_key": total_key}
    if (
        type(page_size) is not int or not 1 <= page_size <= 100
        or not _declares_paged_rows(candidate, action)
        or _server_table_contract_error(candidate, action) is not None
    ):
        return {}
    return {
        key: candidate[key] for key in ("pagination_mode", "pagination", "page_size", "total_key")
        if config.get(key) != candidate[key]
    }


def page_query_binding_errors(document: Any, contracts: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Close table query behavior at producer admission and final verification."""
    failures: list[dict[str, str]] = []
    for section, key, location in iter_data_bound_sections(document):
        if section.get("primitive") not in {"DataTable", "ResourceTable"}:
            continue
        config = section["config"]
        action = contracts.get(key or "", {})
        server = config.get("pagination_mode") == "server"
        if not server and not _declares_paged_rows(config, action):
            continue
        errors = []
        if section.get("primitive") != "DataTable" or not server:
            errors.append(
                "The declared page/page_size inputs and rows/total response require DataTable "
                "with pagination_mode: server; client controls cannot reach later backend pages."
            )
        if server and (config.get("pagination") is not True
                       or type(config.get("page_size")) is not int or not 1 <= config["page_size"] <= 100):
            errors.append("Server paging requires pagination: true and integer page_size from 1 through 100.")
        compatibility = _server_table_contract_error(config, action)
        if compatibility:
            errors.append(compatibility)
        if errors:
            failures.append({"section": str(section.get("id") or "<no-id>"),
                             "error": f"{location} ({key or '(unresolved action)'}): " + " ".join(errors)})
    return failures
