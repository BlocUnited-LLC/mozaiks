import { useEffect, useId, useState } from 'react'
import { BookOpen, FileText, MessageCircle, ArrowRight } from 'lucide-react'
import { Link } from 'react-router-dom'
import { useChatUI } from '@mozaiks/chat-ui'
import { fetchOverviewDocuments } from './projectRoomApi.js'
import { documentName, projectDocumentPath } from './projectRoomModel.js'
import { getStudioAccessToken } from './studioApi.js'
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

function RecentDocuments({ dashboardAppId, targetAppId, buildRegistryId }) {
  const [result, setResult] = useState(null)
  const [attempt, setAttempt] = useState(0)
  const linked = Boolean(targetAppId && buildRegistryId)
  useEffect(() => {
    if (!linked) return
    const controller = new AbortController()
    const { signal } = controller
    fetchOverviewDocuments(buildRegistryId, targetAppId, signal)
      .then(rows => { if (!signal.aborted) setResult({ rows }) })
      .catch(() => { if (!signal.aborted) setResult({ error: true }) })
    return () => controller.abort()
  }, [linked, targetAppId, buildRegistryId, attempt])

  if (!linked) return <p className="py-6 text-muted-foreground">Saved documents will appear here once a build is linked.</p>
  return <>
    <div className="flex flex-wrap items-center justify-between gap-x-3">
      <h3 className="font-semibold">Recent versions</h3>
      <Link to={'/apps/' + encodeURIComponent(dashboardAppId) + '/building'}
        className="inline-flex min-h-11 items-center gap-2 text-sm font-medium text-primary hover:underline">
        All versions <ArrowRight size={16} aria-hidden />
      </Link>
    </div>
    {!result ? <p role="status" className="py-5">Loading documents…</p>
      : result.error ? <p role="alert">Couldn’t load documents.{' '}
        <button type="button" className="min-h-11 text-primary underline" onClick={() => {
          setResult(null)
          setAttempt(value => value + 1)
        }}>Try again</button>
      </p>
        : !result.rows.length ? <p className="py-5 text-muted-foreground">No recent documents. Open Project to see earlier versions.</p>
          : <ul className="divide-y divide-border" aria-label="Recent project documents">
            {result.rows.map(row => <li key={row.id}>
              <Link to={projectDocumentPath(dashboardAppId, row.id)}
                className="flex min-h-14 items-center gap-3 rounded-lg px-1 py-3 hover:bg-muted/60 focus-visible:ring-2 focus-visible:ring-primary sm:px-3">
                <FileText size={18} className="shrink-0 text-primary" aria-hidden />
                <span className="min-w-0 flex-1 font-medium">{documentName(row.build_family)}</span>
                {Number.isInteger(row.version_number) && <span className="text-sm text-muted-foreground">Version {row.version_number}</span>}
                <ArrowRight className="shrink-0" size={16} aria-hidden />
              </Link>
            </li>)}
          </ul>}
  </>
}

const tabs = [
  { id: 'agent', label: 'Agent Chat', Icon: MessageCircle },
  { id: 'docs', label: 'Docs', Icon: BookOpen },
]

function PrivatePanels({ dashboardAppId, targetAppId, buildRegistryId, actorId, name, lifecycle, advisor, checking, showHighlights,
  chatAction, chatNotice, replyActions, mentions, docsAction }) {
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
    const next = event.key === 'Home' ? 'agent' : event.key === 'End' ? 'docs' : current === 'agent' ? 'docs' : 'agent'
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
      <div role="tabpanel" id={prefix + 'docs-panel'} aria-labelledby={prefix + 'docs'} hidden={current !== 'docs'}
        className="px-4 py-3 sm:px-6">
        {current === 'docs' && !checking && <>
          <RecentDocuments {...{ dashboardAppId, targetAppId, buildRegistryId }} />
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
  return <PrivateAppOverview {...{ dashboardAppId, actorId, name, lifecycle }}
    targetAppId={registeredApp.app_id} buildRegistryId={registeredApp.build_registry_id}
    advisor={{ overviewReviews: registeredApp.overview_reviews === true, workflow: 'StudioAdvisor', replyAgent: 'AdvisorAgent', appId: registeredApp.chat_app_id,
      projectRegistryId: registeredApp.build_registry_id, getAccessToken: getStudioAccessToken }} />
}
