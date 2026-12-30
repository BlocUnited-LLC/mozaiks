import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';
import YAML from 'yaml';

import { assertEveryControlAnswers, planStateFixtures, PROBE_PATH } from '../live-traversal/plan-journey.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);
const ui = (file) => JSON.stringify(path.join(root, 'chat-ui/src/ui', file));
const templates = path.join(root, 'factory_app/build_context/mozaikspay/templates/ui/pages');
const origin = 'https://shop.example.test';
const probe = await fs.readFile(PROBE_PATH, 'utf8');

const styles = postcss([tailwindcss()]).process(
  (await fs.readFile(path.join(shell, 'styles.css'), 'utf8'))
    + `\n@source "${path.join(root, 'chat-ui/src/ui').replaceAll('\\', '/')}";`,
  { from: path.join(shell, 'styles.css') },
).then((result) => result.css);

const bundle = build({
  stdin: {
    contents: `
      import React from 'react';
      import { createRoot } from 'react-dom/client';
      import { MemoryRouter } from 'react-router-dom';
      import { PricingCatalog } from ${ui('primitives/PricingCatalog.jsx')};
      import { ActionOutcome } from ${ui('primitives/ActionOutcome.jsx')};
      import { CheckoutPanel } from ${ui('primitives/CheckoutPanel.jsx')};
      import { PageRenderer } from ${ui('page-renderer/index.js')};
      const RoutedPage = (props) => React.createElement(MemoryRouter, null, React.createElement(PageRenderer, props));
      const views = { PricingCatalog, ActionOutcome, CheckoutPanel, PageRenderer: RoutedPage };
      let current;
      window.h = React.createElement;
      window.mount = (name, props) => {
        current?.unmount();
        current = createRoot(document.getElementById('root'));
        current.render(React.createElement(views[name], props));
      };
    `,
    resolveDir: shell,
    loader: 'jsx',
  },
  bundle: true,
  write: false,
  format: 'esm',
  jsx: 'automatic',
  loader: { '.js': 'jsx', '.png': 'dataurl', '.svg': 'dataurl' },
  nodePaths: [path.join(shell, 'node_modules')],
  alias: { react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom') },
  define: { 'process.env.NODE_ENV': '"test"', 'import.meta.env': '{}' },
  plugins: [{
    name: 'test-boundaries',
    setup(builder) {
      builder.onResolve({ filter: /(?:adapters\/api\.js|hooks\/useWorkflowStart\.js)$/ }, (args) => ({ path: args.path, namespace: 'boundary' }));
      builder.onLoad({ filter: /.*/, namespace: 'boundary' }, (args) => ({
        contents: args.path.includes('useWorkflowStart')
          ? 'export const useWorkflowStart = () => ({ startWorkflow: async () => {}, error: null });'
          : 'export const authFetch = (url, options = {}) => fetch(url, options);',
      }));
    },
  }],
}).then((result) => result.outputFiles[0].text);

// The real workflow hook (useWorkflowStart) under a real BrowserRouter: only the
// network adapter and the shell context are stand-ins, so the hook's own
// navigation and error handling run as they do in the app.
const realHookBundle = build({
  stdin: {
    contents: `
      import React from 'react';
      import { createRoot } from 'react-dom/client';
      import { BrowserRouter } from 'react-router-dom';
      import { PageRenderer } from ${ui('page-renderer/index.js')};
      let current;
      window.mount = (name, props) => {
        current?.unmount();
        current = createRoot(document.getElementById('root'));
        current.render(React.createElement(BrowserRouter, null, React.createElement(PageRenderer, props)));
      };
    `,
    resolveDir: shell,
    loader: 'jsx',
  },
  bundle: true,
  write: false,
  format: 'esm',
  jsx: 'automatic',
  loader: { '.js': 'jsx', '.png': 'dataurl', '.svg': 'dataurl' },
  nodePaths: [path.join(shell, 'node_modules')],
  alias: { react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom') },
  define: { 'process.env.NODE_ENV': '"test"', 'import.meta.env': '{}' },
  plugins: [{
    name: 'network-and-context-only',
    setup(builder) {
      builder.onResolve({ filter: /(?:adapters\/api(?:\.js)?|context\/ChatUIContext(?:\.jsx?)?)$/ }, (args) => ({ path: args.path, namespace: 'boundary' }));
      builder.onLoad({ filter: /.*/, namespace: 'boundary' }, (args) => ({
        contents: args.path.includes('ChatUIContext')
          ? 'export const useChatUI = () => ({ user: { id: "owner" }, config: { appId: "app-1" }, auth: null });'
          : 'export const authFetch = (url, options = {}) => fetch(url, options);',
      }));
    },
  }],
}).then((result) => result.outputFiles[0].text);

const html = (head = '', script = '/fixture.js') => `<!doctype html><html><head><meta charset="utf-8">
  <link rel="stylesheet" href="/fixture.css">${head}</head>
  <body><main id="root"></main><script type="module" src="${script}"></script></body></html>`;

async function openBrowser(t) {
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  return browser;
}

// Serves the fixture shell; `api(route, url)` answers /api/* and returns true when handled.
async function fixturePage(browser, { width = 1280, height = 900, head = '', api, realHook = false } = {}) {
  const page = await browser.newPage({ viewport: { width, height } });
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.route(`${origin}/**`, async (route) => {
    const url = new URL(route.request().url());
    // Signup is a separate document. Loading the catalog here races the next pricing reset.
    if (url.pathname === '/signup') {
      return route.fulfill({ contentType: 'text/html', body: '<main><h1>Sign up</h1></main>' });
    }
    if (url.pathname === '/fixture.js') return route.fulfill({ contentType: 'text/javascript', body: await bundle });
    if (url.pathname === '/fixture-real.js') return route.fulfill({ contentType: 'text/javascript', body: await realHookBundle });
    if (url.pathname === '/fixture.css') return route.fulfill({ contentType: 'text/css', body: await styles });
    if (url.pathname.startsWith('/api/') && api && await api(route, url)) return undefined;
    return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html(head, realHook ? '/fixture-real.js' : '/fixture.js') });
  });
  await page.route('https://pay.example.test/**', (route) => route.fulfill({ contentType: 'text/html', body: '<h1>Provider page</h1>' }));
  await page.goto(`${origin}/pricing`);
  await page.waitForFunction(() => typeof window.mount === 'function');
  return { page, errors };
}

