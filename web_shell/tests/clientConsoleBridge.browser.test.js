import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const nodeModules = path.join(shell, 'node_modules');
let script;
let browser;

before(async () => {
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React,{useEffect,useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import {flushSync} from 'react-dom';
      import BrowserConsoleBridge from ${JSON.stringify(path.resolve(shell, '../chat-ui/src/components/debug/BrowserConsoleBridge.jsx'))};
      function Fixture(){
        const [state,setState]=useState({revision:0,owners:window.initialBridgeOwners});
        window.replaceBridgeOwners=(owners)=>flushSync(()=>setState(previous=>({revision:previous.revision+1,owners})));
        useEffect(()=>{window.bridgeCommitted=state.revision;},[state]);
        return <><output>{state.revision}</output>{state.owners.map(owner=><BrowserConsoleBridge
          key={owner.id} {...owner} endpointUrl={owner.endpointUrl==='fixture:other'?window.location.origin+'/other':owner.endpointUrl===undefined?window.location.origin:owner.endpointUrl}/>)}</>;
      }
      createRoot(document.querySelector('main')).render(<React.StrictMode><Fixture/></React.StrictMode>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic',
    alias: Object.fromEntries(['react', 'react-dom'].map(name => [name, path.join(nodeModules, name)])),
    nodePaths: [nodeModules],
    define: { 'process.env.NODE_ENV': '"development"', 'import.meta.env': '{}' },
  });
  script = bundle.outputFiles[0].text;
  browser = await chromium.launch();
});
after(async () => browser?.close());

const owner = (changes = {}) => ({
  id: 'first', enabled: true, scopeKey: 'private-internal-one',
  metadata: { app_id: 'app-one', surface: 'console-fixture' }, ...changes,
});

