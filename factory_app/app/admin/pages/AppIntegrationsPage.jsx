import { useEffect, useId, useState } from 'react'
import { useParams } from 'react-router-dom'

import { PageHeader } from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace'
import {
  ActionButton, Panel, StatusPill, StudioErrorState, StudioInlineEmptyState,
  StudioLoadingState, StudioSlideOver,
} from '../../ui/components/StudioShared.jsx'
import { checkProblemMessage, connectorVerdict, lastCheckDisplay } from './connectorStatusModel.js'
import { studioModuleAction } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'
import { appIntegrationItems, connectorServiceId } from './appIntegrationCatalog.js'
import { IntegrationCatalog } from './IntegrationCatalog.jsx'
import { requestConnectors } from './appIntegrationsApi.js'

const alertStyle = 'rounded-lg border border-destructive/50 bg-destructive/10 p-3 text-sm text-foreground [overflow-wrap:anywhere]'
const fieldStyle = 'mt-1 block w-full rounded-md border border-border bg-background px-3 py-2 text-foreground'

function AdapterEditor({ connector, editing, requirements, onRemove, catalog, credentialStorageAvailable, busy, error, onClose, onSave, onDelete }) {
  const formId = useId()
  const [service, setService] = useState(connector.service || '')
  const [name, setName] = useState(connector.display_name || '')
  const [notes, setNotes] = useState(connector.notes || '')
  const [credential, setCredential] = useState('')
  const footer = (
    <div className="flex flex-wrap justify-end gap-2">
      {editing && <ActionButton variant="destructive" disabled={busy} onClick={onDelete}>Delete integration</ActionButton>}
      <ActionButton variant="secondary" disabled={busy} onClick={onClose}>Cancel</ActionButton>
      <ActionButton form={formId} type="submit" disabled={busy}>{busy ? 'Saving…' : 'Save integration'}</ActionButton>
    </div>
  )
  return (
    <StudioSlideOver open title={editing ? 'Edit integration' : 'Add integration'} onClose={onClose} footer={footer}>
      <form id={formId} className="space-y-4" onSubmit={event => {
        event.preventDefault()
        const serviceId = connectorServiceId(service)
        const displayName = name.trim() || catalog.find(item => item.id === serviceId)?.name || serviceId
        onSave(serviceId, { display_name: displayName, notes: notes.trim(), ...(credential && { secret_value: credential }) })
      }}>
        {(editing || requirements.length > 0) && <Panel title={connector.display_name || connector.service}>
          <div className="space-y-2 text-sm [overflow-wrap:anywhere]">
            {editing && <StatusPill tone={connectorVerdict(connector).tone}>{connectorVerdict(connector).pill}</StatusPill>}
            {editing && connector.secret_available && <p>Credential saved</p>}
            {requirements.map(need => (
              <div key={need.service} className="space-y-1">
                {requirements.length > 1 && <strong>{need.display_name || need.service}</strong>}
                <p>{need.optional ? 'Optional' : 'Required'}{need.required_at && ' at ' + need.required_at}{!need.catalog_id && ' · App-specific'}</p>
                {need.purpose && <p>{need.purpose}</p>}
                {need.removable && <ActionButton type="button" size="sm" variant="secondary" disabled={busy} onClick={() => onRemove(need)}>
                  Remove requirement{requirements.length > 1 && ' for ' + need.service}
                </ActionButton>}
              </div>
            ))}
          </div>
        </Panel>}
        <label className="block text-sm">Service ID
          <input className={fieldStyle} required maxLength={128} pattern="(?!\.$)(?!.*\.\.)[A-Za-z0-9_.\-]+" value={service}
            disabled={editing || requirements.length > 0 || busy} list={formId + '-services'} onChange={event => setService(event.target.value)}
            title="Use letters, numbers, underscores, hyphens or dots. A single dot or consecutive dots are invalid."
            placeholder="e.g. analytics_provider" />
        </label>
        <datalist id={formId + '-services'}>{catalog.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</datalist>
        <label className="block text-sm">Display name
          <input className={fieldStyle} value={name} disabled={busy} onChange={event => setName(event.target.value)} />
        </label>
        <div className="text-sm">
          <label htmlFor={formId + '-notes'}>Notes</label>
          <textarea id={formId + '-notes'} className={fieldStyle} value={notes} disabled={busy}
            onChange={event => setNotes(event.target.value)} />
        </div>
        {credentialStorageAvailable ? (
          <div className="text-sm">
            <label htmlFor={formId + '-credential'}>API key or secret</label>
            <input id={formId + '-credential'} aria-describedby={formId + '-credential-hint'}
              className={fieldStyle} type="password" autoComplete="new-password" value={credential}
              disabled={busy} onChange={event => setCredential(event.target.value)} />
            <p id={formId + '-credential-hint'} className="text-xs text-muted-foreground">{editing ? 'Leave blank to keep the saved credential.' : 'Optional for a connection record.'}</p>
          </div>
        ) : <p className="text-sm text-muted-foreground">Credential storage is unavailable. You can still save connection details.</p>}
        {error && <p role="alert" className={alertStyle}>{error}</p>}
      </form>
    </StudioSlideOver>
  )
}

function SelectedAppIntegrations({ appId }) {
  const [data, setData] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [editor, setEditor] = useState(null)
  const [busy, setBusy] = useState(false)
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    requestConnectors(appId, { signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted) return
        setData(result)
        setLoadError('')
      })
      .catch(error => {
        if (!controller.signal.aborted) setLoadError(error.message)
      })
    return () => controller.abort()
  }, [appId, revision])

  async function update(action) {
    if (busy) return
    setBusy(true)
    setActionError('')
    try {
      // An action may return a sentence to show; the list reloads alongside it.
      const notice = await action()
      setEditor(null)
      setRevision(value => value + 1)
      if (typeof notice === 'string' && notice) setActionError(notice)
    } catch (error) {
      setActionError(error.message)
    } finally {
      setBusy(false)
    }
  }
  function closeEditor() {
    if (busy) return
    setEditor(null)
    setActionError('')
  }
  function openEditor(record, editing = false, requirements = []) {
    setActionError('')
    setEditor({ record, editing, requirements })
  }
  if (loadError) return <StudioErrorState title="Integrations unavailable" message={loadError} />
  if (!data) return <StudioLoadingState label="Loading integrations…" />
  const { connectors, catalog } = data
  const integrations = appIntegrationItems(data)

  function serviceActions({ id, name, connector, requirements }) {
    return (
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {connector?.health?.status && <span className="text-xs text-muted-foreground">
          Health · {lastCheckDisplay(connector, { statusLabel: status => String(status).replaceAll('_', ' ') }).label.toLowerCase()}
        </span>}
        {connector?.health?.health_check_supported &&
          <ActionButton size="sm" className="min-h-10" variant="outline" disabled={busy} onClick={() => update(async () => {
            const result = await requestConnectors(appId, { service: id, check: true, method: 'POST' })
            return checkProblemMessage(result?.health, name, { afterSave: false, retryAction: 'Check status' })
          })}>Check status</ActionButton>}
        <ActionButton size="sm" className="min-h-10" variant={connector ? 'secondary' : 'primary'} disabled={busy} onClick={() =>
          openEditor(connector || { service: id, display_name: name }, Boolean(connector), requirements)
        }>{connector ? 'Manage' : requirements.length ? 'Configure' : 'Connect'}</ActionButton>
      </div>
    )
  }

  return (
    <div className="min-w-0 space-y-6">
      <PageHeader title="Integrations"
        subtitle="These connections apply only to this app."
        actions={[{ id: 'add-integration', label: 'Add integration' }]}
        onAction={() => openEditor({})} />
      {actionError && !editor && <p role="alert" className={alertStyle}>{actionError}</p>}
      {integrations.length ? (
        <IntegrationCatalog appScope integrations={integrations} renderActions={serviceActions} />
      ) : (
        <StudioInlineEmptyState title="No connections yet" description="Add an integration to configure a service for this app." />
      )}
      {editor && <AdapterEditor connector={editor.record} editing={editor.editing} catalog={catalog}
        credentialStorageAvailable={data.credential_storage_available} requirements={editor.requirements}
        onRemove={need => {
          if (window.confirm('Remove this integration requirement from the app?')) {
            update(() => studioModuleAction('workspace_integrations', 'delete_app_integration_need', {
              app_id: data.app_id, service: need.service,
            }))
          }
        }}
        busy={busy} error={actionError} onClose={closeEditor}
        onSave={(service, fields) => {
          if (editor.editing) {
            update(() => requestConnectors(appId, { service: editor.record.service, method: 'PATCH', body: fields }))
          } else if (connectors.some(connector => connector.service === service)) {
            setActionError('This service already has an integration. Open it to make changes.')
          } else {
            update(() => requestConnectors(appId, { method: 'POST', body: { service, ...fields } }))
          }
        }}
        onDelete={() => {
          if (window.confirm(`Delete the integration for ${editor.record.display_name || editor.record.service} from this app?`)) {
            update(() => requestConnectors(appId, { method: 'DELETE', service: editor.record.service }))
          }
        }} />}
    </div>
  )
}

export default function AppIntegrationsPage() {
  const { appId } = useParams()
  const sessionKey = useStudioSessionKey()
  return <WorkspaceLayout><SelectedAppIntegrations key={JSON.stringify([appId, sessionKey])} appId={appId} /></WorkspaceLayout>
}
