import React, { useState } from 'react';
import { useChatUI } from '../../context/ChatUIContext';
import { Button } from '../../ui/primitives/Button';
import { Modal } from '../../ui/primitives/Modal';
import WorkflowChat from './WorkflowChat';

// The page supplies an authorized record. Only the reviewed scalar fields
// belong in the workflow. Actor and application identity come from the host.
export function RecordWorkflowAction({ workflow, record, fields, label, disabled = false }) {
  const { user, config, loading } = useChatUI();
  const appId = config?.chat?.defaultAppId || user?.app_id || config?.appId;
  const userId = user?.id || user?.user_id || user?.sub || 'anonymous';
  const ready = record && Array.isArray(fields) && fields.length > 0 && fields.every(
    field => Object.hasOwn(record, field) && ['string', 'number', 'boolean'].includes(typeof record[field])
  );
  const values = ready ? Object.fromEntries(fields.map(field => [field, record[field]])) : null;
  return (
    <RecordConversation
      key={JSON.stringify([appId, userId, workflow, values])}
      appId={appId}
      userId={userId}
      workflow={workflow}
      values={values}
      label={label || workflow}
      disabled={disabled || loading || !appId || !ready}
    />
  );
}

function RecordConversation({ appId, userId, workflow, values, label, disabled }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button type="button" label={label} disabled={disabled} onClick={() => setOpen(true)} />
      {open && (
        <Modal title={label} size="large" open onClose={() => setOpen(false)}>
          <div style={{ height: 'min(64dvh, 36rem)' }}>
            <WorkflowChat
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
