import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { build, transform } from 'esbuild';
import { chromium } from '@playwright/test';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.dirname(shell);
const ui = path.join(root, 'chat-ui/src');

const failureDetails = [
  'dashboard.yaml: timer action is not declared.',
  'app.json: required planned artifact is missing.',
  'dashboard.yaml: required planned artifact is missing.',
  'Generated app bundles must include app.json.',
  'app.json: authRequired must be true for scoped collections.',
  'modules/session_tracker/backend/schemas.py: example runtime logic is not allowed.',
  'app_runtime_load: AppLoader.load() failed because app.json was not found.',
];
const failureText = `The app build cannot continue.\n\n**Blocking errors:**\n\n${failureDetails.map(line => `- ${line}`).join('\n')}\n\n`
  + '```html\n<img src=x onerror="window.failureInjected=true">\n```\n\n'
  + '<svg onload="window.failureInjected=true"></svg>\n<script>window.failureInjected=true</script>\n'
  + '[Unsafe link](javascript:window.failureInjected=true)';

async function failureMessageFromEvent() {
  const source = await fs.readFile(path.join(ui, 'pages/ChatPage.js'), 'utf8');
  const completion = source.split("case 'run_complete':")[1].split("case 'revision_requested':")[0];
  let messages = [{ id: 'thinking', isThinking: true }];
  vm.runInNewContext(`(() => { switch (data.type) { case 'run_complete': ${completion} } })()`, {
    data: { type: 'run_complete', data: { status: 2, error: failureText } },
    currentChatId: 'failed-chat', currentWorkflowName: 'ExampleWorkflow',
    isFailedWorkflowSession: status => status === 2,
    setLoading() {}, setPendingWorkflowReply() {}, hydrateServerArtifactForChat() {},
    setMessagesWithLogging: update => { messages = update(messages); },
  });
  assert.equal(messages.length, 1);
  assert.equal(messages[0].metadata.event_type, 'workflow_failure');
  assert.equal(messages[0].content, `⚠️ ${failureText}`);
  return messages[0];
}

async function toolResponseCase() {
  const source = await fs.readFile(path.join(ui, 'pages/ChatPage.js'), 'utf8');
  return source.split("case 'tool_response':")[1].split("case 'usage_delta':")[0];
}

const autoToolFailure = {
  type: 'tool_response', interaction_type: 'auto_tool', tool_name: 'generate_and_download',
  call_id: 'export-turn', corr: 'export-turn', status: 'error', success: false,
  content: 'private-path-and-secret',
  payload: { exception: 'private-path-and-secret', outcome_error: 'retry_not_permitted' },
};
const safeToolFailure = 'An automatic step couldn’t finish.';

async function projectToolResponses(events, showSystemMessages = false) {
  const handler = await toolResponseCase();
  let messages = [];
  for (const data of events) {
    vm.runInNewContext(`(() => { switch (data.type) { case 'tool_response': ${handler} } })()`, {
      data, showSystemMessages,
      setMessagesWithLogging: update => { messages = update(messages); },
    });
  }
  return messages;
}

for (const debug of [false, true]) {
  test(`automatic tool failures show safe text without result details (debug=${debug})`, async () => {
    const messages = await projectToolResponses([autoToolFailure], debug);
    assert.equal(messages.length, 1);
    assert.equal(messages[0].content, `⚠️ ${safeToolFailure}`);
    assert.equal(messages[0].sender, 'system');
    assert.doesNotMatch(JSON.stringify(messages), /private-path-and-secret|retry_not_permitted/);
    assert.equal((await projectToolResponses([{ ...autoToolFailure, success: true, status: 'ok' }], debug)).length, 0);
  });
}

test('automatic failure replay is deduplicated by invocation, retaining different tools and turns', async () => {
  const messages = await projectToolResponses([
    autoToolFailure, autoToolFailure,
    { ...autoToolFailure, tool_name: 'validate_bundle' },
    { ...autoToolFailure, call_id: 'next-turn' },
  ]);
  assert.equal(messages.length, 3);
  assert.equal(new Set(messages.map(message => message.id)).size, 3);
});

test('missing automatic result and ordinary tool diagnostics stay hidden without debug', async () => {
  assert.equal((await projectToolResponses([
    { ...autoToolFailure, success: undefined },
    { ...autoToolFailure, interaction_type: 'tool' },
  ])).length, 0);
});

test('terminal failure metadata identifies the card and preserves the complete server message', async () => {
  await failureMessageFromEvent();
});

