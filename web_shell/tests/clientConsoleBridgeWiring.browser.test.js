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
const aliases = Object.fromEntries(['react', 'react-dom'].map(name => [name, path.join(nodeModules, name)]));
let browser;
let shellScript;
let embedScript;

const fixtureChatContext = {
  name: 'console-fixture-chat-context',
  setup(builder) {
    builder.onResolve({ filter: /(?:^|\/)ChatUIContext(?:\.jsx)?$/ }, () => ({ path: 'chat', namespace: 'console-fixture-chat' }));
    builder.onResolve({ filter: /^fixture-chat$/ }, () => ({ path: 'chat', namespace: 'console-fixture-chat' }));
    builder.onLoad({ filter: /.*/, namespace: 'console-fixture-chat' }, () => ({
      contents: `import {createContext,useContext} from 'react';
        export const FixtureChatContext=createContext(null);
        export const useChatUI=()=>useContext(FixtureChatContext);`,
      resolveDir: shell,
    }));
  },
};

async function bundle(contents, plugins = []) {
  const result = await build({
    stdin: { contents, loader: 'jsx', resolveDir: shell }, bundle: true, write: false,
    format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx' }, alias: aliases,
    nodePaths: [nodeModules], plugins,
    define: { 'process.env.NODE_ENV': '"development"', 'process.env': '{}', 'import.meta.env': '{}' },
  });
  return result.outputFiles[0].text;
}

before(async () => {
  shellScript = await bundle(`
    import React,{useEffect,useLayoutEffect,useState} from 'react'; import {createRoot} from 'react-dom/client';
    import {FixtureChatContext} from 'fixture-chat';
    import {NavigationProvider,useNavigation} from ${JSON.stringify(path.join(source, 'providers/NavigationProvider.jsx'))};
    import ShellConsoleBridge from ${JSON.stringify(path.join(source, 'components/debug/ShellConsoleBridge.jsx'))};
    function Consumer({endpoint}){const ctx=useNavigation();
      useLayoutEffect(()=>{(window.consoleNavigationCommits??=[]).push({endpoint,loading:ctx.loading,
        raw:ctx.navigation.client_console_bridge_enabled,public:ctx.client_console_bridge_enabled});});
      return <output data-testid="navigation">{ctx.loading?'loading':JSON.stringify({
      appId:ctx.navigation.appId,raw:ctx.navigation.client_console_bridge_enabled,public:ctx.client_console_bridge_enabled
    })}</output>;}
    function Fixture(){const [state,setState]=useState(window.initialFixture);
      window.setConsoleFixture=patch=>setState(old=>({...old,...patch,revision:old.revision+1}));
      useEffect(()=>{window.consoleFixtureState=state;window.consoleFixtureRevision=state.revision;},[state]);
      return <NavigationProvider config={state.supplied?state.config:null} coreApiUrl={location.origin+state.prefix}>
        <FixtureChatContext.Provider value={state.chat}>
          {state.mountBridge&&<ShellConsoleBridge endpointUrl={location.origin+state.prefix} metadata={{surface:'shell_fixture'}}/>}
          <Consumer endpoint={state.prefix}/>
        </FixtureChatContext.Provider>
      </NavigationProvider>;}
    createRoot(document.querySelector('main')).render(<React.StrictMode><Fixture/></React.StrictMode>);
  `, [fixtureChatContext]);
  embedScript = await bundle(`
    import React,{useEffect,useState} from 'react';import {createRoot} from 'react-dom/client';
    import {MozaiksEmbed} from ${JSON.stringify(path.join(source, 'embed/MozaiksEmbed.jsx'))};
    function Fixture(){const [state,setState]=useState(window.initialFixture);
      window.setConsoleFixture=patch=>setState(old=>({...old,...patch,revision:old.revision+1}));
      useEffect(()=>{window.consoleFixtureState=state;window.consoleFixtureRevision=state.revision;},[state]);
      const optIn=Object.hasOwn(state,'optIn')?{clientConsoleBridgeEnabled:state.optIn}:{};
      return <MozaiksEmbed appId="app-a" userId="owner-a" workflowName="Review"
        runtimeUrl={location.origin+'/authority-a'} mode={state.mode} defaultOpen={true}
        theme={{identity:{name:'Fixture app'}}} {...optIn}/>;}
    createRoot(document.querySelector('main')).render(<React.StrictMode><Fixture/></React.StrictMode>);
  `);
  browser = await chromium.launch();
});
after(async () => browser?.close());

