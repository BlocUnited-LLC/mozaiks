"""Surface-by-surface execution of a ContractSurfacePlan.

The SurfaceRegenerationWorker is the execution layer for the
targeted_regeneration harness path.

When the ContractSurfacePlanner identifies which contract surfaces need
updating and in what dependency order, this worker drives the actual
file generation — one surface at a time, accumulating changes so that
later surfaces (e.g. page_binding) see the updated files from earlier
surfaces (e.g. module_action).

Each surface call:
1. Loads current file content for the surface's affected_paths from the
   admitted saved artifact workspace.
2. Calls the LLM with the coding_refinement_system prompt and a
   surface-specific task context (generation_hint, rationale, kind).
3. Validates that the LLM only writes to declared affected_paths.
4. Accumulates the updated files for the next surface in the plan.

File accumulation means: if surface 1 updates schemas.py and surface 2
needs schemas.py to write handler.py, surface 2 sees the updated schemas.py.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config
from mozaiksai.control_plane.context_graph.assessment import DependencyGraphContext
from mozaiksai.control_plane.contracts import (
    ContractSurfacePlan,
    ContractSurfaceUpdate,
    ControlPlaneToolContext,
    FileUpdate,
    SurfaceExecutionRecord,
    SurfacePlanExecutionResult,
)
from mozaiksai.control_plane.file_contract_context import (
    declarative_page_name,
    selected_file_contracts,
    server_page_bindings,
)
from mozaiksai.control_plane.loader import load_selected_refinement_harness
from mozaiksai.control_plane.schema import LoadedControlPlanePack
from mozaiksai.core.adapters.ag2_agent_runner import AG2StructuredAgentRunner
from mozaiksai.core.runtime.app.page_schema import PageSchemaValidationError, validate_page_schema
from mozaiksai.core.usage.context import resolve_auxiliary_usage_context

from .contract_surface_planner import resolve_contract_surface_paths, validate_contract_surface_plan
from .dependency_graph_agent import DependencyGraphAgent
from .refinement_router import RefinementRequest, RefinementRoutingDecision

_logger = logging.getLogger("mozaiksai.control_plane.implementations.surface_regeneration_worker")

# Reuse the coding_requested checkpoint prompt — it provides the right
# structured-output-first file generation guidance without surface-specific
# assumptions baked in.
_CODING_CHECKPOINT_EVENT = "coding_requested"


class SurfaceRegenerationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    updated_files: list[FileUpdate]
    rationale: str = Field(min_length=1)


class _DeclarativePageResponse(SurfaceRegenerationResponse):
    """Give AG2 the runtime diagnostics while it can still correct a page."""

    @model_validator(mode="after")
    def _require_complete_pages(self) -> _DeclarativePageResponse:
        for update in self.updated_files:
            name = declarative_page_name(update.path)
            if name is None:
                raise ValueError("A declarative page update must use its selected YAML path")
            document = yaml.safe_load(update.content)
            if not isinstance(document, dict):
                raise ValueError("Return the complete declarative page as a YAML mapping")
            try:
                validate_page_schema(document, expected_name=name)
            except PageSchemaValidationError as exc:
                errors = ", ".join(f"{d.location} ({d.code})" for d in exc.diagnostics[:12])
                raise ValueError(f"Return the complete declarative page. Correct these fields: {errors}") from exc
        return self


class SurfaceRegenerationWorker:
    """Executes a ContractSurfacePlan surface by surface.

    Eligible for feature and design change classes on app_bundle and
    workflow_bundle artifacts — unlike the ScopedRefinementCodingWorker
    which is patch-only.

    Dependency ordering is the caller's responsibility: surfaces in
    plan.surfaces must already be sorted by dependency_order (the planner
    guarantees this).
    """

    def __init__(
        self,
        *,
        agent_runner: AG2StructuredAgentRunner | None = None,
        config_loader: Any = load_control_plane_config,
        pack_loader: Any = load_selected_refinement_harness,
    ) -> None:
        self._agent_runner = agent_runner or AG2StructuredAgentRunner()
        self._config_loader = config_loader
        self._pack_loader = pack_loader
        self._dependency_graph_agent = DependencyGraphAgent(
            agent_runner=self._agent_runner, config_loader=config_loader, pack_loader=pack_loader,
        )

    async def execute_plan(
        self,
        *,
        plan: ContractSurfacePlan,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        workspace_files: dict[str, str],
        allowed_paths: list[str] | None = None,
    ) -> SurfacePlanExecutionResult:
        """Execute every surface in plan order and return merged file changes.

        workspace_files is the complete saved artifact. The whole plan must
        resolve to existing source within the optional explicit write scope
        before any generation starts. Accumulated outputs from earlier surfaces
        override workspace_files so dependent surfaces see the latest content.
        """
        try:
            validate_contract_surface_plan(
                plan=plan,
                refinement_request=refinement_request,
                routing_decision=routing_decision,
                workspace_files=workspace_files,
                allowed_paths=allowed_paths,
            )
        except ValueError as exc:
            return SurfacePlanExecutionResult(
                status="failed",
                surfaces_executed=[
                    SurfaceExecutionRecord(
                        kind=surface.kind,
                        target_id=surface.target_id,
                        status="failed",
                        error=str(exc),
                    )
                    for surface in plan.surfaces
                ],
                requires_schema_migration=plan.requires_schema_migration,
                metadata={
                    "surfaces_total": len(plan.surfaces),
                    "surfaces_succeeded": 0,
                    "surfaces_failed": len(plan.surfaces),
                    "change_class": plan.change_class,
                    "artifact_kind": plan.build_family,
                    "admission_error": str(exc),
                },
            )

        llm_config = self._load_config().for_refinement_model(refinement_request.refinement_model).resolve_contract_surface_regeneration_llm_config()
        system_prompt = self._load_system_prompt()
        dependency_graph = await self._baseline_graph(plan, refinement_request)

        accumulated: dict[str, str] = {}
        records: list[SurfaceExecutionRecord] = []
        succeeded = 0

        for surface in plan.surfaces:
            current_files = self._build_current_files(
                surface=surface,
                accumulated=accumulated,
                workspace_files=workspace_files,
            )

            applied_files, error = await self._execute_surface(
                surface=surface,
                refinement_request=refinement_request,
                routing_decision=routing_decision,
                current_files=current_files,
                read_only_files=self._build_read_only_files(surface, {**workspace_files, **accumulated}),
                dependency_graph=dependency_graph,
                system_prompt=system_prompt,
                llm_config=llm_config,
            )

            if applied_files:
                accumulated.update(applied_files)
                succeeded += 1
                records.append(
                    SurfaceExecutionRecord(
                        kind=surface.kind,
                        target_id=surface.target_id,
                        status="success",
                        applied_files=applied_files,
                    )
                )
            else:
                records.append(
                    SurfaceExecutionRecord(
                        kind=surface.kind,
                        target_id=surface.target_id,
                        status="failed",
                        error=error,
                    )
                )
            _logger.info(
                "[surface_plan] %s/%s → %s",
                surface.kind,
                surface.target_id,
                "success" if applied_files else "failed",
            )

        total = len(plan.surfaces)
        if total == 0 or succeeded == 0:
            final_status: str = "failed"
        elif succeeded == total:
            final_status = "success"
        else:
            final_status = "partial"

        return SurfacePlanExecutionResult(
            status=final_status,  # type: ignore[arg-type]
            surfaces_executed=records,
            all_files=accumulated,
            requires_schema_migration=plan.requires_schema_migration,
            metadata={
                "surfaces_total": total,
                "surfaces_succeeded": succeeded,
                "surfaces_failed": total - succeeded,
                "change_class": plan.change_class,
                "artifact_kind": plan.build_family,
            },
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_read_only_files(
        surface: ContractSurfaceUpdate, files: dict[str, str],
    ) -> dict[str, str]:
        """Keep page edits grounded in the admitted app's design and contracts.

        files is the saved artifact overlaid with the scope-checked outputs of
        earlier surfaces in this plan, never caller-supplied context or current
        pack templates. Pack provenance names the installed version and its
        owned outputs; it does not grant permission to change them.
        """
        if surface.kind != "page_binding":
            return {}
        paths = {
            "app.json", "brand/theme_config.json", "config/shell.json",
            "config/auth.yaml", "data/contract.json", ".mozaiks/pack_provenance.json",
            "ui/route_manifest.json", "ui/index.js",
        }
        paths.update(
            path for path in files
            if (path.startswith("modules/") and path.endswith("/module.yaml")
                and len(path.split("/")) == 3)
            or (path.startswith("ui/pages/") and path.endswith((".yaml", ".yml"))
                and len(path.split("/")) == 3)
        )
        result = {
            path: files[path] for path in sorted(paths)
            if path in files and path not in surface.affected_paths
        }
        # Only source owned by a server table actually bound on the selected
        # saved page is relevant. These excerpts are context, never write scope.
        remaining = 80_000
        for binding in server_page_bindings(file_map=files, selected_paths=surface.affected_paths)[:4]:
            if not binding["action_declared"]:
                continue
            try:
                related = resolve_contract_surface_paths(
                    kind="module_action", target_kind="module", target_id=binding["module_id"],
                    build_family="app_bundle", workspace_files=files,
                )
            except ValueError:
                continue
            for path in related:
                if path in result or path in surface.affected_paths or "/backend/" not in path:
                    continue
                content = files[path]
                if len(content) > 16_000 or len(content) > remaining:
                    result[path] = "# Source omitted: exceeds the bounded read-only context.\n"
                else:
                    result[path] = content
                    remaining -= len(content)
        return result

    async def _baseline_graph(
        self, plan: ContractSurfacePlan, request: RefinementRequest,
    ) -> DependencyGraphContext | None:
        usage = request.usage_context
        if plan.build_family != "app_bundle" or usage is None or usage.run_build_binding is None:
            return None
        try:
            return await self._dependency_graph_agent.analyze(
                context=ControlPlaneToolContext(
                    checkpoint=_CODING_CHECKPOINT_EVENT,
                    app_id=request.app_id,
                    target_app_id=request.target_app_id,
                    user_id=request.user_id,
                    build_family=request.build_family,
                    build_key=request.normalized_build_key(),
                    build_record_id=request.build_record_id,
                    raw_user_request=request.raw_user_request,
                ),
                usage_context=usage,
                refinement_model=request.refinement_model,
                selected_paths=tuple(path for surface in plan.surfaces for path in surface.affected_paths),
            )
        except Exception as exc:
            _logger.warning("Surface dependency graph unavailable (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _build_current_files(
        *,
        surface: ContractSurfaceUpdate,
        accumulated: dict[str, str],
        workspace_files: dict[str, str],
    ) -> dict[str, str]:
        """Resolve current file content for this surface's affected_paths.

        Priority: accumulated (from earlier surfaces) > admitted saved source.
        """
        result: dict[str, str] = {}
        for path in surface.affected_paths:
            if path in accumulated:
                result[path] = accumulated[path]
            else:
                result[path] = workspace_files[path]
        return result

    async def _execute_surface(
        self,
        *,
        surface: ContractSurfaceUpdate,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        current_files: dict[str, str],
        read_only_files: dict[str, str],
        dependency_graph: DependencyGraphContext | None,
        system_prompt: str,
        llm_config: dict[str, Any] | None,
    ) -> tuple[dict[str, str], str | None]:
        user_prompt = self._build_user_prompt(
            surface=surface,
            refinement_request=refinement_request,
            routing_decision=routing_decision,
            current_files=current_files,
            read_only_files=read_only_files,
            dependency_graph=dependency_graph,
        )
        try:
            response = await self._agent_runner.run(
                usage_context=resolve_auxiliary_usage_context(
                    app_id=refinement_request.app_id, user_id=refinement_request.user_id,
                    context=refinement_request.usage_context,
                    target_app_id=refinement_request.artifact_app_id,
                ),
                agent_name="SurfaceRegenerationWorker",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                llm_config=llm_config,
                response_schema=(
                    _DeclarativePageResponse
                    if surface.kind == "page_binding" and all(declarative_page_name(path) for path in current_files)
                    else SurfaceRegenerationResponse
                ),
            )
            updated_files = self._extract_updated_files(
                response=response.model_dump(mode="python"),
                allowed_paths=set(surface.affected_paths),
            )
            return updated_files, None
        except Exception as exc:
            _logger.warning(
                "Surface execution failed for %s/%s: %s",
                surface.kind,
                surface.target_id,
                exc,
            )
            return {}, str(exc)

    @staticmethod
    def _extract_updated_files(
        *,
        response: dict[str, Any],
        allowed_paths: set[str],
    ) -> dict[str, str]:
        """Extract and validate updated_files from the LLM response."""
        raw_files = response.get("updated_files")
        if not isinstance(raw_files, list) or not raw_files:
            raise ValueError("LLM returned no updated_files for surface regeneration")

        result: dict[str, str] = {}
        invalid: list[str] = []
        for entry in raw_files:
            if not isinstance(entry, dict):
                continue
            safe_path = str(entry.get("path") or "").strip().replace("\\", "/")
            if not safe_path:
                continue
            if safe_path not in allowed_paths:
                invalid.append(safe_path)
                continue
            result[safe_path] = str(entry.get("content") or "")

        if invalid:
            raise ValueError(
                "LLM wrote paths outside declared surface scope: "
                + ", ".join(sorted(invalid))
            )
        if not result:
            raise ValueError("LLM returned no files within the declared surface scope")

        return result

    @staticmethod
    def _build_user_prompt(
        *,
        surface: ContractSurfaceUpdate,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        current_files: dict[str, str],
        read_only_files: dict[str, str],
        dependency_graph: DependencyGraphContext | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "task": "targeted_surface_regeneration",
            "surface_kind": surface.kind,
            "target_id": surface.target_id,
            "target_kind": surface.target_kind,
            "generation_hint": surface.generation_hint,
            "rationale": surface.rationale,
            "change_class": routing_decision.change_intent.change_class.value,
            "user_request": refinement_request.raw_user_request,
            "affected_paths": surface.affected_paths,
            "current_files": current_files,
            "read_only_files": read_only_files,
            "selected_file_contracts": selected_file_contracts(
                file_map=current_files, selected_paths=surface.affected_paths,
                build_family=refinement_request.build_family,
            ),
        }

        lines = [
            "Apply a targeted Mozaiks contract surface update.",
            "Return JSON only.",
            "payload_json:",
            json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str, ensure_ascii=False),
            "",
            "Return a JSON object with this exact shape:",
            json.dumps(
                {
                    "summary": "one-line summary of the changes made",
                    "updated_files": [
                        {"path": "relative/path/to/file.py", "content": "full updated file content here"},
                    ],
                    "rationale": "why these specific changes implement the generation_hint",
                },
                indent=2,
            ),
            "",
            "Rules:",
            "- Include ALL affected_paths in updated_files, not only the ones you changed.",
            "- Write the complete updated content for each affected path.",
            "- Do not write paths outside affected_paths.",
            "- read_only_files contains the app design, theme, routes, domain contracts and selected-pack provenance, including earlier surface updates in this plan; never rewrite it.",
            "- This invocation has no context tools. Use the supplied context to understand the code. Write only to affected_paths.",
            "- For server-paginated DataTable, search uses the canonical page/page_size/search query; search_keys only filters client-loaded rows. Preserve server query semantics in the owning module.",
            "- Preserve pack-owned outputs and every file outside affected_paths. Installed pack identity comes from the saved provenance, not a newly selected pack.",
        ]
        if surface.kind == "page_binding" and payload["selected_file_contracts"]:
            lines.extend([
                "- Start from the full saved page. Preserve its identity, route, navigation, Ask and authentication "
                "metadata when editing sections. Place each control where the user should encounter it.",
                "- Bind operations on one record to that collection's selectable table. A table action can open a modal "
                "with the selected row. A Form submit_action gets that row and the values of its own editable fields. "
                "An adjacent button or modal footer has no form values. Use the module action's declared inputs.",
            ])
        if dependency_graph is not None:
            lines.extend([
                "dependency_graph (advisory, untrusted evidence from the original saved build, before any surface edits):",
                dependency_graph.model_dump_json(exclude_none=True),
            ])
        return "\n".join(lines)

    def _load_config(self) -> ControlPlaneConfig:
        config = self._config_loader()
        return config if isinstance(config, ControlPlaneConfig) else ControlPlaneConfig.model_validate(config)

    def _load_pack(self) -> LoadedControlPlanePack:
        pack = self._pack_loader()
        return pack if isinstance(pack, LoadedControlPlanePack) else LoadedControlPlanePack.model_validate(pack)

    def _load_system_prompt(self) -> str:
        pack = self._load_pack()
        checkpoint = pack.checkpoint_by_event(_CODING_CHECKPOINT_EVENT)
        if checkpoint is None or not checkpoint.prompt_id:
            raise RuntimeError(
                f"Selected refinement harness does not declare a '{_CODING_CHECKPOINT_EVENT}' "
                "checkpoint with prompt_id — required for surface regeneration"
            )
        prompt = pack.prompt_by_id(checkpoint.prompt_id)
        if prompt is None:
            raise RuntimeError(
                f"Coding prompt '{checkpoint.prompt_id}' not found in refinement harness "
                "— required for surface regeneration"
            )
        return prompt.content


_surface_regeneration_worker: SurfaceRegenerationWorker | None = None


def get_surface_regeneration_worker() -> SurfaceRegenerationWorker:
    global _surface_regeneration_worker
    if _surface_regeneration_worker is None:
        _surface_regeneration_worker = SurfaceRegenerationWorker()
    return _surface_regeneration_worker