for (const scenario of [
  { name: 'failed session with stale loading', failed: true, loading: true, output: true, expected: false },
  { name: 'failed session with tool output only', failed: true, loading: false, output: true, expected: false },
  { name: 'retry launching', failed: true, launching: true, loading: true, output: true, expected: false },
  { name: 'active session loading', loading: true, expected: true },
  { name: 'historical tool output after activity stopped', output: true, expected: false },
  { name: 'idle session', expected: false },
]) {
  test(`typing indicator: ${scenario.name}`, async () => {
    const source = await fs.readFile(path.join(ui, 'components/chat/ChatInterface.jsx'), 'utf8');
    const start = source.indexOf('  const showTypingIndicator =');
    const expression = source.slice(start, source.indexOf('  const renderedMessages =', start));
    const visible = vm.runInNewContext(`${expression}\nshowTypingIndicator;`, {
      loading: Boolean(scenario.loading), connectionStatus: 'connected', conversationMode: 'workflow',
      messages: scenario.output ? [{ metadata: { type: 'tool_call_agent_message' } }] : [],
      failedWorkflowRetry: scenario.failed ? { available: true, launching: Boolean(scenario.launching) } : null,
    });
    assert.equal(visible, scenario.expected);
  });
}

async function metadataHarness() {
  const source = (await fs.readFile(path.join(ui, 'pages/ChatPage.js'), 'utf8')).replaceAll('\r\n', '\n');
  const start = source.indexOf('  const withdrawArtifactReview =');
  const callback = source.slice(start, source.indexOf('\n\n  useEffect(', start));
  const requests = [];
  const observed = [];
  const state = {
    useCallback: fn => fn, currentAppId: 'execution-host', currentUserId: 'operator',
    currentChatId: 'failed-chat', currentWorkflowName: 'ExampleWorkflow',
    currentChatIdRef: { current: 'failed-chat' },
    token: 'initial-token', resolveKnownWorkflowName: value => value,
    chatMetaHydratedRef: { current: new Set() },
    artifactRevisionRef: { current: 0 },
    lastArtifactEventRef: { current: null }, artifactAutoClearRef: {}, artifactCacheValidRef: {},
    artifactRestoredOnceRef: {}, reviewContinuationRef: {}, currentArtifactMessages: [],
    setIsSidePanelOpen() {}, setMessagesWithLogging() {}, clearStoredArtifactState() {},
    setCurrentArtifactMessages(update) {
      state.currentArtifactMessages = typeof update === 'function' ? update(state.currentArtifactMessages) : update;
    },
    chatMetaHydrationInFlightRef: { current: new Map() },
    chatMetaHydrationMissedAtRef: { current: new Map() },
    observeSessionMeta: meta => observed.push(meta), isFailedWorkflowSession: status => status === 2,
    setLoading() {}, setCacheSeed() {}, setStoredChatCacheSeed() {}, setChatExists() {}, setBoundChatModels() {},
    logChatPersistence() {}, cacheServerLastArtifact: () => true,
    console: { warn() {} },
  };
  state.api = { get: url => new Promise(resolve => requests.push({ url, token: state.token, resolve })) };
  const hydrate = vm.runInNewContext(`${callback}\nhydrateServerArtifactForChat;`, state);
  const meta = status => ({ exists: true, status, chat_id: 'failed-chat', app_id: 'execution-host',
    workflow_name: 'ExampleWorkflow', last_artifact: { tool_name: 'ExistingReview' } });
  return { state, requests, observed, hydrate, meta };
}

test('late source-chat metadata cannot hydrate state after review succession', async () => {
  const { state, requests, observed, hydrate, meta } = await metadataHarness();
  const mutations = [];
  for (const name of ['cacheServerLastArtifact', 'setLoading', 'setCacheSeed', 'setStoredChatCacheSeed', 'setChatExists']) {
    state[name] = () => mutations.push(name);
  }
  const pending = hydrate();
  state.currentChatIdRef.current = 'next-review';
  requests[0].resolve({ ...meta(0), cache_seed: 'previous-seed' });
  assert.equal(await pending, false);
  assert.deepEqual(observed, []);
  assert.deepEqual(mutations, []);
  assert.equal(state.chatMetaHydrationInFlightRef.current.size, 0);
  assert.equal(state.chatMetaHydratedRef.current.size, 0);
});

