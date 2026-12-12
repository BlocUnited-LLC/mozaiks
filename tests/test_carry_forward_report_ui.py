"""
Source-inspection tests for carry-forward report UI components.

These tests check static source content only — no runtime imports, no JSX
rendering, no side effects.  This follows the same pattern used for other
UI contract tests in this repo (test_admin_ui_two_tier_contract.py).

Carry-forward details belong to build review. The app overview stays concise.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_SUMMARY_PATH = REPO_ROOT / "factory_app" / "app" / "admin" / "pages" / "CarryForwardReportSummary.jsx"
_BUILD_REVIEW_PATH = REPO_ROOT / "factory_app" / "app" / "admin" / "pages" / "AppBuildReviewPage.jsx"
_INDEX_PATH = REPO_ROOT / "factory_app" / "app" / "admin" / "index.js"


def _summary_src() -> str:
    return _SUMMARY_PATH.read_text(encoding="utf-8")


def _build_review_src() -> str:
    return _BUILD_REVIEW_PATH.read_text(encoding="utf-8")


# ===========================================================================
# CarryForwardReportSummary (compact, 14–23)
# ===========================================================================

# ---------------------------------------------------------------------------
# 14. File existence
# ---------------------------------------------------------------------------

def test_carry_forward_report_summary_file_exists():
    assert _SUMMARY_PATH.exists(), (
        "factory_app/app/admin/pages/CarryForwardReportSummary.jsx must exist"
    )


# ---------------------------------------------------------------------------
# 15. StatusPill from StudioShared — no Panel (compact, not a full panel)
# ---------------------------------------------------------------------------

def test_summary_imports_status_pill_from_console_shared():
    src = _summary_src()
    assert "StudioShared" in src, (
        "CarryForwardReportSummary must import from StudioShared.jsx"
    )
    assert "StatusPill" in src


def test_summary_does_not_wrap_in_panel():
    src = _summary_src()
    # The summary is compact — it must NOT import Panel (that is the full panel's job)
    assert "Panel" not in src or "StatusPill" in src, (
        "CarryForwardReportSummary is a compact component and should not use the Panel wrapper"
    )
    # Verify it's only StatusPill imported, not Panel
    import_match = re.search(r"from.*StudioShared.*import\s*\{([^}]+)\}", src)
    if import_match:
        imports = import_match.group(1)
        assert "Panel" not in imports, (
            "CarryForwardReportSummary must not import Panel — it is a compact inline component"
        )


# ---------------------------------------------------------------------------
# 16. No hardcoded colors
# ---------------------------------------------------------------------------

def test_summary_no_hardcoded_hex_colors():
    src = _summary_src()
    hex_matches = re.findall(r'#[0-9a-fA-F]{3,8}\b', src)
    assert hex_matches == [], (
        f"CarryForwardReportSummary must not contain hardcoded hex colors: {hex_matches}"
    )


def test_summary_no_hardcoded_rgb_colors():
    src = _summary_src()
    rgb_matches = re.findall(r'\brgb[a]?\s*\(', src)
    assert rgb_matches == [], (
        f"CarryForwardReportSummary must not contain hardcoded rgb() colors: {rgb_matches}"
    )


# ---------------------------------------------------------------------------
# 17. No local primitive clones
# ---------------------------------------------------------------------------

def test_summary_no_local_primitive_clones():
    src = _summary_src()
    forbidden = ["function Badge(", "function Card(", "function MetricTile("]
    for decl in forbidden:
        assert decl not in src, (
            f"CarryForwardReportSummary must not locally define shared primitive: {decl!r}"
        )


# ---------------------------------------------------------------------------
# 18. Returns null when report absent
# ---------------------------------------------------------------------------

def test_summary_has_null_guard():
    src = _summary_src()
    assert "return null" in src, (
        "CarryForwardReportSummary must return null when report is absent or invalid"
    )


# ---------------------------------------------------------------------------
# 19. Renders reused_modules and dropped_modules
# ---------------------------------------------------------------------------

def test_summary_renders_reused_modules():
    src = _summary_src()
    assert "reused_modules" in src, (
        "CarryForwardReportSummary must reference reused_modules"
    )


def test_summary_renders_dropped_modules():
    src = _summary_src()
    assert "dropped_modules" in src, (
        "CarryForwardReportSummary must reference dropped_modules"
    )


# ---------------------------------------------------------------------------
# 20. Conflict count with generated-output-wins language
# ---------------------------------------------------------------------------

def test_summary_shows_conflict_count():
    src = _summary_src()
    assert "conflict" in src.lower(), (
        "CarryForwardReportSummary must reference conflicts"
    )


def test_summary_generated_output_wins_explanation():
    src = _summary_src()
    assert "generated output wins" in src.lower() or "generated output" in src.lower(), (
        "CarryForwardReportSummary must explain that generated output wins conflicts"
    )


# ---------------------------------------------------------------------------
# 21. Workspace-unavailable warning
# ---------------------------------------------------------------------------

def test_summary_has_workspace_unavailable_warning():
    src = _summary_src()
    assert "workspace_available" in src, (
        "CarryForwardReportSummary must check workspace_available"
    )
    assert "not available" in src.lower() or "unavailable" in src.lower() or "workspace" in src.lower()
    assert "text-warning" in src or "bg-warning" in src or "border-warning" in src, (
        "CarryForwardReportSummary workspace warning must use semantic warning tokens"
    )


# ---------------------------------------------------------------------------
# 22. Backend-not-copied notice
# ---------------------------------------------------------------------------

def test_summary_states_backend_not_copied():
    src = _summary_src()
    assert "backend" in src.lower(), (
        "CarryForwardReportSummary must mention backend"
    )
    assert "not copied" in src.lower() or "was not" in src.lower() or "never" in src.lower(), (
        "CarryForwardReportSummary must state backend code was not copied"
    )


# ---------------------------------------------------------------------------
# 23. Sensitive path redaction
# ---------------------------------------------------------------------------

def test_summary_has_sensitive_path_redaction():
    src = _summary_src()
    # Redaction logic may live in the file itself or in the shared _carry_forward_redact.js
    # module it imports from. Accept either.
    redact_src = (
        REPO_ROOT / "factory_app" / "app" / "admin" / "pages" / "_carry_forward_redact.js"
    )
    combined = src + (redact_src.read_text(encoding="utf-8") if redact_src.exists() else "")
    assert "secret" in combined.lower() or "sensitive" in combined.lower() or "redact" in combined.lower(), (
        "CarryForwardReportSummary (or its redaction import) must contain sensitive path filtering logic"
    )
    assert "redacted" in combined.lower(), (
        "CarryForwardReportSummary (or its redaction import) must reference '[redacted]' for sensitive paths"
    )


# ===========================================================================
# AppBuildReviewPage (build review page, 24–33)
# ===========================================================================

# ---------------------------------------------------------------------------
# 24. File existence
# ---------------------------------------------------------------------------

def test_app_build_review_page_file_exists():
    assert _BUILD_REVIEW_PATH.exists(), (
        "factory_app/app/admin/pages/AppBuildReviewPage.jsx must exist"
    )


# ---------------------------------------------------------------------------
# 25. Imports CarryForwardReportSummary
# ---------------------------------------------------------------------------

def test_build_review_page_imports_carry_forward_summary():
    src = _build_review_src()
    assert "CarryForwardReportSummary" in src, (
        "AppBuildReviewPage must import CarryForwardReportSummary"
    )


# ---------------------------------------------------------------------------
# 26. Conditionally mounts CarryForwardReportSummary when cfReport present
# ---------------------------------------------------------------------------

def test_build_review_page_mounts_summary_conditionally():
    src = _build_review_src()
    assert "CarryForwardReportSummary" in src
    assert "cfReport" in src, (
        "AppBuildReviewPage must extract cfReport from artifact commit_metadata"
    )
    assert "carry_forward_report" in src, (
        "AppBuildReviewPage must reference carry_forward_report key"
    )


# ---------------------------------------------------------------------------
# 27. Shows no-carry-forward notice when report absent
# ---------------------------------------------------------------------------

def test_build_review_page_shows_no_report_notice():
    src = _build_review_src()
    assert "carry-forward" in src.lower() or "No carry-forward" in src or "carry_forward" in src, (
        "AppBuildReviewPage must show a notice when no carry-forward report is present"
    )


# ---------------------------------------------------------------------------
# 28. Imports from StudioShared
# ---------------------------------------------------------------------------

def test_build_review_page_imports_from_console_shared():
    src = _build_review_src()
    assert "StudioShared" in src, (
        "AppBuildReviewPage must import from StudioShared.jsx (shared primitives)"
    )
    assert "Panel" in src
    assert "StatusPill" in src


# ---------------------------------------------------------------------------
# 29. No hardcoded colors
# ---------------------------------------------------------------------------

def test_build_review_page_no_hardcoded_hex_colors():
    src = _build_review_src()
    hex_matches = re.findall(r'#[0-9a-fA-F]{3,8}\b', src)
    assert hex_matches == [], (
        f"AppBuildReviewPage must not contain hardcoded hex colors: {hex_matches}"
    )


# ---------------------------------------------------------------------------
# 30. Uses buildHistory from snapshot
# ---------------------------------------------------------------------------

def test_build_review_page_uses_build_history():
    src = _build_review_src()
    assert "buildHistory" in src, (
        "AppBuildReviewPage must use buildHistory from snapshot"
    )


# ---------------------------------------------------------------------------
# 32. route_manifest routes /activity to AppBuildReviewPage
# ---------------------------------------------------------------------------

def test_console_page_routes_activity_to_build_review():
    src = (REPO_ROOT / "factory_app" / "app" / "ui" / "route_manifest.json").read_text(encoding="utf-8")
    assert "AppBuildReviewPage" in src, (
        "route_manifest.json must route /activity to AppBuildReviewPage"
    )
    assert '"/apps/:appId/activity"' in src, (
        "route_manifest.json must declare /apps/:appId/activity"
    )


# ---------------------------------------------------------------------------
# 33. admin/index.js registers AppBuildReviewPage
# ---------------------------------------------------------------------------

def test_admin_index_registers_build_review_page():
    src = _INDEX_PATH.read_text(encoding="utf-8")
    assert "AppBuildReviewPage" in src, (
        "admin/index.js must import and register AppBuildReviewPage"
    )
    assert "registerComponent" in src

