from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from mozaiksai.core.dashboard import (
    DASHBOARD_SCHEMA_VERSION,
    DashboardAction,
    DashboardManifest,
    build_default_dashboard_manifest,
    load_dashboard_manifest,
    merge_dashboard_manifest_overlay,
    validate_dashboard_manifest_routes,
)
from mozaiksai.core.runtime.app.paths import noncanonical_app_root_paths


def _portal_ids(manifest: DashboardManifest, scope: str) -> list[str]:
    return [portal.id for portal in manifest.surface_for_scope(scope).enabled_portals()]


def _minimal_dashboard_manifest() -> DashboardManifest:
    return DashboardManifest.model_validate(
        {
            "schema_version": "mozaiks.dashboard.v1",
            "extends": None,
            "workspace": {
                "id": "workspace",
                "label": "Workspace Dashboard",
                "scope": "workspace",
                "route_pattern": "/apps",
                "default_portal": "portfolio",
                "portals": [
                    {
                        "id": "portfolio",
                        "label": "Apps",
                        "route": "/apps",
                    },
                ],
            },
            "app": {
                "id": "app",
                "label": "App Dashboard",
                "scope": "app",
                "route_pattern": "/apps/:appId",
                "default_portal": "overview",
                "portals": [
                    {
                        "id": "overview",
                        "label": "Overview",
                        "route": "/apps/:appId/overview",
                    },
                ],
            },
        }
    )


def test_default_dashboard_manifest_declares_workspace_and_app_scopes() -> None:
    manifest = build_default_dashboard_manifest()

    assert manifest.schema_version == DASHBOARD_SCHEMA_VERSION
    assert manifest.workspace.scope == "workspace"
    assert manifest.workspace.route_pattern == "/apps"
    assert manifest.app.scope == "app"
    assert manifest.app.route_pattern == "/apps/:appId"
    assert manifest.app.default_portal == "overview"
    assert {"overview", "building", "branding", "launch", "growth", "users", "usage", "support", "settings"} <= set(
        _portal_ids(manifest, "app")
    )


def test_dashboard_manifest_overlay_can_customize_default_portals() -> None:
    raw = yaml.safe_load(
        """
        schema_version: mozaiks.dashboard.v1
        extends: default
        workspace:
          portals:
            - id: integrations
              enabled: false
        app:
          portals:
            - id: branding
              label: Brand
              order: 5
              panels:
                - id: media
                  title: Asset Library
                - id: moodboard
                  type: media_asset_gallery
                  title: Moodboard
                  source: media
            - id: community
              label: Community
              route: /apps/:appId/community
              icon: users
              order: 80
              panels:
                - id: members
                  type: module_panel_ref
                  title: Members
                  source: module
                  module_id: community_membership
        """
    )

    manifest = DashboardManifest.model_validate(merge_dashboard_manifest_overlay(raw))
    workspace_ids = _portal_ids(manifest, "workspace")
    branding = next(portal for portal in manifest.app.portals if portal.id == "branding")
    media = next(panel for panel in branding.panels if panel.id == "media")
    community = next(portal for portal in manifest.app.portals if portal.id == "community")

    assert "integrations" not in workspace_ids
    assert branding.label == "Brand"
    assert branding.order == 5
    assert media.type == "media_asset_gallery"
    assert media.title == "Asset Library"
    assert any(panel.id == "moodboard" for panel in branding.panels)
    assert community.route == "/apps/:appId/community"


def test_project_portal_reads_saved_documents_and_hosts_can_append_a_section() -> None:
    default = build_default_dashboard_manifest()
    project = next(portal for portal in default.app.portals if portal.id == "building")
    assert project.label == "Project"
    assert [(panel.id, panel.type) for panel in project.panels] == [("project", "build_project")]
    assert project.capabilities == []

    # A host appends its own section by portal id; the Project panel stays first.
    raw = yaml.safe_load(
        """
        schema_version: mozaiks.dashboard.v1
        extends: default
        app:
          portals:
            - id: building
              panels:
                - id: host_section
                  type: custom_component
                  title: Host section
                  source: custom
                  component: HostProjectSection
                  order: 10
        """
    )
    manifest = DashboardManifest.model_validate(merge_dashboard_manifest_overlay(raw))
    merged = next(portal for portal in manifest.app.portals if portal.id == "building")
    assert [(panel.id, panel.type) for panel in merged.panels] == [
        ("project", "build_project"),
        ("host_section", "custom_component"),
    ]
    assert merged.panels[1].component == "HostProjectSection"

    for removed in ("build_requests", "artifact_timeline", "approval_queue", "workflow_launcher"):
        with pytest.raises(ValidationError):
            DashboardManifest.model_validate(merge_dashboard_manifest_overlay({
                "app": {"portals": [{"id": "building", "panels": [{"id": "old", "type": removed}]}]},
            }))


