"""Follow real Factory writes from a reviewed concept through both ZIP registrations."""

import importlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
import yaml

from factory_app.workflows._shared import rebuild_provenance as provenance
from factory_app.workflows._shared.workflow_integration import (
    workflow_integration_metadata_from_artifact,
)
from factory_app.workflows.AgentGenerator.tools.generate_and_download import (
    _register_workflow_bundle_artifact_version,
)
from factory_app.workflows.AgentGenerator.tools.pattern_selection import selection_fingerprint
from factory_app.workflows.AppGenerator.tools import app_validation
from factory_app.workflows.AppGenerator.tools.generate_and_download import (
    _register_app_bundle_artifact_version,
)
from factory_app.workflows.DesignDocs.tools import save_design_doc as design
from factory_app.workflows.SubscriptionContractDesigner.tools import (
    save_subscription_contract as subscription,
)
from factory_app.workflows.ValueEngine.tools import manifest
from mozaiksai.core.artifacts import BuildRecordStore, summary_artifacts
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.data.persistence.namespaces import BuilderCollections
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.pack.journey_orchestrator import _project_launch_context
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from tests.test_dependency_graph_harness_cycle import MemoryBuildRecords
from tests.test_design_docs_bundle_persistence import _bundle, _FakeClient, _FakePersistenceManager
from tests.test_workflow_bundle_context_topology import workflow_record

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[1] / "factory_app/workflows"


