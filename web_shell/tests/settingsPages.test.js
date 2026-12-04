// A link to another pending settings edit opens the page the host routes for that kind of edit.
import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const pages = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../factory_app/app/admin/pages");
const { settingsPagePath } = await import(pathToFileURL(path.join(pages, "settingsPages.js")).href);

test("without declared routes each kind keeps the framework default page", () => {
  assert.equal(settingsPagePath(undefined, "branding", "app-1"), "/apps/app-1/branding");
  assert.equal(settingsPagePath([], "subscription", "app-1"), "/apps/app-1/billing");
  assert.equal(settingsPagePath(null, "building", "app-1"), "/apps/app-1/building");
  // An unknown kind opens the building page, as before.
  assert.equal(settingsPagePath([], "unknown", "app-1"), "/apps/app-1/building");
});

test("a host that routes a settings page elsewhere is followed", () => {
  const hostPages = [
    { path: "/apps/:appId/billing", component: "HostBillingPage" },
    { path: "/apps/:appId/subscriptions", component: "AppBillingPage" },
    { path: "/workspace/apps/:appId/look", component: "AppBrandingPage" },
  ];
  assert.equal(settingsPagePath(hostPages, "subscription", "app-1"), "/apps/app-1/subscriptions");
  // Any route the app id alone fills in, also outside /apps/:appId.
  assert.equal(settingsPagePath(hostPages, "branding", "app-1"), "/workspace/apps/app-1/look");
});

test("a route the router renders as a transition or workflow is passed over for the page itself", () => {
  const hostPages = [
    { path: "/apps/:appId/plans-setup", component: "AppBillingPage", transition: { id: "plans" } },
    { path: "/apps/:appId/plans-chat", component: "AppBillingPage", workflow: "PlanDesigner" },
    { path: "/apps/:appId/subscriptions", component: "AppBillingPage" },
  ];
  assert.equal(settingsPagePath(hostPages, "subscription", "app-1"), "/apps/app-1/subscriptions");
  assert.equal(settingsPagePath(hostPages.slice(0, 2), "subscription", "app-1"), "/apps/app-1/billing");
});

test("the project page is never guessed from the portal component that renders many portals", () => {
  const hostPages = [
    { path: "/apps/:appId/overview", component: "DashboardPortalPage" },
    { path: "/apps/:appId/project", component: "DashboardPortalPage" },
  ];
  assert.equal(settingsPagePath(hostPages, "building", "app-1"), "/apps/app-1/building");
});

test("the app id is encoded, and a route needing another parameter or route syntax is not used", () => {
  const hostPages = [
    { path: "/apps/:appId/plans/:planId", component: "AppBillingPage" },
    { path: "/workspace/billing", component: "AppBillingPage" },
    { path: "/apps/:appId?/subscriptions", component: "AppBillingPage" },
    { path: "/apps/:appId/*", component: "AppBillingPage" },
    { path: "/apps/app-:appId/subscriptions", component: "AppBillingPage" },
  ];
  assert.equal(settingsPagePath(hostPages, "subscription", "a b/c"), "/apps/a%20b%2Fc/billing");
  assert.equal(
    settingsPagePath([{ path: "/apps/:appId/subscriptions", component: "AppBillingPage" }], "subscription", "a b"),
    "/apps/a%20b/subscriptions",
  );
});
