from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from factory_app.refinement_harness.tools.app_intelligence import get_app_intelligence_context
from factory_app.refinement_harness.tools.get_artifact_workspace_catalog import (
    get_artifact_workspace_catalog,
)
from factory_app.refinement_harness.tools.get_artifact_workspace_scope import (
    get_artifact_workspace_scope,
)
from factory_app.refinement_harness.tools.get_context_graph_catalog import get_context_graph_catalog
from factory_app.refinement_harness.tools.get_context_graph_scope import get_context_graph_scope
from factory_app.refinement_harness.tools.get_contract_surface_context import (
    get_contract_surface_context,
)
from factory_app.refinement_harness.tools.source_context import (
    get_related_app_source_files,
    read_app_source_file,
    search_app_source_context,
)
from mozaiksai.control_plane import (
    ControlPlaneArtifactChangeRoutesManifest,
    ControlPlaneArtifactRoutingManifest,
    ControlPlaneChangeRouteManifest,
    ControlPlaneManifest,
    ControlPlanePromptsManifest,
    ControlPlaneRoutingManifest,
    ControlPlaneToolCall,
    ControlPlaneToolContext,
    ControlPlaneToolDefinition,
    ControlPlaneToolExecutor,
    ControlPlaneToolsManifest,
    LoadedControlPlanePack,
    app_context,
)
from mozaiksai.control_plane.app_context import AppContextGraphLookupResult
from mozaiksai.control_plane.tools.get_revision_context import get_revision_context
from mozaiksai.core.app_context.context_graph import build_context_graph_from_file_map
from mozaiksai.core.artifacts.models import (
    ArtifactLifecycleStatus,
    ArtifactValidationStatus,
    BuildRecord,
    ChangeClassification,
    ChangeIntentDoc,
    ChangeRequestDoc,
    ImpactSetDoc,
    RefinementRequestPayload,
)
from mozaiksai.core.session.model import (
    RevisionEntry,
    SequenceStatus,
    SessionLifecycle,
    SessionState,
)


