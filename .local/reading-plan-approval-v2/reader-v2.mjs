import assert from 'node:assert/strict';
import { statfsSync } from 'node:fs';

async function milestone(phase, action) {
  try {
    const result = await action();
    console.log(JSON.stringify({phase, status: 'passed'}));
    return result;
  } catch (error) {
    const message = typeof error?.message === 'string' ? error.message : '';
    const category = error?.name === 'TimeoutError' ? 'timeout'
      : /\b(?:net::ERR_ABORTED|NS_BINDING_ABORTED)\b/.test(message) ? 'navigation-aborted'
      : error?.name === 'TargetClosedError' || message.includes('Target page, context or browser has been closed') ? 'target-closed'
      : error?.name === 'AssertionError' ? 'assertion' : 'error';
    console.log(JSON.stringify({phase, status: 'failed', category}));
    throw error;
  }
}

const books = ['fixture-reader-a-book', 'fixture-reader-b-book'];
const markers = ['SYNTHETIC_BOOK_MARKER_A', 'SYNTHETIC_BOOK_MARKER_B'];

const seedRoles = ['owner', 'reader_a', 'reader_b'];

function seedHttp(phase, status) {
  if (Number.isInteger(status) && status >= 100 && status <= 599) {
    console.log(JSON.stringify({phase, httpStatus: status}));
  }
}

async function signIn(browser, origin, issuer, identity, seedRole, observePage) {
  const step = (name, run) => seedRole ? milestone('v2_seed_' + seedRole + '_' + name, run) : run();
  const {context, page} = await step('context', async () => {
    const context = await browser.newContext();
    return {context, page: await context.newPage()};
  });
  observePage?.(page, context);
  await step('navigation', async () => {
    const response = await page.goto(origin + '/login', {timeout: 9000, waitUntil: 'domcontentloaded'});
    if (seedRole) seedHttp('v2_seed_' + seedRole + '_navigation', response?.status());
  });
  await step('login', async () => {
    await page.getByRole('button', {name: 'Sign in', exact: true}).click({timeout: 8000});
    const authorization = new URL(issuer + '/protocol/openid-connect/auth');
    await page.waitForURL(url => url.origin === authorization.origin && url.pathname === authorization.pathname,
      {timeout: 8000, waitUntil: 'domcontentloaded'});
    await page.locator('#username').fill(identity.username, {timeout: 5000});
    await page.locator('#password').fill(identity.password, {timeout: 5000});
  });
  await step('token', async () => {
    const exchange = page.waitForResponse(response => response.url() === issuer + '/protocol/openid-connect/token'
      && response.request().method() === 'POST', {timeout: 10000});
    const [tokenResponse] = await Promise.all([exchange, page.locator('#kc-login').click({timeout: 5000})]);
    const status = tokenResponse.status();
    if (seedRole) seedHttp('v2_seed_' + seedRole + '_token', status);
    assert.equal(status, 200);
  });
  await step('identity', async () => {
    await page.waitForURL(url => url.origin === origin && url.pathname === '/books', {timeout: 10000});
    await assertIdentity(page, origin, identity.subject);
  });
  return {context, page};
}

export async function assertIdentity(page, origin, subject, {
  pathname = '/books', requireToken = false, timeout = 6000,
} = {}) {
  assert(typeof subject === 'string' && subject.length > 0);
  // Playwright polls the predicate synchronously. A Promise resolving to false
  // is a truthy object. Await the authenticated identity separately.
  await page.waitForFunction(({expectedOrigin, pathname}) =>
    location.origin === expectedOrigin && location.pathname === pathname
      && typeof window.mozaiksAuth?.getCurrentUser === 'function',
  {expectedOrigin: origin, pathname}, {timeout});
  const matched = await page.evaluate(async ({expectedOrigin, pathname, expectedSubject, requireToken}) => {
    const auth = window.mozaiksAuth;
    const user = await auth?.getCurrentUser?.();
    return location.origin === expectedOrigin && location.pathname === pathname
      && user?.id === expectedSubject && (!requireToken || Boolean(await auth.getAccessToken()));
  }, {expectedOrigin: origin, pathname, expectedSubject: subject, requireToken});
  assert.equal(matched, true, 'Reading List reader session mismatch');
}

function action(page, name, fields, timeout = 4000, observeLimit = false) {
  return page.evaluate(async ({name, fields, timeout, observeLimit}) => {
    const token = await window.mozaiksAuth.getAccessToken();
    if (!token) throw new Error('missing reader session');
    const url = new URL('/api/modules/books/' + name, location.origin);
    const headers = {Authorization: 'Bearer ' + token};
    const method = name === 'get_plan' ? 'GET' : 'POST';
    if (method === 'GET') url.searchParams.set('book_id', fields.book_id);
    else headers['Content-Type'] = 'application/json';
    const response = await fetch(url, {method, headers, redirect: 'error',
      body: method === 'POST' ? JSON.stringify(fields) : undefined, signal: AbortSignal.timeout(timeout)});
    const result = {status: response.status};
    if (observeLimit && response.status !== 200) await response.body?.cancel();
    else result.data = await response.json();
    if (observeLimit) {
      result.limits = {};
      for (const [key, header] of Object.entries({
        retry_after: 'Retry-After', limit: 'X-RateLimit-Limit',
        remaining: 'X-RateLimit-Remaining', reset: 'X-RateLimit-Reset',
      })) {
        const raw = response.headers.get(header);
        if (raw && /^[0-9]{1,9}$/.test(raw)) result.limits[key] = Number(raw);
      }
    }
    return result;
  }, {name, fields, timeout, observeLimit});
}

