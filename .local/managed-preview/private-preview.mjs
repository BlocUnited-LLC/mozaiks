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

async function checkClaims(page, actor, issuer, clientId, apiAudience) {
  const matches = await page.evaluate(async ({ email, issuer, clientId, apiAudience }) => {
    const token = await window.mozaiksAuth.getAccessToken();
    const part = token.split('.')[1].replaceAll('-', '+').replaceAll('_', '/');
    const claims = JSON.parse(atob(part));
    const audience = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
    return claims.iss === issuer && claims.azp === clientId && audience.includes(apiAudience)
      && (claims.roles === 'user' || (Array.isArray(claims.roles) && claims.roles.length === 1 && claims.roles[0] === 'user'))
      && claims.email === email && claims.email_verified === true
      && typeof claims.sub === 'string' && claims.sub.length > 0;
  }, { email: actor.email, issuer: issuer.href, clientId, apiAudience });
  assert(matches, 'Preview issuer, audience or verified email mismatch');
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

async function read(page, id, expected) {
  const { status, body } = await action(page, '/api/modules/messages/get_thread', { thread_id: id });
  assert(status === 200, 'Unexpected private-read status');
  assert(expected ? body.thread?.thread_id === id : body.thread === null
    && Array.isArray(body.messages) && body.messages.length === 0, 'Unexpected private-read result');
}

export async function checkPrivatePreview(browser, fixture) {
  const preview = loopback(fixture.preview);
  const issuer = loopback(fixture.issuer);
  const actors = [fixture.owner, ...fixture.members];
  assert(actors.length === 3 && new Set(actors.map(actor => actor.email)).size === 3);
  const contexts = [];
  let phase = 'browser_setup';
  let step;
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
      await checkClaims(page, actor, issuer, fixture.clientId, fixture.apiAudience);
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
      await page.reload();
      await page.waitForFunction(async () => Boolean((await window.mozaiksAuth?.getCurrentUser())?.id));
      await read(page, ids[index], true);
    }
    assert(ids[0] !== ids[1], 'Private records must be distinct');
    phase = 'private_cross_reads';
    for (const [index, page] of members.entries()) await read(page, ids[1 - index], false);
  } catch {
    console.log(JSON.stringify({phase, step, status: 'failed'}));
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
