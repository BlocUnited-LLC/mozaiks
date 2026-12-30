import { useCallback, useState } from 'react';
import { useRecordSelection } from '@mozaiks/chat-ui';

function editableFields(row, defaults) {
  return Object.fromEntries(Object.entries(defaults).map(([key, fallback]) =>
    [key, row && Object.hasOwn(row, key) ? row[key] ?? fallback : fallback]));
}

export function useRecordEditor(rows, recordKeyField, collection, emptyDraft) {
  const [row, select] = useRecordSelection(rows, recordKeyField, collection, { followList: true });
  const [edit, setEdit] = useState(null);

  // The selection callback is scoped to the current viewer, app, route and collection.
  // Discard edits if the restored row disappears or ownership changes.
  const active = edit?.owner === select &&
    (!edit.record || (row && edit.record[recordKeyField] === row[recordKeyField])) ? edit : null;
  if (edit && (!active || (!edit.draft && edit.record !== row))) setEdit(null);

  const setSelectedRecord = useCallback(record => {
    select(record);
    setEdit({ owner: select, record });
  }, [select]);

  // Pin the reviewed row (including its version) with the first keystroke.
  // A clean editor always reflects the authorized selection, including after reload.
  const selectedRecord = active?.draft ? active.record : row;
  const draft = active?.draft ?? editableFields(row, emptyDraft);
  function setDraft(update) {
    setEdit(previous => {
      const base = previous?.owner === select ? previous : { owner: select, record: row };
      const current = base.draft ?? editableFields(base.record, emptyDraft);
      return { ...base, draft: typeof update === 'function' ? update(current) : update };
    });
  }

  return { selectedRecord, setSelectedRecord, mode: selectedRecord ? 'edit' : 'create', draft, setDraft };
}
