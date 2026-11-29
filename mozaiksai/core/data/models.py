# ==============================================================================
# FILE: mozaiksai/core/data/models.py
# DESCRIPTION: Defines persisted chat session and workflow UI-state models.
# ==============================================================================
"""Pydantic schemas for workflow session persistence.

ChatSessions is a durable run index and UI-state projection. AG2 stream history
is persisted through the AG2 stream storage adapter. AG2 1.0 middleware emits
token usage into RuntimeUsageEvents and telemetry spans into OpenTelemetry.

ChatSessions Stored Fields (superset; some optional):
    _id, app_id, workflow_name, user_id, status, created_at, last_updated_at,
    completed_at?, trace_id?, duration_sec (float), messages[], workflow_ui_state
"""

from enum import IntEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from logs.logging_config import get_workflow_logger
from mozaiksai.core.workflow.outcome_feedback import (
    WorkflowFeedbackEvidence,
    WorkflowFeedbackRenderReceipt,
)

logger = get_workflow_logger("chat_workflow_models")

# ===========================================
# EXACT PYDANTIC MODELS (MATCH SPECIFICATION)
# ===========================================

class WorkflowStatus(IntEnum):
    """Numeric workflow/chat session status.
    0 = in progress (including paused), 1 = completed, 2 = failed.
    Stored as small integers in MongoDB.
    """
    IN_PROGRESS = 0
    COMPLETED = 1
    FAILED = 2

    def __str__(self) -> str:  # for logging
        return self.name.lower()


class WorkflowUIArtifactState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_name: str | None = None
    tool_call_id: str | None = None
    component_type: str | None = None
    display: str | None = None
    workflow_name: str | None = None
    payload: Any = None
    updated_at: str | None = None


class WorkflowUIPendingInputState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    agent: str
    prompt: str
    component_type: str | None = None
    workflow_name: str | None = None
    tool_name: str | None = None
    display: str = "composer"
    interaction_type: str = "input_request"
    password: bool = False
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None


class WorkflowUIToolCallState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_call_id: str
    message_index: int = Field(ge=0)
    tool_name: str | None = None
    component_type: str | None = None
    display: str | None = None
    workflow_name: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    awaiting_response: bool = False
    tool_call_completed: bool = False
    tool_call_status: str | None = None
    timestamp: str | None = None
    updated_at: str | None = None
    responded_at: str | None = None
    completed_at: str | None = None


class WorkflowUIState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    last_artifact: WorkflowUIArtifactState | None = None
    pending_input_request: WorkflowUIPendingInputState | None = None
    tool_calls: dict[str, WorkflowUIToolCallState] = Field(default_factory=dict)
    # Typed evidence is validated at the authenticated UI submission boundary.
    # Session ownership and lifecycle govern retention of these private receipts.
    feedback_receipts: dict[str, WorkflowFeedbackEvidence] = Field(default_factory=dict)
    feedback_render_receipts: dict[str, WorkflowFeedbackRenderReceipt] = Field(default_factory=dict)
