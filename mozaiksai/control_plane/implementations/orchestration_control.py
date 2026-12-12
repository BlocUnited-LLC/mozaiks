"""Builder-session Refinement Engine harness.

This is the Refinement Engine entrypoint for build-affecting requests that
arrive through Studio or other builder surfaces. It is intentionally *not* a
global prompt or a workflow-local AG2 handoff graph.

Today the harness delegates refinement-classified requests to the authoritative
LLM-backed refinement router. Future builder-session analyzers can plug into the
same harness without changing the SessionRouter contract.
"""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Collection
from typing import Any

from anyio import CancelScope

from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config
from mozaiksai.control_plane.contracts import (
    CodingWorkerRequest,
    CodingWorkerResult,
    ContractSurfacePlan,
    HarnessDecision,
    ProposedFileChange,
    RegistryRunState,
    StagedPatchProposal,
    SurfacePlanExecutionResult,
)
from mozaiksai.control_plane.invalidation import (
    ArtifactInvalidationService,
    get_artifact_invalidation_service,
)
from mozaiksai.control_plane.metrics import (
    ControlPlaneBuildTimer,
    check_token_usage,
)
from mozaiksai.control_plane.refinement_tracking import record_refinement_event
from mozaiksai.control_plane.runtime import ControlPlaneCheckpointRuntime
from mozaiksai.core.artifacts import BuildRecordStore
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.session.model import TriggerInput
from mozaiksai.core.session.trigger_routing import TriggerRoutingContribution
from mozaiksai.core.usage.context import AuxiliaryUsageContext, resolve_auxiliary_usage_context

from .coding_worker import ScopedRefinementCodingWorker, get_coding_worker
from .contract_surface_planner import (
    ContractSurfacePlanner,
    get_contract_surface_planner,
    validate_contract_surface_plan,
)
from .harness_decision import FirstPartyHarnessDecisionPolicy, get_harness_decision_policy
from .refinement_router import (
    RefinementRequest,
    RefinementRoutingDecision,
    RefinementTriggerRouteResolver,
)
from .scope_proposer import ArtifactScopeProposer, get_scope_proposer
from .surface_regeneration_worker import SurfaceRegenerationWorker, get_surface_regeneration_worker


