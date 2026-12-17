/**
 * factory_app/app/admin — admin portal UI registration.
 *
 * All Studio and admin portal pages are co-located here, separate from
 * user-facing app pages in app/ui/. First-party Studio routes are declared
 * in app/ui/route_manifest.json. admin/admin_registry.yaml is reserved for
 * AdminPortal extension pages. This barrel registers the custom page
 * components that back both surfaces.
 *
 * Generated apps: admin pages for a generated app belong in admin/pages/
 * of that app's workspace, registered through its own admin/index.js.
 */

import { lazy } from 'react'

const StudioPage        = lazy(() => import('./pages/StudioPage.jsx'))
const AppsPage           = lazy(() => import('./pages/AppsPage.jsx'))
const WorkspacePerformancePage   = lazy(() => import('./pages/WorkspacePerformancePage.jsx'))
const WorkspaceRevenuePage = lazy(() => import('./pages/WorkspaceRevenuePage.jsx'))
const WorkspaceUsagePage         = lazy(() => import('./pages/WorkspaceUsagePage.jsx'))
const WorkspaceAIModelsPage = lazy(() => import('./pages/WorkspaceAIModelsPage.jsx'))
const WorkspaceIntegrationsPage  = lazy(() => import('./pages/WorkspaceIntegrationsPage.jsx'))
const CreateAppRedirectPage = lazy(() => import('./pages/CreateAppRedirectPage.jsx'))
const DashboardPortalPage = lazy(() => import('./pages/DashboardPortalPage.jsx'))
const AppValueEnginePanel = lazy(() => import('./pages/AppValueEnginePanel.jsx'))
const ValuePeerReviewPage = lazy(() => import('./pages/ValuePeerReviewPage.jsx'))
const AppOverviewPage    = lazy(() => import('./pages/AppOverviewPage.jsx'))
const AppRevenuePage     = lazy(() => import('./pages/AppRevenuePage.jsx'))
const AppBrandingPage = lazy(() => import('./pages/AppBrandingPage.jsx'))
const AppBillingPage     = lazy(() => import('./pages/AppBillingPage.jsx'))
const AppLaunchPage      = lazy(() => import('./pages/AppLaunchPage.jsx'))
const AppUsersPage       = lazy(() => import('./pages/AppUsersPage.jsx'))
const AppHealthPage      = lazy(() => import('./pages/AppHealthPage.jsx'))
const AppUsagePage       = lazy(() => import('./pages/AppUsagePage.jsx'))
const AppBuildReviewPage = lazy(() => import('./pages/AppBuildReviewPage.jsx'))
const AppIntegrationsPage = lazy(() => import('./pages/AppIntegrationsPage.jsx'))
const AppSupportPage      = lazy(() => import('./pages/AppSupportPage.jsx'))
const UserSupportPage     = lazy(() => import('./pages/UserSupportPage.jsx'))
const UserSupportPanel    = lazy(() => import('./pages/UserSupportPanel.jsx'))
const ProfilePage         = lazy(() => import('@mozaiks/chat-ui/pages/ProfilePage.jsx'))

export function registerAdminComponents(registerComponent) {
  if (typeof registerComponent !== 'function') return

  registerComponent('StudioPage', StudioPage, {
    description: 'Studio shell — internal router for the first-party app directory and app management surfaces.',
  })

  registerComponent('AppsPage', AppsPage, {
    description: 'Apps directory — shows app records for the current user and routes into app Studio per app.',
  })

  registerComponent('WorkspacePerformancePage', WorkspacePerformancePage, {
    description: 'Portfolio performance surface — revenue and user analytics across all apps with attention insights and per-app drill-down.',
  })

  registerComponent('WorkspaceRevenuePage', WorkspaceRevenuePage, {
    description: 'Customer revenue by app in the authorized portfolio.',
  })

  registerComponent('WorkspaceUsagePage', WorkspaceUsagePage, {
    description: 'Workspace usage surface — portfolio-level usage, capacity, and value trends across all apps.',
  })

  registerComponent('WorkspaceAIModelsPage', WorkspaceAIModelsPage, {
    description: 'Workspace AI model settings for Factory builds and refinements.',
  })

  registerComponent('WorkspaceIntegrationsPage', WorkspaceIntegrationsPage, {
    description: 'Workspace integrations surface — catalog of third-party services with live env-derived configuration status and operator notes.',
  })

  registerComponent('CreateAppRedirectPage', CreateAppRedirectPage, {
    description: 'Create app redirect helper — opens the deferred ValueEngine create flow without creating a draft app record first.',
  })

  registerComponent('DashboardPortalPage', DashboardPortalPage, {
    description: 'Dashboard portal surface — renders enabled mozaiks.dashboard.v1 portal panels using generic Studio data.',
  })

  registerComponent('ValuePeerReviewPage', ValuePeerReviewPage, {
    description: 'Answer one private question from an app owner.',
  })
  registerComponent('AppValueEnginePanel', AppValueEnginePanel, {
    description: 'The selected app’s saved Value Engine concept and review status.',
  })

  registerComponent('AppOverviewPage', AppOverviewPage, {
    description: 'App overview surface — shows app identity, recorded build phase, and available metrics.',
    override: true,
  })

  registerComponent('AppRevenuePage', AppRevenuePage, {
    description: 'App revenue surface — recurring-revenue metrics, trend, and the MRR movement bridge explaining why revenue changed.',
  })

  registerComponent('AppBrandingPage', AppBrandingPage, { description: 'Branding from the selected saved app build and bounded refinement.' })

  registerComponent('AppBillingPage', AppBillingPage, {
    description: 'Products and plans declared by the selected app.',
  })

  registerComponent('AppLaunchPage', AppLaunchPage, {
    description: 'Launch readiness and self-host export for the selected app.',
  })

  registerComponent('AppUsersPage', AppUsersPage, {
    description: 'App user analytics surface — acquisition, engagement, conversion, and the app-configurable lifecycle funnel.',
  })

  registerComponent('AppHealthPage', AppHealthPage, {
    description: 'App health surface — what needs attention: latest build validation, failed runs, and integration credentials.',
    override: true,
  })

  registerComponent('AppUsagePage', AppUsagePage, {
    description: 'App usage surface — app-scoped usage, adoption, and metering visibility.',
  })

  registerComponent('AppIntegrationsPage', AppIntegrationsPage, {
    description: 'App integration setup detail — app-declared service requirements with workspace-managed provider status.',
  })

  registerComponent('AppSupportPage', AppSupportPage, {
    description: 'App support surface — help desk notes, escalations, stalled runs, and support-facing diagnostics.',
  })

  registerComponent('UserSupportPage', UserSupportPage, {
    description: 'Workspace support index — apps with support chats, each linking to that app\'s support inbox.',
  })

  registerComponent('UserSupportPanel', UserSupportPanel, {
    description: 'Profile panel for workspace_support — shows the user\'s support ticket list and thread view. Declared by workspace_support/contracts/profile.yaml.',
  })

  registerComponent('AppBuildReviewPage', AppBuildReviewPage, {
    description: 'Build review surface — artifact versions, validation state, staged output, and review actions per revision.',
  })

  registerComponent('ProfilePage', ProfilePage, {
    description: 'User profile surface — account identity, avatar, bio, and profile preferences.',
    override: true,
  })
}
