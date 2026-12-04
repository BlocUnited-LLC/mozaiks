// A link to another pending settings edit opens the page the host routes for that kind of edit.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const require = createRequire(import.meta.url);
const { matchRoutes } = require("react-router");
const pages = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../factory_app/app/admin/pages");
const { settingsPagePath } = await import(pathToFileURL(path.join(pages, "settingsPages.js")).href);
const { getShellRoutes } = await import(
  pathToFileURL(path.resolve(pages, "../../../../chat-ui/src/navigation/shellRoutes.js")).href
);
// As SettingsRefinement calls it: with the router's matcher and the shell's core routes.
const link = (hostPages, kind, appId) => settingsPagePath(
  hostPages, kind, appId, matchRoutes, getShellRoutes(hostPages).coreRoutes,
);

test("without declared routes each kind keeps the framework default page", () => {
  assert.equal(link(undefined, "branding", "app-1"), "/apps/app-1/branding");
  assert.equal(link([], "subscription", "app-1"), "/apps/app-1/billing");
  assert.equal(link(null, "building", "app-1"), "/apps/app-1/building");
  // An unknown kind opens the building page, as before.
  assert.equal(link([], "unknown", "app-1"), "/apps/app-1/building");
  // Without the router's matcher nothing declared is trusted.
  assert.equal(
    settingsPagePath([{ path: "/apps/:appId/subscriptions", component: "AppBillingPage" }], "subscription", "app-1"),
    "/apps/app-1/billing",
  );
});

test("a host that routes a settings page elsewhere is followed", () => {
  const hostPages = [
    { path: "/apps/:appId/billing", component: "HostBillingPage" },
    { path: "/apps/:appId/subscriptions", component: "AppBillingPage" },
    { path: "/workspace/apps/:appId/look", component: "AppBrandingPage" },
  ];
  assert.equal(link(hostPages, "subscription", "app-1"), "/apps/app-1/subscriptions");
  // Any route the app id alone fills in, also outside /apps/:appId.
  assert.equal(link(hostPages, "branding", "app-1"), "/workspace/apps/app-1/look");
});

test("a route the router renders as a transition or workflow is passed over for the page itself", () => {
  const hostPages = [
    { path: "/apps/:appId/plans-setup", component: "AppBillingPage", transition: { id: "plans" } },
    { path: "/apps/:appId/plans-chat", component: "AppBillingPage", workflow: "PlanDesigner" },
    { path: "/apps/:appId/subscriptions", component: "AppBillingPage" },
  ];
  assert.equal(link(hostPages, "subscription", "app-1"), "/apps/app-1/subscriptions");
  assert.equal(link(hostPages.slice(0, 2), "subscription", "app-1"), "/apps/app-1/billing");
});

test("a URL another, more specific route would open is not used", () => {
  const hostPages = [
    { path: "/apps/:appId/subscriptions", component: "AppBillingPage" },
    { path: "/apps/demo/subscriptions", component: "DemoPage" },
  ];
  assert.equal(link(hostPages, "subscription", "other"), "/apps/other/subscriptions");
  // For app "demo" the router would open DemoPage: the default is used instead.
  assert.equal(link(hostPages, "subscription", "demo"), "/apps/demo/billing");
  // A later route of the settings page that the router would open is used.
  const withLater = [...hostPages, { path: "/workspace/:appId/plans", component: "AppBillingPage" }];
  assert.equal(link(withLater, "subscription", "demo"), "/workspace/demo/plans");
});

test("a URL one of the shell's own routes would open is not used", () => {
  // The shell registers /chat/* and /app/* before declared pages; app "chat" would open the chat.
  const hostPages = [{ path: "/:appId", component: "AppBillingPage" }];
  assert.equal(link(hostPages, "subscription", "chat"), "/apps/chat/billing");
  assert.equal(link(hostPages, "subscription", "shop"), "/shop");
});

test("the project page is never guessed from the portal component that renders many portals", () => {
  const hostPages = [
    { path: "/apps/:appId/overview", component: "DashboardPortalPage" },
    { path: "/apps/:appId/project", component: "DashboardPortalPage" },
  ];
  assert.equal(link(hostPages, "building", "app-1"), "/apps/app-1/building");
});

test("the app id is encoded, and a route needing another parameter or route syntax is not used", () => {
  const hostPages = [
    { path: "/apps/:appId/plans/:planId", component: "AppBillingPage" },
    { path: "/workspace/billing", component: "AppBillingPage" },
    { path: "/apps/:appId?/subscriptions", component: "AppBillingPage" },
    { path: "/apps/:appId/*", component: "AppBillingPage" },
    { path: "/apps/app-:appId/subscriptions", component: "AppBillingPage" },
  ];
  assert.equal(link(hostPages, "subscription", "a b/c"), "/apps/a%20b%2Fc/billing");
  assert.equal(
    link([{ path: "/apps/:appId/subscriptions", component: "AppBillingPage" }], "subscription", "a b"),
    "/apps/a%20b/subscriptions",
  );
});
