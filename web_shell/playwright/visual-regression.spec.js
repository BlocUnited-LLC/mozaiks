import { localDevelopmentAuth } from './fixtures/localAuth.js';
/**
 * Visual regression tests — Mozaiks web shell.
 *
 * Uses Playwright's built-in toHaveScreenshot() for pixel-diff comparison.
 * Baselines live in playwright/snapshots/ and must be committed to source control.
 *
 * To create or update baselines:
 *   npx playwright test --config playwright.visual.config.js --update-snapshots
 *
 * To run comparison in CI:
 *   npx playwright test --config playwright.visual.config.js
 *
 * Generated-app visual tests belong in the app's own test suite, not here.
 *
 * Dynamic content masking:
 *   Any element with data-testid="dynamic" or class "mz-dynamic" is masked in
 *   screenshots. Use these attributes on timestamps, counters, or user-specific
 *   content so they don't cause false positives.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, test } from '@playwright/test';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..', '..');
const appConfig = JSON.parse(
  fs.readFileSync(path.join(repoRoot, 'factory_app', 'app', 'app.json'), 'utf8'),
);
const themeConfig = JSON.parse(
  fs.readFileSync(path.join(repoRoot, 'factory_app', 'app', 'brand', 'theme_config.json'), 'utf8'),
);
const shellConfig = JSON.parse(
  fs.readFileSync(path.join(repoRoot, 'factory_app', 'app', 'config', 'shell.json'), 'utf8'),
);
const routeManifest = JSON.parse(
  fs.readFileSync(path.join(repoRoot, 'factory_app', 'app', 'ui', 'route_manifest.json'), 'utf8'),
);
// The profile menu /api/shell-config composes for Studio: shell.json profile
// shortcuts plus the Admin Portal entry the host injects for admins.
const composedProfile = {
  show: true,
  menu: [
    { id: 'profile', label: 'Profile', action: 'navigate', path: '/me', order: 0 },
    { id: 'admin-portal', label: 'Admin Portal', action: 'navigate', path: '/apps', requiresRole: 'admin' },
    { id: 'signout', label: 'Sign Out', action: 'signout', order: 1 },
  ],
};
const composedShellConfig = {
  // The Studio fixture declares Ask and workflow entry points.
  assistant_available: true,
  auth: localDevelopmentAuth,
  ...shellConfig,
  appId: appConfig.appId,
  appName: appConfig.appName,
  pages: routeManifest.pages || [],
  profile: composedProfile,
};
const appsPayload = {
  apps: [
    {
      build_registry_id: 'demo_campaign_revision',
      app_id: 'campaign-revision-workbench',
      name: 'Campaign Revision Workbench',
      description: 'Release revision blocked on stakeholder feedback.',
      status: 'needs_revision',
      created_at: '2025-02-01T09:00:00Z',
      updated_at: '2025-02-04T18:25:00Z',
    },
    {
      build_registry_id: 'demo_partner_delivery',
      app_id: 'partner-delivery-studio',
      name: 'Partner Delivery Studio',
      description: 'Partner rollout, managed deployment, and release checks.',
      status: 'deploying',
      created_at: '2025-01-19T08:00:00Z',
      updated_at: '2025-02-05T11:20:00Z',
    },
    {
      build_registry_id: 'demo_member_growth',
      app_id: 'member-growth-studio',
      name: 'Member Growth Studio',
      description: 'Live growth insights, campaign prompts, and operator alerts.',
      status: 'active',
      created_at: '2025-01-10T13:10:00Z',
      updated_at: '2025-02-05T16:40:00Z',
    },
  ],
  metrics: {},
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Wait for the Mozaiks app shell to finish bootstrapping.
 * Waits for a known shell landmark (SkipLink or main content region) to appear.
 */
async function waitForAppShell(page) {
  // The SkipLink is the first element rendered; the main landmark appears after routing.
  await page.waitForSelector('#main-content, [data-testid="app-shell-ready"], a[href="#main-content"]', {
    timeout: 10_000,
  });
  // Extra tick to let any CSS transitions settle
  await page.waitForTimeout(300);
}

// The bootstrap Loading view also has #main-content. Dark screenshots need
// routed Ask content and the intended theme, not only that shared landmark.
async function waitForDarkLanding(page, options = {}) {
  const askShell = page.locator('.chat-shell-ask:visible');
  await expect(askShell).toHaveCount(1, options);
  await expect(askShell.getByText('Ask Session', { exact: true })).toBeVisible(options);
  const composer = askShell.locator('textarea:visible');
  await expect(composer).toHaveCount(1, options);
  await expect(composer).toBeEnabled(options);
  await expect(page.locator('html')).toHaveClass(/(?:^|\s)dark(?:\s|$)/, options);
}

