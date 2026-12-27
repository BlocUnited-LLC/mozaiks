"""Read only the selected owner's Studio project on every question."""
from __future__ import annotations

import logging
import math
from typing import Any

from pydantic import TypeAdapter

from factory_app.app.modules.app_registry.backend.policy import validate_lifecycle_state
from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from mozaiksai.core.artifacts import get_artifact_store
from mozaiksai.core.artifacts.summary_artifacts import verified_summary_payload
from mozaiksai.core.metrics import OwnerAnalyticsService, resolve_period
from mozaiksai.core.session.build_binding import BuildIdentity, RunBuildBinding
from mozaiksai.core.workflow.agents.factory import active_workflow_tool_run

_identity = TypeAdapter(BuildIdentity)
_logger = logging.getLogger(__name__)
_HIDDEN_RECEIPT = "NEXT"


def await_question() -> str:
    """Consume the transport's synthetic startup turn before an owner asks anything."""
    return _HIDDEN_RECEIPT


async def _saved_brief(registry: AppRegistryService, app: dict[str, Any]) -> dict[str, str]:
    """Use the latest saved proposal only if its owner, origin and manifest agree."""
    try:
        versions = await get_artifact_store().list_build_records(
            app_id=app["app_id"], build_family="concept", build_key="concept", limit=1
        )
        if not versions:
            return {}
        version = versions[0]
        metadata = version.commit_metadata
        if (
            version.app_id != app["app_id"]
            or version.build_family != "concept" or version.build_key != "concept"
            or version.lifecycle_status not in {"current", "draft"} or version.validation_status == "failed"
            or not version.source_chat_id or version.source_chat_id != metadata.source_chat_id
            or version.source_workflow != "ValueEngine" or metadata.source_workflow != "ValueEngine"
            or metadata.author_user_id != app["owner_user_id"]
        ):
            return {}
        source = await registry.repo.get_owned_document_session(
            app_id=app["chat_app_id"], owner_user_id=app["owner_user_id"], chat_id=version.source_chat_id
        )
        if not source or source.get("workflow_name") != "ValueEngine":
            return {}
        binding = RunBuildBinding.model_validate(source.get("run_build_binding"))
        brief = verified_summary_payload(version)
        if not (
            binding.target_app_id == app["app_id"] == brief.get("app_id")
            and binding.build_registry_id == app["build_registry_id"] == brief.get("build_registry_id")
            and binding.build_id == brief.get("build_id") and brief.get("review_id")
        ):
            return {}
        fields = {"concept_overview": 450, "target_user": 150, "value_proposition": 240}
        facts = {key: brief[key][:limit] for key, limit in fields.items() if isinstance(brief.get(key), str)}
        if app.get("name_status") == "provisional" and isinstance(brief.get("app_name"), str):
            facts["name"] = brief["app_name"][:100]
        return facts
    except Exception:
        _logger.warning("StudioAdvisor could not verify the saved brief")
        return {}


async def _owner_metrics(app_id: str, status: str) -> dict[str, float | int]:
    try:
        report = await OwnerAnalyticsService().app_analytics(
            {"app_id": app_id, "lifecycle_state": status}, resolve_period("30d")
        )
        if report.get("error") or report["app"]["app_id"] != app_id or report["period"]["id"] != "30d":
            return {}
        metrics = {}
        for key, unit in (("mrr", "currency_usd"), ("active_users", "count")):
            metric = report["metrics"].get(key, {})
            value = metric.get("value")
            if (
                metric.get("available") is True
                and report["registry"].get(key, {}).get("unit") == unit
                and type(value) in (int, float)
                and math.isfinite(value)
            ):
                metrics[key] = value
        return metrics
    except Exception:
        _logger.warning("StudioAdvisor could not read owner metrics")
        return {}


async def read_project_facts(context_variables: Any) -> str:
    context_variables.set("project_verified", False)
    context_variables.set("project_facts", None)
    try:
        identity = active_workflow_tool_run()
        workflow, host_app, chat_id, owner = identity
        if workflow != "StudioAdvisor" or not host_app or not chat_id or not owner or owner in {"anonymous", "system"}:
            return _HIDDEN_RECEIPT
        selection = _identity.validate_python(context_variables.get("project_registry_id"))
        registry = AppRegistryService()
        result = await registry.get_app_record(owner_user_id=owner, build_registry_id=selection)
        app = result.get("app")
        if (
            not app
            or app.get("owner_user_id") != owner
            or app.get("chat_app_id") != host_app
            or app.get("build_registry_id") != selection
            or active_workflow_tool_run() != identity
        ):
            return _HIDDEN_RECEIPT
        target = _identity.validate_python(app["app_id"])
        status = validate_lifecycle_state(app["lifecycle_state"])
        run = app.get("current_build_run") or {}
        facts: dict[str, Any] = {"lifecycle_state": status, "saved_draft": bool(run.get("artifact_version_id"))}
        for field, limit in (("name", 100), ("description", 300)):
            if isinstance(app.get(field), str):
                facts[field] = app[field][:limit]
        step = run.get("active_workflow_id") or app.get("active_workflow_id")
        if step:
            facts["recorded_build_step"] = _identity.validate_python(step)
        facts.update(await _saved_brief(registry, app))
        facts.update(await _owner_metrics(target, status))
        if active_workflow_tool_run() != identity or context_variables.get("project_registry_id") != selection:
            return _HIDDEN_RECEIPT
    except Exception:
        _logger.warning("StudioAdvisor could not verify the selected project")
        return _HIDDEN_RECEIPT

    context_variables.set("project_facts", facts)
    context_variables.set("project_verified", True)
    return _HIDDEN_RECEIPT


def explain_unavailable() -> str:
    return "I couldn't verify this app. Reopen it from My Apps and try again."
