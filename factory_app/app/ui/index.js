/**
 * factory_app/app/ui — first-party workspace UI registration barrel.
 *
 * User-facing app pages (declarative schemas, custom app routes) live here.
 * Studio admin pages are co-located with the admin portal under app/admin/
 * and registered via registerAdminComponents from that module.
 *
 */

import './studio-chat-brand.css'
import { registerAdminComponents } from '../admin/index.js'
import { installOnboardingTour } from './installOnboardingTour.jsx'

export { AppsDirectory } from '../admin/pages/AppsPage.jsx'
export { default as AppOverviewPage } from '../admin/pages/AppOverviewPage.jsx'
export { PrivateAppOverview } from '../admin/pages/PrivateAppOverview.jsx'
export { default as AppOverviewFrame } from '../admin/pages/AppOverviewFrame.jsx'
export { default as AppValueEnginePanel } from '../admin/pages/AppValueEnginePanel.jsx'
export { default as DashboardPortalPage } from '../admin/pages/DashboardPortalPage.jsx'
export { default as HarnessDecisionCard } from './components/HarnessDecisionCard.jsx'

export function register(registerComponent) {
  registerAdminComponents(registerComponent)
  installOnboardingTour()
}
