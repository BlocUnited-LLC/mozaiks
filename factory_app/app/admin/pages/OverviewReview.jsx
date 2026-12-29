import { useEffect, useRef, useState } from 'react'
import HarnessDecisionCard from '../../ui/components/HarnessDecisionCard.jsx'
import { studioFetch } from './studioApi.js'

const id = value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(value)
const selection = value => typeof value?.action_id === 'string' && /^[a-f0-9]{64}$/.test(value.version)
const idle = { state: 'idle' }

function readOrigin(key) {
  try {
    const value = key && sessionStorage.getItem(key)
    return id(value) ? value : null
  } catch { return null }
}

// Only the source selector survives reload. Neither a chat ID nor old controls
// are authorization. The server must check the conversation again on return.
export function useOverviewReview({ advisor, actorId, dashboardAppId, restoreOrigin = true }) {
  const key = advisor?.overviewReviews === true
    ? JSON.stringify(['overview-review', actorId, advisor.appId, dashboardAppId, advisor.projectRegistryId])
    : null
  const [origin] = useState(() => restoreOrigin ? readOrigin(key) : null)
  const [view, setView] = useState(origin ? { state: 'loading' } : idle)
  const [target, setTarget] = useState(null)
  const generation = useRef(0)
  const current = useRef(origin)
  const changing = useRef(false)
  const ready = useRef(null)

  function select(chat) {
    if (!key) return
    ++generation.current
    current.current = chat
    changing.current = false
    ready.current = null
    setView(chat ? { state: 'loading' } : idle)
    try {
      if (chat) sessionStorage.setItem(key, chat)
      else sessionStorage.removeItem(key)
    } catch { /* an in-memory conversation can still be used */ }
    if (chat) void request()
  }

  async function request(operation = '', reference = null) {
    const chat = current.current
    if (!key || !id(chat) || changing.current || (operation && !selection(reference))) return
    const ticket = ++generation.current
    changing.current = Boolean(operation)
    setView({ state: 'loading' })
    try {
      const base = '/api/studio/apps/' + encodeURIComponent(dashboardAppId) + '/advisor/' + encodeURIComponent(chat) + '/review'
      const response = await studioFetch(base + (operation ? '/' + operation : ''), {
        cache: 'no-store',
        ...(operation && { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action_id: reference.action_id, version: reference.version }) }),
      })
      if (!response.ok) throw new Error()
      const data = await response.json()
      if (ticket !== generation.current) return
      if (!operation && data.state === 'closed') {
        ready.current = null
        setView({ state: 'closed' })
        return
      }
      if (!operation && data.state === 'pending' && selection(data) && data.requires_confirmation === true &&
        ['workflow', 'workflow_sequence'].includes(data.type) && data.label && data.message) setView(data)
      else if (!operation && ['check', 'uncertain', 'dismiss_only', 'abortable'].includes(data.state) && selection(data)) setView(data)
      else if (data.state === 'idle' && operation !== 'confirm') setView(idle)
      else if (['confirm', 'reconcile'].includes(operation) && data.state === 'launched' &&
        id(data.chat_id) && id(data.workflow_id) && data.chat_id !== chat) {
        setTarget(data)
        setView({ state: 'check', action_id: reference.action_id, version: reference.version })
      } else throw new Error()
      ready.current = chat
    } catch {
      if (ticket === generation.current) {
        // Only an ambiguous confirmation can request launch reconciliation.
        // After Cancel, read status even if another tab may have confirmed.
        setView({ state: 'unknown', reference: operation === 'confirm' ? reference : null })
      }
    } finally {
      if (ticket === generation.current) changing.current = false
    }
  }

  useEffect(() => {
    if (origin) select(origin)
    return () => { ++generation.current }
  }, [origin])

  function onSession(chat) {
    if (chat && chat !== current.current) select(chat)
  }

  function returnToAdvisor() {
    const chat = current.current
    setTarget(null)
    select(chat)
    return chat
  }

  const blocked = !['idle', 'check'].includes(view.state)
  const controls = view.state === 'pending'
    ? <HarnessDecisionCard decision={{ ...view, actions: [
        { action_id: 'confirm', label: view.label }, { action_id: 'cancel', label: 'Cancel' },
      ] }} onAction={action => request(action.action_id, view)} />
    : view.state === 'check'
    ? <button type="button" className="min-h-11 px-3 underline" onClick={() => request('reconcile', view)}>Resume workflow</button>
    : ['dismiss_only', 'abortable'].includes(view.state)
    ? <div role="status">
        {view.state === 'dismiss_only' ? 'This proposal is no longer available.' : 'Launch has not been verified.'}
        <button type="button" className="min-h-11 px-3 underline" onClick={() => request('cancel', view)}>
          {view.state === 'dismiss_only' ? 'Dismiss review' : 'Cancel before launch'}
        </button>
        <button type="button" className="min-h-11 px-3 underline" onClick={() => request()}>Check status</button>
      </div>
    : view.state === 'uncertain'
    ? <div role="status">Workflow status unconfirmed. <button type="button" className="min-h-11 px-3 underline"
        onClick={() => request('reconcile', view)}>Check status</button></div>
    : view.state === 'closed'
    ? <p role="status">This conversation has ended. Choose New chat to continue.</p>
    : view.state === 'unknown'
    ? <div role="alert">Review status unavailable. <button type="button" className="min-h-11 px-3 underline"
        onClick={() => view.reference ? request('reconcile', view.reference) : request()}>Check status</button></div>
    : view.state === 'loading' ? <p role="status">Checking review…</p> : null
  return { origin, awaiting: blocked && view.state !== 'closed', onSession, select, target, controls, blocked, returnToAdvisor,
    canMount: chat => !key || !chat || ready.current === chat,
    onTurnSettled: key ? ({ chatId, appId, workflow }) => {
      if (chatId === current.current && appId === advisor.appId && workflow === advisor.workflow) void request()
    } : undefined }
}
