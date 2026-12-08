import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { classifyPreviewRecovery, isReadingPreviewOrigin, openExactReadingBuild, reopenReadingWorkbench } from '../reading-list-mongo/browser-journey.mjs';
import { assertReadingLayout } from '../reading-list-mongo/reading-dual-preview.mjs';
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


async function fillPreviewLogin(page, actor) {
  await page.locator('#username').fill(actor.username, {timeout: 10000});
  await page.locator('#password').fill(actor.password, {timeout: 10000});
  await page.locator('#kc-login').click({timeout: 10000});
}

async function waitPreviewIdentity(scope, actor) {
  const deadline = Date.now() + 12000;
  do {
    const identity = await scope.evaluate(async expected => {
      const user = await window.mozaiksAuth?.getCurrentUser?.();
      return user?.email === expected && typeof user.id === 'string' ? user.id : null;
    }, actor.email).catch(() => null);
    if (identity) return identity;
    await new Promise(resolve => setTimeout(resolve, 150));
  } while (Date.now() < deadline);
  throw new Error('Expected authenticated preview identity');
}

async function readPreviewState(scope) {
  return scope.evaluate(async () => {
    const token = await window.mozaiksAuth.getAccessToken();
    if (!token) throw new Error('Preview access token unavailable');
    const options = {headers: {Authorization: 'Bearer ' + token}, redirect: 'error'};
    const [admin, books] = await Promise.all([
      fetch('/api/admin/config', options), fetch('/api/modules/books/list_books', options),
    ]);
    const result = books.ok ? await books.json() : null;
    return {admin: admin.status, books: books.status, items: result?.items};
  });
}

