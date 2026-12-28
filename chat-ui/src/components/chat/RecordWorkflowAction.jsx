import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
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

function useRecordIdentity() {
  const { user, config, loading } = useChatUI();
  const appId = config?.chat?.defaultAppId || user?.app_id || config?.appId;
  const userId = user?.id || user?.user_id || user?.sub || 'anonymous';
  return { appId, userId, loading };
}

function savedKey(record, field) {
  const value = record && field && Object.hasOwn(record, field) ? record[field] : null;
  return Number.isFinite(value) || (typeof value === 'string' && value.trim()) ? value : null;
}

// A list refresh can return the same JSON record with fresh references and
// reordered keys. Compare every field so edits to the same ID still propagate.
function sameRecord(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b)) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every(key => Object.hasOwn(b, key) && sameRecord(a[key], b[key]));
}

function reconcileChoice(choice, rows, field) {
  const id = savedKey(choice.row, field);
  const matches = id === null ? null : rows?.filter(row => savedKey(row, field) === id);
  const fresh = matches?.length === 1 ? matches[0] : null;
  return sameRecord(fresh, choice.row) ? choice : { ...choice, row: fresh };
}

// Consume the refresh marker once per document, including when the record
// disappeared or the next navigation was to a different page.
const OPEN_ANSWER = 'mozaiks:open-answer';
function takeOpenAnswer() {
  try {
    const key = sessionStorage.getItem(OPEN_ANSWER);
    sessionStorage.removeItem(OPEN_ANSWER);
    return performance.getEntriesByType('navigation')[0]?.type === 'reload' ? key : null;
  } catch {
    return null;
  }
}
let pendingAnswer = takeOpenAnswer();

// Only reselect a row returned by this page's authorized list. Neither the
// record nor its primary key is a storage value or an input to a new request.
export function useRecordSelection(rows, recordKeyField, collection, { followList = false } = {}) {
  const { appId, userId, loading } = useRecordIdentity();
  const scope = !loading && appId && collection && recordKeyField
    ? JSON.stringify([appId, userId, location.pathname, collection, recordKeyField]) : null;
  const [choice, setChoice] = useState(null);
  const initialList = useRef(null);
  const current = choice?.scope === scope ? choice : null;
  if (choice && !current) setChoice(null);

  // Reconcile auto-restored details on subsequent list reads. Keep the same
  // object on identical JSON responses so a selection-dependent load settles.
  if (current?.restored && current.row) {
    const fresh = reconcileChoice(current, rows, recordKeyField);
    if (fresh !== current) setChoice(fresh);
  }

  // An editor can select a write response before the next authorized read.
  // Reconcile on list replacement, keeping that response until the read arrives.
  useLayoutEffect(() => {
    if (!followList) return;
    setChoice(last => last?.scope === scope && last.row && !last.restored
      ? reconcileChoice(last, rows, recordKeyField) : last);
  }, [followList, scope, rows, recordKeyField]);

  const select = useCallback(next => {
    // A page effect can default to rows[0] in the same commit that starts
    // restoration. A click in a later event, even on that row, is explicit.
    const list = initialList.current;
    if (next && list?.acceptDefault && list.scope === scope && next === list.first) {
      list.defaultFirst = true;
      return;
    }
    setChoice(last => {
      const row = last?.scope === scope ? last.row : null;
      const selected = typeof next === 'function' ? next(row) : next;
      // Preserve both reference and restoration state on a list echo. A
      // clear must still cancel a pending lookup even before a row arrives.
      if (row && sameRecord(row, selected)) return last;
      return { scope, row: selected };
    });
  }, [scope]);

  useEffect(() => {
    if (!scope || current || !rows?.length) {
      initialList.current = null;
      return;
    }
    const previous = initialList.current;
    const first = rows[0];
    const firstId = savedKey(first, recordKeyField);
    // The list may be read again without changing the page's first-ID
    // dependency. Carry only the intent, never a row from an earlier read.
    const list = {
      scope, first, acceptDefault: true,
      defaultFirst: previous?.scope === scope && previous.defaultFirst &&
        firstId !== null && firstId === savedKey(previous.first, recordKeyField),
    };
    initialList.current = list;
    queueMicrotask(() => { list.acceptDefault = false; });
    let active = true;
    async function restore() {
      const key = 'mozaiks:selection:' + await digest(scope);
      const saved = sessionStorage.getItem(key);
      if (!saved || !active) return;
      const matches = await Promise.all(rows.map(async row => {
        const id = savedKey(row, recordKeyField);
        return id !== null && await digest(JSON.stringify([scope, id])) === saved ? row : null;
      }));
      const found = matches.filter(Boolean);
      return found.length === 1 ? found[0] : null;
    }
    restore().catch(() => null).then(restored => {
      if (!active) return;
      initialList.current = null;
      const row = restored || (list.defaultFirst && first);
      if (!row) return;
      // A manual selection or explicit clear wins over an in-flight lookup.
      setChoice(last => last?.scope === scope ? last : { scope, row, restored: Boolean(restored) });
    });
    return () => { active = false; };
  }, [scope, current, rows, recordKeyField]);

  useEffect(() => {
    if (!scope || !current || current.restored) return;
    pendingAnswer = null;
    let active = true;
    async function persist() {
      const id = savedKey(current.row, recordKeyField);
      const [key, value] = await Promise.all([
        digest(scope), id === null ? null : digest(JSON.stringify([scope, id])),
      ]);
      if (!active) return;
      if (value) sessionStorage.setItem('mozaiks:selection:' + key, value);
      else sessionStorage.removeItem('mozaiks:selection:' + key);
    }
    persist().catch(() => {}); // A blocked write must leave selection usable.
    return () => { active = false; };
  }, [scope, current, recordKeyField]);

  return [current?.row ?? null, select];
}

