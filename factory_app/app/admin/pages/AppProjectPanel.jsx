import { useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'

import {
  ActionButton,
  StatusPill,
  StudioInlineEmptyState,
  StudioLoadingState,
  StudioSlideOver,
  SurfaceCard,
} from '../../ui/components/StudioShared.jsx'
import SavedBuildRecovery from './SavedBuildRecovery.jsx'
import ProjectBuildButton from './ProjectBuildButton.jsx'
import ProjectDocumentWorkspace from './ProjectDocumentWorkspace.jsx'
import { fetchOverviewProject, fetchProjectVersions } from './projectRoomApi.js'
import {
  buildSteps,
  documentName,
  latestDocuments,
  projectAction,
  projectDocumentPath,
  projectStatus,
  projectStatusSentence,
  projectVersions,
  versionDate,
  versionStatus,
} from './projectRoomModel.js'

function formatDay(value) {
  if (!value) return ''
  try {
    return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(new Date(value))
  } catch {
    return ''
  }
}

const EMPTY_RESULT = { versions: [], unknownFamilies: [], capped: false }

function useProjectVersions(buildRegistryId, dataMode, demoVersions, overviewTarget) {
  const [attempt, setAttempt] = useState(0)
  const [state, setState] = useState({ key: null, ...EMPTY_RESULT, error: null })
  const key = JSON.stringify([buildRegistryId, dataMode, overviewTarget, attempt])

  useEffect(() => {
    if (dataMode === 'demo' || !buildRegistryId) return undefined
    const controller = new AbortController()
    const { signal } = controller
    const pending = overviewTarget
      ? fetchOverviewProject(buildRegistryId, overviewTarget, signal)
      : fetchProjectVersions(buildRegistryId, { signal })
    pending
      .then(({ versions, unknownFamilies, capped }) => {
        if (!signal.aborted) setState({ key, versions, unknownFamilies, capped, error: null })
      })
      .catch((err) => {
        if (signal.aborted || err?.name === 'AbortError') return
        setState({ key, ...EMPTY_RESULT, error: err instanceof Error ? err.message : 'Saved documents unavailable.' })
      })
    return () => controller.abort()
  }, [buildRegistryId, dataMode, overviewTarget, key])

  const retry = () => setAttempt((value) => value + 1)
  if (dataMode === 'demo') return { loading: false, ...EMPTY_RESULT, versions: demoVersions, error: null, retry }
  if (!buildRegistryId) return { loading: false, ...EMPTY_RESULT, error: null, retry }
  return { loading: state.key !== key, ...state, retry }
}

const STEP_MARKS = {
  done: { icon: '✓', ring: 'border-success/60 bg-success/10 text-success', text: 'text-foreground' },
  next: { icon: '→', ring: 'border-primary/70 bg-primary/10 text-primary', text: 'text-foreground' },
  not_started: { icon: '', ring: 'border-border bg-muted/40 text-muted-foreground', text: 'text-muted-foreground' },
}

/** A short step date: "Sep 15", with the year only when it is not this year. */
function formatStepDay(value) {
  if (!value) return ''
  try {
    const date = new Date(value)
    const sameYear = date.getFullYear() === new Date().getFullYear()
    return new Intl.DateTimeFormat(undefined, sameYear
      ? { month: 'short', day: 'numeric' }
      : { month: 'short', day: 'numeric', year: 'numeric' }).format(date)
  } catch {
    return ''
  }
}

function stepDetail(step) {
  if (step.state === 'done') return `Done${step.date ? ` · ${formatStepDay(step.date)}` : ''}`
  return step.state === 'next' ? 'Next' : 'Not started'
}

/** The build steps in order, across the card: one row on wide screens, wrapping on narrow ones. */
function StepStrip({ steps }) {
  return (
    <ol aria-label="Build steps" className="grid grid-cols-2 gap-x-3 gap-y-4 sm:grid-cols-3 lg:grid-cols-6">
      {steps.map((step) => {
        const mark = STEP_MARKS[step.state] || STEP_MARKS.not_started
        return (
          <li key={step.family} className="flex min-w-0 items-start gap-2" aria-current={step.state === 'next' ? 'step' : undefined}>
            <span
              aria-hidden="true"
              className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-full border text-xs font-bold ${mark.ring}`}
            >
              {mark.icon}
            </span>
            <span className="min-w-0">
              <span className={`block text-sm font-semibold leading-5 ${mark.text}`}>{step.label}</span>
              <span className="block text-xs leading-5 text-muted-foreground">{stepDetail(step)}</span>
            </span>
          </li>
        )
      })}
    </ol>
  )
}

/** One top section: where the build stands, its one button, then the steps. */
function StatusSection({ status, action, steps, children }) {
  return (
    <SurfaceCard accent>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <p className="text-lg font-semibold leading-7 text-foreground">{projectStatusSentence(status, formatDay)}</p>
        <div className="shrink-0">
          {children || <ProjectBuildButton action={action} />}
        </div>
      </div>
      <div className="mt-5 border-t border-border/50 pt-4">
        <StepStrip steps={steps} />
      </div>
    </SurfaceCard>
  )
}

// Overview links to the existing exact-version workspace, so reloading a link
// or following it from another page still opens the same saved document.
function DocumentOpener({ dashboardId, id, onOpen, ...props }) {
  return dashboardId
    ? <Link to={projectDocumentPath(dashboardId, id)} {...props} />
    : <button type="button" onClick={() => onOpen(id)} {...props} />
}

function DocumentCard({ document, onOpen, dashboardId }) {
  const { version, status, name } = document
  return (
    <DocumentOpener dashboardId={dashboardId} id={version.id} onOpen={onOpen}
      className="block w-full min-w-0 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
      aria-label={`Open ${name}`}
    >
      <SurfaceCard className="h-full transition hover:border-primary/35">
        <div className="flex items-start justify-between gap-3">
          <h3 className="min-w-0 text-sm font-semibold text-foreground">{name}</h3>
          <StatusPill tone={status.tone}>{status.label}</StatusPill>
        </div>
        <p className="mt-2 text-xs text-muted-foreground">
          Version {version.version_number ?? '?'}{versionDate(version) ? ` · ${formatDay(versionDate(version))}` : ''}
        </p>
      </SurfaceCard>
    </DocumentOpener>
  )
}

function VersionList({ versions, capped, onOpen, dashboardId }) {
  if (versions.length === 0) return null
  return (
    <SurfaceCard>
      <details>
        {/* When the history pages were full, older versions exist beyond what is listed. */}
        <summary className="cursor-pointer text-sm font-semibold text-foreground">
          {capped ? `All versions: showing the latest ${versions.length}` : `All versions (${versions.length})`}
        </summary>
        <ul className="mt-3 divide-y divide-border/50">
          {versions.map((version) => {
            const status = versionStatus(version)
            return (
              <li key={version.id}>
                <DocumentOpener dashboardId={dashboardId} id={version.id} onOpen={onOpen} className="flex w-full flex-wrap items-center justify-between gap-2 rounded-md py-2.5 text-left text-sm hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                <span className="min-w-0 text-foreground">
                  {documentName(version.build_family)} · Version {version.version_number ?? '?'}
                </span>
                <span className="flex flex-wrap items-center gap-2">
                  <span className="text-xs text-muted-foreground">{formatDay(versionDate(version))}</span>
                  <StatusPill tone={status.tone}>{status.label}</StatusPill>
                </span>
                </DocumentOpener>
              </li>
            )
          })}
        </ul>
      </details>
    </SurfaceCard>
  )
}

/**
 * The app's Project: build status with one button, the build steps, its
 * saved documents, exact versions, and their bounded workflow actions.
 */
export default function AppProjectPanel({ appId, app, buildRegistryId, dataMode, demoVersions = [], overviewTarget, useBuildRoute = false, children }) {
  const { loading, versions: rows, unknownFamilies, capped, error, retry } = useProjectVersions(buildRegistryId, dataMode, demoVersions, overviewTarget)
  const [searchParams, setSearchParams] = useSearchParams()
  const openVersionId = overviewTarget ? null : searchParams.get('document')
  const dashboardId = overviewTarget ? appId : null
  const openVersion = (id) => setSearchParams((current) => {
    const next = new URLSearchParams(current)
    if (id) next.set('document', id)
    else next.delete('document')
    return next
  })
  const versions = useMemo(() => projectVersions(rows), [rows])
  const documents = useMemo(() => latestDocuments(versions), [versions])
  const steps = useMemo(() => buildSteps(versions), [versions])
  const status = useMemo(() => projectStatus({ versions, app, unknownFamilies }), [versions, app, unknownFamilies])
  const action = useMemo(() => {
    // Even an active imported app may still need host source preparation.
    if (useBuildRoute) {
      return { type: 'link', label: 'Open build', href: '/apps/' + encodeURIComponent(appId) + '/building' }
    }
    if (overviewTarget && status.kind === 'live') return null
    return projectAction({ status, app, appId })
  }, [status, app, appId, overviewTarget, useBuildRoute])
  const openDocument = versions.find((version) => version.id === openVersionId) || null

  const run = app?.current_build_run
  const lifecycle = app?.lifecycle_state || app?.status
  const mayHaveSavedBuild = (lifecycle === 'building' && run?.active_workflow_id === 'DesignDocs' && !run.artifact_version_id)
    || (lifecycle === 'review' && run?.active_workflow_id === 'AppGenerator' && Boolean(run.artifact_version_id))

  if (loading) return <StudioLoadingState label="Loading the project…" />

  // A failed read degrades this panel only; the rest of the page stays usable.
  if (error) {
    return (
      <div className="space-y-3">
        <StudioInlineEmptyState title="Saved documents could not be loaded" description={error} />
        <ActionButton variant="outline" size="sm" onClick={retry}>Try again</ActionButton>
      </div>
    )
  }

  return (
    <div className="space-y-5">
      <StatusSection status={status} action={action} steps={steps}>
        {!useBuildRoute && dataMode === 'live' && mayHaveSavedBuild
          && app.chat_app_id && app.app_id && buildRegistryId && app.build_registry_id === buildRegistryId
          && run.phase === 'genesis' && run.build_id && run.active_chat_id && (
            <SavedBuildRecovery
              key={JSON.stringify([app.app_id, app.chat_app_id, buildRegistryId, run.build_id, run.active_chat_id, run.artifact_version_id])}
              app={app} run={run}
            >
              <ProjectBuildButton action={action} />
            </SavedBuildRecovery>
          )}
      </StatusSection>
      {unknownFamilies.length > 0 ? (
        <div className="flex flex-wrap items-center gap-3">
          <p className="text-sm text-warning">Some documents could not be loaded.</p>
          <ActionButton variant="outline" size="sm" onClick={retry}>Try again</ActionButton>
        </div>
      ) : null}

      <section aria-labelledby="project-documents-heading" className="space-y-3">
        <h2 id="project-documents-heading" className="px-1 text-base font-semibold text-foreground">Documents</h2>
        {documents.length === 0 ? (
          <StudioInlineEmptyState
            title="No documents yet"
            description="Each build step saves a document here: the idea, the look and feel, the design, plans and pricing, the AI workflows, and the app."
          />
        ) : (
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {documents.map((document) => (
              <DocumentCard key={document.family} document={document} onOpen={openVersion} dashboardId={dashboardId} />
            ))}
          </div>
        )}
      </section>

      <VersionList versions={versions} capped={capped} onOpen={openVersion} dashboardId={dashboardId} />
      {children}

      <StudioSlideOver
        open={Boolean(openVersionId)}
        title={documentName(openDocument?.build_family) || 'Saved document'}
        onClose={() => openVersion(null)}
        maxWidthClass="max-w-2xl"
      >
        {openVersionId ? <ProjectDocumentWorkspace key={JSON.stringify([appId, openVersionId])} appId={appId} artifactVersionId={openVersionId} demoVersion={dataMode === 'demo' ? openDocument : null} /> : null}
      </StudioSlideOver>
    </div>
  )
}
