"""Exact-base evidence separates document metadata from compiled model identity."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from mozaiksai.core.semantics.canonical import canonical_digest
from mozaiksai.core.semantics.canonical_json import CanonicalJsonObject
from mozaiksai.core.semantics.compilation_plan import derive_compilation_plan
from mozaiksai.core.semantics.plan_authority import compilation_plan_authority_digest
from mozaiksai.core.workflow.declarative.contracts import (
    parse_orchestrator_config,
    parse_structured_outputs_config,
)
from mozaiksai.core.workflow.structured_output_contracts import stable_digest
from tests.slice_5b_composition_helpers import composition_fixture
from tests.test_semantic_payload_graph_v2 import _corpus_graph
from tests.test_structured_output_canonical_identity import _model, _ref
from tests.test_workflow_interface_rematerialization import _direct_bytes, _state, _unit

ROOT = Path(__file__).resolve().parents[1]
BASELINE = json.loads(
    (ROOT / "tests/fixtures/workflow-document-version-migration.json").read_text(encoding="utf-8")
)
VERSIONS = {
    "orchestrator.yaml": ("mozaiks.orchestrator.v1", parse_orchestrator_config),
    "structured_outputs.yaml": ("mozaiks.structured_outputs.v1", parse_structured_outputs_config),
}

# New contracts are covered by the current census without changing the historical capture.
CURRENT_DOCUMENTS = sorted(
    [row["path"] for row in BASELINE["documents"]]
    + [f"factory_app/workflows/StudioAdvisor/{name}" for name in VERSIONS]
)


def test_exact_base_capture_and_governed_document_census():
    assert BASELINE["base_commit"] == "5ff00cb1c040d694632e2ec530678c4e9571dc0d"
    assert BASELINE["base_tree"] == "dd750e01833fb127061d085fc2f718a081d8266c"
    assert (
        canonical_digest(BASELINE)
        == "f9dacbfae75e9a73da3da1d3816c82e95a1f0b7d539f9f03965ebf4b72e61f7c"
    )
    actual = sorted(
        path.relative_to(ROOT).as_posix()
        for directory in (ROOT / "factory_app/workflows", ROOT / "examples")
        for filename in VERSIONS
        for path in directory.rglob(filename)
    )
    assert actual == CURRENT_DOCUMENTS
    assert len(actual) == 36
    assert sum(Path(path).name == "orchestrator.yaml" for path in actual) == 18


@pytest.mark.parametrize("relative_path", CURRENT_DOCUMENTS)
def test_current_documents_require_explicit_versions_and_parse_repeatably(relative_path):
    path = ROOT / relative_path
    version, parser = VERSIONS[path.name]
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    parsed = parser(copy.deepcopy(document))
    assert document["schema_version"] == parsed["schema_version"] == version
    assert parser(copy.deepcopy(parsed)) == parsed
    # Live contracts can evolve after migration; unversioned documents remain invalid.
    del document["schema_version"]
    with pytest.raises(ValueError, match="schema_version"):
        parser(document)


def test_historical_document_migration_corpus_keeps_units_plans_graph_and_payloads():
    from tests.service_package_marker_migration_helpers import (
        POST_RUNTIME_ADMISSION_PATHS,
        corpus_plan_before_service_package_markers,
        registry_before_runtime_admission,
        registry_without_families,
    )

    before = BASELINE["corpus"]
    graph, payloads = _corpus_graph()
    plan = derive_compilation_plan(
        graph=graph, payloads=payloads,
        registry=registry_without_families(*POST_RUNTIME_ADMISSION_PATHS, registry=registry_before_runtime_admission()),
    )
    records = [
        {
            "unit_id": unit.unit_id,
            "document": unit.model_dump(mode="json"),
            "identity": unit.identity_payload,
            "serialized_json": unit.model_dump_json(),
            "unit_digest": unit.unit_digest,
        }
        for unit in plan.units
    ]
    assert len(records) == before["unit_count"] == 61
    assert canonical_digest(records) == before["unit_records_fingerprint"]
    # Later catalog additions change aggregate identity independently of
    # document metadata. Keep this historical migration proof pinned.
    historical_plan = corpus_plan_before_service_package_markers()
    assert historical_plan.units == plan.units
    assert historical_plan.plan_digest == before["plan_digest"]
    assert (
        hashlib.sha256(historical_plan.model_dump_json().encode()).hexdigest()
        == before["serialized_plan_fingerprint"]
    )
    assert graph.graph_digest == before["graph_digest"]
    assert [
        {"node_id": payload.node_id, "payload_digest": payload.payload_digest}
        for payload in payloads
    ] == before["payload_fingerprints"]


def test_document_version_changes_only_whole_source_authority_identity():
    before = BASELINE["executable"]
    current = composition_fixture()
    authority = current["authority_inputs"]
    original_configs = copy.deepcopy(current["configs"])
    for config in original_configs.values():
        assert config.pop("schema_version") == "mozaiks.structured_outputs.v1"
    assert stable_digest(original_configs) != stable_digest(current["configs"])
    original_document = authority.model_dump(mode="json")
    original_document["structured_output_configs"] = CanonicalJsonObject.from_python(
        original_configs
    ).model_dump(mode="json")
    # Isolate document metadata against today's same model definitions. The
    # immutable historical selected-unit evidence below remains unchanged.
    restored = type(authority).model_validate(original_document)
    assert compilation_plan_authority_digest(restored) != compilation_plan_authority_digest(authority)
    assert restored.model_dump_json() != authority.model_dump_json()

    assert current["base"].plan_digest == before["base_plan_digest"]
    assert current["successor"].plan_digest == before["successor_plan_digest"]
    units = current["successor"].units
    assert len(units) == 6
    assert (
        canonical_digest([unit.model_dump(mode="json") for unit in units])
        == before["unit_records_fingerprint"]
    )
    assert current["assignments"].assignment_set_digest == before["assignment_set_fingerprint"]
    assert current["result"].result_digest == before["artifact_result_fingerprint"]
    selected = [
        unit.required_structured_output_ref.model_dump(mode="json")
        for unit in units
        if unit.required_structured_output_ref is not None
    ]
    assert selected == [before["selected_reference"]]


def test_canonical_model_acceptance_and_workflow_interface_bytes_are_unchanged():
    assert _ref().model_dump(mode="json") == BASELINE["canonical_probe_reference"]
    assert (
        canonical_digest(_model().model_json_schema())
        == BASELINE["canonical_probe_model_schema_fingerprint"]
    )
    state = _state()
    unit = _unit(state)
    assert {
        "unit_id": unit.unit_id,
        "unit_digest": unit.unit_digest,
        "identity": unit.identity_payload,
        "content_hex": _direct_bytes(state).hex(),
    } == BASELINE["workflow_interface"]
