"""Exercise one private record page with disposable, separately authenticated users."""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from mozaiksai.core.sandbox.preview_identity import AUDIENCE, CLIENT_ID, ISSUER, KEY_ID

from .browser_validation import _ORIGIN, journey_context

if TYPE_CHECKING:
    from .journey_validation import JourneyProbe
    from .private_records import PrivateForm, PrivatePage


# Only synthetic identities are valid in this one networkless preview. The observer
# stays on the inert shell JSON document, separate from the generated page.
_REQUEST = """async ([origin, path, token, payload]) => {
    const url = new URL(path, origin)
    if (location.origin !== origin || url.origin !== origin) throw new Error("Unexpected origin")
    const init = {cache: 'no-store', redirect: 'error', credentials: 'omit',
                  headers: {Authorization: 'Bearer ' + token}}
    if (payload !== null) {
        init.method = 'POST'
        init.headers['Content-Type'] = 'application/json'
        init.body = JSON.stringify(payload)
    }
    const response = await fetch(url, init)
    return [response.status, await response.json()]
}"""


def _denied(path: str, status: int, body: dict) -> bool:
    detail = body.get("detail")
    return (isinstance(detail, dict) and (status, detail.get("error_code")) in {
        (403, "PERMISSION_DENIED"), (404, "RECORD_NOT_FOUND"),
    } and path.partition("?")[0] == f"/api/modules/{detail.get('module')}/{detail.get('action')}")


@dataclass(frozen=True)
class _Actor:
    user: str
    ui: Any
    observer: Any
    token: str = field(repr=False)

    async def request(self, path: str, payload: dict | None = None, *, denied: bool = False) -> dict:
        status, data = await self.observer.evaluate(_REQUEST, [_ORIGIN, path, self.token, payload])
        if not isinstance(data, dict) or not (_denied(path, status, data) if denied else status == 200):
            raise AssertionError("Unexpected permission result")
        return data


@dataclass
class PrivateCheck:
    app_id: str
    page: PrivatePage
    _key: rsa.RSAPrivateKey | None = field(default=None, init=False, repr=False)

    def prepare(self) -> str:
        """Return only the public modulus for the sealed runtime's local verifier."""
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return str(json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key()))["n"])

    async def __call__(self, probe: JourneyProbe) -> bool:
        key, self._key = self._key, None
        if key is None:
            raise ValueError("Missing sealed validation identity")
        nonce = secrets.token_hex(10)
        tenant, workspace = f"tenant-{nonce}", f"workspace-{nonce}"
        now = int(time.time())

        async def sign_in(role: str, ui: Any, observer: Any) -> _Actor:
            user = f"{role}-{nonce}"
            claims: dict[str, Any] = {
                "iss": ISSUER, "aud": AUDIENCE, "sub": user, "app_id": self.app_id,
                "tid": tenant, "workspace_id": workspace, "scp": "user", "roles": [],
                "name": role, "email": f"{user}@example.invalid", "iat": now, "exp": now + 180,
            }
            token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": KEY_ID, "typ": "at+jwt"})
            actor = _Actor(user, ui, observer, token)
            shell_url = _ORIGIN + "/api/shell-config"
            response = await observer.goto(shell_url, wait_until="load")
            if not response or not response.ok or observer.url != shell_url:
                raise ValueError("Invalid observer origin")
            # Normal authenticated profile bootstrap establishes verified membership.
            me = await actor.request("/api/me")
            if (me.get("app_id") != self.app_id or me.get("user_id") != user or me.get("tenant_id") != tenant
                    or me.get("workspace_id") != workspace or me.get("roles") or me.get("admin_entry")):
                raise ValueError("Unexpected preview principal")
            discovery = ISSUER + "/.well-known/openid-configuration"
            storage = ":".join(quote(part, safe="") for part in ("mozaiks", self.app_id, CLIENT_ID, discovery, "session"))
            session = json.dumps({"accessToken": token, "expiresAt": claims["exp"] * 1000,
                                  "user": {"id": user, "name": role, "roles": []}})
            if ui is not None:
                await ui.add_init_script(f"if(location.origin === {json.dumps(_ORIGIN)}) "
                                         f"sessionStorage.setItem({json.dumps(storage)}, {json.dumps(session)})")
            return actor

        browser = probe.page.context.browser
        async with journey_context(browser) as second, journey_context(browser) as third:
            owner = await sign_in("owner", probe.page, probe.observer)
            teammate = await sign_in("teammate", await second.new_page(), await second.new_page())
            # The unrelated member checks API isolation without booting another app shell.
            other = await sign_in("other", None, await third.new_page())
            return await _exercise(self.page, probe, owner, teammate, other)


