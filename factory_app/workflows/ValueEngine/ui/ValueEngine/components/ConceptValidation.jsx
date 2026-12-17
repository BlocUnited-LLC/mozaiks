import { Component, Suspense, useEffect, useRef, useState } from 'react'
import { getComponent } from '@mozaiks/chat-ui/registry/componentRegistry.js'
import { fetchConceptEvidence } from '../../../../../app/admin/pages/projectRoomApi.js'

const fields = [
  ['assumption', 'What needs to be true'],
  ['audience', 'Who to test with'],
  ['experiment', 'What to try'],
  ['success_criteria', 'What would support the idea'],
  ['reconsideration_criteria', 'When to reconsider'],
]

function draftKey(scope) {
  return 'mozaiks.valueEngine.' + JSON.stringify([
    scope.owner_user_id, scope.host_app_id, scope.dashboard_app_id, scope.target_app_id,
    scope.build_registry_id, scope.build_id, scope.chat_id, scope.review_id,
  ])
}

// Read only after the server has reauthorized this exact conversation. A review
// can have a draft snapshot and a decision snapshot with the same proposal ID.
function readDraft(scope) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(draftKey(scope)))
    if (saved?.expires > Date.now()) {
      const draft = saved.draft
      if (scope.observations.some(row => row.id === draft.id)) {
        delete draft.observation
        delete draft.id
      }
      if (scope.concept.status !== 'draft') {
        delete draft.feedback
        delete draft.reviewOpen
      }
      return draft
    }
    sessionStorage.removeItem(draftKey(scope))
  } catch { /* Storage is optional. */ }
  return {}
}

function persistDraft(scope, draft) {
  if (!scope) return
  try {
    const key = draftKey(scope)
    if (!draft.feedback && !draft.observation && !draft.reviewOpen) sessionStorage.removeItem(key)
    else sessionStorage.setItem(key, JSON.stringify({ expires: Date.now() + 60 * 60 * 1000, draft }))
  } catch { /* Keep editing in memory when storage is unavailable. */ }
}

export function useConceptValidation({ appId, targetAppId, buildRegistryId, chatId, artifactVersionId, reviewId }) {
  const [scope, setScope] = useState(null)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [draft, setDraft] = useState({})
  const [saving, setSaving] = useState(false)
  const active = useRef(null)
  const pending = useRef(false)
  const available = Boolean(chatId && artifactVersionId && reviewId && targetAppId && buildRegistryId)
  useEffect(() => {
    if (!available) return undefined
    const controller = new AbortController()
    active.current = controller
    const identity = { appId, targetAppId, buildRegistryId, chatId, artifactVersionId, reviewId }
    fetchConceptEvidence(identity, controller.signal).then(result => {
      if (controller.signal.aborted) return
      const restored = readDraft(result)
      setDraft(current => ({ ...restored, ...current }))
      setScope(result)
    }).catch(() => {
      if (!controller.signal.aborted) setError('Your saved observations could not be opened.')
    })
    return () => controller.abort()
  }, [appId, targetAppId, buildRegistryId, chatId, artifactVersionId, reviewId, available, attempt])

  useEffect(() => { persistDraft(scope, draft) }, [scope, draft])

  function update(patch) {
    setDraft(current => ({ ...current, ...patch }))
  }

  async function verify(entry) {
    const signal = active.current?.signal
    if (!scope || !signal || signal.aborted) throw new Error('Concept is unavailable.')
    const result = await fetchConceptEvidence({
      appId: scope.dashboard_app_id, targetAppId, buildRegistryId, chatId, artifactVersionId, reviewId,
    }, signal, entry)
    if (signal.aborted || draftKey(result) !== draftKey(scope)) throw new Error('Concept changed.')
    return result
  }

  async function save() {
    if (!draft.observation?.trim() || pending.current || !scope?.can_record) return
    pending.current = true
    setSaving(true)
    setError('')
    const id = draft.id || crypto.randomUUID()
    update({ id })
    try {
      const result = await verify({ id, observation: draft.observation })
      if (!result.observations.some(row => row.id === id && row.observation === draft.observation.trim())) {
        throw new Error('Observation unconfirmed.')
      }
      setScope(result)
      update({ id: undefined, observation: '' })
    } catch {
      setError('Could not confirm this result. Your note is still here. Check this concept before retrying.')
    } finally {
      pending.current = false
      setSaving(false)
    }
  }

  return { scope, available, draft, update, saving, save, verify, error, retry() {
    setError('')
    setAttempt(value => value + 1)
  } }
}

