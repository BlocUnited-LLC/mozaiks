import { useState } from 'react'

import { SummaryStrip } from '@mozaiks/chat-ui/ui'
import { ActionButton, StatusPill, StudioInlineEmptyState } from '../../ui/components/StudioShared.jsx'
import {
  displayTone, effectiveStatus, integrationGroup, isExpired, isExpiring,
  isRejected, needsAttention, statusLabel,
} from './connectorStatusModel.js'

export function humanize(key) {
  if (String(key || '').toLowerCase() === 'llms') return 'LLMs'
  return String(key || '').replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase())
}

export function appUsageLabel(item) {
  const count = Number(item?.app_usage_count || 0)
  if (count === 1) return 'Used by 1 app'
  if (count > 1) return `Used by ${count} apps`
  return null
}

function actionLabel(item, connector) {
  if (isExpired(connector)) return 'Renew key'
  if (isRejected(connector)) return 'Replace key'
  if (isExpiring(connector)) return 'Renew key'
  if (needsAttention(item, connector)) return 'Review setup'
  if (connector || effectiveStatus(item) === 'configured') return 'Manage'
  return 'Connect'
}

// ── category colors ───────────────────────────────────────────────────────────

const CATEGORY_COLORS = {
  llms:          { bg: 'bg-violet-500/15', text: 'text-violet-400',  border: 'border-violet-500/20' },
  database:      { bg: 'bg-blue-500/15',   text: 'text-blue-400',    border: 'border-blue-500/20' },
  email:         { bg: 'bg-emerald-500/15',text: 'text-emerald-400', border: 'border-emerald-500/20' },
  payments:      { bg: 'bg-orange-500/15', text: 'text-orange-400',  border: 'border-orange-500/20' },
  storage:       { bg: 'bg-amber-500/15',  text: 'text-amber-400',   border: 'border-amber-500/20' },
  sms:           { bg: 'bg-teal-500/15',   text: 'text-teal-400',    border: 'border-teal-500/20' },
  notifications: { bg: 'bg-sky-500/15',    text: 'text-sky-400',     border: 'border-sky-500/20' },
  auth:          { bg: 'bg-pink-500/15',   text: 'text-pink-400',    border: 'border-pink-500/20' },
  analytics:     { bg: 'bg-indigo-500/15', text: 'text-indigo-400',  border: 'border-indigo-500/20' },
  cache:         { bg: 'bg-rose-500/15',   text: 'text-rose-400',    border: 'border-rose-500/20' },
  default:       { bg: 'bg-muted/40',      text: 'text-muted-foreground', border: 'border-border/40' },
}

function categoryColors(category) {
  return CATEGORY_COLORS[String(category || '').toLowerCase()] || CATEGORY_COLORS.default
}

