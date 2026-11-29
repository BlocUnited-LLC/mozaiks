import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const source = path.resolve(shell, '../chat-ui/src');
const nodeModules = path.join(shell, 'node_modules');
let browser;
let script;

before(async () => {
  const result = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React,{useLayoutEffect,useState} from 'react';
      import {createRoot} from 'react-dom/client';import {flushSync} from 'react-dom';
      import {NavigationProvider} from ${JSON.stringify(path.join(source, 'providers/NavigationProvider.jsx'))};
      import {ChatUIProvider,useChatUI} from ${JSON.stringify(path.join(source, 'context/ChatUIContext.jsx'))};
      import ShellConsoleBridge from ${JSON.stringify(path.join(source, 'components/debug/ShellConsoleBridge.jsx'))};
      const shellConfig={appId:'app-a',appName:'Fixture app',pages:[],client_console_bridge_enabled:true,
        auth:{required:true,runtime:{enabled:true,provider:'oidc',local_development:false},
          frontend:{authority:'https://issuer.test',discovery_url:'https://issuer.test/discovery',client_id:'fixture-client'}}};
      window.fixtureSubscriptions=[];window.fixtureUserReads=[];window.fixtureChildCommits=[];window.fixtureReadyCalls=0;
      window.fixtureGates={};window.fixtureCurrentUser={id:'owner-a'};
      function makeGate(name,user){let resolve;const promise=new Promise(done=>{resolve=done;});
        const gate={name,user,promise,resolve};window.fixtureGates[name]=gate;return gate;}
      function authAdapter(name){return {fixtureName:name,
        getCurrentUser:()=>{const gate=window.fixtureNextGate;
          window.fixtureUserReads.push({adapter:name,gate:gate?.name||null});
          return gate?gate.promise:Promise.resolve(window.fixtureCurrentUser);},
        onAuthStateChange:callback=>{const subscription={adapter:name,callback,active:true};
          window.fixtureSubscriptions.push(subscription);return()=>{subscription.active=false;};}
      };}
      function Consumer({revision}){const chat=useChatUI();const actor=chat.user?.id||chat.user?.user_id||chat.user?.sub||null;
        useLayoutEffect(()=>{window.fixtureChildCommits.push({revision,actor,loading:chat.loading,initialized:chat.initialized,
          api:chat.api?.fixtureName||null,auth:chat.auth?.fixtureName||null});});
        return <section data-testid="private-child"><output data-testid="actor">{actor||'anonymous'}</output>
          <output data-testid="initialized">{String(chat.initialized)}</output></section>;}
      const initialAuth=authAdapter('auth-a');const initialApi={fixtureName:'api-a'};const initialInitializer=()=>undefined;
      if(window.initialFixture.holdInitial) window.fixtureNextGate=makeGate('initial-old-user',{id:'late-owner-a'});
      function Fixture(){const [state,setState]=useState({revision:0,auth:initialAuth,api:initialApi,initializer:initialInitializer});
        useLayoutEffect(()=>{window.fixtureRevision=state.revision;window.fixtureHostInputs=state;},[state]);
        window.replaceBootstrap=kind=>{
          window.fixtureOldSubscriptions=window.fixtureSubscriptions.filter(row=>row.active);
          window.fixtureNextGate=makeGate('replacement-user',{id:'owner-b'});
          flushSync(()=>setState(old=>({...old,revision:old.revision+1,
            auth:kind==='authAdapter'?authAdapter('auth-b'):old.auth,
            api:kind==='apiAdapter'?{fixtureName:'api-b'}:old.api,
            initializer:kind==='workflowInitializer'?()=>undefined:old.initializer})));};
        window.releaseBootstrap=name=>{const gate=window.fixtureGates[name];
          if(window.fixtureNextGate===gate) window.fixtureNextGate=null;
          window.fixtureCurrentUser=gate.user;gate.resolve(gate.user);};
        window.fireOldAuthCallbacks=()=>flushSync(()=>{
          for(const subscription of window.fixtureOldSubscriptions||[]) subscription.callback({id:'stale-owner'});
        });
        return <NavigationProvider config={shellConfig} coreApiUrl={location.origin}>
          <ChatUIProvider authAdapter={state.auth} apiAdapter={state.api} workflowInitializer={state.initializer}
            uiConfig={{chat:{defaultAppId:'app-a'}}} onReady={()=>{window.fixtureReadyCalls+=1;}}>
            <ShellConsoleBridge endpointUrl={location.origin} metadata={{surface:'actual_provider_fixture'}}/>
            <Consumer revision={state.revision}/>
          </ChatUIProvider>
        </NavigationProvider>;}
      createRoot(document.querySelector('main')).render(<React.StrictMode><Fixture/></React.StrictMode>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx' },
    alias: Object.fromEntries(['react', 'react-dom'].map(name => [name, path.join(nodeModules, name)])),
    nodePaths: [nodeModules],
    define: { 'process.env.NODE_ENV': '"development"', 'process.env': '{}', 'import.meta.env': '{}' },
  });
  script = result.outputFiles[0].text;
  browser = await chromium.launch();
});
after(async () => browser?.close());

