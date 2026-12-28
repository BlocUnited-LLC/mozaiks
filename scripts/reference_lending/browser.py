"""Two-role signed-in witness for the disposable #1198 rehearsal fixture.

Run python -m scripts.reference_lending.browser --sandbox-id ID --issuer URL
--evidence-dir NEW_DIR with a private stdin JSON pipe. Both member and
coordinator need username and password. The caller binds sandbox to artifact.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_MODULE = "/api/modules/borrowing/"
_CREATE = "create_borrow_request"
_APPROVE = "approve_borrow_request"
_LIST = "list_borrow_requests"


@dataclass(frozen=True, repr=False)
class Login:
    username: str
    password: str


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def row_sha256(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _check_oidc(url: str, issuer: str, base: str, sandbox_id: str) -> None:
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    expected = {
        "client_id": "mozaiks-preview-" + sandbox_id,
        "redirect_uri": base + "/auth/callback",
        "response_type": "code",
        "code_challenge_method": "S256",
    }
    _require(
        url.partition("?")[0] == issuer + "/protocol/openid-connect/auth"
        and all(query.get(key) == [value] for key, value in expected.items())
        and all(len(query.get(key, [])) == 1 and query[key][0] for key in ("state", "nonce", "code_challenge")),
        "Preview sign-in did not match the expected client and callback",
    )


def _check_denial(status: int, body: dict) -> None:
    detail = body.get("detail")
    _require(status == 403 and isinstance(detail, dict)
             and detail.get("error_code") == "PERMISSION_DENIED"
             and detail.get("module") == "borrowing" and detail.get("action") == _APPROVE,
             "Expected an explicit member approval denial")


def _check_created(record: dict, params: dict, member_id: str) -> None:
    key = record.get("borrow_request_id")
    _require(isinstance(key, str) and bool(re.fullmatch(r"[\w-]{1,128}", key))
             and record.get("requester_user_id") == member_id
             and record.get("status") == "pending"
             and all(record.get(field) == value for field, value in params.items())
             and datetime.fromisoformat(record["updated_at"]).tzinfo is not None,
             "Request did not retain the signed-in member, dates, tool or version")


def _check_approved(before: dict, after: dict) -> None:
    _require(after == {**before, "status": "approved", "updated_at": after.get("updated_at")}
             and datetime.fromisoformat(after["updated_at"]) > datetime.fromisoformat(before["updated_at"]),
             "Approval changed the request or did not advance its version")


def _check_list(payload: dict, coordinator: bool, expected: dict) -> None:
    # The fixture starts empty and only one request may ever be created.
    _require(payload.get("can_approve") is coordinator and payload.get("items") == [expected],
             "Listing did not retain the precise record and permission")


async def _identity(page, role):
    # The stock auth adapter hydrates app_id and roles from /api/me.
    await page.wait_for_function("() => !!window.mozaiksAuth?.getAccessToken?.()")
    user = await page.evaluate("""async () => {
        const {id, roles, app_id} = await window.mozaiksAuth.getCurrentUser()
        return {id, roles, app_id}
    }""")
    _require(user.get("id") and user.get("app_id") == "reference-lending"
             and user.get("roles") == [role], "Unexpected app or role")
    return user["id"]


async def _login(page, base, sandbox_id, issuer, account, role):
    await page.goto(base + "/library")
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await page.wait_for_url(re.compile("^" + re.escape(issuer) + r"/protocol/openid-connect/auth\?"))
    _check_oidc(page.url, issuer, base, sandbox_id)
    form = page.locator("#kc-form-login")
    target = await form.get_attribute("action")
    _require(target and target.partition("?")[0] == issuer + "/login-actions/authenticate"
             and (await form.get_attribute("method") or "").lower() == "post",
             "Unexpected identity form target")
    await form.get_by_label("Username or email", exact=True).fill(account.username)
    await form.get_by_label("Password", exact=True).fill(account.password)
    await form.get_by_role("button", name="Sign In", exact=True).click()
    await page.wait_for_url(base + "/library")
    return await _identity(page, role)


def _post(page, base, action):
    return page.expect_response(lambda r: r.url == base + _MODULE + action and r.request.method == "POST")


async def _mutation(pending, params):
    response = await pending.value
    _require(response.request.post_data_json == params, "Wrong mutation payload")
    return response.status, await response.json()


async def _capture(page, record, path, *, actionable=False):
    from playwright.async_api import expect

    key = record["borrow_request_id"]
    _require(bool(re.fullmatch(r"[\w-]{1,128}", key)), "Invalid request ID")
    row = page.locator(f'[data-testid="request-row"][data-request-id="{key}"]')
    await expect(row).to_have_attribute("data-version", record["updated_at"], timeout=30_000)
    status = row.get_by_test_id("request-status")
    _require(await status.is_visible() and await status.inner_text() == record["status"], "UI status mismatch")
    description = f"Cordless drill · {record['requested_start_date']} · 2 days"
    await row.get_by_text(description, exact=True).wait_for()
    await row.get_by_text(record["reason"], exact=True).wait_for()
    button = row.get_by_role("button", name="Approve request", exact=True)
    _require(await button.count() == int(actionable), "Unexpected approval controls")
    # Keep screen evidence restricted to the synthetic row. No shell or auth context.
    visible = [description, record["reason"], record["status"]]
    if actionable:
        visible.append("Approve request")
    _require(await row.locator(":scope > *").all_text_contents() == visible, "Unexpected row content")
    await row.screenshot(path=path, animations="disabled")
    return button


async def check_reload(page, base: str, role: str, user_id: str, record: dict, screenshot: Path):
    """Require a real list response, stable identity, persisted row and matching visible version."""
    async with _post(page, base, _LIST) as pending:
        await page.reload()
    response = await pending.value
    _require(response.status == 200 and await _identity(page, role) == user_id, "Reload lost the session")
    _check_list(await response.json(), role == "coordinator", record)
    await _capture(page, record, screenshot)


async def _exercise(browser, base, sandbox_id, issuer, member, coordinator, directory, trace):
    started = time.monotonic()
    writes = []
    errors = []

    def record(step):
        trace.append({"step": step, "elapsed_ms": int((time.monotonic() - started) * 1000)})

    async def page_for(role):
        context = await browser.new_context(service_workers="block", accept_downloads=False)
        context.set_default_timeout(30_000)
        page = await context.new_page()
        page.on("pageerror", lambda _: errors.append(role))

        def observe(request):
            if request.method == "POST" and request.url.startswith(base + _MODULE):
                action = request.url.removeprefix(base + _MODULE)
                if action != _LIST:
                    writes.append((role, action))

        page.on("request", observe)
        return page

    reader = await page_for("member")
    owner = await page_for("coordinator")
    async with _post(reader, base, _LIST) as initial:
        member_id = await _login(reader, base, sandbox_id, issuer, member, "member")
    listing = await initial.value
    _require(listing.status == 200 and await listing.json() == {"can_approve": False, "items": []},
             "Expected a fresh member fixture")
    record("member_signed_in")
    params = {"tool_id": "tool-1", "requested_start_date": (datetime.now(UTC) + timedelta(days=2)).date().isoformat(),
              "requested_duration_days": 2, "reason": "Repair the library shelf"}
    await reader.get_by_label("Start date", exact=True).fill(params["requested_start_date"])
    await reader.get_by_label("Days", exact=True).fill("2")
    await reader.get_by_label("Reason", exact=True).fill(params["reason"])
    async with _post(reader, base, _CREATE) as pending:
        await reader.get_by_role("button", name="Request tool", exact=True).click()
    status, created = await _mutation(pending, params)
    _require(status == 200, "Request failed")
    _check_created(created, params, member_id)
    await _capture(reader, created, directory / "requested.png")
    record("requested")

    approval = {"borrow_request_id": created["borrow_request_id"], "expected_updated_at": created["updated_at"]}
    # The bearer stays in the browser. Observe the real POST over the same proxy.
    async with _post(reader, base, _APPROVE) as pending:
        await reader.evaluate("""async ([url, input]) => {
            const token = await window.mozaiksAuth.getAccessToken()
            await fetch(url, {method: "POST", mode: "same-origin", redirect: "error",
                headers: {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                body: JSON.stringify(input)})
        }""", [_MODULE + _APPROVE, approval])
    _check_denial(*await _mutation(pending, approval))
    await check_reload(reader, base, "member", member_id, created, directory / "denied.png")
    record("member_denied_pending_unchanged")

    async with _post(owner, base, _LIST) as initial:
        owner_id = await _login(owner, base, sandbox_id, issuer, coordinator, "coordinator")
    listing = await initial.value
    _require(owner_id != member_id and listing.status == 200, "Expected an independent coordinator session")
    _check_list(await listing.json(), True, created)
    button = await _capture(owner, created, directory / "review.png", actionable=True)
    record("coordinator_reviewed")
    async with _post(owner, base, _APPROVE) as pending:
        await button.click()
    status, approved = await _mutation(pending, approval)
    _require(status == 200, "Approval failed")
    _check_approved(created, approved)
    await _capture(owner, approved, directory / "approved.png")
    record("approved")
    for page, role, user_id in ((reader, "member", member_id), (owner, "coordinator", owner_id)):
        await check_reload(page, base, role, user_id, approved, directory / f"{role}-reloaded.png")
        record(f"{role}_reloaded")
    _require(writes == [("member", _CREATE), ("member", _APPROVE), ("coordinator", _APPROVE)]
             and not errors, "Unexpected writes or uncaught page errors")
    return {"request_id_sha256": hashlib.sha256(created["borrow_request_id"].encode()).hexdigest(),
            "created_version": created["updated_at"], "approved_version": approved["updated_at"],
            "approved_sha256": row_sha256(approved)}


async def run_browser(sandbox_id: str, issuer: str, member: Login, coordinator: Login, evidence_dir: Path) -> dict:
    """Require an owned fixture preview, isolated issuer and fresh private output directory."""
    _require(re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/realms/[A-Za-z0-9_-]+", issuer)
             and urlsplit(issuer).port, "Expected a local test realm")
    _require(member.username != coordinator.username and all(
        isinstance(v, str) and v.strip() for u in (member, coordinator) for v in (u.username, u.password)
    ), "Expected two synthetic identities")
    _require(not any(os.getenv(k) for k in ("DEBUG", "PWDEBUG", "DEBUG_FILE")), "Disable browser debugging")
    from playwright.async_api import async_playwright

    from mozaiksai.core.sandbox.journey_browser import chromium_options
    from scripts.journey_preview_browser import browser_endpoints

    evidence_dir.mkdir(mode=0o700, exist_ok=False)
    trace = []
    try:
        base, proxy = await asyncio.to_thread(browser_endpoints, sandbox_id)
        _require(urlsplit(issuer).port != urlsplit(base).port, "Issuer must have its own origin")
        with tempfile.TemporaryDirectory(prefix="lending-browser-") as home:
            options = chromium_options(proxy, profile_home=home)
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True, **options)
                try:
                    async with asyncio.timeout(240):
                        result = await _exercise(browser, base, sandbox_id, issuer, member, coordinator, evidence_dir, trace)
                finally:
                    await browser.close()
    except Exception:
        # Playwright exceptions can include sign-in values or redirect URLs.
        raise RuntimeError("Lending browser stopped before acceptance. See the redacted steps.") from None
    finally:
        (evidence_dir / "steps.json").write_text(json.dumps(trace), encoding="utf-8")
    receipt = {"sandbox_sha256": hashlib.sha256(sandbox_id.encode()).hexdigest(), **result}
    (evidence_dir / "browser.json").write_text(json.dumps(receipt), encoding="utf-8")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox-id", required=True)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        if sys.stdin.isatty():
            raise ValueError("Use a private input pipe")
        accounts = json.load(sys.stdin)
        asyncio.run(run_browser(args.sandbox_id, args.issuer, Login(**accounts["member"]),
                                Login(**accounts["coordinator"]), args.evidence_dir))
    except Exception:
        print("Lending browser qualification failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
