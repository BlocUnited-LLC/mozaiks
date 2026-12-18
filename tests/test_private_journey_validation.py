"""Authenticated journeys require real permission outcomes and never run installed checks."""

import json
from collections import OrderedDict
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from factory_app.workflows.AppGenerator.tools import (
    browser_validation,
    journey_validation,
    private_browser,
)
from mozaiksai.core.app_context import AppJourney, AppJourneyCatalog
from mozaiksai.core.runtime.app.paths import APP_JOURNEY_CATALOG_PATH
from mozaiksai.core.sandbox.preview_identity import validate_key
from tests.test_factory_journey_validation import IMAGE, _context
from tests.test_private_record_bindings import private_bundle


@pytest.mark.parametrize(("status", "code", "action", "expected"), [
    (403, "PERMISSION_DENIED", "update_book", True),
    (404, "RECORD_NOT_FOUND", "update_book", True),
    (404, "ACTION_NOT_FOUND", "update_book", False),
    (403, "PERMISSION_DENIED", "another_action", False),
    (401, "PERMISSION_DENIED", "update_book", False),
    (200, "PERMISSION_DENIED", "update_book", False),
    (500, "EXECUTION_ERROR", "update_book", False),
])
async def test_only_a_denied_request_for_the_intended_record_action_counts(status, code, action, expected):
    detail = {"error_code": code, "action": action, "module": "library"}
    observer = SimpleNamespace(evaluate=AsyncMock(return_value=[status, {"detail": detail}]))
    actor = private_browser._Actor("fixture", None, observer, "never-log-this")
    assert "never-log-this" not in repr(actor)
    request = actor.request("/api/modules/library/update_book", {"id": "one"}, denied=True)
    if expected:
        assert await request == {"detail": detail}
    else:
        with pytest.raises(AssertionError):
            await request


@pytest.mark.parametrize("expected", [0, 1])
async def test_private_list_rejects_stale_or_extra_rendered_rows(expected):
    ui = Mock()
    total = ui.get_by_text.return_value
    total.wait_for = AsyncMock()
    ui.locator.return_value.count = AsyncMock(return_value=expected + 1)
    with pytest.raises(AssertionError, match="Rendered rows"):
        await private_browser._rendered_count(ui, expected)
    ui.get_by_text.assert_called_once_with(f"{expected} results", exact=True)
    total.wait_for.assert_awaited_once_with(state="visible")
    ui.locator.assert_called_once_with("tbody tr")


@pytest.mark.parametrize("problem", ["duplicate", "owner", "record", "total", "edited", "hidden"])
def test_private_rows_must_match_persisted_ids_owner_content_and_total(problem):
    page = SimpleNamespace(record_key="book_id")
    rows = [{"book_id": str(i), "user_id": "owner", "name": f"Book {i}"} for i in range(2)]
    actual = {"items": [row.copy() for row in reversed(rows)], "total": 2}
    private_browser._check_rows(page, actual, rows)
    if problem == "total":
        actual["total"] = 3
    elif problem == "hidden":
        rows.pop()
    else:
        actual["items"][0].update({
            "duplicate": {"book_id": "0"}, "record": {"book_id": "unknown"},
            "owner": {"user_id": "reader"}, "edited": {"name": "changed"},
        }[problem])
    with pytest.raises(AssertionError):
        private_browser._check_rows(page, actual, rows)


@pytest.mark.parametrize("outcome", ["pass", "denial_missing", "issuer_unavailable"])
@pytest.mark.parametrize("authored", [True, False])
async def test_private_evidence_is_generated_only_and_never_promotes_an_authored_goal(monkeypatch, outcome, authored):
    files = private_bundle()
    if authored:
        files[APP_JOURNEY_CATALOG_PATH] = AppJourneyCatalog(app_id="library", journeys=(AppJourney(
            journey_id="books-sharing", task="Invite a reviewer", starting_state="Draft",
            success_criterion="Reviewer notified", start_route="/books",
        ),)).to_document()
    context = _context(files, build="original")
    context["run_build_binding"]["target_app_id"] = "library"
    plugins = Mock(side_effect=AssertionError("No installed callback may receive private access"))
    monkeypatch.setattr(journey_validation, "entry_points", plugins)
    monkeypatch.setattr(journey_validation, "_observed", OrderedDict())
    prepared = []

    @asynccontextmanager
    async def preview(data, image, context, *, validation_key):
        validate_key(validation_key)
        prepared.append(validation_key)
        if outcome == "issuer_unavailable":
            raise RuntimeError("sensitive details")
        yield "test-session"

    @asynccontextmanager
    async def browser(session):
        yield object()

    async def run(instance, check, version, fields):
        assert isinstance(check, private_browser.PrivateCheck)
        if outcome == "denial_missing":
            raise AssertionError("sensitive details")
        page = check.page
        return (page.create.href, page.list_href), (page.create.section,)

    monkeypatch.setattr(browser_validation, "sealed_preview", preview)
    monkeypatch.setattr(browser_validation, "preview_browser", browser)
    monkeypatch.setattr(journey_validation, "_run_check", run)
    result = await journey_validation.observe_journeys(files, IMAGE, context, {})
    plugins.assert_not_called()
    assert len(prepared) == 1
    assert prepared[0] not in json.dumps(result) and "sensitive details" not in json.dumps(result)
    if authored:
        assert result["status"] == "unavailable" and "coverage" not in result
        result = result["generated"]
    assert result["check_source"] == "generated_private"
    assert result["status"] == {"pass": "passed", "denial_missing": "failed", "issuer_unavailable": "unverified"}[outcome]
    assert ("coverage" in result) == (outcome == "pass")
    assert bool(journey_validation._observed) == (outcome == "pass")


async def test_private_snapshot_rejects_installed_suite_and_mismatched_target(monkeypatch):
    files = private_bundle()
    context = _context(files, build="original")
    preview = Mock()
    monkeypatch.setattr(browser_validation, "sealed_preview", preview)
    with pytest.raises(ValueError, match="target"):
        await journey_validation.observe_journeys(files, IMAGE, context, {})
    catalog = journey_validation._snapshot(files, "library", "original", None).generated.catalog
    files[APP_JOURNEY_CATALOG_PATH] = catalog.to_document()
    with pytest.raises(ValueError, match="Ineligible"):
        journey_validation._snapshot(files, "library", "original", catalog)
    preview.assert_not_called()
