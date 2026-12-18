"""Exercise the actual registry owner, pack admission, assembly and retained files offline."""
from __future__ import annotations

import pytest
import yaml

from factory_app.workflows._shared.pack_selection import selected_pack_rows
from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import assemble_app_tasks
from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map
from factory_app.workflows.AppGenerator.tools.save_admin_registry import (
    REGISTRY_PATH,
    materialize_admin_registry,
    save_admin_registry,
)
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from tests.reviewed_pack_fixture import reviewed_pack_fixture

DEFAULT = {"overview", "usage", "operations", "settings"}
PANEL = "modules/my_module/contracts/admin.yaml"


def _render(page=None, *, overrides=(), pack=False, auth=None):
    files = {} if page is None else {PANEL: yaml.safe_dump({"panels": [{"page": page}]})}
    return materialize_admin_registry(
        files, overrides={"pages": list(overrides)}, auth_strategy=auth,
        backend_sections=set(), pack_paths=frozenset(files) if pack else frozenset(),
    )["pages"]


@pytest.mark.parametrize(("auth", "page", "extra"), [
    (None, None, set()),
    ("public", None, set()),
    ("public", "access", {"access"}),
    ("public", "settings", set()),
    ("basic-login", "billing", {"access", "billing"}),
    ("third-party", "activity", {"access", "activity"}),
])
def test_framework_sign_in_and_module_pages(auth, page, extra):
    assert {row["id"] for row in _render(page, auth=auth)} == DEFAULT | extra


def test_preserves_explicit_page_options_and_novel_pack_panels():
    custom = {
        "id": "overview", "label": "Floor manager", "path": "/admin/kitchen", "order": 3,
        "icon": "flame", "enabled": True, "show_in_navigation": False, "scope": "app", "surfaces": ["platform"],
    }
    extra = {
        "id": "quality", "label": "Operator", "path": "/apps/:appId/quality", "order": -1,
        "enabled": True, "show_in_navigation": True, "scope": "workspace", "surfaces": ["studio"],
    }
    hidden = {"id": "settings", "label": "Closed", "path": "/admin/settings", "enabled": False}
    pages = _render("batch-health", overrides=[custom, extra, hidden], pack=True)
    assert extra == pages[0] and custom in pages
    assert pages[-1]["path"] == "/admin/batch-health" and pages[-1]["label"] == "Batch Health"
    assert not next(row for row in pages if row["id"] == "settings")["enabled"]
    assert pages == _render("batch-health", overrides=[hidden, extra, custom], pack=True)
    assert custom in _render("overview", overrides=[custom])


def test_unknown_malformed_or_conflicting_panel_pages_fail_closed():
    page = {"id": "craft", "label": "Craft", "path": "/admin/craft"}
    with pytest.raises(ValueError, match="craft"):
        _render("craft")
    assert _render("craft", overrides=[page])[0]["id"] == "craft"
    with pytest.raises(ValueError, match="missing enabled"):
        _render("craft", overrides=[dict(page, enabled=False)])
    with pytest.raises(ValueError, match="invalid pack"):
        _render("../settings", pack=True)
    with pytest.raises(ValueError, match="missing admin"):
        _render("")
    with pytest.raises(ValueError, match="duplicate admin page id"):
        _render(overrides=[page, page])
    with pytest.raises(ValueError, match="duplicate enabled admin route"):
        _render(overrides=[dict(page, path="/ADMIN/settings/")])


@pytest.mark.parametrize("change", [{"scope": "workspace"}, {"path": "/shop"}, {"surfaces": ["studio"]}])
def test_required_panel_page_must_reach_app_staff_even_after_a_repair(change):
    override = {"id": "billing", "label": "Bills", "path": "/admin/payments", **change}
    with pytest.raises(ValueError, match="missing enabled platform"):
        _render("billing", pack=True, overrides=[override])
    with pytest.raises(ValueError, match="missing enabled platform"):
        materialize_admin_registry(
            {REGISTRY_PATH: yaml.safe_dump({"pages": [override]})}, overrides=None,
            backend_sections={"billing"}, pack_paths=frozenset(), auth_strategy=None,
        )


@pytest.mark.asyncio
async def test_app_owned_panel_and_override_survive_assembly_and_fail_closed_on_invalid_reference():
    page = {"id": "studio-line", "label": "Pottery studio", "path": "/admin/kiln", "order": 11, "icon": "flame"}
    source = "panels:\n- {page: studio-line, id: firing, permissions: [ceramist], renderer: custom_component}\n"
    ctx = ContextVariablesBridge(reviewed_pack_fixture({
        "app_build_plan": {"build_tasks": [{"task_id": "atelier"}]},
        "app_task_batch_results": {"atelier": {"code_files": [{"filename": PANEL, "content": source}]}},
    }, []))
    save_admin_registry(admin_registry={"pages": [page]}, context_variables=ctx)
    result = await assemble_app_tasks(context_variables=ctx)
    assert result["success"], result.get("error")
    original = admitted_app_file_map(ctx)
    assert original[PANEL] == source
    registry = yaml.safe_load(original[REGISTRY_PATH])
    assert all(registry["pages"][1][k] == v for k, v in page.items())
    save_admin_registry(admin_registry={"pages": [dict(page, scope="workspace")]}, context_variables=ctx)
    result = await assemble_app_tasks(context_variables=ctx)
    assert not result["success"] and "studio-line" in result["error"]
    assert admitted_app_file_map(ctx) == original
    assert detach(ctx.get("admin_registry")) == registry


@pytest.mark.asyncio
@pytest.mark.parametrize("pack", [None, "commerce", "support"])
async def test_assemble_from_actual_reviewed_pack_without_granting_permissions(pack):
    selected = ["messaging", "support"] if pack == "support" else ([pack] if pack else [])
    ctx = ContextVariablesBridge(reviewed_pack_fixture({
        "app_task_batch_results": {"seed": {"code_files": [
            {"filename": "app.json", "content": '{"appName":"Atelier"}'},
        ]}},
    }, selected))
    ctx.set("app_build_plan", {"capability_packs": selected_pack_rows(ctx), "build_tasks": [{"task_id": "seed"}]})
    review = detach(ctx.get("design_docs_artifact"))
    save_admin_registry(admin_registry={"pages": []}, context_variables=ctx)
    assert not ctx.get("code_files")
    result = await assemble_app_tasks(context_variables=ctx)
    assert result["success"], result.get("error")
    files = admitted_app_file_map(ctx)
    registry = yaml.safe_load(files[REGISTRY_PATH])
    assert registry == detach(ctx.get("admin_registry"))
    assert review == detach(ctx.get("design_docs_artifact"))
    assert {row["id"] for row in registry["pages"]} == DEFAULT | ({pack} if pack else set())
    if pack:
        assert any(path.endswith("/contracts/admin.yaml") for path in files)
    again = await assemble_app_tasks(context_variables=ctx)
    assert again["success"], again.get("error")
    assert admitted_app_file_map(ctx)[REGISTRY_PATH] == files[REGISTRY_PATH]


def test_empty_revision_keeps_the_entire_custom_file():
    source = "# deliberately customized\npages:\n- {id: staff, path: /admin/team, label: Staff, show_in_navigation: false}\n"
    ctx = ContextVariablesBridge({
        "build_mode": "revision", "app_build_plan": {}, "generated_files": {REGISTRY_PATH: source},
    })
    save_admin_registry(admin_registry={"pages": []}, context_variables=ctx)
    assert admitted_app_file_map(ctx)[REGISTRY_PATH] == source
    assert ctx.get("admin_page_overrides") is None
