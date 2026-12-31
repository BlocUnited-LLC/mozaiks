import { studioFetch } from './studioApi.js'
import {
  BUILD_STEPS,
  FAMILY_PAGE_LIMIT,
  HISTORY_PAGE_LIMIT,
  PROJECT_DOCUMENT_FAMILIES,
  documentContent,
  familiesToFollowUp,
  latestDocuments,
} from './projectRoomModel.js'

function historyUrl(buildRegistryId, params) {
  const query = new URLSearchParams({ build_registry_id: buildRegistryId, ...params })
  return `/api/studio/build/history?${query.toString()}`
}

async function readVersions(buildRegistryId, params, signal, targetAppId = null) {
  const response = await studioFetch(historyUrl(buildRegistryId, params), { signal, cache: 'no-store' })
  if (!response?.ok) throw new Error(`Saved documents unavailable: ${response?.status ?? 'no response'}`)
  const body = await response.json()
  if (targetAppId && (body?.app_id !== targetAppId || !Array.isArray(body.artifact_versions))) {
    throw new Error('The document history does not match the selected app.')
  }
  return Array.isArray(body?.artifact_versions) ? body.artifact_versions : []
}

export async function fetchOverviewProject(buildRegistryId, targetAppId, signal) {
  if (!buildRegistryId || !targetAppId) throw new Error('A linked app is required.')
  const project = await fetchProjectVersions(buildRegistryId, { signal, targetAppId })
  const { versions, unknownFamilies } = project
  if (unknownFamilies.length || versions.some(row => row?.app_id !== targetAppId)) {
    throw new Error('Could not verify the selected app’s documents.')
  }
  return { ...project, versions: versions.filter(row => row.lifecycle_status !== 'deleted' && typeof row.id === 'string' && row.id.trim()) }
}

export async function fetchOverviewDocuments(buildRegistryId, targetAppId, signal) {
  const { versions } = await fetchOverviewProject(buildRegistryId, targetAppId, signal)
  // A new brief at v1 can be more recent than a design at v8.
  const unique = [...new Map(versions.map(row => [row.id, row])).values()]
  return unique.filter(row => PROJECT_DOCUMENT_FAMILIES.includes(row.build_family))
    .sort((left, right) => (Date.parse(right.created_at) || 0) - (Date.parse(left.created_at) || 0))
    .slice(0, 6)
}

function firstPage(buildRegistryId, signal, targetAppId) {
  return readVersions(buildRegistryId, { limit: String(HISTORY_PAGE_LIMIT) }, signal, targetAppId)
}

function familyPage(buildRegistryId, family, signal, targetAppId) {
  return readVersions(buildRegistryId, { build_family: family, limit: String(FAMILY_PAGE_LIMIT) }, signal, targetAppId)
}

/**
 * Saved versions of the Project documents, in as few requests as the data allows.
 *
 * History sorts by version number across every family and caps the page, so
 * internal records (App Intelligence indexes) can push a document off a full
 * first page. One unfiltered request is enough when that page is not full;
 * otherwise each document family without a current version on it is read on
 * its own.
 * A failed first request throws; a failed follow-up leaves its family unknown.
 */
export async function fetchProjectVersions(buildRegistryId, { signal, targetAppId } = {}) {
  const first = await firstPage(buildRegistryId, signal, targetAppId)
  const missing = familiesToFollowUp(first, PROJECT_DOCUMENT_FAMILIES, HISTORY_PAGE_LIMIT)
  const results = await Promise.allSettled(missing.map((family) => familyPage(buildRegistryId, family, signal, targetAppId)))
  const unknownFamilies = missing.filter((_, index) => results[index].status === 'rejected')
  const followUps = results.flatMap((result) => (result.status === 'fulfilled' ? result.value : []))
  return {
    versions: [...first, ...followUps],
    unknownFamilies,
    // Older versions may exist beyond a full page.
    capped: first.length >= HISTORY_PAGE_LIMIT
      || results.some((result) => result.status === 'fulfilled' && result.value.length >= FAMILY_PAGE_LIMIT),
    requests: 1 + missing.length,
  }
}

/**
 * My Apps: one request per listed app, plus one for the app version only when
 * a full first page left it out (it decides built or failed). Other build
 * families missing from a full page are reported unknown, so no next step is
 * guessed for them.
 */
export async function fetchRecentVersions(buildRegistryId, { signal } = {}) {
  const first = await firstPage(buildRegistryId, signal)
  const buildFamilies = BUILD_STEPS.map((step) => step.family)
  const missing = familiesToFollowUp(first, buildFamilies, HISTORY_PAGE_LIMIT)
  const extra = missing.includes('app_bundle') ? await familyPage(buildRegistryId, 'app_bundle', signal) : []
  return {
    versions: [...first, ...extra],
    unknownFamilies: missing.filter((family) => family !== 'app_bundle'),
    requests: missing.includes('app_bundle') ? 2 : 1,
  }
}

