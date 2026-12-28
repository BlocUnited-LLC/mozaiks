"""Real custom-page admission, assembly and replay of approved HTTP actions."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.page_module_bindings import (
    EDITOR_PATH,
    bind_custom_pages,
    bind_module_actions,
)
from factory_app.workflows.AppGenerator.tools.page_record_versions import check_record_calls
from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.generator_support.code_files import extract_code_file_map_from_payload
from tests.test_appgenerator_save_app_schema import (
    _Context,
    _custom_route_bundle,
    save_app_schema_module,
)
from tests.test_page_record_versions import MANIFEST, _files

PAGE = "ui/pages/custom/notes.jsx"
IMPORT = "import { moduleAction } from '../../lib/moduleApi.js';\n"
EDITOR = "import { useRecordEditor } from '../../lib/recordEditor.js';\n"
ACTIONS = {"notes": {"read": {}, "approve": {}, "private": {"api_surface": "internal"}}}


def test_bind_direct_references_once_and_preserve_custom_expressions_and_comments():
    source = IMPORT + """
// Café — moduleAction('unknown/read', x)
const read = () => moduleAction('notes/read', /* exact */ load(1), {signal, upgradePrompt: false});
const approve = x => moduleAction('notes/approve', {...x, note: '🙂'});
const scoped = () => moduleAction('notes', 'read', params, {tenant_id, workspace_id}, {signal});
"""
    expected = source.replace("'notes/read'", '"notes", "read"').replace(
        "'notes/approve'", '"notes", "approve"').replace("load(1), {signal", "load(1), {}, {signal")
    assert bind_module_actions(PAGE, source, ACTIONS) == expected
    assert bind_module_actions(PAGE, expected, ACTIONS) == expected


@pytest.mark.parametrize("target", ["`notes/read`", "('notes/read')", "('notes/read' as const)"])
def test_wrapped_compact_refs_never_leak_into_the_emitted_client(target):
    path = PAGE.replace(".jsx", ".tsx")
    source = IMPORT + f"moduleAction({target}, payload)"
    assert check_record_calls({path: source}, ACTIONS)[0]["test"] == "page_module_binding"
    assert bind_module_actions(path, source, ACTIONS) == IMPORT + 'moduleAction("notes", "read", payload)'
    with pytest.raises(ValueError, match="approved HTTP"):
        bind_module_actions(path, source.replace("notes/read", "notes/private"), ACTIONS)
    dynamic = IMPORT + "moduleAction(`notes_${suffix}`, actionId, payload)"
    assert bind_module_actions(path, dynamic, ACTIONS) == dynamic


def test_only_explicit_options_occupy_the_fifth_argument():
    source = IMPORT + """
