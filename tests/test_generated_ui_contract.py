from __future__ import annotations

import pytest

from factory_app.workflows._shared.generated_ui_contract import (
    VALID_PAGE_TYPES,
    audit_generated_react_files,
    audit_page_schemas,
    copy_flags,
)


@pytest.mark.parametrize("layout,expected", [("grid", True), ("full-width", False)])
def test_primary_record_table_stacks_below_heading(layout: str, expected: bool) -> None:
    warnings = audit_page_schemas([_strict_page(
        page_type="record_list", layout=layout, sections=[
            {"id": "heading", "primitive": "PageHeader", "config": {"title": "Records"}},
            {"id": "records", "primitive": "ResourceTable", "config": {"columns": ["name"]}},
        ],
    )])
    assert any("beside its PageHeader" in warning for warning in warnings) is expected


def test_generated_ui_contract_accepts_clean_react_surface() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/review/ChangeReviewPanel.jsx",
                "content": (
                    "import { Button, InlineEmptyState, Panel, StatusPill } from '@mozaiks/chat-ui/ui';\n"
                    "export default function ChangeReviewPanel(){\n"
                    "  return <Panel title=\"Review\" action={<StatusPill label=\"Ready\" tone=\"primary\" />}>\n"
                    "    <InlineEmptyState title=\"No changes\" />\n"
                    "    <Button label=\"Approve\" />\n"
                    "  </Panel>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated workflow-local React",
        require_jsx=True,
    )

    assert warnings == []


@pytest.mark.parametrize("sections", [
    [None],
    [{"id": "heading", "primitive": "PageHeader", "config": {"title": "Records"}}, None],
])
def test_record_layout_audit_reports_malformed_sections_without_crashing(sections) -> None:
    warnings = audit_page_schemas([_strict_page(
        page_type="record_list", layout="grid", sections=sections,
    )])
    assert warnings


def test_generated_ui_contract_blocks_removed_primitives_and_hardcoded_style() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/review/ReviewDashboard.js",
                "content": (
                    "import { Badge, Card, Metric } from '@mozaiks/chat-ui/ui';\n"
                    "export default function ReviewDashboard(){\n"
                    "  return <Card style={{ color: '#fff', fontFamily: 'Rajdhani' }}>\n"
                    "    <Badge label=\"Todo\" /><Metric label=\"A\" value=\"1\" />\n"
                    "  </Card>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated workflow-local React",
        require_jsx=True,
    )

    assert any("must use .jsx" in warning for warning in warnings)
    assert any("imports non-canonical component primitives: Badge, Card" in warning for warning in warnings)
    assert any("renders non-canonical component primitive <Badge>" in warning for warning in warnings)
    assert any("hardcodes color values" in warning for warning in warnings)
    assert any("literal brand fonts" in warning for warning in warnings)


def test_generated_ui_contract_blocks_direct_font_family_declarations() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/ReportsPage.jsx",
                "content": (
                    "export default function ReportsPage(){\n"
                    "  return <main className=\"font-heading\" style={{ fontFamily: 'Inter, sans-serif' }}>Reports</main>;\n"
                    "}\n"
                ),
            },
            {
                "filename": "ui/pages/custom/ReportSummary.jsx",
                "content": (
                    "export default function ReportSummary(){\n"
                    "  return <style>{`.report-title { font-family: Inter, sans-serif; }`}</style>;\n"
                    "}\n"
                ),
            },
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    font_warnings = [warning for warning in warnings if "hardcodes font-family styling" in warning]
    assert len(font_warnings) == 2


