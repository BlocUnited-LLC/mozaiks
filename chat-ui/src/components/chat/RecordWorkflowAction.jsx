import React, { useEffect, useId, useRef, useState } from 'react';
import { authFetch } from '../../adapters/api';
import { useChatUI } from '../../context/ChatUIContext';
import { Button } from '../../ui/primitives/Button';
import { Modal } from '../../ui/primitives/Modal';
import WorkflowChat from './WorkflowChat';
import ChatMessage from './ChatMessage';

async function digest(text) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, '0')).join('');
}

// Keep the record and the answer out of browser storage. Only the owning
// session can ask the server to read back this exact completed reply.
function useAnswerReference(scope) {
  const [reference, setReference] = useState(null);
  useEffect(() => {
    if (!scope) return;
    let active = true;
    async function restore() {
      try {
        const key = 'mozaiks:answer:' + await digest(scope);
        const saved = JSON.parse(sessionStorage.getItem(key));
        if (active && typeof saved?.chatId === 'string' && /^[a-f0-9]{64}$/.test(saved.hash)) {
          setReference(saved);
        }
      } catch {
        // Restricted storage must not prevent a fresh workflow.
      }
    }
    restore();
    return () => { active = false; };
  }, [scope]);

  async function remember(chatId, answer) {
    if (!scope || !chatId || !answer?.trim()) return;
    try {
      const [key, hash] = await Promise.all([digest(scope), digest(answer.trim())]);
      const saved = { chatId, hash };
      sessionStorage.setItem('mozaiks:answer:' + key, JSON.stringify(saved));
      setReference(saved);
    } catch {
      // The live transcript is still available in this window.
    }
  }
  return [reference, remember];
}

function PreviousAnswer({ appId, workflow, userId, reference }) {
  const [answer, setAnswer] = useState(null);
  useEffect(() => {
    const controller = new AbortController();
    async function read() {
      try {
        const path = '/api/chats/answer/' + [appId, workflow, reference.chatId].map(encodeURIComponent).join('/');
        const response = await authFetch(path, {
          headers: { 'X-User-ID': userId, 'X-Mozaiks-Answer-SHA256': reference.hash },
          signal: controller.signal, cache: 'no-store',
        });
        const data = response.ok && await response.json();
        if (data.chat_id !== reference.chatId || data.workflow_name !== workflow ||
            typeof data.answer !== 'string' || await digest(data.answer) !== reference.hash) {
          throw new Error('Answer unavailable');
        }
        if (!controller.signal.aborted) setAnswer(data.answer);
      } catch {
        if (!controller.signal.aborted) setAnswer('');
      }
    }
    queueMicrotask(() => { if (!controller.signal.aborted) read(); });
    return () => controller.abort();
  }, [appId, workflow, userId, reference]);
  if (answer === null) return <p role="status">Loading last answer…</p>;
  if (!answer) return <p role="alert">This answer is unavailable. No new run was started.</p>;
  return <div className="max-h-[64dvh] overflow-y-auto" role="region" aria-label="Last answer">
    <ChatMessage message={answer} message_from="assistant" agentName={workflow} />
  </div>;
}

// Mongo writes and reads can format the same UTC version with three or six
// decimal places. Preserve nonzero microseconds and opaque version strings.
function answerVersion(value) {
  if (typeof value !== 'string') return value;
  const utc = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{3})(?:000)?)?(?:Z|\+00:00)$/.exec(value);
  return utc ? `${utc[1]}.${utc[2] || '000'}+00:00` : value;
}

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
  const scope = values && JSON.stringify([appId, userId, workflow, recordKeyField, rowKey, answerVersion(record.updated_at), values]);
  return (
    <RecordConversation
      key={scope}
      scope={scope}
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

function RecordConversation({ appId, userId, workflow, values, label, disabled, reason, scope }) {
  const [view, setView] = useState(null);
  const [previous, remember] = useAnswerReference(scope);
  const chat = useRef(null);
  const lastReply = useRef(null);
  const hintId = useId();
  return (
    <>
      <Button type="button" label={label} disabled={disabled} aria-describedby={reason ? hintId : undefined}
        onClick={() => { lastReply.current = null; setView('live'); }} />
      {previous && !disabled && <Button type="button" variant="outline" label="View last answer"
        onClick={() => setView('previous')} />}
      {reason && <small id={hintId} role="status" className="block mt-1">{reason}</small>}
      {view === 'previous' && (
        <Modal title={label + ' · Last answer'} size="large" open onClose={() => setView(null)}>
          <PreviousAnswer appId={appId} userId={userId} workflow={workflow} reference={previous} />
        </Modal>
      )}
      {view === 'live' && (
        <Modal title={label} size="large" open onClose={() => setView(null)}>
          <div style={{ height: 'min(64dvh, 36rem)' }}>
            <WorkflowChat
              presentation="record"
              freshSession
              workflow={workflow}
              appId={appId}
              userId={userId}
              initialContext={values}
              onSessionChange={id => { chat.current = id; }}
              onMessage={message => { lastReply.current = message.content; }}
              onComplete={() => remember(chat.current, lastReply.current)}
              showHeader={false}
              transcriptLabel={label}
            />
          </div>
        </Modal>
      )}
    </>
  );
}
