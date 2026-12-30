import json
from types import SimpleNamespace

import pytest

from factory_app.workflows._shared.generated_ui_contract import audit_generated_react_files
from factory_app.workflows.AppGenerator.tools.app_validation import (
    validate_workflow_integration_contract,
)
from factory_app.workflows.AppGenerator.tools.hook_workflow_integration_contract import (
    inject_workflow_integration_contract,
)

PAGE = "ui/pages/custom/Notes.jsx"
IMPORT = "import { RecordWorkflowAction } from '@mozaiks/chat-ui';"
TAG = '<RecordWorkflowAction workflow="Review" fields={["note", "count"]} record={row} recordKeyField="sample_id" />'


def _contract():
    return {"surfaces": [{"surface_id": "notes", "surface_kind": "module", "collections": [{
        "name": "samples", "scope": "app", "entity": "Sample", "tenancy": "app_wide", "owner_field": None,
        "fields": [
            {"name": "sample_id", "type": "string"}, {"name": "note", "type": "string", "nullable": True},
            {"name": "count", "type": "integer"},
        ],
    }]}]}


def _context():
    return {"data_contract": _contract(), "workflow_integration_metadata": {
        "source_artifact_version_id": "reviewed",
        "workflows": [{
            "workflow_name": "Review", "capability_id": "review", "startup_mode": "UserDriven",
            "trigger_events": [], "launch_context_variables": {"note": "string", "count": "integer"},
            "page_input": {"module_id": "notes", "route": "/notes", "collection": "samples",
                           "fields": ["note", "count"]},
        }],
    }}


def _files(jsx):
    return {
        "data/contract.json": json.dumps(_contract()),
        "modules/notes/module.yaml": "capabilities: [{kind: workflow, capability_id: review, target: Review}]",
        "ui/route_manifest.json": '{"pages":[{"path":"/notes","component":"NotesPage"}]}',
        "ui/index.js": "import Notes from './pages/custom/Notes';\nregisterComponent('NotesPage', Notes);",
        PAGE: jsx,
    }


@pytest.mark.parametrize("agent", ["AppSchemaAgent", "FrontendStubAgent", "AppUIQualityAgent"])
def test_page_author_receives_the_same_record_binding_that_validation_accepts(agent):
    author = SimpleNamespace(name=agent, context_variables=_context(), system_message="Page author")
    author.update_system_message = lambda text: setattr(author, "system_message", text)
    inject_workflow_integration_contract(author, [])
    assert 'workflow="Review" fields={["note", "count"]} record={selectedRecord}' in author.system_message
    assert 'recordKeyField="sample_id"' in author.system_message
    assert 'useRecordSelection(rows, "sample_id", "notes.samples")' in author.system_message
    assert "stable query inputs" in author.system_message
    assert "visible editor and action from the restored selectedRecord" in author.system_message
    assert "preserve unsaved edits on list refresh" in author.system_message
    assert 'useRecordEditor(rows, "sample_id", "notes.samples", emptyDraft)' in author.system_message
    assert "setSelectedRecord(savedRow)" in author.system_message
    assert "reopen the last answer for this revision in this tab" in author.system_message
    assert "leaves the record unchanged" in author.system_message
    assert "temporary or transient" in author.system_message
    files = _files(f"{IMPORT}\nexport default function Notes({{ row }}) {{ return {TAG}; }}")
    result = validate_workflow_integration_contract(files, _context())
    assert result["passed"], result["failed_tests"]


