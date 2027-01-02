import { useEffect, useMemo, useRef, useState } from 'react'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'
import { useStudioWorkflowStart } from '../../ui/components/useStudioWorkflowStart.jsx'
import { useNavigate } from 'react-router-dom'

import HarnessDecisionCard from '../../ui/components/HarnessDecisionCard.jsx'
import { ActionButton, LinkButton, StatusPill, StudioLoadingState } from '../../ui/components/StudioShared.jsx'
import { formatDateTimeLabel } from './AppStudioChrome.jsx'
import ReadableDocument from './ReadableDocument.jsx'
import RefinementControls from './RefinementControls.jsx'
import { buildRefinementTriggerPayload } from './refinement.js'
import { fetchProjectDocument } from './projectRoomApi.js'
import { documentContent, documentDecisionMatches, documentName, projectDocumentPath, versionDate, versionStatus } from './projectRoomModel.js'
import { studioFetch } from './studioApi.js'

export function ResumeDocument({ appId, descriptor }) {
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const active = useRef(null)
  useEffect(() => { const controller = new AbortController(); active.current = controller; return () => controller.abort() }, [])
  async function resume() {
    const controller = active.current
    if (busy || !controller || controller.signal.aborted) return
    setBusy(true); setError(null)
    try {
      const response = await studioFetch(`/api/studio/apps/${encodeURIComponent(appId)}/documents/${encodeURIComponent(descriptor.artifact_version.id)}/resume`, { method: 'POST', signal: controller.signal })
      const body = await response.json()
      if (!response.ok || body.chat_id !== descriptor.resume.chat_id || body.workflow_id !== descriptor.resume.workflow_id || body.app_id !== descriptor.resume.app_id) {
        throw new Error('The saved workflow could not be confirmed. Reload this document before resuming.')
      }
      if (!controller.signal.aborted) navigate('/chat?' + new URLSearchParams({ mode: 'workflow', workflow: body.workflow_id, chat_id: body.chat_id, app_id: body.app_id }))
    } catch (err) { if (!controller.signal.aborted) setError(err.message) }
    finally { if (!controller.signal.aborted) setBusy(false) }
  }
  return <div className="space-y-2"><ActionButton disabled={busy} onClick={resume}>{busy ? 'Opening…' : 'Resume workflow'}</ActionButton>{error && <p role="alert">{error}</p>}</div>
}

function DocumentRevision({ descriptor, appId }) {
  const [request, setRequest] = useState('')
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(null)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState(null)
  const [result, setResult] = useState(null)
  const [cancelling, setCancelling] = useState(false)
  const active = useRef(null)
  const revision = descriptor.refinement
  const scope = open && !pending ? JSON.stringify([revision.build_registry_id, revision.artifact_version_id]) : null
  const { startWorkflow, starting, error: startError, modelPicker, needsModel } = useStudioWorkflowStart(scope)

  useEffect(() => {
    const controller = new AbortController()
    active.current = controller
    studioFetch('/api/session/state?build_registry_id=' + encodeURIComponent(revision.build_registry_id), { signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error('The saved revision state is unavailable. Reload this document before editing.')
        const proposal = (await response.json()).session_state?.pending_harness_decision || null
        if (controller.signal.aborted) return
        setPending(proposal)
        if (proposal && documentDecisionMatches(proposal, descriptor)) setOpen(true)
        setReady(true)
      }).catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [descriptor, revision.build_registry_id])

  const currentProposal = !pending || documentDecisionMatches(pending, descriptor)
  const busy = starting || cancelling

  async function submit(action = null) {
    const controller = active.current
    const current = () => controller === active.current && !controller.signal.aborted
    if (!ready || busy || !currentProposal || !current() || (!action && !request.trim())) return
    setError(null)
    const triggerPayload = action ? {
      ...pending.trigger_payload, harness_action: { action_id: action.action_id },
      change_request_id: pending.change_request_id, revision_id: pending.revision_id,
    } : buildRefinementTriggerPayload({
      artifactKind: revision.artifact_kind, artifactKey: revision.artifact_key,
      artifactVersionId: revision.artifact_version_id, rawUserRequest: request,
      sourceSurface: 'project_document',
    })
    const response = await startWorkflow(null, {}, {
      trigger_source: 'refinement', app_id: revision.app_id, build_registry_id: revision.build_registry_id,
      trigger_payload: triggerPayload, signal: controller.signal,
    })
    if (!response || !current()) return
    if (response.execution_mode === 'harness_decision') {
      try {
        const saved = await studioFetch('/api/session/state?build_registry_id=' + encodeURIComponent(revision.build_registry_id), { signal: controller.signal })
        if (!saved.ok) throw new Error('The proposed revision could not be reloaded.')
        const proposal = (await saved.json()).session_state?.pending_harness_decision
        if (!current()) return
        if (!documentDecisionMatches(proposal, descriptor)) throw new Error('This proposal does not match the selected document version. Reload before continuing.')
        setPending(proposal)
      } catch (err) { if (current()) setError(err.message) }
    } else if (!response.chat_id) { setPending(null); setResult(response) }
  }

  async function cancel() {
    if (!pending) { setOpen(false); setRequest(''); return }
    const controller = active.current
    if (busy || !currentProposal || !controller || controller.signal.aborted) return
    setCancelling(true); setError(null)
    try {
      const response = await studioFetch('/api/session/decisions/resolve', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision_id: pending.decision_id, accepted: false, build_registry_id: revision.build_registry_id }),
        signal: controller.signal,
      })
      if (!response.ok) throw new Error('The revision could not be cancelled. Reload to check its saved state.')
      if (!controller.signal.aborted) { setPending(null); setOpen(false); setRequest('') }
    } catch (err) { if (!controller.signal.aborted) setError(err.message) }
    finally { if (!controller.signal.aborted) setCancelling(false) }
  }

  return <div className="space-y-3">
    {!currentProposal ? <p role="status">Another saved edit needs a decision. Return to its workspace before starting this revision.</p> : <>
      {!open && !result && <ActionButton disabled={!ready} onClick={() => setOpen(true)}>Revise this version</ActionButton>}
      {open && !pending && !result && <RefinementControls modes={[]} request={request} onRequestChange={setRequest} modelPicker={modelPicker} submitDisabled={needsModel}
        title="Revise this version" description="Describe the change. The saved version and its exact inputs stay attached to this new revision."
        helperText="The workflow proposes a revision for review. Dependent build steps may need to run again."
        onSubmit={() => submit()} onDismiss={busy ? null : cancel} busy={busy} error={error || startError} submitLabel="Prepare revision" />}
      {pending && <><HarnessDecisionCard decision={pending} busy={busy} error={error || startError} onAction={submit} />
        <ActionButton variant="secondary" disabled={busy} onClick={cancel}>Cancel revision</ActionButton></>}
    </>}
    {result && <><p role="status">The revision returned a result. Review its saved build before accepting changes.</p>
      <LinkButton to={`/apps/${encodeURIComponent(appId)}/activity`}>Review saved builds</LinkButton></>}
    {!open && (error || startError) && <p role="alert">{error || startError}</p>}
  </div>
}

