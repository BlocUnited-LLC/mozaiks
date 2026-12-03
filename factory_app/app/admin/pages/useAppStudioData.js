import { useEffect, useState } from 'react'

import { studioFetch } from './studioApi.js'
import { resolveStudioApp } from './dashboardRoutes.js'
import {
  buildStudioDemoAppSummary,
  getStudioDemoActivity,
  getStudioDemoAdminStats,
  getStudioDemoBuildHistory,
  getStudioDemoRuns,
  getStudioDemoSessions,
  getStudioDemoUsagePayload,
  getStudioDemoWorkflowNames,
  isStudioDemoApp,
  isStudioDemoModeEnabled,
  isStudioUsageDemoModeEnabled,
} from './studioDemoData.js'

function buildDemoBuildState(appId, summary) {
  const lifecycleState = summary?.app?.lifecycle_state || 'draft'
  const workflowNames = getStudioDemoWorkflowNames(appId)
  const baseBrief =
    lifecycleState === 'active'
      ? 'Refine the live app without disrupting runtime operations.'
      : lifecycleState === 'deploying'
        ? 'Complete the release checks and final deployment tasks.'
        : 'Continue shaping the app brief and scoped implementation plan.'

  return {
    current_request: {
      text: baseBrief,
      request_kind: lifecycleState === 'draft' ? 'greenfield_app' : 'refinement',
      change_class: lifecycleState === 'needs_revision' ? 'patch' : 'feature',
      updated_at: summary?.app?.updated_at || summary?.app?.created_at || null,
    },
    current_plan: {
      summary: lifecycleState === 'active'
        ? 'Live app changes must preserve runtime stability while expanding product capability.'
        : 'Build is still shaping the active request into a reviewable app bundle.',
      build_tasks: [],
      owned_paths: ['app/modules', 'app/ui/pages', 'app/config'],
      acceptance_criteria: [],
      approvals_required: [],
      cost_implications: [],
      runtime_implications: [],
    },
    recent_requests: [
      {
        text: baseBrief,
        request_kind: lifecycleState === 'draft' ? 'greenfield_app' : 'refinement',
        change_class: lifecycleState === 'needs_revision' ? 'patch' : 'feature',
        saved_at: summary?.app?.updated_at || summary?.app?.created_at || null,
      },
    ],
    plan_state: lifecycleState === 'draft' ? 'draft_saved' : 'plan_ready',
    approval_state:
      lifecycleState === 'review' || lifecycleState === 'configuring'
        ? 'pending'
        : lifecycleState === 'needs_revision'
          ? 'rejected'
          : 'approved',
    last_saved_at: summary?.app?.updated_at || summary?.app?.created_at || null,
    supports_initial_compile: true,
    initial_compile_workflow: workflowNames[0] || 'AppGenerator',
    refinement_support: {
      patch: { available: true, workflow_id: 'AppGenerator' },
      design: { available: true, workflow_id: 'DesignDocs' },
      feature: { available: true, workflow_id: 'AppGenerator' },
      core: { available: true, workflow_id: 'ValueEngine' },
    },
    app_validation: {
      default_value: 'standard',
      options: [
        { value: 'standard', label: 'Standard', description: 'Run the default validation checks.' },
      ],
    },
  }
}

function buildDemoPayload(appId) {
  const summary = buildStudioDemoAppSummary(appId)
  return {
    summary,
    stats: getStudioDemoAdminStats(appId),
    runs: { runs: getStudioDemoRuns(appId), total: getStudioDemoRuns(appId).length },
    sessions: { sessions: getStudioDemoSessions(appId), total: getStudioDemoSessions(appId).length },
    usage: getStudioDemoUsagePayload(appId),
    buildState: { build: buildDemoBuildState(appId, summary) },
    buildHistory: getStudioDemoBuildHistory(appId),
    integrations: null,
    context: {
      app_id: appId,
      context_readiness: {
        status: 'ready',
        indexed_file_count: 42,
        primary_framework_label: 'Mozaiks App',
        framework_count: 2,
        validation_command_count: 3,
        warnings: [],
      },
      context_graph_status: {
        available: true,
        node_count: 96,
        edge_count: 148,
      },
      index_job: null,
    },
    activity: getStudioDemoActivity(appId),
  }
}

