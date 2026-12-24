"""Exercise one resolved public record list in an independent, sealed preview."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

if TYPE_CHECKING:
    from factory_app.workflows.AppGenerator.tools.journey_validation import JourneyProbe


@dataclass(frozen=True)
class RecordPage:
    name: str
    route: str
    create_href: str
    list_href: str
    record_key: str
    create_section: str
    create_label: str
    text_key: str
    defaults: dict[str, str]
    page_size: int
    search: bool
    edit_href: str = ""
    edit_section: str = ""
    edit_button: str = ""
    save_label: str = ""
    options: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def choices(self) -> dict[str, tuple[str, str]]:
        """Resolve a different value using the current UI labels for this seed."""
        return {
            key: next((value, label) for value, label in labels.items() if value != self.defaults[key])
            for key, labels in self.options.items()
        }


# Fixture writes and persistence reads stay off the page that provides graph evidence.
_OBSERVER = """async ([origin, path, payload]) => {
    const url = new URL(path, origin)
    if (location.origin !== origin || url.origin !== origin) throw new Error('Unexpected origin')
    const init = {cache: 'no-store', redirect: 'error', credentials: 'omit'}
    if (payload !== null) {
        init.method = 'POST'
        init.headers = {'Content-Type': 'application/json'}
        init.body = JSON.stringify(payload)
    }
    const response = await fetch(url, init)
    if (!response.ok) throw new Error('Fixture request failed')
    return payload === null ? await response.json() : null
}"""


def _records(page: RecordPage, data: Any) -> dict[str, dict[str, Any]]:
    """Compare only identity and the fields under test, independent of sort order."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or type(data.get("total")) is not int or data["total"] != len(items) or len(items) > 2:
        raise AssertionError("Unexpected record count")
    result = {}
    for item in items:
        if not isinstance(item, dict):
            raise AssertionError("Invalid record")
        text, key = item.get(page.text_key), item.get(page.record_key)
        if not isinstance(text, str) or type(key) not in (str, int) or not str(key).strip():
            raise AssertionError("Missing text or record identity")
        result[text] = {k: item.get(k) for k in (page.record_key, *page.defaults)}
    if len(result) != len(items) or len({row[page.record_key] for row in result.values()}) != len(items):
        raise AssertionError("Duplicate record text or identity")
    return result


async def exercise(
    page: RecordPage, operation: str, field_name: str | None, probe: JourneyProbe,
    *, measure: Callable[[int], None] | None = None,
) -> bool:
    """Only return success after verifying the rendered rows and persisted values."""
    from playwright.async_api import expect

    if (operation not in {"create", "list", "search", "edit"} or page.page_size < 2
            or operation == "search" and not page.search
            or (operation == "edit") != (field_name is not None)
            or field_name is not None and field_name not in (page.text_key, *page.choices)):
        raise ValueError("Unsupported record journey")

    ui, observer = probe.page, probe.observer
    rows = ui.locator("tbody tr")
    token = secrets.token_hex(4)
    first, second, renamed = "sun" + token, "elm" + token, "oak" + token
    actions = 0

    async def perform(interaction: Awaitable[None]) -> None:
        # One completed user gesture. Exclude setup, waits, probes and reload.
        nonlocal actions
        await interaction
        actions += 1

    def list_path(search: str = "") -> str:
        return page.list_href + "?" + urlencode({"page": 1, "page_size": page.page_size, "search": search})

    async def read() -> dict[str, dict[str, Any]]:
        return _records(page, await observer.evaluate(_OBSERVER, [probe.origin, list_path(), None]))

    def row(text: str) -> Any:
        return rows.filter(has=ui.get_by_text(text, exact=True))

    async def visible(expected: dict[str, dict[str, Any]]) -> None:
        await expect(rows).to_have_count(len(expected), timeout=15000)
        for text, fields in expected.items():
            await expect(row(text)).to_be_visible()
            if field_name is not None and field_name in page.choices:
                await expect(row(text).get_by_text(fields[field_name], exact=True)).to_be_visible()

    async def submit(control: Any, label: str, href: str) -> bool:
        form = control.locator("xpath=ancestor::form[1]")
        async with ui.expect_response(lambda r: r.url == probe.origin + href and r.request.method == "POST") as sent:
            await perform(form.get_by_role("button", name=label, exact=True).click())
        return bool((await sent.value).ok)

    shell_url = probe.origin + "/api/shell-config"
    shell = await observer.goto(shell_url, wait_until="load")
    if not shell or not shell.ok or observer.url != shell_url:
        raise ValueError("Unverified fixture origin")
    if await read():
        raise ValueError("An empty preview is required")
    if operation != "create":
        for text in (first, second):
            payload = {**page.defaults, page.text_key: text}
            await observer.evaluate(_OBSERVER, [probe.origin, page.create_href, payload])

    async with ui.expect_response(probe.origin + "/api/pages/" + page.name, timeout=45000) as loaded:
        await ui.goto(probe.origin + page.route, wait_until="domcontentloaded")
    if not (await loaded.value).ok or ui.url != probe.origin + page.route:
        raise ValueError("Unexpected record page")

    if operation == "create":
        control = await probe.field(page.create_section, page.text_key)
        for text in (first, second):
            await perform(control.fill(text))
            await expect(control).to_have_value(text)
            if not await submit(control, page.create_label, page.create_href):
                if text in await read():
                    raise AssertionError("Rejected create still persisted a record")
                return False
            await expect(row(text)).to_be_visible(timeout=15000)

    saved = await read()
    if set(saved) != {first, second} or any(
        fields[key] != value for fields in saved.values() for key, value in page.defaults.items()
    ):
        raise AssertionError("Stored records differ from the expected inputs")
    await visible(saved)

    if operation == "search":
        search = ui.get_by_role("searchbox")
        for term, expected in ((first[1:-1], {first: saved[first]}), ("", saved)):
            async with ui.expect_response(probe.origin + list_path(term)) as filtered:
                await perform(search.fill(term))
            response = await filtered.value
            if not response.ok or response.request.method != "GET" or _records(page, await response.json()) != expected:
                raise AssertionError("Server search did not return the expected records")
            await visible(expected)

    if operation == "edit" and field_name is not None:
        await perform(row(first).click())
        await perform(ui.get_by_role("button", name=page.edit_button, exact=True).click())
        control = await probe.field(page.edit_section, page.text_key)
        await expect(control).to_have_value(first)
        if field_name == page.text_key:
            await perform(control.fill(renamed))
            await expect(control).to_have_value(renamed)
            saved[renamed] = saved.pop(first)
        else:
            value, label = page.choices[field_name]
            if saved[first][field_name] == value:
                raise ValueError("Edit must change the selected value")
            select = await probe.field(page.edit_section, field_name)
            await perform(select.click())
            await perform(ui.get_by_role("option", name=label, exact=True).click())
            await expect(select.get_by_text(label, exact=True)).to_be_visible()
            saved[first][field_name] = value
        if not await submit(control, page.save_label, page.edit_href):
            return False
        await expect(control).to_be_hidden()
        await visible(saved)

    await ui.reload(wait_until="domcontentloaded")
    await visible(saved)
    correct = await read() == saved
    if measure is not None and actions:
        measure(actions)
    return correct
