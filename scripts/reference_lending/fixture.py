"""Deterministic #1198 rehearsal fixture. No model, generated build or deployment receipt."""

from __future__ import annotations

import json

import yaml

from factory_app.workflows.AppGenerator.tools.module_api_template import get_module_api_template
from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import materialize_auth_scaffold
from mozaiksai.core.runtime.persistence.collection_writes import approved_write_request
from mozaiksai.core.workflow.generator_support.code_files import (
    extract_code_file_map_from_payload,
    materialize_data_contract,
)

APP_ID = "reference-lending"
_REQUEST = ("tool_id", "requested_start_date", "requested_duration_days", "reason")
_FIELDS = ("borrow_request_id", "requester_user_id", *_REQUEST, "status", "created_at", "updated_at")
_ROLES = {
    "member": ["list_borrow_requests", "get_borrow_requests", "create_borrow_request"],
    "coordinator": ["list_borrow_requests", "get_borrow_requests", "approve_borrow_request"],
}


def _schema(*keys: str) -> dict:
    return {
        "type": "object", "additionalProperties": False, "required": list(keys),
        "properties": {key: {"type": "integer" if key == "requested_duration_days" else "string"} for key in keys},
    }


def _collection() -> dict:
    fields = _schema(*_FIELDS)["properties"]
    fields["created_at"] = fields["updated_at"] = {"type": "datetime"}
    fields["status"].update(default='"pending"', enum=["pending", "approved"])
    fields["requester_user_id"]["default"] = "server-assigned"
    return {
        "name": "borrow_requests", "entity": "BorrowRequest", "tenancy": "app_wide", "scope": "app", "owner_field": None,
        "ownership": {"surface_id": "borrowing", "surface_kind": "module"},
        "fields": [{"name": key, **field, "required": True} for key, field in fields.items()],
        "indexes": [{"keys": [{"field": "borrow_request_id", "order": 1}], "unique": True}],
        "search_by": "borrow_request_id",
        "lifecycle": {"write_mode": "module_action", "migration_policy": "additive_only",
                      "module_writes": [{"operation": "create", "fields": list(_REQUEST)}]},
    }


def _module(collection: dict) -> str:
    def action(name, params, result):
        return {"id": name, "handler_method": name, "description": name.replace("_", " ").capitalize(),
                "input_schema": params, "output_schema": result, "permissions": [f"borrow_requests.{name}"]}

    listing = _schema("items", "can_approve")
    listing["properties"] = {"items": {"type": "array", "items": _schema(*_FIELDS)}, "can_approve": {"type": "boolean"}}
    return yaml.safe_dump({
        "schema_version": "mozaiks.module.v1",
        "module": {"id": "borrowing", "handler": "backend.handler:BorrowingHandler"},
        "permissions": [{"id": f"borrow_requests.{name}", "description": name.replace("_", " ").capitalize()}
                        for name in sorted({item for actions in _ROLES.values() for item in actions})],
        "actions": [
            action("create_borrow_request", approved_write_request(collection, "create"), _schema(*_FIELDS)),
            action("list_borrow_requests", _schema(), listing),
            action("get_borrow_requests", _schema("borrow_request_id"), _schema(*_FIELDS)),
            action("approve_borrow_request", _schema("borrow_request_id", "expected_updated_at"), _schema(*_FIELDS)),
        ],
    }, sort_keys=False)


_HANDLER = """from . import service


class BorrowingHandler:
    async def create_borrow_request(self, ctx, **params):
        return await service.create(ctx, **params)

    async def list_borrow_requests(self, ctx):
        return await service.list_requests(ctx)

    async def get_borrow_requests(self, ctx, borrow_request_id):
        return await service.get(ctx, borrow_request_id)

    async def approve_borrow_request(self, ctx, borrow_request_id):
        return await service.approve(ctx, borrow_request_id)
"""

_SERVICE = """from datetime import UTC, date, datetime
from uuid import uuid4
from mozaiksai.core.runtime import ModuleInputValidationError, ModuleRecordNotFoundError
from . import policy, repo, schemas


async def create(ctx, tool_id, requested_start_date, requested_duration_days, reason):
    try:
        start = date.fromisoformat(requested_start_date)
    except ValueError:
        raise ModuleInputValidationError("Choose a valid start date.") from None
    if (tool_id != "tool-1" or start.isoformat() != requested_start_date or not reason.strip()
            or not 1 <= requested_duration_days <= 14):
        raise ModuleInputValidationError("Choose the catalogue tool, a reason and 1 to 14 days.")
    now = datetime.now(UTC)
    stamp = now.replace(microsecond=now.microsecond // 1000 * 1000)
    request = dict(borrow_request_id=str(uuid4()), requester_user_id=ctx.user_id, tool_id=tool_id,
                   requested_start_date=requested_start_date, requested_duration_days=requested_duration_days,
                   reason=reason, status="pending", created_at=stamp, updated_at=stamp)
    await repo.insert(ctx, request)
    return schemas.present(request)


async def list_requests(ctx):
    rows = await repo.visible(ctx)
    return {"items": [schemas.present(row) for row in rows], "can_approve": policy.can_approve(ctx)}


async def get(ctx, request_id):
    row = await repo.get(ctx, request_id)
    if row is None:
        raise ModuleRecordNotFoundError("Request unavailable.")
    return schemas.present(row)


async def approve(ctx, request_id):
    # ModuleExecutor binds expected_updated_at atomically and advances the version.
    await repo.approve(ctx, request_id)
    return await get(ctx, request_id)
"""

