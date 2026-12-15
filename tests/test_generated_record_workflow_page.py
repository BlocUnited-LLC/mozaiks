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
TAG = '<RecordWorkflowAction workflow="Review" fields={["note", "count"]} record={row} />'


def _context():
    return {"workflow_integration_metadata": {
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
        "modules/notes/module.yaml": "capabilities: [{kind: workflow, capability_id: review, target: Review}]",
        "ui/route_manifest.json": '{"pages":[{"path":"/notes","component":"NotesPage"}]}',
        "ui/index.js": "import Notes from './pages/custom/Notes';\nregisterComponent('NotesPage', Notes);",
        PAGE: jsx,
    }


def test_page_author_receives_the_same_record_binding_that_validation_accepts():
    author = SimpleNamespace(name="AppSchemaAgent", context_variables=_context(), system_message="Page author")
    author.update_system_message = lambda text: setattr(author, "system_message", text)
    inject_workflow_integration_contract(author, [])
    assert 'workflow="Review" fields={["note", "count"]} record={selectedRecord}' in author.system_message
    assert "notes.samples" in author.system_message
    files = _files(f"{IMPORT}\nexport default function Notes({{ row }}) {{ return {TAG}; }}")
    result = validate_workflow_integration_contract(files, _context())
    assert result["passed"], result["failed_tests"]


@pytest.mark.parametrize("jsx", [
    "const answer = await startWorkflow('Review');",
    f"{IMPORT}\n// {TAG}",
    f"{IMPORT}\nconst example = {TAG!r};",
    TAG,
    IMPORT + TAG.replace("Review", "Other"),
    IMPORT + TAG.replace('"note", ', ""),
    IMPORT + TAG.replace('"count"', '"count", "app_id"'),
    IMPORT + TAG.replace("record={row}", "record={{}}"),
    IMPORT + TAG.replace("record={row}", "record={row} {...props}"),
])
def test_missing_or_incorrect_action_routes_back_to_the_real_page(jsx):
    files = _files(jsx)
    files["ui/pages/custom/Decoy.jsx"] = IMPORT + TAG
    result = validate_workflow_integration_contract(files, _context())
    assert not result["passed"]
    assert [(item["test"], item["path"]) for item in result["failed_tests"]] == [("workflow_page_input", PAGE)]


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