const PLANS = [
  { plan_id: 'launch', label: 'Launch', price_display: '$29', highlights: ['Hosting'] },
  { plan_id: 'pro', label: 'Pro', price_display: '$79', highlights: ['More AI usage'] },
  { plan_id: 'team', label: 'Team', price_display: '$149' },
  { plan_id: 'scale', label: 'Scale', price_display: '$299' },
  { plan_id: 'current', label: 'Starter', price_display: '$9' },
];

// Every scenario runs in the page so React receives real functions.
async function mountCatalog(page) {
  await page.evaluate((plans) => {
    window.calls = [];
    window.destroyed = 0;
    window.mounted = [];
    const later = (value, ms = 300) => new Promise((resolve) => setTimeout(() => resolve(value), ms));
    let scaleAttempts = 0;
    const checkout = {
      mountCheckout(container, session) {
        window.mounted.push(session.id);
        container.textContent = 'Card form for ' + session.id;
        return { destroy() { window.destroyed += 1; } };
      },
    };
    window.mount('PricingCatalog', {
      id: 'catalog',
      plans,
      add_ons: [{ add_on_id: 'boost', label: 'Listing boost', price_display: '$99' }],
      groups: [
        { group_id: 'apps', label: 'Apps', kind: 'subscription', plan_ids: plans.map((plan) => plan.plan_id) },
        { group_id: 'extras', label: 'Extras', kind: 'add_on', add_on_ids: ['boost'], faq: [{ question: 'Who can buy a boost?', answer: 'Any paid plan.' }] },
      ],
      current_plan_id: 'current',
      pendingLabel: 'Opening…',
      entryLine: { text: 'Start free: explore first.', action: { label: 'Start free', href: '/signup' } },
      strip: ['Cancel anytime', 'Your plan runs to the end of the month you paid for'],
      faq: [{ question: 'Can I change plans?', answer: 'Yes, from billing.' }],
      compare: { rows: [
        { label: 'Your own domain', values: { launch: true, pro: true, team: true, scale: true } },
        { label: 'Team workspace', note: 'Up to 10 seats', values: { scale: 'Included', launch: false } },
      ] },
      onPlanAction(plan) {
        window.calls.push(plan.plan_id);
        if (plan.plan_id === 'launch') {
          return later({ kind: 'panel', title: 'Launch is not on sale yet', message: 'Nothing has been charged.',
            actions: [{ label: 'Sign in to ask about Launch', href: '/login' }] });
        }
        if (plan.plan_id === 'pro') return { kind: 'checkout', title: 'Checkout: Pro', session: { id: 'cs_pro' }, adapter: checkout };
        if (plan.plan_id === 'team') {
          return { kind: 'panel', title: 'Ask about Team',
            content: window.h('label', null, 'Message', window.h('textarea', { name: 'message' })) };
        }
        scaleAttempts += 1;
        return scaleAttempts === 1 ? Promise.reject(new Error('boom')) : later({ kind: 'notice', message: 'Scale is ready.' }, 50);
      },
      onAddOnAction: () => ({ kind: 'notice', message: 'Boosts are bought from your listing.' }),
    });
  }, PLANS);
}

const focusedText = (page) => page.evaluate(() => document.activeElement?.textContent?.trim() || '');
const focusedRole = (page) => page.evaluate(() => document.activeElement?.getAttribute('role') || document.activeElement?.tagName);

test('a plan action answers under the clicked card, focused, for every outcome kind', async (t) => {
  const browser = await openBrowser(t);
  const { page, errors } = await fixturePage(browser);
  await mountCatalog(page);
  const card = (id) => page.locator(`article[data-plan-id="${id}"]`);

  // Pending: a focused, busy status under the card, and a busy button.
  await card('launch').getByRole('button', { name: 'Choose Launch' }).click();
  await expect(card('launch').getByRole('status')).toHaveText('Opening…');
  assert.equal(await card('launch').getByRole('button', { name: 'Choose Launch' }).getAttribute('aria-busy'), 'true');
  assert.equal(await focusedRole(page), 'status');
  // Settled: the panel replaces it inside the same card, heading focused and on screen.
  const panel = card('launch').getByRole('region', { name: 'Launch is not on sale yet' });
  await expect(panel).toBeVisible();
  await expect.poll(() => focusedText(page)).toBe('Launch is not on sale yet');
  await expect(panel.getByRole('link', { name: 'Sign in to ask about Launch' })).toHaveAttribute('href', '/login');
  await page.evaluate(probe);
  assert.equal(await page.evaluate(() => window.__mozaiksControlProbe.onScreen(document.activeElement)), true);

  // A panel with a form field focuses the field.
  await card('team').getByRole('button', { name: 'Choose Team' }).click();
  await expect.poll(() => page.evaluate(() => document.activeElement?.tagName)).toBe('TEXTAREA');
  await expect(panel).toHaveCount(0); // One result at a time.

  // A rejection becomes a focused alert with Retry.
  await card('scale').getByRole('button', { name: 'Choose Scale' }).click();
  await expect(card('scale').getByRole('alert')).toHaveText('Something went wrong. Try again.');
  assert.equal(await focusedRole(page), 'alert');
  await card('scale').getByRole('button', { name: 'Retry' }).click();
  await expect(card('scale').getByRole('status')).toHaveText('Scale is ready.');
  assert.deepEqual(await page.evaluate(() => window.calls), ['launch', 'team', 'scale', 'scale']);

  // Checkout: a dialog whose heading takes focus; the adapter mounts it; Escape destroys it once.
  await card('pro').getByRole('button', { name: 'Choose Pro' }).click();
  const dialog = page.getByRole('dialog', { name: 'Checkout: Pro' });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('Card form for cs_pro');
  await expect.poll(() => focusedText(page)).toBe('Checkout: Pro');
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  assert.deepEqual(await page.evaluate(() => [window.mounted, window.destroyed]), [['cs_pro'], 1]);
  await expect.poll(() => focusedText(page)).toBe('Choose Pro');

  // A disabled card names its reason.
  const current = card('current').getByRole('button', { name: 'Current plan' });
  await expect(current).toBeDisabled();
  await expect(current).toHaveAccessibleDescription('This is your current plan.');

  // Page copy under the cards.
  await expect(page.locator('[data-pricing-entry-line]')).toContainText('Start free: explore first.');
  await expect(page.locator('[data-pricing-strip]')).toHaveText('Cancel anytime · Your plan runs to the end of the month you paid for');
  const table = page.getByRole('table', { name: 'Compare all features' });
  await expect(table.getByRole('row', { name: /Your own domain/ })).toContainText('Included');
  await expect(table.getByRole('rowheader', { name: /Team workspace/ })).toContainText('Up to 10 seats');
  await expect(page.getByText('Can I change plans?')).toBeVisible();

  // Tabs are real tabs; a group's own FAQ replaces the page FAQ on that tab.
  await page.getByRole('tab', { name: 'Extras' }).click();
  await expect(page.getByRole('tab', { name: 'Extras' })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByText('Who can buy a boost?')).toBeVisible();
  await expect(page.getByText('Can I change plans?')).toHaveCount(0);
  await page.getByRole('button', { name: 'View option' }).click();
  await expect(page.getByRole('status')).toHaveText('Boosts are bought from your listing.');
  assert.deepEqual(errors, []);
});

