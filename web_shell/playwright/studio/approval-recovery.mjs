// Driven by tests.helpers.studio_approval_recovery. Control only delivery timing
// and connectivity. Studio owns every message, decision and response.
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { readFileSync, renameSync, writeFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { promisify } from 'node:util';
import { chromium, expect } from '@playwright/test';

const [root, launcher] = process.argv.slice(2);
const read = name => JSON.parse(readFileSync(join(root, name), 'utf8'));
const signal = (name, value = {}) => {
  writeFileSync(join(root, name + '.tmp'), JSON.stringify(value), {flag: 'wx'});
  renameSync(join(root, name + '.tmp'), join(root, name));
};
const wait = name => expect.poll(() => existsSync(join(root, name)), {
  timeout: 20000, message: 'Waiting for Studio ' + name,
}).toBe(true);
const environment = read('environment.json');
const {app_id, api_url, base_url, auth_issuer} = environment;
const workflow = 'RuntimeUIPrimitiveSmoke';
const review = randomUUID();
const approval = page => page.getByTestId('approval-action-approve');
const endpoint = '**/api/tool-call/respond';
const browser = await chromium.launch();
const uncaught = [];
const allowed = new Set([base_url, api_url, new URL(auth_issuer).origin]);

// Each client signs in normally before it navigates to a review. A popup can
// change documents mid-hydration and must not be assumed to share the owner.
async function signIn() {
  const context = await browser.newContext({viewport: {width: 1440, height: 960}});
  await context.route('**/*', route => allowed.has(new URL(route.request().url()).origin)
    ? route.continue() : route.abort('blockedbyclient'));
  const page = await context.newPage();
  page.on('pageerror', error => {
    uncaught.push(/server has not accepted|decision/i.test(error.message) ? 'decision' : 'other');
  });
  await page.goto(base_url + '/apps');
  await page.getByRole('button', {name: 'Sign in', exact: true}).click();
  await page.waitForURL(auth_issuer + '/protocol/openid-connect/auth**');
  const user = environment.users[0];
  await page.getByLabel('Username or email', {exact: true}).fill(user.username);
  await page.getByLabel('Password', {exact: true}).fill(user.password);
  await page.getByRole('button', {name: 'Sign In', exact: true}).click();
  await page.waitForURL(base_url + '/apps**');
  const identity = await page.waitForFunction(async () =>
    (await window.mozaiksAuth?.getCurrentUser())?.id || false);
  return {page, id: await identity.jsonValue()};
}

async function expectOneWarning(page, guidance) {
  const card = page.getByRole('heading', {level: 2, name: 'Confirm review ' + review, exact: true})
    .locator('xpath=ancestor::section[1]');
  const warning = card.getByRole('alert');
  await expect(warning).toHaveCount(1);
  await expect(warning).toBeVisible();
  await expect(warning).toContainText(guidance);
  await expect(page.getByText(/the server did not confirm your decision/i)).toHaveCount(1);
  await expect(page.getByText(/your decision was not applied|^this review is no longer active/i)).toHaveCount(0);
  await expect(approval(page)).toBeEnabled();
}

function holdDecision(page) {
  let resolve;
  const held = new Promise(done => { resolve = done; });
  const requests = [];
  const install = page.route(endpoint, async route => {
    if (route.request().method() !== 'POST') return route.continue();
    requests.push(route.request().postDataJSON());
    if (requests.length > 1) return route.abort();
    resolve(route);
  });
  return {held, install, requests};
}

let stage = 'Keycloak sign-in';
try {
  const {page: stale, id: owner} = await signIn();
  stage = 'authenticated workflow start';
  const session = await stale.evaluate(async ({api_url, app_id, workflow, review}) => {
    const headers = {Authorization: 'Bearer ' + await window.mozaiksAuth.getAccessToken(),
      'Content-Type': 'application/json'};
    const catalog = await fetch(api_url + '/api/workflows', {headers});
    if (!catalog.ok || !(await catalog.json()).workflows.some(w => w.name === workflow))
      throw Error('Studio smoke workflow is unavailable');
    const start = await fetch(api_url + '/api/chats/' + app_id + '/' + workflow + '/start', {
      method: 'POST', headers, body: JSON.stringify({client_request_id: review}),
    });
    if (!start.ok) throw Error('Studio start failed ' + start.status);
    return start.json();
  }, {api_url, app_id, workflow, review});
  assert.equal(session.app_id, app_id);
  assert.equal(session.user_id, owner);
  assert.equal(session.workflow_name, workflow);
  assert.equal(session.reused, false);
  assert.ok(session.chat_id);
  signal('session.json', {...session, review_id: review});
  await wait('seeded');
  const chat = base_url + '/chat/' + app_id + '/' + workflow + '?mode=workflow&chat_id=' + session.chat_id;
  const extraStarts = [];
  const sockets = new WeakMap();
  async function openChat(client) {
    assert.equal(client.id, owner);
    const page = client.page;
    page.on('websocket', socket => {
      if (new URL(socket.url()).pathname === session.websocket_url) sockets.set(page, true);
    });
    page.on('request', req => {
      if (req.method() === 'POST' && new URL(req.url()).pathname.endsWith('/start')) extraStarts.push(1);
    });
    await page.goto(chat);
    assert.equal(new URL(page.url()).pathname, new URL(chat).pathname);
    return page;
  }
  stage = 'initial Studio chat and approval';
  await openChat({page: stale, id: owner});
  await expect(stale.getByText('Review ' + review, {exact: true}).first()).toBeVisible({timeout: 20000});
  signal('connected');
  await expect(approval(stale)).toBeEnabled({timeout: 20000});

  // Queue the already-clicked stale decision before the replacement socket evicts this tab.
  stage = 'pending approval in replacement tab';
  const queued = holdDecision(stale);
  await queued.install;
  await approval(stale).click();
  await expect.poll(() => queued.requests.length).toBe(1);
  const queuedRoute = await queued.held;
  signal('held.json', {event_id: queued.requests[0].event_id});
  await wait('pending');
  console.log('First signed-in click held. Verified the pending Mongo record and live waiter.');
  stage = 'replacement client sign-in';
  const replacement = await signIn();
  // Once the request is sent, withhold the push confirmation too. A received
  // completion legitimately closes the card before the HTTP error can render.
  let disconnected = false;
  await replacement.page.routeWebSocket(url => url.pathname === session.websocket_url, client => {
    const server = client.connectToServer();
    server.onMessage(message => {
      sockets.set(replacement.page, true);
      if (!disconnected) client.send(message);
    });
  });
  stage = 'same-owner pending replay';
  const active = await openChat(replacement);
  await expect(approval(active)).toBeEnabled({timeout: 20000});
  assert.ok(sockets.has(active), 'replacement tab did not join the original workflow socket');
  const current = holdDecision(active);
  await current.install;
  await approval(active).click();
  await expect.poll(() => current.requests.length).toBe(1);
  const first = await current.held;
  const body = current.requests[0];
  assert.deepEqual(body, queued.requests[0]);
  assert.equal(body.response_data.review_id, review);
  assert.equal(body.response_data.action, 'approve');
  assert.equal(body.response_data.approved, true);
  stage = 'commit approval and drop HTTP response';
  disconnected = true;
  const result = await first.fetch({maxRetries: 0, maxRedirects: 0});
  assert.equal(result.status(), 200);
  assert.deepEqual(await result.json(), {status: 'success'});
  await first.abort('connectionreset');
  stage = 'one warning for a lost confirmation';
  await expectOneWarning(active, 'Reconnect to check the current review before retrying.');
  await wait('saved.json');
  assert.equal(read('saved.json').tool_call_id, body.event_id);
  await active.close();
  console.log('Owner reconnected to the same pending review. Saved once, HTTP confirmation lost.');

  stage = 'Studio process restart';
  await promisify(execFile)(environment.python, [launcher, 'restart-api', '--evidence-dir', root], {timeout: 155000});
  await wait('restarted.json');
  const next = read('environment.json');
  assert.equal(next.run_id, environment.run_id);
  assert.deepEqual(next.containers, environment.containers);
  assert.equal(next.api_generation, environment.api_generation + 1);
  assert.notEqual(next.api_pid, environment.api_pid);
  assert.equal(next.api_pid, read('restarted.json').pid);

  stage = 'signed-in reopen after restart';
  const returning = await signIn();
  stage = 'post-restart chat replay';
  const reopened = await openChat(returning);
  const outcome = reopened.getByText('Approved review ' + review, {exact: true});
  await expect(outcome).toBeVisible({timeout: 20000});
  assert.ok(sockets.has(reopened), 'reopened tab did not join the original workflow socket');
  await expect(approval(reopened)).toHaveCount(0);

  stage = 'stale retry in original tab';
  const retry = await queuedRoute.fetch({maxRetries: 0, maxRedirects: 0});
  assert.equal(retry.status(), 404);
  assert.match((await retry.json()).detail, /already completed/);
  await queuedRoute.fulfill({response: retry});
  stage = 'one conditional warning on the stale card';
  await expectOneWarning(stale, 'If this review is no longer active and work remains, send a message in this chat to resume');
  await expect(reopened.getByText(/the server did not confirm your decision/i)).toHaveCount(0);
  console.log('One warning on each originating card. None in the reopened chat.');
  signal('retry-finished');
  await wait('verified');
  await expect(outcome).toHaveCount(1);
  await expect(approval(reopened)).toHaveCount(0);
  assert.deepEqual([queued.requests.length, current.requests.length, extraStarts.length], [1, 1, 0]);
  console.log('Fresh Studio process replayed one outcome. Stale click denied, Mongo record unchanged.');
  stage = 'decision messaging';
  const wrong = await stale.getByText(/your decision was not applied/i).count();
  console.log('Incorrect prior-decision messages:', wrong, 'uncaught page errors:', uncaught);
  assert.equal(wrong, 0);
  assert.deepEqual(uncaught, []);
} catch (error) {
  // Login failures may include an authorization redirect. Only print the stage and local source line.
  const line = error.stack?.match(/approval-recovery\.mjs:(\d+)/)?.[1];
  const category = /context was destroyed|navigation/i.test(error.message) ? 'navigation'
    : /closed/i.test(error.message) ? 'closed' : error.name;
  console.error('Studio approval recovery failed:', stage, category, 'line', line);
  process.exitCode = 1;
} finally {
  await browser.close();
}
