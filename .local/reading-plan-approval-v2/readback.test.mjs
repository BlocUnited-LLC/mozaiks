import assert from 'node:assert/strict';
import {test} from 'node:test';
import {EventEmitter} from 'node:events';
import {assertIdentity, classifyBooksPayload, observeBooksViews, exerciseReaderV2, readPlanAfterReload, observeApproval, readApprovedPlan, waitForBrowserReclaim, waitForReaderWindow} from './reader-v2.mjs';

function fixture(replies) {
  let elapsed = 0;
  const waits = [];
  const receipts = [];
  const read = async timeout => {
    assert(timeout > 0 && timeout <= 4000);
    const result = replies.shift();
    assert(result, 'unexpected additional read');
    if (result instanceof Error) throw result;
    return result;
  };
  const run = () => readApprovedPlan(read, 'plan', (...receipt) => receipts.push(receipt), {
    now: () => elapsed,
    sleep: async ms => { waits.push(ms); elapsed += ms; },
  });
  return {run, waits, receipts};
}

const matched = {status: 200, data: {plan: 'plan'}};

test('only transient empty plans use normal polling; 429 waits at least Retry-After', async () => {
  const {run, waits, receipts} = fixture([
    {status: 200, data: {plan: null}},
    {status: 429, limits: {retry_after: 2, remaining: 0}},
    matched,
  ]);
  await run();
  assert.deepEqual(waits, [250, 2000]);
  assert.deepEqual(receipts.map(([attempt, status, , outcome]) => [attempt, status, outcome]), [
    [1, 200, 'not_ready'], [2, 429, 'rate_backoff'], [3, 200, 'matched'],
  ]);
});

for (const [limits, reason] of [[{}, 'retry_after_unavailable'], [{retry_after: 15}, 'deadline']]) {
  test('429 stops immediately when the wait is ' + reason, async () => {
    const {run, waits, receipts} = fixture([{status: 429, limits}]);
    await assert.rejects(run);
    assert.deepEqual(waits, []);
    assert.deepEqual(receipts, [[1, 429, limits, reason]]);
  });
}

test('timeout is recorded once and never retried', async () => {
  const timeout = new DOMException('timed out', 'TimeoutError');
  const {run, waits, receipts} = fixture([timeout]);
  await assert.rejects(run, error => error === timeout);
  assert.deepEqual(waits, []);
  assert.deepEqual(receipts, [[1, undefined, {}, 'timeout']]);
});

test('unexpected successful payload fails without polling', async () => {
  const {run, waits, receipts} = fixture([{status: 200, data: {plan: 'different'}}]);
  await assert.rejects(run, /unexpected/);
  assert.deepEqual(waits, []);
  assert.deepEqual(receipts, [[1, 200, {}, 'unexpected']]);
});

test('approval observer distinguishes rejected POST, matching dismissal, and no send', async () => {
  const origin = 'http://127.0.0.1:3000';
  for (const status of [429, 200, null]) {
    const page = new EventEmitter();
    const socket = new EventEmitter();
    const receipts = [];
    const primary = new Error('original approval timeout');
    const request = {
      method: () => 'POST',
      url: () => origin + '/api/tool-call/respond?private=never-report',
      postDataJSON: () => ({event_id: 'private-event', response_data: {action: 'approve', private: 'never-report'}}),
    };
    const frame = id => socket.emit('framereceived', {payload: JSON.stringify({
      schema_version: 'mozaiks.ui.event.v1', type: 'ui.dismiss', data: {tool_call_id: id},
    })});
    const run = observeApproval(page, socket, origin, value => receipts.push(value), async () => {
      if (status !== null) {
        page.emit('request', request);
        frame('different-event');
        if (status === 200) frame('private-event');
        page.emit('response', {
          request: () => request, status: () => status,
          headers: () => ({'retry-after': '48', 'x-ratelimit-remaining': '0',
            'x-ratelimit-limit': 'not-a-number', authorization: 'never-report'}),
        });
      }
      throw primary;
    });
    await assert.rejects(run, error => error === primary);
    assert.deepEqual(receipts, [{
      sent: status !== null, httpStatus: status, dismissed: status === 200,
      limits: status === null ? {} : {retry_after: 48, remaining: 0},
    }]);
    assert.equal(page.listenerCount('request'), 0);
    assert.equal(page.listenerCount('response'), 0);
    assert.equal(socket.listenerCount('framereceived'), 0);
  }
});

test('reader B is held for a full rolling window, beyond first reported reset', async () => {
  let time = 20000;
  const sample = {limit: 60, remaining: 6, reset: 49};
  const calls = [];
  await waitForReaderWindow(sample, 150000, {
    now: () => time, sleep: async ms => { calls.push(ms); time += ms; },
  });
  assert.deepEqual(calls, [61000]);
  assert.equal(time, 81000);
});

