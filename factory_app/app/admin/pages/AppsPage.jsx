/**
 * AppsPage — curated workspace app directory.
 */

import { useEffect, useId, useMemo, useState } from 'react'
import { Link, matchPath, useNavigate, useSearchParams } from 'react-router-dom'

import {
  CollectionToolbar,
  InlineEmptyState,
  ResourceList,
} from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout, useWorkspaceAppSections } from '@mozaiks/chat-ui/workspace'
import {
  ActionButton,
  StudioErrorState,
  StudioLoadingState,
  StatusPill,
} from '../../ui/components/StudioShared.jsx'
import { WorkspaceStudioHero, formatCompactNumber } from './AppStudioChrome.jsx'
import BuildsInProgress from './BuildsInProgress.jsx'
import {
  buildAppDashboardHref,
  fetchDashboardConfig,
  getDefaultPortal,
} from './dashboardRoutes.js'
import buildWorkspacePortfolio from './workspaceStudioModel.js'
import { useWorkspaceApps } from './useWorkspaceApps.js'

const FILTER_OPTIONS = [
  { label: 'All', value: 'all' },
  { label: 'Needs input', value: 'needs-input' },
  { label: 'Building', value: 'building' },
  { label: 'Live', value: 'live' },
]
function matchesFilter(row, activeFilter) {
  if (activeFilter === 'all') return true
  return row.filterBucket === activeFilter
}

function sortByNeedsInput(rows) {
  return [...rows].sort((left, right) => (
    left.sortPriority - right.sortPriority ||
    right.updatedAt - left.updatedAt ||
    left.name.localeCompare(right.name)
  ))
}

function AppCell({ row, onOpen }) {
  const descriptionId = useId()
  if (!onOpen) {
    return (
      <div>
        <div className="font-semibold text-foreground">{row.name}</div>
        <div className="mt-1 max-w-xl text-sm leading-6 text-muted-foreground">{row.description}</div>
      </div>
    )
  }
  // The whole name-and-description block is the tap target. The aria-label
  // keeps the accessible name "Open <name>"; aria-describedby keeps the
  // description announced instead of being swallowed by that label.
  return (
    <button
      type="button"
      onClick={() => onOpen(row)}
      aria-label={`Open ${row.name}`}
      aria-describedby={descriptionId}
      className="group block min-h-11 cursor-pointer text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
    >
      <span className="block font-semibold text-foreground underline-offset-4 group-hover:underline group-focus-visible:underline">
        <span>{row.name}</span>
        <span aria-hidden="true"> ↗</span>
      </span>
      <span id={descriptionId} className="mt-1 block max-w-xl text-sm leading-6 text-muted-foreground">{row.description}</span>
    </button>
  )
}

const TrashIcon = () => (
  <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>
    <path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>
  </svg>
)

function AppPortalButton({ label, onClick }) {
  if (!label) return null
  return (
    <ActionButton
      onClick={onClick}
      size="sm"
      variant="outline"
      title={label}
      className="min-w-0 max-w-40 border-primary/35 text-primary hover:bg-primary/10 hover:text-primary"
    >
      <span className="truncate">{label}</span>
    </ActionButton>
  )
}

function AppMobileItem({ row, dashboardLabel, onOpen, onDashboard, onDelete }) {
  return (
    <article
      className="rounded-[1.15rem] border border-border/45 bg-card/34 p-4 shadow-sm shadow-black/5"
    >
      <div className="flex items-start justify-between gap-3">
        <AppCell row={row} onOpen={onOpen} />
        <StatusPill tone={row.snapshot.lifecycleTone}>{row.snapshot.lifecycleLabel}</StatusPill>
      </div>
      <div className="mt-3 text-sm leading-6 text-muted-foreground">
        <div>{row.stateLabel}</div>
        <div>Updated {row.updatedLabel}</div>
      </div>
      <div className="mt-3 flex items-center gap-2">
        {row.primaryAction?.kind === 'build' && (
          <ActionButton
            onClick={() => onOpen(row)}
            size="sm"
            variant="secondary"
            className="font-semibold"
          >
            Continue Build
          </ActionButton>
        )}
        {row.dashboardHref && (
          <AppPortalButton label={dashboardLabel} onClick={() => onDashboard(row)} />
        )}
        {onDelete && <ActionButton
          onClick={() => onDelete(row)}
          size="sm"
          variant="ghost"
          className="text-destructive hover:bg-destructive/10 px-2"
          aria-label="Delete app"
        >
          <TrashIcon />
        </ActionButton>}
      </div>
    </article>
  )
}