@pytest.mark.parametrize("lookup", [None, "sample_id"])
def test_selected_key_is_public_assigned_identity_but_never_a_model_input(lookup):
    from factory_app.workflows.DesignDocs.tools.page_input import page_record_key

    context = _context()
    data = context["data_contract"]
    record = data["surfaces"][0]["collections"][0]
    record.update(
        entity="ReviewedSample", search_by=lookup,
        indexes=[{"keys": [{"field": "sample_id", "order": 1}], "unique": True}],
        lifecycle={"write_mode": "module_action", "module_writes": [{"operation": "create", "fields": ["note"]}]},
    )
    record["fields"][0].update(required=True, default="server-assigned")
    author = SimpleNamespace(name="AppSchemaAgent", context_variables=context, system_message="Page author")
    author.update_system_message = lambda text: setattr(author, "system_message", text)
    inject_workflow_integration_contract(author, [])
    assert 'useRecordSelection(rows, "sample_id", "notes.samples")' in author.system_message
    assert 'fields={["note", "count"]} record={selectedRecord} recordKeyField="sample_id"' in author.system_message
    files = _files(IMPORT + TAG)
    files["data/contract.json"] = json.dumps(data)
    assert validate_workflow_integration_contract(files, context)["passed"]
    files[PAGE] = files[PAGE].replace('"sample_id"', '"_id"')
    assert not validate_workflow_integration_contract(files, context)["passed"]

    workflow = context["workflow_integration_metadata"]["workflows"][0]
    workflow["launch_context_variables"]["sample_id"] = "string"
    workflow["page_input"]["fields"].append("sample_id")
    with pytest.raises(ValueError, match="scalar business field"):
        page_record_key(workflow, data)


@pytest.mark.parametrize("help_text", [
    "Compare the selected texts. The result is not saved, does not edit either text, and never approves the pair.",
    "This answer will not be stored.",
    "The answer isn't saved.",
    "Workflow answers are not stored.",
    "The response is temporary.",
    "Review results are ephemeral.",
])
def test_misleading_help_next_to_a_conditional_record_action_targets_the_page(help_text):
    files = _files(f"{IMPORT} const panel = <section><p>{help_text}</p>{{ok ? {TAG} : null}}</section>;")
    result = validate_workflow_integration_contract(files, _context())
    issue, = result["failed_tests"]
    assert not result["passed"] and issue["path"] == PAGE
    assert issue["test"] == "workflow_answer_copy"
    assert "reopen the last answer" in issue["fix_suggestion"]


def test_temporary_answer_copy_after_a_conditional_action_returns_only_the_owning_page_for_repair():
    from factory_app.workflows.DesignDocs.tools.page_input import PAGE_ANSWER_GUIDANCE

    def check(copy):
        files = _files(f"""
            {IMPORT}
            const panel = <div>
              {{!ready ? <button disabled>Review</button> : ({TAG})}}
              <p className="hint">{copy}</p>
            </div>;
        """)
        return validate_workflow_integration_contract(files, _context())

    caution = "Review evidence does not guarantee findings, edits, or approval."
    result = check("Workflow answers are transient review evidence, not guaranteed findings, edits, or approval.")
    issue, = result["failed_tests"]
    assert (issue["test"], issue["path"]) == ("workflow_answer_copy", PAGE)
    assert PAGE_ANSWER_GUIDANCE in issue["fix_suggestion"]
    assert check(f"{PAGE_ANSWER_GUIDANCE} {caution}")["passed"]


def test_direct_help_requires_a_complete_literal():
    def check(text):
        files = _files(f"{IMPORT} const panel = <section>{TAG}{text}</section>;")
        return validate_workflow_integration_contract(files, _context())

    assert check("The answer is not saved <strong>to this record</strong>.")["passed"]
    assert check('The answer is not saved{" "}to this record.')["passed"]
    assert check("The answer is not saved.")["failed_tests"][0]["test"] == "workflow_answer_copy"


@pytest.mark.parametrize("qualified", [
    "The answer is not saved to the record.",
    "The answer is not saved <strong>to this record</strong>.",
    'The answer is not saved{" "}to this record.',
    "The answer is available for this revision.",
    "Workflow answers are review evidence, not guaranteed findings, edits, or approval.",
    "Workflow answers are not saved to this record.",
    "The workflow uses a temporary working copy. Your approval stays unchanged.",
    "The answer is not guaranteed to be correct.",
])
def test_workflow_help_check_preserves_other_features_and_qualified_record_copy(qualified):
    files = _files(f"""
        {IMPORT}
        const example = "The result is not saved.";
        const page = <main>
          <section>The result is not saved.</section>
          <section>
            <p>The result is not saved.</p>
            {{/* The result is not saved. */}}
            <p>{qualified}</p>
            {TAG}
          </section>
        </main>;
    """)
    assert validate_workflow_integration_contract(files, _context())["passed"]


