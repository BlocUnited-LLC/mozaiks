import { useEffect, useId, useState } from 'react'
import { FolderOpen, MessageCircle } from 'lucide-react'
import { Link } from 'react-router-dom'
import { useChatUI } from '@mozaiks/chat-ui'
import AppProjectPanel from './AppProjectPanel.jsx'
import { AppLaunch } from './AppLaunchPage.jsx'
import { resolveStudioApp } from './dashboardRoutes.js'
import { getStudioAccessToken, studioFetch } from './studioApi.js'
import { DEFAULT_ANALYTICS_PERIOD, overviewMetric } from './analyticsModel.js'
import { useAppAnalytics } from './useStudioAnalytics.js'
import PrivateAgentChat, { advisorReady } from './PrivateAgentChat.jsx'

export function OverviewHighlights({ analytics, dashboardAppId, usageItems }) {
  const root = '/apps/' + encodeURIComponent(dashboardAppId)
  const items = [
    { label: 'Recurring revenue', detail: 'Monthly recurring revenue (MRR)', suffix: '/mo', value: overviewMetric(analytics, 'mrr'), to: root + '/revenue' },
    { label: 'Active users', detail: 'Active users in the last 30 days', value: overviewMetric(analytics, 'active_users'), to: root + '/audience' },
    ...(usageItems || [{ label: 'Paying users', value: overviewMetric(analytics, 'paying_users'), to: root + '/audience' }]),
  ].filter(item => item.value != null)
  if (!items.length) return null
  return <nav aria-label="App highlights" className="flex min-w-0 divide-x divide-border rounded-xl border border-border bg-card/95 p-1 text-foreground">
    {items.map(({ label, detail, value, suffix, to }) =>
      <Link key={label} to={to} title={detail}
        className="flex min-h-11 min-w-0 flex-1 flex-col items-center justify-center px-1 text-center hover:bg-muted focus-visible:outline-2 focus-visible:outline-primary sm:flex-row sm:gap-2 sm:px-3">
        <span className="text-xs leading-tight text-muted-foreground sm:text-sm">
          {detail ? <><span aria-hidden>{label}</span><span className="sr-only">{detail}</span></> : label}
        </span>
        <strong className="text-sm tabular-nums sm:text-base">{value}{suffix && <span className="inline-block whitespace-nowrap text-xs font-normal" aria-hidden>{suffix}</span>}</strong>
      </Link>)}
  </nav>
}

// Embedded owners have a dashboard binding, not necessarily access to runtime
// administration. Use the owner analytics read and leave deeper metrics on demand.
function LinkedHighlights({ dashboardAppId, targetAppId }) {
  const { data, error, dataMode, loading } = useAppAnalytics(dashboardAppId, DEFAULT_ANALYTICS_PERIOD)
  if (loading || error || dataMode !== 'live' || data?.app?.app_id !== targetAppId) return null
  return <OverviewHighlights analytics={data} dashboardAppId={dashboardAppId} />
}

// Dashboard links, Factory history and the advisor can use three different IDs.
// A host without the verified Factory record must resolve that binding on entry.
function OverviewProject({ dashboardAppId, targetAppId, buildRegistryId, actorId, registeredApp, projectExtras }) {
  const linked = Boolean(targetAppId && buildRegistryId)
  const [result, setResult] = useState(null)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!linked || registeredApp) return
    const controller = new AbortController()
    const { signal } = controller
    async function load() {
      const response = await studioFetch('/api/studio/apps', { signal, cache: 'no-store' })
      if (!response.ok) throw new Error('Project unavailable.')
      const { apps } = await response.json()
      const app = resolveStudioApp(apps, targetAppId, buildRegistryId)
      if (!signal.aborted) setResult({ app })
    }
    load().catch(() => { if (!signal.aborted) setResult({ error: true }) })
    return () => controller.abort()
  }, [linked, registeredApp, targetAppId, buildRegistryId, attempt])

  if (!linked) return <p className="py-6 text-muted-foreground">Build progress and documents will appear here once a build is linked.</p>
  if (!registeredApp && !result) return <p role="status">Loading the project…</p>
  const app = registeredApp || result?.app
  if (app?.app_id !== targetAppId || app.build_registry_id !== buildRegistryId ||
    (app.owner_user_id && app.owner_user_id !== actorId)) {
    return <p role="alert">Couldn’t verify this app’s project.{' '}
      {!registeredApp && <button type="button" className="min-h-11 text-primary underline" onClick={() => {
        setResult(null)
        setAttempt(value => value + 1)
      }}>Try again</button>}
    </p>
  }
  return <AppProjectPanel appId={dashboardAppId} app={app} buildRegistryId={buildRegistryId}
    dataMode="live" overviewTarget={targetAppId} useBuildRoute={!registeredApp}>
    {projectExtras}
    <AppLaunch appId={dashboardAppId} embedded />
  </AppProjectPanel>
}

