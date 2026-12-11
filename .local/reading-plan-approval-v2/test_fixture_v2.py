from copy import deepcopy
import json

import pytest

from fixture_v2 import BOOKS, MODEL_REQUEST_LIMIT, plan_from_admitted_book, reader_identities, realm_with_readers


def dialogue(book, marker):
    return [
        {"role": "user", "content": "Make a short reading plan."},
        {"role": "assistant", "tool_calls": [{
            "id": "read-1", "function": {"name": "read_owned_book", "arguments": json.dumps({"book_id": book})},
        }]},
        {"role": "tool", "tool_call_id": "read-1", "content": json.dumps({"book_id": book, "marker": marker})},
    ]


@pytest.mark.parametrize("book", BOOKS)
def test_both_synthetic_plans_derive_from_owned_tool_context(book):
    plan = plan_from_admitted_book(book, dialogue(book, BOOKS[book]), "read-1")
    assert plan["book_id"] == book
    assert BOOKS[book] in plan["proposal"]["reading_plan"]
    assert all(marker not in plan["proposal"]["reading_plan"] for key, marker in BOOKS.items() if key != book)


@pytest.mark.parametrize("defect", ["peer_marker", "prompt_marker", "wrong_call", "missing_result", "unknown_book"])
def test_model_context_fails_closed(defect):
    book, peer = BOOKS
    messages = dialogue(book, BOOKS[book])
    if defect == "peer_marker":
        messages[-1]["content"] = json.dumps({"book_id": book, "marker": BOOKS[peer]})
    elif defect == "prompt_marker":
        messages[0]["content"] = BOOKS[book]
    elif defect == "wrong_call":
        messages[-1]["tool_call_id"] = "other-call"
    elif defect == "missing_result":
        messages.pop()
    else:
        book = "unrecognized-book"
    with pytest.raises(ValueError):
        plan_from_admitted_book(book, messages, "read-1")


def test_independent_synthetic_readers_receive_no_administration():
    baseline = {"users": [{"id": "owner", "username": "fixture-owner"}], "clients": []}
    original = deepcopy(baseline)
    readers = reader_identities()
    realm = realm_with_readers(baseline, readers)
    assert baseline == original
    assert realm["clients"] == original["clients"]
    assert len({user["id"] for user in realm["users"]}) == 3
    assert all(not ({"realmRoles", "clientRoles", "serviceAccountClientId"} & user.keys())
               for user in realm["users"][1:])
    assert MODEL_REQUEST_LIMIT == 3 * 3
    readers[1]["subject"] = "owner"
    with pytest.raises(ValueError, match="independent"):
        realm_with_readers(baseline, readers)


def test_v2_surface_uses_selected_row_and_read_only_permissions():
    from pathlib import Path
    import yaml
    from selected_book_surface import materialize_selected_book_surface

    original = Path(__file__).resolve().parents[1] / "reading-plan-approval" / "variant.zip"
    patch = materialize_selected_book_surface(original.read_bytes())
    from mozaiksai.core.runtime.app.page_schema import AppPageSchema

    page = yaml.safe_load(patch["ui/pages/books.yaml"])
    AppPageSchema.model_validate(page)
    header, table = page["sections"]
    assert "actions" not in header["config"]
    action, = table["config"]["actions"]
    assert action["requires_selection"] is True
    assert action["context_variables"] == {"book_id": "{selected_row.book_id}"}
    module = yaml.safe_load(patch["modules/books/module.yaml"])
    for action in module["actions"][-2:]:
        assert action["api_surface"] == "public_readonly"
        assert action["permissions"] == ["books.list_books"]
    compile(patch["modules/books/backend/handler.py"], "synthetic-books", "exec")
    with pytest.raises(ValueError, match="digest"):
        materialize_selected_book_surface(b"unverified archive")


@pytest.mark.asyncio
async def test_read_tool_uses_selected_book_and_live_dispatch(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from read_owned_book import read_owned_book
    import read_owned_book as read_tool

    book, other = BOOKS
    dispatch = AsyncMock(return_value=SimpleNamespace(success=True, data={"book_id": book, "marker": BOOKS[book]}))
    monkeypatch.setattr(read_tool, "dispatch_workflow_module_action", dispatch)
    with pytest.raises(PermissionError, match="workflow run"):
        await read_owned_book(other, {"book_id": book})
    dispatch.assert_not_awaited()
    assert await read_owned_book(book, {"book_id": book}) == {"book_id": book, "marker": BOOKS[book]}
    dispatch.assert_awaited_once_with("books", "read_owned_book", {"book_id": book})
    dispatch.return_value = SimpleNamespace(success=True, data={"book_id": book, "marker": None})
    with pytest.raises(PermissionError, match="unavailable"):
        await read_owned_book(book, {"book_id": book})
