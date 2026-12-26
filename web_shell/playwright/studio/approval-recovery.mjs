// Driven by tests.helpers.studio_approval_recovery. Control only delivery timing
// and connectivity. Studio owns every message, decision and response.
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { readFileSync, renameSync, writeFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { promisify } from 'node:util';
import { chromium, expect } from '@playwright/test';

const [root, launcher, scenario = 'graceful'] = process.argv.slice(2);
assert.ok(['graceful', 'ask-return', 'crash'].includes(scenario));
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

async function request(page, path, body, status = 200) {
  return page.evaluate(async ({url, body, status}) => {
    const headers = {Authorization: 'Bearer ' + await window.mozaiksAuth.getAccessToken(),
      'Content-Type': 'application/json'};
    const response = await fetch(url, {headers, method: body ? 'POST' : 'GET', body: JSON.stringify(body)});
    if (response.status !== status) throw Error('Unexpected Studio status ' + response.status);
    return response.json();
  }, {url: api_url + path, body, status});
}

async function start(client, name, target = {}) {
  const nonce = randomUUID();
  const session = await request(client.page, '/api/chats/' + app_id + '/' + name + '/start',
    {force_new: true, client_request_id: nonce, ...target});
  assert.equal(session.app_id, app_id);
  assert.equal(session.user_id, client.id);
  assert.equal(session.workflow_name, name);
  assert.equal(session.reused, false);
  assert.ok(session.chat_id);
  return {...session, nonce};
}

const frames = new Map();
const decisions = new WeakMap();
function observe(page, session) {
  const events = [];
  const posts = [];
  frames.set(page, events);
  decisions.set(page, posts);
  page.on('request', req => {
    if (req.method() === 'POST' && new URL(req.url()).pathname === '/api/tool-call/respond')
      posts.push(req.postDataJSON());
  });
  let socketCount = 0;
  page.on('websocket', ws => {
    if (new URL(ws.url()).pathname !== session.websocket_url) return;
    const socketId = ++socketCount;
    ws.on('framesent', ({payload}) => {
      if (typeof payload !== 'string' || !payload.startsWith('{')) return;
      const packet = JSON.parse(payload);
      if (packet.type === 'user.input.submit') events.push(packet);
      if (packet.type === 'chat.switch_workflow') events.push({...packet, socketId});
    });
    ws.on('framereceived', ({payload}) => {
      if (typeof payload !== 'string' || !payload.startsWith('{')) return;
      const {type, data, chat_id} = JSON.parse(payload);
      if (type === 'chat_meta' || type === 'chat.chat_meta') {
        const same = ['app_id', 'user_id', 'chat_id', 'workflow_name'].every(k => data[k] === session[k]);
        events.push({type: 'chat_meta', same, socketId});
      }
      if ((chat_id && chat_id !== session.chat_id) || (data?.chat_id && data.chat_id !== session.chat_id)) return;
      if (type === 'chat.mode_changed') events.push({type, socketId, mode: data?.mode});
      if (type === 'chat.context_switched') events.push({...data, type, socketId});
      if (type === 'chat.resume_boundary' && data?.chat_id === session.chat_id) {
        for (const event of data.ag2_resume?.events || []) {
          const tool = event.metadata?.tool_call;
          if (tool) events.push({...tool, type: 'boundary.tool_call', socketId, reason: data.resume_context?.reason});
        }
      }
      if (((type === 'chat.text' && data?.replay) || type === 'chat.stream_end') && data?.metadata?.tool_call)
        events.push({...data.metadata.tool_call, type: 'history.tool_call'});
      if (['chat.run_complete', 'chat.awaiting_reply', 'chat.tool_call', 'chat.error', 'chat.input_ack'].includes(type))
        events.push({...data, type});
    });
  });
}

function evidence() {
  // Fixed labels only. No prompts, headers, OAuth state or arbitrary exception text.
  const known = new Set(['WORKFLOW_SESSION_TERMINAL', 'CHAT_LOCK_BUSY', 'CHAT_BUSY',
    'WORKFLOW_EXECUTION_FAILED', 'WORKFLOW_MODEL_UNAVAILABLE', 'WORKFLOW_ACCESS_DENIED']);
  return Array.from(frames.values(), events => events.map(event => {
    if (event.type === 'chat.error') return known.has(event.error_code) ? event.error_code : 'error';
    if (event.type === 'chat.run_complete') return ['paused', 'completed', 'failed'].includes(event.status)
      ? event.status : 'other';
    return event.type;
  }));
}

const liveApprove = page => page.locator('[data-testid="approval-action-approve"]:not([inert] *)');
const inlineTitle = 'Approve the runtime UI primitive smoke checkpoint';
const planTitle = 'Support Triage';
async function compose(page, text) {
  const composer = page.locator('form textarea:visible');
  await expect(composer).toBeEditable();
  await composer.fill(text);
  await expect(page.getByRole('button', {name: 'Send message', exact: true})).toBeEnabled();
  await composer.press('Enter');
  const sent = () => frames.get(page).filter(e => e.type === 'user.input.submit');
  await expect.poll(() => sent().length).toBe(1);
  assert.equal(sent()[0].text, text);
  assert.ok(sent()[0].context.client_message_id);
  return sent()[0].context.client_message_id;
}

async function panel(page) {
  const region = page.getByRole('region', {name: 'Artifact output stream', exact: true});
  // A new context has no saved collapsed state. Wait for Studio to open
  // the panel rather than racing its automatic toggle with a second click.
  await expect(region).toBeVisible({timeout: 20000});
  return region;
}

async function checkPlan(page, session, active) {
  const {state, fingerprint} = read('plan-before.json');
  const meta = await request(page, '/api/chats/meta/' + app_id + '/AgentGenerator/' + session.chat_id);
  assert.equal(meta.chat_id, session.chat_id);
  assert.equal(meta.workflow_name, session.workflow_name);
  assert.equal(meta.app_id, app_id);
  assert.match(fingerprint, /^[0-9a-f]{64}$/);
  assert.equal(meta.last_artifact.tool_call_id, state.tool_call_id);
  assert.equal(meta.last_artifact.component_type, 'WorkflowPlanReview');
  assert.equal(meta.last_artifact.response_available, active);
  assert.equal(meta.last_artifact.payload.review_id, state.payload.review_id);
  assert.equal(meta.last_artifact.payload.workflow_count, 1);
}

// Check the carrier before diagnosing any missing review on return.
async function returnFromColdAsk(page, session, extraStarts) {
  const events = frames.get(page);
  const id = read('inline-before.json').state.tool_call_id;
  const matches = e => e.type === 'boundary.tool_call' && e.tool_call_id === id &&
    e.workflow_name === workflow && e.component_type === 'ApprovalCard' && e.display === 'inline' &&
    e.tool_call_status === 'pending' && e.response_available === false;
  const switches = () => events.filter(e => e.type === 'chat.switch_workflow');
  const toggle = page.locator('button[aria-label="Switch to Workflow"]:visible').first();
  await expect.poll(() => extraStarts.length > 0 || events.some(e => e.type === 'chat.mode_changed' &&
    e.mode === 'general'), {timeout: 20000}).toBe(true);
  assert.deepEqual(extraStarts, [], 'Ask started a different chat');
  const {socketId} = events.findLast(e => e.type === 'chat.mode_changed' && e.mode === 'general');
  const onSocket = e => e.socketId === socketId;
  await expect.poll(() => events.some(e => onSocket(e) && e.type === 'chat_meta' && e.same)).toBe(true);
  stage = 'typed pending boundary in the authenticated Ask tab';
  await expect.poll(() => events.some(e => onSocket(e) && matches(e)), {timeout: 20000}).toBe(true);
  await expect(toggle).toBeEnabled();
  assert.equal(switches().length, 0);
  await expect(approval(page)).toHaveCount(0);
  assert.equal(decisions.get(page).length, 0);
  stage = 'switch from Ask to the same workflow on the authenticated socket';
  await toggle.click();
  await expect.poll(() => switches().length).toBe(1);
  const request = switches()[0];
  assert.ok(onSocket(request));
  assert.equal(request.chat_id, session.chat_id);
  const ack = e => onSocket(e) && e.type === 'chat.context_switched' &&
    e.from_chat_id === session.chat_id && e.to_chat_id === session.chat_id &&
    e.app_id === app_id && e.workflow_name === workflow;
  await expect.poll(() => events.filter(ack).length).toBe(1);
  const index = events.findIndex(ack);
  assert.ok(index > events.indexOf(request));
  const replayed = () => events.slice(index + 1).filter(e =>
    onSocket(e) && matches(e) && e.reason === 'client_resume').length;
  stage = 'one scoped replay and one inactive review after Ask return';
  const saved = page.getByRole('log').getByRole('region', {name: 'Inactive saved review', exact: true});
  try {
    await expect(saved).toHaveCount(1, {timeout: 10000});
    await expect.poll(replayed).toBe(1);
    await expect.poll(() => new URL(page.url()).searchParams.get('chat_id')).toBe(session.chat_id);
  } finally {
    console.log('Cold Ask return evidence', {
      switches: switches().length, requested: request.replay_on_switch === true, replayed: replayed(),
      saved: await saved.count(), actionable: await liveApprove(page).count(),
      submissions: events.filter(e => e.type === 'user.input.submit').length, posts: decisions.get(page).length,
    });
  }
  assert.equal(request.replay_on_switch, true);
  assert.equal(switches().length, 1);
  await expect(liveApprove(page)).toHaveCount(0);
  return replayed;
}

async function retryAfterCrash(page, session, firstId, text) {
  const events = frames.get(page);
  const attempts = () => events.filter(e => e.type === 'user.input.submit');
  const refused = () => events.filter(e => e.type === 'chat.error' && e.chat_id === session.chat_id &&
    e.error_code === 'CHAT_LOCK_BUSY' && e.delivery_state === 'refused' && e.client_message_id === firstId);
  await expect.poll(() => refused().length, {timeout: 20000}).toBe(1);
  signal('crash-refused', {chat_id: session.chat_id});
  const composer = page.locator('form textarea:visible');
  const send = page.getByRole('button', {name: 'Send message', exact: true});
  await expect(page.locator('aside[role="status"]').filter({hasText: 'Your message wasn’t sent.'})).toBeVisible();
  await expect(composer).toHaveValue(text);
  await expect(send).toBeEnabled();
  await expect(liveApprove(page)).toHaveCount(0);
  // The old owner cannot renew. Wait for its actual recorded expiry, not a UI timeout.
  await expect.poll(() => existsSync(join(root, 'retry-ready')), {timeout: 75000}).toBe(true);
  assert.equal(attempts().length, 1);
  assert.equal(refused().length, 1);
  assert.equal(events.filter(e => e.type === 'chat.input_ack').length, 0);
  assert.equal(decisions.get(page).length, 1); // only the deliberate stale denial
  await expect(composer).toHaveValue(text);
  await expect(liveApprove(page)).toHaveCount(0);
  await expect(send).toBeEnabled();
  await send.click(); // The original draft must have survived.
  await expect.poll(() => attempts().length).toBe(2);
  const retry = attempts()[1];
  assert.equal(retry.text, text);
  assert.ok(retry.context.client_message_id);
  assert.notEqual(retry.context.client_message_id, firstId);
  console.log('Crash refusal retained the draft. One explicit retry sent after measured lease expiry.');
  return retry.context.client_message_id;
}

const missingReviews = [];
async function inactive(page, key, region, title) {
  const {state} = read(key + '-before.json');
  const meta = () => frames.get(page).filter(e => e.type === 'chat_meta');
  await expect.poll(() => meta().length, {timeout: 20000}).toBeGreaterThan(0);
  assert.ok(meta().every(e => e.same));
  assert.equal(new URL(page.url()).searchParams.get('chat_id'), read(key + '.json').chat_id);
  if (key === 'inline') {
    const matched = () => frames.get(page).filter(e => e.tool_call_id === state.tool_call_id &&
      ['chat.tool_call', 'history.tool_call'].includes(e.type));
    await expect.poll(() => matched().length, {timeout: 20000}).toBeGreaterThan(0);
    assert.ok(matched().every(e => e.response_available === false && e.component_type === 'ApprovalCard'));
    const attached = () => frames.get(page).filter(e => e.type === 'boundary.tool_call'
      && e.tool_call_id === state.tool_call_id);
    await expect.poll(() => attached().length).toBeGreaterThan(0);
    assert.ok(attached().every(e => e.response_available === false && e.tool_call_status === 'pending'
      && e.component_type === 'ApprovalCard' && e.workflow_name === workflow && e.display === 'inline'));
    console.log('Matched original inactive inline event on its socket:', matched().map(e => e.type));
  }
  const saved = region.getByRole('region', {name: 'Inactive saved review', exact: true});
  try {
    await expect(saved).toHaveCount(1, {timeout: 20000});
  } catch (error) {
    // Collect the independent stale-denial and resume results on this exact
    // inactive event even if its card is missing. This still fails the run.
    if (key !== 'inline' || await saved.count() !== 0) throw error;
    missingReviews.push(key);
    console.error('Missing inline card after confirmed inactive replay.');
  }
  const inert = saved.locator(':scope > div[inert][aria-disabled=true]');
  if (!missingReviews.includes(key)) {
    await expect(saved).toBeVisible();
    await expect(saved.locator(':scope > p[role=status]')).toContainText('request a fresh review');
    await expect(inert.locator('h2')).toHaveText(title);
    await expect(approval(inert)).toBeVisible();
  }
  await expect(liveApprove(page)).toHaveCount(0);
  assert.equal(decisions.get(page).length, 0);
  assert.equal(frames.get(page).filter(e => e.type === 'user.input.submit').length, 0);
  const response_data = {action: 'approve', approved: true, status: 'submitted'};
  if (key === 'plan') {
    await expect(inert.locator('summary')).toHaveText('Workflow diagram');
    response_data.review_id = state.payload.review_id;
  }
  const denied = await request(page, '/api/tool-call/respond',
    {event_id: state.tool_call_id, response_data}, 404);
  assert.match(denied.detail, /event not found or already completed/);
  assert.equal(decisions.get(page).length, 1);
  signal(key + '-denied');
  await wait(key + '-unchanged');
  if (!missingReviews.includes(key)) await expect(saved).toBeVisible();
  await expect(liveApprove(page)).toHaveCount(0);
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
  const extraStarts = [];
  const sockets = new WeakMap();
  async function openChat(client, target = session, mode = 'workflow') {
    const chat = base_url + '/chat/' + app_id + '/' + target.workflow_name + '?mode=' + mode + '&chat_id=' + target.chat_id;
    assert.equal(client.id, owner);
    const page = client.page;
    page.on('websocket', socket => {
      if (new URL(socket.url()).pathname === target.websocket_url) sockets.set(page, true);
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

  stage = 'start the real AG2 smoke workflow with scripted provider HTTP';
  const intakeClient = await signIn();
  const inline = await start(intakeClient, workflow);
  assert.notEqual(inline.chat_id, session.chat_id);
  inline.intake = 'Review checkpoint ' + inline.nonce;
  signal('inline.json', inline);
  observe(intakeClient.page, inline);
  const intake = await openChat(intakeClient, inline);
  stage = 'AG2 intake pause';
  await expect.poll(() => frames.get(intake).some(event => event.type === 'chat.awaiting_reply' ||
    (event.type === 'chat.run_complete' && event.awaiting_user_input)), {timeout: 20000}).toBe(true);
  await expect(intake.getByText('What should we review?', {exact: true})).toBeVisible();
  stage = 'leave the actual inline review unanswered';
  const intakeId = await compose(intake, inline.intake);
  await expect(intake.getByRole('heading', {name: inlineTitle, exact: true})).toBeVisible({timeout: 20000});
  await approval(intake).click({trial: true});
  signal('inline-visible');
  await wait('inline-before.json');
  assert.equal(decisions.get(intake).length, 0);
  assert.equal(frames.get(intake).filter(e => e.type === 'chat.input_ack' &&
    e.client_message_id === intakeId && e.status === 'accepted').length, 1);
  assert.ok(sockets.has(intake));
  await intake.close();
  console.log('Unanswered inline review has a live waiter and one durable pending AG2 turn.');

  stage = 'signed-in draft and build-bound plan review';
  const planClient = await signIn();
  assert.equal(planClient.id, owner);
  const {app: draft} = await request(planClient.page, '/api/studio/apps', {name: planTitle});
  assert.equal(draft.chat_app_id, app_id);
  assert.equal(draft.owner_user_id, owner);
  assert.equal(draft.lifecycle_state, 'draft');
  assert.ok(draft.build_registry_id && draft.app_id);
  signal('draft.json', draft);
  await wait('source.json');
  const plan = await start(planClient, 'AgentGenerator', {
    build_registry_id: draft.build_registry_id, source_chat_id: read('source.json').chat,
  });
  signal('plan.json', plan);
  await wait('plan-seeded');
  observe(planClient.page, plan);
  const bound = await openChat(planClient, plan);
  await expect(bound.getByText('Review the triage workflow.', {exact: true}).first()).toBeVisible({timeout: 20000});
  assert.ok(sockets.has(bound));
  signal('plan-connected');
  stage = 'leave interactive WorkflowPlanReview unanswered';
  const artifact = await panel(bound);
  await expect(artifact.getByRole('heading', {name: planTitle, exact: true})).toBeVisible({timeout: 20000});
  await expect(artifact.locator('summary')).toHaveText('Workflow diagram');
  await approval(artifact).click({trial: true});
  signal('plan-visible');
  await wait('plan-before.json');
  await checkPlan(bound, plan, true);
  assert.equal(decisions.get(bound).length, 0);
  await bound.close();
  console.log('Owned AgentGenerator binding, selection fingerprint and pending plan event verified.');
  // Keep the pre-expiry window for the live socket and Mongo checks.
  const crashPlan = scenario === 'crash' ? await signIn() : null;
  const crashInline = scenario === 'crash' ? await signIn() : null;
  signal('restart-requested');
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

  stage = 'reopen the unanswered plan in a fresh authenticated context';
  const planUser = crashPlan ?? await signIn();
  observe(planUser.page, plan);
  const savedPlan = await openChat(planUser, plan);
  await inactive(savedPlan, 'plan', await panel(savedPlan), planTitle);
  assert.ok(sockets.has(savedPlan));
  await checkPlan(savedPlan, plan, false);
  await savedPlan.close();
  console.log('WorkflowPlanReview reopened inert. Stale event refused, binding and Mongo snapshot unchanged.');

  stage = 'reopen the unanswered inline review without triggering AG2';
  const resumeUser = crashInline ?? await signIn();
  observe(resumeUser.page, inline);
  if (scenario === 'ask-return') {
    stage = 'fresh authenticated Ask tab, no prior workflow transcript';
    assert.equal(await resumeUser.page.evaluate(key =>
      localStorage.getItem(key) === null && sessionStorage.getItem(key) === null,
    'mozaiks.workflow_transcript_snapshot.' + inline.chat_id), true);
  }
  const resumed = await openChat(resumeUser, inline, scenario === 'ask-return' ? 'ask' : 'workflow');
  let askReplays;
  if (scenario === 'ask-return') {
    stage = 'Ask joined the original authenticated workflow socket without starting a new chat';
    askReplays = await returnFromColdAsk(resumed, inline, extraStarts);
  }
  await inactive(resumed, 'inline', resumed.getByRole('log'), inlineTitle);
  assert.ok(sockets.has(resumed));
  if (scenario === 'ask-return') assert.equal(askReplays(), 1);
  console.log('Stale inline event refused, original pending turn and Mongo snapshot unchanged.');
  stage = 'explicit composer resume of the durable turn';
  const text = 'Resume this checkpoint and request a fresh review.';
  const firstId = await compose(resumed, text);
  if (scenario === 'crash') stage = 'pre-expiry refusal, retained draft and explicit retry';
  const resumeId = scenario === 'crash' ? await retryAfterCrash(resumed, inline, firstId, text) : firstId;
  const fresh = liveApprove(resumed);
  const refused = () => frames.get(resumed).some(e => e.type === 'chat.error'
    && e.error_code === 'CHAT_LOCK_BUSY' && e.chat_id === inline.chat_id
    && e.delivery_state === 'refused' && e.client_message_id === resumeId);
  await expect.poll(async () => refused() || await fresh.count() === 1, {timeout: 20000}).toBe(true);
  if (refused()) {
    signal('lock-refused', {chat_id: inline.chat_id});
    await wait('lease-refused.json');
    assert.fail('The resumed input was refused with CHAT_LOCK_BUSY');
  }
  await expect(fresh).toHaveCount(1);
  await expect(fresh).toBeEnabled();
  await expect(fresh.locator('xpath=ancestor::section[1]').locator('h2')).toHaveText(inlineTitle);
  signal('fresh-visible');
  await wait('fresh.json');
  const {event} = read('fresh.json');
  assert.notEqual(event, read('inline-before.json').state.tool_call_id);
  stage = 'approve only the newly issued inline event';
  const submitted = resumed.waitForResponse(response => response.request().method() === 'POST' &&
    new URL(response.url()).pathname === '/api/tool-call/respond');
  await fresh.click();
  const ack = await submitted;
  assert.equal(ack.status(), 200);
  assert.deepEqual(await ack.json(), {status: 'success'});
  const posted = ack.request().postDataJSON();
  assert.equal(posted.event_id, event);
  assert.equal(posted.response_data.action, 'approve');
  assert.equal(posted.response_data.approved, true);
  stage = 'verify one actual downstream emission and terminal settlement';
  const terminal = () => frames.get(resumed).filter(e => e.type === 'chat.run_complete' && e.status === 'completed');
  await expect.poll(() => terminal().length, {timeout: 20000}).toBe(1);
  assert.equal(terminal()[0].run_completed, true);
  assert.equal(terminal()[0].awaiting_user_input, false);
  signal('terminal');
  await wait('resumed');
  assert.equal(terminal().length, 1);
  assert.equal(frames.get(resumed).filter(e => e.type === 'chat.tool_call' &&
    e.component_type === 'DiagramViewer' && e.awaiting_response === false).length, 1);
  assert.equal(decisions.get(resumed).length, 2);
  assert.equal(frames.get(resumed).filter(e => e.type === 'chat.input_ack').length, 0);
  await expect.poll(() => frames.get(resumed).filter(e => e.type === 'chat.error' &&
    e.error_code === 'WORKFLOW_SESSION_TERMINAL' && e.delivery_state === 'refused' &&
    e.client_message_id === resumeId).length).toBe(1);
  assert.equal(frames.get(resumed).filter(e => e.type === 'user.input.submit').length, scenario === 'crash' ? 2 : 1);
  if (scenario === 'crash') {
    assert.equal(frames.get(resumed).filter(e => e.type === 'chat.error' &&
      e.error_code === 'CHAT_LOCK_BUSY' && e.client_message_id === firstId).length, 1);
  }
  if (scenario === 'ask-return') {
    assert.equal(askReplays(), 1);
    assert.equal(frames.get(resumed).filter(e => e.type === 'chat.switch_workflow').length, 1);
  }
  await expect(liveApprove(resumed)).toHaveCount(0);
  assert.deepEqual(extraStarts, []);
  assert.deepEqual(uncaught, []);
  console.log('Explicit resume issued a fresh live event. Accepted once, one diagram and terminal completion.');
  console.log('Recovery settled the pending turn without adding another user turn to the AG2 channel.');
  stage = 'every unanswered review was visible and inactive before resume';
  assert.deepEqual(missingReviews, []);
} catch (error) {
  // Login failures may include an authorization redirect. Only print the stage and local source line.
  const line = error.stack?.match(/approval-recovery\.mjs:(\d+)/)?.[1];
  const category = /context was destroyed|navigation/i.test(error.message) ? 'navigation'
    : /closed/i.test(error.message) ? 'closed' : error.name;
  console.error('Studio approval recovery failed:', stage, category, 'line', line);
  console.error('Studio workflow frames', JSON.stringify(evidence()));
  process.exitCode = 1;
} finally {
  await browser.close();
}