class ExtensionBoundary extends Component {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() {
    return this.state.failed
      ? <p role="alert">Additional research is unavailable. You can still review the concept and its test.</p>
      : this.props.children
  }
}

export default function ConceptValidation({ state, plan, descriptor, navigate, reviewStatus }) {
  const { scope, available, draft, update, saving, save, verify, error, retry } = state
  const Extension = getComponent('ValueEngineExtension')
  const observations = scope?.observations || []
  const opening = useRef(false)
  const [openError, setOpenError] = useState(false)
  const openChat = async () => {
    if (opening.current) return false
    opening.current = true
    setOpenError(false)
    try {
      const confirmed = await verify()
      navigate('/chat?' + new URLSearchParams({
        mode: 'workflow', workflow: 'ValueEngine', chat_id: confirmed.chat_id, app_id: confirmed.host_app_id,
      }))
      return true
    } catch {
      setOpenError(true)
      return false
    } finally { opening.current = false }
  }

  if (!plan && !available) return null
  return (
    <section aria-label="Test the idea" className="space-y-4 border-t border-border py-5 text-sm [overflow-wrap:anywhere]">
      {plan && <>
        <h3 className="font-sans text-base font-semibold text-foreground">Test the idea</h3>
        <dl className="space-y-3">
          {fields.map(([key, label]) => typeof plan[key] === 'string' && (
            <div key={key}>
              <dt className="font-medium text-foreground">{label}</dt>
              <dd className="mt-1 leading-relaxed text-muted-foreground">{plan[key]}</dd>
            </div>
          ))}
        </dl>
      </>}
      {observations.length > 0 && (
        <section aria-label="Saved observations" aria-live="polite" className="space-y-2">
          <h4 className="font-medium text-foreground">Your observations</h4>
          <ol className="space-y-2">
            {observations.map(row => <li key={row.id} className="rounded-lg border border-border p-3">
              <time className="text-xs text-muted-foreground" dateTime={row.recorded_at}>{new Date(row.recorded_at).toLocaleString()}</time>
              <p className="mt-1 whitespace-pre-wrap text-foreground">{row.observation}</p>
            </li>)}
          </ol>
        </section>
      )}
      {scope?.can_record && (
        <div className="space-y-2">
          <label className="block space-y-1.5 font-medium text-foreground">
            <span>What did you observe?</span>
            <textarea maxLength={4000} rows={3} value={draft.observation || ''} disabled={saving}
              onChange={event => update({ observation: event.target.value, id: undefined })}
              placeholder="What did people do? Include examples or counts."
              className="block w-full rounded-lg border border-border bg-background p-3 text-sm font-normal text-foreground" />
          </label>
          <p className="text-xs text-muted-foreground">Saving records a result for this idea. Approval is a separate decision.</p>
          <button type="button" onClick={save} disabled={saving || !draft.observation?.trim()}
            className="rounded-lg border border-border bg-background px-4 py-2 font-medium text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary disabled:opacity-50">
            {saving ? 'Saving…' : 'Save observation'}
          </button>
        </div>
      )}
      {error && <p role="alert">{error} {!scope && <button type="button" onClick={retry} className="underline">Try again</button>}</p>}
      {descriptor && scope && !descriptor.resume && (
        <button type="button" className="font-medium text-primary underline" onClick={openChat}>Open Value Engine chat</button>
      )}
      {openError && <p role="alert">This conversation could not be verified. Reopen the saved concept.</p>}
      {scope && Extension && (
        <ExtensionBoundary>
          <Suspense fallback={<p role="status">Loading research tools…</p>}>
            <Extension scope={scope} surface={descriptor ? 'panel' : 'artifact'} descriptor={descriptor}
              appId={scope.dashboard_app_id} targetAppId={scope.target_app_id} buildRegistryId={scope.build_registry_id}
              chatId={scope.chat_id} artifactVersionId={scope.artifact_version_id} reviewId={scope.review_id}
              concept={scope.concept} validationPlan={scope.concept.validation_plan} observations={observations}
              observationDraft={draft.observation || ''} reviewDraft={draft.feedback || ''}
              reviewStatus={reviewStatus || scope.concept.status} openChat={descriptor ? openChat : null} />
          </Suspense>
        </ExtensionBoundary>
      )}
    </section>
  )
}