export async function diagnoseReloadStep(page, origin, step, report, run) {
  const receive = response => {
    const request = response.request();
    if (request.method() !== 'GET') return;
    const url = new URL(response.url());
    if (url.origin !== origin) return;
    const isBooksRead = url.pathname === '/api/modules/books/list_owned_books';
    if (!isBooksRead && (!(step === 'navigation' || step === 'reload') || url.pathname !== '/books'
        || !request.isNavigationRequest() || request.frame() !== page.mainFrame())) return;
    const limits = {};
    const headers = response.headers();
    for (const [name, header] of Object.entries({
      retry_after: 'retry-after', limit: 'x-ratelimit-limit',
      remaining: 'x-ratelimit-remaining', reset: 'x-ratelimit-reset',
    })) {
      const raw = headers[header];
      if (typeof raw === 'string' && /^[0-9]{1,9}$/.test(raw)) limits[name] = Number(raw);
    }
    report(isBooksRead ? 'read' : step, 'headers', response.status(), limits);
  };
  if (!report) return run();
  page.on('response', receive);
  try {
    let result;
    try {
      result = await run();
    } catch (error) {
      const kind = step === 'session' ? 'session'
        : error?.name === 'TimeoutError' ? 'timeout'
        : step === 'read' ? 'evaluation' : 'navigation';
      report(step, kind);
      throw error;
    }
    report(step, 'passed');
    return result;
  } finally {
    page.off('response', receive);
  }
}

async function assertVisiblePlan(page, ownPlan, peerPlan) {
  assert.notEqual(ownPlan, peerPlan);
  await page.getByText(ownPlan, {exact: true}).filter({visible: true})
    .waitFor({state: 'visible', timeout: 6000});
  assert.equal(await page.getByText(peerPlan, {exact: true}).filter({visible: true}).count(), 0);
}

export function classifyBooksPayload(target, value, ownMarker, peerMarker) {
  if (target === 'schema') {
    const section = Array.isArray(value?.sections) && value.sections.find(item => item?.id === 'owned-books');
    const binding = section?.primitive === 'DataTable'
      && section.config?.api_endpoint === '/api/modules/books/list_owned_books'
      && section.config?.data_key === 'items';
    const column = Array.isArray(section?.config?.columns) && section.config.columns.some(item =>
      item?.key === 'reading_plan' && item.label === 'Saved plan' && item.type === 'text');
    return {identity: value?.name === 'books' && value?.route === '/books', binding: Boolean(binding), column: Boolean(column)};
  }
  if (!Array.isArray(value?.items)) return {envelope: 'unexpected'};
  if (value.items.length > 8) return {envelope: 'over_limit'};
  const own = value.items.find(row => row?.marker === ownMarker);
  const peer = value.items.some(row => row?.marker === peerMarker);
  const cell = !own ? 'no_row' : !Object.hasOwn(own, 'reading_plan') ? 'missing'
    : own.reading_plan === null ? 'null' : typeof own.reading_plan !== 'string' ? 'wrong_type'
    : own.reading_plan.trim() === '' ? 'empty' : 'text';
  return {envelope: 'items', rows: value.items.length, own: Boolean(own), peer, cell};
}

async function inspectBooksBody(response, entry, emit, markers) {
  const maxBytes = 65536;
  let timer;
  try {
    const length = Number(response.headers()['content-length'] ?? 0);
    if (length > maxBytes) {
      emit({...entry, event: 'body_unavailable', reason: 'size'});
      return;
    }
    const bytes = await Promise.race([
      response.body(),
      new Promise(resolve => {timer = setTimeout(resolve, 750);}),
    ]);
    if (!bytes || bytes.length > maxBytes) {
      emit({...entry, event: 'body_unavailable', reason: bytes ? 'size' : 'timeout'});
      return;
    }
    let payload;
    try {payload = JSON.parse(bytes.toString('utf8'));}
    catch {emit({...entry, event: 'body_unavailable', reason: 'json'}); return;}
    emit({...entry, event: 'shape', ...classifyBooksPayload(entry.target, payload, ...markers)});
  } catch {
    emit({...entry, event: 'body_unavailable', reason: 'read'});
  } finally {
    clearTimeout(timer);
  }
}