@pytest.mark.asyncio
async def test_control_plane_tool_executor_resolves_pack_declared_tool(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "example_tool.py").write_text(
        "\n".join(
            [
                "async def echo_tool(*, context=None):",
                "    return {'checkpoint': context.checkpoint, 'build_family': context.build_family}",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    pack = LoadedControlPlanePack(
        path=tmp_path,
        manifest=ControlPlaneManifest(
            schema_version="mozaiks.refinement_harness.v1",
        ),
        prompts=ControlPlanePromptsManifest(
            schema_version="mozaiks.refinement_harness.v1.prompts",
            prompts=[],
        ),
        tools=ControlPlaneToolsManifest(
            schema_version="mozaiks.refinement_harness.tools.v1",
            tools=[
                ControlPlaneToolDefinition(
                    id="echo_tool",
                    kind="context_tool",
                    description="Echo context",
                    entrypoint="example_tool:echo_tool",
                    available_to=["request_submitted"],
                )
            ],
        ),
    )
    executor = ControlPlaneToolExecutor(pack_loader=lambda: pack)

    result = await executor.execute_tool(
        ControlPlaneToolCall(tool_id="echo_tool", target="request_submitted"),
        context=ControlPlaneToolContext(checkpoint="request_submitted", build_family="app_bundle"),
    )

    assert result.success is True
    assert result.output == {"checkpoint": "request_submitted", "build_family": "app_bundle"}


class _FakeChangeRequest:
    def __init__(self, classification: ChangeClassification) -> None:
        self.classification = classification


class _FakeArtifactStore:
    async def get_build_record(self, *, app_id: str, build_record_id: str):
        return BuildRecord(
            _id=build_record_id,
            app_id=app_id,
            build_family="app_bundle",
            build_key="app_bundle",
            version_number=4,
            lineage_root_id="av_root",
            parent_build_record_id="av_parent",
            lifecycle_status=ArtifactLifecycleStatus.CURRENT,
            validation_status=ArtifactValidationStatus.PASSED,
            source_workflow="AppGenerator",
            commit_metadata={
                "metadata": {},
            },
        )

    async def list_build_records(self, **kwargs):
        return []

    async def list_change_requests(self, *, app_id: str, build_record_id: str | None = None, artifact_version_id: str | None = None, limit: int):
        return [
            _FakeChangeRequest(ChangeClassification.FEATURE),
            _FakeChangeRequest(ChangeClassification.PATCH),
        ]


class _FakeSessionStore:
    async def load(self, *, app_id: str, user_id: str, target_app_id: str | None = None):
        return SessionState(
            session_id=f"session_router::{app_id}::{user_id}",
            app_id=app_id,
            user_id=user_id,
            sequence_status=SequenceStatus.REVISING,
            active_revision_id="rev_1",
            active_change_request_id="cr_1",
            current_revision_scope="core",
            revision_origin_workflow="FinalMemoAssembly",
            restart_from_workflow="MarketResearch",
            lifecycle_state=SessionLifecycle.ACTIVE,
            current_workflow_id="FinalMemoAssembly",
            current_chat_id="chat_1",
            journey_key="plan_build",
            journey_position=7,
            journey_total_steps=8,
            artifact_version_refs={
                "business_plan_bundle": "av_bp_2",
                "executive_summary": "av_exec_1",
            },
            stale_layers={"financial_model": "cr_1"},
            revision_history=[
                RevisionEntry(
                    revision_id="rev_1",
                    change_request_id="cr_1",
                    scope="core",
                    origin_workflow="FinalMemoAssembly",
                    target_workflow="MarketResearch",
                    from_version_refs={"business_plan_bundle": "av_bp_1"},
                )
            ],
        )


def _revision_pack() -> LoadedControlPlanePack:
    return LoadedControlPlanePack(
        path=Path("refinement_harness"),
        manifest=ControlPlaneManifest(
            schema_version="mozaiks.refinement_harness.v1",
            routing=ControlPlaneRoutingManifest(
                default_build_family="business_plan_bundle",
                artifacts=[
                    ControlPlaneArtifactRoutingManifest(
                        build_family="business_plan_bundle",
                        label="business plan bundle",
                        routes=ControlPlaneArtifactChangeRoutesManifest(
                            patch=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_patch"),
                            design=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_design"),
                            feature=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_feature"),
                            core=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_core"),
                        ),
                    ),
                    ControlPlaneArtifactRoutingManifest(
                        build_family="executive_summary",
                        label="executive summary",
                        routes=ControlPlaneArtifactChangeRoutesManifest(
                            patch=ControlPlaneChangeRouteManifest(workflow_sequence="executive_summary_patch"),
                            design=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_design"),
                            feature=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_design"),
                            core=ControlPlaneChangeRouteManifest(workflow_sequence="business_plan_core"),
                        ),
                    ),
                ],
            ),
        ),
        prompts=ControlPlanePromptsManifest(schema_version="mozaiks.refinement_harness.v1.prompts", prompts=[]),
        tools=ControlPlaneToolsManifest(schema_version="mozaiks.refinement_harness.tools.v1", tools=[]),
    )


class _RevisionArtifactStore(_FakeArtifactStore):
    async def get_build_record(self, *, app_id: str, build_record_id: str):
        if build_record_id == "av_bp_2":
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="business_plan_bundle",
                build_key="business_plan_bundle",
                version_number=2,
                lineage_root_id="av_bp_root",
                parent_build_record_id="av_bp_1",
                canonical_inputs_version={
                    "market_research": "av_market_1",
                    "customer_persona": "av_persona_1",
                },
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="FinalMemoAssembly",
                commit_metadata={
                    "metadata": {
                        "summary_payload": {
                            "title": "Investor Memo",
                            "target_customer": "Enterprise banks",
                        }
                    }
                },
            )
        if build_record_id == "av_exec_1":
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="executive_summary",
                build_key="executive_summary",
                version_number=1,
                lineage_root_id="av_exec_root",
                parent_build_record_id=None,
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="ExecutiveSummary",
                commit_metadata={"metadata": {}},
            )
        if build_record_id == "av_market_1":
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="market_research",
                build_key="market_research",
                version_number=1,
                lineage_root_id="av_market_1",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.SKIPPED,
                source_workflow="MarketResearch",
                commit_metadata={
                    "metadata": {
                        "summary_payload": {
                            "segment": "Enterprise banking",
                            "summary": "Large regulated institutions with lengthy sales cycles.",
                        }
                    }
                },
            )
        if build_record_id == "av_persona_1":
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="customer_persona",
                build_key="customer_persona",
                version_number=1,
                lineage_root_id="av_persona_1",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.SKIPPED,
                source_workflow="CustomerPersona",
                commit_metadata={
                    "metadata": {
                        "summary_payload": {
                            "buyer": "Innovation lead at a major bank",
                        }
                    }
                },
            )
        return None

    async def list_build_records(self, **kwargs):
        build_family = kwargs.get("build_family")
        if build_family == "business_plan_bundle":
            artifact = await self.get_build_record(app_id=kwargs["app_id"], build_record_id="av_bp_2")
            return [artifact] if artifact is not None else []
        if build_family == "executive_summary":
            artifact = await self.get_build_record(app_id=kwargs["app_id"], build_record_id="av_exec_1")
            return [artifact] if artifact is not None else []
        if build_family == "market_research":
            artifact = await self.get_build_record(app_id=kwargs["app_id"], build_record_id="av_market_1")
            return [artifact] if artifact is not None else []
        if build_family == "customer_persona":
            artifact = await self.get_build_record(app_id=kwargs["app_id"], build_record_id="av_persona_1")
            return [artifact] if artifact is not None else []
        return []

    async def get_change_request(self, *, app_id: str, change_request_id: str):
        return ChangeRequestDoc(
            _id=change_request_id,
            app_id=app_id,
            build_family="business_plan_bundle",
            build_key="business_plan_bundle",
            build_record_id="av_bp_2",
            raw_user_request="Target enterprise banks instead of small businesses.",
            classification=ChangeClassification.CORE,
            refinement_request=RefinementRequestPayload(
                build_family="business_plan_bundle",
                build_key="business_plan_bundle",
                build_record_id="av_bp_2",
                raw_user_request="Target enterprise banks instead of small businesses.",
                app_id=app_id,
            ),
            change_intent=ChangeIntentDoc(
                change_class=ChangeClassification.CORE,
                rationale="Target customer shifted upstream.",
                source="llm",
                signals=["target_customer_change"],
                requires_concept_revision=True,
            ),
            impact_set=ImpactSetDoc(
                affected_workflows=["MarketResearch", "CustomerPersona", "ExecutiveSummary"],
                affected_declarative_families=["market_research", "customer_persona", "business_plan_bundle"],
                requires_replanning=True,
                requires_rebuild=True,
                restart_from="MarketResearch",
                scope_summary="Reopen upstream strategy workflows.",
            ),
        )

    async def list_change_requests(self, *, app_id: str, build_record_id: str | None = None, artifact_version_id: str | None = None, limit: int):
        return [
            await self.get_change_request(app_id=app_id, change_request_id="cr_1"),
        ]


