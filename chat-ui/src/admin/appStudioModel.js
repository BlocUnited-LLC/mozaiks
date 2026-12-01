const APP_LIFECYCLE_META = {
  draft: {
    tone: 'default',
    label: 'Draft',
    primaryAction: 'build',
    primaryActionLabel: 'Continue Build',
  },
  building: {
    tone: 'primary',
    label: 'Building',
    primaryAction: 'build',
    primaryActionLabel: 'Continue Build',
  },
  review: {
    tone: 'primary',
    label: 'Review',
    primaryAction: 'build',
    primaryActionLabel: 'Continue Build',
  },
  configuring: {
    tone: 'primary',
    label: 'Configuring',
    primaryAction: 'build',
    primaryActionLabel: 'Continue Build',
  },
  deploying: {
    tone: 'primary',
    label: 'Deploying',
    primaryAction: 'overview',
    primaryActionLabel: 'Open App Studio',
  },
  active: {
    tone: 'success',
    label: 'Active',
    primaryAction: 'overview',
    primaryActionLabel: 'Open App Studio',
  },
  needs_revision: {
    tone: 'warning',
    label: 'Needs Revision',
    primaryAction: 'build',
    primaryActionLabel: 'Continue Build',
  },
  archived: {
    tone: 'default',
    label: 'Archived',
    primaryAction: 'overview',
    primaryActionLabel: 'Open App Studio',
  },
}

const APP_STATUS_LABELS = Object.fromEntries(
  Object.entries(APP_LIFECYCLE_META).map(([status, meta]) => [status, meta.label]),
)

const APP_BUILD_STATUSES = new Set(
  Object.entries(APP_LIFECYCLE_META)
    .filter(([, meta]) => meta.primaryAction === 'build')
    .map(([status]) => status),
)

const GENERIC_APP_NAMES = new Set(['new app', 'untitled app', 'untitled'])
const DEFAULT_DRAFT_DESCRIPTION = 'Capture the first app brief, then keep the app moving from the Studio overview.'

export function normalizeAppStatus(status) {
  const normalized = String(status || '').trim()
  return APP_LIFECYCLE_META[normalized] ? normalized : 'draft'
}

function formatAppShortId(appId) {
  if (!appId) return 'Draft'
  const compact = String(appId).trim().split('-').filter(Boolean).pop() || String(appId).trim()
  return compact.slice(0, 6).toUpperCase()
}

function isGenericAppName(name) {
  if (!name) return true
  return GENERIC_APP_NAMES.has(String(name).trim().toLowerCase())
}

export function getAppDisplayName(app) {
  const status = normalizeAppStatus(app?.status || app?.lifecycle_state)
  const rawName = app?.name || app?.app_id || 'Untitled app'
  const provisional = app?.name_status === 'provisional' || isGenericAppName(app?.name)
  if ((status === 'draft' || isAppInBuild(status)) && provisional) {
    return `Draft ${formatAppShortId(app?.app_id || app?.id)}`
  }
  return rawName
}

export function getAppDisplayDescription(app) {
  const status = normalizeAppStatus(app?.status || app?.lifecycle_state)
  const description = String(app?.description || '').trim()
  if (status === 'draft' && (!description || description.toLowerCase() === DEFAULT_DRAFT_DESCRIPTION.toLowerCase())) {
    return 'Add the first build brief to define this app.'
  }
  return description
}

function getAppLifecycleMeta(status, explicitLabel = null) {
  const normalized = normalizeAppStatus(status)
  const meta = APP_LIFECYCLE_META[normalized]
  return {
    status: normalized,
    tone: meta.tone,
    label: explicitLabel || meta.label,
    primaryAction: meta.primaryAction,
    primaryActionLabel: meta.primaryActionLabel,
  }
}

export function getAppLifecycleLabel(status, explicitLabel = null) {
  const normalized = String(status || '').trim()
  if (explicitLabel) return explicitLabel
  if (APP_STATUS_LABELS[normalized]) return APP_STATUS_LABELS[normalized]
  return normalized ? normalized.replaceAll('_', ' ') : 'Draft'
}

export function isAppInBuild(status) {
  return APP_BUILD_STATUSES.has(normalizeAppStatus(status))
}

