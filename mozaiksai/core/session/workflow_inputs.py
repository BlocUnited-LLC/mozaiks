"""Declared, version-pinned input projections for the existing journey router."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.data.persistence.persistence_manager import SERVER_OWNED_SESSION_FIELDS
from mozaiksai.core.workflow.context.authority import (
    ContextAuthorityClass,
    _is_valid_context_value,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.pack.schema import GlobalPackGraph, normalize_step_groups
from mozaiksai.core.workflow.reserved_context_keys import require_application_context_name_allowed

from .build_binding import RunBuildBinding

INPUT_ROOT = "workflow_inputs"
MAX_INPUT_BYTES = 65536
MAX_SNAPSHOT_BYTES = 262144
_VALUE_TYPES = {"string": "string", "str": "string", "integer": "integer", "int": "integer",
                "number": "number", "float": "number", "boolean": "boolean", "bool": "boolean",
                "object": "object", "array": "array"}
_SECRET_NAME = re.compile(r"(?:secret|password|credential|private_key|api_key|access_token|refresh_token|connection_string)", re.I)


class WorkflowInputValue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workflow: str
    source_chat_id: str
    journey_position: int
    kind: Literal["artifact", "context"]
    context_key: str
    build_record_id: str | None = None
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    value: JsonValue

    @model_validator(mode="after")
    def _verify_value(self):
        data = _json_bytes(self.value)
        if len(data) > MAX_INPUT_BYTES or hashlib.sha256(data).hexdigest() != self.sha256:
            raise ValueError("Workflow input snapshot checksum or size is invalid")
        return self


class WorkflowInputsSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["mozaiks.workflow_inputs.v1"] = "mozaiks.workflow_inputs.v1"
    journey_instance_id: str
    journey_key: str
    consumer_workflow: str
    app_id: str
    user_id: str
    target_app_id: str | None = None
    run_build_binding: RunBuildBinding | None = None
    inputs: dict[str, WorkflowInputValue] = Field(max_length=16)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True).encode("utf-8")


def validate_workflow_inputs_snapshot(value: Any, *, workflow_id: str, app_id: str, user_id: str,
                                      journey_instance_id: str, journey_key: str, binding: Any) -> dict[str, Any]:
    snapshot = WorkflowInputsSnapshot.model_validate(value)
    expected_binding = RunBuildBinding.model_validate(binding) if binding is not None else None
    if (snapshot.consumer_workflow != workflow_id or snapshot.app_id != app_id or snapshot.user_id != user_id
            or snapshot.journey_instance_id != journey_instance_id or snapshot.journey_key != journey_key
            or snapshot.run_build_binding != expected_binding
            or snapshot.target_app_id != (expected_binding.target_app_id if expected_binding else None)):
        raise ValueError("Workflow input snapshot does not match this consumer session")
    result = snapshot.model_dump(mode="json")
    if len(_json_bytes(result)) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Workflow inputs exceed the total snapshot size limit")
    return result


def _definitions(config: dict[str, Any]) -> dict[str, Any]:
    return (config.get("context_variables") or {}).get("definitions") or {}


def _source_definition(workflow: str, key: str, config: dict[str, Any], *, artifact: bool) -> dict[str, Any]:
    require_application_context_name_allowed(key, where="workflow input")
    definition = _definitions(config).get(key)
    if not isinstance(definition, dict) or key in SERVER_OWNED_SESSION_FIELDS or _SECRET_NAME.search(key):
        raise ValueError(f"Workflow input cannot read undeclared, reserved or secret context {workflow}.{key}")
    policy = build_context_authority_policy(
        workflow_name=workflow, definitions=_definitions(config),
        transition_rules=(config.get("transition_graph") or {}).get("transition_rules") or [],
    )
    authority = policy.variables[key]
    if artifact:
        if (definition.get("type") not in {"str", "string"} or definition.get("persisted") is not True
                or authority.authorization or authority.routing or authority.source_type not in {"state", "computed"}
                or authority.authority_class in {ContextAuthorityClass.IMMUTABLE_RUNTIME_AUTHORITY,
                                                ContextAuthorityClass.CLOSED_WRITER_ROUTING_STATE,
                                                ContextAuthorityClass.CLOSED_WRITER_QUALITY_STATE}):
            raise ValueError(f"Artifact input {workflow}.{key} must be an explicitly persisted informational record-id string")
        return definition
    if (definition.get("persisted") is not True or authority.authorization or authority.routing
            or not authority.model_visible or authority.source_type not in {"state", "computed"}
            or authority.authority_class in {
                ContextAuthorityClass.IMMUTABLE_RUNTIME_AUTHORITY,
                ContextAuthorityClass.CLOSED_WRITER_ROUTING_STATE,
                ContextAuthorityClass.CLOSED_WRITER_QUALITY_STATE,
            } or definition.get("type") not in _VALUE_TYPES):
        raise ValueError(f"Context input {workflow}.{key} must be explicitly persisted informational output")
    return definition


def validate_workflow_input_contracts(pack: GlobalPackGraph, configs: dict[str, dict[str, Any]]) -> None:
    """The exporter and runtime use the same cross-workflow declaration checks."""
    for entry in pack.workflows:
        if not entry.inputs:
            continue
        config = configs.get(entry.id) or {}
        definitions = _definitions(config)
        root = definitions.get(INPUT_ROOT) or {}
        if (root.get("type") != "object" or root.get("authority_class") != "closed_writer_routing_state"
                or root.get("writer_ids") != ["transition_router"] or root.get("persisted") is not True
                or root.get("model_visible") is not False or (root.get("source") or {}).get("type") != "state"):
            raise ValueError(f"{entry.id} requires the persisted router-owned workflow_inputs snapshot root")
        names = {binding.name for binding in entry.inputs}
        source_types = {}
        for binding in entry.inputs:
            source_definition = _source_definition(
                binding.workflow, binding.source.context_key, configs.get(binding.workflow) or {},
                artifact=binding.source.kind == "artifact",
            )
            source_types[binding.name] = ("object" if binding.source.kind == "artifact"
                                          else _VALUE_TYPES[source_definition["type"]])
        policy = build_context_authority_policy(
            workflow_name=entry.id, definitions=definitions,
            transition_rules=(config.get("transition_graph") or {}).get("transition_rules") or [],
        )
        used = set()
        for name, definition in definitions.items():
            source = definition.get("source") or {}
            snapshot = source.get("snapshot") or {}
            if snapshot.get("context_key") != INPUT_ROOT:
                continue
            parts = str(snapshot.get("path") or "").split(".")
            if (source.get("type") != "data_reference" or source.get("required") is not True
                    or policy.variables[name].authorization or policy.variables[name].routing
                    or policy.variables[name].authority_class in {
                        ContextAuthorityClass.IMMUTABLE_RUNTIME_AUTHORITY,
                        ContextAuthorityClass.CLOSED_WRITER_ROUTING_STATE,
                        ContextAuthorityClass.CLOSED_WRITER_QUALITY_STATE,
                    } or key_is_secret(name) or definition.get("type") not in _VALUE_TYPES or len(parts) < 3
                    or parts[0] != "inputs" or parts[1] not in names or parts[2] != "value"):
                raise ValueError(f"{entry.id}.{name} must project a declared required informational workflow input value")
            used.add(parts[1])
            if len(parts) == 3:
                source_type, target_type = source_types[parts[1]], _VALUE_TYPES[definition["type"]]
                if source_type != target_type and (source_type, target_type) != ("integer", "number"):
                    raise ValueError(f"{entry.id}.{name} full-value input type differs from its declared producer type")
        if used != names:
            raise ValueError(f"{entry.id} has workflow inputs without required consumer projections")


def key_is_secret(key: str) -> bool:
    require_application_context_name_allowed(key, where="workflow input projection")
    return bool(_SECRET_NAME.search(key)) or key in SERVER_OWNED_SESSION_FIELDS


async def resolve_workflow_inputs(
    *, pack: GlobalPackGraph, sequence: Any, state: Any, workflow_id: str,
    sessions: Any, configs: dict[str, dict[str, Any]], artifact_store: Any,
    source_chats: dict[str, dict[str, Any]], chat_scope: dict[str, Any],
    expected_binding: Any = None,
) -> dict[str, Any]:
    entry = next(item for item in pack.workflows if item.id == workflow_id)
    if not entry.inputs:
        return {}
    validate_workflow_input_contracts(pack, configs)
    if not state.journey_instance_id or state.journey_key != sequence.id:
        raise ValueError("Workflow inputs require their existing journey instance")
    positions = {name: index for index, group in enumerate(normalize_step_groups(sequence.steps, pack=pack))
                 for name in group}
    resolved = {}
    for binding in entry.inputs:
        producer = source_chats.get(binding.workflow)
        if producer is None:
            query = {"user_id": state.user_id, **chat_scope, "session_router_session_id": state.session_id,
                     "journey_instance_id": state.journey_instance_id, "journey_key": sequence.id,
                     "journey_position": positions[binding.workflow], "workflow_name": binding.workflow, "status": 1}
            matches = await sessions.find(query).limit(2).to_list(length=2)
            if len(matches) != 1:
                raise ValueError(f"Workflow input producer {binding.workflow!r} is missing or ambiguous")
            producer = source_chats[binding.workflow] = matches[0]
        if producer.get("run_build_binding") != expected_binding:
            raise ValueError(f"Workflow input producer {binding.workflow!r} belongs to another build")
        source = binding.source
        if source.context_key not in producer or producer[source.context_key] is None:
            raise ValueError(f"Workflow input {binding.name!r} is missing its declared completed output")
        value = detach(producer[source.context_key])
        record_id = None
        if source.kind == "artifact":
            if not isinstance(value, str):
                raise ValueError("Workflow artifact input is not an exact record id")
            record = await artifact_store.get_build_record(app_id=state.target_app_id or state.app_id, build_record_id=value)
            binding_scope = producer.get("run_build_binding") or {}
            if (record is None or record.id != value or record.app_id != (state.target_app_id or state.app_id)
                    or record.source_chat_id != producer["_id"] or record.source_workflow != binding.workflow
                    or record.commit_metadata.source_chat_id != producer["_id"]
                    or record.commit_metadata.source_workflow != binding.workflow
                    or record.commit_metadata.author_user_id != state.user_id
                    or record.build_family != source.artifact_family or record.build_key != source.artifact_key
                    or record.lifecycle_status not in {"draft", "current"} or record.validation_status == "failed"
                    or any(record.commit_metadata.metadata.get(key) != item for key, item in binding_scope.items())):
                raise ValueError(f"Workflow input {binding.name!r} has foreign or ineligible artifact provenance")
            record_id, value = record.id, verified_summary_payload(record)
        else:
            definition = _source_definition(binding.workflow, source.context_key, configs[binding.workflow], artifact=False)
            if not _is_valid_context_value(value, value_type=definition.get("type")):
                raise ValueError(f"Workflow input {binding.name!r} differs from its declared source type")
        encoded = _json_bytes(value)
        if len(encoded) > MAX_INPUT_BYTES:
            raise ValueError(f"Workflow input {binding.name!r} exceeds the snapshot size limit")
        resolved[binding.name] = WorkflowInputValue(
            workflow=binding.workflow, source_chat_id=producer["_id"], journey_position=positions[binding.workflow],
            kind=source.kind, context_key=source.context_key, build_record_id=record_id,
            sha256=hashlib.sha256(encoded).hexdigest(), value=value,
        )
    snapshot = WorkflowInputsSnapshot(journey_instance_id=state.journey_instance_id, journey_key=sequence.id,
                                      consumer_workflow=workflow_id, app_id=state.app_id, user_id=state.user_id,
                                      target_app_id=state.target_app_id, run_build_binding=expected_binding,
                                      inputs=resolved).model_dump(mode="json")
    for name, definition in _definitions(configs[workflow_id]).items():
        reference = (definition.get("source") or {}).get("snapshot") or {}
        if reference.get("context_key") != INPUT_ROOT:
            continue
        value = snapshot
        for part in reference["path"].split("."):
            if not isinstance(value, Mapping) or part not in value:
                raise ValueError(f"Required workflow input projection {workflow_id}.{name} is missing")
            value = value[part]
        if value is None or not _is_valid_context_value(value, value_type=definition.get("type")):
            raise ValueError(f"Workflow input projection {workflow_id}.{name} differs from its declared consumer type")
    if len(_json_bytes(snapshot)) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Workflow inputs exceed the total snapshot size limit")
    return {INPUT_ROOT: snapshot}