test('reader B waits out fractional clock drift and an early wake', async () => {
  for (const early of [0, 0.4]) {
    let time = 20000.25;
    const waits = [];
    await waitForReaderWindow({limit: 60, remaining: 42, reset: 57}, 150000, {
      now: () => (time += 0.01),
      sleep: async ms => {
        waits.push(ms);
        time += Math.floor(ms) - (waits.length === 1 ? early : 0);
      },
    });
    assert.deepEqual(waits, early ? [61000, 1] : [61000]);
    assert(time >= 81000.26);
  }
});

test('reader B refuses a stalled timer', async () => {
  let calls = 0;
  await assert.rejects(waitForReaderWindow({limit: 60, remaining: 42, reset: 57}, 150000, {
    now: () => 20000, sleep: async () => { calls++; },
  }), /did not complete within fixture deadline/);
  assert.equal(calls, 2);
});

test('reader B fails closed on missing rate evidence or insufficient deadline', async () => {
  const hooks = {now: () => 60000, sleep: async () => assert.fail('must not sleep')};
  await assert.rejects(waitForReaderWindow({}, 150000, hooks), /receipt missing/);
  await assert.rejects(waitForReaderWindow({limit: 60, remaining: 0, reset: 47}, 150000, hooks),
    /exceeds fixture deadline/);
});

test('reader B fails closed if the scheduled window wait overruns the deadline', async () => {
  let time = 20000;
  await assert.rejects(waitForReaderWindow({limit: 60, remaining: 0, reset: 47}, 150000, {
    now: () => time, sleep: async () => { time = 130000; },
  }), /did not complete within fixture deadline/);
});

test('ordinary Books reload checks each distinct plan and rejects a visible peer plan', async () => {
  const origin = 'http://127.0.0.1:3000';
  const originalWindow = globalThis.window;
  const originalLocation = globalThis.location;
  globalThis.location = {origin, pathname: '/books'};
  try {
    for (const [own, peer, leak] of [
      ['synthetic plan A', 'synthetic plan B', false],
      ['synthetic plan B', 'synthetic plan A', false],
      ['synthetic plan B', 'synthetic plan A', true],
    ]) {
      const page = new EventEmitter();
      const receipts = [];
      let reloaded = false;
      page.url = () => origin + '/books';
      page.goto = () => assert.fail('no redundant navigation');
      page.reload = async () => {
        reloaded = true;
        page.emit('response', {
          request: () => ({method: () => 'GET'}),
          url: () => origin + '/api/modules/books/list_owned_books',
          status: () => 200,
          headers: () => ({}),
        });
        return {status: () => 200};
      };
      globalThis.window = {mozaiksAuth: {getCurrentUser: async () => ({id: own})}};
      page.waitForFunction = async (predicate, args) => assert.equal(predicate(args), true);
      page.evaluate = (read, args) => {
        assert.equal(args.expectedSubject, own);
        assert.equal(args.requireToken, false);
        return read(args);
      };
      page.getByText = (text, options) => {
        assert(reloaded);
        assert.deepEqual(options, {exact: true});
        return {filter: () => ({
          waitFor: async () => assert.equal(text, own),
          count: async () => { assert.equal(text, peer); return Number(leak); },
        })};
      };
      const run = readPlanAfterReload(page, origin, own, own, peer, (...receipt) => receipts.push(receipt));
      if (leak) await assert.rejects(run, {name: 'AssertionError'});
      else await run;
      assert(receipts.some(([step, outcome, status]) => step === 'read' && outcome === 'headers' && status === 200));
      assert.equal(page.listenerCount('response'), 0);
    }
  } finally {
    globalThis.window = originalWindow;
    globalThis.location = originalLocation;
  }
});

