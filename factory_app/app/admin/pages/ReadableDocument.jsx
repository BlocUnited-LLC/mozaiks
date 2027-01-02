import { useState } from 'react'

import { ActionButton } from '../../ui/components/StudioShared.jsx'
import {
  humanizeKey,
  isEmptyValue,
  isHexColor,
  isHiddenKey,
  itemTitle,
} from './projectRoomModel.js'

const MAX_DEPTH = 5

function Heading({ depth, children }) {
  const className = depth <= 1
    ? 'text-base font-semibold text-foreground'
    : depth === 2
      ? 'text-sm font-semibold text-foreground'
      : 'text-sm font-medium text-foreground/90'
  if (depth <= 1) return <h3 className={className}>{children}</h3>
  if (depth === 2) return <h4 className={className}>{children}</h4>
  return <h5 className={className}>{children}</h5>
}

function Swatch({ value }) {
  return (
    <span className="inline-flex items-center gap-2">
      {/* The colour is the document's own value, shown as data. */}
      <span
        aria-hidden="true"
        className="inline-block h-4 w-4 shrink-0 rounded border border-border"
        style={{ backgroundColor: value.trim() }}
      />
      <span className="font-mono text-xs">{value.trim()}</span>
    </span>
  )
}

function Scalar({ value }) {
  if (typeof value === 'boolean') return <span>{value ? 'Yes' : 'No'}</span>
  if (isHexColor(value)) return <Swatch value={value} />
  return <span className="whitespace-pre-wrap break-words">{String(value)}</span>
}

function isScalar(value) {
  return value === null || ['string', 'number', 'boolean'].includes(typeof value)
}

function visibleFields(value) {
  return Object.entries(value).filter(([key, item]) => !isHiddenKey(key) && !isEmptyValue(item))
}

function ValueBlock({ value, depth }) {
  if (isScalar(value)) {
    return <p className="text-sm leading-6 text-muted-foreground"><Scalar value={value} /></p>
  }
  if (Array.isArray(value)) {
    const items = value.filter((item) => !isEmptyValue(item))
    if (items.every(isScalar)) {
      return (
        <ul className="list-disc space-y-1 pl-5 text-sm leading-6 text-muted-foreground">
          {items.map((item, index) => <li key={index}><Scalar value={item} /></li>)}
        </ul>
      )
    }
    return (
      <div className="space-y-3">
        {items.map((item, index) => (
          <div key={index} className="border-l-2 border-border/60 pl-3">
            {isScalar(item) || Array.isArray(item)
              ? <ValueBlock value={item} depth={depth + 1} />
              : <Section title={itemTitle(item, index)} value={item} depth={depth + 1} />}
          </div>
        ))}
      </div>
    )
  }
  if (depth >= MAX_DEPTH) {
    return <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-md bg-muted/40 p-2 text-xs text-muted-foreground">{JSON.stringify(value, null, 2)}</pre>
  }
  return (
    <div className="space-y-4">
      {visibleFields(value)
        .map(([key, item]) => <Section key={key} title={humanizeKey(key)} value={item} depth={depth + 1} />)}
    </div>
  )
}

function Section({ title, value, depth }) {
  return (
    <section className="space-y-2">
      <Heading depth={depth}>{title}</Heading>
      <ValueBlock value={value} depth={depth} />
    </section>
  )
}

const IDEA_GROUPS = [
  ['What to build', ['value_proposition', 'core_jobs', 'approved_scope', 'deferred_scope', 'constraints', 'target_users']],
  ['Evidence and testing', ['comparison', 'opportunity_review', 'market_evidence', 'validation_plan', 'unique_differentiators']],
  ['Design and implementation', ['brand_intent', 'app_ui_requirements', 'api_endpoints', 'capability_pack_hints', 'surface_candidate_hints', 'agentic_capabilities']],
]

function Disclosure({ title, children }) {
  return (
    <details className="min-w-0 border-t border-border">
      <summary className="cursor-pointer rounded-sm py-3 text-sm font-semibold leading-5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary">
        {title}
      </summary>
      <div className="space-y-3 pb-3">{children}</div>
    </details>
  )
}

function IdeaSummary({ content }) {
  const remaining = new Map(visibleFields(content))
  function take(key) {
    const value = remaining.get(key)
    remaining.delete(key)
    return value
  }
  const name = take('app_name')
  const overview = take('concept_overview') ?? take('value_proposition')
  const audience = take('target_user')
  const groups = IDEA_GROUPS.map(([title, keys]) => [
    title, keys.filter(key => remaining.has(key)).map(key => [key, take(key)]),
  ])
  groups.push(['Document details', [...remaining]])
  return (
    <div className="space-y-4">
      {name != null && <Heading depth={1}><Scalar value={name} /></Heading>}
      {overview != null && <ValueBlock value={overview} depth={1} />}
      {audience != null && <Section title="Who it’s for" value={audience} depth={2} />}
      <div>
        {groups.map(([title, entries]) => entries.length > 0 && (
          <Disclosure key={title} title={title}>
            {entries.map(([key, value]) => {
              const label = humanizeKey(key)
              const nested = Array.isArray(value) ? value.some(item => !isScalar(item)) : !isScalar(value)
              return nested
                ? <Disclosure key={key} title={label}><ValueBlock value={value} depth={2} /></Disclosure>
                : <Section key={key} title={label} value={value} depth={2} />
            })}
          </Disclosure>
        ))}
      </div>
    </div>
  )
}

/** A saved JSON document shown as headings, paragraphs and lists. */
export default function ReadableDocument({ family, content }) {
  const [raw, setRaw] = useState(false)
  if (isEmptyValue(content)) {
    return <p className="text-sm text-muted-foreground">This version has no readable content saved.</p>
  }
  return (
    <div className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
      <div className="flex justify-end">
        <ActionButton variant="ghost" size="sm" onClick={() => setRaw((value) => !value)}>
          {raw ? 'Show readable' : 'Show raw'}
        </ActionButton>
      </div>
      {raw ? (
        <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-md bg-muted/40 p-3 text-xs text-foreground">
          {JSON.stringify(content, null, 2)}
        </pre>
      ) : family === 'concept' && !Array.isArray(content) && typeof content === 'object' ? (
        <IdeaSummary content={content} />
      ) : (
        <ValueBlock value={content} depth={0} />
      )}
    </div>
  )
}