function usedMiB(dir) {
  const {blocks, bfree, bsize} = statfsSync(dir);
  return Math.ceil((blocks - bfree) * bsize / 1048576);
}

// Emit only classifications. No URLs, console messages, page text or book values leave the browser.
function traceBrowser(page, origin, emit) {
  let view = 'initial';
  const seen = new Set();
  const started = performance.now();
  const signal = (kind, code = 0, remaining = null) => {
    const key = [view, kind, code].join('/');
    if (seen.has(key) || seen.size >= 48) return;
    seen.add(key);
    emit({view, event: 'signal', kind, code, remaining, ms: Math.round(performance.now() - started)});
  };
  const resource = req => {
    const url = new URL(req.url());
    if (url.origin !== origin) return 'external';
    const path = url.pathname;
    if (path === '/api/shell-config') return 'shell';
    if (path === '/api/theme-config' || path.startsWith('/api/themes/')) return 'theme';
    if (path === '/api/me') return 'me';
    if (path.startsWith('/api/modules/books/')) return 'books';
    if (path === '/api/pages/books') return 'schema';
    if (path.startsWith('/api/')) return 'api';
    if (req.resourceType() === 'document') return 'document';
    if (req.resourceType() === 'script') return 'script';
    return 'asset';
  };
  const response = res => {
    const kind = resource(res.request());
    const remaining = res.headers()['x-ratelimit-remaining'];
    if (kind === 'script' && res.status() === 200) {
      const type = res.headers()['content-type'] || '';
      if (!/javascript|ecmascript|json|wasm/i.test(type)) signal(type.includes('html') ? 'mime_html' : 'mime_other');
    }
    if (res.status() >= 400 || ['shell','theme','me','schema','books'].includes(kind)) {
      signal(kind, res.status(), /^[0-9]{1,4}$/.test(remaining) ? Number(remaining) : null);
    }
  };
  const knownErrors = new Set([
    'aborted', 'connection_refused', 'connection_closed', 'connection_reset',
    'connection_aborted', 'insufficient_resources', 'out_of_memory', 'cache_miss',
    'failed', 'file_not_found', 'content_length_mismatch', 'invalid_chunked_encoding',
    'empty_response', 'timed_out', 'network_changed', 'http_response_code_failure',
    'blocked_by_response', 'blocked_by_client', 'address_unreachable',
  ]);
  const failed = req => {
    signal(resource(req));
    if (req.resourceType() !== 'script') return;
    const category = req.failure()?.errorText?.match(/^net::ERR_([A-Z_]+)/)?.[1]?.toLowerCase();
    signal(knownErrors.has(category) ? 'net_' + category : 'net_other');
    const path = new URL(req.url()).pathname;
    const script = path === '/main.jsx' ? 'main' : path === '/App.jsx' ? 'app'
      : path.startsWith('/@vite/') ? 'vite' : path.includes('react') ? 'react'
      : path.includes('node_modules/') ? 'deps' : path.includes('workflow') ? 'workflow'
      : path.endsWith('.css') ? 'css' : path.startsWith('/@fs/') ? 'fs'
      : path.startsWith('/assets/') ? 'asset' : 'unknown';
    signal('script_' + script);
  };
  const pageError = error => {
    const text = String(error.message);
    if (/dynamically imported module|importing a module|chunk/i.test(text)) signal('module_error');
    else if (/minified react error|maximum update depth|rendered (more|fewer) hooks/i.test(text)) signal('react_error');
    else signal('page_error');
  };
  const navigated = frame => {
    if (frame !== page.mainFrame()) return;
    const url = new URL(frame.url());
    const known = {'/books': 'at_books', '/login': 'at_login', '/auth/callback': 'at_callback'};
    signal(url.origin === origin ? known[url.pathname] || 'at_other' : 'at_issuer');
  };
  const message = entry => {
    if (entry.type() !== 'error') return;
    const text = entry.text();
    if (/mime type/i.test(text)) signal('bad_mime');
    else if (/content security policy/i.test(text)) signal('csp_error');
    else if (/cors policy/i.test(text)) signal('cors_error');
    else if (/failed to load resource/i.test(text)) signal('resource_error');
    else if (/preload|module script/i.test(text)) signal('load_error');
    else signal('console_error');
  };
  // Numeric high-water marks only, inside this disposable browser namespace.
  let tmp = 0, shm = 0;
  const sample = () => {
    tmp = Math.max(tmp, usedMiB('/tmp'));
    shm = Math.max(shm, usedMiB('/dev/shm'));
  };
  const reportSpace = () => {
    sample();
    emit({view, event: 'space', tmp, shm});
    tmp = shm = 0;
  };
  const sampling = setInterval(sample, 10);
  const listeners = {response, requestfailed: failed, pageerror: pageError, framenavigated: navigated, console: message};
  for (const [event, handler] of Object.entries(listeners)) page.on(event, handler);
  return {
    reload() { reportSpace(); view = 'reload'; },
    async close() {
      clearInterval(sampling);
      reportSpace();
      for (const [event, handler] of Object.entries(listeners)) page.off(event, handler);
      const states = await page.evaluate(() => {
        const text = document.body?.innerText?.trim() || '';
        const states = [text ? 'body' : 'blank'];
        if (document.querySelector('vite-error-overlay')) states.push('vite_overlay');
        if (document.querySelector('#root')?.childElementCount) states.push('mounted');
        if (document.querySelector('[role="alert"]')) states.push('alert');
        if (document.querySelector('[role="status"]')) states.push('status');
        if (document.querySelector('button')) states.push('button');
        if (window.mozaiksAuth) states.push('auth_adapter');
        if (text.includes('Loading app…')) states.push('loading_app');
        if (text.includes('Sign in')) states.push('sign_in');
        if (text.includes('Reading List')) states.push('title');
        if (text.includes('You do not have access')) states.push('denied');
        return states;
      }).catch(() => ['closed']);
      for (const state of states) signal(state);
    },
  };
}