test('seeded persistence uses authorized own saves and fresh read-only contexts', async () => {
  const origin = 'http://127.0.0.1:3000';
  const readers = ['a', 'b'].map(id => ({
    username: 'fixture-reader-' + id, subject: 'reader-' + id, book_id: 'fixture-reader-' + id + '-book',
    password: 'synthetic',
  }));
  const books = new Map();
  let contexts = 0;
  const closed = [];
  let reloads = 0;
  const browser = {newContext: async () => {
    const index = contexts++;
    if (index === 3) assert.deepEqual(closed, [2], 'reader A still active when B opens');
    const reader = readers[index % 2];
    const page = new EventEmitter();
    const serve = path => {
      const req = {method: () => 'GET', url: () => origin + path};
      page.emit('request', req);
      page.emit('response', {request: () => req, url: req.url, status: () => 200, headers: () => ({})});
    };
    Object.assign(page, {
      goto: async () => {
        if (index >= 2) assert.equal(page.listenerCount('request'), 1);
        return {status: () => 200};
      },
      url: () => origin + '/books',
      waitForURL: async (_, options) => {
        if (!options && index >= 2) {
          serve('/api/pages/books');
          serve('/api/modules/books/list_owned_books');
        }
      },
      waitForResponse: async () => ({status: () => 200}),
      waitForFunction: async (_, args) => assert.deepEqual(args, {expectedOrigin: origin, pathname: '/books'}),
      getByRole: (_, {name} = {}) => {
        if (!name) return {};
        assert.equal(name, 'Sign in');
        return {click: async () => {}};
      },
      locator: () => ({fill: async () => {}, click: async () => {}}),
      evaluate: async (_, {name, fields, expectedSubject} = {}) => {
        if (expectedSubject) return expectedSubject === reader.subject;
        if (!name) return ['body', 'mounted'];
        assert(index < 2, 'display context must not manually fetch or write');
        if (name === 'add_book') {
          assert.equal(fields.book_id, reader.book_id);
          assert(!books.has(reader.book_id));
          books.set(reader.book_id, null);
          return {status: 200, data: {book_id: reader.book_id}};
        }
        assert.equal(name, 'save_plan');
        const saved = fields.book_id === reader.book_id && books.get(reader.book_id) === null;
        if (saved) books.set(reader.book_id, fields.reading_plan);
        return {status: 200, data: {saved}};
      },
      reload: async () => {
        assert(index >= 2);
        reloads++;
        serve('/api/pages/books');
        serve('/api/modules/books/list_owned_books');
        return {status: () => 200};
      },
      mainFrame: () => page,
      getByText: text => ({
        or() {return this;},
        first: () => ({isVisible: async () => text === 'Saved plan' || text === books.get(reader.book_id)}),
        filter: () => ({
          waitFor: async () => assert.equal(text, books.get(reader.book_id)),
          count: async () => Number(text === books.get(reader.book_id)),
        }),
      }),
    });
    return {newPage: async () => page, close: async () => {
      assert.equal(reloads, index - 1, 'reader closed before reload');
      closed.push(index);
    }};
  }};
  const config = {browser, origin, issuer: 'http://127.0.0.1:18182/realms/native-fixture', readers, actor: {subject: 'owner'}};
  await exerciseReaderV2({...config, mode: 'persistence_seed'});
  const before = [...books];
  assert.equal(new Set(books.values()).size, 2);
  assert([...books.values()].every(Boolean));
  await exerciseReaderV2({...config, mode: 'persistence_display'});
  assert.equal(contexts, 4);
  assert.deepEqual(closed, [2, 3]);
  assert.equal(reloads, 2);
  assert.deepEqual([...books], before);
});

test('Books observer keeps start-time view across reload and omits raw failure details', () => {
  const page = new EventEmitter();
  const origin = 'http://127.0.0.1:3000';
  const receipts = [];
  const observer = observeBooksViews(page, origin, value => receipts.push(value));
  const schema = {method: () => 'GET', url: () => origin + '/api/pages/books?private=yes'};
  const list = {method: () => 'GET', url: () => origin + '/api/modules/books/list_owned_books',
    failure: () => ({errorText: 'net::ERR_ABORTED private URL'})};
  page.emit('request', schema);
  observer.reload();
  page.emit('request', list);
  page.emit('response', {request: () => schema, status: () => 200});
  page.emit('requestfailed', list);
  assert(!observer.freshList());
  observer.close();
  page.emit('request', list);
  assert.deepEqual(receipts, [
    {view: 'initial', target: 'schema', event: 'start'},
    {view: 'reload', target: 'list', event: 'start'},
    {view: 'initial', target: 'schema', event: 'response', status: 200},
    {view: 'reload', target: 'list', event: 'failed', category: 'aborted'},
  ]);
});


test('Books shape diagnostics reveal contract classes without returning content', () => {
  const classify = value => classifyBooksPayload('list', value, 'private-own', 'private-peer');
  assert.deepEqual(classify({rows:[]}), {envelope:'unexpected'});
  assert.deepEqual(classify({items:[]}), {envelope:'items',rows:0,own:false,peer:false,cell:'no_row'});
  for (const [value, cell] of [[{},'missing'],[{reading_plan:null},'null'],
      [{reading_plan:3},'wrong_type'],[{reading_plan:' '},'empty'],[{reading_plan:'private-plan'},'text']]) {
    assert.deepEqual(classify({items:[{marker:'private-own',...value},{marker:'private-peer'}]}),
      {envelope:'items',rows:2,own:true,peer:true,cell});
  }
});