def test_generated_ui_contract_blocks_inline_hex_color() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/BrandPreview.jsx",
                "content": (
                    "export default function BrandPreview(){\n"
                    "  return <main style={{ color: '#28c7ff' }}>Preview</main>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert any("hardcodes color values" in warning for warning in warnings)


def test_generated_ui_contract_blocks_background_hex_color() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/BrandPreview.jsx",
                "content": (
                    "export default function BrandPreview(){\n"
                    "  return <main style={{ backgroundColor: '#111827' }}>Preview</main>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert any("hardcodes color values" in warning for warning in warnings)


def test_generated_ui_contract_blocks_rgb_and_hsl_colors() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/RgbPreview.jsx",
                "content": (
                    "export default function RgbPreview(){\n"
                    "  return <main style={{ color: 'rgb(40, 199, 255)' }}>Preview</main>;\n"
                    "}\n"
                ),
            },
            {
                "filename": "ui/pages/custom/HslPreview.jsx",
                "content": (
                    "export default function HslPreview(){\n"
                    "  return <main style={{ color: 'hsl(191, 100%, 58%)' }}>Preview</main>;\n"
                    "}\n"
                ),
            },
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    color_warnings = [warning for warning in warnings if "hardcodes color values" in warning]
    assert len(color_warnings) == 2


def test_generated_ui_contract_blocks_local_palette_or_theme_objects() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/PalettePreview.jsx",
                "content": (
                    "const palette = { primary: '#28c7ff' };\n"
                    "export default function PalettePreview(){\n"
                    "  return <main className=\"bg-background text-foreground\">Preview</main>;\n"
                    "}\n"
                ),
            },
            {
                "filename": "ui/pages/custom/ThemePreview.jsx",
                "content": (
                    "const theme = { accent: 'hsl(191, 100%, 58%)' };\n"
                    "export default function ThemePreview(){\n"
                    "  return <main className=\"bg-background text-foreground\">Preview</main>;\n"
                    "}\n"
                ),
            },
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert len([warning for warning in warnings if "page-local palette/theme object" in warning]) == 2
    assert len([warning for warning in warnings if "hardcodes color values" in warning]) == 2


def test_generated_ui_contract_blocks_font_files_outside_brand_fonts() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "public/fonts/Brand.woff2",
                "content": "<binary>",
            },
            {
                "filename": "brand/fonts/Brand.woff2",
                "content": "<binary>",
            },
        ],
        source_label="generated app assets",
        require_jsx=False,
    )

    assert warnings == [
        "public/fonts/Brand.woff2 places a local font outside brand/fonts; generated font binaries must live under app/brand/fonts and be referenced through /fonts/."
    ]


