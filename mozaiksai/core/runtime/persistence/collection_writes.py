"""Canonical generated write operations and client inputs for a collection."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

CANONICAL_WRITE_OPERATIONS = ("create", "update", "delete")
DATE_FIELD_TYPES = frozenset({"date", "datetime"})
_CLIENT_FIELD_TYPES = frozenset({"string", "boolean", "integer", "number", *DATE_FIELD_TYPES})
MANAGED_TIMESTAMP_FIELDS = frozenset({"created_at", "updated_at"})
SCOPE_FIELDS = frozenset({"app_id", "tenant_id", "workspace_id", "user_id"})
EXPECTED_UPDATED_AT = "expected_updated_at"


class RecordConflictError(Exception):
    """A selected row no longer satisfies the caller's write precondition."""


@dataclass(frozen=True)
class RecordVersion:
    module: str
    collection: str
    key: str
    identity: str
    stamp: datetime

    @classmethod
    def from_request(
        cls, module: str, collections: Iterable[Mapping[str, Any]], required: Collection[str], params: Mapping[str, Any],
    ) -> RecordVersion:
        target = checked_version_target(list(collections), required)
        if target is None:
            raise ValueError("Expected one versioned record")
        collection, key = target
        identity, value = params.get(key), params.get(EXPECTED_UPDATED_AT)
        if not isinstance(identity, str) or not identity.strip() or not isinstance(value, str):
            raise ValueError("Missing record identity or version")
        # Only accept the wire representation of a UTC instant at BSON precision.
        if not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3}0{0,3})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value,
        ):
            raise ValueError("Invalid record version")
        stamp = datetime.fromisoformat(value).astimezone(UTC)
        if stamp > datetime.max.replace(tzinfo=UTC) - timedelta(milliseconds=1):
            raise ValueError("Record version cannot advance")
        return cls(module, collection, key, identity, stamp)

    def condition(self, query: Mapping[str, Any]) -> dict[str, Any]:
        # Keep all domain predicates, even when the handler freshly reread the row.
        return {"$and": [dict(query), {self.key: self.identity, "updated_at": self.stamp}]}


class DataContractFieldError(ValueError):
    """A collection field or write declaration that needs revision."""


class MissingCreateDefaults(DataContractFieldError):
    """Required values outside the declared client inputs lack server defaults."""

    def __init__(self, collection: Mapping[str, Any], missing: set[str]) -> None:
        self.collection = collection
        self.fields = sorted(missing)
        super().__init__(
            f"collection {collection.get('name')!r} lifecycle.module_writes.create omits required fields "
            f"{self.fields}. Declare typed defaults on their field definitions. "
            "Keep server-assigned fields out of client inputs."
        )


