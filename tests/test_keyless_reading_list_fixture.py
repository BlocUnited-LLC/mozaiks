"""Provider-free contract checks for the curated Reading List acceptance app."""
from __future__ import annotations

import ast
import hashlib
import json
from types import SimpleNamespace

import pytest
import yaml

from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.core.runtime.app.provenance import read_bundle_runtime
from mozaiksai.core.runtime.persistence import MongoPersistenceContext, PersistencePrincipal
from scripts import generated_ui_acceptance as acceptance
from scripts.keyless_reading_list_fixture import (
    APP_ID,
    PAGE_ROUTE,
    SOURCE_SHA,
    materialize,
    write_workspace,
)


def _digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def test_fixture_replays_same_complete_bytes_and_public_runtime_pin():
    first, replay = materialize(), materialize()
    assert first == replay
    assert _digest(first) == _digest(replay)
    runtime = read_bundle_runtime(first)
    assert (runtime.source, runtime.revision) == ("pinned", SOURCE_SHA)
    assert SOURCE_SHA in first["requirements.txt"]
    assert "github.com/BlocUnited-LLC/mozaiks/archive/" in first["requirements.txt"]
    assert ".whl" not in first["requirements.txt"]
    assert {"Dockerfile", "docker-compose.yml", "deployment.manifest.json", "provenance.yaml"} <= first.keys()
    provenance = yaml.safe_load(first["provenance.yaml"])
    assert provenance["app_kind"] == "hand_authored"
    assert any("no Factory generation or AG2/provider call" in note for note in provenance["notes"])
    assert not any(path.startswith("workflows/") for path in first)


@pytest.mark.asyncio
async def test_complete_fixture_loads_current_auth_module_page_and_private_data_contract(tmp_path):
    app = write_workspace(tmp_path / "workspace")
    loaded = await AppLoader.load(str(app))
    assert loaded.definition.name == "Reading List"
    assert loaded.failed_module_names == []
    assert len(loaded.modules) == 1
    assert loaded.auth_contract.auth_required is True
    assert loaded.auth_contract.mode == "brokered_oidc"
    assert loaded.page_schemas["books"].route == PAGE_ROUTE
    assert loaded.page_schemas["books"].meta.requiresAuth is True
    collection = loaded.data_entities_by_key["books", "Book"]
    assert (collection["tenancy"], collection["owner_field"]) == ("per_user", "created_by")
    assert loaded.provenance.runtime.revision == SOURCE_SHA


def test_rendered_layers_keep_runtime_ownership_and_closed_mutation_inputs():
    files = materialize()
    for name in ("handler", "service", "repo", "policy", "schemas"):
        ast.parse(files[f"modules/books/backend/{name}.py"])
    assert "ctx.persistence.collection('books', 'books')" in files["modules/books/backend/repo.py"]
    assert "ctx.db" not in "".join(files.values())
    assert "ctx.persistence" not in files["modules/books/backend/handler.py"]
    module = yaml.safe_load(files["modules/books/module.yaml"])
    actions = {action["id"]: action for action in module["actions"]}
    assert set(actions) == {"create_book", "update_book", "list_books", "get_books"}
    for operation in ("create_book", "update_book"):
        schema = actions[operation]["input_schema"]
        assert schema["additionalProperties"] is False
        assert "created_by" not in schema["properties"]
        assert "updated_at" not in schema["properties"]
        assert actions[operation]["api_surface"] is None
    # These are canonical CRUD updates, not a custom approval action. The
    # current contract requires the selected record id; it adds no UI version field.
    assert actions["update_book"]["input_schema"]["required"] == ["book_id"]