@pytest.mark.parametrize("jsx", [
    "const answer = await startWorkflow('Review');",
    f"{IMPORT}\n// {TAG}",
    f"{IMPORT}\nconst example = {TAG!r};",
    TAG,
    IMPORT + TAG.replace("Review", "Other"),
    IMPORT + TAG.replace('"note", ', ""),
    IMPORT + TAG.replace('"count"', '"count", "app_id"'),
    IMPORT + TAG.replace("record={row}", "record={{}}"),
    IMPORT + TAG.replace(' recordKeyField="sample_id"', ""),
    IMPORT + TAG.replace('recordKeyField="sample_id"', 'recordKeyField="note"'),
    IMPORT + TAG.replace("record={row}", "record={row} {...props}"),
])
def test_missing_or_incorrect_action_routes_back_to_the_real_page(jsx):
    files = _files(jsx)
    files["ui/pages/custom/Decoy.jsx"] = IMPORT + TAG
    result = validate_workflow_integration_contract(files, _context())
    assert not result["passed"]
    assert [(item["test"], item["path"]) for item in result["failed_tests"]] == [("workflow_page_input", PAGE)]


def test_restored_selection_cannot_hide_its_workflow_behind_click_only_edit_mode():
    source = f"""{IMPORT}
        export default function Notes() {{
          const [row, select] = useRecordSelection(rows, 'sample_id', 'notes.samples');
          const [view, show] = useState('create');
          return <main><button onClick={{() => show('edit')}}>Edit</button>
            {{row && view === 'edit' ? <aside>{TAG}</aside> : null}}
          </main>;
        }}
    """
    result = validate_workflow_integration_contract(_files(source), _context())
    assert not result["passed"]
    assert "useRecordEditor" in result["failed_tests"][0]["fix_suggestion"]
    for guard in ("view === 'edit'", "(view === 'edit' && row)", "row && view === 'edit'"):
        direct = source.replace(f"row && view === 'edit' ? <aside>{TAG}</aside> : null", f"{guard} && {TAG}")
        assert not validate_workflow_integration_contract(_files(direct), _context())["passed"]
    for change in ("const view = row ? 'edit' : 'create';",
                   "const [view, show] = useState('create'); useEffect(() => { if (row) show('edit') }, [row]);"):
        valid = source.replace("const [view, show] = useState('create');", change)
        assert validate_workflow_integration_contract(_files(valid), _context())["passed"]


def _validate_loader(body):
    source = f"""{IMPORT}
    import React, {{ useState, useCallback, useEffect }} from 'react';
    import {{ moduleAction }} from '../../lib/moduleApi.js';
    export default function Notes() {{
      {body}
      return {TAG};
    }}"""
    return validate_workflow_integration_contract(_files(source), _context())


LOAD = "const result = await moduleAction('notes', 'list_samples', {});"
RESELECT = 'setRow(result.items.find(item => item.sample_id === row?.sample_id) || null);'


@pytest.mark.parametrize("body", [
    f"""const [rows, setRows] = React.useState([]);
    const row = rows[0];
    React.useEffect(() => {{
      async function load() {{ {LOAD} setRows(result.items); }}
      load();
    }}, [rows]);""",
    f"""const [row, setRow] = useState(null);
    useEffect(() => {{
      const refresh = async () => {{ {LOAD} {RESELECT} }};
      void refresh();
    }}, [row]);""",
    f"""const [rows, setRows] = useState([]);
    const row = rows[0];
    const reload = useCallback(async () => {{ {LOAD} setRows(result?.items ?? []); }}, [rows]);
    useEffect(reload, [reload]);""",
    f"""const [row, setRow] = useState(null);
    const reload = useCallback(async () => {{ {LOAD} {RESELECT} }}, [row, setRow]);
    useEffect(() => {{ reload(); }}, [reload, requestVersion]);""",
])
def test_list_read_replacing_its_own_effect_dependency_returns_to_the_page(body):
    failure, = _validate_loader(body)["failed_tests"]
    assert (failure["test"], failure["path"]) == ("workflow_page_reload", PAGE)
    assert "stable query inputs" in failure["fix_suggestion"]