function AppsTable({ rows, dashboardLabel, onOpen, onDashboard, onDelete }) {
  const columns = [
    {
      id: 'app',
      header: 'App',
      width: '34%',
      render: (row) => <AppCell row={row} />,
    },
    {
      id: 'status',
      header: 'Status',
      width: '13%',
      render: (row) => <StatusPill tone={row.snapshot.lifecycleTone}>{row.snapshot.lifecycleLabel}</StatusPill>,
    },
    {
      id: 'state',
      header: 'State',
      width: '19%',
      cellClassName: 'text-muted-foreground',
      render: (row) => row.stateLabel,
    },
    {
      id: 'updated',
      header: 'Updated',
      width: '12%',
      cellClassName: 'text-muted-foreground',
      render: (row) => row.updatedLabel,
    },
    {
      id: 'action',
      header: '',
      width: '22%',
      headerClassName: 'text-right',
      cellClassName: 'text-right',
      render: (row) => (
        <span className="inline-flex items-center gap-1.5 justify-end">
          {row.primaryAction?.kind === 'build' && (
            <ActionButton
              onClick={(e) => { e.stopPropagation(); onOpen(row) }}
              size="sm"
              variant="secondary"
              className="font-semibold"
            >
              Continue Build
            </ActionButton>
          )}
          {row.dashboardHref && (
            <AppPortalButton label={dashboardLabel} onClick={(e) => { e.stopPropagation(); onDashboard(row) }} />
          )}
          {onDelete && <ActionButton
            onClick={(e) => { e.stopPropagation(); onDelete(row) }}
            size="sm"
            variant="ghost"
            className="text-destructive hover:bg-destructive/10 px-2"
            aria-label="Delete app"
          >
            <TrashIcon />
          </ActionButton>}
        </span>
      ),
    },
  ]

  return (
    <ResourceList
      items={rows}
      columns={columns}
      getItemId={(row) => row.id}
      onRowClick={onOpen}
      renderMobileItem={(row) => (
        <AppMobileItem row={row} dashboardLabel={dashboardLabel} onOpen={onOpen} onDashboard={onDashboard} onDelete={onDelete} />
      )}
      empty={{
        title: 'No apps match this search',
        description: 'Adjust the search term or clear the filter.',
      }}
    />
  )
}

