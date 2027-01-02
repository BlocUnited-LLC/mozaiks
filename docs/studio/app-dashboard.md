# App Dashboard

App Dashboard is the canonical owner/operator portal for one Mozaiks app. It is
paired with the Workspace Dashboard, which manages the full app portfolio.

Dashboard structure is declared by the OSS dashboard manifest contract:

```text
app/dashboard/dashboard.yaml
```

See [App Dashboard Contract](../architecture/app/app-dashboard-contract.md) for
the runtime schema, manifest overlay rules, route-alignment validator, and
ownership boundaries.

## Overview

**Route:** `/apps/:appId/overview`

The header shows the app’s name, description and lifecycle. On phones, **More**
expands a description that does not fit on one line. A recorded build phase
links to Project. **Branding** opens the saved design.

On a registered app, select a figure to open Revenue, Audience or Usage.
The highlights show measured values only, including zero. Active users covers
the last 30 days. Tokens and estimated cost cover up to 500 recent usage events.
An unpriced model leaves cost out of the highlights. **Metrics** shows the full
summary, including unavailable readings, and lets you refresh it.

Hosts can import `AppOverviewFrame` from `@mozaiks/factory-app-ui` to reuse the
header. Pass the display name, optional description, reference and inline
logo and banner. The owner route supplies the status, actions, tools and
optional highlights after verifying access. The frame makes no requests.
Missing or unreadable artwork falls back to a monogram and a landscape drawn
locally from the app name and theme. Saved artwork takes precedence.

## Portals

The first-party Studio mounts these App Dashboard portals. Each one is a page
in the app's Studio menu:

| Portal | Route | Purpose |
| --- | --- | --- |
| Overview | `/apps/:appId/overview` | App identity, lifecycle state, KPIs, and next step. |
| Revenue | `/apps/:appId/revenue` | Recurring-revenue metrics, trend, and MRR movement. Empty until a billing integration records revenue. |
| Users | `/apps/:appId/audience` | Acquisition, engagement, conversion, and the app's lifecycle funnel. |
| Project | `/apps/:appId/building` | Where the app's build stands with one button to start or continue it, the build steps, the saved build documents, and every version. |
| Token Usage | `/apps/:appId/usage` | App chats, workflows, tokens, and cost. |
| Health | `/apps/:appId/health` | What needs attention: the latest build's validation result, failed runs, and integrations that are missing a credential or failing their check. |
| Integrations | `/apps/:appId/integrations` | Filter connections by category. Each service shows its status and build requirements together. Select **Manage** to update credentials or remove a requirement when permitted. |
| Launch | `/apps/:appId/launch` | Download the selected app's current validated bundle for self-hosting. |
| Billing | `/apps/:appId/billing` | Review the products, plans and prices declared in the selected app's current validated bundle. |
| Support | `/apps/:appId/support` | App-scoped support threads and follow-up. |

The default dashboard contract also declares Branding, Growth, Users
(access), and Settings portals. The first-party Studio has no page for them, so
its `dashboard/dashboard.yaml` disables them; a host that mounts those pages
enables them in its own manifest. A portal is never left enabled without a
page: `tests/test_dashboard_manifest.py` runs the route validator on the real
manifest and route files.

Apps may hide or extend portals through the dashboard manifest. Capability packs
can contribute panels without taking over the whole dashboard.

Billing shows the subscription catalog saved with the selected app's current
validated build. Change plans in the app's subscription configuration and
validate a new build to update this view. Revenue shows recorded financial
activity separately.

Launch offers a self-host download when both artifact and app validation pass.
The download rechecks ownership and the current build when the owner clicks it.
A host product can add managed hosting to this menu using its own deployment
service.

The generic factory `DashboardPortalPage` renders manifest-backed lanes such as
Project. Mount it from `ui/route_manifest.json` with
`component: DashboardPortalPage` and keep portal content in
`dashboard/dashboard.yaml`; do not copy the factory page into an app workspace.

Apps that mount concrete Studio routes should run the dashboard route validator
in CI. Enabled portals must point to registered routes, and visible Studio
navigation routes must be declared as enabled dashboard portals.

The OSS dashboard default is not a collaborative development product surface.
Discussion, voting, proposal workflows, and community moderation belong to
app-owned modules and routes. A host product can expose admin review or
moderation summaries through module or custom dashboard panels without copying
those product semantics into the generic Factory/Studio defaults.

## Private workspace

See [Agent Chat and Project](private-overview.md) for the shared owner view and its access rules.

## Project

**Route:** `/apps/:appId/building`

One page per app, in plain language and read-only:

- **Status and one button.** "This app's build hasn't started." (Start build),
  "First build in progress. Next step: …" (Continue build), "Built. Last
  updated …" (Make a change), or "The last build didn't pass its checks." (See
  what failed, which opens the build review page). When the app's status (the
  one My Apps shows) is Needs Revision or Review, the page says so instead:
  "Needs a change before the build can continue." (Continue build) or "Ready
  for your review." (Review the app). The button opens this app's
  build conversation, the build review page, or starts the app's build on the
  server. If the server records no build conversation to reopen, the page says
  so.
- **Build steps**, below the status in the same card, in build order: Idea, Look & feel, Design, Plans & pricing,
  AI workflows, App. A step is done once its document has a current version.
- **Documents.** A card for the latest version of each saved document: Idea &
  value, Look & feel, Design, Plans & pricing, AI workflows, App, and for an
  imported app what discovery found. Each card shows its version, date, and
  whether it is Current, Draft, Replaced, Out of date, or didn't pass checks.
  Opening a card shows the document as headings, paragraphs, and lists, with
  colours as swatches; "Show raw" shows the saved JSON. The App card links to
  the build review page. [How the Factory builds your app](../getting-started/how-the-factory-builds-your-app.md)
  names the workflow and agents that produce each document.
- **All versions**, collapsed, one row per saved version.

My Apps shows the same status and button for up to five apps whose build is
not finished, under "Builds in progress", above the app list.

A host product can add its own section to this page with a `custom_component`
panel; see [App Dashboard Contract](../architecture/app/app-dashboard-contract.md#host-sections).

## Support

**Route:** `/apps/:appId/support`

Open a conversation under **Needs reply**, **Responded**, or **Resolved**.
While the inbox stays open, each ticket keeps its own unsent reply when you
switch conversations or a send fails. Drafts are held in memory. Reloading
the page, switching apps or signing out clears them.

## Usage

**Route:** `/apps/:appId/usage`

Token and cost detail for this app broken down by workflow and chat. Expand a
workflow group to see individual chats. When model pricing is incomplete, a
pricing status notice appears collapsed at the bottom.

## Health

**Route:** `/apps/:appId/health`

A short list of specific things to fix, built only from signals Studio has: the
newest build's validation result, how many of the app's recorded runs failed,
and which connected services still lack a credential. There is no health score
and no uptime figure; this Studio has no source for either.

## Account Access

The first-party Studio has no page listing an app's accounts. It has no account
directory to read: an app's users live in that app's sign-in provider. A host
product that manages accounts mounts its own Access page and enables the
`users` portal in its dashboard manifest.

## Detail Pages

This page is linked from other pages and is not listed in the menu.

| Page | Route | Opens from |
| --- | --- | --- |
| Build review | `/apps/:appId/activity` | Overview and Project, to review a saved build and its version history |


## Branding and customer subscriptions

Branding shows the selected validated build’s saved identity, color swatches,
font names for each role and image previews. Studio
creates thumbnails from bounded PNG, JPEG or WebP images embedded in the theme
or stored in that build’s `brand/assets/` directory. It never fetches external
images or fonts for the preview. The illustrative phone shows how those
colors, type and logo work together. It uses locally available fonts with a
system fallback. Its buttons are part of the illustration. Choose **Edit theme**
to change the app’s colors, fonts or overall look. Choose **Design a logo**
to start an editable logo request. Both actions open a draft for the selected
validated build. **Prepare edit** submits it for review.

Before the first build produces a bundle, the owner can see a read-only
**Look & feel** preview when a single current ThemeCapture summary matches the
owner, target app, registry, run and source chat, and its manifest verifies.
A pending edit or a bundle awaiting validation keeps its existing state.
This preview cannot start an edit or stand in for a validated build.

Both branding actions and **Edit subscription** use the
existing Factory refinement entry. `/apps/:appId/billing` remains the Subscription
URL. The plans shown there are **plans in the selected build**, including a
validated draft; they are not a payment-provider activation or account invoice.

The server resolves the owned dashboard to its Factory registry, selected build,
app bundle, and exact input artifact. A change to the registered build or bundle
makes the selection stale. Subscription also verifies the archive catalog against
its pinned contract and approved compilation. A selected app bundle can be a
validated draft; its preserved DesignDocs input must already be current and
reviewed. Missing binding or unverifiable inputs leave the edit unavailable.

The existing harness chooses the bounded registered sequence. Theme redesigns
use `app_theme_revision` (ThemeCapture only), logos use `logo_revision`, catalog
edits use `subscription_patch`, and workflow metering edits use
`subscription_revision`. A broader route or unmet upstream dependency is refused
here. Scoped color patches can change only the saved theme file.

Cancel dismisses an unsent edit or atomically cancels its pending proposal. A
started settings session offers **Pause edit**, which confirms background task
completion before acknowledging pause, and **Resume edit**, which opens the saved
chat without allocating another run. Chat's existing dashboard return resolves
the same app and settings kind from server-persisted metadata. Candidate acceptance
remains in the existing build review.