class OrchestrationControlHarness:
    """Refinement Engine harness for builder-session routing.

    The harness owns builder-context interception and delegates to narrower
    analyzers or routers. It should stay above workflow-local AG2 execution.
    """

    def __init__(
        self,
        *,
        checkpoint_runtime: ControlPlaneCheckpointRuntime | None = None,
        refinement_resolver: RefinementTriggerRouteResolver | None = None,
        coding_worker: ScopedRefinementCodingWorker | None = None,
        decision_policy: FirstPartyHarnessDecisionPolicy | None = None,
        scope_proposer: ArtifactScopeProposer | None = None,
        contract_surface_planner: ContractSurfacePlanner | None = None,
        surface_regeneration_worker: SurfaceRegenerationWorker | None = None,
        artifact_invalidation: ArtifactInvalidationService | None = None,
        config_loader: Any = load_control_plane_config,
    ) -> None:
        self._checkpoint_runtime = checkpoint_runtime
        classifier = self._get_checkpoint_handler("request_submitted")
        self._refinement_resolver = (
            refinement_resolver
            or self._bind_checkpoint_handler(
                "route_requested",
                classifier=classifier,
            )
            or RefinementTriggerRouteResolver(classifier=classifier)
        )
        self._coding_worker = coding_worker or self._get_checkpoint_handler("coding_requested") or get_coding_worker()
        self._decision_policy = (
            decision_policy or self._get_checkpoint_handler("decision_requested") or get_harness_decision_policy()
        )
        self._scope_proposer = scope_proposer or self._get_checkpoint_handler("scope_requested") or get_scope_proposer()
        self._contract_surface_planner = (
            contract_surface_planner
            or self._get_checkpoint_handler("contract_surface_requested")
            or get_contract_surface_planner()
        )
        self._surface_regeneration_worker = surface_regeneration_worker or get_surface_regeneration_worker()
        self._artifact_invalidation = artifact_invalidation or get_artifact_invalidation_service()
        self._config_loader = config_loader

    def _get_checkpoint_handler(self, event_name: str) -> Any:
        if self._checkpoint_runtime is None or not self._checkpoint_runtime.has_checkpoint(event_name):
            return None
        return self._checkpoint_runtime.get_checkpoint(event_name)

    def _bind_checkpoint_handler(self, event_name: str, /, **dependencies: Any) -> Any:
        if self._checkpoint_runtime is None or not self._checkpoint_runtime.has_checkpoint(event_name):
            return None
        return self._checkpoint_runtime.bind_checkpoint(event_name, **dependencies)

    def current_config(self) -> ControlPlaneConfig:
        config = self._config_loader()
        return config if isinstance(config, ControlPlaneConfig) else ControlPlaneConfig.model_validate(config)

    def enabled(self) -> bool:
        return bool(self.current_config().enabled)

    def coding_enabled(self) -> bool:
        return bool(self.current_config().coding_enabled())

    def contract_surface_enabled(self) -> bool:
        config = self.current_config()
        return bool(config.enabled and config.contract_surface.enabled)

    async def resolve(self, trigger: TriggerInput) -> TriggerRoutingContribution | None:
        """Resolve builder-session routing contributions for a trigger.

        Current supported path:
        - `trigger_source == "refinement"` -> LLM-backed change classification
          and refinement routing.

        All other trigger sources fall through to the normal SessionRouter flow.
        """

        if not self.enabled():
            return None
        return await self._refinement_resolver.resolve(trigger)

    def request_from_payload(
        self,
        *,
        payload: dict,
        app_id: str | None = None,
        target_app_id: str | None = None,
        user_id: str | None = None,
        requested_workflow_id: str | None = None,
        default_source_surface: str | None = None,
        usage_context: AuxiliaryUsageContext | None = None,
    ) -> RefinementRequest | None:
        """Normalize a builder refinement payload into the typed request contract."""

        return self._refinement_resolver.request_from_payload(
            payload=payload,
            app_id=app_id,
            target_app_id=target_app_id,
            user_id=user_id,
            requested_workflow_id=requested_workflow_id,
            default_source_surface=default_source_surface,
            usage_context=usage_context,
        )

    async def route_refinement_request(
        self,
        request: RefinementRequest,
    ) -> RefinementRoutingDecision:
        """Run authoritative refinement classification + routing for one request."""

        if not self.enabled():
            raise RuntimeError("Refinement Engine is disabled in app/config/refinement_policy.yaml")

        _app_id = str(request.app_id or "")
        await record_refinement_event(
            event_kind="request_received",
            request_id=request.request_id,
            app_id=_app_id,
            intent=str(request.raw_user_request or ""),
        )

        try:
            with ControlPlaneBuildTimer(
                "route_refinement",
                request_id=request.request_id,
                app_id=request.app_id,
            ):
                decision = await self._refinement_resolver.route(request)
        except Exception as exc:
            await record_refinement_event(
                event_kind="failed",
                request_id=request.request_id,
                app_id=_app_id,
                outcome="error",
                error=str(exc),
            )
            raise

        await record_refinement_event(
            event_kind="classified",
            request_id=request.request_id,
            app_id=_app_id,
            change_class=decision.change_class,
            workflow_sequence=decision.workflow_sequence,
            outcome="ok",
        )
        return decision

    async def prepare_contract_surface_request(
        self,
        *,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        workspace_files: dict[str, str],
        allowed_paths: list[str] | None = None,
        context_graph_catalog: dict[str, Any] | None = None,
    ) -> tuple[ContractSurfacePlan | None, HarnessDecision]:
        """Run contract surface planning for feature/design changes on app_bundle artifacts.

        This is the contract-aware refinement path:
        - Eligible: feature or design change class on app_bundle or workflow_bundle
        - The planner identifies which contract surfaces are affected and in what order
        - The decision policy shapes this into a targeted_regeneration decision
        - Falls back to workflow_reentry when confidence is low or scope is too broad

        Returns (plan, decision). plan is None when the fallback path is taken.
        """

        if not self.contract_surface_enabled():
            raise RuntimeError("Contract surface planning is disabled in app/config/refinement_policy.yaml")

        plan: ContractSurfacePlan = await self._contract_surface_planner.propose(
            refinement_request=refinement_request,
            routing_decision=routing_decision,
            workspace_files=workspace_files,
            allowed_paths=allowed_paths,
            context_graph_catalog=context_graph_catalog,
        )
        if not plan.fallback_to_workflow:
            validate_contract_surface_plan(
                plan=plan, refinement_request=refinement_request,
                routing_decision=routing_decision, workspace_files=workspace_files,
                allowed_paths=allowed_paths,
            )

        decision: HarnessDecision = self._decision_policy.for_contract_surface_plan(
            routing_decision=routing_decision,
            plan=plan,
        )
        return (None if plan.fallback_to_workflow else plan), decision

    async def execute_surface_plan(
        self,
        *,
        plan: ContractSurfacePlan,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        workspace_files: dict[str, str],
        allowed_paths: list[str] | None = None,
    ) -> SurfacePlanExecutionResult:
        """Execute a ContractSurfacePlan surface by surface.

        Each surface in the plan is executed in dependency order (data_schema
        before module_action, module_action before page_binding, etc.).
        File outputs accumulate across surfaces so later surfaces see the
        updated content from earlier ones.

        workspace_files is the complete verified saved artifact. The worker
        revalidates every resolved path and the optional explicit write scope.

        Raises RuntimeError when contract_surface is disabled.
        """
        if not self.contract_surface_enabled():
            raise RuntimeError("Contract surface planning is disabled in app/config/refinement_policy.yaml")

        try:
            return await self._surface_regeneration_worker.execute_plan(
                plan=plan,
                refinement_request=refinement_request,
                routing_decision=routing_decision,
                workspace_files=workspace_files,
                allowed_paths=allowed_paths,
            )
        except (Exception, CancelledError) as exc:
            with CancelScope(shield=True):
                await record_refinement_event(
                    event_kind="cancelled" if isinstance(exc, CancelledError) else "failed",
                    request_id=refinement_request.request_id,
                    app_id=str(refinement_request.app_id or ""),
                    change_class=plan.change_class,
                    outcome="cancelled" if isinstance(exc, CancelledError) else "error",
                    error=str(exc) if not isinstance(exc, CancelledError) else None,
                )
            raise

    def build_harness_decision(self, routing_decision: RefinementRoutingDecision) -> HarnessDecision:
        return self._decision_policy.for_workflow_route(routing_decision)

    async def finalize_surface_output(
        self, *, plan: ContractSurfacePlan, result: SurfacePlanExecutionResult,
        refinement_request: RefinementRequest, routing_decision: RefinementRoutingDecision,
        workspace_files: dict[str, str], run_build_binding: RunBuildBinding,
        allowed_paths: list[str] | None = None, registry_run_state: RegistryRunState | None = None,
        preserved_assets: dict[str, bytes] | None = None,
    ) -> CodingWorkerResult:
        """Admit, validate and store a surface run's output through the coding worker's finalizer.

        ``registry_run_state`` is Studio's server-derived registry read before
        the run began (see ``CodingWorkerRequest.registry_run_state``).
        """
        try:
            finalized = await self._finalize_surface_output(
                plan=plan, result=result, refinement_request=refinement_request,
                routing_decision=routing_decision, workspace_files=workspace_files,
                run_build_binding=run_build_binding, allowed_paths=allowed_paths,
                registry_run_state=registry_run_state,
                preserved_assets=preserved_assets,
            )
        except (Exception, CancelledError) as exc:
            with CancelScope(shield=True):
                await record_refinement_event(
                    event_kind="cancelled" if isinstance(exc, CancelledError) else "failed",
                    request_id=refinement_request.request_id,
                    app_id=str(refinement_request.app_id or ""),
                    change_class=plan.change_class,
                    outcome="cancelled" if isinstance(exc, CancelledError) else "error",
                    error=str(exc) if not isinstance(exc, CancelledError) else None,
                )
            raise
        await self._record_inline_result(
            request_id=refinement_request.request_id, app_id=str(refinement_request.app_id or ""),
            target_app_id=run_build_binding.target_app_id, change_class=plan.change_class,
            result=finalized,
        )
        return finalized

    async def _finalize_surface_output(
        self, *, plan: ContractSurfacePlan, result: SurfacePlanExecutionResult,
        refinement_request: RefinementRequest, routing_decision: RefinementRoutingDecision,
        workspace_files: dict[str, str], run_build_binding: RunBuildBinding,
        allowed_paths: list[str] | None = None, registry_run_state: RegistryRunState | None = None,
        preserved_assets: dict[str, bytes] | None = None,
    ) -> CodingWorkerResult:
        if result.status != "success" or plan.requires_schema_migration or plan.build_family != "app_bundle":
            return CodingWorkerResult(eligible=True, status="failed", error="Surface output requires workflow completion")
        owned_paths = {path for surface in plan.surfaces for path in surface.affected_paths}
        if not result.all_files or set(result.all_files) - owned_paths:
            raise ValueError("Surface output is empty or outside its declared scope")
        app_id = refinement_request.app_id
        if not app_id:
            raise ValueError("Surface output requires an execution host app_id")
        # A surface plan without the user's file limit never authorizes app-owned
        # pack code; with one, the limit is the scope the finalizer checks.
        metadata: dict[str, Any] = {
            "selected_file_paths": sorted(allowed_paths or []),
            "scope_origin": (
                self._selected_scope_origin(refinement_request) if allowed_paths else "surface_plan"
            ),
        }
        request = CodingWorkerRequest(
            app_id=app_id, target_app_id=refinement_request.target_app_id,
            user_id=refinement_request.user_id, run_build_binding=run_build_binding,
            build_family=refinement_request.build_family, build_key=refinement_request.normalized_build_key(),
            build_record_id=refinement_request.build_record_id, requested_workflow_id=routing_decision.workflow_id,
            raw_user_request=refinement_request.raw_user_request, change_class=plan.change_class,
            source_surface=refinement_request.source_surface,
            files={path: workspace_files.get(path, "") for path in owned_paths},
            baseline_files=workspace_files, metadata=metadata, registry_run_state=registry_run_state,
        )
        proposal = StagedPatchProposal(
            proposal_id=run_build_binding.build_id, provider_id="contract_surface_regeneration",
            status="completed", summary=plan.summary, rationale=plan.summary,
            owned_paths=sorted(owned_paths), needs_human_review=True,
            changed_files=[ProposedFileChange(path=path, content=content) for path, content in result.all_files.items()],
        )
        return await self._coding_worker.finalize_proposal(request, proposal, preserved_assets=preserved_assets)

    def build_coding_request(
        self,
        *,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        payload: dict[str, Any] | None = None,
    ) -> CodingWorkerRequest | None:
        if not self.coding_enabled():
            return None
        if routing_decision.change_intent.change_class.value != "patch":
            return None
        raw = dict(payload or {})
        files = raw.get("files")
        safe_files = files if isinstance(files, dict) else {}
        return CodingWorkerRequest(
            app_id=str(refinement_request.app_id or "").strip(),
            target_app_id=refinement_request.target_app_id,
            user_id=str(refinement_request.user_id or "").strip() or None,
            usage_context=refinement_request.usage_context,
            refinement_model=refinement_request.refinement_model,
            build_family=refinement_request.build_family,
            build_key=refinement_request.normalized_build_key(),
            build_record_id=refinement_request.build_record_id,
            requested_workflow_id=routing_decision.workflow_id,
            raw_user_request=refinement_request.raw_user_request,
            source_surface=refinement_request.source_surface,
            change_class=routing_decision.change_intent.change_class.value,
            files={str(path): str(content) for path, content in safe_files.items()},
            validation_strategy=(
                str(raw.get("validation_strategy") or "").strip().lower() or None
            ),
            start_preview=bool(raw.get("start_preview", False)),
            context_seed={
                **dict(routing_decision.context_seed or {}),
                "request_id": refinement_request.request_id,
                "refinement_request": refinement_request.model_dump(mode="python"),
                "routing_decision": routing_decision.model_dump(mode="python"),
            },
            metadata={
                "selected_file_paths": sorted(safe_files.keys()),
                "explicit_file_count": len(safe_files),
                "change_intent": routing_decision.change_intent.model_dump(mode="python"),
                "impact_set": routing_decision.impact_set.model_dump(mode="python"),
            },
        )

    @staticmethod
    def _selected_scope_origin(refinement_request: RefinementRequest) -> str:
        """Studio sets harness_action only after resolving the bound pending decision."""
        action = refinement_request.extra.get("harness_action")
        confirmed = isinstance(action, dict) and action.get("action_id") == "apply_proposed_scope"
        return "confirmed" if confirmed else "explicit"

    async def prepare_coding_request(
        self,
        request: CodingWorkerRequest,
        *,
        confirmation_required_paths: Collection[str],
    ) -> tuple[CodingWorkerRequest | None, HarnessDecision]:
        """Resolve the write scope and record who chose it.

        ``confirmation_required_paths`` (app-owned pack code of the saved
        parent) keeps an inferred scope from applying without the user. It is
        required: a caller states the parent's protected paths, or ``()`` when
        it has none, so no caller gets the unprompted path by omission.
        """
        if not self.coding_enabled():
            raise RuntimeError("Refinement coding worker is disabled in app/config/refinement_policy.yaml")
        refinement_payload = request.context_seed.get("refinement_request")
        routing_payload = request.context_seed.get("routing_decision")
        if not isinstance(refinement_payload, dict) or not isinstance(routing_payload, dict):
            raise RuntimeError("Coding worker request is missing refinement routing context.")

        refinement_request = RefinementRequest.model_validate(refinement_payload)
        routing_decision = RefinementRoutingDecision.model_validate(routing_payload)
        maybe_action = refinement_request.extra.get("harness_action")
        if isinstance(maybe_action, dict) and maybe_action.get("action_id") == "apply_proposed_scope" and not request.files:
            raise ValueError("Confirmed scope requires the files from the pending decision")
        if request.files:
            explicit_paths = sorted(request.files.keys())
            decision = self._decision_policy.for_scope_resolution(
                routing_decision=routing_decision,
                proposal=None,
                selected_paths=explicit_paths,
                explicit_scope=True,
                confirmation_required_paths=confirmation_required_paths,
            )
            metadata = dict(request.metadata or {})
            metadata["selected_file_paths"] = explicit_paths
            metadata["explicit_file_count"] = len(request.files)
            metadata["scope_origin"] = self._selected_scope_origin(refinement_request)
            return request.model_copy(update={"metadata": metadata}), decision

        refinement_request = refinement_request.model_copy(update={
            "app_id": request.app_id,
            "user_id": request.user_id,
            "target_app_id": request.target_app_id,
            "usage_context": resolve_auxiliary_usage_context(
                app_id=request.app_id, user_id=request.user_id, context=request.usage_context,
                target_app_id=request.artifact_app_id, run_build_binding=request.run_build_binding,
            ),
        })
        proposal = await self._scope_proposer.propose(
            refinement_request=refinement_request,
            routing_decision=routing_decision,
            payload={"selected_file_paths": list((request.metadata or {}).get("selected_file_paths") or [])},
        )
        resolved_files: dict[str, str] = {}
        if proposal.resolution == "scoped_files":
            resolved_files = await self._scope_proposer.materialize_files(
                refinement_request=refinement_request,
                selected_paths=proposal.selected_paths,
            )
        decision = self._decision_policy.for_scope_resolution(
            routing_decision=routing_decision,
            proposal=proposal,
            selected_paths=sorted(resolved_files.keys()),
            explicit_scope=False,
            confirmation_required_paths=confirmation_required_paths,
        )
        metadata = dict(request.metadata or {})
        metadata["scope_proposal"] = proposal.model_dump(mode="python")
        metadata["selected_file_paths"] = sorted(resolved_files.keys())
        metadata["explicit_file_count"] = len(resolved_files)
        metadata["scope_origin"] = "auto_proposal"
        if decision.decision_type != "auto_patch":
            return None, decision
        return request.model_copy(update={"files": resolved_files, "metadata": metadata}), decision

    async def execute_coding_request(
        self, request: CodingWorkerRequest, *, preserved_assets: dict[str, bytes] | None = None,
    ) -> CodingWorkerResult:
        if not self.coding_enabled():
            raise RuntimeError("Refinement coding worker is disabled in app/config/refinement_policy.yaml")

        request_id = str(request.context_seed.get("request_id") or "").strip() or "unknown"

        try:
            with ControlPlaneBuildTimer(
                "coding_worker",
                request_id=request_id,
                app_id=request.app_id,
            ):
                result = await self._coding_worker.execute(
                    request, **({"preserved_assets": preserved_assets} if preserved_assets else {}),
                )
        except CancelledError:
            with CancelScope(shield=True):
                await record_refinement_event(
                    event_kind="cancelled",
                    request_id=request_id,
                    app_id=request.app_id,
                    change_class=request.change_class,
                    outcome="cancelled",
                )
            raise
        except Exception as exc:
            await record_refinement_event(
                event_kind="failed",
                request_id=request_id,
                app_id=request.app_id,
                change_class=request.change_class,
                outcome="error",
                error=str(exc),
            )
            raise

        await self._record_inline_result(
            request_id=request_id, app_id=request.app_id, target_app_id=request.artifact_app_id,
            change_class=request.change_class, result=result,
        )
        return result

    @staticmethod
    async def _record_inline_result(
        *, request_id: str, app_id: str, target_app_id: str, change_class: str,
        result: CodingWorkerResult,
    ) -> None:
        provider = result.metadata.get("coding_provider")
        usage = provider.get("usage") if isinstance(provider, dict) else None
        token_count = usage.get("total_tokens") if isinstance(usage, dict) else None
        check_token_usage(
            stage="coding_worker",
            token_count=token_count,
            request_id=request_id,
            app_id=app_id,
        )
        event_kind, outcome = {
            "validated": ("completed", "ok"),
            "failed": ("failed", "error"),
            "planned": ("planned", "skipped"),
            "ineligible": ("ineligible", "skipped"),
        }[result.status]
        await record_refinement_event(
            event_kind=event_kind,
            request_id=request_id,
            app_id=app_id,
            change_class=change_class,
            outcome=outcome,
            error=result.error,
            metadata={
                "coding_status": result.status,
                "validation_status": (result.validation_result or {}).get("validation_status"),
                "build_record_id": result.metadata.get("build_record_id"),
                "target_app_id": target_app_id,
                "blocked_reason": result.blocked_reason,
                "token_count": token_count,
            },
        )

    async def persist_revision_invalidation(
        self,
        *,
        refinement_request: RefinementRequest,
        routing_decision: RefinementRoutingDecision,
        change_request_id: str | None,
        artifact_store: BuildRecordStore | None = None,
    ) -> dict[str, object]:
        return await self._artifact_invalidation.invalidate_for_change_request(
            refinement_request=refinement_request,
            routing_decision=routing_decision,
            change_request_id=change_request_id,
            artifact_store=artifact_store,
        )

    def build_coding_result_decision(
        self,
        request: CodingWorkerRequest,
        result: CodingWorkerResult,
    ) -> HarnessDecision:
        routing_payload = request.context_seed.get("routing_decision")
        if not isinstance(routing_payload, dict):
            raise RuntimeError("Coding worker request is missing refinement routing context.")
        routing_decision = RefinementRoutingDecision.model_validate(routing_payload)
        return self._decision_policy.for_coding_result(
            routing_decision=routing_decision,
            selected_paths=list((request.metadata or {}).get("selected_file_paths") or []),
            result=result,
        )

_harness: OrchestrationControlHarness | None = None


def get_orchestration_control_harness() -> OrchestrationControlHarness:
    global _harness
    if _harness is None:
        _harness = OrchestrationControlHarness()
    return _harness
