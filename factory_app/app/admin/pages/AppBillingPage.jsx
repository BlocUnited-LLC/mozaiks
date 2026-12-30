import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { CustomerPlansEditor, PageHeader } from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace'
import {
  LinkButton, Panel, StatusPill, StudioErrorState, StudioInlineEmptyState, StudioLoadingState,
} from '../../ui/components/StudioShared.jsx'
import { studioFetch } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'
import SettingsRefinement, { SettingsResume } from './SettingsRefinement.jsx'

const emptyStates = {
  no_build: ['No saved build yet', 'Build this app to see its subscription plans here.'],
  validation_required: ['Build validation required', 'Plans appear after this app’s current build passes validation.'],
  no_catalog: ['No subscription plans configured', 'To offer subscriptions, define this app’s plans in app/config/subscriptions.yaml and validate the build.'],
}

function planPrice(price) {
  if (!price) return 'No recurring price set'
  if (price.display) return price.display
  const amount = new Intl.NumberFormat(undefined, { style: 'currency', currency: price.currency })
    .format(price.amount_cents / 100)
  return `${amount} / ${price.interval}`
}

function SelectedAppBilling({ appId }) {
  const navigate = useNavigate()
  const [billing, setBilling] = useState(null)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setBilling(null); setError('')
    async function load() {
      const response = await studioFetch(`/api/studio/apps/${encodeURIComponent(appId)}/billing`, { signal: controller.signal })
      if (response.status === 403 || response.status === 404) throw new Error('This app is unavailable to this account.')
      if (!response.ok) throw new Error(`Could not load the selected app’s subscription catalog (HTTP ${response.status}).`)
      const result = await response.json()
      if (result.dashboard_app_id !== appId) throw new Error('The billing response does not match the selected app.')
      if (!controller.signal.aborted) setBilling(result)
    }
    load().catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [appId, revision])

  if (error) return <StudioErrorState title="Customer plans unavailable" message={error} />
  if (!billing) return <StudioLoadingState label="Loading subscription plans…" />
  const empty = emptyStates[billing.status]
  async function catalogRequest(method, body) {
    const response = await studioFetch(`/api/studio/apps/${encodeURIComponent(appId)}/billing/catalog`, {
      method, cache: 'no-store', headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify({ ...body, build_id: billing.artifact_version_id }) : undefined,
    })
    const result = await response.json()
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Could not load Customer plans.')
    if (body?.action !== 'chat' && result.build_id !== billing.artifact_version_id) {
      throw new Error('The selected build changed. Reload Customer plans.')
    }
    return result
  }
  async function openChat(state, request) {
    const result = await catalogRequest('POST', { action: 'chat', request, version: state.version })
    if (result.workflow_id !== 'SubscriptionContractDesigner' || !result.chat_id || result.app_id !== billing.settings_refinement.app_id) {
      throw new Error('The subscription chat could not be verified for this app.')
    }
    navigate('/chat?' + new URLSearchParams({
      mode: 'workflow', workflow: result.workflow_id, chat_id: result.chat_id, app_id: result.app_id,
    }))
  }
  return (
    <div className="space-y-6">
      <PageHeader title="Customer plans" subtitle={`Review the plans customers can choose in ${billing.app_name}.`} />
      <SettingsResume resume={billing.resume} appId={appId} onReturned={() => setRevision(value => value + 1)} />
      {['edit_in_progress', 'edit_failed', 'edit_completed'].includes(billing.status) ? null : empty ? (
        <StudioInlineEmptyState title={empty[0]} description={empty[1]} />
      ) : billing.customer_plans && billing.settings_refinement ? (
        <CustomerPlansEditor request={catalogRequest} onChat={openChat} />
      ) : billing.products.map(product => (
        <Panel key={product.product_id ?? appId} title={product.label} subtitle="Plans in selected build">
          <ul className="divide-y divide-border">
            {product.plans.map(plan => (
              <li key={plan.plan_id} className="flex flex-wrap items-start justify-between gap-3 py-3">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold">{plan.label}</span>
                    {plan.plan_id === product.default_plan_id && <StatusPill>Default</StatusPill>}
                  </div>
                  {plan.description && <p className="mt-1 text-sm text-muted-foreground">{plan.description}</p>}
                </div>
                <span className="text-sm">{planPrice(plan.price)}</span>
              </li>
            ))}
          </ul>
        </Panel>
      ))}
      {billing.settings_refinement_unavailable && <p role="status" className="text-sm text-muted-foreground">{billing.settings_refinement_unavailable}</p>}
      {billing.customer_plans && <p className="text-sm text-muted-foreground">
        Need a new feature or a different usage limit? Start an app refinement below to review a new build.
      </p>}
      <SettingsRefinement descriptor={billing.settings_refinement} appId={appId} />
      <LinkButton to={`/apps/${encodeURIComponent(appId)}/integrations`}>Manage integrations</LinkButton>
    </div>
  )
}

export default function AppBillingPage() {
  const { appId } = useParams()
  const sessionKey = useStudioSessionKey()
  return <WorkspaceLayout><SelectedAppBilling key={JSON.stringify([appId, sessionKey])} appId={appId} /></WorkspaceLayout>
}
