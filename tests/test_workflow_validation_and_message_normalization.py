"""
Workflow validation tool helper unit tests.

Covers:
  workflow.validation.tools:
    - _filter_payload:
        - drops runtime arg keys (context_variables, runtime, self)
        - keeps only model_fields keys when model has fields
        - passes unknown keys through when model has no model_fields
    - validate_tool_call:
        - no model registered returns is_valid=True with raw payload
        - valid payload returns is_valid=True with normalized_payload
        - invalid payload returns is_valid=False with error_payload
        - sentinel flag present on error_payload
        - agent_name and tool_name injected into error_payload
        - runtime keys stripped before validation
"""
from __future__ import annotations

from unittest.mock import patch

from pydantic import BaseModel

from mozaiksai.core.workflow.validation.tools import (
    RUNTIME_ARG_KEYS,
    SENTINEL_AGENT_KEY,
    SENTINEL_FLAG,
    SENTINEL_TOOL_KEY,
    ValidationOutcome,
    _filter_payload,
    validate_tool_call,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _StrictModel(BaseModel):
    name: str
    score: int


class _NoFieldsModel:
    """Simulate a model that lacks model_fields (non-Pydantic)."""


# ---------------------------------------------------------------------------
# 1. _filter_payload
# ---------------------------------------------------------------------------

class TestFilterPayload:
    def test_drops_context_variables(self):
        payload = {"name": "Alice", "context_variables": {"foo": "bar"}}
        result = _filter_payload(payload, _StrictModel)
        assert "context_variables" not in result

    def test_drops_runtime_key(self):
        payload = {"name": "Alice", "score": 1, "runtime": object()}
        result = _filter_payload(payload, _StrictModel)
        assert "runtime" not in result

    def test_drops_self_key(self):
        payload = {"name": "Alice", "score": 1, "self": object()}
        result = _filter_payload(payload, _StrictModel)
        assert "self" not in result

    def test_keeps_only_model_fields(self):
        payload = {"name": "Alice", "score": 42, "extra_field": "ignored"}
        result = _filter_payload(payload, _StrictModel)
        assert "extra_field" not in result
        assert result == {"name": "Alice", "score": 42}

    def test_preserves_model_field_values(self):
        payload = {"name": "Bob", "score": 100}
        result = _filter_payload(payload, _StrictModel)
        assert result["name"] == "Bob"
        assert result["score"] == 100

    def test_empty_payload_returns_empty(self):
        result = _filter_payload({}, _StrictModel)
        assert result == {}

    def test_all_runtime_keys_dropped(self):
        payload = {k: "x" for k in RUNTIME_ARG_KEYS}
        result = _filter_payload(payload, _StrictModel)
        assert result == {}

    def test_no_model_fields_passes_non_runtime_keys(self):
        # _NoFieldsModel has no model_fields attribute → only runtime keys dropped
        payload = {"anything": 1, "context_variables": "cv", "extra": 2}
        result = _filter_payload(payload, _NoFieldsModel)
        assert "anything" in result
        assert "extra" in result
        assert "context_variables" not in result


# ---------------------------------------------------------------------------
# 2. validate_tool_call
# ---------------------------------------------------------------------------

class TestValidateToolCall:
    def test_no_model_registered_returns_valid(self):
        with patch(
            "mozaiksai.core.workflow.validation.tools.get_structured_outputs_for_workflow",
            return_value={},
        ):
            outcome = validate_tool_call(
                workflow_name="MyWorkflow",
                agent_name="UnknownAgent",
                tool_name="my_tool",
                raw_payload={"any": "data"},
            )
        assert outcome.is_valid is True
        assert outcome.normalized_payload == {"any": "data"}
        assert outcome.error_payload is None

    def test_valid_payload_returns_valid_with_normalized(self):
        registry = {"MyAgent": _StrictModel}
        with patch(
            "mozaiksai.core.workflow.validation.tools.get_structured_outputs_for_workflow",
            return_value=registry,
        ):
            outcome = validate_tool_call(
                workflow_name="MyWorkflow",
                agent_name="MyAgent",
                tool_name="save_output",
                raw_payload={"name": "Alice", "score": 99},
            )
        assert outcome.is_valid is True
        assert outcome.normalized_payload == {"name": "Alice", "score": 99}
        assert outcome.error_payload is None

    def test_invalid_payload_returns_invalid(self):
        registry = {"MyAgent": _StrictModel}
        with patch(
            "mozaiksai.core.workflow.validation.tools.get_structured_outputs_for_workflow",
            return_value=registry,
        ):
            outcome = validate_tool_call(
                workflow_name="MyWorkflow",
                agent_name="MyAgent",
                tool_name="save_output",
                raw_payload={"name": "Alice"},  # missing required 'score'
            )
        assert outcome.is_valid is False
        assert outcome.error_payload is not None

    def test_error_payload_has_sentinel_flag(self):
        registry = {"MyAgent": _StrictModel}
        with patch(
            "mozaiksai.core.workflow.validation.tools.get_structured_outputs_for_workflow",
            return_value=registry,
        ):
            outcome = validate_tool_call(
                workflow_name="MyWorkflow",
                agent_name="MyAgent",
                tool_name="save_output",
                raw_payload={"name": "Alice"},
            )
        assert outcome.error_payload is not None
        assert outcome.error_payload.get(SENTINEL_FLAG) is True

    def test_error_payload_contains_agent_and_tool_name(self):
        registry = {"MyAgent": _StrictModel}
        with patch(
            "mozaiksai.core.workflow.validation.tools.get_structured_outputs_for_workflow",
            return_value=registry,
        ):
            outcome = validate_tool_call(
                workflow_name="MyWorkflow",
                agent_name="MyAgent",
                tool_name="my_tool_name",
                raw_payload={},
            )
        assert outcome.error_payload is not None
        assert outcome.error_payload.get(SENTINEL_AGENT_KEY) == "MyAgent"
        assert outcome.error_payload.get(SENTINEL_TOOL_KEY) == "my_tool_name"

    def test_runtime_keys_stripped_before_validation(self):
        # Adding context_variables should not cause validation to fail
        registry = {"MyAgent": _StrictModel}
        with patch(
            "mozaiksai.core.workflow.validation.tools.get_structured_outputs_for_workflow",
            return_value=registry,
        ):
            outcome = validate_tool_call(
                workflow_name="MyWorkflow",
                agent_name="MyAgent",
                tool_name="save_output",
                raw_payload={
                    "name": "Alice",
                    "score": 10,
                    "context_variables": {"session": "x"},
                    "runtime": object(),
                },
            )
        assert outcome.is_valid is True

    def test_validation_outcome_is_valid_field(self):
        outcome_ok = ValidationOutcome(is_valid=True, normalized_payload={})
        outcome_err = ValidationOutcome(is_valid=False, error_payload={"err": True})
        assert outcome_ok.is_valid is True
        assert outcome_err.is_valid is False