def test_load_dashboard_manifest_reads_app_root_dashboard_yaml(tmp_path: Path) -> None:
    dashboard_dir = tmp_path / "dashboard"
    dashboard_dir.mkdir()
    (dashboard_dir / "dashboard.yaml").write_text(
        """
        schema_version: mozaiks.dashboard.v1
        extends: default
        app:
          portals:
            - id: growth
              enabled: false
        """,
        encoding="utf-8",
    )

    manifest = load_dashboard_manifest(tmp_path)

    assert "growth" not in _portal_ids(manifest, "app")
    assert "branding" in _portal_ids(manifest, "app")


def test_invalid_dashboard_action_targets_are_rejected() -> None:
    with pytest.raises(ValidationError, match="module_action"):
        DashboardAction.model_validate(
            {
                "id": "open_billing",
                "label": "Open Billing",
                "type": "module_action",
                "target": "open_billing_portal",
            }
        )


def test_dashboard_route_alignment_accepts_top_level_and_nested_navigation() -> None:
    manifest = _minimal_dashboard_manifest()
    route_pages = [
        {
            "id": "workspace-studio",
            "path": "/apps",
            "navigation": {"group": "workspace-studio", "scope": "local"},
        },
        {
            "id": "app-overview",
            "path": "/apps/:appId/overview",
            "meta": {"navigation": {"group": "app-studio", "scope": "local"}},
        },
    ]

    result = validate_dashboard_manifest_routes(manifest, route_pages)

    assert result.ok
    assert result.issues == []


def test_dashboard_route_alignment_reports_enabled_portal_without_route() -> None:
    manifest = _minimal_dashboard_manifest()
    route_pages = [
        {
            "id": "workspace-studio",
            "path": "/apps",
            "navigation": {"group": "workspace-studio", "scope": "local"},
        },
    ]

    result = validate_dashboard_manifest_routes(manifest, route_pages)

    assert [issue.code for issue in result.issues] == ["enabled_portal_route_missing"]
    assert result.issues[0].portal_id == "overview"
    assert result.issues[0].route == "/apps/:appId/overview"


def test_dashboard_route_alignment_reports_hidden_enabled_portal_route() -> None:
    manifest = _minimal_dashboard_manifest()
    route_pages = [
        {
            "id": "workspace-studio",
            "path": "/apps",
            "navigation": {"group": "workspace-studio", "scope": "local"},
        },
        {
            "id": "app-overview",
            "path": "/apps/:appId/overview",
            "navigation": {"group": "app-studio", "scope": "local", "include": False},
        },
    ]

    result = validate_dashboard_manifest_routes(manifest, route_pages)

    assert [issue.code for issue in result.issues] == ["enabled_portal_route_hidden"]
    assert result.issues[0].page_id == "app-overview"


def test_dashboard_route_alignment_reports_visible_route_without_enabled_portal() -> None:
    manifest = _minimal_dashboard_manifest()
    route_pages = [
        {
            "id": "workspace-studio",
            "path": "/apps",
            "navigation": {"group": "workspace-studio", "scope": "local"},
        },
        {
            "id": "app-overview",
            "path": "/apps/:appId/overview",
            "navigation": {"group": "app-studio", "scope": "local"},
        },
        {
            "id": "app-usage",
            "path": "/apps/:appId/usage",
            "navigation": {"group": "app-studio", "scope": "local"},
        },
    ]

    result = validate_dashboard_manifest_routes(manifest, route_pages)

    assert [issue.code for issue in result.issues] == ["visible_route_missing_enabled_portal"]
    assert result.issues[0].page_id == "app-usage"
    assert result.issues[0].route == "/apps/:appId/usage"