@pytest.mark.asyncio
async def test_revision_context_tool_assembles_runtime_session_and_artifact_state() -> None:
    context = ControlPlaneToolContext(
        checkpoint="request_submitted",
        app_id="app_1",
        user_id="user_1",
        build_family="business_plan_bundle",
        build_key="business_plan_bundle",
        build_record_id="av_bp_2",
        requested_workflow_id="FinalMemoAssembly",
        raw_user_request="Target enterprise banks instead of small businesses.",
    )

    revision_context = await get_revision_context(
        context=context,
        session_store=_FakeSessionStore(),
        artifact_store=_RevisionArtifactStore(),
        pack_loader=_revision_pack,
    )

    assert revision_context["present"] is True
    assert revision_context["routing"]["current_build_route"]["routes"]["core"]["workflow_sequence"] == "business_plan_core"
    assert revision_context["session"]["sequence_status"] == "revising"
    assert revision_context["session"]["active_change_request_id"] == "cr_1"
    assert revision_context["current_build_record"]["build_record_id"] == "av_bp_2"
    assert revision_context["current_build_record"]["summary_payload"]["target_customer"] == "Enterprise banks"
    assert revision_context["current_build_record"]["input_artifacts"]["market_research"]["build_record_id"] == "av_market_1"
    assert revision_context["active_change_request"]["classification"] == "core"
    assert revision_context["tracked_build_records"][0]["build_family"] == "business_plan_bundle"
    assert any(
        artifact["build_family"] == "market_research"
        and artifact["summary_payload"]["segment"] == "Enterprise banking"
        for artifact in revision_context["tracked_build_records"]
        if artifact.get("present")
    )
    assert revision_context["recent_change_requests"][0]["change_request_id"] == "cr_1"


