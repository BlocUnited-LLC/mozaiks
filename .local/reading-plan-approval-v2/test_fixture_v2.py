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
    ("none", None, None, None),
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
let authenticated = 0;
let inserts = 0;
let foreignWrites = 0;
const fault = FAULT;
const browser = {newContext: async () => {
  if (contexts !== authenticated) throw new Error("overlapping sign-ins");
  const index = contexts++;
  return {newPage: async () => ({
    goto: async () => ({status: () => 200}),
    waitForURL: async () => {},
    waitForFunction: async () => { authenticated++; },
    getByRole: () => ({click: async () => {
      if (fault === 'login' && index === 0) throw Object.assign(new Error('do not forward'), {name:'TimeoutError'});
    }}),
    locator: () => ({fill: async () => {}, click: async () => {}}),
    waitForResponse: async () => ({status: () => fault === 'token' && index === 1 ? 401 : 200}),
    evaluate: async (_, payload) => {
      if (authenticated !== 3) throw new Error("insert before sign-in completes");
      if (payload.name === 'save_plan') {
        if (inserts !== 2) throw new Error('write probe before both rows were seeded');
        foreignWrites++;
        return {status: 200, data: {saved: false}};
      }
      inserts++;
      return {
        status: fault === 'insert' && index === 2 ? 403 : 200,
        data: {book_id: payload.fields.book_id, detail: 'do not forward'},
      };
    },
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
const expectedContexts = fault === 'login' ? 1 : fault === 'token' ? 2 : 3;
const expectedInserts = fault === 'login' || fault === 'token' ? 0 : 2;
const expectedForeignWrites = fault === 'none' ? 2 : 0;
if (contexts !== expectedContexts || inserts !== expectedInserts || foreignWrites !== expectedForeignWrites) process.exitCode=9;
"""
    script = script.replace("DRIVER", json.dumps((fixture / "reader-v2.mjs").as_uri())).replace("FAULT", json.dumps(fault))
    run = subprocess.run([node, "--input-type=module", "-"], input=script, text=True,
                         capture_output=True, timeout=10, check=False)
    if fault == "none":
        assert run.returncode == 0, run.stderr
        browser_receipt(run.stdout)
        receipts = list(safe_callback_receipts(capsys.readouterr().out))
        assert [line for line in receipts if line.endswith("_identity result=passed")] == [
            f"reading_plan_browser_phase=v2_seed_{role}_identity result=passed"
            for role in ("owner", "reader_a", "reader_b")
        ]
        return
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


def test_reload_waits_for_exact_reader_and_usable_session(capsys):
    from pathlib import Path
    import shutil
    import subprocess

    node = shutil.which("node")
    assert node
    driver = Path(__file__).resolve().with_name("reader-v2.mjs").as_uri()
    script = """
import assert from 'node:assert/strict';
import {readPlanAfterReload} from DRIVER;
globalThis.window = {};
globalThis.location = {origin: 'http://127.0.0.1:3000', pathname: '/books'};
let installed = 0;
let authAttempts = 0;
let fetches = 0;
let reloads = 0;
let readyBeforeReload = false;
const page = {
  goto: async () => {},
  reload: async () => {
    assert(readyBeforeReload);
    reloads++;
    delete window.mozaiksAuth;
    return {status: () => 200};
  },
  waitForFunction: async (predicate, subject) => {
    if (!reloads) {
      assert.equal(await predicate(subject), false);
      window.mozaiksAuth = {getCurrentUser: async () => ({id:'right-reader'}), getAccessToken: () => 'synthetic'};
      assert.equal(await predicate(subject), true);
      readyBeforeReload = true;
      return;
    }
    authAttempts++;
    assert.equal(await predicate(subject), false);
    const install = (id, token) => {
      window.mozaiksAuth = {getCurrentUser: () => Promise.resolve({id}), getAccessToken: () => token};
      installed++;
    };
    await Promise.resolve().then(() => install('wrong-reader', 'synthetic'));
    authAttempts++;
    assert.equal(await predicate(subject), false);
    install(subject.expectedSubject, null);
    authAttempts++;
    assert.equal(await predicate(subject), false);
    install(subject.expectedSubject, 'synthetic');
    authAttempts++;
    assert.equal(await predicate(subject), true);
  },
  evaluate: async (fn, args) => fn(args),
};
globalThis.fetch = async (url, options) => {
  fetches++;
  assert.equal(installed, 3);
  assert.equal(options.headers.Authorization, 'Bearer synthetic');
  return {status: 200, json: async () => ({plan: null})};
};
assert.equal(reloads, 0);
// The old immediate protected action dereferenced the not-yet-installed adapter.
assert.throws(() => window.mozaiksAuth.getAccessToken(), TypeError);
const value = await readPlanAfterReload(page, location.origin, 'right-reader', 'fixture-reader-a-book');
assert.equal(reloads, 1);
assert.equal(authAttempts, 4);
assert.equal(fetches, 1);
assert.deepEqual(value, {status: 200, data: {plan: null}});
"""
    run = subprocess.run([node, "--input-type=module", "-"], input=script.replace("DRIVER", json.dumps(driver)),
                         text=True, capture_output=True, timeout=10, check=False)
    assert run.returncode == 0, run.stderr
    assert [json.loads(row)["phase"] for row in run.stdout.splitlines()] == [
        "v2_reload_goto", "v2_reload_books_ready", "v2_reload_document", "v2_reload_document", "v2_reload_auth", "v2_reload_fetch",
    ]


@pytest.mark.parametrize("snapshot_fails", [False, True])
def test_decline_snapshot_keeps_browser_failure_primary(monkeypatch, tmp_path, capsys, snapshot_fails):
    from pathlib import Path
    import subprocess

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.with_name("reading-plan-approval")))
    import launch_callback
    from ubuntu_job import safe_callback_receipts

    calls = []

    def snapshot(root, **kwargs):
        calls.append((root.name, kwargs))
        if snapshot_fails:
            raise RuntimeError("not for logs")

    monkeypatch.setattr(launch_callback, "v2_mongo_snapshot", snapshot)
    context = {"docker": object(), "preview_id": "preview", "app_id": "app", "readers": []}
    before = subprocess.CalledProcessError(1, "browser", output='{"phase":"v2_approval_heading","status":"failed"}')
    launch_callback.capture_failed_decline(tmp_path, error=before, **context)
    assert calls == []
    primary = subprocess.CalledProcessError(1, "browser", output=b'{"phase":"v2_decision_settled","status":"passed"}')
    with pytest.raises(subprocess.CalledProcessError) as raised:
        try:
            raise primary
        except subprocess.CalledProcessError as error:
            launch_callback.capture_failed_decline(tmp_path, error=error, **context)
            raise
    assert raised.value is primary
    assert calls == [("v2-decline-after-error", {**context, "settled": False})]
    assert list(safe_callback_receipts(capsys.readouterr().out)) == [
        "reading_plan_browser_phase=v2_mongo_decline_after_error result=" + ("failed" if snapshot_fails else "passed")
    ]


def test_positive_model_starts_with_a_then_b_without_decline(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.with_name("reading-plan-approval")))
    from scripted_model import MODEL
    from scripted_model_v2 import ModelPositive, ModelV2

    positive = object.__new__(ModelPositive)
    positive.server = SimpleNamespace(admitted=0)
    request = {"model": MODEL, "messages": [{"role": "user", "content": "Make a short reading plan."}],
               "tools": [{"function": {"name": name}} for name in ("read_owned_book", "approve_plan")]}
    assert ModelPositive.request_limit == 6 and ModelV2.request_limit == 9
    for index, book in zip((1, 4), BOOKS):
        response = positive.reply(request, index)
        invocation, = response["choices"][0]["message"]["tool_calls"]
        assert json.loads(invocation["function"]["arguments"]) == {"book_id": book}
    assert positive.server.admitted == 2


def test_navigation_failure_is_redacted_and_still_checks_second_reader(monkeypatch, capsys):
    from pathlib import Path
    import shutil
    import subprocess

    fixture = Path(__file__).resolve().parent
    monkeypatch.syspath_prepend(str(fixture.with_name("reading-plan-approval")))
    from callback_supervisor import browser_receipt
    from ubuntu_job import safe_callback_receipts

    node = shutil.which("node")
    assert node
    script = """
import assert from 'node:assert/strict';
import {verifyReaderPersistence} from DRIVER;
const primary = new Error('page.reload: net::ERR_ABORTED at http://fixture.invalid/?secret=not-for-logs');
const calls = [];
await assert.rejects(verifyReaderPersistence(['a','b'], async reader => {
  calls.push(reader);
  if (reader === 'a') throw primary;
}), error => error === primary);
assert.deepEqual(calls, ['a','b']);
"""
    result = subprocess.run([node, "--input-type=module", "-"],
        input=script.replace("DRIVER", json.dumps((fixture / "reader-v2.mjs").as_uri())),
        text=True, capture_output=True, timeout=10, check=True)
    browser_receipt(result.stdout, expected_phase="v2_confirm")
    forwarded = list(safe_callback_receipts(capsys.readouterr().out))
    assert forwarded == [
        "reading_plan_browser_error=v2_persist_reader_a category=navigation-aborted",
        "reading_plan_browser_phase=v2_persist_reader_a result=failed",
        "reading_plan_browser_phase=v2_persist_reader_b result=passed",
    ]


def test_positive_mongo_witness_after_reader_b_fails(monkeypatch, tmp_path, capsys):
    from pathlib import Path
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.with_name("reading-plan-approval")))
    import launch_callback
    from ubuntu_job import safe_callback_receipts

    readers = [{"book_id": book, "subject": f"reader-{index}"}
               for index, book in enumerate(BOOKS)]
    rows = [{"book_id": reader["book_id"], "user_id": reader["subject"],
             "marker": BOOKS[reader["book_id"]],
             "reading_plan": f"Read one chapter from {BOOKS[reader['book_id']]}." if index == 0 else None,
             "committed_plan_writes": int(index == 0)}
            for index, reader in enumerate(readers)]
    docker = Mock(return_value=SimpleNamespace(stdout=json.dumps(rows)))
    params = dict(docker=docker, preview_id="a" * 64, app_id="reading-fixture-" + "a" * 12, readers=readers)
    primary = subprocess.CalledProcessError(1, "browser", output='\n'.join([
        '{"phase":"v2_confirm_reader_a","status":"passed"}',
        '{"phase":"v2_confirm_reader_b","status":"failed","category":"assertion"}',
    ]))

    launch_callback.capture_failed_persistence(tmp_path, error=primary, **params)
    docker.assert_not_called()
    seed = tmp_path / "v2-seed"
    seed.mkdir()
    (seed / "reading-v2-empty.json").write_text('{"verified": true, "committedWrites": 0}')
    with pytest.raises(subprocess.CalledProcessError) as caught:
        try:
            raise primary
        except subprocess.CalledProcessError as error:
            launch_callback.capture_failed_persistence(tmp_path, error=error, **params)
            raise

    assert caught.value is primary
    docker.assert_called_once()
    assert list(safe_callback_receipts(capsys.readouterr().out)) == [
        "reading_plan_v2_mongo_reader_a_writes=one",
        "reading_plan_v2_mongo_reader_b_writes=zero",
        "reading_plan_browser_phase=v2_mongo_confirm_after_error result=failed",
    ]


from tests.test_runtime_owner_scoping_http import http_runtime  # noqa: F401


def test_exact_books_http_contract_rejects_cross_reader_access(monkeypatch, http_runtime):
    from copy import deepcopy
    from pathlib import Path
    from types import SimpleNamespace
    from zipfile import ZipFile

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import yaml

    from time import time
    from unittest.mock import AsyncMock
    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt

    from mozaiksai.core.auth.adapters.jwt_adapter import GenericJWTAdapter, JWTAdapterConfig
    from mozaiksai.core.runtime.app.auth_contract import AppAuthContract
    from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor
    from mozaiksai.hosts.routers import modules
    from selected_book_surface import materialize_selected_book_surface
    from tests.test_runtime_owner_scoping_http import _Collection, _matches

    runtime = http_runtime
    # Extend the existing in-memory Mongo driver double to apply the v2 atomic
    # counter. Its filter comes from the real persistence adapter.
    async def update_one(collection, query, update, *, upsert=False, **kwargs):
        assert not upsert
        assert set(update) <= {"$set", "$inc"}
        for row in collection.rows:
            if _matches(row, query):
                row.update(deepcopy(update.get("$set", {})))
                for field, increment in update.get("$inc", {}).items():
                    row[field] = row.get(field, 0) + increment
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    monkeypatch.setattr(_Collection, "update_one", update_one)

    archive = Path(__file__).parent.with_name("reading-plan-approval") / "variant.zip"
    with ZipFile(archive) as original:
        contract = json.loads(original.read("ReadingList/data/contract.json"))
        auth = AppAuthContract.model_validate(yaml.safe_load(original.read("ReadingList/config/auth.yaml")))
    surface = materialize_selected_book_surface(archive.read_bytes())
    namespace = {}
    exec(compile(surface["modules/books/backend/handler.py"], "fixture-books", "exec"), namespace)
    declaration = yaml.safe_load(surface["modules/books/module.yaml"])
    actions = {item["id"]: item for item in declaration["actions"]}
    for action in actions.values():
        action["permissions"] = ["books.list_books" if action["api_surface"] == "public_readonly" else "books.create_book"]
    executor = ModuleExecutor(data_contract=contract)
    executor.register(
        "books", namespace["Books"](),
        action_method_map={name: item["handler_method"] for name, item in actions.items()},
        action_permissions={name: item["permissions"] for name, item in actions.items()},
        action_schemas={name: {"input": item["input_schema"], "output": item["output_schema"]}
                        for name, item in actions.items()},
    )
    app = FastAPI()
    app.state.auth_contract = auth
    app.state.loaded_app_id = "ownership-test-app"
    app.state.module_action_surfaces = {"books": {name: item["api_surface"] for name, item in actions.items()}}
    app.state.executor_registry = SimpleNamespace(module_executor=executor)
    app.include_router(modules.router)

    readers = {"fixture-reader-a", "fixture-reader-b"}

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="fixture", alg="RS256", use="sig")
    adapter = GenericJWTAdapter(config=JWTAdapterConfig(
        jwks_url="https://auth.test/jwks", issuer="https://auth.test", audience="ownership-test",
    ))
    monkeypatch.setattr(adapter, "_get_jwks_client_async", AsyncMock(return_value=SimpleNamespace(
        get_signing_key=AsyncMock(return_value=jwk),
    )))
    monkeypatch.setattr("mozaiksai.core.auth.dependencies.get_auth_adapter", lambda: adapter)
    headers = {
        actor: {"Authorization": "Bearer " + jwt.encode({
            "sub": actor, "iss": "https://auth.test", "aud": "ownership-test", "exp": int(time()) + 300,
            "app_id": app.state.loaded_app_id, "roles": "reader",
        }, key, algorithm="RS256", headers={"kid": "fixture", "typ": "at+jwt"})}
        for actor in readers
    }
    subjects = sorted(readers)
    books = list(BOOKS)
    path = "/api/modules/books/"
    with TestClient(app) as client:
        def call(actor, method, action, **fields):
            body = {"params": fields} if method == "GET" else {"json": fields}
            response = client.request(method, path + action, headers=headers[actor], **body)
            return response.status_code, response.json()

        for actor, book in zip(subjects, books, strict=True):
            assert call(actor, "POST", "add_book", book_id=book) == (200, {"book_id": book})
        # Attempt foreign writes while the target is still unset. Once a plan
        # exists the one-write guard would mask a missing owner filter.
        for actor, foreign in zip(subjects, reversed(books), strict=True):
            assert call(actor, "POST", "save_plan", book_id=foreign, reading_plan="Denied") == (200, {"saved": False})
        assert all(row["committed_plan_writes"] == 0 and row.get("reading_plan") is None
                   for collection in runtime.database.values() for row in collection.rows)

        expected = {}
        for actor, book in zip(subjects, books, strict=True):
            plan = f"Plan for {BOOKS[book]}"
            expected[book] = (actor, plan)
            assert call(actor, "POST", "save_plan", book_id=book, reading_plan=plan) == (200, {"saved": True})

        for actor, own, foreign in zip(subjects, books, reversed(books), strict=True):
            assert call(actor, "GET", "get_plan", book_id=foreign) == (200, {"plan": None})
            assert call(actor, "POST", "save_plan", book_id=foreign, reading_plan="Denied") == (200, {"saved": False})
            assert call(actor, "GET", "get_plan", book_id=own) == (200, {"plan": expected[own][1]})
        rows = [row for collection in runtime.database.values() for row in collection.rows]
        assert len(rows) == 2
        assert {row["book_id"]: (row["created_by"], row["reading_plan"]) for row in rows} == expected
        assert [row["committed_plan_writes"] for row in rows] == [1, 1]


def test_split_privacy_keeps_other_checks_and_rejects_ambiguous_write(monkeypatch, capsys):
    from pathlib import Path
    import shutil
    import subprocess

    fixture = Path(__file__).resolve().parent
    monkeypatch.syspath_prepend(str(fixture.with_name("reading-plan-approval")))
    from callback_supervisor import browser_receipt
    from ubuntu_job import safe_callback_receipts

    script = """
import assert from 'node:assert/strict';
import {checkReaderPrivacy} from DRIVER;
const sessions=[{page:0}, {page:1}];
const writes=[];
await assert.rejects(checkReaderPrivacy(sessions, null, async (actor, action, fields) => {
  assert.equal(action, 'save_plan');
  writes.push([actor,fields.book_id]);
  return {status:200,data: actor===0 ? {} : {saved:false}};
}));
assert.deepEqual(writes, [[0,'fixture-reader-b-book'], [1,'fixture-reader-a-book']]);
const reads=[];
await assert.rejects(checkReaderPrivacy(sessions, ['plan A','plan B'], async (actor, action, {book_id}) => {
  assert.equal(action, 'get_plan');
  const own=book_id === (actor===0?'fixture-reader-a-book':'fixture-reader-b-book');
  reads.push([actor,own]);
  return {status:200,data:{plan: own ? (actor===0?'plan A':'plan B') : actor===0?'unexpected disclosure':null}};
}));
assert.deepEqual(reads, [[0,false],[0,true],[1,false],[1,true]]);
"""
    node = shutil.which("node")
    assert node
    run = subprocess.run([node, "--input-type=module", "-"],
        input=script.replace("DRIVER", json.dumps((fixture / "reader-v2.mjs").as_uri())),
        text=True, capture_output=True, timeout=10, check=True)
    browser_receipt(run.stdout)
    receipts = list(safe_callback_receipts(capsys.readouterr().out))
    for phase, result in {
        "reader_a_foreign_write": "failed", "reader_b_foreign_write": "passed",
        "reader_a_foreign_read": "failed", "reader_b_foreign_read": "passed",
        "reader_a_own_readback": "passed", "reader_b_own_readback": "passed",
    }.items():
        assert f"reading_plan_v2_privacy_{phase}_http=200" in receipts
        assert f"reading_plan_browser_phase=v2_privacy_{phase} result={result}" in receipts
    assert "unexpected disclosure" not in "\n".join(receipts)