test('every control in the catalog answers, at desktop and phone widths', async (t) => {
  const browser = await openBrowser(t);
  for (const width of [1280, 375]) {
    const { page } = await fixturePage(browser, { width, height: 760 });
    const destinations = [];
    page.on('framenavigated', (frame) => {
      if (frame === page.mainFrame() && frame.url() !== `${origin}/pricing`) destinations.push(frame.url());
    });
    const report = await assertEveryControlAnswers(page, { root: '#root', prepare: mountCatalog });
    const answers = Object.fromEntries(report.answered.map((item) => [item.name, item.answer]));
    assert.equal(answers['Choose Launch'], 'panel', width);
    assert.equal(answers['Choose Pro'], 'dialog', width);
    assert.equal(answers['Choose Team'], 'panel', width);
    assert.equal(answers['Choose Scale'], 'alert', width);
    // The initial Apps tab is reported as null. Keep both same-label answers in traversal order.
    const starts = report.answered.filter(({ name }) => name === 'Start free');
    assert.deepEqual(starts.map(({ tab, answer }) => [tab, answer]), [[null, 'navigation'], ['Extras', 'navigation']], width);
    assert.deepEqual(destinations, [`${origin}/signup`, `${origin}/signup`], width);
    assert.equal(answers.Extras, 'tab', width);
    assert.equal(answers['View option'], 'status', width);
    assert.deepEqual(report.skipped.map(({ name, why }) => ({ name, why })), [{ name: 'Current plan', why: 'disabled: This is your current plan.' }]);
    await page.close();
  }
});

async function mountSecondaryCatalog(page) {
  await page.evaluate((plans) => {
    window.checkouts = 0;
    window.mount('PricingCatalog', {
      plans,
      onPlanAction: (plan) => plan.plan_id === 'pro'
        ? { kind: 'notice', message: 'Pro selected.' }
        : { kind: 'panel', title: 'Launch options', actions: [{
            label: 'Continue',
            onClick: () => new Promise((resolve, reject) => {
              window.fail = () => reject(new Error('private failure'));
              window.finish = () => resolve({
                kind: 'checkout', session: { id: 'test' },
                adapter: { mountCheckout() { window.checkouts += 1; } },
              });
            }),
          }] },
    });
  }, PLANS.slice(0, 2));
}

for (const width of [1280, 390]) {
  test(`secondary action feedback keeps keyboard focus at ${width}px`, async (t) => {
    const browser = await openBrowser(t);
    const { page, errors } = await fixturePage(browser, { width, height: 760 });
    await mountSecondaryCatalog(page);
    const choose = page.getByRole('button', { name: 'Choose Launch' });
    const proceed = page.getByRole('button', { name: 'Continue' });
    const dismiss = page.getByRole('button', { name: 'Dismiss' });
    const status = page.getByRole('status');
    const alert = page.getByRole('alert');
    await choose.press('Enter');
    await expect(page.getByRole('heading', { name: 'Launch options' })).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(proceed).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(status).toHaveText('Working on it…');
    await expect(status).toBeInViewport();
    await expect(proceed).toBeDisabled();
    const pendingFocus = await focusedRole(page);
    await expect(proceed).toHaveAccessibleDescription('Working on it…');
    await page.evaluate(() => window.fail());
    await expect(alert).toHaveText('Something went wrong. Try again.');
    await expect(alert).toBeInViewport();
    assert.deepEqual([pendingFocus, await focusedRole(page)], ['status', 'alert']);
    await expect(proceed).toBeEnabled();
    await expect(proceed).toHaveAccessibleDescription('');

    // Retry, move on deliberately, then dismiss. A late rejection must not steal focus.
    await page.keyboard.press('Shift+Tab');
    await expect(proceed).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(status).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(dismiss).toBeFocused();
    await page.evaluate(() => window.fail());
    await expect(alert).toBeVisible();
    await expect(dismiss).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(choose).toBeFocused();
    assert.deepEqual(errors, []);
  });
}

test('secondary actions answer visibly and cannot reopen a superseded checkout', async (t) => {
  const browser = await openBrowser(t);
  const { page, errors } = await fixturePage(browser);
  await mountSecondaryCatalog(page);
  const launch = page.locator('[data-plan-id="launch"]');
  const start = async () => {
    await launch.getByRole('button', { name: 'Choose Launch' }).click();
    await launch.getByRole('button', { name: 'Continue' }).click();
  };
  for (const transition of ['dismiss', 'switch']) {
    await start();
    if (transition === 'dismiss') await launch.getByRole('button', { name: 'Dismiss' }).click();
    else await page.getByRole('button', { name: 'Choose Pro' }).click();
    await page.evaluate(async () => {
      window.finish();
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    });
    assert.equal(await page.evaluate(() => window.checkouts), 0);
    await expect(page.getByRole('dialog')).toHaveCount(0);
    if (transition === 'switch') {
      await expect(page.getByRole('status')).toHaveText('Pro selected.');
      await expect(page.getByRole('status')).toBeFocused();
    } else {
      await expect(launch.getByRole('button', { name: 'Choose Launch' })).toBeFocused();
    }
  }
  await start();
  await expect(launch.getByRole('status')).toHaveAttribute('aria-busy', 'true');
  await expect(launch.getByRole('button', { name: 'Continue' })).toBeDisabled();
  await page.evaluate(() => window.fail());
  await expect(launch.getByRole('alert')).toHaveText('Something went wrong. Try again.');
  await start();
  await page.evaluate(() => window.finish());
  await expect(page.getByRole('dialog')).toBeVisible();
  assert.equal(await page.evaluate(() => window.checkouts), 1);
  assert.deepEqual(errors, []);
});

