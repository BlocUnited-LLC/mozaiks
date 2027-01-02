import { useContext, useEffect, useRef, useState } from 'react'
import { Palette, Shapes } from 'lucide-react'
import { matchRoutes } from 'react-router-dom'
import { useStudioWorkflowStart } from '../../ui/components/useStudioWorkflowStart.jsx'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'
import { NavigationContext } from '@mozaiks/chat-ui/providers/NavigationProvider'
import { getShellRoutes } from '@mozaiks/chat-ui/navigation/shellRoutes.js'
import HarnessDecisionCard from '../../ui/components/HarnessDecisionCard.jsx'
import { ActionButton, LinkButton } from '../../ui/components/StudioShared.jsx'
import RefinementControls from './RefinementControls.jsx'
import { studioFetch } from './studioApi.js'
import { settingsPagePath } from './settingsPages.js'

export function SettingsResume({ resume, appId, onReturned }) {
  const [state, setState] = useState({})
  const controller = useRef(null)
  useEffect(() => {
    const request = new AbortController()
    controller.current = request
    setState({})
    return () => request.abort()
  }, [appId, resume?.chat_id])
  if (!resume || !['in_progress', 'completed', 'failed'].includes(resume.status)) return null
  const live = resume.status === 'in_progress'
  const failed = resume.status === 'failed'
  const query = new URLSearchParams({ mode: 'workflow', workflow: resume.workflow_id, chat_id: resume.chat_id, app_id: resume.app_id })
  async function perform(action) {
    const request = controller.current
    if (state.busy || !request || request.signal.aborted) return
    setState({ busy: action })
    try {
      const response = await studioFetch('/api/studio/apps/' + encodeURIComponent(appId) + '/refinement/' + action, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: resume.chat_id, kind: resume.kind }), signal: request.signal,
      })
      const body = await response.json()
      const returning = action === 'return-to-saved'
      if (!response.ok || body.status !== (returning ? 'returned' : 'paused') || body.chat_id !== resume.chat_id
          || (returning && body.dashboard_app_id !== appId)) {
        throw new Error(typeof body.detail === 'string' ? body.detail : 'The edit state could not be confirmed. Reload these settings.')
      }
      if (controller.current === request && !request.signal.aborted) {
        setState(returning ? { returned: true } : { paused: true })
        if (returning && typeof onReturned === 'function') onReturned()
      }
    } catch (error) {
      if (controller.current === request && !request.signal.aborted) setState({ error: error.message })
    }
  }
  const message = state.returned ? 'Returned to the saved settings. The failed edit remains in saved builds.'
    : failed ? (resume.can_return ? 'This edit failed. Review its saved build or return to the settings you started from.' : 'This edit failed. Review its saved build.')
      : !live ? 'This edit finished. Review its saved build before accepting the result.'
        : state.paused ? 'Edit paused. Resume its saved session when ready.'
          : resume.can_pause !== true ? 'An edit is saved for this app. Resume its session to continue.'
          : 'An edit is in progress for this app. Resume its saved session to continue or review the result.'
  return <div className="space-y-3">
    <p className="text-sm text-muted-foreground">{message}</p>
    <div className="flex flex-wrap gap-3">
      {live && <LinkButton to={'/chat?' + query}>Resume edit</LinkButton>}
      {live && resume.can_pause === true && resume.kind && !state.paused && <ActionButton variant="outline" disabled={Boolean(state.busy)} onClick={() => perform('pause')}>{state.busy ? 'Pausing edit...' : 'Pause edit'}</ActionButton>}
      {failed && resume.can_return && !state.returned && <ActionButton variant="outline" disabled={Boolean(state.busy)} onClick={() => perform('return-to-saved')}>{state.busy ? 'Returning to saved settings...' : 'Return to saved settings'}</ActionButton>}
      <LinkButton to={'/apps/' + encodeURIComponent(appId) + '/activity'} variant="outline">Review saved builds</LinkButton>
    </div>
    {state.error && <p role="alert">{state.error}</p>}
  </div>
}

// Only existing settings decisions belong to these controls. A projected
// Overview action is neither a settings decision nor a launch credential.
function settingsSession(state, descriptor, appId, actor) {
  const proposal = state?.pending_harness_decision
  const saved = proposal?.metadata?.settings_selection
  if (!state?.session_id || !state.target_app_id || !actor || state.user_id !== actor
      || state.app_id !== descriptor.app_id || appId !== descriptor.selection.dashboard_app_id
      || saved?.dashboard_app_id !== appId || saved.build_registry_id !== descriptor.selection.build_registry_id
      || saved.kind !== descriptor.selection.kind || !proposal.decision_id || proposal.trigger_source !== 'refinement'
      || !['workflow_reentry', 'auto_patch', 'clarify_scope', 'core_restart', 'fallback_workflow', 'targeted_regeneration'].includes(proposal.decision_type)
      || state.lifecycle_state !== 'awaiting_decision' || !proposal.revision_id || proposal.revision_id !== state.active_revision_id
      || proposal.change_request_id !== state.active_change_request_id) {
    throw new Error('The pending edit does not match these settings. Reload before continuing.')
  }
  const { session_id, app_id, target_app_id, user_id } = state
  return { session_id, app_id, target_app_id, user_id, pending_harness_decision: proposal }
}

