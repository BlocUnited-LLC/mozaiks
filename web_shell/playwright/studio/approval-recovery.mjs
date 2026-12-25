// Driven by tests.helpers.studio_approval_recovery. Only the timing and loss
// of real POSTs is controlled here. Studio owns the review and all responses.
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
const context = await browser.newContext({viewport: {width: 1440, height: 960}});
const uncaught = [];
context.on('page', page => page.on('pageerror', error => {
  uncaught.push(/server has not accepted|decision/i.test(error.message) ? 'decision' : 'other');
}));
const allowed = new Set([base_url, api_url, new URL(auth_issuer).origin]);
await context.route('**/*', route => allowed.has(new URL(route.request().url()).origin)
  ? route.continue() : route.abort('blockedbyclient'));

async function checkOwner(page) {
  await page.waitForFunction(async () => Boolean((await window.mozaiksAuth?.getCurrentUser())?.id));
  return page.evaluate(async () => (await window.mozaiksAuth.getCurrentUser()).id);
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
  const stale = await context.newPage();
  await stale.goto(base_url + '/apps');
  await stale.getByRole('button', {name: 'Sign in', exact: true}).click();
  await stale.waitForURL(auth_issuer + '/protocol/openid-connect/auth**');
  const user = environment.users[0];
  await stale.getByLabel('Username or email', {exact: true}).fill(user.username);
  await stale.getByLabel('Password', {exact: true}).fill(user.password);
  await stale.getByRole('button', {name: 'Sign In', exact: true}).click();
  await stale.waitForURL(base_url + '/apps**');
  const owner = await checkOwner(stale);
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
  context.on('page', page => page.on('websocket', socket => {
    if (new URL(socket.url()).pathname === session.websocket_url) sockets.set(page, true);
  }));
  context.on('request', req => {
    if (req.method() === 'POST' && new URL(req.url()).pathname.endsWith('/start')) extraStarts.push(1);
  });
  stage = 'initial Studio chat and approval';
  await stale.goto(chat);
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
  const opened = context.waitForEvent('page');
  await stale.evaluate(url => { window.open(url, '_blank'); }, chat);
  const active = await opened;
  await active.waitForURL(url => url.pathname === new URL(chat).pathname);
  assert.equal(await checkOwner(active), owner);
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
  const result = await first.fetch({maxRetries: 0, maxRedirects: 0});
  assert.equal(result.status(), 200);
  assert.deepEqual(await result.json(), {status: 'success'});
  await first.abort('connectionreset');
  await expect(active.getByText(/server did not confirm your decision/i).first()).toBeVisible();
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
  const reopenedEvent = context.waitForEvent('page');
  await stale.evaluate(url => { window.open(url, '_blank'); }, chat);
  const reopened = await reopenedEvent;
  await reopened.waitForURL(url => url.pathname === new URL(chat).pathname);
  assert.equal(await checkOwner(reopened), owner);
  const outcome = reopened.getByText('Approved review ' + review, {exact: true});
  await expect(outcome).toBeVisible({timeout: 20000});
  assert.ok(sockets.has(reopened), 'reopened tab did not join the original workflow socket');
  await expect(approval(reopened)).toHaveCount(0);

  stage = 'stale retry in original tab';
  const retry = await queuedRoute.fetch({maxRetries: 0, maxRedirects: 0});
  assert.equal(retry.status(), 404);
  assert.match((await retry.json()).detail, /already completed/);
  await queuedRoute.fulfill({response: retry});
  await expect(stale.getByText(/review is no longer active/i).first()).toBeVisible();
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
  console.error('Studio approval recovery failed:', stage, error.name, 'line', line);
  process.exitCode = 1;
} finally {
  await browser.close();
}
