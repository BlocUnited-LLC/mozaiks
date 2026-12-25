"""MozaiksPay builds check that every pricing and billing control answers visibly.

The rule itself is web_shell/live-traversal/control-answer-probe.js, proven in
a real browser by web_shell/tests/planJourney.test.js. These tests cover the
Python driver that injects it into the Factory's sealed preview.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from factory_app.workflows.AppGenerator.tools import browser_validation as browser
from factory_app.workflows.AppGenerator.tools import code_file_utils
from factory_app.workflows.AppGenerator.tools import journey_validation as journeys

URL = browser._ORIGIN + "/pricing"


@pytest.fixture(autouse=True)
def _no_real_quiet_windows(monkeypatch):
    # The scripted page has no clock: a state is ready after two equal reads with nothing in flight.
    monkeypatch.setattr(journeys, "_CONTROL_STABLE_MS", 0, raising=False)


class _Locator:
    def __init__(self, page: _Page, index: int) -> None:
        self.page, self.index = page, index

    async def click(self, timeout: int) -> None:
        self.page.clicks.append(self.index)
        self.page.click_stages.append(self.page.stage())
        behaviour = self.page.behaviour[self.index]
        if behaviour == "navigate":
            request = SimpleNamespace(is_navigation_request=lambda: True, frame=self.page.main_frame)
            for listener in list(self.page.listeners["request"]):
                listener(request)
        self.page.polls[self.index] = 0


class _Page:
    """A scripted Playwright page: each control index has one behaviour."""

    def __init__(self, controls: list[dict[str, Any]], behaviour: dict[int, str], *, redirect: bool = False,
                 stages: list[list[dict[str, Any]]] | None = None) -> None:
        self.controls, self.behaviour, self.redirect = controls, behaviour, redirect
        # What successive control reads show after each navigation, the last one staying: a page
        # still rendering. By default the page is rendered at once.
        self.stages = [*(stages or []), controls]
        self.reads_since_goto = 0
        self.click_stages: list[int] = []
        self.control_changes = 0
        self.url = "about:blank"
        self.main_frame = object()
        self.listeners: dict[str, list[Any]] = {"request": [], "popup": [], "requestfinished": [], "requestfailed": []}
        self.clicks: list[int] = []
        self.polls: dict[int, int] = {}
        self.probe_loaded = 0

    def stage(self) -> int:
        return min(self.reads_since_goto, len(self.stages)) - 1 if self.reads_since_goto else 0

    async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
        self.url = browser._ORIGIN + "/login" if self.redirect else url
        self.reads_since_goto = 0

    async def wait_for_timeout(self, ms: int) -> None:
        return None

    async def wait_for_load_state(self, state: str, timeout: int) -> None:
        assert state == "networkidle" and timeout > 0

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if "__mozaiksControlProbe.changes" in expression:
            return self.control_changes
        if "__mozaiksControlProbe.list" in expression:
            shown = self.stages[min(self.reads_since_goto, len(self.stages) - 1)]
            self.reads_since_goto += 1
            return [dict(control) for control in shown]
        if "__mozaiksControlProbe.arm" in expression:
            return True
        if "__mozaiksControlProbe.classify" in expression:
            self.polls[arg] = self.polls.get(arg, 0) + 1
            return {
                "dead": {"answer": None, "reason": "focus stayed on the control"},
                "panel": {"answer": "panel"},
                "tab": {"answer": "tab"},
                "slow_alert": {"answer": "status", "pending": True} if self.polls[arg] < 3 else {"answer": "alert"},
                "stuck": {"answer": "status", "pending": True},
                "navigate": {"answer": None, "reason": "navigating"},
            }[self.behaviour[arg]]
        assert "__mozaiksControlProbe = {" in expression, "only the shared probe is injected"
        self.probe_loaded += 1
        return None

    def locator(self, selector: str) -> _Locator:
        return _Locator(self, int(selector.split('"')[1]))

    def on(self, event: str, listener: Any) -> None:
        self.listeners[event].append(listener)

    def remove_listener(self, event: str, listener: Any) -> None:
        self.listeners[event].remove(listener)


def _control(index: int, name: str, kind: str = "control", **extra: Any) -> dict[str, Any]:
    return {"index": index, "name": name, "kind": kind, "selected": False, "disabled": False, "reason": "", **extra}


async def test_every_answering_control_passes_and_results_carry_no_page_text():
    page = _Page(
        [_control(0, "Choose Pro"), _control(1, "Start free"), _control(2, "Choose Team"),
         _control(3, "Current plan", disabled=True, reason="This is your current plan.")],
        {0: "panel", 1: "navigate", 2: "slow_alert"},
    )
    result = await journeys.control_answers(page, URL, timeout_ms=200, settle_ms=2000)
    assert result == {"status": "passed", "answered": {"panel": 1, "navigation": 1, "alert": 1}, "failures": []}
    assert page.clicks == [0, 1, 2]
    assert page.listeners == {"request": [], "popup": [], "requestfinished": [], "requestfailed": []}
    assert page.probe_loaded >= 4


async def test_a_dead_control_a_stuck_status_and_an_unexplained_disabled_control_fail():
    page = _Page(
        [_control(0, "Choose Launch"), _control(1, "Choose Pro"), _control(2, "Choose Business", disabled=True)],
        {0: "dead", 1: "stuck"},
    )
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200)
    assert result["status"] == "failed"
    assert result["failures"] == [
        {"tab": None, "index": 0, "kind": "control", "reason": "focus stayed on the control"},
        {"tab": None, "index": 1, "kind": "control", "reason": "still pending"},
        {"tab": None, "index": 2, "kind": "control", "reason": "disabled without a visible reason"},
    ]
    assert "Choose" not in repr(result)


async def test_same_label_controls_are_checked_one_by_one():
    # The first "Choose plan" answers; the second is dead and must still fail.
    page = _Page([_control(0, "Choose plan"), _control(1, "Choose plan")], {0: "panel", 1: "dead"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200)
    assert page.clicks == [0, 1]
    assert result["status"] == "failed"
    assert result["failures"] == [{"tab": None, "index": 1, "kind": "control", "reason": "focus stayed on the control"}]


async def test_tabs_are_selected_and_their_controls_checked():
    page = _Page([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"), _control(2, "Choose Pro")],
                 {1: "tab", 2: "panel"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200)
    assert result == {"status": "passed", "answered": {"panel": 1, "tab": 1}, "failures": []}


async def test_a_page_with_no_control_fails_rather_than_passing_with_nothing_checked():
    result = await journeys.control_answers(_Page([], {}), URL, timeout_ms=100, settle_ms=50, ready_ms=100)
    assert result == {"status": "failed", "answered": {},
                      "failures": [{"tab": None, "index": None, "kind": None, "reason": "no control found"}]}


async def test_controls_that_render_after_navigation_are_still_checked():
    full = [_control(0, "Choose Pro"), _control(1, "Start free")]
    page = _Page(full, {0: "panel", 1: "navigate"}, stages=[[], []])
    result = await journeys.control_answers(page, URL, timeout_ms=200, settle_ms=2000)
    assert result == {"status": "passed", "answered": {"panel": 1, "navigation": 1}, "failures": []}
    assert page.clicks == [0, 1]


async def test_a_half_rendered_page_never_lends_one_controls_position_to_another():
    # The settled page has a dead "Choose plan" before a working one. Right after each reset only one
    # "Choose plan" has rendered, at index 0; nothing may be clicked until the page matches again.
    full = [_control(0, "Choose plan"), _control(1, "Choose plan")]
    page = _Page(full, {0: "dead", 1: "panel"}, stages=[[_control(0, "Choose plan")]])
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=2000)
    assert page.click_stages and all(stage == len(page.stages) - 1 for stage in page.click_stages)
    assert result["failures"] == [{"tab": None, "index": 0, "kind": "control", "reason": "focus stayed on the control"}]


async def test_a_tab_gone_after_a_reset_fails_the_page_and_keeps_what_was_found():
    class _TabGoesAway(_Page):
        gotos = 0

        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            self.gotos += 1
            await super().goto(url, wait_until, timeout)

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            shown = await super().evaluate(expression, arg)
            if "__mozaiksControlProbe.list" in expression and self.gotos > 1:
                return [control for control in shown if control["kind"] != "tab" or control.get("selected")]
            return shown

    page = _TabGoesAway([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"), _control(2, "Choose Pro")],
                        {2: "dead"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=50, ready_ms=100)
    assert result["status"] == "failed"
    assert {"tab": None, "index": 1, "kind": "tab", "reason": "changed between resets"} in result["failures"]


async def test_a_request_a_tab_starts_is_waited_for_before_its_panel_is_read():
    # The AI tab starts a request when selected; its dead button appears only once the request ends.
    class _TabLoads(_Page):
        selected_ai = False

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression and self.selected_ai and self.pending:
                return [dict(control) for control in self.controls[:2]]
            return await super().evaluate(expression, arg)

        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            self.selected_ai, self.pending = False, None
            await super().goto(url, wait_until, timeout)

        async def wait_for_timeout(self, ms: int) -> None:
            self.ticks += 1
            if self.pending is not None and self.ticks >= self.finish_at:
                request, self.pending = self.pending, None
                for listener in list(self.listeners["requestfinished"]):
                    listener(request)

    page = _TabLoads([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"),
                      _control(2, "Extra AI usage", inTabpanel=True)], {1: "tab", 2: "dead"})
    page.pending, page.ticks, page.finish_at = None, 0, 0
    original_click = _Locator.click

    async def click(locator: _Locator, timeout: int) -> None:
        await original_click(locator, timeout)
        if locator.index == 1:
            page.selected_ai, page.pending, page.finish_at = True, object(), page.ticks + 5
            for listener in list(page.listeners["request"]):
                listener(page.pending)

    _Locator.click = click
    try:
        result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=2000)
    finally:
        _Locator.click = original_click
    assert {"tab": 1, "index": 2, "kind": "control", "reason": "focus stayed on the control"} in result["failures"]


async def test_a_request_started_while_the_page_settles_is_waited_for():
    # The page starts a request only once it has begun rendering; its dead button appears when the
    # request ends. The state is not read while that request is in flight.
    class _LateRequest(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            self.started, self.pending, self.ticks = False, None, 0
            await super().goto(url, wait_until, timeout)

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression and not self.started:
                self.started, self.pending, self.finish_at = True, object(), self.ticks + 5
                for listener in list(self.listeners["request"]):
                    listener(self.pending)
            if "__mozaiksControlProbe.list" in expression and self.pending is not None:
                self.reads_since_goto += 1
                return [dict(control) for control in self.controls[:1]]
            return await super().evaluate(expression, arg)

        async def wait_for_timeout(self, ms: int) -> None:
            self.ticks += 1
            if self.pending is not None and self.ticks >= self.finish_at:
                request, self.pending = self.pending, None
                for listener in list(self.listeners["requestfinished"]):
                    listener(request)

    page = _LateRequest([_control(0, "Start free"), _control(1, "Choose Pro")], {0: "navigate", 1: "dead"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=2000)
    assert {"tab": None, "index": 1, "kind": "control", "reason": "focus stayed on the control"} in result["failures"]


async def test_a_page_that_never_stops_changing_fails_instead_of_being_read_part_way():
    class _Restless(_Page):
        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression:
                self.reads_since_goto += 1
                return [_control(0, f"Choose plan {self.reads_since_goto}")]
            return await super().evaluate(expression, arg)

    result = await journeys.control_answers(_Restless([], {}), URL, timeout_ms=100, ready_ms=50)
    assert result == {"status": "failed", "answered": {},
                      "failures": [{"tab": None, "index": None, "kind": None, "reason": "did not settle (still changing)"}]}


async def test_a_request_that_never_ends_fails_instead_of_being_read_part_way():
    class _Hanging(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await super().goto(url, wait_until, timeout)
            for listener in list(self.listeners["request"]):
                listener(SimpleNamespace(resource_type="fetch"))

    result = await journeys.control_answers(_Hanging([_control(0, "Choose plan")], {0: "panel"}), URL,
                                            timeout_ms=100, ready_ms=50)
    assert result["status"] == "failed"
    assert result["failures"] == [{"tab": None, "index": None, "kind": None,
                                   "reason": "did not settle (requests still in flight)"}]


async def test_a_stream_or_a_media_request_does_not_hold_a_page_back():
    class _Streaming(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await super().goto(url, wait_until, timeout)
            for kind in ("eventsource", "websocket", "image"):
                for listener in list(self.listeners["request"]):
                    listener(SimpleNamespace(resource_type=kind))

    page = _Streaming([_control(0, "Choose Pro")], {0: "panel"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=2000)
    assert result == {"status": "passed", "answered": {"panel": 1}, "failures": []}


async def test_the_stability_window_is_waited_for_in_real_time(monkeypatch):
    import asyncio

    monkeypatch.setattr(journeys, "_CONTROL_STABLE_MS", 250)

    class _Clocked(_Page):
        async def wait_for_timeout(self, ms: int) -> None:
            await asyncio.sleep(ms / 1000)

    full = [_control(0, "Choose Pro")]
    page = _Clocked(full, {0: "panel"}, stages=[[_control(0, "Loading")], [_control(0, "Loading")]])
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=3000)
    assert result == {"status": "passed", "answered": {"panel": 1}, "failures": []}
    assert page.click_stages == [len(page.stages) - 1]


async def test_a_control_flickering_between_two_reads_is_still_changing():
    # The list looks the same at every read, but the probe counts a control added and removed
    # between reads: the state never settles.
    class _Flicker(_Page):
        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.changes" in expression:
                self.control_changes += 1
            return await super().evaluate(expression, arg)

    result = await journeys.control_answers(_Flicker([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                            timeout_ms=100, ready_ms=50)
    assert result["failures"] == [{"tab": None, "index": None, "kind": None,
                                   "reason": "did not settle (still changing)"}]


async def test_a_page_that_does_not_load_within_the_budget_fails():
    class TimeoutError(Exception):  # noqa: A001 - Playwright's class name is what is matched
        pass

    class _Stalled(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            assert timeout is not None and timeout <= 50
            raise TimeoutError("navigation timed out")

    result = await journeys.control_answers(_Stalled([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                            timeout_ms=100, ready_ms=50)
    assert result == {"status": "failed", "answered": {},
                      "failures": [{"tab": None, "index": None, "kind": None, "reason": "did not load"}]}


async def test_a_redirected_route_is_unavailable_not_passed():
    page = _Page([_control(0, "Sign in")], {0: "panel"}, redirect=True)
    assert await journeys.control_answers(page, URL) == {"status": "unavailable", "reason": "the route redirected"}
    assert page.clicks == []


def test_the_shared_probe_ships_with_web_shell():
    source = journeys.control_answer_probe()
    assert "globalThis.__mozaiksControlProbe = { list, arm, classify, onScreen, changes }" in source
    assert "elementFromPoint" in source


def test_only_a_mozaikspay_selection_checks_pricing_and_billing(monkeypatch):
    monkeypatch.setattr(code_file_utils, "selected_capability_packs", lambda _context: [{"capability_pack_id": "mozaikspay"}])
    assert journeys.plan_control_routes({}) == ("/pricing", "/billing")
    monkeypatch.setattr(code_file_utils, "selected_capability_packs", lambda _context: [{"capability_pack_id": "other"}])
    assert journeys.plan_control_routes({}) == ()


async def test_check_plan_controls_runs_both_routes_in_one_sealed_preview(monkeypatch):
    opened: list[str] = []

    @asynccontextmanager
    async def sealed_preview(data, image, context):
        opened.append(image)
        yield "a" * 64

    @asynccontextmanager
    async def preview_browser(session):
        yield SimpleNamespace()

    @asynccontextmanager
    async def journey_context(instance):
        async def new_page():
            return "page"
        yield SimpleNamespace(new_page=new_page)

    visited: list[str] = []

    async def control_answers(page, url):
        visited.append(url)
        return {"status": "failed" if url.endswith("/billing") else "passed", "answered": {}, "failures": []}

    monkeypatch.setattr(code_file_utils, "selected_capability_packs", lambda _context: [{"capability_pack_id": "mozaikspay"}])
    monkeypatch.setattr(journeys, "require_build_binding", lambda _context: SimpleNamespace(target_app_id="app-1"))
    monkeypatch.setattr(browser, "bind_preview_target", lambda files, app_id: files)
    monkeypatch.setattr(browser, "preview_archive", lambda files: b"archive")
    monkeypatch.setattr(browser, "sealed_preview", sealed_preview)
    monkeypatch.setattr(browser, "preview_browser", preview_browser)
    monkeypatch.setattr(browser, "journey_context", journey_context)
    monkeypatch.setattr(journeys, "control_answers", control_answers)
    monkeypatch.setattr(journeys, "archive_digest", lambda data: "digest")

    result = await journeys.check_plan_controls({"app.json": "{}"}, "image-1", {})
    assert opened == ["image-1"]
    assert visited == [browser._ORIGIN + "/pricing", browser._ORIGIN + "/billing"]
    assert result["status"] == "failed" and result["archive_sha256"] == "digest"

    monkeypatch.setattr(code_file_utils, "selected_capability_packs", lambda _context: [])
    assert await journeys.check_plan_controls({}, "image-1", {}) == {"status": "not_applicable"}


@pytest.mark.parametrize("failure", [RuntimeError("docker down"), ValueError("Preview ownership mismatch")])
async def test_check_plan_controls_never_leaks_errors(monkeypatch, failure):
    monkeypatch.setattr(code_file_utils, "selected_capability_packs", lambda _context: [{"capability_pack_id": "mozaikspay"}])

    def broken(_context):
        raise failure

    monkeypatch.setattr(journeys, "require_build_binding", broken)
    assert await journeys.check_plan_controls({}, "image-1", {}) == {"status": "unverified"}
