"""Resolve backend changes against the host's generated checks in a second domain."""

import pytest
from pydantic import ValidationError

from factory_app.workflows.AppGenerator.tools.record_checks import compile_record_checks
from mozaiksai.core.app_context import (
    AppJourneyCatalog,
    JourneyActionCoverage,
    build_graph_snapshot_identity,
    index_file_map,
    report_journey_impact,
)
from tests.test_generated_record_checks import ENDPOINT, IDS, MODULE, _files, documents  # noqa: F401

BACKEND = "modules/library/backend/"
REPO = BACKEND + "repo.py"
SERVICE = BACKEND + "service.py"
HANDLER = BACKEND + "handler.py"
BASE = BACKEND + "base_handler.py"
SOURCES = {
    HANDLER: """from .base_handler import LibraryBase
class Library(LibraryBase):
    async def update_book(self, ctx, **values):
        from . import service
        return await service.update_book(ctx, values)

    async def create_book(self, ctx, **values):
        from . import service
        return await service.create_book(ctx, values)
""",
    BASE: """class LibraryBase:
    async def list_books(self, ctx, **params):
        from . import service
        return await service.list_books(ctx, params["page"], params["page_size"], params["search"])
""",
    SERVICE: """async def list_books(ctx, page, page_size, search):
    from . import repo
    return await repo.list_books(ctx, page, page_size, search)

async def update_book(ctx, values):
    from . import repo
    return await repo.update_book(ctx, values)

async def create_book(ctx, values):
    from . import repo
    return await repo.create_book(ctx, values)
""",
    REPO: """async def list_books(ctx, page, page_size, search):
    filters = {}
    if search:
        filters["name"] = search
    return filters

async def update_book(ctx, values):
    return dict(values)

async def create_book(ctx, values):
    return values.copy()
""",
}
FILTER = 'filters["name"] = search'
BROKEN = 'filters["name"] = search.upper()'
EDITS = {"books-edit-name", "books-edit-stage"}


@pytest.fixture
def library(documents):  # noqa: F811
    return {**_files(documents), **SOURCES}


def compare(files, old=FILTER, new=BROKEN, *, path=REPO, coverage_change=None, portable=False):
    def index(source, version):
        return index_file_map(app_id="library-demo", artifact_version_id=version, file_map=source)

    before = index(files, "before")
    assert files[path].count(old) == 1
    changed = {**files, path: files[path].replace(old, new)}
    after = index(changed, "after")
    catalog = compile_record_checks(files, before).catalog
    assert catalog == compile_record_checks(changed, after).catalog
    if portable:
        catalog = AppJourneyCatalog.from_document(catalog.to_document())
    actions = {key: (ENDPOINT + "list_books",) for key in IDS}
    actions["books-create"] += (ENDPOINT + "create_book",)
    for key in EDITS:
        actions[key] += (ENDPOINT + "update_book",)
    coverage = JourneyActionCoverage(
        app_id=before.app_id, artifact_version_id=before.artifact_version_id,
        graph_digest=build_graph_snapshot_identity(before.app_context_graph).identity_digest,
        catalog_sha256=catalog.catalog_sha256, independent=True, passing_journey_ids=tuple(sorted(IDS)),
        action_paths_by_journey=actions, form_section_ids_by_journey={key: () for key in IDS},
    )
    if coverage_change:
        coverage = coverage_change(coverage)
    return report_journey_impact(catalog, candidate=after, baseline=before, baseline_coverage=coverage)


def test_guarded_filter_selects_only_the_generated_search(library):
    result = compare(library)
    assert result.selection.reason == "impact" and result.warnings == ()
    assert result.selection.journey_ids == ("books-search",)
    hit, = next(row for row in result.journeys if row.reason == "affected").matches
    assert hit.matched_node_id == "action:library_list_books"
    assert hit.relationships == ("contains", "declares")


def test_generated_keyword_forwarding_and_conjunctive_search_guard(library):
    library[HANDLER] += """
    async def list_books(self, ctx, *, page=1, page_size=20, search=None):
        from . import service
        return await service.list_books(ctx, page=page, page_size=page_size, search=search)
"""
    library[BASE] = "class LibraryBase: pass"
    library[SERVICE] = library[SERVICE].replace(
        "repo.list_books(ctx, page, page_size, search)", "repo.list_books(ctx, page=page, page_size=page_size, search=search)",
    )
    library[REPO] = library[REPO].replace("ctx, page", "ctx, *, page").replace(
        "if search:", "fields = ['name']\n    if search and fields:",
    )
    assert compare(library).selection.journey_ids == ("books-search",)


