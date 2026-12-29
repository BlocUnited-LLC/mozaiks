"""Custom page workers must wire real controls and keep restored records editable."""
import pytest

from factory_app.workflows.AppGenerator.tools.app_validation import (
    validate_module_implementation_contract,
)
from factory_app.workflows.AppGenerator.tools.page_module_bindings import bind_custom_pages
from factory_app.workflows.AppGenerator.tools.page_record_versions import check_record_calls
from tests.test_page_record_versions import PAGE, _files

ACTIONS = {"notes": {"approve": {"input_schema": {"required": ["note_id", "expected_updated_at"]}}}}
SOURCE = """
import { useState } from 'react';
import { Button as Control } from '@mozaiks/chat-ui/ui';
import { moduleAction as send } from '../../lib/moduleApi.js';
import { useRecordEditor as useEditor } from '../../lib/recordEditor.js';

function Review() {
  const [target, setTarget] = useState(null);
  const { selectedRecord: selected, setSelectedRecord } = useEditor(rows, 'note_id', 'notes.notes', {});
  function open(row) { setSelectedRecord(row); setTarget({ note_id: row.note_id, updated_at: row.updated_at }); }
  async function save() {
    if (!selected || !target) return;
    const snapshot = { ...target };
    try {
      await send('notes', 'approve', {note_id: snapshot.note_id, expected_updated_at: snapshot.updated_at});
    } finally {}
  }
  return <Control type="button" action={save}>Approve</Control>;
}
"""


def test_both_control_defects_reach_the_page_owner_together_and_block_assembly():
    entry = {"path": PAGE, "content": SOURCE}
    payload = {"custom_route_bundle": {"page_files": [entry]}}
    errors = []
    bind_custom_pages(payload, {}, modules=ACTIONS, failures=errors)
    assert len(errors) == 2
    assert any("onClick" in issue for issue in errors)
    assert any("selectedRecord" in issue for issue in errors)
    assert all(PAGE in issue for issue in errors)
    assert entry["content"] == SOURCE
    result = validate_module_implementation_contract({**_files(""), PAGE: SOURCE})
    assert {failure["test"] for failure in result["failed_tests"]} == {"page_button_handler", "page_record_restore"}


def test_shared_button_without_module_calls_is_still_checked_and_reported_once():
    source = """import { Button } from '@mozaiks/chat-ui/ui';
        const controls = <><Button action={save} /><Button action={() => retry()} /></>"""
    with pytest.raises(ValueError, match="onClick"):
        bind_custom_pages({"js_files": [{"path": PAGE, "content": source}]}, {})
    assert [item["test"] for item in check_record_calls({PAGE: source}, {})] == ["page_button_handler"]


@pytest.mark.parametrize("control", [
    "const save = <Button type='submit' />",
    "const save = <Button type={'submit'} action={run} />",
    "const save = <Button asChild action={run}><MyAction /></Button>",
    "const save = <Button onClick={run} />",
    "const save = <Button disabled onClick={run} />",
    "const save = <Button {...handlers} action={run} />",
    "const save = <Other action={run} />",
    "const save = Button => <Button action={run} />",
    "function Other({ Button }) { return <Button action={run} />; }",
    "const save = <Button type='submit' formAction={run} />",
    "const save = <EmptyState action={{ label: 'Retry', onClick: retry }} />",
])
def test_other_controls_are_untouched(control):
    source = "import { Button, EmptyState } from '@mozaiks/chat-ui/ui';\n" + control
    assert not check_record_calls({PAGE: source}, {})


@pytest.mark.parametrize("replacement", [
    "const snapshot = selected;",
    "const snapshot = { note_id: selected.note_id, updated_at: selected.updated_at };",
    "const snapshot = target ?? selected;",
])
def test_independent_confirmation_state_is_not_a_second_version(replacement):
    source = SOURCE.replace("action={save}", "onClick={save}").replace("const snapshot = { ...target };", replacement)
    assert not check_record_calls({PAGE: source}, ACTIONS)


def test_blocked_editor_requires_the_same_state_and_versioned_action():
    source = SOURCE.replace("action={save}", "onClick={save}").replace("selectedRecord: selected", "selectedRecord")
    source = source.replace("!selected", "!selectedRecord").replace("snapshot.", "target.")
    assert [item["test"] for item in check_record_calls({PAGE: source}, ACTIONS)] == ["page_record_restore"]
    assert not check_record_calls({PAGE: source}, ACTIONS, guarded=set())
    assert not check_record_calls({PAGE: source.replace("function save()", "function save(target)")}, ACTIONS)
    assert not check_record_calls({PAGE: source.replace("useState(null)", "useState(restore())")}, ACTIONS)
    assert not check_record_calls({PAGE: source.replace("!selectedRecord || !target", "!selectedRecord")}, ACTIONS)
    assert not check_record_calls({PAGE: source.replace("../../lib/recordEditor.js", "./otherEditor.js")}, ACTIONS)


def test_distinct_confirmation_or_restore_steps_may_populate_their_own_target():
    source = SOURCE.replace("action={save}", "onClick={save}")
    for step in ("const confirm = row => setTarget(row);", "useEffect(() => setTarget(selected), [selected]);"):
        assert not check_record_calls({PAGE: source.replace("async function save", step + " async function save")}, ACTIONS)


def test_review_step_can_capture_the_restored_row_before_confirming():
    source = SOURCE.replace(
        "<Control type=\"button\" action={save}>Approve</Control>",
        """<>
             <Control onClick={() => open(selected)}>Review approval</Control>
             {target && <Control onClick={save}>Confirm</Control>}
           </>""",
    )
    assert not check_record_calls({PAGE: source}, ACTIONS)
    arrow = source.replace("function open(row)", "const open = row =>")
    assert not check_record_calls({PAGE: arrow}, ACTIONS)
    shadowed = source.replace("() => open(selected)", "selected => open(selected)")
    assert [item["test"] for item in check_record_calls({PAGE: shadowed}, ACTIONS)] == ["page_record_restore"]
