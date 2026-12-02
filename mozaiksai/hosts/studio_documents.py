"""Typed projections for the Studio Project's saved document workspace."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mozaiksai.control_plane.loader import load_selected_refinement_harness
from mozaiksai.core.artifacts import BuildRecord
from mozaiksai.core.session.build_binding import BuildIdentity
from mozaiksai.core.workflow.pack.config import get_workflow_sequence, load_global_pack_graph
from mozaiksai.core.workflow.pack.schema import normalize_step_groups


class ProjectDocumentOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    build_registry_id: BuildIdentity
    target_app_id: BuildIdentity
    artifact_version_id: BuildIdentity
    build_family: str = Field(min_length=1)


class ProjectDocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    build_family: str
    artifact_version_id: str
    available: bool
    version_number: int | None = None
    lifecycle_status: str | None = None


class ProjectDocumentRoute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    change_class: Literal["patch", "design", "feature", "core"]
    workflow_sequence: str
    workflows: list[str]
    affected_declarative_families: list[str]


class ProjectDocumentResume(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: BuildIdentity
    workflow_id: str
    app_id: BuildIdentity


class ProjectDocumentRefinement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_id: BuildIdentity
    build_registry_id: BuildIdentity
    artifact_kind: str
    artifact_key: str
    artifact_version_id: BuildIdentity


class ProjectDocumentDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dashboard_app_id: BuildIdentity
    artifact_version: BuildRecord
    dependencies: list[ProjectDocumentInput]
    routes: list[ProjectDocumentRoute]
    resume: ProjectDocumentResume | None = None
    refinement: ProjectDocumentRefinement | None = None
    unavailable_reason: str | None = None


def project_document_routes(build_family: str) -> list[ProjectDocumentRoute]:
    """Inspect declared policy; this projection never chooses or executes a route."""
    policy = load_selected_refinement_harness().routing_for_artifact(build_family)
    if policy is None:
        return []
    registry = load_global_pack_graph()
    routes = []
    for change_class, route in policy.routes:
        sequence = get_workflow_sequence(registry, route.workflow_sequence) if registry else None
        if sequence is None:
            raise ValueError("The document's refinement sequence is unavailable")
        routes.append(ProjectDocumentRoute.model_validate({
            "change_class": change_class,
            "workflow_sequence": sequence.id,
            "workflows": [workflow for group in normalize_step_groups(sequence.steps, pack=registry) for workflow in group],
            "affected_declarative_families": sequence.affected_declarative_families,
        }))
    return routes