export default function SettingsRefinement({ descriptor, appId }) {
  const { user } = useChatUI()
  const actor = user?.id || user?.user_id
  const [editing, setEditing] = useState(null)
  const [request, setRequest] = useState('')
  const [submitted, setSubmitted] = useState(false)
  const [session, setSession] = useState(null)
  const pending = session?.pending_harness_decision
  const cancelRequest = useRef(null)
  const [result, setResult] = useState(null)
  const [error, setError] = useState(null)
  const [cancelling, setCancelling] = useState(false)
  const [stateReady, setStateReady] = useState(false)
  // The kind of another edit awaiting a decision; its page comes from the host's routes.
  const [otherPending, setOtherPending] = useState(null)
  const navigation = useContext(NavigationContext)
  const active = useRef(null)
  const key = JSON.stringify(descriptor?.selection)
  const { startWorkflow, starting, error: startError, modelPicker, needsModel } = useStudioWorkflowStart(editing && !pending ? key : null)
  const selection = descriptor?.selection
  const branding = selection?.kind === 'branding'
  const logo = editing === 'logo'
  const editError = error || (submitted ? startError : null)

  useEffect(() => {
    const controller = new AbortController()
    active.current = controller
    cancelRequest.current = null
    setSubmitted(false)
    setEditing(null); setSession(null); setResult(null); setError(null); setRequest(''); setCancelling(false); setStateReady(false); setOtherPending(null)
    if (selection) {
      studioFetch('/api/session/state?build_registry_id=' + encodeURIComponent(selection.build_registry_id), { signal: controller.signal })
        .then(async response => {
          if (!response.ok) throw new Error('The saved edit state is unavailable. Reload these settings before starting an edit.')
          const state = (await response.json()).session_state
          if (controller.signal.aborted) return
          const proposal = state?.pending_harness_decision
          if (proposal) {
            const savedSelection = proposal.metadata?.settings_selection
            if (savedSelection?.build_registry_id === selection.build_registry_id && savedSelection.kind === selection.kind) {
              setSession(settingsSession(state, descriptor, appId, actor))
              setRequest(proposal.trigger_payload?.refinement_request?.raw_user_request || '')
              setEditing(selection.kind)
              setStateReady(true)
            } else {
              setOtherPending(savedSelection?.kind || 'building')
            }
          } else setStateReady(true)
        }).catch(err => { if (!controller.signal.aborted) setError(err.message) })
    }
    return () => controller.abort()
  }, [key, appId, actor, descriptor?.app_id])

  if (!descriptor || !selection) return null
  const busy = starting || cancelling
  const pendingSelection = pending?.metadata?.settings_selection
  const currentProposal = !pending || JSON.stringify(pendingSelection) === key

  async function submit(action = null) {
    const controller = active.current
    const isCurrent = () => active.current === controller && !controller.signal.aborted
    if (cancelRequest.current || busy || !stateReady || !request.trim() || !controller || !isCurrent()) return
    setError(null)
    setSubmitted(true)
    const triggerPayload = action ? {
      ...pending.trigger_payload,
      harness_action: { action_id: action.action_id },
      change_request_id: pending.change_request_id,
      revision_id: pending.revision_id,
    } : {
      refinement_request: {
        artifact_kind: descriptor.artifact_kind, artifact_key: descriptor.artifact_key,
        artifact_version_id: selection.artifact_version_id,
        raw_user_request: logo ? `Design a logo for my app. ${request.trim()}` : request.trim(),
        source_surface: selection.kind + '_settings',
      },
      ...(selection.kind === 'branding' ? { coding_request: {} } : {}),
    }
    try {
      const response = await startWorkflow(null, {}, {
        trigger_source: 'refinement', app_id: descriptor.app_id,
        build_registry_id: selection.build_registry_id, settings_selection: selection,
        trigger_payload: triggerPayload, signal: controller.signal,
      })
      if (!response || !isCurrent()) return
      if (response.execution_mode === 'harness_decision') {
        // The persisted decision owns confirmation and atomic cancellation.
        const saved = await studioFetch('/api/session/state?build_registry_id=' + encodeURIComponent(selection.build_registry_id), { signal: controller.signal })
        if (!saved.ok) throw new Error('The proposed edit could not be reloaded. Reload these settings.')
        const state = (await saved.json()).session_state
        if (!isCurrent()) return
        const verified = settingsSession(state, descriptor, appId, actor)
        const proposal = verified.pending_harness_decision
        if (response.build_registry_id !== selection.build_registry_id || response.revision_id !== proposal.revision_id
            || response.change_request_id !== proposal.change_request_id
            || JSON.stringify(proposal.metadata.settings_selection) !== key) {
          throw new Error('The pending edit changed. Reload these settings before continuing.')
        }
        setSession(verified)
      } else if (!response.chat_id) {
        setSession(null); setResult(response)
      }
    } catch (err) {
      if (isCurrent()) {
        setStateReady(false); setSession(null); setEditing(null); setError(err.message)
      }
    }
  }

  async function cancel() {
    const controller = active.current
    const isCurrent = () => active.current === controller && !controller.signal.aborted
    if (busy || !controller || !isCurrent()) return
    setError(null)
    setSubmitted(false)
    if (!pending) { setEditing(null); setRequest(''); return }
    if (cancelRequest.current) return
    cancelRequest.current = controller
    setCancelling(true)
    const sameSession = state => ['session_id', 'app_id', 'user_id', 'target_app_id'].every(key => state?.[key] === session[key])
    const cleared = state => sameSession(state) && state.pending_harness_decision === null
    try {
      const response = await studioFetch('/api/session/decisions/resolve', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision_id: pending.decision_id, accepted: false, build_registry_id: selection.build_registry_id }),
        signal: controller.signal,
      }).catch(() => null)
      if (!isCurrent()) return
      if (response?.status === 401 || response?.status === 403) throw new Error()
      const receipt = response?.ok ? (await response.json().catch(() => null))?.session_state : null
      if (!isCurrent()) return
      // Another tab can consume or replace this decision. A missing decision
      // after a lost acknowledgement does not prove this caller cancelled it.
      const reload = await studioFetch('/api/session/state?build_registry_id=' + encodeURIComponent(selection.build_registry_id), { signal: controller.signal })
      const current = reload.ok ? (await reload.json()).session_state : null
      if (!isCurrent()) return
      if (!cleared(receipt) || receipt.accepted !== false || !cleared(current)) throw new Error()
      setSession(null); setEditing(null); setRequest('')
    } catch {
      if (!isCurrent()) return
      setSession(null); setEditing(null); setStateReady(false)
      setError('Cancellation could not be confirmed. Reload these settings to check the current edit.')
    } finally {
      if (isCurrent()) { cancelRequest.current = null; setCancelling(false) }
    }
  }

  const decision = pending ? { ...pending, actions: currentProposal ? (pending.actions || []).filter(action =>
    ['confirm_recommended_workflow', 'run_recommended_workflow', 'apply_proposed_scope'].includes(action.action_id)) : [] } : null
  return <div className="space-y-4">
    {otherPending && <div className="space-y-2"><p role="status">Another edit for this app is awaiting a decision.</p><LinkButton to={settingsPagePath(navigation?.pages, otherPending, appId, matchRoutes, getShellRoutes(navigation?.pages).coreRoutes)}>Open pending edit</LinkButton></div>}
    {!otherPending && !editing && !result && (branding ? (
      <div className="flex flex-wrap gap-2">
        <ActionButton disabled={!stateReady} className="min-h-11 gap-2 rounded-xl" onClick={() => setEditing('theme')}>
          <Palette size={17} aria-hidden />Edit theme
        </ActionButton>
        <ActionButton variant="outline" disabled={!stateReady} className="min-h-11 gap-2 rounded-xl"
          onClick={() => setEditing('logo')}>
          <Shapes size={17} aria-hidden />Design a logo
        </ActionButton>
      </div>
    ) : (
      <ActionButton variant="outline" className="rounded-full" disabled={!stateReady} onClick={() => setEditing('subscription')}>Edit subscription</ActionButton>
    ))}
    {editing && !pending && !result && <RefinementControls modes={[]} request={request} onRequestChange={setRequest} modelPicker={modelPicker} submitDisabled={needsModel}
      title={logo ? 'Design a logo' : branding ? 'Edit theme' : 'Edit subscription'}
      description={logo ? 'Describe a symbol, color or style for your logo.'
        : branding ? 'What colors, fonts or overall look would you like?'
          : 'Describe the change to this app. The existing refinement flow stages a saved candidate for review.'}
      requestPlaceholder={branding ? (logo ? 'A leaf inside a green circle' : 'Use sage green with warm white backgrounds') : undefined}
      helperText={branding ? 'Review the changes before you accept them.' : 'Review the result in its saved build session before accepting it.'}
      onSubmit={() => submit()} onDismiss={busy ? null : cancel} busy={busy} error={editError}
      submitLabel="Prepare edit" />}
    {pending && <>
      {!currentProposal && <p role="status" className="text-sm text-warning">This proposal uses an earlier build. Cancel it, then reload these settings to select the current build.</p>}
      <HarnessDecisionCard decision={decision} busy={busy} error={editError} onAction={submit} />
      <ActionButton variant="secondary" disabled={busy} onClick={cancel}>Cancel edit</ActionButton>
    </>}
    {result && <div className="space-y-3">
      <p role="status">{result.coding_worker?.metadata?.build_record_id || result.surface_result?.metadata?.build_record_id
        ? 'A result was saved. Open build review to check its validation and review state.'
        : 'The edit has no confirmed saved candidate. Open saved builds to check its result.'}</p>
      <LinkButton to={'/apps/' + encodeURIComponent(appId) + '/activity'}>Review saved builds</LinkButton>
    </div>}
    {!editing && error && <p role="alert" className="text-sm text-destructive">{error}</p>}
  </div>
}
