import assert from 'node:assert/strict';
import path from 'node:path';
import { createRequire } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium } from '@playwright/test';

const require = createRequire(import.meta.url);
const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const component = path.join(shell, '../chat-ui/src/components/profile/TokenStatusTab.jsx');
const profileUrl = 'https://customer.example.test/me?tab=tokens';
const portalUrl = 'https://billing.example.test/session/customer-test';

test('customer profile opens its authenticated payment portal and rejects unavailable sessions', async (t) => {
  const bundle = await build({
    stdin: {
      contents: `
        import React from 'react';
        import { createRoot } from 'react-dom/client';
        import { MemoryRouter } from 'react-router-dom';
        import TokenStatusTab from ${JSON.stringify(component)};
        const root = createRoot(document.getElementById('root'));
        window.leaveProfile = () => root.unmount();
        root.render(
          <MemoryRouter>
            <TokenStatusTab tab={{ module_id: 'billing_portal', visibility: 'owner_only' }} />
          </MemoryRouter>
        );
      `,
      resolveDir: shell,
      loader: 'jsx',
    },
    bundle: true,
    format: 'esm',
    jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"', 'import.meta.env': '{}' },
    write: false,
    plugins: [{
      name: 'customer-auth-fixture',
      setup(builder) {
        builder.onResolve({ filter: /^(?:react|react-dom|react-router|react-router-dom)(?:\/.*)?$/ }, ({ path: name }) => ({
          path: require.resolve(name),
        }));
        builder.onResolve({ filter: /context\/ChatUIContext$/ }, () => ({ path: 'auth', namespace: 'fixture' }));
        builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({
          contents: 'const auth = { getAccessToken: () => "customer-token" }; export const useChatUI = () => ({ auth });',
        }));
      },
    }],
  });
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const requests = [];
  let portalEnabled = false;
  let pendingPortal;
  let requestArrived;

  await page.route('https://customer.example.test/**', async (route) => {
    const request = route.request();
    const endpoint = new URL(request.url()).pathname;
    if (endpoint === '/api/me/tokens') {
      await route.fulfill({ json: { wallets: [{ wallet_id: 'ai', balance: { balance: 42 } }] } });
      return;
    }
    if (endpoint === '/api/modules/billing_portal/open_billing_portal') {
      requests.push({
        method: request.method(),
        authorization: request.headers().authorization,
        body: request.postDataJSON(),
      });
      if (pendingPortal) {
        requestArrived();
        await pendingPortal;
      }
      await route.fulfill({ json: { success: portalEnabled, portal_url: portalEnabled ? portalUrl : null } });
      return;
    }
    await route.fulfill({ contentType: 'text/html', body: '<div id="root"></div>' });
  });
  await page.route(portalUrl, (route) => route.fulfill({ body: 'Customer payment portal' }));
  await page.goto(profileUrl);
  await page.addScriptTag({ type: 'module', content: bundle.outputFiles[0].text });
  await page.getByText('42 tokens remaining').waitFor();
  assert.equal(await page.getByRole('link', { name: 'View plan details' }).getAttribute('href'), '/billing');

  const manage = page.getByRole('button', { name: 'Manage my plan and payments' });
  await manage.click();
  await page.getByRole('alert').getByText('Could not open the payment portal.', { exact: false }).waitFor();
  assert.equal(page.url(), profileUrl);

  portalEnabled = true;
  await manage.click();
  await page.waitForURL(portalUrl);
  assert.deepEqual(requests, Array.from({ length: 2 }, () => ({
    method: 'POST',
    authorization: 'Bearer customer-token',
    body: { return_url: profileUrl },
  })));

  await page.goto(profileUrl);
  await page.addScriptTag({ type: 'module', content: bundle.outputFiles[0].text });
  let releasePortal;
  pendingPortal = new Promise((resolve) => { releasePortal = resolve; });
  const started = new Promise((resolve) => { requestArrived = resolve; });
  const cancelled = page.waitForEvent('requestfailed', (request) => request.url().endsWith('/open_billing_portal'));
  await manage.click();
  await started;
  await page.evaluate(() => window.leaveProfile());
  await cancelled;
  releasePortal();
  assert.equal(page.url(), profileUrl);
});