const tabs = [
  { id: 'agent', label: 'Agent Chat', Icon: MessageCircle },
  { id: 'project', label: 'Project', Icon: FolderOpen },
]

function PrivatePanels({ dashboardAppId, targetAppId, buildRegistryId, actorId, name, lifecycle, advisor, checking, showHighlights,
  chatAction, chatNotice, replyActions, mentions, docsAction, registeredApp, projectExtras }) {
  const prefix = useId()
  const [current, select] = useState('agent')
  const { setPageHasAssistant } = useChatUI()
  const hasAssistant = !checking && advisorReady(advisor)
  useEffect(() => {
    if (!hasAssistant) return
    setPageHasAssistant?.(true)
    return () => setPageHasAssistant?.(false)
  }, [setPageHasAssistant, hasAssistant])

  function move(event) {
    if (!['Home', 'End', 'ArrowLeft', 'ArrowRight'].includes(event.key)) return
    const next = event.key === 'Home' ? 'agent' : event.key === 'End' ? 'project' : current === 'agent' ? 'project' : 'agent'
    event.preventDefault()
    document.getElementById(prefix + next)?.focus()
    select(next)
  }
  return <div data-private-overview="" hidden={checking} className="min-w-0 space-y-2 [overflow-wrap:anywhere] sm:space-y-3">
    {showHighlights && lifecycle === 'active' && !checking && targetAppId && buildRegistryId &&
      <LinkedHighlights {...{ dashboardAppId, targetAppId }} />}
    <div role="tablist" aria-label="Private workspace" onKeyDown={move}
      className="grid grid-cols-2 gap-1 rounded-2xl border border-border bg-card/60 p-1">
      {tabs.map(({ id, label, Icon }) => <button key={id} type="button" role="tab" id={prefix + id}
        aria-selected={current === id} aria-controls={prefix + id + '-panel'}
        tabIndex={current === id ? 0 : -1} onClick={() => select(id)}
        className="flex min-h-11 items-center justify-center gap-2 rounded-xl border border-transparent text-sm font-semibold text-muted-foreground hover:bg-muted/60 focus-visible:ring-2 focus-visible:ring-primary aria-selected:border-primary/45 aria-selected:bg-primary/10 aria-selected:text-primary sm:text-base">
        <Icon aria-hidden size={18} />{label}
      </button>)}
    </div>
    <div className="min-w-0 overflow-hidden rounded-2xl border border-border bg-card/70">
      <div role="tabpanel" id={prefix + 'agent-panel'} aria-labelledby={prefix + 'agent'} hidden={current !== 'agent'}>
        <PrivateAgentChat {...{ advisor, actorId, dashboardAppId, name, lifecycle, checking, chatAction, chatNotice, replyActions, mentions }}
          historyEnabled={Boolean(targetAppId && buildRegistryId)} />
      </div>
      <div role="tabpanel" id={prefix + 'project-panel'} aria-labelledby={prefix + 'project'} hidden={current !== 'project'}
        className="px-4 py-3 sm:px-6">
        {current === 'project' && !checking && <>
          <OverviewProject {...{ dashboardAppId, targetAppId, buildRegistryId, actorId, registeredApp, projectExtras }} />
          {docsAction && <div className="mt-3 border-t border-border py-3">{docsAction}</div>}
        </>}
      </div>
    </div>
  </div>
}

// The host must verify owner access first. Changing any binding discards the previous transcript and drafts.
export function PrivateAppOverview(props) {
  const { actorId, dashboardAppId, targetAppId, buildRegistryId, advisor } = props
  if (!actorId || !dashboardAppId) return null
  const scope = JSON.stringify([actorId, dashboardAppId, targetAppId, buildRegistryId,
    advisor?.workflow, advisor?.appId, advisor?.projectRegistryId, advisor?.replyAgent, advisor?.overviewReviews])
  return <PrivatePanels key={scope} {...props} />
}

export function StudioPrivateOverview({ dashboardAppId, registeredApp, name, lifecycle }) {
  const { user } = useChatUI()
  const actorId = user?.id || user?.user_id
  if (!registeredApp || registeredApp.app_id !== dashboardAppId ||
    (registeredApp.owner_user_id && registeredApp.owner_user_id !== actorId)) return null
  return <PrivateAppOverview {...{ dashboardAppId, actorId, name, lifecycle, registeredApp }}
    targetAppId={registeredApp.app_id} buildRegistryId={registeredApp.build_registry_id}
    advisor={{ overviewReviews: registeredApp.overview_reviews === true, workflow: 'StudioAdvisor', replyAgent: 'AdvisorAgent', appId: registeredApp.chat_app_id,
      projectRegistryId: registeredApp.build_registry_id, getAccessToken: getStudioAccessToken }} />
}
