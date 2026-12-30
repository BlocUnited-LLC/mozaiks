import { useEffect, useRef, useState } from 'react'
import { ChartColumn, Image, RefreshCw } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { Modal, PageHeader, SummaryStrip } from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace'
import { StatusPill, StudioErrorState, StudioLoadingState } from '../../ui/components/StudioShared.jsx'
import { formatCompactNumber, formatCurrencyValue, formatDateTimeLabel } from './AppStudioChrome.jsx'
import { getAppLifecycleLabel } from './appStudioModel.js'
import { DEFAULT_ANALYTICS_PERIOD, overviewMetric } from './analyticsModel.js'
import { useAppStudioData } from './useAppStudioData.js'
import { useAppAnalytics } from './useStudioAnalytics.js'
import { studioFetch } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'
import { OverviewHighlights, StudioPrivateOverview } from './PrivateAppOverview.jsx'
import AppOverviewFrame from './AppOverviewFrame.jsx'

const tool = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-xl border border-border bg-card px-3 text-sm font-semibold hover:bg-muted focus-visible:outline-2 focus-visible:outline-primary'

function OverviewIdentity({ appId, live, onMetrics, metricsButton, ...frame }) {
  const [images, setImages] = useState(null)
  useEffect(() => {
    if (!live) return
    const controller = new AbortController()
    studioFetch('/api/studio/apps/' + encodeURIComponent(appId) + '/branding', { signal: controller.signal })
      .then(response => response.ok ? response.json() : null)
      .then(body => {
        if (!controller.signal.aborted && body?.dashboard_app_id === appId) setImages(body.preview_images)
      }).catch(() => { /* Initials keep the app identifiable without artwork. */ })
    return () => controller.abort()
  }, [appId, live])
  return <AppOverviewFrame {...frame} logo={live && images?.logo} banner={live && images?.banner}
    tools={<>
      {live && <Link to={'/apps/' + encodeURIComponent(appId) + '/branding'} className={tool}>
        <Image size={16} aria-hidden="true" /> Branding
      </Link>}
      <button ref={metricsButton} type="button" className={tool} aria-haspopup="dialog" onClick={onMetrics}>
        <ChartColumn size={16} aria-hidden="true" /> Metrics
      </button>
    </>} />
}

