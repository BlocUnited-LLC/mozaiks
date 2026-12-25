import assert from 'node:assert/strict';
import path from 'node:path';
import { createRequire } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

import { assertEveryControlAnswers } from '../live-traversal/plan-journey.js';

const require = createRequire(import.meta.url);
const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const component = path.join(shell, '../chat-ui/src/components/profile/SubscriptionProfileTab.jsx');
const origin = 'https://customer.example.test';
const profileUrl = `${origin}/me?tab=billing`;
const portalUrl = 'https://billing.example.test/session/customer-test';
const PACK_TAB = { module_id: 'billing_portal', visibility: 'owner_only' };

const bundle = build({
  stdin: {
    contents: `
      import React from 'react';
      import { createRoot } from 'react-dom/client';
      import { BrowserRouter } from 'react-router-dom';
      import SubscriptionProfileTab from ${JSON.stringify(component)};
      let root;
      window.mount = (props) => {
        root?.unmount();
        root = createRoot(document.getElementById('root'));
        root.render(<BrowserRouter><SubscriptionProfileTab {...props} /></BrowserRouter>);
      };
      window.leaveProfile = () => root.unmount();
    `,
    resolveDir: shell,
    loader: 'jsx',
  },
  bundle: true,
  format: 'esm',
  jsx: 'automatic',
  loader: { '.js': 'jsx', '.png': 'dataurl' },
  nodePaths: [path.join(shell, 'node_modules')],
  define: { 'process.env.NODE_ENV': '"production"', 'import.meta.env': '{}' },
  write: false,
  plugins: [{
    name: 'customer-auth-fixture',
    setup(builder) {
      builder.onResolve({ filter: /^(?:react|react-dom|react-router|react-router-dom)(?:\/.*)?$/ }, ({ path: name }) => ({
        path: require.resolve(name),
      }));
      builder.onResolve({ filter: /(?:context\/ChatUIContext|adapters\/api\.js)$/ }, (args) => ({ path: args.path, namespace: 'fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, (args) => ({
        contents: args.path.includes('ChatUIContext')
          ? 'const auth = { getAccessToken: () => "customer-token" }; export const useChatUI = () => ({ auth });'
          : 'export const authFetch = (url, options = {}) => fetch(url, { ...options, headers: { ...options.headers, Authorization: "Bearer customer-token" } });',
      }));
    },
  }],
}).then((result) => result.outputFiles[0].text);

const PERIOD_END = '2027-01-31T12:00:00Z';
const PRO = {
  success: true, on_free_plan: false, plan_id: 'pro', name: 'Pro', price_display: 'USD 19.00/month',
  status: 'active', current_period_end: PERIOD_END, cancel_at_period_end: false, scheduled_change: null,
  allowances: [{ wallet_id: 'ai_tokens', label: 'AI usage', unit: 'tokens', amount: 500000, cadence: 'monthly', used: 310000, period_end: PERIOD_END }],
};
const STATES = {
  free: { ...PRO, on_free_plan: true, plan_id: 'free', name: 'Free', price_display: null, status: 'free', allowances: [], current_period_end: null },
  active: PRO,
  unknown_renewal: { ...PRO, cancel_at_period_end: null },
  cancelling: { ...PRO, cancel_at_period_end: true },
  past_due: { ...PRO, status: 'past_due' },
  scheduled: { ...PRO, scheduled_change: { plan_id: 'starter', name: 'Starter', effective_at: PERIOD_END } },
};