const MODULE = 'notes';
moduleAction(MODULE, 'read', {signal}, {upgradePrompt: false})
moduleAction('notes','approve', x, /* keep */ { 'signal': abort.signal })
moduleAction(MODULE, 'read', x, {tenant_id: tenant})
moduleAction('notes', 'read', x, {...scope})
moduleAction('notes', 'read', x, {}, options)
"""
    expected = source.replace("{upgradePrompt", "{}, {upgradePrompt").replace("{ 'signal'", "{}, { 'signal'")
    assert bind_module_actions(PAGE, source, ACTIONS) == expected
    assert bind_module_actions(PAGE, source.replace(IMPORT, ""), ACTIONS) == source.replace(IMPORT, "")


@pytest.mark.parametrize("args", [
    "'unknown/read', x", "'notes/unknown', x", "'notes/private', x",
    "'notes/read', ...args", "'notes/read', x, {tenant_id}", "'notes/read', x, options",
    "'notes/read', x, {...opts}", "'notes', 'private', x", "'notes/read', x, {}, opts",
])
def test_cannot_invent_or_ambiguously_scope_a_binding(args):
    with pytest.raises(ValueError, match="notes.jsx"):
        bind_module_actions(PAGE, IMPORT + f"moduleAction({args})", ACTIONS)


def test_missing_import_cannot_leak_compact_form_to_runtime():
    source = "moduleAction('notes/read', input)"
    with pytest.raises(ValueError, match="direct named"):
        bind_module_actions(PAGE, source, ACTIONS)
    assert check_record_calls({PAGE: source}, {})[0]["test"] == "page_module_binding"


@pytest.mark.parametrize("local", [
    "function unrelated(send) { CALL }",
    "for (const send of handlers) CALL",
    "for (let {send} of handlers) { CALL }",
    "for (const send in handlers) CALL",
    "handlers.map(send => CALL)",
    "const fn = function send() { CALL }",
    "try {} catch (send) { CALL }",
    "{ const send = other; CALL }",
    "function local() { if (ok) { var send = other; } CALL }",
])
def test_each_call_resolves_its_own_import_or_local_callback(local):
    prefix = IMPORT.replace("moduleAction", "moduleAction as send")
    prefix += local.replace("CALL", "send('notes/read', draft)") + "\n"
    source = prefix + "const load = () => send('notes/read', input)"
    expected = prefix + 'const load = () => send("notes", "read", input)'
    assert bind_module_actions(PAGE, source, ACTIONS) == expected
    assert not check_record_calls({PAGE: expected}, ACTIONS)
    for target in ("private", "unknown"):
        invalid = prefix + f"const load = () => send('notes', '{target}', {{}})"
        with pytest.raises(ValueError, match="approved HTTP"):
            bind_module_actions(PAGE, invalid, ACTIONS)
        assert [e["test"] for e in check_record_calls({PAGE: invalid}, ACTIONS)] == ["page_module_binding"]


@pytest.mark.parametrize("target", [
    "`notes/${editing ? 'approve' : 'read'}`", "`${module}/${action}`", "'notes/' + action",
    "editing ? 'notes/approve' : 'notes/read'", "(`notes/${action}` as const)",
])
def test_dynamic_compact_references_fail_admission_and_final_validation(target):
    path = PAGE.replace(".jsx", ".tsx")
    for call in (f"moduleAction({target}, draft)", f"const ref = {target}; moduleAction(ref, draft)"):
        source = IMPORT + call
        with pytest.raises(ValueError, match="literal"):
            bind_module_actions(path, source, ACTIONS)
        assert [e["test"] for e in check_record_calls({path: source}, ACTIONS)] == ["page_module_binding"]


def test_dynamic_canonical_arguments_may_contain_unrelated_separators():
    canonical = IMPORT + "moduleAction(lookup('/notes') ? `notes_${suffix}` : other, actionId, payload)"
    assert bind_module_actions(PAGE, canonical, ACTIONS) == canonical
    assert not check_record_calls({PAGE: canonical}, ACTIONS)


@pytest.mark.parametrize("declaration", [
    "function local({moduleAction})",
    "function local({send: moduleAction = other})",
    "function local(moduleAction: Action)",
    "function local(...[moduleAction])",
    "function local()",
])
def test_destructured_or_typed_locals_keep_custom_argument_positions(declaration):
    local = "const {send: moduleAction} = props;" if declaration.endswith("()") else ""
    source = IMPORT + declaration + "{" + local + "moduleAction('notes','read', data, {signal});}"
    path = PAGE if ": Action" not in declaration else PAGE.replace(".jsx", ".tsx")
    assert bind_module_actions(path, source, ACTIONS) == source


def test_only_a_visible_constant_can_supply_a_literal_target():
    call = "moduleAction(target, 'read', data, {signal});"
    prefix = IMPORT + "const target = 'notes'; function local({target}) {" + call + "}"
    assert bind_module_actions(PAGE, prefix + call, ACTIONS) == prefix + call.replace("{signal}", "{}, {signal}")
    mutable = IMPORT + "let target = 'notes'; target = choose();" + call
    assert bind_module_actions(PAGE, mutable, ACTIONS) == mutable


def test_alias_and_windows_path_produce_the_same_checked_binding():
    source = IMPORT.replace("moduleAction", "moduleAction as send") + "send('notes/read', input)"
    payload = {"js_files": [{"path": PAGE.replace("/", "\\"), "content": source}]}
    bind_custom_pages(payload, {}, modules=ACTIONS)
    emitted = payload["js_files"][0]["content"]
    assert 'send("notes", "read", input)' in emitted
    assert not check_record_calls({PAGE: emitted}, ACTIONS)
    for revised in ({}, {"notes": {"read": {"api_surface": "admin_internal"}}}):
        assert check_record_calls({PAGE: emitted}, revised)[0]["test"] == "page_module_binding"
    for ref in ("REF", "(REF)"):
        with pytest.raises(ValueError, match="literal"):
            bind_module_actions(PAGE, IMPORT + f"const REF = 'notes/read'; moduleAction({ref}, input);", ACTIONS)


def test_admitted_page_readback_is_preserved_and_changed_page_checks_version():
    existing = IMPORT + "moduleAction('notes', 'list_notes', {}, {upgradePrompt:false})"
    context = {"generated_files": {PAGE: existing, MANIFEST: _files("")[MANIFEST]}}
    payload = {"js_files": [{"path": PAGE, "content": existing}]}
    saved = deepcopy(payload)
    bind_custom_pages(payload, context)
    assert payload == saved
    payload["js_files"][0]["content"] = IMPORT + "moduleAction('notes/approve', {note_id})"
    with pytest.raises(ValueError, match="expected_updated_at"):
        bind_custom_pages(payload, context)


def test_save_materializes_and_replays_the_same_page_without_altering_worker_input(tmp_path, monkeypatch):
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context({"generated_files": {MANIFEST: _files("")[MANIFEST]}})
    bundle = _custom_route_bundle()
    page = bundle["page_files"][0]
    page["content"] = IMPORT + page["content"] + "\nconst read = () => moduleAction('notes/list_notes', {});"
    before = deepcopy(bundle)
    save_app_schema_module.save_app_schema(
        manifest={"app_name": "Review", "version": "1.0.0", "default_route": "/deal-room",
                  "pages": [], "custom_routes": ["deal-room"]},
        pages=[], custom_route_bundle=bundle, context_variables=context,
    )
    written = (tmp_path / page["path"]).read_text(encoding="utf-8")
    assert 'moduleAction("notes", "list_notes", {})' in written
    assert context.get("app_custom_route_bundle")["page_files"][0]["content"] == written
    assert bundle == before


def test_assembly_owns_the_imported_editor_without_adding_it_to_unrelated_pages():
    from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import (
        scan_generated_bundle,
    )
    from mozaiksai.core.runtime.app.layout_validation import validate_file_map_layout

    def assemble(files):
        return {row["filename"]: row["content"] for row in _merge_code_files([{"code_files": [
            {"filename": path, "content": content} for path, content in files.items()
        ]}])}

    base = {"app.json": '{"appName":"Notes","authRequired":false}', PAGE: "export default () => null;"}
    assert EDITOR_PATH not in assemble(base)
    base[PAGE] = EDITOR + base[PAGE]
    built = assemble(base)
    assert "export function useRecordEditor(" in built[EDITOR_PATH]
    assert built[PAGE] == base[PAGE]
    assert assemble(built) == built
    assert validate_file_map_layout(built).passed
    assert scan_generated_bundle(built) == []
    extra = {**built, "ui/lib/unregistered.js": "export const injected = true;"}
    assert not validate_file_map_layout(extra).passed
    assert any("ui/lib/unregistered.js" in message for message in scan_generated_bundle(extra))
    alias = base[PAGE].replace("useRecordEditor", "useRecordEditor as useEditor")
    assert assemble({**base, PAGE: alias})[EDITOR_PATH] == built[EDITOR_PATH]
    with pytest.raises(ValueError, match="conflicting implementation"):
        assemble({**base, EDITOR_PATH: "export const useRecordEditor = () => null"})


def _page_worker(monkeypatch, reviewed, *, mixed=False):
    from mozaiksai.core.workflow.outputs.structured import get_structured_outputs_for_workflow
    from tests.test_appgenerator_task_scope import PAGE as WORKER
    from tests.test_appgenerator_task_scope import ROOT, _agent, _page_assignment
    from tests.test_appschema_scoped_manifest import _page

    monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(ROOT))
    bundle = _custom_route_bundle()
    page = bundle["page_files"][0]
    page["path"] = "ui/pages/custom/deal_room.jsx"
    page["content"] = IMPORT + page["content"] + "\nconst read = () => moduleAction('notes/list_notes', {});"
    task, ctx = _page_assignment(custom=True, extra=["ui/pages/customers.yaml"] if mixed else [])
    plan = ctx["app_build_plan"]
    if mixed:
        plan["pages"].append({"name": "Customers", "route": "/customers", "ui_surface": "declarative_page"})
    model = get_structured_outputs_for_workflow("AppGenerator")[WORKER]
    payload = model.model_validate({"agent_message": "Done", "pages": [_page()] if mixed else [], "custom_route_bundle": bundle})
    roster = yaml.safe_load((ROOT / "AppGenerator/agents.yaml").read_text(encoding="utf-8"))
    agent = _agent(next(row["prompt_sections"] for row in roster["agents"] if row["name"] == WORKER))
    reply = payload.model_dump(mode="json")
    if reviewed and not mixed:
        reply.pop("pages")
    batch = task_batches.load_task_batches_config("AppGenerator", workflows_root=ROOT).batches[0]
    return agent, reply, dict(
        workflow_name="AppGenerator", batch=batch, task=task, all_task_items=[task],
        base_context={"app_build_plan": plan, "build_mode": "initial", "app_plan_ready": reviewed,
                      "generated_files": {MANIFEST: _files("")[MANIFEST]}},
        completed_task_outputs={}, current_batch_outputs={}, agents={WORKER: agent}, chat_id="binding", app_id="notes",
        user_id="owner", semaphore=asyncio.Semaphore(1), fresh_agents_per_task=False,
        agents_factory=None, context_authority_policy=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", [False, True])
async def test_initial_worker_admits_bound_typed_output_and_replays_exact_file(monkeypatch, reviewed):
    agent, reply, args = _page_worker(monkeypatch, reviewed)
    page = reply["custom_route_bundle"]["page_files"][0]
    agent.ask = AsyncMock(return_value=SimpleNamespace(body=json.dumps(reply)))
    result = await task_batches._run_one_task(**args)
    assert agent.ask.await_count == 1
    if reviewed:
        assert "pages" not in agent.ask.await_args.kwargs["response_schema"].model_fields
    assert result["pages"] == []
    typed = result["custom_route_bundle"]["page_files"][0]["content"]
    assert 'moduleAction("notes", "list_notes", {})' in typed
    assert extract_code_file_map_from_payload(json.loads(json.dumps(result)))[page["path"]] == typed
    assert {entry["filename"]: entry["content"] for entry in result["code_files"]}[page["path"]] == typed


@pytest.mark.asyncio
async def test_mixed_page_worker_gets_both_defects_in_one_correction(monkeypatch):
    agent, reply, args = _page_worker(monkeypatch, True, mixed=True)
    invalid = deepcopy(reply)
    page = invalid["custom_route_bundle"]["page_files"][0]
    page["content"] = page["content"].replace("notes/list_notes", "notes/missing")
    invalid["pages"][0]["route"] = "/wrong/customers"
    agent.ask = AsyncMock(side_effect=[SimpleNamespace(body=json.dumps(data)) for data in (invalid, reply)])

    with pytest.raises(task_batches._TaskRejected) as rejected:
        await task_batches._run_one_task(**args)
    failure = rejected.value.evidence
    assert failure["recoverable"] and failure["attempts"] == 1
    result = await task_batches._run_one_task(**args, prior_failure=failure, recovery_episode=True)
    assert agent.ask.await_count == 2
    message = agent.ask.await_args.args[0].split("[REJECTED TASK OUTPUT]")[0]
    assert "notes/missing is not an approved HTTP action" in message
    assert "ui/pages/customers.yaml" in message and "route must preserve approved" in message
    files = extract_code_file_map_from_payload(result)
    assert yaml.safe_load(files["ui/pages/customers.yaml"])["route"] == "/customers"
    assert 'moduleAction("notes", "list_notes", {})' in files[page["path"]]
