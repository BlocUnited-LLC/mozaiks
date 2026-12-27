import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'
import ConceptValidation, { ConceptComparison, useConceptValidation } from '../../../workflows/ValueEngine/ui/ValueEngine/components/ConceptValidation.jsx'
import ValueRecommendation from '../../../workflows/ValueEngine/ui/ValueEngine/components/ValueRecommendation.jsx'

import {
  ActionButton, LinkButton, StatusPill, StudioInlineEmptyState, StudioLoadingState, SurfaceCard,
} from '../../ui/components/StudioShared.jsx'
import { useStudioWorkflowStart } from '../../ui/components/useStudioWorkflowStart.jsx'
import { ResumeDocument } from './ProjectDocumentWorkspace.jsx'
import { fetchSavedValueIdea, fetchValueEngineConcept } from './projectRoomApi.js'
import { documentContent, projectDocumentPath, versionStatus } from './projectRoomModel.js'

function text(value) {
  return typeof value === 'string' ? value.trim() : ''
}

function entries(value) {
  return Array.isArray(value) ? value.map(text).filter(Boolean) : []
}

function reviewStatus(version, concept) {
  // A saved draft can be the current build record before the owner decides.
  if (version.lifecycle_status !== 'current' || version.validation_status === 'failed') return versionStatus(version)
  switch (concept.status) {
    case 'approved': return { label: 'Approved', tone: 'success' }
    case 'draft': return { label: 'Awaiting review', tone: 'warning' }
    case 'changes_requested': return { label: 'Changes requested', tone: 'warning' }
    case 'cancelled': return { label: 'Cancelled', tone: 'default' }
    default: return { label: 'Review status unavailable', tone: 'default' }
  }
}

function Swot({ concept }) {
  const comparison = concept?.comparison
  const questions = [
    ['Strengths', 'What could this app do better?', text(comparison?.proposed_difference)],
    ['Weaknesses', 'What assumption could prove wrong?', text(concept?.validation_plan?.assumption)],
    ['Opportunities', 'What need might still be unmet?', text(concept?.opportunity_review?.unmet_need) || text(comparison?.limitation)],
    ['Threats', 'What might people keep using instead?', text(comparison?.current_approach)],
  ]
  return (
    <details className="rounded-xl border border-border p-4 text-sm [overflow-wrap:anywhere]">
      <summary className="cursor-pointer font-semibold text-foreground">SWOT analysis</summary>
      <p className="mt-2 text-muted-foreground">
        {questions.some(([, , answer]) => answer)
          ? 'These are possibilities to test. Each answer comes from this version of the concept.'
          : 'Use these questions to explore your idea. Your saved comparison will add detail here.'}
      </p>
      <dl className="mt-4 grid gap-4 sm:grid-cols-2">
        {questions.map(([label, question, answer]) => (
          <div key={label} className="min-w-0 space-y-1">
            <dt className="font-semibold text-foreground">{label}</dt>
            <dd className="text-muted-foreground">{question}</dd>
            {answer && <dd className="text-foreground">{answer}</dd>}
          </div>
        ))}
      </dl>
    </details>
  )
}

