"""Compile reviewed owner actions for a collection's native single-reader grant."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mozaiksai.core.runtime.persistence.collection_writes import entity_identifier, record_id_field
from mozaiksai.core.workflow.context.frozen import detach


@dataclass(frozen=True)
class ReadGrantAction:
    name: str
    collection: str
    record_key: str
    assign: bool

    def close_declaration(self, prior: dict[str, Any]) -> None:
        if prior.get("api_surface") in {"public", "public_readonly"}:
            raise ValueError(f"{self.name}: a record read grant requires an authenticated owner")
        inputs = {self.record_key: {"type": "string"}}
        if self.assign:
            inputs["reader_user_id"] = {"type": "string"}
        result = "granted" if self.assign else "revoked"
        prior.update(
            id=self.name, handler_method=self.name, ask_context_safe=False,
            input_schema={"type": "object", "properties": inputs, "required": list(inputs), "additionalProperties": False},
            output_schema={"type": "object", "properties": {result: {"type": "boolean"}},
                           "required": [result], "additionalProperties": False},
        )
        prior.setdefault("description", f"Set the owner's read grant for one {self.collection} record." if self.assign
                         else f"Revoke the owner's read grant for one {self.collection} record.")
        prior.setdefault("permissions", [])
        prior.setdefault("api_surface", None)
        prior.setdefault("emits", [])

    def implementations(self, module: str, events: list[str]) -> tuple[str, str, str]:
        args = self.record_key + (", reader_user_id" if self.assign else "")
        reader = "reader_user_id" if self.assign else "None"
        receipt = "granted" if self.assign else "revoked"
        emits = "".join(f"    await ctx.emit({event!r}, {{{self.record_key!r}: {self.record_key}}})\n" for event in events)
        return (
            f"async def {self.name}(self, ctx, *, {args}):\n"
            "    from . import service\n"
            f"    return await service.{self.name}(ctx, {args})\n",
            f"async def {self.name}(ctx, {args}):\n"
            "    from . import repo\n"
            f"    if not await repo.{self.name}(ctx, {args}):\n"
            "        from mozaiksai.core.runtime import ModuleRecordNotFoundError\n"
            "        raise ModuleRecordNotFoundError('Record not found')\n"
            f"{emits}    return {{{receipt!r}: True}}\n",
            f"async def {self.name}(ctx, {args}):\n"
            f"    collection = ctx.persistence.collection({module!r}, {self.collection!r})\n"
            f"    return await collection.set_read_grantee({self.record_key}, {reader})\n",
        )


@dataclass(frozen=True)
class ReviewedPageReadGrants:
    """All native operations from the review and the approved page placements."""
    known_actions: frozenset[str] = frozenset()
    by_route: dict[str, dict[str, ReadGrantAction]] = field(default_factory=dict)
    entitlement_gates: dict[str, str] = field(default_factory=dict)


def reviewed_read_grant_actions(
    module: str, collections: list[dict[str, Any]], design_surface_map: Any, manifest: Mapping[str, Any],
) -> dict[str, ReadGrantAction]:
    """Only exact owned mutations on the reviewed opted-in collection receive the setter."""
    surfaces = (detach(design_surface_map) or {}).get("surfaces") or []
    reviewed = {action for s in surfaces if s.get("surface_id") == module and s.get("surface_kind") == "module"
                and s.get("owner") == "app" for action in s.get("owned_mutations") or []}
    declared = {action["id"] for action in manifest.get("actions") or []
                if isinstance(action, Mapping) and isinstance(action.get("id"), str)}
    result = {}
    for collection in collections:
        if collection.get("read_grant") != "verified_teammate":
            continue
        entity = entity_identifier(collection["entity"])
        key = record_id_field(collection, [field["name"] for field in collection["fields"]])
        for assign, verb in ((True, "grant"), (False, "revoke")):
            name = f"{verb}_{entity}_read"
            if name in reviewed:
                if name in result or (assign and key == "reader_user_id"):
                    raise ValueError(f"{module}.{name}: ambiguous collection or read grant identity")
                result[name] = ReadGrantAction(name, collection["name"], key, assign)
            elif name in declared:
                raise ValueError(f"{module}.{name}: missing approved mutation on the selected design surface")
    return result


def close_read_grant_events(
    grants: Mapping[str, ReadGrantAction], actions: list[dict[str, Any]], events_document: dict[str, Any] | None,
) -> None:
    """An explicitly associated event carries the record key after the native setter succeeds."""
    if not grants or not events_document:
        return
    for event in events_document["events"]:
        emitters = [action["id"] for action in actions if event["type"] in (action.get("emits") or [])]
        keys = {grants[name].record_key for name in emitters if name in grants}
        if not keys:
            continue
        if len(keys) != 1 or any(name not in grants for name in emitters):
            raise ValueError(f"Give record sharing its own event contract; {event['type']!r} has conflicting producers")
        key = keys.pop()
        event["payload_schema"] = {
            "type": "object", "properties": {key: {"type": "string"}}, "required": [key], "additionalProperties": False,
        }