@pytest.mark.asyncio
async def test_workspace_scope_tool_reads_artifact_zip_and_related_files(tmp_path: Path) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/src/App.jsx",
            "import Header from './Header';\nexport default function App() { return <Header />; }\n",
        )
        archive.writestr(
            "GeneratedApp/src/Header.jsx",
            "export default function Header() { return <h1>Header</h1>; }\n",
        )
        archive.writestr("GeneratedApp/package.json", '{"name":"demo"}\n')

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=2,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    scope = await get_artifact_workspace_scope(
        context=ControlPlaneToolContext(
            checkpoint="coding_requested",
            app_id="app_1",
            build_family="app_bundle",
            build_key="app_bundle",
            build_record_id="av_zip_1",
            extra={"selected_file_paths": ["src/App.jsx"]},
        ),
        artifact_store=_ZipArtifactStore(),
    )

    assert scope["present"] is True
    assert scope["source"] == "artifact_zip"
    assert "src/App.jsx" in scope["file_tree"]
    assert scope["selected_scope"]["src/App.jsx"]["present"] is True
    assert "src/Header.jsx" in scope["selected_scope"]["src/App.jsx"]["resolved_related_files"]
    assert scope["related_file_previews"][0]["path"] in {"src/Header.jsx", "package.json"}


@pytest.mark.asyncio
async def test_workspace_catalog_tool_ranks_request_matched_files(tmp_path: Path) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/app/ui/pages/Dashboard.jsx",
            "export default function Dashboard() { return <div>Dashboard analytics export panel</div>; }\n",
        )
        archive.writestr(
            "GeneratedApp/app/ui/components/ExportPanel.jsx",
            "export default function ExportPanel() { return <button>Export CSV</button>; }\n",
        )
        archive.writestr(
            "GeneratedApp/app/ui/components/Header.jsx",
            "export default function Header() { return <h1>Header</h1>; }\n",
        )

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=5,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    catalog = await get_artifact_workspace_catalog(
        context=ControlPlaneToolContext(
            checkpoint="scope_requested",
            app_id="app_1",
            build_family="app_bundle",
            build_key="app_bundle",
            build_record_id="av_zip_2",
            raw_user_request="Add export csv controls to the dashboard",
        ),
        artifact_store=_ZipArtifactStore(),
    )

    assert catalog["present"] is True
    assert "dashboard" in catalog["request_keywords"]
    assert any(match["path"] == "app/ui/pages/Dashboard.jsx" for match in catalog["matches"])
    assert any(match["path"] == "app/ui/components/ExportPanel.jsx" for match in catalog["matches"])


@pytest.mark.asyncio
async def test_context_graph_catalog_tool_ranks_graph_files_from_artifact_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/app/ui/pages/Dashboard.jsx",
            "export default function Dashboard() { return <div>Dashboard analytics export panel</div>; }\n",
        )
        archive.writestr(
            "GeneratedApp/app/ui/components/ExportPanel.jsx",
            "export default function ExportPanel() { return <button>Export CSV</button>; }\n",
        )

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=6,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    catalog = await get_context_graph_catalog(
        context=ControlPlaneToolContext(
            checkpoint="scope_requested",
            app_id="app_1",
            build_family="app_bundle",
            build_key="app_bundle",
            build_record_id="av_graph_1",
            raw_user_request="Add export csv controls to the dashboard",
        ),
        artifact_store=_ZipArtifactStore(),
    )

    assert catalog["present"] is True
    assert catalog["node_counts"]["file"] == 2
    assert any(match["path"] == "app/ui/pages/Dashboard.jsx" for match in catalog["candidate_files"])
    assert any(node["label"] == "ExportPanel" for node in catalog["matched_nodes"])
    assert any(node["contract_role"] in {"page_component", "ui_component"} for node in catalog["matched_nodes"])
    assert "semantic_annotation_candidates" not in catalog
    assert "file_tree" not in catalog
    assert all("metadata" not in node for node in catalog["matched_nodes"])


