# Use Studio

Studio is the browser-based interface for building, reviewing, and managing your Mozaiks apps.
Studio opens automatically when you run `python -m mozaiks quickstart` to
create or reuse a workspace and start its services. To reopen Studio for an
existing workspace, run `python -m mozaiks studio --open`. Run
`python -m mozaiks studio` to print the workspace's app overview. Add
`--dir <path>` to any of these commands if the workspace is outside your
current directory.

For the product-level page contracts, see the [Studio docs](../../studio/index.md).

## Creating Your First App

1. Click **Create App** in the top navigation or in the empty workspace.
2. On **Choose Your App Journey**, check the **AI model**, then choose **Build Something New** → **Start Build**.
3. Everything happens in the chat — describe your app and the AI walks you through the steps.
4. Review the generated output when the build completes. Once its checks pass, it is saved as a draft; this needs the [app test image](../../getting-started.md#build-the-app-test-image).
5. Accept the draft when you're satisfied, then activate it.

In-progress builds stay under **Builds in progress** on **My Apps**, so you can return any time.

## Navigating Studio

| Section | Purpose |
|---------|---------|
| **My Apps** | All your app workspaces and their build state |
| **Usage** | Workspace-level model usage, token volume, and cost estimates |
| **Integrations** | Shared provider setup and safe credential-presence status |
| **App Dashboard** | Single-app portals for Overview, Building, Branding, Launch, Growth, Users, Usage, Support, and Settings |
| **Access** | Single-app account access, plan assignment, and access blockers |
| **App Usage** | Single-app chats, workflows, tokens, and cost detail |

Dashboard structure comes from `app/dashboard/dashboard.yaml`. When that file is
missing, Studio uses the OSS default dashboard manifest. CI can validate that
enabled dashboard portals resolve to mounted routes and that visible Studio
navigation routes are represented in the dashboard manifest.
Manifest-backed portals can use the factory `DashboardPortalPage` route
component, starting with the canonical `/apps/:appId/building` Building lane.

Studio mock mode fills these pages from a fixed set of three reference apps; see
[Canonical Studio demo fleet](canonical-demo-fleet.md).

## Coming Back to a Build

Studio saves your position automatically. When you reopen Studio, your last active build is
restored. Open **My Apps** and continue the build under **Builds in progress**.

## Accepting and Activating a Build

Every generated build, your app's first build included, is saved as a draft. Generating
and validating it does not accept it. When its checks pass, Studio's review offers
**Accept this draft**: accepting makes it the app's current build and records who
accepted it and when. Only an accepted build can be activated, and later refinements
start from it; until you accept the first build, a change to app-owned capability code
(such as a workspace handler) is refused and asks you to accept it first.

Once a build is accepted, Studio's review offers **Activate this version**, which copies
the accepted files into a separate folder for that version and marks it the app's active
version. It does not change the workspace's `app/` folder; see
[Generated Output](../../local-setup.md#generated-output).