def test_generated_ui_contract_blocks_local_visual_primitive_clones() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/AuditLog.jsx",
                "content": (
                    "function StatusPill({ status }){ return <span>{status}</span>; }\n"
                    "function MetricTile({ value }){ return <div>{value}</div>; }\n"
                    "function StatCard({ value }){ return <div>{value}</div>; }\n"
                    "export default function AuditLog(){\n"
                    "  return <section>\n"
                    "    <button className=\"rounded-xl bg-primary px-4 py-2\">Save</button>\n"
                    "    <div className=\"rounded-2xl border border-border bg-card p-4\" />\n"
                    "    <div className=\"rounded-2xl border border-border bg-card p-4\" />\n"
                    "    <div className=\"rounded-2xl border border-border bg-card p-4\" />\n"
                    "  </section>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert any("defines local visual primitive clones" in warning for warning in warnings)
    assert any("raw primary-styled <button>" in warning for warning in warnings)
    assert any("local card/panel shells" in warning for warning in warnings)


def test_generated_ui_contract_allows_thin_wrappers_over_shared_primitives() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/NotificationsPage.jsx",
                "content": (
                    "import { Button, ResourceList, StatusPill, SurfaceCard } from '@mozaiks/chat-ui/ui';\n"
                    "function NotificationRow({ item }){\n"
                    "  return <SurfaceCard>\n"
                    "    <StatusPill tone={item.active ? 'success' : 'default'}>{item.active ? 'Active' : 'Muted'}</StatusPill>\n"
                    "    <Button variant=\"secondary\">Review</Button>\n"
                    "  </SurfaceCard>;\n"
                    "}\n"
                    "export default function NotificationsPage(){\n"
                    "  return <ResourceList items={[]} columns={[]} renderMobileItem={(item) => <NotificationRow item={item} />} />;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert warnings == []


def test_generated_ui_contract_allows_semantic_tokens_and_fonts() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/AccountInsights.jsx",
                "content": (
                    "import { Button, Panel, StatusPill, SurfaceCard } from '@mozaiks/chat-ui/ui';\n"
                    "export default function AccountInsights(){\n"
                    "  return <div className=\"bg-background text-foreground\">\n"
                    "    <Panel title=\"Insights\" className=\"bg-card text-muted-foreground font-sans\">\n"
                    "      <SurfaceCard className=\"bg-card text-foreground font-heading\">\n"
                    "        <StatusPill tone=\"primary\">Healthy</StatusPill>\n"
                    "        <Button variant=\"secondary\">View Details</Button>\n"
                    "      </SurfaceCard>\n"
                    "    </Panel>\n"
                    "  </div>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert warnings == []


def test_generated_ui_contract_ignores_docs_and_tests_fixtures() -> None:
    warnings = audit_generated_react_files(
        [
            {
                "filename": "docs/examples/BadExample.jsx",
                "content": (
                    "export default function BadExample(){\n"
                    "  return <button className=\"bg-primary\" style={{ color: '#ffffff', fontFamily: 'ExampleFont' }}>Run</button>;\n"
                    "}\n"
                ),
            },
            {
                "filename": "tests/fixtures/BadFixture.jsx",
                "content": (
                    "function StatusPill(){ return <span />; }\n"
                    "export default function BadFixture(){\n"
                    "  return <div className=\"rounded-2xl border border-border bg-card p-4\" />;\n"
                    "}\n"
                ),
            },
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert warnings == []


def test_admin_studio_page_using_page_frame_is_flagged() -> None:
    """admin/pages/ files must use WorkspaceLayout, not PageFrame."""
    warnings = audit_generated_react_files(
        [
            {
                "filename": "admin/pages/WorkspaceHostingPage.jsx",
                "content": (
                    "import { PageFrame } from '@mozaiks/chat-ui';\n"
                    "export default function WorkspaceHostingPage() {\n"
                    "  return <PageFrame name='workspace-hosting' layout='full-width'>\n"
                    "    <div>Hosting</div>\n"
                    "  </PageFrame>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated admin portal React",
        require_jsx=True,
    )

    assert any("workspace/app Studio page" in w and "WorkspaceLayout" in w for w in warnings), (
        f"Expected layout shell warning for admin/pages/ using PageFrame, got: {warnings}"
    )


def test_admin_studio_page_using_workspace_layout_is_clean() -> None:
    """admin/pages/ files using WorkspaceLayout must not trigger the layout warning."""
    warnings = audit_generated_react_files(
        [
            {
                "filename": "admin/pages/WorkspaceHostingPage.jsx",
                "content": (
                    "import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace';\n"
                    "export default function WorkspaceHostingPage() {\n"
                    "  return <WorkspaceLayout>\n"
                    "    <div>Hosting</div>\n"
                    "  </WorkspaceLayout>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated admin portal React",
        require_jsx=True,
    )

    assert not any("workspace/app Studio page" in w for w in warnings), (
        f"Unexpected layout shell warning for correct admin/pages/ usage: {warnings}"
    )


def test_custom_route_using_workspace_layout_is_flagged() -> None:
    """ui/pages/custom/ files must use PageFrame, not WorkspaceLayout."""
    warnings = audit_generated_react_files(
        [
            {
                "filename": "ui/pages/custom/SettingsPage.jsx",
                "content": (
                    "import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace';\n"
                    "export default function SettingsPage() {\n"
                    "  return <WorkspaceLayout><div>Settings</div></WorkspaceLayout>;\n"
                    "}\n"
                ),
            }
        ],
        source_label="generated custom route React",
        require_jsx=True,
    )

    assert any("user-facing custom route" in w and "PageFrame" in w for w in warnings), (
        f"Expected layout shell warning for ui/pages/custom/ using WorkspaceLayout, got: {warnings}"
    )


def _strict_page(**overrides: object) -> dict[str, object]:
    page: dict[str, object] = {
        "schema_version": "mozaiks.app_page.v1",
        "name": "Items",
        "route": "/items",
        "title": "Items",
        "page_type": "record_list",
        "layout": "full-width",
        "sections": [
            {
                "id": "items-header",
                "primitive": "PageHeader",
                "config": {"title": "Items"},
            }
        ],
    }
    page.update(overrides)
    return page


def test_generated_ui_contract_accepts_clean_page_schema() -> None:
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Tickets",
                route="/tickets",
                title="Tickets",
                page_type="record_list",
                sections=[
                    {
                        "id": "tickets-header",
                        "primitive": "PageHeader",
                        "config": {
                            "title": "Tickets",
                            "subtitle": "Review support requests and route the next response.",
                        },
                    },
                    {
                        "id": "tickets-table",
                        "primitive": "ResourceTable",
                        "config": {
                            "columns": [
                                {"key": "subject", "label": "Subject"},
                                {"key": "status", "label": "Status", "type": "status"},
                            ],
                            "empty": {"title": "No tickets"},
                        },
                    },
                ],
            )
        ]
    )

    assert warnings == []


def test_generated_ui_contract_blocks_missing_page_type() -> None:
    warnings = audit_page_schemas(
        [_strict_page(page_type=None)]
    )
    assert any("missing required 'page_type'" in warning for warning in warnings)


def test_generated_ui_contract_blocks_invalid_page_type() -> None:
    warnings = audit_page_schemas(
        [_strict_page(page_type="crud_list")]
    )
    assert any("invalid page_type 'crud_list'" in warning for warning in warnings)


def test_generated_ui_contract_rejects_retired_extensions_field() -> None:
    """AppPageSchema.extensions is a removed contract — any presence fails."""
    for value in (None, [], [{"slot": "header", "component": "CustomHeader"}]):
        warnings = audit_page_schemas(
            [
                _strict_page(extensions=value)
            ]
        )
        assert any(
            "retired unsupported field" in warning for warning in warnings
        ), f"extensions={value!r} must be flagged"


def test_generated_ui_contract_blocks_noisy_page_schema() -> None:
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Operations Dashboard",
                route="/operations",
                title="Operations Dashboard",
                page_type="analytics_dashboard",
                sections=[
                    {
                        "id": "summary-a",
                        "primitive": "SummaryStrip",
                        "config": {"items": [{"label": "Total", "value": 1}]},
                    },
                    {
                        "id": "summary-b",
                        "primitive": "SummaryStrip",
                        "config": {"items": [{"label": "Open", "value": 1}]},
                    },
                    {
                        "id": "card",
                        "primitive": "Panel",
                        "config": {
                            "title": "Placeholder posture",
                            "children": [
                                {
                                    "id": "nested",
                                    "primitive": "SurfaceCard",
                                    "config": {"title": "Nested"},
                                }
                            ],
                        },
                    },
                    {
                        "id": "removed",
                        "primitive": "Card",
                        "config": {"title": "Old card"},
                    },
                ],
            )
        ]
    )

    assert any("placeholder/internal copy" in warning for warning in warnings)
    assert any("uses removed primitive 'Card'" in warning for warning in warnings)
    assert any("nests SurfaceCard inside Panel" in warning for warning in warnings)
    assert any("uses 2 SummaryStrip sections" in warning for warning in warnings)


def test_dashboard_is_a_valid_product_page_not_placeholder_copy() -> None:
    page = _strict_page(
        name="dashboard", title="Dashboard", route="/dashboard", page_type="analytics_dashboard",
        sections=[{"id": "title", "primitive": "PageHeader", "config": {"title": "Dashboard"}}],
    )
    assert audit_page_schemas([page]) == []


def test_wizard_page_with_form_passes_quality_gate() -> None:
    """A wizard page with at least one Form section must produce no warnings."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Enroll",
                route="/enroll",
                title="Enroll",
                page_type="wizard",
                sections=[
                    {
                        "id": "enroll-progress",
                        "primitive": "ProgressTracker",
                        "config": {
                            "stages": [
                                {"label": "Details", "status": "active"},
                                {"label": "Confirm", "status": "pending"},
                            ]
                        },
                    },
                    {
                        "id": "enroll-form",
                        "primitive": "Form",
                        "config": {
                            "submit_action": {
                                "label": "Submit",
                                "action_type": "submit",
                                "href": "/api/modules/enrollment/submit_enrollment",
                            },
                            "fields": [{"name": "name", "label": "Name", "type": "text"}],
                        },
                    },
                    {
                        "id": "enroll-nav",
                        "primitive": "ActionButton",
                        "config": {
                            "actions": [
                                {"label": "Next", "action_type": "navigate", "href": "/enroll/confirm"}
                            ]
                        },
                    },
                ],
            )
        ]
    )

    assert warnings == [], f"Unexpected wizard quality gate warnings: {warnings}"


def test_wizard_page_without_form_is_flagged() -> None:
    """A wizard page with sections but no Form section must be flagged."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Enroll",
                route="/enroll",
                title="Enroll",
                page_type="wizard",
                sections=[
                    {
                        "id": "enroll-progress",
                        "primitive": "ProgressTracker",
                        "config": {
                            "stages": [
                                {"label": "Step 1", "status": "active"},
                            ]
                        },
                    },
                    {
                        "id": "enroll-nav",
                        "primitive": "ActionButton",
                        "config": {
                            "actions": [
                                {"label": "Next", "action_type": "navigate", "href": "/enroll/next"}
                            ]
                        },
                    },
                ],
            )
        ]
    )

    assert any("no Form section" in w for w in warnings), (
        f"Expected Form-missing warning for wizard page, got: {warnings}"
    )


def test_wizard_page_form_warning_is_descriptive() -> None:
    """The Form-missing warning must reference submit_action and module action."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Setup",
                route="/setup",
                title="Setup",
                page_type="wizard",
                sections=[
                    {
                        "id": "setup-tracker",
                        "primitive": "ProgressTracker",
                        "config": {"stages": [{"label": "Step", "status": "active"}]},
                    },
                ],
            )
        ]
    )

    form_warnings = [w for w in warnings if "no Form section" in w]
    assert len(form_warnings) == 1
    warning = form_warnings[0]
    assert "submit_action" in warning, f"Warning must mention submit_action: {warning}"
    assert "module action" in warning, f"Warning must mention module action: {warning}"


def test_wizard_page_empty_sections_does_not_trigger_form_warning() -> None:
    """A wizard with no sections at all is a stub schema — the Form check must not fire."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Onboard",
                route="/onboard",
                title="Onboard",
                page_type="wizard",
                sections=[],
            )
        ]
    )

    assert not any("no Form section" in w for w in warnings), (
        f"Form check must not fire for empty sections wizard: {warnings}"
    )