export function observeBooksViews(page, origin, emit, expectedMarkers) {
  let view = 'initial';
  let freshList = false;
  const pending = new WeakMap();
  const inspections = [];
  const inspected = new Map();
  const request = req => {
    if (req.method() !== 'GET') return;
    const url = new URL(req.url());
    if (url.origin !== origin) return;
    const target = {'/api/pages/books': 'schema', '/api/modules/books/list_owned_books': 'list'}[url.pathname];
    if (!target) return;
    const entry = {view, target};
    pending.set(req, entry);
    emit({...entry, event: 'start'});
  };
  const response = res => {
    const entry = pending.get(res.request());
    if (!entry) return;
    if (entry.view === 'reload' && entry.target === 'list' && res.status() === 200) freshList = true;
    emit({...entry, event: 'response', status: res.status()});
    if (!expectedMarkers || res.status() !== 200) return;
    const key = entry.view + ':' + entry.target;
    const count = inspected.get(key) ?? 0;
    if (count >= 3) return;
    inspected.set(key, count + 1);
    inspections.push(inspectBooksBody(res, entry, emit, expectedMarkers));
  };
  const failed = req => {
    const entry = pending.get(req);
    if (!entry) return;
    const message = req.failure()?.errorText || '';
    const category = /ERR_ABORTED|NS_BINDING_ABORTED/.test(message) ? 'aborted'
      : /TIMED_OUT|TIMEOUT/.test(message) ? 'timeout' : 'network';
    emit({...entry, event: 'failed', category});
  };
  page.on('request', request);
  page.on('response', response);
  page.on('requestfailed', failed);
  return {
    reload: () => { view = 'reload'; },
    freshList: () => freshList,
    async close() {
      page.off('request', request);
      page.off('response', response);
      page.off('requestfailed', failed);
      await Promise.all(inspections);
    },
  };
}

async function reportBooksView(page, ownPlan, peerPlan, view, emit) {
  const visible = async locator => (await locator.filter({visible: true}).count().catch(() => 0)) > 0;
  const [loading, error, table, own, peer] = await Promise.all([
    visible(page.getByText('Loading page…', {exact: true})),
    visible(page.getByText('Failed to load page', {exact: true}).or(page.getByRole('alert'))),
    visible(page.getByText('Saved plan', {exact: true})),
    visible(page.getByText(ownPlan, {exact: true})),
    visible(page.getByText(peerPlan, {exact: true})),
  ]);
  emit({view, event: 'view', loading, error, table, own, peer});
}

export async function readPlanAfterReload(page, origin, subject, ownPlan, peerPlan, report, beforeReload) {
  const step = (name, phase, run) => milestone(name, () => diagnoseReloadStep(page, origin, phase, report, run));
  const current = new URL(page.url());
  await step('v2_reload_goto', 'navigation', async () => {
    assert.equal(current.origin, origin);
    if (current.pathname === '/books') return;
    // Starting the selected-row workflow pushes /chat onto browser history.
    // Take the reader's Back action before doing the single hard reload.
    assert.equal(current.pathname, '/chat');
    await page.goBack({timeout: 8000, waitUntil: 'domcontentloaded'});
    await page.waitForURL(url => url.origin === origin && url.pathname === '/books', {timeout: 8000});
  });
  const booksReady = () => assertIdentity(page, origin, subject);
  await step('v2_reload_books_ready', 'session', async () => {
    await booksReady();
    if (current.pathname === '/chat') await assertVisiblePlan(page, ownPlan, peerPlan);
  });
  await step('v2_reload_document', 'reload', async () => {
    beforeReload?.();
    const response = await page.reload({timeout: 8000, waitUntil: 'load'});
    const status = response?.status();
    seedHttp('v2_reload_document', status);
    assert.equal(status, 200);
  });
  await step('v2_reload_auth', 'session', booksReady);
  await step('v2_reload_readback', 'read', () => assertVisiblePlan(page, ownPlan, peerPlan));
}

