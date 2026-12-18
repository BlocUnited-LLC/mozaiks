"""Evidence from a trusted journey is limited to the actions and forms it used."""

import asyncio
from inspect import isawaitable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from factory_app.workflows.AppGenerator.tools.journey_validation import _run_check

ORIGIN = "http://127.0.0.1:3000"
DIGEST = "sha256:" + "c" * 64
FIELDS = frozenset({("view", "title"), ("entry", "title")})
CREATE = "/api/modules/notes/create"
LIST = "/api/modules/notes/list"


class _Page:
    def __init__(self):
        self.listeners = {}
        self.locator = Mock(return_value=SimpleNamespace(wait_for=AsyncMock(), count=AsyncMock(return_value=1)))

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    async def emit(self, event, value):
        for handler in self.listeners.get(event, ()):
            result = handler(value)
            if isawaitable(result):
                await result

    async def exchange(self, path, status=200):
        request = Mock(url=ORIGIN + path, method="POST", resource_type="fetch")
        await self.emit("request", request)
        if status is not None:
            await self.emit("response", SimpleNamespace(request=request, url=request.url, status=status))
            await self.emit("requestfinished", request)


@pytest.fixture
def browser():
    context = SimpleNamespace(
        new_page=AsyncMock(side_effect=[_Page(), _Page()]), route=AsyncMock(), close=AsyncMock(),
    )
    return SimpleNamespace(new_context=AsyncMock(return_value=context))


async def test_only_journey_page_actions_and_visible_form_fields_are_recorded(browser):
    async def check(probe):
        assert probe.origin == ORIGIN
        assert probe.page is not probe.observer
        await probe.observer.exchange("/api/modules/fixtures/seed")
        await probe.page.exchange("/api/pages/notes")
        await probe.page.exchange(LIST + "?record=private")
        await probe.page.exchange(CREATE, 201)
        await probe.page.exchange(LIST + "?record=another")
        for section in ("view", "entry", "view"):
            locator = await probe.field(section, "title")
            probe.page.locator.assert_called_with(f'form [id="{section}-title"]')
            assert locator is probe.page.locator.return_value
            assert locator.wait_for.await_args.kwargs["state"] == "visible"
        return True

    assert await _run_check(browser, check, DIGEST, FIELDS) == ((CREATE, LIST), ("entry", "view"))
    context = browser.new_context.return_value
    assert context.new_page.await_count == 2
    context.close.assert_awaited_once()


@pytest.mark.parametrize("result", [False, None])
async def test_successful_http_requires_an_explicit_passing_check(browser, result):
    async def check(probe):
        await probe.page.exchange(CREATE)
        return result

    with pytest.raises(AssertionError):
        await _run_check(browser, check, DIGEST, FIELDS)
    browser.new_context.return_value.close.assert_awaited_once()


@pytest.mark.parametrize(("path", "status"), [
    (CREATE, None),  # a second request to the same endpoint never received a response
    (LIST, 403),
    (LIST, 302),
    ("/api/modules", 404),
    ("/api/modules/notes", 200),
    ("/api/modules/notes/list/extra", 200),
])
async def test_incomplete_or_invalid_actions_invalidate_the_entire_trace(browser, path, status):
    async def check(probe):
        await probe.page.exchange(CREATE)
        await probe.page.exchange(path, status)
        return True

    with pytest.raises(ValueError):
        await _run_check(browser, check, DIGEST, FIELDS)
    browser.new_context.return_value.close.assert_awaited_once()


@pytest.mark.parametrize(("method", "query", "failure", "headers", "valid"), [
    ("GET", "?page=1", "net::ERR_ABORTED", False, True),
    ("GET", "?page=2", "net::ERR_ABORTED", False, False),
    ("GET", "?page=1", "net::ERR_CONNECTION_RESET", False, False),
    ("GET", "?page=1", "net::ERR_ABORTED", True, False),
    ("POST", "?page=1", "net::ERR_ABORTED", False, False),
])
async def test_only_a_completed_duplicate_get_can_cover_a_cancelled_mount(browser, method, query, failure, headers, valid):
    async def check(probe):
        a = Mock(url=ORIGIN + LIST + "?page=1", method=method, failure=failure)
        b = Mock(url=ORIGIN + LIST + query, method=method)
        await probe.page.emit("request", a)
        await probe.page.emit("request", b)
        if headers:
            await probe.page.emit("response", SimpleNamespace(request=a, status=200))
        await probe.page.emit("requestfailed", a)
        await probe.page.emit("response", SimpleNamespace(request=b, status=200))
        await probe.page.emit("requestfinished", b)
        return True

    if valid:
        assert await _run_check(browser, check, DIGEST, FIELDS) == ((LIST,), ())
    else:
        with pytest.raises(ValueError):
            await _run_check(browser, check, DIGEST, FIELDS)


async def test_headers_with_failed_body_do_not_count_as_a_success(browser):
    async def check(probe):
        request = Mock(url=ORIGIN + LIST)
        await probe.page.emit("request", request)
        await probe.page.emit("response", SimpleNamespace(request=request, status=200))
        await probe.page.emit("requestfailed", request)
        return True

    with pytest.raises(ValueError):
        await _run_check(browser, check, DIGEST, FIELDS)


async def test_setup_traffic_alone_cannot_satisfy_a_journey(browser):
    async def check(probe):
        await probe.observer.exchange(CREATE)
        await probe.page.exchange("/api/pages/notes")
        return True

    with pytest.raises(ValueError):
        await _run_check(browser, check, DIGEST, FIELDS)
    browser.new_context.return_value.close.assert_awaited_once()


async def test_an_unresolved_form_field_cannot_supply_inspection_evidence(browser):
    async def check(probe):
        await probe.page.exchange(CREATE)
        probe.page.locator.return_value.wait_for.side_effect = TimeoutError("field never became visible")
        await probe.field("entry", "title")
        return True

    with pytest.raises(TimeoutError):
        await _run_check(browser, check, DIGEST, FIELDS)
    browser.new_context.return_value.close.assert_awaited_once()


async def test_context_routes_are_limited_to_the_candidate_origin(browser):
    context = browser.new_context.return_value

    async def check(probe):
        pattern, handler = context.route.await_args.args
        assert pattern == "**/*"
        for url in ("http://example.invalid/resource", "http://127.0.0.1:3001/asset"):
            route = SimpleNamespace(request=SimpleNamespace(url=url, method="GET"), abort=AsyncMock(), continue_=AsyncMock())
            await handler(route)
            route.abort.assert_awaited_once()
            route.continue_.assert_not_awaited()
        local = SimpleNamespace(request=SimpleNamespace(url=probe.origin + "/asset", method="GET"),
                                abort=AsyncMock(), continue_=AsyncMock())
        await handler(local)
        local.continue_.assert_awaited_once()
        local.abort.assert_not_awaited()
        await probe.page.exchange(LIST)
        return True

    await _run_check(browser, check, DIGEST, FIELDS)
    context.close.assert_awaited_once()


async def test_failing_journey_closes_its_context(browser):
    async def check(probe):
        await probe.page.exchange(CREATE)
        raise RuntimeError("scripted check failed")

    with pytest.raises(RuntimeError, match="scripted check failed"):
        await _run_check(browser, check, DIGEST, FIELDS)
    browser.new_context.return_value.close.assert_awaited_once()


async def test_cancelling_a_running_journey_closes_its_context(browser):
    started = asyncio.Event()

    async def check(probe):
        await probe.page.exchange(CREATE)
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(_run_check(browser, check, DIGEST, FIELDS))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    browser.new_context.return_value.close.assert_awaited_once()
