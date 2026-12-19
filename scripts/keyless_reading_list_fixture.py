"""Curated, provider-free Reading List app built from current contract materializers.

This is synthetic acceptance input, not a Factory/AG2 generation result.
All runtime/deployment/provenance bytes are fixed before the caller hashes them.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.deployment_contract import (
    generate_deployment_artifacts,
)
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
)
from mozaiksai.source_revision import runtime_requirement

SOURCE_SHA = "0a80b92e47e61f016e6d44197956f17944bed5f9"
APP_ID = "reading-list-keyless"
MODULE_ID = "books"
BUILD_TIMESTAMP = "2026-12-19T00:00:00+00:00"
PAGE_ROUTE = "/books"
PAGE_TITLE = "Reading List"
ENDPOINT = "/api/modules/books/"


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def data_contract() -> dict[str, Any]:
    return {
        "version": "1",
        "app_id": APP_ID,
        "surfaces": [{
            "surface_id": MODULE_ID, "surface_kind": "module",
            "collections": [{
                "name": "books", "entity": "Book", "scope": "app",
                "tenancy": "per_user", "owner_field": "created_by",
                "ownership": {"surface_id": MODULE_ID, "surface_kind": "module"},
                "fields": [
                    {"name": "book_id", "type": "string", "required": True},
                    {"name": "title", "type": "string", "required": True},
                    {"name": "notes", "type": "string", "required": False},
                    {"name": "created_by", "type": "string", "required": True},
                    {"name": "created_at", "type": "datetime", "required": True},
                    {"name": "updated_at", "type": "datetime", "required": True},
                ],
                "search_fields": ["title", "notes"], "search_by": "book_id",
                "indexes": [{"keys": [{"field": "book_id", "order": 1}], "unique": True}],
                "lifecycle": {
                    "write_mode": "module_action", "migration_policy": "additive_only",
                    "module_writes": [
                        {"operation": "create", "fields": ["title", "notes"]},
                        {"operation": "update", "fields": ["title", "notes"]},
                    ],
                },
            }],
        }],
    }


def _page() -> dict[str, Any]:
    fields = [
        {"name": "title", "type": "text", "label": "Title", "required": True},
        {"name": "notes", "type": "textarea", "label": "Notes", "required": False},
    ]
    return {
        "schema_version": "mozaiks.app_page.v1", "name": "books", "route": PAGE_ROUTE,
        "title": PAGE_TITLE, "page_type": "record_list", "shell_mode": "workspace",
        "layout": "full-width", "meta": {"requiresAuth": True},
        "navigation": {"id": "books", "label": "Books", "scope": "global", "order": 1, "visible": True},
        "sections": [
            {"id": "heading", "primitive": "PageHeader", "config": {"title": PAGE_TITLE}},
            {"id": "add-book", "primitive": "Form", "config": {
                "fields": fields, "submit_label": "Add book",
                "submit_action": {
                    "id": "create-book", "label": "Add book", "action_type": "submit",
                    "href": ENDPOINT + "create_book",
                    "payload": {"title": "{form.title}", "notes": "{form.notes}"},
                },
            }},
            {"id": "book-list", "primitive": "DataTable", "event_triggers": ["ui.datatable.refresh"],
             "config": {
                 "api_endpoint": ENDPOINT + "list_books", "data_key": "items", "total_key": "total",
                 "pagination": True, "pagination_mode": "server", "page_size": 10,
                 "search": True, "search_keys": ["title", "notes"], "selection": "single",
                 "columns": [{"key": "title", "label": "Title"}, {"key": "notes", "label": "Notes"}],
                 "actions": [{
                     "id": "edit-book", "label": "Edit book", "action_type": "event",
                     "event_type": "ui.modal.open", "requires_selection": True,
                     "payload": {"modal_id": "edit-book-modal"},
                 }],
             }},
            {"id": "edit-book-modal", "primitive": "Modal", "config": {
                "title": "Edit book", "children": [{
                    "id": "edit-book", "primitive": "Form", "config": {
                        "initial_values_key": "selected_row", "fields": fields,
                        "submit_label": "Save book",
                        "submit_action": {
                            "id": "update-book", "label": "Save book", "action_type": "submit",
                            "href": ENDPOINT + "update_book", "closes_modal": True,
                            "payload": {
                                "book_id": "{selected_row.book_id}",
                                "title": "{form.title}", "notes": "{form.notes}",
                            },
                        },
                    },
                }],
            }},
        ],
    }


def materialize() -> dict[str, str]:
    """Return deterministic app-root files with the public runtime pin included."""
    contract = data_contract()
    backend = [f"modules/{MODULE_ID}/backend/{name}.py" for name in ("handler", "service", "repo")]
    plan = {
        "auth_mode": "brokered_oidc",
        "capability_packs": [{
            "capability_pack_id": MODULE_ID, "capability_source": "generated_module",
            "primary_entities": ["Book"],
        }],
        "build_tasks": [{"task_id": "books-services", "task_type": "business_services", "owned_paths": backend}],
    }
    base = {
        "app.json": _json({
            "appId": APP_ID, "appName": PAGE_TITLE, "version": "1.0.0",
            "description": "Synthetic private reading list acceptance fixture.",
            "authRequired": True, "startup": {"landing_spot": PAGE_ROUTE},
        }),
        "data/contract.json": _json(contract),
        # Curated keyless input owns its typography rather than inheriting
        # the platform brand. This does not repair product font resolution.
        "brand/theme_config.json": _json({
            "identity": {"name": PAGE_TITLE},
            "theme": {"primary": "blue", "appearance": "light", "font": "system",
                      "font_heading": "system", "font_logo": "system"},
            "fonts": {role: {"family": "system-ui", "fallbacks": "sans-serif"}
                      for role in ("body", "heading", "logo")},
        }),
        "modules/books/module.yaml": yaml.safe_dump({
            "schema_version": "mozaiks.module.v1",
            "module": {
                "id": MODULE_ID, "handler": "backend.handler:BooksModule",
                "visibility": "private", "user_data_scope": True,
            },
            "actions": [],
        }, sort_keys=False),
        "ui/pages/books.yaml": yaml.safe_dump(_page(), sort_keys=False),
        # Declarative page schemas own their routes; this manifest owns the
        # auth routes added by the current auth scaffold below.
        "ui/route_manifest.json": _json({"pages": []}),
    }
    files = {item["filename"]: item["content"] for item in _merge_code_files(
        [{"code_files": [{"filename": path, "content": text} for path, text in base.items()]}],
        build_timestamp=BUILD_TIMESTAMP, app_build_plan=plan, data_contract=contract,
    )}
    deployment = generate_deployment_artifacts(
        app_id=APP_ID, include_dockerfiles=True, include_workflow=False,
        include_readiness_workflow=False, include_compose=True,
        auth_required=True, auth_provider="jwt",
    )
    if deployment["deploy_target_spec_errors"] or deployment["bundle_errors"]:
        raise ValueError("The current deployment contract rejected the synthetic fixture")
    # Acceptance admits no .env or .env.* files, including placeholder
    # templates. Repackage only these template filenames before admission;
    # keep renderer bytes and deployment metadata unchanged. The runner must
    # supply its isolated runtime environment, never seed a runtime .env.
    files.update({
        path.removeprefix(".") if path.startswith(".env.") else path: content
        for path, content in deployment["artifacts"].items()
    })
    files["requirements.txt"] = runtime_requirement(SOURCE_SHA) + "\n"
    provenance = build_default_app_provenance(
        app_kind="hand_authored", created_mode="manual", mozaiks_ref="git:" + SOURCE_SHA,
        timestamp=BUILD_TIMESTAMP,
        notes=["Curated synthetic acceptance input; no Factory generation or AG2/provider call.",
               "No historical Reading List handler or personal records are included.",
               "Deployment example templates are packaged as env.*.example before admission; "
               "canonical renderer contents and metadata are preserved. No runtime .env is seeded."],
    )
    provenance.runtime = AppProvenanceRuntime(revision=SOURCE_SHA, source="pinned")
    files["provenance.yaml"] = dump_app_provenance_yaml(provenance)
    return dict(sorted(files.items()))


def write_workspace(workspace: Path) -> Path:
    """Write one new workspace/app; refuse to replace any existing app directory."""
    root = Path(workspace).resolve() / "app"
    root.mkdir(parents=True, exist_ok=False)
    for relative, content in materialize().items():
        target = root / relative
        if not target.resolve().is_relative_to(root):
            raise ValueError("Fixture path escaped the app root")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root
