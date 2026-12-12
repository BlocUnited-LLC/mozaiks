"""
Core data model unit tests.

Covers:
  WorkflowStatus:
    - IN_PROGRESS value is 0
    - COMPLETED value is 1
    - __str__ returns readable string

  WorkflowUIArtifactState:
    - all fields optional, default None

  WorkflowUIToolCallState:
    - message_index must be >= 0
    - awaiting_response defaults to False
    - tool_call_completed defaults to False

  WorkflowUIState:
    - schema_version defaults to 1
    - last_artifact defaults None
    - tool_calls defaults to empty dict
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from mozaiksai.core.data.models import (
    WorkflowStatus,
    WorkflowUIArtifactState,
    WorkflowUIState,
    WorkflowUIToolCallState,
)

# ---------------------------------------------------------------------------
# 1. WorkflowStatus
# ---------------------------------------------------------------------------

class TestWorkflowStatus:
    def test_in_progress_value_is_0(self):
        assert WorkflowStatus.IN_PROGRESS == 0

    def test_completed_value_is_1(self):
        assert WorkflowStatus.COMPLETED == 1

    def test_str_in_progress(self):
        assert str(WorkflowStatus.IN_PROGRESS) == "in_progress"

    def test_str_completed(self):
        assert str(WorkflowStatus.COMPLETED) == "completed"


# ---------------------------------------------------------------------------
# 3. WorkflowUIArtifactState
# ---------------------------------------------------------------------------

class TestWorkflowUIArtifactState:
    def test_all_optional_fields_default_none(self):
        state = WorkflowUIArtifactState()
        assert state.tool_name is None
        assert state.tool_call_id is None
        assert state.component_type is None
        assert state.display is None
        assert state.payload is None
        assert state.updated_at is None

    def test_fields_can_be_set(self):
        state = WorkflowUIArtifactState(
            tool_name="save_schema",
            component_type="SchemaCard",
            display="artifact",
        )
        assert state.tool_name == "save_schema"
        assert state.component_type == "SchemaCard"


# ---------------------------------------------------------------------------
# 5. WorkflowUIToolCallState
# ---------------------------------------------------------------------------

class TestWorkflowUIToolCallState:
    def test_valid_construction(self):
        state = WorkflowUIToolCallState(
            tool_call_id="tc-1",
            message_index=0,
        )
        assert state.tool_call_id == "tc-1"

    def test_message_index_must_be_non_negative(self):
        with pytest.raises(ValidationError):
            WorkflowUIToolCallState(tool_call_id="tc-1", message_index=-1)

    def test_awaiting_response_defaults_false(self):
        state = WorkflowUIToolCallState(tool_call_id="tc-1", message_index=0)
        assert state.awaiting_response is False

    def test_tool_call_completed_defaults_false(self):
        state = WorkflowUIToolCallState(tool_call_id="tc-1", message_index=0)
        assert state.tool_call_completed is False


# ---------------------------------------------------------------------------
# 6. WorkflowUIState
# ---------------------------------------------------------------------------

class TestWorkflowUIState:
    def test_schema_version_defaults_to_1(self):
        state = WorkflowUIState()
        assert state.schema_version == 1

    def test_last_artifact_defaults_none(self):
        state = WorkflowUIState()
        assert state.last_artifact is None

    def test_tool_calls_defaults_empty_dict(self):
        state = WorkflowUIState()
        assert state.tool_calls == {}

    def test_extra_fields_rejected(self):
        with pytest.raises(ValidationError):
            WorkflowUIState(unknown_key="value")