async function fixture(t, { holdInitial = false } = {}) {
  const posts = [];
  const unexpectedApi = [];
  const server = http.createServer(async (request, response) => {
    const pathname = new URL(request.url, 'http://fixture.test').pathname;
    if (pathname === '/api/debug/client-console') {
      let body = '';
      for await (const chunk of request) body += chunk;
      posts.push({ method: request.method, path: pathname, payload: JSON.parse(body) });
      response.setHeader('Content-Type', 'application/json');
      response.end(JSON.stringify({ accepted: posts.at(-1).payload.entries.length }));
      return;
    }
    if (pathname.startsWith('/api/')) {
      unexpectedApi.push({ method: request.method, path: pathname });
      response.statusCode = 404;
      response.end('{}');
      return;
    }
    const isScript = pathname === '/fixture.js';
    response.setHeader('Content-Type', isScript ? 'text/javascript' : 'text/html');
    response.end(isScript ? script : '<main></main><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.closeAllConnections(); return new Promise(resolve => server.close(resolve)); });
  const page = await browser.newPage();
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => { assert.deepEqual(errors, []); assert.deepEqual(unexpectedApi, []); });
  await page.addInitScript(initial => {
    window.initialFixture = initial;
    Object.defineProperty(navigator, 'sendBeacon', { configurable: true, value: () => false });
  }, { holdInitial });
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await expect.poll(() => page.evaluate(() => window.fixtureRevision)).toBe(0);
  return { page, posts };
}
const entries = posts => posts.flatMap(post => post.payload.entries);
async function emit(page, marker) {
  await page.evaluate(value => { console.log(value); window.dispatchEvent(new Event('pagehide')); }, marker);
  await page.waitForLoadState('networkidle');
}
function assertNoScopeKeys(posts) {
  for (const post of posts) {
    assert.equal(JSON.stringify(post.payload).includes('"scopeKey"'), false);
    assert.equal(JSON.stringify(post.payload).includes('"scope_key"'), false);
  }
}

for (const replacement of ['authAdapter', 'apiAdapter', 'workflowInitializer']) {
  test(`actual provider hides stale bootstrap children when ${replacement} is replaced`, async t => {
    const { page, posts } = await fixture(t);
    await expect(page.getByTestId('actor')).toHaveText('owner-a');
    await expect(page.getByTestId('initialized')).toHaveText('true');
    await emit(page, 'initial-ready-owner-a');
    await expect.poll(() => entries(posts).filter(row => row.message === 'initial-ready-owner-a').length).toBe(1);
    const beforePosts = posts.length;
    const beforeReadyCalls = await page.evaluate(() => window.fixtureReadyCalls);
    await page.evaluate(kind => {
      window.oldBootstrapConsoleLog = console.log;
      console.log('old-bootstrap-buffered-before-replacement');
      window.replaceBootstrap(kind);
    }, replacement);
    assert.equal(await page.evaluate(() => window.fixtureRevision), 1);
    assert.deepEqual(await page.evaluate(() => window.fixtureChildCommits.filter(row => row.revision === 1)), [],
      'pending replacement must hide children on its first render, before passive bootstrap settles');
    await expect(page.getByRole('status')).toHaveText('Loading app\u2026');
    await expect(page.getByTestId('private-child')).toHaveCount(0);
    await expect.poll(() => page.evaluate(() => window.fixtureUserReads.filter(row => row.gate === 'replacement-user').length)).toBeGreaterThan(0);
    assert.equal(await page.evaluate(() => window.fixtureOldSubscriptions.every(row => !row.active)), true);
    await page.evaluate(() => {
      window.oldBootstrapConsoleLog('old-console-reference-during-replacement');
      console.log('pending-bootstrap-local-only');
      window.dispatchEvent(new Event('pagehide'));
    });
    await page.waitForLoadState('networkidle');
    assert.equal(posts.length, beforePosts, 'no diagnostics request is spent while the replacement is pending');
    await page.evaluate(() => window.releaseBootstrap('replacement-user'));
    await expect(page.getByTestId('actor')).toHaveText('owner-b');
    await expect(page.getByTestId('initialized')).toHaveText('true');
    await expect(page.getByRole('status')).toHaveCount(0);
    const settledInputs = await page.evaluate(() => window.fixtureChildCommits.at(-1));
    assert.equal(settledInputs.api, replacement === 'apiAdapter' ? 'api-b' : 'api-a');
    assert.equal(settledInputs.auth, replacement === 'authAdapter' ? 'auth-b' : 'auth-a');
    assert.equal(await page.evaluate(() => window.fixtureReadyCalls), beforeReadyCalls + 1);
    await page.evaluate(() => window.fireOldAuthCallbacks());
    await expect(page.getByTestId('actor')).toHaveText('owner-b');
    assert.equal(await page.evaluate(() => window.fixtureChildCommits.at(-1).actor), 'owner-b',
      'an unsubscribed old adapter callback cannot rewrite the settled current actor');
    await emit(page, 'replacement-ready-owner-b');
    await expect.poll(() => entries(posts).filter(row => row.message === 'replacement-ready-owner-b').length).toBe(1);
    for (const marker of ['old-bootstrap-buffered-before-replacement', 'old-console-reference-during-replacement', 'pending-bootstrap-local-only']) {
      assert.equal(entries(posts).some(row => row.message === marker), false, marker + ' stays out of the next scope');
    }
    assert.equal(await page.evaluate(() => window.fixtureChildCommits.some(row => row.revision === 1 &&
      (row.loading || !row.initialized || row.actor !== 'owner-b'))), false);
    assertNoScopeKeys(posts);
  });
}

test('an old initial user result cannot settle a pending replacement bootstrap', async t => {
  const { page, posts } = await fixture(t, { holdInitial: true });
  await expect(page.getByRole('status')).toHaveText('Loading app\u2026');
  await expect(page.getByTestId('private-child')).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.fixtureUserReads.filter(row => row.gate === 'initial-old-user').length)).toBeGreaterThan(0);
  await page.evaluate(() => window.replaceBootstrap('authAdapter'));
  await expect.poll(() => page.evaluate(() => window.fixtureUserReads.filter(row => row.gate === 'replacement-user').length)).toBeGreaterThan(0);
  assert.equal(await page.evaluate(() => window.fixtureRevision), 1);
  await page.evaluate(async () => {
    window.releaseBootstrap('initial-old-user');
    await window.fixtureGates['initial-old-user'].promise;
    await Promise.resolve();
    await new Promise(resolve => requestAnimationFrame(resolve));
  });
  await expect(page.getByRole('status')).toHaveText('Loading app\u2026');
  await expect(page.getByTestId('private-child')).toHaveCount(0);
  assert.deepEqual(await page.evaluate(() => window.fixtureChildCommits), [],
    'the cancelled old lookup cannot reveal its actor or settle the new bootstrap');
  assert.equal(await page.evaluate(() => window.fixtureReadyCalls), 0);
  assert.deepEqual(await page.evaluate(() => window.fixtureSubscriptions), []);
  await emit(page, 'cancelled-initial-bootstrap-local-only');
  assert.deepEqual(posts, []);
  await page.evaluate(() => window.releaseBootstrap('replacement-user'));
  await expect(page.getByTestId('actor')).toHaveText('owner-b');
  await expect(page.getByTestId('initialized')).toHaveText('true');
  await expect(page.getByRole('status')).toHaveCount(0);
  assert.equal(await page.evaluate(() => window.fixtureReadyCalls), 1);
  assert.equal(await page.evaluate(() => window.fixtureChildCommits.every(row =>
    row.revision === 1 && row.actor === 'owner-b' && row.initialized === true && row.loading === false)), true);
  assert.equal(await page.evaluate(() => window.fixtureSubscriptions.every(row => row.adapter === 'auth-b' && row.active)), true);
  await emit(page, 'current-replacement-after-cancelled-initial');
  await expect.poll(() => entries(posts).filter(row => row.message === 'current-replacement-after-cancelled-initial').length).toBe(1);
  assert.equal(posts.length, 1);
  assert.equal(entries(posts).some(row => row.message === 'cancelled-initial-bootstrap-local-only'), false);
  assertNoScopeKeys(posts);
});