async function fixture(t, { owners = [owner()], forceFetch = false, holdFirst = false } = {}) {
  const posts = [];
  let releaseFirst;
  let released = false;
  const held = holdFirst ? new Promise(resolve => { releaseFirst = resolve; }) : Promise.resolve(200);
  const server = http.createServer(async (request, response) => {
    const pathname = new URL(request.url, 'http://fixture.test').pathname;
    if (pathname.endsWith('/api/debug/client-console')) {
      let body = '';
      for await (const chunk of request) body += chunk;
      posts.push({ path: pathname, payload: JSON.parse(body) });
      const status = holdFirst && posts.length === 1 ? await held : 200;
      response.statusCode = status;
      response.setHeader('Content-Type', 'application/json');
      response.end(JSON.stringify({ accepted: status === 200 }));
      return;
    }
    const isScript = pathname === '/fixture.js';
    response.setHeader('Content-Type', isScript ? 'text/javascript' : 'text/html');
    response.end(isScript ? script : '<main></main><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    if (!released) releaseFirst?.(503);
    server.closeAllConnections();
    return new Promise(resolve => server.close(resolve));
  });
  const context = await browser.newContext();
  t.after(() => context.close());
  await context.addInitScript(({ owners, forceFetch }) => {
    window.initialBridgeOwners = owners;
    window.originalErrorCalls = [];
    window.onerror = (...args) => { window.originalErrorCalls.push(['error', args[0]]); return true; };
    window.onunhandledrejection = () => { window.originalErrorCalls.push(['rejection']); return 'kept'; };
    window.originalBridgeCallbacks = {
      log: console.log, info: console.info, warn: console.warn, error: console.error,
      debug: console.debug, trace: console.trace,
      onerror: window.onerror, onunhandledrejection: window.onunhandledrejection,
    };
    if (forceFetch) Object.defineProperty(navigator, 'sendBeacon', { configurable: true, value: () => false });
  }, { owners, forceFetch });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.goto(origin);
  await expect.poll(() => page.evaluate(() => window.bridgeCommitted)).toBe(0);
  return {
    page, posts, origin,
    releaseFirst: status => { released = true; releaseFirst?.(status); },
    async replace(owners, { logBefore = null } = {}) {
      const revision = await page.evaluate(({ owners, logBefore }) => {
        const previous = window.bridgeCommitted;
        if (logBefore) console.log(logBefore);
        window.replaceBridgeOwners(owners);
        return previous + 1;
      }, { owners, logBefore });
      await expect.poll(() => page.evaluate(() => window.bridgeCommitted)).toBe(revision);
    },
    async flush(message = null) {
      await page.evaluate(message => {
        if (message) console.log(message);
        window.dispatchEvent(new Event('pagehide'));
      }, message);
      await page.waitForLoadState('networkidle');
    },
  };
}

async function callbacksRestored(page) {
  return page.evaluate(() => {
    const saved = window.originalBridgeCallbacks;
    return ['log', 'info', 'warn', 'error', 'debug', 'trace'].every(name => console[name] === saved[name])
      && window.onerror === saved.onerror && window.onunhandledrejection === saved.onunhandledrejection;
  });
}

function messages(posts) {
  return posts.flatMap(post => post.payload.entries.map(entry => entry.message));
}

for (const [name, enabled] of [
  ['omitted', undefined], ['false', false], ['null', null], ['text true', 'true'],
  ['number one', 1], ['object', {}], ['array', []],
]) {
  test(`StrictMode bridge remains inert when enabled is ${name}`, async t => {
    const first = owner({ enabled });
    if (enabled === undefined) delete first.enabled;
    const { page, posts, flush } = await fixture(t, { owners: [first] });
    assert.equal(await callbacksRestored(page), true);
    await flush('disabled console still works');
    assert.deepEqual(posts, []);
    assert.equal(await callbacksRestored(page), true);
  });
}

for (const [name, scopeKey] of [['omitted', undefined], ['empty', ''], ['blank', ' '], ['object', {}]]) {
  test(`enabled bridge refuses a ${name} scope`, async t => {
    const first = owner({ scopeKey });
    if (scopeKey === undefined) delete first.scopeKey;
    const { page, posts, flush } = await fixture(t, { owners: [first] });
    await flush('unknown scope');
    assert.deepEqual(posts, []);
    assert.equal(await callbacksRestored(page), true);
  });
}

test('explicit enable preserves original console/error callbacks and flushes one StrictMode batch', async t => {
  const { page, posts, flush, replace } = await fixture(t);
  const consoleEvents = [];
  page.on('console', event => { if (event.text() === 'one public diagnostic') consoleEvents.push(event.type()); });
  await flush('one public diagnostic');
  await expect.poll(() => posts.length).toBe(1);
  assert.deepEqual(messages(posts), ['one public diagnostic']);
  assert.deepEqual(consoleEvents, ['log']);
  assert.equal(JSON.stringify(posts).includes('private-internal-one'), false, 'scope key is internal, never posted');
  await page.evaluate(() => {
    window.errorReturn = window.onerror('controlled diagnostic', 'fixture', 1, 1, null);
    window.rejectionReturn = window.onunhandledrejection({ reason: 'controlled rejection' });
  });
  await expect.poll(() => posts.length).toBe(3);
  assert.deepEqual(await page.evaluate(() => window.originalErrorCalls), [
    ['error', 'controlled diagnostic'], ['rejection'],
  ]);
  assert.equal(await page.evaluate(() => window.errorReturn), true);
  assert.equal(await page.evaluate(() => window.rejectionReturn), 'kept');
  await replace([]);
  assert.equal(await callbacksRestored(page), true);
});

test('same-authority enabled and disabled owners share one patch without duplicate records', async t => {
  const { page, posts, flush, replace } = await fixture(t, {
    owners: [owner(), owner({ id: 'second', enabled: false })],
  });
  await flush('shared authority');
  await expect.poll(() => posts.length).toBe(1);
  assert.deepEqual(messages(posts), ['shared authority']);
  await replace([owner()]);
  await flush('remaining owner');
  await expect.poll(() => posts.length).toBe(2);
  assert.deepEqual(messages(posts), ['shared authority', 'remaining owner']);
  await replace([]);
  assert.equal(await callbacksRestored(page), true);
});

for (const [name, other] of [
  ['different actor', owner({ id: 'second', scopeKey: 'private-internal-two' })],
  ['disabled different actor', owner({ id: 'second', enabled: false, scopeKey: 'private-internal-two' })],
  ['unknown other app', owner({ id: 'second', enabled: false, scopeKey: '', metadata: { app_id: 'app-two' } })],
  ['different endpoint', owner({ id: 'second', endpointUrl: 'fixture:other' })],
]) {
  test(`conflicting ${name} owner fails closed until it unmounts`, async t => {
    const { page, posts, flush, replace } = await fixture(t, { owners: [owner(), other] });
    await flush('ambiguous diagnostic');
    assert.deepEqual(posts, []);
    assert.equal(await callbacksRestored(page), true);
    await replace([owner()]);
    await flush('unambiguous diagnostic');
    await expect.poll(() => posts.length).toBe(1);
    assert.deepEqual(messages(posts), ['unambiguous diagnostic']);
  });
}

for (const transition of ['actor', 'app', 'endpoint']) {
  test(`${transition} transition discards unsent diagnostics and invalidates old console references`, async t => {
    const { page, posts, origin, flush, replace } = await fixture(t);
    await page.evaluate(() => { window.staleBridgeLog = console.log; });
    const next = owner({
      scopeKey: transition === 'endpoint' ? 'private-internal-one' : `private-internal-${transition}`,
      endpointUrl: transition === 'endpoint' ? origin + '/other' : origin,
      metadata: { app_id: transition === 'app' ? 'app-two' : 'app-one', surface: 'console-fixture' },
    });
    await replace([next], { logBefore: 'old unsent diagnostic' });
    await page.evaluate(() => window.staleBridgeLog('stale reference diagnostic'));
    await flush('current diagnostic');
    await expect.poll(() => posts.length).toBe(1);
    assert.deepEqual(messages(posts), ['current diagnostic']);
    assert.equal(posts[0].path, transition === 'endpoint' ? '/other/api/debug/client-console' : '/api/debug/client-console');
    assert.equal(posts[0].payload.metadata.app_id, transition === 'app' ? 'app-two' : 'app-one');
    assert.equal(JSON.stringify(posts).includes(next.scopeKey), false);
  });
}

for (const transition of ['disable', 'unmount']) {
  test(`${transition} drops queued diagnostics and does not flush them during teardown or pagehide`, async t => {
    const { page, posts, flush, replace } = await fixture(t);
    await page.evaluate(() => { window.staleBridgeLog = console.log; });
    await replace(transition === 'disable' ? [owner({ enabled: false })] : [], { logBefore: 'discard on teardown' });
    assert.equal(await callbacksRestored(page), true);
    await page.evaluate(() => window.staleBridgeLog('discard old callback'));
    await flush('ordinary console after teardown');
    assert.deepEqual(posts, []);
  });
}

test('late failed fetch cannot requeue an old actor batch into the next scope or endpoint', async t => {
  const { page, posts, origin, flush, replace, releaseFirst } = await fixture(t, { forceFetch: true, holdFirst: true });
  await page.evaluate(() => { console.log('inflight previous actor'); window.dispatchEvent(new Event('pagehide')); });
  await expect.poll(() => posts.length).toBe(1);
  assert.equal(posts[0].path, '/api/debug/client-console');
  await replace([owner({ scopeKey: 'private-internal-two', endpointUrl: origin + '/other', metadata: { app_id: 'app-two' } })]);
  releaseFirst(503);
  await page.waitForLoadState('networkidle');
  await flush('new actor only');
  await expect.poll(() => posts.length).toBe(2);
  assert.deepEqual(posts.map(post => post.path), ['/api/debug/client-console', '/other/api/debug/client-console']);
  assert.deepEqual(messages(posts), ['inflight previous actor', 'new actor only']);
  assert.deepEqual(posts[1].payload.entries.map(entry => entry.app_id), ['app-two']);
  assert.equal(JSON.stringify(posts[1]).includes('private-internal-two'), false);
});
for (const withdrawal of ['unmount', 'disable']) {
  test(`withdrawing one of two enabled same-authority owners by ${withdrawal} discards old work and refreshes the remaining producer`, async t => {
    const { page, posts, flush, replace } = await fixture(t, {
      owners: [owner(), owner({ id: 'second' })],
    });
    await page.evaluate(() => { window.withdrawnOwnerLog = console.log; });
    const next = withdrawal === 'unmount'
      ? [owner({ id: 'second' })]
      : [owner({ enabled: false }), owner({ id: 'second' })];
    await replace(next, { logBefore: 'queued before owner withdrawal' });
    await page.evaluate(() => window.withdrawnOwnerLog('old reference after owner withdrawal'));
    await flush('remaining owner is current');
    await expect.poll(() => posts.length).toBe(1);
    assert.deepEqual(messages(posts), ['remaining owner is current']);
    await replace([]);
    assert.equal(await callbacksRestored(page), true);
  });
}