function ServiceAvatar({ name, category }) {
  const colors = categoryColors(category)
  const initial = String(name || '?')[0].toUpperCase()
  return (
    <div
      className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border text-sm font-bold ${colors.bg} ${colors.text} ${colors.border}`}
    >
      {initial}
    </div>
  )
}

// ── status dot ───────────────────────────────────────────────────────────────

const DOT_COLORS = {
  success:     'bg-emerald-400',
  warning:     'bg-amber-400',
  destructive: 'bg-red-400',
  default:     'bg-muted-foreground/30',
}

export function StatusDot({ tone }) {
  return (
    <span className={`inline-block h-2 w-2 shrink-0 rounded-full ${DOT_COLORS[tone] || DOT_COLORS.default}`} />
  )
}

// ── category filter tabs ──────────────────────────────────────────────────────

const ALL_TAB = 'all'

function CategoryTabs({ categories, active, onChange }) {
  const tabs = [ALL_TAB, ...categories]
  return (
    <div role="group" aria-label="Filter by category" className="flex flex-wrap gap-1.5">
      {tabs.map((tab) => {
        const isActive = tab === active
        const colors = tab === ALL_TAB ? null : categoryColors(tab)
        return (
          <button
            key={tab}
            type="button" aria-pressed={isActive}
            onClick={() => onChange(tab)}
            className={[
              'min-h-10 rounded-full px-3 py-1 text-xs font-medium transition-colors',
              isActive
                ? colors
                  ? `${colors.bg} ${colors.text} ${colors.border} border`
                  : 'bg-foreground/10 text-foreground border border-border'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/40',
            ].join(' ')}
          >
            {tab === ALL_TAB ? 'All' : humanize(tab)}
          </button>
        )
      })}
    </div>
  )
}

function IntegrationCard({ item, appScope, onOpen, renderActions }) {
  const { connector, requirements = [], verdict } = item
  const [need] = requirements
  const tone = verdict?.tone ?? displayTone(item)
  const group = integrationGroup(item)
  const isAttention = group === 'attention'
  const borderAccent = group === 'connected' ? 'border-l-emerald-500/60' : isAttention ? 'border-l-amber-500/60' : 'border-l-transparent'
  const usage = appScope
    ? need && (item.required ? 'Required' : 'Optional')
    : appUsageLabel(item) || 'Not used yet'

  return (
    <li className={`flex min-w-0 flex-col gap-3 rounded-lg border border-l-2 border-border/50 bg-card/40 p-4 [overflow-wrap:anywhere] transition-colors hover:bg-card/60 ${borderAccent}`}>
      <div className="flex items-start gap-3">
        <ServiceAvatar name={item.name} category={item.category} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-semibold text-foreground leading-snug">
              {item.name}
              {appScope && item.showServiceId && <span className="block text-xs font-normal text-muted-foreground">{item.id}</span>}
            </h3>
            <StatusDot tone={tone} />
          </div>
          <span className={`text-xs font-medium ${categoryColors(item.category).text}`}>
            {humanize(item.category)}
          </span>
          {need?.display_name && need.display_name !== item.name &&
            <p className="text-xs text-muted-foreground">{need.display_name}</p>}
        </div>
      </div>
      {item.description && <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">{item.description}</p>}
      <div className="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-border/30 pt-3">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <StatusPill tone={tone} dot={group !== 'available'} className={tone === 'destructive' ? 'text-foreground' : ''}>
            {verdict?.pill ?? statusLabel(effectiveStatus(item), item)}
          </StatusPill>
          {usage && <StatusPill tone="muted">{usage}</StatusPill>}
        </div>
        {renderActions ? renderActions(item) : (
          <ActionButton type="button" variant={isAttention ? 'primary' : 'secondary'} size="sm" className="min-h-10" onClick={() => onOpen(item)}>
            {actionLabel(item, connector)}
          </ActionButton>
        )}
      </div>
    </li>
  )
}

const GROUPS = { attention: 'Needs attention', connected: 'Connected', available: 'Available' }

export function IntegrationCatalog({ integrations, onOpen, summary, appScope = false, renderActions }) {
  const [selected, setSelected] = useState(() =>
    !appScope && integrations.some(item => item.category === 'llms') ? 'llms' : ALL_TAB,
  )
  const category = item => String(item.category || '').toLowerCase()
  const categories = [...new Set(integrations.map(category).filter(Boolean))]
  const active = categories.includes(selected) ? selected : ALL_TAB
  const filtered = active === ALL_TAB ? integrations : integrations.filter(item => category(item) === active)
  const counts = { attention: 0, connected: 0, available: 0 }
  for (const item of integrations) counts[integrationGroup(item)]++
  const groups = Object.entries(GROUPS).map(([id, title]) => ({
    id, title, items: filtered.filter(item => integrationGroup(item) === id),
  }))

  return (
    <div className="min-w-0 space-y-4">
      <SummaryStrip items={[
        { id: 'connected', label: 'Connected', value: counts.connected, detail: appScope ? 'Ready for this app' : 'Ready for apps' },
        { id: 'attention', label: 'Needs attention', value: counts.attention, detail: counts.attention ? 'Review setup' : 'No blockers' },
        appScope
          ? { id: 'required', label: 'Build requirements', value: integrations.reduce((sum, item) => sum + item.requirements.length, 0), detail: 'Including optional services' }
          : { id: 'used', label: 'Used by apps', value: summary?.used ?? integrations.filter(item => item.app_usage_count > 0).length, detail: 'Declared by builds' },
      ]} />
      {categories.length > 1 && <CategoryTabs categories={categories} active={active} onChange={setSelected} />}
      {integrations.length === 0 && <StudioInlineEmptyState
        title="No integrations available" description="The workspace integration catalog is empty." />}
      {groups.filter(group => group.items.length).map(group => (
        <section key={group.id} aria-labelledby={'integrations-' + group.id} className="space-y-3">
          <div className="flex items-center justify-between gap-3">
            <h2 id={'integrations-' + group.id} className="text-sm font-semibold text-foreground">{group.title}</h2>
            <span className="text-xs text-muted-foreground">{group.items.length}</span>
          </div>
          <ul className="grid min-w-0 grid-cols-[repeat(auto-fit,minmax(min(100%,16rem),1fr))] gap-3">
            {group.items.map(item => (
              <IntegrationCard key={item.id} item={item} appScope={appScope} onOpen={onOpen} renderActions={renderActions} />
            ))}
          </ul>
        </section>
      ))}
    </div>
  )
}