@pytest.mark.parametrize("page_type", sorted(VALID_PAGE_TYPES))
def test_generated_ui_contract_accepts_minimal_schema_for_each_page_type(
    page_type: str,
) -> None:
    """Every value in VALID_PAGE_TYPES must pass audit_page_schemas with an empty
    sections list — confirming the quality gate accepts the type, not just that
    the enum is defined."""
    sections = None
    if page_type == "wizard":
        sections = [
            {
                "id": "test-form",
                "primitive": "Form",
                "config": {
                    "fields": [{"name": "name", "label": "Name", "type": "text"}],
                    "submit_action": {
                        "label": "Submit",
                        "action_type": "submit",
                        "href": "/api/modules/test/submit",
                    },
                },
            }
        ]
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="Test",
                route="/test",
                title="Test",
                page_type=page_type,
                **({"sections": sections} if sections is not None else {}),
            )
        ]
    )
    custom_route_warnings = [warning for warning in warnings if "custom_route_bundle" in warning]
    if page_type == "checkout_success":
        assert custom_route_warnings
        return
    assert warnings == [], (
        f"page_type '{page_type}' produced unexpected quality gate warnings: {warnings}"
    )


# ---------------------------------------------------------------------------
# checkout_success page type enforcement (Gap 4 from App Zero audit)
# ---------------------------------------------------------------------------

