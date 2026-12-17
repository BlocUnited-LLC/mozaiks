"""Serialize generated journeys under the Factory run's bound app identity."""

import json
from typing import Any

from factory_app.workflows._shared.platform.build_target import require_build_binding
from factory_app.workflows._shared.revision_app_source import (
    revision_baseline_required,
    revision_source_artifact_id,
)
from mozaiksai.core.app_context import (
    AppJourney,
    AppJourneyCatalog,
    index_source_scan,
    select_source_file_map,
)
from mozaiksai.core.app_context.journeys import journey_page_bindings
from mozaiksai.core.runtime.app.paths import page_schema_name
from mozaiksai.core.workflow.task_batches import task_evidence_digest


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
    return merged.to_document()


def bind_generated_journeys(
    document: str, *, app_id: str, files: dict[str, str], previous: str | None = None,
) -> str:
    """Bind only new Factory rows after page compilation, before artifact validation."""
    catalog = AppJourneyCatalog.from_document(document)
    baseline = AppJourneyCatalog.from_document(previous) if previous is not None else None
    if catalog.app_id != app_id or (baseline and baseline.app_id != app_id):
        raise ValueError("Journey catalog belongs to another app.")
    retained = {row.journey_id for row in baseline.journeys} if baseline else set()
    pending = [row for row in catalog.journeys if row.journey_id not in retained and not row.graph_node_ids]
    if not pending:
        return document

    # Use the same app-relative paths as verified exports. Index just navigation
    # and page schemas, never the catalog being produced or the full codebase.
    inputs = {path: text for path, text in files.items() if page_schema_name(path)}
    if not inputs:
        return document
    manifest = "ui/route_manifest.json"
    if manifest in files:
        inputs[manifest] = files[manifest]
    scan = select_source_file_map(inputs)
    if scan.file_map.keys() != inputs.keys():
        return document
    index = index_source_scan(
        app_id=app_id, artifact_version_id=task_evidence_digest(inputs), scan_result=scan,
    )
    bindings = journey_page_bindings(index)
    # Without an explicit route only a single, declared landing page is certain.
    landing = None
    if len(inputs) == 1 and manifest not in files and "app.json" in files:
        startup = json.loads(files["app.json"]).get("startup")
        if isinstance(startup, dict) and isinstance(startup.get("landing_spot"), str):
            landing = startup["landing_spot"]
    updates = {}
    for row in pending:
        node_id = bindings.get(row.start_route or landing or "")
        if node_id:
            updates[row.journey_id] = row.model_copy(update={"graph_node_ids": (node_id,)})
    if not updates:
        return document
    rows = tuple(updates.get(row.journey_id, row) for row in catalog.journeys)
    return catalog.model_copy(update={"journeys": rows}).to_document()
