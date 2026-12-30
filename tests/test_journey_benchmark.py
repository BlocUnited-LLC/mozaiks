"""The operator's preview counts gestures and never trusts a model-supplied score."""

import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from factory_app.workflows._shared.benchmarks import RECORD_FIXTURE, BenchmarkSpec
from factory_app.workflows.AppGenerator.tools import (
    browser_validation,
    journey_benchmark,
    journey_validation,
    record_browser,
)
from tests import test_generated_record_checks as books
from tests.test_document_revision_baseline import _record
from tests.test_factory_journey_validation import IMAGE, _context, _validate

documents = books.documents
pytestmark = pytest.mark.asyncio

SPEC = BenchmarkSpec(task="Add two books to the shelf", fixture=RECORD_FIXTURE, metric="actions",
                     max_value=3, journey_id="books-create")


def _approval(monkeypatch, **changes):
    payload = {"app_id": "library-demo", "status": "approved", "review_id": "review",
               "build_id": "original", "build_registry_id": "registry", "benchmark": SPEC.model_dump(), **changes}
    concept = _record("concept", "selected", payload)
    design = _record("design_docs", "design", {}, inputs={"concept": concept.id})
    for row in (concept, design):
        row.app_id = "library-demo"
    records = {row.id: row for row in (concept, design)}
    store = SimpleNamespace(get_build_record=AsyncMock(
        side_effect=lambda *, app_id, build_record_id: records.get(build_record_id)))
    monkeypatch.setattr(journey_benchmark, "get_artifact_store", lambda: store)
    return concept


def _run(files, build="original"):
    context = _context(files, build=build, owner="user_123")
    context["run_build_binding"]["target_app_id"] = "library-demo"
    if build == "original":
        context["design_docs_artifact_version_id"] = "design"
    context["concept_blueprint"] = {"benchmark": {**SPEC.model_dump(), "max_value": 1_000}}
    return context


def _probe(monkeypatch, *, persisted=True):
    """Stub only the browser interactions, with independent reads before and after reload."""
    expected = SimpleNamespace(to_have_count=AsyncMock(), to_be_visible=AsyncMock(), to_have_value=AsyncMock())
    monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(expect=lambda _: expected))
    monkeypatch.setattr(record_browser.secrets, "token_hex", lambda n: "aabbccdd")
    controls = Mock(fill=AsyncMock())
    controls.locator.return_value.get_by_role.return_value.click = AsyncMock()
    origin = "http://127.0.0.1:3000"
    data = {"items": [{"book_id": i, "name": name + "aabbccdd", "stage": "available"}
                      for i, name in enumerate(("sun", "elm"))], "total": 2}
    empty = {"items": [], "total": 0}

    @asynccontextmanager
    async def sent(*args, **kwargs):
        yield SimpleNamespace(value=AsyncMock(return_value=SimpleNamespace(ok=True))())

    ui = Mock(url=origin + "/shelf", goto=AsyncMock(), reload=AsyncMock(), expect_response=sent)
    observer = Mock(url=origin + "/api/shell-config", goto=AsyncMock(return_value=SimpleNamespace(ok=True)),
                    evaluate=AsyncMock(side_effect=[empty, data, data if persisted else empty]))
    return SimpleNamespace(page=ui, observer=observer, field=AsyncMock(return_value=controls), origin=origin)


@pytest.mark.parametrize("persisted", [False, True])
async def test_count_completed_gestures_and_verify_persistence(monkeypatch, documents, persisted):
    _, checks = books._index_and_compile(documents)
    counts = {}
    check = checks.checks(action_counts=counts)["books-create"]
    probe = _probe(monkeypatch, persisted=persisted)
    assert await check(probe) is persisted
    assert counts == {"books-create": 4}
    assert probe.observer.evaluate.await_count == 3
    probe.page.reload.assert_awaited_once()