async function openProfile(t, { portal = () => ({ status: 500, json: {} }), subscription = () => ({ json: PRO }), wallets } = {}) {
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 900, height: 900 } });
  const requests = [];
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.route(`${origin}/**`, async (route) => {
    const request = route.request();
    const endpoint = new URL(request.url()).pathname;
    if (endpoint === '/fixture.js') return route.fulfill({ contentType: 'text/javascript', body: await bundle });
    if (endpoint === '/api/me/tokens') {
      return route.fulfill({ json: { wallets: wallets ?? [{ wallet_id: 'ai_tokens', label: 'AI usage', unit: 'tokens', balance: { balance: 190000 }, plan_allowances: [{ amount: 500000 }] }] } });
    }
    if (endpoint.startsWith('/api/modules/billing_portal/')) {
      const action = endpoint.split('/').pop();
      requests.push({ action, authorization: request.headers().authorization, body: request.postDataJSON() });
      const reply = action === 'open_billing_portal' ? await portal() : subscription();
      return route.fulfill({ status: reply.status ?? 200, json: reply.json });
    }
    return route.fulfill({ contentType: 'text/html; charset=utf-8', body: '<!doctype html><meta charset="utf-8"><main id="root"></main><script type="module" src="/fixture.js"></script>' });
  });
  await page.route(portalUrl, (route) => route.fulfill({ body: 'Customer payment portal' }));
  await page.goto(profileUrl);
  await page.waitForFunction(() => typeof window.mount === 'function');
  return { page, requests, errors };
}

const mountWith = (props) => (page) => page.evaluate((value) => window.mount(value), props);

test('the profile shows the plan, its status and included usage in every subscription state', async (t) => {
  const { page, requests, errors } = await openProfile(t);
  const plan = page.getByRole('region', { name: 'Your plan' });
  const expected = {
    free: [/You.re on Free\./, null],
    active: [/Pro\s*USD 19\.00\/month/, 'Active. Renews on January 31, 2027.'],
    unknown_renewal: [/Pro/, 'Active. Paid through January 31, 2027.'],
    cancelling: [/Pro/, 'Cancels on January 31, 2027.'],
    past_due: [/Pro/, 'Payment is past due. Update your payment method to keep this plan.'],
    scheduled: [/Pro/, 'Active. Changes to Starter on January 31, 2027.'],
  };
  for (const [state, [headline, statusLine]] of Object.entries(expected)) {
    await mountWith({ tab: PACK_TAB, data: STATES[state] })(page);
    await expect(plan).toContainText(headline);
    if (statusLine) await expect(plan.getByText(statusLine)).toBeVisible();
    const free = state === 'free';
    await expect(plan.getByRole('link', { name: free ? 'See plans' : 'Change plan' })).toHaveAttribute('href', '/pricing');
    await expect(plan.getByRole('button', { name: 'Manage payments' })).toHaveCount(free ? 0 : 1);
    await expect(plan.getByRole('button', { name: 'Cancel plan' }))
      .toHaveCount(['active', 'unknown_renewal', 'scheduled'].includes(state) ? 1 : 0);
    if (!free) {
      const meter = plan.getByRole('meter', { name: "62% of this month's AI usage" });
      await expect(meter).toHaveAttribute('aria-valuenow', '62');
      await expect(plan.getByText('Resets on January 31, 2027')).toBeVisible();
      await expect(plan).toContainText('500,000 tokens a month · AI usage');
    }
  }
  // Wallet usage from /api/me/tokens still shows below the plan.
  await expect(page.getByText('190,000 of 500,000 tokens left · 62% used')).toBeVisible();
  // Hydrated data is used as-is: no extra plan request.
  assert.deepEqual(requests, []);
  assert.deepEqual(errors, []);
});

test('a failed plan load says so with Retry, then focuses the loaded plan', async (t) => {
  let up = false;
  const { page, requests } = await openProfile(t, { subscription: () => (up ? { json: PRO } : { status: 500, json: {} }) });
  await mountWith({ tab: PACK_TAB, data: null })(page);
  await expect(page.getByRole('alert')).toHaveText('Could not load your plan. Nothing changed.');
  await expect(page.getByText("You're on Free.")).toHaveCount(0);
  up = true;
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.getByRole('region', { name: 'Your plan' })).toContainText('Pro');
  await expect.poll(() => page.evaluate(() => document.activeElement?.textContent)).toBe('Your plan');
  assert.deepEqual(requests.map((item) => [item.action, item.authorization, item.body]), [
    ['get_my_subscription', 'Bearer customer-token', {}],
    ['get_my_subscription', 'Bearer customer-token', {}],
  ]);
});