test('a refused add-on submit does not announce success or refresh its catalog', async (t) => {
  const browser = await openBrowser(t);
  let reads = 0;
  let writes = 0;
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      if (url.pathname === '/api/modules/extras/catalog') {
        reads += 1;
        await route.fulfill({ json: { add_ons: [{ add_on_id: 'boost', label: 'Boost' }] } });
      } else if (url.pathname === '/api/modules/extras/add') {
        writes += 1;
        await route.fulfill({ json: writes === 1 ? { success: false, error: 'private failure' } : { success: true } });
      } else return false;
      return true;
    },
  });
  await page.evaluate(() => window.mount('PageRenderer', { schema: {
    name: 'Extras', title: 'Extras', layout: 'full-width', sections: [{
      id: 'extras', primitive: 'PricingCatalog', config: {
        api_endpoint: '/api/modules/extras/catalog',
        groups: [{ group_id: 'extras', label: 'Extras', kind: 'add_on' }],
        add_on_action: { label: 'Add boost', action_type: 'submit', href: '/api/modules/extras/add' },
      },
    }],
  } }));
  const add = page.getByRole('button', { name: 'View option' });
  await add.click();
  await expect(page.getByRole('alert')).toHaveText('This action could not be completed. Please try again.');
  await expect(page.getByText('Add boost: done.')).toHaveCount(0);
  assert.equal(reads, 1);
  await add.click();
  await expect(page.getByRole('status')).toHaveText('Add boost: done.');
  assert.deepEqual([reads, writes], [2, 2]);
  assert.deepEqual(errors, []);
});

test('existing callers keep working: a plain handler gets the plan and no slot appears', async (t) => {
  const browser = await openBrowser(t);
  const { page } = await fixturePage(browser);
  await page.evaluate((plans) => {
    window.chosen = [];
    window.mount('PricingCatalog', { plans: plans.slice(0, 2), onPlanAction: (plan) => { window.chosen.push(plan.label); } });
  }, PLANS);
  await page.getByRole('button', { name: 'Choose Pro' }).click();
  assert.deepEqual(await page.evaluate(() => window.chosen), ['Pro']);
  await expect(page.locator('[data-outcome-slot]')).toHaveCount(0);
  await expect(page.getByRole('tab')).toHaveCount(0);
});

test('CheckoutPanel shows a focused alert when the adapter fails, and the default adapter redirects', async (t) => {
  const browser = await openBrowser(t);
  const { page } = await fixturePage(browser);
  await page.evaluate(() => {
    window.attempts = 0;
    window.mount('CheckoutPanel', {
      session: { id: 'cs_1' },
      adapter: { mountCheckout(container) {
        window.attempts += 1;
        if (window.attempts === 1) throw new Error('provider script blocked');
        container.textContent = 'Mounted on retry';
        return { destroy() {} };
      } },
      onClose() {},
    });
  });
  await expect(page.getByRole('alert')).toHaveText('Checkout could not open. Nothing was charged.');
  await expect.poll(() => focusedRole(page)).toBe('alert');
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.getByRole('dialog')).toContainText('Mounted on retry');

  await page.evaluate(() => window.mount('CheckoutPanel', { session: { checkout_url: 'https://pay.example.test/session/1' }, onClose() {} }));
  await page.waitForURL('https://pay.example.test/session/1');
});

test('a result scrolled into view clears a fixed header when --mozaiks-scroll-offset is set', async (t) => {
  const browser = await openBrowser(t);
  const header = `<style>
    header.fixed-bar { position: fixed; top: 0; left: 0; right: 0; height: 65px; background: #fff; z-index: 40; }
    #spacer-top { height: 200px } #spacer-bottom { height: 3000px }
  </style>`;
  for (const [offset, visible] of [['72px', true], [null, false]]) {
    const { page } = await fixturePage(browser, { height: 600, head: header + (offset ? `<style>:root{--mozaiks-scroll-offset:${offset}}</style>` : '') });
    await page.evaluate(() => {
      const bar = document.createElement('header');
      bar.className = 'fixed-bar';
      bar.textContent = 'Shop header';
      document.body.prepend(bar);
      const rootNode = document.getElementById('root');
      rootNode.insertAdjacentHTML('beforebegin', '<div id="spacer-top"></div>');
      rootNode.insertAdjacentHTML('afterend', '<div id="spacer-bottom"></div>');
      window.scrollTo(0, 1500);
      window.mount('ActionOutcome', { outcome: { kind: 'panel', title: 'Launch is not on sale yet', message: 'Nothing has been charged.' } });
    });
    const heading = page.getByRole('heading', { name: 'Launch is not on sale yet' });
    await expect.poll(() => focusedText(page)).toBe('Launch is not on sale yet');
    await page.evaluate(probe);
    const box = await heading.boundingBox();
    const shown = await page.evaluate(() => window.__mozaiksControlProbe.onScreen(document.activeElement));
    assert.equal(shown, visible, `offset ${offset}: heading top at ${box.y}`);
    if (visible) assert.ok(box.y >= 65, `heading starts below the 65 px header (top ${box.y})`);
    await page.close();
  }
});

async function templatePage(name) {
  return YAML.parse(await fs.readFile(path.join(templates, `${name}.yaml`), 'utf8'));
}

const CATALOG = {
  success: true,
  revision: 3,
  default_plan_id: 'free',
  plans: [
    { plan_id: 'free', label: 'Free', description: 'Explore the app.' },
    { plan_id: 'pro', label: 'Pro', price_display: 'USD 19.00/month', price: { amount_cents: 1900, currency: 'usd', interval: 'month' } },
  ],
  pricing_catalog: {},
};

const CHECKOUT_RESPONSES = {
  sign_in: { status: 401, json: { detail: 'Sign in' } },
  closed: { status: 200, json: { success: false, error_code: 'PLAN_UNAVAILABLE' } },
  opened: { status: 200, json: { success: true, checkout_url: 'https://pay.example.test/session/pro' } },
  error: { status: 503, json: { detail: 'unavailable' } },
};

