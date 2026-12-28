"""Execute the generated editor against changes in the authorized row and viewer."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_editor_restores_only_editable_fields_and_keeps_the_reviewed_version():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the generated editor")
    source = (Path(__file__).parents[1] / "factory_app/workflows/AppGenerator/tools/record_editor.js").read_text(
        encoding="utf-8"
    )
    # Drive selection and renders separately, including new row objects on a list refresh.
    hook = "\n".join(line for line in source.splitlines() if not line.startswith("import "))
    script = hook + """
import assert from 'node:assert/strict';
let saved = null, selection = null, select = row => { selection = row; };
const useCallback = fn => fn;
const useRecordSelection = () => [selection, select];
const useState = () => [saved, update => { saved = typeof update === 'function' ? update(saved) : update; }];
const empty = {title: '', pinned: true, count: 1};
const render = () => useRecordEditor([], 'item_id', 'notes.items', empty);

assert.equal(render().mode, 'create');
const original = {item_id: 0, title: 'Restored', count: 0, pinned: false, updated_at: 'v1'};
selection = original;
assert.equal(render().mode, 'edit');
assert.deepEqual(render().draft, {title: 'Restored', count: 0, pinned: false});
selection = {...original, title: 'New version', updated_at: 'v2'};
assert.equal(render().draft.title, 'New version');

const editor = render();
editor.setDraft(d => ({...d, title: 'Unsaved'}));
editor.setDraft(d => ({...d, count: d.count + 1}));
selection = {...original, title: 'Remote change', updated_at: 'v3'};
assert.deepEqual(render().draft, {title: 'Unsaved', count: 1, pinned: false});
assert.equal(render().selectedRecord.updated_at, 'v2');

render().setSelectedRecord(selection);
assert.equal(render().draft.title, 'Remote change');
assert.equal(render().selectedRecord.updated_at, 'v3');
selection = {...original, title: 'Clean refresh', updated_at: 'v4'};
render().setDraft(d => ({...d, count: 2}));
assert.equal(render().draft.title, 'Clean refresh');
assert.equal(render().selectedRecord.updated_at, 'v4');
render().setSelectedRecord(null);
assert.equal(render().mode, 'create');
assert.deepEqual(render().draft, empty);
render().setDraft({...empty, title: 'New'});
assert.equal(render().draft.title, 'New');

const next = render();
next.setSelectedRecord({...original, item_id: 2});
next.setDraft(d => ({...d, title: 'Second'}));
assert.equal(render().selectedRecord.item_id, 2);
assert.equal(render().draft.title, 'Second');
select = row => { selection = row; };
assert.equal(render().draft.title, 'Restored');
render().setDraft(d => ({...d, title: 'Private'}));
selection = null;
assert.deepEqual(render().draft, empty);
selection = {...original, item_id: 2};
assert.equal(render().draft.title, 'Restored');
"""
    result = subprocess.run(
        [node, "--input-type=module"], input=script, capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stderr