async function exercisePreviewAccounts(browser, ownerPage, preview, actors, layout) {
  const source = new URL(await preview.getAttribute('src'));
  assert(isReadingPreviewOrigin(source, 'reading_preview_iframe'));
  const previewOrigin = source.origin;
  const ownerFrame = await (await preview.elementHandle())?.contentFrame();
  assert(ownerFrame, 'Expected existing preview iframe');
  assert.equal(actors.length, 3);
  assert.equal(new Set(actors.map(actor => actor.email)).size, 3);
  assert.equal(actors[0].username, username);
  assert(actors.every(actor => actor.username.startsWith('fixture-') && actor.email.endsWith('@example.test')));
  const ownedContexts = [];
  const slots = [];
  const identityRoute = url => url.origin === keycloak &&
    url.pathname === '/realms/native-fixture/protocol/openid-connect/auth';
  try {
    for (const [index, actor] of actors.entries()) {
      enter(index === 0 ? 'reading_owner_preview_login' : 'reading_member_preview_login');
      let scope;
      if (index === 0) {
        enter('reading_owner_popup_open');
        const opened = ownerPage.waitForEvent('popup', {timeout: 12000});
        void opened.catch(() => {});
        await ownerFrame.getByRole('button', {name: /^Sign in(?: or create account)?$/i}).click({timeout: 10000});
        const popup = await opened;
        enter('reading_owner_popup_form_state');
        const needsForm = await Promise.race([
          popup.locator('#username').waitFor({state: 'visible', timeout: 12000}).then(() => true),
          popup.waitForEvent('close', {timeout: 14000}).then(() => false),
        ]);
        if (needsForm) {
          enter('reading_owner_popup_issuer_client');
          const destination = new URL(popup.url());
          assert(identityRoute(destination), 'Expected disposable popup issuer');
          console.log(JSON.stringify({phase, issuerRoute: true, clientPresent: destination.searchParams.has('client_id')}));
          enter('reading_owner_popup_exchange');
          await fillPreviewLogin(popup, actor);
        } else {
          console.log(JSON.stringify({phase, credentialForm: false, popupClosed: true}));
        }
        scope = ownerFrame;
      } else {
        const context = await browser.newContext({serviceWorkers: 'block'});
        ownedContexts.push(context);
        await context.route('**/*', route => {
          const origin = new URL(route.request().url()).origin;
          return origin === previewOrigin || origin === keycloak ? route.continue() : route.abort();
        });
        const memberPage = await context.newPage();
        await memberPage.goto(previewOrigin + '/login', {timeout: 10000});
        await memberPage.getByRole('button', {name: /^Sign in(?: or create account)?$/i}).click({timeout: 10000});
        await memberPage.waitForURL(identityRoute, {timeout: 12000});
        await fillPreviewLogin(memberPage, actor);
        scope = memberPage;
      }
      enter(index === 0 ? 'reading_owner_preview_callback_identity' : 'reading_member_preview_callback_identity');
      const id = await waitPreviewIdentity(scope, actor);
      assert(!slots.some(slot => slot.id === id), 'Preview identity was shared across accounts');
      enter('reading_private_access_before_create');
      const initial = await readPreviewState(scope);
      console.log(JSON.stringify({phase, owner: index === 0, admin: initial.admin, books: initial.books}));
      assert.equal(initial.admin, index === 0 ? 200 : 403);
      assert.equal(initial.books, 200);
      assert.deepEqual(initial.items, []);
      slots.push({scope, actor, id, book: 'Fixture reading book ' + index});
    }

    for (const [index, slot] of slots.entries()) {
      const {scope, book} = slot;
      enter('reading_book_form_found');
      const title = scope.getByLabel(/^Book title\s*\*$/);
      const key = scope.getByLabel(/^Book key\s*\*$/);
      const add = scope.getByRole('button', {name: 'Add book', exact: true});
      await title.waitFor({state: 'visible', timeout: 8000});
      await key.waitFor({state: 'visible', timeout: 8000});
      assert(await title.isEnabled() && await key.isEnabled() && await add.isEnabled());

      enter('reading_book_form_populated');
      await title.fill(book, {timeout: 8000});
      // Use the same logical key in each account to exercise per-user scoping.
      await key.fill('fixture-private-book', {timeout: 8000});
      assert.equal(await title.inputValue(), book);
      assert.equal(await key.inputValue(), 'fixture-private-book');

      const observerPage = index === 0 ? ownerPage : scope;
      const isCreate = request => new URL(request.url()).origin === previewOrigin &&
        new URL(request.url()).pathname === '/api/modules/books/create_book' && request.method() === 'POST';
      const request = observerPage.waitForRequest(isCreate, {timeout: 12000});
      const result = observerPage.waitForResponse(response => isCreate(response.request()), {timeout: 15000});
      void request.catch(() => {});
      void result.catch(() => {});
      enter('reading_book_create_request');
      await add.click({timeout: 8000});
      const sent = await request;
      const body = sent.postDataJSON();
      assert.equal(body.title, book);
      assert.equal(body.book_id, 'fixture-private-book');

      enter('reading_book_create_response');
      const reply = await result;
      const recordIdMatches = reply.ok() && (await reply.json())?.book_id === 'fixture-private-book';
      console.log(JSON.stringify({phase, owner: index === 0, status: reply.status(), recordIdMatches}));
      assert.equal(reply.status(), 200);
      assert.equal(recordIdMatches, true);
    }

    for (const [index, {scope, actor, book, id}] of slots.entries()) {
      enter('reading_private_reload');
      if (index === 0) await scope.goto(scope.url(), {timeout: 10000});
      else await scope.reload({timeout: 10000});
      assert.equal(await waitPreviewIdentity(scope, actor), id);
      const state = await readPreviewState(scope);
      assert.equal(state.books, 200);
      assert.deepEqual(state.items.map(item => item.title), [book]);
      assert.equal(state.items[0].book_id, 'fixture-private-book');
      await scope.getByRole('cell', {name: book, exact: true}).waitFor({timeout: 10000});
      if (layout) {
        enter('reading_populated_preview_layout');
        await assertReadingLayout(scope, layout);
        console.log(JSON.stringify({phase, owner: index === 0, headingBeforeList: layout.headingBeforeList}));
        if (index === 0 && !layout.headingBeforeList && process.env.READING_BUTTON_SCREENSHOT) {
          const file = join(dirname(process.env.READING_BUTTON_SCREENSHOT), 'reading-preview-revised-layout.png');
          const frame = ownerPage.locator('iframe[title="Draft app preview"]');
          const captured = await frame.screenshot({
            path: file, timeout: 3000, animations: 'disabled', mask: [scope.locator('input')],
          }).then(() => true, () => false);
          console.log(JSON.stringify({phase: 'reading_revised_layout_screenshot', captured}));
        }
      }
      const plan = typeof state.items[0].reading_plan === 'string' && state.items[0].reading_plan.trim().length > 0;
      console.log(JSON.stringify({phase, owner: index === 0, reloaded: true, ownOnly: true}));
      console.log(JSON.stringify({phase: 'reading_plan_readback', owner: index === 0, planPresent: plan}));
      if (index === 2 && process.env.READING_BUTTON_SCREENSHOT) {
        await scope.getByRole('table').screenshot({
          path: join(dirname(process.env.READING_BUTTON_SCREENSHOT), 'reading-preview-private-books.png'),
          timeout: 3000, animations: 'disabled',
        }).catch(() => {});
      }
    }
  } finally {
    for (const context of ownedContexts.reverse()) await context.close();
  }
}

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
  await page.context().route('**/*', route => {
    const origin = new URL(route.request().url()).origin;
    const previewLoopback = isReadingPreviewOrigin(new URL(origin), phase);
    return [studio, keycloak].includes(origin) || previewLoopback ? route.continue() : route.abort();
  });
  const tokenResponse = grant => page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === keycloak && url.pathname.endsWith('/protocol/openid-connect/token') &&
      new URLSearchParams(response.request().postData() ?? '').get('grant_type') === grant &&
      new URLSearchParams(response.request().postData() ?? '').get('client_id') === 'native-studio';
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
    if (phase.startsWith('reading_')) {
      if (url.origin === keycloak && url.pathname === '/realms/native-fixture/protocol/openid-connect/token') {
        console.log(JSON.stringify({phase, endpoint: 'preview_oidc_exchange', status: response.status()}));
      } else if (isReadingPreviewOrigin(url, phase) && url.pathname === '/auth/callback') {
        console.log(JSON.stringify({phase, endpoint: 'preview_oidc_callback', status: response.status()}));
      }
    }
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
  const originalTokenExpiresAt = Date.now() + initialPayload.expires_in * 1000;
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
    const dual = process.env.READING_DUAL_FIXTURE === '1';
    const fixtureTest = pkg + '/test_reading_list_build_handoff.py::test_reading_list_reaches_reviewed_design[True]';
    const seed = spawnSync(process.env.READING_FIXTURE_PYTHON, ['-B', '-m', 'pytest', '-q', '-s',
      '--basetemp', join(dirname(process.env.NATIVE_OWNER_SESSION), 'pytest'), '-o', 'addopts=', '-p', 'no:cacheprovider', '--tb=short',
      fixtureTest], {
      timeout: dual ? 95000 : 45000, encoding: 'utf8', env: {
        PATH: process.env.PATH, PYTHON_DOTENV_DISABLED: '1', PYTHONPATH: process.cwd() + ':' + pkg + ':.local/reading-pair-portable',
        ...(dual ? {
          MOZAIKS_APP_RUNTIME_IMAGE_ID: process.env.NATIVE_PREVIEW_IMAGE_ID,
          DOCKER_SANDBOX_IMAGE: process.env.NATIVE_PREVIEW_IMAGE_ID,
        } : {}),
        MOZAIKS_WORKFLOWS_PATH: process.cwd() + '/factory_app/workflows',
        MOZAIKS_GENERATED_ARTIFACTS_PATH: join(dirname(process.env.NATIVE_OWNER_SESSION), 'generated'),
        MONGO_URI: 'mongodb://127.0.0.1:27028/mozaiksai', MOZAIKS_LLM_CONFIG_SKIP_MONGO: '1',
        MOZAIKS_STUDIO_OPENAI_MODEL: 'gpt-6-luna', MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API: 'false',
        MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT: 'none', MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION: '1',
        MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF: process.env.NATIVE_OWNER_SESSION,
        MOZAIKS_RUN_READING_LIST_REAL_MONGO: dual ? '0' : '1',
      },
    });
    if (seed.status !== 0) {
      const receipts = (seed.stdout || '').split('\n');
      for (const entry of receipts) {
        const substage = /^reading_registration_failed=(fixture_prepare|parent_image|parent_acceptance|parent_build|parent_save|parent_preview_admission|parent_chat_seed|pair_parent_registry|pair_binding|pair_save|pair_child_registry|pair_handoff)$/.exec(entry);
        const gate = /^reading_parent_gate=(failed|skipped):(agent_backend|app_runtime_load_worker|app_runtime_smoke|bundle_scan|functional_completeness|module_implementation|module_runtime_quality|module_wiring|planned_completeness|schema_quality|workflow_integration)$/.exec(entry);
        if (substage) console.log(JSON.stringify({phase, substage: substage[1]}));
        if (gate) console.log(JSON.stringify({phase, parentResult: gate[1], gate: gate[2]}));
      }
      const safe = (seed.stdout || '').match(/^E\s+RuntimeError: reading_registration_failure phase=([a-z_]+) category=([A-Za-z]+) site=([0-9]+) cause=([a-z_]+)$/m);
      if (safe) console.log(JSON.stringify({phase, status: 'failed', registrationStage: safe[1],
        category: safe[2], fixtureLine: Number(safe[3]), cause: safe[4]}));
      const stage = (seed.stdout || '').split('\n').find(line => /^E\s+(AssertionError|ValueError|RuntimeError|TypeError|AttributeError|KeyError|ModuleNotFoundError)\b/.test(line));
      console.log(JSON.stringify({phase, status: 'failed', category: stage?.trim().split(/\s+/)[1]?.split(':')[0] || 'test_exit'}));
      throw new Error('Reading List registration failed');
    }
    if (dual) assert(seed.stdout.includes('reading_portable_pair=registered'));
    else {
      assert(seed.stdout.includes('reading_plan_typed_result_persisted=true'));
      assert(seed.stdout.includes('owned_reading_list_database_absent=true'));
    }
    const scratch = dirname(process.env.NATIVE_OWNER_SESSION);
    const saved = JSON.parse(await readFile(join(scratch, 'reading-list-workbench.json')));
    await page.waitForURL(url => url.origin === studio && !url.pathname.startsWith('/auth/'));
    enter('reading_list_browser');
    const identities = JSON.parse(await readFile(join(scratch, 'private-identities.json')));
    if (dual) {
      const identity = JSON.parse(await readFile(join(scratch, 'reading-artifact-pair.json')));
      const pair = Object.fromEntries(['parent', 'child'].map(member => [member, {
        appId: identity.target, artifactId: identity[member].id, buildRegistryId: identity.registry,
      }]));
      assert.notEqual(pair.parent.artifactId, pair.child.artifactId);
      assert.equal(pair.parent.artifactId, saved.artifactId);
      const observe = member => {
        const result = spawnSync(process.env.READING_FIXTURE_PYTHON,
          ['-B', '.local/reading-pair-portable/observe_preview.py', scratch, member], {
            timeout: 6000, env: {PATH: process.env.PATH, PYTHONPATH: process.cwd() + ':.local/reading-pair-portable',
              MONGO_URI: 'mongodb://127.0.0.1:27028/mozaiksai', PYTHON_DOTENV_DISABLED: '1'},
          });
        assert.equal(result.status, 0, 'Exact preview handle could not be recorded');
      };
      await openExactReadingBuild(page, pair.child, {targetAppId: pair.child.appId, stage: enter, reviewOnly: true});
      enter('reading_direct_previous_version');
      await page.getByText(/Previous working version/).waitFor({timeout: 15000});
      await page.getByRole('button', {name: 'Start draft preview', exact: true}).click({timeout: 10000});
      const frame = page.locator('iframe[title="Draft app preview"]');
      await frame.waitFor({state: 'visible', timeout: 25000});
      const parentSrc = await frame.getAttribute('src');
      assert(isReadingPreviewOrigin(new URL(parentSrc), phase));
      observe('parent');
      enter('reading_direct_retry');
      const path = '/api/studio/build/artifacts/' + pair.child.artifactId;
      const matches = (response, suffix, method) => {
        const url = new URL(response.url());
        return url.origin === studio && url.pathname === path + suffix
          && url.searchParams.get('build_registry_id') === pair.child.buildRegistryId
          && response.request().method() === method;
      };
      const validated = page.waitForResponse(response => matches(response, '/revalidate', 'POST'), {timeout: 60000});
      const persisted = page.waitForResponse(response => matches(response, '/bundle', 'GET'), {timeout: 65000});
      void validated.catch(() => {});
      void persisted.catch(() => {});
      const attempts = [];
      page.on('request', request => {
        const url = new URL(request.url());
        if (url.origin === studio && url.pathname.endsWith('/revalidate') && request.method() === 'POST') {
          attempts.push(url.pathname);
        }
      });
      await page.getByRole('button', {name: 'Retry validation', exact: true}).click({timeout: 10000});
      assert.equal(await frame.getAttribute('src'), parentSrc);
      const response = await validated;
      assert.equal(response.status(), 200);
      const result = await response.json();
      assert.equal(result.validation_status, 'passed');
      assert.equal(result.review.artifact_version_id, pair.child.artifactId);
      const savedResponse = await persisted;
      assert.equal(savedResponse.status(), 200);
      const child = await savedResponse.json();
      assert.equal(child.artifact_version_id, pair.child.artifactId);
      assert.equal(child.review.parent_version_id, pair.parent.artifactId);
      assert.equal(child.review.validation_status, 'passed');
      assert.equal(child.workbench.app_validation_status, 'passed');
      assert.equal(child.review.validation_result.app_bundle_acceptance_result.app_runtime_smoke.status, 'passed');
      assert.deepEqual(attempts, [path + '/revalidate']);
      assert.equal(await frame.getAttribute('src'), parentSrc);
      console.log(JSON.stringify({phase, parentRetained: true, exactChild: true, retryPosts: 1, realValidation: 'passed'}));
      enter('reading_direct_update_preview');
      await page.getByRole('button', {name: 'Update preview', exact: true}).click({timeout: 10000});
      await page.getByText('Preview based on version ' + pair.child.artifactId.slice(0, 12), {exact: true})
        .waitFor({timeout: 25000});
      await page.waitForFunction(src => {
        const frame = document.querySelector('iframe[title="Draft app preview"]');
        return Boolean(frame?.src && frame.src !== src);
      }, parentSrc, {timeout: 25000});
      assert(isReadingPreviewOrigin(new URL(await frame.getAttribute('src')), phase));
      observe('child');
      await page.frameLocator('iframe[title="Draft app preview"]').getByRole('heading', {name: 'Sign in', exact: true})
        .waitFor({timeout: 15000});
      console.log(JSON.stringify({phase, exactChild: true, iframeVisible: true}));
    } else {
    const preview = await reopenReadingWorkbench(page, saved, {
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
    await exercisePreviewAccounts(browser, page, preview, identities);
    }

    if (!dual) {
    enter('reading_studio_short_token_renewal');
    const renew = await refreshed;
    assert.equal(renew.status(), 200);
    assert.equal(subject((await renew.json()).access_token), subject(initialPayload.access_token));
    const afterExpiry = originalTokenExpiresAt - Date.now() + 1000;
    if (afterExpiry > 0) await new Promise(resolve => setTimeout(resolve, afterExpiry));
    const dashboardAfterExpiry = dashboard();
    void dashboardAfterExpiry.catch(() => {});
    const document = await page.goto(studio + '/apps', {timeout: 12000});
    assert.equal(document?.status(), 200);
    assert.equal((await dashboardAfterExpiry).status(), 200);
    console.log(JSON.stringify({phase, refresh: 200, dashboard: 200, sameSubject: true, afterOriginalExpiry: true}));
    }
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
