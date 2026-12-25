"""Advisory journey evidence from host-owned checks in disposable Factory previews."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from time import monotonic_ns
from typing import Any
from urllib.parse import urlsplit

import yaml

from factory_app.workflows._shared.platform.build_target import require_build_binding
from factory_app.workflows._shared.revision_app_source import (
    read_revision_source,
    revision_app_source_id,
)
from factory_app.workflows.AppGenerator.tools import browser_validation as browser
from factory_app.workflows.AppGenerator.tools.journey_benchmark import attach_benchmark
from factory_app.workflows.AppGenerator.tools.journey_evidence import (
    diagnose_first_failure,
    journey_evidence,
)
from factory_app.workflows.AppGenerator.tools.record_checks import (
    RecordChecks,
    compile_record_checks,
)
from mozaiksai.core.app_context import (
    AppJourneyCatalog,
    JourneyActionCoverage,
    build_graph_snapshot_identity,
    index_file_map,
    report_journey_impact,
)
from mozaiksai.core.app_context.indexer import AppContextIndex
from mozaiksai.core.artifacts.models import BuildRecord
from mozaiksai.core.runtime.app.page_schema import validate_page_schema
from mozaiksai.core.runtime.app.paths import (
    APP_JOURNEY_CATALOG_PATH,
    app_bundle_workspace_path,
    page_schema_name,
)
from mozaiksai.core.semantics.archive import archive_digest
from mozaiksai.resources import resolve_web_shell_root


@dataclass
class JourneyProbe:
    """Use field() for all Form interactions, including read-only assertions."""

    page: Any
    observer: Any
    archive_sha256: str
    _fields: frozenset[tuple[str, str]]
    origin = browser._ORIGIN
    _sections: set[str] = field(default_factory=set, init=False)

    async def field(self, section: str, name: str) -> Any:
        if (section, name) not in self._fields:
            raise ValueError("Unsupported form identity")
        locator = self.page.locator(f'form [id="{section}-{name}"]')
        await locator.wait_for(state="visible")
        self._sections.add(section)
        return locator


_Check = Callable[[JourneyProbe], Awaitable[bool]]


def _checks(catalog: AppJourneyCatalog) -> Mapping[str, _Check]:
    # The archive supplies no import path, executable test, or evidence.
    installed = entry_points(group="mozaiks.factory.journey_checks", name=catalog.catalog_sha256)
    if len(installed) != 1:
        return {}
    checks = next(iter(installed)).load()
    if (not isinstance(checks, Mapping) or set(checks) != {row.journey_id for row in catalog.journeys}
            or not all(callable(check) for check in checks.values())):
        return {}
    return dict(checks)


async def _run_check(
    browser_instance: Any, check: _Check, archive_sha256: str, fields: frozenset[tuple[str, str]],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    async with browser.journey_context(browser_instance) as context:
        probe = JourneyProbe(await context.new_page(), await context.new_page(), archive_sha256, fields)
        pending: dict[Any, bool | None] = {}
        cancelled_reads: set[Any] = set()
        paths: set[str] = set()
        invalid = False

        def requested(request):
            nonlocal invalid
            path = urlsplit(request.url).path
            if path == "/api/modules" or path.startswith("/api/modules/"):
                if (not request.url.startswith(browser._ORIGIN + "/")
                        or not re.fullmatch(r"/api/modules/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", path)
                        or len(path) > 512 or len(paths) >= 128 or len(pending) >= 128):
                    invalid = True
                else:
                    paths.add(path)
                    pending[request] = None

        def responded(response):
            if response.request in pending:
                pending[response.request] = 200 <= response.status < 300

        def failed(request):
            if (request in pending and pending[request] is None and request.method == "GET"
                    and request.failure == "net::ERR_ABORTED"):
                cancelled_reads.add(request)

        def finished(request):
            nonlocal invalid
            if request not in pending:
                return
            if not pending[request]:
                invalid = True
            elif request.method == "GET" and cancelled_reads:
                # A React remount can abort the first load. Only a later,
                # completed copy of the exact GET (including query) covers it.
                for earlier in tuple(pending):
                    if earlier is request:
                        break
                    if earlier in cancelled_reads and earlier.url == request.url:
                        cancelled_reads.remove(earlier)
                        del pending[earlier]
            del pending[request]

        # Setup and persisted-state reads run in the other page.
        probe.page.on("request", requested)
        probe.page.on("response", responded)
        # Headers alone do not establish success.
        probe.page.on("requestfailed", failed)
        probe.page.on("requestfinished", finished)
        if await check(probe) is not True:
            raise AssertionError("Journey did not confirm its postcondition")
        if invalid or pending or not paths:
            raise ValueError("Incomplete UI action evidence")
        return tuple(sorted(paths)), tuple(sorted(probe._sections))


@dataclass(frozen=True)
class _Snapshot:
    data: bytes
    index: AppContextIndex
    graph_digest: str
    build_id: str
    fields: frozenset[tuple[str, str]]
    support_digest: bytes
    record: BuildRecord | None = None
    generated: RecordChecks | None = None


def _form_fields(files: dict[str, str | bytes]) -> frozenset[tuple[str, str]]:
    """Reject ambiguous section-field pairs, including the renderer's ID normalization."""
    identities: dict[str, tuple[str, str]] = {}

    def visit(section: dict[str, Any]) -> None:
        config = section["config"]
        if section["primitive"] in {"Grid", "Modal"}:
            for child in config.get("children") or ():
                visit(child)
        if section["primitive"] == "Form":
            for item in config["fields"]:
                key = (section.get("id") or "", item["name"])
                dom_id = "-".join(key)
                if (not all(browser._NAME.fullmatch(part) for part in key)
                        or identities.setdefault(dom_id, key) != key):
                    raise ValueError("Ambiguous Form identity")

    for path, source in files.items():
        if name := page_schema_name(path):
            page = validate_page_schema(yaml.safe_load(source), expected_name=name)
            for section in page.sections:
                visit(section.model_dump(mode="json", exclude_none=True))
    return frozenset(identities.values())


