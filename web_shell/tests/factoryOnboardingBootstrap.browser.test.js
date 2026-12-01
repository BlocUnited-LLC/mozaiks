import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);
const chat = path.join(root, 'chat-ui/src');
const installer = path.join(root, 'factory_app/app/ui/installOnboardingTour.jsx');
const nodeModules = path.join(shell, 'node_modules');
const stepIds = ['create_app', 'explore_apps', 'open_support'];
const status = (completed = []) => ({
  dismissed: false, progress: completed.length * 100 / stepIds.length,
  steps: Object.fromEntries(stepIds.map(id => [id, { completed: completed.includes(id) }])),
});
let script;
let browser;

before(async () => {
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React,{useLayoutEffect,useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import {installOnboardingTour} from ${JSON.stringify(installer)};
      import {createAuthAdapter} from ${JSON.stringify(path.join(chat, 'auth/authAdapter.js'))};
      const subscriptions=[],reads=[],adapters=new Map(),userReadGates=new Map(),heldUserReads=[];
      const actor=id=>id?{id,name:id,roles:['user']}:null;
      function makeAdapter(name,{user=null,holdInitial=false}={}){
        let resolveInitial,initialRead=false;
        const initial=new Promise(resolve=>{resolveInitial=resolve});
        const state={name,user:actor(user),resolveInitial,reads:0,tokenRevision:0,readGates:[]};
        state.adapter={
          getAccessToken:()=>state.user?'fixture-'+state.user.id+(state.tokenRevision?'-r'+state.tokenRevision:''):null,
          getCurrentUser:()=>{
            reads.push(name);state.reads+=1;
            if(holdInitial&&!initialRead){initialRead=true;return initial;}
            if(state.readGates.length){
              const gate=state.readGates.shift();heldUserReads.push({name,gate:gate.name});return gate.promise;
            }
            return Promise.resolve(state.user);
          },
          onAuthStateChange:callback=>{
            const subscription={name,callback,active:true};subscriptions.push(subscription);
            callback(state.user);
            return()=>{subscription.active=false;};
          },
        };
        adapters.set(name,state);return state.adapter;
      }
      function install(name){
        window.mozaiksAuth=adapters.get(name).adapter;
        installOnboardingTour();
      }
      window.fixture={
        subscriptions,reads,heldUserReads,makeAdapter,install,
        emit(name,id){
          const state=adapters.get(name);state.user=actor(id);
          for(const row of subscriptions)if(row.name===name&&row.active)row.callback(state.user);
        },
        releaseInitial(name,id){adapters.get(name).resolveInitial(actor(id));},
        holdUserRead(name,gateName){
          let resolve;const promise=new Promise(done=>{resolve=done});
          const gate={name:gateName,promise,resolve};userReadGates.set(gateName,gate);
          adapters.get(name).readGates.push(gate);
        },
        releaseUserRead(gateName,id){userReadGates.get(gateName).resolve(actor(id));},
        reauthenticate(name){
          const state=adapters.get(name);state.tokenRevision+=1;
          for(const row of subscriptions)if(row.name===name&&row.active)row.callback({...state.user});
        },
        fireRetired(name,id){
          for(const row of subscriptions)if(row.name===name&&!row.active)row.callback(actor(id));
        },
        installLocal(){
          window.mozaiksAuth=createAuthAdapter({appId:'mozaiks-factory',authConfig:{
            required:false,contract:null,frontend:null,runtime:{
              enabled:false,provider:'none',local_development:true,
              user:{id:'local-builder',roles:['user']},
            },
          }});
          installOnboardingTour();
        },
      };
      function Host(){
        const [clicks,setClicks]=useState(0);
        useLayoutEffect(()=>{
          if(window.initialFixture.local)window.fixture.installLocal();
          else{makeAdapter('adapter-a',window.initialFixture);install('adapter-a');}
          window.fixtureReady=true;
        },[]);
        return <section><h1>Factory onboarding fixture</h1>
          <button onClick={()=>setClicks(value=>value+1)}>Use shell</button>
          <output data-testid="shell-clicks">{clicks}</output>
          <nav><a href="/apps">My Apps</a><a href="/usage">Usage</a><a href="/support">Support</a></nav>
        </section>;
      }
      createRoot(document.querySelector('main')).render(<Host/>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx' },
    alias: {
      react: path.join(nodeModules, 'react'),
      'react-dom': path.join(nodeModules, 'react-dom'),
    },
    nodePaths: [nodeModules],
    define: { 'process.env.NODE_ENV': '"development"', 'process.env': '{}', 'import.meta.env': '{}' },
    plugins: [{
      name: 'actual-factory-tour',
      setup(builder) {
        builder.onResolve({ filter: /^@mozaiks\/chat-ui\/ui$/ }, () => ({ path: 'tour', namespace: 'actual-tour' }));
        builder.onLoad({ filter: /.*/, namespace: 'actual-tour' }, () => ({ resolveDir: shell, contents: `
          export {default as OnboardingTour} from ${JSON.stringify(path.join(chat, 'ui/components/OnboardingTour.jsx'))};
          export {parseOnboardingConfigSource} from ${JSON.stringify(path.join(chat, 'ui/lib/onboardingConfig.js'))};
        ` }));
        builder.onResolve({ filter: /onboarding\.yaml\?raw$/ }, args => ({
          path: path.resolve(args.resolveDir, args.path.slice(0, -4)), namespace: 'onboarding-yaml',
        }));
        builder.onLoad({ filter: /.*/, namespace: 'onboarding-yaml' }, async args => ({
          contents: await fs.readFile(args.path, 'utf8'), loader: 'text',
        }));
      },
    }],
  });
  script = bundle.outputFiles[0].text;
  browser = await chromium.launch({ timeout: 15000 });
});
after(async () => browser?.close());