async def stock(monkeypatch, *, app, build, registry, user, theme=True, sequence="build", database=None, replaced=False, empty=False):
    def config(name):
        return {part: yaml.safe_load((ROOT / name / f"{part}.yaml").read_text(encoding="utf-8"))
                for part in ("context_variables", "transition_graph")}

    with monkeypatch.context() as mp, TemporaryDirectory() as tmp:
        if database is None:
            store = MemoryBuildRecords()
        else:
            # A distinct collection namespace keeps Studio's extra decoys out of the real producer stores.
            async def collection(name):
                return database["producer_" + name]

            store = BuildRecordStore()
            mp.setattr(store, "_coll", collection)
            mp.setattr(BuilderArtifactStore, "_collection", staticmethod(collection))
        mp.setenv("MOZAIKS_WORKFLOWS_PATH", str(ROOT))
        mp.setattr(summary_artifacts, "get_artifact_store", lambda: store)
        mp.setitem(subscription.subscription_design_context.__globals__, "get_artifact_store", lambda: store)
        mp.setattr("mozaiksai.core.artifacts.get_artifact_store", lambda: store)
        mp.setattr(workflow_manager, "get_config", config)
        restart = sequence == "full_rebuild"
        binding = dict(target_app_id=app, build_id=build, build_registry_id=registry, phase="refinement" if restart else "genesis")
        base = dict(app_id="host", user_id=user, run_build_binding=binding, workflow_sequence=sequence,
                    build_mode="revision" if restart else "initial")
        if database is None:
            projection = SimpleNamespace(save_concept=AsyncMock(), finish_concept_review=AsyncMock(return_value=True),
                                         save_theme_capture=AsyncMock(), pin_theme_capture_asset=AsyncMock())
            mp.setattr(manifest, "BuilderArtifactStore", lambda: projection)
        mp.setattr(manifest.AppRegistryService, "apply_approved_concept_identity", AsyncMock(return_value={"success": True}))

        async def approve(_, payload, **kw):
            return dict(action="approve", approved=True, review_id=payload["review_id"], rationale="Keep the scope small.")

        mp.setattr(manifest, "use_ui_tool", approve)
        value = dict(base, chat_id="value", structured_output=dict(
            app_name="Directory", concept_overview="Manage users", core_features=["List users"], deferred_features=[]))
        assert (await manifest.save_value_manifest(value))["success"]
        concept = await store.get_build_record(app_id=app, build_record_id=value["concept_artifact_version_id"])
        assert concept.commit_metadata.metadata["summary_payload"]["status"] == "approved"
        assert value["concept_artifact_version_id"] == concept.id
        key = "concept_artifact_version_id"
        relayed = _project_launch_context({key: value[key]}, "ThemeCapture")
        assert relayed == {key: concept.id}
        base.update(relayed)
        if database is None:
            doc = projection.save_concept.await_args.kwargs["concept_record"]
            mp.setattr(BuilderArtifactStore, "get_concept", AsyncMock(return_value={
                **doc, "status": "approved", "reviewed_by": user, "review_id": "new-review" if replaced else doc["review_id"],
            }))
            mp.setattr(BuilderArtifactStore, "has_theme_capture", AsyncMock(return_value=theme))
        else:
            doc = await BuilderArtifactStore().get_concept(app_id=app)
        captured = theme_id = None
        if theme:
            capture = importlib.import_module("factory_app.workflows.ThemeCapture.tools.save_captured_theme")
            if database is None:
                mp.setattr(capture, "BuilderArtifactStore", lambda: projection)
            mp.setattr(capture, "emit_ui_surface", AsyncMock())
            ctx = dict(base, chat_id="theme")
            await capture._save_theme(ctx, {"identity": {"app_name": "Directory"}}, "Ready")
            captured = ctx["captured_theme_config"]
            if database is None:
                theme_id = projection.pin_theme_capture_asset.await_args.kwargs["artifact_version_id"]
            else:
                themes = await collection(BuilderCollections.THEME_CAPTURES)
                theme_id = (await themes.find_one({"app_id": app}))["artifact_version_id"]
            assert theme_id

        mp.setattr(_FakePersistenceManager, "client", _FakeClient())
        mp.setattr(design, "AG2PersistenceManager", _FakePersistenceManager)
        base.pop(key)
        base.update(_project_launch_context(relayed, "DesignDocs"))
        assert base[key] == concept.id
        ctx = ContextVariablesBridge(dict(base, chat_id="design", workflow_name="DesignDocs",
                                          concept_blueprint=doc["Blueprint"], structured_output=_bundle(), pack_selection=[]))
        assert (await design.save_design_docs_bundle(context_variables=ctx))["ok"]
        base.pop("concept_artifact_version_id")
        data = ctx.snapshot()
        base.update({k: data[k] for k in ("design_surface_map", "experience_spec", "data_contract",
                                             "design_docs_artifact_version_id", "experience_spec_document")})
        saved = await store.get_build_record(app_id=app, build_record_id=data["design_docs_artifact_version_id"])
        base["backend_design_document"] = saved.commit_metadata.metadata["summary_payload"]["backend_markdown"]
        pricing = dict(base, chat_id="pricing")
        assert await subscription.subscription_entry_outcome(pricing) == subscription.NOT_MONETIZED
        for key in ("subscription_contract", "subscription_contract_artifact_version_id"):
            base[key] = pricing[key]

        # Reject any attempt to source a missing input from an unrelated current record.
        mp.setattr("mozaiksai.core.artifacts.resolve_latest_artifact_version_refs",
                   AsyncMock(side_effect=AssertionError("No current substitution")))
        fixture, archive = workflow_record.__wrapped__(Path(tmp))
        metadata = fixture.commit_metadata.metadata
        names = [] if empty else ["Draft", "Review"]
        selection = {"pack_name": "pack", "workflows": [{"name": name} for name in names]}
        base["workflow_plan_review"] = dict(review_id="approved-plan", selection_hash=selection_fingerprint(selection),
                                            status="not_required" if empty else "approved")
        wf = await _register_workflow_bundle_artifact_version(
            app_id=app, user_id=user, workflow_name="AgentGenerator", chat_id="agents", bundle_name="pack",
            zip_path=None if empty else archive,
            workflow_integration_metadata={"workflows": []} if empty else metadata["workflow_integration_metadata"],
            workflow_registry=None if empty else metadata["workflow_registry"], context_variables=base, artifact_store=store)
        base.update(workflow_integration_metadata=workflow_integration_metadata_from_artifact(wf),
                    captured_theme_config=captured, theme_capture_artifact_version_id=theme_id)
        files = {"app.json": json.dumps({"appId": app, "name": "Directory"}),
                 "modules/users/module.yaml": yaml.safe_dump({"capabilities": [
                     dict(capability_id=name.lower(), target=name, kind="workflow") for name in names
                 ]})}
        check = app_validation.validate_workflow_integration_contract(files, base)
        assert check["passed"] and check["metadata"]["source_artifact_version_id"] == wf.id
        base.update(app_bundle_acceptance_status="passed", app_bundle_acceptance_result={"workflow_integration": check})
        path = Path(tmp) / "Directory.zip"
        with ZipFile(path, "w") as z:
            for key, content in files.items():
                z.writestr("Directory/" + key, content)
        bundle = await _register_app_bundle_artifact_version(
            app_id=app, user_id=user, workflow_name="AppGenerator", chat_id="original-chat",
            bundle_name="Directory", zip_path=path, context_variables=base, artifact_store=store)
        refs = {**bundle.canonical_inputs_version, "app_bundle": bundle.id}
        return bundle, {key: await store.get_build_record(app_id=app, build_record_id=key) for key in refs.values()}