// Keep the record and the answer out of browser storage. Only the owning
// session can ask the server to read back this exact completed reply.
function useAnswerReference(scope, setView) {
  const [reference, setReference] = useState(null);
  useEffect(() => {
    if (!scope) return;
    let active = true;
    async function restore() {
      try {
        const key = 'mozaiks:answer:' + await digest(scope);
        const saved = JSON.parse(sessionStorage.getItem(key));
        if (active && typeof saved?.chatId === 'string' && /^[a-f0-9]{64}$/.test(saved.hash)) {
          setReference({ ...saved, key });
          if (pendingAnswer === key) setView(view => view ?? 'previous');
        }
      } catch {
        // Restricted storage must not prevent a fresh workflow.
      }
    }
    restore();
    return () => { active = false; };
  }, [scope, setView]);

  async function remember(chatId, answer) {
    if (!scope || !chatId || !answer?.trim()) return;
    try {
      const [key, hash] = await Promise.all([digest(scope), digest(answer.trim())]);
      const saved = { chatId, hash };
      sessionStorage.setItem('mozaiks:answer:' + key, JSON.stringify(saved));
      setReference({ ...saved, key: 'mozaiks:answer:' + key });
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
      // A selection-triggered reload can unmount the details before the
      // dialog commits. Consume the marker only when its read really starts.
      if (pendingAnswer === reference.key) pendingAnswer = null;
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
  const { appId, userId, loading } = useRecordIdentity();
  const rowKey = savedKey(record, recordKeyField);
  const saved = rowKey !== null;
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
  const [previous, remember] = useAnswerReference(scope, setView);
  const chat = useRef(null);
  const lastReply = useRef(null);
  // A closed answer stays closed. A refresh of an open, completed chat
  // resumes its authenticated read only, never the workflow itself.
  useEffect(() => {
    if (!previous || !view || disabled) return;
    function onHide(event) {
      if (event.persisted) return;
      if (view === 'live' && previous.chatId !== chat.current) return;
      try {
        sessionStorage.setItem(OPEN_ANSWER, previous.key);
      } catch {
        // Storage can be unavailable in embedded browsers.
      }
    }
    window.addEventListener('pagehide', onHide);
    return () => window.removeEventListener('pagehide', onHide);
  }, [previous, view, disabled]);
  const hintId = useId();
  return (
    <>
      <Button type="button" label={label} disabled={disabled} aria-describedby={reason ? hintId : undefined}
        onClick={() => { chat.current = null; lastReply.current = null; setView('live'); }} />
      {previous && !disabled && <Button type="button" variant="outline" label="View last answer"
        onClick={() => setView('previous')} />}
      {reason && <small id={hintId} role="status" className="block mt-1">{reason}</small>}
      {view === 'previous' && previous && !disabled && (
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