function Concept({ descriptor, appId, buildRegistryId, versions, selectVersion }) {
  const navigate = useNavigate()
  const version = descriptor.artifact_version
  const concept = documentContent(version)
  const validation = useConceptValidation({
    appId, buildRegistryId, targetAppId: version.app_id, artifactVersionId: version.id,
    reviewId: concept.review_id, chatId: version.source_chat_id,
  })
  const status = reviewStatus(version, concept)
  const audience = text(concept.target_user) || entries(concept.target_users).join(', ')
  const jobs = entries(concept.core_jobs)
  const scope = concept.status === 'approved' ? entries(concept.approved_scope) : []
  return (
    <SurfaceCard accent className="min-w-0 space-y-5 [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-2">
        <StatusPill tone={status.tone}>{status.label}</StatusPill>
        <span className="text-sm text-muted-foreground">Concept version {version.version_number}</span>
        {versions.length > 1 && <label className="flex flex-wrap items-center gap-2 text-sm">
          <span>Saved concepts</span>
          <select value={version.id} className="rounded-lg border border-border bg-background p-2 text-foreground"
            onChange={event => selectVersion(event.target.value)}>
            {versions.map(row => (
              <option key={row.id} value={row.id}>Version {row.version_number} · {row.lifecycle_status}</option>
            ))}
          </select>
        </label>}
      </div>
      <div>
        <h2 className="text-sm font-semibold text-muted-foreground">Value proposition</h2>
        <p className="mt-1 text-xl font-semibold leading-7 text-foreground">
          {text(concept.value_proposition) || 'No value proposition recorded.'}
        </p>
      </div>
      <div>
        <h3 className="text-sm font-semibold text-muted-foreground">Who it helps</h3>
        <p className="mt-1 text-foreground">{audience || 'No intended user recorded.'}</p>
      </div>
      <ValueRecommendation concept={concept} scope={validation.scope}
        historical={version.lifecycle_status !== 'current' || version.validation_status === 'failed'} />
      <ConceptComparison comparison={concept.comparison} suggestions={concept.unique_differentiators} opportunity={concept.opportunity_review} marketEvidence={concept.market_evidence} />
      <Swot concept={concept} />
      {jobs.length + scope.length > 0 && (
        <div className="grid gap-5 border-t border-border pt-5 sm:grid-cols-2">
          {[['What they need to do', jobs], ['Agreed scope', scope]].map(([label, items]) => items.length > 0 && (
            <section key={label}>
              <h3 className="text-sm font-semibold text-foreground">{label}</h3>
              <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-muted-foreground">
                {items.map((item, index) => <li key={index}>{item}</li>)}
              </ul>
            </section>
          ))}
        </div>
      )}
      <ConceptValidation state={validation} plan={concept.validation_plan} descriptor={descriptor} navigate={navigate} />
      <div className="flex flex-wrap items-center gap-3">
        {descriptor.resume && <ResumeDocument appId={appId} descriptor={descriptor} />}
        <LinkButton to={projectDocumentPath(appId, version.id)}>Open concept in Project</LinkButton>
      </div>
    </SurfaceCard>
  )
}

function FirstInterview({ idea }) {
  const pending = useRef(null)
  const [notes, edit] = useState('')
  const { startWorkflow, starting, error, modelPicker, needsModel } = useStudioWorkflowStart(idea.revision)
  useEffect(() => () => pending.current?.abort(), [])
  async function open() {
    if (pending.current) return
    const controller = new AbortController()
    pending.current = controller
    try {
      await startWorkflow('ValueEngine', {}, {
        signal: controller.signal, trigger_source: 'manual', action_id: 'open_saved_value_idea',
        app_id: idea.host_app_id, build_registry_id: idea.build_registry_id,
        trigger_payload: { dashboard_app_id: idea.dashboard_app_id, revision: idea.revision,
          ...(!idea.started && notes.trim() ? { peer_notes: notes.trim() } : {}) },
      })
    } finally { pending.current = null }
  }
  return (
    <SurfaceCard accent className="space-y-4 [overflow-wrap:anywhere]">
      <h2 className="text-base font-semibold">
        {idea.description ? 'Your saved idea' : idea.started ? 'Continue exploring your idea' : 'What could this app do better?'}
      </h2>
      {idea.description && <p className="whitespace-pre-wrap">{idea.description}</p>}
      <p className="text-sm text-muted-foreground">
        {idea.started ? 'Pick up where you left off in your Value Engine chat.'
          : idea.description ? 'Start by checking whether a tool people already use could solve this. Value Engine will compare the options and recommend what to try first.'
          : 'Share an interest, a task or a frustration. Value Engine will suggest a direction and explain whether it’s worth building.'}
      </p>
      {idea.description && !idea.started && <details className="text-sm">
        <summary className="cursor-pointer font-medium">Already asked potential users? Add their feedback</summary>
        <label className="mt-3 block">Notes from real conversations (optional)
          <textarea rows={3} maxLength={1200} value={notes} disabled={starting} onChange={e => edit(e.target.value)}
            className="mt-2 block w-full rounded-lg border border-border bg-background p-3 text-foreground"
            placeholder="What did they try, and where did it fall short? Leave out names and private details." />
        </label>
      </details>}
      {modelPicker}
      <div className="flex flex-wrap items-center gap-3">
        <ActionButton onClick={open} disabled={starting || needsModel}>
          {starting ? 'Opening…' : idea.started ? 'Resume Value Engine' : 'Start Value Engine'}
        </ActionButton>
        {!idea.description && <LinkButton variant="outline" to={`/apps/${encodeURIComponent(idea.dashboard_app_id)}/building`}>Open Project</LinkButton>}
      </div>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      <Swot />
    </SurfaceCard>
  )
}

