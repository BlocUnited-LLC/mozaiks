import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Button } from '../../ui/primitives/Button.jsx'
import { ActionOutcome, isOutcome } from '../../ui/primitives/ActionOutcome.jsx'
import { subscriptionAdapter } from '../../ui/components/SubscriptionUpgrade.jsx'
import { billingPortalUpgrade } from '../../ui/lib/subscriptionUpgrade.js'
import { useChatUI } from '../../context/ChatUIContext'

/**
 * SubscriptionProfileTab — the signed-in person's plan, included usage and
 * billing actions on their own profile (/me?tab=billing).
 *
 * Provider-neutral. The billing adapter supplies the data and actions:
 *   loadSubscription({ data, signal }) -> Promise<MySubscription>
 *   changePlanHref(subscription) -> string
 *   openPayments({ intent: 'manage' | 'cancel', returnUrl, signal }) -> Promise<ActionOutcome>
 * The adapter is, in order: the `adapter` prop; a host adapter installed with
 * installSubscriptionUpgrade(billing) that implements loadSubscription; or the
 * MozaiksPay pack's billing_portal adapter for the pack's owner-only page.
 * Without one, only token wallets show (the platform's built-in Tokens page).
 *
 * MySubscription (billing_portal.get_my_subscription):
 *   { success: true, on_free_plan, plan_id, name, price_display,
 *     status: 'free'|'active'|'trialing'|'pending'|'past_due'|'ended'|'unknown',
 *     current_period_end, cancel_at_period_end: true|false|null,
 *     scheduled_change: { plan_id, name, effective_at } | null,
 *     allowances: [{ wallet_id, label, unit, amount, cadence, used?, period_end? }] }
 *   used (same unit as amount) and period_end are optional; with used, the
 *   allowance shows a meter: "62% of this month's AI usage".
 */

function getApiBase(config, api) {
  if (api && typeof api.getHttpBaseUrl === 'function') {
    const base = api.getHttpBaseUrl()
    if (typeof base === 'string') return base.replace(/\/+$/, '')
  }
  return (
    config?.apiUrl ||
    config?.api_url ||
    (typeof import.meta !== 'undefined' && import.meta.env?.VITE_API_URL) ||
    ''
  )
}

export function resolveProfileBilling(tab, adapter) {
  if (adapter) return adapter
  const installed = subscriptionAdapter()
  if (installed !== billingPortalUpgrade && typeof installed?.loadSubscription === 'function') return installed
  if (tab?.module_id === 'billing_portal' && tab.visibility === 'owner_only') return billingPortalUpgrade
  return null
}

function isSubscription(value) {
  return value !== null && typeof value === 'object' && value.success === true && typeof value.on_free_plan === 'boolean'
}

function formatDate(value) {
  const date = value ? new Date(value) : null
  if (!date || Number.isNaN(date.getTime())) return ''
  return date.toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric' })
}

function formatAmount(value) {
  return Number.isFinite(value) ? value.toLocaleString() : ''
}

// Only what the data proves: an unknown renewal reads "paid through", never "renews".
export function planStatusLine(subscription) {
  const end = formatDate(subscription.current_period_end)
  const change = subscription.scheduled_change
  switch (subscription.status) {
    case 'past_due':
      return 'Payment is past due. Update your payment method to keep this plan.'
    case 'pending':
      return 'Your plan is being activated.'
    case 'ended':
      return end ? `Ended on ${end}.` : 'This plan has ended.'
    case 'trialing':
    case 'active': {
      const lead = subscription.status === 'trialing' ? 'Trial' : 'Active'
      if (change?.name && formatDate(change.effective_at)) {
        return `${lead}. Changes to ${change.name} on ${formatDate(change.effective_at)}.`
      }
      if (subscription.cancel_at_period_end === true) return end ? `Cancels on ${end}.` : 'Cancels at the end of this period.'
      if (!end) return `${lead}.`
      return subscription.cancel_at_period_end === false ? `${lead}. Renews on ${end}.` : `${lead}. Paid through ${end}.`
    }
    default:
      return 'Plan status is unavailable right now.'
  }
}

function walletBalance(wallet) {
  const balance = wallet.balance?.balance ?? wallet.balance
  return Number.isFinite(balance) ? balance : null
}