@pytest.mark.parametrize(("path", "old", "new"), [
    (REPO, "dict(values)", "dict()"),
    (SERVICE, "repo.update_book(ctx, values)", "repo.update_book(ctx, {})"),
    (HANDLER, "service.update_book(ctx, values)", "service.update_book(ctx, {})"),
])
def test_edit_action_shared_by_two_checks(library, path, old, new):
    result = compare(library, old, new, path=path)
    assert set(result.selection.journey_ids) == EDITS
    assert {m.matched_node_id for r in result.journeys for m in r.matches} == {"action:library_update_book"}


@pytest.mark.parametrize("receiver", ["self", "super()"])
def test_inherited_handler_reused_by_another_action_keeps_the_page(library, receiver):
    handler = library[HANDLER]
    start = handler.index("    async def update_book")
    end = handler.index("    async def create_book")
    library[BASE] += handler[start:end]
    library[HANDLER] = handler[:start] + handler[end:].replace(
        "return await service.create_book", f"await {receiver}.update_book(ctx, **values)\n        return await service.create_book",
    )
    result = compare(library, "service.update_book(ctx, values)", "service.update_book(ctx, {})", path=BASE)
    assert set(result.selection.journey_ids) == IDS


@pytest.mark.parametrize(("old", "new"), [
    ("values.copy()", "{}"),  # Setup writes reach create even outside the UI flow.
    ("return filters", "return {}"),
    ("if search:", "if not search:"),
    (FILTER, BROKEN + "\n    page_size = 0"),
    ("return dict(values)", "return dict(values)\n\nasync def more(): pass"),
])
def test_shared_dependencies_and_structural_edits_do_not_narrow(library, old, new):
    assert set(compare(library, old, new).selection.journey_ids) == IDS


@pytest.mark.parametrize("change", [
    lambda c: None,
    lambda c: c.model_copy(update={"graph_digest": "stale"}),
    lambda c: c.model_copy(update={"independent": False}),
    lambda c: c.model_copy(update={"action_paths_by_journey": {**c.action_paths_by_journey, "books-edit-name": ()}}),
])
def test_missing_coverage_keeps_page_matches(library, change):
    assert set(compare(library, coverage_change=change).selection.journey_ids) == IDS


def test_authored_catalog_cannot_claim_generated_search(library):
    assert set(compare(library, portable=True).selection.journey_ids) == IDS
    catalog = compile_record_checks(library, index_file_map(
        app_id="library-demo", artifact_version_id="before", file_map=library,
    )).catalog
    data = catalog.model_dump(mode="json")
    data["journeys"][0]["filtered"] = True
    with pytest.raises(ValidationError):
        AppJourneyCatalog.model_validate(data)


@pytest.mark.parametrize(("path", "old", "new"), [
    (SERVICE, "repo.list_books(ctx, page, page_size, search)", "repo.list_books(ctx, page, page_size, 'constant')"),
    (BASE, 'params["search"]', 'params["page"]'),
    (BASE, "from . import service", "from . import service\n        params['search'] = 'always'"),
    (REPO, "filters = {}", "search = 'constant'\n    filters = {}"),
    (REPO, "filters = {}", "match 'forced':\n        case search: pass\n    filters = {}"),
    (HANDLER, "Library(LibraryBase)", "Library"),
    (HANDLER, "class Library(LibraryBase):", "class Library(LibraryBase):\n    list_books = None"),
    (SERVICE, "return await repo.update_book", "await repo.list_books(ctx, 1, 10, 'a')\n    return await repo.update_book"),
    (SERVICE, "return await repo.update_book", "alias = repo.list_books\n    await alias(ctx, 1, 10, 'a')\n    return await repo.update_book"),
    (SERVICE, "return await repo.update_book", "await getattr(repo, 'list_books')(ctx, 1, 10, 'a')\n    return await repo.update_book"),
    (BASE, "class LibraryBase:", "class LibraryBase:\n    async def list_books(self): pass"),
    (MODULE, "handler_method: list_books", "handler_method: alternate"),
])
def test_unproved_filter_dependencies_keep_broad_matches(library, path, old, new):
    assert old in library[path]
    library[path] = library[path].replace(old, new)
    assert set(compare(library).selection.journey_ids) == IDS