@pytest.mark.asyncio
async def test_app_intelligence_tool_summarizes_artifact_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/app/modules/reports/module.yaml",
            "id: reports\nactions:\n  - id: export_csv\n",
        )
        archive.writestr(
            "GeneratedApp/app/modules/reports/backend/handler.py",
            "def export_csv(payload):\n    return payload\n",
        )
        archive.writestr(
            "GeneratedApp/app/services/adapters/email/smtp.py",
            "def send_report_email():\n    return None\n",
        )

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=10,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    context = ControlPlaneToolContext(
        checkpoint="scope_requested",
        app_id="app_1",
        build_family="app_bundle",
        build_key="app_bundle",
        build_record_id="av_intelligence_1",
        raw_user_request="Update reports email export",
    )
    store = _ZipArtifactStore()
    intelligence = await get_app_intelligence_context(context=context, artifact_store=store)

    assert intelligence["present"] is True
    assert intelligence["source"] == "artifact_zip"
    assert intelligence["app_intelligence_catalog"]["coverage"]["file_count"] == 3
    assert "module:reports" in intelligence["app_intelligence_catalog"]["capabilities"]
    assert "architecture" not in intelligence["app_intelligence_catalog"]
    assert any(result["section"] == "capabilities" for result in intelligence["results"])

    classifier = await get_app_intelligence_context(
        context=context.model_copy(update={"checkpoint": "request_submitted"}),
        artifact_store=store,
    )
    assert classifier["app_intelligence_catalog"]["declared_actions"] == [
        {"module_id": "reports", "action_id": "export_csv"}
    ]

    coding = await get_app_intelligence_context(
        context=context.model_copy(update={
            "checkpoint": "coding_requested",
            "extra": {"selected_file_paths": ["app/modules/reports/backend/handler.py"]},
        }),
        artifact_store=store,
    )
    catalog = coding["app_intelligence_catalog"]
    assert catalog["graph_hash"] == intelligence["app_intelligence_catalog"]["graph_hash"]
    assert set(catalog["architecture"]) == {"frameworks"}
    assert "ownership" not in catalog
    assert [result["section"] for result in coding["results"]] == [
        result["section"] for result in intelligence["results"][:4]
    ]
    assert all("evidence_paths" not in result for result in intelligence["results"])


@pytest.mark.asyncio
async def test_context_graph_scope_tool_returns_symbols_and_related_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/src/App.jsx",
            "import Header from './Header';\nexport default function App() { return <Header />; }\n",
        )
        archive.writestr(
            "GeneratedApp/src/Header.jsx",
            "export default function Header() { return <h1>Header</h1>; }\n",
        )

    async def current_graph(**_kwargs):
        return AppContextGraphLookupResult(
            graph=build_context_graph_from_file_map(
                app_id="app_1",
                artifact_version_id="av_other",
                artifact_kind="app_bundle",
                file_map={"src/App.jsx": "export function Obsolete() { return null; }"},
            )
        )

    monkeypatch.setattr(app_context, "get_current_app_context_graph", current_graph)

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=7,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    scope = await get_context_graph_scope(
        context=ControlPlaneToolContext(
            checkpoint="coding_requested",
            app_id="app_1",
            build_family="app_bundle",
            build_key="app_bundle",
            build_record_id="av_graph_2",
            raw_user_request="Update the app header behavior",
            extra={"selected_file_paths": ["src/App.jsx"]},
        ),
        artifact_store=_ZipArtifactStore(),
    )

    assert scope["present"] is True
    assert [symbol["label"] for symbol in scope["selected_scope"]["src/App.jsx"]["symbols"]] == ["App"]
    assert "src/Header.jsx" in scope["related_file_paths"]
    assert {"source_path": "src/App.jsx", "target_path": "src/Header.jsx", "edge_type": "imports"} in scope["related_edges"]
    assert scope["build_record_id"] == "av_graph_2"
    assert scope["graph_hash"]
    assert "semantic_annotation_request" not in scope
    assert "excerpt" not in scope["selected_scope"]["src/App.jsx"]


