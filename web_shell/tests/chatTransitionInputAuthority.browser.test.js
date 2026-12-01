import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import test, { after, before } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { chromium, expect } from '@playwright/test';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ui = path.resolve(shell, '../chat-ui/src');
let browser;
let server;
let origin;

before(async () => {
  const source = await readFile(path.join(ui, 'pages/ChatPage.js'), 'utf8');
  const callbackStart = source.indexOf('  const handlePendingTransitionNavigate = useCallback(');
  const callbackEnd = source.indexOf('\n  );', callbackStart) + '\n  );'.length;
  assert.ok(callbackStart >= 0 && callbackEnd > callbackStart, 'the live ChatPage transition callback must exist');
  const callback = source.slice(callbackStart, callbackEnd);
  const eventCase = source.split("      case 'transition_requested': {")[1].split("      case 'context_switched':")[0];
  assert.ok(eventCase, 'the live ChatPage transition event handler must exist');
  // Run the current ChatPage event/callback verbatim. The real transition screen,
  // auth transport, React lifecycle and browser HTTP request remain in the test.
  const bundle = await build({
    stdin: { loader: 'jsx', resolveDir: shell, contents: `
      import React, {useCallback, useRef, useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import {BrowserRouter, useLocation, useNavigate} from 'react-router-dom';
      import {authFetch} from ${JSON.stringify(path.join(ui, 'adapters/api.js'))};
      import {TransitionScreen} from ${JSON.stringify(path.join(ui, 'ui/screens/TransitionScreen.jsx'))};
      import {registerComponent} from ${JSON.stringify(path.join(ui, 'registry/componentRegistry.js'))};
      const noop=()=>{}, user={id:'owner',app_id:'host'}, appId='host', config={appId:'host'};
      const auth={getAccessToken:()=> 'fixture-token'}; window.mozaiksAuth=auth;
      const resolveKnownWorkflowName=name=>name, rememberWorkflowChatSession=noop;
      const setActiveChatId=noop,setActiveWorkflowName=noop,setCompletionData=noop,setConnectionInitialized=noop;
      const setConversationMode=noop,setCurrentWorkflowName=noop,setWorkflowCompleted=noop,setWs=noop;
      registerComponent('AuthorityChoice',({transition,onResolve})=>{
        const [note,setNote]=useState('');
        return <section><p>{transition.context.display_label}</p>
          <label>User note<input value={note} onChange={event=>setNote(event.target.value)}/></label>
          <button onClick={()=>onResolve('apply',{user_note:note})}>Continue with note</button></section>;
      });
      function Fixture(){
        const navigate=useNavigate(), location=useLocation();
        const [pendingTransitionId,setPendingTransitionId]=useState(null);
        const [pendingTransitionContext,setPendingTransitionContext]=useState({});
        const [currentChatId,setCurrentChatId]=useState('producer-chat');
        const wsRef=useRef({close(){window.closedProducerSocket=true}});
        const validatedChatIdRef=useRef(null),queryResumeHandledRef=useRef(null),connectionInProgressRef=useRef(false);
        const currentWorkflowNameRef=useRef('Producer'),workflowReplayPendingRef=useRef(false);
        ${callback}
        window.receiveTransition=payload=>{
          const data={type:'transition_requested',data:payload};
          switch(data.type){case 'transition_requested': {${eventCase}}
        };
        return <><output data-testid="location">{location.pathname}{location.search}</output>
          {pendingTransitionId&&<TransitionScreen transitionId={pendingTransitionId}
            context={pendingTransitionContext} onNavigate={handlePendingTransitionNavigate}/>}</>;
      }
      createRoot(document.getElementById('root')).render(<BrowserRouter><Fixture/></BrowserRouter>);
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic', loader: { '.js': 'jsx', '.css': 'empty' },
    alias: Object.fromEntries(['react', 'react-dom', 'react-router-dom'].map(name => [name, path.join(shell, 'node_modules', name)])),
    define: { 'process.env.NODE_ENV': '"test"', 'process.env': '{}' },
  });
  server = http.createServer((request, response) => {
    response.setHeader('Content-Type', request.url === '/fixture.js' ? 'text/javascript' : 'text/html');
    response.end(request.url === '/fixture.js' ? bundle.outputFiles[0].text
      : '<!doctype html><div id="root"></div><script type="module" src="/fixture.js"></script>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true });
});

after(async () => {
  await browser?.close();
  if (server) await new Promise(resolve => { server.closeAllConnections(); server.close(resolve); });
});

for (const mode of ['choice', 'automatic']) test(`ChatPage ${mode} transition sends caller input without echoing displayed server authority`, async t => {
  const page = await browser.newPage({ viewport: { width: mode === 'choice' ? 390 : 1280, height: 900 } });
  t.after(() => page.close());
  const calls = [];
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/api/transitions/**', async route => {
    const request = route.request();
    if (request.method() === 'GET') return route.fulfill({ json: {
      id: 'review_gate', transition_type: mode === 'choice' ? 'user_choice' : 'chat_session',
      ...(mode === 'choice' ? { ui: { component: 'AuthorityChoice' }, options: [{ id: 'apply', route_to: 'Consumer' }] } : { route_to: 'Consumer' }),
    } });
    calls.push({ body: request.postDataJSON(), authorization: request.headers().authorization });
    return route.fulfill({ json: { resolution_type: 'chat_session', workflow_id: 'Consumer', chat_id: 'consumer-chat' } });
  });
  await page.goto(origin + '/chat?workflow=Producer&chat_id=producer-chat');
  await page.waitForFunction(() => typeof window.receiveTransition === 'function');
  await page.evaluate(() => window.receiveTransition({ transition_id: 'review_gate', context_variables: {
    display_label: 'The exact selected producer result', route_receipt: { approved: true },
    workflow_inputs: { inputs: { source: { value: 'server-only snapshot' } } }, build_registry_id: 'server-binding',
  } }));
  if (mode === 'choice') {
    await expect(page.getByText('The exact selected producer result', { exact: true })).toBeVisible();
    await page.getByLabel('User note').fill('Please clarify the selected result');
    await page.getByRole('button', { name: 'Continue with note', exact: true }).click();
  }
  await expect(page.getByTestId('location')).toHaveText('/chat?mode=workflow&workflow=Consumer&chat_id=consumer-chat');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].authorization, 'Bearer fixture-token');
  assert.deepEqual(calls[0].body, {
    transition_id: 'review_gate', source_chat_id: 'producer-chat', option_id: mode === 'choice' ? 'apply' : null,
    context_variables: mode === 'choice' ? { user_note: 'Please clarify the selected result' } : {},
    app_id: 'host', user_id: 'owner',
  });
  assert.equal(await page.evaluate(() => window.closedProducerSocket), true);
  assert.deepEqual(errors, []);
});
