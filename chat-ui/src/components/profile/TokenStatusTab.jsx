import { useState, useEffect, useCallback, useRef } from 'react'
import { Link } from 'react-router-dom'
import { Button } from '../../ui/primitives/Button.jsx'
import { useChatUI } from '../../context/ChatUIContext'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

function WalletRow({ wallet }) {
  const balance = wallet.balance?.balance ?? wallet.balance
  const balanceKnown = Number.isFinite(balance)
  const unit = wallet.unit || 'tokens'
  const allowances = (wallet.plan_allowances || []).filter(
    (allowance) => Number.isFinite(allowance.amount ?? allowance.token_amount),
  )

  return (
    <div className="rounded-2xl border border-border bg-card px-5 py-4">
      <div className="flex items-baseline justify-between gap-4">
        <span className="text-sm font-semibold text-foreground">
          {wallet.label || wallet.wallet_id}
        </span>
        <span className="tabular-nums text-sm text-foreground">
          {balanceKnown ? `${balance.toLocaleString()} ${unit} remaining` : 'Balance unavailable'}
        </span>
      </div>
      {!!allowances.length && (
        <ul className="mt-1 text-xs text-muted-foreground">
          {allowances.map((allowance, index) => (
            <li key={index}>
              {(allowance.amount ?? allowance.token_amount).toLocaleString()} {unit}
              {' · '}{allowance.label || `${allowance.cadence || 'plan'} allowance`}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Empty / error states
// ---------------------------------------------------------------------------

function Empty() {
  return (
    <div className="py-12 text-center">
      <p className="text-sm text-muted-foreground">No token wallets configured for this app.</p>
    </div>
  )
}

function ErrorBox({ message }) {
  return (
    <div className="rounded-2xl border border-destructive/30 bg-destructive/10 px-5 py-4 text-sm text-destructive">
      {message}
    </div>
  )
}

function Spinner() {
  return (
    <div className="flex items-center justify-center py-12">
      <div className="h-5 w-5 animate-spin rounded-full border-2 border-primary border-t-transparent" />
    </div>
  )
}

// ---------------------------------------------------------------------------
// Root
// ---------------------------------------------------------------------------

/**
 * TokenStatusTab
 *
 * Props:
 *   tab   — the tab descriptor from /api/me/profile-tabs
 *   data  — pre-hydrated wallet summary (may be null if hydration failed)
 */
export default function TokenStatusTab({ tab, data: preloaded }) {
  const { config, auth, api } = useChatUI()
  const apiBase = getApiBase(config, api)

  const [wallets, setWallets] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [openingPortal, setOpeningPortal] = useState(false)
  const portalRequest = useRef(null)
  const [portalError, setPortalError] = useState('')
  const hasCustomerBilling = tab?.module_id === 'billing_portal' && tab.visibility === 'owner_only'

  useEffect(() => {
    setOpeningPortal(false)
    setPortalError('')
    return () => {
      portalRequest.current?.abort()
      portalRequest.current = null
    }
  }, [auth, apiBase])

  async function openPortal() {
    if (portalRequest.current) return
    const controller = new AbortController()
    portalRequest.current = controller
    setOpeningPortal(true)
    setPortalError('')
    try {
      const token = (await auth?.getAccessToken?.()) ?? (await auth?.getToken?.())
      if (controller.signal.aborted) return
      const headers = { 'Content-Type': 'application/json' }
      if (token) headers.Authorization = `Bearer ${token}`
      const result = await fetch(`${apiBase}/api/modules/billing_portal/open_billing_portal`, {
        method: 'POST',
        headers,
        signal: controller.signal,
        body: JSON.stringify({ return_url: new URL('/me?tab=tokens', window.location.origin).href }),
      })
      if (!result.ok) throw new Error('Billing portal request failed')
      const { success, portal_url: portalUrl } = await result.json()
      if (controller.signal.aborted) return
      const target = new URL(portalUrl)
      if (!success || target.protocol !== 'https:' || target.username || target.password) {
        throw new Error('Billing portal is unavailable')
      }
      window.location.assign(target.href)
    } catch {
      if (!controller.signal.aborted) {
        setPortalError('Could not open the payment portal. Try again or contact the app owner.')
      }
    } finally {
      if (portalRequest.current === controller) {
        portalRequest.current = null
        setOpeningPortal(false)
      }
    }
  }

  const load = useCallback(async () => {
    // Use pre-hydrated data when present and valid
    if (preloaded?.wallets != null) {
      setWallets(preloaded.wallets)
      return
    }
    // Fall back to fetching /api/me/tokens
    setLoading(true)
    setError(null)
    try {
      const token = (await auth?.getAccessToken?.()) ?? (await auth?.getToken?.())
      const headers = {}
      if (token) headers['Authorization'] = `Bearer ${token}`
      const res = await fetch(`${apiBase}/api/me/tokens`, { headers })
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
      const body = await res.json()
      setWallets(body.wallets ?? [])
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }, [preloaded, apiBase, auth])

  useEffect(() => { load() }, [load])

  let walletContent = <Empty />
  if (loading) walletContent = <Spinner />
  else if (error) walletContent = <ErrorBox message={`Could not load token balance: ${error}`} />
  else if (wallets?.length) walletContent = wallets.map((wallet) => <WalletRow key={wallet.wallet_id} wallet={wallet} />)

  return (
    <div className="space-y-3">
      {hasCustomerBilling && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-3">
            <Button disabled={openingPortal} onClick={openPortal}>
              {openingPortal ? 'Opening billing…' : 'Manage my plan and payments'}
            </Button>
            <Link to="/billing" className="text-sm font-medium text-primary underline">
              View plan details
            </Link>
          </div>
          {portalError && <p role="alert" className="text-sm text-destructive">{portalError}</p>}
        </div>
      )}
      {walletContent}
    </div>
  )
}
