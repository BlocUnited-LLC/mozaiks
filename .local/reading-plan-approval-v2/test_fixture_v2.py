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


def test_sequential_v2_model_uses_both_readers_and_rejects_tenth(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.with_name("reading-plan-approval")))
    from scripted_model import MODEL, Model
    from scripted_model_v2 import JOURNEYS, ModelV2, reply_v2

    assert Model.request_limit == 8 and ModelV2.request_limit == MODEL_REQUEST_LIMIT == 9
    tools = [{"function": {"name": name}} for name in ("read_owned_book", "approve_plan")]

    def request(messages, index):
        return reply_v2({"model": MODEL, "tools": tools, "messages": messages}, index)["choices"][0]["message"]

    for journey, book in enumerate(JOURNEYS):
        index = journey * 3 + 1
        messages = [{"role": "user", "content": "Make a short reading plan."}]
        read = request(messages, index)
        result = {
            "role": "tool", "tool_call_id": read["tool_calls"][0]["id"],
            "content": json.dumps({"book_id": book, "marker": BOOKS[book]}),
        }
        messages.extend([read, result])
        approval = request(messages, index + 1)
        assert BOOKS[book] in approval["tool_calls"][0]["function"]["arguments"]
        peer = next(key for key in BOOKS if key != book)
        wrong = {**result, "content": json.dumps({"book_id": book, "marker": BOOKS[peer]})}
        with pytest.raises(ValueError, match="foreign"):
            request([*messages[:-1], wrong], index + 1)
        terminal = {
            "role": "tool", "tool_call_id": approval["tool_calls"][0]["id"], "content": "null",
        }
        messages.extend([approval, terminal])
        assert BOOKS[book] in request(messages, index + 2)["content"]
    with pytest.raises(ValueError, match="ceiling"):
        request(messages, 10)


def test_independent_receipt_checks_cancel_save_and_replay():
    from durable_receipt import verify_book_snapshots

    book_a, book_b = BOOKS
    initial = {
        book_a: ("synthetic-a", None, 0),
        book_b: ("synthetic-b", None, 0),
    }
    rows = [
        {"book_id": key, "user_id": subject, "marker": BOOKS[key],
         "reading_plan": plan, "committed_plan_writes": writes}
        for key, (subject, plan, writes) in initial.items()
    ]
    verify_book_snapshots(rows, initial)
    expected = {book_a: ("synthetic-a", "Plan A", 1), book_b: ("synthetic-b", "Plan B", 1)}
    rows[0].update(reading_plan="Plan A", committed_plan_writes=1)
    rows[1].update(reading_plan="Plan B", committed_plan_writes=1)
    verify_book_snapshots(rows, expected)
    duplicate = {**rows[0], "committed_plan_writes": 2}
    with pytest.raises(ValueError, match="state mismatch"):
        verify_book_snapshots([duplicate, rows[1]], expected)
    foreign = {**rows[0], "user_id": "synthetic-b"}
    with pytest.raises(ValueError, match="state mismatch"):
        verify_book_snapshots([foreign, rows[1]], expected)


def test_public_browser_receipt_requires_exact_v2_phase(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.with_name("reading-plan-approval")))
    from callback_supervisor import browser_receipt

    old = json.dumps({"phase": "authorized_preview_read", "signedCallback": True, "ownerRead": True})
    assert browser_receipt(old)
    assert not browser_receipt(old, expected_phase="v2_confirm")
    assert not browser_receipt('{"phase":"v2_seed","status":"passed"}', expected_phase="v2_confirm")
    assert browser_receipt('{"phase":"v2_confirm","status":"passed"}', expected_phase="v2_confirm")


