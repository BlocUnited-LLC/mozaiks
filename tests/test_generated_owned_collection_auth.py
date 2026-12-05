from __future__ import annotations

import json

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import (
    _scan_public_app_page_auth,
    scan_generated_bundle,
)
from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import save_auth_scaffold
from mozaiksai.core.workflow.generator_support.code_files import (
    extract_code_file_map_from_payload,
    materialize_collection_auth,
    materialize_public_page_auth,
)
from tests.test_appgenerator_save_app_schema import (
    _base_manifest,
    _base_page,
    _Context,
    save_app_schema_module,
)


def contract(tenancy="per_user", *, shared=False):
    collection = {
        "name": "tasks", "entity": "Task", "scope": "app", "tenancy": tenancy,
        "owner_field": "created_by" if tenancy != "app_wide" else None,
        "fields": [{"name": "created_by", "type": "string", "required": True}],
        "ownership": {"surface_id": "tasks", "surface_kind": "module"},
    }
    return {"version": "1", "surfaces": [] if shared else [{
        "surface_id": "tasks", "surface_kind": "module", "collections": [collection],
    }], "shared_collections": [collection] if shared else []}


@pytest.mark.parametrize("tenancy", ["per_user", "per_workspace"])
@pytest.mark.parametrize("shared", [False, True])
def test_assembly_constructs_auth_from_approved_ownership(tenancy, shared):
    approved = contract(tenancy, shared=shared)
    files = _merge_code_files([{"code_files": [
        {"filename": "app.json", "content": '{"appName":"Tasks","authRequired":false}'},
        {"filename": "data/contract.json", "content": json.dumps(approved)},
    ]}], data_contract=approved)
    result = {item["filename"]: item["content"] for item in files}
    assert json.loads(result["app.json"])["authRequired"] is True
    assert materialize_collection_auth(result, data_contract=approved) == result


@pytest.mark.parametrize("tenancy", ["per_user", "per_workspace"])
def test_schema_save_cannot_leave_owned_app_public(tmp_path, monkeypatch, tenancy):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    context = _Context({"data_contract": contract(tenancy)})
    save_app_schema_module.save_app_schema(
        manifest={**_base_manifest(), "auth_strategy": "public"}, pages=[_base_page()], context_variables=context,
    )
    paths = list(tmp_path.rglob("app.json"))
    assert len(paths) == 1
    assert json.loads(paths[0].read_text(encoding="utf-8"))["authRequired"] is True


@pytest.mark.asyncio
async def test_auth_scaffold_derives_owned_auth_before_rendering_routes():
    files = {"app.json": '{"appName":"Tasks","authRequired":false}', "data/contract.json": json.dumps(contract())}
    context = {"generated_files": files}
    result = await save_auth_scaffold(context)
    rendered = {item["filename"]: item["content"] for item in result["code_files"]}
    assert json.loads(rendered["app.json"])["authRequired"] is True
    assert {"config/auth.yaml", "ui/auth/authAdapter.js", "ui/route_manifest.json"} <= rendered.keys()


def test_public_owned_bundle_is_rejected_without_repairing_the_scanner_input():
    files = {"app.json": '{"authRequired":false}', "data/contract.json": json.dumps(contract())}
    assert any("authRequired must be true" in error for error in scan_generated_bundle(files))
    assert json.loads(files["app.json"])["authRequired"] is False


def test_extraction_derives_auth_when_owned_data_is_part_of_payload():
    files = extract_code_file_map_from_payload({
        "manifest": {"app_name": "Tasks", "auth_strategy": "public"}, "pages": [],
        "code_files": [{"filename": "data/contract.json", "content": json.dumps(contract())}],
    })
    assert json.loads(files["app.json"])["authRequired"] is True


@pytest.mark.parametrize(
    ("strategy", "required"),
    [
        ("public", False),
        ("basic-login", True),
        ("role-based", True),
        ("third-party", True),
        (None, False),
    ],
)
def test_extraction_materializes_only_canonical_auth_strategies(strategy, required):
    roles = ["admin"] if strategy == "role-based" else []
    files = extract_code_file_map_from_payload({
        "manifest": {"app_name": "Tasks", "auth_strategy": strategy, "roles": roles}, "pages": [],
    })
    assert json.loads(files["app.json"])["authRequired"] is required


@pytest.mark.parametrize("strategy", ["none", "oidc", "required", "passport-session", "", " public ", True])
def test_extraction_rejects_unknown_auth_strategy_before_materialization(strategy):
    with pytest.raises(ValueError, match="manifest.auth_strategy must be"):
        extract_code_file_map_from_payload({
            "manifest": {"app_name": "Tasks", "auth_strategy": strategy}, "pages": [],
        })


