import { StatCard, ErrorBox, useAdminFetch } from '../components/AdminPrimitives.jsx'
import { USAGE_ENDPOINT, formatCost, formatCount, formatTimestamp, summarizeUsage } from '../adminUsage.js'

// What each kind of refusal means for whoever runs the server.
const REFUSAL_SUMMARY = {
  billing: 'The AI model provider account has no remaining credits or quota.',
  credentials: 'The AI model provider rejected the configured API key.',
  permission: 'The AI model provider denied this account access to the configured model.',
  model_unavailable: 'The configured model is not available to the AI model provider account.',
}

/**
 * The model provider refusing this deployment's account, from
 * /api/admin/usage `provider_alerts`. The provider, model and a link to fix
 * it are present only when the server sets MOZAIKS_PROVIDER_ALERT_DETAILS.
 */
function ProviderAlerts({ alerts }) {
  if (!Array.isArray(alerts) || alerts.length === 0) return null
  return (
    <div className="space-y-2" data-provider-alerts="">
      {alerts.map((alert, index) => {
        const where = [alert.workflow_name, alert.agent_name].filter(Boolean).join(' · ')
        const calls = alert.count === 1 ? '1 refused call' : `${formatCount(alert.count)} refused calls`
        return (
          <div
            key={`${alert.kind}-${alert.provider || ''}-${alert.model || ''}-${index}`}
            role="alert"
            className="space-y-1 rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive"
          >
            <p className="font-medium">
              {alert.provider_label
                ? `${alert.provider_label} refused ${alert.model || 'the configured model'}${alert.status ? ` (HTTP ${alert.status})` : ''}.`
                : REFUSAL_SUMMARY[alert.kind] || 'The AI model provider refused this deployment’s requests.'}
            </p>
            {alert.action ? (
              <p>
                {alert.action}
                {alert.console_url ? (
                  <>
                    {' '}
                    <a href={alert.console_url} target="_blank" rel="noopener noreferrer" className="font-medium underline">
                      Open {alert.provider_label}
                    </a>
                  </>
                ) : null}
              </p>
            ) : (
              <p>
                The server log names the provider and the fix. Set MOZAIKS_PROVIDER_ALERT_DETAILS=true on the
                server to show them here.
              </p>
            )}
            <p className="text-xs opacity-80">
              {calls}, last {formatTimestamp(alert.last_seen)}
              {where ? ` in ${where}` : ''}. Clears once a call to this model succeeds again.
            </p>
          </div>
        )
      })}
    </div>
  )
}

/**
 * Overview — the app's headline numbers.
 *
 * Conversation counts come from /api/admin/stats; token and cost totals come
 * from /api/admin/usage. Nothing here is derived on the client beyond the
 * token and cost wording.
 */
export function OverviewSection() {
  const stats = useAdminFetch('/api/admin/stats', 15000)
  const usage = useAdminFetch(USAGE_ENDPOINT, 60000)
  const counts = stats.data
  const summary = summarizeUsage(usage.data)
  const failed = counts?.failed_chats ?? 0

  // '…' while the first response is on its way, '—' when it carried no value.
  const count = (value) => (counts ? formatCount(value) : '…')
  const usageValue = (read) => (summary ? read(summary) : usage.data ? '—' : '…')
  const usageNote = (read) => (summary ? read(summary) : undefined)

  return (
    <section className="space-y-3">
      <ProviderAlerts alerts={usage.data?.provider_alerts} />
      {stats.error && !counts ? (
        <ErrorBox message={`Conversation counts unavailable: ${stats.error}`} />
      ) : (
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <StatCard
            label="Running now"
            value={count(counts?.active_chats)}
            sub="Conversations in progress"
            accent
          />
          <StatCard label="Conversations" value={count(counts?.tracked_chats)} sub="All recorded" />
          <StatCard label="Completed" value={count(counts?.completed_chats)} sub="Finished normally" />
          <StatCard
            label="Failed"
            value={count(counts?.failed_chats)}
            sub={failed > 0 ? 'Ended with an error' : 'None'}
          />
        </div>
      )}

      {usage.error && !usage.data ? (
        <ErrorBox message={`AI usage unavailable: ${usage.error}`} />
      ) : (
        <div className="grid gap-3 sm:grid-cols-3">
          <StatCard
            label="Tokens used"
            value={usageValue((s) => formatCount(s.totalTokens))}
            sub={usageNote((s) => s.windowNote)}
          />
          <StatCard
            label="Model calls"
            value={usageValue((s) => formatCount(s.modelCalls))}
            sub={usageNote((s) => s.windowNote)}
          />
          <StatCard
            label="Estimated cost"
            value={usageValue((s) => formatCost(s.cost))}
            sub={usageNote((s) => s.costNote)}
          />
        </div>
      )}
    </section>
  )
}