/** Load one exact, owner-authorized document even when history pagination omitted it. */
export async function fetchProjectDocument(appId, artifactVersionId, { signal } = {}) {
  const path = `/api/studio/apps/${encodeURIComponent(appId)}/documents/${encodeURIComponent(artifactVersionId)}`
  const response = await studioFetch(path, { signal })
  if (!response.ok) throw new Error('This saved document is unavailable to this account.')
  const body = await response.json()
  if (body.dashboard_app_id !== appId || body.artifact_version?.id !== artifactVersionId) {
    throw new Error('The saved document response does not match the selected version.')
  }
  return body
}

/** Use the same current-version selection as Project. Only display the exact
 * document reauthorized for the dashboard route, never an unbound history row. */
export async function fetchValueEngineConcept({ appId, targetAppId, buildRegistryId, signal, artifactVersionId, onVersions }) {
  const versions = await readVersions(buildRegistryId, {
    build_family: 'concept', build_key: 'concept', limit: String(FAMILY_PAGE_LIMIT),
  }, signal, targetAppId)
  const matches = row => row?.app_id === targetAppId && row.build_family === 'concept' && row.build_key === 'concept'
  if (versions.some(row => !matches(row) || !row.id)) throw new Error('Unexpected concept history.')
  const available = versions.filter(row => row.lifecycle_status !== 'deleted')
  const [selected] = latestDocuments(available)
  const versionId = artifactVersionId || selected?.version.id
  if (!versionId) return null
  const descriptor = await fetchProjectDocument(appId, versionId, { signal })
  const version = descriptor.artifact_version
  if (!matches(version) || version.lifecycle_status === 'deleted' || documentContent(version)?.app_id !== targetAppId) {
    throw new Error('The concept does not match the selected app.')
  }
  onVersions?.(available.some(row => row.id === version.id) ? available : [version, ...available])
  return descriptor
}

export async function fetchSavedValueIdea({ appId, targetAppId, buildRegistryId, signal }) {
  const path = '/api/studio/apps/' + encodeURIComponent(appId) + '/value-engine/idea'
  const response = await studioFetch(path, { signal, cache: 'no-store' })
  if (!response.ok) throw new Error('Could not open the saved idea for this account.')
  const idea = await response.json()
  if (idea === null) return null
  if (idea.dashboard_app_id !== appId || idea.target_app_id !== targetAppId
      || idea.build_registry_id !== buildRegistryId || !idea.host_app_id
      || typeof idea.description !== 'string' || idea.description !== idea.description.trim()
      || typeof idea.started !== 'boolean'
      || typeof idea.revision !== 'string' || !/^[a-f0-9]{64}$/.test(idea.revision)) throw new Error('The saved idea changed.')
  return idea
}

/** Look up the dashboard from this chat's verified build binding, never from the last active app. */
export async function fetchConceptEvidence({ appId, targetAppId, buildRegistryId, chatId, artifactVersionId, reviewId }, signal, entry) {
  let dashboard = appId
  if (!dashboard) {
    const link = await studioFetch('/api/studio/build/dashboard-link?' + new URLSearchParams({ chat_id: chatId }), { signal })
    const path = link.ok && (await link.json())?.path
    dashboard = typeof path === 'string' && path.match(/^\/apps\/([a-zA-Z0-9_-]+)(?:[/?]|$)/)?.[1]
  }
  if (!dashboard) throw new Error('No verified app for this conversation.')
  const path = `/api/studio/apps/${encodeURIComponent(dashboard)}/documents/${encodeURIComponent(artifactVersionId)}/observations`
  const response = await studioFetch(path, {
    signal, cache: 'no-store',
    ...(entry ? {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        id: entry.id, observation: entry.observation, assessment: entry.assessment, review_id: reviewId, chat_id: chatId,
        measurement: entry.measurement,
        build_registry_id: buildRegistryId, target_app_id: targetAppId,
      }),
    } : {}),
  })
  if (!response.ok) throw new Error('This concept is unavailable or changed.')
  const body = await response.json()
  if (body?.dashboard_app_id !== dashboard || body.target_app_id !== targetAppId
      || body.chat_id !== chatId || body.review_id !== reviewId || body.artifact_version_id !== artifactVersionId
      || body.build_registry_id !== buildRegistryId || body.concept?.app_id !== targetAppId
      || body.concept.review_id !== reviewId || !body.owner_user_id || !body.host_app_id || !body.build_id
      || !Array.isArray(body.observations)) throw new Error('The selected concept changed.')
  return body
}
