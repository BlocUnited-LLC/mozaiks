// Each kind of app settings edit and the Studio page that holds it. A host may route those pages
// elsewhere (for example keep an app's own subscription plans at /apps/:appId/subscriptions and
// use /apps/:appId/billing for something else), so a link to one comes from the host's declared
// routes when it declares that page, and from the framework default otherwise.
//
// Only a component that renders exactly that settings page is looked up. The project (building)
// page is one portal of DashboardPortalPage, which renders other portals too, so its component
// cannot identify it and the framework default is used.
const SETTINGS_PAGES = {
  branding: { component: 'AppBrandingPage', segment: 'branding' },
  subscription: { component: 'AppBillingPage', segment: 'billing' },
  building: { component: null, segment: 'building' },
}

// A declared route can be filled in from the app id alone: a plain path whose one parameter is a
// whole `:appId` segment. Optional, splat or pattern syntax would not yield a matching URL.
function appIdOnly(path) {
  if (/[?*()+]/.test(path)) return false
  const params = path.match(/:[A-Za-z_][A-Za-z0-9_]*/g) || []
  return params.length === 1 && params[0] === ':appId' && /(?:^|\/):appId(?:\/|$)/.test(path)
}

export function settingsPagePath(pages, kind, appId) {
  const target = SETTINGS_PAGES[kind] || SETTINGS_PAGES.building
  // The router renders a page's transition or workflow in place of its component, so only a page
  // that declares neither renders the settings page its component names.
  const declared = target.component && (Array.isArray(pages) ? pages : []).find((page) => (
    page?.component === target.component && !page.transition && !page.workflow
    && typeof page.path === 'string' && appIdOnly(page.path)
  ))
  return declared
    ? declared.path.replace(':appId', encodeURIComponent(appId))
    : `/apps/${encodeURIComponent(appId)}/${target.segment}`
}