for (const event of ['ui.dismiss', 'chat.tool_call_dismiss', 'chat.tool_call_complete', 'dynamic dismiss', 'chat missing']) {
  test(`late metadata cannot restore a withdrawn review after ${event}`, async () => {
    const source = await fs.readFile(path.join(ui, 'pages/ChatPage.js'), 'utf8');
    const incomingStart = source.indexOf('  const handleIncoming = useCallback(');
    const incomingEnd = source.indexOf('    handleIncomingRef.current = handleIncoming;', incomingStart);
    const incoming = source.slice(incomingStart + '  const handleIncoming = useCallback('.length,
      source.lastIndexOf('}, [', incomingEnd) + 1);
    const dynamicStart = source.indexOf("if (update.type === 'ui.dismiss')");
    const dynamic = source.slice(dynamicStart,source.indexOf('// tool_call (InputRequestEvent',dynamicStart));
    for (const visible of [null, 'withdrawn', 'unrelated']) {
      const { state, requests, hydrate, meta } = await metadataHarness();
      const restores = [];
      Object.assign(state, {
        dispatchSurfaceEvent:null,debugFlag:()=>false,initSpinnerShownRef:{current:false},
        conversationModeRef:{current:'workflow'},currentWorkflowNameRef:{current:state.currentWorkflowName},
        resolveKnownWorkflowName:value=>value,setActiveChatId(){},setCurrentWorkflowName(){},
        setActiveWorkflowName(){},rememberWorkflowChatSession(){},setChatStatusProgress(){},
        applySessionStatePendingHarnessDecision(){},applySessionStatePendingTransition(){},
        cacheServerLastArtifact:artifact=>restores.push(artifact),
      });
      const receive = vm.runInContext(`(${incoming})`, state);
      state.lastArtifactEventRef.current = visible;
      if (visible) state.currentArtifactMessages = [{toolCall:{tool_call_id:visible,response_available:true}}];
      const pending = hydrate();
      if (event === 'chat missing') {
        receive({type:'chat_meta',data:{chat_id:state.currentChatId,workflow_name:state.currentWorkflowName,chat_exists:false}});
      } else if (event === 'dynamic dismiss') {
        vm.runInContext(`(update=>{${dynamic}})`, state)({type:'ui.dismiss',tool_call_id:'withdrawn'});
      } else {
        receive({type:event,data:{tool_call_id:'withdrawn'}});
      }
      requests[0].resolve({...meta(0),last_artifact:{tool_call_id:'withdrawn',tool_name:'Review',response_available:true}});
      assert.equal(await pending,false);
      assert.deepEqual(restores,[]);
      if (visible === 'unrelated' && event !== 'chat missing') {
        assert.equal(state.artifactRevisionRef.current,0);
        assert.equal(state.currentArtifactMessages[0].toolCall.response_available,true);
      } else {
        assert.equal(state.artifactRevisionRef.current,1);
        assert.ok(!state.currentArtifactMessages[0]?.toolCall.response_available);
      }
    }
  });
}

test('forced failure metadata bypasses an already hydrated artifact cache', async () => {
  const { requests, observed, hydrate, meta } = await metadataHarness();
  const initial = hydrate();
  requests[0].resolve(meta(0));
  await initial;
  assert.equal(await hydrate(), false);
  const forced = hydrate({ force: true, reason: 'workflow_failed' });
  assert.equal(requests.length, 2);
  requests[1].resolve(meta(2));
  await forced;
  assert.deepEqual(observed.map(value => value.status), [0, 2]);
});

for (const olderFirst of [false, true]) {
  test(`forced failure metadata supersedes an in-flight read across token refresh (olderFirst=${olderFirst})`, async () => {
    const { state, requests, observed, hydrate, meta } = await metadataHarness();
    const initial = hydrate();
    state.token = 'refreshed-token';
    const forced = hydrate({ force: true, reason: 'workflow_failed' });
    assert.equal(requests.length, 2, 'failure refresh must not be dropped behind a stale request');
    assert.deepEqual(requests.map(request => request.token), ['initial-token', 'refreshed-token']);
    if (olderFirst) {
      requests[0].resolve(meta(0));
      await initial;
      assert.equal(state.chatMetaHydrationInFlightRef.current.size, 1);
    }
    requests[1].resolve(meta(2));
    await forced;
    if (!olderFirst) { requests[0].resolve(meta(0)); await initial; }
    assert.deepEqual(observed.map(value => value.status), [2]);
    assert.equal(state.chatMetaHydrationInFlightRef.current.size, 0);
  });
}

