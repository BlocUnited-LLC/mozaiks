import { useEffect, useLayoutEffect, useRef, useState } from 'react'

import { PageHeader } from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace'
import {
  ActionButton,
  LinkButton,
  StatusPill,
  StudioErrorState,
  StudioLoadingState,
  StudioSlideOver,
} from '../../ui/components/StudioShared.jsx'
import {
  checkProblemMessage,
  displayTone,
  effectiveStatus,
  failedCheckReason,
  hasFailedCheck,
  isExpired,
  isExpiring,
  lastCheckDisplay,
  needsAttention,
  saveAndCheckConnector,
  statusLabel,
  withConnectorOverlay,
} from './connectorStatusModel.js'
import { studioFetch } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'
import { IntegrationCatalog, StatusDot, appUsageLabel, humanize } from './IntegrationCatalog.jsx'
import PortfolioIntegrations from './PortfolioIntegrations.jsx'

// ── helpers ──────────────────────────────────────────────────────────────────
// How a service is classified (connected, needs attention, available) lives in
// connectorStatusModel.js. The helpers here only choose wording.

function connectorLabel(connector, item) {
  if (isExpired(connector)) return 'Workspace connector (expired)'
  if (isExpiring(connector)) {
    const days = connector?.days_until_expiry
    return `Workspace connector (expires in ${days != null ? `${days}d` : 'soon'})`
  }
  if (connector?.ready) return 'Workspace connector (active)'
  if (connector) return 'Workspace connector (incomplete)'
  if (item?.status === 'configured') return 'Environment variable'
  return 'No saved connector'
}

function connectorDescription(connector, item) {
  if (isExpired(connector)) {
    return 'This connector has expired. Update the key to reconnect and restore app access to this service.'
  }
  if (hasFailedCheck(connector)) {
    const reason = failedCheckReason(connector)
    return reason
      ? `A key is saved, but the last check of this connection failed: ${reason}`
      : 'A key is saved, but the last check found that it cannot be used as saved. Use Test connection to see why.'
  }
  if (isExpiring(connector)) {
    const days = connector?.days_until_expiry
    return `This connector expires in ${days != null ? `${days} day${days === 1 ? '' : 's'}` : 'less than a week'}. Update the key now to avoid service disruption.`
  }
  if (connector?.ready) {
    return 'A workspace connector is saved for this service. Apps that declare this service can reuse it without collecting credentials again.'
  }
  if (connector) {
    return 'A workspace connector exists, but it still needs required configuration before apps can use it.'
  }
  if (item?.status === 'configured') {
    return 'This service is configured by a backend environment variable. To manage it here instead, enter the key below to save a workspace connector.'
  }
  if (Number(item?.app_usage_count || 0) > 0) {
    return 'At least one app needs this service, but the workspace does not have a complete connector or environment setup yet.'
  }
  return 'This service is available for future apps. No app currently depends on it.'
}

// Tone of the "Workspace connector" pill: it names where the credential comes
// from, and must not read as healthy when that credential does not work.
function storedConnectorTone(connector) {
  if (!connector?.service) return 'default'
  if (isExpired(connector) || hasFailedCheck(connector)) return 'destructive'
  if (isExpiring(connector)) return 'warning'
  return 'success'
}

// ── API ───────────────────────────────────────────────────────────────────────

// Every call goes through studioFetch so it carries the signed-in session. A
// bare fetch here sent no token and failed with 401 whenever sign-in was on.
async function integrationsAction(action, input = {}, signal) {
  const res = await studioFetch(`/api/modules/workspace_integrations/${action}`, {
    method: 'POST',
    signal,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  })
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return res.json()
}

function fetchIntegrations(signal) {
  return integrationsAction('list_integrations', {}, signal)
}

function fetchWorkspaceConnectors(signal) {
  return integrationsAction('list_workspace_connectors', {}, signal)
}