function SelectedAppOverview({ dashboardAppId, targetAppId, buildRegistryId }) {
  const appId = targetAppId || dashboardAppId
  const [metricsOpen, setMetricsOpen] = useState(false)
  const metricsButton = useRef(null)
  const { data, loading, error, dataMode, refresh } = useAppStudioData(appId, buildRegistryId, { view: 'overview' })
  const {
    data: figures, loading: analyticsLoading, error: analyticsError, refresh: refreshAnalytics, dataMode: analyticsMode,
  } = useAppAnalytics(dashboardAppId, DEFAULT_ANALYTICS_PERIOD)
  // Selection changes remount this component. Keep same-selection controls in
  // place during refresh, but never display figures from a failed analytics read.
  const refreshing = loading || analyticsLoading
  const analytics = analyticsError || (figures?.app?.app_id && figures.app.app_id !== appId) ? null : figures
  if (loading && !data?.summary) return <StudioLoadingState label="Loading App Overview." />
  if (error || !data?.summary) return <StudioErrorState title="App Overview Unavailable" message={error || 'No summary returned.'} />
  const app = data.summary.app || {}
  const run = app.current_build_run
  const phase = run?.phase
  const phaseLabel = phase === 'genesis' ? 'Genesis Build' : phase === 'refinement' ? 'Refinement Run' : phase
  const stepLabel = typeof run?.active_workflow_id === 'string'
    ? run.active_workflow_id.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replaceAll('_', ' ') : null
  const usage = data.usage?.app_id && data.usage.app_id !== appId ? null : data.usage
  const unpriced = usage?.pricing_health?.status === 'unpriced_models'
    || (usage?.cost_source === 'not_configured' && Number(usage?.totals?.llm_calls || 0) > 0)
  const totals = usage?.totals
  const tokens = Number.isFinite(totals?.total_tokens) ? formatCompactNumber(totals.total_tokens) : null
  const cost = !unpriced && Number.isFinite(totals?.estimated_cost_usd) ? formatCurrencyValue(totals.estimated_cost_usd) : null
  const items = [
    { id: 'revenue', label: 'MRR', value: overviewMetric(analytics, 'mrr') ?? 'Unavailable', detail: 'Monthly recurring revenue' },
    { id: 'users', label: 'Active users', value: overviewMetric(analytics, 'active_users') ?? 'Unavailable', detail: 'Last 30 days' },
    { id: 'cost', label: 'Runtime cost', value: cost ?? 'Unavailable', detail: 'Estimated across up to 500 recent events' },
    { id: 'tokens', label: 'Tokens', value: tokens ?? 'Unavailable', detail: 'Up to 500 recent events' },
    { id: 'chats', label: 'Chats', value: formatCompactNumber(data.runs?.total, 'Unavailable') },
  ]
  const name = app.name || app.app_name || appId
  const root = '/apps/' + encodeURIComponent(dashboardAppId)
  const lifecycle = app.lifecycle_state || app.status
  const status = <>
    {lifecycle && <span className="inline-flex items-center gap-1.5">
      <span aria-hidden="true" className="size-2 rounded-full bg-current" />{getAppLifecycleLabel(lifecycle)}
    </span>}
    {phaseLabel && <Link to={'/apps/' + encodeURIComponent(dashboardAppId) + '/building'}
      className="inline-flex min-h-8 items-center font-semibold underline underline-offset-4 focus-visible:outline-2"
      aria-label={'Open Project: ' + phaseLabel + (stepLabel ? ' · ' + stepLabel : '')}>
      {phaseLabel}{stepLabel ? ' · ' + stepLabel : ''}
    </Link>}
    {(dataMode === 'demo' || analyticsMode === 'demo') && <StatusPill tone="warning">Demo data</StatusPill>}
  </>
  function refreshOverview() {
    if (refreshing) return
    refresh()
    refreshAnalytics()
  }
  function closeMetrics() {
    setMetricsOpen(false)
    requestAnimationFrame(() => metricsButton.current?.focus())
  }
  const refreshStatus = <>
    {refreshing && <p role="status" className="text-sm text-muted-foreground">Updating metrics…</p>}
    {analyticsError && !analyticsLoading && <p role="alert" className="text-sm text-warning">
      Revenue and active users could not be updated. Try refreshing again.
    </p>}
  </>
  const summary = <>
    {refreshStatus}
    <SummaryStrip items={items} />
    {unpriced && <p className="text-sm text-muted-foreground">Runtime cost is unavailable because some recorded models have no price.</p>}
    {run?.updated_at && <p className="text-sm text-muted-foreground">Build updated {formatDateTimeLabel(run.updated_at)}.</p>}
  </>
  // A host can open the metrics view with a different Factory app and build.
  // Its owner route is responsible for branding and the rest of its workspace.
  if (targetAppId) return <div className="min-w-0 space-y-5">
    <PageHeader title={name} subtitle={app.description || 'App overview'}
      actions={[{ id: 'refresh', label: 'Refresh', variant: 'outline' }]} onAction={refreshOverview} />
    <div className="flex flex-wrap items-center gap-2">{status}</div>
    {summary}
  </div>
  const privateApp = dataMode === 'live' && data.registeredApp?.app_id === dashboardAppId
  const highlights = privateApp && <OverviewHighlights {...{ dashboardAppId, analytics }}
    usageItems={[
      { label: 'Tokens', detail: 'Tokens in up to 500 recent events', value: tokens, to: root + '/usage' },
      { label: 'Est. cost', detail: 'Est. cost • Runtime cost in up to 500 recent events', value: cost, to: root + '/usage' },
    ]} />
  return <div className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
    <OverviewIdentity appId={dashboardAppId} live={dataMode === 'live'} name={name}
      description={app.description} status={status} highlights={highlights} metricsButton={metricsButton} onMetrics={() => setMetricsOpen(true)} />
    {privateApp && !metricsOpen && refreshStatus}
    {privateApp
      ? <StudioPrivateOverview {...{ dashboardAppId, name, lifecycle }} registeredApp={data.registeredApp} />
      : summary}
    {metricsOpen && <Modal open title="Metrics" size="large" onClose={closeMetrics}>
      <div className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong>{name}</strong>
          <button type="button" className="inline-flex min-h-11 items-center gap-2 text-sm font-semibold text-primary aria-disabled:opacity-60"
            aria-disabled={Boolean(refreshing)} onClick={refreshOverview}>
            <RefreshCw size={16} aria-hidden="true" /> Refresh
          </button>
        </div>
        {summary}
        <nav aria-label="Metric details" className="flex flex-wrap gap-x-6 gap-y-2 border-t border-border pt-4 text-sm font-semibold text-primary">
          <Link to={root + '/revenue'}>Revenue</Link>
          <Link to={root + '/audience'}>Audience</Link>
          <Link to={root + '/usage'}>Usage</Link>
        </nav>
      </div>
    </Modal>}
  </div>
}

export default function AppOverviewPage({ targetAppId = null, buildRegistryId = null } = {}) {
  const { appId: dashboardAppId } = useParams()
  const sessionKey = useStudioSessionKey()
  return <WorkspaceLayout>
    <SelectedAppOverview key={JSON.stringify([sessionKey, dashboardAppId, targetAppId, buildRegistryId])}
      {...{ dashboardAppId, targetAppId, buildRegistryId }} />
  </WorkspaceLayout>
}
