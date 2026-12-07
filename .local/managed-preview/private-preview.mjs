import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import assert from 'node:assert/strict';

function loopback(value) {
  const url = new URL(value);
  assert(url.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(url.hostname));
  assert(!url.username && !url.password && !url.search && !url.hash);
  return url;
}

async function waitForReadiness(page, predicate, accepts, { timeout = 10_000, interval = 50 } = {}) {
  const deadline = performance.now() + timeout;
  let timer;
  const expired = new Promise((_, reject) => {
    timer = setTimeout(() => reject(Error('Preview readiness timed out')), timeout);
  });
  try {
    while (performance.now() < deadline) {
      const result = await Promise.race([page.evaluate(predicate), expired]);
      if (accepts(result)) return result;
      await Promise.race([new Promise(resolve => setTimeout(resolve, interval)), expired]);
    }
    throw Error('Preview readiness timed out');
  } finally {
    clearTimeout(timer);
  }
}

async function waitForSignedIn(page) {
  await waitForReadiness(page,
    async () => Boolean((await window.mozaiksAuth?.getCurrentUser())?.id),
    result => result === true);
}

export async function signIn(page, preview, issuer, actor, setStep) {
  setStep('open_login');
  const response = await page.goto(new URL('/login', preview).href);
  assert(response?.ok(), 'Generated login route did not return success');
  setStep('preview_sign_in_button');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  setStep('provider_authorize');
  await page.waitForURL(url => url.origin === issuer.origin
    && url.pathname === issuer.pathname + '/protocol/openid-connect/auth');
  setStep('provider_form');
  await page.getByLabel('Username or email', { exact: true }).fill(actor.username);
  await page.getByLabel('Password', { exact: true }).fill(actor.password);
  setStep('provider_submit');
  await page.getByRole('button', { name: 'Sign In', exact: true }).click();
  setStep('generated_landing');
  await page.waitForURL(url => url.origin === preview.origin && url.pathname === '/tasks');
  setStep('generated_session');
  await waitForSignedIn(page);
}

export async function previewClaimChecks({ email, issuer, clientId, apiAudience }) {
  // Runs in the browser. The only values returned across the boundary are booleans.
  const checks = { token_read: false, token_parse: false, issuer: false,
    authorized_party: false, audience: false, role: false, email: false,
    verified_email: false, subject: false };
  let parts;
  try {
    const token = await window.mozaiksAuth?.getAccessToken();
    if (typeof token !== 'string' || !token) return checks;
    checks.token_read = true;
    parts = token.split('.');
  } catch {
    return checks;
  }
  let claims;
  try {
    if (parts.length !== 3 || parts.some(part => !/^[A-Za-z0-9_-]+$/.test(part))) return checks;
    const bytes = Uint8Array.from(atob(parts[1].replaceAll('-', '+').replaceAll('_', '/')),
      character => character.charCodeAt(0));
    claims = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
    if (!claims || typeof claims !== 'object' || Array.isArray(claims)) return checks;
  } catch {
    return checks;
  }
  checks.token_parse = true;
  checks.issuer = claims.iss === issuer;
  checks.authorized_party = claims.azp === clientId;
  checks.audience = Array.isArray(claims.aud) ? claims.aud.includes(apiAudience) : claims.aud === apiAudience;
  checks.role = claims.roles === 'user'
    || (Array.isArray(claims.roles) && claims.roles.length === 1 && claims.roles[0] === 'user');
  checks.email = claims.email === email;
  checks.verified_email = claims.email_verified === true;
  checks.subject = typeof claims.sub === 'string' && claims.sub.length > 0;
  return checks;
}

async function checkClaims(page, actor, issuer, clientId, apiAudience, report) {
  const checks = await page.evaluate(previewClaimChecks, { email: actor.email, issuer: issuer.href, clientId, apiAudience });
  const keys = ["token_read","token_parse","issuer","authorized_party","audience","role","email","verified_email","subject"];
  const flags = Object.fromEntries(keys.map(key => [key, checks?.[key] === true]));
  report(flags);
  assert(Object.values(flags).every(Boolean), 'Preview claim checks failed');
}

