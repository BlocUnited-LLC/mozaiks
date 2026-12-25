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
# The quiet time the drivers use, before the fixture below shortens it for scripted pages.
PRODUCTION_QUIET_MS = journeys._CONTROL_QUIET_MS


@pytest.fixture(autouse=True)
def _no_real_quiet_windows(monkeypatch):
    # The scripted page has no clock: a state is ready after two equal reads with nothing in flight.
    monkeypatch.setattr(journeys, "_CONTROL_STABLE_MS", 0, raising=False)
    monkeypatch.setattr(journeys, "_CONTROL_QUIET_MS", 0, raising=False)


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
        self.listeners: dict[str, list[Any]] = {"request": [], "popup": [], "response": [], "requestfinished": [],
                                                "requestfailed": []}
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
        if "__mozaiksControlProbe.sample" in expression:
            # One read, as the probe answers it; through evaluate so a scripted page's own count or
            # list applies.
            changes = await self.evaluate("r => globalThis.__mozaiksControlProbe.changes(r)", arg)
            controls = await self.evaluate("r => globalThis.__mozaiksControlProbe.list(r)", arg)
            return {"changes": changes, "controls": controls}
        if "__mozaiksControlProbe.changes" in expression:
            assert arg == journeys._CONTROL_ROOT, "changes are counted under the root the list reads"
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


def _fetch(**extra: Any) -> SimpleNamespace:
    """A page's data request, as Playwright reports it."""
    return SimpleNamespace(resource_type="fetch", is_navigation_request=lambda: False, frame=None, **extra)


def _emit(page: _Page, event: str, request: Any) -> None:
    for listener in list(page.listeners[event]):
        listener(request)


def _finish_later(page: _Page, request: Any, seconds: float) -> None:
    """Requests end on their own clock, never because the driver waited a particular way."""
    import asyncio

    def finish() -> None:
        page.pending = None
        _emit(page, "requestfinished", request)

    asyncio.get_running_loop().call_later(seconds, finish)