def _snapshot(
    files: dict[str, str | bytes], app_id: str, build_id: str, catalog: AppJourneyCatalog | None,
    record: BuildRecord | None = None,
) -> _Snapshot:
    manifest = json.loads(files["app.json"])
    if (not build_id or type(manifest.get("authRequired")) is not bool or manifest.get("appId") != app_id
            or (catalog and (manifest["authRequired"]
                             or AppJourneyCatalog.from_document(files[APP_JOURNEY_CATALOG_PATH]) != catalog))):
        raise ValueError("Ineligible journey source")
    data = browser.preview_archive(files)
    # Graph health applies to app source. Compare deployment scaffolding,
    # runtime pins and opaque assets separately so no change is hidden.
    source, support = {}, {}
    for path, value in files.items():
        if isinstance(value, str) and app_bundle_workspace_path(path).startswith(("app/", "workflows/")):
            source[path] = value
        else:
            support[path] = hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()
    index = index_file_map(app_id=app_id, artifact_version_id=archive_digest(data), file_map=source)
    identity = build_graph_snapshot_identity(index.app_context_graph)
    return _Snapshot(data, index, identity.identity_digest, build_id, _form_fields(files),
                     hashlib.sha256(json.dumps(support, sort_keys=True).encode()).digest(), record,
                     None if catalog else compile_record_checks(files, index))


