"""App-owned user journeys and deterministic selection for a build's context graph."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from mozaiksai.core.runtime.app.paths import APP_JOURNEY_CATALOG_PATH, page_schema_sources

from ._action_impact import action_impact
from ._form_impact import form_impact, resolved_page_calls
from .context_graph import is_route_manifest
from .health import ContextGraphHealthReport
from .impact_analysis import analyze_impact, build_graph_snapshot_identity
from .indexer import AppContextIndex
from .models import (
    AppContextGraph,
    AppContextStaleStatus,
    GraphEdgeType,
    GraphNodeType,
    GraphSnapshotIdentity,
    ImpactDirection,
    ImpactEvidence,
    ImpactQuery,
)

JourneyId = Annotated[
    str, StringConstraints(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_-]*$")
]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
NodeId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
_MAX_CATALOG_BYTES = 4 * 1024 * 1024


def _check_catalog_size(content: str | bytes) -> None:
    if len(content) > _MAX_CATALOG_BYTES or (
        isinstance(content, str) and len(content.encode("utf-8")) > _MAX_CATALOG_BYTES
    ):
        raise ValueError("Journey catalog exceeds the 4 MiB limit")


class AppJourneyAudience(BaseModel):
    """A task perspective declared by an app for this journey."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: JourneyId
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]


class AppJourney(BaseModel):
    """One user goal and the source-backed app features it exercises."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    journey_id: JourneyId
    task: Text
    starting_state: Text
    success_criterion: Text
    start_route: str | None = Field(default=None, max_length=1024)
    graph_node_ids: tuple[NodeId, ...] = Field(default=(), max_length=64)
    audiences: tuple[AppJourneyAudience, ...] = Field(default=(), max_length=8)

    @field_validator("audiences")
    @classmethod
    def _unique_audience_ids(cls, values: tuple[AppJourneyAudience, ...]) -> tuple[AppJourneyAudience, ...]:
        if len(values) != len({audience.id for audience in values}):
            raise ValueError("Duplicate audience id in app journey")
        return values

    @field_validator("start_route")
    @classmethod
    def _app_relative_route(cls, path: str | None) -> str | None:
        if path is not None and (
            not re.fullmatch(r"/(?:[A-Za-z0-9._~:@-]+(?:/[A-Za-z0-9._~:@-]+)*/?)?", path)
            or any(segment in {".", ".."} for segment in path.split("/"))
        ):
            raise ValueError("start_route must be an app-relative route path")
        return path

    @field_validator("graph_node_ids")
    @classmethod
    def _unique_node_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) != len(set(values)):
            raise ValueError("Duplicate journey graph_node_ids")
        return values


class AppJourneyCatalog(BaseModel):
    """Portable declaration for journeys tested against a single app."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["mozaiks.app_journeys.v1"] = "mozaiks.app_journeys.v1"
    app_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    journeys: tuple[AppJourney, ...] = Field(min_length=1, max_length=512)

    @classmethod
    def from_document(cls, content: str | bytes) -> AppJourneyCatalog:
        """Apply the same size and schema checks to bundle and filesystem input."""
        _check_catalog_size(content)
        return cls.model_validate_json(content)

    @property
    def catalog_sha256(self) -> str:
        """Hash normalized rows, including defaults, independent of file formatting."""
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def to_document(self) -> str:
        """Produce a portable UTF-8 catalog within the loader's byte budget."""
        content = self.model_dump_json(exclude_unset=True)
        _check_catalog_size(content)
        return content

    @model_validator(mode="after")
    def _unique_journeys(self) -> AppJourneyCatalog:
        if len({journey.journey_id for journey in self.journeys}) != len(self.journeys):
            raise ValueError("Duplicate journey_id in app journey catalog")
        return self


class AppJourneySelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    journey_ids: tuple[str, ...]
    reason: Literal["baseline", "graph_unavailable", "graph_incomplete", "impact"]
    graph_digest: str | None = None