@pytest.mark.parametrize("selector", ["books-create", "@unique-create"])
async def test_saved_journey_and_matched_refinement_use_the_same_approved_task(monkeypatch, documents, selector):
    spec = BenchmarkSpec.model_validate({**SPEC.model_dump(), "journey_id": selector})
    _approval(monkeypatch, benchmark=spec.model_dump())
    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    monkeypatch.setattr(browser_validation, "check_generated_ui", AsyncMock(return_value={"status": "passed", "checks": 1}))
    monkeypatch.setattr(journey_validation, "_observed", {})

    @asynccontextmanager
    async def session(*args):
        yield object()

    async def run(instance, check, digest, fields):
        page, operation, _ = check.args
        if operation == "create":
            assert await check(_probe(monkeypatch))
            return (page.create_href, page.list_href), (page.create_section,)
        if operation == "edit":
            return (page.edit_href, page.list_href), (page.edit_section,)
        return (page.list_href,), ()

    monkeypatch.setattr(browser_validation, "sealed_preview", session)
    monkeypatch.setattr(browser_validation, "preview_browser", session)
    monkeypatch.setattr(journey_validation, "_run_check", run)
    files = books._files(documents)
    context = _run(files)
    original = await _validate(context)
    trial = original["benchmark"]
    assert trial["target"] == "missed" and trial["correct"] and trial["value"] == 4
    assert trial["concept_record_id"] == "selected" and trial["protocol_id"] == spec.fingerprint
    assert trial["journey_id"] == "books-create"
    assert original["status"] == "passed" and context["app_validation_status"] == "passed"
    previous = SimpleNamespace(
        id="av_selected", canonical_inputs_version={"design_docs": "design"},
        commit_metadata=SimpleNamespace(metadata={"build_id": "original",
                                                 "app_validation_result": context["app_validation_result"]}),
    )
    monkeypatch.setattr(journey_validation, "read_revision_source", AsyncMock(return_value=(previous, files)))
    next_trial = (await _validate(_run(files, "revision")))["benchmark"]
    assert next_trial["build_id"] == "revision" and next_trial["comparison"]["verdict"] == "unchanged"
    original["benchmark"] = "invalid"
    unknown = (await _validate(_run(files, "later")))["benchmark"]
    assert unknown["target"] == "missed" and unknown["comparison"]["verdict"] == "inconclusive"
    original["benchmark"] = trial
    original["archive_sha256"] = "changed"
    replay = (await _validate(_run(files, "next")))["benchmark"]
    assert replay["target"] == "missed" and replay["comparison"]["verdict"] == "inconclusive"


@pytest.mark.parametrize("damage", ["status", "build_registry_id", "build_id", "app_id", "digest", "owner", "manual"])
async def test_unapproved_or_unrelated_input_cannot_produce_a_trial(monkeypatch, damage):
    concept = _approval(monkeypatch, **({damage: "other"} if damage not in {"owner", "digest", "manual"} else {}))
    if damage == "owner":
        concept.commit_metadata.author_user_id = "another"
    elif damage == "digest":
        concept.commit_metadata.metadata["summary_payload"]["benchmark"]["max_value"] = 77
    elif damage == "manual":
        _approval(monkeypatch, benchmark={**SPEC.model_dump(), "journey_id": None, "fixture": "manual"})
    result = {"build_id": "original", "check_source": "generated", "passed": ["books-create"]}
    await journey_benchmark.attach_benchmark(_run({}), result, {"books-create": 4}, image=IMAGE,
                                             previous=None, matched=False, compiled=None)
    assert "benchmark" not in result


@pytest.mark.parametrize(("state", "source", "counts", "target"), [
    ("failed", "generated", {"books-create": 2}, "missed"),
    ("failed", "generated", {}, "missed"),
    ("unverified", "generated", {"books-create": 2}, "unverified"),
    ("passed", "generated", {"books-search": 2}, "unverified"),
    ("passed", "generated_private", {"books-create": 2}, "unverified"),
])
async def test_unknown_and_incorrect_are_distinct(monkeypatch, documents, state, source, counts, target):
    _approval(monkeypatch)
    _, compiled = books._index_and_compile(documents)
    result = {"build_id": "original", "check_source": source, "passed": [], "failed": [], state: ["books-create"]}
    await journey_benchmark.attach_benchmark(_run({}), result, counts, image=IMAGE, previous=None, matched=False,
                                             compiled=compiled)
    assert result["benchmark"]["target"] == target


async def test_auto_selection_cannot_cherry_pick_one_successful_edit(monkeypatch, documents):
    _approval(monkeypatch, benchmark={**SPEC.model_dump(), "journey_id": "@unique-edit"})
    _, compiled = books._index_and_compile(documents)
    assert compiled.benchmark_journey("@unique-search") == "books-search"
    assert compiled.benchmark_journey("@unique-edit") is None
    assert compiled.benchmark_journey("books-edit-name") == "books-edit-name"
    assert compiled.benchmark_journey("books-list") is None
    result = {"build_id": "original", "check_source": "generated",
              "passed": ["books-edit-name"], "failed": ["books-edit-stage"]}
    await journey_benchmark.attach_benchmark(_run({}), result, {"books-edit-name": 3}, image=IMAGE,
                                             previous=None, matched=False, compiled=compiled)
    assert result["benchmark"]["target"] == "unverified"