@pytest.mark.parametrize(("state", "deps", "write", "effect"), [
    ("useRecordSelection(rows, 'sample_id', 'notes.samples')", "row, setRow", RESELECT, "reload()"),
    ("useState(null)", "row?.sample_id", RESELECT, "reload()"),
    ("useState(null)", "row", "setRows(result.items);", "reload()"),
    ("useState(null)", "row", "setRow(prev => keepIfSame(prev, result.items));", "reload()"),
    ("useState(null)", "row", "setRow(result.items.length);", "reload()"),
    ("useState(null)", "row", f"if (row) return; {RESELECT}", "reload()"),
    ("useState(null)", "row", RESELECT, "registerClick(reload)"),
    ("useState(null)", "row", RESELECT, "function reload() {} reload()"),
])
def test_safe_list_reads_remain_valid(state, deps, write, effect):
    result = _validate_loader(f"""
    const [rows, setRows] = useState([]);
    const [row, setRow] = {state};
    const reload = useCallback(async () => {{ {LOAD} {write} }}, [{deps}]);
    useEffect(() => {{ {effect}; }}, [reload]);""")
    assert result["passed"], result["failed_tests"]


def test_loader_parameter_with_same_name_as_setter_is_not_an_effect_cycle():
    result = _validate_loader(f"""
    const [rows, setRows] = useState([]);
    const row = rows[0];
    useEffect(() => {{
      async function load(setRows) {{ {LOAD} setRows(result.items); }}
      load(showSuggestions);
    }}, [rows]);""")
    assert result["passed"], result["failed_tests"]


def test_unrelated_components_and_non_list_actions_do_not_establish_a_reload_cycle():
    result = _validate_loader(f"""
    const [row, setRow] = useState(null);
    function Other({{ row, setRow }}) {{
      const reload = useCallback(async () => {{ {LOAD} {RESELECT} }}, [row]);
      useEffect(reload, [reload]);
    }}
    const refresh = useCallback(async () => {{
      const result = await moduleAction('notes', 'get_sample', {{}});
      {RESELECT}
    }}, [row]);
    useEffect(refresh, [refresh]);""")
    assert result["passed"], result["failed_tests"]


@pytest.mark.parametrize("partial", [None, [], {}, {"surfaces": [False]}])
def test_partial_context_removes_prior_record_key(partial):
    author = SimpleNamespace(name="FrontendStubAgent", context_variables=_context(), system_message="Page author")
    author.update_system_message = lambda text: setattr(author, "system_message", text)
    inject_workflow_integration_contract(author, [])
    assert 'recordKeyField="sample_id"' in author.system_message
    author.context_variables["data_contract"] = partial
    inject_workflow_integration_contract(author, [])
    assert "Restore the approved data contract" in author.system_message
    assert "sample_id" not in author.system_message
    assert "useRecordSelection" not in author.system_message


@pytest.mark.parametrize("drift", ["contract", "missing", "owner", "type"])
def test_source_collection_drift_reports_data_owner(drift):
    files = _files(IMPORT + TAG)
    data = _contract()
    record = data["surfaces"][0]["collections"][0]
    if drift == "contract":
        data = {}
    elif drift == "missing":
        record["fields"].pop(1)
    elif drift == "owner":
        record.update(tenancy="per_user", owner_field="note")
    else:
        record["fields"][1]["type"] = "integer"
    files["data/contract.json"] = json.dumps(data)
    result = validate_workflow_integration_contract(files, _context())
    assert not result["passed"]
    assert result["failed_tests"][0]["path"] == "data/contract.json"


def test_page_capability_requires_the_module_that_owns_the_saved_record():
    files = _files(IMPORT + TAG)
    files["modules/other/module.yaml"] = files.pop("modules/notes/module.yaml")
    result = validate_workflow_integration_contract(files, _context())
    assert not result["passed"]
    assert result["failed_tests"][0]["path"] == "modules/notes/module.yaml"


def test_styled_form_fields_do_not_count_as_panels_or_leak_placeholder_copy():
    fields = "".join(
        f'<{tag} onChange={{e => setValue(e.target.value)}} placeholder="Enter notes" '
        'className="rounded-xl border bg-background" />'
        for tag in ["input", "textarea", "input", "select"]
    )

    def warnings(body):
        return audit_generated_react_files(
            [{"filename": PAGE, "content": f"export default () => <form>Résumé {body}</form>"}],
            source_label="generated page", require_jsx=True,
        )

    assert not warnings(fields)
    assert any("placeholder/internal copy" in w for w in warnings(fields.replace("Enter notes", "Placeholder")))
    assert any("local card/panel" in w for w in warnings(fields.replace("input", "div").replace("select", "div")))