async def test_every_answering_control_passes_and_results_carry_no_page_text():
    page = _Page(
        [_control(0, "Choose Pro"), _control(1, "Start free"), _control(2, "Choose Team"),
         _control(3, "Current plan", disabled=True, reason="This is your current plan.")],
        {0: "panel", 1: "navigate", 2: "slow_alert"},
    )
    result = await journeys.control_answers(page, URL, timeout_ms=200, settle_ms=2000)
    assert result == {"status": "passed", "answered": {"panel": 1, "navigation": 1, "alert": 1}, "failures": []}
    assert page.clicks == [0, 1, 2]
    assert page.listeners == {"request": [], "popup": [], "response": [], "requestfinished": [], "requestfailed": []}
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
    class _TabLocator(_Locator):
        async def click(self, timeout: int) -> None:
            await super().click(timeout)
            if self.index == 1:
                self.page.selected_ai, self.page.pending = True, _fetch()
                _emit(self.page, "request", self.page.pending)
                _finish_later(self.page, self.page.pending, 0.05)

    class _TabLoads(_Page):
        selected_ai = False
        pending: Any = None

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression and self.selected_ai and self.pending:
                return [dict(control) for control in self.controls[:2]]
            return await super().evaluate(expression, arg)

        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            self.selected_ai, self.pending = False, None
            await super().goto(url, wait_until, timeout)

        def locator(self, selector: str) -> _Locator:
            return _TabLocator(self, int(selector.split('"')[1]))

    page = _TabLoads([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"),
                      _control(2, "Extra AI usage", inTabpanel=True)], {1: "tab", 2: "dead"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=2000, ready_ms=2000)
    assert {"tab": 1, "index": 2, "kind": "control", "reason": "focus stayed on the control"} in result["failures"]


async def test_a_request_started_while_the_page_settles_is_waited_for():
    # The page starts a request only once it has begun rendering; its dead button appears when the
    # request ends. The state is not read while that request is in flight.
    class _LateRequest(_Page):
        started = False
        pending: Any = None

        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            self.started, self.pending = False, None
            await super().goto(url, wait_until, timeout)

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression and not self.started:
                self.started, self.pending = True, _fetch()
                _emit(self, "request", self.pending)
                _finish_later(self, self.pending, 0.05)
            if "__mozaiksControlProbe.list" in expression and self.pending is not None:
                self.reads_since_goto += 1
                return [dict(control) for control in self.controls[:1]]
            return await super().evaluate(expression, arg)

    page = _LateRequest([_control(0, "Start free"), _control(1, "Choose Pro")], {0: "navigate", 1: "dead"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=2000, ready_ms=2000)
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


class _Timed(_Page):
    """A page whose requests run on their own timers; resetting it cancels the previous page's."""

    handles: list[Any]

    def later(self, seconds: float, callback: Any, *args: Any) -> None:
        import asyncio

        self.handles.append(asyncio.get_running_loop().call_later(seconds, callback, *args))

    def stop(self) -> None:
        for handle in getattr(self, "handles", []):
            handle.cancel()
        self.handles = []

    async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
        self.stop()
        await super().goto(url, wait_until, timeout)

    async def wait_for_timeout(self, ms: int) -> None:
        import asyncio

        # The driver's own pauses are short (at most 5 ms) while the page's timers keep real time,
        # so a read can land in any gap the page leaves.
        await asyncio.sleep(min(ms, 5) / 1000)


async def test_a_page_loading_in_steps_is_not_read_between_them(monkeypatch):
    # One request is answered and the page sends the next 5 ms later; the dead button arrives with
    # the second answer. The state is read only after the page has had time to react to each answer.
    monkeypatch.setattr(journeys, "_CONTROL_QUIET_MS", 20)

    class _Steps(_Timed):
        done = False

        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await super().goto(url, wait_until, timeout)
            self.done = False
            first = _fetch()
            _emit(self, "request", first)
            self.later(0.02, self.answer, first, False)

        def answer(self, request: Any, last: bool) -> None:
            self.done = last
            _emit(self, "requestfinished", request)
            if not last:
                self.later(0.005, self.send_second)

        def send_second(self) -> None:
            second = _fetch()
            _emit(self, "request", second)
            self.later(0.05, self.answer, second, True)

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression and not self.done:
                return [dict(control) for control in self.controls[:1]]
            return await super().evaluate(expression, arg)

    page = _Steps([_control(0, "Choose Pro"), _control(1, "Manage plan")], {0: "panel", 1: "dead"})
    try:
        result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=2000)
    finally:
        page.stop()
    assert result["failures"] == [{"tab": None, "index": 1, "kind": "control", "reason": "focus stayed on the control"}]


class _Poll(_Timed):
    """A poll: each request is in flight for ``busy`` seconds, then the page pauses ``gap`` seconds."""

    busy, gap = 0.08, 0.1

    async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
        await super().goto(url, wait_until, timeout)
        self.send()

    def send(self) -> None:
        request = _fetch(url=browser._ORIGIN + "/api/status")
        _emit(self, "request", request)
        self.later(self.busy, self.answer, request)

    def answer(self, request: Any) -> None:
        _emit(self, "requestfinished", request)
        self.later(self.gap, self.send)


async def _poll_result(page: _Poll, **options: Any) -> dict[str, Any]:
    try:
        return await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=2000, **options)
    finally:
        page.stop()


async def test_a_poll_that_pauses_longer_than_the_quiet_time_does_not_hold_a_page_back(monkeypatch):
    # The production rule: 80 ms in flight, then a 100 ms pause, longer than the 50 ms quiet time.
    monkeypatch.setattr(journeys, "_CONTROL_QUIET_MS", PRODUCTION_QUIET_MS)
    assert PRODUCTION_QUIET_MS == 50
    page = _Poll([_control(0, "Choose Pro")], {0: "panel"})
    assert await _poll_result(page) == {"status": "passed", "answered": {"panel": 1}, "failures": []}


@pytest.mark.parametrize("gap", [0.01, 0.03])
async def test_a_poll_that_pauses_less_than_the_quiet_time_must_be_named(monkeypatch, gap):
    # The documented limit: a 10 or 30 ms pause is shorter than the 50 ms the page gets to react to
    # an answer, so the poll cannot be told from a page loading in steps until it is named. (The
    # next request's timer is always due before the driver's 50 ms wait ends, so a stalled event
    # loop runs it first.)
    monkeypatch.setattr(journeys, "_CONTROL_QUIET_MS", PRODUCTION_QUIET_MS)
    page = _Poll([_control(0, "Choose Pro")], {0: "panel"})
    page.gap = gap
    unnamed = await _poll_result(page)
    assert unnamed["failures"] == [{"tab": None, "index": None, "kind": None,
                                    "reason": "did not settle (requests still in flight)"}]
    named = _Poll([_control(0, "Choose Pro")], {0: "panel"})
    named.gap = gap
    assert await _poll_result(named, ignore_request=lambda request: request.url.endswith("/api/status")) == {
        "status": "passed", "answered": {"panel": 1}, "failures": []}