async function admittedTurns() {
  const response = await fetch('http://127.0.0.1:18763/receipt', {
    redirect: 'error', signal: AbortSignal.timeout(1000),
  });
  assert.equal(response.status, 200);
  const {admitted} = await response.json();
  assert(Number.isInteger(admitted) && admitted >= 0 && admitted <= 9);
  return admitted;
}

export async function readApprovedPlan(read, proposal, report, {
  now = () => performance.now(),
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
} = {}) {
  const deadline = now() + 7000;
  for (let attempt = 1; attempt <= 12 && now() < deadline; attempt += 1) {
    let result;
    try {
      result = await read(Math.min(4000, Math.ceil(deadline - now())));
    } catch (error) {
      report(attempt, undefined, {}, /TimeoutError/.test(error?.name || '') ||
        /TimeoutError/.test(error?.message || '') ? 'timeout' : 'request_error');
      throw error;
    }
    const {status, data, limits = {}} = result;
    if (now() >= deadline) {
      report(attempt, status, limits, 'deadline');
      break;
    }
    if (status === 200 && data?.plan === proposal) {
      report(attempt, status, limits, 'matched');
      assert.deepEqual(data, {plan: proposal});
      return limits;
    }
    let delay;
    let outcome = 'unexpected';
    if (status === 429) {
      const seconds = limits.retry_after;
      if (!Number.isInteger(seconds) || seconds < 0) outcome = 'retry_after_unavailable';
      else {
        // A zero-second hint must still not recreate the fast polling loop.
        delay = Math.max(1000, seconds * 1000);
        outcome = 'rate_backoff';
      }
    } else if (status === 200 && data?.plan === null) {
      delay = 250;
      outcome = 'not_ready';
    }
    if (delay !== undefined && (attempt === 12 || delay >= deadline - now())) {
      report(attempt, status, limits, 'deadline');
      break;
    }
    report(attempt, status, limits, outcome);
    if (delay === undefined) throw new Error('approved-plan readback rejected: ' + outcome);
    await sleep(delay);
  }
  throw new Error('approved-plan readback deadline or attempt limit reached');
}

export async function observeApproval(page, socket, origin, report, run) {
  let request;
  let eventId;
  let httpStatus = null;
  let dismissed = false;
  const limits = {};
  const sent = candidate => {
    if (request || candidate.method() !== 'POST') return;
    try {
      const url = new URL(candidate.url());
      if (url.origin !== origin || url.pathname !== '/api/tool-call/respond') return;
      const body = candidate.postDataJSON();
      if (body?.response_data?.action !== 'approve' || typeof body.event_id !== 'string' || !body.event_id) return;
      request = candidate;
      eventId = body.event_id;
    } catch {
      // An unrelated or malformed request cannot establish correlation.
    }
  };
  const received = response => {
    if (!request || response.request() !== request) return;
    httpStatus = response.status();
    const headers = response.headers();
    for (const [key, header] of Object.entries({
      retry_after: 'retry-after', limit: 'x-ratelimit-limit',
      remaining: 'x-ratelimit-remaining', reset: 'x-ratelimit-reset',
    })) {
      const raw = headers[header];
      if (typeof raw === 'string' && /^[0-9]{1,9}$/.test(raw)) limits[key] = Number(raw);
    }
  };
  const frameReceived = ({payload}) => {
    if (!eventId) return;
    try {
      const frame = JSON.parse(payload);
      if (frame?.schema_version === 'mozaiks.ui.event.v1' && frame.type === 'ui.dismiss'
          && (frame.data || frame).tool_call_id === eventId) dismissed = true;
    } catch {
      // Ignore non-JSON frames.
    }
  };
  page.on('request', sent);
  page.on('response', received);
  socket.on('framereceived', frameReceived);
  try {
    return await run();
  } finally {
    page.off('request', sent);
    page.off('response', received);
    socket.off('framereceived', frameReceived);
    report({sent: Boolean(request), httpStatus, dismissed, limits});
  }
}