@pytest.mark.parametrize("strategy", ["public", None])
def test_extraction_rejects_roles_without_auth(strategy):
    with pytest.raises(ValueError, match="cannot be public or null when roles are declared"):
        extract_code_file_map_from_payload({
            "manifest": {"app_name": "Tasks", "auth_strategy": strategy, "roles": ["admin"]},
            "pages": [],
        })


def test_extraction_accepts_roles_with_auth():
    files = extract_code_file_map_from_payload({
        "manifest": {"app_name": "Tasks", "auth_strategy": "role-based", "roles": ["admin"]},
        "pages": [],
    })
    assert json.loads(files["app.json"])["authRequired"] is True


@pytest.mark.parametrize("role_fields", [{}, {"roles": []}])
def test_extraction_rejects_role_based_without_roles(role_fields):
    with pytest.raises(ValueError, match="requires at least one role for role-based auth"):
        extract_code_file_map_from_payload({
            "manifest": {"app_name": "Tasks", "auth_strategy": "role-based", **role_fields},
            "pages": [],
        })


def test_schema_save_materializes_public_app_without_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    save_app_schema_module.save_app_schema(
        manifest={**_base_manifest(), "auth_strategy": "public"},
        pages=[_base_page()],
        context_variables=_Context(),
    )
    paths = list(tmp_path.rglob("app.json"))
    assert len(paths) == 1
    assert json.loads(paths[0].read_text(encoding="utf-8"))["authRequired"] is False


@pytest.mark.parametrize("strategy", ["none", "oidc", "required", "passport-session"])
def test_schema_save_rejects_unknown_auth_strategy(tmp_path, monkeypatch, strategy):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    with pytest.raises(ValueError, match="manifest.auth_strategy must be"):
        save_app_schema_module.save_app_schema(
            manifest={**_base_manifest(), "auth_strategy": strategy},
            pages=[_base_page()],
            context_variables=_Context(),
        )
    assert not list(tmp_path.rglob("app.json"))


@pytest.mark.parametrize("strategy", ["public", None])
def test_schema_save_rejects_roles_without_auth(tmp_path, monkeypatch, strategy):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    with pytest.raises(ValueError, match="cannot be public or null when roles are declared"):
        save_app_schema_module.save_app_schema(
            manifest={**_base_manifest(), "auth_strategy": strategy, "roles": ["admin"]},
            pages=[_base_page()],
            context_variables=_Context(),
        )
    assert not list(tmp_path.rglob("app.json"))


@pytest.mark.parametrize("role_fields", [{}, {"roles": []}])
def test_schema_save_rejects_role_based_without_roles(tmp_path, monkeypatch, role_fields):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    with pytest.raises(ValueError, match="requires at least one role for role-based auth"):
        save_app_schema_module.save_app_schema(
            manifest={**_base_manifest(), "auth_strategy": "role-based", **role_fields},
            pages=[_base_page()],
            context_variables=_Context(),
        )
    assert not list(tmp_path.rglob("app.json"))