export default function ProjectDocumentWorkspace({ appId, artifactVersionId, demoVersion = null }) {
  const { auth, user, config } = useChatUI()
  const actor = user?.id || user?.user_id || user?.email || null
  const authority = JSON.stringify([user?.roles || [], user?.scopes || [], config?.appId || config?.app_id || null])
  const scope = useMemo(() => ({}), [appId, artifactVersionId, auth, user, actor, authority, demoVersion])
  const [state, setState] = useState({ scope: null, descriptor: null, error: null })
  const descriptor = state.scope === scope ? state.descriptor : null
  const error = state.scope === scope ? state.error : null
  useEffect(() => {
    if (demoVersion) { setState({ scope, descriptor: { artifact_version: demoVersion, dependencies: [], routes: [] }, error: null }); return undefined }
    const controller = new AbortController()
    setState({ scope, descriptor: null, error: null })
    fetchProjectDocument(appId, artifactVersionId, { signal: controller.signal })
      .then(body => { if (!controller.signal.aborted) setState({ scope, descriptor: body, error: null }) })
      .catch(err => { if (!controller.signal.aborted) setState({ scope, descriptor: null, error: err.message }) })
    return () => controller.abort()
  }, [appId, artifactVersionId, demoVersion, scope])
  if (error) return <p role="alert">{error}</p>
  if (!descriptor) return <StudioLoadingState label="Loading the selected document…" />
  const version = descriptor.artifact_version
  const status = versionStatus(version)
  const resume = descriptor.resume
  return <div className="space-y-5">
    <div className="flex flex-wrap items-center gap-2">
      <StatusPill tone={status.tone}>{status.label}</StatusPill>
      <span className="text-xs text-muted-foreground">Version {version.version_number} · {formatDateTimeLabel(versionDate(version))}</span>
    </div>
    {resume && <ResumeDocument appId={appId} descriptor={descriptor} />}
    {descriptor.refinement && <DocumentRevision descriptor={descriptor} appId={appId} />}
    {descriptor.unavailable_reason && <p role="status" className="text-sm text-muted-foreground">{descriptor.unavailable_reason}</p>}
    {version.build_family === 'app_bundle' ? <LinkButton to={`/apps/${encodeURIComponent(appId)}/activity`}>Open build review</LinkButton>
      : <ReadableDocument family={version.build_family} content={documentContent(version)} />}
    <details className="rounded-xl border border-border p-4">
      <summary className="cursor-pointer text-sm font-semibold">Inputs and connected workflows</summary>
      <div className="mt-3 space-y-4 text-sm">
        <div><h3 className="font-semibold">Saved input versions</h3>
          {descriptor.dependencies.length ? <ul className="mt-2 space-y-2">{descriptor.dependencies.map(input => <li key={input.build_family}>
            {input.available && documentName(input.build_family)
              ? <LinkButton size="sm" variant="outline" to={projectDocumentPath(appId, input.artifact_version_id)}>{documentName(input.build_family)} · Version {input.version_number}</LinkButton>
              : <span>{documentName(input.build_family) || input.build_family}: {input.available ? 'saved' : 'unavailable'}</span>}
            {input.lifecycle_status && <span className="ml-2 text-muted-foreground">{input.lifecycle_status}</span>}
          </li>)}</ul> : <p className="mt-1 text-muted-foreground">No upstream versions were recorded.</p>}
        </div>
        {descriptor.routes.length > 0 && <div><h3 className="font-semibold">Revision paths</h3>
          <p className="mt-1 text-muted-foreground">These are the declared paths. The refinement review selects the applicable scope.</p>
          <ul className="mt-2 space-y-3">{descriptor.routes.map(route => <li key={route.change_class}>
            <strong className="capitalize">{route.change_class}</strong>: {route.workflows.map(name => name.replace(/([a-z])([A-Z])/g, '$1 $2')).join(' → ')}
            <div className="text-muted-foreground">Affected: {route.affected_declarative_families.map(family => documentName(family) || family).join(', ') || 'No families declared'}</div>
          </li>)}</ul>
        </div>}
      </div>
    </details>
  </div>
}
