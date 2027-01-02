import { useEffect, useMemo, useState } from 'react'

import { studioFetch } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'
import {
  getStudioDemoAnalyticsApp,
  getStudioDemoAnalyticsPortfolio,
  getStudioDemoMetricDetail,
  isStudioDemoApp,
  isStudioDemoModeEnabled,
  isStudioUsageDemoModeEnabled,
} from './studioDemoData.js'

function demoModeActive() {
  return isStudioDemoModeEnabled() || isStudioUsageDemoModeEnabled()
}

function useAnalytics(view, period, appId) {
  const sessionKey = useStudioSessionKey()
  const [result, setResult] = useState(null)
  const [refreshKey, setRefreshKey] = useState(0)
  // A new selection invalidates the previous numbers on the first render,
  // before React cleans up the previous request.
  const request = useMemo(
    () => ({ view, period, appId, sessionKey, refreshKey }),
    [view, period, appId, sessionKey, refreshKey],
  )

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const { view, period, appId } = request
    const portfolio = view === 'portfolio'
    const canUseDemo = portfolio || isStudioDemoApp(appId)
    const unavailable = portfolio ? 'Portfolio analytics unavailable.' : 'App analytics unavailable.'

    function showDemo() {
      const data = portfolio ? getStudioDemoAnalyticsPortfolio(period) : getStudioDemoAnalyticsApp(appId, period)
      setResult({ request, data, dataMode: 'demo' })
    }

    async function load() {
      if (canUseDemo && isStudioUsageDemoModeEnabled()) return showDemo()
      const path = portfolio
        ? `/api/studio/analytics/portfolio?period=${encodeURIComponent(period)}`
        : `/api/studio/analytics/apps/${encodeURIComponent(appId)}?period=${encodeURIComponent(period)}&reference=dashboard`
      try {
        const response = await studioFetch(path, { signal, cache: 'no-store' })
        if (!response.ok) throw new Error(unavailable)
        const data = await response.json()
        if (!signal.aborted) setResult({ request, data, dataMode: 'live' })
      } catch (err) {
        if (signal.aborted) return
        if (canUseDemo && demoModeActive()) return showDemo()
        setResult({ request, error: err instanceof Error ? err.message : unavailable })
      }
    }

    load()
    return () => controller.abort()
  }, [request])

  const current = result?.request === request ? result : null
  return {
    data: current?.data ?? null,
    loading: !current,
    error: current?.error ?? null,
    dataMode: current?.dataMode ?? 'live',
    refresh: () => setRefreshKey(key => key + 1),
  }
}

export function usePortfolioAnalytics(period) {
  return useAnalytics('portfolio', period)
}

export function useAppAnalytics(appId, period) {
  return useAnalytics('app', period, appId)
}

/** Metric drill-down: /api/studio/analytics/apps/{appId}/metrics/{metricId} */
export async function fetchMetricDetail(appId, metricId, period, reference = 'target') {
  if (isStudioUsageDemoModeEnabled() && isStudioDemoApp(appId)) {
    return { payload: getStudioDemoMetricDetail(appId, metricId, period), dataMode: 'demo' }
  }
  try {
    const response = await studioFetch(
      `/api/studio/analytics/apps/${encodeURIComponent(appId)}/metrics/${encodeURIComponent(metricId)}?period=${encodeURIComponent(period)}&reference=${reference}`,
    )
    if (!response.ok) throw new Error('Metric detail unavailable.')
    return { payload: await response.json(), dataMode: 'live' }
  } catch (err) {
    if (demoModeActive() && isStudioDemoApp(appId)) {
      return { payload: getStudioDemoMetricDetail(appId, metricId, period), dataMode: 'demo' }
    }
    throw err
  }
}
