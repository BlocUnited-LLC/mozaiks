"""Witness public schema Form payloads without executing the generated action."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import yaml

from factory_app.workflows._shared.platform.build_target import require_build_binding
from mozaiksai.core.runtime.app.page_schema import AppPageSchema
from mozaiksai.core.runtime.app.paths import app_bundle_workspace_path
from mozaiksai.core.sandbox.journey_browser import chromium_options
from mozaiksai.core.sandbox.journey_preview import PreviewChannel
from mozaiksai.core.sandbox.preview_sessions import get_artifact_preview_sessions
from mozaiksai.core.semantics.archive import (
    ArchiveEntry,
    archive_digest,
    build_deterministic_archive,
)

_ORIGIN = "http://127.0.0.1:3000"
_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True)
class _Form:
    file: str
    name: str
    route: str
    section: str
    href: str
    fields: tuple[str, ...]
    payload: dict[str, Any]
    required: tuple[str, ...]
    allowed: frozenset[str] | None


def public_preview_page(page: AppPageSchema) -> bool:
    return bool(
        not page.roles and re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]*", page.route)
        and page.meta and page.meta.requiresAuth is False and not page.meta.requiresRole and not page.meta.routeAuth
    )


def _forms(files: dict[str, str | bytes]):
    for path in sorted(files):
        match = re.fullmatch(r"ui/pages/([A-Za-z0-9_-]+)\.ya?ml", path)
        if not match:
            continue
        page = AppPageSchema.model_validate(yaml.safe_load(files[path]))
        if page.name != match[1] or not public_preview_page(page):
            continue
        for section in page.sections:
            if section.primitive != "Form" or section.roles or not _NAME.fullmatch(section.id):
                continue
            config = section.config
            action = config.get("submit_action") or {}
            target = re.fullmatch(r"/api/modules/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)", action.get("href") or "")
            payload = action.get("payload")
            if (not target or action.get("action_type") != "submit" or not isinstance(payload, dict)
                    or config.get("disabled") or config.get("initial_values_key") or action.get("requires_selection")):
                continue
            fields = tuple(field["name"] for field in config["fields"]
                           if field.get("type", "text") in ("text", "textarea") and _NAME.fullmatch(field["name"]))
            if len(fields) != len(config["fields"]) or not any(f"{{form.{f}}}" in payload.values() for f in fields):
                continue
            module = yaml.safe_load(files[f"modules/{target[1]}/module.yaml"])
            if module["module"]["id"] != target[1]:
                raise ValueError("Module identity mismatch")
            declared, = (item for item in module["actions"] if item["id"] == target[2])
            schema = declared.get("input_schema") or {}
            required = schema.get("required") or []
            if (declared.get("api_surface") in ("internal", "admin_internal") or declared.get("permissions")
                    or not isinstance(required, list) or not all(_NAME.fullmatch(k) for k in required)):
                continue
            allowed = None
            if schema.get("additionalProperties") is False and not schema.get("patternProperties"):
                allowed = frozenset(schema.get("properties") or {})
            if required or allowed is not None:
                yield _Form(path, page.name, page.route, section.id, action["href"], fields, payload, tuple(required), allowed)


def _defect(form: _Form, body: dict[str, Any]) -> str | None:
    for key in form.required:
        if key in body:
            continue
        # Browser evidence alone cannot assign a missing value to the page.
        token = re.fullmatch(r"\{form\.([A-Za-z0-9_-]+)\}", str(form.payload.get(key)))
        if key not in form.payload or (token and token[1] not in form.fields):
            return f"Form submit payload omits required action input '{key}'."
        raise ValueError("Missing key has no proven page defect")
    if form.allowed is not None:
        for key in sorted(body.keys() - form.allowed):
            if key not in form.payload or not _NAME.fullmatch(key):
                raise ValueError("Unexpected input has no proven page defect")
            return f"Form submit payload includes undeclared action input '{key}'."
    return None


async def _submit(browser: Any, form: _Form) -> str | None:
    marker = secrets.token_hex(12)
    submitted = asyncio.get_running_loop().create_future()

    async def intercept(route):
        request = route.request
        if request.method == "GET" and request.url.startswith(_ORIGIN + "/"):
            await route.continue_()
            return
        await route.abort()
        if request.method == "POST" and request.url == _ORIGIN + form.href and not submitted.done():
            data = request.post_data_buffer
            if data and len(data) <= 65536 and marker.encode() in data:
                submitted.set_result(data)

    context = await browser.new_context(service_workers="block", accept_downloads=False)
    try:
        await context.route("**/*", intercept)
        page = await context.new_page()
        async with page.expect_response(_ORIGIN + "/api/pages/" + form.name, timeout=45000) as response:
            await page.goto(_ORIGIN + form.route, wait_until="domcontentloaded")
        schema = await (await response.value).json()
        section, = (s for s in schema["sections"] if s["id"] == form.section)
        action = section["config"]["submit_action"]
        if (page.url != _ORIGIN + form.route or schema["name"] != form.name or schema["route"] != form.route
                or section["primitive"] != "Form" or action["href"] != form.href or action["payload"] != form.payload):
            raise ValueError("Rendered page does not match the candidate")
        for field in form.fields:
            await page.locator(f'[id="{form.section}-{field}"]').fill(marker)
        await page.locator(f'form:has([id="{form.section}-{form.fields[0]}"]) button[type="submit"]').click()
        body = json.loads(await asyncio.wait_for(submitted, 5))
        if not isinstance(body, dict) or not any(
            body.get(key) == marker and token in (f"{{form.{f}}}" for f in form.fields)
            for key, token in form.payload.items()
        ):
            raise ValueError("Unrelated request")
        return _defect(form, body)
    finally:
        await context.close()


@asynccontextmanager
async def preview_browser(session_id: str) -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    # Browser-only bridge to the offline container. No model, OIDC or general proxy.
    channel = PreviewChannel(session_id, 0)
    channel.origin_port = 3000
    try:
        channel.server = await asyncio.start_server(channel.serve_browser, "127.0.0.1", 0)
        proxy = f"socks5://127.0.0.1:{channel.server.sockets[0].getsockname()[1]}"
        with tempfile.TemporaryDirectory() as home:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(chromium_sandbox=True, **chromium_options(proxy, profile_home=home))
                try:
                    yield browser
                finally:
                    await browser.close()
    finally:
        await channel.close()


@asynccontextmanager
async def journey_context(instance: Any) -> AsyncIterator[Any]:
    """Apply the same isolation policy to each actor, including observer pages."""
    async def restrict(route):
        if route.request.url.startswith(_ORIGIN + "/") and route.request.method in ("GET", "POST"):
            await route.continue_()
        else:
            await route.abort()

    context = await instance.new_context(service_workers="block", accept_downloads=False)
    try:
        await context.route("**/*", restrict)
        yield context
    finally:
        await context.close()


async def _observe(session_id: str, forms: list[_Form]) -> dict[str, Any]:
    async with preview_browser(session_id) as browser:
        for count, form in enumerate(forms, 1):
            issue = await _submit(browser, form)
            if issue:
                return {"status": "failed", "checks": count, "file": form.file, "message": issue}
        return {"status": "passed", "checks": len(forms)}


def preview_archive(files: dict[str, str | bytes]) -> bytes:
    return build_deterministic_archive(
        ArchiveEntry(path=destination, content=value.encode() if isinstance(value, str) else value)
        for path, value in files.items()
        if not any(part.lower().startswith(".env") for part in path.split("/"))
        and ((destination := app_bundle_workspace_path(path)).startswith(("app/", "workflows/"))
             or destination == "requirements.txt")
    )


@asynccontextmanager
async def sealed_preview(
    data: bytes, image_id: str, context_variables: Any, *, validation_key: str | None = None,
) -> AsyncIterator[str]:
    binding = require_build_binding(context_variables)
    identity = dict(
        artifact_id=f"check_{secrets.token_hex(16)}", app_id=context_variables.get("app_id"),
        user_id=context_variables.get("user_id"), target_app_id=binding.target_app_id,
        build_registry_id=binding.build_registry_id,
    )
    manager = get_artifact_preview_sessions()
    digest = archive_digest(data)
    state = await manager.create_sealed_candidate(
        **identity, archive_bytes=data, archive_sha256=digest, image_id=image_id, validation_key=validation_key,
    )
    if any(getattr(state, key) != value for key, value in identity.items()):
        raise ValueError("Preview ownership mismatch")
    try:
        if (state.status != "running" or state.provider != "docker" or state.preview_url is not None
                or state.sealed_archive_sha256 != digest or state.sealed_image_id != image_id
                or not state.session_id or not re.fullmatch("[a-f0-9]{64}", state.session_id)):
            raise ValueError("Unverified candidate preview")
        yield state.session_id
    finally:
        await manager.stop(state.sandbox_id)


def bind_preview_target(files: dict[str, str | bytes], target_app_id: str) -> dict[str, str | bytes]:
    manifest = json.loads(files["app.json"])
    if "appId" not in manifest:
        # generate_and_download injects this server-owned value at export.
        manifest["appId"] = target_app_id
        return {**files, "app.json": json.dumps(manifest, indent=2) + "\n"}
    if manifest["appId"] != target_app_id:
        raise ValueError("Candidate target mismatch")
    return files


async def check_generated_ui(
    *, files: dict[str, str | bytes], image_id: str, context_variables: Any,
) -> dict[str, Any]:
    """Only the caller's already validated, server-bound candidate is eligible."""
    try:
        manifest = json.loads(files["app.json"])
        if manifest.get("authRequired") is not False or not (forms := list(_forms(files))):
            return {"status": "not_applicable", "checks": 0}
        binding = require_build_binding(context_variables)
        data = preview_archive(bind_preview_target(files, binding.target_app_id))
        async with sealed_preview(data, image_id, context_variables) as session_id:
            async with asyncio.timeout(90):
                result = await _observe(session_id, forms)
            return {**result, "build_id": binding.build_id, "archive_sha256": archive_digest(data)}
    except Exception:
        # A runner failure, unsupported host or incomplete teardown cannot authorize a retry.
        return {"status": "unverified", "checks": 0, "message": "Browser validation could not verify the candidate."}