def test_v2_diagnostics_allow_only_fixed_milestones_and_bounded_http(monkeypatch, capsys):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.with_name("reading-plan-approval")))
    from callback_supervisor import browser_receipt
    from ubuntu_job import safe_callback_receipts

    evidence = [
        {"phase": "v2_workflow_trigger", "httpStatus": 403, "detail": "redacted"},
        {"phase": "v2_workflow_trigger", "status": "failed", "category": "assertion"},
        {"phase": "v2_reload_readback", "httpStatus": 770},
        {"phase": "v2_approval_heading", "status": "failed", "category": "raw output"},
    ]
    assert not browser_receipt("\n".join(map(json.dumps, evidence)), expected_phase="v2_cancel")
    receipts = list(safe_callback_receipts(capsys.readouterr().out + "reading_plan_v2_model_requests=3 admitted=2\n"))
    assert receipts == [
        "reading_plan_v2_workflow_trigger_http=403",
        "reading_plan_browser_error=v2_workflow_trigger category=assertion",
        "reading_plan_browser_phase=v2_workflow_trigger result=failed",
        "reading_plan_browser_phase=v2_approval_heading result=failed",
        "reading_plan_v2_model_requests=3 admitted=2",
    ]


@pytest.mark.parametrize(("fault", "phase", "category", "status"), [
    ("login", "v2_seed_owner_login", "timeout", None),
    ("token", "v2_seed_reader_a_token", "assertion", 401),
    ("insert", "v2_seed_reader_b_insert", "assertion", 403),
])
def test_seed_browser_failure_survives_both_filters(monkeypatch, capsys, fault, phase, category, status):
    from pathlib import Path
    import shutil
    import subprocess

    node = shutil.which("node")
    assert node, "the composed browser fixture requires Node"
    fixture = Path(__file__).resolve().parent
    monkeypatch.syspath_prepend(str(fixture.with_name("reading-plan-approval")))
    from callback_supervisor import browser_receipt
    from ubuntu_job import safe_callback_receipts

    script = """
import {exerciseReaderV2} from DRIVER;
let contexts = 0;
const fault = FAULT;
const browser = {newContext: async () => {
  const index = contexts++;
  return {newPage: async () => ({
    goto: async () => ({status: () => 200}),
    waitForURL: async () => {},
    waitForFunction: async () => {},
    getByRole: () => ({click: async () => {
      if (fault === 'login' && index === 0) throw Object.assign(new Error('do not forward'), {name:'TimeoutError'});
    }}),
    locator: () => ({fill: async () => {}, click: async () => {}}),
    waitForResponse: async () => ({status: () => fault === 'token' && index === 1 ? 401 : 200}),
    evaluate: async (_, payload) => ({
      status: fault === 'insert' && index === 2 ? 403 : 200,
      data: {book_id: payload.fields.book_id, detail: 'do not forward'},
    }),
  })};
}};
const readers=['a','b'].map(x=>({subject:x,username:'fixture-reader-'+x,password:'test-only',book_id:'fixture-reader-'+x+'-book'}));
try {
  await exerciseReaderV2({browser,origin:'http://127.0.0.1:3000',issuer:'http://127.0.0.1:18182/realms/native-fixture',
    actor:{subject:'owner'},readers,mode:'seed'});
} catch {
  console.error(JSON.stringify({phase:'v2_seed', status:'failed'}));
  process.exitCode=1;
}
if (contexts !== 3) process.exitCode=9;
"""
    script = script.replace("DRIVER", json.dumps((fixture / "reader-v2.mjs").as_uri())).replace("FAULT", json.dumps(fault))
    run = subprocess.run([node, "--input-type=module", "-"], input=script, text=True,
                         capture_output=True, timeout=10, check=False)
    assert run.returncode == 1
    assert not browser_receipt(run.stdout, expected_phase="v2_seed")
    assert not browser_receipt(run.stderr, expected_phase="v2_seed")
    receipt = list(safe_callback_receipts(capsys.readouterr().out))
    assert f"reading_plan_browser_error={phase} category={category}" in receipt
    assert f"reading_plan_browser_phase={phase} result=failed" in receipt
    assert "reading_plan_browser_phase=v2_seed result=failed" in receipt
    assert sum("category=" in row for row in receipt) == 1
    assert all("do not forward" not in row and "test-only" not in row for row in receipt)
    if status is not None:
        assert f"reading_plan_{phase}_http={status}" in receipt
