// Each kind of app settings edit and the Studio page that holds it. A host may route those pages
// elsewhere (for example keep an app's own subscription plans at /apps/:appId/subscriptions and
// use /apps/:appId/billing for something else), so a link to one comes from the host's declared
// routes when it declares the page, and from the framework default otherwise.
const SETTINGS_PAGES = {
  branding: { component: 'AppBrandingPage', segment: 'branding' },
  subscription: { component: 'AppBillingPage', segment: 'billing' },
  building: { component: 'DashboardPortalPage', segment: 'building' },
}

// Only an app page whose sole parameter is the app id can be filled in from it.
const APP_PAGE_PATH = /^\/apps\/:appId(?:\/[^:]*)?$/

export function settingsPagePath(pages, kind, appId) {
  const target = SETTINGS_PAGES[kind] || SETTINGS_PAGES.building
  const declared = (Array.isArray(pages) ? pages : []).find((page) => (
    page?.component === target.component && typeof page.path === 'string' && APP_PAGE_PATH.test(page.path)
  ))
  return declared
    ? declared.path.replace(':appId', encodeURIComponent(appId))
    : `/apps/${encodeURIComponent(appId)}/${target.segment}`
}
