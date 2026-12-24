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
        await page.evaluate("i => globalThis.__mozaiksControlProbe.arm(i)", index)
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
            try:
                last = await page.evaluate("i => globalThis.__mozaiksControlProbe.classify(i)", index)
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


# How long a page must stay unchanged to count as rendered (the probe's quiet()).
_CONTROL_QUIET_MS = 1000
# How long no request may be in flight for the network to count as quiet.
_NETWORK_QUIET_MS = 500


async def control_answers(
    page: Any, url: str, *, root: str = _CONTROL_ROOT, timeout_ms: int = 1500, settle_ms: int = 10000,
) -> dict[str, Any]:
    """Click every enabled control under ``root`` on ``url``; each must answer visibly (see below)."""
    # The page's requests in flight. Playwright's networkidle is a load state reached once per
    # navigation, so it never sees a request that a later click (a tab loading its panel) starts.
    net = _Network()

    def on_request(request: Any) -> None:
        net.inflight.add(id(request))  # by identity: a request object need not be hashable
        net.changed_at = monotonic_ns()

    def on_done(request: Any) -> None:
        net.inflight.discard(id(request))
        net.changed_at = monotonic_ns()

    page.on("request", on_request)
    page.on("requestfinished", on_done)
    page.on("requestfailed", on_done)
    try:
        return await _control_answers(page, url, net, root=root, timeout_ms=timeout_ms, settle_ms=settle_ms)
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("requestfinished", on_done)
        page.remove_listener("requestfailed", on_done)


class _Network:
    """The page's requests in flight, and when one last started or ended."""

    def __init__(self) -> None:
        self.inflight: set[int] = set()
        self.changed_at = monotonic_ns()

    def quiet(self) -> bool:
        return not self.inflight and monotonic_ns() - self.changed_at >= _NETWORK_QUIET_MS * 1_000_000


