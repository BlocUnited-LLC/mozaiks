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
  const response = await studioFetch(historyUrl(buildRegistryId, params), { signal })
  if (!response?.ok) throw new Error(`Saved documents unavailable: ${response?.status ?? 'no response'}`)
  const body = await response.json()
  if (targetAppId && (body?.app_id !== targetAppId || !Array.isArray(body.artifact_versions))) {
    throw new Error('The document history does not match the selected app.')
  }
  return Array.isArray(body?.artifact_versions) ? body.artifact_versions : []
}

function firstPage(buildRegistryId, signal) {
  return readVersions(buildRegistryId, { limit: String(HISTORY_PAGE_LIMIT) }, signal)
}

function familyPage(buildRegistryId, family, signal) {
  return readVersions(buildRegistryId, { build_family: family, limit: String(FAMILY_PAGE_LIMIT) }, signal)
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
export async function fetchProjectVersions(buildRegistryId, { signal } = {}) {
  const first = await firstPage(buildRegistryId, signal)
  const missing = familiesToFollowUp(first, PROJECT_DOCUMENT_FAMILIES, HISTORY_PAGE_LIMIT)
  const results = await Promise.allSettled(missing.map((family) => familyPage(buildRegistryId, family, signal)))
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
export async function fetchValueEngineConcept({ appId, targetAppId, buildRegistryId, signal }) {
  const versions = await readVersions(buildRegistryId, {
    build_family: 'concept', build_key: 'concept', limit: String(FAMILY_PAGE_LIMIT),
  }, signal, targetAppId)
  const matches = row => row?.app_id === targetAppId && row.build_family === 'concept' && row.build_key === 'concept'
  if (versions.some(row => !matches(row) || !row.id)) throw new Error('Unexpected concept history.')
  const [selected] = latestDocuments(versions.filter(row => row.lifecycle_status !== 'deleted'))
  if (!selected) return null
  const descriptor = await fetchProjectDocument(appId, selected.version.id, { signal })
  const version = descriptor.artifact_version
  if (!matches(version) || version.lifecycle_status === 'deleted' || documentContent(version)?.app_id !== targetAppId) {
    throw new Error('The concept does not match the selected app.')
  }
  return descriptor
}
