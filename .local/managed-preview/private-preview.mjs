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
  await page.waitForFunction(async () => Boolean((await window.mozaiksAuth?.getCurrentUser())?.id));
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

async function read(page, id, expected, report = () => {}) {
  const { status, body } = await action(page, '/api/modules/messages/get_thread', { thread_id: id });
  const httpOk = status === 200;
  const resultOk = expected ? body?.thread?.thread_id === id : body?.thread === null
    && Array.isArray(body.messages) && body.messages.length === 0;
  report({ http_ok: httpOk, result_ok: resultOk });
  assert(httpOk, 'Unexpected private-read status');
  assert(resultOk, 'Unexpected private-read result');
}

export async function verifyOwnReload(page, id, setStep, report) {
  setStep('own_read_before_reload');
  await read(page, id, true, report);
  setStep('reload_document');
  const response = await page.reload();
  assert(response?.ok(), 'Unexpected reload document status');
  setStep('reload_session');
  await page.waitForFunction(async () => Boolean((await window.mozaiksAuth?.getCurrentUser())?.id));
  setStep('reload_token');
  await page.waitForFunction(async () => {
    const token = await window.mozaiksAuth?.getAccessToken();
    return typeof token === 'string' && token.length > 0;
  });
  setStep('own_read_after_reload');
  await read(page, id, true, report);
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

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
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
