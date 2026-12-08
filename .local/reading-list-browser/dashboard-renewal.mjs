import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { classifyPreviewRecovery, isReadingPreviewOrigin, reopenReadingWorkbench } from '../reading-list-mongo/browser-journey.mjs';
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

let phase = 'browser_startup';
const enter = name => {
  phase = name;
  console.log(JSON.stringify({ phase, status: 'started' }));
};
for (const [status, body, code] of [
  [null, null, 'no_response'], [401, null, 'authorization'],
  [404, {detail: 'Build target not found'}, 'build_target_not_found'],
  [404, {detail: 'private text'}, 'not_found'], [503, null, 'coordination_unavailable'],
  [200, null, 'invalid_response'], [200, {sessions: []}, 'empty'],
  [200, {sessions: [{}]}, 'sessions_present'],
]) assert.equal(classifyPreviewRecovery(status, body), code);

let browser;
try {
  enter('browser_startup');
  const executablePath = process.env.READING_RUNNER_CHROME;
  assert.equal(executablePath, '/opt/google/chrome/chrome');
  browser = await chromium.launch({ executablePath, timeout: 15000 });
  console.log(JSON.stringify({ phase: 'browser_runtime', version: browser.version() }));
  const page = await browser.newPage({ serviceWorkers: "block" });
  await page.routeWebSocket("**/*", socket => {
    if (new URL(socket.url()).origin === studio.replace(/^http/, "ws")) socket.connectToServer();
    else socket.close();
  });
  await page.route('**/*', route => {
    const origin = new URL(route.request().url()).origin;
    const previewLoopback = isReadingPreviewOrigin(new URL(origin), phase);
    return [studio, keycloak].includes(origin) || previewLoopback ? route.continue() : route.abort();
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

  page.on('response', response => {
    const url = new URL(response.url());
    const endpoints = [
      [studio, '/api/shell-config', 'studio_config'],
      [keycloak, '/realms/native-fixture/.well-known/openid-configuration', 'oidc_discovery'],
      [keycloak, '/realms/native-fixture/protocol/openid-connect/auth', 'oidc_authorization'],
    ];
    for (const [origin, pathname, endpoint] of endpoints) {
      if (url.origin === origin && url.pathname === pathname) {
        console.log(JSON.stringify({ phase, endpoint, status: response.status() }));
      }
    }
  });
  enter('studio_login_navigation');
  const login = await page.goto(studio + '/login?owner=1&inspect=login&returnTo=/apps', { timeout: 15000 });
  assert.equal(login?.status(), 200);
  enter('studio_sign_in_button');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click({ timeout: 15000 });
  enter('keycloak_authorization_redirect');
  await page.waitForURL(url => url.origin === keycloak, { timeout: 15000 });
  enter('keycloak_username_field');
  await page.locator('#username').fill(username, { timeout: 10000 });
  enter('keycloak_password_field');
  await page.locator('#password').fill(password, { timeout: 10000 });
  const initial = tokenResponse('authorization_code');
  const refreshed = tokenResponse('refresh_token');
  // Attach a rejection handler while the login and dashboard checks run.
  void refreshed.catch(() => {});
  enter('keycloak_form_submit');
  await page.locator('#kc-login').click({ timeout: 10000 });
  enter('authorization_code_exchange');
  const firstToken = await initial;
  assert.equal(firstToken.status(), 200);
  const initialPayload = await firstToken.json();
  if (process.env.NATIVE_OWNER_SESSION) {
    assert.ok(Number.isInteger(initialPayload.expires_in) && initialPayload.expires_in <= 300);
    await writeFile(process.env.NATIVE_OWNER_SESSION, JSON.stringify({
      origin: 'http://127.0.0.1:8187',
      subject: subject(initialPayload.access_token),
      access_token: initialPayload.access_token,
    }), { flag: 'wx', mode: 0o600 });
    console.log(JSON.stringify({ phase: 'synthetic_owner_session', status: 200 }));
    enter('reading_list_draft_registration');
    const pkg = '.local/reading-list-mongo';
    const seed = spawnSync(process.env.READING_FIXTURE_PYTHON, ['-B', '-m', 'pytest', '-q',
      '--basetemp', join(dirname(process.env.NATIVE_OWNER_SESSION), 'pytest'), '-o', 'addopts=', '-p', 'no:cacheprovider', '--tb=short',
      pkg + '/test_reading_list_build_handoff.py::test_reading_list_reaches_reviewed_design[True]'], {
      timeout: 45000, encoding: 'utf8', env: {
        PATH: process.env.PATH, PYTHON_DOTENV_DISABLED: '1', PYTHONPATH: process.cwd() + ':' + pkg,
        MOZAIKS_WORKFLOWS_PATH: process.cwd() + '/factory_app/workflows',
        MOZAIKS_GENERATED_ARTIFACTS_PATH: join(dirname(process.env.NATIVE_OWNER_SESSION), 'generated'),
        MONGO_URI: 'mongodb://127.0.0.1:27028/mozaiksai', MOZAIKS_LLM_CONFIG_SKIP_MONGO: '1',
        MOZAIKS_STUDIO_OPENAI_MODEL: 'gpt-6-luna', MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API: 'false',
        MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT: 'none', MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION: '1',
        MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF: process.env.NATIVE_OWNER_SESSION,
      },
    });
    if (seed.status !== 0) {
      const stage = (seed.stdout || '').split('\n').find(line => /^E\s+(AssertionError|ValueError|RuntimeError|TypeError|AttributeError|KeyError|ModuleNotFoundError)\b/.test(line));
      console.log(JSON.stringify({phase, status: 'failed', category: stage?.trim().split(/\s+/)[1]?.split(':')[0] || 'test_exit'}));
      throw new Error('Reading List registration failed');
    }
    const saved = JSON.parse(await readFile(join(dirname(process.env.NATIVE_OWNER_SESSION), 'reading-list-workbench.json')));
    await page.waitForURL(url => url.origin === studio && !url.pathname.startsWith('/auth/'));
    enter('reading_list_browser');
    await reopenReadingWorkbench(page, saved, {
      subject: subject(initialPayload.access_token),
      stage: enter,
      captureFrameFailure: process.env.READING_FRAME_SCREENSHOT
        ? frame => frame.screenshot({path: process.env.READING_FRAME_SCREENSHOT, mask: [frame], timeout: 3000})
        : undefined,
      captureControl: process.env.READING_BUTTON_SCREENSHOT
        ? control => control.screenshot({path: process.env.READING_BUTTON_SCREENSHOT, timeout: 3000, animations: 'disabled'})
        : undefined,
    });
    console.log(JSON.stringify({phase, workbenchReopened: true, iframeVisible: true}));
  } else {
  const lifetime = initialPayload.expires_in;
  assert.ok(Number.isInteger(lifetime) && lifetime >= 20 && lifetime <= 90,
    'Expected a short-lived disposable access token');
  const expiresAfter = Date.now() + lifetime * 1000;
  await page.waitForURL(url => url.origin === studio && !url.pathname.startsWith('/auth/'));
  enter('initial_dashboard');
  let response = dashboard();
  await page.goto(studio + '/apps');
  assert.equal((await response).status(), 200);
  enter('refresh_grant_and_identity');
  const refreshResponse = await refreshed;
  assert.equal(refreshResponse.status(), 200);
  assert.ok(subject((await refreshResponse.json()).access_token) === subject(initialPayload.access_token),
    'Refresh must preserve the authenticated subject');
  await new Promise(resolve => setTimeout(resolve, Math.max(0, expiresAfter - Date.now() + 1000)));
  enter('dashboard_after_original_token_expiry');
  response = dashboard();
  await page.reload();
  assert.equal((await response).status(), 200);
  assert.equal(new URL(page.url()).pathname, '/apps');
  console.log(JSON.stringify({ browser: 'native Studio', initialDashboard: 200, refreshGrant: 200,
    dashboardAfterInitialExpiry: 200, sameSubject: true, syntheticIdentity: true }));
  }
} catch {
  // Browser errors can contain callback URLs or form values.
  console.error(JSON.stringify({ phase, status: 'failed' }));
  process.exitCode = 1;
} finally {
  if (browser) await browser.close();
}