test('pending activation explains why the same offer cannot be bought again', async (t) => {
  const browser = await openBrowser(t);
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      if (url.pathname !== '/api/modules/billing_portal/list_plans') return false;
      const plans = CATALOG.plans.map(plan => plan.plan_id === 'pro'
        ? { ...plan, disabled: true, disabled_reason: 'Your plan is being activated.' } : plan);
      await route.fulfill({ json: { ...CATALOG, plans, current_plan_id: 'pro' } });
      return true;
    },
  });
  await page.evaluate(schema => window.mount('PageRenderer', { schema }), await templatePage('pricing'));
  const pro = page.locator('article[data-plan-id="pro"]');
  await expect(pro.getByText('Current', { exact: true })).toBeVisible();
  await expect(pro.getByRole('button')).toBeDisabled();
  await expect(pro.getByRole('button')).toHaveAccessibleDescription('Your plan is being activated.');
  assert.deepEqual(errors, []);
});

test('the MozaiksPay pricing page starts checkout through the billing adapter in every sale state', async (t) => {
  const browser = await openBrowser(t);
  const schema = await templatePage('pricing');
  const fixtures = planStateFixtures(CATALOG).filter((fixture) => fixture.checkout.result !== 'dry_run');
  for (const fixture of fixtures) {
    const requests = [];
    const { page, errors } = await fixturePage(browser, {
      api: async (route, url) => {
        if (url.pathname === '/api/modules/billing_portal/list_plans') {
          await route.fulfill({ json: fixture.signed_in ? { ...CATALOG, current_plan_id: 'free' } : CATALOG });
          return true;
        }
        if (url.pathname === '/api/modules/billing_portal/start_subscription_checkout') {
          requests.push(route.request().postDataJSON());
          const reply = CHECKOUT_RESPONSES[fixture.checkout.result];
          await route.fulfill({ status: reply.status, json: reply.json });
          return true;
        }
        return false;
      },
    });
    const mount = (target) => target.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), schema);
    await mount(page);
    const pro = page.locator('article[data-plan-id="pro"]');
    await pro.getByRole('button', { name: 'Choose Pro' }).click();
    if (fixture.id === 'sales_open') {
      await page.waitForURL('https://pay.example.test/session/pro');
    } else {
      const expected = {
        signed_out: ['region', 'Sign in to choose Pro'],
        sales_closed: ['region', 'Pro is not on sale yet'],
        error: ['alert', 'Checkout could not start. Nothing was charged.'],
      }[fixture.id];
      assert.equal(fixture.expect.role, expected[0], fixture.id);
      const answer = expected[0] === 'region'
        ? pro.getByRole('region', { name: expected[1] })
        : pro.getByRole('alert');
      await expect(answer).toBeVisible();
      await expect(answer).toContainText(expected[1]);
      assert.equal(await page.evaluate(() => !!document.activeElement.closest('[data-action-outcome]')), true, fixture.id);
      // Every control on the pricing page answers in this state.
      await assertEveryControlAnswers(page, { root: '#root', prepare: mount });
    }
    assert.deepEqual(requests[0], {
      plan_id: 'pro', revision: 3,
      success_url: `${origin}/billing`, cancel_url: `${origin}/pricing`,
    }, fixture.id);
    if (fixture.signed_in && fixture.id !== 'sales_open') {
      await expect(page.locator('article[data-plan-id="free"]').getByRole('button')).toHaveAccessibleDescription('This is your current plan.');
    }
    assert.deepEqual(errors, [], fixture.id);
    await page.close();
  }
});

test('the MozaiksPay billing page opens payments through the adapter and answers a failure', async (t) => {
  const browser = await openBrowser(t);
  const schema = await templatePage('billing');
  let portalUp = false;
  const portalRequests = [];
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      const action = url.pathname.replace('/api/modules/billing_portal/', '');
      if (action === 'get_subscription_status') {
        await route.fulfill({ json: { success: true, plan_name: 'Pro', status: 'active' } });
      } else if (action === 'list_plans') {
        await route.fulfill({ json: CATALOG });
      } else if (action === 'review_subscription_change') {
        await route.fulfill({ json: { success: true, reviews: [] } });
      } else if (action === 'open_billing_portal') {
        portalRequests.push(route.request().postDataJSON());
        await route.fulfill(portalUp
          ? { json: { success: true, portal_url: 'https://pay.example.test/portal' } }
          : { status: 500, json: { detail: 'down' } });
      } else {
        return false;
      }
      return true;
    },
  });
  const mount = (target) => target.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), schema);
  await mount(page);
  await page.getByRole('button', { name: 'Manage Billing' }).click();
  await expect(page.getByRole('alert')).toHaveText('Could not open payments. Nothing changed.');
  assert.equal(await focusedRole(page), 'alert');
  await assertEveryControlAnswers(page, { root: '#root', prepare: mount });
  assert.deepEqual(portalRequests.at(-1), { return_url: `${origin}/pricing` });

  portalUp = true;
  await mount(page);
  await page.getByRole('button', { name: 'Manage Billing' }).click();
  await page.waitForURL('https://pay.example.test/portal');
  assert.deepEqual(errors, []);
});

test('tab copy and show_plans follow the one rule: empty plan_ids is every plan, show_plans false is none', async (t) => {
  const browser = await openBrowser(t);
  const { page } = await fixturePage(browser);
  await page.evaluate((plans) => {
    window.mount('PricingCatalog', {
      plans: plans.slice(0, 2),
      faq: [{ question: 'Page question?', answer: 'Page answer.' }],
      groups: [
        // No plan_ids: every plan, with this tab's own FAQ.
        { group_id: 'apps', label: 'Apps', faq: [{ question: 'Apps question?', answer: 'Apps answer.' }] },
        // A service tab that says it shows no plans, with its own copy.
        { group_id: 'ai', label: 'AI', kind: 'service', show_plans: false,
          entry_line: { text: 'Every plan includes AI usage.', action: { label: 'See billing', href: '/billing' } },
          strip: ['Extra AI usage is bought at the meter'],
          compare: { rows: [{ label: 'AI usage', values: { launch: '500K', pro: '2M' } }] } },
      ],
      onPlanAction: () => ({ kind: 'notice', message: 'Chosen.' }),
    });
  }, PLANS);
  await expect(page.locator('article[data-plan-id]')).toHaveCount(2);
  await expect(page.getByText('Apps question?')).toBeVisible();
  await expect(page.getByText('Page question?')).toHaveCount(0);
  await page.getByRole('tab', { name: 'AI' }).click();
  await expect(page.locator('article[data-plan-id]')).toHaveCount(0);
  await expect(page.locator('[data-pricing-entry-line]')).toContainText('Every plan includes AI usage.');
  await expect(page.getByRole('link', { name: 'See billing' })).toHaveAttribute('href', '/billing');
  await expect(page.locator('[data-pricing-strip]')).toHaveText('Extra AI usage is bought at the meter');
  await expect(page.getByText('Page question?')).toBeVisible();
  // No plan cards on this tab means no compare columns either.
  await expect(page.getByRole('table')).toHaveCount(0);
});