function getAppStudioDestination(app) {
  const currentBuildRun = app?.current_build_run || {}
  const appId = encodeURIComponent(app?.app_id || app?.id || '')
  const lifecycle = normalizeAppStatus(app?.lifecycle_state || app?.status)
  if (appId && lifecycle === 'review' && currentBuildRun.artifact_version_id) {
    return `/apps/${appId}/activity`
  }
  const activeChatId = currentBuildRun.active_chat_id || app?.active_chat_id
  const activeWorkflowId = currentBuildRun.active_workflow_id || app?.active_workflow_id
  const inBuild = isAppInBuild(app?.lifecycle_state || app?.status)
  if (inBuild && activeChatId && activeWorkflowId) {
    const workflowId = encodeURIComponent(activeWorkflowId)
    const chatId = encodeURIComponent(activeChatId)
    // chat_app_id is the factory session app_id used when the chat was created.
    // It must match what the backend stored, so chat_exists lookup succeeds on resume.
    const sessionAppId = encodeURIComponent(app?.chat_app_id || app?.app_id || app?.id || '')
    return `/chat?workflow=${workflowId}&mode=workflow&chat_id=${chatId}${sessionAppId ? `&app_id=${sessionAppId}` : ''}`
  }
  if (!appId) return '/apps'
  return `/apps/${appId}/${inBuild ? 'building' : 'overview'}`
}

export function getAppPrimaryAction(app) {
  const lifecycle = getAppLifecycleMeta(app?.lifecycle_state || app?.status)
  const href = getAppStudioDestination(app)
  if (lifecycle.status === 'review' && app?.current_build_run?.artifact_version_id && href.endsWith('/activity')) {
    return { kind: 'review', label: 'Review builds', href }
  }
  const canContinueBuild = lifecycle.primaryAction === 'build' && href.startsWith('/chat?')
  return {
    kind: canContinueBuild ? 'build' : 'overview',
    label: canContinueBuild ? lifecycle.primaryActionLabel : lifecycle.primaryAction === 'build' ? 'Open Project' : 'Open App Studio',
    href,
  }
}

function getDeploymentHealthLabel(status) {
  const normalized = normalizeAppStatus(status)
  if (normalized === 'active') return 'Live'
  if (normalized === 'deploying') return 'Deploying'
  if (normalized === 'review' || normalized === 'configuring') return 'Preparing release'
  if (normalized === 'archived') return 'Archived'
  return 'Pre-deploy'
}

function getHostingStateLabel(status) {
  const normalized = normalizeAppStatus(status)
  if (normalized === 'active') return 'Managed'
  if (normalized === 'deploying') return 'Provisioning'
  if (normalized === 'archived') return 'Archived'
  if (normalized === 'review' || normalized === 'configuring') return 'Pending setup'
  return 'Not assigned'
}

export function getLifecycleGuidance(status) {
  const normalized = normalizeAppStatus(status)
  if (normalized === 'draft') {
    return 'Capture the first app brief so the draft becomes a tracked workstream with saved progress.'
  }
  if (normalized === 'building') {
    return 'Use Overview, Integrations, Billing, and Hosting to review the latest work and move the app toward production.'
  }
  if (normalized === 'review') {
    return 'Review the latest output, align integrations and billing, and finish the remaining production checks.'
  }
  if (normalized === 'configuring') {
    return 'Complete integrations, billing setup, and hosting readiness before launch.'
  }
  if (normalized === 'deploying') {
    return 'Monitor hosting progress and confirm production readiness before broader rollout.'
  }
  if (normalized === 'needs_revision') {
    return 'The app needs a scoped revision. Keep the current state visible here until the next approved change is ready.'
  }
  if (normalized === 'archived') {
    return 'This app is archived. Keep overview, usage, billing, and hosting history available for reference.'
  }
  return 'This app is live. Use Users, Usage, Billing, Hosting, and Integrations to manage the running experience.'
}

function formatStudioDateTime(value, fallback = 'Not available') {
  if (!value) return fallback
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return fallback
  return parsed.toLocaleString()
}

export function getAppRecordSnapshot(app) {
  const lifecycle = getAppLifecycleMeta(app?.status || app?.lifecycle_state, app?.lifecycle_label || null)
  return {
    status: lifecycle.status,
    lifecycleLabel: lifecycle.label,
    lifecycleTone: lifecycle.tone,
    deploymentHealth: getDeploymentHealthLabel(lifecycle.status),
    hostingState: getHostingStateLabel(lifecycle.status),
    updatedLabel: formatStudioDateTime(app?.updated_at || app?.created_at, 'Just created'),
    guidance: getLifecycleGuidance(lifecycle.status),
    primaryAction: getAppPrimaryAction(app),
  }
}