async function fixture(t, initial = {}) {
  const calls = [], credentials = [], failures = [], held = [], holds = new Map(), statuses = new Map();
  const key = (action, actor) => action + ':' + actor;
  const reply = (response, value, code = 200) => {
    response.statusCode = code;
    response.setHeader('Content-Type', 'application/json');
    response.end(JSON.stringify(value));
  };
  const server = http.createServer(async (request, response) => {
    try {
      const url = new URL(request.url, 'http://fixture.test');
      if (url.pathname.startsWith('/api/')) {
        const action = url.pathname.slice('/api/modules/user_onboarding/'.length);
        assert.equal(url.pathname, '/api/modules/user_onboarding/' + action);
        assert.ok(['get_onboarding_status', 'complete_step', 'dismiss_onboarding'].includes(action));
        assert.equal(request.method, 'POST');
        let body = '';
        for await (const chunk of request) body += chunk;
        const input = JSON.parse(body);
        const authorization = request.headers.authorization;
        const credential = authorization?.match(/^Bearer fixture-(builder-a|builder-b)(?:-r([0-9]+))?$/);
        const actor = credential ? credential[1]
          : initial.local && authorization === undefined ? 'local-builder' : 'anonymous';
        const call = { action, actor, input };
        calls.push(call);
        credentials.push({ action, actor, revision: credential ? Number(credential[2] || 0) : null });
        if (actor === 'anonymous') return reply(response, {}, 403);
        const queue = holds.get(key(action, actor));
        if (queue?.length) {
          const gate = queue.shift();
          held.push({ gate, call, response });
          return;
        }
        return reply(response, action === 'get_onboarding_status' ? statuses.get(actor) || status() : {});
      }
      assert.ok(url.pathname === '/' || url.pathname === '/fixture.js', 'Unexpected fixture route');
      const isScript = url.pathname === '/fixture.js';
      response.setHeader('Content-Type', isScript ? 'text/javascript' : 'text/html');
      response.end(isScript ? script : '<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,"><style>body{margin:32px;font:16px sans-serif}nav{display:flex;gap:24px;margin-top:32px}button,a{padding:8px}.fixed{position:fixed}.absolute{position:absolute}.pointer-events-none{pointer-events:none}</style><main></main><script type="module" src="/fixture.js"></script>');
    } catch (error) {
      failures.push(error.message);
      if (!response.headersSent) reply(response, {}, 500);
      else response.end();
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.closeAllConnections();
    return new Promise(resolve => server.close(resolve));
  });
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  t.after(() => page.close());
  const errors = [];
  let mainNavigations = 0;
  page.on('framenavigated', frame => { if (frame === page.mainFrame()) mainNavigations += 1; });
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(value => { window.initialFixture = value; }, initial);
  await page.goto('http://127.0.0.1:' + server.address().port);
  await expect.poll(() => page.evaluate(() => window.fixtureReady)).toBe(true);
  t.after(() => {
    assert.deepEqual(errors, []);
    assert.deepEqual(failures, []);
    assert.equal(calls.some(call => call.actor === 'anonymous'), false);
  });
  return {
    page, calls, credentials, statuses, navigationCount: () => mainNavigations,
    hold(action, actor, gate) {
      const id = key(action, actor);
      if (!holds.has(id)) holds.set(id, []);
      holds.get(id).push(gate);
    },
    async waitHeld(gate) {
      await expect.poll(() => held.filter(row => row.gate === gate).length).toBe(1);
    },
    release(gate, value) {
      const index = held.findIndex(row => row.gate === gate);
      assert.ok(index >= 0, 'Expected a held response');
      const row = held.splice(index, 1)[0];
      reply(row.response, value);
    },
  };
}
const dialog = page => page.getByRole('dialog', { name: /Onboarding step/ });
const reads = calls => calls.filter(call => call.action === 'get_onboarding_status');
async function settle(page) {
  await page.evaluate(async () => {
    await Promise.resolve();
    await new Promise(resolve => requestAnimationFrame(resolve));
    await new Promise(resolve => requestAnimationFrame(resolve));
  });
}
async function emit(page, id, name = 'adapter-a') {
  await page.evaluate(({ name, id }) => window.fixture.emit(name, id), { name, id });
}
async function expectStep(page, number) {
  await expect(page.getByRole('dialog', { name: 'Onboarding step ' + number + ' of 3', exact: true })).toBeVisible();
}
async function releaseResponse(fixture, gate, action, value) {
  const received = fixture.page.waitForResponse(response => new URL(response.url()).pathname === '/api/modules/user_onboarding/' + action);
  fixture.release(gate, value);
  await (await received).finished();
  await settle(fixture.page);
}

test('Factory tour waits for delayed login without a reload or blocking its host', { timeout: 15000 }, async t => {
  const f = await fixture(t, { holdInitial: true });
  await expect.poll(() => f.page.evaluate(() => window.fixture.reads.length)).toBeGreaterThan(0);
  await expect(dialog(f.page)).toHaveCount(0);
  assert.deepEqual(f.calls, []);
  await f.page.getByRole('button', { name: 'Use shell', exact: true }).click();
  await expect(f.page.getByTestId('shell-clicks')).toHaveText('1');
  f.hold('get_onboarding_status', 'builder-a', 'login-status');
  await emit(f.page, 'builder-a');
  await f.waitHeld('login-status');
  await expect(dialog(f.page)).toHaveCount(0);
  await f.page.getByRole('button', { name: 'Use shell', exact: true }).click();
  await expect(f.page.getByTestId('shell-clicks')).toHaveText('2');
  await releaseResponse(f, 'login-status', 'get_onboarding_status', status());
  await expectStep(f.page, 1);
  assert.equal(reads(f.calls).length, 1);
  await f.page.evaluate(() => window.fixture.releaseInitial('adapter-a', null));
  await settle(f.page);
  await expectStep(f.page, 1);
  assert.equal(f.navigationCount(), 1);
  assert.deepEqual(reads(f.calls), [{ action: 'get_onboarding_status', actor: 'builder-a', input: {} }]);
});

test('same-actor events preserve progress and do not reload a dismissed tour', { timeout: 15000 }, async t => {
  const f = await fixture(t);
  await emit(f.page, 'builder-a');
  await expectStep(f.page, 1);
  await emit(f.page, 'builder-a');
  await emit(f.page, 'builder-a');
  await f.page.getByRole('button', { name: 'Next', exact: true }).click();
  await expectStep(f.page, 2);
  await emit(f.page, 'builder-a');
  await settle(f.page);
  await expectStep(f.page, 2);
  await f.page.getByRole('button', { name: 'Skip tour', exact: true }).click();
  await expect(dialog(f.page)).toHaveCount(0);
  await emit(f.page, 'builder-a');
  await settle(f.page);
  await expect(dialog(f.page)).toHaveCount(0);
  assert.deepEqual(f.calls, [
    { action: 'get_onboarding_status', actor: 'builder-a', input: {} },
    { action: 'complete_step', actor: 'builder-a', input: { step_id: 'create_app' } },
    { action: 'dismiss_onboarding', actor: 'builder-a', input: {} },
  ]);
});

test('new auth events win over a stale initial actor snapshot', { timeout: 15000 }, async t => {
  const f = await fixture(t, { holdInitial: true });
  await expect.poll(() => f.page.evaluate(() => window.fixture.reads.length)).toBeGreaterThan(0);
  await emit(f.page, 'builder-b');
  await expectStep(f.page, 1);
  await f.page.evaluate(() => window.fixture.releaseInitial('adapter-a', 'builder-a'));
  await settle(f.page);
  await expectStep(f.page, 1);
  assert.deepEqual(reads(f.calls).map(call => call.actor), ['builder-b']);
  await emit(f.page, null);
  await expect(dialog(f.page)).toHaveCount(0);
  await settle(f.page);
  assert.equal(reads(f.calls).length, 1);
});

test('logout and actor changes discard a pending old status response', { timeout: 15000 }, async t => {
  const f = await fixture(t);
  f.hold('get_onboarding_status', 'builder-a', 'old-status');
  await emit(f.page, 'builder-a');
  await f.waitHeld('old-status');
  await emit(f.page, null);
  await expect(dialog(f.page)).toHaveCount(0);
  f.statuses.set('builder-b', status(['create_app', 'explore_apps']));
  await emit(f.page, 'builder-b');
  await expectStep(f.page, 3);
  await releaseResponse(f, 'old-status', 'get_onboarding_status', status());
  await expectStep(f.page, 3);
  await emit(f.page, null);
  await expect(dialog(f.page)).toHaveCount(0);
  assert.deepEqual(reads(f.calls).map(call => call.actor), ['builder-a', 'builder-b']);
});

test('bootstrap retry reuses the root and cancels replaced adapter snapshots and callbacks', { timeout: 15000 }, async t => {
  const f = await fixture(t, { holdInitial: true });
  await expect.poll(() => f.page.evaluate(() => window.fixture.reads.length)).toBeGreaterThan(0);
  await f.page.evaluate(() => {
    window.fixture.makeAdapter('adapter-b', { user: 'builder-b' });
    window.fixture.install('adapter-b');
  });
  await expectStep(f.page, 1);
  await expect.poll(() => f.page.evaluate(() => window.fixture.subscriptions.filter(row => row.name === 'adapter-a' && row.active).length)).toBe(0);
  await f.page.evaluate(() => {
    window.fixture.releaseInitial('adapter-a', 'builder-a');
    window.fixture.fireRetired('adapter-a', 'builder-a');
    window.fixture.install('adapter-b');
  });
  await settle(f.page);
  await expectStep(f.page, 1);
  await expect(f.page.locator('[data-mozaiks-overlay="onboarding-tour"]')).toHaveCount(1);
  assert.deepEqual(reads(f.calls).map(call => call.actor), ['builder-b']);
  assert.equal(await f.page.evaluate(() => window.fixture.subscriptions.filter(row => row.active).length), 1);
});

test('an old final-step completion cannot dismiss the next actor tour', { timeout: 15000 }, async t => {
  const f = await fixture(t);
  f.statuses.set('builder-a', status(['create_app', 'explore_apps']));
  await emit(f.page, 'builder-a');
  await expectStep(f.page, 3);
  f.hold('complete_step', 'builder-a', 'old-complete');
  await f.page.getByRole('button', { name: 'Done', exact: true }).click();
  await f.waitHeld('old-complete');
  await emit(f.page, 'builder-b');
  await expectStep(f.page, 1);
  await releaseResponse(f, 'old-complete', 'complete_step', {});
  await expectStep(f.page, 1);
  assert.equal(f.calls.filter(call => call.action === 'dismiss_onboarding').length, 0);
  assert.deepEqual(f.calls.filter(call => call.action === 'complete_step'), [
    { action: 'complete_step', actor: 'builder-a', input: { step_id: 'open_support' } },
  ]);
});

test('same-actor reauthentication replaces a held old credential read', { timeout: 15000 }, async t => {
  const f = await fixture(t);
  await expect.poll(() => f.page.evaluate(() => window.fixture.reads.length)).toBeGreaterThan(0);
  await settle(f.page);
  await f.page.evaluate(() => window.fixture.holdUserRead('adapter-a', 'old-credential-read'));
  await emit(f.page, 'builder-a');
  await expect.poll(() => f.page.evaluate(() => window.fixture.heldUserReads.length)).toBe(1);
  assert.deepEqual(f.calls, []);
  await f.page.evaluate(() => window.fixture.reauthenticate('adapter-a'));
  await expectStep(f.page, 1);
  await f.page.evaluate(() => window.fixture.releaseUserRead('old-credential-read', 'builder-a'));
  await settle(f.page);
  await expectStep(f.page, 1);
  assert.deepEqual(f.credentials, [
    { action: 'get_onboarding_status', actor: 'builder-a', revision: 1 },
  ]);
});

test('the real local-development adapter loads once with its tokenless fixed user', { timeout: 15000 }, async t => {
  const f = await fixture(t, { local: true });
  await expectStep(f.page, 1);
  assert.equal(reads(f.calls).length, 1);
  assert.equal(await f.page.evaluate(() => window.mozaiksAuth.getAccessToken()), null);
  await f.page.evaluate(() => window.fixture.installLocal());
  await expect.poll(() => reads(f.calls).length).toBe(2);
  await expectStep(f.page, 1);
  await settle(f.page);
  // A replacement fixed adapter is a fresh auth binding; its synchronous event
  // and async initial snapshot must still produce only one read per binding.
  assert.equal(reads(f.calls).length, 2);
  await f.page.getByRole('button', { name: 'Skip tour', exact: true }).click();
  await expect(dialog(f.page)).toHaveCount(0);
  assert.deepEqual(f.calls.map(call => [call.action, call.actor]), [
    ['get_onboarding_status', 'local-builder'],
    ['get_onboarding_status', 'local-builder'],
    ['dismiss_onboarding', 'local-builder'],
  ]);
});
