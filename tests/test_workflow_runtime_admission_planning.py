"""Finite runtime source admission adds no semantic generation authority."""

from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError

from mozaiksai.core.runtime.app.layout_registry import (
    ArtifactFamily,
    PathScope,
    build_app_layout_registry,
)
from mozaiksai.core.semantics.canonical import canonical_digest
from mozaiksai.core.semantics.compilation_plan import (
    PlanDisposition,
    derive_compilation_plan,
    snapshot_layout_registry,
)
from mozaiksai.core.semantics.plan_authority import (
    build_compilation_plan_authority_inputs,
    validate_compilation_plan_against_authority,
)
from mozaiksai.core.validation import (
    GeneratedWorkflowValidationRequest,
    validate_generated_workflow_bundle,
)
from tests.service_package_marker_migration_helpers import (
    RUNTIME_ADMISSION_PATHS,
    registry_before_runtime_admission,
    registry_without_families,
)
from tests.test_app_family_materialization_b2a import _extended_fixture
from tests.test_compilation_plan import (
    _PRE_RUNTIME_ADMISSION_PLAN_DIGEST,
    _RUNTIME_ADMISSION_PLAN_DIGEST,
    _corpus_graph,
)
from tests.test_generated_workflow_validation_public_api import _files


def _runtime_row_digests(registry):
    return {
        row.row_digest for row in snapshot_layout_registry(registry).rows
        if row.path_scope == PathScope.WORKFLOW_RELATIVE.value
        and row.path_template in RUNTIME_ADMISSION_PATHS
    }


def test_runtime_rows_preserve_every_prior_unit_and_exact_registry_migration():
    graph, payloads = _corpus_graph()
    # The later .dockerignore row adds a unit and carries its own proof.
    prior_registry = registry_without_families(".dockerignore", registry=registry_before_runtime_admission())
    current_registry = registry_without_families(".dockerignore", registry=build_app_layout_registry())
    previous = derive_compilation_plan(graph=graph, payloads=payloads, registry=prior_registry)
    current = derive_compilation_plan(graph=graph, payloads=payloads, registry=current_registry)
    added_rows = _runtime_row_digests(current_registry)
    assert len(added_rows) == 3
    assert len(current_registry.families) == len(prior_registry.families) + 3
    assert previous.plan_digest == _PRE_RUNTIME_ADMISSION_PLAN_DIGEST
    assert current.plan_digest == _RUNTIME_ADMISSION_PLAN_DIGEST
    assert len(previous.units) == 61
    assert len(current.units) == 64
    retained = [unit for unit in current.units if unit.family_identity_digest not in added_rows]
    assert [unit.model_dump_json() for unit in retained] == [unit.model_dump_json() for unit in previous.units]
    assert [unit.identity_payload for unit in retained] == [unit.identity_payload for unit in previous.units]
    assert [unit.unit_digest for unit in retained] == [unit.unit_digest for unit in previous.units]
    assert current.gaps == previous.gaps
    restored = current.canonical_payload(include_digest=False)
    restored["registry_digest"] = previous.registry_digest
    restored["units"] = [unit.identity_payload for unit in retained]
    assert restored == previous.canonical_payload(include_digest=False)
    assert canonical_digest(restored) == _PRE_RUNTIME_ADMISSION_PLAN_DIGEST
    # Same-name files in existing app/module scopes must survive reconstruction.
    assert any(row.path_template == "ui/index.js" and row.path_scope is PathScope.APP_BUNDLE_ROOT
               for row in prior_registry.families)
    assert any(row.path_template == "__init__.py" and row.path_scope is PathScope.APP_BUNDLE_ROOT
               for row in prior_registry.families)


@pytest.mark.parametrize("scenario", ["ordinary", "local", "a2a"])
def test_runtime_admission_is_inactive_for_every_generation_scenario(scenario):
    graph, payloads = _extended_fixture(
        workflows_selected=scenario != "ordinary", drop_workflow_payload=scenario == "ordinary",
    )
    registry = build_app_layout_registry()
    if scenario == "a2a":
        files = _files()
        files["workflows/Support/a2a.yaml"] = yaml.safe_dump({"agents": [
            {"name": "Helper", "url": "http://127.0.0.1:1/agent"},
        ]})
        files["workflows/Support/__init__.py"] = "raise AssertionError('candidate imported')\n"
        files["workflows/Support/ui/index.js"] = "export function register() {}\n"
        validation = validate_generated_workflow_bundle(GeneratedWorkflowValidationRequest(files))
        assert validation.passed, validation.diagnostics
    plan = derive_compilation_plan(graph=graph, payloads=payloads, registry=registry)
    units = [unit for unit in plan.units if unit.family_identity_digest in _runtime_row_digests(registry)]
    assert len(units) == 3
    for unit in units:
        assert unit.disposition is PlanDisposition.INAPPLICABLE
        assert unit.outputs == unit.sources == unit.edge_sources == unit.placeholder_values == ()
        assert unit.assignment_kind is None
        assert unit.required_structured_output_ref is None
        assert unit.base_plan_digest is None
    assert all(unit.disposition is not PlanDisposition.PRESERVE_UNOWNED for unit in plan.units)
    authority = build_compilation_plan_authority_inputs(graph=graph, payloads=payloads, registry=registry)
    validate_compilation_plan_against_authority(candidate_plan=plan, authority_inputs=authority)


def test_runtime_admission_does_not_repurpose_the_prohibited_condition():
    registry = build_app_layout_registry()
    rows = [row for row in registry.families
            if row.path_scope is PathScope.WORKFLOW_RELATIVE and row.path_template in RUNTIME_ADMISSION_PATHS]
    for row in rows:
        with pytest.raises(ValidationError, match="reserved for prohibited"):
            ArtifactFamily.model_validate({**row.model_dump(), "condition": "never"})