@pytest.mark.parametrize("sequence", [None, "build", "full_rebuild"])
@pytest.mark.parametrize("theme", [True, False])
async def test_stock_export(monkeypatch, theme, sequence):
    app, records = await stock(monkeypatch, app="target", user="owner", registry="registry", build="build", theme=theme, sequence=sequence)
    assert len(records) == (6 if theme else 5)
    assert all(r.commit_metadata.metadata["target_app_id"] == "target" for r in records.values())
    proof = await verify(app, records)
    assert set(dict(proof.refs)) | set(proof.absent) == {
        "app_bundle", "concept", "theme_capture", "design_docs", "workflow_bundle", "subscription_contract",
    }
    assert proof.absent == (() if theme else ("theme_capture",))
    assert proof.sha256 == app.commit_metadata.metadata["rebuild_inputs"]["sha256"]


async def test_design_rejects_replaced_concept_projection(monkeypatch):
    with pytest.raises(ValueError, match="concept projection"):
        await stock(monkeypatch, app="target", user="owner", registry="registry", build="build", replaced=True)


async def verify(app, records):
    async def load(*, app_id, build_record_id):
        assert app_id == app.app_id
        return records.get(build_record_id)

    return await provenance.verify_rebuild_inputs(
        binding=RunBuildBinding(target_app_id=app.app_id, build_id="build", build_registry_id="registry",
                                phase=app.commit_metadata.metadata["phase"]),
        owner="owner", source_chat_id="original-chat", artifact_version_id=app.id, load=load,
    )


async def test_fail_closed_for_every_replaced_ref(monkeypatch):
    app, rows = await stock(monkeypatch, app="target", build="build", registry="registry", user="owner")
    other, siblings = await stock(monkeypatch, app="sibling", build="other", registry="other", user="owner")
    for family, key in (await verify(app, rows)).refs:
        row = rows[key]
        foreign = siblings[other.id if family == "app_bundle" else other.canonical_inputs_version[family]]
        old = row.model_copy(deep=True)
        old.commit_metadata.metadata["build_id"] = "earlier"
        wrong = row.model_copy(deep=True)
        wrong.commit_metadata.metadata["build_registry_id"] = "different"
        peer = row.model_copy(deep=True)
        peer.commit_metadata.author_user_id = "another-owner"
        tampered = row.model_copy(deep=True)
        tampered.files_manifest[0].sha256 = "f" * 64
        rebound = row.model_copy(deep=True)
        rebound.canonical_inputs_version["concept"] = "replaced"
        for bad in (None, foreign.model_copy(update={"id": key}), old, wrong, peer, tampered, rebound,
                    row.model_copy(update={"lifecycle_status": "stale"}),
                    row.model_copy(update={"lifecycle_status": "superseded"})):
            with pytest.raises(ValueError):
                await verify(app, {**rows, key: bad})
    workflow = rows[app.canonical_inputs_version["workflow_bundle"]]
    for field, replacement in (
        ("workflow_plan_review", None),
        ("workflow_plan_review", {"review_id": "different", "selection_hash": "a" * 64, "status": "approved"}),
        ("workflow_plan_review", {"review_id": "different", "selection_hash": "a" * 64, "status": "not_required"}),
        ("workflow_registry", {"workflows": [{"id": "Other"}]}),
    ):
        damaged = workflow.model_copy(deep=True)
        damaged.commit_metadata.metadata[field] = replacement
        with pytest.raises(ValueError):
            await verify(app, {**rows, workflow.id: damaged})
    missing_digest = app.model_copy(deep=True)
    provenance.resolve_canonical_bundle_entry(missing_digest).sha256 = None
    with pytest.raises(ValueError, match="digest"):
        await verify(app, {**rows, app.id: missing_digest})
    changed = app.model_copy(deep=True)
    changed.commit_metadata.metadata.pop("rebuild_inputs")
    with pytest.raises(ValueError):
        await verify(app, {**rows, app.id: changed})
    del app.canonical_inputs_version["theme_capture"]
    with pytest.raises(ValueError):
        await verify(app, rows)