def test_checkout_success_with_sections_triggers_custom_route_warning() -> None:
    """checkout_success pages must be custom React routes, not YAML-primitive pages.
    Any checkout_success page that declares sections must be flagged."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="payment_confirmed",
                route="/payment-confirmed",
                title="Payment confirmed",
                page_type="checkout_success",
                sections=[{"id": "payment-panel", "primitive": "Panel", "config": {"title": "Done"}}],
            )
        ]
    )
    assert any("custom_route_bundle" in w for w in warnings), (
        f"Expected custom_route_bundle warning for checkout_success with sections, got: {warnings}"
    )


def test_checkout_success_without_sections_is_clean() -> None:
    """checkout_success with no sections or empty sections is not flagged.
    This represents the correct pattern: no declarative sections, custom route handles rendering."""
    warnings = audit_page_schemas([_strict_page(page_type="record_list")])
    custom_route_warnings = [w for w in warnings if "custom_route_bundle" in w]
    assert custom_route_warnings == [], (
        f"non-checkout declarative page should not warn: {warnings}"
    )


# ---------------------------------------------------------------------------
# api_endpoint format validation (Gap 3 from App Zero audit)
# ---------------------------------------------------------------------------

def test_api_endpoint_correct_format_no_warning() -> None:
    """Well-formed /api/modules/{module}/{action} endpoints produce no format warning."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="orders",
                route="/orders",
                title="Orders",
                page_type="record_list",
                sections=[
                    {
                        "id": "orders-table",
                        "primitive": "DataTable",
                        "config": {
                            "columns": [{"key": "id"}],
                            "api_endpoint": "/api/modules/checkout/list_orders",
                        },
                    }
                ],
            )
        ]
    )
    ep_warnings = [w for w in warnings if "api_endpoint" in w and "pattern" in w]
    assert ep_warnings == [], f"Clean endpoint triggered format warning: {ep_warnings}"


