"""Offline checks for the Factory's non-dispatching browser observer."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zipfile import ZipFile

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import browser_validation as check
from mozaiksai.core.semantics.archive import archive_digest

IMAGE = "sha256:" + "b" * 64
PAGE = "ui/pages/items.yaml"
CONTEXT = {
    "app_id": "factory", "user_id": "owner",
    "run_build_binding": {
        "target_app_id": "catalog", "build_id": "build_1", "build_registry_id": "registry_1", "phase": "genesis",
    },
}


def _files(payload):
    action = {"label": "Add", "action_type": "submit", "href": "/api/modules/items/add",
              "payload": {"title": "{form.title}", **payload}}
    field = {"name": "title", "type": "text", "label": "Title"}
    section = {"id": "entry", "primitive": "Form", "config": {"fields": [field], "submit_action": action}}
    schema = {"properties": {"title": {}, "state": {}}, "required": ["title", "state"], "additionalProperties": False}
    return {
        "app.json": '{"authRequired":false}',
        PAGE: yaml.safe_dump({
            "schema_version": "mozaiks.app_page.v1", "name": "items", "route": "/list", "title": "Items",
            "page_type": "record_list", "layout": "full-width", "sections": [section], "meta": {"requiresAuth": False},
        }),
        "modules/items/module.yaml": yaml.safe_dump({
            "module": {"id": "items"}, "actions": [{"id": "add", "input_schema": schema}],
        }),
    }


@pytest.fixture
def previews(monkeypatch):
    async def create(*, archive_bytes, archive_sha256, image_id, **identity):
        assert identity["user_id"] == "owner" and identity["app_id"] == "factory"
        assert identity["build_registry_id"] == "registry_1" and identity["target_app_id"] == "catalog"
        assert archive_sha256 == archive_digest(archive_bytes)
        return SimpleNamespace(
            **identity, status="running", sealed_archive_sha256=archive_sha256, sealed_image_id=image_id,
            provider="docker", preview_url=None, session_id="a" * 64, sandbox_id="sandbox",
        )

    manager = SimpleNamespace(create_sealed_candidate=AsyncMock(side_effect=create), stop=AsyncMock())
    monkeypatch.setattr(check, "get_artifact_preview_sessions", lambda: manager)
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload", "sent", "expected"), [
    ({"state": "{form.unknown}"}, {}, "omits required action input 'state'"),
    ({"state": "open", "extra": "test"}, {"state": "open", "extra": "test"}, "undeclared action input 'extra'"),
    ({"state": "open"}, {"state": "open"}, None),
])
async def test_intercept_observes_binding_without_dispatch(payload, sent, expected):
    files = _files(payload)
    form, = check._forms(files)
    page = MagicMock(url=check._ORIGIN + "/list")
    page.goto = AsyncMock()
    page.locator.return_value.fill = AsyncMock()
    response = asyncio.get_running_loop().create_future()
    response.set_result(SimpleNamespace(json=AsyncMock(return_value=yaml.safe_load(files[PAGE]))))
    page.expect_response.return_value.__aenter__.return_value = SimpleNamespace(value=response)
    context = SimpleNamespace(route=AsyncMock(), new_page=AsyncMock(return_value=page), close=AsyncMock())
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context))

    async def click():
        marker = page.locator.return_value.fill.await_args.args[0]
        intercept = context.route.await_args.args[1]
        for url in ("https://outside.invalid/", check._ORIGIN + form.href):
            request = SimpleNamespace(method="POST", url=url, post_data_buffer=json.dumps({"title": marker, **sent}).encode())
            route = SimpleNamespace(request=request, abort=AsyncMock(), continue_=AsyncMock())
            await intercept(route)
            route.abort.assert_awaited_once()
            route.continue_.assert_not_awaited()

    page.locator.return_value.click = AsyncMock(side_effect=click)
    issue = await check._submit(browser, form)
    assert (expected in issue) if expected else issue is None
    context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_exact_public_candidate_and_no_source_mutation(previews, monkeypatch):
    files = {**_files({"state": "open"}), ".env": "private", "Dockerfile": "unused", "brand/logo.png": b"image"}
    monkeypatch.setattr(check, "_observe", AsyncMock(return_value={"status": "passed", "checks": 1}))
    result = await check.check_generated_ui(files=files, image_id=IMAGE, context_variables=CONTEXT)
    assert result["status"] == "passed" and result["build_id"] == "build_1"
    snapshot = previews.create_sealed_candidate.await_args.kwargs["archive_bytes"]
    assert result["archive_sha256"] == archive_digest(snapshot)
    with ZipFile(io.BytesIO(snapshot)) as archive:
        assert json.loads(archive.read("app/app.json"))["appId"] == "catalog"
        assert archive.read("app/" + PAGE) == files[PAGE].encode()
        assert archive.read("app/brand/logo.png") == b"image"
        assert not any(".env" in name or "Dockerfile" in name for name in archive.namelist())
    assert "appId" not in files["app.json"]
    previews.stop.assert_awaited_once_with("sandbox")


@pytest.mark.asyncio
@pytest.mark.parametrize(("manifest", "expected"), [
    ({"authRequired": True}, "not_applicable"),
    ({"authRequired": False, "appId": "foreign"}, "unverified"),
])
async def test_unsupported_and_foreign_apps_cannot_start_preview(previews, manifest, expected):
    files = {**_files({}), "app.json": json.dumps(manifest)}
    result = await check.check_generated_ui(files=files, image_id=IMAGE, context_variables=CONTEXT)
    assert result["status"] == expected and "file" not in result
    previews.create_sealed_candidate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("secret"), asyncio.CancelledError()])
async def test_interruption_always_tears_down(previews, monkeypatch, error):
    monkeypatch.setattr(check, "_observe", AsyncMock(side_effect=error))
    run = check.check_generated_ui(files=_files({}), image_id=IMAGE, context_variables=CONTEXT)
    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        result = await run
        assert result["status"] == "unverified" and "file" not in result and "secret" not in str(result)
    previews.stop.assert_awaited_once_with("sandbox")


@pytest.mark.asyncio
async def test_bad_cleanup_invalidates_browser_evidence(previews, monkeypatch):
    monkeypatch.setattr(check, "_observe", AsyncMock(return_value={"status": "failed", "file": PAGE, "checks": 1}))
    previews.stop.side_effect = RuntimeError("secret")
    result = await check.check_generated_ui(files=_files({}), image_id=IMAGE, context_variables=CONTEXT)
    assert result["status"] == "unverified" and "file" not in result


def test_inconsistent_browser_and_page_never_blame_task():
    form, = check._forms(_files({"state": "open"}))
    with pytest.raises(ValueError, match="no proven page defect"):
        check._defect(form, {"title": "x"})


def test_binding_uses_normalized_action_and_ignores_role_gated_forms():
    files = _files({"state": "open"})
    document = yaml.safe_load(files[PAGE])
    section = document["sections"][0]
    action = section["config"]["submit_action"]
    action["payload"] = [{"key": k, "value": v} for k, v in action["payload"].items()]
    form, = check._forms({**files, PAGE: yaml.safe_dump(document)})
    assert form.payload == {"title": "{form.title}", "state": "open"}
    document.pop("meta")
    assert not list(check._forms({**files, PAGE: yaml.safe_dump(document)}))
    document["meta"] = {"requiresAuth": False}
    section["roles"] = ["admin"]
    assert not list(check._forms({**files, PAGE: yaml.safe_dump(document)}))
