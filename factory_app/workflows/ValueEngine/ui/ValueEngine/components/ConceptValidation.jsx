import { Component, Suspense, useEffect, useRef, useState } from 'react'
import { getComponent } from '@mozaiks/chat-ui/registry/componentRegistry.js'
import { fetchConceptEvidence } from '../../../../../app/admin/pages/projectRoomApi.js'
import { InvitePeer } from '../../../../../app/admin/pages/ValuePeerReviewPage.jsx'
import { BenchmarkSummary, MeasurementEditor, OwnerResult, ownerMeasurement } from './ConceptBenchmark.jsx'

const fields = [
  ['assumption', 'What needs to be true'],
  ['audience', 'Who to test with'],
  ['experiment', 'What to try'],
  ['success_criteria', 'What would support the idea'],
  ['reconsideration_criteria', 'When to reconsider'],
]

const assessments = {
  supports: 'Supports the proposed advantage',
  reconsider: 'The current approach did as well or better',
  unclear: 'Too early to tell',
}
const guidance = {
  no_plan: 'Define a task and a result that would make switching worthwhile.',
  run_test: 'Try the same task both ways. Record what changed and what stayed the same.',
  interpret: 'Compare the saved results with the criteria. Record how you interpret them before drawing a conclusion.',
  mixed: 'Your observations disagree. Check who benefited and repeat the comparison for the group that did not.',
  reconsider: 'Keep the current approach for now. Identify the part it still cannot handle before proposing another change.',
  inconclusive: 'The advantage is still uncertain. Repeat the comparison with the same task and measure.',
  supported: 'Your observations favor the proposed change. Review the smallest change that delivers that benefit.',
}

const focusQuestions = {
  new_app: 'Why would people choose this app?',
  existing_app: 'Where could this app stand out?',
  feature: 'Would this feature improve the current experience?',
}

