"""AppGenerator must ask the page owner to supply the editor's original version."""
from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.app_validation import (
    validate_module_implementation_contract,
)
from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
    _build_file_contracts_body,
)
from factory_app.workflows.AppGenerator.tools.page_record_versions import check_record_calls

PAGE = "ui/pages/custom/Review.jsx"
MANIFEST = "modules/notes/module.yaml"
HANDLER = "modules/notes/backend/handler.py"


def _files(payload, signature="note_id"):
    guarded = {
        "id": "approve", "handler_method": "approve", "description": "Approve the selected note",
        "input_schema": {
            "type": "object", "properties": {"note_id": {"type": "string"}, "expected_updated_at": {"type": "string"}},
            "required": ["note_id", "expected_updated_at"], "additionalProperties": False,
        },
    }
    return {
        MANIFEST: yaml.safe_dump({
            "module": {"id": "notes", "handler": "backend.handler:Notes"},
            "actions": [guarded, {"id": "list_notes", "handler_method": "list_notes"}],
        }),
        HANDLER: (
            f"class Notes:\n    async def approve(self, ctx, {signature}):\n        return {{}}\n"
            "    async def list_notes(self, ctx):\n        return []\n"
        ),
        PAGE: (
            "const MODULE_ID = 'notes';\n"
            "const run = row => moduleAction(MODULE_ID, 'approve', {" + payload + "});"
        ),
    }


def test_approved_version_reaches_page_worker_and_validator():
    files = _files("note_id: row.note_id, expected_updated_at: draft.version")
    agent = SimpleNamespace(name="AppSchemaAgent", context_variables={"generated_files": {MANIFEST: files[MANIFEST]}})
    prompt = _build_file_contracts_body(agent, {"task_contracts": {"page_bundle": {}}})
    assert "notes.approve" in prompt and "expected_updated_at" in prompt and "notes.list_notes" not in prompt
    result = validate_module_implementation_contract(files)
    assert result["passed"], result["failed_tests"]


@pytest.mark.parametrize("payload", [
    "note_id: row.note_id /* expected_updated_at: row.updated_at */",
    "note_id: row.note_id, expected_updated_at: 'fixed'",
    "note_id: row.note_id, expected_updated_at: null",
    "...draft, expected_updated_at: undefined",
    "note_id, expected_updated_at: row.updated_at, expected_updated_at: null",
])
def test_reject_unversioned_page_at_its_own_path(payload):
    result = validate_module_implementation_contract(_files(payload))
    assert [(issue["test"], issue["path"]) for issue in result["failed_tests"]] == [("page_record_version", PAGE)]


def test_runtime_precondition_must_not_be_required_by_handler():
    files = _files("note_id, expected_updated_at", "note_id, expected_updated_at")
    result = validate_module_implementation_contract(files)
    assert [(issue["test"], issue["path"]) for issue in result["failed_tests"]] == [
        ("module_handler_record_version", HANDLER),
    ]


def test_page_save_rejects_missing_draft_version_before_persistence(tmp_path, monkeypatch):
    from tests.test_appgenerator_save_app_schema import (
        _Context,
        _custom_route_bundle,
        save_app_schema_module,
    )

    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    files = _files("note_id: row.note_id")
    context = _Context({"generated_files": {MANIFEST: files[MANIFEST]}})
    bundle = _custom_route_bundle()
    page = bundle["page_files"][0]
    page["content"] += "\n" + files[PAGE]
    with pytest.raises(ValueError, match="notes.approve.*expected_updated_at"):
        save_app_schema_module.save_app_schema(
            manifest={"app_name": "Review", "version": "1.0.0", "default_route": "/deal-room",
                      "pages": [], "custom_routes": ["deal-room"]},
            pages=[], custom_route_bundle=bundle, context_variables=context,
        )
    assert not context.get("app_schema_ready")
    assert not (tmp_path / page["path"]).exists()


def test_version_check_uses_the_import_and_target_visible_at_each_call():
    source = """
        import {moduleAction as send} from '../../lib/moduleApi.js';
        const moduleId = 'notes';
        function local(send) { send(moduleId, 'approve', {note_id}); }
        function other() { const moduleId = 'media'; send(moduleId, 'approve', {note_id}); }
        const approve = () => send(moduleId, 'approve', {note_id});
    """
    modules = {"notes": {"approve": {}}, "media": {"approve": {}}}
    errors = check_record_calls({PAGE: source}, modules, guarded={("notes", "approve")})
    assert [error["test"] for error in errors] == ["page_record_version"]
    assert f"{PAGE}:6 notes.approve" in errors[0]["error"]


