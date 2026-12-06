import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

function localOrigin(value) {
  const url = new URL(value);
  assert.ok(['http:', 'https:'].includes(url.protocol) &&
    ['127.0.0.1', 'localhost'].includes(url.hostname) &&
    !url.username && !url.password && url.href === url.origin + '/',
  'Expected a bare loopback origin');
  return url.origin;
}

const studio = localOrigin(process.env.NATIVE_STUDIO_ORIGIN);
const keycloak = localOrigin(process.env.NATIVE_KEYCLOAK_ORIGIN);
const username = process.env.NATIVE_FIXTURE_USERNAME;
const password = process.env.NATIVE_FIXTURE_PASSWORD;
assert.ok(username?.startsWith('fixture-') && password, 'Synthetic identity required');
assert.equal(process.env.AUTH_PROVIDER, 'keycloak');
const require = createRequire(new URL('../../web_shell/package.json', import.meta.url));
const { chromium } = require('@playwright/test');

function subject(token) {
  const claims = JSON.parse(Buffer.from(token.split('.')[1], 'base64url').toString('utf8'));
  assert.ok(typeof claims.sub === 'string' && claims.sub.length > 0);
  return claims.sub;
}

let phase = 'browser startup';
const browser = await chromium.launch({ timeout: 15000 });
try {
  const page = await browser.newPage({ serviceWorkers: "block" });
  await page.routeWebSocket("**/*", socket => {
    if (new URL(socket.url()).origin === studio.replace(/^http/, "ws")) socket.connectToServer();
    else socket.close();
  });
  await page.route('**/*', route => {
    const origin = new URL(route.request().url()).origin;
    return [studio, keycloak].includes(origin) ? route.continue() : route.abort();
  });
  const tokenResponse = grant => page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === keycloak && url.pathname.endsWith('/protocol/openid-connect/token') &&
      new URLSearchParams(response.request().postData() ?? '').get('grant_type') === grant;
  }, { timeout: 110000 });
  const dashboard = () => page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === studio && url.pathname === '/api/studio/dashboard';
  }, { timeout: 20000 });

  phase = 'opening the login form';
  await page.goto(studio + '/login?owner=1&returnTo=/apps');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await page.waitForURL(url => url.origin === keycloak, { timeout: 15000 });
  await page.locator('#username').fill(username);
  await page.locator('#password').fill(password);
  const initial = tokenResponse('authorization_code');
  const refreshed = tokenResponse('refresh_token');
  // Attach a rejection handler while the login and dashboard checks run.
  void refreshed.catch(() => {});
  await page.locator('#kc-login').click();
  phase = 'authorization-code exchange';
  const firstToken = await initial;
  assert.equal(firstToken.status(), 200);
  const initialPayload = await firstToken.json();
  const lifetime = initialPayload.expires_in;
  assert.ok(Number.isInteger(lifetime) && lifetime >= 20 && lifetime <= 90,
    'Expected a short-lived disposable access token');
  const expiresAfter = Date.now() + lifetime * 1000;
  await page.waitForURL(url => url.origin === studio && !url.pathname.startsWith('/auth/'));
  phase = 'initial dashboard';
  let response = dashboard();
  await page.goto(studio + '/apps');
  assert.equal((await response).status(), 200);
  phase = 'refresh grant and identity';
  const refreshResponse = await refreshed;
  assert.equal(refreshResponse.status(), 200);
  assert.ok(subject((await refreshResponse.json()).access_token) === subject(initialPayload.access_token),
    'Refresh must preserve the authenticated subject');
  await new Promise(resolve => setTimeout(resolve, Math.max(0, expiresAfter - Date.now() + 1000)));
  phase = 'dashboard after original token expiry';
  response = dashboard();
  await page.reload();
  assert.equal((await response).status(), 200);
  assert.equal(new URL(page.url()).pathname, '/apps');
  console.log(JSON.stringify({ browser: 'native Studio', initialDashboard: 200, refreshGrant: 200,
    dashboardAfterInitialExpiry: 200, sameSubject: true, syntheticIdentity: true }));
} catch {
  // Browser errors can contain callback URLs or form values.
  console.error('Native Studio dashboard/renewal rehearsal failed during ' + phase + '.');
  process.exitCode = 1;
} finally {
  await browser.close();
}