// A save or delete the server refuses still answers 200, with the outcome in
// the body. Treat a refusal as a failure instead of closing the panel on it.
async function saveConnectorKey(service, secretValue, displayName) {
  const result = await integrationsAction('save_workspace_connector', {
    service,
    secret_value: secretValue,
    display_name: displayName,
  })
  if (result?.success === false) throw new Error(result.error || 'The key could not be stored.')
  return result
}

function saveNote(integrationId, note) {
  return integrationsAction('set_integration_note', { integration_id: integrationId, note })
}

async function deleteWorkspaceConnector(service) {
  const result = await integrationsAction('delete_workspace_connector', { service })
  if (result?.deleted === false) throw new Error(result.error || 'The connector could not be removed.')
  return result
}

function checkWorkspaceConnector(service, signal) {
  if (signal.aborted) return null
  return integrationsAction('check_workspace_connector_health', { service }, signal)
}

// ── SetupSlideOver ────────────────────────────────────────────────────────────

function SetupSlideOver({
  open,
  item,
  connector,
  connectorError,
  onClose,
  onSaveKey,
  onSaveNote,
  onDelete,
  onCheck,
  saving,
  deleting,
  checking,
  actionError,
}) {
  const [note, setNote] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [copied, setCopied] = useState(null)
  const [keyVisible, setKeyVisible] = useState(false)

  const itemId = item?.id ?? null
  const savedNote = item?.note || ''
  useEffect(() => {
    if (open) {
      setApiKey('')
      setKeyVisible(false)
    }
  }, [open, itemId])
  useEffect(() => {
    if (open) setNote(savedNote)
  }, [open, itemId, savedNote])

  function copyToClipboard(text) {
    navigator.clipboard?.writeText(text).then(() => {
      setCopied(text)
      setTimeout(() => setCopied(null), 1500)
    })
  }

  if (!item) return null

  const secrets = Array.isArray(item.secrets) ? item.secrets : []
  const steps = Array.isArray(item.setup_steps) ? item.setup_steps : []
  const missingSecrets = secrets.filter((s) => !s.present)
  const hasStoredConnector = Boolean(connector?.service)
  const tone = displayTone(item)
  const isConnected = effectiveStatus(item) === 'configured' && !needsAttention(item, connector)
  // Primary secret key name for the inline connect form (first required secret)
  const primaryKeyName = secrets[0]?.name || item.connector_key || null
  // The provider's own key page. The catalog row's `setup_url` is a Studio path, not this.
  const setupUrl = item.provider_setup_url || null
  const lastCheck = lastCheckDisplay(connector, { statusLabel: humanize })

  const footer = (
    <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
      <div>
        {hasStoredConnector ? (
          <ActionButton
            variant="destructive"
            onClick={() => onDelete(item.id)}
            disabled={saving || deleting}
          >
            {deleting ? 'Deleting...' : 'Delete connector'}
          </ActionButton>
        ) : (
          <p className="max-w-sm text-xs leading-5 text-muted-foreground">
            Remove appears only for saved workspace connectors.
          </p>
        )}
      </div>
      <div className="flex justify-end gap-3">
        {hasStoredConnector && (
          <ActionButton
            variant="secondary"
            onClick={() => onCheck(item.id)}
            disabled={saving || deleting || checking}
          >
            {checking ? 'Checking...' : 'Test connection'}
          </ActionButton>
        )}
        <ActionButton variant="secondary" onClick={onClose} disabled={saving || deleting}>
          Close
        </ActionButton>
      </div>
    </div>
  )

  return (
    <StudioSlideOver
      open={open}
      title={item.name}
      description={item.description || `${humanize(item.category)} integration`}
      onClose={onClose}
      footer={footer}
      backdrop="dim"
      maxWidthClass="max-w-2xl"
    >
      <div className="space-y-5">
        {actionError && (
          <div className="rounded-md border border-destructive/35 bg-destructive/10 px-3 py-2 text-sm text-destructive">
            {actionError}
          </div>
        )}

        {/* Status banner */}
        <div className={`flex items-center gap-3 rounded-lg border p-4 ${isConnected ? 'border-emerald-500/20 bg-emerald-500/8' : 'border-border/55 bg-background/35'}`}>
          <StatusDot tone={tone} />
          <div className="flex-1 min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              {isConnected ? (
                <StatusPill tone="success" size="md" dot>Connected</StatusPill>
              ) : (
                <span className="text-sm font-semibold text-foreground">
                  {statusLabel(item.status, item)}
                </span>
              )}
              {appUsageLabel(item) && (
                <StatusPill tone="muted">{appUsageLabel(item)}</StatusPill>
              )}
            </div>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              {connectorDescription(connector, item)}
            </p>
          </div>
        </div>

        <div className="rounded-lg border border-border/55 bg-background/35 p-4">
          <div className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Credential source
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <StatusPill tone={storedConnectorTone(connector)}>
              {hasStoredConnector ? 'Workspace connector' : connectorLabel(connector, item)}
            </StatusPill>
          </div>
          <p className="mt-2 text-xs leading-5 text-muted-foreground">
            {connectorDescription(connector, item)}
          </p>
        </div>

        {connectorError && (
          <p className="text-xs leading-5 text-muted-foreground px-1">
            Connector inventory unavailable: {connectorError}
          </p>
        )}

        {/* ── Key input form ── */}
        {primaryKeyName && (
          <div className="rounded-lg border border-border/55 bg-background/35 p-4 space-y-3">
            <div className="flex items-center justify-between">
              <div className="text-sm font-semibold text-foreground">
                {isConnected ? 'Update API key' : 'Connect'}
              </div>
              {setupUrl && (
                <a
                  href={setupUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-xs text-muted-foreground hover:text-foreground underline underline-offset-2"
                >
                  Get API key ↗
                </a>
              )}
            </div>
            <div className="relative">
              <input
                type={keyVisible ? 'text' : 'password'}
                className="w-full rounded-md border border-border bg-background px-3 py-2 pr-20 font-mono text-sm text-foreground placeholder:text-muted-foreground/50 focus:outline-none focus:ring-1 focus:ring-ring"
                placeholder={primaryKeyName}
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                autoComplete="off"
                spellCheck={false}
              />
              <button
                type="button"
                onClick={() => setKeyVisible((v) => !v)}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-xs text-muted-foreground hover:text-foreground px-1"
              >
                {keyVisible ? 'Hide' : 'Show'}
              </button>
            </div>
            <ActionButton
              onClick={() => onSaveKey(item.id, item.name, apiKey)}
              disabled={saving || !apiKey.trim()}
              className="w-full justify-center"
            >
              {saving ? 'Saving...' : isConnected ? 'Update key' : 'Save & connect'}
            </ActionButton>
          </div>
        )}

        {/* Connector health */}
        {connector?.health?.status && (
          <div className="rounded-lg border border-border/55 bg-background/35 p-4">
            <div className="text-xs font-semibold uppercase tracking-wide text-muted-foreground mb-2">
              Last health check
            </div>
            <div className="flex items-center gap-2">
              <StatusPill tone={lastCheck.tone}>{lastCheck.label}</StatusPill>
            </div>
            {lastCheck.message && (
              <p className="mt-2 text-sm leading-6 text-muted-foreground">{lastCheck.message}</p>
            )}
          </div>
        )}

        {/* Workspace note */}
        <div>
          <label className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Workspace note
          </label>
          <textarea
            className="mt-2 min-h-20 w-full rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground/50"
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="Owner, rotation schedule, environment scope..."
          />
          <div className="mt-2 flex justify-end">
            <ActionButton
              variant="secondary"
              size="sm"
              onClick={() => onSaveNote(item.id, note)}
              disabled={saving}
            >
              {saving ? 'Saving...' : 'Save note'}
            </ActionButton>
          </div>
        </div>

        {/* Advanced: env var status */}
        {secrets.length > 0 && (
          <details className="rounded-lg border border-border/55 bg-background/25 p-4">
            <summary className="cursor-pointer text-sm font-semibold text-foreground">
              Advanced setup details
            </summary>
            <div className="mt-4 space-y-4">
              {missingSecrets.length > 0 && (
                <div className="rounded-md border border-warning/35 bg-warning/10 px-3 py-2 text-sm text-warning">
                  {missingSecrets.length} required env var{missingSecrets.length === 1 ? '' : 's'} not set. Use the connect form above to save a workspace connector instead.
                </div>
              )}
              <div className="space-y-2">
                {secrets.map((s) => (
                  <div
                    key={s.name}
                    className="flex items-center justify-between gap-3 rounded-md border border-border bg-background/60 px-3 py-2"
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <StatusPill tone={s.present ? 'success' : 'default'}>
                        {s.present ? 'Set' : 'Not set'}
                      </StatusPill>
                      <code className="truncate font-mono text-sm text-foreground">{s.name}</code>
                    </div>
                    <ActionButton
                      variant="secondary"
                      size="sm"
                      onClick={() => copyToClipboard(s.name)}
                    >
                      {copied === s.name ? 'Copied' : 'Copy'}
                    </ActionButton>
                  </div>
                ))}
              </div>

              {steps.length > 0 && (
                <div>
                  <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                    Setup steps
                  </div>
                  <ol className="space-y-2">
                    {steps.map((step, i) => (
                      <li key={i} className="flex gap-3 text-sm leading-6 text-muted-foreground">
                        <span className="flex-none pt-0.5 text-xs font-semibold tabular-nums text-muted-foreground/60">
                          {i + 1}.
                        </span>
                        <span>{step}</span>
                      </li>
                    ))}
                  </ol>
                </div>
              )}
            </div>
          </details>
        )}
      </div>
    </StudioSlideOver>
  )
}