export default function AppValueEnginePanel({ appId, app, buildRegistryId, artifactVersionId }) {
  const { auth, user, config } = useChatUI()
  const [attempt, setAttempt] = useState(0)
  const [selected, setSelected] = useState(null)
  const targetAppId = app?.app_id
  const linked = Boolean(appId && targetAppId && buildRegistryId && app.build_registry_id === buildRegistryId)
  const authority = JSON.stringify([user?.id, user?.user_id, user?.tenant_id, user?.workspace_id,
    user?.roles, user?.scopes, config?.appId, config?.app_id])
  const appScope = useMemo(() => ({}), [appId, targetAppId, buildRegistryId, linked, auth, user, authority, artifactVersionId])
  const version = selected?.appScope === appScope ? selected.id : artifactVersionId
  const scope = useMemo(() => ({}), [appScope, attempt, version])
  const [state, setState] = useState(null)
  useEffect(() => {
    if (!linked) return undefined
    const controller = new AbortController()
    let versions = []
    fetchValueEngineConcept({ appId, targetAppId, buildRegistryId, signal: controller.signal,
      artifactVersionId: version, onVersions: available => { versions = available } })
      .then(async descriptor => {
        let idea = null
        let unavailable = false
        if (!descriptor) {
          try {
            idea = await fetchSavedValueIdea({ appId, targetAppId, buildRegistryId, signal: controller.signal })
          } catch { unavailable = true }
        }
        if (!controller.signal.aborted) setState({ scope, descriptor, versions, idea, unavailable })
      })
      .catch(() => { if (!controller.signal.aborted) setState({ scope, error: true }) })
    return () => controller.abort()
  }, [appId, targetAppId, buildRegistryId, linked, scope, version])

  if (!linked) return <StudioInlineEmptyState title="No linked build" description="Select an app with a registered build to review its concept." />
  if (state?.scope !== scope) return <StudioLoadingState label="Loading your concept…" />
  if (state.error) return (
    <div className="space-y-3">
      <p role="alert">The saved concept is unavailable for this app.</p>
      <ActionButton variant="outline" onClick={() => setAttempt(value => value + 1)}>Try again</ActionButton>
    </div>
  )
  if (state.idea) return <FirstInterview key={state.idea.revision} idea={state.idea} />
  if (!state.descriptor) return (
    <SurfaceCard className="space-y-4">
      {state.unavailable ? <>
        <p role="alert">Could not confirm a saved idea for this app.</p>
        <ActionButton variant="outline" onClick={() => setAttempt(value => value + 1)}>Try again</ActionButton>
      </> : <StudioInlineEmptyState title="No saved concept yet"
        description="Use Project to start or continue this app’s build. Value Engine helps you describe who needs the app and what they need to accomplish." />}
      <LinkButton to={`/apps/${encodeURIComponent(appId)}/building`}>Open Project</LinkButton>
    </SurfaceCard>
  )
  return <Concept key={state.descriptor.artifact_version.id} descriptor={state.descriptor} appId={appId}
    buildRegistryId={buildRegistryId} versions={state.versions} selectVersion={id => setSelected({ appScope, id })} />
}