test('Books observer correlates body shape to the request view and omits body data', async () => {
  const page = new EventEmitter();
  const origin = 'http://127.0.0.1:3000';
  const receipts = [];
  const observer = observeBooksViews(page, origin, evidence => receipts.push(evidence), ['private-own','private-peer']);
  const req = {method: () => 'GET', url: () => origin + '/api/modules/books/list_owned_books?private=data'};
  page.emit('request', req);
  observer.reload();
  page.emit('response', {request: () => req, status: () => 200, headers: () => ({}),
    body: async () => Buffer.from(JSON.stringify({items:[{marker:'private-own',reading_plan:null}]}))});
  await observer.close();
  assert.deepEqual(receipts.at(-1), {view:'initial',target:'list',event:'shape',
    envelope:'items',rows:1,own:true,peer:false,cell:'null'});
  assert(!JSON.stringify(receipts).includes('private'));
});

test('a different signed-in reader after reload never reaches the plan assertion', async () => {
  const origin = 'http://127.0.0.1:3000';
  let reloaded = false;
  const page = {
    url: () => origin + '/books',
    waitForFunction: async predicate => assert.notEqual(predicate.constructor.name, 'AsyncFunction'),
    evaluate: async (_read, args) => !reloaded && args.expectedSubject === 'reader-a',
    reload: async () => { reloaded = true; return {status: () => 200}; },
    getByText: () => assert.fail('wrong session reached the plan'),
  };
  await assert.rejects(readPlanAfterReload(page, origin, 'reader-a', 'own', 'peer'), /session mismatch/);
  assert(reloaded);
});

test('workflow approval requires the correct subject and a token on the chat route', async () => {
  const origin = 'http://127.0.0.1:3000';
  const originalWindow = globalThis.window;
  const originalLocation = globalThis.location;
  const page = {
    waitForFunction: async (predicate, args) => assert.equal(predicate(args), true),
    evaluate: (verify, args) => verify(args),
  };
  try {
    globalThis.location = {origin, pathname: '/chat'};
    for (const [id, token] of [['a', 'fixture'], ['b', 'fixture'], ['a', '']]) {
      globalThis.window = {mozaiksAuth: {getCurrentUser: async () => ({id}), getAccessToken: async () => token}};
      const check = assertIdentity(page, origin, 'a', {pathname: '/chat', requireToken: true});
      if (id === 'a' && token) await check;
      else await assert.rejects(check, /session mismatch/);
    }
    await assert.rejects(assertIdentity(page, origin, 'a'), {name: 'AssertionError'});
  } finally {
    globalThis.window = originalWindow;
    globalThis.location = originalLocation;
  }
});

test('reader B starts only after Chromium returns to the pre-reload footprint', async () => {
  let time = 0;
  const observed = [449, 193, 63];
  await waitForBrowserReclaim(63, 150000, {
    used: () => observed.shift(), now: () => time, sleep: async ms => { time += ms; },
  });
  assert.equal(time, 200);
  assert.deepEqual(observed, []);
});

test('browser reclamation cannot ignore the remaining journey deadline or wait forever', async () => {
  for (const [deadline, stop] of [[400, 400], [150000, 10000]]) {
    let time = 0;
    await assert.rejects(waitForBrowserReclaim(63, deadline, {
      used: () => 449, now: () => time, sleep: async ms => { time += ms; },
    }), /shared memory/);
    assert.equal(time, stop);
  }
});

test('workflow reader returns via Back and sees their own plan before and after a single hard reload', async () => {
  const origin = 'http://127.0.0.1:3000';
  const events = [];
  let path = '/chat?mode=workflow';
  const page = {
    url: () => origin + path,
    goBack: async () => { events.push('back'); path = '/books'; },
    waitForURL: async predicate => assert(predicate(new URL(page.url()))),
    waitForFunction: async (_, args) => assert.equal(args.pathname, path),
    evaluate: async (_, args) => { events.push('identity'); return args.expectedSubject === 'reader-a'; },
    getByText: value => ({filter: () => ({
      waitFor: async () => {assert.equal(value, 'own'); events.push('own');},
      count: async () => {assert.equal(value, 'peer'); events.push('no-peer'); return 0;},
    })}),
    reload: async () => {events.push('reload'); return {status: () => 200};},
  };
  await readPlanAfterReload(page, origin, 'reader-a', 'own', 'peer');
  assert.deepEqual(events, ['back','identity','own','no-peer','reload','identity','own','no-peer']);
  path = '/login';
  await assert.rejects(readPlanAfterReload(page, origin, 'reader-a', 'own', 'peer'), {name: 'AssertionError'});
  assert.equal(events.length, 8);
});