async def test_the_driver_waits_for_a_pause_by_event_not_by_sampling(monkeypatch):
    # The mechanism alone, with a 10 ms quiet time: the driver's own pauses never let the page run,
    # so only its wait for the in-flight set to empty can find the 30 ms pauses.
    monkeypatch.setattr(journeys, "_CONTROL_QUIET_MS", 10)

    class _Unpausing(_Poll):
        busy, gap = 0.03, 0.03

        async def wait_for_timeout(self, ms: int) -> None:
            return None

    page = _Unpausing([_control(0, "Choose Pro")], {0: "panel"})
    assert await _poll_result(page) == {"status": "passed", "answered": {"panel": 1}, "failures": []}


@pytest.mark.parametrize("answered", ["after the read", "during the read"])
async def test_a_request_sent_while_a_read_is_on_its_way_is_waited_for(answered):
    # The page sends a request while the driver's read is on its way, before the page answers it;
    # the read then shows the controls as they were. The dead button arrives with that request's
    # answer (300 ms later, or before the read is back) and must be found, not read past.
    class _Sneaky(_Timed):
        done = False

        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await super().goto(url, wait_until, timeout)
            self.done, self.samples = False, 0

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.sample" in expression:
                self.samples += 1
                if self.samples == 2:
                    request = _fetch()
                    _emit(self, "request", request)
                    read = await super().evaluate(expression, arg)  # the page as it was
                    if answered == "during the read":
                        self.answer(request)
                    else:
                        self.later(0.3, self.answer, request)
                    return read
            if "__mozaiksControlProbe.list" in expression and not self.done:
                return [dict(control) for control in self.controls[:1]]
            return await super().evaluate(expression, arg)

        def answer(self, request: Any) -> None:
            self.done = True
            _emit(self, "requestfinished", request)

    page = _Sneaky([_control(0, "Choose Pro"), _control(1, "Manage plan")], {0: "panel", 1: "dead"})
    try:
        result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=2000)
    finally:
        page.stop()
    assert result["failures"] == [{"tab": None, "index": 1, "kind": "control", "reason": "focus stayed on the control"}]


