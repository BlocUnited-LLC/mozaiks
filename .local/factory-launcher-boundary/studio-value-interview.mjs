// Run inside the disposable browser network with installed Playwright/Chromium.
// argv contains paths only. The login fixture file is synthetic and mode 0600.
import assert from 'node:assert/strict';
import { lstatSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';

const ACK = 'I have enough detail to plan the reading list.';
const PROMPT = 'Build a private reading list for readers to save books and make a short reading plan.';
async function transitionResult(response) {
  if (response.ok()) {
    const body = await response.json();
    return body.workflow_id === 'ValueEngine' ? 'value_engine_ready' : 'transition_other_workflow';
  }
  const detail = (await response.text()).slice(0, 2048);
  if (/token balance|balance exhausted|insufficient tokens|upgrade your AI plan|wallet/i.test(detail)) {
    return 'transition_wallet';
  }
  if (/model.*(?:not configured|unavailable|required)|(?:provider|model).*api key/i.test(detail)) {
    return 'transition_model';
  }
  return 'transition_refused';
}

let stage = 'driver_setup';
let browser;
try {
  const [, , packagePath, fixturePath] = process.argv;
  if (fixturePath !== '--stdin') {
    const stat = lstatSync(fixturePath);
    assert(stat.isFile() && (stat.mode & 0o777) === 0o600);
  }
  const fixture = JSON.parse(readFileSync(fixturePath === '--stdin' ? 0 : fixturePath, 'utf8'));
  const studio = new URL(fixture.studio);
  const localDevelopment = fixture.mode === 'local-development';
  const issuer = localDevelopment ? null : new URL(fixture.issuer);
  if (localDevelopment) assert.equal(studio.origin, 'http://127.0.0.1:4187');
  for (const url of issuer ? [studio, issuer] : [studio]) {
    assert(url.protocol === 'http:' && !url.username && !url.password && !url.search && !url.hash);
  }
  const allowed = new Set(issuer ? [studio.origin, issuer.origin] : [studio.origin]);
  const require = createRequire(resolve(packagePath));
  const { chromium, expect } = require('@playwright/test');
  browser = await chromium.launch({ timeout: 15_000 });
  const context = await browser.newContext({ serviceWorkers: 'block' });
  await context.route('**/*', route => allowed.has(new URL(route.request().url()).origin)
    ? route.continue() : route.abort());
  await context.routeWebSocket('**/*', connection => {
    const target = new URL(connection.url());
    if (target.origin === studio.origin.replace(/^http/, 'ws')) connection.connectToServer();
    else connection.close();
  });
  const gatewayState = async () => {
    const response = await context.request.get('http://fixture-gateway:8765/fixture/ready',
      { timeout: 2_000, maxRedirects: 0 });
    assert.equal(response.status(), 200);
    return response.json();
  };
  const before = await gatewayState();
  assert.deepEqual(before, { ready: true, synthetic_posts: 0, admitted: 0 });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  if (issuer) {
    stage = 'studio_login';
    await page.goto(new URL('/login', studio).href, { timeout: 10_000 });
    await page.getByRole('button', { name: 'Sign in', exact: true }).click();
    await page.waitForURL(url => url.origin === issuer.origin
      && url.pathname === issuer.pathname + '/protocol/openid-connect/auth');
    await page.getByLabel('Username or email', { exact: true }).fill(fixture.username);
    await page.getByLabel('Password', { exact: true }).fill(fixture.password);
    await page.getByRole('button', { name: 'Sign In', exact: true }).click();
    await page.waitForURL(url => url.origin === studio.origin && url.pathname !== '/auth/callback'
      && url.pathname !== '/login');
  }
  stage = 'create_page';
  await page.goto(new URL('/create', studio).href, { timeout: 10_000 });
  stage = 'app_type_selector';
  await page.getByText('Choose Your App Journey', { exact: true }).waitFor({ state: 'visible' });
  const startBuild = page.getByRole('button', { name: /start build/i }).first();
  await startBuild.waitFor({ state: 'visible' });
  stage = 'selector_click';
  const transition = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === studio.origin && url.pathname === '/api/transitions/resolve'
      && response.request().method() === 'POST';
  }, { timeout: 12_000 }).catch(() => null);
  await startBuild.click();
  stage = 'transition_response';
  const response = await transition;
  assert(response);
  stage = await transitionResult(response);
  assert.equal(stage, 'value_engine_ready');
  const chatStatus = page.getByRole('group', { name: 'Chat status' });
  await expect(chatStatus.getByText('Waiting for you', { exact: true })).toBeVisible({ timeout: 12_000 });
  await expect(chatStatus.getByText('Reply to continue', { exact: true })).toBeVisible();
  stage = 'factory_turn';
  const composer = page.getByPlaceholder(/reply|message|ask|type/i).first();
  await composer.fill(PROMPT);
  await composer.press('Enter');
  await page.getByText(ACK, { exact: true }).first().waitFor({ state: 'visible', timeout: 20_000 });
  stage = 'gateway_receipt';
  assert.deepEqual(await gatewayState(), { ready: true, synthetic_posts: 1, admitted: 1 });
  stage = 'oversize';
  const oversized = await context.request.post('http://fixture-gateway:8765/v1/chat/completions', {
    timeout: 2_000, maxRedirects: 0, headers: { Authorization: 'Bearer factory-inert-fixture' },
    data: { model: 'gpt-5-nano', messages: [{ role: 'user', content: 'Synthetic limit check' }],
      max_completion_tokens: 4097 },
  });
  assert.equal(oversized.status(), 400);
  assert.deepEqual(await gatewayState(), { ready: true, synthetic_posts: 1, admitted: 1 });
  console.log(JSON.stringify({ phase: 'studio_value_interview', typed_ack_visible: true,
    synthetic_posts: 1, admitted: 1, oversize_denied: true }));
} catch {
  console.log(JSON.stringify({ phase: 'studio_value_interview', failed_stage: stage }));
  process.exitCode = 1;
} finally {
  await browser?.close();
}