export function ConceptComparison({ comparison, suggestions, opportunity, marketEvidence }) {
  const labels = {
    hypothesis: 'Working assumption', owner_report: 'Based on your description', app_context: 'Based on the saved app',
  }
  const rows = [
    ['What people use today', comparison?.current_approach],
    ['Where it falls short', comparison?.limitation],
    ['What this app could do differently', comparison?.proposed_difference],
    ['How to compare them', comparison?.outcome_measure],
  ]
  const ready = rows.every(([, value]) => typeof value === 'string' && value.trim())
  const suggestion = Array.isArray(suggestions) && suggestions.find(item => typeof item === 'string' && item.trim())
  if (!ready && !suggestion) return null
  return <section aria-label="Compare existing solutions" className="min-w-0 space-y-3 rounded-xl border border-border bg-card p-4 text-sm [overflow-wrap:anywhere]">
    <h3 className="text-base font-semibold text-foreground">{focusQuestions[opportunity?.decision_focus] || 'What could this app do better?'}</h3>
    {opportunity && <>
      <p className="text-base">{opportunity.switching_reason}</p>
      <p className="text-muted-foreground">{opportunity.industry} · {opportunity.task}</p>
      <details className="space-y-2">
        <summary className="cursor-pointer font-medium">Simulated peer perspectives</summary>
        <p>These are possible reactions. Ask people who do this task to check them.</p>
        <ul className="list-disc space-y-2 pl-5">{opportunity.peer_hypotheses?.map((note, index) => <li key={index}>{note}</li>)}</ul>
        <p className="font-medium">{opportunity.peer_question}</p>
      </details>
      <details className="space-y-3">
        <summary className="cursor-pointer font-medium">Similar apps and workarounds</summary>
        {opportunity.alternatives?.map((item, index) => <div key={index} className="space-y-1 border-l-2 border-border pl-3">
          <p className="font-medium">{item.name} · {item.feature}</p>
          <p className="text-xs text-muted-foreground">{labels[item.basis] || 'Unverified'}</p>
          <p>{item.problem_served}</p>
          <p>Possible gap · {item.limitation}</p>
        </div>)}
        <p><strong>What may still be missing</strong> · {opportunity.unmet_need}</p>
        <p><strong>What to check next</strong> · {opportunity.next_check}</p>
      </details>
    </>}
    {marketEvidence?.summary && <details className="space-y-2">
      <summary className="cursor-pointer font-medium">Market research used for this draft</summary>
      <p className="text-xs text-muted-foreground">Reference material only. These sources do not establish demand.</p>
      {marketEvidence.summary.split('\n').map((line, index) => {
        const match = line.includes(' · ') && / (https:\/\/[^\s]+)$/.exec(line)
        return <p key={index}>{match ? <>{line.slice(0, match.index)}{' '}
          <a href={match[1]} target="_blank" rel="noopener noreferrer" className="underline">{match[1].split('/')[2]}</a></> : line}</p>
      })}
    </details>}
    {ready ? <>
      <p className="text-xs text-muted-foreground">{labels[comparison.basis] || 'Working assumption'} · Needs a comparison test</p>
      <dl className="space-y-3">{rows.map(([label, value]) => <div key={label}>
        <dt className="font-medium text-foreground">{label}</dt>
        <dd className="mt-1 leading-relaxed text-muted-foreground">{value}</dd>
      </div>)}</dl>
    </> : <>
      <p>{suggestion}</p>
      <p className="text-muted-foreground">This idea has no saved comparison. Try the same task with the closest alternative.</p>
    </>}
  </section>
}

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
        delete draft.assessment
        delete draft.measurement
        delete draft.id
      }
      if (scope.concept.status !== 'draft') {
        delete draft.feedback
        delete draft.reviewOpen
        delete draft.benchmark
      }
      if (draft.measurement?.protocol_id !== scope.benchmark_protocol_id) delete draft.measurement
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
    if (!draft.feedback && !draft.observation && !draft.assessment && !draft.reviewOpen && !draft.benchmark && !draft.measurement) sessionStorage.removeItem(key)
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
    const measurement = ownerMeasurement(draft.measurement, scope.benchmark_protocol_id)
    if (draft.measurement && !measurement) return
    pending.current = true
    setSaving(true)
    setError('')
    const id = draft.id || crypto.randomUUID()
    update({ id })
    try {
      const result = await verify({ id, observation: draft.observation, assessment: draft.assessment || undefined, measurement: measurement || undefined })
      if (!result.observations.some(row => row.id === id && row.observation === draft.observation.trim()
          && (!measurement || (row.benchmark_result?.protocol_id === measurement.protocol_id
            && row.benchmark_result.value === measurement.value && row.benchmark_result.correct === measurement.correct))
          && (row.assessment || '') === (draft.assessment || ''))) {
        throw new Error('Observation unconfirmed.')
      }
      setScope(result)
      update({ id: undefined, observation: '', assessment: '', measurement: undefined })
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
  const observations = (scope?.observations || []).filter(row => row.kind !== 'peer_reply')
  const replies = (scope?.observations || []).filter(row => row.kind === 'peer_reply')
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
        {scope?.can_record && guidance[scope.next_step] && <p role="status" className="leading-relaxed">
          <strong>Suggested next step</strong> · {guidance[scope.next_step]}
        </p>}
        <dl className="space-y-3">
          {fields.map(([key, label]) => typeof plan[key] === 'string' && (
            <div key={key}>
              <dt className="font-medium text-foreground">{label}</dt>
              <dd className="mt-1 leading-relaxed text-muted-foreground">{plan[key]}</dd>
            </div>
          ))}
        </dl>
      </>}
      {scope?.benchmark_protocol_id && <BenchmarkSummary spec={scope.concept.benchmark} />}
      {scope?.can_record && <InvitePeer key={scope.artifact_version_id} scope={scope}
        question={scope.concept.opportunity_review?.peer_question || 'If the app you use for this task could do one more thing, what would you choose? What happened the last time you needed it?'}
        refresh={retry}/>}
      {replies.length > 0 && <section aria-label="Peer responses" aria-live="polite" className="space-y-2">
        <h4 className="font-medium">Real peer responses · {replies.length}</h4>
        <p className="text-muted-foreground">Use these requests to choose what to test. A request alone cannot show whether a change works.</p>
        {replies.map(row => <div key={row.id} className="space-y-1 rounded-lg border border-border p-3">
          <p className="text-xs text-muted-foreground">{row.question}</p>
          <p className="whitespace-pre-wrap">{row.observation}</p>
        </div>)}
      </section>}
      {observations.length > 0 && (
        <section aria-label="Saved observations" aria-live="polite" className="space-y-2">
          <h4 className="font-medium text-foreground">Your observations</h4>
          <ol className="space-y-2">
            {observations.map(row => <li key={row.id} className="rounded-lg border border-border p-3">
              <time className="text-xs text-muted-foreground" dateTime={row.recorded_at}>{new Date(row.recorded_at).toLocaleString()}</time>
              <p className="mt-1 whitespace-pre-wrap text-foreground">{row.observation}</p>
              {row.benchmark_result && <OwnerResult result={row.benchmark_result} />}
              {row.assessment && <p className="mt-1 text-xs text-muted-foreground">Your assessment · {assessments[row.assessment]}</p>}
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
          {scope.benchmark_protocol_id && <MeasurementEditor scope={scope} draft={draft.measurement} disabled={saving}
            onChange={measurement => update({ measurement, id: undefined })} />}
          {plan && <label className="block space-y-1.5 font-medium">
            <span>How did it compare? (optional)</span>
            <select className="block w-full max-w-full rounded-lg border border-border bg-background p-2 text-sm text-foreground"
              value={draft.assessment || ''} disabled={saving} onChange={event => update({ assessment: event.target.value, id: undefined })}>
              <option value="">Save just the observation</option>
              {Object.entries(assessments).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </label>}
          <p className="text-xs text-muted-foreground">Saving records a result for this idea. Approval is a separate decision.</p>
          <button type="button" onClick={save} disabled={saving || !draft.observation?.trim()
            || Boolean(draft.measurement && !ownerMeasurement(draft.measurement, scope.benchmark_protocol_id))}
            className="rounded-lg border border-border bg-background px-4 py-2 font-medium text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary disabled:opacity-50">
            {saving ? 'Saving…' : 'Save observation'}
          </button>
        </div>
      )}
      {error && <p role="alert">{error} <button type="button" onClick={retry} className="underline">Try again</button></p>}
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