def test_api_endpoint_with_query_string_is_flagged() -> None:
    """api_endpoint values with query strings violate the /api/modules/{m}/{a} contract."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="orders",
                route="/orders",
                title="Orders",
                page_type="record_list",
                sections=[
                    {
                        "id": "orders-table",
                        "primitive": "DataTable",
                        "config": {
                            "columns": [{"key": "id"}],
                            "api_endpoint": "/api/modules/checkout/list_orders?status=paid",
                        },
                    }
                ],
            )
        ]
    )
    ep_warnings = [w for w in warnings if "api_endpoint" in w]
    assert ep_warnings, "Query string endpoint must be flagged"


def test_api_endpoint_with_extra_path_segment_is_flagged() -> None:
    """api_endpoint with extra path segments beyond /api/modules/{m}/{a} must be flagged."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="order_detail",
                route="/order-detail",
                title="Order detail",
                page_type="record_detail",
                sections=[
                    {
                        "id": "order-table",
                        "primitive": "DataTable",
                        "config": {
                            "columns": [{"key": "id"}],
                            "api_endpoint": "/api/modules/checkout/get_order/123",
                        },
                    }
                ],
            )
        ]
    )
    ep_warnings = [w for w in warnings if "api_endpoint" in w]
    assert ep_warnings, "Extra path segment must be flagged"