def test_policy_uses_declared_runtime_principal_and_rejects_owner_transfer():
    files = materialize()
    namespace = {}
    exec(compile(files["modules/books/backend/policy.py"], "fixture-policy.py", "exec"), namespace)
    context = SimpleNamespace(
        user_id="untrusted-context-user",
        persistence=MongoPersistenceContext(
            app_id=APP_ID, data_contract=json.loads(files["data/contract.json"]),
            principal=PersistencePrincipal("alice"),
        ),
    )
    assert namespace["scope_record"](context, {"title": "Synthetic book"}) == {
        "title": "Synthetic book", "app_id": APP_ID, "created_by": "alice",
    }
    assert namespace["scoped_query"](context, {"book_id": "synthetic"}) == {
        "book_id": "synthetic", "created_by": "alice",
    }
    with pytest.raises(PermissionError, match="owner disagrees"):
        namespace["scope_record"](context, {"title": "Synthetic", "created_by": "bob"})


def test_edit_binding_preserves_selected_record_and_scaffold_login_routes():
    files = materialize()
    page = yaml.safe_load(files["ui/pages/books.yaml"])
    create = page["sections"][1]["config"]
    edit = page["sections"][3]["config"]["children"][0]["config"]
    assert create["submit_action"]["href"] == "/api/modules/books/create_book"
    assert edit["initial_values_key"] == "selected_row"
    assert edit["submit_action"]["payload"]["book_id"] == "{selected_row.book_id}"
    assert edit["submit_action"]["payload"]["title"] == "{form.title}"
    assert edit["submit_action"]["href"] == "/api/modules/books/update_book"
    routes = json.loads(files["ui/route_manifest.json"])["pages"]
    assert {"/login", "/auth/callback"} == {route["path"] for route in routes}
    assert page["route"] == "/books"


def test_workspace_writer_refuses_existing_app(tmp_path):
    app = write_workspace(tmp_path / "workspace")
    original = (app / "app.json").read_bytes()
    with pytest.raises(FileExistsError):
        write_workspace(tmp_path / "workspace")
    assert (app / "app.json").read_bytes() == original


def test_materialized_app_passes_existing_bundle_and_real_host_profile_boundary(tmp_path, monkeypatch):
    app = write_workspace(tmp_path / "workspace")
    files = materialize()
    assert {"env.example", "env.staging.example", "env.production.example"} <= files.keys()
    assert not any(path == ".env" or path.startswith(".env.") for path in files)
    digest = acceptance.bundle_digest(app)
    monkeypatch.setattr(acceptance, "_source_commit", lambda _: SOURCE_SHA)
    profile = {
        "candidate": {"app_id": APP_ID, "revision": "synthetic-current-contract",
                      "source_sha": SOURCE_SHA, "bundle_sha256": digest},
        "routes": [
            {"path": "/books", "component": "SchemaPage", "schema": "books",
             "kind": "declarative", "heading": "Reading List"},
            *[{"path": route["path"], "component": route["component"], "kind": "auth",
               "excluded_reason": "The required signed-in book journey exercises these auth transitions."}
              for route in json.loads(files["ui/route_manifest.json"])["pages"]],
        ],
        "cases": [{"id": "route:/books", "route": "/books", "project": project}
                  for project in ("generated-desktop", "generated-mobile")],
    }
    admitted = acceptance.validate_real_host_profile(profile, app_root=app, repo_root=tmp_path)
    assert admitted.candidate.bundle_sha256 == digest
    assert admitted.routes[0].schema_name == "books"
    # Preserve the gate: an actual environment file may never enter the bundle.
    (app / ".env").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="environment credential"):
        acceptance.bundle_digest(app)


@pytest.mark.asyncio
async def test_owned_system_theme_is_selected_by_the_canonical_host(tmp_path, monkeypatch):
    from mozaiksai.hosts.routers import shell

    app = write_workspace(tmp_path / "workspace")
    expected = json.loads(materialize()["brand/theme_config.json"])
    assert expected["theme"]["font"] == expected["theme"]["font_heading"] == "system"
    assert expected["theme"]["font_logo"] == "system"
    assert all(font["family"] == "system-ui" for font in expected["fonts"].values())
    assert "http" not in json.dumps(expected)
    monkeypatch.setattr(shell, "resolve_active_app_root", lambda: app)
    monkeypatch.setattr(shell, "_resolve_default_brand_root", lambda: tmp_path / "unused-factory-brand")
    assert shell._resolve_theme_config_path() == app / "brand/theme_config.json"
    assert await shell.get_theme_config() == expected