@pytest.mark.asyncio
async def test_source_context_tools_search_read_and_related_files_from_artifact_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/src/pages/Dashboard.jsx",
            "import { fetchMetrics } from '../api/metrics';\n"
            "export default function Dashboard() { return fetchMetrics(); }\n",
        )
        archive.writestr(
            "GeneratedApp/src/api/metrics.js",
            "export function fetchMetrics() { return fetch('/api/metrics'); }\n",
        )

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=8,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    context = ControlPlaneToolContext(
        checkpoint="coding_requested",
        app_id="app_1",
        build_family="app_bundle",
        build_key="app_bundle",
        build_record_id="av_source_1",
        raw_user_request="Update dashboard metrics loading",
    )
    store = _ZipArtifactStore()

    search = await search_app_source_context(context=context, artifact_store=store)
    assert search["present"] is True
    assert search["source"] == "artifact_zip"
    assert any(result["path"] == "src/pages/Dashboard.jsx" for result in search["results"])
    assert "source_context_catalog" not in search

    scope_search = await search_app_source_context(
        context=context.model_copy(update={"checkpoint": "scope_requested"}),
        artifact_store=store,
    )
    assert "source_context_catalog" not in scope_search
    assert search["results"] == scope_search["results"][:4]
    discovery = await search_app_source_context(
        context=context.model_copy(update={"checkpoint": "contract_surface_requested"}),
        artifact_store=store,
    )
    assert "source_context_catalog" in discovery

    missing_query = await search_app_source_context(
        context=context.model_copy(update={"raw_user_request": ""}),
        artifact_store=store,
    )
    assert missing_query["reason"] == "missing_query"
    assert "bundle" not in missing_query

    read = await read_app_source_file(
        path="src/pages/Dashboard.jsx",
        context=context,
        artifact_store=store,
    )
    assert read["present"] is True
    assert "fetchMetrics" in read["content"]

    related = await get_related_app_source_files(
        path="src/pages/Dashboard.jsx",
        context=context,
        artifact_store=store,
    )
    assert related["present"] is True
    assert any(item["path"] == "src/api/metrics.js" and item["relationship"] == "imports" for item in related["files"])


@pytest.mark.asyncio
async def test_contract_surface_context_uses_canonical_context_graph_loader(tmp_path: Path) -> None:
    zip_path = tmp_path / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "GeneratedApp/app/modules/reports/module.yaml",
            "id: reports\nactions:\n  - id: export_csv\n",
        )
        archive.writestr(
            "GeneratedApp/app/modules/reports/backend/handler.py",
            "def export_csv(payload):\n    return payload\n",
        )

    class _ZipArtifactStore(_FakeArtifactStore):
        async def get_build_record(self, *, app_id: str, build_record_id: str):
            return BuildRecord(
                _id=build_record_id,
                app_id=app_id,
                build_family="app_bundle",
                build_key="app_bundle",
                version_number=9,
                lineage_root_id="av_root",
                parent_build_record_id="av_parent",
                lifecycle_status=ArtifactLifecycleStatus.CURRENT,
                validation_status=ArtifactValidationStatus.PASSED,
                source_workflow="AppGenerator",
                commit_metadata={
                    "metadata": {"artifact_path": str(zip_path)},
                },
            )

    surface_context = await get_contract_surface_context(
        context=ControlPlaneToolContext(
            checkpoint="contract_surface_requested",
            app_id="app_1",
            build_family="app_bundle",
            build_key="app_bundle",
            build_record_id="av_contract_graph",
            raw_user_request="Update reports export csv action",
        ),
        artifact_store=_ZipArtifactStore(),
    )

    assert surface_context["present"] is True
    assert surface_context["context_graph"]["present"] is True
    assert surface_context["context_graph"]["file_count"] == 2
    assert any(
        item["path"] == "app/modules/reports/backend/handler.py"
        for item in surface_context["context_graph"]["candidate_files"]
    )
