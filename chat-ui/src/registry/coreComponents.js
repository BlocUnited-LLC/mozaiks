/**
 * Core Components Registration
 *
 * Registers ONLY core shell components — workflow-agnostic primitives that
 * the shell needs regardless of which platform is loaded.
 *
 * Platform-specific workflow tools are registered automatically via
 * chat-ui's workflow registry module, which reads ui/index.js barrels from the
 * host-injected workflow root at build time.
 *
 * Transition UI is shell-owned. Register reusable transition screens here or in
 * a shell component barrel, then reference them with transition.ui.component.
 *
 * @module @mozaiks/chat-ui/registry/coreComponents
 */

import { registerComponent } from './componentRegistry';

// Shell pages
import ChatPage from '../pages/ChatPage';
import { SchemaPage } from '../ui/screens/SchemaPage.jsx';
import ProfilePage from '../pages/ProfilePage.jsx';
import AdminPage from '../pages/AdminPage.jsx';

// Transition renderers — referenced by transition.ui.component
import { LauncherScreen } from '../ui/screens/LauncherScreen.jsx';
import { ConfirmScreen } from '../ui/screens/ConfirmScreen.jsx';
import WorkflowCompletion from '../ui/screens/WorkflowCompletion.jsx';

// Token usage surfaces — profile tab + admin panels
import SubscriptionProfileTab from '../components/profile/SubscriptionProfileTab.jsx';
import AdminMyUsagePanel from '../admin/components/AdminMyUsagePanel.jsx';
import AdminAppUsagePanel from '../admin/components/AdminAppUsagePanel.jsx';

registerComponent('ChatPage', ChatPage, {
  core: true,
  description: 'Main chat interface page',
});

registerComponent('SchemaPage', SchemaPage, {
  core: true,
  description: 'Renders a declarative AppPageSchema fetched from /api/pages/{name}',
});

registerComponent('LauncherScreen', LauncherScreen, {
  core: true,
  description: 'Default renderer for user_choice transitions. Receives { transition, onResolve } props.',
});

registerComponent('ConfirmScreen', ConfirmScreen, {
  core: true,
  description: 'Built-in renderer for confirm transitions. Receives { transition, onResolve } props.',
});

registerComponent('ProfilePage', ProfilePage, {
  core: true,
  description: 'Host-owned account page — calls /api/me and /api/me/preferences.',
});

registerComponent('AdminPortal', AdminPage, {
  core: true,
  description: 'Permission-aware admin shell for app-declared administration pages.',
});

registerComponent('WorkflowCompletion', WorkflowCompletion, {
  core: true,
  description: 'Terminal transition screen shown when a workflow run completes with no server transition pending. Receives { transition, onResolve } from TransitionScreen.',
});

registerComponent('SubscriptionProfileTab', SubscriptionProfileTab, {
  core: true,
  description: 'Owner-only profile page for the signed-in person\'s plan, included usage and billing actions. Receives { tab, data } from ProfilePage. data is billing_portal.get_my_subscription output, or the platform wallet summary { wallets } for the built-in Tokens page. A host billing adapter installed with installSubscriptionUpgrade supplies loadSubscription, changePlanHref and openPayments.',
});

registerComponent('AdminMyUsagePanel', AdminMyUsagePanel, {
  core: true,
  description: 'Admin portal panel showing the signed-in admin\'s personal AI token balance. Fetches /api/me/tokens. Receives { panel, apiBaseUrl, auth }.',
});

registerComponent('AdminAppUsagePanel', AdminAppUsagePanel, {
  core: true,
  description: 'Admin portal panel showing aggregate AI token consumption across all app users. Fetches /api/admin/usage. Receives { panel, apiBaseUrl, auth }.',
});

export const CORE_COMPONENTS = ['ChatPage', 'SchemaPage', 'LauncherScreen', 'ConfirmScreen', 'ProfilePage', 'WorkflowCompletion', 'SubscriptionProfileTab', 'AdminMyUsagePanel', 'AdminAppUsagePanel'];