def load_app_journeys(app_root: Path) -> AppJourneyCatalog | None:
    """Read the optional config/journeys.json under the supplied app directory."""
    root = app_root.resolve()
    path = (root / APP_JOURNEY_CATALOG_PATH).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Journey catalog must reside inside the app directory")
    try:
        with path.open("rb") as stream:
            content = stream.read(_MAX_CATALOG_BYTES + 1)
    except FileNotFoundError:
        return None
    return AppJourneyCatalog.from_document(content)


def select_affected_journeys(
    catalog: AppJourneyCatalog,
    *,
    graph: AppContextGraph | None = None,
    changed_node_ids: Collection[str] | None = None,
    graph_health: ContextGraphHealthReport | None = None,
) -> AppJourneySelection:
    """Prioritize declared journeys for trusted, build-matched graph changes.

    Unknown or incomplete coverage selects the baseline. All returned ids name
    work to execute. An empty exact selection means no declared coverage matched.
    """
    all_ids = tuple(journey.journey_id for journey in catalog.journeys)
    if graph is not None and graph.app_id != catalog.app_id:
        raise ValueError("Journey catalog and graph belong to different apps")
    if isinstance(changed_node_ids, (str, bytes)):
        raise ValueError("changed_node_ids must be a collection of graph node identifiers")
    identity = build_graph_snapshot_identity(graph) if graph is not None else None
    digest = identity.identity_digest if identity is not None else None
    if not changed_node_ids:
        return AppJourneySelection(journey_ids=all_ids, reason="baseline", graph_digest=digest)
    if graph is None or identity is None:
        return AppJourneySelection(journey_ids=all_ids, reason="graph_unavailable")

    baseline = AppJourneySelection(
        journey_ids=all_ids, reason="graph_incomplete", graph_digest=digest
    )
    if graph_health is not None and graph_health.status != "healthy":
        return baseline
    evidence = _impact_evidence(catalog, graph, identity, changed_node_ids)
    if evidence is None:
        return baseline
    affected = {item.affected_node_id for item in evidence}
    return AppJourneySelection(
        journey_ids=tuple(
            journey.journey_id
            for journey in catalog.journeys
            if not journey.graph_node_ids or not affected.isdisjoint(journey.graph_node_ids)
        ),
        reason="impact",
        graph_digest=digest,
    )


def _impact_evidence(
    catalog: AppJourneyCatalog, graph: AppContextGraph,
    identity: GraphSnapshotIdentity, changed_node_ids: Collection[str],
) -> list[ImpactEvidence] | None:
    if not _current(graph):
        return None
    known_ids = {node.node_id for node in graph.nodes}
    seeds = set(changed_node_ids)
    if not seeds.issubset(known_ids):
        return None
    if any(not known_ids.issuperset(journey.graph_node_ids) for journey in catalog.journeys):
        return None

    query = ImpactQuery(
        snapshot_digest=identity.identity_digest,
        seed_node_ids=sorted(seeds),
        allowed_edge_types=list(GraphEdgeType),
        direction=ImpactDirection.INBOUND,
        max_depth=8,
        max_results=500,
    )
    try:
        report = analyze_impact(graph=graph, snapshot_identity=identity, query=query)
    except ValueError:
        # Symbol seeds require authoritative parser evidence before traversal.
        return None
    if (
        report.truncated
        or report.parser_degradation
        or report.unresolved_relationships
        or report.ambiguity_risks
        or any(item.distance >= query.max_depth for item in report.evidence)
    ):
        return None
    return report.evidence


def _current(graph: AppContextGraph) -> bool:
    return (
        graph.stale_status == AppContextStaleStatus.CURRENT
        and all(node.stale_status == AppContextStaleStatus.CURRENT for node in graph.nodes)
        and all(edge.stale_status == AppContextStaleStatus.CURRENT for edge in graph.edges)
    )


ObservedAction = Annotated[str, StringConstraints(max_length=512, pattern=r"^/api/modules/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$")]


