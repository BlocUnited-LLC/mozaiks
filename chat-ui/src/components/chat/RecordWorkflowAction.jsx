import React, { useId, useState } from 'react';
import { useChatUI } from '../../context/ChatUIContext';
import { Button } from '../../ui/primitives/Button';
import { Modal } from '../../ui/primitives/Modal';
import WorkflowChat from './WorkflowChat';

// The page supplies an authorized record. Only the reviewed scalar fields
// belong in the workflow. Actor and application identity come from the host.
export function RecordWorkflowAction({ workflow, record, recordKeyField, fields, label, disabled = false }) {
  const { user, config, loading } = useChatUI();
  const appId = config?.chat?.defaultAppId || user?.app_id || config?.appId;
  const userId = user?.id || user?.user_id || user?.sub || 'anonymous';
  const rowKey = record && recordKeyField && Object.hasOwn(record, recordKeyField) ? record[recordKeyField] : null;
  const saved = Number.isFinite(rowKey) || (typeof rowKey === 'string' && rowKey.trim() !== '');
  const valid = Array.isArray(fields) && fields.length > 0 && !fields.includes(recordKeyField);
  const missing = saved && valid ? fields.filter(field => !Object.hasOwn(record, field) ||
    !(typeof record[field] === 'string' || typeof record[field] === 'boolean' || Number.isFinite(record[field]))) : [];
  let reason = '';
  if (!saved) reason = 'Select a saved record to continue.';
  else if (!valid) reason = 'This action needs a valid selection of fields.';
  else if (missing.length) reason = 'To continue, complete ' + missing.map(f => f.replaceAll('_', ' ')).join(', ') + '.';
  const values = reason ? null : Object.fromEntries(fields.map(field => [field, record[field]]));
  return (
    <RecordConversation
      key={JSON.stringify([appId, userId, workflow, saved ? rowKey : null, values])}
      appId={appId}
      userId={userId}
      workflow={workflow}
      values={values}
      label={label || workflow}
      reason={reason}
      disabled={disabled || loading || !appId || !!reason}
    />
  );
}

function RecordConversation({ appId, userId, workflow, values, label, disabled, reason }) {
  const [open, setOpen] = useState(false);
  const hintId = useId();
  return (
    <>
      <Button type="button" label={label} disabled={disabled} aria-describedby={reason ? hintId : undefined}
        onClick={() => setOpen(true)} />
      {reason && <small id={hintId} role="status" className="block mt-1">{reason}</small>}
      {open && (
        <Modal title={label} size="large" open onClose={() => setOpen(false)}>
          <div style={{ height: 'min(64dvh, 36rem)' }}>
            <WorkflowChat
              presentation="record"
              freshSession
              workflow={workflow}
              appId={appId}
              userId={userId}
              initialContext={values}
              showHeader={false}
              transcriptLabel={label}
            />
          </div>
        </Modal>
      )}
    </>
  );
}