async def _collect(
    snapshot: _Snapshot, catalog: AppJourneyCatalog, checks: Mapping[str, _Check], image: str, context: Any,
    *, priority: tuple[str, ...] = (), on_first_failure: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[dict[str, Any], JourneyActionCoverage | None, dict[str, int]]:
    actions, forms = {}, {}
    elapsed_ms = {}
    failed, unverified = [], []
    version = snapshot.index.artifact_version_id
    ids = [row.journey_id for row in catalog.journeys]
    # Stable within each group. Never change catalog identity or drop a check.
    for key in sorted(ids, key=lambda item: item not in priority):
        started = monotonic_ns()
        assertion_failed = False
        try:
            options = {}
            if snapshot.generated and snapshot.generated.private:
                from .private_browser import PrivateCheck

                check = checks[key]
                if not isinstance(check, PrivateCheck):
                    raise ValueError("Private preview requires a generated permission check")
                options["validation_key"] = await asyncio.to_thread(check.prepare)
            async with browser.sealed_preview(snapshot.data, image, context, **options) as session:
                async with asyncio.timeout(90), browser.preview_browser(session) as instance:
                    try:
                        paths, sections = await _run_check(instance, checks[key], version, snapshot.fields)
                    except AssertionError:
                        assertion_failed = True
            if assertion_failed:
                failed.append(key)
            else:
                actions[key], forms[key] = paths, sections
        except Exception:
            # Never include browser errors, page content or fixture values in a workflow result.
            unverified.append(key)
        elapsed_ms[key] = (monotonic_ns() - started) // 1_000_000
        if priority and failed == [key]:
            # Publish a signal while the remaining previews run. Keep generated
            # identifiers, page data and assertion messages out of the logs.
            with suppress(Exception):  # A diagnostic sink must never interrupt validation.
                logging.getLogger(__name__).warning(
                    "APP_GENERATOR_REPAIR_JOURNEY archive=%s catalog_index=%d first_failure_ms=%d",
                    version, ids.index(key), sum(elapsed_ms.values()),
                )
        if on_first_failure and failed == [key]:
            # The preview is closed. Never let a missing or slow chat block the next check.
            with suppress(Exception):
                async with asyncio.timeout(0.5):
                    await on_first_failure(key)
    result = {
        "status": "failed" if failed else "unverified" if unverified else "passed",
        "passed": [key for key in ids if key in actions],
        "failed": [key for key in ids if key in failed],
        "unverified": [key for key in ids if key in unverified],
    }
    if failed or unverified:
        return result, None, elapsed_ms
    coverage = JourneyActionCoverage(
        app_id=catalog.app_id, artifact_version_id=version, graph_digest=snapshot.graph_digest,
        catalog_sha256=catalog.catalog_sha256, independent=True, passing_journey_ids=tuple(ids),
        action_paths_by_journey=actions, form_section_ids_by_journey=forms,
    )
    if len(coverage.model_dump_json().encode()) > 16384:
        return {**result, "status": "unverified"}, None, elapsed_ms
    return result, coverage, elapsed_ms


# Worker-local only. Never deserialize observations from a workflow variable or generated bundle.
_observed: OrderedDict[tuple[Any, ...], JourneyActionCoverage] = OrderedDict()


def _key(context: Any, image: str, snapshot: _Snapshot, catalog: AppJourneyCatalog) -> tuple[Any, ...]:
    return (
        context.get("app_id"), context.get("user_id"), require_build_binding(context).build_registry_id,
        catalog.app_id, snapshot.build_id, image, snapshot.index.artifact_version_id,
        snapshot.graph_digest, catalog.catalog_sha256, snapshot.support_digest, snapshot.generated is not None,
    )


def _remember(key: tuple[Any, ...], coverage: JourneyActionCoverage | None) -> None:
    _observed.pop(key, None)
    if coverage is not None:
        _observed[key] = coverage
        if len(_observed) > 32:
            _observed.popitem(last=False)


async def _baseline(
    context: Any, image: str, catalog: AppJourneyCatalog, checks: Mapping[str, _Check], candidate: _Snapshot,
) -> tuple[_Snapshot | None, JourneyActionCoverage | None, str]:
    if require_build_binding(context).phase != "refinement":
        return None, None, "none"
    try:
        record, files = await read_revision_source(
            context, revision_app_source_id(context), include_binary=True, require_accepted=True,
        )
        if record.canonical_inputs_version.get("workflow_bundle"):
            return None, None, "unavailable"
        before = _snapshot(files, catalog.app_id, record.commit_metadata.metadata["build_id"],
                           None if candidate.generated else catalog, record)
        if candidate.generated:
            if not before.generated or before.generated.catalog != catalog:
                return before, None, "catalog_changed"
            checks = before.generated.checks()
        if before.support_digest != candidate.support_digest:
            return before, None, "support_changed"
        provisional = _key(context, image, before, catalog)
        key = (*provisional, record.id)
        # The record is allocated after validation. Bind a matching local candidate once.
        if coverage := _observed.pop(provisional, None):
            _remember(key, coverage)
        if coverage := _observed.get(key):
            return before, coverage, "reused"
        _, observed, _ = await _collect(before, catalog, checks, image, context)
        _remember(key, observed)
        return before, observed, "collected" if observed else "incomplete"
    except Exception:
        return None, None, "unavailable"


# Builds that select the MozaiksPay pack get its pricing and billing pages. Every
# enabled control there must answer visibly (web_shell/live-traversal/plan-journey.js).
PLAN_CONTROL_PACK = "mozaikspay"
PLAN_CONTROL_ROUTES = ("/pricing", "/billing")
_CONTROL_ROOT = "main"


def control_answer_probe() -> str:
    """The same in-page rule the Node harness injects; this driver only clicks and polls."""
    root = resolve_web_shell_root()
    if root is None:
        raise FileNotFoundError("web_shell is not available")
    return (root / "live-traversal" / "control-answer-probe.js").read_text(encoding="utf-8")


def plan_control_routes(context: Any) -> tuple[str, ...]:
    """The reviewed pack selection, not page content, decides which routes are checked."""
    from factory_app.workflows.AppGenerator.tools import code_file_utils
    from factory_app.workflows.AppGenerator.tools.managed_monetization_contract import (
        selected_pack_ids,
    )

    selected = selected_pack_ids(code_file_utils.selected_capability_packs(context))
    return PLAN_CONTROL_ROUTES if PLAN_CONTROL_PACK in selected else ()


async def _bounded_evaluate(page: Any, expression: str, arg: Any, ms: int) -> Any:
    """``page.evaluate`` that raises TimeoutError once ``ms`` pass: a page that stops answering
    never holds the check."""
    async with asyncio.timeout(max(ms, 0) / 1000):
        return await page.evaluate(expression, arg)


async def _click_and_classify(page: Any, index: int, *, timeout_ms: int, settle_ms: int) -> dict[str, Any]:
    start_url = page.url
    navigated = False

    def on_request(request: Any) -> None:
        nonlocal navigated
        if request.is_navigation_request() and request.frame == page.main_frame:
            navigated = True

    def on_popup(_page: Any) -> None:
        nonlocal navigated
        navigated = True

    page.on("request", on_request)
    page.on("popup", on_popup)
    try:
        try:
            await _bounded_evaluate(page, "i => globalThis.__mozaiksControlProbe.arm(i)", index, _CONTROL_READ_MS)
        except TimeoutError:
            return {"answer": None, "reason": "the page did not answer"}
        try:
            await page.locator(f'[data-mozaiks-control="{index}"]').click(timeout=5000)
        except Exception:
            return {"answer": None, "reason": "could not be clicked"}
        started = monotonic_ns()
        pending = False
        last: dict[str, Any] = {"answer": None, "reason": "nothing happened"}
        while True:
            if navigated or page.url != start_url:
                return {"answer": "navigation"}
            # A read may take as long as the answer may still take (a click can start a long task),
            # and never less than _CONTROL_READ_MS.
            left = (settle_ms if pending else timeout_ms) - (monotonic_ns() - started) // 1_000_000
            try:
                last = await _bounded_evaluate(page, "i => globalThis.__mozaiksControlProbe.classify(i)", index,
                                               max(_CONTROL_READ_MS, left))
            except TimeoutError:
                return {"answer": None, "reason": "the page did not answer"}
            except Exception:
                if navigated or page.url != start_url:
                    return {"answer": "navigation"}
                last = {"answer": None, "reason": "the page context was lost without a navigation"}
            if last.get("answer") and not last.get("pending"):
                return last
            pending = pending or bool(last.get("pending"))
            elapsed_ms = (monotonic_ns() - started) // 1_000_000
            if elapsed_ms > (settle_ms if pending else timeout_ms):
                return {"answer": None, "reason": "still pending" if pending else last.get("reason") or "no answer"}
            await asyncio.sleep(0.05)
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("popup", on_popup)


# A state is ready once its controls (names, kinds, states) have not changed for _CONTROL_STABLE_MS
# and it is read at a quiet moment: no relevant request in flight from _CONTROL_QUIET_MS before the
# read began until it ended, so the page has had time to react to the last answer (render it, or
# send the next request), and no request it sent while the read was on its way can have gone unseen.
_CONTROL_STABLE_MS = 1000
_CONTROL_QUIET_MS = 50
# A single read of the page may take this long, even at the end of a budget; a page that takes
# longer has stopped answering.
_CONTROL_READ_MS = 1000
# The requests that can decide what a state shows; others (streams, sockets, media, beacons) are
# never waited for.
_RELEVANT_RESOURCE_TYPES = frozenset({"document", "fetch", "xhr", "script"})


def _now_ms() -> int:
    return monotonic_ns() // 1_000_000


class _Inflight:
    """The page's relevant requests in flight, by identity (a request need not be hashable), how many
    have started, and when the last one ended. A poll can leave only brief gaps, so a read waits for
    one by event (``wait_idle``) instead of sampling for it."""

    def __init__(self) -> None:
        self._ids: set[int] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self.started = 0
        self.idle_at = _now_ms()

    def __bool__(self) -> bool:
        return bool(self._ids)

    def add(self, request: Any) -> None:
        self._ids.add(id(request))
        self.started += 1
        self._idle.clear()

    def done(self, request: Any) -> None:
        if id(request) not in self._ids:
            return
        self._ids.discard(id(request))
        if not self._ids:
            self.idle_at = _now_ms()
            self._idle.set()

    def clear(self) -> None:
        self._ids.clear()
        self.idle_at = _now_ms()
        self._idle.set()

    async def wait_idle(self, ms: int) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(max(ms, 0) / 1000):
                await self._idle.wait()


async def control_answers(
    page: Any, url: str, *, root: str = _CONTROL_ROOT, timeout_ms: int = 1500, settle_ms: int = 10000,
    ready_ms: int = 10000, ignore_request: Callable[[Any], bool] | None = None,
) -> dict[str, Any]:
    """Click every enabled control under ``root`` on ``url``; each must answer visibly.

    Each control is identified by its tab and position, never by its label, so
    same-label controls are checked separately. Results name controls by
    position and kind only, never by their text.

    A state (the first view, each tab, and each state again after a reset) is
    checked only once it is ready: nothing has touched its controls for 1 s (by
    the probe's change count as well as the list) and no relevant request
    (document, fetch, XHR, script, unless ``ignore_request`` accepts it) is in
    flight from 50 ms before the read until it ends, so the page has reacted to
    the last answer. The driver waits for such a moment by event, so polling
    does not hold a state back as long as all relevant requests together pause
    for longer than 50 ms plus one read (a few ms) now and then; requests that
    never pause that long are indistinguishable from a page loading in steps
    and must be named with ``ignore_request``. A response streaming events (text/event-stream) is not
    waited for once it has started. Each state has its own
    ``ready_ms`` budget, which also bounds the navigation and every page read;
    a state not ready within it fails ("did not load", "did not settle")
    instead of being read part-way, and so does a root with no control.
    Animation or text outside the controls does not hold a state back.
    """
    # Playwright's networkidle is a load state reached once per navigation, so it never sees a
    # request a later click (a tab loading its panel) starts.
    inflight = _Inflight()

    def on_request(request: Any) -> None:
        if getattr(request, "resource_type", "fetch") not in _RELEVANT_RESOURCE_TYPES:
            return
        if ignore_request is not None and ignore_request(request):
            return
        inflight.add(request)

    def on_done(request: Any) -> None:
        inflight.done(request)

    def on_response(response: Any) -> None:
        # A response streaming events stays open by design and decides nothing once it has started.
        headers = getattr(response, "headers", None) or {}
        if str(headers.get("content-type", "")).lower().startswith("text/event-stream"):
            inflight.done(response.request)

    page.on("request", on_request)
    page.on("response", on_response)
    page.on("requestfinished", on_done)
    page.on("requestfailed", on_done)
    try:
        return await _control_answers(page, url, inflight, root=root, timeout_ms=timeout_ms,
                                      settle_ms=settle_ms, ready_ms=ready_ms)
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)
        page.remove_listener("requestfinished", on_done)
        page.remove_listener("requestfailed", on_done)