async function mockStudioApis(page) {
  await page.route('**/api/shell-config', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(composedShellConfig),
    });
  });

  await page.route('**/api/theme-config', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(themeConfig),
    });
  });

  await page.route('**/api/themes/**', async (route) => {
    await route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({}),
    });
  });

  await page.route('**/api/notifications/count', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ count: 0, unread_count: 0 }),
    });
  });

  await page.route('**/api/workflows', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify([]),
    });
  });

  await page.route('**/api/studio/apps', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(appsPayload),
    });
  });

  await page.route('**/api/general_chats/list/**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ sessions: [], total: 0 }),
    });
  });

  await page.route('**/api/sessions/list/**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ sessions: [], total: 0 }),
    });
  });
}

/**
 * Mask dynamic content areas before taking a screenshot.
 *
 * Elements with data-testid="dynamic" or the CSS class "mz-dynamic" are
 * replaced with a solid grey box so timestamps, live counters, and
 * user-specific content don't cause false positives.
 */
function dynamicMasks(page) {
  return page
    .locator('[data-testid="dynamic"], .mz-dynamic')
    .all()
    .then((els) => els);
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

test.describe('App shell visual regression', () => {
  test.beforeEach(async ({ page }) => {
    await mockStudioApis(page);
  });

  test('app identity is loaded before a workflow uses the host scope', async ({ page }) => {
    const starts = [];
    let releaseShell;
    const shellReady = new Promise((resolve) => { releaseShell = resolve; });
    await page.route('**/api/shell-config', async (route) => {
      await shellReady;
      await route.fulfill({ status: 200, json: composedShellConfig });
    });
    await page.route('**/api/workflows', (route) => route.fulfill({
      status: 200, json: [{ workflow_name: 'RuntimeSmoke' }],
    }));
    await page.route('**/api/chats/*/*/start', (route) => {
      starts.push(new URL(route.request().url()).pathname);
      return route.fulfill({ status: 409, json: { detail: 'Admission stopped by browser test' } });
    });
    try {
      await page.goto('/chat?workflow=RuntimeSmoke&mode=workflow&new=1');
      await expect(page.getByRole('status')).toBeVisible();
      expect(starts).toEqual([]);
      releaseShell();
      await expect.poll(() => starts.length).toBeGreaterThan(0);
      expect(starts.every((entry) => entry === `/api/chats/${appConfig.appId}/RuntimeSmoke/start`)).toBe(true);
    } finally {
      releaseShell();
    }
  });

  test('missing app identity stops the shell instead of creating a demo scope', async ({ page }) => {
    await page.route('**/api/shell-config', (route) => route.fulfill({
      status: 200, json: { ...composedShellConfig, appId: null },
    }));
    await page.goto('/apps');
    await expect(page.getByRole('alert')).toHaveText('App configuration could not be loaded.');
  });

  test('landing / login screen matches baseline', async ({ page }) => {
    await page.goto('/');
    await waitForAppShell(page);

    const masks = await dynamicMasks(page);
    await expect(page).toHaveScreenshot('landing.png', { mask: masks });
  });

  test('skip link is visible on keyboard focus', async ({ page }) => {
    // This fixture has no runnable workflows or live backend. A routed socket
    // is defensive only; any attempt still fails the zero-transport assertion.
    let socketAttemptCount = 0;
    await page.routeWebSocket('**/ws/**', socket => {
      socketAttemptCount += 1;
      return socket.close({ code: 1000, reason: 'Offline visual fixture' });
    });
    const [catalogResponse] = await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === '/api/workflows'
        && response.request().method() === 'GET'),
      page.goto('/'),
    ]);
    expect(catalogResponse.status()).toBe(200);
    expect(await catalogResponse.json()).toEqual([]);

    // The bootstrap screen also owns #main-content. Require the routed Ask
    // shell and its stock no-workflow/offline state before keyboard input.
    const askShell = page.locator('.chat-shell-ask:visible');
    await expect(askShell).toHaveCount(1);
    await expect(askShell.getByText('Ask Session', { exact: true })).toBeVisible();
    const composer = askShell.locator('textarea:visible');
    await expect(composer).toHaveCount(1);
    await expect(composer).toBeVisible();
    await expect(composer).toBeEnabled();
    const chatStatus = askShell.getByRole('group', { name: 'Chat status', exact: true });
    await expect(chatStatus).toHaveCount(1);
    await expect(chatStatus.getByRole('status')).toHaveText('Disconnected');
    await expect(chatStatus.getByRole('button', { name: 'Reconnect', exact: true })).toBeVisible();
    expect(socketAttemptCount).toBe(0);

    const skipLink = page.locator('a[href="#main-content"]');
    await expect(skipLink).toHaveCount(1);
    await expect(skipLink).toBeAttached();
    const neutralInitialFocus = await page.evaluate(() => document.activeElement === document.body);
    expect(neutralInitialFocus).toBe(true);
    await page.keyboard.press('Tab');
    await expect(skipLink).toBeVisible();
    await expect(skipLink).toBeFocused();
    await expect(skipLink).toBeInViewport({ ratio: 1 });
    await expect(chatStatus.getByRole('status')).toHaveText('Disconnected');
    expect(socketAttemptCount).toBe(0);
    const masks = await dynamicMasks(page);
    // Retain a focused observational frame even when the full-page comparator's
    // tolerance accepts an unfocused baseline. This is not its comparison actual.
    await page.evaluate(async () => { await document.fonts.ready; });
    const observeFocusedState = async () => ({
      ...await skipLink.evaluate(link => ({
        focused: document.activeElement === link,
        fonts: document.fonts.status,
        rectangle: link.getBoundingClientRect().toJSON(),
        viewport: { width: window.innerWidth, height: window.innerHeight },
      })),
      offlineStatus: await chatStatus.getByRole('status').innerText(),
      socketAttemptCount,
    });
    const observedBefore = await observeFocusedState();
    const observedFrame = await page.screenshot({
      type: 'png', mask: masks, animations: 'disabled', caret: 'hide', scale: 'css', fullPage: false,
    });
    const observedAfter = await observeFocusedState();
    await test.info().attach('focused-skip-link-observed.png', {
      body: observedFrame, contentType: 'image/png',
    });
    await test.info().attach('focused-skip-link-observed-state.json', {
      body: Buffer.from(JSON.stringify({
        qualification: 'Observational focused frame; not comparison actual or approved baseline',
        before: observedBefore, after: observedAfter,
      }, null, 2)),
      contentType: 'application/json',
    });
    for (const state of [observedBefore, observedAfter]) {
      expect(state.focused).toBe(true);
      expect(state.fonts).toBe('loaded');
      expect(state.offlineStatus).toBe('Disconnected');
      expect(state.socketAttemptCount).toBe(0);
    }
    expect(observedAfter.rectangle).toEqual(observedBefore.rectangle);
    expect(observedAfter.viewport).toEqual(observedBefore.viewport);
    await expect(skipLink).toBeFocused();
    await expect(skipLink).toBeInViewport({ ratio: 1 });
    try {
      await expect(page).toHaveScreenshot('skip-link-focused.png', { mask: masks });
    } finally {
      const focusGeometry = await skipLink.evaluate(link => ({
        focused: document.activeElement === link,
        rectangle: link.getBoundingClientRect().toJSON(),
        viewport: { width: window.innerWidth, height: window.innerHeight },
      }));
      await test.info().attach('offline-focused-skip-link-state.json', {
        body: Buffer.from(JSON.stringify({
          project: test.info().project.name,
          emptyWorkflowCatalogObserved: true,
          neutralInitialFocus,
          socketAttemptCount,
          ...focusGeometry,
        }, null, 2)),
        contentType: 'application/json',
      });
      expect(socketAttemptCount).toBe(0);
    }
  });

  test('apps list page matches baseline', async ({ page }) => {
    await page.goto('/apps');
    await waitForAppShell(page);

    const masks = await dynamicMasks(page);
    await expect(page).toHaveScreenshot('apps-list.png', { mask: masks, maxDiffPixelRatio: 0.04 });
  });
});

