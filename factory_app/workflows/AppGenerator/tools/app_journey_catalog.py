"""Serialize generated journeys under the Factory run's bound app identity."""

from typing import Any

from factory_app.workflows._shared.platform.build_target import require_build_binding
from factory_app.workflows._shared.revision_app_source import (
    revision_baseline_required,
    revision_source_artifact_id,
)
from mozaiksai.core.app_context import AppJourney, AppJourneyCatalog


def render_app_journey_catalog(journeys: Any, context_variables: Any, *, current: str | bytes | None = None) -> str:
    """Apply complete journey rows by id while preserving the rest of the bound catalog."""
    target_app_id = require_build_binding(context_variables).target_app_id
    update = AppJourneyCatalog.model_validate({"app_id": target_app_id, "journeys": journeys})
    sources = []
    if revision_baseline_required(context_variables):
        source = context_variables.get("revision_journey_catalog_source")
        if (not source or not source.get("source_id") or "document" not in source
                or source["source_id"] != revision_source_artifact_id(context_variables)):
            raise ValueError("Reload the verified revision source before updating app journeys.")
        sources.append(source["document"])
    full_rebuild = (context_variables.get("build_mode") == "revision"
                    and context_variables.get("workflow_sequence") == "full_rebuild")
    if current is not None and not full_rebuild:
        sources.append(current)
    catalogs = []
    for document in sources:
        if document is None:
            continue  # The verified source had no catalog.
        previous = AppJourneyCatalog.from_document(document)
        if previous.app_id != target_app_id:
            raise ValueError("Existing journey catalog belongs to another app.")
        catalogs.append(previous)
    by_id: dict[str, AppJourney] = {}
    for catalog in (*catalogs, update):
        for journey in catalog.journeys:
            previous_journey = by_id.get(journey.journey_id)
            if previous_journey and previous_journey.audiences and not journey.audiences:
                # The provider fills optional lists with []. A task wording
                # change retains this journey's panel on a partial update.
                journey = journey.model_copy(update={"audiences": previous_journey.audiences})
            by_id[journey.journey_id] = journey
    merged = AppJourneyCatalog(schema_version=update.schema_version, app_id=target_app_id, journeys=tuple(by_id.values()))
    return merged.model_dump_json(indent=2, exclude_unset=True)