async def _control_answers(
    page: Any, url: str, inflight: _Inflight, *, root: str, timeout_ms: int, settle_ms: int, ready_ms: int,
) -> dict[str, Any]:
    probe = control_answer_probe()
    target_path = urlsplit(url).path
    unavailable = {"status": "unavailable", "reason": "the route redirected"}
    now_ms = _now_ms

    async def restart(deadline: int) -> bool:
        """Navigate within the readiness budget ending at ``deadline``; False when it did not load."""
        inflight.clear()  # navigating abandons the previous page's requests
        # Not "networkidle": a long-running request would hold the navigation. Readiness below
        # waits for the requests that matter, within the same budget.
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=max(deadline - now_ms(), 1))
            if urlsplit(page.url).path == target_path:
                async with asyncio.timeout(max(deadline - now_ms(), 0) / 1000):
                    await page.evaluate(probe)
        except Exception as error:  # noqa: BLE001 - only a timeout is the page's answer
            if isinstance(error, TimeoutError) or type(error).__name__ == "TimeoutError":
                return False
            raise
        return True

    async def sample() -> tuple[Any, list[dict[str, Any]]]:
        # The change count and the list are read at one instant.
        read = await page.evaluate("r => globalThis.__mozaiksControlProbe.sample(r)", root)
        return read["changes"], list(read["controls"])

    async def read_ready(deadline_ms: int | None = None) -> dict[str, Any]:
        """{"ready": True, "controls": [...]}, {"redirected": True}, or {"ready": False, "reason": ...}."""
        deadline = deadline_ms if deadline_ms is not None else now_ms() + max(ready_ms, 0)
        last: str | None = None
        stable_since, reads, taken = 0, 0, 0  # equal reads in a row; reads in all
        ever_shown = False  # some read showed a control
        while True:
            if urlsplit(page.url).path != target_path:
                if not inflight or now_ms() >= deadline:
                    return {"redirected": True}
                await page.wait_for_timeout(100)
                continue
            started, started_before = now_ms(), inflight.started
            # Quiet as the read begins: nothing in flight, the last answer _CONTROL_QUIET_MS before it.
            quiet_before = not inflight and started - inflight.idle_at >= _CONTROL_QUIET_MS
            try:
                async with asyncio.timeout(max(deadline - started, _CONTROL_READ_MS) / 1000):
                    touched, listed = await sample()
            except TimeoutError:
                return {"ready": False, "reason": "the page did not answer"}
            taken += 1
            ever_shown = ever_shown or bool(listed)
            now = now_ms()
            print_ = json.dumps([touched, listed], sort_keys=True)
            if print_ != last:
                last, stable_since, reads = print_, now, 1
            else:
                reads += 1
            settled = bool(listed) and reads >= 2 and now - stable_since >= _CONTROL_STABLE_MS
            # Expiry first: a state that becomes ready only after its deadline still fails.
            if now >= deadline:
                # Settled controls never read at a quiet moment were held back by requests.
                # "no control found" only when no read showed one: a control that comes and goes is
                # changing.
                reason = ("no control found" if not ever_shown
                          else "requests still in flight" if inflight or settled
                          else "its budget ran out" if taken < 2 else "still changing")
                return {"ready": False, "reason": reason}
            if settled:
                # ...and still quiet as it ends: nothing started while the read was on its way, so the
                # page cannot have sent a request before it was read without the driver seeing it.
                if quiet_before and inflight.started == started_before and not inflight:
                    return {"ready": True, "controls": listed}
                # Wait for the next one: the moment nothing is in flight, then time for the page to react
                # (on the driver's own clock, so the read follows at once).
                if inflight:
                    await inflight.wait_idle(deadline - now_ms())
                react = min(_CONTROL_QUIET_MS - (now_ms() - inflight.idle_at), deadline - now_ms())
                if react > 0:
                    await asyncio.sleep(react / 1000)
                continue
            await page.wait_for_timeout(100)

    def same(a: dict[str, Any] | None, b: dict[str, Any]) -> bool:
        # Position identifies a control; the name and kind only confirm the page did not change.
        if a is None:
            return False
        return all(a[key] == b[key] for key in ("index", "name", "kind"))

    def shape(listed: list[dict[str, Any]]) -> list[tuple[Any, Any, Any]]:
        return [(c["index"], c["name"], c["kind"]) for c in listed]

    async def find_after_reset(state: list[dict[str, Any]], wanted: dict[str, Any],
                               deadline_ms: int | None = None) -> dict[str, Any]:
        # After a reset the state must be ready again and show the same controls in the same places
        # as the state it came from, so a page still rendering never lends one control's position
        # to another. Returns {"target": ...}, {"redirected": True} or {"reason": ...}.
        want = shape(state)
        deadline = deadline_ms if deadline_ms is not None else now_ms() + max(ready_ms, 0)
        other_shape = False  # a ready state that showed other controls was seen
        while True:
            now = await read_ready(deadline)
            if now.get("redirected"):
                return now
            if not now.get("ready"):
                if other_shape:
                    return {"reason": "changed between resets"}
                return {"reason": f"did not settle after a reset ({now['reason']})"}
            other_shape = shape(now["controls"]) != want
            if not other_shape:
                target = next((c for c in now["controls"] if same(c, wanted)), None)
                return {"target": target} if target else {"reason": "changed between resets"}
            if now_ms() >= deadline:
                return {"reason": "changed between resets"}

    first_deadline = now_ms() + max(ready_ms, 0)
    first: dict[str, Any] = (await read_ready(first_deadline) if await restart(first_deadline)
                             else {"ready": False, "reason": "did not load"})
    if first.get("redirected"):
        return unavailable
    if not first.get("ready"):
        reason = ("no control found" if first["reason"] == "no control found"
                  else "did not load" if first["reason"] == "did not load" else f"did not settle ({first['reason']})")
        return {"status": "failed", "answered": {},
                "failures": [{"tab": None, "index": None, "kind": None, "reason": reason}]}
    initial = first["controls"]
    tabs = [c for c in initial if c["kind"] == "tab" and not c["selected"] and not c["disabled"]]
    failures: list[dict[str, Any]] = []
    answered: dict[str, int] = {}

    def record(control: dict[str, Any], tab: dict[str, Any] | None, reason: str) -> None:
        failures.append({"tab": tab["index"] if tab else None, "index": control["index"],
                         "kind": control["kind"], "reason": reason})

    async def visit(tab: dict[str, Any] | None) -> dict[str, Any]:
        """Reset and open the tab state: {"deadline": ...} when open, {"redirected": True}, or
        {"reason": ...}. Each state reached has its own readiness budget: the first view's covers
        the navigation, and a tab's starts as its tab is clicked. "deadline" is the budget of the
        state the visit ends on."""
        deadline = now_ms() + max(ready_ms, 0)
        if not await restart(deadline):
            return {"reason": "did not load after a reset"}
        if tab is None:
            return {"deadline": deadline}
        found = await find_after_reset(initial, tab, deadline)
        if "target" not in found:
            return found
        deadline = now_ms() + max(ready_ms, 0)  # the tab state's budget includes its click
        try:
            await page.locator(f'[data-mozaiks-control="{found["target"]["index"]}"]').click(
                timeout=max(min(5000, deadline - now_ms()), 1))
        except Exception as error:  # noqa: BLE001 - only a timeout is the page's answer
            if isinstance(error, TimeoutError) or type(error).__name__ == "TimeoutError":
                return {"reason": "could not be clicked"}
            raise
        return {"deadline": deadline}

    for tab in (None, *tabs):
        listed = initial
        if tab is not None:
            opened = await visit(tab)
            if opened.get("redirected"):
                return unavailable
            if "reason" in opened:
                # A tab gone or unsettled after a reset is a failure of this page, not an unverified run.
                record(tab, None, opened["reason"])
                continue
            state = await read_ready(opened["deadline"])
            if state.get("redirected"):
                return unavailable
            if not state.get("ready"):
                record(tab, None, f"did not settle ({state['reason']})")
                continue
            listed = state["controls"]
        for control in listed:
            # Tabs answer below; controls outside tab panels were covered in the first view.
            if control["kind"] == "tab" or (tab is not None and not control.get("inTabpanel")):
                continue
            if control["disabled"]:
                if not control["reason"]:
                    record(control, tab, "disabled without a visible reason")
                continue
            opened = await visit(tab)
            if opened.get("redirected"):
                return unavailable
            if "reason" in opened:
                record(control, tab, f"its tab {opened['reason']}")
                continue
            found = await find_after_reset(listed, control, opened["deadline"])
            if found.get("redirected"):
                return unavailable
            if "target" not in found:
                record(control, tab, found["reason"])
                continue
            result = await _click_and_classify(page, found["target"]["index"], timeout_ms=timeout_ms,
                                               settle_ms=settle_ms)
            if result.get("answer"):
                answered[result["answer"]] = answered.get(result["answer"], 0) + 1
            else:
                record(control, tab, str(result.get("reason") or "no answer"))
    for tab in tabs:
        opened = await visit(None)
        found = (opened if "deadline" not in opened
                 else await find_after_reset(initial, tab, opened["deadline"]))
        if found.get("redirected"):
            return unavailable
        result = (await _click_and_classify(page, found["target"]["index"], timeout_ms=timeout_ms,
                                            settle_ms=settle_ms)) if "target" in found else {}
        if result.get("answer"):
            answered["tab"] = answered.get("tab", 0) + 1
        else:
            record(tab, None, str(result.get("reason") or found.get("reason") or "tab missing"))
    return {"status": "failed" if failures else "passed", "answered": answered, "failures": failures}