const authority = issuer => ({ required: true, runtime: { enabled: true, provider: 'oidc', local_development: false },
  frontend: { authority: issuer, discovery_url: issuer + '/discovery', client_id: 'fixture-client' } });
const config = (enabled, appId = 'app-a', issuer = 'https://issuer-a.test') => ({
  appId, appName: appId, pages: [], auth: authority(issuer), client_console_bridge_enabled: enabled,
});
const readyChat = () => ({ user: { id: 'owner-a' }, auth: {}, loading: false, initialized: true });

async function fixture(t, initial, { kind = 'shell', configs = {}, hold = [] } = {}) {
  const posts = [];
  const reads = [];
  const gates = new Map();
  const releases = new Map();
  for (const prefix of hold) gates.set(prefix, new Promise(resolve => releases.set(prefix, resolve)));
  const server = http.createServer(async (request, response) => {
    const pathname = new URL(request.url, 'http://fixture.test').pathname;
    if (pathname.endsWith('/api/shell-config')) {
      const prefix = pathname.slice(0, -'/api/shell-config'.length);
      const record = { method: request.method, path: pathname, completed: false };
      reads.push(record);
      const selected = configs[prefix] ?? config(false, prefix);
      await gates.get(prefix);
      response.setHeader('Content-Type', 'application/json');
      response.end(JSON.stringify(selected));
      record.completed = true;
      return;
    }
    if (pathname.endsWith('/api/debug/client-console')) {
      let text = '';
      for await (const chunk of request) text += chunk;
      posts.push({ method: request.method, path: pathname, payload: JSON.parse(text) });
      response.setHeader('Content-Type', 'application/json');
      response.end(JSON.stringify({ accepted: posts.at(-1).payload.entries.length }));
      return;
    }
    if (pathname.includes('/api/')) {
      reads.push({ method: request.method, path: pathname, completed: true });
      response.setHeader('Content-Type', 'application/json');
      if (pathname.endsWith('/api/chats/app-a/Review/start')) {
        response.end(JSON.stringify({ chat_id: 'chat-fixture', workflow_name: 'Review' }));
      } else if (pathname.endsWith('/api/chats/model/app-a/Review/chat-fixture')) {
        response.end(JSON.stringify({ models: [], selected: null, default: null, locked: false }));
      } else {
        response.statusCode = 404;
        response.end(JSON.stringify({ detail: 'Unexpected fixture request' }));
      }
      return;
    }
    const scriptRequest = pathname === '/fixture.js';
    response.setHeader('Content-Type', scriptRequest ? 'text/javascript' : 'text/html');
    response.end(scriptRequest ? (kind === 'embed' ? embedScript : shellScript) :
      '<main></main><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    for (const release of releases.values()) release();
    server.closeAllConnections();
    return new Promise(resolve => server.close(resolve));
  });
  const page = await browser.newPage();
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.addInitScript(value => {
    window.initialFixture = value;
    Object.defineProperty(navigator, 'sendBeacon', { configurable: true, value: () => false });
  }, { revision: 0, supplied: true, config: config(false), prefix: '/authority-a', chat: readyChat(), mountBridge: false, ...initial });
  if (kind === 'embed') await page.routeWebSocket(/\/ws\//, () => {});
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await expect.poll(() => page.evaluate(() => window.consoleFixtureRevision)).toBe(0);
  return { page, posts, reads, release: prefix => releases.get(prefix)?.() };
}

async function update(page, patch) {
  const previous = await page.evaluate(() => window.consoleFixtureRevision);
  await page.evaluate(value => window.setConsoleFixture(value), patch);
  await expect.poll(() => page.evaluate(() => window.consoleFixtureRevision)).toBe(previous + 1);
}
async function navigation(page) {
  await expect(page.getByTestId('navigation')).not.toHaveText('loading');
  return JSON.parse(await page.getByTestId('navigation').textContent());
}
async function logAndHide(page, marker) {
  await page.evaluate(value => { console.log(value); window.dispatchEvent(new Event('pagehide')); }, marker);
  await page.waitForLoadState('networkidle');
}
const entries = posts => posts.flatMap(post => post.payload.entries);
function assertNoPrivateFields(posts) {
  for (const post of posts) {
    const raw = JSON.stringify(post.payload);
    for (const field of ['scopeKey', 'scope_key', 'roles', 'accessToken', 'access_token', 'refreshToken', 'refresh_token', 'idToken', 'id_token']) {
      assert.equal(raw.includes('"' + field + '"'), false, field + ' is never posted by the connector');
    }
  }
}

for (const supplied of [true, false]) {
  test(`navigation ${supplied ? 'static' : 'fetched'} capability is a strict public boolean`, async t => {
    for (const value of [undefined, false, null, 'true', 1, true]) {
      await t.test(String(value), async t => {
        const current = config(value);
        const { page, reads, posts } = await fixture(t, { supplied, config: current }, { configs: { '/authority-a': current } });
        assert.deepEqual(await navigation(page), { appId: 'app-a', raw: value === true, public: value === true });
        assert.equal(reads.filter(row => row.path.endsWith('/api/shell-config')).length > 0, !supplied);
        await logAndHide(page, 'capability-without-mounted-bridge');
        assert.deepEqual(posts, []);
      });
    }
  });
}

for (const nextStatic of [false, true]) {
  test(`late fetched capability cannot replace a new ${nextStatic ? 'static' : 'dynamic'} authority`, async t => {
    const { page, reads, posts, release } = await fixture(t, { supplied: false, mountBridge: true }, {
      hold: ['/authority-a'], configs: { '/authority-a': config(true), '/authority-b': config(false, 'app-b', 'https://issuer-b.test') },
    });
    await expect.poll(() => reads.filter(row => row.path === '/authority-a/api/shell-config').length).toBeGreaterThan(0);
    await expect(page.getByTestId('navigation')).toHaveText('loading');
    await update(page, { supplied: nextStatic, prefix: '/authority-b', config: config(false, 'app-b', 'https://issuer-b.test') });
    assert.deepEqual(await navigation(page), { appId: 'app-b', raw: false, public: false });
    release('/authority-a');
    await expect.poll(() => reads.filter(row => row.path === '/authority-a/api/shell-config').every(row => row.completed)).toBe(true);
    await logAndHide(page, 'new-authority-disabled');
    assert.deepEqual(await navigation(page), { appId: 'app-b', raw: false, public: false });
    assert.deepEqual(posts, []);
  });
}

test('loaded shell capability enables an actual connector with a known actor or settled anonymous actor', async t => {
  for (const user of [{ id: 'owner-a' }, { user_id: 'owner-a' }, { sub: 'owner-a' }, null]) {
    await t.test(user === null ? 'anonymous' : Object.keys(user)[0], async t => {
      const { page, posts } = await fixture(t, { config: config(true), mountBridge: true, chat: { ...readyChat(), user } });
      await navigation(page);
      await logAndHide(page, 'current-scope-question');
      await expect.poll(() => entries(posts).filter(row => row.message === 'current-scope-question').length).toBe(1);
      assert.ok(posts.every(post => post.path === '/authority-a/api/debug/client-console'));
      assertNoPrivateFields(posts);
    });
  }
});

test('enabled connector omits supplied private auth and role values from its public diagnostic', async t => {
  const privateMarkers = ['fixture-private-role', 'fixture-private-credential', 'fixture-private-renewal'];
  const chat = {
    ...readyChat(),
    user: { id: 'owner-a', roles: [privateMarkers[0]] },
    auth: { accessToken: privateMarkers[1], refreshToken: privateMarkers[2] },
  };
  const { page, posts } = await fixture(t, { config: config(true), mountBridge: true, chat });
  await navigation(page);
  await logAndHide(page, 'public-diagnostic-with-private-fixture-inputs');
  await expect.poll(() => entries(posts).filter(row => row.message === 'public-diagnostic-with-private-fixture-inputs').length).toBe(1);
  assertNoPrivateFields(posts);
  const payloads = JSON.stringify(posts.map(post => post.payload));
  for (const marker of privateMarkers) {
    assert.equal(payloads.includes(marker), false, 'private fixture value is not posted');
  }
});

test('connector rejects unsettled and malformed actor state without spending a console request', async t => {
  const states = [
    ['loading', { ...readyChat(), loading: true }],
    ['uninitialized', { ...readyChat(), initialized: false }],
    ['missing-actor-id', { ...readyChat(), user: {} }],
    ['blank-actor-id', { ...readyChat(), user: { id: '' } }],
    ['nonobject-actor', { ...readyChat(), user: 'owner-a' }],
    ['undefined-actor', { ...readyChat(), user: undefined }],
    ['false-actor', { ...readyChat(), user: false }],
    ['zero-actor', { ...readyChat(), user: 0 }],
    ['empty-string-actor', { ...readyChat(), user: '' }],
  ];
  for (const [name, chat] of states) {
    await t.test(name, async t => {
      const { page, posts } = await fixture(t, { config: config(true), mountBridge: true, chat });
      if (name === 'undefined-actor') {
        await page.evaluate(() => window.setConsoleFixture({
          chat: { ...window.consoleFixtureState.chat, user: undefined },
        }));
        await expect.poll(() => page.evaluate(() => window.consoleFixtureRevision)).toBe(1);
        assert.equal(await page.evaluate(() => Object.hasOwn(window.consoleFixtureState.chat, 'user')), true);
        assert.equal(await page.evaluate(() => window.consoleFixtureState.chat.user === undefined), true);
      }
      await navigation(page);
      await logAndHide(page, 'must-stay-local');
      assert.deepEqual(posts, []);
    });
  }
});

test('connector refuses an enabled capability without a loaded app identity', async t => {
  const { page, posts } = await fixture(t, {
    config: config(true, null), mountBridge: true,
    chat: { ...readyChat(), config: { chat: { defaultAppId: 'app-a' } } },
  });
  await navigation(page);
  await logAndHide(page, 'unknown-app');
  assert.deepEqual(posts, []);
});

for (const replace of ['user', 'auth']) {
  test(`replacing the trusted ${replace} object discards buffered records despite an unchanged actor id`, async t => {
    const { page, posts } = await fixture(t, { config: config(true), mountBridge: true });
    await navigation(page);
    await page.evaluate(key => {
      console.log('before-trusted-object-replacement');
      const current = window.consoleFixtureState.chat;
      window.setConsoleFixture({ chat: { ...current, [key]: { ...current[key] } } });
    }, replace);
    await expect.poll(() => page.evaluate(() => window.consoleFixtureRevision)).toBe(1);
    await logAndHide(page, 'after-trusted-object-replacement');
    await expect.poll(() => entries(posts).filter(row => row.message === 'after-trusted-object-replacement').length).toBe(1);
    assert.equal(entries(posts).some(row => row.message === 'before-trusted-object-replacement'), false);
    assertNoPrivateFields(posts);
  });
}

test('a static config object cannot authorize a different endpoint until explicitly replaced', async t => {
  const { page, posts } = await fixture(t, { config: config(true), mountBridge: true });
  await navigation(page);
  await logAndHide(page, 'approved-static-authority-a');
  await expect.poll(() => entries(posts).filter(row => row.message === 'approved-static-authority-a').length).toBe(1);
  await page.evaluate(() => { window.originalStaticConsoleConfig = window.consoleFixtureState.config; });
  await update(page, { prefix: '/authority-b' });
  assert.equal(await page.evaluate(() => window.consoleFixtureState.config === window.originalStaticConsoleConfig), true);
  const firstChangedEndpointCommit = await page.evaluate(() =>
    window.consoleNavigationCommits.find(row => row.endpoint === '/authority-b'));
  assert.equal(firstChangedEndpointCommit.raw, false, 'the first public render cannot carry an old capability to a new endpoint');
  assert.equal(firstChangedEndpointCommit.public, false);
  await page.evaluate(() => {
    console.log('same-static-config-new-endpoint-immediate');
    window.dispatchEvent(new Event('pagehide'));
  });
  await page.waitForLoadState('networkidle');
  assert.deepEqual(await navigation(page), { appId: 'app-a', raw: false, public: false });
  await logAndHide(page, 'same-static-config-new-endpoint-settled');
  assert.equal(entries(posts).some(row => row.message === 'same-static-config-new-endpoint-immediate'), false);
  assert.equal(entries(posts).some(row => row.message === 'same-static-config-new-endpoint-settled'), false);
  await page.evaluate(() => window.setConsoleFixture({ config: { ...window.consoleFixtureState.config } }));
  await expect.poll(() => page.evaluate(() => window.consoleFixtureRevision)).toBe(2);
  assert.equal(await page.evaluate(() => window.consoleFixtureState.config === window.originalStaticConsoleConfig), false);
  assert.deepEqual(await navigation(page), { appId: 'app-a', raw: true, public: true });
  await logAndHide(page, 'approved-replacement-static-authority-b');
  await expect.poll(() => entries(posts).filter(row => row.message === 'approved-replacement-static-authority-b').length).toBe(1);
  assert.deepEqual(posts.filter(post => post.payload.entries.some(row => row.message === 'approved-static-authority-a')).map(post => post.path),
    ['/authority-a/api/debug/client-console']);
  assert.deepEqual(posts.filter(post => post.payload.entries.some(row => row.message === 'approved-replacement-static-authority-b')).map(post => post.path),
    ['/authority-b/api/debug/client-console']);
  assertNoPrivateFields(posts);
});

test('the shell connector never requests diagnostics configuration separately', async t => {
  const { page, reads, posts } = await fixture(t, { supplied: false, mountBridge: true }, { configs: { '/authority-a': config(false) } });
  await navigation(page);
  await logAndHide(page, 'disabled-with-config-loaded');
  assert.ok(reads.length > 0);
  assert.ok(reads.every(row => row.path === '/authority-a/api/shell-config'));
  assert.deepEqual(posts, []);
});

for (const mode of ['inline', 'floating']) {
  test(`actual ${mode} embed requires a strict explicit opt-in`, async t => {
    for (const value of [undefined, false, 'true', true]) {
      await t.test(String(value), async t => {
        const initial = { mode };
        if (value !== undefined) initial.optIn = value;
        const { page, posts, reads } = await fixture(t, initial, { kind: 'embed' });
        await expect(page.locator('[data-app-id="app-a"]')).toBeVisible();
        await page.waitForLoadState('networkidle');
        await logAndHide(page, 'embed-explicit-opt-in');
        if (value === true) {
          await expect.poll(() => entries(posts).filter(row => row.message === 'embed-explicit-opt-in').length).toBe(1);
        } else {
          assert.deepEqual(posts, []);
        }
        assert.equal(reads.some(row => row.path.endsWith('/api/shell-config')), false, 'embed does not invent a new capability request');
        assertNoPrivateFields(posts);
      });
    }
  });
}
