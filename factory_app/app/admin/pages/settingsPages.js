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

// The router renders a page's transition or workflow in place of its component.
function rendersComponent(page) {
  return Boolean(page?.component) && !page.transition && !page.workflow
}

// `matchRoutes` is the router's own matcher (react-router's), and `coreRoutes` the routes the shell
// registers before the declared pages (chat-ui getShellRoutes). A filled-in URL is used only when
// the router would open that same route for it, not a core route or a more specific page.
export function settingsPagePath(pages, kind, appId, matchRoutes, coreRoutes = []) {
  const target = SETTINGS_PAGES[kind] || SETTINGS_PAGES.building
  const fallback = `/apps/${encodeURIComponent(appId)}/${target.segment}`
  if (!target.component || typeof matchRoutes !== 'function') return fallback
  const declared = (Array.isArray(pages) ? pages : []).filter((page) => typeof page?.path === 'string')
  const routes = [
    ...(Array.isArray(coreRoutes) ? coreRoutes : []).map((route) => ({ path: route.path, page: route })),
    ...declared
      .filter((page) => page.component || page.transition || page.workflow)
      .map((page) => ({ path: page.path, page })),
  ]
  for (const page of declared) {
    if (page.component !== target.component || !rendersComponent(page) || !appIdOnly(page.path)) continue
    const url = page.path.replace(':appId', encodeURIComponent(appId))
    const matched = matchRoutes(routes, url)
    if (matched?.[matched.length - 1]?.route.page === page) return url
  }
  return fallback
}