_REPO = """from . import policy


def requests(ctx):
    return ctx.persistence.collection("borrowing", "borrow_requests")


async def insert(ctx, record):
    await requests(ctx).insert_one(record)


async def visible(ctx):
    return await requests(ctx).find_many(policy.visible(ctx), sort=[("created_at", -1)])


async def get(ctx, request_id):
    return await requests(ctx).find_one({**policy.visible(ctx), "borrow_request_id": request_id})


async def approve(ctx, request_id):
    await requests(ctx).update_one({"borrow_request_id": request_id, "status": "pending"},
                                   {"$set": {"status": "approved"}})
"""

_POLICY = """def can_approve(ctx):
    return "borrow_requests.approve_borrow_request" in (ctx.permissions or ())


def visible(ctx):
    return {} if can_approve(ctx) else {"requester_user_id": ctx.user_id}
"""

_PAGE = """import React, { useEffect, useState } from 'react';
import { PageFrame } from '@mozaiks/chat-ui';
import { moduleAction } from '../../lib/moduleApi.js';

export default function Library() {
  const [list, setList] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function load() {
    setList(await moduleAction('borrowing', 'list_borrow_requests', {}));
  }
  useEffect(() => { load().catch(() => setError('Cannot load requests. Reload to try again.')); }, []);

  async function change(action) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await action();
      await load();
    } catch {
      setError('Cannot confirm the change. Reload before trying again.');
    } finally {
      setBusy(false);
    }
  }
  function request(event) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    return change(() => moduleAction('borrowing', 'create_borrow_request', {
      tool_id: 'tool-1', requested_start_date: form.get('start'),
      requested_duration_days: Number(form.get('days')), reason: form.get('reason')
    }));
  }
  function approve(row) {
    return change(() => moduleAction('borrowing', 'approve_borrow_request', {
      borrow_request_id: row.borrow_request_id, expected_updated_at: row.updated_at
    }));
  }

  return <PageFrame name="library" layout="full-width">
    <section className="flex flex-col gap-4 text-foreground">
      <h1>Tool library</h1>
      <h2>Cordless drill</h2>
      {error && <p role="alert">{error}</p>}
      {list && !list.can_approve && <form className="flex flex-col gap-3" onSubmit={request}>
        <label>Start date <input required type="date" name="start" /></label>
        <label>Days <input required type="number" min="1" max="14" name="days" defaultValue="2" /></label>
        <label>Reason <input required name="reason" /></label>
        <button type="submit" disabled={busy}>Request tool</button>
      </form>}
      {list?.items.map(row => <article key={row.borrow_request_id} data-testid="request-row"
        data-request-id={row.borrow_request_id} data-version={row.updated_at}>
        <p>Cordless drill · {row.requested_start_date} · {row.requested_duration_days} days</p>
        <p>{row.reason}</p>
        <span data-testid="request-status">{row.status}</span>
        {list.can_approve && row.status === 'pending' &&
          <button disabled={busy} onClick={() => approve(row)}>Approve request</button>}
      </article>)}
    </section>
  </PageFrame>;
}
"""


def build_fixture() -> dict[str, str]:
    """Return app-root files with one fixed catalogue item and no prewritten requests."""
    collection = _collection()
    contract = {"version": "1", "app_id": APP_ID, "surfaces": [
        {"surface_id": "borrowing", "surface_kind": "module", "collections": [collection]},
    ]}
    files = extract_code_file_map_from_payload({
        "manifest": None, "pages": [],
        "custom_route_bundle": {
            "route_manifest": [{"id": "library", "path": "/library", "component": "LibraryPage",
                                "label": "Library", "requiresAuth": True, "order": 1}],
            "page_files": [{"path": "ui/pages/custom/library.jsx", "route_id": "library",
                            "component_name": "Library", "registry_key": "LibraryPage",
                            "purpose": "Borrow a tool and review requests.", "content": _PAGE}],
        },
    })
    files.update({
        "app.json": json.dumps({"appId": APP_ID, "appName": "Tool library", "authRequired": True,
                                "startup": {"landing_spot": "/library"}, "admins": []}),
        "ui/lib/moduleApi.js": get_module_api_template(),
        "modules/borrowing/module.yaml": _module(collection),
        "modules/borrowing/backend/__init__.py": "",
        "modules/borrowing/backend/handler.py": _HANDLER,
        "modules/borrowing/backend/service.py": _SERVICE,
        "modules/borrowing/backend/policy.py": _POLICY,
        "modules/borrowing/backend/repo.py": _REPO,
        "modules/borrowing/backend/schemas.py": (
            f"FIELDS = {_FIELDS!r}\n\n\ndef present(row):\n    return {{key: row[key] for key in FIELDS}}\n"
        ),
    })
    files = materialize_data_contract(files, data_contract=contract)
    files.update(materialize_auth_scaffold(
        files, data_contract=contract,
        design_surface_map={"surfaces": [{"surface_id": "borrowing", "surface_kind": "module",
                                         "owner": "app", "owned_mutations": ["approve_borrow_request"]}]},
        access_policy={
            "roles": [{"role_id": role, "label": role.title(), "description": role.title()} for role in _ROLES],
            "grants": [{"role_id": role, "collection": "borrow_requests", "actions": actions}
                       for role, actions in _ROLES.items()],
        },
    ))
    return files