def test_unrelated_module_same_action_and_custom_payload_remain_valid():
    source = """
        moduleAction('other', 'approve', {note_id});
        moduleAction('notes', 'approve', buildParams(draft));
        moduleAction('notes', 'approve', {note_id, expected_updated_at});
        moduleAction('notes', 'list_notes', {});
    """
    assert not check_record_calls({PAGE: source}, {"notes": {"approve": {}}}, guarded={("notes", "approve")})


def _response_files(guard, *, key="note_id"):
    files = _files("note_id, expected_updated_at")
    module = yaml.safe_load(files[MANIFEST])
    module["actions"][0]["output_schema"] = {
        "type": "object", "required": ["item"],
        "properties": {"item": {"type": "object", "required": [key], "properties": {key: {"type": "string"}}}},
    }
    # List/GET results can expose the storage selector without promising it on writes.
    module["actions"][1]["output_schema"] = {
        "type": "object", "properties": {"item": {"type": "object", "properties": {"_id": {"type": "string"}}}},
    }
    files[MANIFEST] = yaml.safe_dump(module)
    files[PAGE] = (
        "const MODULE_ID = 'notes'; async function save(note_id, expected_updated_at) {"
        "const result = await moduleAction(MODULE_ID, 'approve', {note_id, expected_updated_at});"
        + guard + " }"
    )
    return files


@pytest.mark.parametrize("guard", [
    "const saved = result?.item; if (!saved?._id) throw new Error('Not saved');",
    "if (!result.item._id) { /* missing */ throw new Error('No record'); }",
    "if (!result.item) throw Error(); if (!result.item._id) throw Error();",
    "if (!result.item.note_id) throw Error(); /* also required */ if (!result.item._id) throw Error();",
    "if (!result.item) { throw Error(); } const saved = result.item; if (!saved?._id) throw Error();",
])
def test_reject_undeliverable_response_identity_on_page_and_assembled_bundle(guard, tmp_path, monkeypatch):
    from tests.test_appgenerator_save_app_schema import (
        _Context,
        _custom_route_bundle,
        save_app_schema_module,
    )

    files = _response_files(guard)
    result = validate_module_implementation_contract(files)
    assert [(issue["test"], issue["path"]) for issue in result["failed_tests"]] == [("page_record_response", PAGE)]
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context({"generated_files": {MANIFEST: files[MANIFEST]}})
    bundle = _custom_route_bundle()
    page = bundle["page_files"][0]
    page["content"] += "\n" + files[PAGE]
    with pytest.raises(ValueError, match=r"notes\.approve does not declare item\._id"):
        save_app_schema_module.save_app_schema(
            manifest={"app_name": "Review", "version": "1.0.0", "default_route": "/deal-room",
                      "pages": [], "custom_routes": ["deal-room"]},
            pages=[], custom_route_bundle=bundle, context_variables=context,
        )
    assert not context.get("app_schema_ready")
    assert not (tmp_path / page["path"]).exists()


def test_consecutive_guards_use_the_action_visible_at_each_call():
    files = _response_files("")
    files[PAGE] = """
        const action = 'list_notes';
        async function save(note_id, expected_updated_at) {
            const action = 'approve';
            const result = await moduleAction('notes', action, {note_id, expected_updated_at});
            if (!result.item) throw Error();
            if (!result.item._id) throw Error();
        }
        async function read() {
            const result = await moduleAction('notes', action, {});
            if (!result.item) throw Error();
            if (!result.item._id) throw Error();
        }
    """
    errors = validate_module_implementation_contract(files)["failed_tests"]
    assert [error["test"] for error in errors] == ["page_record_response"]
    assert "notes.approve does not declare item._id" in errors[0]["error"]


def test_response_identity_check_runs_without_any_versioned_action():
    files = _response_files("if (!result.item._id) throw Error();")
    module = yaml.safe_load(files[MANIFEST])
    action = module["actions"][0]
    action["input_schema"]["required"].remove("expected_updated_at")
    del action["input_schema"]["properties"]["expected_updated_at"]
    files[MANIFEST] = yaml.safe_dump(module)
    files[PAGE] = files[PAGE].replace(", expected_updated_at", "")
    result = validate_module_implementation_contract(files)
    assert [issue["test"] for issue in result["failed_tests"]] == ["page_record_response"]