test('an ActionButton and a Form that target checkout go through the billing adapter and answer', async (t) => {
  const browser = await openBrowser(t);
  const requests = [];
  let reply = { json: { success: false, error_code: 'PLAN_UNAVAILABLE' } };
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      if (url.pathname !== '/api/modules/billing_portal/start_subscription_checkout') return false;
      requests.push(route.request().postDataJSON());
      await route.fulfill(reply);
      return true;
    },
  });
  const checkout = '/api/modules/billing_portal/start_subscription_checkout';
  const schema = { name: 'Upgrade', title: 'Upgrade', layout: 'full-width', sections: [
    { id: 'quick', primitive: 'ActionButton', config: { actions: [
      // The control's own catalog revision wins; this page has no section data.
      { label: 'Upgrade to Pro', action_type: 'submit', href: checkout, payload: { plan_id: 'pro', revision: 7 } },
    ] } },
    { id: 'chooser', primitive: 'Form', config: {
      fields: [{ name: 'plan_id', label: 'Plan', type: 'select', default_value: 'team', options: [
        { value: 'team', label: 'Team' }, { value: 'pro', label: 'Pro' },
      ] }],
      submit_label: 'Start checkout',
      submit_action: { label: 'Start checkout', action_type: 'submit', href: checkout },
    } },
  ] };
  const mount = (target) => target.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), schema);
  await mount(page);

  await page.getByRole('button', { name: 'Upgrade to Pro' }).click();
  const quick = page.getByRole('region', { name: 'pro is not on sale yet' });
  await expect(quick).toBeVisible();
  await expect.poll(() => focusedText(page)).toBe('pro is not on sale yet');

  await page.getByRole('button', { name: 'Start checkout' }).click();
  await expect(page.getByRole('region', { name: 'team is not on sale yet' })).toBeVisible();
  await expect.poll(() => focusedText(page)).toBe('team is not on sale yet');

  // One adapter request per click, carrying the return URLs only the adapter adds.
  const urls = { success_url: `${origin}/billing`, cancel_url: `${origin}/pricing` };
  assert.deepEqual(requests, [{ plan_id: 'pro', revision: 7, ...urls }, { plan_id: 'team', ...urls }]);

  // Every control on the page answers, and an open sale redirects through the checkout dialog.
  await assertEveryControlAnswers(page, { root: '#root', prepare: mount });
  reply = { json: { success: true, checkout_url: 'https://pay.example.test/session/pro' } };
  await mount(page);
  await page.getByRole('button', { name: 'Upgrade to Pro' }).click();
  await page.waitForURL('https://pay.example.test/session/pro');
  assert.deepEqual(errors, []);
});

test('a Modal footer checkout keeps the dialog open and shows the refusal or opens checkout', async (t) => {
  const browser = await openBrowser(t);
  const requests = [];
  let reply = { json: { success: false, error_code: 'PLAN_UNAVAILABLE' } };
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      if (url.pathname !== '/api/modules/billing_portal/start_subscription_checkout') return false;
      requests.push(route.request().postDataJSON());
      await route.fulfill(reply);
      return true;
    },
  });
  const schema = { name: 'Plans', title: 'Plans', layout: 'full-width', sections: [
    { id: 'header', primitive: 'PageHeader', config: { title: 'Plans', actions: [
      { id: 'open', label: 'Upgrade', action_type: 'event', event_type: 'ui.modal.open', payload: { modal_id: 'buy' } },
    ] } },
    { id: 'buy', primitive: 'Modal', config: { title: 'Upgrade to Pro', actions: [
      { id: 'buy-pro', label: 'Buy Pro', action_type: 'submit',
        href: '/api/modules/billing_portal/start_subscription_checkout', payload: { plan_id: 'pro', revision: 7 } },
    ] } },
  ] };
  const mount = (target) => target.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), schema);
  await mount(page);

  await page.getByRole('button', { name: 'Upgrade' }).click();
  const dialog = page.getByRole('dialog', { name: 'Upgrade to Pro' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: 'Buy Pro' }).click();
  // The refusal shows inside the still-open dialog, focused.
  await expect(dialog.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  await expect.poll(() => focusedText(page)).toBe('pro is not on sale yet');
  await expect(dialog).toBeVisible();

  // An open sale opens the checkout panel over the dialog and redirects.
  reply = { json: { success: true, checkout_url: 'https://pay.example.test/session/pro' } };
  await dialog.getByRole('button', { name: 'Buy Pro' }).click();
  await page.waitForURL('https://pay.example.test/session/pro');
  const urls = { success_url: `${origin}/billing`, cancel_url: `${origin}/pricing` };
  assert.deepEqual(requests, [{ plan_id: 'pro', revision: 7, ...urls }, { plan_id: 'pro', revision: 7, ...urls }]);
  assert.deepEqual(errors, []);
});

const CHECKOUT_PATH = '/api/modules/billing_portal/start_subscription_checkout';

// Holds each checkout request until the test releases it, per plan.
function heldCheckouts() {
  const held = {};
  const hold = (planId) => {
    let release;
    let arrived;
    held[planId] = {
      released: new Promise((resolve) => { release = resolve; }),
      started: new Promise((resolve) => { arrived = resolve; }),
    };
    Object.assign(held[planId], { release: (reply) => release(reply), arrived: () => arrived() });
    return held[planId];
  };
  const api = async (route, url) => {
    if (url.pathname !== CHECKOUT_PATH) return false;
    const planId = route.request().postDataJSON().plan_id;
    const entry = held[planId];
    let reply = { json: { success: false, error_code: 'PLAN_UNAVAILABLE' } };
    if (entry) {
      entry.arrived();
      reply = await entry.released;
    }
    try {
      await route.fulfill(reply);
    } catch {
      // The page aborted this request; nothing is left to answer.
    }
    return true;
  };
  return { hold, api };
}