async def test_absence_requires_an_explicit_successful_read(monkeypatch):
    binding = RunBuildBinding(target_app_id="target", build_registry_id="registry", build_id="build", phase="genesis")
    read = AsyncMock(return_value=True)
    monkeypatch.setattr(provenance.BuilderArtifactStore, "has_theme_capture", read)
    kwargs = dict(binding=binding, owner="owner", source_chat_id="original-chat",
                  archive_sha256="0" * 64, refs={}, load=AsyncMock())
    empty = {"theme_capture_artifact_version_id": None, "captured_theme_config": None}
    for context in ({}, {**empty, "captured_theme_config": {"colors": {}}}, empty):
        with pytest.raises(ValueError, match="ambiguous theme"):
            await provenance.capture_rebuild_inputs(context, **kwargs)
    read.assert_awaited_once_with(app_id="target")
    read.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await provenance.capture_rebuild_inputs(empty, **kwargs)
    kwargs["load"].assert_not_awaited()


async def test_explicitly_reviewed_empty_plan_keeps_its_real_workflow_record(monkeypatch):
    app, rows = await stock(monkeypatch, app="target", user="owner", registry="registry", build="build", empty=True)
    workflow = rows[app.canonical_inputs_version["workflow_bundle"]]
    assert not workflow.files_manifest
    assert dict((await verify(app, rows)).refs)["workflow_bundle"] == workflow.id


@pytest.mark.parametrize("user", [None, " ", 123])
async def test_design_requires_a_concept_owner_before_reading_the_record(monkeypatch, user):
    read = AsyncMock()
    monkeypatch.setattr("mozaiksai.core.artifacts.get_artifact_store", lambda: SimpleNamespace(get_build_record=read))
    context = dict(app_id="host", user_id=user, chat_id="chat", build_mode="initial", workflow_sequence="build",
                   run_build_binding=dict(target_app_id="target", build_registry_id="registry", build_id="build", phase="genesis"),
                   concept_artifact_version_id="known", structured_output=_bundle())
    with pytest.raises(ValueError, match="concept owner"):
        await design.save_design_docs_bundle(context_variables=context)
    read.assert_not_awaited()


@pytest.mark.parametrize("sequence", [None, "build", "full_rebuild"])
@pytest.mark.parametrize("pin", [None, "unknown"])
async def test_no_initial_writes_without_owned_concept(monkeypatch, sequence, pin):
    capture = importlib.import_module("factory_app.workflows.ThemeCapture.tools.save_captured_theme")
    store = AsyncMock()
    monkeypatch.setattr(capture, "BuilderArtifactStore", lambda: store)
    monkeypatch.setattr(design, "BuilderArtifactStore", lambda **kw: store)
    monkeypatch.setattr("mozaiksai.core.artifacts.get_artifact_store", MemoryBuildRecords)
    context = dict(app_id="host", user_id="owner", chat_id="chat", build_mode="initial", workflow_sequence=sequence,
                   run_build_binding=dict(target_app_id="target", build_registry_id="registry", build_id="build", phase="genesis"),
                   concept_artifact_version_id=pin, structured_output=_bundle())
    with pytest.raises(ValueError, match="concept"):
        await capture._save_theme(context, {"identity": {"app_name": "Directory"}}, "Ready")
    with pytest.raises(ValueError, match="concept"):
        await design.save_design_docs_bundle(context_variables=context)
    assert not store.mock_calls