def test_generator_file_contract_keeps_dashboard_separate_from_workflow_routing() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    contract = (repo_root / "factory_app/build_context/AppGenerator/file_contracts.yaml").read_text(
        encoding="utf-8"
    )
    architecture_doc = (repo_root / "docs/architecture/app/app-dashboard-contract.md").read_text(
        encoding="utf-8"
    )

    assert "dashboard/dashboard.yaml" in contract
    assert noncanonical_app_root_paths(["dashboard/dashboard.yaml"]) == []
    assert "Workspace/App Dashboard portal structure belongs in dashboard/dashboard.yaml" in contract
    assert "workflows/extended_orchestration/extension_registry.json" in contract
    assert "The dashboard manifest may reference workflow sequences, but it does not define" in architecture_doc


def test_first_party_studio_dashboard_matches_its_route_manifest() -> None:
    """Run the route validator on the real Studio files, not a synthetic pair.

    The validator existed but was only ever given hand-built manifests, so the
    real pair drifted: enabled portals with no page, and pages in the Studio
    menu with no portal. This is the check that keeps the two lists one list.
    """
    app_root = Path(__file__).resolve().parents[1] / "factory_app" / "app"
    raw = yaml.safe_load((app_root / "dashboard" / "dashboard.yaml").read_text(encoding="utf-8"))
    # Validate directly: load_dashboard_manifest falls back to the default on an
    # invalid file, which would hide a broken manifest behind a passing test.
    manifest = DashboardManifest.model_validate(merge_dashboard_manifest_overlay(raw))
    route_pages = json.loads((app_root / "ui" / "route_manifest.json").read_text(encoding="utf-8"))["pages"]

    result = validate_dashboard_manifest_routes(manifest, route_pages)

    assert [(issue.code, issue.route) for issue in result.issues] == []
    # The file itself takes a position on every default portal: mounted or
    # switched off. (The merged manifest always contains the defaults, so this
    # reads the raw file.)
    default = build_default_dashboard_manifest()
    for scope in ("workspace", "app"):
        in_file = {portal["id"] for portal in raw[scope]["portals"]}
        assert {portal.id for portal in getattr(default, scope).portals} <= in_file, scope


def test_value_engine_is_a_registered_selected_app_panel() -> None:
    root = Path(__file__).resolve().parents[1] / "factory_app" / "app"
    manifest = load_dashboard_manifest(root)
    portal = next(portal for portal in manifest.app.enabled_portals() if portal.id == "value_engine")
    assert (portal.label, portal.route, portal.order) == ("Value Engine", "/apps/:appId/value-engine", 14)
    panel, = portal.panels
    assert (panel.type, panel.component) == ("custom_component", "AppValueEnginePanel")
    pages = json.loads((root / "ui/route_manifest.json").read_text(encoding="utf-8"))["pages"]
    route, = [page for page in pages if page.get("id") == "value-engine"]
    assert route["path"] == portal.route and route["component"] == "DashboardPortalPage"
    assert route["meta"]["navigation"]["group"] == "app-studio"
    assert route["order"] == 24
    assert "registerComponent('AppValueEnginePanel'" in (root / "admin/index.js").read_text(encoding="utf-8")


def test_first_party_studio_menu_icons_resolve() -> None:
    """A route's icon hint must be one the Studio menu can draw.

    An unknown hint falls back to the dashboard icon, so Support, Building, and
    AI models all rendered with the Overview icon.
    """
    import re

    repo_root = Path(__file__).resolve().parents[1]
    layout = (repo_root / "chat-ui/src/workspace/WorkspaceLayout.jsx").read_text(encoding="utf-8")
    icon_map = layout[layout.index("const ICON_MAP = {"):]
    known = set(re.findall(r"^\s*([a-z]+):\s+Ri", icon_map[: icon_map.index("}")], flags=re.MULTILINE))
    pages = json.loads((repo_root / "factory_app/app/ui/route_manifest.json").read_text(encoding="utf-8"))["pages"]

    declared = {
        navigation["icon"]
        for page in pages
        if isinstance(navigation := (page.get("meta") or {}).get("navigation"), dict) and navigation.get("icon")
    }

    assert declared and declared <= known, f"icon hints with no icon: {sorted(declared - known)}"