async def _control_answers(
    page: Any, url: str, net: _Network, *, root: str, timeout_ms: int, settle_ms: int,
) -> dict[str, Any]:
    """Click every enabled control under ``root`` on ``url``; each must answer visibly.

    Each control is identified by its tab and position, never by its label, so
    same-label controls are checked separately. Results name controls by
    position and kind only, never by their text.
    """
    probe = control_answer_probe()
    target_path = urlsplit(url).path

    async def restart() -> bool:
        net.inflight.clear()  # a reset abandons the previous page's requests
        net.changed_at = monotonic_ns()
        # Not "networkidle": a long-running request would hold the navigation to Playwright's own
        # timeout. The network is waited for below, at most 3 s, before a redirect is judged.
        await page.goto(url, wait_until="domcontentloaded")
        await network_quiet(min(max(settle_ms, 0), 3000))
        if urlsplit(page.url).path != target_path:
            return False
        await page.evaluate(probe)
        return True

    async def controls() -> list[dict[str, Any]]:
        return list(await page.evaluate("r => globalThis.__mozaiksControlProbe.list(r)", root))

    def left_ms(deadline: int) -> int:
        return max((deadline - monotonic_ns()) // 1_000_000, 0)

    async def network_quiet(limit_ms: int) -> None:
        # No request in flight, and none started or ended, for _NETWORK_QUIET_MS; or limit_ms passes.
        until = monotonic_ns() + limit_ms * 1_000_000
        while not net.quiet() and monotonic_ns() < until:
            await page.wait_for_timeout(50)

    async def settled(until: int | None = None) -> list[dict[str, Any]]:
        # A state is read once, at the moment of reading, no request has been in flight for
        # _NETWORK_QUIET_MS and nothing in the document changed for _CONTROL_QUIET_MS (the probe's
        # quiet()); a request started while the document settled sends the read round again. The
        # network is waited for at most 3 s in all, everything within settle_ms (or by ``until``);
        # a state with no control yet keeps waiting until then.
        deadline = until if until is not None else monotonic_ns() + max(settle_ms, 0) * 1_000_000
        network_cap = monotonic_ns() + min(left_ms(deadline), 3000) * 1_000_000
        while True:
            while not net.quiet() and monotonic_ns() < network_cap:
                await page.wait_for_timeout(50)
            left = left_ms(deadline)
            if left:
                await page.evaluate("([q, c]) => globalThis.__mozaiksControlProbe.quiet(q, c)",
                                    [min(_CONTROL_QUIET_MS, left), left])
            if not net.quiet() and monotonic_ns() < network_cap and left_ms(deadline):
                continue
            listed = await controls()
            if listed or not left_ms(deadline):
                return listed
            await page.wait_for_timeout(100)

    def same(a: dict[str, Any] | None, b: dict[str, Any]) -> bool:
        # Position identifies a control; the name and kind only confirm the page did not change.
        if a is None:
            return False
        return all(a[key] == b[key] for key in ("index", "name", "kind"))

    def shape(listed: list[dict[str, Any]]) -> list[tuple[Any, Any, Any]]:
        return [(c["index"], c["name"], c["kind"]) for c in listed]

    async def find_after_reset(state: list[dict[str, Any]], wanted: dict[str, Any]) -> dict[str, Any] | None:
        # After a reset the state settles again, and a control is taken only once the page shows the
        # same controls in the same places as the settled state, so a page still rendering never
        # lends one control's position to another.
        want = shape(state)
        deadline = monotonic_ns() + max(settle_ms, 0) * 1_000_000
        while True:
            # Every snapshot taken is itself settled, so a placeholder briefly in the right shape
            # is never accepted.
            listed = await settled(deadline)
            if shape(listed) == want:
                return next((c for c in listed if same(c, wanted)), None)
            if not left_ms(deadline):
                return None

    unavailable = {"status": "unavailable", "reason": "the route redirected"}
    if not await restart():
        return unavailable
    initial = await settled()
    if not initial:
        return {"status": "failed", "answered": {},
                "failures": [{"tab": None, "index": None, "kind": None, "reason": "no control found"}]}
    tabs = [c for c in initial if c["kind"] == "tab" and not c["selected"] and not c["disabled"]]
    failures: list[dict[str, Any]] = []
    answered: dict[str, int] = {}

    async def visit(tab: dict[str, Any] | None) -> str:
        """Reset and open the tab state: "open", "redirected", or "tab missing"."""
        if not await restart():
            return "redirected"
        if tab is not None:
            match = await find_after_reset(initial, tab)
            if match is None:
                return "tab missing"
            await page.locator(f'[data-mozaiks-control="{match["index"]}"]').click(timeout=5000)
        return "open"

    def record(control: dict[str, Any], tab: dict[str, Any] | None, reason: str) -> None:
        failures.append({"tab": tab["index"] if tab else None, "index": control["index"],
                         "kind": control["kind"], "reason": reason})

    for tab in (None, *tabs):
        listed = initial
        if tab is not None:
            opened = await visit(tab)
            if opened == "redirected":
                return unavailable
            if opened == "tab missing":
                # A tab that is gone after a reset is a failure of this page, not an unverified run.
                record(tab, None, "changed between resets")
                continue
            listed = await settled()
        for control in listed:
            # Tabs answer below; controls outside tab panels were covered in the first view.
            if control["kind"] == "tab" or (tab is not None and not control.get("inTabpanel")):
                continue
            if control["disabled"]:
                if not control["reason"]:
                    record(control, tab, "disabled without a visible reason")
                continue
            opened = await visit(tab)
            if opened == "redirected":
                return unavailable
            if opened == "tab missing":
                record(control, tab, "its tab changed between resets")
                continue
            target = await find_after_reset(listed, control)
            if target is None:
                record(control, tab, "changed between resets")
                continue
            result = await _click_and_classify(page, target["index"], timeout_ms=timeout_ms, settle_ms=settle_ms)
            if result.get("answer"):
                answered[result["answer"]] = answered.get(result["answer"], 0) + 1
            else:
                record(control, tab, str(result.get("reason") or "no answer"))
    for tab in tabs:
        if await visit(None) == "redirected":
            return unavailable
        match = await find_after_reset(initial, tab)
        result = await _click_and_classify(page, match["index"], timeout_ms=timeout_ms, settle_ms=settle_ms) if match else {}
        if result.get("answer"):
            answered["tab"] = answered.get("tab", 0) + 1
        else:
            record(tab, None, str(result.get("reason") or "tab missing"))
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