@pytest.mark.parametrize(("guard", "key"), [
    ("const saved = result?.item; if (!saved?.note_id) throw Error();", "note_id"),
    ("if (!result?.item?._id) throw Error();", "_id"),
    ("if (!result.item) throw Error(); if (!result.item.note_id) throw Error();", "note_id"),
    ("if (!result.item) throw Error(); if (!result.item._id) return refresh();", "note_id"),
    ("if (!result.item) throw Error(); if (!result.item._id && !result.item.note_id) throw Error();", "note_id"),
    ("if (!result?.item?._id) return refresh();", "note_id"),
    ("if (!result.item._id && !result.item.note_id) throw Error();", "note_id"),
    ("const saved = normalize(result.item); if (!saved._id) throw Error();", "note_id"),
    ("const other = await moduleAction('notes', 'list_notes'); if (!other.item._id) throw Error();", "note_id"),
    ("function other(result) { if (!result.item._id) throw Error(); }", "note_id"),
])
def test_direct_record_guard_preserves_declared_keys_and_legitimate_fallbacks(guard, key):
    files = _response_files(guard, key=key)
    result = validate_module_implementation_contract(files)
    assert result["passed"], result["failed_tests"]
    assert not check_record_calls({PAGE: files[PAGE]}, {})


def test_options_in_request_scope_block_page_save_and_final_validation(tmp_path, monkeypatch):
    from tests.test_appgenerator_save_app_schema import (
        _Context,
        _custom_route_bundle,
        save_app_schema_module,
    )

    files = _files("note_id, expected_updated_at")
    files[PAGE] = """
        const MODULE_ID = 'notes';
        const read = () => moduleAction(MODULE_ID, 'list_notes', {}, /* options */ { upgradePrompt: false });
        const write = () => moduleAction(MODULE_ID, 'approve',
            { note_id, expected_updated_at }, { 'upgradePrompt': true });
    """
    result = validate_module_implementation_contract(files)
    assert not result["passed"]
    errors = result["failed_tests"]
    assert [(e["test"], e["path"]) for e in errors] == [("page_module_scope", PAGE)] * 2
    assert all("upgradePrompt" in e["error"] and "{}, options" in e["fix_suggestion"] for e in errors)

    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context({"generated_files": {MANIFEST: files[MANIFEST]}})
    bundle = _custom_route_bundle()
    page = bundle["page_files"][0]
    page["content"] += "\n" + files[PAGE]
    with pytest.raises(ValueError, match="upgradePrompt") as rejection:
        save_app_schema_module.save_app_schema(
            manifest={"app_name": "Review", "version": "1.0.0", "default_route": "/deal-room",
                      "pages": [], "custom_routes": ["deal-room"]},
            pages=[], custom_route_bundle=bundle, context_variables=context,
        )
    assert "notes.approve" in str(rejection.value) and "notes.list_notes" in str(rejection.value)
    assert not context.get("app_schema_ready")
    assert not (tmp_path / page["path"]).exists()


@pytest.mark.parametrize("scope", [
    "{ signal }", "{ ...scope, upgradePrompt: true }", "{ workspace_id, user_id }",
    "({upgradePrompt: false} as const)", "{ ['signal']: controller.signal } satisfies Options",
    "{ __proto__ }", "{ ['__proto__']: null }",
])
def test_reject_invalid_literal_request_scope_even_on_read_only_pages(scope):
    page = f"moduleAction('notes', 'list_notes', {{search}}, {scope});"
    errors = check_record_calls({PAGE.replace(".jsx", ".tsx"): page}, {"notes": {"list_notes": {}}})
    assert [e["test"] for e in errors] == ["page_module_scope"]


def test_valid_scoped_calls_and_indirect_requests_are_preserved():
    source = """
        moduleAction('notes', 'list_notes', {upgradePrompt: search});
        moduleAction('notes', 'list_notes', {}, {}, {upgradePrompt: false});
        moduleAction('notes', 'list_notes', {}, {tenant_id, 'workspace_id': workspace}, {signal});
        moduleAction('notes', 'list_notes', {}, {__proto__: null, workspace_id}, options);
        moduleAction('notes', 'list_notes', {}, {['tenant_id']: tenant, [key]: value}, options);
        moduleAction('notes', 'list_notes', {}, {...scope, [key]: value});
        moduleAction('notes', 'list_notes', {}, resolveScope(), options);
        moduleAction('notes', 'list_notes', ...args, {upgradePrompt: false});
    """
    assert not check_record_calls({PAGE: source}, {"notes": {"list_notes": {}}})