test('closing and reopening a modal drops a checkout that resolves late', async (t) => {
  const browser = await openBrowser(t);
  const checkouts = heldCheckouts();
  const pro = checkouts.hold('pro');
  const { page, errors } = await fixturePage(browser, { api: checkouts.api });
  const schema = { name: 'Plans', title: 'Plans', layout: 'full-width', sections: [
    { id: 'header', primitive: 'PageHeader', config: { title: 'Plans', actions: [
      { id: 'open', label: 'Upgrade', action_type: 'event', event_type: 'ui.modal.open', payload: { modal_id: 'buy' } },
    ] } },
    { id: 'buy', primitive: 'Modal', config: { title: 'Upgrade to Pro', actions: [
      { id: 'buy-pro', label: 'Buy Pro', action_type: 'submit', href: CHECKOUT_PATH, payload: { plan_id: 'pro' } },
    ] } },
  ] };
  await page.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), schema);
  const dialog = page.getByRole('dialog', { name: 'Upgrade to Pro' });

  await page.getByRole('button', { name: 'Upgrade' }).click();
  const aborted = page.waitForEvent('requestfailed', (request) => request.url().endsWith(CHECKOUT_PATH));
  await dialog.getByRole('button', { name: 'Buy Pro' }).click();
  await pro.started;
  await expect(dialog.getByRole('status')).toHaveText('Opening checkout…');
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await aborted; // Closing the modal aborted the adapter call.
  await page.getByRole('button', { name: 'Upgrade' }).click();
  await expect(dialog).toBeVisible();

  // The original request now "succeeds": nothing may reach the reopened modal.
  pro.release({ json: { success: true, checkout_url: 'https://pay.example.test/session/late' } });
  await page.waitForTimeout(800);
  assert.equal(page.url(), `${origin}/pricing`);
  await expect(page.getByRole('dialog', { name: /Checkout/ })).toHaveCount(0);
  await expect(dialog.getByRole('status')).toHaveCount(0);
  await expect(dialog.getByRole('region')).toHaveCount(0);
  assert.deepEqual(errors, []);
});

test('a stale result never replaces a newer one: two rapid clicks, the first resolves last', async (t) => {
  const browser = await openBrowser(t);
  const checkouts = heldCheckouts();
  const pro = checkouts.hold('pro');
  const { page, errors } = await fixturePage(browser, { api: checkouts.api });
  const schema = { name: 'Upgrade', title: 'Upgrade', layout: 'full-width', sections: [
    { id: 'quick', primitive: 'ActionButton', config: { actions: [
      { label: 'Upgrade to Pro', action_type: 'submit', href: CHECKOUT_PATH, payload: { plan_id: 'pro' } },
      { label: 'Upgrade to Team', action_type: 'submit', href: CHECKOUT_PATH, payload: { plan_id: 'team' } },
    ] } },
  ] };
  await page.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), schema);

  const aborted = page.waitForEvent('requestfailed', (request) => request.url().endsWith(CHECKOUT_PATH));
  await page.getByRole('button', { name: 'Upgrade to Pro' }).click();
  await pro.started;
  await page.getByRole('button', { name: 'Upgrade to Team' }).click();
  await expect(page.getByRole('region', { name: 'team is not on sale yet' })).toBeVisible();
  await aborted; // The newer click aborted the older adapter call.

  pro.release({ json: { success: false, error_code: 'PLAN_UNAVAILABLE' } });
  await page.waitForTimeout(800);
  await expect(page.getByRole('region', { name: 'team is not on sale yet' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'pro is not on sale yet' })).toHaveCount(0);
  await expect.poll(() => focusedText(page)).toBe('team is not on sale yet');
  assert.deepEqual(errors, []);
});

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

// A modal with an ordinary Save beside Buy Pro; an optional data-bound section first.
function saveAndBuySchema(extraSections = []) {
  return { name: 'Plans', title: 'Plans', layout: 'full-width', sections: [
    ...extraSections,
    { id: 'header', primitive: 'PageHeader', config: { title: 'Plans', actions: [
      { id: 'open', label: 'Upgrade', action_type: 'event', event_type: 'ui.modal.open', payload: { modal_id: 'buy' } },
    ] } },
    { id: 'buy', primitive: 'Modal', config: { title: 'Upgrade to Pro', actions: [
      { id: 'save', label: 'Save', action_type: 'submit', href: '/api/modules/records/save', payload: { note: 'kept' } },
      { id: 'buy-pro', label: 'Buy Pro', action_type: 'submit', href: CHECKOUT_PATH, payload: { plan_id: 'pro' } },
    ] } },
  ] };
}

test('a stale Save success does not close the modal or abort the newer checkout', async (t) => {
  const browser = await openBrowser(t);
  const save = deferred();
  const saveStarted = deferred();
  const checkout = deferred();
  const checkoutStarted = deferred();
  let checkoutAnswered = false;
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      if (url.pathname === '/api/modules/records/save') {
        saveStarted.resolve();
        await save.promise;
        await route.fulfill({ json: { success: true } });
        return true;
      }
      if (url.pathname === CHECKOUT_PATH) {
        checkoutStarted.resolve();
        await route.fulfill(await checkout.promise);
        checkoutAnswered = true;
        return true;
      }
      return false;
    },
  });
  await page.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), saveAndBuySchema());
  const dialog = page.getByRole('dialog', { name: 'Upgrade to Pro' });
  await page.getByRole('button', { name: 'Upgrade' }).click();
  await dialog.getByRole('button', { name: 'Save' }).click();
  await saveStarted.promise;
  await dialog.getByRole('button', { name: 'Buy Pro' }).click();
  await checkoutStarted.promise;

  // The older Save succeeds first: it must not close the dialog or abort checkout.
  save.resolve();
  await page.waitForTimeout(600);
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('status')).toHaveText('Opening checkout…');

  checkout.resolve({ json: { success: false, error_code: 'PLAN_UNAVAILABLE' } });
  await expect(dialog.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  await expect.poll(() => focusedText(page)).toBe('pro is not on sale yet');
  assert.equal(checkoutAnswered, true, 'the newer checkout request was answered, not aborted');
  assert.deepEqual(errors, []);
});