def test_schema_save_accepts_role_based_with_role(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    save_app_schema_module.save_app_schema(
        manifest={**_base_manifest(), "auth_strategy": "role-based", "roles": ["admin"]},
        pages=[_base_page()],
        context_variables=_Context(),
    )
    paths = list(tmp_path.rglob("app.json"))
    assert len(paths) == 1
    assert json.loads(paths[0].read_text(encoding="utf-8"))["authRequired"] is True


@pytest.mark.parametrize("approved", [None, contract("app_wide"), {"version": "1", "surfaces": []}])
def test_ownerless_public_apps_do_not_acquire_auth(approved):
    files = {"app.json": '{"authRequired":false}'}
    assert materialize_collection_auth(files, data_contract=approved) == files




_NOTES_PAGE = "schema_version: mozaiks.app_page.v1\nname: notes\nroute: /notes\ntitle: Notes\nsections: []\n"


def _assembled(files, **kwargs):
    merged = _merge_code_files([{"code_files": [
        {"filename": path, "content": content} for path, content in files.items()
    ]}], **kwargs)
    return {item["filename"]: item["content"] for item in merged}


def test_assembly_makes_the_pages_of_an_app_without_sign_in_public():
    """Live run 20 (2026-12-04): a no-sign-in notes app whose only page left meta.requiresAuth out
    previewed as a blank shell, and validation passed it."""
    result = _assembled({"app.json": '{"appName":"Notes","authRequired":false}', "ui/pages/notes.yaml": _NOTES_PAGE})
    assert yaml.safe_load(result["ui/pages/notes.yaml"])["meta"] == {"requiresAuth": False}
    assert not [error for error in scan_generated_bundle(result) if "can never open" in error]


@pytest.mark.parametrize(("manifest", "page_meta", "expected"), [
    ('{"authRequired":true}', None, None),
    ('{"authRequired":false}', "meta:\n  requiresAuth: true\n", {"requiresAuth": True}),
    ('{"authRequired":false}', "meta:\n  requiresAuth: false\n  title: Mine\n", {"requiresAuth": False, "title": "Mine"}),
    ('{"authRequired":false}', "meta:\n  requiresAuth: null\n", {"requiresAuth": False}),
    ('{"authRequired":false}', "meta:\n  requiresAuth: 0\n", {"requiresAuth": 0}),
])
def test_materializer_keeps_sign_in_apps_and_explicit_choices(manifest, page_meta, expected):
    files = {"app.json": manifest, "ui/pages/notes.yaml": _NOTES_PAGE + (page_meta or "")}
    result = materialize_public_page_auth(files)
    meta = yaml.safe_load(result["ui/pages/notes.yaml"]).get("meta")
    assert meta == expected
    if expected is not None:  # False == 0 in Python, so compare the types too.
        assert type(meta["requiresAuth"]) is type(expected["requiresAuth"])
    if page_meta and "null" not in page_meta:
        assert result["ui/pages/notes.yaml"] == files["ui/pages/notes.yaml"]  # an explicit choice keeps its bytes


def test_materializer_leaves_pack_pages_and_owned_apps_alone():
    files = {"app.json": '{"authRequired":false}', "ui/pages/billing.yaml": _NOTES_PAGE}
    assert materialize_public_page_auth(files, preserved_paths=frozenset({"ui/pages/billing.yaml"})) == files
    owned = {**files, "data/contract.json": json.dumps(contract())}
    result = _assembled(owned, data_contract=contract())
    assert json.loads(result["app.json"])["authRequired"] is True
    assert "meta" not in yaml.safe_load(result["ui/pages/billing.yaml"])


@pytest.mark.parametrize("value", ["true", "0", "null", "'false'"])
def test_scan_refuses_a_page_that_says_it_needs_sign_in_in_an_app_without_sign_in(value):
    """The shell opens a page without sign-in only when requiresAuth is exactly false
    (RouteRenderer: ``route.meta?.requiresAuth !== false``)."""
    files = {"app.json": '{"authRequired":false}', "ui/pages/notes.yaml": _NOTES_PAGE + f"meta:\n  requiresAuth: {value}\n"}
    [error] = [error for error in scan_generated_bundle(files) if "can never open" in error]
    assert error.startswith("ui/pages/notes.yaml: app.json.authRequired is false")
    assert "Set meta.requiresAuth: false on every page of an app without sign-in." in error
    assert _scan_public_app_page_auth(files, frozenset({"ui/pages/notes.yaml"})) == []
    signed_in = {**files, "app.json": '{"authRequired":true}'}
    assert not [error for error in scan_generated_bundle(signed_in) if "can never open" in error]


def test_pages_follow_the_auth_the_scaffold_decides(monkeypatch):
    """Codex review of 5ad18804d: the auth scaffold can still make the app sign-in after collection auth,
    so a page made public before it would be public in an app with sign-in."""
    from factory_app.workflows.AppGenerator.tools import assembly_phase

    def scaffold_requires_sign_in(file_map, **_kwargs):
        manifest = json.loads(file_map["app.json"])
        return {"app.json": json.dumps({**manifest, "authRequired": True})}

    monkeypatch.setattr(assembly_phase, "materialize_auth_scaffold", scaffold_requires_sign_in)
    result = _assembled({"app.json": '{"appName":"Notes","authRequired":false}', "ui/pages/notes.yaml": _NOTES_PAGE})
    assert json.loads(result["app.json"])["authRequired"] is True
    assert "meta" not in yaml.safe_load(result["ui/pages/notes.yaml"])


def test_an_admitted_repair_page_is_projected_public_and_untouched_pages_keep_their_bytes():
    """Codex review of 5ad18804d: validation projects admitted repair pages onto the bundle without
    reassembly, so a repaired page without meta was validated as requiring sign-in."""
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    bundle = {
        "app.json": '{"appName":"Notes","authRequired":false}',
        "ui/pages/home.yaml": _NOTES_PAGE.replace("notes", "home"),
    }
    context = _Context({"generated_files": bundle, "code_files": [{"filename": "ui/pages/notes.yaml", "content": _NOTES_PAGE}]})
    projected = admitted_app_file_map(context)
    assert yaml.safe_load(projected["ui/pages/notes.yaml"])["meta"] == {"requiresAuth": False}
    assert projected["ui/pages/home.yaml"] == bundle["ui/pages/home.yaml"]


def test_malformed_pages_and_manifests_are_left_for_their_own_scanners():
    broken_page = {"app.json": '{"authRequired":false}', "ui/pages/notes.yaml": "sections: [\n"}
    assert materialize_public_page_auth(broken_page) == broken_page
    broken_manifest = {"app.json": "{not json", "ui/pages/notes.yaml": _NOTES_PAGE}
    assert materialize_public_page_auth(broken_manifest) == broken_manifest


def test_a_repair_copy_that_drops_the_assembled_meta_is_projected_public_again():
    """Codex review of 5ad18804d: an overlay copy without meta replaced the assembled public page."""
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    assembled = _NOTES_PAGE + "meta:\n  requiresAuth: false\n"
    bundle = {"app.json": '{"appName":"Notes","authRequired":false}', "ui/pages/notes.yaml": assembled}
    context = _Context({"generated_files": bundle, "code_files": [{"filename": "ui/pages/notes.yaml", "content": _NOTES_PAGE}]})
    assert yaml.safe_load(admitted_app_file_map(context)["ui/pages/notes.yaml"])["meta"] == {"requiresAuth": False}

    unchanged = _Context({"generated_files": {**bundle, "ui/pages/notes.yaml": _NOTES_PAGE},
                          "code_files": [{"filename": "ui/pages/notes.yaml", "content": _NOTES_PAGE}]})
    assert admitted_app_file_map(unchanged)["ui/pages/notes.yaml"] == _NOTES_PAGE


@pytest.mark.parametrize(("repaired", "refused"), [("0", True), ("null", False)])
def test_a_repair_that_changes_false_to_another_value_is_not_kept_as_unchanged(repaired, refused):
    """Codex review of cd4465e49: false == 0 in Python, so an untyped comparison kept a repair's
    requiresAuth: 0 as unchanged; and a null was never made public."""
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    bundle = {"app.json": '{"appName":"Notes","authRequired":false}',
              "ui/pages/notes.yaml": _NOTES_PAGE + "meta:\n  requiresAuth: false\n"}
    context = _Context({"generated_files": bundle, "code_files": [
        {"filename": "ui/pages/notes.yaml", "content": _NOTES_PAGE + f"meta:\n  requiresAuth: {repaired}\n"},
    ]})
    projected = admitted_app_file_map(context)
    assert bool(_scan_public_app_page_auth(projected, frozenset())) is refused
    if not refused:
        assert yaml.safe_load(projected["ui/pages/notes.yaml"])["meta"] == {"requiresAuth": False}


@pytest.mark.parametrize("title", ["2026-99-99", "!!bool invalid", "!!timestamp invalid", "!!float ''"])
def test_a_page_yaml_cannot_construct_is_left_for_the_page_scanner(title):
    """Codex reviews of cd4465e49 and 522b5bf90: PyYAML raises ValueError, KeyError, AttributeError
    or IndexError (not YAMLError) for these values."""
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    broken = _NOTES_PAGE.replace("title: Notes", f"title: {title}")
    files = {"app.json": '{"authRequired":false}', "ui/pages/notes.yaml": broken}
    assert materialize_public_page_auth(files) == files
    assert _scan_public_app_page_auth(files, frozenset()) == []
    context = _Context({"generated_files": {**files, "ui/pages/notes.yaml": _NOTES_PAGE},
                        "code_files": [{"filename": "ui/pages/notes.yaml", "content": broken}]})
    assert admitted_app_file_map(context)["ui/pages/notes.yaml"] == broken


@pytest.mark.parametrize(("content", "other", "same"), [
    ("meta:\n  requiresAuth: false\n", "meta:\n  requiresAuth: 0\n", False),
    ("meta:\n  requiresAuth: false\n", "meta:\n  requiresAuth: null\n", False),
    ("count: 1\n", "count: 1.0\n", False),
    ("meta:\n  requiresAuth: false\n", "meta: {requiresAuth: false}  # same value\n", True),
    ("a: 1\nb: [x, y]\n", "b: [x, y]\na: 1\n", True),
])
def test_the_unchanged_page_check_keeps_types_apart(content, other, same):
    """Codex review of 522b5bf90: the projection test alone passes with untyped equality,
    because the scanner refuses 0 either way; check the comparison itself."""
    from factory_app.workflows.AppGenerator.tools.code_file_utils import _same_document

    assert _same_document(content, other) is same
