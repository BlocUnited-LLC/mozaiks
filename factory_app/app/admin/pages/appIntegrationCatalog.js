import { connectorVerdict, integrationGroup, isExpiring } from './connectorStatusModel.js'

// Match normalize_connector_service in connector_store.py. Declarations retain
// their original IDs because the removal action addresses the exact build entry.
export function connectorServiceId(service) {
  return service.trim().toLowerCase().replaceAll(' ', '_')
}

// A catalog entry describes a possible service, never a saved credential.
// Join by the app's service ID. Its catalog ID can be a different name.
export function appIntegrationItems({ connectors, declarations, catalog }) {
  const services = new Map((catalog || []).map(item => [item.id, item]))
  const saved = new Map(connectors.map(item => [item.service, item]))
  const needs = new Map()
  for (const declaration of declarations) {
    const id = connectorServiceId(declaration.service)
    if (!needs.has(id)) needs.set(id, [])
    needs.get(id).push(declaration)
  }
  const declared = new Set(declarations.map(item => item.catalog_id))
  const ids = new Set([...needs.keys(), ...saved.keys(), ...services.keys()].filter(id =>
    needs.has(id) || saved.has(id) || !declared.has(id),
  ))
  const nameCounts = new Map()
  const items = [...ids].map(id => {
    const requirements = needs.get(id) || []
    const [need] = requirements
    const required = requirements.some(item => !item.optional)
    const connector = saved.get(id)
    const provider = requirements.every(item => item.catalog_id === need.catalog_id)
      ? services.get(need?.catalog_id || id) : null
    // Multiple service IDs can use one provider. Only a direct match can use
    // the generic provider name when the app hasn't supplied a display name.
    const serviceName = provider?.id === id ? provider.name : id
    const name = connector?.display_name || need?.display_name || serviceName || id
    nameCounts.set(name, (nameCounts.get(name) || 0) + 1)
    const verdict = connector ? connectorVerdict(connector) : null
    let status = 'missing'
    if (verdict?.state === 'ok') status = isExpiring(connector) ? 'expiring' : 'configured'
    else if (connector || required) status = 'partial'
    return {
      id, requirements, required, connector, status,
      connector_lifecycle: connector?.lifecycle_status,
      verdict: status === 'expiring' ? null : verdict,
      name,
      category: provider?.category || 'App-specific',
      description: need?.purpose || connector?.notes || verdict?.detail || provider?.description,
    }
  })
  // Resolve duplicate labels before filtering by category or connection status.
  return items.map(item => ({ ...item, showServiceId: nameCounts.get(item.name) > 1 }))
}

export function appAttentionCount(data) {
  return appIntegrationItems(data).filter(item => integrationGroup(item) === 'attention').length
}