async function action(page, route, params) {
  return page.evaluate(async ({ route, params }) => {
    const token = await window.mozaiksAuth.getAccessToken();
    const headers = { Authorization: 'Bearer ' + token };
    if (params) headers['Content-Type'] = 'application/json';
    const response = await fetch(route, {
      headers, redirect: 'error',
      ...(params ? { method: 'POST', body: JSON.stringify({ params }) } : {}),
    });
    return { status: response.status, body: params ? await response.json() : null };
  }, { route, params });
}

async function save(page, title) {
  const { status, body } = await action(page, '/api/modules/messages/create_thread', {
    title, thread_type: 'group',
  });
  assert(status === 200, 'Create thread failed');
  assert(body.success && typeof body.thread?.thread_id === 'string', 'Missing saved thread');
  return body.thread.thread_id;
}

async function read(page, id, expected, report = () => {}, readyDocument = null) {
  let receipt;
  try {
    receipt = await page.evaluate(async ({ id, expected, readyDocument }) => {
      const adapter = window.mozaiksAuth;
      const prior = window[Symbol.for('mozaiks.fixture.reload-ready')];
      const observer = readyDocument === null ? {} : {
        token_ready: true,
        same_document: performance.timeOrigin === readyDocument,
        expected_route: window.location.pathname === '/tasks',
        adapter_present: Boolean(adapter),
        adapter_replaced: Boolean(prior && adapter && prior !== adapter),
        getter_present: typeof adapter?.getAccessToken === 'function',
        getter_threw: false,
        token_present: false,
      };
      const diagnose = outcome => ({ ...outcome, ...observer });
      let token;
      try { token = await adapter?.getAccessToken(); }
      catch {
        if (readyDocument !== null) observer.getter_threw = true;
        return diagnose({ stage: 'token_acquisition' });
      }
      const present = typeof token === 'string' && token.length > 0;
      if (readyDocument !== null) observer.token_present = present;
      if (!present) return diagnose({ stage: 'token_acquisition' });
      let response;
      try {
        response = await fetch('/api/modules/messages/get_thread', {
          headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
          redirect: 'error', method: 'POST', body: JSON.stringify({ params: { thread_id: id } }),
        });
      } catch { return diagnose({ stage: 'fetch' }); }
      const family = Math.floor(response.status / 100);
      const status_family = [1, 2, 3, 4, 5].includes(family) ? family : 0;
      const http_ok = response.status === 200;
      let body;
      try { body = await response.json(); }
      catch { return diagnose({ stage: 'response_json', status_family, http_ok }); }
      const result_ok = expected ? body?.thread?.thread_id === id : body?.thread === null
        && Array.isArray(body.messages) && body.messages.length === 0;
      return diagnose({ stage: !http_ok ? 'http_status' : result_ok ? 'complete' : 'response_shape',
        status_family, http_ok, result_ok });
    }, { id, expected, readyDocument });
  } catch {
    let expected_route = false;
    try { expected_route = new URL(page.url()).pathname === '/tasks'; } catch {}
    receipt = { stage: 'browser_evaluation', expected_route };
  }
  report(receipt);
  assert(receipt.http_ok === true, 'Unexpected private-read status');
  assert(receipt.result_ok === true, 'Unexpected private-read result');
}

export async function verifyOwnReload(page, id, setStep, report) {
  setStep('own_read_before_reload');
  await read(page, id, true, report);
  setStep('reload_document');
  const response = await page.reload();
  assert(response?.ok(), 'Unexpected reload document status');
  setStep('reload_session');
  await waitForSignedIn(page);
  setStep('reload_token');
  const { timeOrigin } = await waitForReadiness(page, async () => {
    const adapter = window.mozaiksAuth;
    const token = await adapter?.getAccessToken();
    if (typeof token !== 'string' || token.length === 0) return false;
    window[Symbol.for('mozaiks.fixture.reload-ready')] = adapter;
    return { timeOrigin: performance.timeOrigin };
  }, result => Number.isFinite(result?.timeOrigin));
  setStep('own_read_after_reload');
  await read(page, id, true, report, timeOrigin);
}