def entity_identifier(entity: str) -> str:
    """Project a declared entity name such as ProjectMilestone to project_milestone."""
    if not isinstance(entity, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", entity):
        raise DataContractFieldError(f"Canonical writes require an identifier-safe entity name, got {entity!r}.")
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", entity).lower()
    return re.sub(r"_+", "_", snake)


def canonical_write_action_id(entity: str, operation: str) -> str:
    """Return a canonical action id within the named collection's module."""
    if operation not in CANONICAL_WRITE_OPERATIONS:
        raise ValueError(f"Unsupported canonical write operation {operation!r}; choose create, update or delete.")
    return f"{operation}_{entity_identifier(entity)}"


def record_id_field(collection: Mapping[str, Any], names: list[str]) -> str:
    """The generated id is the declared entity id, then id, then Mongo _id."""
    identifier = entity_identifier(str(collection.get("entity") or ""))
    for candidate in (f"{identifier}_id", "id"):
        if candidate in names and candidate != collection.get("owner_field"):
            return candidate
    return "_id"


def search_by_is_unique(collection: Mapping[str, Any], search_by: str) -> bool:
    """A unique index keys search_by alone within the scope every read already carries.

    Runtime persistence filters every read by the context app_id, and an owned
    collection's reads by its owner field unless a read grant widens them (an
    owned unique key is also compounded with the owner field before it is
    created). Those keys scope the index; once they are removed, search_by must
    be the only key left. The owner field counts as search_by only when an index
    keeps it to one record per owner, as the account split's per-user
    collections declare.
    """
    owner = collection.get("owner_field")
    scope = {"app_id"} | ({owner} if owner and owner != search_by and not collection.get("read_grant") else set())
    for index in collection.get("indexes") or []:
        if not isinstance(index, Mapping) or index.get("unique") is not True:
            continue
        keys = [key.get("field") for key in index.get("keys") or [] if isinstance(key, Mapping)]
        if [key for key in keys if key not in scope] == [search_by]:
            return True
    return False


@dataclass(frozen=True, slots=True)
class AssignedRecordId:
    field: str
    placeholder: str


def _eligible_record_alias(
    collection: Mapping[str, Any], fields: Mapping[str, Mapping[str, Any]], key: str,
) -> bool:
    if not key.endswith("_id") or key in SCOPE_FIELDS or key in {"_id", collection.get("owner_field")}:
        return False
    # Only an abbreviated entity ID, never e.g. external_id on an invoice.
    entity = collection.get("entity")
    if not isinstance(entity, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", entity):
        return False
    if not (entity_identifier(entity) + "_id").endswith("_" + key):
        return False
    lifecycle = collection.get("lifecycle")
    if not isinstance(lifecycle, Mapping) or lifecycle.get("write_mode") != "module_action":
        return False
    writes = lifecycle.get("module_writes")
    if (not isinstance(writes, list)
            or not all(isinstance(w, Mapping) and isinstance(w.get("fields"), list) for w in writes)
            or not any(w.get("operation") == "create" for w in writes)
            or any(key in w["fields"] for w in writes)):
        return False
    field = fields.get(key, {})
    return (
        field.get("type") == "string" and field.get("required") is True
        and not field.get("nullable") and not field.get("enum")
        and record_id_field(collection, list(fields)) == "_id" and search_by_is_unique(collection, key)
    )


def _declared_fields(collection: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {
        f["name"]: f for f in collection.get("fields") or []
        if isinstance(f, Mapping) and isinstance(f.get("name"), str)
    }


def assigned_record_id(collection: Mapping[str, Any]) -> AssignedRecordId | None:
    """Resolve one immutable ID alias at insert without changing the get selector."""
    fields = _declared_fields(collection)
    key = collection.get("search_by")
    if key is None:
        marked = [name for name, field in fields.items() if field.get("default") == "server-assigned"]
        if len(marked) != 1:
            return None
        key = marked[0]
    if not isinstance(key, str) or not _eligible_record_alias(collection, fields, key):
        return None
    default = fields[key].get("default")
    if default not in ("", "server-assigned"):
        return None
    return AssignedRecordId(key, default)


def fixed_record_aliases(collection: Mapping[str, Any]) -> list[str]:
    """A fixed default on an immutable, scope-unique ID collides on the second insert."""
    fields = _declared_fields(collection)
    assigned = assigned_record_id(collection)
    return [
        name for name, field in fields.items()
        if field.get("default") is not None and (assigned is None or name != assigned.field)
        and _eligible_record_alias(collection, fields, name)
    ]


def generated_lookup_id(collection: Mapping[str, Any]) -> str | None:
    """Only a declared search key can become a versioned lookup."""
    assigned = assigned_record_id(collection)
    return assigned.field if assigned and assigned.field == collection.get("search_by") else None


def version_identity(collection: Mapping[str, Any]) -> str:
    """The declared string identifier usable in reviewed write requests."""
    assigned = assigned_record_id(collection)
    return assigned.field if assigned else record_id_field(collection, [f["name"] for f in collection.get("fields") or []])


def record_version_candidate(
    collection: Mapping[str, Any], required: Collection[str], *, bound_key: str | None = None,
) -> bool:
    """Recognize attempts to guard an owned record, even when its alias is invalid."""
    if not collection.get("entity"):
        return False
    fields = _declared_fields(collection)
    canonical = record_id_field(collection, list(fields))
    if canonical in required:
        return True
    # An explicit primary key takes precedence over suffixes on related records.
    if canonical != "_id":
        return False
    # Once another collection owns the key, a writable reference is not a
    # competing ID. Keep conflicting lookup and assignment declarations visible.
    if (bound_key is not None and bound_key in fields and bound_key != collection.get("search_by")
            and fields[bound_key].get("default") != "server-assigned"):
        lifecycle = collection.get("lifecycle") or {}
        writes = lifecycle.get("module_writes")
        if lifecycle.get("write_mode") == "module_action":
            # Omitted/null policies expose the ordinary scalar CRUD inputs. An empty list exposes none.
            if writes is None:
                writable = fields[bound_key].get("type") in _CLIENT_FIELD_TYPES
            else:
                writable = any(
                    write.get("operation") in {"create", "update"} and bound_key in (write.get("fields") or [])
                    for write in writes
                )
            if writable:
                del fields[bound_key]
    # A client must not be able to request a version on a shortened entity ID
    # and have it silently treated as an unrelated business parameter.
    full = entity_identifier(collection["entity"]) + "_id"
    return any(
        key in required and key.endswith("_id") and key not in SCOPE_FIELDS
        and key != collection.get("owner_field") and (key == full or full.endswith("_" + key))
        for key in fields
    )


def next_record_timestamp(previous: datetime) -> datetime:
    """Advance a stored UTC version even for two writes in one BSON millisecond."""
    if previous.utcoffset() is None:
        raise ValueError("A stored record version must be timezone-aware")
    candidate = max(datetime.now(UTC), previous.astimezone(UTC) + timedelta(milliseconds=1))
    return candidate.replace(microsecond=candidate.microsecond // 1000 * 1000)


def is_managed_timestamp(field: Mapping[str, Any]) -> bool:
    return field.get("name") in MANAGED_TIMESTAMP_FIELDS and field.get("type") in DATE_FIELD_TYPES


def versioned_record_target(
    collections: Iterable[Mapping[str, Any]], required: Collection[str],
) -> tuple[str, str] | None:
    """Resolve one selected row from the declared request keys, never an action name."""
    target: tuple[str, str] | None = None
    for collection in collections:
        if not collection.get("entity"):
            continue
        fields = {field["name"]: field for field in collection.get("fields") or []}
        key = version_identity(collection)
        if key not in required or key == "_id" or fields[key].get("type") != "string":
            continue
        stamp = fields.get("updated_at", {})
        if target or not (is_managed_timestamp(stamp) and stamp.get("required") and not stamp.get("nullable")):
            return None
        target = collection["name"], key
    return target


def checked_version_target(
    collections: Collection[Mapping[str, Any]], required: Collection[str],
) -> tuple[str, str] | None:
    """Never accept an explicit record precondition that dispatch cannot enforce."""
    target = versioned_record_target(collections, required)
    if target is not None or EXPECTED_UPDATED_AT in required:
        candidates = sum(
            record_version_candidate(row, required, bound_key=target[1] if target else None) for row in collections
        )
        if candidates > 1 or (candidates and target is None):
            raise DataContractFieldError(
                f"{EXPECTED_UPDATED_AT} requires one managed record ID and a required non-null updated_at timestamp"
            )
    return target


def canonical_write_input_schema(
    operation: str, fields: Sequence[Mapping[str, Any]], allowed_fields: Collection[str], record_key: str,
) -> dict[str, Any]:
    """Build the closed client contract shared by the generator and the host."""
    if operation not in CANONICAL_WRITE_OPERATIONS:
        raise DataContractFieldError(f"Unknown canonical write operation {operation!r}")
    properties: dict[str, Any] = {}
    required: list[str] = []
    if operation != "create":
        properties[record_key] = {"type": "string"}
        required.append(record_key)
    for field in fields:
        name = field["name"]
        if name not in allowed_fields:
            continue
        kind = field["type"]
        prop = {"type": "string" if kind in DATE_FIELD_TYPES else kind}
        if field.get("enum"):
            prop["enum"] = list(field["enum"])
        properties[name] = prop
        if operation == "create" and field.get("required") and field.get("default") is None:
            required.append(name)
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


def canonical_write_fields(collection: Mapping[str, Any]) -> dict[str, tuple[str, ...]] | None:
    """Return the declared writable fields per operation, or None when omitted."""
    lifecycle = collection.get("lifecycle")
    if not isinstance(lifecycle, Mapping) or lifecycle.get("module_writes") is None:
        return None
    location = f"collection {collection.get('name')!r} lifecycle.module_writes"
    entries = lifecycle["module_writes"]
    if lifecycle.get("write_mode") != "module_action" or not isinstance(entries, list):
        raise DataContractFieldError(f"{location} requires write_mode=module_action and a list of operations")
    fields = {f["name"]: f for f in collection.get("fields") or [] if isinstance(f, Mapping) and isinstance(f.get("name"), str)}
    selector = record_id_field(collection, list(fields))
    reserved = {"_id", selector, collection.get("owner_field"), *SCOPE_FIELDS}
    writable = {
        name for name, field in fields.items()
        if name not in reserved and field.get("type") in _CLIENT_FIELD_TYPES
        and not is_managed_timestamp(field)
    }
    operations: dict[str, tuple[str, ...]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping) or set(entry) != {"operation", "fields"}:
            raise DataContractFieldError(f"{location} entries require exactly operation and fields")
        operation, names = entry["operation"], entry["fields"]
        if operation not in CANONICAL_WRITE_OPERATIONS:
            raise DataContractFieldError(f"{location} requires an operation from {list(CANONICAL_WRITE_OPERATIONS)}, got {operation!r}")
        if operation in operations:
            raise DataContractFieldError(
                f"{location} repeats {operation!r}. Declare each client operation once. "
                "A workflow result is saved through a separate internal action."
            )
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise DataContractFieldError(f"{location}.{operation} fields must be a list of client-editable field names")
        if selector in names:
            raise DataContractFieldError(
                f"{location}.{operation} includes the record selector {selector!r}. "
                "The generated action handles the selector. List only the fields the caller can change, "
                "with one entry per operation. A workflow result belongs to a separate internal action."
            )
        invalid = set(names).difference(writable)
        if invalid:
            raise DataContractFieldError(
                f"{location}.{operation} contains fields unavailable for client writes: {sorted(invalid)}. "
                "Remove them from this operation's fields: the runtime sets the record selector, owner and "
                "scope fields and managed timestamps itself, and only declared string, boolean, integer, "
                f"number and date fields are client-writable. Client-writable fields here: {sorted(writable)}."
            )
        if len(set(names)) != len(names) or (operation == "delete" and names) or (operation == "update" and not names):
            raise DataContractFieldError(f"{location}.{operation} needs unique fields, at least one for update and none for delete")
        operations[operation] = tuple(names)
    if "create" in operations:
        fixed = fixed_record_aliases(collection)
        if fixed:
            raise DataContractFieldError(
                f"{location}: immutable unique ID {fixed!r} cannot use a constant default. "
                "Declare one server-assigned ID or use the full entity ID."
            )
        required = {name for name in writable if fields[name].get("required") and fields[name].get("default") is None}
        missing = required.difference(operations["create"])
        if missing:
            raise MissingCreateDefaults(collection, missing)
    return operations


def approved_write_request(collection: Mapping[str, Any], operation: str) -> dict[str, Any] | None:
    """The exact client request an explicit ``lifecycle.module_writes`` approves for one operation.

    None when the collection declares no module_writes, or does not allow this
    operation. The module loader admits a canonical write only with this
    request, so the generator checks authored writes against the same value.
    """
    operations = canonical_write_fields(collection)
    if operations is None or operation not in operations:
        return None
    fields = collection["fields"]
    identity = record_id_field(collection, [field["name"] for field in fields])
    return canonical_write_input_schema(operation, fields, operations[operation], identity)