async function approve(page, origin, index, accepted, subject) {
  const startingTurns = accepted ? await admittedTurns() : null;
  const marker = markers[index];
  const peer = markers[1 - index];
  await milestone('v2_owned_row', () =>
    page.getByText(marker, {exact: true}).filter({visible: true}).waitFor({state: 'visible', timeout: 7000}));
  assert.equal(await page.getByText(peer, {exact: true}).filter({visible: true}).count(), 0);
  await milestone('v2_select_radio', () => page.getByRole('radio').filter({visible: true}).check({timeout: 6000}));
  const launch = page.getByRole('button', {name: 'Make a reading plan', exact: true});
  await milestone('v2_workflow_button', () => launch.click({trial: true, timeout: 8000}));
  const socket = page.waitForEvent('websocket', {
    predicate: connection => new URL(connection.url()).pathname.split('/')[1] === 'ws',
    timeout: 12000,
  });
  void socket.catch(() => {});
  await milestone('v2_workflow_trigger', async () => {
    const trigger = page.waitForResponse(response =>
      new URL(response.url()).origin === origin && new URL(response.url()).pathname === '/api/workflows/trigger'
      && response.request().method() === 'POST', {timeout: 9000});
    const [response] = await Promise.all([trigger, launch.click({timeout: 8000})]);
    console.log(JSON.stringify({phase: 'v2_workflow_trigger', httpStatus: response.status()}));
    assert(response.ok());
    const body = response.request().postDataJSON();
    assert.equal(body?.context_variables?.book_id, books[index]);
    const result = await response.json();
    assert.equal(result?.workflow_id, 'ReadingPlan');
    assert(typeof result?.chat_id === 'string' && result.chat_id.length > 0);
  });
  const workflowSocket = await milestone('v2_workflow_socket', () => socket);
  const title = page.getByText('Save your reading plan?', {exact: true}).filter({visible: true});
  const proposal = 'Read one chapter from ' + marker + '.';
  await milestone("v2_approval_heading", () => title.waitFor({state: "visible", timeout: 15000}));
  await milestone('v2_approval_proposal', () => page.getByText(proposal, {exact: true})
    .filter({visible: true}).first().waitFor({state: 'visible', timeout: 5000}));
  assert.equal(await page.getByText('Read one chapter from ' + peer + '.', {exact: true}).filter({visible: true}).count(), 0);
  const decision = page.getByTestId(accepted ? 'approval-action-approve' : 'approval-action-request_changes');
  const decide = async () => {
    await milestone('v2_decision_click', () => decision.click({timeout: 6000}));
    if (accepted) {
      // A disabled action can mean submission is still in flight.
      await milestone('v2_approve_card_closed', () => decision.waitFor({state: 'hidden', timeout: 10000}));
    } else {
      await milestone('v2_decision_settled', () => page.waitForFunction(testId => {
        const button = document.querySelector('[data-testid="' + testId + '"]');
        return !button || button.disabled || button.getClientRects().length === 0 || button.getAttribute('aria-disabled') === 'true';
      }, 'approval-action-request_changes', {timeout: 10000}));
    }
    if (!accepted) {
      await milestone('v2_decline_terminal', async () => {
        // Keep the real socket alive until the final scripted turn reaches the
        // existing loopback observer. Mongo is checked independently by the supervisor.
        for (let attempt = 0; attempt < 15; attempt += 1) {
          const response = await fetch('http://127.0.0.1:18763/count/3', {
            redirect: 'error', signal: AbortSignal.timeout(1000),
          });
          await response.body?.cancel();
          if (response.status === 204) return;
          assert.equal(response.status, 409);
          await new Promise(resolve => setTimeout(resolve, 200));
        }
        throw new Error('decline terminal turn not observed');
      });
      return;
    }
    await milestone('v2_approve_own_session', () =>
      assertIdentity(page, origin, subject, {pathname: '/chat', requireToken: true}));
    await milestone('v2_approve_terminal_reply', async () => {
      // This is the admitted terminal reply after the approval-tool result.
      for (let attempt = 0; attempt < 15; attempt += 1) {
        const turns = await admittedTurns();
        if (turns === startingTurns + 3) return;
        assert(turns < startingTurns + 3);
        await new Promise(resolve => setTimeout(resolve, 200));
      }
      throw new Error('approval terminal reply not observed');
    });
    const limits = await milestone('v2_approve_own_readback', () => readApprovedPlan(
      timeout => action(page, 'get_plan', {book_id: books[index]}, timeout, true),
      proposal,
      (attempt, httpStatus, limits, outcome) => console.log(JSON.stringify({
        phase: 'v2_approve_own_readback', reader: index === 0 ? 'a' : 'b',
        attempt, httpStatus, limits, outcome,
      })),
    ));
    return {proposal, limits};
  };
  if (!accepted) return decide();
  return observeApproval(page, workflowSocket, origin, evidence => console.log(JSON.stringify({
    phase: 'v2_approval_boundary', reader: index === 0 ? 'a' : 'b', ...evidence,
  })), decide);
}

export async function verifyReaderPersistence(sessions, check) {
  let primary;
  for (const [index, session] of sessions.entries()) {
    try {
      await milestone(index === 0 ? 'v2_persist_reader_a' : 'v2_persist_reader_b',
        () => check(session, index));
    } catch (error) {
      primary ??= error;
    }
  }
  if (primary) throw primary;
}