async def test_a_tab_that_cannot_be_clicked_fails_its_state_instead_of_the_check():
    class TimeoutError(Exception):  # noqa: A001 - Playwright's class name is what is matched
        pass

    class _Covered(_Locator):
        async def click(self, timeout: int) -> None:
            assert 1 <= timeout <= 5000
            if self.index == 1:
                raise TimeoutError("an overlay covers the tab")
            await super().click(timeout)

    class _Page2(_Page):
        def locator(self, selector: str) -> _Locator:
            return _Covered(self, int(selector.split('"')[1]))

    page = _Page2([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"),
                   _control(2, "Start free")], {1: "tab", 2: "panel"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=2000)
    assert result["status"] == "failed" and result["answered"] == {"panel": 1}
    assert {"tab": None, "index": 1, "kind": "tab", "reason": "could not be clicked"} in result["failures"]


async def test_a_poll_that_never_pauses_must_be_named():
    # Each read sees the previous request answered and the next sent at once: indistinguishable from
    # a page loading in steps, so the state never settles unless the poll is named.
    class _Busy(_Page):
        current: Any = None

        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if "__mozaiksControlProbe.list" in expression:
                if self.current is not None:
                    _emit(self, "requestfinished", self.current)
                self.current = _fetch(url=browser._ORIGIN + "/api/status")
                _emit(self, "request", self.current)
            return await super().evaluate(expression, arg)

    unnamed = await journeys.control_answers(_Busy([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                             timeout_ms=100, settle_ms=200, ready_ms=100)
    assert unnamed["failures"] == [{"tab": None, "index": None, "kind": None,
                                    "reason": "did not settle (requests still in flight)"}]
    named = await journeys.control_answers(_Busy([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                           timeout_ms=100, settle_ms=200, ready_ms=2000,
                                           ignore_request=lambda request: request.url.endswith("/api/status"))
    assert named == {"status": "passed", "answered": {"panel": 1}, "failures": []}


async def test_an_ignored_request_does_not_hold_a_page_back():
    class _LongPoll(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await super().goto(url, wait_until, timeout)
            _emit(self, "request", _fetch(url=browser._ORIGIN + "/api/updates"))

    page = _LongPoll([_control(0, "Choose Pro")], {0: "panel"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=2000,
                                            ignore_request=lambda request: request.url.endswith("/api/updates"))
    assert result == {"status": "passed", "answered": {"panel": 1}, "failures": []}


async def test_a_tab_state_has_its_own_budget_from_its_click():
    # Reaching the AI tab after a reset takes 300 ms; its panel then waits 300 ms for a request.
    # Each fits a 500 ms budget; both together would not.
    import asyncio

    class _SlowTabLocator(_Locator):
        async def click(self, timeout: int) -> None:
            await super().click(timeout)
            if self.index == 1:
                request = _fetch()
                _emit(self.page, "request", request)
                _finish_later(self.page, request, 0.3)

    class _SlowTab(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await asyncio.sleep(0.3)
            await super().goto(url, wait_until, timeout)

        async def wait_for_timeout(self, ms: int) -> None:
            await asyncio.sleep(0)

        def locator(self, selector: str) -> _Locator:
            return _SlowTabLocator(self, int(selector.split('"')[1]))

    page = _SlowTab([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"),
                     _control(2, "Extra AI usage", inTabpanel=True)], {1: "tab", 2: "panel"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=500)
    assert result == {"status": "passed", "answered": {"panel": 2, "tab": 1}, "failures": []}


@pytest.mark.parametrize(("frozen", "reason"), [
    ("__mozaiksControlProbe.list", "did not settle (the page did not answer)"),
    ("__mozaiksControlProbe = {", "did not load"),
])
async def test_a_page_that_stops_answering_fails_within_the_budget(frozen, reason):
    import asyncio

    class _Frozen(_Page):
        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if frozen in expression:
                await asyncio.Event().wait()
            return await super().evaluate(expression, arg)

    result = await asyncio.wait_for(
        journeys.control_answers(_Frozen([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                 timeout_ms=100, ready_ms=100),
        timeout=5)
    assert result == {"status": "failed", "answered": {},
                      "failures": [{"tab": None, "index": None, "kind": None, "reason": reason}]}


@pytest.mark.parametrize("frozen", ["__mozaiksControlProbe.arm", "__mozaiksControlProbe.classify"])
async def test_a_page_that_stops_answering_a_click_check_fails_that_control(monkeypatch, frozen):
    import asyncio

    monkeypatch.setattr(journeys, "_CONTROL_READ_MS", 100)

    class _Frozen(_Page):
        async def evaluate(self, expression: str, arg: Any = None) -> Any:
            if frozen in expression:
                await asyncio.Event().wait()
            return await super().evaluate(expression, arg)

    result = await asyncio.wait_for(
        journeys.control_answers(_Frozen([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                 timeout_ms=100, ready_ms=2000),
        timeout=5)
    assert result["failures"] == [{"tab": None, "index": 0, "kind": "control", "reason": "the page did not answer"}]


async def test_an_event_stream_does_not_hold_a_page_back_once_it_has_started():
    class _Stream(_Page):
        async def goto(self, url: str, wait_until: str, timeout: int | None = None) -> None:
            await super().goto(url, wait_until, timeout)
            stream = _fetch()
            _emit(self, "request", stream)
            _emit(self, "response", SimpleNamespace(request=stream, headers={"content-type": "text/event-stream"}))

    result = await journeys.control_answers(_Stream([_control(0, "Choose Pro")], {0: "panel"}), URL,
                                            timeout_ms=100, settle_ms=200, ready_ms=2000)
    assert result == {"status": "passed", "answered": {"panel": 1}, "failures": []}


async def test_a_tab_budget_includes_its_click():
    # The tab's click takes 400 ms (it waits on the page); the panel is then ready at once. A 300 ms
    # budget that started after the click would pass; the budget includes the click, so it fails.
    import asyncio

    class _SlowClick(_Locator):
        async def click(self, timeout: int) -> None:
            if self.index == 1:
                await asyncio.sleep(0.4)
            await super().click(timeout)

    class _Page2(_Page):
        def locator(self, selector: str) -> _Locator:
            return _SlowClick(self, int(selector.split('"')[1]))

    page = _Page2([_control(0, "Apps", "tab", selected=True), _control(1, "AI", "tab"),
                   _control(2, "Extra AI usage", inTabpanel=True)], {1: "tab", 2: "panel"})
    result = await journeys.control_answers(page, URL, timeout_ms=100, settle_ms=200, ready_ms=300)
    assert {"tab": None, "index": 1, "kind": "tab", "reason": "did not settle (its budget ran out)"} in result["failures"]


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
    assert "globalThis.__mozaiksControlProbe = { list, arm, classify, onScreen, changes, sample }" in source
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