test('ChatPage observes persisted status on reopen and refreshes it after terminal failure', async () => {
  const source = await fs.readFile(path.join(ui, 'pages/ChatPage.js'), 'utf8');
  await transform(source, { loader: 'jsx' });
  assert.match(source, /surface: navContext\?\.surface/);
  assert.match(source, /blocked: Boolean\(pendingTransitionId \|\| pendingHarnessDecision \|\| pendingWorkflowReply\)/);
  const hydration = source.split('const hydrateServerArtifactForChat =')[1].split('const handleIncomingRef =')[0];
  assert.match(hydration, /await api\.get\(`\/api\/chats\/meta\//);
  assert.match(hydration, /observeSessionMeta\(meta\)/);
  const completion = source.split("case 'run_complete':")[1].split("case 'revision_requested':")[0];
  assert.match(completion, /hydrateServerArtifactForChat\(/);
  assert.match(completion, /force: true, reason: 'workflow_failed'/);
  assert.equal((source.match(/failedWorkflowRetry=\{failedWorkflowRetry.available \? failedWorkflowRetry : null\}/g) || []).length, 2);
});

test('failed workflow retry uses the existing authenticated launch path', async (t) => {
  const automaticResponse = await toolResponseCase();
  const api = await fs.readFile(path.join(ui, 'adapters/api.js'), 'utf8');
  const authHelpers = api.slice(api.indexOf('function _firstString('), api.indexOf('export class ApiAdapter'));
  const stubs = {
    '../context/ChatUIContext': `export const useChatUI = () => ({
      user: { id: 'operator', app_id: 'wrong-token-default' }, config: { appId: 'wrong-config-default' },
      auth: { getAccessToken: () => window.fixture.token },
    });`,
    '../adapters/api': `const platform = {
      getAccessToken: () => { throw Error('unexpected token fallback'); }, resolveHttpUrl: () => '',
    }; const config = { get: () => '' }; ${authHelpers}`,
    'react-router-dom': `export const useNavigate = () => window.fixture.navigate;
      export const useParams = () => ({});`,
    '../../core/ui/UIToolRenderer': 'export default function UIToolRenderer() { return null; }',
    '../../styles/brandAssets': `export const getBrandLogoSrc = () => '';
      export const applyBrandImageFallback = () => {};`,
    '../../session/chatSessionStorage': 'export const logChatPersistence = () => {};',
  };
  const entry = `
    import React, { useEffect, useState } from 'react';
    import { createRoot } from 'react-dom/client';
    import { useFailedWorkflowRetry } from ${JSON.stringify(path.join(ui, 'hooks/useFailedWorkflowRetry.js'))};
    import ChatInterface from ${JSON.stringify(path.join(ui, 'components/chat/ChatInterface.jsx'))};
    window.fixture = {
      token: 'current-token', requests: [], navigations: [], next: { status: 200, body: { chat_id: 'fresh-chat', workflow_id: 'ResolvedWorkflow' } },
      navigate: (url) => window.fixture.navigations.push(url),
    };
    window.fetch = async (url, options) => {
      const fixture = window.fixture;
      fixture.requests.push({ url, method: options.method, headers: Object.fromEntries(new Headers(options.headers)), body: JSON.parse(options.body) });
      await new Promise(resolve => { fixture.release = resolve; });
      if (fixture.next.network) throw Error('Network unavailable');
      return new Response(JSON.stringify(fixture.next.body), { status: fixture.next.status });
    };
    function Fixture() {
      const [messages, setMessages] = useState([]);
      const [loading, setLoading] = useState(false);
      const [scope, setScope] = useState({ appId: 'execution-host', userId: 'operator', chatId: 'failed-chat',
        workflowName: 'ExampleWorkflow', surface: 'studio', mode: 'workflow', blocked: false });
      const retry = useFailedWorkflowRetry(scope);
      useEffect(() => {
        window.fixture.scope = scope;
        window.fixture.setScope = (patch) => setScope(previous => ({ ...previous, ...patch }));
        window.fixture.observe = retry.observeSessionMeta;
        window.fixture.retry = retry.retry;
        window.fixture.setMessages = setMessages;
        window.fixture.setLoading = setLoading;
        window.fixture.toolResponse = (data, showSystemMessages = false) => {
          const setMessagesWithLogging = setMessages;
          switch (data.type) { case 'tool_response': ${automaticResponse} }
        };
      });
      return <main style={{ height: '100vh', maxWidth: 960, margin: '0 auto', display: 'flex', flexDirection: 'column' }}>
        <ChatInterface messages={messages} onSendMessage={() => {}} workflowName={scope.workflowName}
          loading={loading} connectionStatus="disconnected" conversationMode={scope.mode}
          hideHeader={true} plainContainer={true}
          failedWorkflowRetry={retry.available ? retry : null} />
      </main>;
    }
    createRoot(document.getElementById('root')).render(<Fixture />);
  `;
  const bundle = await build({
    stdin: { contents: entry, resolveDir: shell, loader: 'jsx' }, bundle: true, write: false,
    jsx: 'automatic', loader: { '.js': 'jsx', '.png': 'dataurl', '.css': 'empty' }, nodePaths: [path.join(shell, 'node_modules')],
    alias: { react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom') },
    define: { 'process.env.NODE_ENV': '"test"' },
    plugins: [{ name: 'mock-host-boundaries', setup(builder) {
      builder.onResolve({ filter: /.*/ }, (args) => (
        Object.hasOwn(stubs, args.path) ? { path: args.path, namespace: 'fixture-stub' } : undefined
      ));
      builder.onLoad({ filter: /.*/, namespace: 'fixture-stub' }, (args) => ({ contents: stubs[args.path], loader: 'js' }));
    } }],
  });
  const styles = await postcss([tailwindcss()]).process(
    (await fs.readFile(path.join(shell, 'styles.css'), 'utf8'))
      + `\n@source "${path.join(ui, 'components/chat/ChatInterface.jsx').replaceAll('\\', '/')}";`,
    { from: path.join(shell, 'styles.css') },
  );
  const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
    <style>${styles.css}
      ${await fs.readFile(path.join(ui, 'components/chat/ChatMessage.css'), 'utf8')}
      :root {--color-text-primary:#172026;--color-text-secondary:#52616b;--color-surface:#f5f7f8;--color-primary-light:#0d7666;--color-error:#b91c1c;}
      body {margin:0;background:white;font-family:Arial;}
    </style></head><body><div id="root"></div><script src="/fixture.js"></script></body></html>`;
  const server = http.createServer((req, res) => {
    if (req.url !== '/' && req.url !== '/fixture.js') { res.writeHead(404).end(); return; }
    res.setHeader('Content-Type', req.url === '/fixture.js' ? 'text/javascript' : 'text/html');
    res.end(req.url === '/fixture.js' ? bundle.outputFiles[0].text : html);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  const errors = [];
  const unexpectedRequests = [];
  async function open(viewport = { width: 1280, height: 900 }) {
    const page = await browser.newPage({ viewport });
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      const url = route.request().url();
      if (url === `${baseUrl}/` || url === `${baseUrl}/fixture.js`) return route.continue();
      unexpectedRequests.push(url);
      return route.abort();
    });
    await page.goto(baseUrl);
    await page.waitForFunction(() => window.fixture?.observe);
    return page;
  }
  async function observe(page, patch = {}) {
    await page.evaluate(patch => window.fixture.observe({ exists: true, status: 2,
      chat_id: 'failed-chat', app_id: 'execution-host', workflow_name: 'ExampleWorkflow', ...patch }), patch);
  }
  const retryButton = page => page.getByRole('button', { name: 'Retry failed workflow', exact: true });

  for (const debug of [false, true]) {
    await t.test(`automatic failure is visible during a paused workflow without granting retry (debug=${debug})`, async () => {
      const page = await open();
      await observe(page, { status: 0 });
      await page.evaluate(() => window.fixture.setScope({ blocked: true }));
      await page.evaluate(({ event, debug }) => window.fixture.toolResponse(event, debug), { event: autoToolFailure, debug });
      const message = page.getByText(`⚠️ ${safeToolFailure}`, { exact: true });
      await message.waitFor({ timeout: 2000 });
      await page.evaluate(({ event, debug }) => {
        window.fixture.toolResponse(event, debug);
        window.fixture.toolResponse({ ...event, success: true, status: 'ok' }, debug);
      }, { event: autoToolFailure, debug });
      assert.equal(await message.count(), 1);
      assert.doesNotMatch(await page.locator('body').innerText(), /private-path-and-secret|retry_not_permitted/);
      assert.equal(await page.getByRole('region', { name: 'Workflow failure', exact: true }).count(), 0);
      assert.equal(await retryButton(page).count(), 0);
      assert.deepEqual(await page.evaluate(() => window.fixture.requests), []);
      assert.deepEqual(await page.evaluate(() => window.fixture.navigations), []);
      await page.close();
    });
  }

  await t.test('only current activity shows typing after interactive output or completion', async () => {
    const page = await open();
    const history = [
      {id:'tool-message', sender:'agent', content:'Your app bundle is ready.', metadata:{type:'tool_call_agent_message'}},
    ];
    const typing = page.getByRole('status', {name:'Assistant is typing', exact:true});
    await page.evaluate(messages => window.fixture.setMessages(messages), history);
    assert.equal(await typing.count(), 0, 'completed tool output is not ongoing work');
    await page.evaluate(() => window.fixture.setLoading(true));
    await typing.waitFor({state:'visible'});
    await page.evaluate(() => window.fixture.setLoading(false));
    await typing.waitFor({state:'detached'});
    assert.equal(await page.getByText('Your app bundle is ready.', {exact:true}).isVisible(), true);
    await page.evaluate(messages => window.fixture.setMessages([...messages,
      {id:'thinking', sender:'agent', content:'', isThinking:true}]), history);
    const thinking = page.getByRole('status', {name:'Assistant activity',exact:true});
    await thinking.waitFor({state:'visible'});
    assert.equal(await typing.count(), 0, 'the explicit thinking bubble remains independent');
    await page.evaluate(messages => window.fixture.setMessages(messages), history);
    await thinking.waitFor({state:'detached'});
    assert.equal(await typing.count(), 0, 'clearing current activity cannot resurrect historical typing');
    await page.close();
  });

  for (const status of [0, 1, 'failed', 'paused', null]) {
    await t.test(`does not offer retry for unconfirmed terminal status ${status}`, async () => {
      const page = await open();
      await observe(page, { status });
      assert.equal(await retryButton(page).count(), 0);
      await page.close();
    });
  }
  for (const patch of [{ surface: 'platform' }, { surface: 'user' }, { surface: null }, { mode: 'ask' }, { blocked: true }]) {
    await t.test(`does not offer retry outside eligible Studio state ${JSON.stringify(patch)}`, async () => {
      const page = await open();
      await page.evaluate(patch => window.fixture.setScope(patch), patch);
      await observe(page);
      assert.equal(await retryButton(page).count(), 0);
      assert.equal(await page.evaluate(() => window.fixture.requests.length), 0);
      await page.close();
    });
  }
  for (const patch of [{ chat_id: 'other-chat' }, { app_id: 'other-host' }, { workflow_name: 'OtherWorkflow' }, { exists: false }]) {
    await t.test(`rejects mismatched or missing session metadata ${JSON.stringify(patch)}`, async () => {
      const page = await open();
      await observe(page, patch);
      assert.equal(await retryButton(page).count(), 0);
      await page.close();
    });
  }
  for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    await t.test(`reopened failure restores exact safe details without duplicating live history at ${viewport.width}px`, async () => {
      const page = await open(viewport);
      await observe(page, { failure_message: failureText });
      const card = page.getByRole('region', { name: 'Workflow failure', exact: true });
      await card.waitFor({ timeout: 2000 });
      assert.equal(await card.count(), 1);
      assert.equal(await card.locator('details').getAttribute('open'), null);
      assert.equal(await card.locator('.message-body').isVisible(), false);
      assert.ok((await card.boundingBox()).height < 220);
      await card.locator('summary').click();
      assert.equal(await card.locator('.message-body').textContent(), failureText);
      assert.equal(await card.locator('script, img, svg, a').count(), 0, 'reopened text is not interpreted as HTML or markdown');
      assert.equal(await page.evaluate(() => Boolean(window.failureInjected)), false);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      await observe(page, { app_id: 'foreign', failure_message: 'Foreign message' });
      assert.equal(await card.locator('.message-body').textContent(), failureText);
      const message = await failureMessageFromEvent();
      await page.evaluate(message => window.fixture.setMessages([message]), message);
      await page.waitForFunction(() => document.querySelector('.workflow-failure-message strong'));
      assert.equal(await card.count(), 1, 'the live transcript card supersedes the metadata fallback');
      await page.evaluate(() => window.fixture.setMessages([]));
      await page.waitForFunction(() => !document.querySelector('.workflow-failure-message strong'));
      assert.equal(await card.count(), 1, 'replay clearing the log retains the persisted explanation');
      await page.evaluate(message => window.fixture.setMessages([{ ...message,
        metadata: { ...message.metadata, hideInTranscript: true } }]), message);
      assert.equal(await card.count(), 1, 'a hidden message does not suppress the explanation');
      assert.deepEqual(await page.evaluate(() => window.fixture.requests), []);
      const screenshotDir = path.join(shell, 'test-results/failed-workflow-retry');
      await fs.mkdir(screenshotDir, { recursive: true });
      await page.screenshot({ path: path.join(screenshotDir, `reopened-failure-${viewport.width}.png`), fullPage: true });
      await page.close();
    });
    await t.test(`failure card keeps full safe details available and one retry at ${viewport.width}px`, async () => {
      const page = await open(viewport);
      const message = await failureMessageFromEvent();
      await page.evaluate(message => window.fixture.setMessages([message]), message);
      await observe(page);
      const card = page.getByRole('region', { name: 'Workflow failure', exact: true });
      await card.waitFor();
      assert.equal(await card.getByRole('heading', { name: 'This step couldn’t finish' }).count(), 1);
      const details = card.locator('details');
      const summary = details.locator('summary');
      assert.equal(await summary.textContent(), 'View failure details');
      assert.equal(await details.getAttribute('open'), null);
      assert.equal(await card.locator('.message-body').isVisible(), false);
      assert.equal(await retryButton(page).count(), 1);
      assert.equal(await card.getByRole('button').count(), 0);
      assert.ok((await card.boundingBox()).height < 220, 'closed failure card should stay compact');
      const screenshotDir = path.join(shell, 'test-results/failed-workflow-retry');
      await fs.mkdir(screenshotDir, { recursive: true });
      await page.screenshot({ path: path.join(screenshotDir, `failure-card-${viewport.width}.png`), fullPage: true });
      await summary.focus();
      await page.keyboard.press('Enter');
      assert.equal(await details.getAttribute('open'), '');
      const body = card.locator('.message-body');
      assert.equal(await body.isVisible(), true);
      assert.deepEqual(await body.locator('li').allTextContents(), failureDetails);
      assert.equal(await body.locator('strong').textContent(), 'Blocking errors:');
      assert.equal(await body.locator('pre code').textContent(), '<img src=x onerror="window.failureInjected=true">\n');
      assert.equal(await body.locator('script, [onload], [onerror], a[href^="javascript:"]').count(), 0);
      assert.equal(await page.evaluate(() => Boolean(window.failureInjected)), false);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      await summary.click();
      assert.equal(await body.isVisible(), false);
      assert.deepEqual(await page.evaluate(() => window.fixture.requests), []);
      // Ordinary system prose is not classified from words such as "failed".
      await page.evaluate(message => window.fixture.setMessages([{ ...message, metadata: {} }]), message);
      await card.waitFor({ state: 'detached' });
      assert.equal(await page.getByText('Blocking errors:', { exact: true }).isVisible(), true);
      await page.close();
    });
    await t.test(`submits once with selectors only and navigates after acknowledgement at ${viewport.width}px`, async () => {
      const page = await open(viewport);
      await observe(page);
      await retryButton(page).waitFor();
      assert.equal(await page.getByRole('textbox').isDisabled(), true);
      const screenshotDir = path.join(shell, 'test-results/failed-workflow-retry');
      await fs.mkdir(screenshotDir, { recursive: true });
      await page.screenshot({ path: path.join(screenshotDir, `${viewport.width}.png`), fullPage: true });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      const region = await page.getByRole('region', { name: 'Failed workflow' }).boundingBox();
      const button = await retryButton(page).boundingBox();
      assert.ok(button.x >= region.x && button.x + button.width <= region.x + region.width + 1);
      await page.evaluate(() => { window.fixture.retry(); window.fixture.retry(); });
      await page.waitForFunction(() => document.querySelector('[aria-label="Retry failed workflow"]').disabled);
      assert.deepEqual(await page.evaluate(() => window.fixture.requests), [{
        url: '/api/workflows/trigger', method: 'POST',
        headers: { 'content-type': 'application/json', authorization: 'Bearer current-token' },
        body: { trigger_source: 'manual', context_variables: {}, app_id: 'execution-host', user_id: 'operator',
          source_chat_id: 'failed-chat', retry_failed: true, workflow_id: 'ExampleWorkflow' },
      }]);
      assert.deepEqual(await page.evaluate(() => window.fixture.navigations), []);
      await page.evaluate(() => window.fixture.release());
      await page.waitForFunction(() => window.fixture.navigations.length === 1);
      const url = new URL(await page.evaluate(() => window.fixture.navigations[0]), baseUrl);
      assert.equal(url.pathname, '/chat');
      assert.deepEqual(Object.fromEntries(url.searchParams), {
        mode: 'workflow', workflow: 'ResolvedWorkflow', chat_id: 'fresh-chat', app_id: 'execution-host',
      });
      await page.evaluate(() => window.fixture.retry());
      assert.equal(await page.evaluate(() => window.fixture.requests.length), 1);
      await page.close();
    });
  }
  await t.test('current metadata invalidation clears stale failure detail while missing detail still permits retry', async () => {
    const page = await open();
    const card = page.getByRole('region', { name: 'Workflow failure', exact: true });
    for (const patch of [{ status: 0 }, { status: 1 }, { exists: false },
      { failure_message: null }, { failure_message: '' }, { failure_message: '  ' }, { failure_message: {} }]) {
      await observe(page, { failure_message: failureText });
      await card.waitFor({ timeout: 2000 });
      await observe(page, patch);
      await card.waitFor({ state: 'detached' });
      assert.equal(await retryButton(page).count(), patch.status !== undefined || patch.exists === false ? 0 : 1);
    }
    await observe(page, { failure_message: failureText });
    await card.waitFor();
    await page.evaluate(() => {
      window.fixture.oldObserver = window.fixture.observe;
      window.fixture.setScope({ chatId: 'other-chat' });
    });
    await card.waitFor({ state: 'detached' });
    await page.evaluate(() => window.fixture.oldObserver({ exists: true, status: 2, chat_id: 'failed-chat',
      app_id: 'execution-host', workflow_name: 'ExampleWorkflow', failure_message: 'Stale failure' }));
    assert.equal(await card.count(), 0);
    assert.equal(await retryButton(page).count(), 0);
    assert.deepEqual(await page.evaluate(() => window.fixture.requests), []);
    await page.close();
  });
  for (const outcome of [401, 403, 404, 500, 'network', 'missing_ack', 'old_chat', 'invalid_ack']) {
    await t.test(`launch failure ${outcome} keeps the failed session and allows an explicit retry`, async () => {
      const page = await open();
      await observe(page);
      await page.evaluate(outcome => {
        window.fixture.next = outcome === 'network' ? { network: true }
          : { status: typeof outcome === 'number' ? outcome : 200,
            body: outcome === 'old_chat' ? { chat_id: 'failed-chat', workflow_id: 'ExampleWorkflow' }
              : outcome === 'invalid_ack' ? { chat_id: {}, workflow_id: ['ExampleWorkflow'] }
              : { detail: 'Source build session is not available' } };
      }, outcome);
      await retryButton(page).click();
      await page.evaluate(() => window.fixture.release());
      await page.getByRole('alert').waitFor();
      assert.equal(await retryButton(page).isEnabled(), true);
      assert.deepEqual(await page.evaluate(() => window.fixture.navigations), []);
      assert.equal(await page.evaluate(() => window.fixture.scope.chatId), 'failed-chat');
      if ([401, 403, 404].includes(outcome)) assert.match(await page.getByRole('alert').textContent(), /Source build session is not available/);
      await page.evaluate(() => {
        window.fixture.token = 'refreshed-token';
        window.fixture.next = { status: 200, body: { chat_id: 'fresh-chat', workflow_id: 'ResolvedWorkflow' } };
      });
      await retryButton(page).click();
      assert.equal(await page.getByRole('alert').count(), 0);
      await page.evaluate(() => window.fixture.release());
      await page.waitForFunction(() => window.fixture.navigations.length === 1);
      assert.equal(await page.evaluate(() => window.fixture.requests[1].headers.authorization), 'Bearer refreshed-token');
      await page.close();
    });
  }
  await t.test('token refresh during launch does not replay the request or lose its acknowledgement', async () => {
    const page = await open();
    await observe(page);
    await retryButton(page).click();
    await page.evaluate(() => { window.fixture.token = 'refreshed-token'; window.fixture.retry(); });
    assert.equal(await page.evaluate(() => window.fixture.requests.length), 1);
    assert.equal(await page.evaluate(() => window.fixture.requests[0].headers.authorization), 'Bearer current-token');
    await page.evaluate(() => window.fixture.release());
    await page.waitForFunction(() => window.fixture.navigations.length === 1);
    await page.close();
  });
  for (const patch of [{ userId: 'other-operator', chatId: 'other-chat' }, { userId: 'other-operator' }, { mode: 'ask' }]) {
    await t.test(`scope change ignores stale callbacks and in-flight acknowledgement ${JSON.stringify(patch)}`, async () => {
      const page = await open();
      await observe(page);
      await retryButton(page).click();
      await page.evaluate(patch => {
        window.fixture.oldObserver = window.fixture.observe;
        window.fixture.oldRetry = window.fixture.retry;
        window.fixture.token = 'different-owner-token';
        window.fixture.setScope(patch);
      }, patch);
      await page.waitForFunction(patch => Object.entries(patch).every(([key, value]) => window.fixture.scope[key] === value), patch);
      await page.evaluate(() => {
        window.fixture.oldObserver({ exists: true, status: 2, chat_id: 'failed-chat',
          app_id: 'execution-host', workflow_name: 'ExampleWorkflow' });
        window.fixture.release();
      });
      await page.waitForTimeout(50);
      await page.evaluate(() => window.fixture.oldRetry());
      assert.equal(await retryButton(page).count(), 0);
      assert.deepEqual(await page.evaluate(() => window.fixture.navigations), []);
      assert.equal(await page.evaluate(() => window.fixture.requests.length), 1);
      await page.close();
    });
  }
  assert.deepEqual(errors, []);
  assert.deepEqual(unexpectedRequests, []);
});