test('payments and cancel answer visibly: a focused error with Retry, then the portal', async (t) => {
  let portalUp = false;
  const { page, requests } = await openProfile(t, {
    portal: () => (portalUp ? { json: { success: true, portal_url: portalUrl } } : { status: 500, json: {} }),
  });
  const mount = mountWith({ tab: PACK_TAB, data: STATES.active });
  await mount(page);
  const plan = page.getByRole('region', { name: 'Your plan' });
  await plan.getByRole('button', { name: 'Manage payments' }).click();
  await expect(plan.getByRole('alert')).toHaveText('Could not open payments. Nothing changed.');
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('role')), 'alert');
  await plan.getByRole('button', { name: 'Cancel plan' }).click();
  await expect(plan.getByRole('alert')).toHaveText('Could not open cancellation. Nothing changed.');

  // Every control on the tab answers, including when payments are down.
  const report = await assertEveryControlAnswers(page, { root: '#root', prepare: mount });
  assert.deepEqual(Object.fromEntries(report.answered.map((item) => [item.name, item.answer])), {
    'Change plan': 'navigation', 'Manage payments': 'alert', 'Cancel plan': 'alert',
  });

  portalUp = true;
  await mount(page);
  await page.getByRole('button', { name: 'Manage payments' }).click();
  await page.waitForURL(portalUrl);
  assert.deepEqual(requests.at(-1), {
    action: 'open_billing_portal', authorization: 'Bearer customer-token', body: { return_url: profileUrl },
  });
});

test('leaving the profile while the portal is opening cancels the request', async (t) => {
  let release;
  let arrived;
  const started = new Promise((resolve) => { arrived = resolve; });
  const pending = new Promise((resolve) => { release = resolve; });
  const { page } = await openProfile(t, {
    portal: async () => { arrived(); await pending; return { json: { success: true, portal_url: portalUrl } }; },
  });
  await mountWith({ tab: PACK_TAB, data: STATES.active })(page);
  const cancelled = page.waitForEvent('requestfailed', (request) => request.url().endsWith('/open_billing_portal'));
  await page.getByRole('button', { name: 'Manage payments' }).click();
  await started;
  await page.evaluate(() => window.leaveProfile());
  await cancelled;
  release();
  assert.equal(page.url(), profileUrl);
});

test('the platform Tokens page shows wallets only, and a host adapter drives the same component', async (t) => {
  const { page, requests } = await openProfile(t);
  await mountWith({ tab: { id: 'tokens' }, data: { wallets: [{ wallet_id: 'ai', label: 'AI', balance: { balance: 42 } }] } })(page);
  await expect(page.getByText('42 tokens remaining')).toBeVisible();
  await expect(page.getByRole('region', { name: 'Your plan' })).toHaveCount(0);
  assert.deepEqual(requests, []);

  await page.evaluate((subscription) => {
    window.hostCalls = [];
    window.mount({
      tab: { id: 'billing' },
      data: null,
      adapter: {
        loadSubscription: async () => subscription,
        changePlanHref: () => '/pricing?group=apps',
        openPayments: async (request) => {
          window.hostCalls.push(request.intent);
          return { kind: 'notice', message: 'Payments open in the billing portal.' };
        },
      },
    });
  }, STATES.active);
  const plan = page.getByRole('region', { name: 'Your plan' });
  await expect(plan.getByRole('link', { name: 'Change plan' })).toHaveAttribute('href', '/pricing?group=apps');
  await plan.getByRole('button', { name: 'Cancel plan' }).click();
  await expect(plan.getByRole('status')).toHaveText('Payments open in the billing portal.');
  assert.deepEqual(await page.evaluate(() => window.hostCalls), ['cancel']);
});