export async function checkPrivatePreview(browser, fixture) {
  const preview = loopback(fixture.preview);
  const issuer = loopback(fixture.issuer);
  const actors = [fixture.owner, ...fixture.members];
  assert(actors.length === 3 && new Set(actors.map(actor => actor.email)).size === 3);
  const contexts = [];
  let phase = 'browser_setup';
  let step;
  let claimChecks;
  let readChecks;
  try {
    const pages = [];
    for (const [index, actor] of actors.entries()) {
      const context = await browser.newContext({ serviceWorkers: 'block' });
      contexts.push(context);
      await context.route('**/*', route => {
        const origin = new URL(route.request().url()).origin;
        return (origin === preview.origin || origin === issuer.origin)
          ? route.continue() : route.abort();
      });
      await context.routeWebSocket('**/*', socket => {
        if (new URL(socket.url()).origin === preview.origin.replace(/^http/, 'ws')) socket.connectToServer();
        else socket.close();
      });
      context.setDefaultTimeout(10_000);
      const page = await context.newPage();
      phase = index === 0 ? 'owner_sign_in' : 'member_sign_in';
      await signIn(page, preview, issuer, actor, value => { step = value; });
      step = undefined;
      phase = 'preview_claims';
      claimChecks = undefined;
      await checkClaims(page, actor, issuer, fixture.clientId, fixture.apiAudience,
        flags => { claimChecks = flags; });
      phase = 'admin_permissions';
      const admin = await action(page, '/api/admin/health');
      assert(admin.status === (index === 0 ? 200 : 403), 'Unexpected Admin authorization');
      pages.push(page);
    }
    const members = pages.slice(1);
    const ids = [];
    for (const [index, page] of members.entries()) {
      const title = 'Managed private fixture ' + (index + 1);
      phase = 'member_private_save';
      ids.push(await save(page, title));
      phase = 'member_private_reload';
      await verifyOwnReload(page, ids[index], value => { step = value; readChecks = undefined; },
        flags => { readChecks = flags; });
      step = undefined;
      readChecks = undefined;
    }
    assert(ids[0] !== ids[1], 'Private records must be distinct');
    phase = 'private_cross_reads';
    for (const [index, page] of members.entries()) await read(page, ids[1 - index], false);
  } catch {
    console.log(JSON.stringify({phase, step, status: 'failed',
      ...(phase === 'preview_claims' && claimChecks ? {checks: claimChecks} : {}),
      ...(phase === 'member_private_reload' && readChecks ? {read_checks: readChecks} : {})}));
    throw new Error('Managed private preview browser assertions failed');
  } finally {
    await Promise.all(contexts.map(context => context.close()));
  }
}

async function selfTestReadReceipts() {
  const sentinel = 'synthetic-private';
  const cases = [
    ['browser_evaluation', null, 0, null],
    ['token_acquisition', null, 0, null],
    ['fetch', sentinel, 0, null],
    ['http_status', sentinel, 403, {}],
    ['response_json', sentinel, 502, null],
    ['response_shape', sentinel, 200, { thread: null }],
    ['complete', sentinel, 200, { thread: { thread_id: sentinel } }],
  ];
  for (const [stage, token, status, body] of cases) {
    globalThis.window = { mozaiksAuth: { getAccessToken: () => token } };
    globalThis.fetch = async () => {
      if (!status) throw Error(sentinel);
      return { status, json: async () => { if (!body) throw Error(sentinel); return body; } };
    };
    const page = {
      url: () => 'http://localhost/login',
      evaluate: (fn, args) => {
        if (stage === 'browser_evaluation') throw Error(sentinel);
        return fn(args);
      },
    };
    let receipt;
    const run = read(page, sentinel, true, value => { receipt = value; });
    if (stage === 'complete') await run; else await assert.rejects(run);
    assert.equal(receipt.stage, stage);
    assert(!JSON.stringify(receipt).includes(sentinel));
    if (status) assert.equal(receipt.status_family, Math.floor(status / 100));
    if (stage === 'browser_evaluation') assert.equal(receipt.expected_route, false);
  }
}