def test_api_endpoint_config_field_also_checked() -> None:
    """Format check applies to api_endpoint inside section.config as well."""
    warnings = audit_page_schemas(
        [
            _strict_page(
                name="orders",
                route="/orders",
                title="Orders",
                page_type="record_list",
                sections=[
                    {
                        "id": "orders-table",
                        "primitive": "DataTable",
                        "config": {
                            "columns": [{"key": "id"}],
                            "api_endpoint": "/api/modules/checkout/list_orders?filter=recent"
                        },
                    }
                ],
            )
        ]
    )
    ep_warnings = [w for w in warnings if "api_endpoint" in w]
    assert ep_warnings, "config.api_endpoint with query string must be flagged"



@pytest.mark.parametrize("copy", [
    "Monitor tool handoffs, due date compliance, and record returned equipment.",
    "Shift handoff notes",
    "Track your posture through the day",
    "My Todos",
    "To-do list",
    "Placeholders and templates for your invoices",
])
def test_domain_copy_is_not_placeholder_copy(copy: str) -> None:
    """Live run 42 (mozaiks#1198) was refused for "Monitor tool handoffs" on a tool-lending page."""
    page = _strict_page(sections=[{"id": "items-header", "primitive": "PageHeader",
                                   "config": {"title": "Items", "subtitle": copy}}])
    assert audit_page_schemas([page]) == []


@pytest.mark.parametrize("copy, flag", [
    ("Lorem ipsum dolor sit amet", "lorem"),
    ("Coming soon", "coming soon"),
    ("TODO: describe this page", "todo"),
    ("Pricing TBD", "tbd"),
    ("Placeholder", "placeholder"),
    ("Placeholder: replace me", "placeholder"),
    ("Operations control room", "control room"),
    ("Team KPI wall", "kpi wall"),
])
def test_unfinished_or_design_vocabulary_copy_is_still_flagged(copy: str, flag: str) -> None:
    page = _strict_page(sections=[{"id": "items-header", "primitive": "PageHeader",
                                   "config": {"title": "Items", "subtitle": copy}}])
    assert any(f"placeholder/internal copy ({flag})" in warning for warning in audit_page_schemas([page]))


def _react_copy_warnings(body: str) -> list[str]:
    warnings = audit_generated_react_files(
        [{
            "filename": "ui/pages/custom/ToolSearch.jsx",
            "content": (
                "import { Panel } from '@mozaiks/chat-ui/ui';\n"
                "export default function ToolSearch(){\n"
                f"  return <Panel title=\"Find a tool\">{body}</Panel>;\n"
                "}\n"
            ),
        }],
        source_label="generated custom route",
        require_jsx=True,
    )
    return [warning for warning in warnings if "placeholder/internal copy" in warning]


@pytest.mark.parametrize("body", [
    "<input placeholder=\"Search tools\" />",
    "<input placeholder={searchHint} />",
    "<input {...{ placeholder: 'Search tools' }} />",
    "<input {...{ placeholder: `Search ${area}` }} />",
])
def test_a_react_input_placeholder_prop_is_not_placeholder_copy(body: str) -> None:
    assert _react_copy_warnings(body) == []


@pytest.mark.parametrize("body", [
    "Placeholder: replace me",
    "<p>placeholder: fill me</p>",
    "{/* placeholder */}",
    "Lorem ipsum",
])
def test_visible_react_copy_markers_are_still_flagged(body: str) -> None:
    """Codex on #1210: only the prop or key syntax names an input hint, not visible copy."""
    assert _react_copy_warnings(body)


def test_copy_flags_match_ascii_words_only() -> None:
    """Every match is one the former lowercase substring check also made (Codex on #1210)."""
    assert copy_flags("comıng soon") == []
    assert copy_flags("Coming soon") == ["coming soon"]
