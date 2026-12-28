"""Reconstruct the registry used by historical semantic migration proofs."""

from mozaiksai.core.runtime.app.layout_registry import (
    AppLayoutRegistry,
    PathScope,
    _stable_digest,
    build_app_layout_registry,
)

SERVICE_PACKAGE_MARKER_PATHS = frozenset({
    "services/__init__.py",
    "services/integrations/__init__.py",
    "services/routes/__init__.py",
    "services/adapters/__init__.py",
    "services/adapters/{adapter_area}/__init__.py",
})

RUNTIME_ADMISSION_PATHS = frozenset({"__init__.py", "a2a.yaml", "ui/index.js"})


def registry_before_runtime_admission() -> AppLayoutRegistry:
    current = build_app_layout_registry(())
    families = tuple(
        family for family in current.families
        if not (family.path_scope is PathScope.WORKFLOW_RELATIVE
                and family.path_template in RUNTIME_ADMISSION_PATHS)
    )
    return AppLayoutRegistry(
        families=families,
        registry_digest=_stable_digest({
            "schema_version": current.schema_version,
            "families": [family.identity_payload for family in families],
        }),
    )

# Later additions have independent row and plan identity proofs.
POST_RUNTIME_ADMISSION_PATHS = frozenset({
    ".dockerignore", "services/admin_config.py", "backend/base_handler.py", "ui/lib/recordEditor.js",
})

# Registry families added after the historical corpus captures. Excluded with
# the package markers so pinned migration proofs keep reconstructing exactly
# the registry they were captured against.
POST_BASELINE_FAMILY_PATHS = SERVICE_PACKAGE_MARKER_PATHS | POST_RUNTIME_ADMISSION_PATHS | frozenset({
    "config/metrics.yaml",
    # Registered after these captures for the same reason as metrics.yaml: the
    # platform's profile-layout endpoint reads app/config/profile.yaml and the
    # scanner was rejecting it as noncanonical.
    "config/profile.yaml",
    # Build-time smoke fixtures were registered after these historical captures.
    "modules/{module_id}/contracts/fixtures.yaml",
    # App-owned journeys were registered after the smoke-fixture migration.
    "config/journeys.json",
})


def registry_without_families(
    *excluded_paths: str, registry: AppLayoutRegistry | None = None,
) -> AppLayoutRegistry:
    current = registry or build_app_layout_registry(())
    families = tuple(
        family for family in current.families
        if family.path_template not in excluded_paths
    )
    return AppLayoutRegistry(
        families=families,
        registry_digest=_stable_digest({
            "schema_version": current.schema_version,
            "families": [family.identity_payload for family in families],
        }),
    )


def registry_before_service_package_markers() -> AppLayoutRegistry:
    return registry_without_families(
        *POST_BASELINE_FAMILY_PATHS, registry=registry_before_runtime_admission(),
    )


def corpus_plan_before_service_package_markers():
    from mozaiksai.core.semantics.compilation_plan import derive_compilation_plan
    from tests.test_semantic_payload_graph_v2 import _corpus_graph

    graph, payloads = _corpus_graph()
    return derive_compilation_plan(
        graph=graph, payloads=payloads, registry=registry_before_service_package_markers(),
    )
