import { useEffect, useMemo, useState } from 'react'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'

import {
  ActionButton, LinkButton, StatusPill, StudioInlineEmptyState, StudioLoadingState, SurfaceCard,
} from '../../ui/components/StudioShared.jsx'
import { ResumeDocument } from './ProjectDocumentWorkspace.jsx'
import { fetchValueEngineConcept } from './projectRoomApi.js'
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

function Concept({ descriptor, appId }) {
  const version = descriptor.artifact_version
  const concept = documentContent(version)
  const status = reviewStatus(version, concept)
  const audience = text(concept.target_user) || entries(concept.target_users).join(', ')
  const jobs = entries(concept.core_jobs)
  const scope = concept.status === 'approved' ? entries(concept.approved_scope) : []
  return (
    <SurfaceCard accent className="min-w-0 space-y-5 [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-2">
        <StatusPill tone={status.tone}>{status.label}</StatusPill>
        <span className="text-sm text-muted-foreground">Concept version {version.version_number}</span>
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
      <div className="flex flex-wrap items-center gap-3">
        {descriptor.resume && <ResumeDocument appId={appId} descriptor={descriptor} />}
        <LinkButton to={projectDocumentPath(appId, version.id)}>Open concept in Project</LinkButton>
      </div>
    </SurfaceCard>
  )
}

export default function AppValueEnginePanel({ appId, app, buildRegistryId }) {
  const { auth, user, config } = useChatUI()
  const [attempt, setAttempt] = useState(0)
  const targetAppId = app?.app_id
  const linked = Boolean(appId && targetAppId && buildRegistryId && app.build_registry_id === buildRegistryId)
  const authority = JSON.stringify([user?.id, user?.user_id, user?.roles, user?.scopes, config?.appId, config?.app_id])
  const scope = useMemo(() => ({}), [appId, targetAppId, buildRegistryId, linked, auth, user, authority, attempt])
  const [state, setState] = useState(null)
  useEffect(() => {
    if (!linked) return undefined
    const controller = new AbortController()
    fetchValueEngineConcept({ appId, targetAppId, buildRegistryId, signal: controller.signal })
      .then(descriptor => { if (!controller.signal.aborted) setState({ scope, descriptor }) })
      .catch(() => { if (!controller.signal.aborted) setState({ scope, error: true }) })
    return () => controller.abort()
  }, [appId, targetAppId, buildRegistryId, linked, scope])

  if (!linked) return <StudioInlineEmptyState title="No linked build" description="Select an app with a registered build to review its concept." />
  if (state?.scope !== scope) return <StudioLoadingState label="Loading your concept…" />
  if (state.error) return (
    <div className="space-y-3">
      <p role="alert">The saved concept is unavailable for this app.</p>
      <ActionButton variant="outline" onClick={() => setAttempt(value => value + 1)}>Try again</ActionButton>
    </div>
  )
  if (!state.descriptor) return (
    <SurfaceCard className="space-y-4">
      <StudioInlineEmptyState title="No saved concept yet"
        description="Use Project to start or continue this app’s build. Value Engine helps you describe who needs the app and what they need to accomplish." />
      <LinkButton to={`/apps/${encodeURIComponent(appId)}/building`}>Open Project</LinkButton>
    </SurfaceCard>
  )
  return <Concept descriptor={state.descriptor} appId={appId} />
}