async def check_plan_controls(files: dict[str, str | bytes], image: str, context: Any) -> dict[str, Any]:
    """Run the control-answer check on the MozaiksPay pricing and billing pages of a candidate.

    Evidence only: the result is recorded beside the browser check and never
    changes its status.
    """
    routes = plan_control_routes(context)
    if not routes:
        return {"status": "not_applicable"}
    try:
        binding = require_build_binding(context)
        data = browser.preview_archive(browser.bind_preview_target(files, binding.target_app_id))
        results: dict[str, Any] = {}
        async with browser.sealed_preview(data, image, context) as session:
            async with asyncio.timeout(240), browser.preview_browser(session) as instance:
                async with browser.journey_context(instance) as browser_context:
                    page = await browser_context.new_page()
                    for route in routes:
                        results[route] = await control_answers(page, browser._ORIGIN + route)
    except Exception:
        # Never include browser errors or page content in a workflow result.
        return {"status": "unverified"}
    statuses = {result["status"] for result in results.values()}
    status = "failed" if "failed" in statuses else "passed" if statuses == {"passed"} else "unverified"
    return {"status": status, "routes": results, "archive_sha256": archive_digest(data)}


async def observe_journeys(
    files: dict[str, str | bytes], image: str, context: Any, acceptance: dict[str, Any],
) -> dict[str, Any]:
    """Prioritize affected checks on a saved repair, always observing the full catalog."""
    binding = require_build_binding(context)
    digest = acceptance.get("snapshot_digest")
    scope = {field: context.get(field) for field in ("app_id", "chat_id", "workflow_name", "user_id")}
    authored = APP_JOURNEY_CATALOG_PATH in files
    catalog = AppJourneyCatalog.from_document(files[APP_JOURNEY_CATALOG_PATH]) if authored else None
    fallback: dict[str, Any] = {"status": "unavailable"}

    async def unavailable() -> dict[str, Any]:
        await attach_benchmark(context, fallback, {}, image=image, previous=None, matched=False, compiled=None)
        return fallback

    if catalog:
        if catalog.app_id != binding.target_app_id or len(catalog.journeys) > 16:
            return fallback
        fallback["selection"] = {"journey_ids": [row.journey_id for row in catalog.journeys], "reason": "baseline"}
    workflow = (acceptance.get("workflow_integration") or {}).get("metadata") or {}
    if context.get("workflow_bundle_artifact_version_id") or workflow.get("source_artifact_version_id"):
        return await unavailable()
    files = browser.bind_preview_target(files, binding.target_app_id)
    # Never even load installed callbacks for an authenticated bundle.
    public = json.loads(files["app.json"]).get("authRequired") is False
    checks = _checks(catalog) if catalog and public else {}
    candidate = _snapshot(files, binding.target_app_id, binding.build_id, catalog if checks else None)
    if not checks:
        if not candidate.generated:
            return await unavailable()
        catalog = candidate.generated.catalog
    assert catalog is not None
    before, observed, source = await _baseline(context, image, catalog, checks, candidate)
    reusable = True
    action_counts: dict[str, int] = {}
    if candidate.generated:
        seed = before.generated if before and observed else None
        checks = candidate.generated.checks(seed, action_counts=action_counts if not authored else None)
        # A future cold run will seed from this build alone.
        if seed:
            reusable = {p.name: p.defaults for p in seed.pages} == {p.name: p.defaults for p in candidate.generated.pages}
    report = report_journey_impact(
        catalog, candidate=candidate.index, baseline=before.index if before and observed else None,
        baseline_coverage=observed,
    )
    baseline: dict[str, Any] = {"source": source}
    if before and before.record:
        baseline.update(record_id=before.record.id, build_id=before.build_id, archive_sha256=before.index.artifact_version_id,
                        graph_digest=before.graph_digest)
    repaired = (acceptance.get("bundle_repair") or {}).get("repaired_paths")
    priority: tuple[str, ...] = ()
    if observed and report.selection.reason == "impact" and isinstance(repaired, (list, tuple)):
        # The accepted-to-candidate diff may also include older, unrelated edits.
        priority = tuple(row.journey_id for row in report.journeys
                         if any(hit.changed_path in repaired for hit in row.matches))
    first_failure = None

    async def feedback(key: str) -> None:
        from mozaiksai.core.workflow.ui_tools import emit_tool_progress_event

        from .studio_validation import _matches_snapshot

        nonlocal first_failure
        if not _matches_snapshot(context, digest) or any(context.get(k) != v for k, v in scope.items()):
            return
        first_failure = diagnose_first_failure(report, key, context)
        if scope["chat_id"] and scope["workflow_name"] == "AppGenerator":
            await emit_tool_progress_event(
                "validate_studio_build", stage_id="journey_failed", context_variables=scope, live_only=True,
            )

    result, coverage, elapsed_ms = await _collect(
        candidate, catalog, checks, image, context, priority=priority, on_first_failure=feedback,
    )
    _remember(_key(context, image, candidate, catalog), coverage if reusable else None)
    result.update(
        selection=report.selection.model_dump(mode="json"), baseline=baseline,
        impact=journey_evidence(report, result, elapsed_ms, context, source, candidate.index.app_context_graph,
                                first_failure=first_failure),
        build_id=binding.build_id, archive_sha256=candidate.index.artifact_version_id,
    )
    if coverage:
        result["coverage"] = coverage.model_dump(mode="json")
    if candidate.generated:
        result["check_source"] = "generated_private" if candidate.generated.private else "generated"
        # Mechanical checks never certify the author's custom goals.
        if authored:
            fallback["generated"] = result
            return await unavailable()
    await attach_benchmark(context, result, action_counts, image=image, previous=before.record if before else None,
                           matched=bool(observed and reusable), compiled=candidate.generated)
    return result
