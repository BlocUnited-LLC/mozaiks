import assert from 'node:assert/strict';
import path from 'node:path';
import fs from 'node:fs/promises';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { build } from 'esbuild';
import { reactAlias } from './artifactPreviewFixture.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const src = file => JSON.stringify(path.resolve(shell, '../chat-ui/src', file));

async function chatBundle(configureApi, duringCommit = false) {
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import React from 'react';
      import { createRoot } from 'react-dom/client';
      import { BrowserRouter, useLocation } from 'react-router-dom';
      import ChatPage from ${src('pages/ChatPage.js')};
      import ApprovalCard from ${src('core/ui/ApprovalCard.js')};
      import ShellUIToolRenderer from ${src('core/ui/ShellUIToolRenderer.js')};
      import { registerComponent } from ${src('registry/componentRegistry.js')};
      import { SubscriptionContractReview } from ${src('../../factory_app/workflows/SubscriptionContractDesigner/ui/index.js')};
      import { ChatUIProvider } from ${src('context/ChatUIContext.jsx')};
      import NavigationProvider from ${src('providers/NavigationProvider.jsx')};
      import { WebSocketApiAdapter } from ${src('adapters/api.js')};
      import catalog from ${src('config/workflowConfig.js')};
      const auth = { getAccessToken: () => 'fixture', getCurrentUser: async () => ({id:'owner'}) };
      window.mozaiksAuth = auth;
      window.refreshCatalog = () => catalog.fetchWorkflowConfigs();
      window.catalogDiscoverySettled = () => !catalog.fetchInProgress;
      const api = new WebSocketApiAdapter({baseUrl:location.origin, wsUrl:'ws://catalog.test', auth});
      let pendingReview;
      function deliverReview() {
        const deliver = pendingReview;
        pendingReview = undefined;
        deliver?.();
      }
      ${configureApi ? `(${configureApi})(api, ${duringCommit ? 'fn => { pendingReview = fn; }' : 'null'});` : ''}
      function PlansRouteGate() {
        const {search} = useLocation();
        const gate = window.plansGate;
        if (gate && new URLSearchParams(search).get('chat_id') === 'plans') {
          gate.rendered.resolve();
          throw gate.commit.promise;
        }
        return null;
      }
      registerComponent('SubscriptionContractDesigner:SubscriptionContractReview', SubscriptionContractReview);
      createRoot(document.querySelector('main')).render(
        <BrowserRouter><NavigationProvider config={{appId:'sample', chat_startup_mode:'workflow', entry_point:'Study'}}>
          <ChatUIProvider authAdapter={auth} apiAdapter={api} uiConfig={{chat:{defaultAppId:'sample'}}}
            uiToolRenderer={(event, onResponse) => event.component_type === 'SubscriptionContractReview'
              ? <ShellUIToolRenderer event={event} onResponse={onResponse}/>
              : <ApprovalCard payload={event.payload} onResponse={onResponse}/>}>
            ${duringCommit ? '<React.Profiler id="chat" onRender={deliverReview}><ChatPage/><PlansRouteGate/></React.Profiler>' : '<ChatPage/>'}
          </ChatUIProvider>
        </NavigationProvider></BrowserRouter>);
    ` },
    bundle: true, write: false, format: 'esm', outdir: 'out', jsx: 'automatic',
    loader: { '.js': 'jsx', '.png': 'dataurl' },
    nodePaths: [path.join(shell, 'node_modules')],
    alias: { ...reactAlias, '@mozaiks/chat-ui':path.resolve(shell,'../chat-ui/src'),
      'react-router-dom':path.join(shell, 'node_modules/react-router-dom') },
    define: { 'process.env.NODE_ENV':'"test"', 'process.env':'{}', 'import.meta.env':'{}' },
    plugins: [{ name: 'test-workflows', setup(builder) {
      builder.onResolve({filter:/^virtual:mozaiks-workflow-ui$/}, () => ({path:'registry',namespace:'fixture'}));
      builder.onLoad({filter:/.*/,namespace:'fixture'}, () => ({contents:'export default {}; export const transitionComponents={};'}));
    } }],
  });
  return bundle.outputFiles.find(file => file.path.endsWith('.js')).text;
}

const savedReviewBoundary = reason => JSON.stringify({type:'chat.resume_boundary', data:{
  chat_id:'saved-study', resume_context:{reason}, ag2_resume:{start_index:0,events:[{
    role:'assistant', metadata:{tool_call:{
      tool_name:'review', component_type:'ApprovalCard', tool_call_id:'pending-study', workflow_name:'Study',
      display:'inline', awaiting_response:true, tool_call_completed:false, tool_call_status:'pending',
      response_available:false, payload:{review_id:'study-v1',title:'Review the study'},
    }},
  }]},
}});

test('a fresh Ask link keeps its workflow chat through late discovery and validation retry', async t => {
  const script = await chatBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const [failAt, name] of ['verified link', 'initial lookup failed', 'socket lookup failed'].entries()) {
    await t.test(name, async t => {
      const page = await browser.newPage();
      let release;
      const catalog = new Promise(resolve => { release = resolve; });
      t.after(async () => { release(); await page.close(); });
      const starts = [], sockets = [], entered = [], unexpected = [], lookups = [];
      let recovered = false;
      const switches = [];
      let replay;
      const boundary = savedReviewBoundary;
      page.on('pageerror', error => unexpected.push(error.name));
      await page.route('**/*', async route => {
        const request = route.request();
        const {pathname} = new URL(request.url());
        if (request.isNavigationRequest()) {
          return route.fulfill({contentType:'text/html', body:'<!doctype html><main></main>'});
        }
        if (pathname === '/api/workflows') {
          await catalog;
          return route.fulfill({json:{workflows:[{name:'Study', startup_mode:'AgentDriven'}]}});
        }
        if (pathname === '/api/session/state') {
          return route.fulfill({json:{session_state:{current_chat_id:'saved-study',current_workflow_id:'Study'}}});
        }
        if (pathname === '/api/tool-call/respond') unexpected.push(pathname);
        if (pathname === '/api/general_chats/transcript/sample/ask1') {
          return route.fulfill({json:{chat_id:'ask1',messages:[]}});
        }
        if (pathname.startsWith('/api/chats/exists/')) {
          lookups.push(pathname);
          if (failAt && lookups.length >= failAt) {
            if (!await page.evaluate(() => window.reconnectClicked === true)) return route.fulfill({status:503});
            recovered = true;
          }
          return route.fulfill({json:{exists:pathname === '/api/chats/exists/sample/Study/saved-study'}});
        }
        if (request.method() === 'POST' && pathname.endsWith('/start')) starts.push(pathname);
        return route.fulfill({json:{}});
      });
      await page.routeWebSocket('**/ws/**', socket => {
        const url = new URL(socket.url());
        sockets.push([url.pathname, url.searchParams.get('transport_purpose')]);
        socket.onMessage(raw => {
          const frame = JSON.parse(raw);
          if (frame.type === 'chat.enter_general_mode') {
            entered.push(frame.chat_id);
            if (!failAt) socket.send(boundary('on_connect'));
            socket.send(JSON.stringify({type:'chat.mode_changed', data:{mode:'general', general_chat_id:'ask1'}}));
          }
          if (!failAt && frame.type === 'chat.switch_workflow') {
            switches.push([frame.chat_id, frame.replay_on_switch]);
            socket.send(JSON.stringify({type:'chat.context_switched', data:{
              app_id:'sample', from_chat_id:'saved-study', to_chat_id:frame.chat_id, workflow_name:'Study',
            }}));
            if (frame.replay_on_switch === true) replay = () => socket.send(boundary('client_resume'));
            return;
          }
          if (['chat.switch_workflow', 'user.input.submit'].includes(frame.type)) unexpected.push(frame.type);
        });
        socket.send(JSON.stringify({type:'chat_meta', data:{
          app_id:'sample', user_id:'owner', chat_id:'saved-study', workflow_name:'Study', chat_exists:true,
        }}));
      });
      const link = 'http://catalog.test/chat/sample/Study?mode=ask&chat_id=saved-study';
      await page.goto(link);
      await page.addScriptTag({type:'module', content:script});
      const toggle = page.locator('button[aria-label="Switch to Workflow"]:visible').first();
      const composer = page.locator('form textarea:visible');
      const send = page.getByRole('button', {name:'Send message', exact:true});
      await expect(toggle).toBeDisabled();
      assert.equal(page.url(), link);
      const failed = failAt && page.waitForResponse(r => r.url().includes('/api/chats/exists/') && r.status() === 503);
      release();
      if (failAt) {
        await (await failed).finished();
        await expect(toggle).toBeDisabled();
        await composer.fill('Unsent question');
        await expect(send).toBeDisabled();
        await composer.press('Enter');
        await expect(composer).toHaveValue('Unsent question');
        assert.deepEqual([starts, sockets, unexpected], [[], [], []]);
        const reconnect = page.getByRole('button', {name:'Reconnect', exact:true});
        await reconnect.evaluate(button => button.addEventListener('click', () => {
          window.reconnectClicked = true;
        }, {capture:true, once:true}));
        await reconnect.click();
      }
      await expect.poll(() => unexpected[0] || starts[0] || entered).toEqual(['saved-study']);
      await expect(toggle).toBeEnabled();
      assert.equal(recovered, Boolean(failAt));
      // Wait for the client to bind the General session before composing in that scope.
      await expect.poll(() => page.evaluate(() => localStorage.getItem('mozaiks.active_general_chat_id'))).toBe('ask1');
      await composer.fill('Ask about this study');
      await expect(send).toBeEnabled();
      assert.equal(page.url(), link);
      assert.equal(lookups[0], '/api/chats/exists/sample/Study/saved-study');
      assert.deepEqual(sockets, [['/ws/Study/sample/saved-study/owner', null]]);
      assert.deepEqual([starts, unexpected, switches], [[], [], []]);
      if (failAt) return;

      const saved = page.getByRole('log').getByRole('region', {name:'Inactive saved review', exact:true});
      await expect(page.getByTestId('approval-action-approve')).toHaveCount(0);
      await toggle.click();
      await expect.poll(() => switches).toEqual([['saved-study', true]]);
      // The ACK alone cannot restore the card. Hold replay until URL synchronization.
      await expect.poll(() => new URL(page.url()).searchParams.get('mode')).toBe('workflow');
      await expect(saved).toHaveCount(0);
      replay();
      await expect(saved).toHaveCount(1);
      await expect(saved.locator('div[inert] h2')).toHaveText('Review the study');
      await expect(page.locator('[data-testid="approval-action-approve"]:not([inert] *)')).toHaveCount(0);
      assert.equal(new URL(page.url()).searchParams.get('chat_id'), 'saved-study');
      assert.deepEqual(sockets, [['/ws/Study/sample/saved-study/owner', null]]);
      assert.deepEqual([starts, unexpected, switches], [[], [], [['saved-study', true]]]);
    });
  }
});

test('a saved workflow opens after catalog discovery recovers', async t => {
  const script = await chatBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const recovery of ['Reconnect', 'background discovery']) {
    await t.test(recovery, async t => {
      const page = await browser.newPage();
      t.after(() => page.close());
      const errors = [], sockets = [], closed = [], starts = [], turns = [];
      let activeSocket;
      let available = false, discoveryFailed = false;
      page.on('pageerror', error => errors.push(error.message));
      page.on('console', entry => {
        if (entry.text().includes('All workflow fetch attempts failed')) discoveryFailed = true;
      });
      await page.route('**/*', async route => {
        const { pathname } = new URL(route.request().url());
        if (pathname === '/chat') return route.fulfill({ contentType:'text/html', body:'<!doctype html><main></main>' });
        if (pathname === '/api/workflows') {
          const recovered = recovery === 'Reconnect'
            ? await page.evaluate(() => window.manualReconnectClicked === true)
            : available;
          return route.fulfill(recovered
            ? { json:{workflows:[{name:'Study', startup_mode:'AgentDriven'}]} } : {status:503});
        }
        if (pathname.includes('/api/chats/exists/')) return route.fulfill({json:{exists:true,workflow_name:'Study'}});
        if (pathname.includes('/api/chats/meta/')) return route.fulfill({json:{chat_id:'saved-study',workflow_name:'Study',status:0}});
        if (pathname.endsWith('/start') && route.request().method() === 'POST') starts.push(pathname);
        return route.fulfill({json:{}});
      });
      await page.routeWebSocket('**/ws/**', socket => {
        activeSocket = socket;
        const pathname = new URL(socket.url()).pathname;
        sockets.push(pathname);
        socket.onClose(() => closed.push(pathname));
        socket.onMessage(message => {
          const frame = JSON.parse(message);
          if (frame.type === 'user.input.submit') turns.push(frame);
          if (frame.type === 'chat.switch_workflow') {
            socket.send(JSON.stringify({type:'chat.text', content:'Saved study conversation', agent:'Guide'}));
            socket.send(JSON.stringify({type:'chat.awaiting_reply', data:{chat_id:'saved-study'}}));
          }
        });
        socket.send(JSON.stringify({type:'chat_meta', data:{chat_id:'saved-study', workflow_name:'Study', chat_exists:true}}));
      });
      await page.goto('http://catalog.test/chat?workflow=Study&chat_id=saved-study&mode=workflow');
      await page.addScriptTag({type:'module',content:script});
      await expect.poll(() => errors[0] || discoveryFailed).toBe(true);
      assert.deepEqual(sockets, []);
      // The failure log precedes fetch cleanup; recover after the failed discovery has settled.
      await expect.poll(() => page.evaluate(() => window.catalogDiscoverySettled())).toBe(true);
      if (recovery === 'Reconnect') {
        const reconnect = page.getByRole('button', {name:'Reconnect'});
        await reconnect.evaluate(button => button.addEventListener('click', () => {
          window.manualReconnectClicked = true;
        }, {capture:true, once:true}));
        await reconnect.click();
      } else {
        available = true;
        await page.evaluate(() => window.refreshCatalog());
      }
      await expect(page.getByText('Saved study conversation', {exact:true})).toBeVisible();
      assert.deepEqual(closed, []);
      await expect.poll(() => errors[0] || sockets).toEqual(['/ws/Study/sample/saved-study/owner']);
      assert.deepEqual(starts, []);
      const accepted = recovery === 'Reconnect';
      await t.test(accepted ? 'retry after token top-up' : 'continue after uncertain delivery', async () => {
        const input = page.getByRole('textbox').last();
        const send = page.getByRole('button', {name:'Send message'}).last();
        await input.fill('Review the study');
        await send.click();
        await expect.poll(() => turns.length).toBe(1);
        const receipt = (type, data) => activeSocket.send(JSON.stringify({type, data}));
        const ids = {chat_id:'saved-study', client_message_id:turns[0].context.client_message_id};
        const error = accepted
          ? {error_code:'INSUFFICIENT_TOKENS', message:'Insufficient token balance to run this AI action.'}
          : {error_code:'USER_MESSAGE_FAILED', message:'User message failed'};
        if (accepted) receipt('chat.input_ack', {...ids,status:'accepted'});
        await input.fill('My follow-up');
        if (accepted) {
          receipt('error', {chat_id:ids.chat_id,...error});
          await expect(page.getByText(error.message,{exact:false})).toBeVisible();
        }
        const failure = {...ids,...error,delivery_state:accepted ? 'accepted' : 'unknown'};
        receipt('chat.error', {...failure,client_message_id:'previous-send'});
        receipt('chat.error', {...failure,chat_id:'other-room'});
        receipt('chat.error', {...failure,replay:true});
        await expect(send).toBeDisabled();
        receipt('chat.error', failure);
        await expect(send).toBeEnabled();
        await expect(input).toHaveValue('My follow-up');
        await expect(page.getByRole('status',{name:'Assistant is typing'})).toHaveCount(0);
        await expect(page.getByText('View unsent message')).toHaveCount(0);
        assert.equal(turns.length, 1);
        await send.click();
        await expect.poll(() => turns.length).toBe(2);
        assert.equal(turns[1].text,'My follow-up');
        await input.fill('My next draft');
        receipt('chat.error', failure);
        await expect(send).toBeDisabled();
        await expect(input).toHaveValue('My next draft');
      });
    });
  }
});

test('a fast automatic step after approval reaches the next interview in the open build', t =>
  verifyOpenBuild(t, '/chat?workflow=DesignDocs', '/chat'));

test('a direct workflow link advances its path with the open build', t =>
  verifyOpenBuild(t, '/chat/sample/DesignDocs', '/chat/sample/AgentGenerator'));

test('a saved link with a stale workflow path follows its verified chat', t =>
  verifyOpenBuild(t, '/app/sample/SubscriptionContractDesigner?workflow=DesignDocs', '/app/sample/AgentGenerator'));

async function verifyOpenBuild(t, entry, expectedPath) {
  const script = await chatBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const errors = [], approvals = [], sockets = [], submissions = [], starts = [], resumes = [];
  const navigations = [];
  const workflows = { design:'DesignDocs', automatic:'SubscriptionContractDesigner', interview:'AgentGenerator' };
  const question = 'May the selected text go to the AI service?';
  const wrongRoutes = [];
  page.on('framenavigated', frame => {
    if (frame !== page.mainFrame()) return;
    const {pathname, searchParams} = new URL(frame.url());
    const chat = searchParams.get('chat_id');
    if (chat !== 'interview' && chat !== 'automatic') return;
    const step = pathname.split('/')[3];
    if ((step && step !== workflows[chat]) || searchParams.get('workflow') !== workflows[chat]) {
      wrongRoutes.push(frame.url());
    }
  });
  const emit = (socket, type, data) => socket.send(JSON.stringify({type, data}));
  const advance = (socket, from, to) => emit(socket, 'chat.context_switched', {
    from_chat_id:from, to_chat_id:to, workflow_name:workflows[to], app_id:'sample', journey_id:'build',
  });
  let design;
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const [, workflow, chat] = pathname.split('/').slice(-3);
    if (request.isNavigationRequest()) {
      navigations.push(request.url());
      return route.fulfill({contentType:'text/html', body:'<!doctype html><main></main>'});
    }
    if (pathname === '/api/workflows') return route.fulfill({json:{
      workflows:Object.values(workflows).map(name => ({name, startup_mode:'AgentDriven'})),
    }});
    if (pathname.includes('/api/chats/exists/')) return route.fulfill({json:{exists:workflows[chat] === workflow}});
    if (pathname.includes('/api/chats/meta/')) return route.fulfill({json:{chat_id:chat, workflow_name:workflows[chat], status:0}});
    if (pathname === '/api/tool-call/respond') {
      approvals.push(request.postDataJSON());
      return route.fulfill({json:{status:'success'}});
    }
    if (pathname.endsWith('/start') && request.method() === 'POST') starts.push(pathname);
    return route.fulfill({json:{}});
  });
  await page.routeWebSocket('**/ws/**', socket => {
    const [workflow, , chat] = new URL(socket.url()).pathname.split('/').slice(-4);
    sockets.push([workflow,chat]);
    socket.onMessage(raw => {
      const frame = JSON.parse(raw);
      if (frame.type === 'chat.switch_workflow') resumes.push(frame.chat_id);
      if (frame.type === 'user.input.submit') {
        submissions.push([chat,frame.text]);
        emit(socket,'chat.text',{agent:'Planner',content:'Workflow plan ready for review.'});
      }
      if (frame.type === 'chat.switch_workflow' && chat === 'design') {
        design = socket;
        emit(socket,'chat.context_switched',{from_chat_id:chat, to_chat_id:chat, workflow_name:workflow});
        emit(socket,'chat.text',{agent:'Designer', content:'Review these permissions.'});
        emit(socket,'chat.tool_call',{component_type:'ApprovalCard',tool_name:'save_design_docs_bundle',
          workflow_name:workflow,tool_call_id:'permissions',display:'artifact',response_available:false,
          payload:{title:'Permissions breakdown',review_id:'permissions'}});
        emit(socket,'chat.tool_call',{component_type:'ApprovalCard',tool_name:'save_design_docs_bundle',
          workflow_name:workflow,tool_call_id:'design-review',display:'inline',awaiting_response:true,
          payload:{title:'Review permissions',review_id:'design-review'}});
      }
    });
    emit(socket, 'chat_meta', {chat_id:chat, workflow_name:workflow, chat_exists:true});
    if (chat === 'automatic') {
      // The no-sales step can finish before the client has finished resuming it.
      advance(socket,'automatic','interview');
    }
    if (chat === 'interview') {
      emit(socket,'chat.text',{agent:'Interviewer',content:question});
      emit(socket,'chat.awaiting_reply',{chat_id:chat,source_agent:'Interviewer'});
    }
  });
  const url = new URL(entry, 'http://catalog.test');
  url.searchParams.set('chat_id', 'design');
  url.searchParams.set('mode', 'workflow');
  url.searchParams.set('appId', 'sample');
  await page.goto(url.href);
  await page.addScriptTag({type:'module',content:script});
  await expect(page.getByText('This saved review is not active.',{exact:false})).toBeVisible();
  const approve = page.getByRole('log').getByTestId('approval-action-approve');
  await expect(approve).toBeVisible();
  await approve.click();
  await expect.poll(() => approvals.length).toBe(1);
  assert.equal(new URL(page.url()).pathname, expectedPath.replace('AgentGenerator', 'DesignDocs'));
  const designArtifact = await page.evaluate(() => localStorage.getItem('mozaiks.current_artifact.design'));
  assert.equal(JSON.parse(designArtifact)?.content.title, 'Permissions breakdown');
  assert.equal(JSON.parse(designArtifact).toolCall.response_available, false);
  assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('mozaiks.last_artifact.design')).response_available), false);
  advance(design,'design','automatic');
  await expect.poll(() => errors[0] || sockets).toEqual(Object.entries(workflows).map(([id,name]) => [name,id]));
  await expect(page.getByText(question,{exact:true})).toBeVisible();
  await expect(page.getByText('Review these permissions.',{exact:true})).toHaveCount(0);
  await expect(page.getByText('Review permissions',{exact:true})).toHaveCount(0);
  await expect(page.getByText('This saved review is not active.',{exact:false})).toHaveCount(0);
  await page.getByRole('textbox').last().fill('Only the selected pair.');
  await page.getByRole('button',{name:'Send message'}).last().click();
  await expect(page.getByText('Workflow plan ready for review.',{exact:true})).toBeVisible();
  const params = new URL(page.url()).searchParams;
  assert.equal(new URL(page.url()).pathname, expectedPath);
  assert.deepEqual(wrongRoutes, []);
  assert.deepEqual(navigations, [url.href]);
  assert.equal(params.get('chat_id'),'interview');
  assert.equal(params.get('workflow'),'AgentGenerator');
  assert.equal(params.get('appId'),'sample');
  assert.deepEqual(approvals.map(a => [a.event_id,a.response_data.action]),[['design-review','approve']]);
  assert.deepEqual(submissions,[['interview','Only the selected pair.']]);
  assert.deepEqual(resumes,['design']);
  assert.equal(sockets.length,3);
  const history = await page.evaluate(() => ['design','automatic','interview'].map(id =>
    ['current_artifact','workflow_transcript_snapshot'].map(key => localStorage.getItem('mozaiks.' + key + '.' + id))));
  const saved = JSON.parse(history[0][0]).toolCall;
  assert.equal(saved.tool_call_id, 'permissions');
  assert.equal(saved.payload.title, 'Permissions breakdown');
  assert.equal(saved.response_available, false);
  assert.match(history[2][1], /Workflow plan ready for review/);
  assert.doesNotMatch(JSON.stringify(history.slice(1)), /design-review|Permissions breakdown|Review these permissions/);
  assert.deepEqual(starts,[]);
  assert.deepEqual(errors,[]);
}

test('returning from a pending question only enables the current server subscription review', t =>
  reviewAfterSwitch(t));

test('a live review arriving with the handshake stays actionable before the connected effect', t =>
  reviewAfterSwitch(t, 'metadata-first'));

test('late chat metadata cannot replace a live review with its inactive copy', t =>
  reviewAfterSwitch(t, 'tool-first'));

test('a live review received between the empty chat commit and its effects stays actionable', t =>
  reviewAfterSwitch(t, 'during-commit'));

test('the last plans socket waits for the journey route to commit after validation', t =>
  reviewAfterSwitch(t, 'during-commit', true));

async function reviewAfterSwitch(t, burstOrder, delayReturn = false) {
  const lateMeta = burstOrder === 'tool-first';
  const script = await chatBundle(burstOrder && ((api, atCommit) => {
    // Let the target render but hold its commit until the chat lookup has returned.
    window.holdPlansRoute = () => {
      const gate = window.plansGate = {
        rendered: Promise.withResolvers(), commit: Promise.withResolvers(), lookups: 0,
      };
      const get = api.get;
      api.get = async (path, ...args) => {
        const response = get.call(api, path, ...args);
        if (path !== '/api/chats/exists/sample/SubscriptionContractDesigner/plans') return response;
        gate.lookups++;
        const result = await response;
        await gate.rendered.promise;
        gate.validated = result.exists;
        return result;
      };
      gate.release = () => {
        api.get = get;
        window.plansGate = null;
        gate.commit.resolve();
      };
    };
    // Deliver open, metadata and the first tool in wire order before React
    // commits the connected effect. Subsequent switches use normal delivery.
    const connect = api.createWebSocketConnection.bind(api);
    api.createWebSocketConnection = (app, user, callbacks, workflow, chat, options) => {
      if (chat !== 'plans') return connect(app, user, callbacks, workflow, chat, options);
      api.createWebSocketConnection = connect;
      const pending = [];
      return connect(app, user, {
        ...callbacks,
        onOpen: () => pending.push(callbacks.onOpen),
        onMessage: frame => {
          if (pending.length === 1) {
            pending.push(() => callbacks.onMessage(frame));
            return;
          }
          // Deliver the real tool after the empty render, before its cache read.
          const defer = atCommit && pending.length === 2;
          for (const deliver of pending.splice(0)) deliver();
          if (defer) return atCommit(() => {
            (window.commitReviewIds ??= []).push(frame.data.tool_call_id);
            callbacks.onMessage(frame);
          });
          callbacks.onMessage(frame);
        },
      }, workflow, chat, options);
    };
  }), burstOrder === 'during-commit');
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const workflows = {interview:'AgentGenerator', plans:'SubscriptionContractDesigner'};
  const question = 'Which alerts should the volunteer receive before a shift?';
  const errors = [], responses = [], turns = [], starts = [];
  const sockets = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', async route => {
    const request = route.request();
    const {pathname} = new URL(request.url());
    const chat = pathname.split('/').at(-1);
    if (request.isNavigationRequest()) return route.fulfill({contentType:'text/html', body:'<!doctype html><main></main>'});
    if (pathname === '/api/workflows') return route.fulfill({json:{
      workflows:Object.values(workflows).map(name => ({name, startup_mode:'AgentDriven'})),
    }});
    if (pathname.includes('/api/chats/exists/')) return route.fulfill({json:{exists:true}});
    if (pathname.includes('/api/chats/meta/')) return route.fulfill({json:{chat_id:chat, workflow_name:workflows[chat], status:0}});
    if (pathname === '/api/tool-call/respond') {
      responses.push(request.postDataJSON());
      return route.fulfill({json:{status:'success'}});
    }
    if (pathname.endsWith('/start') && request.method() === 'POST') starts.push(pathname);
    return route.fulfill({json:{}});
  });
  const emit = (type, data) => sockets.at(-1).send(JSON.stringify({type,data}));
  const ask = () => {
    emit('chat.text',{agent:'Interviewer',content:question});
    emit('chat.awaiting_reply',{chat_id:'interview',source_agent:'Interviewer'});
  };
  await page.routeWebSocket('**/ws/**', socket => {
    const chat = new URL(socket.url()).pathname.split('/').at(-2);
    sockets.push(socket);
    socket.onMessage(raw => {
      const frame = JSON.parse(raw);
      if (frame.type === 'chat.switch_workflow' && chat === 'interview') ask();
      if (frame.type === 'user.input.submit') turns.push([chat,frame.text]);
    });
    if (!(lateMeta && chat === 'plans' && sockets.length === 2)) {
      emit('chat_meta', {chat_id:chat, workflow_name:workflows[chat], chat_exists:true});
    }
    if (chat === 'interview' && sockets.length > 1) ask();
  });
  const switchTo = async (chat, hold = false) => {
    const count = sockets.length;
    if (hold) await page.evaluate(() => window.holdPlansRoute());
    emit('chat.context_switched', {from_chat_id:new URL(page.url()).searchParams.get('chat_id'),
      to_chat_id:chat, workflow_name:workflows[chat], app_id:'sample', journey_id:'build'});
    if (hold) {
      await expect.poll(() => page.evaluate(() => window.plansGate.validated)).toBe(true);
      assert.equal(sockets.length, 5);
      // Only the stale-chat guard may validate before commit, never the socket effect.
      assert.equal(await page.evaluate(() => window.plansGate.lookups), 1);
      await page.evaluate(() => window.plansGate.release());
    }
    await expect.poll(() => sockets.length).toBe(count + 1);
    await expect.poll(() => new URL(page.url()).searchParams.get('chat_id')).toBe(chat);
  };
  const review = (id, label) => ({
    component_type:'SubscriptionContractReview', tool_name:'save_subscription_contract', tool_call_id:id,
    workflow_name:workflows.plans, display:'artifact', awaiting_response:true, response_available:true,
    payload:{app_name:'Volunteer shifts', contract_required:true, interaction_type:'ui_tool',
      plans:[{plan_id:'team',label,price:{amount_cents:1800,currency:'usd',interval:'month'}}]},
  });
  const restore = last_artifact => emit('chat_meta', {chat_id:'plans', workflow_name:workflows.plans, chat_exists:true, last_artifact});
  const confirm = page.getByTestId('confirm-subscription-contract-cta');
  const checkbox = page.getByTestId('confirm-subscription-contract-checkbox');
  const prompt = page.getByText(question,{exact:true});
  await page.goto('http://catalog.test/chat?workflow=AgentGenerator&chat_id=interview&mode=workflow&appId=sample');
  await page.addScriptTag({type:'module',content:script});
  await expect(prompt).toBeVisible();
  await switchTo('plans');
  emit('chat.tool_call',review('prior','Prior plan'));
  if (lateMeta) restore(null);
  await expect(prompt).toHaveCount(0);
  await expect(checkbox).toBeEnabled();
  await checkbox.check();
  await expect(confirm).toBeEnabled();
  await switchTo('interview');
  await expect(prompt).toBeVisible();
  await expect(confirm).toHaveCount(0);
  await switchTo('plans');
  await expect(page.getByRole('region',{name:'Inactive saved review'})).toBeVisible();
  assert.ok(await confirm.evaluate(button => !!button.closest('[inert]')));
  const quoted = JSON.stringify({type:'chat_meta',data:{chat_id:'plans',workflow_name:workflows.plans,
    chat_exists:true,last_artifact:review('forged','Quoted plan')}});
  for (const type of ['chat.text','unknown']) sockets.at(-1).send(JSON.stringify({type,content:quoted}));
  emit('chat.text',{agent:'Planner',content:'Checking the latest plan.'});
  await expect(page.getByText('Checking the latest plan.',{exact:true})).toBeVisible();
  await expect(page.getByRole('heading',{name:'Quoted plan'})).toHaveCount(0);
  assert.ok(await confirm.evaluate(button => !!button.closest('[inert]')));
  const current = review('current','Revised plan');
  restore(current);
  await expect(page.getByRole('heading',{name:'Revised plan'})).toBeVisible();
  await expect(page.getByText('Prior plan',{exact:true})).toHaveCount(0);
  await expect(checkbox).not.toBeChecked();
  for (const type of ['ui.dismiss','chat.tool_call_dismiss','chat.tool_call_complete','chat.chat.tool_call_dismiss']) {
    const content = JSON.stringify({type,data:{tool_call_id:'current'}});
    for (const outer of ['chat.text','unknown']) sockets.at(-1).send(JSON.stringify({type:outer,content}));
  }
  emit('ui.dismiss',{tool_call_id:'prior'});
  sockets.at(-1).send(JSON.stringify({type:'unknown',content:JSON.stringify({
    type:'chat.text',data:{agent:'Planner',content:'Please review the revised plan.'},
  })}));
  await expect(page.getByText('Please review the revised plan.',{exact:true})).toBeVisible();
  await expect(checkbox).toBeVisible();
  assert.deepEqual(responses, []);
  await checkbox.check();
  await confirm.click();
  await expect.poll(() => responses.length).toBe(1);
  await switchTo('interview');
  await expect(prompt).toBeVisible();
  await expect(confirm).toHaveCount(0);
  await page.getByRole('textbox').last().fill('Only my shift reminders.');
  await page.getByRole('button',{name:'Send message'}).last().click();
  await expect.poll(() => turns).toEqual([['interview','Only my shift reminders.']]);
  await switchTo('plans', delayReturn);
  restore({...current,response_available:false});
  await expect(page.getByRole('region',{name:'Inactive saved review'})).toBeVisible();
  assert.ok(await confirm.evaluate(button => !!button.closest('[inert]')));
  if (burstOrder === 'during-commit') {
    assert.deepEqual(await page.evaluate(() => window.commitReviewIds), ['prior']);
  }
  assert.deepEqual(responses.map(a => [a.event_id,a.response_data.action]), [['current','confirm']]);
  assert.equal(sockets.length, 6);
  assert.deepEqual(sockets.map(socket => new URL(socket.url()).pathname.split('/').at(-2)),
    ['interview', 'plans', 'interview', 'plans', 'interview', 'plans']);
  assert.deepEqual(turns, [['interview','Only my shift reminders.']]);
  assert.deepEqual(starts,[]);
  assert.deepEqual(errors,[]);
}

test('saved general Ask reopens once through its own socket, even with a stored workflow', async t => {
  const script = await chatBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const width of [1440, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 842 } });
    const attempts = [], sockets = [], frames = [];
    let release, switching = false, newSession;
    const catalog = new Promise(resolve => { release = resolve; });
    await page.route('**/*', async route => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      if (request.isNavigationRequest()) return route.fulfill({contentType:'text/html', body:'<!doctype html><main></main>'});
      if (pathname === '/api/workflows') {
        await catalog;
        return route.fulfill({json:{workflows:[{name:'Study', startup_mode:'AgentDriven'}]}});
      }
      if (pathname === '/api/general_chats/transcript/sample/saved-general') {
        return route.fulfill({json:{found:true, chat_id:'saved-general', app_id:'sample', user_id:'owner', messages:[
          {role:'assistant', content:'Earlier Ask answer', metadata:{source:'general_agent',general_chat_id:'saved-general'}},
        ]}});
      }
      if (pathname === '/api/general_chats/transcript/sample/new-general') {
        return route.fulfill({json:{found:true, chat_id:'new-general', app_id:'sample', user_id:'owner', messages:[]}});
      }
      if (switching && request.method() === 'GET') {
        if (pathname === '/api/session/state') {
          return route.fulfill({json:{session_state:{current_chat_id:'saved-study',current_workflow_id:'Study'}}});
        }
        if (pathname === '/api/chats/exists/sample/Study/saved-study') return route.fulfill({json:{exists:true}});
      }
      if (request.method() !== 'GET' || pathname.startsWith('/api/chats/exists/')) attempts.push(pathname);
      return route.fulfill({json:{sessions:[]}});
    });
    await page.routeWebSocket('**/*', socket => {
      const url = new URL(socket.url());
      sockets.push(url);
      newSession = id => socket.send(JSON.stringify({type:'chat.general_session_created', data:{general_chat_id:id}}));
      if (url.pathname === '/ws/Study/sample/saved-study/owner' && !url.searchParams.has('suppress_history_replay')) {
        socket.send(JSON.stringify({type:'chat_meta',data:{
          app_id:'sample', user_id:'owner', chat_id:'saved-study', workflow_name:'Study', chat_exists:true,
        }}));
        socket.send(savedReviewBoundary('on_connect'));
      }
      socket.onMessage(raw => {
        const frame = JSON.parse(raw);
        frames.push(frame);
        if (frame.type === 'chat.enter_general_mode') socket.send(JSON.stringify({
          type:'chat.mode_changed',data:{chat_id:frame.chat_id,mode:'general',general_chat_id:'saved-general'},
        }));
      });
    });
    await page.goto('http://catalog.test/chat?mode=ask&force_ask=1&app_id=sample&general_chat_id=saved-general');
    await page.evaluate(() => localStorage.setItem('mozaiks.current_chat_id', 'previous-build'));
    await page.addScriptTag({type:'module', content:script});
    const draft = page.locator('form textarea:visible');
    await draft.fill('Unsent saved question');
    await expect(page.getByRole('button', {name:'Send message', exact:true})).toBeDisabled();
    release();
    await expect.poll(() => frames.length || attempts.length).toBeGreaterThan(0);
    assert.deepEqual(attempts, []);
    await expect(page.getByText('Earlier Ask answer',{exact:true})).toBeVisible();
    await expect(draft).toHaveValue('Unsent saved question');
    await expect(page.getByRole('button', {name:'Send message', exact:true})).toBeEnabled();
    if (width === 1440) {
      // Use the shell's real breakpoints. Unstyled markup hides a gap between
      // the mobile history trigger and the tablet sidebar.
      const from = path.join(shell, 'styles.css');
      const sources = ['pages/ChatPage.js', 'pages/ChatPageHistoryPanels.js',
        'components/chat/ChatInterface.jsx', 'components/chat/FluidChatLayout.jsx']
        .map(file => '\n@source ' + src(file) + ';').join('');
      const styles = await postcss([tailwindcss()]).process(await fs.readFile(from, 'utf8') + sources, {from});
      await page.addStyleTag({content: styles.css});
      const recent = page.getByRole('button', {name:'Show recent chats', exact:true});
      const sidebar = page.getByRole('heading', {name:'Recent Conversations', exact:true});
      const createChat = page.getByRole('button', {name:'New Chat', exact:true});
      for (const boundary of [390, 767, 768, 788, 820, 1023, 1024, 1280, width]) {
        await page.setViewportSize({width:boundary, height:842});
        if (boundary < 768) {
          await expect(sidebar).toBeHidden();
          await expect(recent).toBeVisible();
          if (boundary === 767) await recent.click();
        } else {
          await expect(recent).toBeHidden();
          await expect(sidebar).toBeVisible();
          const panel = sidebar.locator('xpath=ancestor::aside');
          assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth), 'history fits at ' + boundary);
          await expect(page.getByRole('button', {name:'Refresh', exact:true})).toBeInViewport();
        }
        if (boundary !== 390) await expect(createChat).toBeVisible();
        await expect(draft).toHaveValue('Unsent saved question');
      }
    }
    assert.equal(new URL(page.url()).searchParams.get('general_chat_id'), 'saved-general');
    assert.equal(sockets.length, 1);
    const url = sockets[0];
    assert.match(url.pathname, /^\/ws\/ask\/sample\/[^/]+\/owner$/);
    assert.equal(url.searchParams.get('transport_purpose'), 'ask_carrier');
    assert.equal(url.searchParams.get('general_chat_id'), 'saved-general');
    assert.notEqual(url.pathname.split('/')[4], 'previous-build');
    assert.deepEqual(frames.map(f => [f.type, f.chat_id, f.general_chat_id]),
      [['chat.enter_general_mode', url.pathname.split('/')[4], 'saved-general']]);
    await page.reload();
    await page.addScriptTag({type:'module', content:script});
    await expect(page.getByText('Earlier Ask answer',{exact:true})).toBeVisible();
    await expect.poll(() => frames.length).toBe(2);
    assert.equal(sockets.length, 2);
    assert.notEqual(sockets[0].pathname, sockets[1].pathname);
    assert.equal(frames[1].general_chat_id, 'saved-general');
    assert.equal(frames[1].type, 'chat.enter_general_mode');
    assert.deepEqual(attempts, []);

    switching = true;
    await page.locator('button[aria-label="Switch to Workflow"]:visible').first().click();
    await expect.poll(() => new URL(page.url()).searchParams.get('chat_id')).toBe('saved-study');
    assert.equal(new URL(page.url()).searchParams.has('general_chat_id'), false);
    const review = page.getByRole('region', {name:'Inactive saved review', exact:true});
    await expect(review.locator('div[inert] h2')).toHaveText('Review the study');
    assert.deepEqual(sockets.slice(2).map(socket => [socket.pathname, socket.searchParams.has('suppress_history_replay')]),
      [['/ws/Study/sample/saved-study/owner', false]]);
    assert.deepEqual(frames.slice(2), []);
    assert.deepEqual(attempts, []);

    switching = false;
    await page.goto('http://catalog.test/chat?mode=ask&app_id=sample&general_chat_id=saved-general');
    await page.addScriptTag({type:'module', content:script});
    await expect(page.getByText('Earlier Ask answer',{exact:true})).toBeVisible();
    const send = page.getByRole('button', {name:'Send message', exact:true});
    await draft.fill('Only in the previous chat');
    await expect(send).toBeEnabled();
    const create = async () => {
      if (width === 390) await page.locator('button[title="Chats"]:visible').first().click();
      await page.getByRole('button', {name:'New Chat', exact:true}).click();
    };
    await create();
    await expect.poll(() => frames.at(-1)?.type).toBe('chat.start_general_chat');
    await expect(draft).toHaveValue('');
    await draft.fill('For the new chat');
    await expect(send).toBeDisabled();
    await create();
    await draft.press('Enter');
    await expect(draft).toHaveValue('For the new chat');
    assert.equal(frames.filter(f => f.type === 'chat.start_general_chat').length, 1);
    assert.equal(frames.filter(f => f.type === 'user.input.submit').length, 0);
    newSession('new-general');
    await expect(send).toBeEnabled();
    await expect(draft).toHaveValue('For the new chat');
    await send.click();
    await expect.poll(() => frames.filter(f => f.type === 'user.input.submit')
      .map(f => [f.context.general_chat_id, f.text])).toEqual([['new-general', 'For the new chat']]);

    // A replacement socket cannot acknowledge an in-flight create on the
    // previous socket or submit the other conversation's draft.
    await page.goto('http://catalog.test/chat?mode=ask&app_id=sample&general_chat_id=saved-general');
    await page.addScriptTag({type:'module', content:script});
    await expect(page.getByText('Earlier Ask answer',{exact:true})).toBeVisible();
    await draft.fill('Earlier draft');
    await expect(send).toBeEnabled();
    await create();
    await expect.poll(() => frames.filter(f => f.type === 'chat.start_general_chat').length).toBe(2);
    await draft.fill('Only for the interrupted chat');
    await expect(send).toBeDisabled();
    const count = sockets.length;
    await page.evaluate(() => { window.location.hash = 'replace'; });
    await expect.poll(() => sockets.length).toBe(count + 1);
    await expect.poll(() => frames.at(-1)?.general_chat_id).toBe('saved-general');
    await expect(draft).toHaveValue('');
    await draft.fill('For the reattached chat');
    await expect(send).toBeEnabled();
    assert.equal(frames.filter(f => f.type === 'chat.start_general_chat').length, 2);
    assert.equal(frames.filter(f => f.type === 'user.input.submit').length, 1);
    await send.click();
    await expect.poll(() => frames.filter(f => f.type === 'user.input.submit')
      .map(f => [f.context.general_chat_id, f.text])).toEqual([
        ['new-general', 'For the new chat'], ['saved-general', 'For the reattached chat'],
      ]);
    assert.deepEqual(attempts, []);
    await page.close();
  }
});

test('a denied Ask link cannot replace the stored selection or fall through to a build', async t => {
  const script = await chatBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const suffix of ['', '&workflow=Study&fresh=1']) {
    const page = await browser.newPage();
    const unexpected = [];
    await page.route('**/*', async route => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      if (request.isNavigationRequest()) return route.fulfill({contentType:'text/html', body:'<!doctype html><main></main>'});
      if (pathname === '/api/workflows') return route.fulfill({json:{workflows:[{name:'Study', startup_mode:'AgentDriven'}]}});
      if (pathname === '/api/general_chats/transcript/sample/denied') return route.fulfill({status:403});
      if (request.method() !== 'GET') unexpected.push(pathname);
      return route.fulfill({json:{sessions:[]}});
    });
    await page.routeWebSocket('**/*', socket => { unexpected.push('socket'); return socket.close(); });
    await page.goto('http://catalog.test/chat?mode=ask&app_id=sample&general_chat_id=denied' + suffix);
    await page.evaluate(() => localStorage.setItem('mozaiks.active_general_chat_id', 'original'));
    await page.addScriptTag({type:'module', content:script});
    await expect(page.getByRole('button', {name:'Reconnect', exact:true})).toBeVisible();
    await expect.poll(() => page.evaluate(() => window.catalogDiscoverySettled())).toBe(true);
    assert.equal(await page.evaluate(() => localStorage.getItem('mozaiks.active_general_chat_id')), 'original');
    assert.deepEqual(unexpected, []);
    await page.close();
  }
});

test('tablet history selects the saved Ask carrier and live build tasks yield to a single approval', async t => {
  const script = await chatBundle();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 820, height: 1000 }, hasTouch: true });
  const approvals = [], unexpected = [], attachments = [], deleted = [];
  const workflow = 'AppGenerator';
  const identity = { chat_id:'build', workflow_name:workflow, app_id:'sample' };
  const sessions = [{chat_id:'first', label:'Original chat'}, {chat_id:'second', label:'Saved question'}];
  await page.route('**/*', route => {
    const req = route.request();
    const { pathname } = new URL(req.url());
    if (req.isNavigationRequest()) return route.fulfill({contentType:'text/html',body:'<!doctype html><main></main>'});
    if (pathname === '/api/workflows') return route.fulfill({json:{workflows:[{name:workflow, startup_mode:'AgentDriven'}]}});
    if (pathname === '/api/general_chats/list/sample/owner') return route.fulfill({json:{sessions}});
    if (req.method() === 'DELETE' && pathname === '/api/general_chats/sample/owner/first') {
      deleted.push(pathname);
      return route.fulfill({json:{success:true}});
    }
    const chat = sessions.find(s => pathname === '/api/general_chats/transcript/sample/' + s.chat_id);
    if (chat) return route.fulfill({json:{...chat,found:true,app_id:'sample',user_id:'owner',messages:[
      {role:'assistant',content:'Answer for ' + chat.chat_id,metadata:{source:'general_agent',general_chat_id:chat.chat_id}},
    ]}});
    if (pathname === '/api/chats/exists/sample/AppGenerator/build') return route.fulfill({json:{exists:true}});
    if (pathname === '/api/chats/meta/sample/AppGenerator/build') return route.fulfill({json:{...identity,status:0}});
    if (pathname === '/api/tool-call/respond') {
      assert.equal(req.method(), 'POST');
      approvals.push(req.postDataJSON());
      return route.fulfill({json:{status:'success'}});
    }
    if (req.method() !== 'GET') unexpected.push(pathname);
    return route.fulfill({json:{sessions:[]}});
  });
  let send;
  await page.routeWebSocket('**/ws/**', socket => {
    const emit = (type, data) => socket.send(JSON.stringify({type,data}));
    socket.onMessage(raw => {
      const frame = JSON.parse(raw);
      if (frame.type === 'chat.enter_general_mode') {
        attachments.push(frame.general_chat_id);
        emit('chat.mode_changed',{chat_id:frame.chat_id,mode:'general',general_chat_id:frame.general_chat_id});
      } else if (frame.type === 'chat.switch_workflow' && frame.chat_id === 'build') {
        send = emit;
        emit('chat.context_switched',{from_chat_id:'build',to_chat_id:'build',...identity});
        emit('chat.text',{agent:'Builder',content:'Saved app conversation'});
      } else if (frame.type === 'user.input.submit' || frame.type === 'chat.start_general_chat') unexpected.push(frame.type);
    });
    if (new URL(socket.url()).pathname === '/ws/AppGenerator/sample/build/owner') {
      emit('chat_meta',{...identity,chat_exists:true});
    }
  });
  await page.goto('http://catalog.test/chat?mode=ask&app_id=sample&general_chat_id=first');
  await page.addScriptTag({type:'module', content:script});
  await expect(page.getByText('Answer for first',{exact:true})).toBeVisible();
  await expect.poll(() => attachments).toEqual(['first']);
  const from = path.join(shell, 'styles.css');
  const styles = await postcss([tailwindcss()]).process(
    await fs.readFile(from, 'utf8') + '\n@source ' + src('pages/ChatPageHistoryPanels.js') + ';', {from});
  await page.addStyleTag({content:styles.css});
  const history = page.getByRole('complementary', {name:'Chat history'});
  const remove = history.getByRole('button', {name:'Delete conversation'}).first();
  await expect(remove).toHaveCSS('position', 'absolute');
  await expect(remove).toHaveCSS('opacity', '1');
  const confirmations = [];
  page.once('dialog', async dialog => {
    confirmations.push(dialog.type());
    await dialog.dismiss();
  });
  await remove.tap();
  assert.deepEqual(confirmations, ['confirm']);
  assert.deepEqual(deleted, []);
  await expect(history.getByRole('button', {name:/Original chat/})).toBeVisible();
  await history.getByRole('button', {name:/Saved question/}).tap({timeout:5000});
  await expect(page.getByText('Answer for second',{exact:true})).toBeVisible();
  await expect.poll(() => attachments).toEqual(['first','second']);
  assert.equal(new URL(page.url()).searchParams.get('general_chat_id'), 'second');
  page.once('dialog', dialog => dialog.accept());
  await remove.tap();
  await expect(history.getByRole('button', {name:/Original chat/})).toHaveCount(0);
  assert.deepEqual(deleted, ['/api/general_chats/sample/owner/first']);
  await page.reload();
  await page.addScriptTag({type:'module', content:script});
  await expect(page.getByText('Answer for second',{exact:true})).toBeVisible();
  await expect.poll(() => attachments).toEqual(['first','second','second']);
  await page.goto('http://catalog.test/chat?workflow=AppGenerator&mode=workflow&chat_id=build&appId=sample');
  await page.addScriptTag({type:'module', content:script});
  await expect(page.getByText('Saved app conversation',{exact:true})).toBeVisible();
  const origin = {workflow_name: workflow, stage_id: 'building_app', tool_name: 'app_build_tasks'};
  const update = {
    ...identity, ...origin, stage_label: 'Building your app', unit: 'tasks', completed: 1, total: 2,
    task_graph: {...origin, graph_id: 'c'.repeat(64), tasks: [
      {task_id:'catalog',status:'completed',depends_on:[]},
      {task_id:'directory',status:'running',depends_on:['catalog']},
    ]},
  };
  send('chat.tool_progress',{...update,sequence:10});
  const tasks = page.getByText('Build tasks',{exact:true});
  await tasks.click({timeout:5000});
  await expect(page.getByRole('list',{name:'Build tasks'})).toContainText('Directory');
  send('chat.tool_call',{...identity,sequence:11,component_type:'ApprovalCard',tool_name:'review',
    tool_call_id:'review-build',display:'inline',awaiting_response:true,response_available:true,
    payload:{title:'Review the build',review_id:'review-build'}});
  send('chat.awaiting_reply',{...identity,sequence:12});
  send('chat.tool_progress',{...update,sequence:13});
  const approve = page.getByRole('log').getByTestId('approval-action-approve');
  await expect(approve).toBeVisible();
  await expect(tasks).toHaveCount(0);
  assert.deepEqual(approvals, []);
  await approve.click();
  await expect.poll(() => approvals.map(body => [body.event_id, body.response_data.action]))
    .toEqual([['review-build','approve']]);
  assert.deepEqual(unexpected, []);
});
