"""Stop a reviewed build that could only end unverified, before its tasks run.

``require_app_validation_setup`` is AppPlanAgent's second auto tool. The
runtime runs an agent's auto tools in tools.yaml order and only then starts
the agent's task batch, so this check sees the plan ``review_app_build_plan``
just cached and can withdraw it before any build task is dispatched.

Plan review itself stays a pure validator: retry re-admission and
planning-only callers keep using it unchanged. A blocked outcome ends the run
through the existing ``app_plan_outcome: blocked`` transition, which reports
``app_build_failure_message``.
"""

from __future__ import annotations

from typing import Annotated, Any

from factory_app.workflows.AppGenerator.tools.hydrate_app_revision_context import (
    discard_executable_plan,
)
from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
    app_validation_setup_error,
)


def require_app_validation_setup(
    context_variables: Annotated[Any | None, "Runtime-owned workflow context"] = None,
) -> dict[str, Any]:
    if context_variables is None:
        raise ValueError("The validation setup check requires runtime context")
    error = app_validation_setup_error()
    if error is None:
        return {"status": "ready"}
    # The same withdrawal plan review performs for a rejected plan: the turn's
    # task batch then finds no items, and the graph ends the run with this reason.
    discard_executable_plan(context_variables)
    context_variables.set("app_task_batch_status", None)
    context_variables.set("app_plan_outcome", "blocked")
    context_variables.set("app_build_failure_message", error)
    return {"ok": False, "status": "blocked", "error": error}


__all__ = ["require_app_validation_setup"]