export async function checkReaderPrivacy(sessions, proposals, invoke = action) {
  let primary;
  for (const [index, {page}] of sessions.entries()) {
    const role = index === 0 ? 'reader_a' : 'reader_b';
    const peerBook = books[1 - index];
    const checks = proposals === null ? [
      ['foreign_write', async () => {
        const response = await invoke(page, 'save_plan', {book_id: peerBook, reading_plan: 'Synthetic denied write'});
        seedHttp('v2_privacy_' + role + '_foreign_write', response.status);
        assert(response.status === 403 || (response.status === 200 && response.data.saved === false));
      }],
    ] : [
      ['foreign_read', async () => {
        const response = await invoke(page, 'get_plan', {book_id: peerBook});
        seedHttp('v2_privacy_' + role + '_foreign_read', response.status);
        assert.deepEqual(response, {status: 200, data: {plan: null}});
      }],
      ['own_readback', async () => {
        const response = await invoke(page, 'get_plan', {book_id: books[index]});
        seedHttp('v2_privacy_' + role + '_own_readback', response.status);
        assert.deepEqual(response, {status: 200, data: {plan: proposals[index]}});
      }],
    ];
    for (const [name, check] of checks) {
      try {
        await milestone('v2_privacy_' + role + '_' + name, check);
      } catch (error) {
        primary ??= error;
      }
    }
  }
  if (primary) throw primary;
}

export async function waitForReaderWindow(limits, deadline, {
  now = () => performance.now(),
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
} = {}) {
  const {limit, remaining, reset} = limits;
  assert(limit === 60 && Number.isInteger(remaining) && remaining >= 0 && remaining < limit
    && Number.isInteger(reset) && reset >= 0 && reset <= 60, 'shared rate-window receipt missing');
  // Reset is the oldest hit's expiry in the rolling window, rounded down.
  // Wait for all hits through A's read to age out, not just that first hit.
  const resumeAt = now() + 61000;
  if (resumeAt + 30000 > deadline) throw new Error('reader B rate window exceeds fixture deadline');
  // Timers truncate fractional delays and can wake just before the target.
  // Round up, then recheck the monotonic clock before allowing reader B.
  for (let attempt = 0; attempt < 2; attempt++) {
    const wait = Math.ceil(resumeAt - now());
    if (wait <= 0) break;
    await sleep(wait);
  }
  if (now() < resumeAt || now() + 30000 > deadline) {
    throw new Error('reader B rate window did not complete within fixture deadline');
  }
}

function watchReaderBooks(page, origin, index, emit) {
  const observer = observeBooksViews(page, origin, emit, [markers[index], markers[1 - index]]);
  const trace = traceBrowser(page, origin, emit);
  return {
    reload() { trace.reload(); observer.reload(); },
    assertRead() { assert(observer.freshList(), 'native Books list response missing after reload'); },
    async close() {
      await trace.close();
      await observer.close();
    },
  };
}

export async function waitForBrowserReclaim(baseline, deadline, {
  used = () => usedMiB('/dev/shm'),
  now = () => performance.now(),
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
} = {}) {
  // Chromium can finish freeing response buffers after context.close() resolves.
  // Only gate the next reader's navigation, never retry a failed user action.
  const stop = Math.min(deadline, now() + 10000);
  while (now() < stop) {
    if (used() <= baseline) return;
    await sleep(100);
  }
  throw new Error('browser shared memory did not return to the pre-reload baseline');
}

async function verifyVisiblePlans(sessions, origin, readers, proposals, deadline) {
  const budget = 150000;
  const baseline = usedMiB('/dev/shm');
  await verifyReaderPersistence(sessions, async ({page, context}, index) => {
    const report = (step, outcome, httpStatus = null, limits = {}) => {
      const delta = Math.ceil(deadline - performance.now());
      console.log(JSON.stringify({
        phase: 'v2_reload_boundary', reader: index === 0 ? 'a' : 'b', step, outcome, httpStatus, limits,
        elapsed_ms: Math.min(budget, Math.max(0, budget - delta)),
        remaining_ms: Math.min(budget, Math.max(0, delta)),
      }));
    };
    // Both readers have already completed all cross-reader checks. A finished
    // tab must not keep its revalidated script buffers during the next reload.
    const emit = evidence => console.log(JSON.stringify({
      phase: 'v2_books_view', reader: index === 0 ? 'a' : 'b', ...evidence,
    }));
    let display;
    try {
      if (index > 0) await milestone('v2_reader_reclaim', () => waitForBrowserReclaim(baseline, deadline));
      display = watchReaderBooks(page, origin, index, emit);
      await readPlanAfterReload(page, origin, readers[index].subject,
        proposals[index], proposals[1 - index], report, display.reload);
      display.assertRead();
    } finally {
      try {
        if (display) {
          await reportBooksView(page, proposals[index], proposals[1 - index], 'reload', emit);
          await display.close();
        }
      } finally {
        await context.close();
      }
    }
  });
}

const seededPlans = markers.map(marker => 'Read one chapter from ' + marker + '.');