function sectionHref(row, route, hostDashboardRoute) {
  let appId = row.app?.app_id
  if (hostDashboardRoute) {
    // The host's management URL carries its public app ID. The Factory target
    // in the same directory record can name a different resource.
    if (typeof row.dashboardHref !== 'string' || !row.dashboardHref.startsWith('/apps/')
        || /[?#\\]/.test(row.dashboardHref)) return null
    const match = matchPath({ path: hostDashboardRoute, caseSensitive: true }, row.dashboardHref)
    if (!match?.params.appId) return null
    try {
      appId = decodeURIComponent(match.params.appId)
    } catch {
      return null
    }
    if (appId === 'undefined' || appId === 'null') return null
  }
  if (typeof appId !== 'string' || !appId.trim() || appId === '.' || appId === '..'
      || appId === 'new' || /[/\\]/.test(appId)) return null
  return buildAppDashboardHref(route, appId)
}

function AppSectionChoices({ rows, section, hostDashboardRoute }) {
  return (
    <ul className="divide-y divide-border/50 rounded-2xl border border-border/50" aria-label={`Choose an app for ${section.label}`}>
      {rows.map(row => {
        const href = sectionHref(row, section.route, hostDashboardRoute)
        return (
          <li key={row.id}>
            {href ? (
              <Link to={href} aria-label={`Open ${section.label} for ${row.name}`}
                className="block min-h-11 rounded-xl px-4 py-3 text-sm font-semibold text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-primary">
                {row.name}
              </Link>
            ) : (
              <div className="px-4 py-3 text-sm">
                <span className="font-semibold">{row.name}</span>
                <span className="ml-2 text-muted-foreground">Section unavailable for this app</span>
              </div>
            )}
          </li>
        )
      })}
    </ul>
  )
}

export function AppsDirectory({
  apps, loading, error, deleteApp, navigationForApp, pagination,
  searchValue: controlledSearch, onSearchChange, activeFilter: controlledFilter, onFilterChange,
}) {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const sectionKeys = searchParams.getAll('section')
  const choosingSection = sectionKeys.length > 0
  const sections = useWorkspaceAppSections()
  const section = sectionKeys.length === 1 ? sections.find(item => item.key === sectionKeys[0]) : null
  const [dashboardConfig, setDashboardConfig] = useState(undefined)
  const [localSearch, setLocalSearch] = useState('')
  const [localFilter, setLocalFilter] = useState('all')
  const searchValue = controlledSearch ?? localSearch
  const activeFilter = controlledFilter ?? localFilter

  useEffect(() => {
    const controller = new AbortController()
    fetchDashboardConfig({ signal: controller.signal })
      .then((payload) => setDashboardConfig(payload))
      .catch((err) => {
        if (err?.name !== 'AbortError') {
          setDashboardConfig(null)
          console.error('[AppsPage] dashboard manifest load failed:', err)
        }
      })
    return () => controller.abort()
  }, [])

  const appPortal = useMemo(
    () => getDefaultPortal(dashboardConfig, 'app'),
    [dashboardConfig],
  )
  const appDashboardRoute = appPortal?.route ?? null
  const portalLabel = typeof appPortal?.label === 'string' && appPortal.label.trim()
  const dashboardLabel = dashboardConfig === undefined ? null : portalLabel || 'Dashboard'

  const portfolio = useMemo(() => {
    const model = buildWorkspacePortfolio(apps, { appDashboardRoute })
    if (!navigationForApp) return model
    return {
      ...model,
      rows: model.rows.map((row) => {
        const { primaryAction, dashboardHref } = navigationForApp(row.app) ?? {}
        return { ...row, primaryAction, dashboardHref }
      }),
    }
  }, [appDashboardRoute, apps, navigationForApp])

  const visibleRows = useMemo(() => {
    if (pagination) {
      const rowsByApp = new Map(portfolio.rows.map(row => [row.app, row]))
      return (apps || []).map(app => rowsByApp.get(app))
    }
    const search = searchValue.trim().toLowerCase()
    const filtered = portfolio.rows.filter((row) => {
      const matchesSearch = !search || row.searchText.includes(search)
      return matchesSearch && matchesFilter(row, activeFilter)
    })
    return sortByNeedsInput(filtered)
  }, [activeFilter, apps, pagination, portfolio.rows, searchValue])

  const filterOptions = useMemo(() => (
    FILTER_OPTIONS.map((filter) => ({
      ...filter,
      count: pagination ? undefined : filter.value === 'all'
        ? portfolio.rows.length
        : portfolio.rows.filter((row) => matchesFilter(row, filter.value)).length,
    }))
  ), [pagination, portfolio.rows])

  const summaryItems = [
    { id: 'tracked', label: pagination ? 'On this page' : 'Total', value: formatCompactNumber(portfolio.totalApps, '0') },
    { id: 'active', label: 'Live', value: formatCompactNumber(portfolio.activeCount, '0') },
    { id: 'build', label: 'In build', value: formatCompactNumber(portfolio.buildCount, '0') },
    { id: 'blocked', label: 'Needs input', value: formatCompactNumber(portfolio.blockingAlerts, '0') },
  ]

  function handleOpen(row) {
    navigate(row.primaryAction?.href || '/apps')
  }

  function handleDashboard(row) {
    navigate(row.dashboardHref)
  }

  async function handleDelete(row) {
    const buildRegistryId = row.id
    if (!buildRegistryId) return
    if (!window.confirm(`Remove "${row.name}" from your workspace?`)) return
    await deleteApp(buildRegistryId)
  }

  const needsHostRoute = Boolean(section && navigationForApp)
  const directoryLoading = loading || (needsHostRoute && dashboardConfig === undefined)
  const routeUnavailable = needsHostRoute && dashboardConfig !== undefined && !appDashboardRoute

  if (!choosingSection && !pagination && (loading || error)) {
    return (
      <WorkspaceLayout>
        {loading ? <StudioLoadingState label="Loading your apps…" /> : <StudioErrorState title="Could not load apps" message={error} />}
      </WorkspaceLayout>
    )
  }

  const backToApps = <Link to="/apps" className="inline-block text-sm font-semibold text-primary underline-offset-4 hover:underline">Back to My Apps</Link>
  if (choosingSection && !section) {
    return (
      <WorkspaceLayout>
        <div className="space-y-4">
          <InlineEmptyState title="Studio section unavailable" description="Choose a section from your Studio menu." />
          {backToApps}
        </div>
      </WorkspaceLayout>
    )
  }

  return (
    <WorkspaceLayout>
      <div className="space-y-6">
        <WorkspaceStudioHero
          title={section?.label ?? 'My Apps'}
          subtitle={section ? 'Choose an app to manage.' : pagination ? 'Manage your apps. Search and filters include all your apps.' : 'Manage your apps, continue builds, and open app Studio.'}
          summaryItems={section ? [] : pagination ? summaryItems.slice(0, 1) : summaryItems}
          summaryClassName="hidden md:block"
        />

        {/* Studio's own directory only: its buttons target Studio's build records. */}
        {!section && !navigationForApp && !pagination ? <BuildsInProgress apps={apps} /> : null}
        {section && backToApps}

        <section className="space-y-4">
          {pagination && !section && (
            <p className="px-1 text-xs text-muted-foreground md:hidden" aria-live="polite">
              On this page: <span className="font-semibold text-foreground">{summaryItems[0].value}</span>
            </p>
          )}
          <CollectionToolbar
            searchValue={searchValue}
            onSearchChange={onSearchChange ?? setLocalSearch}
            searchPlaceholder={pagination ? 'Search app names and descriptions...' : 'Search apps...'}
            filters={filterOptions}
            activeFilter={activeFilter}
            onFilterChange={onFilterChange ?? setLocalFilter}
          />
          {directoryLoading ? <StudioLoadingState label="Loading your apps…" /> : routeUnavailable ? (
            <StudioErrorState title="App navigation unavailable" message="Reload the page to load this workspace’s dashboard route." />
          ) : error ? (
            <div className="space-y-3">
              <StudioErrorState title="Could not load apps" message={error} />
              {pagination?.onRetry && <ActionButton onClick={pagination.onRetry}>Try again</ActionButton>}
            </div>
          ) : visibleRows.length > 0 ? (
            section
              ? <AppSectionChoices rows={visibleRows} section={section} hostDashboardRoute={needsHostRoute ? appDashboardRoute : null} />
              : <AppsTable
                  rows={visibleRows}
                  dashboardLabel={dashboardLabel}
                  onOpen={handleOpen}
                  onDashboard={handleDashboard}
                  onDelete={deleteApp ? handleDelete : null}
                />
          ) : portfolio.rows.length === 0 && !searchValue && activeFilter === 'all' && (!pagination || pagination.page === 1) ? (
            <InlineEmptyState
              title="No apps yet"
              description="Apps you create or manage will appear here."
            />
          ) : (
            <InlineEmptyState
              title={pagination && !searchValue && activeFilter === 'all' ? 'No apps on this page' : 'No apps match this search'}
              description={pagination && !searchValue && activeFilter === 'all' ? 'Go to the previous page to continue browsing.' : 'Adjust the search term or clear the filter.'}
            />
          )}
          {pagination && (
            <nav aria-label="Apps pagination" className="flex items-center justify-between gap-3">
              <span className="text-sm text-muted-foreground" aria-live="polite">Page {pagination.page}</span>
              <div className="flex gap-2">
                <ActionButton variant="outline" onClick={pagination.onPrevious} disabled={loading || !pagination.hasPrevious}>Previous</ActionButton>
                <ActionButton variant="outline" onClick={pagination.onNext} disabled={loading || Boolean(error) || !pagination.hasNext}>Next</ActionButton>
              </div>
            </nav>
          )}
        </section>

      </div>
    </WorkspaceLayout>
  )
}

export default function AppsPage() {
  const directory = useWorkspaceApps('Could not load your apps.')
  return <AppsDirectory {...directory} />
}
