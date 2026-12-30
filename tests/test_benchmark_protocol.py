"""Protocol invariants apply regardless of app domain or installed evidence provider."""

import pytest

from factory_app.workflows._shared.benchmarks import (
    RECORD_FIXTURE,
    BenchmarkSpec,
    compare_results,
    factory_result,
    owner_result,
)
from factory_app.workflows.ValueEngine.tools.opportunity_review import validated_market_evidence

FIELDS = {"task": "Locate a spare part", "fixture": "Same parts and starting page", "metric": "actions", "max_value": 4}
SPEC = BenchmarkSpec(**FIELDS)


@pytest.mark.parametrize("metric", ["actions", "reentries", "seconds", "errors", "absolute_error"])
def test_protocol_is_canonical_and_lower_is_better(metric):
    spec = BenchmarkSpec.model_validate({**FIELDS, "metric": metric})
    reloaded = BenchmarkSpec.model_validate_json(spec.model_dump_json())
    assert spec.fingerprint == reloaded.fingerprint
    assert spec.fingerprint == BenchmarkSpec.model_validate({**spec.model_dump(), "task": "  Locate  a spare part "}).fingerprint
    assert spec.fingerprint != BenchmarkSpec.model_validate({**spec.model_dump(), "max_value": 5}).fingerprint
    base = owner_result(spec, fingerprint=spec.fingerprint, value=5, correct=True)
    assert base["target"] == "missed"
    for value, verdict in ((4, "improved"), (5, "unchanged"), (6, "regressed")):
        candidate = owner_result(spec, fingerprint=spec.fingerprint, value=value, correct=True)
        assert (candidate["target"] == "met") == (value <= 4)
        result = compare_results(spec, candidate=candidate, baseline=base)
        assert result["verdict"] == verdict and result["delta"] == value - 5
    failed = owner_result(spec, fingerprint=spec.fingerprint, value=0, correct=False)
    assert failed["target"] == "missed"
    assert compare_results(spec, candidate=failed, baseline=base)["verdict"] == "incorrect"
    assert compare_results(spec, candidate=base, baseline=failed)["verdict"] == "inconclusive"


@pytest.mark.parametrize("patch", [
    {"metric": "market_score"}, {"task": " "}, {"fixture": "\t"}, {"max_value": 1.5}, {"max_value": True},
    {"max_value": -1}, {"max_value": 1_000_001}, {"schema_version": "mozaiks.benchmark.v2"},
    {"fixture": RECORD_FIXTURE}, {"journey_id": "parts-create"}, {"journey_id": "any", "fixture": RECORD_FIXTURE},
    {"metric": "errors", "journey_id": "parts-create", "fixture": RECORD_FIXTURE}, {"approved": True},
])
def test_invalid_contract_rejected(patch):
    with pytest.raises(ValueError):
        BenchmarkSpec.model_validate({**FIELDS, **patch})


@pytest.mark.parametrize("patch", [
    {"value": "1"}, {"value": True}, {"value": -1}, {"value": 1_000_001}, {"correct": 1}, {"fingerprint": "stale"},
])
def test_invalid_measurement_rejected(patch):
    with pytest.raises(ValueError):
        owner_result(SPEC, **{"fingerprint": SPEC.fingerprint, "value": 1, "correct": True, **patch})


def test_unknown_is_distinct_from_zero_and_unmatched_sources_do_not_compete():
    auto = BenchmarkSpec.model_validate({**FIELDS, "fixture": RECORD_FIXTURE, "journey_id": "@unique-create"})
    good = factory_result(auto, build_id="new", journey_id="parts-create", actions=4, correct=True)
    assert good["target"] == "met" and good["journey_id"] == "parts-create"
    for key in ("wrong-search", "@unique-create", ""):
        unknown = factory_result(auto, build_id="new", journey_id=key, actions=0, correct=True)
        assert unknown["value"] is None and unknown["target"] == "unverified"
    for base in (None, good, {**good, "build_id": "old", "journey_id": "orders-create"},
                 {**good, "build_id": "old", "protocol_id": SPEC.fingerprint},
                 owner_result(auto, fingerprint=auto.fingerprint, value=4, correct=True)):
        assert compare_results(auto, candidate=good, baseline=base)["verdict"] == "inconclusive"


def test_suggestion_is_optional_unprivileged_and_cannot_select_an_automatic_journey():
    report = {"report_id": "a" * 64, "summary": "One suggestion."}
    assert validated_market_evidence(report) == report
    for extra in ({"approved": True}, {"benchmark_suggestion": {**FIELDS, "fixture": RECORD_FIXTURE,
                                                                  "journey_id": "parts-create"}}):
        with pytest.raises(ValueError):
            validated_market_evidence({**report, **extra})