async function selfTestReloadObserver() {
  for (const scenario of ['stable', 'absence', 'replacement', 'missing', 'throw', 'navigation']) {
    let document = { timeOrigin: 10 };
    const adapter = { getCurrentUser: async () => ({ id: 'synthetic' }), getAccessToken: () => 'synthetic' };
    let browser = { mozaiksAuth: adapter, location: { pathname: '/tasks' } };
    const evaluate = (fn, args) => new Function('window', 'performance', 'fetch', 'args',
      'return (' + fn + ')(args)')(browser, document,
      async () => ({ status: 200, json: async () => ({ thread: { thread_id: 'synthetic' } }) }), args);
    const page = {
      evaluate, reload: async () => ({ ok: () => true }),
      waitForFunction: async fn => {
        const value = await evaluate(fn);
        assert(value);
        return { jsonValue: async () => value, dispose: async () => {} };
      },
    };
    let receipt;
    const run = verifyOwnReload(page, 'synthetic', step => {
      if (step !== 'own_read_after_reload') return;
      if (scenario === 'absence') delete browser.mozaiksAuth;
      if (scenario === 'replacement') browser.mozaiksAuth = { getAccessToken: () => null };
      if (scenario === 'missing') adapter.getAccessToken = () => null;
      if (scenario === 'throw') adapter.getAccessToken = () => { throw Error('synthetic'); };
      if (scenario === 'navigation') {
        document = { timeOrigin: 11 };
        browser = { location: { pathname: '/login' } };
      }
    }, value => { receipt = value; });
    if (scenario === 'stable') await run; else await assert.rejects(run);
    assert.equal(receipt.token_ready, true);
    assert.equal(receipt.token_present, scenario === 'stable');
    assert.equal(receipt.adapter_replaced, scenario === 'replacement');
    assert.equal(receipt.getter_threw, scenario === 'throw');
    assert.equal(receipt.same_document, scenario !== 'navigation');
    assert.equal(receipt.expected_route, scenario !== 'navigation');
    assert.equal(receipt.adapter_present, !['absence', 'navigation'].includes(scenario));
    assert(!JSON.stringify(receipt).includes('synthetic'));
  }
}

async function selfTestReadiness() {
  let polls = 0;
  const ready = { timeOrigin: 10 };
  const page = { evaluate: async () => [false, { timeOrigin: undefined }, ready][polls++] };
  assert.equal(await waitForReadiness(page, () => {}, result => Number.isFinite(result?.timeOrigin),
    { timeout: 500, interval: 1 }), ready);
  assert.equal(polls, 3);
  polls = 0;
  await assert.rejects(waitForReadiness({ evaluate: async () => { polls++; return false; } },
    () => {}, result => result === true, { timeout: 30, interval: 1 }), /readiness timed out/);
  assert(polls > 0);
  await assert.rejects(waitForReadiness({ evaluate: () => new Promise(() => {}) },
    () => {}, result => result === true, { timeout: 20, interval: 1 }), /readiness timed out/);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (process.argv[2] === '--self-test') {
    await selfTestReadReceipts();
    await selfTestReloadObserver();
    await selfTestReadiness();
    process.exit(0);
  }
  let browser;
  try {
    const require = createRequire(new URL('../../web_shell/package.json', import.meta.url));
    const { chromium } = require('@playwright/test');
    const input = readFileSync(0, 'utf8');
    browser = await chromium.launch({ timeout: 15_000 });
    await checkPrivatePreview(browser, JSON.parse(input));
  } catch {
    process.exitCode = 1;
  } finally {
    await browser?.close();
  }
}