export async function exerciseReaderV2({browser, origin, issuer, actor, readers, mode}) {
  assert.equal(readers.length, 2);
  assert.equal(new Set([actor.subject, ...readers.map(reader => reader.subject)]).size, 3);
  for (const [index, reader] of readers.entries()) {
    assert.equal(reader.book_id, books[index]);
    assert(reader.username.startsWith('fixture-reader-'));
  }
  if (mode === 'seed' || mode === 'persistence_seed') {
    const seedPlans = mode === 'persistence_seed';
    const identities = seedPlans ? readers : [actor, ...readers];
    const signedIn = [];
    for (const [index, identity] of identities.entries()) {
      signedIn.push(await signIn(browser, origin, issuer, identity, seedRoles[index + Number(seedPlans)]));
    }
    const sessions = seedPlans ? signedIn : signedIn.slice(1);
    await milestone('v2_seed_distinct_contexts', () =>
      assert.equal(new Set(signedIn.map(session => session.context)).size, identities.length));
    for (const [index, {page}] of sessions.entries()) {
      const phase = 'v2_seed_' + seedRoles[index + 1] + '_insert';
      await milestone(phase, async () => {
        const result = await action(page, 'add_book', {book_id: books[index]});
        seedHttp(phase, result.status);
        assert.equal(result.status, 200);
        assert.equal(result.data.book_id, books[index]);
      });
    }
    console.log(JSON.stringify({phase: 'v2_seed_books_inserted', status: 'passed'}));
    await checkReaderPrivacy(sessions, null);
    if (seedPlans) {
      await milestone('v2_persistence_seed_writes', async () => {
        for (const [index, {page}] of sessions.entries()) {
          const response = await action(page, 'save_plan', {book_id: books[index], reading_plan: seededPlans[index]});
          assert.deepEqual(response, {status: 200, data: {saved: true}});
        }
      });
    }
  } else if (mode === 'persistence_display') {
    await verifyReaderPersistence(readers, async (reader, index) => {
      const ownPlan = seededPlans[index];
      const peerPlan = seededPlans[1 - index];
      const readerId = index === 0 ? 'a' : 'b';
      let reloadStart;
      const mark = point => {
        if (reloadStart === undefined) return;
        console.log(JSON.stringify({
          phase: 'v2_books_view', reader: readerId, view: 'reload', event: 'timing',
          point, elapsed: Math.round(performance.now() - reloadStart),
        }));
      };
      const emit = evidence => {
        console.log(JSON.stringify({phase: 'v2_books_view', reader: readerId, ...evidence}));
        if (evidence.view === 'reload' && evidence.event === 'start') mark(evidence.target);
      };
      let display;
      let context;
      try {
        const {page} = await signIn(browser, origin, issuer, reader, seedRoles[index + 1],
          (current, session) => {
            context = session;
            display = watchReaderBooks(current, origin, index, emit);
          });
        let primary;
        try {
          await assertVisiblePlan(page, ownPlan, peerPlan);
        } catch (error) {
          primary = error;
        } finally {
          await reportBooksView(page, ownPlan, peerPlan, 'initial', emit);
        }
        try {
          const report = (step, outcome) => {
            if (outcome === 'passed' && step === 'session') mark('identity');
          };
          const start = () => {
            reloadStart = performance.now();
            display.reload();
          };
          await readPlanAfterReload(page, origin, reader.subject, ownPlan, peerPlan, report, start);
          mark('cell');
          display.assertRead();
        } catch (error) {
          primary ??= error;
          // Keep the original assertion failure. Observe the eight-second shell guard separately.
          if (reloadStart !== undefined && error.name === 'TimeoutError') {
            const loading = page.getByText('Loading app…', {exact: true});
            mark(await loading.isVisible().catch(() => false) ? 'timeout_loading' : 'timeout_other');
            await reportBooksView(page, ownPlan, peerPlan, 'reload', emit);
            const cell = page.getByText(ownPlan, {exact: true}).filter({visible: true});
            const arrived = await cell.waitFor({state: 'visible', timeout: 3500}).then(() => true, () => false);
            mark(arrived ? 'late_cell' : 'still_missing');
          }
        } finally {
          await reportBooksView(page, ownPlan, peerPlan, 'reload', emit);
        }
        if (primary) throw primary;
      } finally {
        try {
          await display?.close();
        } finally {
          await context?.close();
        }
      }
    });
  } else if (mode === 'cancel') {
    const {page} = await milestone('v2_reader_sign_in', () => signIn(browser, origin, issuer, readers[0]));
    await approve(page, origin, 0, false);
  } else if (mode === 'confirm') {
    const deadline = performance.now() + 150000;
    const a = await signIn(browser, origin, issuer, readers[0]);
    const first = await milestone('v2_confirm_reader_a', () => approve(a.page, origin, 0, true, readers[0].subject));
    await milestone('v2_reader_window', () => waitForReaderWindow(first.limits, deadline));
    const b = await signIn(browser, origin, issuer, readers[1]);
    assert.notEqual(a.context, b.context);
    const second = await milestone('v2_confirm_reader_b', () => approve(b.page, origin, 1, true, readers[1].subject));
    const proposals = [first.proposal, second.proposal];
    await milestone('v2_confirm_privacy', () => checkReaderPrivacy([a, b], proposals));
    await verifyVisiblePlans([a, b], origin, readers, proposals, deadline);
  } else {
    throw new Error('unsupported fixture mode');
  }
}