export function useAppStudioData(appId, expectedBuildRegistryId = null, { view = 'detail' } = {}) {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [dataMode, setDataMode] = useState('live')
  const [refreshKey, setRefreshKey] = useState(0)

  useEffect(() => {
    let cancelled = false
    const controller = new AbortController()
    const requestOptions = { signal: controller.signal }
    const demoMode = isStudioDemoModeEnabled()
    const usageDemoMode = isStudioUsageDemoModeEnabled()

    async function load() {
      try {
        if (usageDemoMode && isStudioDemoApp(appId)) {
          if (!cancelled) {
            setData(buildDemoPayload(appId))
            setDataMode('demo')
            setError(null)
          }
          return
        }

        const appsResponse = await studioFetch('/api/studio/apps', requestOptions)
        if (!appsResponse.ok) throw new Error('App registry unavailable.')
        const appsPayload = await appsResponse.json()
        if (cancelled) return
        const registeredApp = resolveStudioApp(appsPayload.apps, appId, expectedBuildRegistryId)
        const buildRegistryId = registeredApp?.build_registry_id || null
        const buildScope = buildRegistryId
          ? `build_registry_id=${encodeURIComponent(buildRegistryId)}`
          : `app_id=${encodeURIComponent(appId)}`

        // Keep page reads bounded without caching authenticated app/build responses.
        const detailFetch = path => view === 'detail' ? studioFetch(path, requestOptions) : Promise.resolve(null)
        const overviewFetch = path => view !== 'review' ? studioFetch(path, requestOptions) : Promise.resolve(null)
        const [
          overviewRes,
          statsRes,
          runsRes,
          sessionsRes,
          usageRes,
          buildRes,
          historyRes,
          integrationsRes,
          contextRes,
          runtimeMetricsRes,
        ] = await Promise.allSettled([
          studioFetch(`/api/studio/overview?${buildScope}`, requestOptions),
          view === 'usage'
            ? studioFetch(`/api/admin/stats?app_id=${encodeURIComponent(appId)}`, requestOptions)
            : detailFetch(`/api/admin/stats?app_id=${encodeURIComponent(appId)}`),
          overviewFetch(`/api/admin/runs?app_id=${encodeURIComponent(appId)}&limit=12`),
          detailFetch(`/api/admin/sessions?app_id=${encodeURIComponent(appId)}&limit=12`),
          overviewFetch(`/api/admin/usage?app_id=${encodeURIComponent(appId)}&limit=500`),
          detailFetch(`/api/studio/build?${buildScope}`),
          buildRegistryId && view !== 'overview' && view !== 'usage'
            ? studioFetch(`/api/studio/build/history?build_registry_id=${encodeURIComponent(buildRegistryId)}&build_family=app_bundle&limit=8`, requestOptions)
            : Promise.resolve(null),
          detailFetch(`/api/studio/integrations?app_id=${encodeURIComponent(appId)}`),
          detailFetch(`/api/studio/apps/${encodeURIComponent(appId)}/context`),
          detailFetch('/api/admin/metrics/runtime'),
        ])
        if (cancelled) return

        const overview = overviewRes.status === 'fulfilled' && overviewRes.value?.ok ? await overviewRes.value.json() : null
        const stats = statsRes.status === 'fulfilled' && statsRes.value?.ok ? await statsRes.value.json() : null
        const runs = runsRes.status === 'fulfilled' && runsRes.value?.ok ? await runsRes.value.json() : null
        const sessions = sessionsRes.status === 'fulfilled' && sessionsRes.value?.ok ? await sessionsRes.value.json() : null
        const usage = usageRes.status === 'fulfilled' && usageRes.value?.ok ? await usageRes.value.json() : null
        const buildState = buildRes.status === 'fulfilled' && buildRes.value?.ok ? await buildRes.value.json() : null
        const buildHistory = historyRes.status === 'fulfilled' && historyRes.value?.ok ? await historyRes.value.json() : null
        const integrations = integrationsRes.status === 'fulfilled' && integrationsRes.value?.ok ? await integrationsRes.value.json() : null
        const context = contextRes.status === 'fulfilled' && contextRes.value?.ok ? await contextRes.value.json() : null
        const runtimeMetrics = runtimeMetricsRes.status === 'fulfilled' && runtimeMetricsRes.value?.ok ? await runtimeMetricsRes.value.json() : null

        if (!overview) {
          throw new Error('App summary unavailable.')
        }

        if (!cancelled) {
          setData({
            summary: overview,
            stats,
            runs,
            sessions,
            usage,
            buildState,
            buildHistory,
            buildRegistryId,
            registeredApp,
            integrations,
            context,
            runtimeMetrics,
            activity: [],
          })
          setDataMode('live')
          setError(null)
        }
      } catch (err) {
        if (!cancelled) {
          if (demoMode && isStudioDemoApp(appId)) {
            setData(buildDemoPayload(appId))
            setDataMode('demo')
            setError(null)
          } else {
            setError(err instanceof Error ? err.message : 'App Studio data could not be loaded.')
          }
        }
      } finally {
        if (!cancelled) setLoading(false)
      }
    }

    setLoading(true)
    load()
    return () => {
      cancelled = true
      controller.abort()
    }
  }, [appId, expectedBuildRegistryId, view, refreshKey])

  return {
    data,
    loading,
    error,
    dataMode,
    refresh: () => setRefreshKey((k) => k + 1),
  }
}

export default useAppStudioData