// ── page ──────────────────────────────────────────────────────────────────────

export default function WorkspaceIntegrationsPage() {
  const sessionKey = useStudioSessionKey()
  return <WorkspaceIntegrations key={sessionKey} />
}

function WorkspaceIntegrations() {
  const session = useRef(null)
  const [data, setData] = useState(null)
  const [connectors, setConnectors] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [connectorError, setConnectorError] = useState(null)
  const [activeItem, setActiveItem] = useState(null)
  const [saving, setSaving] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [checking, setChecking] = useState(false)
  const [actionError, setActionError] = useState(null)
  // The service whose panel is open now. A save waits for the provider check,
  // and the owner can close the panel or open another one meanwhile.
  const activeItemId = useRef(null)
  useEffect(() => {
    activeItemId.current = activeItem?.id ?? null
  }, [activeItem])

  async function load() {
    const signal = session.current
    if (signal.aborted) return
    try {
      const payload = await fetchIntegrations(signal)
      if (signal.aborted) return
      setData(payload)
      setError(null)
      try {
        const connectorPayload = await fetchWorkspaceConnectors(signal)
        if (signal.aborted) return
        setConnectors(Array.isArray(connectorPayload.connectors) ? connectorPayload.connectors : [])
        setConnectorError(null)
      } catch (connectorErr) {
        if (signal.aborted) return
        setConnectors([])
        setConnectorError(connectorErr instanceof Error ? connectorErr.message : 'Connector inventory unavailable.')
      }
    } catch (err) {
      if (!signal.aborted) setError(err instanceof Error ? err.message : 'Could not load integrations.')
    } finally {
      if (!signal.aborted) setLoading(false)
    }
  }

  // A submitted save may finish after a switch. Its check and reload must
  // never pick up the next account's credentials.
  useLayoutEffect(() => {
    const controller = new AbortController()
    session.current = controller.signal
    load()
    return () => controller.abort()
  }, [])

  async function handleSaveKey(service, displayName, keyValue) {
    if (!keyValue?.trim()) return
    setSaving(true)
    setActionError(null)
    // If the owner closes this panel or opens another before the check
    // returns, the result is not theirs to see there: the reloaded list shows it.
    const stillOpen = () => activeItemId.current === service
    try {
      const { problem } = await saveAndCheckConnector({
        save: () => saveConnectorKey(service, keyValue.trim(), displayName),
        check: () => checkWorkspaceConnector(service, session.current),
        reload: load,
        displayName,
      })
      if (!stillOpen()) return
      if (problem) {
        // Keep the panel open so the owner can enter a working key.
        setActionError(problem)
      } else {
        setActiveItem(null)
      }
    } catch (err) {
      if (stillOpen()) setActionError(err instanceof Error ? err.message : 'Key could not be saved.')
    } finally {
      setSaving(false)
    }
  }

  async function handleSaveNote(integrationId, note) {
    setSaving(true)
    setActionError(null)
    try {
      await saveNote(integrationId, note)
      await load()
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Note could not be saved.')
    } finally {
      setSaving(false)
    }
  }

  async function handleDeleteConnector(service) {
    const connector = connectors.find((c) => c?.service === service)
    if (!connector) return
    const label = connector.display_name || activeItem?.name || service
    if (!window.confirm(`Remove the saved connector for ${label}?`)) return

    setDeleting(true)
    setActionError(null)
    try {
      await deleteWorkspaceConnector(service)
      setActiveItem(null)
      await load()
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Connector could not be removed.')
    } finally {
      setDeleting(false)
    }
  }

  async function handleCheckConnector(service) {
    const connector = connectors.find((c) => c?.service === service)
    if (!connector) return
    setChecking(true)
    setActionError(null)
    try {
      const health = await checkWorkspaceConnector(service, session.current)
      await load()
      // Say what the check found; the list only shows that it failed.
      const problem = checkProblemMessage(health, connector.display_name || service, { afterSave: false })
      if (problem && activeItemId.current === service) setActionError(problem)
    } catch (err) {
      if (activeItemId.current === service) {
        setActionError(err instanceof Error ? err.message : 'Health check could not run.')
      }
    } finally {
      setChecking(false)
    }
  }

  function closeSlideOver() {
    setActiveItem(null)
    setActionError(null)
  }

  function openSlideOver(item) {
    // An error belongs to the panel it happened in.
    setActionError(null)
    setActiveItem(item)
  }

  if (loading) return <StudioLoadingState label="Loading integrations..." />
  if (error || !data) return <StudioErrorState title="Integrations Unavailable" message={error || 'No data returned.'} />

  const rawIntegrations = Array.isArray(data.integrations) ? data.integrations : []
  const connectorsByService = new Map(
    connectors.filter((c) => c?.service).map((c) => [c.service, c]),
  )
  const integrations = rawIntegrations.map(item => {
    const connector = connectorsByService.get(item.id)
    return { ...withConnectorOverlay(item, connector), connector }
  })
  // The open panel shows the service as it is now, not as it was when its
  // card was clicked: a save or a check changes its status.
  const activeIntegration = activeItem
    ? integrations.find((item) => item.id === activeItem.id) || activeItem
    : null
  const activeConnector = activeItem ? connectorsByService.get(activeItem.id) : null

  return (
    <WorkspaceLayout>
      <div className="space-y-6">
        <PageHeader
          title="Integrations"
          subtitle="Connect shared services and see which apps use them."
        />

        <PortfolioIntegrations />

        <LinkButton to="/settings/ai-models" variant="outline" size="sm">AI model settings</LinkButton>

        <IntegrationCatalog integrations={integrations} summary={data.summary} onOpen={openSlideOver} />

        <SetupSlideOver
          open={Boolean(activeItem)}
          item={activeIntegration}
          connector={activeConnector}
          connectorError={connectorError}
          onClose={closeSlideOver}
          onSaveKey={handleSaveKey}
          onSaveNote={handleSaveNote}
          onDelete={handleDeleteConnector}
          onCheck={handleCheckConnector}
          saving={saving}
          deleting={deleting}
          checking={checking}
          actionError={actionError}
        />
      </div>
    </WorkspaceLayout>
  )
}