async def _exercise(page: PrivatePage, probe: JourneyProbe, owner: _Actor, reader: _Actor, other: _Actor) -> bool:
    from playwright.async_api import expect

    ui = owner.ui
    list_path = page.list_href + "?" + urlencode({"page": 1, "page_size": page.page_size, "search": ""})
    first = page.create.fields[0]

    def values() -> dict[str, str]:
        return {name: "row" + secrets.token_hex(6) for name in page.create.fields}

    def row(actor: _Actor, item: dict) -> Any:
        return actor.ui.locator("tbody tr").filter(has=actor.ui.get_by_text(item[first], exact=True))

    @asynccontextmanager
    async def listing(actor: _Actor, expected: list[dict]) -> AsyncIterator[None]:
        # A blank or redirected page cannot establish absence of a private record.
        async with actor.ui.expect_response(
            lambda r: urlsplit(r.url).path == page.list_href and r.request.method == "GET",
        ) as loaded:
            yield
        response = await loaded.value
        if not response.ok or actor.ui.url != _ORIGIN + page.route:
            raise AssertionError("Private list did not load")
        _check_rows(page, await response.json(), expected)
        await _rendered_count(actor.ui, len(expected))
        for item in expected:
            await expect(row(actor, item)).to_be_visible()

    async def view(actor: _Actor, expected: list[dict]) -> None:
        async with listing(actor, expected):
            await actor.ui.goto(_ORIGIN + page.route, wait_until="domcontentloaded")

    async def click(button: Any, path: str) -> dict:
        async with ui.expect_response(lambda r: r.url == _ORIGIN + path and r.request.method == "POST") as sent:
            await button.click()
        response = await sent.value
        if not response.ok:
            raise AssertionError("Owner write rejected")
        result = await response.json()
        if not isinstance(result, dict):
            raise AssertionError("Missing owner action result")
        return result

    async def select(item: dict) -> None:
        record = row(owner, item)
        if await record.get_attribute("data-state") != "selected":
            await record.click()
        await expect(record).to_have_attribute("data-state", "selected")

    async def submit(form: PrivateForm, data: dict, current: dict | None = None) -> dict:
        if current:
            await select(current)
        await ui.get_by_role("button", name=form.opener, exact=True).click()
        for name in form.fields:
            control = await probe.field(form.section, name)
            if current and name in current:
                await expect(control).to_have_value(current[name])
            await control.fill(data[name])
            await expect(control).to_have_value(data[name])
        root = control.locator("xpath=ancestor::form[1]")
        result = await click(root.get_by_role("button", name=form.submit, exact=True), form.href)
        await expect(root).to_be_hidden()
        return result

    async def create() -> dict:
        fields = values()
        response = await submit(page.create, fields)
        item = response["item"]
        key = item.get(page.record_key)
        if not isinstance(key, str) or not key:
            raise AssertionError("Missing created identity")
        expected = {**fields, page.record_key: key, "user_id": owner.user}
        _check_item(item, expected)
        await expect(row(owner, expected)).to_be_visible()
        return expected

    await view(owner, [])
    target, control = await create(), await create()
    if target[page.record_key] == control[page.record_key]:
        raise AssertionError("Records must have independent identities")
    selected = {page.record_key: target[page.record_key]}
    detail = page.get_href + "?" + urlencode({"id": target[page.record_key]})
    hidden = page.get_href + "?" + urlencode({"id": control[page.record_key]})

    await reader.request(detail, denied=True)
    _check_rows(page, await reader.request(list_path), [])
    if page.grant:
        if (await submit(page.grant, {"reader_user_id": reader.user}, target)).get("granted") is not True:
            raise AssertionError("Grant was not confirmed")
        await view(reader, [target])
        _check_item((await reader.request(detail))["item"], target)
        await reader.request(hidden, denied=True)
        _check_rows(page, await other.request(list_path), [])
        await other.request(detail, denied=True)
        await reader.request(page.grant.href, {**selected, "reader_user_id": other.user}, denied=True)
        await reader.request(page.revoke_href, selected, denied=True)
    if page.edit:
        changes = {name: "edit" + secrets.token_hex(6) for name in page.edit.fields}
        await reader.request(page.edit.href, {**selected, **changes}, denied=True)
    # Check persisted state after the denied writes, before an owner edit can mask one.
    _check_rows(page, await owner.request(list_path), [target, control])
    if page.grant:
        _check_item((await reader.request(detail))["item"], target)
        await other.request(detail, denied=True)
    if page.edit:
        updated = await submit(page.edit, changes, target)
        target.update(changes)
        _check_item(updated["item"], target)
        await expect(row(owner, target)).to_be_visible()
    if page.grant:
        _check_item((await reader.request(detail))["item"], target)
        _check_rows(page, await reader.request(list_path), [target])
        await select(target)
        async with listing(owner, [target, control]):
            result = await click(ui.get_by_role("button", name=page.revoke_label, exact=True), page.revoke_href)
            if result.get("revoked") is not True:
                raise AssertionError("Revocation was not confirmed")
    else:
        _check_rows(page, await owner.request(list_path), [target, control])
    await view(reader, [])
    await reader.request(detail, denied=True)
    await reader.request(hidden, denied=True)
    await other.request(detail, denied=True)
    _check_rows(page, await other.request(list_path), [])
    _check_item((await owner.request(detail))["item"], target)
    return True


async def _rendered_count(ui: Any, count: int) -> None:
    # Server pagination only reports a total after loading, including zero results.
    await ui.get_by_text(f"{count} results", exact=True).wait_for(state="visible")
    if await ui.locator("tbody tr").count() != count:
        raise AssertionError("Rendered rows do not match the private list")


def _check_item(item: Any, expected: dict) -> None:
    if not isinstance(item, dict) or any(item.get(name) != value for name, value in expected.items()):
        raise AssertionError("Unexpected private record identity or content")


def _check_rows(page: PrivatePage, data: dict, expected: list[dict]) -> None:
    items = data.get("items")
    if (not isinstance(items, list) or type(data.get("total")) is not int
            or data["total"] != len(expected) or len(items) != len(expected)):
        raise AssertionError("Unexpected private record count")
    keyed = {item[page.record_key]: item for item in items}
    for record in expected:
        _check_item(keyed.get(record[page.record_key]), record)