function UsageRow({ wallet }) {
  const unit = wallet.unit || 'tokens'
  const remaining = walletBalance(wallet)
  const allowance = (wallet.plan_allowances || [])
    .map((item) => item.amount ?? item.token_amount)
    .filter(Number.isFinite)
    .reduce((sum, value) => sum + value, 0)
  const usedPercent = remaining !== null && allowance > 0 && remaining <= allowance
    ? Math.round(((allowance - remaining) / allowance) * 100)
    : null
  let detail = 'Balance unavailable'
  if (remaining !== null && usedPercent !== null) {
    detail = `${formatAmount(remaining)} of ${formatAmount(allowance)} ${unit} left · ${usedPercent}% used`
  } else if (remaining !== null) {
    detail = `${formatAmount(remaining)} ${unit} remaining`
  }
  return (
    <li className="rounded-xl border border-border bg-card px-4 py-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-sm font-semibold text-foreground">{wallet.label || wallet.wallet_id}</span>
        <span className="tabular-nums text-sm text-foreground">{detail}</span>
      </div>
      {usedPercent !== null ? (
        <div
          role="progressbar"
          aria-label={`${wallet.label || wallet.wallet_id} used`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={usedPercent}
          className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted"
        >
          <div className="h-full bg-primary" style={{ width: `${usedPercent}%` }} />
        </div>
      ) : null}
    </li>
  )
}

// Shown only when the adapter reports usage for the period: allowances[].used.
export function allowanceUsage(item) {
  if (!Number.isFinite(item?.used) || !Number.isFinite(item?.amount) || item.amount <= 0) return null
  const percent = Math.min(100, Math.max(0, Math.round((item.used / item.amount) * 100)))
  const noun = item.label || 'usage'
  const text = item.cadence === 'monthly' ? `${percent}% of this month's ${noun}` : `${percent}% of ${noun}`
  return { percent, text }
}

function AllowanceMeter({ item }) {
  const usage = allowanceUsage(item)
  if (!usage) return null
  const resets = formatDate(item.period_end)
  return (
    <div>
      <div className="flex flex-wrap justify-between gap-2 text-xs">
        <span className="text-foreground">{usage.text}</span>
        {resets ? <span>Resets on {resets}</span> : null}
      </div>
      <div
        role="meter"
        aria-label={usage.text}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={usage.percent}
        aria-valuetext={usage.text}
        className="mt-1 h-1.5 overflow-hidden rounded-full bg-muted"
      >
        <div className="h-full bg-primary" style={{ width: `${usage.percent}%` }} />
      </div>
    </div>
  )
}

function PlanSection({ billing, subscription, headingRef, headingId, onNavigate }) {
  const [slot, setSlot] = useState(null)
  const run = useRef(0)
  const controller = useRef(null)

  useEffect(() => () => controller.current?.abort(), [])

  const returnUrl = typeof window === 'undefined' ? '' : window.location.href
  const changeHref = billing.changePlanHref?.(subscription) || '/pricing'

  async function payments(intent) {
    const current = ++run.current
    controller.current?.abort()
    controller.current = new AbortController()
    setSlot({ kind: 'notice', busy: true, message: intent === 'cancel' ? 'Opening cancellation…' : 'Opening payments…' })
    let outcome
    try {
      outcome = await billing.openPayments({ intent, returnUrl, signal: controller.current.signal })
    } catch {
      outcome = null
    }
    if (run.current !== current) return
    setSlot(isOutcome(outcome) ? { ...outcome, intent } : {
      kind: 'error', intent,
      message: intent === 'cancel' ? 'Could not open cancellation. Nothing changed.' : 'Could not open payments. Nothing changed.',
    })
  }

  const free = subscription.on_free_plan || subscription.status === 'free'
  const canCancel = !free && ['active', 'trialing'].includes(subscription.status) && subscription.cancel_at_period_end !== true
  const allowances = Array.isArray(subscription.allowances) ? subscription.allowances : []

  return (
    <section role="region" aria-labelledby={headingId} className="space-y-3 rounded-2xl border border-border bg-card px-5 py-4">
      <h2 id={headingId} ref={headingRef} tabIndex={-1} className="text-base font-semibold text-foreground outline-none">
        Your plan
      </h2>
      {free ? (
        <p className="text-sm text-foreground">You&apos;re on Free.</p>
      ) : (
        <div className="space-y-1">
          <p className="text-lg font-semibold text-foreground">
            {subscription.name || subscription.plan_id}
            {subscription.price_display ? (
              <span className="ml-2 text-sm font-normal text-muted-foreground">{subscription.price_display}</span>
            ) : null}
          </p>
          <p className="text-sm text-muted-foreground">{planStatusLine(subscription)}</p>
        </div>
      )}
      {!free && allowances.length > 0 ? (
        <div>
          <h3 className="text-sm font-semibold text-foreground">What&apos;s included</h3>
          <ul className="mt-1 text-sm text-muted-foreground">
            {allowances.map((item) => (
              <li key={`${item.wallet_id}-${item.cadence}`} className="space-y-1">
                <span>
                  {formatAmount(item.amount)} {item.unit || 'tokens'}
                  {item.cadence === 'monthly' ? ' a month' : ''}
                  {item.label ? ` · ${item.label}` : ''}
                </span>
                <AllowanceMeter item={item} />
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-3">
        <Link to={changeHref} className="text-sm font-semibold text-primary underline">
          {free ? 'See plans' : 'Change plan'}
        </Link>
        {!free ? <Button onClick={() => payments('manage')}>Manage payments</Button> : null}
        {canCancel ? <Button variant="ghost" onClick={() => payments('cancel')}>Cancel plan</Button> : null}
      </div>
      {slot ? (
        <ActionOutcome
          outcome={slot}
          onNavigate={onNavigate}
          onOutcome={(next) => setSlot(next)}
          onRetry={() => payments(slot.intent || 'manage')}
          onDismiss={() => setSlot(null)}
        />
      ) : null}
    </section>
  )
}

/**
 * Props:
 *   tab      — the page descriptor from /api/me/profile-pages
 *   data     — the page action's hydrated result (MySubscription), or the
 *              platform's wallet summary for its built-in Tokens page
 *   adapter  — optional billing adapter (see above)
 */
export default function SubscriptionProfileTab({ tab, data: preloaded, adapter }) {
  const { config, auth, api } = useChatUI()
  const onNavigate = useNavigate()
  const apiBase = getApiBase(config, api)
  const billing = resolveProfileBilling(tab, adapter)
  const headingId = useId()
  const headingRef = useRef(null)
  const loadRun = useRef(0)

  const [plan, setPlan] = useState({ state: billing ? 'loading' : 'none' })
  const [wallets, setWallets] = useState(null)
  const [walletError, setWalletError] = useState(false)

  const loadPlan = useCallback(async ({ focus = false } = {}) => {
    if (!billing) return
    const current = ++loadRun.current
    const controller = new AbortController()
    setPlan({ state: 'loading', focus })
    try {
      const subscription = await billing.loadSubscription({
        data: isSubscription(preloaded) ? preloaded : null,
        signal: controller.signal,
      })
      if (loadRun.current !== current) return
      if (!isSubscription(subscription)) throw new Error('Subscription unavailable')
      setPlan({ state: 'ready', subscription, focus })
    } catch {
      if (loadRun.current === current) setPlan({ state: 'error', focus })
    }
  }, [billing, preloaded])

  useEffect(() => {
    void loadPlan()
    return () => { loadRun.current += 1 }
  }, [loadPlan])

  const planAlert = useRef(null)
  useEffect(() => {
    if (!plan.focus) return
    if (plan.state === 'ready') headingRef.current?.focus()
    if (plan.state === 'error') planAlert.current?.focus()
  }, [plan])

  const loadWallets = useCallback(async () => {
    if (Array.isArray(preloaded?.wallets)) {
      setWallets(preloaded.wallets)
      return
    }
    setWalletError(false)
    try {
      const token = (await auth?.getAccessToken?.()) ?? (await auth?.getToken?.())
      const headers = token ? { Authorization: `Bearer ${token}` } : {}
      const response = await fetch(`${apiBase}/api/me/tokens`, { headers })
      if (!response.ok) throw new Error(`${response.status}`)
      const body = await response.json()
      setWallets(Array.isArray(body.wallets) ? body.wallets : [])
    } catch {
      setWalletError(true)
    }
  }, [preloaded, apiBase, auth])

  useEffect(() => { void loadWallets() }, [loadWallets])

  return (
    <div className="space-y-4">
      {plan.state === 'loading' ? (
        <p role="status" aria-busy="true" tabIndex={-1} ref={(node) => { if (node && plan.focus) node.focus() }} className="text-sm text-muted-foreground outline-none">
          Loading your plan…
        </p>
      ) : null}
      {plan.state === 'error' ? (
        <div className="space-y-2 rounded-2xl border border-destructive/30 bg-destructive/10 px-5 py-4">
          <p ref={planAlert} tabIndex={-1} role="alert" className="text-sm text-destructive outline-none">
            Could not load your plan. Nothing changed.
          </p>
          <Button variant="secondary" size="sm" onClick={() => loadPlan({ focus: true })}>Retry</Button>
        </div>
      ) : null}
      {plan.state === 'ready' ? (
        <PlanSection
          billing={billing}
          subscription={plan.subscription}
          headingRef={headingRef}
          headingId={headingId}
          onNavigate={onNavigate}
        />
      ) : null}
      {walletError ? (
        <p role="alert" className="text-sm text-destructive">Could not load your usage right now.</p>
      ) : null}
      {wallets?.length ? (
        <section aria-label="Usage" className="space-y-2">
          <h2 className="text-base font-semibold text-foreground">Usage</h2>
          <ul className="space-y-2">
            {wallets.map((wallet) => <UsageRow key={wallet.wallet_id} wallet={wallet} />)}
          </ul>
        </section>
      ) : null}
      {!billing && wallets && wallets.length === 0 && !walletError ? (
        <p className="py-8 text-center text-sm text-muted-foreground">No usage to show for this app.</p>
      ) : null}
    </div>
  )
}