class RecordJourney(AppJourney):
    """Host-only inputs from the generated driver, never accepted in a portable journey."""

    list_endpoint: ObservedAction = Field(exclude=True)
    create_endpoint: ObservedAction = Field(exclude=True)
    submit_endpoint: ObservedAction | None = Field(exclude=True)
    filtered: bool = Field(exclude=True)


class JourneyActionCoverage(BaseModel):
    """Trusted observer input for one baseline, never supplied by the generated app.

    Each journey must run in isolation. Include actions from the whole UI flow,
    excluding fixture and observer requests. Include every form inspected or
    used, even without a submission. Never collect bodies, field values or headers.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str
    artifact_version_id: str
    graph_digest: str
    catalog_sha256: str
    independent: bool = Field(strict=True)
    passing_journey_ids: tuple[JourneyId, ...] = Field(max_length=512)
    action_paths_by_journey: dict[JourneyId, Annotated[tuple[ObservedAction, ...], Field(max_length=128)]] = Field(max_length=512)
    form_section_ids_by_journey: dict[JourneyId, Annotated[tuple[NodeId, ...], Field(max_length=128)]] = Field(max_length=512)

    def matches(self, catalog: AppJourneyCatalog, version: str, digest: str) -> bool:
        ids = {row.journey_id for row in catalog.journeys}
        return (
            self.independent and self.app_id == catalog.app_id
            and self.artifact_version_id == version and self.graph_digest == digest
            and self.catalog_sha256 == catalog.catalog_sha256
            and len(self.passing_journey_ids) == len(ids) and set(self.passing_journey_ids) == ids
            and self.action_paths_by_journey.keys() == ids == self.form_section_ids_by_journey.keys()
        )


class JourneyImpactMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    changed_path: str
    matched_node_id: str
    relationships: tuple[GraphEdgeType, ...]


class JourneyImpact(BaseModel):
    """Why one journey is in the report. No runner or model output is included."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    journey_id: JourneyId
    reason: Literal["baseline", "always_run", "affected", "no_match"]
    route_node_ids: tuple[str, ...] = ()
    matches: tuple[JourneyImpactMatch, ...] = ()