test.describe('Dark / light theme visual regression', () => {
  test.beforeEach(async ({ page }) => {
    await mockStudioApis(page);
  });

  test('landing in light theme matches baseline', async ({ page }) => {
    await page.goto('/');
    await page.evaluate(() => document.documentElement.classList.remove('dark'));
    await waitForAppShell(page);

    const masks = await dynamicMasks(page);
    await expect(page).toHaveScreenshot('landing-light.png', { mask: masks });
  });

  test('dark landing readiness rejects delayed bootstrap', async ({ page }) => {
    let release;
    const pendingShell = new Promise(resolve => { release = resolve; });
    await page.route('**/api/shell-config', async route => {
      await pendingShell;
      await route.fulfill({ status: 200, json: composedShellConfig });
    });
    try {
      await page.goto('/');
      await page.evaluate(() => document.documentElement.classList.add('dark'));
      await waitForAppShell(page);
      await expect(page.getByRole('status')).toHaveText('Loading app\u2026');
      await expect(waitForDarkLanding(page, { timeout: 250 })).rejects.toThrow();
      release();
      await waitForDarkLanding(page);
    } finally {
      release();
    }
  });

  test('landing in dark theme matches baseline', async ({ page }) => {
    await page.goto('/');
    await page.evaluate(() => document.documentElement.classList.add('dark'));
    await waitForAppShell(page);
    await waitForDarkLanding(page);

    const masks = await dynamicMasks(page);
    await expect(page).toHaveScreenshot('landing-dark.png', { mask: masks });
  });
});