test('a Save that finishes its refetch after a newer action does not close the modal', async (t) => {
  const browser = await openBrowser(t);
  let summaryCalls = 0;
  const refetch = deferred();
  const refetchStarted = deferred();
  const { page, errors } = await fixturePage(browser, {
    api: async (route, url) => {
      if (url.pathname === '/api/modules/records/summary') {
        summaryCalls += 1;
        if (summaryCalls > 1) {
          refetchStarted.resolve();
          await refetch.promise;
        }
        await route.fulfill({ json: { total: summaryCalls } });
        return true;
      }
      if (url.pathname === '/api/modules/records/save') {
        await route.fulfill({ json: { success: true } });
        return true;
      }
      if (url.pathname === CHECKOUT_PATH) {
        await route.fulfill({ json: { success: false, error_code: 'PLAN_UNAVAILABLE' } });
        return true;
      }
      return false;
    },
  });
  const summary = { id: 'summary', primitive: 'SummaryStrip', config: {
    api_endpoint: '/api/modules/records/summary', items: [{ label: 'Records', value_key: 'total' }],
  } };
  await page.evaluate((pageSchema) => window.mount('PageRenderer', { schema: pageSchema }), saveAndBuySchema([summary]));
  await expect(page.getByText('1', { exact: true })).toBeVisible();
  const dialog = page.getByRole('dialog', { name: 'Upgrade to Pro' });
  await page.getByRole('button', { name: 'Upgrade' }).click();

  // Save succeeds and starts its refetch; Buy Pro answers while that refetch is pending.
  await dialog.getByRole('button', { name: 'Save' }).click();
  await refetchStarted.promise;
  await dialog.getByRole('button', { name: 'Buy Pro' }).click();
  await expect(dialog.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();

  refetch.resolve();
  await expect(page.getByText('2', { exact: true })).toBeVisible();
  await page.waitForTimeout(600);
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  assert.deepEqual(errors, []);
});

// A workflow start beside Buy Pro, run through the real useWorkflowStart hook.
const WORKFLOW_AND_BUY = { name: 'Plans', title: 'Plans', layout: 'full-width', sections: [
  { id: 'quick', primitive: 'ActionButton', config: { actions: [
    { label: 'Start analysis', action_type: 'workflow', workflow_id: 'Analyzer' },
    { label: 'Buy Pro', action_type: 'submit', href: CHECKOUT_PATH, payload: { plan_id: 'pro' } },
  ] } },
] };

async function workflowPage(t, triggerReply) {
  const browser = await openBrowser(t);
  const trigger = deferred();
  const triggerStarted = deferred();
  let holdTrigger = false;
  const logs = [];
  const fixture = await fixturePage(browser, {
    realHook: true,
    api: async (route, url) => {
      if (url.pathname === '/api/workflows/trigger') {
        // Only a held (stale-phase) request signals; the control request answers at once.
        if (holdTrigger) triggerStarted.resolve();
        const reply = holdTrigger ? await trigger.promise : triggerReply;
        try {
          await route.fulfill(reply);
        } catch {
          // The page aborted this request; nothing is left to answer.
        }
        return true;
      }
      if (url.pathname === CHECKOUT_PATH) {
        await route.fulfill({ json: { success: false, error_code: 'PLAN_UNAVAILABLE' } });
        return true;
      }
      return false;
    },
  });
  fixture.page.on('console', (message) => logs.push(message.text()));
  const mount = () => fixture.page.evaluate((schema) => window.mount('PageRenderer', { schema }), WORKFLOW_AND_BUY);
  await mount();
  return { ...fixture, trigger, triggerStarted, logs, mount, hold: () => { holdTrigger = true; } };
}

test('real workflow hook: a stale workflow success never navigates over a newer checkout answer', async (t) => {
  const success = { json: { chat_id: 'chat-1', workflow_id: 'Analyzer' } };
  const { page, errors, trigger, triggerStarted, mount, hold } = await workflowPage(t, success);

  // Control: a current workflow start navigates to its chat through the real hook.
  await page.getByRole('button', { name: 'Start analysis' }).click();
  await page.waitForURL(/\/chat\?mode=workflow&workflow=Analyzer&chat_id=chat-1/);
  await page.goto(`${origin}/pricing`);
  await page.waitForFunction(() => typeof window.mount === 'function');
  await mount();

  // Stale: the start is superseded by Buy Pro, then "succeeds".
  hold();
  const aborted = page.waitForEvent('requestfailed', (request) => request.url().endsWith('/api/workflows/trigger'));
  await page.getByRole('button', { name: 'Start analysis' }).click();
  await triggerStarted.promise;
  await page.getByRole('button', { name: 'Buy Pro' }).click();
  await expect(page.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  await aborted;
  trigger.resolve(success);
  await page.waitForTimeout(800);
  assert.equal(new URL(page.url()).pathname, '/pricing');
  await expect(page.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  assert.deepEqual(errors, []);
});

test('real workflow hook: a stale workflow failure is neither shown nor logged', async (t) => {
  const failure = { status: 500, json: { detail: 'Analyzer could not start' } };
  const { page, errors, trigger, triggerStarted, logs, mount, hold } = await workflowPage(t, failure);

  // Control: a current failure is shown and logged by the real hook.
  await page.getByRole('button', { name: 'Start analysis' }).click();
  await expect(page.getByRole('alert')).toHaveText('Analyzer could not start');
  assert.ok(logs.some((line) => line.includes('[useWorkflowStart] trigger failed')));
  await page.getByRole('button', { name: 'Dismiss' }).click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await page.getByRole('button', { name: 'Buy Pro' }).click();
  await expect(page.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  await page.getByRole('button', { name: 'Dismiss' }).click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await page.reload();
  await page.waitForFunction(() => typeof window.mount === 'function');
  await mount();
  logs.length = 0;

  // Stale: the start is superseded by Buy Pro, then fails.
  hold();
  await page.getByRole('button', { name: 'Start analysis' }).click();
  await triggerStarted.promise;
  await page.getByRole('button', { name: 'Buy Pro' }).click();
  await expect(page.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  trigger.resolve(failure);
  await page.waitForTimeout(800);
  await expect(page.getByText('Analyzer could not start')).toHaveCount(0);
  await expect(page.getByRole('alert')).toHaveCount(0);
  assert.deepEqual(logs.filter((line) => line.includes('useWorkflowStart') || line.includes('Failed to execute page action')), []);
  await expect(page.getByRole('region', { name: 'pro is not on sale yet' })).toBeVisible();
  assert.deepEqual(errors, []);
});