class AppJourneyImpactReport(BaseModel):
    """Advisory comparison of two source indexes for one application."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str
    artifact_version_id: str
    baseline_artifact_version_id: str | None
    baseline_graph_digest: str | None
    changed_paths: tuple[str, ...]
    selection: AppJourneySelection
    journeys: tuple[JourneyImpact, ...]
    warnings: tuple[str, ...]


def _journey_routes(graph: AppContextGraph) -> dict[str, tuple[str, ...]]:
    # A manifest route and a physical schema page can have distinct graph IDs.
    # Keep both as positive evidence. Never guess from a label or URL fragment.
    routes: dict[str, set[str]] = {}
    for node in graph.nodes:
        path = node.metadata.get("route_path")
        if node.node_type in (GraphNodeType.PAGE, GraphNodeType.ROUTE) and isinstance(path, str):
            routes.setdefault(path, set()).add(node.node_id)
    return {path: tuple(sorted(ids)) for path, ids in routes.items()}


def journey_page_bindings(index: AppContextIndex) -> dict[str, str]:
    """Resolve exact routes to a single indexed schema page, including manifest aliases."""
    graph = index.app_context_graph
    if _index_warnings(index, index.app_id):
        return {}
    nodes = {node.node_id: node for node in graph.nodes}
    pages = {
        node.node_id for node in graph.nodes
        if node.node_type == GraphNodeType.PAGE and node.metadata.get("route_path")
    }
    renders: dict[str, set[str]] = {}
    sources: dict[str, set[str]] = {}
    for edge in graph.edges:
        if edge.edge_type == GraphEdgeType.RENDERS:
            renders.setdefault(edge.source_node_id, set()).add(edge.target_node_id)
        if edge.edge_type == GraphEdgeType.GENERATED_FROM and edge.source_node_id in pages:
            sources.setdefault(edge.source_node_id, set()).add(edge.target_node_id)

    bindings: dict[str, str] = {}
    for path, ids in _journey_routes(graph).items():
        targets = pages.intersection(ids)
        for node_id in ids:
            if nodes[node_id].node_type == GraphNodeType.ROUTE:
                # A manifest workflow or transition can shadow the physical route.
                rendered = renders.get(node_id, set())
                if len(rendered) != 1 or not rendered.issubset(pages):
                    targets.clear()
                    break
                targets.update(rendered)
        if len(targets) == 1:
            page = next(iter(targets))
            if len(sources.get(page, ())) == 1:
                bindings[path] = page
    return bindings


def _source_links(index: AppContextIndex) -> set[tuple[str, GraphEdgeType, str]]:
    # The artifact wrapper changes on every revision, even for identical source.
    wrapper = f"artifact:{index.artifact_version_id}"
    return {
        (edge.source_node_id, edge.edge_type, edge.target_node_id)
        for edge in index.app_context_graph.edges
        if wrapper not in (edge.source_node_id, edge.target_node_id)
    }


def _index_warnings(index: AppContextIndex, app_id: str) -> list[str]:
    graph = index.app_context_graph
    if index.app_id != app_id or graph.app_id != app_id:
        raise ValueError("Journey catalog and source indexes belong to different apps")
    warnings: list[str] = []
    version = index.source_ref.metadata.get("artifact_version_id")
    if (
        not index.matches_source_scan or index.source_ref not in graph.source_refs
        or (version is not None and version != index.artifact_version_id)
    ):
        warnings.append("source_snapshot_mismatch")
    if not _current(graph):
        warnings.append("stale_graph")
    if any(node.node_type == GraphNodeType.ROUTE and node.metadata.get("unresolved_schema") for node in graph.nodes):
        warnings.append("unresolved_page_schema")
    schemas = page_schema_sources(path.removeprefix("app/") for path in index.scan_result.file_map)
    if any(len(paths) > 1 for paths in schemas.values()):
        warnings.append("ambiguous_page_source")
    health = ContextGraphHealthReport.model_validate(index.health_report)
    if health.status != "healthy":
        warnings.extend(health.blockers + health.warnings or ["unhealthy_index"])
    scan = index.scan_result.health
    if scan.get("limit_reached") or any(scan.get("skipped", {}).values()):
        warnings.append("incomplete_source_scan")
    if scan.get("source") == "artifact_composition":
        warnings.append("redacted_source_composition")
    return warnings


# Keep the number of bounded traversals independent of the size of an import.
_MAX_REPORT_FILES = 16


def _journey_matches(
    catalog: AppJourneyCatalog, graph: AppContextGraph, identity: GraphSnapshotIdentity,
    changes: tuple[str, ...], routes: dict[str, tuple[str, ...]],
) -> tuple[dict[str, list[JourneyImpactMatch]], str | None]:
    if len(changes) > _MAX_REPORT_FILES:
        return {}, "change_limit_exceeded"
    # Manifest declarations point out to routes. Inbound traversal alone
    # cannot account for all the pages affected by a navigation edit.
    if any(is_route_manifest(path) for path in changes):
        return {}, "route_manifest_changed"
    files = {n.metadata.get("path"): n.node_id for n in graph.nodes if n.node_type == GraphNodeType.FILE}
    matches: dict[str, list[JourneyImpactMatch]] = {}
    # A multi-seed traversal retains only the nearest seed per node. Trace
    # each file separately to distinguish shared coverage from a missing link.
    for path in changes:
        if path not in files:
            return {}, "missing_file_node"
        evidence = _impact_evidence(catalog, graph, identity, [files[path]])
        if evidence is None:
            return {}, "incomplete_impact"
        covered = False
        for journey in catalog.journeys:
            links = set(journey.graph_node_ids).union(routes.get(journey.start_route or "", ()))
            hit = next((item for item in evidence if item.affected_node_id in links), None)
            if hit is None:
                continue
            covered = True
            matches.setdefault(journey.journey_id, []).append(JourneyImpactMatch(
                changed_path=path, matched_node_id=hit.affected_node_id, relationships=tuple(hit.relationship_types),
            ))
        if not covered:
            return {}, "uncovered_change"
    return matches, None


def _scope_form_matches(
    catalog: AppJourneyCatalog, baseline: AppContextIndex, candidate: AppContextIndex, path: str,
    coverage: JourneyActionCoverage, matches: dict[str, list[JourneyImpactMatch]],
) -> None:
    """Refine only direct page matches with complete, independently observed calls."""
    form = form_impact(baseline, candidate, path)
    if not form:
        return
    actions = coverage.action_paths_by_journey
    sections = coverage.form_section_ids_by_journey
    pages = [
        node.node_id for node in candidate.app_context_graph.nodes
        if node.node_type == GraphNodeType.PAGE and node.metadata.get("path") == path
    ]
    if len(pages) != 1:
        return
    page = pages[0]
    bindings = journey_page_bindings(candidate)
    eligible = {
        row.journey_id for row in catalog.journeys
        if row.journey_id in matches and row.graph_node_ids == (page,)
        and (not row.start_route or bindings.get(row.start_route) == page)
    }
    # A journey may reach this form from another page. Positive evidence
    # still applies when direct page coverage cannot justify any exclusions.
    can_exclude = (
        any(form.endpoint in actions[j] and form.section_id in sections[j] for j in eligible)
        and all(
            actions[j] and form.page_actions.issuperset(actions[j]) and form.page_forms.issuperset(sections[j])
            for j in eligible
        )
    )
    for row in catalog.journeys:
        key = row.journey_id
        if not row.graph_node_ids:
            continue
        if form.endpoint in actions[key] or form.action_node_id in row.graph_node_ids:
            matches[key] = [JourneyImpactMatch(
                changed_path=path, matched_node_id=form.action_node_id,
                relationships=(GraphEdgeType.GENERATED_FROM, GraphEdgeType.CALLS),
            )]
        elif form.section_id in sections[key]:
            matches.setdefault(key, [JourneyImpactMatch(
                changed_path=path, matched_node_id=page, relationships=(GraphEdgeType.GENERATED_FROM,),
            )])
        elif can_exclude and key in eligible:
            del matches[key]


def _scope_action_matches(
    catalog: AppJourneyCatalog, baseline: AppContextIndex, candidate: AppContextIndex, path: str,
    coverage: JourneyActionCoverage, matches: dict[str, list[JourneyImpactMatch]],
) -> None:
    action = action_impact(baseline, candidate, path)
    if not action:
        return
    endpoint = action.endpoint
    pages = {n.node_id: n.metadata["path"] for n in candidate.app_context_graph.nodes
             if n.node_type == GraphNodeType.PAGE and n.metadata.get("path")}
    bindings = journey_page_bindings(candidate)
    hit = JourneyImpactMatch(changed_path=path, matched_node_id=action.action_node_id,
                             relationships=(GraphEdgeType.CONTAINS, GraphEdgeType.DECLARES))
    include, exclude = set(), set()
    page_calls = {}
    for row in catalog.journeys:
        key = row.journey_id
        paths = coverage.action_paths_by_journey[key]
        if not row.graph_node_ids:
            continue
        if not isinstance(row, RecordJourney):
            # A custom or private journey can have additional fixture dependencies.
            if endpoint in paths:
                include.add(key)
            continue
        page = bindings.get(row.start_route or "")
        if not page or row.graph_node_ids != (page,) or page not in pages:
            return
        if page not in page_calls:
            page_calls[page] = resolved_page_calls(candidate, pages[page])
            if page_calls[page] != resolved_page_calls(baseline, pages[page]):
                return
        calls = page_calls[page]
        expected = {row.list_endpoint}
        if row.submit_endpoint:
            expected.add(row.submit_endpoint)
        if set(paths) != expected or not (expected | {row.create_endpoint}) <= calls.keys():
            return
        if endpoint not in calls:
            continue
        node_id, slots = calls[endpoint]
        if node_id != action.action_node_id or (action.filtered and len(slots) != 1):
            return
        # The observer seeds every non-create journey and reads the list.
        # Only the generated filter operation verifies a nonempty search.
        if endpoint == row.create_endpoint or (
            endpoint in paths and (not action.filtered or row.list_endpoint != endpoint or row.filtered)
        ):
            include.add(key)
        elif key in matches and matches[key][0].matched_node_id == page:
            exclude.add(key)
    if include:
        for key in include:
            matches[key] = [hit]
        for key in exclude:
            del matches[key]


def report_journey_impact(
    catalog: AppJourneyCatalog, *, candidate: AppContextIndex, baseline: AppContextIndex | None = None,
    baseline_coverage: JourneyActionCoverage | None = None,
) -> AppJourneyImpactReport:
    """Explain a real source diff without mutating the catalog or scheduling checks.

    An exact start route adds evidence. It cannot narrow an always-run journey.
    Only pass baseline_coverage from a trusted, complete independent browser run.
    Use the original scan for comparison, since redaction can hide a change.
    """
    graph = candidate.app_context_graph
    warnings = _index_warnings(candidate, catalog.app_id)
    routes = _journey_routes(graph)
    changes: tuple[str, ...] = ()
    baseline_digest = None
    if baseline is not None:
        warnings.extend(_index_warnings(baseline, catalog.app_id))
        baseline_digest = build_graph_snapshot_identity(baseline.app_context_graph).identity_digest
        before, after = baseline.scan_result.file_map, candidate.scan_result.file_map
        changes = tuple(sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path)))
        if before.keys() - after.keys():
            warnings.append("removed_source")
        if changes and baseline.artifact_version_id == candidate.artifact_version_id:
            warnings.append("reused_artifact_version")
        if changes and not warnings:
            # Candidate-only traversal cannot see a route or dependency that disappeared.
            previous = _journey_routes(baseline.app_context_graph)
            if _source_links(baseline) - _source_links(candidate) or any(
                not set(ids).issubset(routes.get(route, ())) for route, ids in previous.items()
            ):
                warnings.append("removed_graph_link")

    identity = build_graph_snapshot_identity(graph)
    matches: dict[str, list[JourneyImpactMatch]] = {}
    if changes and not warnings:
        matches, warning = _journey_matches(catalog, graph, identity, changes, routes)
        if warning:
            warnings.append(warning)
        elif (len(changes) == 1 and baseline is not None and baseline_digest and baseline_coverage
              and baseline_coverage.matches(catalog, baseline.artifact_version_id, baseline_digest)):
            _scope_form_matches(catalog, baseline, candidate, changes[0], baseline_coverage, matches)
            _scope_action_matches(catalog, baseline, candidate, changes[0], baseline_coverage, matches)

    rows: list[JourneyImpact] = []
    for journey in catalog.journeys:
        hits = matches.get(journey.journey_id, [])
        rows.append(JourneyImpact(
            journey_id=journey.journey_id,
            reason=(
                "baseline" if not changes or warnings else
                "affected" if hits else
                "always_run" if not journey.graph_node_ids else "no_match"
            ),
            route_node_ids=routes.get(journey.start_route or "", ()),
            matches=tuple(hits),
        ))
    selection = AppJourneySelection(
        journey_ids=tuple(row.journey_id for row in rows if row.reason != "no_match"),
        reason="baseline" if not changes else "graph_incomplete" if warnings else "impact",
        graph_digest=identity.identity_digest,
    )
    return AppJourneyImpactReport(
        app_id=catalog.app_id, artifact_version_id=candidate.artifact_version_id,
        baseline_artifact_version_id=baseline.artifact_version_id if baseline else None,
        baseline_graph_digest=baseline_digest, changed_paths=changes,
        selection=selection, journeys=tuple(rows), warnings=tuple(sorted(set(warnings))),
    )
