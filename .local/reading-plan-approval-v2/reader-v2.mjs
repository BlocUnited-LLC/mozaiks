import assert from 'node:assert/strict';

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

async function signIn(browser, origin, issuer, identity, seedRole) {
  const step = (name, run) => seedRole ? milestone('v2_seed_' + seedRole + '_' + name, run) : run();
  const {context, page} = await step('context', async () => {
    const context = await browser.newContext();
    return {context, page: await context.newPage()};
  });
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
    await assertIdentity(page, identity.subject);
  });
  return {context, page};
}

async function assertIdentity(page, subject) {
  await page.waitForFunction(async expected => (await window.mozaiksAuth?.getCurrentUser?.())?.id === expected,
    subject, {timeout: 6000});
}

function action(page, name, fields) {
  return page.evaluate(async ({name, fields}) => {
    const token = await window.mozaiksAuth.getAccessToken();
    if (!token) throw new Error('missing reader session');
    const url = new URL('/api/modules/books/' + name, location.origin);
    const headers = {Authorization: 'Bearer ' + token};
    const method = name === 'get_plan' ? 'GET' : 'POST';
    if (method === 'GET') url.searchParams.set('book_id', fields.book_id);
    else headers['Content-Type'] = 'application/json';
    const response = await fetch(url, {method, headers, redirect: 'error',
      body: method === 'POST' ? JSON.stringify(fields) : undefined, signal: AbortSignal.timeout(4000)});
    return {status: response.status, data: await response.json()};
  }, {name, fields});
}

export async function readPlanAfterReload(page, origin, subject, bookId) {
  await milestone('v2_reload_goto', () =>
    page.goto(origin + '/books', {timeout: 8000, waitUntil: 'domcontentloaded'}));
  const booksReady = () => page.waitForFunction(async ({expectedOrigin, expectedSubject}) => {
    if (location.origin !== expectedOrigin || location.pathname !== '/books') return false;
    const auth = window.mozaiksAuth;
    if (!auth || (await auth.getCurrentUser())?.id !== expectedSubject) return false;
    return Boolean(await auth.getAccessToken());
  }, {expectedOrigin: origin, expectedSubject: subject}, {timeout: 6000});
  await milestone('v2_reload_books_ready', booksReady);
  await milestone('v2_reload_document', async () => {
    const response = await page.reload({timeout: 8000, waitUntil: 'load'});
    const status = response?.status();
    seedHttp('v2_reload_document', status);
    assert.equal(status, 200);
  });
  await milestone('v2_reload_auth', booksReady);
  return milestone('v2_reload_fetch', () => action(page, 'get_plan', {book_id: bookId}));
}

async function approve(page, origin, index, accepted, subject) {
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
  await milestone('v2_workflow_socket', () => socket);
  const title = page.getByText('Save your reading plan?', {exact: true}).filter({visible: true});
  const proposal = 'Read one chapter from ' + marker + '.';
  await milestone("v2_approval_heading", () => title.waitFor({state: "visible", timeout: 15000}));
  await milestone('v2_approval_proposal', () => page.getByText(proposal, {exact: true})
    .filter({visible: true}).first().waitFor({state: 'visible', timeout: 5000}));
  assert.equal(await page.getByText('Read one chapter from ' + peer + '.', {exact: true}).filter({visible: true}).count(), 0);
  const decision = page.getByTestId(accepted ? 'approval-action-approve' : 'approval-action-request_changes');
  await milestone('v2_decision_click', () => accepted
    ? decision.dblclick({timeout: 6000}) : decision.click({timeout: 6000}));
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
  await milestone('v2_approve_own_session', () => page.waitForFunction(async expected => {
    const auth = window.mozaiksAuth;
    return (await auth?.getCurrentUser())?.id === expected && Boolean(await auth.getAccessToken());
  }, subject, {timeout: 6000}));
  await milestone('v2_approve_own_readback', async () => {
    let result;
    for (let attempt = 0; attempt < 12; attempt += 1) {
      result = await action(page, 'get_plan', {book_id: books[index]});
      if (result.status === 200 && result.data?.plan === proposal) break;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    seedHttp('v2_approve_own_readback', result.status);
    assert.deepEqual(result, {status: 200, data: {plan: proposal}});
  });
  return proposal;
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

export async function exerciseReaderV2({browser, origin, issuer, actor, readers, mode}) {
  assert.equal(readers.length, 2);
  assert.equal(new Set([actor.subject, ...readers.map(reader => reader.subject)]).size, 3);
  for (const [index, reader] of readers.entries()) {
    assert.equal(reader.book_id, books[index]);
    assert(reader.username.startsWith('fixture-reader-'));
  }
  if (mode === 'seed') {
    const signedIn = [];
    for (const [index, identity] of [actor, ...readers].entries()) {
      signedIn.push(await signIn(browser, origin, issuer, identity, seedRoles[index]));
    }
    const [owner, ...sessions] = signedIn;
    await milestone('v2_seed_distinct_contexts', () => assert.equal(new Set([owner, ...sessions].map(session => session.context)).size, 3));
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
  } else if (mode === 'cancel') {
    const {page} = await milestone('v2_reader_sign_in', () => signIn(browser, origin, issuer, readers[0]));
    await approve(page, origin, 0, false);
  } else if (mode === 'confirm') {
    const a = await signIn(browser, origin, issuer, readers[0]);
    const b = await signIn(browser, origin, issuer, readers[1]);
    assert.notEqual(a.context, b.context);
    const proposals = [
      await milestone('v2_confirm_reader_a', () => approve(a.page, origin, 0, true, readers[0].subject)),
      await milestone('v2_confirm_reader_b', () => approve(b.page, origin, 1, true, readers[1].subject)),
    ];
    await milestone('v2_confirm_privacy', () => checkReaderPrivacy([a, b], proposals));
    await verifyReaderPersistence([a, b], async ({page}, index) => {
      const stored = await readPlanAfterReload(page, origin, readers[index].subject, books[index]);
      await milestone('v2_reload_readback', () => {
        seedHttp('v2_reload_readback', stored.status);
        assert.deepEqual(stored, {status: 200, data: {plan: proposals[index]}});
      });
    });
  } else {
    throw new Error('unsupported fixture mode');
  }
}
